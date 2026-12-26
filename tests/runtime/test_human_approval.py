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

"""fw.human.Approve: a pending task nobody claims, decided by a person.

The properties pinned here are the ones the design rests on
(docs/architecture/ffl-human-approval.md):

- the decision is a FENCE on the task: two deciders, one winner;
- a rejection is a VALUE the workflow branches on, not an error;
- a crash between the decision and its resume heals (replay is idempotent,
  and the stuck-step sweep replays instead of reopening the approval);
- timeouts use the same fence; "fail" errors the step;
- nothing claims the task, and the built-in FFL drift check still bites.
"""

from __future__ import annotations

import pytest

from facetwork import emit_dict, parse
from facetwork.ast_utils import find_workflow
from facetwork.runtime import Evaluator, ExecutionStatus, StepState, Telemetry, approvals
from facetwork.runtime.agent import ToolRegistry
from facetwork.runtime.runner import RunnerConfig, RunnerService

try:
    import mongomock

    MONGOMOCK = True
except ImportError:  # pragma: no cover
    MONGOMOCK = False

pytestmark = pytest.mark.skipif(not MONGOMOCK, reason="mongomock required")

SOURCE = """
namespace demo.gate {
    use fw.human

    workflow Ship(what: String = "site") => (shipped: Boolean, by: String, note: String) andThen {
        gate = fw.human.Approve(subject = "Ship it", payload = $.what, approvers = ["boss@example.org", "release"])
        yield Ship(shipped = gate.approved, by = gate.decided_by, note = gate.comment)
    }

    workflow Branch() => (outcome: String) andThen {
        gate = fw.human.Approve(subject = "Branch on it") andThen when {
            case $.approved => {
                yield Branch(outcome = "went ahead")
            }
            case _ => {
                yield Branch(outcome = "held back")
            }
        }
    }

    workflow Timed(mode: String = "reject") => (approved: Boolean, by: String) andThen {
        gate = fw.human.Approve(subject = "Answer soon", timeout_hours = 1, on_timeout = $.mode)
        yield Timed(approved = gate.approved, by = gate.decided_by)
    }
}
"""


@pytest.fixture
def store():
    from facetwork.runtime.mongo_store import MongoStore

    return MongoStore(database_name="fw_test_approvals", client=mongomock.MongoClient())


@pytest.fixture
def evaluator(store):
    return Evaluator(persistence=store, telemetry=Telemetry(enabled=False))


@pytest.fixture
def program():
    return emit_dict(parse(SOURCE))


def _now():
    import time

    return int(time.time() * 1000) + 1


def _start(evaluator, program, name, inputs=None):
    wf = find_workflow(program, f"demo.gate.{name}") or find_workflow(program, name)
    assert wf is not None
    result = evaluator.execute(wf, inputs=inputs or {}, program_ast=program)
    assert result.status == ExecutionStatus.PAUSED
    return wf, result


def _svc(store, evaluator, wf, result):
    # Resumes ride the approval task's list ("fw"), which every runner polls
    # because every runner registers the built-in fw.* handlers.
    svc = RunnerService(store, evaluator, RunnerConfig(task_list="fw"), ToolRegistry())
    svc.cache_workflow_ast(result.workflow_id, wf)
    return svc


def _finish(evaluator, wf, program, result, inputs=None):
    out = evaluator.resume(result.workflow_id, wf, program, inputs or {})
    assert out.status == ExecutionStatus.COMPLETED, out
    return out.outputs


