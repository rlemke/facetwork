"""Drift re-validation: recompile a frozen catalog revision with today's
compiler and judge it only on what its entry workflow reaches.

See docs/architecture/catalog-drift-revalidation.md. The motivating
measurement: a package library with 11 failing declarations out of 987 made
all 125 thin entries pinned to it fail a whole-program compile, while only
about 12 of them reach a failing declaration.
"""

from __future__ import annotations

from facetwork.catalog import CatalogService, InMemoryCatalogStore, drift
from facetwork.catalog.drift import OWN_SOURCE, STATE_FAIL, STATE_OK, STATE_UNKNOWN
from facetwork.runtime import MemoryStore


class _FlowStore(MemoryStore):
    """MemoryStore + in-memory flow/workflow CRUD (as in test_catalog.py)."""

    def __init__(self):
        super().__init__()
        self._flow_defs = {}
        self._wf_defs = {}

    def save_flow(self, flow):
        self._flow_defs[flow.uuid] = flow

    def get_flow(self, flow_id):
        return self._flow_defs.get(flow_id)

    def save_workflow(self, wf):
        self._wf_defs[wf.uuid] = wf

    def get_workflow(self, workflow_id):
        return self._wf_defs.get(workflow_id)


def _svc() -> CatalogService:
    return CatalogService(InMemoryCatalogStore(), _FlowStore())


# One library, two workflows. Bad yields a step that does not exist
# (REF_UNDEFINED_STEP); Good never touches Bad.
LIB = """namespace drift.lib {
    event facet Fetch(x: String) => (y: String)
    workflow Good(x: String = "a") => (y: String) andThen {
        s = Fetch(x = $.x)
        yield Good(y = s.y)
    }
    workflow Bad(x: String = "a") => (y: String) andThen {
        s = Fetch(x = $.x)
        yield Bad(y = nosuch.y)
    }
}"""

# Broken helper facet reached only through a call from Outer.
LIB_TRANSITIVE = """namespace drift.deep {
    event facet Fetch(x: String) => (y: String)
    facet Helper(x: String) => (y: String) andThen {
        s = Fetch(x = $.x)
        yield Helper(y = gone.y)
    }
    workflow Outer(x: String = "a") => (y: String) andThen {
        h = Helper(x = $.x)
        yield Outer(y = h.y)
    }
    workflow Untouched(x: String = "a") => (y: String) andThen {
        s = Fetch(x = $.x)
        yield Untouched(y = s.y)
    }
}"""


def _as_saved(src: str) -> str:
    """The version of a test library that compiled when it was saved: the
    deliberate breakage in each fixture undone."""
    return (
        src.replace("nosuch.y", "s.y")
        .replace("gone.y", "s.y")
        .replace("\n    use no.such.namespace", "")
    )


def _lib_and_thin(svc, lib_slug: str, lib_src: str, entries: list[str]) -> dict:
    """Save a library and one thin workflow entry per name (empty own FFL, a
    single pin on the library) — the shape import-package produces.

    The drift case is a library that compiled when it was saved and does not
    compile under today's rules. Rules cannot be rolled back in a test, so the
    library and its thin entries are saved (and the library published) from a
    version that compiles, and the stored library FFL is then replaced with
    ``lib_src``: exactly what the check sees in production, a frozen body
    today's validator rejects. Check records written by those saves are then
    dropped, modelling revisions that predate the drift check.
    """
    saved = svc.save(lib_slug, ffl_source=_as_saved(lib_src), kind="library")
    assert saved.ok and saved.is_valid, saved
    svc.publish(lib_slug)
    out = {}
    for name in entries:
        r = svc.save(
            f"{lib_slug}.{name}",
            ffl_source="",
            depends_on=[{"slug": lib_slug}],
            entry_workflow=name,
        )
        assert r.ok and r.is_valid, r
        out[name] = svc._catalog.get_revision(r.revision_id)
    lib_rev = svc._catalog.get_revision(saved.revision_id)
    lib_rev.ffl_source = lib_src
    svc._catalog.save_revision(lib_rev)
    svc._catalog._checks.clear()
    return out


