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

"""`with Colocate(group = "…")`: steps that must run where their files are.

The properties pinned here are the ones docs/architecture/ffl-colocate.md
rests on:

- the entry is placed freely but carries the group's largest literal floor;
- every later member is pinned to the scratch volume of the runner that
  completed the entry, and only runners on that volume can claim it;
- inside a `foreach` each iteration is its own group;
- a group member never runs inline (that would bypass the pin);
- a pin to a volume nobody has is re-run from the entry, at most N times,
  then the member fails with a named error;
- old runtimes cannot claim the work (the `colocate` AST feature).
"""

from __future__ import annotations

import os

import pytest

from facetwork import emit_dict, parse
from facetwork.ast_utils import find_workflow
from facetwork.runtime import Evaluator, ExecutionStatus, StepState, Telemetry, colocate
from facetwork.runtime.entities import ServerDefinition, TaskState
from facetwork.runtime.handler_context import HandlerContext
from facetwork.runtime.memory_store import MemoryStore

SOURCE = """
namespace colo {
    event facet Extract(region: String) => (out: String) with Requires(memory_gb = 8)
    event facet Publish(out: String) => (n: Long)
    event facet Report(region: String) => (ok: Boolean)

    workflow Tree(region: String) => (n: Long) andThen {
        extract = Extract(region = $.region) with Colocate(group = "tree") with Requires(scratch_gb = 50)
        pub = Publish(out = extract.out) with Colocate(group = "tree") with Requires(memory_gb = 12)
        rep = Report(region = $.region) with Colocate(group = "tree") after pub
        yield Tree(n = pub.n)
    }

    workflow Fan(regions: Json) => (n: Json)
        andThen foreach r in $.regions {
            extract = Extract(region = $.r) with Colocate(group = "tree")
            pub = Publish(out = extract.out) with Colocate(group = "tree")
            yield Fan(n += pub.n)
        }
}
"""

ALL = ["colo.Extract", "colo.Publish", "colo.Report"]
FEATURES = ["after", "colocate"]


@pytest.fixture(scope="module")
def program():
    return emit_dict(parse(SOURCE))


@pytest.fixture
def store():
    return MemoryStore()


@pytest.fixture
def evaluator(store):
    return Evaluator(persistence=store, telemetry=Telemetry(enabled=False))


def _server(store, sid, volume, handlers=None, ping=None):
    import time

    store.save_server(
        ServerDefinition(
            uuid=sid,
            server_group="g",
            service_name="runner",
            server_name=f"host-{sid}",
            resources={"memory_gb": 64, "scratch_gb": 500, f"scratchvol_{volume}": 1},
            handlers=list(handlers if handlers is not None else ALL),
            state="running",
            ping_time=ping if ping is not None else int(time.time() * 1000),
        )
    )


def _caps(volume):
    return {"memory_gb": 64, "scratch_gb": 500, f"scratchvol_{volume}": 1}


def _claim(store, sid, volume, names=ALL):
    return store.claim_task(
        list(names),
        task_list="colo",
        server_id=sid,
        known_features=FEATURES,
        resources=_caps(volume),
    )


def _pending(store, name):
    return [t for t in store.get_all_tasks() if t.name == name and t.state == "pending"]


def _start(evaluator, program, name, inputs):
    wf = find_workflow(program, f"colo.{name}")
    return wf, evaluator.execute(wf, inputs=inputs, program_ast=program)


def _finish(evaluator, store, task, result, wf, program, inputs):
    evaluator.continue_step(task.step_id, result)
    task.state = TaskState.COMPLETED
    store.save_task(task)
    return evaluator.resume(task.workflow_id, wf, program, inputs)


# -- placement ----------------------------------------------------------------


def test_the_entry_carries_the_largest_floor_of_the_group(evaluator, store, program):
    _start(evaluator, program, "Tree", {"region": "fr"})
    [entry] = _pending(store, "colo.Extract")
    # 8 (facet) and 12 (pub's call site) -> 12; scratch from its own call site.
    assert entry.requires == {"memory_gb": 12.0, "scratch_gb": 50.0}
    assert entry.data[colocate.DATA_KEY]["role"] == "entry"
    assert "colocate" in entry.required_features
    assert colocate.pinned_dimension(entry) is None


