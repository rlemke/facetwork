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

"""CLI for the Claude workflow catalog: list, backup, restore, import.

    python -m facetwork.catalog.cli list
    python -m facetwork.catalog.cli list --package osm-geocoder
    python -m facetwork.catalog.cli backup catalog.json
    python -m facetwork.catalog.cli restore catalog.json
    python -m facetwork.catalog.cli import path/to/workflow.ffl --slug demo.x --publish
    python -m facetwork.catalog.cli import examples/dir/ --tags imported
    python -m facetwork.catalog.cli import-package osm-geocoder --tags osm
    python -m facetwork.catalog.cli check [SLUG ...] [--json] [--no-record]

Connects to MongoDB via the FFL config (FW_MONGODB_URL etc.).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any


def _service(config_path: str | None):
    from facetwork.catalog import CatalogService, MongoCatalogStore
    from facetwork.config import load_config
    from facetwork.runtime.mongo_store import MongoStore

    store = MongoStore.from_config(load_config(config_path).mongodb)
    return CatalogService(MongoCatalogStore(store._db), store)


def _parse_depends_on(raw: str) -> list[dict]:
    """'lib.a,lib.b@2' -> [{'slug':'lib.a'}, {'slug':'lib.b','version':2}]."""
    deps: list[dict] = []
    for part in (p.strip() for p in raw.split(",")):
        if not part:
            continue
        if "@" in part:
            slug, ver = part.rsplit("@", 1)
            deps.append({"slug": slug, "version": int(ver)})
        else:
            deps.append({"slug": part})
    return deps


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="facetwork-catalog", description=__doc__)
    p.add_argument("--config", default=None, help="FFL config file path")
    sub = p.add_subparsers(dest="cmd", required=True)

    pl = sub.add_parser("list", help="List catalog entries (packages/libraries + workflows)")
    pl.add_argument("query", nargs="?", default="", help="Optional keyword filter")
    pl.add_argument("--kind", default=None, help="Filter by kind: workflow | library")
    pl.add_argument("--tag", default=None, help="Filter by tag")
    pl.add_argument(
        "--package", default=None, help="List workflows belonging to this library/package"
    )
    pl.add_argument(
        "--published", action="store_true", help="Only entries with a published revision"
    )
    pl.add_argument(
        "--all",
        action="store_true",
        dest="show_all",
        help="Flat list of every entry (including package workflows)",
    )
    pl.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    pl.add_argument("--limit", type=int, default=0, help="Max rows (0 = no limit)")

    pb = sub.add_parser("backup", help="Export the catalog to a JSON file")
    pb.add_argument("outfile", help="Destination .json path")

    pr = sub.add_parser("restore", help="Restore the catalog from a JSON backup")
    pr.add_argument("infile", help="Backup .json path")
    pr.add_argument(
        "--no-recompile",
        action="store_true",
        help="Restore records only; do not rebuild runnable flows from FFL",
    )

    pbs = sub.add_parser(
        "backfill-summaries",
        help="Fill empty workflow summaries from their doc comments (dry run without --apply)",
    )
    pbs.add_argument("--apply", action="store_true", help="Write them (default: only list)")

    pi = sub.add_parser("import", help="Import file-based .ffl workflows into the catalog")
    pi.add_argument("path", nargs="+", help=".ffl file(s) or directory(ies)")
    pi.add_argument("--slug", default=None, help="Slug (single file only; default: file stem)")
    pi.add_argument("--kind", default="workflow", help="workflow | library")
    pi.add_argument("--title", default="")
    pi.add_argument("--description", default="")
    pi.add_argument("--tags", default="", help="Comma-separated tags")
    pi.add_argument("--entry-workflow", default=None, help="Entry workflow name if multiple")
    pi.add_argument(
        "--depends-on", default="", help="Comma-separated lib slugs, e.g. lib.a,lib.b@2"
    )
    pi.add_argument("--publish", action="store_true", help="Publish each imported revision")
    pi.add_argument(
        "--summary",
        default="",
        help="Markdown narrative: why the workflow exists (intent / conversation summary)",
    )
    pi.add_argument(
        "--summary-file", default=None, help="Read --summary from this file (long text)"
    )

    pp = sub.add_parser(
        "import-package",
        help="Import a whole multi-file FFL package: one shared library + one entry per workflow",
    )
    pp.add_argument(
        "name",
        nargs="?",
        default=None,
        help="Registered facetwork example/package name (e.g. osm-geocoder)",
    )
    pp.add_argument(
        "--dir",
        default=None,
        help="Import every .ffl under this directory instead of a registered package",
    )
    pp.add_argument(
        "--lib-slug", default=None, help="Slug for the shared library entry (default: package name)"
    )
    pp.add_argument(
        "--also",
        default="",
        help="Comma-separated extra package names to merge (cross-package use deps)",
    )
    pp.add_argument("--prefix", default="", help="Prefix prepended to every workflow slug")
    pp.add_argument("--tags", default="", help="Comma-separated tags")
    pp.add_argument(
        "--no-publish",
        action="store_true",
        help="Import as drafts (default: publish valid revisions)",
    )

    pa = sub.add_parser(
        "import-all",
        help="Import EVERY discoverable example package's FFL into the catalog "
        "(one shared library + per-workflow entries per package)",
    )
    pa.add_argument("--tags", default="", help="Comma-separated tags applied to every import")
    pa.add_argument(
        "--only", action="append", default=[], help="Restrict to these package names (repeatable)"
    )
    pa.add_argument(
        "--exclude", action="append", default=[], help="Skip these package names (repeatable)"
    )
    pa.add_argument(
        "--dir",
        action="append",
        default=[],
        help="Also import every .ffl under this directory as a package (repeatable)",
    )
    pa.add_argument(
        "--no-publish",
        action="store_true",
        help="Import as drafts (default: publish valid revisions)",
    )
    pa.add_argument(
        "--list",
        action="store_true",
        dest="list_only",
        help="List the packages that would be imported, then exit",
    )
    pc = sub.add_parser(
        "check",
        help="Re-validate revisions against today's compiler (drift); record the verdicts",
    )
    pc.add_argument("slug", nargs="*", help="Only these entries (default: the whole catalog)")
    pc.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    pc.add_argument(
        "--no-record", action="store_true", help="Report only; do not write check records"
    )
    pc.add_argument(
        "--check",
        action="store_true",
        help="Standing alarm for fw svc selfcheck: exit 0 nothing unattended is stale, "
        "1 a published revision is stale and not acknowledged, 2 could not tell",
    )
    for name, helptext in (
        (
            "retire",
            "Withdraw revisions from reuse (match, search, unattended run); "
            "they stay readable and runnable attended",
        ),
        (
            "ack",
            "Acknowledge stale revisions (known, fix pending) so the standing check "
            "stops alarming; they still read stale and still refuse unattended runs",
        ),
    ):
        pt = sub.add_parser(name, help=helptext)
        pt.add_argument("slug")
        pt.add_argument(
            "--version", type=int, default=None, help="One revision (default: every one)"
        )
        pt.add_argument("--note", default="", help="Why (required unless --undo)")
        pt.add_argument("--undo", action="store_true", help="Reverse it")
    from facetwork.catalog import match_eval

    pm = sub.add_parser(
        "eval-match",
        help="Score reuse-first matching on a labelled set of requests "
        "(snapshot by default; --live for the stored catalog)",
    )
    match_eval.add_arguments(pm)
    return p


def _whoami() -> str:
    """Who is triaging: git user.email (as fw ffl approve records), else the
    login name. Stored in this deployment's own Mongo only."""
    import getpass
    import subprocess

    try:
        out = subprocess.run(
            ["git", "config", "user.email"], capture_output=True, text=True, timeout=5
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out = ""
    return out or getpass.getuser()


def _cmd_triage(svc: Any, args: argparse.Namespace) -> int:
    """``retire`` and ``ack``. Exit 2 on a refused request (nothing changed)."""
    from facetwork.catalog import CatalogError

    try:
        if args.cmd == "retire":
            if args.undo:
                revs = svc.unretire(args.slug, args.version)
                for r in revs:
                    print(f"UNRETIRED {r.slug} v{r.version} -> {r.status}")
            else:
                revs = svc.retire(args.slug, args.version, note=args.note, by=_whoami())
                for r in revs:
                    print(f"RETIRED   {r.slug} v{r.version} (was {r.retired['prior_status']})")
        else:
            recs = svc.acknowledge(
                args.slug, args.version, note=args.note, by=_whoami(), undo=args.undo
            )
            verb = "UNACKED " if args.undo else "ACKED   "
            for r in recs:
                print(f"{verb} {r.slug} v{r.version} (stale since {_fmt_ms(r.stale_since)})")
    except CatalogError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    return 0


def _fmt_ms(ms: int | None) -> str:
    if not ms:
        return "-"
    import datetime

    return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


def _fleet_config(svc: Any) -> dict | None:
    db = getattr(svc._catalog, "_db", None)
    if db is None:
        return None
    return db["fleet_config"].find_one({"_id": "default"})


def _cmd_check_alarm(svc: Any, args: argparse.Namespace) -> int:
    """``check --check``: the selfcheck leg. Exit 0/1/2 (§7 of
    docs/architecture/catalog-drift-revalidation.md).

    Refuses a verdict (2) when this checkout's compiler is not the fleet
    image's: judging the catalog with a different compiler than the runners
    use would alarm on, or excuse, things the fleet does not see. Records the
    verdicts otherwise, so ``stale_since`` dates the first check that saw it.
    """
    from facetwork.catalog.drift import compiler_matches_fleet, fleet_image_shas

    try:
        shas = fleet_image_shas(_fleet_config(svc))
    except Exception as e:  # Mongo unreachable mid-run, etc.
        print(f"UNKNOWN: cannot read fleet_config: {e}")
        return 2
    same, why = compiler_matches_fleet(shas)
    if not same:
        print(f"UNKNOWN: not judging with a compiler other than the fleet's: {why}")
        return 2
    try:
        records = svc.check_revisions(None, record=not args.no_record)
    except Exception as e:
        print(f"UNKNOWN: the check itself failed: {type(e).__name__}: {e}")
        return 2

    alarm = [r for r in records if r.status == "published" and r.stale and not r.acknowledged]
    acked = [r for r in records if r.status == "published" and r.stale and r.acknowledged]
    unknown = [
        r for r in records if r.status == "published" and r.compile.get("state") == "unknown"
    ]
    for r in alarm:
        findings = r.compile.get("findings", [])
        first = findings[0] if findings else {}
        where = first.get("decl") or f"{first.get('source', '?')} line {first.get('line')}"
        new = "NEW " if r.stale_since == r.checked_at else ""
        print(
            f"{new}STALE {r.slug} v{r.version} since {_fmt_ms(r.stale_since)}: "
            f"{first.get('rule_id', '?')} in {where}"
        )
    if alarm:
        print(
            f"{len(alarm)} published revision(s) no longer compile with the fleet's compiler. "
            "Fix as a new revision, re-import the package, or triage: "
            "fw ffl catalog retire|ack SLUG --note TEXT"
        )
    published = sum(1 for r in records if r.status == "published")
    print(
        f"{published} published revision(s) checked against fleet image "
        f"{', '.join(sorted(shas))}: {len(alarm)} stale, {len(acked)} acknowledged, "
        f"{len(unknown)} unknown"
    )
    return 1 if alarm else 0


def _cmd_check(svc: Any, args: argparse.Namespace) -> int:
    """Re-validate and report. Prints only what is not current, then a summary;
    a clean run that prints a line per revision is a run nobody reads."""
    import json
    import time
    from collections import Counter

    t0 = time.monotonic()
    records = svc.check_revisions(args.slug or None, record=not args.no_record)
    elapsed = time.monotonic() - t0
    # serve is read from live runners now, never recorded (design §4), and it
    # never changes the exit code: whether the fleet runs a workflow is a
    # deployment choice, and fw maint unsatisfiable alarms on real pending work.
    serve = {(s["slug"], s["version"]): s["serve"] for s in svc.serve_revisions(args.slug or None)}

    if args.json:
        from dataclasses import asdict

        rows = []
        for r in records:
            row = asdict(r)
            if (r.slug, r.version) in serve:
                row["serve"] = serve[(r.slug, r.version)]
            rows.append(row)
        print(json.dumps(rows, indent=2))
        return 0

    for r in records:
        state = r.compile.get("state")
        if state == "ok" or r.status == "retired":
            continue  # retired = a person already decided; not news
        findings = r.compile.get("findings", [])
        if state == "unknown":
            print(f"UNKNOWN  {r.slug} v{r.version} ({r.status}): {r.compile.get('reason', '')}")
            continue
        first = findings[0] if findings else {}
        where = first.get("decl") or f"{first.get('source', '?')} line {first.get('line')}"
        more = f" (+{len(findings) - 1} more)" if len(findings) > 1 else ""
        ack = "  [acknowledged]" if r.acknowledged else ""
        print(
            f"STALE    {r.slug} v{r.version} ({r.status}) since {_fmt_ms(r.stale_since)}: "
            f"{first.get('rule_id', '?')} in {where}{more}{ack}"
        )

    for (slug, version), s in sorted(serve.items()):
        if s["state"] != "fail":
            continue
        first = s["missing"][0]
        more = f" (+{s['missing_total'] - 1} more)" if s["missing_total"] > 1 else ""
        why = " (prompt block: runs only in-process)" if first in s["prompt_only"] else ""
        print(f"UNSERVABLE {slug} v{version} (published): no live runner serves {first}{why}{more}")

    tally: Counter = Counter()
    for r in records:
        state = r.compile.get("state")
        label = "current" if state == "ok" else ("unknown" if state == "unknown" else "stale")
        tally[(r.status, label)] += 1
    checker = records[0].checker if records else {}
    sha = (checker.get("git_sha") or "")[:8] or "unknown commit"
    print(
        f"\nchecked {len(records)} revision(s) in {elapsed:.1f}s with facetwork "
        f"{checker.get('facetwork_version', '?')} @ {sha}"
        + ("" if not args.no_record else "  (not recorded)")
    )
    for status in ("published", "draft", "retired"):
        if status == "retired" and not any(s == "retired" for s, _ in tally):
            continue
        parts = [f"{tally[(status, k)]} {k}" for k in ("current", "stale", "unknown")]
        print(f"  {status:<10} " + ", ".join(parts))
    if serve:
        st = Counter(s["state"] for s in serve.values())
        runners = next((s["live_runners"] for s in serve.values()), None)
        if st["unknown"] == len(serve):
            reason = next(iter(serve.values()))["reason"]
            print(f"  {'serve':<10} could not tell ({reason})")
        else:
            print(
                f"  {'serve':<10} {st['ok']} servable, {st['fail']} unservable here, "
                f"{st['unknown']} unknown (published workflows, {runners} live runner(s))"
            )
    return 0


def _fmt_row(s: dict) -> str:
    if s.get("published_version"):
        state = "published"
    elif s.get("status") == "retired":
        state = "retired"
    else:
        state = f"draft v{s.get('latest_version')}"
    invalid = "" if s.get("is_valid", True) else " INVALID"
    title = f"  {s['title']}" if s.get("title") and s["title"] != s["slug"] else ""
    tags = f"  [{', '.join(s['tags'])}]" if s.get("tags") else ""
    return f"  {s['slug']:<44} v{s.get('latest_version', '?')} {state}{invalid}{title}{tags}"


def _cmd_list(svc: Any, args: argparse.Namespace) -> int:
    rows = svc.list_all()

    def keep(s: dict) -> bool:
        if args.kind and s["kind"] != args.kind:
            return False
        if args.tag and args.tag.lower() not in {t.lower() for t in s.get("tags", [])}:
            return False
        if args.published and not s.get("published_version"):
            return False
        if args.package and s.get("package") != args.package:
            return False
        if args.query:
            hay = " ".join(
                [
                    s["slug"],
                    s.get("title", ""),
                    s.get("description", ""),
                    " ".join(s.get("tags", [])),
                ]
            ).lower()
            if args.query.lower() not in hay:
                return False
        return True

    rows = [s for s in rows if keep(s)]
    if args.limit:
        rows = rows[: args.limit]

    if args.json:
        import json as _json

        print(_json.dumps(rows, indent=2, default=str))
        return 0

    flat = bool(
        args.query or args.kind or args.tag or args.package or args.published or args.show_all
    )
    if flat:
        if not rows:
            print("No matching catalog entries.")
            return 0
        for s in rows:
            extra = (
                f"  ({s['member_count']} workflows)"
                if s["kind"] == "library" and s["member_count"]
                else ""
            )
            print(_fmt_row(s) + extra)
        print(f"\n{len(rows)} entr{'y' if len(rows) == 1 else 'ies'}.")
        return 0

    # Default: grouped overview (packages, standalone workflows, package summary).
    libraries = [s for s in rows if s["kind"] == "library"]
    standalone = [s for s in rows if s["kind"] == "workflow" and not s["package"]]
    package_wfs = [s for s in rows if s["kind"] == "workflow" and s["package"]]

    if libraries:
        print("Packages / libraries:")
        for s in libraries:
            n = s["member_count"]
            members = f"{n} workflow{'' if n == 1 else 's'}" if n else "no members"
            print(_fmt_row(s) + f"  ({members})")

    print(f"\nStandalone workflows ({len(standalone)}):")
    for s in standalone:
        print(_fmt_row(s))

    if package_wfs:
        by_pkg: dict[str, int] = {}
        for s in package_wfs:
            by_pkg[s["package"]] = by_pkg.get(s["package"], 0) + 1
        print(
            f"\nPackage workflows: {len(package_wfs)} "
            f"(use 'list --package <slug>' or 'list --all' to list them)"
        )
        for pkg, n in sorted(by_pkg.items()):
            print(f"  {pkg}: {n}")

    print(f"\n{len(rows)} total entries.")
    return 0


def _cmd_import_all(svc: Any, args: argparse.Namespace) -> int:
    """Import every discoverable domain + teaching-example package (and any --dir)."""
    from facetwork._pkg_discovery import collect_ffl_files
    from facetwork.catalog import backup
    from facetwork.catalog.entities import STATUS_PUBLISHED
    from facetwork.domains import discover_all_domains
    from facetwork.examples import discover_all_examples

    repo_root = Path(__file__).resolve().parents[2]
    user_tags = [t.strip() for t in args.tags.split(",") if t.strip()]
    publish = not args.no_publish

    # Merge both families by name (a domain wins a name collision).
    _by_name = {p.name: p for p in discover_all_examples(repo_root)}
    _by_name.update({p.name: p for p in discover_all_domains(repo_root)})
    pkgs = list(_by_name.values())
    if args.only:
        only = set(args.only)
        pkgs = [p for p in pkgs if p.name in only]
    if args.exclude:
        excl = set(args.exclude)
        pkgs = [p for p in pkgs if p.name not in excl]
    pkgs = sorted(pkgs, key=lambda p: p.name)

    # Work list: registered packages first, then any explicit --dir targets.
    targets: list[tuple[str, str, dict]] = [("package", p.name, {"name": p.name}) for p in pkgs]
    for d in args.dir:
        targets.append(("dir", Path(d).name, {"ffl_dir": d, "lib_slug": Path(d).name}))

    if args.list_only:
        print(f"{len(targets)} target(s) would be imported:")
        for kind, label, _kw in targets:
            print(f"  [{kind}] {label}")
        return 0

    pkg_by_name = {p.name: p for p in pkgs}
    ok: list[tuple[str, int, int]] = []
    skipped: list[tuple[str, str]] = []
    failed: list[tuple[str, str]] = []
    total_wf = total_pub = 0

    for kind, label, kw in targets:
        # Skip registered packages that ship no FFL (handler-only packages).
        if kind == "package" and label in pkg_by_name and not collect_ffl_files(pkg_by_name[label]):
            skipped.append((label, "no FFL files"))
            print(f"SKIP  {label}: no FFL files")
            continue
        try:
            results = backup.import_package(
                svc, tags=(user_tags + [label]) or None, publish=publish, repo_root=repo_root, **kw
            )
        except Exception as e:  # keep going — one bad package shouldn't abort the rest
            failed.append((label, str(e)))
            print(f"FAIL  {label}: {e}", file=sys.stderr)
            continue
        wfs = results[1:]
        npub = sum(1 for _slug, r in wfs if getattr(r, "status", "") == STATUS_PUBLISHED)
        total_wf += len(wfs)
        total_pub += npub
        ok.append((label, len(wfs), npub))
        print(f"OK    {label}: {len(wfs)} workflows ({npub} published)")

    print("\n=== import-all summary ===")
    print(f"  packages imported: {len(ok)}")
    print(f"  workflows: {total_wf} ({total_pub} published)")
    if skipped:
        print(f"  skipped ({len(skipped)}): " + ", ".join(n for n, _ in skipped))
    if failed:
        print(f"  FAILED ({len(failed)}):")
        for n, err in failed:
            print(f"    {n}: {err}", file=sys.stderr)
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    from facetwork.catalog import backup

    if args.cmd == "eval-match" and not (args.live or args.write_snapshot):
        # The snapshot run is the CI gate: it must not need a database.
        from facetwork.catalog import match_eval

        return match_eval.run(args)

    try:
        svc = _service(args.config)
    except Exception as e:
        print(f"Error connecting to MongoDB: {e}", file=sys.stderr)
        # The standing alarm never alarms on being offline (exit 2 = could
        # not tell); alarming on it would train people to ignore the alarm.
        return 2 if getattr(args, "check", False) else 1

    if args.cmd == "list":
        return _cmd_list(svc, args)

    if args.cmd == "import-all":
        return _cmd_import_all(svc, args)

    if args.cmd == "check":
        if args.check:
            return _cmd_check_alarm(svc, args)
        return _cmd_check(svc, args)

    if args.cmd in ("retire", "ack"):
        return _cmd_triage(svc, args)

    if args.cmd == "eval-match":
        from facetwork.catalog import match_eval

        return match_eval.run(args, live_service=svc)

    if args.cmd == "backfill-summaries":
        rows = backup.backfill_summaries(svc, apply=args.apply)
        counts: dict[str, int] = {}
        for r in rows:
            counts[r["action"]] = counts.get(r["action"], 0) + 1
            if r["action"] != "filled" and r["action"] != "would fill":
                print(f"  {r['action']:<11} {r['slug']} v{r['version']}")
        print(", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "nothing to fill")
        if not args.apply and counts.get("would fill"):
            print("(dry run; --apply writes them)")
        return 0

    if args.cmd == "backup":
        summary = backup.export_to_file(svc, args.outfile)
        print(
            f"Backed up {summary['entries']} entries / {summary['revisions']} revisions "
            f"-> {summary['path']}"
        )
        return 0

    if args.cmd == "restore":
        res = backup.restore_from_file(args.infile, svc, rematerialize=not args.no_recompile)
        print(
            f"Restored {res['entries']} entries / {res['revisions']} revisions; "
            f"made {res['rematerialized']} revision(s) runnable "
            f"(package workflows share their library's flow)."
        )
        for f in res["failed"]:
            print(
                f"  WARN {f['slug']} v{f['version']} not runnable: {'; '.join(f['warnings'])}",
                file=sys.stderr,
            )
        return 0

    if args.cmd == "import":
        meta: dict[str, Any] = {
            "kind": args.kind,
            "title": args.title,
            "description": args.description,
            "tags": [t.strip() for t in args.tags.split(",") if t.strip()] or None,
            "entry_workflow": args.entry_workflow,
            "depends_on": _parse_depends_on(args.depends_on) or None,
            "author": "import",
            "summary": (Path(args.summary_file).read_text() if args.summary_file else args.summary),
        }
        try:
            results = backup.import_files(
                svc, args.path, slug=args.slug, publish=args.publish, **meta
            )
        except (ValueError, FileNotFoundError) as e:
            print(f"Error: {e}", file=sys.stderr)
            return 2
        rc = 0
        for path, res in results:
            if res.ok:
                tag = " (deduped)" if res.deduped else ""
                valid = "valid" if res.is_valid else "INVALID"
                print(f"  {res.slug} v{res.version} [{res.status}, {valid}]{tag}  <- {path}")
                if not res.is_valid:
                    rc = 1
            else:
                print(f"  FAILED {path}: {res.error}", file=sys.stderr)
                rc = 1
        return rc

    if args.cmd == "import-package":
        from facetwork.catalog.entities import STATUS_PUBLISHED

        if not args.name and not args.dir:
            print("Error: provide a package name or --dir", file=sys.stderr)
            return 2
        try:
            results = backup.import_package(
                svc,
                name=(None if args.dir else args.name),
                ffl_dir=args.dir,
                lib_slug=args.lib_slug,
                also=[a.strip() for a in args.also.split(",") if a.strip()] or None,
                prefix=args.prefix,
                tags=[t.strip() for t in args.tags.split(",") if t.strip()] or None,
                publish=not args.no_publish,
                repo_root=Path(__file__).resolve().parents[2],
            )
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            return 2
        libname, libres = results[0]
        workflows = results[1:]
        npub = sum(1 for _, r in workflows if getattr(r, "status", "") == STATUS_PUBLISHED)
        print(
            f"{libname} v{libres.version} "
            f"[{'valid' if libres.is_valid else 'INVALID'}] — {len(workflows)} workflows"
        )
        for slug, rev in workflows[:12]:
            print(f"  {slug} [{rev.status}]")
        if len(workflows) > 12:
            print(f"  ... +{len(workflows) - 12} more")
        print(f"Imported {len(workflows)} workflows ({npub} published) sharing 1 flow.")
        return 0 if libres.is_valid else 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
