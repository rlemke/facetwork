"""Tests for reuse-first catalog matching (CatalogService.match)."""

from __future__ import annotations

from facetwork.catalog.entities import STATUS_PUBLISHED, CatalogEntry, CatalogRevision
from facetwork.catalog.service import (
    CatalogService,
    _field_words,
    _match_score,
    _match_verdict,
    _stem,
    _tokenize_request,
)

# --- pure helpers --------------------------------------------------------------


def test_tokenize_drops_filler_and_short_words():
    toks = _tokenize_request("Show me all the areas far from a supermarket")
    assert "areas" in toks and "far" in toks and "supermarket" in toks
    assert "the" not in toks and "me" not in toks and "all" not in toks
    # de-duplicated, lowercased
    assert _tokenize_request("Roads roads ROADS") == ["roads"]


def test_tokenize_drops_bare_numbers():
    # a number is a parameter value ("more than 500 feet"), never intent
    assert _tokenize_request("trails below 500 feet") == ["trails", "below", "feet"]


def test_field_words_split_qualified_camel_case_names():
    words = _field_words("osm.Elevation.Workflows.FindLowElevationTrails")
    assert {"osm", "elevation", "find", "low", "trail"} <= words
    assert _field_words("BuildAllStateGraphs") == {"build", "all", "state", "graph"}
    assert "pbf" in _field_words("osm.workflows.sourced.BicycleRoutesPBF")


def test_stem_meets_word_forms():
    assert _stem("amenities") == _stem("amenity")
    assert _stem("routes") == _stem("route")
    assert _stem("address") == "address"  # -ss is not a plural


def test_match_is_by_word_not_substring():
    # "low" used to hit inside "workflows", so every qualified slug matched it
    entry = _entry("osm.Elevation.RegionWorkflows.FindHighElevationHikingTrailsByRegion")
    _, hit, _ = _match_score(["low"], entry, _rev(entry.slug))
    assert hit == set()
    entry = _entry("osm.Elevation.Workflows.FindLowElevationTrails")
    _, hit, named = _match_score(["low", "trails"], entry, _rev(entry.slug))
    assert hit == named == {"low", "trails"}


def test_match_synonyms_meet():
    entry = _entry("examples.routes.BicycleRoutesMap")
    _, hit, _ = _match_score(["bike"], entry, _rev(entry.slug))
    assert hit == {"bike"}


def test_prose_only_hits_count_for_less():
    # the same two words, in the name vs only in the summary
    named = CatalogService(
        _FakeCatalog([(_entry("x.FloodRisk"), [_rev("x.FloodRisk")])]), flow_store=None
    ).match("flood risk")
    prose = CatalogService(
        _FakeCatalog([(_entry("x.Y"), [_rev("x.Y", summary="flood risk")])]), flow_store=None
    ).match("flood risk")
    assert named["best"]["confidence"] == 1.0
    assert prose["best"]["confidence"] == 0.75
    assert prose["verdict"] == "reuse"  # a summary that answers in full still reuses


def test_match_leaves_libraries_out_unless_asked():
    lib = CatalogEntry(
        slug="pkg", title="", description="", tags=[], latest_version=1, kind="library"
    )
    svc = CatalogService(
        _FakeCatalog([(lib, [_rev("pkg", facets=["osm.Supermarket.FindAreas"])])]),
        flow_store=None,
    )
    assert svc.match("supermarket areas")["count"] == 0
    assert svc.match("supermarket areas", kind="library")["best"]["slug"] == "pkg"


class _FakeEmbedder:
    """Vectors over a tiny concept vocabulary, so "directions" and "route"
    land together though they share no word."""

    name = "fake"
    _CONCEPTS = (("route", "directions", "drive"), ("park", "green"), ("water", "lake"))

    def _vec(self, text):
        t = text.lower()
        return [float(any(w in t for w in group)) for group in self._CONCEPTS] + [0.01]

    def embed_query(self, text):
        return self._vec(text)

    def embed_passages(self, texts):
        return [self._vec(t) for t in texts]


def _semantic_service():
    pairs = [
        (_entry("osm.RouteViaAPI"), [_rev("osm.RouteViaAPI")]),
        (_entry("osm.AnalyzeParks"), [_rev("osm.AnalyzeParks")]),
    ]
    return CatalogService(_FakeCatalog(pairs), flow_store=None)