def test_thin_entry_is_not_blamed_for_a_declaration_it_never_reaches():
    svc = _svc()
    revs = _lib_and_thin(svc, "drift.lib", LIB, ["Good", "Bad"])

    good = svc.check_compile(revs["Good"])
    assert good.state == STATE_OK
    assert good.findings == []
    # The program still has the error; the verdict says so rather than hiding it.
    assert good.program_errors == 1

    bad = svc.check_compile(revs["Bad"])
    assert bad.state == STATE_FAIL
    assert [f.decl for f in bad.findings] == ["drift.lib.Bad"]
    assert bad.findings[0].rule_id == "REF_UNDEFINED_STEP"
    assert bad.findings[0].source == "drift.lib"  # the library, not "(own)"
    assert bad.findings[0].docs_uri == "fw://docs/rules/REF_UNDEFINED_STEP"


def test_a_failure_reached_through_a_called_facet_counts():
    svc = _svc()
    revs = _lib_and_thin(svc, "drift.deep", LIB_TRANSITIVE, ["Outer", "Untouched"])

    outer = svc.check_compile(revs["Outer"])
    assert outer.state == STATE_FAIL
    assert [f.decl for f in outer.findings] == ["drift.deep.Helper"]

    assert svc.check_compile(revs["Untouched"]).state == STATE_OK


def test_library_is_judged_on_every_declaration():
    svc = _svc()
    r = svc.save("drift.lib", ffl_source=LIB, kind="library")
    verdict = svc.check_compile(svc._catalog.get_revision(r.revision_id))
    assert verdict.state == STATE_FAIL
    assert {f.decl for f in verdict.findings} == {"drift.lib.Bad"}


def test_an_error_outside_every_declaration_fails_every_entry():
    # A namespace-level `use` of a namespace that does not exist belongs to
    # no declaration. It cannot be ruled out for any entry, so it counts
    # against all of them instead of being dropped.
    src = LIB.replace("namespace drift.lib {", "namespace drift.lib {\n    use no.such.namespace")
    svc = _svc()
    revs = _lib_and_thin(svc, "drift.lib", src, ["Good"])
    verdict = svc.check_compile(revs["Good"])
    assert verdict.state == STATE_FAIL
    assert any(f.decl is None and f.rule_id == "USE_UNKNOWN_NAMESPACE" for f in verdict.findings)


def test_own_source_findings_are_labelled_own():
    svc = _svc()
    r = svc.save("drift.own", ffl_source=LIB, entry_workflow="Bad")
    verdict = svc.check_compile(svc._catalog.get_revision(r.revision_id))
    assert verdict.state == STATE_FAIL
    assert verdict.findings[0].source == OWN_SOURCE


def test_an_entry_missing_from_todays_compile_is_unknown_not_ok():
    svc = _svc()
    revs = _lib_and_thin(svc, "drift.lib", LIB, ["Good"])
    rev = revs["Good"]
    rev.entry_workflow = "drift.lib.Vanished"
    verdict = svc.check_compile(rev)
    assert verdict.state == STATE_UNKNOWN
    assert "Vanished" in verdict.reason


def test_a_missing_pinned_revision_is_unknown():
    svc = _svc()
    revs = _lib_and_thin(svc, "drift.lib", LIB, ["Good"])
    rev = revs["Good"]
    rev.depends_on[0].revision_id = "does-not-exist"
    verdict = svc.check_compile(rev)
    assert verdict.state == STATE_UNKNOWN
    assert "missing" in verdict.reason


def test_a_parse_error_fails():
    assert (
        drift.judge_entry(
            drift.compile_program([(OWN_SOURCE, "namespace x { workflow }")]), "x.W"
        ).state
        == STATE_FAIL
    )


def test_short_name_prefers_the_callers_own_namespace():
    # Two namespaces each declare Helper; only drift.b's is broken. a.W's bare
    # `Helper(...)` means its own. Following every Helper would blame a.W for
    # b's error.
    src = """namespace drift.b {
        event facet Fetch(x: String) => (y: String)
        facet Helper(x: String) => (y: String) andThen {
            s = Fetch(x = $.x)
            yield Helper(y = gone.y)
        }
    }
    namespace drift.a {
        event facet Fetch(x: String) => (y: String)
        facet Helper(x: String) => (y: String) andThen {
            s = Fetch(x = $.x)
            yield Helper(y = s.y)
        }
        workflow W(x: String = "a") => (y: String) andThen {
            h = Helper(x = $.x)
            yield W(y = h.y)
        }
    }"""
    check = drift.compile_program([(OWN_SOURCE, src)])
    assert len(check.findings) == 1
    assert check.findings[0].decl == "drift.b.Helper"
    assert drift.judge_entry(check, "drift.a.W").state == STATE_OK


