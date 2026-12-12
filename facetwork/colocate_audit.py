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

"""Find likely unpinned LOCAL file hand-offs between steps (`fw util ffl-audit`).

A step that writes files to a local directory and a later step that reads them
must run on the same scratch volume, which is what `with Colocate(group = …)`
guarantees (docs/architecture/ffl-colocate.md). Without it the second step can
be claimed by any host, finds nothing there, and may still succeed: the
motivating case refreshed 36% of the US-states tier with every step green.

The compiler cannot tell a local path from an object-store one, so this is a
HEURISTIC and reports warnings, never errors (design §8.3). A pair is reported
when, in one block:

- step P calls an event facet with a write-location parameter (`out`,
  `dir`, `path`, a name ending `_dir`, or `out_…_path`) whose value is
  local (see below);
- a later event-facet step Q receives that location: it reads a path-like
  return of P, passes the same `$` reference P wrote to, or orders itself
  with `after P`;
- P and Q share no Colocate group.

Only a value the SOURCE settles as local is reported: the empty string (the
step's scratch directory) or a host path (`/…`, `~…`, `file:…`), directly or
as the default of the `$` parameter passed in. A relative path is resolved by
the handler, which may put it in the object store, so it is not reported. A parameter with no
default, or a step output, is left to whoever submits the run.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from facetwork.ast import (
    AndThenBlock,
    Block,
    ConcatExpr,
    EventFacetDecl,
    FacetDecl,
    FacetSig,
    Literal,
    Program,
    Reference,
    StepStmt,
    WorkflowDecl,
)

_PATH_NAMES = frozenset({"out", "dir", "path", "outdir", "output", "workdir"})
_WRITE_PREFIXES = ("out_", "output_")
_REMOTE = re.compile(r"^(s3|s3a|hdfs|gs|gcs|abfs|az|https?)://", re.I)


def is_pathish(name: str) -> bool:
    """True for a RETURN name that conventionally holds a location."""
    n = name.lower()
    return n in _PATH_NAMES or n.endswith("_dir") or n.endswith("_path")


def is_write_location(name: str) -> bool:
    """True for a PARAMETER name that conventionally says where a step writes.

    Narrower than :func:`is_pathish`: ``input_path`` or ``planet_path`` name
    what a step READS, so they do not make it a producer. Measured on fwh_osm,
    counting them flagged a filter step for its input and the planet update
    for the planet it was handed, neither of which is a hand-off of files the
    step wrote.
    """
    n = name.lower()
    if n in _PATH_NAMES or n.endswith("_dir"):
        return True
    return n.startswith(_WRITE_PREFIXES) and (n.endswith("_path") or n.endswith("_dir"))


@dataclass
class Handoff:
    """One likely unpinned local hand-off."""

    container: str  # facet or workflow whose body holds the steps
    producer: str
    param: str
    consumer: str
    via: str  # how the location reaches the consumer
    line: int | None
    source_id: str | None

    def render(self, where: str = "") -> str:
        at = f"{where}:{self.line}" if where else f"line {self.line}"
        return (
            f"unpinned-local-handoff  {at}  {self.container}: "
            f"'{self.consumer}' uses '{self.producer}'s local {self.param} ({self.via}) "
            f"with no shared Colocate group"
        )


class _Index:
    """Qualified-name lookup of every facet declaration in a program."""

    def __init__(self, program: Program) -> None:
        self.decls: dict[str, EventFacetDecl | FacetDecl | WorkflowDecl] = {}
        self.by_short: dict[str, list[str]] = {}
        for ns_name, decl in _all_decls(program):
            q = f"{ns_name}.{decl.sig.name}" if ns_name else decl.sig.name
            self.decls[q] = decl
            self.by_short.setdefault(decl.sig.name, []).append(q)

    def resolve(
        self, name: str, ns: str, uses: list[str]
    ) -> EventFacetDecl | FacetDecl | WorkflowDecl | None:
        if name in self.decls and ("." in name or not ns):
            return self.decls[name]
        if "." in name:
            return None
        if ns and f"{ns}.{name}" in self.decls:
            return self.decls[f"{ns}.{name}"]
        hits = [f"{u}.{name}" for u in uses if f"{u}.{name}" in self.decls]
        if len(hits) == 1:
            return self.decls[hits[0]]
        short = self.by_short.get(name, [])
        return self.decls[short[0]] if len(short) == 1 else None


def _all_decls(program: Program):
    for d in (*program.facets, *program.event_facets, *program.workflows):
        yield "", d
    for ns in program.namespaces:
        for d in (*ns.facets, *ns.event_facets, *ns.workflows):
            yield ns.name, d


def _bodies(body) -> list[AndThenBlock]:
    if body is None:
        return []
    if isinstance(body, list):
        return [b for b in body if isinstance(b, AndThenBlock)]
    return [body] if isinstance(body, AndThenBlock) else []


def _groups(step: StepStmt) -> set[str]:
    out: set[str] = set()
    for m in step.call.mixins:
        if m.name.split(".")[-1] != "Colocate":
            continue
        for a in m.args:
            if a.name == "group" and isinstance(a.value, Literal):
                out.add(str(a.value.value))
    return out


def _refs(expr) -> list[Reference]:
    """Every Reference inside an expression, however nested."""
    out: list[Reference] = []
    stack = [expr]
    while stack:
        e = stack.pop()
        if isinstance(e, Reference):
            out.append(e)
        elif isinstance(e, ConcatExpr):
            stack.extend(e.operands)
        elif e is not None and hasattr(e, "__dataclass_fields__"):
            for f in e.__dataclass_fields__:
                v = getattr(e, f, None)
                if isinstance(v, list):
                    stack.extend(x for x in v if hasattr(x, "__dataclass_fields__"))
                elif hasattr(v, "__dataclass_fields__"):
                    stack.append(v)
    return out


def _is_local_literal(value: str) -> bool:
    """An empty string (the step's own scratch) or a host path.

    A RELATIVE path is not counted: how it resolves is the handler's choice,
    and osm resolves it under the shared output store. Measured on fwh_osm_lz:
    ``BuildCountryLowZoomMap`` uses ``"lz-country"`` precisely so its tile
    steps can run anywhere, while ``BuildStateLowZoomMap``'s
    ``"/scratch/output/lz-states"`` is the base that stranded the US tile
    steps on 2026-10-13. Only the second is a hand-off.
    """
    v = value.strip()
    if _REMOTE.match(v):
        return False
    return v == "" or v.startswith(("/", "~", "file:"))


def _settled_local(expr, container: FacetSig | None, depth: int = 0) -> bool:
    """True when the SOURCE settles the expression to a local location.

    An empty string or a host path is local (:func:`_is_local_literal`): an
    empty ``out`` is how a facet says "my scratch directory", which is
    exactly the osm case this check exists for. A `$` reference
    follows the container's default. Anything else (a parameter with no
    default, a step output) is the CALLER's choice and is not reported:
    measured on the domain repos, counting those flagged every TESS and
    urban-heat workflow, which are submitted with an ``s3://`` work_dir.
    """
    if expr is None:
        return False
    if isinstance(expr, Literal):
        return expr.kind == "string" and _is_local_literal(str(expr.value))
    if isinstance(expr, ConcatExpr) and expr.operands:
        return _settled_local(expr.operands[0], container, depth)
    if (
        isinstance(expr, Reference)
        and expr.is_input
        and expr.up_levels == 0
        and container is not None
        and depth < 3
        and len(expr.path) == 1
    ):
        for p in container.params:
            if p.name == expr.path[0]:
                return _settled_local(p.default, container, depth + 1)
    return False


def find_handoffs(program: Program) -> list[Handoff]:
    """Every likely unpinned local hand-off in ``program``."""
    index = _Index(program)
    found: list[Handoff] = []

    def scan_block(block: Block, container: FacetSig, ns: str, uses: list[str]) -> None:
        steps = [s for s in block.steps if isinstance(s, StepStmt)]
        # producer step -> its local write-location params as (name, value)
        producers: dict[str, list[tuple[str, object]]] = {}
        returns: dict[str, set[str]] = {}
        groups = {s.name: _groups(s) for s in steps}
        # Transitive "runs after" within the block: a reference or `after`.
        # Two steps sharing a directory with NO ordering between them are
        # parallel siblings (osm_lz builds each country into one base dir), not
        # a hand-off: measured, counting them gave 82 warnings on one repo.
        names = {s.name for s in steps}
        upstream: dict[str, set[str]] = {}
        for s in steps:
            direct = set(s.after or []) & names
            for a in s.call.args:
                for r in _refs(a.value):
                    if not r.is_input and r.path and r.path[0] in names:
                        direct.add(r.path[0])
            closure = set(direct)
            for d in direct:
                closure |= upstream.get(d, set())
            upstream[s.name] = closure
        for s in steps:
            decl = index.resolve(s.call.name, ns, uses)
            if isinstance(decl, EventFacetDecl):
                given = {a.name: a.value for a in s.call.args}
                pathish: list[tuple[str, object]] = []
                for p in decl.sig.params:
                    if not is_write_location(p.name):
                        continue
                    value = given.get(p.name, p.default)
                    if _settled_local(value, container):
                        pathish.append((p.name, value))
                if pathish:
                    producers[s.name] = pathish
                    rets = decl.sig.returns.params if decl.sig.returns else []
                    returns[s.name] = {r.name for r in rets if is_pathish(r.name)}
                # Is THIS step a consumer of an earlier producer?
                for pname, plist in producers.items():
                    if pname == s.name or groups[pname] & groups[s.name]:
                        continue
                    if pname not in upstream.get(s.name, set()):
                        continue
                    via = _consumes(s, pname, plist, returns.get(pname, set()), bool(pathish))
                    if via:
                        found.append(
                            Handoff(
                                container=container.name,
                                producer=pname,
                                param=via[0],
                                consumer=s.name,
                                via=via[1],
                                line=s.location.line if s.location else None,
                                source_id=s.location.source_id if s.location else None,
                            )
                        )
            for body in (s.body, *s.extra_bodies):
                for b in _bodies(body):
                    walk(b, decl.sig if decl is not None else container, ns, uses)
            if s.catch is not None:
                if s.catch.block is not None:
                    scan_block(s.catch.block, container, ns, uses)
                if s.catch.when is not None:
                    for case in s.catch.when.cases:
                        scan_block(case.block, container, ns, uses)

    def walk(body: AndThenBlock, container: FacetSig, ns: str, uses: list[str]) -> None:
        if body.block is not None:
            scan_block(body.block, container, ns, uses)
        if body.when is not None:
            for case in body.when.cases:
                scan_block(case.block, container, ns, uses)

    def visit(decl, ns: str, uses: list[str]) -> None:
        for b in _bodies(decl.body):
            walk(b, decl.sig, ns, uses)

    for d in (*program.facets, *program.event_facets, *program.workflows):
        visit(d, "", [])
    for ns in program.namespaces:
        uses = [u.name for u in ns.uses]
        for d in (*ns.facets, *ns.event_facets, *ns.workflows):
            visit(d, ns.name, uses)
    return found


def handoffs_in_files(
    primaries: list[str],
    libraries: list[str] | None = None,
    *,
    relative_to: str | None = None,
) -> list[str]:
    """Rendered hand-offs found in ``primaries`` (libraries resolve names only).

    Returns [] when the sources do not parse: the compile check reports that,
    and a second report of the same failure would only add noise.
    """
    import pathlib

    from facetwork.loader import SourceLoader
    from facetwork.parser import FFLParser
    from facetwork.source import CompilerInput

    ci = CompilerInput()
    try:
        for f in primaries:
            ci.primary_sources.append(SourceLoader.load_file(f, is_library=False))
        for f in libraries or []:
            ci.library_sources.append(SourceLoader.load_file(f, is_library=True))
        program, registry = FFLParser().parse_sources(ci)
    except Exception:  # noqa: BLE001 - parse failures are the compile check's to report
        return []
    own = {str(pathlib.Path(p).resolve()) for p in primaries}
    out: list[str] = []
    for h in find_handoffs(program):
        origin = registry.get(h.source_id) if h.source_id else None
        path = getattr(origin, "path", None)
        if path is None or str(pathlib.Path(path).resolve()) not in own:
            continue
        where = path
        if relative_to:
            try:
                where = str(pathlib.Path(path).resolve().relative_to(pathlib.Path(relative_to)))
            except ValueError:
                pass
        out.append(h.render(where))
    return out


def _consumes(
    step: StepStmt,
    producer: str,
    plist: list[tuple[str, object]],
    path_returns: set[str],
    local_params: bool,
) -> tuple[str, str] | None:
    """How ``step`` receives ``producer``'s location, or None."""
    produced_refs = {
        tuple(r.path): name for name, value in plist for r in _refs(value) if r.is_input
    }
    for a in step.call.args:
        for r in _refs(a.value):
            if not r.is_input and r.path and r.path[0] == producer and len(r.path) > 1:
                # A declared path-like return, or a nested one (`lz.result.output_dir`
                # where the facet returns one `result` record).
                if r.path[1] in path_returns or is_pathish(r.path[-1]):
                    return plist[0][0], ".".join(r.path)
            # The same `$` location passed to a LOCATION argument. Any other
            # argument sharing the reference (a layer name built from the same
            # slug) says nothing about files.
            if r.is_input and tuple(r.path) in produced_refs and is_pathish(a.name):
                return produced_refs[tuple(r.path)], "same $." + ".".join(r.path)
    # `after` alone is how a step orders itself behind an OBJECT-STORE write as
    # well (RefreshChain's freshness gate reads the bucket `pub` filled), so it
    # counts only when the later step is itself handed a local location.
    if producer in (step.after or []) and local_params:
        return plist[0][0], f"after {producer}"
    return None
