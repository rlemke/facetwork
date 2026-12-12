# Copyright 2025 Ralph Lemke
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Durable human approval: deciding ``fw.human.Approve`` steps.

An approval is an ordinary PENDING task that no runner claims (the facet has no
handler). Deciding it performs steps 4-6 of the external-agent protocol, in an
order that survives a crash at any point:

1. **Fence.** One atomic pending -> decided transition on the task, with the
   decision stored in the task's ``data`` (``data.fw_decision``). Exactly one
   decider wins; the loser is told who decided first and how.
2. **Write the step's returns** from that stored decision.
3. **Insert ``fw:resume:fw.human.Approve``**, which any runner processes.

Because the decision lives on the task, 2-3 are replayable: :func:`replay`
applies a stored decision to a step still waiting at ``EventTransmit``. The
stuck-step sweep and ``repair-workflow`` both call it, so a crash between 1
and 3 heals instead of leaving a run that waits for an approval nobody can give
(the inbox lists only pending tasks).

A timeout with ``on_timeout = "fail"`` stores a decision marked ``fail`` and
fails the step instead; that needs an evaluator, so :func:`replay` reports
``needs_evaluator`` when called without one.

See docs/architecture/ffl-human-approval.md.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

APPROVE_FACET = "fw.human.Approve"
RESUME_TASK_NAME = f"fw:resume:{APPROVE_FACET}"
DECISION_KEY = "fw_decision"
TIMEOUT_DECIDER = "fw:timeout"
FORGOTTEN_HOURS = 24.0

_PENDING = "pending"
_COMPLETED = "completed"
_FAILED = "failed"
_DECIDED_STATES = (_COMPLETED, _FAILED)
_WAITING_STEP_STATE = "state.EventTransmit"


class ApprovalError(Exception):
    """Base class for a decision that could not be made."""


class NotFound(ApprovalError):
    """No approval task with that id."""


class NotAllowed(ApprovalError):
    """The decider is not one of the approval's ``approvers``."""


class AlreadyDecided(ApprovalError):
    """Someone decided first (or the run was terminated)."""

    def __init__(self, message: str, decision: dict | None):
        super().__init__(message)
        self.decision = decision or {}


@dataclass
class Approval:
    """One approval, as the inbox and the CLI show it."""

    task_id: str
    step_id: str
    workflow_id: str
    runner_id: str
    state: str
    created: int
    subject: str = ""
    payload: Any = None
    approvers: list = field(default_factory=list)
    timeout_hours: int = 0
    on_timeout: str = "reject"
    decision: dict | None = None
    workflow_name: str = ""
    submitted_by: str = ""

    @property
    def deadline(self) -> int | None:
        """ms since epoch when a timeout decides it, or None (waits for ever)."""
        if self.timeout_hours and self.timeout_hours > 0:
            return self.created + int(self.timeout_hours * 3_600_000)
        return None

    def age_hours(self, now_ms: int | None = None) -> float:
        return ((now_ms or _now_ms()) - self.created) / 3_600_000

    @property
    def pending(self) -> bool:
        return self.state == _PENDING


def _now_ms() -> int:
    return int(time.time() * 1000)


# -- reading ------------------------------------------------------------------


def _step_params(store: Any, step_id: str) -> dict:
    from .types import serialize_attribute_value

    step = store.get_step(step_id) if step_id else None
    if step is None:
        return {}
    out: dict = {}
    try:
        for name, attr in step.attributes.params.items():
            out[name] = serialize_attribute_value(attr.value)
    except Exception:  # noqa: BLE001 — an unreadable param must not hide the approval
        logger.warning("approval step %s: params unreadable", step_id[:12], exc_info=True)
    return out


