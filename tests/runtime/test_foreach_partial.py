"""`foreach … partial into NAME [max N]` — a fan-out that finishes with gaps.

Without `partial`, one failed iteration fails the whole foreach and the `+=`
aggregate of every iteration that worked is thrown away. With it:

* a failed iteration becomes a record `{index, item, step, facet, error}` in
  the declared return NAME, in iteration order;
* the `+=` aggregate holds exactly the iterations that worked;
* every iteration failing still fails (a dead source must not go green with
  an empty result), and `max N` fails past N missing;
* NAME is always set, to [] when nothing is missing.
"""

from __future__ import annotations

import pytest

from facetwork import emit_dict, parse
from facetwork.ast_utils import find_workflow
from facetwork.runtime import Evaluator, ExecutionStatus, Telemetry
from facetwork.runtime.memory_store import MemoryStore
from facetwork.runtime.types import ObjectType

SOURCE = """
namespace demo.gaps {
    event facet Build(k: String) => (out: String)

    workflow Fan(ks: Json) => (built: Json, missing: Json)
        andThen foreach k in $.ks partial into missing {
            b = Build(k = $.k)
            yield Fan(built += b.out)
        }

    workflow Capped(ks: Json) => (built: Json, missing: Json)
        andThen foreach k in $.ks limit 2 partial into missing max 1 {
            b = Build(k = $.k)
            yield Capped(built += b.out)
        }

    event facet List(n: Long) => (ks: Json)

    // Step-body form: the foreach belongs to step `l`, NAME to StepBody.
    workflow StepBody(n: Long) => (built: Json, missing: Json) andThen {
        l = List(n = $.n) andThen foreach k in $.ks partial into missing {
            b = Build(k = $.k)
            yield StepBody(built += b.out)
        }
    }

    // A called facet with its own partial: its records are its own.
    facet Inner(ks: Json) => (built: Json, missing: Json)
        andThen foreach k in $.ks partial into missing {
            b = Build(k = $.k)
            yield Inner(built += b.out)
        }

    workflow Outer(ks: Json) => (built: Json, missing: Json, inner_missing: Json) andThen {
        i = Inner(ks = $.ks)
        yield Outer(built = i.built, missing = [], inner_missing = i.missing)
    }

    workflow Strict(ks: Json) => (built: Json)
        andThen foreach k in $.ks {
            b = Build(k = $.k)
            yield Strict(built += b.out)
        }
}
"""


@pytest.fixture
def store():
    return MemoryStore()


@pytest.fixture
def evaluator(store):
    return Evaluator(persistence=store, telemetry=Telemetry(enabled=False))


@pytest.fixture(scope="module")
def program():
    return emit_dict(parse(SOURCE))


def _run(evaluator, store, program, name, ks, fail):
    """Run workflow *name*, failing the Build of every key in *fail*.

    A capped fan-out materializes its window a few iterations at a time, so
    keep answering whatever Build steps are waiting until the run settles.
    """
    wf = find_workflow(program, f"demo.gaps.{name}")
    inputs = {"n": len(ks)} if name == "StepBody" else {"ks": ks}
    result = evaluator.execute(wf, inputs=inputs, program_ast=program)
    answered: set[str] = set()
    for _ in range(50):
        if result.status != ExecutionStatus.PAUSED:
            return result
        waiting = [
            s
            for s in store.get_all_steps()
            if s.facet_name.endswith(("Build", "List"))
            and not s.is_terminal
            and str(s.id) not in answered
        ]
        assert waiting, "paused with nothing to answer"
        for s in waiting:
            answered.add(str(s.id))
            if s.facet_name.endswith("List"):
                answered.add(str(s.id))
                evaluator.continue_step(str(s.id), {"ks": ks})
                continue
            k = s.get_attribute("k")
            if k in fail:
                evaluator.fail_step(str(s.id), f"no data for {k}")
            else:
                evaluator.continue_step(str(s.id), {"out": f"{k}.html"})
        result = evaluator.resume(result.workflow_id, wf, program, inputs)
    raise AssertionError("run did not settle")