def test_revisions_sharing_a_library_compile_it_once(monkeypatch):
    svc = _svc()
    revs = _lib_and_thin(svc, "drift.lib", LIB, ["Good", "Bad"])
    calls = []
    real = drift.compile_program

    def counting(sources):
        calls.append(1)
        return real(sources)

    monkeypatch.setattr(drift, "compile_program", counting)
    cache: dict = {}
    assert svc.check_compile(revs["Good"], cache=cache).state == STATE_OK
    assert svc.check_compile(revs["Bad"], cache=cache).state == STATE_FAIL
    assert len(calls) == 1


def test_check_compile_never_mutates_the_revision():
    svc = _svc()
    revs = _lib_and_thin(svc, "drift.lib", LIB, ["Bad"])
    rev = revs["Bad"]
    before = (rev.is_valid, rev.status, rev.warnings[:], rev.flow_id, rev.content_hash)
    svc.check_compile(rev)
    stored = svc._catalog.get_revision(rev.revision_id)
    assert (
        stored.is_valid,
        stored.status,
        stored.warnings,
        stored.flow_id,
        stored.content_hash,
    ) == before


# ---------------------------------------------------------------------------
# Check records: what is stored, and what survives a re-check
# ---------------------------------------------------------------------------


def _record(svc, slug):
    return [r for r in svc.check_revisions([slug], now_ms=1000) if r.slug == slug][0]


def test_check_revisions_records_a_verdict_per_revision():
    svc = _svc()
    _lib_and_thin(svc, "drift.lib", LIB, ["Good", "Bad"])
    recs = {r.slug: r for r in svc.check_revisions(now_ms=1000)}
    assert recs["drift.lib.Good"].stale is False
    assert recs["drift.lib.Bad"].stale is True
    assert recs["drift.lib.Bad"].stale_since == 1000
    assert recs["drift.lib.Bad"].compile["findings"][0]["decl"] == "drift.lib.Bad"
    assert recs["drift.lib"].stale is True  # the library itself, judged whole
    stored = svc._catalog.get_check(recs["drift.lib.Bad"].revision_id)
    assert stored is not None and stored.stale
    assert "facetwork_version" in stored.checker


def test_no_record_writes_nothing():
    svc = _svc()
    _lib_and_thin(svc, "drift.lib", LIB, ["Bad"])
    svc.check_revisions(record=False)
    assert svc._catalog.list_checks() == []


def test_stale_since_survives_a_recheck_and_clears_when_fixed():
    svc = _svc()
    revs = _lib_and_thin(svc, "drift.lib", LIB, ["Bad"])
    rid = revs["Bad"].revision_id
    svc.check_revisions(["drift.lib.Bad"], now_ms=1000)
    again = svc.check_revisions(["drift.lib.Bad"], now_ms=5000)[0]
    assert again.stale_since == 1000  # not reset by the second look
    assert again.checked_at == 5000

    # Fix the library underneath (as a newer compiler accepting it would).
    lib = svc._catalog.get_revision(revs["Bad"].depends_on[0].revision_id)
    lib.ffl_source = LIB.replace("nosuch.y", "s.y")
    svc._catalog.save_revision(lib)
    fixed = svc.check_revisions(["drift.lib.Bad"], now_ms=9000)[0]
    assert fixed.revision_id == rid
    assert fixed.stale is False and fixed.stale_since is None


def test_acknowledgement_survives_while_stale_and_clears_on_recovery():
    svc = _svc()
    revs = _lib_and_thin(svc, "drift.lib", LIB, ["Bad"])
    rec = svc.check_revisions(["drift.lib.Bad"], now_ms=1000)[0]
    rec.acknowledged = {"by": "someone", "at": 1500, "note": "fix pending"}
    svc._catalog.save_check(rec)

    assert svc.check_revisions(["drift.lib.Bad"], now_ms=2000)[0].acknowledged is not None

    lib = svc._catalog.get_revision(revs["Bad"].depends_on[0].revision_id)
    lib.ffl_source = LIB.replace("nosuch.y", "s.y")
    svc._catalog.save_revision(lib)
    assert svc.check_revisions(["drift.lib.Bad"], now_ms=3000)[0].acknowledged is None