def _approval_docs(store: Any, states: tuple[str, ...], limit: int = 0) -> list[dict]:
    """Raw task documents for approvals in the given states, oldest first."""
    db = getattr(store, "_db", None)
    if db is not None:
        cur = db.tasks.find({"name": APPROVE_FACET, "state": {"$in": list(states)}}).sort(
            "created", 1
        )
        if limit:
            cur = cur.limit(limit)
        return list(cur)
    tasks = getattr(store, "_tasks", None)
    if tasks is None:
        raise ApprovalError(f"{type(store).__name__} cannot list tasks by name")
    rows = [
        {
            "uuid": t.uuid,
            "name": t.name,
            "state": t.state,
            "created": t.created,
            "step_id": t.step_id,
            "workflow_id": t.workflow_id,
            "runner_id": t.runner_id,
            "data": t.data,
        }
        for t in tasks.values()
        if t.name == APPROVE_FACET and t.state in states
    ]
    rows.sort(key=lambda d: d["created"])
    return rows[:limit] if limit else rows


def _task_doc(store: Any, task_id: str) -> dict | None:
    db = getattr(store, "_db", None)
    if db is not None:
        return db.tasks.find_one({"uuid": task_id})
    t = store.get_task(task_id)
    if t is None:
        return None
    return {
        "uuid": t.uuid,
        "name": t.name,
        "state": t.state,
        "created": t.created,
        "step_id": t.step_id,
        "workflow_id": t.workflow_id,
        "runner_id": t.runner_id,
        "data": t.data,
        "task_list_name": t.task_list_name,
        "flow_id": t.flow_id,
    }


def _to_approval(store: Any, doc: dict, *, with_run: bool = True) -> Approval:
    params = _step_params(store, doc.get("step_id", ""))
    approvers = params.get("approvers") or []
    if not isinstance(approvers, list):
        approvers = [approvers]
    try:
        timeout_hours = int(params.get("timeout_hours") or 0)
    except (TypeError, ValueError):
        timeout_hours = 0
    a = Approval(
        task_id=doc["uuid"],
        step_id=doc.get("step_id", ""),
        workflow_id=doc.get("workflow_id", ""),
        runner_id=doc.get("runner_id", ""),
        state=doc.get("state", ""),
        created=int(doc.get("created") or 0),
        subject=str(params.get("subject") or ""),
        payload=params.get("payload"),
        approvers=[str(x) for x in approvers],
        timeout_hours=timeout_hours,
        on_timeout=str(params.get("on_timeout") or "reject"),
        decision=(doc.get("data") or {}).get(DECISION_KEY)
        if isinstance(doc.get("data"), dict)
        else None,
    )
    if with_run and a.runner_id:
        try:
            runner = store.get_runner(a.runner_id)
        except Exception:  # noqa: BLE001
            runner = None
        if runner is not None:
            wf = getattr(runner, "workflow", None)
            a.workflow_name = getattr(wf, "name", "") or ""
            user = getattr(runner, "user", None)
            a.submitted_by = (
                (getattr(user, "email", "") or getattr(user, "name", "")) if user else ""
            )
    return a


def get(store: Any, task_id: str) -> Approval:
    doc = _task_doc(store, task_id)
    if doc is None or doc.get("name") != APPROVE_FACET:
        raise NotFound(f"no approval {task_id}")
    return _to_approval(store, doc)


def list_pending(store: Any, limit: int = 500) -> list[Approval]:
    """Pending approvals, oldest first."""
    return [_to_approval(store, d) for d in _approval_docs(store, (_PENDING,), limit)]


def list_decided(store: Any, limit: int = 200) -> list[Approval]:
    """Decided approvals, newest decision first. The task collection IS the
    audit trail; nothing is copied elsewhere that could drift from it."""
    rows = [_to_approval(store, d) for d in _approval_docs(store, _DECIDED_STATES)]
    rows = [a for a in rows if a.decision]
    rows.sort(key=lambda a: (a.decision or {}).get("decided_at", 0), reverse=True)
    return rows[:limit]


def find_by_prefix(store: Any, prefix: str) -> Approval:
    """Resolve a full or abbreviated task id (the CLI shows 12 characters)."""
    prefix = prefix.strip()
    if not prefix:
        raise NotFound("empty approval id")
    docs = [
        d
        for d in _approval_docs(store, (_PENDING, *_DECIDED_STATES))
        if d["uuid"].startswith(prefix)
    ]
    if not docs:
        raise NotFound(f"no approval matches {prefix!r}")
    if len(docs) > 1:
        raise ApprovalError(f"{prefix!r} matches {len(docs)} approvals — give more of the id")
    return _to_approval(store, docs[0])


