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

"""Surface tasks that exhausted their retries and were then forgotten.

A dead letter is not a bug report — it is a task that failed, retried its
budget, gave up, and stopped telling anyone. `repair-workflow` can re-enqueue
them, but it is invoked per workflow by an operator who already suspects
something. Nothing ever asks the standing question: *is anything dead and
unattended?*

That gap has a concrete cost here. A `save_earth.sources.DownloadNuclearReactors`
task met a single transient `503 HeadObject` from the object store on
2026-08-11 — MinIO was not down, seven other tasks completed in the same
window — retried five times, dead-lettered, and sat untouched for ten days. It
was found only because someone happened to sort steps by recency while looking
at something else. A momentary blip had become a permanent failure, silently.

So this reports, and deliberately does NOT retry by default. A dead letter has
already proved it fails; re-driving the whole set unattended would spend the
retry budget again on whatever is genuinely broken and bury the transient ones
it was meant to rescue. The operator picks, with the facet name and the error
in front of them.

Age is the signal that matters. A dead letter from ten minutes ago may still
have someone watching it; one from three weeks ago certainly does not.
"""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any


@dataclass
class DeadLetterGroup:
    """Dead letters sharing a facet name — the useful unit for triage."""

    name: str
    count: int
    oldest_hours: float
    newest_hours: float
    errors: list[str] = field(default_factory=list)
    uuids: list[str] = field(default_factory=list)
    #: Every task in this group is a failed iteration that a completed
    #: `foreach … partial into NAME` recorded as a gap. Reported, never alarmed.
    accepted_gap: bool = False

    @property
    def forgotten(self) -> bool:
        """Old enough that nobody is plausibly still watching it.

        Never true for an accepted gap: the workflow already decided the
        failure was tolerable and wrote it into a declared return, so somebody
        reading the run's output sees it. Alarming on it as well made every
        partial run fail `fw svc selfcheck` a day later, and an alarm that
        fires on work behaving as designed is one people learn to ignore.
        """
        return not self.accepted_gap and self.oldest_hours >= FORGOTTEN_HOURS


#: Past this, a dead letter is not "being worked on", it is abandoned.
FORGOTTEN_HOURS = 24.0


def _error_text(task: dict[str, Any]) -> str:
    err = task.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err)
    return str(err or "")


#: Step attribute where a completed `partial` foreach block keeps its records
#: (`facetwork.runtime.handlers.block_execution.FOREACH_MISSING_ATTR`; repeated
#: here so this module stays importable without the evaluator).
_FOREACH_MISSING_ATTR = "_foreach_missing"
_STEP_COMPLETE = "state.statement.Complete"
_STEP_ERROR = "state.statement.Error"
#: Bound on the ancestor walk. Real nesting is a handful of levels; this only
#: stops a corrupt parent cycle from spinning.
_MAX_DEPTH = 64


def _missing_records(step_doc: dict) -> list:
    """The `partial into` records stored on a foreach block step, or []."""
    params = ((step_doc.get("attributes") or {}).get("params")) or {}
    attr = params.get(_FOREACH_MISSING_ATTR)
    value = attr.get("value") if isinstance(attr, dict) else None
    records = value.get("records") if isinstance(value, dict) else None
    return records if isinstance(records, list) else []


def is_accepted_gap(db, step_id: str | None, _cache: dict | None = None) -> bool:
    """Whether the step behind a dead letter is a gap a `partial` foreach accepted.

    Walks up from the task's step. It is an accepted gap when the walk passes
    through a foreach iteration that ERRORED, directly under a foreach block
    that COMPLETED with missing-iteration records. Both conditions matter:

    * the block must be complete — a block still running, or reset by Re-run
      From Here, has not accepted anything yet;
    * the iteration must be errored — a dead letter inside an iteration that
      completed anyway (a `catch`) was not one of the recorded gaps.

    Derived from the steps every time rather than stamped on the task, so it
    cannot go stale: re-running the fan-out un-accepts the gap by itself.
    """
    steps = getattr(db, "steps", None)
    if steps is None or not step_id:
        return False
    cache = _cache if _cache is not None else {}

    def get(uid: str) -> dict | None:
        if uid not in cache:
            cache[uid] = steps.find_one({"uuid": uid})
        return cache[uid]

    child = get(str(step_id))
    for _ in range(_MAX_DEPTH):
        if child is None:
            return False
        parent_id = child.get("block_id") or child.get("container_id")
        if not parent_id:
            return False
        parent = get(str(parent_id))
        if parent is None:
            return False
        if (
            child.get("block_id") == parent.get("uuid")
            and child.get("state") == _STEP_ERROR
            and parent.get("state") == _STEP_COMPLETE
            and _missing_records(parent)
        ):
            return True
        child = parent
    return False