def test_members_are_pinned_to_the_volume_that_ran_the_entry(evaluator, store, program):
    _server(store, "a", "aaa")
    _server(store, "b", "bbb")
    inputs = {"region": "fr"}
    wf, _ = _start(evaluator, program, "Tree", inputs)
    entry = _claim(store, "a", "aaa")
    assert entry.name == "colo.Extract"
    _finish(evaluator, store, entry, {"out": "/scratch/fr"}, wf, program, inputs)

    [pub] = _pending(store, "colo.Publish")
    assert pub.requires == {"memory_gb": 12.0, "scratchvol_aaa": 1}
    info = pub.data[colocate.DATA_KEY]
    assert info["role"] == "member" and info["entry_task"] == entry.uuid
    assert info["generation"] == entry.attempt

    # The other volume cannot take it, whoever polls first.
    assert _claim(store, "b", "bbb", ["colo.Publish"]) is None
    got = _claim(store, "a", "aaa", ["colo.Publish"])
    assert got is not None and got.uuid == pub.uuid
    r = _finish(evaluator, store, got, {"n": 3}, wf, program, inputs)

    # `after pub` member: pinned the same way.
    [rep] = _pending(store, "colo.Report")
    assert "scratchvol_aaa" in rep.requires
    got = _claim(store, "a", "aaa", ["colo.Report"])
    r = _finish(evaluator, store, got, {"ok": True}, wf, program, inputs)
    assert r.status == ExecutionStatus.COMPLETED
    assert r.outputs["n"] == 3


def test_each_foreach_iteration_is_its_own_group(evaluator, store, program):
    _server(store, "a", "aaa")
    _server(store, "b", "bbb")
    inputs = {"regions": ["fr", "de"]}
    wf, _ = _start(evaluator, program, "Fan", inputs)
    e1 = _claim(store, "a", "aaa", ["colo.Extract"])
    e2 = _claim(store, "b", "bbb", ["colo.Extract"])
    _finish(evaluator, store, e1, {"out": "x1"}, wf, program, inputs)
    _finish(evaluator, store, e2, {"out": "x2"}, wf, program, inputs)
    pins = {
        t.data[colocate.DATA_KEY]["entry_task"]: colocate.pinned_dimension(t)
        for t in _pending(store, "colo.Publish")
    }
    assert pins == {e1.uuid: "scratchvol_aaa", e2.uuid: "scratchvol_bbb"}


def test_an_entry_with_no_known_volume_pins_to_nobody(evaluator, store, program):
    inputs = {"region": "fr"}
    wf, _ = _start(evaluator, program, "Tree", inputs)
    entry = _claim(store, "ghost", "zzz")  # no server record for "ghost"
    _finish(evaluator, store, entry, {"out": "x"}, wf, program, inputs)
    [pub] = _pending(store, "colo.Publish")
    assert colocate.pinned_dimension(pub) == colocate.UNBOUND_DIM


def test_a_member_never_runs_inline(store, program):
    class Dispatcher:
        calls: list = []

        def can_dispatch(self, name):
            return True

        def dispatch(self, name, payload):
            self.calls.append(name)
            return {"out": "x", "n": 1, "ok": True}

    d = Dispatcher()
    ev = Evaluator(persistence=store, telemetry=Telemetry(enabled=False))
    wf = find_workflow(program, "colo.Tree")
    r = ev.execute(wf, inputs={"region": "fr"}, program_ast=program, dispatcher=d)
    assert r.status == ExecutionStatus.PAUSED
    assert d.calls == []
    assert len(_pending(store, "colo.Extract")) == 1


# -- lost hosts ---------------------------------------------------------------


class _T:
    def __init__(self, requires, created=0, name="colo.Publish"):
        self.requires, self.created, self.name = requires, created, name


class _S:
    def __init__(self, volume, handlers=ALL):
        self.resources = {f"scratchvol_{volume}": 1}
        self.handlers = handlers


def test_classify():
    t = _T({"scratchvol_aaa": 1}, created=0)
    assert colocate.classify(t, [], now_ms=1_000, lost_after_ms=10_000) == "wait"  # too young
    assert colocate.classify(t, [], now_ms=20_000, lost_after_ms=10_000) == "lost"
    assert colocate.classify(t, [_S("bbb")], now_ms=20_000, lost_after_ms=10_000) == "lost"
    assert colocate.classify(t, [_S("aaa")], now_ms=20_000, lost_after_ms=10_000) == "wait"
    no = [_S("aaa", handlers=["other.Facet"])]
    assert colocate.classify(t, no, now_ms=20_000, lost_after_ms=10_000) == "no_handler"
    unknown = [_S("aaa", handlers=[])]  # cannot tell: never fail on a guess
    assert colocate.classify(t, unknown, now_ms=20_000, lost_after_ms=10_000) == "wait"


