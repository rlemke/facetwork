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

"""Read a facet's signature out of FFL source, for `fw ffl scaffold --from-ffl`.

The declaration a person already wrote is the form: names, types and the
doc comment's @param/@return text all come from it, so the handler cannot
start out disagreeing with the contract.
"""

from __future__ import annotations

from pathlib import Path

from . import FacetSpec


class FacetNotFound(LookupError):
    """The named facet is not declared in the given FFL, or is ambiguous."""


def _type_name(t: object) -> str:
    from facetwork.ast import ArrayType

    if isinstance(t, ArrayType):
        return f"[{_type_name(t.element_type)}]"
    return str(getattr(t, "name", "Json"))


def _iter_decls(program: object):
    """Yield (qualified_name, decl, is_event) for every facet declaration."""
    for decl in getattr(program, "event_facets", []):
        yield decl.sig.name, decl, True
    for decl in getattr(program, "facets", []):
        yield decl.sig.name, decl, False
    for ns in getattr(program, "namespaces", []):
        for decl in ns.event_facets:
            yield f"{ns.name}.{decl.sig.name}", decl, True
        for decl in ns.facets:
            yield f"{ns.name}.{decl.sig.name}", decl, False


def event_facet_decls(program: object) -> list[tuple[str, object]]:
    """(qualified name, declaration) for every ``event facet`` in *program*."""
    return [(qn, decl) for qn, decl, is_event in _iter_decls(program) if is_event]


def spec_from_decl(qualified_name: str, decl: object) -> FacetSpec:
    """A :class:`FacetSpec` from an ``EventFacetDecl`` already parsed."""
    sig = decl.sig  # type: ignore[attr-defined]
    doc = getattr(decl, "doc", None)
    returns = [(p.name, _type_name(p.type)) for p in (sig.returns.params if sig.returns else [])]
    return FacetSpec(
        qualified_name=qualified_name,
        params=[(p.name, _type_name(p.type)) for p in sig.params],
        returns=returns,
        doc=(doc.description.strip() if doc and doc.description else ""),
        param_docs={d.name: d.description for d in (doc.params if doc else [])},
        return_docs={d.name: d.description for d in (doc.returns if doc else [])},
    )


def spec_from_ffl(paths: list[str | Path], facet: str) -> FacetSpec:
    """Build a :class:`FacetSpec` from the ``event facet`` named ``facet``.

    ``facet`` may be qualified (``osm.Filters.Keep``) or, when it is unique
    across the files, just the short name (``Keep``).
    """
    from facetwork.parser import FFLParser

    parser = FFLParser()
    found = []
    for p in paths:
        program = parser.parse(Path(p).read_text())
        for qn, decl, is_event in _iter_decls(program):
            if qn == facet or (("." not in facet) and qn.rsplit(".", 1)[-1] == facet):
                found.append((qn, decl, is_event))
    if not found:
        raise FacetNotFound(f"no facet named {facet!r} in {', '.join(map(str, paths))}")
    if len({qn for qn, _, _ in found}) > 1:
        names = ", ".join(sorted({qn for qn, _, _ in found}))
        raise FacetNotFound(f"{facet!r} is ambiguous ({names}); give the qualified name")
    qn, decl, is_event = found[0]
    if not is_event:
        raise FacetNotFound(
            f"{qn} is a plain facet, not an event facet: only an event facet has a handler"
        )
    return spec_from_decl(qn, decl)
