"""Per-run cost ledger and `with Budget(usd = N)` (facetwork/runtime/cost.py).

What is pinned here is what decides whether a budget actually bounds spend:
pricing (including unknown models, which must not be free), the atomic ledger,
and the hold — pending tasks unclaimable, tasks created later held too,
protocol tasks never held, and raising the budget releasing them.
"""

from __future__ import annotations

import pytest

from facetwork import emit_dict, parse
from facetwork.ast_utils import find_workflow
from facetwork.runtime import Evaluator, ExecutionStatus, Telemetry, cost
from facetwork.runtime.entities import TaskDefinition
from facetwork.runtime.handler_context import HandlerContext
from facetwork.runtime.memory_store import MemoryStore

SOURCE = """
namespace demo.cost {
    event facet Ask(q: String) => (a: String)

    workflow Capped(qs: Json) => (answers: Json) with Budget(usd = 1)
        andThen foreach q in $.qs {
            a = Ask(q = $.q)
            yield Capped(answers += a.a)
        }

    workflow Open(qs: Json) => (answers: Json)
        andThen foreach q in $.qs {
            a = Ask(q = $.q)
            yield Open(answers += a.a)
        }
}
"""


# --- pricing ------------------------------------------------------------------


def test_prices_a_known_model_per_million_tokens():
    usd, estimated, tokens = cost.price_usage(
        "claude-opus-5-5", {"input_tokens": 1_000_000, "output_tokens": 1_000_000}
    )
    assert usd == pytest.approx(24.0)
    assert estimated is False
    assert tokens["input_tokens"] == 1_000_000


def test_cache_reads_and_writes_are_priced_separately():
    usd, _, _ = cost.price_usage(
        "claude-sonnet-5-5",
        {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 1_000_000,
            "cache_creation_input_tokens": 1_000_000,
        },
    )
    # $0.10 read (listed) + 1.25 x $2.00 write
    assert usd == pytest.approx(0.10 + 2.50)


def test_one_hour_cache_writes_cost_double_input():
    usd, _, tokens = cost.price_usage(
        "claude-opus-5-5",
        {
            "cache_creation_input_tokens": 1_000_000,
            "cache_creation": {"ephemeral_1h_input_tokens": 1_000_000},
        },
    )
    assert tokens["cache_write_1h_tokens"] == 1_000_000
    assert tokens["cache_write_tokens"] == 0
    assert usd == pytest.approx(8.0)


def test_an_unknown_model_is_charged_at_the_highest_rate_not_zero():
    """A budget a new model name could bypass would not be a budget."""
    usd, estimated, _ = cost.price_usage("some-new-model", {"input_tokens": 1_000_000})
    assert estimated is True
    assert usd == pytest.approx(max(r["input"] for r in cost.PRICES.values()))


def test_provider_prefixes_and_dates_are_normalised():
    assert cost.normalize_model("us.anthropic.claude-opus-5-5") == "claude-opus-5-5"
    assert cost.normalize_model("anthropic.claude-haiku-5-5") == "claude-haiku-5-5"
    assert cost.normalize_model("claude-sonnet-4-20250514") == "claude-sonnet-4"
    assert cost.price_usage("anthropic.claude-opus-5-5", {"input_tokens": 1})[1] is False


def test_fast_mode_and_batch_multipliers():
    base, _, _ = cost.price_usage("claude-opus-5-5", {"output_tokens": 1_000_000})
    fast, _, _ = cost.price_usage("claude-opus-5-5", {"output_tokens": 1_000_000, "speed": "fast"})
    batch, _, _ = cost.price_usage("claude-opus-5-5", {"output_tokens": 1_000_000}, batch=True)
    assert fast == pytest.approx(2 * base)
    assert batch == pytest.approx(base / 2)


def test_sdk_usage_objects_are_read_like_dicts():
    class Usage:
        input_tokens = 10
        output_tokens = 20
        cache_read_input_tokens = None
        cache_creation_input_tokens = None

    assert cost.usage_tokens(Usage())["output_tokens"] == 20


# --- budget declaration -----------------------------------------------------------


@pytest.fixture(scope="module")
def program():
    return emit_dict(parse(SOURCE))


def test_budget_is_read_from_the_workflow_ast(program):
    assert cost.budget_from_ast(find_workflow(program, "demo.cost.Capped")) == 1.0
    assert cost.budget_from_ast(find_workflow(program, "demo.cost.Open")) is None


