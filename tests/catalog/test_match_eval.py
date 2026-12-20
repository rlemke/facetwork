"""Tests for the catalog match regression suite (facetwork/catalog/match_eval.py)."""

from __future__ import annotations

import json
from argparse import Namespace

import pytest

from facetwork.catalog import match_eval as me
from facetwork.catalog.entities import STATUS_PUBLISHED, CatalogEntry, CatalogRevision
from facetwork.catalog.service import CatalogService


class _FakeCatalog:
    def __init__(self, pairs):
        self._pairs = pairs

    def list_entries(self):
        return [e for e, _ in self._pairs]

    def get_revisions_for_slug(self, slug):
        return next((revs for e, revs in self._pairs if e.slug == slug), [])

    def get_revision_by_version(self, slug, version):
        for r in self.get_revisions_for_slug(slug):
            if r.version == version:
                return r
        return None


def _rev(slug, summary="", facets=None):
    return CatalogRevision(
        revision_id=f"{slug}-r1",
        slug=slug,
        version=1,
        content_hash="h",
        ffl_source="workflow X() andThen {}",
        flow_id="f",
        entry_workflow=f"x.{slug}",
        workflow_id="w",
        param_schema=[
            {"name": "postgis_url", "type": "String", "default": "postgresql://u:p@db/x"}
        ],
        facets_used=facets or [],
        status=STATUS_PUBLISHED,
        summary=summary,
    )


def _service():
    pairs = [
        (
            CatalogEntry(slug="food-deserts", title="Food deserts", tags=["health"]),
            [_rev("food-deserts", "Map populated areas beyond walking distance of a supermarket.")],
        ),
        (
            CatalogEntry(slug="interstate-freeways", title="Interstate freeways"),
            [_rev("interstate-freeways", "Map the interstate freeway network.")],
        ),
    ]
    return CatalogService(_FakeCatalog(pairs), flow_store=None)


def _case(id_, kind, slugs=(), verdict=None):
    return me.Case(
        id=id_,
        request="x",
        kind=kind,
        expect_verdict=verdict or ("author_new" if kind == "negative" else "reuse"),
        expect_slugs=list(slugs),
    )


def _res(best, conf, cands=None):
    b = {"slug": best, "confidence": conf} if best else None
    return {
        "terms": ["x"],
        "verdict": "reuse",
        "best": b,
        "candidates": [{"slug": s} for s in (cands or ([best] if best else []))],
    }


KNOWN = {"a", "b", "c"}


def test_negative_with_reuse_is_false_reuse():
    r = me.score_case(_case("n", "negative"), _res("a", 0.9), KNOWN)
    assert r.labels == ["false_reuse"]


def test_negative_with_review_is_only_over_cautious():
    r = me.score_case(_case("n", "negative"), _res("a", 0.4), KNOWN)
    assert r.labels == ["over_cautious"]


def test_reuse_of_the_wrong_workflow_is_false_reuse_and_wrong_top():
    r = me.score_case(_case("p", "paraphrase", ["b"]), _res("a", 1.0, ["a", "b"]), KNOWN)
    assert r.labels == ["false_reuse", "wrong_top"]


def test_answer_missing_from_candidates_is_not_found():
    r = me.score_case(_case("p", "paraphrase", ["c"]), _res("a", 0.2, ["a", "b"]), KNOWN)
    assert r.labels == ["not_found"]


def test_right_workflow_weak_verdict_is_missed_reuse():
    r = me.score_case(_case("p", "paraphrase", ["a"]), _res("a", 0.4), KNOWN)
    assert r.labels == ["missed_reuse"] and r.intent_verdict == "review"


def test_expected_slug_outside_the_catalog_is_unscorable_not_an_error():
    r = me.score_case(_case("p", "literal", ["gone"]), _res(None, 0.0, []), KNOWN)
    assert r.labels == [] and r.unscorable == ["gone"]
    m = me._metrics([r])
    assert m["unscorable"] == 1 and m["scorable"] == 0


def test_verdict_counts_a_reuse_only_when_it_names_an_accepted_workflow():
    right = me.score_case(_case("p", "literal", ["a"]), _res("a", 1.0), KNOWN)
    wrong = me.score_case(_case("q", "literal", ["b"]), _res("a", 1.0, ["a", "b"]), KNOWN)
    assert me._metrics([right, wrong])["verdict"] == 0.5


