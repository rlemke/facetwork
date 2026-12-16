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

"""Drift re-validation of catalog revisions: does a frozen body still compile?

A catalog revision is immutable; the compiler is not. This module recompiles a
revision's own FFL plus its pinned library FFL with TODAY's parser and
validator, and attributes every validator error to the declaration that
contains it. A workflow revision is then judged only on the declarations its
entry workflow can actually reach.

That attribution is the point. Measured on the fleet catalog (2026-12-15): 125
thin workflow entries pin one package library with 11 failing declarations out
of 987. Judged by whole program, all 125 fail; judged by what each one reaches,
about 12 do. A check that is wrong seven times in eight gets switched off.

See docs/architecture/catalog-drift-revalidation.md.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

STATE_OK = "ok"
STATE_FAIL = "fail"
STATE_UNKNOWN = "unknown"

# The source label for a revision's own FFL (pinned libraries use their slug).
OWN_SOURCE = "(own)"


@dataclass
class CompileFinding:
    """One validator error, located and attributed to a declaration.

    ``decl`` is the qualified name of the innermost facet/workflow declaration
    containing the error, or None when it lies outside every declaration (a
    namespace-level ``use``, a parse error). An unattributed finding counts
    against every entry workflow of the program: it cannot be ruled out.
    """

    rule_id: str
    message: str
    source: str  # OWN_SOURCE or the pinned library's slug
    line: int | None = None
    column: int | None = None
    decl: str | None = None
    docs_uri: str | None = None

    def to_dict(self) -> dict:
        return {
            "rule_id": self.rule_id,
            "message": self.message,
            "source": self.source,
            "line": self.line,
            "column": self.column,
            "decl": self.decl,
            "docs_uri": self.docs_uri,
        }


@dataclass
class ProgramCheck:
    """Today's compile of one merged program, before any entry is judged.

    One of these serves every entry workflow compiled from the same sources,
    which is what makes checking 125 thin entries on one library cost one
    compile.
    """

    parsed: bool
    findings: list[CompileFinding] = field(default_factory=list)
    program: dict | None = None  # emitted program dict, for reachability

    @property
    def unattributed(self) -> list[CompileFinding]:
        return [f for f in self.findings if f.decl is None]


@dataclass
class CompileVerdict:
    """Whether one revision (or one entry workflow) still compiles today."""

    state: str  # STATE_OK | STATE_FAIL | STATE_UNKNOWN
    findings: list[CompileFinding] = field(default_factory=list)
    # How many errors the WHOLE program has, including ones this entry never
    # reaches. Kept so a report can say "1 of 11", not hide the other ten.
    program_errors: int = 0
    reason: str = ""  # why STATE_UNKNOWN, when it is

    def to_dict(self) -> dict:
        return {
            "state": self.state,
            "findings": [f.to_dict() for f in self.findings],
            "program_errors": self.program_errors,
            "reason": self.reason,
        }


def _decl_spans(program: Any) -> list[tuple[str, str | None, int, int]]:
    """(qualified name, source_id, start line, end line) for every facet,
    event facet and workflow declaration in a parsed Program."""
    spans: list[tuple[str, str | None, int, int]] = []

    def add(decls: list, prefix: str) -> None:
        for d in decls:
            loc = getattr(d, "location", None)
            name = getattr(getattr(d, "sig", None), "name", None)
            if loc is None or not name:
                continue
            end = loc.end_line if loc.end_line is not None else loc.line
            spans.append((f"{prefix}{name}", loc.source_id, loc.line, end))

    def add_container(c: Any, prefix: str) -> None:
        add(getattr(c, "facets", []), prefix)
        add(getattr(c, "event_facets", []), prefix)
        add(getattr(c, "workflows", []), prefix)

    add_container(program, "")
    for ns in getattr(program, "namespaces", []):
        add_container(ns, f"{ns.name}.")
    return spans


def _attribute(
    line: int | None, source_id: str | None, spans: list[tuple[str, str | None, int, int]]
) -> str | None:
    """The innermost declaration containing ``line`` in ``source_id``.

    Declarations do not nest, but a span's end line can equal the next one's
    start line (the parser closes a declaration on the line the next begins),
    so among the spans containing the line the LATEST-starting one wins.
    """
    if line is None or source_id is None:
        return None
    best: tuple[int, str] | None = None
    for qname, sid, start, end in spans:
        if sid == source_id and start <= line <= end:
            if best is None or start > best[0]:
                best = (start, qname)
    return best[1] if best else None


def compile_program(sources: list[tuple[str, str]]) -> ProgramCheck:
    """Parse + validate ``sources`` (label, text) together with today's compiler.

    Each source is parsed under its own ``source_id``, so a line number is
    read against the right text when several are merged. A parse error yields
    an unparsed check with one unattributed PARSE_ERROR finding.
    """
    from facetwork.ast import Program
    from facetwork.emitter import JSONEmitter
    from facetwork.parser import FFLParser
    from facetwork.validator import validate

    parser = FFLParser()
    programs = []
    for label, text in sources:
        try:
            programs.append(parser.parse(text, source_id=label))
        except Exception as e:  # noqa: BLE001 - any parse failure is a finding
            return ProgramCheck(
                parsed=False,
                findings=[
                    CompileFinding(
                        rule_id="PARSE_ERROR",
                        message=str(e),
                        source=label,
                        line=getattr(e, "line", None),
                        column=getattr(e, "column", None),
                        docs_uri="fw://docs/rules/PARSE_ERROR",
                    )
                ],
            )
    merged = Program.merge(programs)
    result = validate(merged)
    spans = _decl_spans(merged)
    findings = [
        CompileFinding(
            rule_id=e.rule_id,
            message=e.message,
            source=e.source_id or "",
            line=e.line,
            column=e.column,
            decl=_attribute(e.line, e.source_id, spans),
            docs_uri=e.docs_uri,
        )
        for e in result.errors
    ]
    program_dict = json.loads(JSONEmitter(include_locations=False).emit(merged))
    return ProgramCheck(parsed=True, findings=findings, program=program_dict)


def judge_entry(check: ProgramCheck, entry: str | None) -> CompileVerdict:
    """Judge one entry workflow (or, with ``entry=None``, a whole library).

    A workflow fails on a finding in any declaration its entry reaches, or on
    any unattributed finding. A library has no entry, so every finding counts.
    An entry that does not exist in the program is UNKNOWN, not OK: the
    revision names a workflow today's compile cannot find, and nothing about
    it can be vouched for.
    """
    total = len(check.findings)
    if not check.parsed:
        return CompileVerdict(STATE_FAIL, list(check.findings), program_errors=total)
    if entry is None:
        state = STATE_FAIL if check.findings else STATE_OK
        return CompileVerdict(state, list(check.findings), program_errors=total)

    from .service import _reach

    reached, _ = _reach(check.program or {}, entry, conservative=True)
    if not reached:
        return CompileVerdict(
            STATE_UNKNOWN,
            list(check.findings),
            program_errors=total,
            reason=f"entry workflow {entry!r} not found in today's compile",
        )
    mine = [f for f in check.findings if f.decl is None or f.decl in reached]
    return CompileVerdict(STATE_FAIL if mine else STATE_OK, mine, program_errors=total)


def checker_identity() -> dict:
    """What is doing the judging: the facetwork version and, when this code
    runs from a git checkout, its commit. Recorded on every check, because a
    verdict from a compiler older than the fleet's is not a verdict about the
    fleet (docs/architecture/catalog-drift-revalidation.md §7)."""
    import os
    import subprocess
    from pathlib import Path

    import facetwork

    ident: dict = {"facetwork_version": getattr(facetwork, "__version__", "")}
    sha = os.environ.get("FW_GIT_SHA", "")
    if not sha:
        repo = Path(facetwork.__file__).resolve().parent.parent
        if (repo / ".git").exists():
            try:
                sha = subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "HEAD"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                ).stdout.strip()
            except (OSError, subprocess.SubprocessError):
                sha = ""
    ident["git_sha"] = sha
    return ident


def next_record(
    prev: Any,
    rev: Any,
    verdict: CompileVerdict,
    *,
    now_ms: int,
    checker: dict,
) -> Any:
    """The check record that replaces ``prev`` (None on a first check).

    - ``stale_since`` survives re-checks while the revision stays stale, and is
      cleared once it compiles, so it always answers "stale since when".
    - ``acknowledged`` survives while stale and is cleared once it compiles, so
      a relapse is news again.
    - An UNKNOWN verdict says nothing new: it keeps the previous stale flag and
      date rather than overwriting knowledge with ignorance.
    """
    from .entities import CheckRecord

    if verdict.state == STATE_UNKNOWN:
        stale = bool(prev.stale) if prev else False
        since = prev.stale_since if prev else None
        ack = prev.acknowledged if prev else None
    elif verdict.state == STATE_FAIL:
        stale = True
        since = prev.stale_since if (prev and prev.stale and prev.stale_since) else now_ms
        ack = prev.acknowledged if (prev and prev.stale) else None
    else:
        stale, since, ack = False, None, None
    return CheckRecord(
        revision_id=rev.revision_id,
        slug=rev.slug,
        version=rev.version,
        status=rev.status,
        checked_at=now_ms,
        checker=dict(checker),
        compile=verdict.to_dict(),
        stale=stale,
        stale_since=since,
        acknowledged=ack,
    )


# ---------------------------------------------------------------------------
# Is this checkout's compiler the fleet's compiler? (§7 of the design)
# ---------------------------------------------------------------------------

# The source that decides whether FFL compiles. A difference anywhere else
# (handlers, dashboard, this module) does not change a verdict, so it must not
# silence the alarm between rollouts.
COMPILER_PATHS: tuple[str, ...] = (
    "facetwork/grammar",
    "facetwork/ffl",
    "facetwork/parser.py",
    "facetwork/transformer.py",
    "facetwork/preprocess.py",
    "facetwork/source.py",
    "facetwork/ast.py",
    "facetwork/ast_utils.py",
    "facetwork/validator.py",
    "facetwork/suggest.py",
    "facetwork/emitter.py",
    "facetwork/resolver.py",
    "facetwork/colocate_audit.py",
    "facetwork/environments.py",
    "facetwork/builtin_ffl.py",
)

RUNNER_IMAGE_REPO = "facetwork-runner"


def fleet_image_shas(fleet_config: dict | None) -> set[str]:
    """The commits the fleet's runner images were built from: the part of each
    ``…/facetwork-runner:<sha>-<suffix>`` tag before the first ``-``."""
    out: set[str] = set()
    for role in ((fleet_config or {}).get("roles") or {}).values():
        image = (role or {}).get("image") or ""
        repo, _, tag = image.rpartition(":")
        if repo.rsplit("/", 1)[-1] != RUNNER_IMAGE_REPO or not tag:
            continue
        sha = tag.split("-", 1)[0]
        if sha:
            out.add(sha)
    return out


def compiler_matches_fleet(image_shas: set[str], repo_root: Any = None) -> tuple[bool | None, str]:
    """Whether this checkout's compiler source equals the one in every fleet
    runner image. Returns (True, ""), (False, why) or (None, why) when it cannot
    be told (no image recorded, no git, the image commit not in this clone).

    Compares the WORKING TREE, so an uncommitted edit to the validator counts.
    """
    import subprocess
    from pathlib import Path

    if not image_shas:
        return None, "no facetwork-runner image recorded in fleet_config"
    if repo_root is None:
        import facetwork

        repo_root = Path(facetwork.__file__).resolve().parent.parent
    root = str(repo_root)

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", root, *args], capture_output=True, text=True, timeout=30, check=False
        )

    try:
        for sha in sorted(image_shas):
            if git("cat-file", "-e", f"{sha}^{{commit}}").returncode != 0:
                return None, f"fleet image commit {sha} is not in this clone (git fetch)"
            diff = git("diff", "--name-only", sha, "--", *COMPILER_PATHS)
            if diff.returncode != 0:
                return None, f"git diff against {sha} failed: {diff.stderr.strip()[:200]}"
            changed = [f for f in diff.stdout.splitlines() if f.strip()]
            if changed:
                return False, (
                    f"this checkout's compiler differs from fleet image {sha} in "
                    f"{', '.join(changed[:4])}{' …' if len(changed) > 4 else ''}"
                )
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"git unavailable: {e}"
    return True, ""