def test_an_override_beats_the_declared_budget_and_zero_means_no_limit(program):
    wf = find_workflow(program, "demo.cost.Capped")
    assert cost.effective_budget({"budget_usd": 5.0}, wf) == 5.0
    assert cost.effective_budget({"budget_usd": 0.0}, wf) is None
    assert cost.effective_budget({}, wf) == 1.0


@pytest.mark.parametrize(
    "src, rule",
    [
        (
            "workflow W() => (a: Long) with Budget(usd = 0) andThen { yield W(a = 1) }",
            "BUDGET_USD_INVALID",
        ),
        (
            'workflow W() => (a: Long) with Budget(usd = "5") andThen { yield W(a = 1) }',
            "BUDGET_USD_INVALID",
        ),
        (
            "workflow W() => (a: Long) with Budget(dollars = 5) andThen { yield W(a = 1) }",
            "BUDGET_USD_INVALID",
        ),
        ("event facet E(q: String) => (a: String) with Budget(usd = 1)", "BUDGET_NOT_ON_WORKFLOW"),
    ],
)
def test_a_budget_the_runtime_cannot_read_is_an_error(src, rule):
    from facetwork.validator import validate

    result = validate(parse("namespace d {\n" + src + "\n}"))
    assert rule in {e.rule_id for e in result.errors}, [e.message for e in result.errors]


def test_a_valid_budget_validates():
    from facetwork.validator import validate

    result = validate(parse(SOURCE))
    assert not result.errors, [e.message for e in result.errors]


# --- the hold, end to end on a store ------------------------------------------------


def _start(store, program, name, qs, runner_id="run-1"):
    from facetwork.runtime.entities import RunnerDefinition, WorkflowDefinition

    evaluator = Evaluator(persistence=store, telemetry=Telemetry(enabled=False))
    wf = find_workflow(program, f"demo.cost.{name}")
    result = evaluator.execute(wf, inputs={"qs": qs}, program_ast=program, runner_id=runner_id)
    assert result.status == ExecutionStatus.PAUSED, result
    store.save_runner(
        RunnerDefinition(
            uuid=runner_id,
            workflow_id=result.workflow_id,
            workflow=WorkflowDefinition(
                uuid=result.workflow_id,
                name=name,
                namespace_id="demo.cost",
                facet_id="f",
                flow_id="flow",
                starting_step="s",
                version="1.0",
            ),
            workflow_ast=wf,
        )
    )
    return evaluator, wf, result


def _tasks(store, runner_id="run-1"):
    return [t for t in store._tasks.values() if t.runner_id == runner_id]


def _record(store, runner_id, workflow_id, usd_tokens):
    rec = cost.make_record_usage(store, runner_id=runner_id, workflow_id=workflow_id)
    return rec("claude-opus-5-5", {"input_tokens": usd_tokens})


def test_reaching_the_budget_holds_pending_tasks_and_raising_it_releases_them(program):
    store = MemoryStore()
    _, _, r = _start(store, program, "Capped", ["a", "b", "c"])
    asks = [t for t in _tasks(store) if t.name.endswith("Ask")]
    assert len(asks) == 3

    # $0.40 + $0.40: under the $1 budget, nothing held.
    assert _record(store, "run-1", r.workflow_id, 100_000)["held"] is False
    assert _record(store, "run-1", r.workflow_id, 100_000)["held"] is False
    # $0.40 more reaches $1.20: the run is held.
    out = _record(store, "run-1", r.workflow_id, 100_000)
    assert out["held"] is True and out["run_usd"] == pytest.approx(1.2)
    assert all(t.budget_hold for t in _tasks(store) if t.name.endswith("Ask"))
    assert store.claim_task([asks[0].name], asks[0].task_list_name) is None, (
        "held tasks are unclaimable"
    )

    r2 = cost.set_budget(store, "run-1", 5.0)
    assert r2["released"] == 3 and r2["held"] is False
    assert store.claim_task([asks[0].name], asks[0].task_list_name) is not None


def test_a_run_without_a_budget_is_never_held(program):
    store = MemoryStore()
    _, _, r = _start(store, program, "Open", ["a"])
    out = _record(store, "run-1", r.workflow_id, 10_000_000)
    assert out["held"] is False and out["budget_usd"] is None
    assert out["run_usd"] == pytest.approx(40.0), "still recorded"