def test_semantic_finds_a_workflow_sharing_no_word():
    svc = _semantic_service()
    assert svc.match("driving directions to Bern")["count"] == 0  # words alone: nothing
    res = svc.match("driving directions to Bern", embedder=_FakeEmbedder())
    assert res["semantic_model"] == "fake"
    assert res["best"]["slug"] == "osm.RouteViaAPI"
    assert res["best"]["word_confidence"] == 0.0
    assert res["best"]["semantic"] == 1.0
    # blended, never semantic alone: half weight cannot reach reuse by itself
    assert res["best"]["confidence"] == 0.5
    assert res["verdict"] == "review"


def test_no_embedder_means_words_only():
    res = _semantic_service().match("analyze parks")
    assert res["semantic_model"] is None
    assert "semantic" not in res["best"]
    assert res["best"]["confidence"] == res["best"]["word_confidence"] == 1.0


def test_match_verdict_thresholds():
    assert _match_verdict(0.6) == "reuse"
    assert _match_verdict(0.45) == "review"
    assert _match_verdict(0.2) == "author_new"


def _entry(slug, title="", desc="", tags=None):
    return CatalogEntry(slug=slug, title=title, description=desc, tags=tags or [], latest_version=1)


def _rev(slug, summary="", facets=None, version=1, status=STATUS_PUBLISHED):
    return CatalogRevision(
        revision_id=f"{slug}-r{version}",
        slug=slug,
        version=version,
        content_hash="h",
        ffl_source="",
        flow_id="f",
        entry_workflow=f"x.{slug}",
        workflow_id="w",
        param_schema=[{"name": "region", "type": "String", "default": "California"}],
        facets_used=facets or [],
        status=status,
        summary=summary,
    )


def test_match_score_weights_summary_over_description():
    entry = _entry("x", title="X", desc="supermarket")
    rev_summary = _rev("x", summary="supermarket")
    rev_desc = CatalogRevision(
        revision_id="y",
        slug="x",
        version=1,
        content_hash="h",
        ffl_source="",
        flow_id="f",
        entry_workflow="x",
        workflow_id="w",
        summary="",
    )
    # term in the authoring summary scores higher than the same term only in description.
    s_summary, _, _ = _match_score(["supermarket"], _entry("x"), rev_summary)
    s_desc, _, _ = _match_score(["supermarket"], entry, rev_desc)
    assert s_summary > s_desc


# --- match() over a fake catalog ----------------------------------------------


class _FakeCatalog:
    def __init__(self, pairs):
        self._pairs = pairs  # list[(entry, [revs])]

    def list_entries(self):
        return [e for e, _ in self._pairs]

    def get_revisions_for_slug(self, slug):
        for e, revs in self._pairs:
            if e.slug == slug:
                return revs
        return []

    def get_revision_by_version(self, slug, version):
        for _e, revs in self._pairs:
            for r in revs:
                if r.slug == slug and r.version == version:
                    return r
        return None


def _service():
    pairs = [
        (
            _entry("food-deserts", title="Food deserts", tags=["spatial", "health"]),
            [
                _rev(
                    "food-deserts",
                    summary="Map the populated areas that lie beyond walking distance of a supermarket.",
                    facets=["osm.Spatial.BeyondDistance"],
                )
            ],
        ),
        (
            _entry("interstate-freeways", title="Interstate freeways", tags=["roads"]),
            [
                _rev(
                    "interstate-freeways",
                    summary="Map the California interstate freeway network from the road extracts.",
                    facets=["osm.Filters.FilterGeoJSONByTagPrefix"],
                )
            ],
        ),
    ]
    return CatalogService(_FakeCatalog(pairs), flow_store=None)


def test_match_reuses_on_strong_intent_overlap():
    res = _service().match("map areas beyond walking distance from a supermarket")
    assert res["verdict"] == "reuse"
    assert res["best"]["slug"] == "food-deserts"
    assert res["best"]["confidence"] >= 0.6
    # the candidate exposes the recorded intent + the params to fill
    assert "supermarket" in res["best"]["summary"]
    assert res["best"]["param_schema"][0]["name"] == "region"


def test_match_author_new_when_nothing_relevant():
    res = _service().match("compute tidal current forecasts for harbor buoys")
    assert res["verdict"] == "author_new"
    assert res["best"] is None and res["count"] == 0


def test_match_ranks_the_more_relevant_entry_first():
    res = _service().match("california freeway road network")
    assert res["candidates"][0]["slug"] == "interstate-freeways"


def test_match_kind_filter():
    res = _service().match("supermarket areas", kind="library")  # entries are workflows
    assert res["count"] == 0 and res["verdict"] == "author_new"