def _runner(store, evaluator):
    from facetwork.runtime.registry_runner import RegistryRunner, RegistryRunnerConfig

    return RegistryRunner(persistence=store, evaluator=evaluator, config=RegistryRunnerConfig())


def _lose_the_host(store, evaluator, program, inputs, with_ast=True):
    from facetwork.runtime.entities import RunnerDefinition, RunnerState, WorkflowDefinition

    _server(store, "a", "aaa")
    wf, started = _start(evaluator, program, "Tree", inputs)
    store.save_runner(
        RunnerDefinition(
            uuid="r-colo",
            workflow_id=started.workflow_id,
            workflow=WorkflowDefinition(
                uuid=started.workflow_id,
                name="Tree",
                namespace_id="colo",
                facet_id="f",
                flow_id="flow",
                starting_step="s",
                version="1.0",
            ),
            state=RunnerState.RUNNING,
            start_time=1,
            compiled_ast=program if with_ast else None,
        )
    )
    entry = _claim(store, "a", "aaa")
    _finish(evaluator, store, entry, {"out": "x"}, wf, program, inputs)
    store.get_server("a").state = "shutdown"  # the host is gone
    [pub] = _pending(store, "colo.Publish")
    return wf, entry, pub


def test_a_lost_host_reruns_the_group_from_its_entry(evaluator, store, program):
    inputs = {"region": "fr"}
    wf, entry, pub = _lose_the_host(store, evaluator, program, inputs)
    runner = _runner(store, evaluator)
    runner._colocate_act(pub, "lost", now=pub.created + 1)

    assert not [t for t in store.get_all_tasks() if t.name == "colo.Publish"]
    again = store.get_task(entry.uuid)
    assert again.state == "pending"
    assert again.data[colocate.DATA_KEY]["rebinds"] == 1
    assert store.get_step(entry.step_id).state == StepState.EVENT_TRANSMIT

    # It may now run anywhere, and the group follows it there.
    _server(store, "b", "bbb")
    e2 = _claim(store, "b", "bbb")
    assert e2.uuid == entry.uuid and e2.attempt == 2
    _finish(evaluator, store, e2, {"out": "y"}, wf, program, inputs)
    [pub2] = _pending(store, "colo.Publish")
    assert colocate.pinned_dimension(pub2) == "scratchvol_bbb"
    assert pub2.data[colocate.DATA_KEY]["generation"] == 2


def test_after_the_last_rerun_the_member_fails_with_a_named_error(
    evaluator, store, program, monkeypatch
):
    monkeypatch.setenv("FW_COLOCATE_MAX_REBINDS", "0")
    inputs = {"region": "fr"}
    _, _, pub = _lose_the_host(store, evaluator, program, inputs)
    _runner(store, evaluator)._colocate_act(pub, "lost", now=pub.created + 1)
    t = store.get_task(pub.uuid)
    assert t.state == TaskState.DEAD_LETTER
    assert "already re-run 0 time(s)" in t.error["message"]
    step = store.get_step(pub.step_id)
    assert step.is_error and "Colocate group 'tree'" in str(step.transition.error)


def test_a_volume_with_no_runner_for_the_facet_fails_at_once(evaluator, store, program):
    inputs = {"region": "fr"}
    _, _, pub = _lose_the_host(store, evaluator, program, inputs)
    _runner(store, evaluator)._colocate_act(pub, "no_handler", now=pub.created + 1)
    t = store.get_task(pub.uuid)
    assert t.state == TaskState.DEAD_LETTER
    assert "none of its runners serves colo.Publish" in t.error["message"]


def test_a_rerun_that_cannot_reset_the_member_fails_it_rather_than_hang(evaluator, store, program):
    inputs = {"region": "fr"}
    _, _, pub = _lose_the_host(store, evaluator, program, inputs, with_ast=False)
    _runner(store, evaluator)._colocate_act(pub, "lost", now=pub.created + 1)
    step = store.get_step(pub.step_id)
    assert step.is_error and "could not reset this step" in str(step.transition.error)


