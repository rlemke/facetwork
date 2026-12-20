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

"""Regression suite for reuse-first catalog matching (``fw_catalog_match``).

The free, deterministic first arm of the composition evaluation harness
(agentic-landscape-2026.md, item 7): a fixed set of natural-language requests,
each labelled with the catalog workflows that would answer it (or none), run
through :meth:`CatalogService.match` and scored.

Three kinds of case, reported separately because they fail for different reasons:

- ``literal``: the request uses the workflow's own words. Measures the floor.
- ``paraphrase``: the same intent in other words. This is what a person or a
  model actually types, and what "matched by intent" has to mean.
- ``negative``: nothing in the catalog answers it. Often shares a word with a
  workflow ("train a neural network", "map of tidal currents"), so it measures
  false reuse, the costly error: a reuse verdict runs the wrong workflow.

Verdicts are scored on the matcher's own judgement (``intent_verdict``, from
the best candidate's term coverage). A reuse that ``match`` then downgrades to
review because the workflow is stale or unservable is reported as downgraded,
not as a matcher error: the request was understood, the fleet just cannot run it.

By default it runs against a frozen snapshot of the catalog, so it needs no
database and gives the same numbers on every machine (the CI regression gate).
``--live`` judges the catalog actually stored. See
docs/architecture/catalog-match-eval.md.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from facetwork.catalog.entities import KIND_LIBRARY, CatalogEntry, CatalogRevision
from facetwork.catalog.service import CatalogService, _match_verdict

EVAL_DIR = Path(__file__).resolve().parents[2] / "evals" / "catalog-match"
CASES_PATH = EVAL_DIR / "cases.json"
SNAPSHOT_PATH = EVAL_DIR / "catalog_snapshot.json"
BASELINE_PATH = EVAL_DIR / "baseline.json"
#: The semantic arm's baseline (``--semantic``), kept apart: it depends on an
#: optional model, so the word-only baseline stays the gate everywhere.
SEMANTIC_BASELINE_PATH = EVAL_DIR / "baseline.semantic.json"

KINDS = ("literal", "paraphrase", "negative")
VERDICTS = ("reuse", "review", "author_new")

#: Metrics a change may not make worse (higher is better), and the one it may
#: not raise (false reuse). Used by --check against the baseline.
_HIGHER_IS_BETTER = ("top1", "top5", "verdict")
_LOWER_IS_BETTER = ("false_reuse",)


@dataclass
class Case:
    """One labelled request."""

    id: str
    request: str
    kind: str
    expect_verdict: str
    expect_slugs: list[str] = field(default_factory=list)
    note: str = ""


@dataclass
class CaseResult:
    """What the matcher did with one case, and how that scores."""

    case: Case
    verdict: str  # what match() returned
    intent_verdict: str  # from coverage alone, before stale/unservable downgrades
    best: str | None
    confidence: float
    candidates: list[str]
    unscorable: list[str]  # expected slugs not in this catalog
    labels: list[str]  # error labels; empty = correct

    @property
    def ok(self) -> bool:
        return not self.labels

    def to_dict(self) -> dict:
        return {
            "id": self.case.id,
            "kind": self.case.kind,
            "request": self.case.request,
            "expect_verdict": self.case.expect_verdict,
            "expect_slugs": self.case.expect_slugs,
            "verdict": self.verdict,
            "intent_verdict": self.intent_verdict,
            "best": self.best,
            "confidence": self.confidence,
            "candidates": self.candidates,
            "unscorable": self.unscorable,
            "labels": self.labels,
        }


# --- inputs -------------------------------------------------------------------


def load_cases(path: Path = CASES_PATH) -> list[Case]:
    """Read and validate the gold set. A malformed case is an error, not a skip:
    a silently dropped case raises every score."""
    raw = json.loads(Path(path).read_text())
    cases: list[Case] = []
    seen: set[str] = set()
    for i, c in enumerate(raw.get("cases", [])):
        case = Case(
            id=str(c["id"]),
            request=str(c["request"]),
            kind=str(c["kind"]),
            expect_verdict=str(c["expect_verdict"]),
            expect_slugs=list(c.get("expect_slugs") or []),
            note=str(c.get("note", "")),
        )
        if case.id in seen:
            raise ValueError(f"case {i}: duplicate id {case.id!r}")
        seen.add(case.id)
        if case.kind not in KINDS:
            raise ValueError(f"case {case.id}: kind {case.kind!r} not in {KINDS}")
        if case.expect_verdict not in VERDICTS:
            raise ValueError(f"case {case.id}: verdict {case.expect_verdict!r} not in {VERDICTS}")
        if (case.kind == "negative") != (case.expect_verdict == "author_new"):
            raise ValueError(f"case {case.id}: a negative case expects author_new, and only it")
        if (case.kind == "negative") == bool(case.expect_slugs):
            raise ValueError(
                f"case {case.id}: a negative case names no slug; every other case names one"
            )
        cases.append(case)
    return cases


def snapshot_catalog(service: CatalogService) -> dict:
    """The parts of the catalog the matcher reads, one resolved revision per
    entry. Libraries are kept although no case can name one: ``match`` must
    leave them out, and only a snapshot that holds them can show it does. FFL
    bodies and parameter defaults are left out: the matcher never reads them,
    and defaults can hold site values (URLs, paths)."""
    rows: list[dict] = []
    for e in service._catalog.list_entries():
        rev = service._resolve_revision(e.slug, None, prefer_published=False)
        if rev is None:
            continue
        rows.append(
            {
                "entry": {
                    "slug": e.slug,
                    "kind": e.kind,
                    "title": e.title,
                    "description": e.description,
                    "tags": list(e.tags or []),
                },
                "revision": {
                    "version": rev.version,
                    "status": rev.status,
                    "entry_workflow": rev.entry_workflow,
                    "summary": rev.summary,
                    "facets_used": list(rev.facets_used or []),
                    "params": [p.get("name") for p in rev.param_schema or []],
                },
            }
        )
    rows.sort(key=lambda r: r["entry"]["slug"])
    return {"format": 1, "entries": rows}


class _SnapshotCatalog:
    """A read-only catalog store over a snapshot (the matcher's read surface)."""

    def __init__(self, snap: dict) -> None:
        self._entries: list[CatalogEntry] = []
        self._revs: dict[str, CatalogRevision] = {}
        for row in snap.get("entries", []):
            e, r = row["entry"], row["revision"]
            slug = e["slug"]
            self._entries.append(
                CatalogEntry(
                    slug=slug,
                    kind=e.get("kind") or "workflow",
                    title=e.get("title", ""),
                    description=e.get("description", ""),
                    tags=list(e.get("tags") or []),
                    latest_version=int(r.get("version", 1)),
                )
            )
            self._revs[slug] = CatalogRevision(
                revision_id=f"{slug}@{r.get('version', 1)}",
                slug=slug,
                version=int(r.get("version", 1)),
                content_hash="",
                ffl_source="",
                flow_id="",
                entry_workflow=r.get("entry_workflow", ""),
                workflow_id="",
                param_schema=[
                    {"name": n, "type": "Any", "default": None} for n in r.get("params", [])
                ],
                facets_used=list(r.get("facets_used") or []),
                status=r.get("status", "published"),
                summary=r.get("summary", ""),
            )

    def list_entries(self) -> list[CatalogEntry]:
        return list(self._entries)

    def get_revisions_for_slug(self, slug: str) -> list[CatalogRevision]:
        rev = self._revs.get(slug)
        return [rev] if rev else []

    def get_revision_by_version(self, slug: str, version: int) -> CatalogRevision | None:
        rev = self._revs.get(slug)
        return rev if rev and rev.version == version else None

    def get_check(self, revision_id: str) -> None:
        return None


def service_from_snapshot(snap: dict) -> CatalogService:
    """A CatalogService that matches against a snapshot and sees no fleet, so
    drift and serve read unknown and never downgrade a verdict."""
    return CatalogService(_SnapshotCatalog(snap), flow_store=None)  # type: ignore[arg-type]


# --- scoring --------------------------------------------------------------------


def score_case(case: Case, res: dict, known: set[str]) -> CaseResult:
    """Label one match() result against its case.

    Labels (a case can carry several):
    - false_reuse: intent verdict reuse, and the best candidate is not one the
      case accepts (always, for a negative). The costly error.
    - wrong_top: an accepted workflow is among the candidates, but not first.
    - not_found: no accepted workflow is among the candidates.
    - missed_reuse: the right workflow is first but the verdict is weaker than
      expected (review or author_new instead of reuse).
    - over_cautious: a negative got review instead of author_new (mild: a person
      looks and moves on).
    """
    best = res.get("best")
    best_slug = best["slug"] if best else None
    conf = float(best["confidence"]) if best else 0.0
    cands = [c["slug"] for c in res.get("candidates") or []]
    intent = res.get("intent_verdict") or (
        _match_verdict(conf) if res.get("terms") and best else "author_new"
    )
    accepted = [s for s in case.expect_slugs if s in known]
    unscorable = [s for s in case.expect_slugs if s not in known]
    labels: list[str] = []
    if case.kind == "negative":
        if intent == "reuse":
            labels.append("false_reuse")
        elif intent == "review":
            labels.append("over_cautious")
    elif accepted:
        top_ok = best_slug in accepted
        if intent == "reuse" and not top_ok:
            labels.append("false_reuse")
        if not top_ok:
            labels.append("wrong_top" if any(s in accepted for s in cands) else "not_found")
        elif _strength(intent) < _strength(case.expect_verdict):
            labels.append("missed_reuse")
    return CaseResult(
        case=case,
        verdict=str(res.get("verdict")),
        intent_verdict=intent,
        best=best_slug,
        confidence=conf,
        candidates=cands,
        unscorable=unscorable,
        labels=labels,
    )


def _strength(verdict: str) -> int:
    return {"author_new": 0, "review": 1, "reuse": 2}[verdict]


def evaluate(
    service: CatalogService, cases: list[Case], *, limit: int = 5, embedder: Any = None
) -> dict:
    """Run every case and aggregate. Returns {metrics, by_kind, results, ...}."""
    # What match() can return: workflow entries with a live (non-retired) revision.
    known = {
        e.slug
        for e in service._catalog.list_entries()
        if e.kind != KIND_LIBRARY
        and service._resolve_revision(e.slug, None, prefer_published=False) is not None
    }
    results = [
        score_case(c, service.match(c.request, limit=limit, embedder=embedder), known)
        for c in cases
    ]
    return {
        "metrics": _metrics(results),
        "by_kind": {k: _metrics([r for r in results if r.case.kind == k]) for k in KINDS},
        "catalog_size": len(known),
        "results": results,
    }


def _metrics(results: list[CaseResult]) -> dict:
    """top1/top5 over positive cases whose answer is in this catalog; verdict
    (the right decision, and for reuse the right workflow) over all scorable
    cases; counts of each label."""
    pos = [
        r
        for r in results
        if r.case.kind != "negative" and len(r.unscorable) < len(r.case.expect_slugs)
    ]
    scorable = pos + [r for r in results if r.case.kind == "negative"]
    top1 = sum(1 for r in pos if r.best in r.case.expect_slugs)
    top5 = sum(1 for r in pos if any(s in r.case.expect_slugs for s in r.candidates))
    # A verdict is right when the decision is: "reuse" pointing at the wrong
    # workflow is a wrong decision even though the word matches.
    verdict = sum(
        1
        for r in scorable
        if r.intent_verdict == r.case.expect_verdict
        and (r.intent_verdict != "reuse" or r.best in r.case.expect_slugs)
    )
    labels: dict[str, int] = {}
    for r in results:
        for lab in r.labels:
            labels[lab] = labels.get(lab, 0) + 1
    return {
        "cases": len(results),
        "scorable": len(scorable),
        "unscorable": len(results) - len(scorable),
        "top1": _ratio(top1, len(pos)),
        "top5": _ratio(top5, len(pos)),
        "verdict": _ratio(verdict, len(scorable)),
        "false_reuse": labels.get("false_reuse", 0),
        "downgraded": sum(1 for r in results if r.verdict != r.intent_verdict),
        "labels": dict(sorted(labels.items())),
    }


def _ratio(n: int, d: int) -> float:
    return round(n / d, 3) if d else 0.0


def compare(metrics: dict, by_kind: dict, baseline: dict) -> list[str]:
    """Regressions against a baseline: any guarded metric that got worse,
    overall or for one kind of case. Empty = no regression."""
    out: list[str] = []
    scopes = [("all", metrics, baseline.get("metrics", {}))] + [
        (k, by_kind.get(k, {}), baseline.get("by_kind", {}).get(k, {})) for k in KINDS
    ]
    for scope, cur, base in scopes:
        for m in _HIGHER_IS_BETTER:
            if m in base and cur.get(m, 0.0) < base[m]:
                out.append(f"{scope}: {m} {base[m]:.3f} -> {cur.get(m, 0.0):.3f}")
        for m in _LOWER_IS_BETTER:
            if m in base and cur.get(m, 0) > base[m]:
                out.append(f"{scope}: {m} {base[m]} -> {cur.get(m, 0)}")
    return out


def baseline_of(report: dict) -> dict:
    """The part of a report a baseline keeps."""
    strip = ("labels", "downgraded")
    return {
        "metrics": {k: v for k, v in report["metrics"].items() if k not in strip},
        "by_kind": {
            k: {m: v for m, v in d.items() if m not in strip} for k, d in report["by_kind"].items()
        },
    }


# --- output -------------------------------------------------------------------


def format_report(report: dict, *, show: str = "failures") -> str:
    """Plain-text report: the headline, one row per kind, then the cases."""
    m = report["metrics"]
    lines = [
        f"catalog match eval: {m['cases']} cases against {report['catalog_size']} workflows"
        f" ({report.get('source', '?')})",
        "",
        f"{'':12}{'cases':>6}{'top-1':>8}{'top-5':>8}{'verdict':>9}{'false reuse':>13}",
    ]
    for scope, d in [("all", m)] + [(k, report["by_kind"][k]) for k in KINDS]:
        t1 = "-" if scope == "negative" else f"{d['top1']:.0%}"
        t5 = "-" if scope == "negative" else f"{d['top5']:.0%}"
        lines.append(
            f"{scope:12}{d['cases']:>6}{t1:>8}{t5:>8}{d['verdict']:>9.0%}{d['false_reuse']:>13}"
        )
    if m["unscorable"]:
        lines.append(
            f"\n{m['unscorable']} case(s) unscorable: their workflow is not in this catalog"
        )
    if m["downgraded"]:
        lines.append(
            f"{m['downgraded']} verdict(s) downgraded by match() for a stale or unservable"
            " workflow (scored on intent, not counted as errors)"
        )
    if m["labels"]:
        lines.append("errors: " + ", ".join(f"{k} {v}" for k, v in m["labels"].items()))
    rows = [r for r in report["results"] if show == "all" or not r.ok or r.unscorable]
    if rows and show != "none":
        lines.append("")
        for r in rows:
            mark = "ok  " if r.ok else "FAIL"
            lines.append(f"{mark} {r.case.id:6} [{r.case.kind}] {r.case.request}")
            want = ", ".join(r.case.expect_slugs) or "(nothing)"
            lines.append(f"       want {r.case.expect_verdict} {want}")
            lines.append(
                f"       got  {r.intent_verdict} {r.best or '-'} ({r.confidence:.2f})"
                + (f"  [{', '.join(r.labels)}]" if r.labels else "")
            )
            if r.unscorable:
                lines.append(f"       not in catalog: {', '.join(r.unscorable)}")
    return "\n".join(lines)


def report_json(report: dict) -> dict:
    return {
        "source": report.get("source"),
        "catalog_size": report["catalog_size"],
        "metrics": report["metrics"],
        "by_kind": report["by_kind"],
        "results": [r.to_dict() for r in report["results"]],
    }


# --- CLI ------------------------------------------------------------------------


def add_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--live", action="store_true", help="judge the stored catalog (MongoDB), not the snapshot"
    )
    p.add_argument("--cases", default=str(CASES_PATH), help="gold set (JSON)")
    p.add_argument("--snapshot", default=str(SNAPSHOT_PATH), help="catalog snapshot (JSON)")
    p.add_argument("--baseline", default=None, help="baseline metrics (JSON)")
    p.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if any guarded metric is worse than the baseline",
    )
    p.add_argument(
        "--write-baseline", action="store_true", help="record these metrics as the baseline"
    )
    p.add_argument(
        "--write-snapshot",
        action="store_true",
        help="refresh the snapshot from the stored catalog (implies --live)",
    )
    p.add_argument(
        "--semantic",
        action="store_true",
        help="blend in semantic similarity (needs fastembed); judged against "
        "baseline.semantic.json unless --baseline is given",
    )
    p.add_argument("--show", choices=("failures", "all", "none"), default="failures")
    p.add_argument("--json", action="store_true")