def test_load_cases_rejects_inconsistent_labels(tmp_path):
    p = tmp_path / "c.json"
    bad = [
        {
            "id": "a",
            "request": "x",
            "kind": "negative",
            "expect_verdict": "author_new",
            "expect_slugs": ["s"],
        },
        {
            "id": "a",
            "request": "x",
            "kind": "literal",
            "expect_verdict": "reuse",
            "expect_slugs": ["s"],
        },
        {
            "id": "a",
            "request": "x",
            "kind": "literal",
            "expect_verdict": "author_new",
            "expect_slugs": ["s"],
        },
        {
            "id": "a",
            "request": "x",
            "kind": "weird",
            "expect_verdict": "reuse",
            "expect_slugs": ["s"],
        },
    ]
    for case in [bad[0], bad[2], bad[3]]:
        p.write_text(json.dumps({"cases": [case]}))
        with pytest.raises(ValueError):
            me.load_cases(p)
    p.write_text(json.dumps({"cases": [bad[1], bad[1]]}))
    with pytest.raises(ValueError, match="duplicate"):
        me.load_cases(p)


def test_snapshot_round_trip_matches_like_the_original_and_drops_site_values():
    svc = _service()
    snap = me.snapshot_catalog(svc)
    text = json.dumps(snap)
    assert "postgresql://" not in text and "andThen" not in text
    restored = me.service_from_snapshot(json.loads(text))
    for q in (
        "areas beyond walking distance of a supermarket",
        "interstate freeway map",
        "tidal currents",
    ):
        a, b = svc.match(q), restored.match(q)
        assert (a["verdict"], a["best"] and a["best"]["slug"]) == (
            b["verdict"],
            b["best"] and b["best"]["slug"],
        )


def test_compare_flags_worse_metrics_overall_and_per_kind():
    base = {
        "metrics": {"top1": 0.5, "top5": 0.7, "verdict": 0.5, "false_reuse": 1},
        "by_kind": {"paraphrase": {"top1": 0.3, "false_reuse": 0}},
    }
    same = me.compare(base["metrics"], {"paraphrase": {"top1": 0.3, "false_reuse": 0}}, base)
    assert same == []
    worse = me.compare(
        {"top1": 0.5, "top5": 0.7, "verdict": 0.4, "false_reuse": 2},
        {"paraphrase": {"top1": 0.2, "false_reuse": 0}},
        base,
    )
    assert any("all: verdict" in w for w in worse)
    assert any("all: false_reuse" in w for w in worse)
    assert any("paraphrase: top1" in w for w in worse)


def test_shipped_gold_set_is_well_formed_and_names_only_snapshot_workflows():
    cases = me.load_cases()
    snap = json.loads(me.SNAPSHOT_PATH.read_text())
    known = {r["entry"]["slug"] for r in snap["entries"]}
    missing = [(c.id, s) for c in cases for s in c.expect_slugs if s not in known]
    assert missing == []
    assert {c.kind for c in cases} == set(me.KINDS)


def test_matching_is_no_worse_than_the_baseline(capsys):
    """The regression gate: a change to CatalogService.match (or the gold set)
    that makes any guarded metric worse fails here. After an improvement, record
    it with `fw ffl catalog eval-match --write-baseline`."""
    args = Namespace(
        live=False,
        write_snapshot=False,
        cases=str(me.CASES_PATH),
        snapshot=str(me.SNAPSHOT_PATH),
        baseline=str(me.BASELINE_PATH),
        check=True,
        write_baseline=False,
        show="none",
        json=False,
    )
    rc = me.run(args)
    assert rc == 0, capsys.readouterr().err


def test_semantic_matching_is_no_worse_than_its_baseline(capsys):
    """The same gate for the semantic arm. Skipped where the optional model is
    not installed (CI), so the word-only gate above is the one that always runs."""
    import pytest

    pytest.importorskip("fastembed")
    from facetwork.catalog import semantic

    if semantic.default_embedder() is None:
        pytest.skip("semantic matching disabled or the model did not load")
    args = Namespace(
        live=False,
        write_snapshot=False,
        cases=str(me.CASES_PATH),
        snapshot=str(me.SNAPSHOT_PATH),
        baseline=None,
        check=True,
        write_baseline=False,
        show="none",
        json=False,
        semantic=True,
    )
    rc = me.run(args)
    assert rc == 0, capsys.readouterr().err