def partial_gaps(db, workflow_id: str) -> list[dict]:
    """Every completed `partial` foreach in a workflow that finished with gaps.

    One entry per block: `{block_id, into, missing, records}`. Empty when the
    workflow has no partial fan-out or every iteration succeeded.
    """
    out: list[dict] = []
    query = {
        "workflow_id": workflow_id,
        "state": _STEP_COMPLETE,
        f"attributes.params.{_FOREACH_MISSING_ATTR}": {"$exists": True},
    }
    for doc in db.steps.find(query):
        records = _missing_records(doc)
        if not records:
            continue
        params = (doc.get("attributes") or {}).get("params") or {}
        value = (params.get(_FOREACH_MISSING_ATTR) or {}).get("value") or {}
        out.append(
            {
                "block_id": doc.get("uuid"),
                "into": value.get("into", ""),
                "missing": len(records),
                "records": records,
            }
        )
    return out


def collect(db, *, now_ms: int | None = None) -> list[DeadLetterGroup]:
    """Group every dead-lettered task by facet name, newest group first.

    Grouped rather than listed flat because the same broken handler produces
    one dead letter per attempt across many workflows: a flat list of ninety
    rows hides that they are three problems, and a triage tool that buries the
    shape of the failure is one nobody uses twice.

    Dead letters that a `foreach … partial` accepted as gaps are grouped
    separately (`accepted_gap=True`) so they are still listed but never make
    the check fail.
    """
    now = now_ms or int(time.time() * 1000)
    buckets: dict[tuple[str, bool], list[dict]] = defaultdict(list)
    cache: dict = {}
    for t in db.tasks.find({"state": "dead_letter"}):
        accepted = is_accepted_gap(db, t.get("step_id"), cache)
        buckets[(str(t.get("name") or "(unnamed)"), accepted)].append(t)

    groups: list[DeadLetterGroup] = []
    for (name, accepted), tasks in buckets.items():
        ages = [(now - (t.get("created") or now)) / 3600000.0 for t in tasks]
        errs: list[str] = []
        for t in tasks:
            e = _error_text(t)
            if e and e not in errs:
                errs.append(e)
        groups.append(
            DeadLetterGroup(
                name=name,
                count=len(tasks),
                oldest_hours=max(ages) if ages else 0.0,
                newest_hours=min(ages) if ages else 0.0,
                errors=errs[:3],
                uuids=[str(t.get("uuid")) for t in tasks],
                accepted_gap=accepted,
            )
        )
    groups.sort(key=lambda g: (g.accepted_gap, -g.oldest_hours))
    return groups


def drop(db, uuids: list[str], reason: str, *, now_ms: int | None = None) -> int:
    """Retire dead letters that can never succeed. Returns how many were closed.

    Without this the check stays red forever on things like a typo'd region or
    a file in a scratch directory that was deleted weeks ago. A permanently red
    check is indistinguishable from a broken one and gets ignored — which is
    the failure this tool exists to prevent, reintroduced by the tool itself.

    Marks ``cancelled`` rather than deleting, and records WHY and WHEN in the
    task. A dropped task is evidence about what this deployment tried and
    abandoned; deleting it would erase the only record that the work was ever
    attempted.
    """
    if not uuids:
        return 0
    now = now_ms or int(time.time() * 1000)
    res = db.tasks.update_many(
        {"uuid": {"$in": list(uuids)}, "state": "dead_letter"},
        {
            "$set": {
                "state": "cancelled",
                "updated": now,
                "dropped_reason": reason,
                "dropped_at": now,
            }
        },
    )
    return int(res.modified_count)


def retry(db, uuids: list[str], *, now_ms: int | None = None) -> int:
    """Re-enqueue specific dead letters. Returns how many were reset.

    Resets ``retry_count`` as well as state: leaving it at the exhausted value
    would make the task dead-letter again on its first hiccup, which looks like
    "the retry did not work" rather than "it was never given a budget".

    ``next_retry_after`` is cleared so a task does not sit in a cooldown window
    inherited from the failure that killed it.
    """
    if not uuids:
        return 0
    now = now_ms or int(time.time() * 1000)
    res = db.tasks.update_many(
        {"uuid": {"$in": list(uuids)}, "state": "dead_letter"},
        {
            "$set": {
                "state": "pending",
                "retry_count": 0,
                "next_retry_after": 0,
                "updated": now,
                "server_id": None,
            }
        },
    )
    return int(res.modified_count)