# -- who may decide -------------------------------------------------------------


def may_decide(approvers: list, email: str, teams: list | tuple = ()) -> bool:
    """True when ``approvers`` is empty or names this user or one of their teams."""
    if not approvers:
        return True
    names = {str(a).strip().lower() for a in approvers if str(a).strip()}
    if not names:
        return True
    if email and email.strip().lower() in names:
        return True
    return any(str(t).strip().lower() in names for t in teams or ())


# -- deciding -----------------------------------------------------------------


def decide(
    store: Any,
    task_id: str,
    *,
    approved: bool,
    decided_by: str,
    comment: str = "",
    source: str = "dashboard",
    teams: list | tuple = (),
    check_approvers: bool = True,
    now_ms: int | None = None,
) -> dict:
    """Decide one approval. Returns the stored decision.

    Raises :class:`NotFound`, :class:`NotAllowed`, or :class:`AlreadyDecided`
    (carrying the winning decision). ``decided_by`` must come from the caller's
    own notion of identity (the dashboard session, the CLI's git identity) —
    never from the request.
    """
    if not decided_by:
        raise ApprovalError("a decision needs a decider")
    a = get(store, task_id)
    if not a.pending:
        raise AlreadyDecided(_already_text(a), a.decision)
    if check_approvers and not may_decide(a.approvers, decided_by, teams):
        raise NotAllowed(
            f"{decided_by} is not among this approval's approvers ({', '.join(a.approvers)})"
        )
    decision = {
        "approved": bool(approved),
        "decided_by": decided_by,
        "decided_at": now_ms or _now_ms(),
        "comment": comment or "",
        "source": source,
    }
    _fence(store, a, decision, state=_COMPLETED)
    replay(store, task_id)
    logger.info(
        "Approval %s (%s) %s by %s",
        task_id[:12],
        a.subject[:60],
        "APPROVED" if approved else "REJECTED",
        decided_by,
    )
    return decision


def _already_text(a: Approval) -> str:
    d = a.decision or {}
    if d:
        verb = "approved" if d.get("approved") else "rejected"
        if d.get("fail"):
            verb = "failed on timeout"
        return f"already {verb} by {d.get('decided_by', '?')}"
    return f"approval is {a.state}, not pending (run terminated?)"


def _fence(
    store: Any, a: Approval, decision: dict, *, state: str, error: dict | None = None
) -> None:
    won = store.decide_pending_task(
        a.task_id,
        APPROVE_FACET,
        state=state,
        data_key=DECISION_KEY,
        value=decision,
        now_ms=decision["decided_at"],
        error=error,
    )
    if not won:
        latest = get(store, a.task_id)
        raise AlreadyDecided(_already_text(latest), latest.decision)


