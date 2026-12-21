"""Per-call journal (facetwork/runtime/journal.py).

Pinned here is what decides whether a re-run step pays again or answers
differently: a recorded call replays only for the same request at the same
position; a handler that failed after its answers discards them, but one whose
CALL failed keeps them; two concurrent executions converge on the first
recorded answer; a replayed call is not charged; Re-run From Here starts fresh.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from facetwork.runtime.handler_context import HandlerContext
from facetwork.runtime.journal import CallJournal, abandon_journal, make_call_journal, request_hash
from facetwork.runtime.memory_store import MemoryStore


def _journal(store, attempt=1, step="step-1", log=None):
    return CallJournal(store, step_id=step, attempt=attempt, step_log=log)


class _Counter:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.answers.pop(0)


def test_a_second_execution_replays_the_same_calls_without_making_them():
    store = MemoryStore()
    first = _journal(store, attempt=1)
    live = _Counter({"a": 1}, {"b": 2})
    assert first("tool", {"q": 1}, live) == {"a": 1}
    assert first("tool", {"q": 2}, live) == {"b": 2}
    assert live.calls == 2

    log = []
    second = _journal(store, attempt=2, log=lambda m, **kw: log.append(m))
    never = _Counter()
    assert second("tool", {"q": 1}, never) == {"a": 1}
    assert second("tool", {"q": 2}, never).b == 2  # readable as attributes too
    assert never.calls == 0
    assert second.replayed == 2 and second.last_replayed
    assert any("replayed tool call #1 (recorded by attempt 1" in m for m in log)


def test_a_different_request_is_a_live_call():
    store = MemoryStore()
    _journal(store)("tool", {"q": 1}, lambda: "old")
    second = _journal(store, attempt=2)
    assert second("tool", {"q": "changed"}, lambda: "new") == "new"
    assert not second.last_replayed
    # ...and the same position with the ORIGINAL request still replays
    assert _journal(store, attempt=3)("tool", {"q": 1}, lambda: "x") == "old"


def test_the_request_hash_ignores_key_order_but_not_values():
    assert request_hash("model", {"a": 1, "b": [1, 2]}) == request_hash(
        "model", {"b": [1, 2], "a": 1}
    )
    assert request_hash("model", {"a": 1}) != request_hash("model", {"a": 2})
    assert request_hash("model", {"a": 1}) != request_hash("tool", {"a": 1})


def test_a_handler_that_failed_after_its_answers_discards_them():
    store = MemoryStore()
    j = _journal(store)
    j("tool", {"q": 1}, lambda: "answer")
    abandon_journal({"_journal": j})  # the handler raised afterwards
    again = _Counter("fresh")
    assert _journal(store, attempt=2)("tool", {"q": 1}, again) == "fresh"
    assert again.calls == 1


def test_a_failed_call_keeps_the_answers_before_it():
    store = MemoryStore()
    j = _journal(store)
    j("model", {"turn": 1}, lambda: "turn one")

    def overloaded():
        raise RuntimeError("529 overloaded")

    with pytest.raises(RuntimeError):
        j("model", {"turn": 2}, overloaded)
    assert j.abandon() == 0  # the API failed, not the answers
    second = _journal(store, attempt=2)
    assert second("model", {"turn": 1}, _Counter()) == "turn one"


def test_abandon_keeps_a_newer_executions_entries():
    store = MemoryStore()
    zombie = _journal(store, attempt=1)
    zombie("tool", {"q": 1}, lambda: "z")
    newer = _journal(store, attempt=2)
    newer("tool", {"q": 1}, lambda: "unused")  # replays z
    newer("tool", {"q": 2}, lambda: "n")
    zombie.abandon()
    assert store.get_call_journal("step-1", 1, request_hash("tool", {"q": 2})) is not None
    assert store.get_call_journal("step-1", 0, request_hash("tool", {"q": 1})) is None


def test_two_concurrent_executions_converge_on_the_first_recorded_answer():
    store = MemoryStore()
    a = _journal(store, attempt=1)
    b = _journal(store, attempt=2)
    a._get = lambda seq, h: None  # both missed before either recorded
    b._get = lambda seq, h: None
    assert b("model", {"q": 1}, lambda: "B's answer") == "B's answer"
    assert a("model", {"q": 1}, lambda: "A's answer") == "B's answer"


def test_a_store_outage_never_fails_the_call():
    class Broken(MemoryStore):
        def get_call_journal(self, *a, **kw):
            raise ConnectionError("down")

        def put_call_journal(self, entry):
            raise ConnectionError("down")

    assert _journal(Broken())("tool", {"q": 1}, lambda: 42) == 42


def test_off_switch_and_no_step_id(monkeypatch):
    store = MemoryStore()
    monkeypatch.setenv("FW_CALL_JOURNAL", "0")
    j = make_call_journal(store, step_id="s")
    j("tool", {}, lambda: 1)
    assert store.get_call_journal("s", 0, request_hash("tool", {})) is None
    monkeypatch.delenv("FW_CALL_JOURNAL")
    assert not CallJournal(store, step_id="").enabled


def test_an_oversized_response_is_not_journaled(monkeypatch):
    from facetwork.runtime import journal as jmod

    monkeypatch.setattr(jmod, "MAX_ENTRY_BYTES", 10)
    store = MemoryStore()
    _journal(store)("tool", {}, lambda: "x" * 100)
    assert _journal(store, attempt=2)("tool", {}, lambda: "live") == "live"


# --- model calls: charged when live, free when replayed ------------------------------


class _Usage:
    input_tokens = 1000
    output_tokens = 1000


class _Block:
    def __init__(self, text):
        self.type = "text"
        self.text = text


class _Resp:
    def __init__(self, text):
        self.content = [_Block(text)]
        self.usage = _Usage()
        self.stop_reason = "end_turn"


class _Client:
    def __init__(self):
        self.calls = 0
        outer = self

        class _Messages:
            @staticmethod
            def create(**kw):
                outer.calls += 1
                return _Resp(f"answer {outer.calls}")

        self.messages = _Messages()


def test_ctx_create_message_charges_a_live_call_and_not_a_replay():
    store = MemoryStore()
    charged = []
    rec = lambda m, u, batch=False: charged.append(m) or {}  # noqa: E731
    client = _Client()
    kw = {
        "model": "claude-opus-5-5",
        "max_tokens": 10,
        "messages": [{"role": "user", "content": "hi"}],
    }

    ctx1 = HandlerContext(
        step_id="s", attempt=1, _record_usage=rec, _journal=_journal(store, step="s")
    )
    assert ctx1.create_message(client, **kw).content[0].text == "answer 1"
    assert charged == ["claude-opus-5-5"]

    log = []
    j2 = _journal(store, attempt=2, step="s", log=lambda m, **k: log.append(m))
    ctx2 = HandlerContext(step_id="s", attempt=2, _record_usage=rec, _journal=j2)
    replay = ctx2.create_message(client, **kw)
    assert replay.content[0].text == "answer 1"
    assert client.calls == 1 and charged == ["claude-opus-5-5"]
    assert j2.saved_usd == pytest.approx(0.004 + 0.020)
    assert any("saved $0.0240" in m for m in log)


def test_ctx_without_a_runner_just_calls_and_prices():
    client = _Client()
    resp = HandlerContext().create_message(client, model="m", messages=[])
    assert resp.content[0].text == "answer 1"
    assert HandlerContext().journaled("tool", {}, lambda: 7) == 7


def test_ctx_round_trips_the_journal_through_payload_keys():
    j = _journal(MemoryStore())
    ctx = HandlerContext.from_payload(HandlerContext(_journal=j).to_payload_keys() | {"_ctx": None})
    assert ctx._journal is j


def test_llm_handler_replays_model_and_tool_calls_on_a_re_run():
    from facetwork.runtime.agent import LLMHandler, LLMHandlerConfig

    class ToolUse:
        def __init__(self, name, inp, id_):
            self.type, self.name, self.input, self.id = "tool_use", name, inp, id_

    class Resp:
        def __init__(self, blocks):
            self.content = blocks
            self.usage = {"input_tokens": 5, "output_tokens": 7}
            self.stop_reason = "tool_use"

    class Client:
        def __init__(self):
            self.calls = 0
            outer = self

            class M:
                @staticmethod
                def create(**kw):
                    outer.calls += 1
                    if outer.calls == 1:
                        return Resp([ToolUse("lookup", {"k": "x"}, "t1")])
                    return Resp([ToolUse("answer", {"a": "done"}, "t2")])

            self.messages = M()

    from facetwork.runtime.agent import ToolRegistry

    side_effects = []
    reg = ToolRegistry()
    reg.register("lookup", lambda inp: side_effects.append(inp) or "found")

    store = MemoryStore()
    charged = []
    rec = lambda m, u, batch=False: charged.append(m) or {}  # noqa: E731

    c1 = Client()
    h = LLMHandler(c1, LLMHandlerConfig(model="claude-sonnet-5-5"), tool_registry=reg)
    out1 = h.handle({"q": "?", "_record_usage": rec, "_journal": _journal(store, attempt=1)})
    assert out1 == {"a": "done"}
    assert c1.calls == 2 and len(side_effects) == 1  # the tool ran ONCE, not twice
    assert len(charged) == 2

    c2 = Client()
    h2 = LLMHandler(c2, LLMHandlerConfig(model="claude-sonnet-5-5"), tool_registry=reg)
    out2 = h2.handle({"q": "?", "_record_usage": rec, "_journal": _journal(store, attempt=2)})
    assert out2 == {"a": "done"}
    assert c2.calls == 0 and len(side_effects) == 1 and len(charged) == 2
    assert h2.token_usage.total_tokens == 0


# --- Re-run From Here starts fresh ------------------------------------------------------


def test_rerun_from_here_clears_the_journal():
    from facetwork import emit_dict, parse
    from facetwork.runtime import Evaluator, Telemetry
    from facetwork.runtime.rerun import rerun_step

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_foreach_partial import SOURCE, _run

    store = MemoryStore()
    evaluator = Evaluator(persistence=store, telemetry=Telemetry(enabled=False))
    program = emit_dict(parse(SOURCE))
    _run(evaluator, store, program, "Fan", ["a", "b", "c"], fail={"b"})
    bad = next(s for s in store.get_all_steps() if s.facet_name.endswith("Build") and s.is_error)
    _journal(store, step=str(bad.id))("model", {"q": 1}, lambda: "old answer")

    assert rerun_step(store, str(bad.id))["success"] is True
    assert _journal(store, attempt=2, step=str(bad.id))("model", {"q": 1}, lambda: "new") == "new"


# --- the same on MongoStore ----------------------------------------------------------------


def test_mongo_journal_replay_convergence_and_delete():
    mongomock = pytest.importorskip("mongomock")
    from facetwork.runtime.mongo_store import MongoStore

    store = MongoStore(database_name="fw_test_journal", client=mongomock.MongoClient())
    names = {i["name"] for i in store._db.call_journal.list_indexes()}
    assert {"call_journal_key_index", "call_journal_ttl_index"} <= names

    a = _journal(store, attempt=1)
    a("tool", {"q": 1}, lambda: {"v": 1})
    b = _journal(store, attempt=2)
    b._get = lambda seq, h: None  # missed: its insert collides and reads A's answer
    assert b("tool", {"q": 1}, lambda: {"v": 2}) == {"v": 1}
    assert _journal(store, attempt=3)("tool", {"q": 1}, _Counter()) == {"v": 1}
    assert store.delete_call_journal(["step-1"], max_attempt=0) == 0
    assert store.delete_call_journal(["step-1"]) == 1