def _errors(store):
    """Every step error in the run: the foreach block's own message is there,
    while the run-level error names whichever errored block came first."""
    return " | ".join(str(s.transition.error) for s in store.get_all_steps() if s.is_error)


def test_failed_iterations_become_records_and_the_rest_aggregate(evaluator, store, program):
    r = _run(evaluator, store, program, "Fan", ["a", "b", "c", "d"], fail={"b", "d"})
    assert r.status == ExecutionStatus.COMPLETED, r
    assert r.outputs["built"] == ["a.html", "c.html"]
    missing = r.outputs["missing"]
    assert [m["index"] for m in missing] == [1, 3]
    assert [m["item"] for m in missing] == ["b", "d"]
    assert missing[0]["step"] == "b"
    assert missing[0]["facet"].endswith("Build")
    assert "no data for b" in missing[0]["error"]


def test_nothing_missing_sets_an_empty_list(evaluator, store, program):
    r = _run(evaluator, store, program, "Fan", ["a", "b"], fail=set())
    assert r.status == ExecutionStatus.COMPLETED
    assert r.outputs["built"] == ["a.html", "b.html"]
    assert r.outputs["missing"] == []


def test_an_empty_collection_sets_an_empty_list(evaluator, store, program):
    r = _run(evaluator, store, program, "Fan", [], fail=set())
    assert r.status == ExecutionStatus.COMPLETED, r
    assert r.outputs["missing"] == []


def test_every_iteration_failing_still_fails(evaluator, store, program):
    """A dead source must not produce a green run with an empty result."""
    r = _run(evaluator, store, program, "Fan", ["a", "b"], fail={"a", "b"})
    assert r.status == ExecutionStatus.ERROR
    assert "all 2 iteration(s) failed" in _errors(store)


def test_max_allows_up_to_n_missing(evaluator, store, program):
    r = _run(evaluator, store, program, "Capped", ["a", "b", "c", "d", "e"], fail={"c"})
    assert r.status == ExecutionStatus.COMPLETED, r
    assert r.outputs["built"] == ["a.html", "b.html", "d.html", "e.html"]
    assert [m["item"] for m in r.outputs["missing"]] == ["c"]


def test_more_than_max_missing_fails(evaluator, store, program):
    r = _run(evaluator, store, program, "Capped", ["a", "b", "c", "d", "e"], fail={"b", "d"})
    assert r.status == ExecutionStatus.ERROR
    assert "2 of 5 iteration(s) failed, more than the 1 allowed" in _errors(store)


def test_without_partial_one_failure_still_fails_the_fan_out(evaluator, store, program):
    r = _run(evaluator, store, program, "Strict", ["a", "b", "c"], fail={"b"})
    assert r.status == ExecutionStatus.ERROR
    assert "Foreach block has 1 errored sub-block(s)" in _errors(store)


def test_the_partial_block_writes_a_step_log(evaluator, store, program):
    _run(evaluator, store, program, "Fan", ["a", "b", "c"], fail={"c"})
    blocks = [
        s
        for s in store.get_all_steps()
        if s.object_type == ObjectType.AND_THEN and s.foreach_var is None and s.is_complete
    ]
    logs = [e for b in blocks for e in store.get_step_logs_by_step(str(b.id))]
    assert any("1 of 3 iteration(s) missing" in e.message for e in logs)


def test_step_body_foreach_records_on_the_declaring_facet(evaluator, store, program):
    r = _run(evaluator, store, program, "StepBody", ["a", "b", "c"], fail={"a"})
    assert r.status == ExecutionStatus.COMPLETED, r
    assert r.outputs["built"] == ["b.html", "c.html"]
    assert [m["item"] for m in r.outputs["missing"]] == ["a"]
    # ...and not on the step that owns the block.
    lst = next(s for s in store.get_all_steps() if s.facet_name.endswith("List"))
    assert "missing" not in lst.attributes.returns


