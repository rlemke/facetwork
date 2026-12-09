"""MCP: fw_rerun_step (Re-run From Here) and built-ins in fw_capabilities.

fw_rerun_step is the dashboard's Re-run From Here through the shared helper
(facetwork.runtime.rerun). It exists for MCP because retry cannot fill a gap
left by `foreach … partial into NAME`: the run is complete and retry resets
only errored ancestors.

fw_capabilities used to index only the flows stored in Mongo, so the shipped
fw.* facets were invisible unless some seeded flow happened to include them.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from facetwork import emit_dict, parse
from facetwork.ast_utils import find_workflow
from facetwork.mcp.server import _tool_capabilities, _tool_rerun_step
from facetwork.runtime import Evaluator, ExecutionStatus, MemoryStore, Telemetry

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from test_foreach_partial import SOURCE, _run  # noqa: E402


def _result(out) -> dict:
    return json.loads(out[0].text)


def test_rerun_fills_a_partial_gap():
    store = MemoryStore()
    evaluator = Evaluator(persistence=store, telemetry=Telemetry(enabled=False))
    program = emit_dict(parse(SOURCE))
    r = _run(evaluator, store, program, "Fan", ["a", "b", "c"], fail={"b"})
    assert r.outputs["built"] == ["a.html", "c.html"]
    bad = next(s for s in store.get_all_steps() if s.facet_name.endswith("Build") and s.is_error)

    res = _result(_tool_rerun_step({"step_id": str(bad.id)}, lambda: store))
    assert res["success"] is True, res
    assert res["previous_state"].endswith("Error")

    evaluator.continue_step(str(bad.id), {"out": "b.html"})
    wf = find_workflow(program, "demo.gaps.Fan")
    out = evaluator.resume(r.workflow_id, wf, program, {"ks": ["a", "b", "c"]})
    for _ in range(10):
        if out.status != ExecutionStatus.PAUSED:
            break
        out = evaluator.resume(r.workflow_id, wf, program, {"ks": ["a", "b", "c"]})
    assert out.status == ExecutionStatus.COMPLETED, out
    assert out.outputs["built"] == ["a.html", "b.html", "c.html"]
    assert out.outputs["missing"] == []


def test_rerun_unknown_step():
    res = _result(_tool_rerun_step({"step_id": "nope"}, lambda: MemoryStore()))
    assert res["success"] is False and "not found" in res["error"]


class _NoFlows:
    def get_all_flows(self):
        return []


def test_capabilities_include_builtins_with_nothing_seeded():
    res = _result(_tool_capabilities({"query": "join", "limit": 3}, lambda: _NoFlows()))
    names = [c["qualified_name"] for c in res["capabilities"]]
    assert names[0] == "fw.list.Join"
    for query, expected in [
        ("fetch", "fw.http.Fetch"),
        ("approve", "fw.human.Approve"),
        ("hash", "fw.file.Hash"),
        ("zip", "fw.list.Zip"),
    ]:
        hits = _result(_tool_capabilities({"query": query, "limit": 5}, _NoFlows))
        assert expected in [c["qualified_name"] for c in hits["capabilities"]], query
