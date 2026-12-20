"""backfill_summaries: empty workflow summaries filled from doc comments."""

from __future__ import annotations

from types import SimpleNamespace

from facetwork.catalog.backup import backfill_summaries
from facetwork.catalog.entities import KIND_LIBRARY, CatalogEntry, CatalogRevision
from facetwork.catalog.service import doc_summary


def _rev(slug: str, wf: str, summary: str = "") -> CatalogRevision:
    return CatalogRevision(
        revision_id=f"{slug}-1",
        slug=slug,
        version=1,
        content_hash="h",
        ffl_source="",
        flow_id="flow",
        entry_workflow=wf,
        workflow_id="w",
        summary=summary,
    )


class _Catalog:
    def __init__(self, pairs):
        self.pairs = pairs
        self.saved: list[CatalogRevision] = []

    def list_entries(self):
        return [e for e, _ in self.pairs]

    def get_revisions_for_slug(self, slug):
        return [r for e, revs in self.pairs if e.slug == slug for r in revs]

    def save_revision(self, rev):
        self.saved.append(rev)


_PROGRAM = {
    "Documented": {"name": "Documented", "doc": {"description": "Maps the  parks\n of a city."}},
    "Bare": {"name": "Bare"},
}


def _service(pairs):
    flows = SimpleNamespace(get_flow=lambda fid: SimpleNamespace(compiled_ast=_PROGRAM))
    return SimpleNamespace(
        _catalog=_Catalog(pairs),
        _flows=flows,
        _find_wf=lambda program, name: program.get(name),
    )


def _pairs():
    return [
        (CatalogEntry(slug="a"), [_rev("a", "Documented")]),
        (CatalogEntry(slug="b"), [_rev("b", "Bare")]),
        (CatalogEntry(slug="c"), [_rev("c", "Documented", summary="written by a person")]),
        (CatalogEntry(slug="d"), [_rev("d", "Missing")]),
        (CatalogEntry(slug="lib", kind=KIND_LIBRARY), [_rev("lib", "Documented")]),
    ]


def test_doc_summary_collapses_whitespace():
    assert doc_summary(_PROGRAM["Documented"]) == "Maps the parks of a city."
    assert doc_summary(_PROGRAM["Bare"]) == ""
    assert doc_summary(None) == ""


def test_dry_run_writes_nothing():
    svc = _service(_pairs())
    rows = backfill_summaries(svc)
    assert {r["slug"]: r["action"] for r in rows} == {
        "a": "would fill",
        "b": "no doc",
        "d": "no workflow",
    }
    assert svc._catalog.saved == []


def test_apply_fills_only_empty_summaries_and_skips_libraries():
    pairs = _pairs()
    svc = _service(pairs)
    backfill_summaries(svc, apply=True)
    assert [r.slug for r in svc._catalog.saved] == ["a"]
    assert pairs[0][1][0].summary == "Maps the parks of a city."
    assert pairs[2][1][0].summary == "written by a person"  # never overwritten
    assert pairs[4][1][0].summary == ""  # libraries are not workflows