def test_a_called_facets_records_stay_with_it(evaluator, store, program):
    r = _run(evaluator, store, program, "Outer", ["a", "b", "c"], fail={"b"})
    assert r.status == ExecutionStatus.COMPLETED, r
    assert r.outputs["missing"] == []
    assert [m["item"] for m in r.outputs["inner_missing"]] == ["b"]
    assert r.outputs["built"] == ["a.html", "c.html"]


def test_rerun_from_here_fills_the_gap_and_rebuilds_the_aggregate(evaluator, store, program):
    """Re-run From Here resets the completed ancestors, so the foreach and the
    capture run again: the gap leaves `missing`, and `built` is rebuilt in
    iteration order rather than appended to (it used to become a, c, a, c, b)."""
    r = _run(evaluator, store, program, "Fan", ["a", "b", "c"], fail={"b"})
    assert r.outputs["built"] == ["a.html", "c.html"]
    bad = next(s for s in store.get_all_steps() if s.facet_name.endswith("Build") and s.is_error)
    evaluator.rerun_step(str(bad.id))
    evaluator.continue_step(str(bad.id), {"out": "b.html"})
    wf = find_workflow(program, "demo.gaps.Fan")
    out = evaluator.resume(r.workflow_id, wf, program, {"ks": ["a", "b", "c"]})
    for _ in range(10):  # the reset ancestors cascade over a few passes
        if out.status != ExecutionStatus.PAUSED:
            break
        out = evaluator.resume(r.workflow_id, wf, program, {"ks": ["a", "b", "c"]})
    assert out.status == ExecutionStatus.COMPLETED, out
    assert out.outputs["built"] == ["a.html", "b.html", "c.html"]
    assert out.outputs["missing"] == []


def test_run_completes_when_a_permanent_failure_was_its_last_work():
    """Found live: the last task of a partial fan-out failed PERMANENTLY. The
    runner failed the step first (which completed the workflow) and saved the
    task as dead-lettered after, so the all-tasks-terminal guard saw it still
    running and left the run "running" until the slow finalisation pass. A run
    that FAILS skips that guard, which is why nothing hit this before `partial`
    let a run complete with a failed task."""
    mongomock = pytest.importorskip("mongomock")
    from facetwork.runtime.agent import ToolRegistry
    from facetwork.runtime.entities import (
        RunnerDefinition,
        RunnerState,
        TaskState,
        WorkflowDefinition,
    )
    from facetwork.runtime.errors import PermanentError
    from facetwork.runtime.mongo_store import MongoStore
    from facetwork.runtime.runner import RunnerConfig, RunnerService

    store = MongoStore(database_name="fw_test_partial", client=mongomock.MongoClient())
    evaluator = Evaluator(persistence=store, telemetry=Telemetry(enabled=False))
    program = emit_dict(parse(SOURCE))
    wf = find_workflow(program, "demo.gaps.Fan")
    result = evaluator.execute(wf, inputs={"ks": ["a", "b"]}, program_ast=program)
    assert result.status == ExecutionStatus.PAUSED
    store.save_runner(
        RunnerDefinition(
            uuid="r-partial",
            workflow_id=result.workflow_id,
            workflow=WorkflowDefinition(
                uuid=result.workflow_id,
                name="Fan",
                namespace_id="demo.gaps",
                facet_id="f",
                flow_id="flow",
                starting_step="s",
                version="1.0",
            ),
            state=RunnerState.RUNNING,
            start_time=1,
        )
    )

    def build(payload):
        if payload["k"] == "b":
            raise PermanentError("no data for b")
        return {"out": payload["k"] + ".html"}

    registry = ToolRegistry()
    registry.register("demo.gaps.Build", build)
    svc = RunnerService(store, evaluator, RunnerConfig(), registry)
    svc.cache_workflow_ast(result.workflow_id, wf)

    # The race, made deterministic: another runner processes the continuation
    # that fail_step queues, completes the workflow and tries to finish the run
    # BEFORE this runner has saved the task as dead-lettered. Its guard sees the
    # task still running and declines.
    real_fail_step = evaluator.fail_step

    def fail_then_complete_elsewhere(step_id, msg="", **kw):
        real_fail_step(step_id, msg, **kw)
        out = evaluator.resume(result.workflow_id, wf, program, {"ks": ["a", "b"]})
        assert out.status == ExecutionStatus.COMPLETED
        svc._update_runner_terminal_state(result.workflow_id, out.status)
        assert store.get_runner("r-partial").state == RunnerState.RUNNING  # declined

    evaluator.fail_step = fail_then_complete_elsewhere

    tasks = sorted(
        (t for t in store.get_tasks_by_workflow(result.workflow_id) if t.name.endswith("Build")),
        key=lambda t: store.get_step(t.step_id).get_attribute("k"),
    )
    assert len(tasks) == 2
    for t in tasks:  # "a" succeeds, then "b" fails last
        t.state = TaskState.RUNNING
        t.server_id = svc._server_id
        store.save_task(t)
        svc._process_event_task(t)

    assert store.get_task(tasks[1].uuid).state == TaskState.DEAD_LETTER
    assert store.get_runner("r-partial").state == RunnerState.COMPLETED