def test_protocol_tasks_are_never_held():
    """A resume or continuation only lands work already paid for."""
    assert cost.is_holdable("demo.cost.Ask")
    assert not cost.is_holdable("fw:resume:demo.cost.Ask")
    assert not cost.is_holdable("_fw_continue")


def test_setting_a_budget_below_spend_holds_immediately(program):
    store = MemoryStore()
    _, _, r = _start(store, program, "Open", ["a", "b"])
    _record(store, "run-1", r.workflow_id, 1_000_000)  # $4
    out = cost.set_budget(store, "run-1", 2.0)
    assert out["held"] is True and out["newly_held"] == 2


def test_handler_context_charges_through_the_injected_callback():
    calls = []
    ctx = HandlerContext.from_payload(
        {"_record_usage": lambda model, usage, batch=False: calls.append(model) or {"usd": 1}}
    )
    assert ctx.record_usage("claude-opus-5-5", {"input_tokens": 1}) == {"usd": 1}
    assert calls == ["claude-opus-5-5"]


def test_handler_context_without_a_runner_prices_but_records_nothing():
    out = HandlerContext().record_usage("claude-opus-5-5", {"output_tokens": 1_000_000})
    assert out["usd"] == pytest.approx(20.0) and out["run_usd"] is None


def test_llm_handler_reports_each_call():
    from facetwork.runtime.agent import LLMHandler, LLMHandlerConfig

    class Block:
        type = "tool_use"
        name = "answer"
        input = {"a": "x"}
        id = "t1"

    class Resp:
        content = [Block()]
        usage = {"input_tokens": 5, "output_tokens": 7}

    class Client:
        class messages:
            @staticmethod
            def create(**kw):
                return Resp()

    seen = []
    h = LLMHandler(Client(), LLMHandlerConfig(model="claude-sonnet-5-5"))
    h.handle({"q": "?", "_record_usage": lambda m, u, batch=False: seen.append((m, u))})
    assert seen == [("claude-sonnet-5-5", {"input_tokens": 5, "output_tokens": 7})]


# --- the same on MongoStore ------------------------------------------------------------


def test_mongo_ledger_hold_claim_filter_and_commit_time_hold(program):
    mongomock = pytest.importorskip("mongomock")
    from facetwork.runtime.mongo_store import MongoStore

    store = MongoStore(database_name="fw_test_cost", client=mongomock.MongoClient())
    _, _, r = _start(store, program, "Capped", ["a", "b"])
    asks = list(store._db.tasks.find({"runner_id": "run-1", "name": {"$regex": "Ask$"}}))
    assert len(asks) == 2

    out = _record(store, "run-1", r.workflow_id, 300_000)  # $1.20
    assert out["held"] is True
    ledger = store.get_run_cost("run-1")
    assert ledger["usd"] == pytest.approx(1.2)
    assert ledger["by_model"]["claude-opus-5-5"]["calls"] == 1
    assert store._db.tasks.count_documents({"runner_id": "run-1", "budget_hold": True}) == 2
    assert store.claim_task([asks[0]["name"]], asks[0]["task_list_name"]) is None

    # A task the held run creates later is written held.
    from facetwork.runtime.persistence import IterationChanges

    late = TaskDefinition(
        uuid="late",
        name=asks[0]["name"],
        runner_id="run-1",
        workflow_id=r.workflow_id,
        flow_id="",
        step_id="",
        task_list_name=asks[0]["task_list_name"],
    )
    changes = IterationChanges()
    changes.add_created_task(late)
    store.commit(changes)
    assert store._db.tasks.find_one({"uuid": "late"})["budget_hold"] is True

    assert cost.set_budget(store, "run-1", 10.0)["released"] == 3
    assert store.claim_task([asks[0]["name"]], asks[0]["task_list_name"]) is not None


def test_web_searches_are_charged_per_request_not_per_token():
    usage = {"input_tokens": 0, "output_tokens": 0, "server_tool_use": {"web_search_requests": 3}}
    usd, estimated, tokens = cost.price_usage("claude-opus-5-5", usage)
    assert usd == pytest.approx(0.03) and not estimated
    assert tokens["web_search_requests"] == 3
    # a flat fee: neither batch nor fast mode scales it
    assert cost.price_usage("claude-opus-5-5", usage, batch=True)[0] == pytest.approx(0.03)
    assert cost.price_usage("claude-opus-5-5", {**usage, "speed": "fast"})[0] == pytest.approx(0.03)