def test_an_unknown_verdict_keeps_what_was_known():
    svc = _svc()
    revs = _lib_and_thin(svc, "drift.lib", LIB, ["Bad"])
    svc.check_revisions(["drift.lib.Bad"], now_ms=1000)
    # The pinned library vanishes: today's check cannot say anything.
    rev = svc._catalog.get_revision(revs["Bad"].revision_id)
    rev.depends_on[0].revision_id = "gone"
    svc._catalog.save_revision(rev)
    rec = svc.check_revisions(["drift.lib.Bad"], now_ms=2000)[0]
    assert rec.compile["state"] == STATE_UNKNOWN
    assert rec.stale is True and rec.stale_since == 1000


def test_cli_check_prints_only_what_is_not_current(capsys):
    import argparse

    from facetwork.catalog.cli import _cmd_check

    svc = _svc()
    _lib_and_thin(svc, "drift.lib", LIB, ["Good", "Bad"])
    rc = _cmd_check(svc, argparse.Namespace(slug=[], json=False, no_record=False))
    out = capsys.readouterr().out
    assert rc == 0
    assert "STALE    drift.lib.Bad v1" in out
    assert "REF_UNDEFINED_STEP in drift.lib.Bad" in out
    assert "drift.lib.Good" not in out
    assert "checked 3 revision(s)" in out


# ---------------------------------------------------------------------------
# Consumers: run refuses a stale body, match never says "reuse" for one
# ---------------------------------------------------------------------------


def _published_thin(svc, name):
    revs = _lib_and_thin(svc, "drift.lib", LIB, [name])
    svc.publish(f"drift.lib.{name}")
    return revs[name]


def test_run_refuses_a_revision_that_no_longer_compiles():
    import pytest

    from facetwork.catalog import CatalogRunBlocked

    svc = _svc()
    _published_thin(svc, "Bad")
    with pytest.raises(CatalogRunBlocked) as e:
        svc.run("drift.lib.Bad")
    msg = str(e.value)
    assert "no longer compiles" in msg
    assert "REF_UNDEFINED_STEP in drift.lib.Bad" in msg
    assert "allow_stale" in msg


def test_allow_stale_runs_it_anyway():
    svc = _svc()
    _published_thin(svc, "Bad")
    res = svc.run("drift.lib.Bad", allow_stale=True)
    assert res["runner_id"]


def test_run_of_a_current_thin_entry_is_not_blocked_by_its_librarys_other_errors():
    svc = _svc()
    _published_thin(svc, "Good")
    assert svc.run("drift.lib.Good")["runner_id"]


def test_match_demotes_a_stale_best_candidate_to_review():
    svc = _svc()
    _lib_and_thin(svc, "drift.lib", LIB, ["Bad"])
    entry = svc._catalog.get_entry("drift.lib.Bad")
    entry.title = "geocode addresses into points"
    svc._catalog.save_entry(entry)
    svc.check_revisions()
    res = svc.match("geocode addresses into points")
    assert res["best"]["slug"] == "drift.lib.Bad"
    assert res["best"]["drift"]["state"] == "stale"
    assert res["verdict"] == "review"
    assert "no longer compiles" in res["verdict_reason"]


def test_match_still_reuses_a_current_candidate():
    svc = _svc()
    _lib_and_thin(svc, "drift.lib", LIB, ["Good"])
    entry = svc._catalog.get_entry("drift.lib.Good")
    entry.title = "geocode addresses into points"
    svc._catalog.save_entry(entry)
    svc.check_revisions()
    res = svc.match("geocode addresses into points")
    assert res["verdict"] == "reuse"
    assert res["best"]["drift"]["state"] == "current"


def test_a_never_checked_revision_reads_unknown_not_current():
    svc = _svc()
    _lib_and_thin(svc, "drift.lib", LIB, ["Good"])  # drops the save-time checks
    assert svc.get("drift.lib.Good")["drift"]["state"] == "unknown"


def test_save_records_a_first_verdict():
    svc = _svc()
    r = svc.save("drift.own", ffl_source=LIB, entry_workflow="Good")
    rec = svc._catalog.get_check(r.revision_id)
    assert rec is not None and rec.compile["state"] == STATE_OK
