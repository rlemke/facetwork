"""Repair check 1 is judged LAST, and dead-letter retry resumes the run.

Measured 2026-12-18 on a sports.publish.UpdateAll run: `repair-workflow` reopened
the runner (check 1) while its steps were still in Error, a live runner
evaluated the workflow in that window, saw the errored root and failed the run
again in the same second. Check 5 then reset the steps, all 209 tasks and 985
steps completed and the site was published, yet the run read `failed` for
good, because nothing overwrites a failed runner.

`fw maint dead-letters --retry` had the other half of the gap: it reset only the
TASK, so the task completed and its step, ancestors and run stayed Error/failed.
"""

from __future__ import annotations

import time

import pytest

try:
    import mongomock

    MONGOMOCK_AVAILABLE = True
except ImportError:
    MONGOMOCK_AVAILABLE = False

pytestmark = pytest.mark.skipif(not MONGOMOCK_AVAILABLE, reason="mongomock not installed")

WF = "wf-reopen"
RUNNER = "runner-reopen"
ERROR = "state.statement.Error"
COMPLETE = "state.statement.Complete"


@pytest.fixture
def store():
    from facetwork.runtime.mongo_store import MongoStore

    s = MongoStore(database_name="afl_test_repair_reopen", client=mongomock.MongoClient())
    yield s
    s.drop_database()
    s.close()


def _now() -> int:
    return int(time.time() * 1000)


def _seed(store, *, runner_state, root, block, leaf, task, error="boom"):
    """A root workflow step -> andThen block -> one event step with one task."""
    now = _now() - 3_600_000
    store._db.runners.insert_one(
        {
            "uuid": RUNNER,
            "workflow_id": WF,
            "state": runner_state,
            "step_id": "root",
            "workflow": {
                "uuid": WF,
                "name": "sports.publish.UpdateAll",
                "namespace_id": "cli",
                "facet_id": WF,
                "flow_id": "f",
                "starting_step": "",
                "version": "1.0",
                "metadata": None,
                "documentation": None,
                "date": 0,
            },
            "start_time": now,
            "end_time": now + 1000,
        }
    )
    base = {"workflow_id": WF, "last_modified": now, "start_time": now}
    store._db.steps.insert_many(
        [
            {
                **base,
                "uuid": "root",
                "state": root,
                "object_type": "Workflow",
                "facet_name": "sports.publish.UpdateAll",
                "statement_name": "UpdateAll",
            },
            {
                **base,
                "uuid": "block",
                "state": block,
                "object_type": "AndThen",
                "container_id": "root",
                "block_id": None,
                "statement_name": "block",
            },
            {
                **base,
                "uuid": "leaf",
                "state": leaf,
                "object_type": "VariableAssignment",
                "container_id": "root",
                "block_id": "block",
                "facet_name": "fw.http.Fetch",
                "statement_name": "fetch",
            },
        ]
    )
    store._db.tasks.insert_one(
        {
            "uuid": "task-1",
            "workflow_id": WF,
            "step_id": "leaf",
            "runner_id": RUNNER,
            "flow_id": "f",
            "name": "fw.http.Fetch",
            "state": task,
            "error": error,
            "retry_count": 5,
            "next_retry_after": now + 10_000_000,
            "created": now,
        }
    )


def _state(store, coll, uuid):
    return store._db[coll].find_one({"uuid": uuid})["state"]


def _watch_reopen(store, monkeypatch):
    """Record every step's state at the moment a runner is reopened."""
    seen: list[dict] = []
    orig = store._reopen_runners

    def spy(workflow_id, now):
        seen.append(
            {d["uuid"]: d["state"] for d in store._db.steps.find({"workflow_id": workflow_id})}
        )
        return orig(workflow_id, now)

    monkeypatch.setattr(store, "_reopen_runners", spy)
    return seen


def test_repair_reopens_the_runner_only_after_the_steps_are_reset(store, monkeypatch):
    _seed(store, runner_state="failed", root=ERROR, block=ERROR, leaf=ERROR, task="dead_letter")
    seen = _watch_reopen(store, monkeypatch)

    result = store.repair_workflow(RUNNER)

    assert result["runner_reset"] is True
    assert _state(store, "runners", RUNNER) == "running"
    assert _state(store, "tasks", "task-1") == "pending"
    # The race: at the instant the runner went back to running, a live
    # evaluator must not be able to see an errored step.
    assert len(seen) == 1
    assert ERROR not in seen[0].values(), seen[0]


def test_dry_run_reports_the_reopen_without_doing_it(store):
    _seed(store, runner_state="failed", root=ERROR, block=ERROR, leaf=ERROR, task="dead_letter")
    result = store.repair_workflow(RUNNER, dry_run=True)
    assert result["runner_reset"] is True
    assert _state(store, "runners", RUNNER) == "failed"
    assert _state(store, "tasks", "task-1") == "dead_letter"


def test_failed_runner_whose_workflow_completed_is_marked_completed(store):
    """The aftermath of the race: everything done, root Complete, run 'failed'."""
    _seed(
        store, runner_state="failed", root=COMPLETE, block=COMPLETE, leaf=COMPLETE, task="completed"
    )
    dry = store.repair_workflow(RUNNER, dry_run=True)
    assert dry["runner_stale_failed_completed"] is True
    assert _state(store, "runners", RUNNER) == "failed"

    result = store.repair_workflow(RUNNER)
    assert result["runner_stale_failed_completed"] is True
    assert result["runner_reset"] is False
    assert _state(store, "runners", RUNNER) == "completed"


def test_a_genuinely_failed_run_stays_failed(store):
    """Root in Error, a permanent (non-transient) failure, nothing to re-queue."""
    _seed(
        store,
        runner_state="failed",
        root=ERROR,
        block=ERROR,
        leaf=ERROR,
        task="failed",
        error="ValueError: region 'atlantis' does not exist",
    )
    result = store.repair_workflow(RUNNER)
    assert result["runner_reset"] is False
    assert result["runner_stale_failed_completed"] is False
    assert _state(store, "runners", RUNNER) == "failed"


def test_retry_dead_letters_resets_task_step_and_reopens_the_run(store, monkeypatch):
    _seed(store, runner_state="failed", root=ERROR, block=ERROR, leaf=ERROR, task="dead_letter")
    seen = _watch_reopen(store, monkeypatch)

    out = store.retry_dead_letters(["task-1", "not-a-task"])

    assert out == {"tasks": 1, "workflows": 1, "runners_reopened": 1}
    task = store._db.tasks.find_one({"uuid": "task-1"})
    assert task["state"] == "pending"
    assert task["retry_count"] == 0
    assert task["next_retry_after"] == 0
    assert _state(store, "steps", "leaf") != ERROR
    assert _state(store, "runners", RUNNER) == "running"
    assert ERROR not in seen[0].values(), seen[0]


def test_retry_dead_letters_ignores_tasks_that_are_not_dead(store):
    _seed(
        store, runner_state="failed", root=COMPLETE, block=COMPLETE, leaf=COMPLETE, task="completed"
    )
    out = store.retry_dead_letters(["task-1"])
    assert out == {"tasks": 0, "workflows": 0, "runners_reopened": 0}
    assert _state(store, "runners", RUNNER) == "failed"