def run(args: argparse.Namespace, live_service: Any = None) -> int:
    """Exit 0 = ran (and no regression with --check), 1 = regression, 2 = could not run."""
    cases = load_cases(Path(args.cases))
    if args.write_snapshot or args.live:
        if live_service is None:
            print("--live needs the stored catalog", file=sys.stderr)
            return 2
        service = live_service
        source = "stored catalog"
        if args.write_snapshot:
            snap = snapshot_catalog(service)
            Path(args.snapshot).write_text(json.dumps(snap, indent=1, sort_keys=True) + "\n")
            print(f"wrote {len(snap['entries'])} workflows to {args.snapshot}", file=sys.stderr)
    else:
        service = service_from_snapshot(json.loads(Path(args.snapshot).read_text()))
        source = f"snapshot {Path(args.snapshot).name}"
    embedder = None
    if getattr(args, "semantic", False):
        from facetwork.catalog import semantic

        embedder = semantic.default_embedder()
        if embedder is None:
            print(
                "--semantic: no embedder (install fastembed; FW_CATALOG_SEMANTIC=0?)",
                file=sys.stderr,
            )
            return 2
    if args.baseline is None:
        args.baseline = str(SEMANTIC_BASELINE_PATH if embedder is not None else BASELINE_PATH)
    report = evaluate(service, cases, embedder=embedder)
    report["source"] = source + (f", semantic {embedder.name}" if embedder is not None else "")
    if args.json:
        print(json.dumps(report_json(report), indent=2))
    else:
        print(format_report(report, show=args.show))
    if args.write_baseline:
        Path(args.baseline).write_text(
            json.dumps(baseline_of(report), indent=2, sort_keys=True) + "\n"
        )
        print(f"baseline written to {args.baseline}", file=sys.stderr)
    if args.check:
        bpath = Path(args.baseline)
        if not bpath.exists():
            print(f"no baseline at {bpath}", file=sys.stderr)
            return 2
        regressions = compare(report["metrics"], report["by_kind"], json.loads(bpath.read_text()))
        if regressions:
            print("\nREGRESSION against the baseline:", file=sys.stderr)
            for r in regressions:
                print(f"  {r}", file=sys.stderr)
            return 1
        print("\nno regression against the baseline", file=sys.stderr)
    return 0