def replay(
    store: Any,
    task_id: str,
    evaluator: Any = None,
    *,
    workflow_ast: dict | None = None,
    program_ast: dict | None = None,
) -> str:
    """Apply a STORED decision to a step still waiting for it. Idempotent.

    Returns one of:
      ``applied``         returns written, fw:resume inserted (or already queued)
      ``failed``          timeout-fail: step failed via ``evaluator``; the caller resumes
      ``needs_evaluator`` timeout-fail but no evaluator was given
      ``already``         step no longer waiting (applied before, or gone)
      ``undecided``       nothing stored to apply
    """
    from .entities import TaskDefinition, TaskState
    from .types import generate_id

    doc = _task_doc(store, task_id)
    if doc is None:
        return "undecided"
    raw = doc.get("data")
    data: dict = raw if isinstance(raw, dict) else {}
    decision = data.get(DECISION_KEY)
    if not decision or doc.get("state") not in _DECIDED_STATES:
        return "undecided"
    step = store.get_step(doc.get("step_id", ""))
    if step is None or step.state != _WAITING_STEP_STATE:
        return "already"

    if decision.get("fail"):
        if evaluator is None:
            return "needs_evaluator"
        # With the ASTs a `catch` on the Approve step runs, like any other failure.
        evaluator.fail_step(
            step.id,
            decision.get("comment") or "approval timed out",
            workflow_ast=workflow_ast,
            program_ast=program_ast,
        )
        return "failed"

    # Returns first, then resume: the resume's continue_step reads them.
    step.set_attribute("approved", bool(decision.get("approved")), is_return=True)
    step.set_attribute("decided_by", str(decision.get("decided_by", "")), is_return=True)
    step.set_attribute("decided_at", int(decision.get("decided_at") or 0), is_return=True)
    step.set_attribute("comment", str(decision.get("comment", "")), is_return=True)
    store.save_step(step)

    # One resume per step: a replay after a crash must not queue a second one
    # (a second continue_step on an advanced step fails the resume task).
    if not _resume_queued(store, step.id):
        now = _now_ms()
        store.save_task(
            TaskDefinition(
                uuid=generate_id(),
                name=RESUME_TASK_NAME,
                runner_id=doc.get("runner_id", ""),
                workflow_id=doc.get("workflow_id", ""),
                flow_id=doc.get("flow_id", "") or "",
                step_id=step.id,
                state=TaskState.PENDING,
                created=now,
                updated=now,
                task_list_name=doc.get("task_list_name") or "default",
                data={"step_id": step.id, "workflow_id": doc.get("workflow_id", "")},
            )
        )
    return "applied"


def _resume_queued(store: Any, step_id: str) -> bool:
    for t in store.get_tasks_by_step(step_id):
        if t.name.startswith("fw:resume") and t.state in ("pending", "running"):
            return True
    return False


def decided_task_for_step(store: Any, step_id: str, step_last_modified: int = 0) -> str | None:
    """The decided approval a waiting step has not yet received, if any.

    Only a decision made AFTER the step was last written counts. A step written
    later was reset on purpose (dashboard Retry / Re-run, repair), and must get
    a fresh approval rather than the old answer — the same rule
    ``persistence._prior_tasks_make_step_stale`` applies to ordinary tasks.
    """
    best: tuple[int, str] | None = None
    for t in store.get_tasks_by_step(step_id):
        if t.name != APPROVE_FACET or t.state not in _DECIDED_STATES:
            continue
        d = t.data.get(DECISION_KEY) if isinstance(t.data, dict) else None
        if not d:
            continue
        at = int(d.get("decided_at") or 0)
        if at < (step_last_modified or 0):
            continue
        if best is None or at > best[0]:
            best = (at, t.uuid)
    return best[1] if best else None


# -- timeouts -----------------------------------------------------------------


def decide_timeouts(store: Any, now_ms: int | None = None) -> list[tuple[str, str, str]]:
    """Decide every pending approval whose deadline has passed.

    Returns ``(task_id, step_id, outcome)`` where outcome is "rejected" (the
    resume is queued) or "fail" (the caller must fail the step with an
    evaluator — see :func:`replay` — and resume the workflow). Uses the same
    fence as a person, so a timeout racing a human decision loses cleanly.
    """
    now = now_ms or _now_ms()
    out: list[tuple[str, str, str]] = []
    for doc in _approval_docs(store, (_PENDING,)):
        a = _to_approval(store, doc, with_run=False)
        if a.deadline is None or a.deadline > now:
            continue
        fail = a.on_timeout.strip().lower() == "fail"
        decision = {
            "approved": False,
            "decided_by": TIMEOUT_DECIDER,
            "decided_at": now,
            "comment": f"no decision within {a.timeout_hours} h",
            "source": "timeout",
        }
        if fail:
            decision["fail"] = True
        try:
            _fence(
                store,
                a,
                decision,
                state=_FAILED if fail else _COMPLETED,
                error={"message": decision["comment"]} if fail else None,
            )
        except AlreadyDecided:
            continue
        if fail:
            out.append((a.task_id, a.step_id, "fail"))
        else:
            replay(store, a.task_id)
            out.append((a.task_id, a.step_id, "rejected"))
        logger.warning(
            "Approval %s (%s) timed out after %d h — %s",
            a.task_id[:12],
            a.subject[:60],
            a.timeout_hours,
            "failing the step" if fail else "rejected",
        )
    return out