class TestDecide:
    def test_pending_approval_is_listed_with_its_params(self, store, evaluator, program):
        _start(evaluator, program, "Ship", {"what": "the NFL site"})
        [a] = approvals.list_pending(store)
        assert a.subject == "Ship it"
        assert a.payload == "the NFL site"
        assert a.approvers == ["boss@example.org", "release"]
        assert a.pending and a.decision is None

    def test_approve_flows_into_the_workflow(self, store, evaluator, program):
        wf, result = _start(evaluator, program, "Ship")
        svc = _svc(store, evaluator, wf, result)
        [a] = approvals.list_pending(store)
        approvals.decide(
            store, a.task_id, approved=True, decided_by="boss@example.org", comment="go"
        )
        assert svc.run_once() == 1  # the fw:resume
        out = _finish(evaluator, wf, program, result)
        assert out == {"shipped": True, "by": "boss@example.org", "note": "go"}
        assert approvals.list_pending(store) == []
        [d] = approvals.list_decided(store)
        assert d.decision["approved"] is True and d.decision["source"] == "dashboard"

    def test_rejection_is_a_value_and_when_branches_on_it(self, store, evaluator, program):
        wf, result = _start(evaluator, program, "Branch")
        svc = _svc(store, evaluator, wf, result)
        [a] = approvals.list_pending(store)
        approvals.decide(store, a.task_id, approved=False, decided_by="x@example.org")
        svc.run_once()
        assert _finish(evaluator, wf, program, result) == {"outcome": "held back"}

    def test_run_completes_when_the_resume_was_its_last_work(self, store, evaluator, program):
        # Found live: the "not approved" branch writes nothing, so the fw:resume
        # is the workflow's last task. The resume finished the workflow while
        # that task was still running, the all-tasks-terminal guard declined,
        # and the run read "running" until the periodic finalisation pass.
        from facetwork.runtime.entities import (
            RunnerDefinition,
            RunnerState,
            WorkflowDefinition,
        )

        wf, result = _start(evaluator, program, "Branch")
        store.save_runner(
            RunnerDefinition(
                uuid="r-gate",
                workflow_id=result.workflow_id,
                workflow=WorkflowDefinition(
                    uuid=result.workflow_id,
                    name="Branch",
                    namespace_id="demo.gate",
                    facet_id="f",
                    flow_id="flow",
                    starting_step="s",
                    version="1.0",
                ),
                state=RunnerState.RUNNING,
                start_time=1,
            )
        )
        svc = _svc(store, evaluator, wf, result)
        [a] = approvals.list_pending(store)
        approvals.decide(store, a.task_id, approved=False, decided_by="x@example.org")
        assert svc.run_once() == 1
        assert store.get_runner("r-gate").state == RunnerState.COMPLETED

    def test_second_decider_loses_and_learns_who_won(self, store, evaluator, program):
        _start(evaluator, program, "Branch")
        [a] = approvals.list_pending(store)
        approvals.decide(store, a.task_id, approved=True, decided_by="first@example.org")
        with pytest.raises(approvals.AlreadyDecided) as exc:
            approvals.decide(store, a.task_id, approved=False, decided_by="second@example.org")
        assert exc.value.decision["decided_by"] == "first@example.org"
        assert "approved by first@example.org" in str(exc.value)

    def test_fence_admits_exactly_one(self, store, evaluator, program):
        _start(evaluator, program, "Branch")
        [a] = approvals.list_pending(store)
        decision = {"approved": True, "decided_by": "a", "decided_at": 1, "comment": ""}
        wins = [
            store.decide_pending_task(
                a.task_id,
                approvals.APPROVE_FACET,
                state="completed",
                data_key=approvals.DECISION_KEY,
                value={**decision, "decided_by": who},
                now_ms=1,
            )
            for who in ("a", "b", "c")
        ]
        assert wins == [True, False, False]

    def test_approvers_narrow_who_may_decide(self, store, evaluator, program):
        _start(evaluator, program, "Ship")
        [a] = approvals.list_pending(store)
        with pytest.raises(approvals.NotAllowed):
            approvals.decide(store, a.task_id, approved=True, decided_by="intern@example.org")
        # a member of a named team may
        approvals.decide(
            store, a.task_id, approved=True, decided_by="dev@example.org", teams=["release"]
        )

    def test_may_decide_is_case_insensitive_and_empty_means_anyone(self):
        assert approvals.may_decide([], "anyone@example.org")
        assert approvals.may_decide(["Boss@Example.org"], "boss@example.org")
        assert not approvals.may_decide(["boss@example.org"], "x@example.org", ["ops"])