def test_two_sweepers_act_once(evaluator, store, program):
    inputs = {"region": "fr"}
    _, entry, pub = _lose_the_host(store, evaluator, program, inputs)
    r1, r2 = _runner(store, evaluator), _runner(store, evaluator)
    r1._colocate_act(pub, "lost", now=pub.created + 1)
    r2._colocate_act(pub, "lost", now=pub.created + 1)  # stale view of the same task
    assert store.get_task(entry.uuid).data[colocate.DATA_KEY]["rebinds"] == 1


def test_mongo_finds_pinned_tasks_like_memory():
    mongomock = pytest.importorskip("mongomock")
    from facetwork.runtime.entities import TaskDefinition
    from facetwork.runtime.mongo_store import MongoStore

    ms = MongoStore(database_name="fw_test_colocate", client=mongomock.MongoClient())
    mem = MemoryStore()
    for s in (ms, mem):
        for uuid, req, state in [
            ("p", {"scratchvol_aaa": 1, "memory_gb": 4}, "pending"),
            ("q", {"memory_gb": 4}, "pending"),
            ("r", {"scratchvol_bbb": 1}, "running"),
        ]:
            s.save_task(
                TaskDefinition(
                    uuid=uuid,
                    name="colo.Publish",
                    runner_id="",
                    workflow_id="w",
                    flow_id="",
                    step_id=uuid,
                    state=state,
                    requires=req,
                )
            )
        assert [t.uuid for t in s.get_pending_pinned_tasks(colocate.SCRATCH_DIM_PREFIX)] == ["p"]


# -- the volume and the directory --------------------------------------------


def test_scratch_identity_follows_the_directory(tmp_path):
    colocate._ID_CACHE.clear()
    a, b = str(tmp_path / "a"), str(tmp_path / "b")
    ida = colocate.scratch_id(a)
    assert ida and colocate.scratch_id(a) == ida
    colocate._ID_CACHE.clear()
    assert colocate.scratch_id(a) == ida  # re-read from the file: same volume
    assert colocate.scratch_id(b) not in (None, ida)


def test_an_unwritable_scratch_has_no_identity(tmp_path):
    colocate._ID_CACHE.clear()
    blocker = tmp_path / "file"
    blocker.write_text("x")
    assert colocate.scratch_id(str(blocker / "sub")) is None


def test_the_runner_advertises_its_volume(monkeypatch, tmp_path):
    from facetwork.runtime import base_runner

    colocate._ID_CACHE.clear()
    monkeypatch.setenv("FW_LOCAL_SCRATCH", str(tmp_path))
    res = base_runner._measure()
    assert res.get(f"scratchvol_{colocate.scratch_id(str(tmp_path))}") == 1


def test_group_dir_and_handler_context(tmp_path):
    p = colocate.group_dir("wf1", "block-123456789abc", "tree", "entry-uuid", 2, root=str(tmp_path))
    assert p == os.path.join(str(tmp_path), "fw-groups", "wf1", "block-123456-tree", "entry-uu-a2")
    ctx = HandlerContext.from_payload({"_colocate_dir": p, "_facet_name": "colo.Publish"})
    assert ctx.group_dir() == p
    with pytest.raises(RuntimeError, match="not in a Colocate group"):
        HandlerContext.from_payload({"_facet_name": "colo.Publish"}).group_dir()


def test_group_dirs_of_finished_runs_are_removed(tmp_path, monkeypatch):
    class Run:
        def __init__(self, state):
            self.state = state

    class Store:
        runs = {"done": [Run("completed")], "live": [Run("running")], "bad": [Run("failed")]}

        def get_runners_by_workflow(self, wf):
            return self.runs.get(wf, [])

    base = tmp_path / "fw-groups"
    for wf in ("done", "live", "bad", "gone"):
        (base / wf / "g").mkdir(parents=True)
    monkeypatch.setenv("FW_GROUP_DIR_KEEP_DAYS", "3")
    assert colocate.sweep_group_dirs(Store(), root=str(tmp_path)) == 1
    assert sorted(os.listdir(base)) == ["bad", "gone", "live"]
    # Four days later the failed and unknown runs go too; a live one never.
    later = (os.path.getmtime(base / "bad") + 4 * 86400) * 1000
    assert colocate.sweep_group_dirs(Store(), now_ms=int(later), root=str(tmp_path)) == 2
    assert os.listdir(base) == ["live"]