# --- dead letters a partial fan-out accepted ---------------------------------


def _mongo_run(name, ks, fail):
    """Run on a MongoStore over mongomock, so dead_letters reads real step docs."""
    mongomock = pytest.importorskip("mongomock")
    from facetwork.runtime.mongo_store import MongoStore

    store = MongoStore(database_name="fw_test_gaps", client=mongomock.MongoClient())
    # _run walks every step; MemoryStore has that helper, MongoStore does not.
    store.get_all_steps = lambda: [store._doc_to_step(d) for d in store._db.steps.find()]
    evaluator = Evaluator(persistence=store, telemetry=Telemetry(enabled=False))
    program = emit_dict(parse(SOURCE))
    result = _run(evaluator, store, program, name, ks, fail)
    return store, evaluator, program, result


def _dead_letter_for_failed_build(store, hours_ago=48):
    """Insert the dead-lettered task a runner would have left behind."""
    import time

    bad = next(s for s in store.get_all_steps() if s.facet_name.endswith("Build") and s.is_error)
    now = int(time.time() * 1000)
    store._db.tasks.insert_one(
        {
            "uuid": f"t-{bad.id}",
            "name": bad.facet_name,
            "state": "dead_letter",
            "step_id": str(bad.id),
            "created": now - hours_ago * 3600000,
            "error": {"message": "no data"},
        }
    )
    return bad


def test_a_gap_the_partial_foreach_recorded_is_not_a_forgotten_dead_letter():
    """The workflow already wrote this failure into `missing`. Alarming on it
    as well made every partial run fail selfcheck a day later."""
    from facetwork.runtime.dead_letters import collect, partial_gaps

    store, _, _, r = _mongo_run("Fan", ["a", "b", "c"], fail={"b"})
    assert r.status == ExecutionStatus.COMPLETED
    _dead_letter_for_failed_build(store)
    groups = collect(store._db)
    assert len(groups) == 1
    assert groups[0].accepted_gap is True
    assert groups[0].forgotten is False, "listed, never alarmed"

    gaps = partial_gaps(store._db, r.workflow_id)
    assert [g["missing"] for g in gaps] == [1]
    assert gaps[0]["into"] == "missing"


def test_a_failure_without_partial_is_still_a_dead_letter():
    from facetwork.runtime.dead_letters import collect

    store, _, _, r = _mongo_run("Strict", ["a", "b"], fail={"b"})
    assert r.status != ExecutionStatus.COMPLETED
    _dead_letter_for_failed_build(store)
    g = collect(store._db)[0]
    assert g.accepted_gap is False
    assert g.forgotten is True


def test_a_rerun_un_accepts_the_gap():
    """Re-run From Here resets the foreach block, so until it completes again
    nothing has accepted the failure: derived from the steps, never stamped."""
    from facetwork.runtime.dead_letters import collect

    store, evaluator, _, _ = _mongo_run("Fan", ["a", "b", "c"], fail={"b"})
    bad = _dead_letter_for_failed_build(store)
    evaluator.rerun_step(str(bad.id))
    assert collect(store._db)[0].accepted_gap is False