class TestCrashRecovery:
    def test_replay_after_a_crash_before_the_resume(self, store, evaluator, program):
        wf, result = _start(evaluator, program, "Ship")
        svc = _svc(store, evaluator, wf, result)
        [a] = approvals.list_pending(store)
        # The fence happened; the process died before writing returns/resume.
        store.decide_pending_task(
            a.task_id,
            approvals.APPROVE_FACET,
            state="completed",
            data_key=approvals.DECISION_KEY,
            value={
                "approved": True,
                "decided_by": "boss@example.org",
                "decided_at": _now(),
                "comment": "",
            },
            now_ms=_now(),
        )
        step = store.get_step(a.step_id)
        assert step.state == StepState.EVENT_TRANSMIT
        assert not store.has_active_task_for_step(step.id)  # the sweep WOULD recreate it

        # The stuck-step sweep replays instead of opening a second approval.
        svc._sweep_workflow_steps(result.workflow_id)
        assert approvals.list_pending(store) == []
        assert svc.run_once() == 1
        assert _finish(evaluator, wf, program, result)["shipped"] is True

    def test_a_reset_step_gets_a_fresh_approval_not_the_old_answer(self, store, evaluator, program):
        wf, result = _start(evaluator, program, "Ship")
        svc = _svc(store, evaluator, wf, result)
        [a] = approvals.list_pending(store)
        store.decide_pending_task(
            a.task_id,
            approvals.APPROVE_FACET,
            state="completed",
            data_key=approvals.DECISION_KEY,
            value={"approved": True, "decided_by": "b", "decided_at": 5, "comment": ""},
            now_ms=5,
        )
        # Someone resets the step after that decision (Retry / Re-run From Here):
        step = store.get_step(a.step_id)
        # ... some time after the step was stored (the sweep leaves a step
        # stored within _SWEEP_LEAF_GRACE_MS alone; this one is minutes old).
        step.start_time = 5
        store.save_step(step)  # stamps last_modified = now >> decided_at 5
        svc._sweep_workflow_steps(result.workflow_id)
        [fresh] = approvals.list_pending(store)
        assert fresh.task_id != a.task_id

    def test_replay_is_idempotent(self, store, evaluator, program):
        _start(evaluator, program, "Ship")
        [a] = approvals.list_pending(store)
        approvals.decide(store, a.task_id, approved=True, decided_by="boss@example.org")
        assert approvals.replay(store, a.task_id) == "applied"  # resume already queued
        resumes = [t for t in store.get_tasks_by_step(a.step_id) if t.name.startswith("fw:resume")]
        assert len(resumes) == 1

    def test_repair_workflow_replays_a_stranded_decision(self, store, evaluator, program):
        from facetwork.runtime.workflow_repair import _replay_decided_approvals

        _wf, result = _start(evaluator, program, "Ship")
        [a] = approvals.list_pending(store)
        store.decide_pending_task(
            a.task_id,
            approvals.APPROVE_FACET,
            state="completed",
            data_key=approvals.DECISION_KEY,
            value={"approved": False, "decided_by": "b", "decided_at": _now(), "comment": ""},
            now_ms=_now(),
        )
        assert _replay_decided_approvals(store, result.workflow_id, "", dry_run=True) == 1
        assert _replay_decided_approvals(store, result.workflow_id, "", dry_run=False) == 1
        assert _replay_decided_approvals(store, result.workflow_id, "", dry_run=False) == 0


class TestTimeouts:
    def test_not_yet_due_is_left_alone(self, store, evaluator, program):
        _start(evaluator, program, "Timed")
        assert approvals.decide_timeouts(store) == []

    def test_reject_on_timeout(self, store, evaluator, program):
        wf, result = _start(evaluator, program, "Timed")
        svc = _svc(store, evaluator, wf, result)
        [a] = approvals.list_pending(store)
        out = approvals.decide_timeouts(store, now_ms=a.created + 3_600_001)
        assert out == [(a.task_id, a.step_id, "rejected")]
        svc.run_once()
        got = _finish(evaluator, wf, program, result)
        assert got == {"approved": False, "by": approvals.TIMEOUT_DECIDER}

    def test_fail_on_timeout_errors_the_step(self, store, evaluator, program):
        wf, result = _start(evaluator, program, "Timed", {"mode": "fail"})
        svc = _svc(store, evaluator, wf, result)
        [a] = approvals.list_pending(store)
        assert approvals.decide_timeouts(store, now_ms=a.created + 3_600_001)[0][2] == "fail"
        svc._replay_decided_approval(result.workflow_id, a.step_id, task_id=a.task_id)
        assert StepState.is_error(store.get_step(a.step_id).state)
        assert store.get_task(a.task_id).state == "failed"

    def test_a_person_beats_a_late_timeout(self, store, evaluator, program):
        _start(evaluator, program, "Timed")
        [a] = approvals.list_pending(store)
        approvals.decide(store, a.task_id, approved=True, decided_by="me@example.org")
        assert approvals.decide_timeouts(store, now_ms=a.created + 9_999_999) == []


class TestNobodyClaimsIt:
    def test_human_ffl_is_declared_handler_less(self):
        from facetwork.handlers import _HANDLERLESS_FFL, builtin_facets, unaccounted_builtin_ffl

        assert "human.ffl" in _HANDLERLESS_FFL
        assert unaccounted_builtin_ffl() == []
        assert approvals.APPROVE_FACET not in builtin_facets()

    def test_a_forgotten_ffl_file_still_fails_registration(self, monkeypatch, tmp_path):
        import facetwork.handlers as h

        extra = tmp_path / "forgotten.ffl"
        extra.write_text("namespace fw.forgotten { event facet X() => (y: String) }")
        monkeypatch.setattr(
            "facetwork.builtin_ffl.builtin_ffl_paths",
            lambda: [str(extra)],
        )
        assert h.unaccounted_builtin_ffl() == ["forgotten.ffl"]
        with pytest.raises(RuntimeError, match="forgotten.ffl"):
            h.register_builtin_handlers(object())

    def test_a_runner_with_every_builtin_does_not_claim_it(self, store, evaluator, program):
        from facetwork.handlers import builtin_facets

        _start(evaluator, program, "Branch")
        task = store.claim_task(
            task_names=sorted(builtin_facets()), task_list=["fw", "default"], server_id="s1"
        )
        assert task is None
        assert len(approvals.list_pending(store)) == 1
