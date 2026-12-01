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

"""Write an ``event facet`` declaration from a form, and place it in a file.

The IntelliJ "New Facetwork Handler" dialog sends its fields here (through the
language server's ``ffl/newEventFacet``), so the FFL is rendered by the same
code everywhere and checked by the real parser before anything is inserted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

BUILTIN_TYPES = ("String", "Int", "Long", "Double", "Boolean", "Json")
EFFECT_KINDS = ("pure", "io", "external")
COST_TIERS = ("free", "cheap", "moderate", "expensive")

_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_QNAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
_TYPE = re.compile(r"^\[*[A-Za-z_][A-Za-z0-9_.]*\]*$")


class DeclarationError(ValueError):
    """The form describes no valid declaration; the message says which field."""


@dataclass
class FieldSpec:
    name: str
    type: str = "String"
    doc: str = ""


@dataclass
class EventFacetForm:
    namespace: str
    name: str
    doc: str = ""
    params: list[FieldSpec] = field(default_factory=list)
    returns: list[FieldSpec] = field(default_factory=list)
    effect: str = ""  # "" = not declared
    cost: str = ""
    timeout_minutes: int | None = None

    @classmethod
    def from_json(cls, p: dict[str, Any]) -> EventFacetForm:
        def fields(key: str) -> list[FieldSpec]:
            return [
                FieldSpec(
                    str(f.get("name", "")).strip(),
                    str(f.get("type", "") or "String").strip(),
                    str(f.get("doc", "") or "").strip(),
                )
                for f in (p.get(key) or [])
                if str(f.get("name", "")).strip()
            ]

        t = p.get("timeout_minutes")
        return cls(
            namespace=str(p.get("namespace", "")).strip(),
            name=str(p.get("name", "")).strip(),
            doc=str(p.get("doc", "") or "").strip(),
            params=fields("params"),
            returns=fields("returns"),
            effect=str(p.get("effect", "") or "").strip(),
            cost=str(p.get("cost", "") or "").strip(),
            timeout_minutes=int(t) if t not in (None, "", 0) else None,
        )

    def check(self) -> None:
        if not _QNAME.match(self.namespace):
            raise DeclarationError(f"namespace {self.namespace!r} is not a dotted name")
        if not _NAME.match(self.name):
            raise DeclarationError(f"facet name {self.name!r} is not a name")
        for kind, fs in (("parameter", self.params), ("return field", self.returns)):
            seen: set[str] = set()
            for f in fs:
                if not _NAME.match(f.name):
                    raise DeclarationError(f"{kind} name {f.name!r} is not a name")
                if f.name in seen:
                    raise DeclarationError(f"{kind} {f.name!r} appears twice")
                seen.add(f.name)
                if not _TYPE.match(f.type) or f.type.count("[") != f.type.count("]"):
                    raise DeclarationError(f"{kind} {f.name!r} has an invalid type {f.type!r}")
        if self.effect and self.effect not in EFFECT_KINDS:
            raise DeclarationError(f"effect must be one of {', '.join(EFFECT_KINDS)}")
        if self.cost and self.cost not in COST_TIERS:
            raise DeclarationError(f"cost must be one of {', '.join(COST_TIERS)}")
        if self.timeout_minutes is not None and self.timeout_minutes <= 0:
            raise DeclarationError("timeout must be a positive number of minutes")


def _doc_text(s: str) -> str:
    return s.replace("*/", "* /")


def render_declaration(form: EventFacetForm, indent: str = "    ") -> str:
    """The declaration, doc comment first, indented for a namespace body."""
    form.check()
    lines = ["/**", f" * {_doc_text(form.doc) or 'TODO: say what this facet does.'}"]
    tagged = [("@param", f) for f in form.params if f.doc] + [
        ("@return", f) for f in form.returns if f.doc
    ]
    if tagged:
        lines.append(" *")
        lines += [f" * {tag} {f.name} {_doc_text(f.doc)}" for tag, f in tagged]
    lines.append(" */")
    params = ", ".join(f"{f.name}: {f.type}" for f in form.params)
    sig = f"event facet {form.name}({params})"
    if form.returns:
        sig += " => (" + ", ".join(f"{f.name}: {f.type}" for f in form.returns) + ")"
    mixins = []
    if form.effect:
        mixins.append(f'with Effect(kind = "{form.effect}")')
    if form.cost:
        mixins.append(f'with Cost(tier = "{form.cost}")')
    if form.timeout_minutes:
        mixins.append(f"with Timeout(minutes = {form.timeout_minutes})")
    if mixins:
        sig += " " + " ".join(mixins)
    lines.append(sig)
    return "".join(f"{indent}{ln}\n" for ln in lines)


def plan_insertion(source: str | None, form: EventFacetForm) -> dict[str, Any]:
    """Where the declaration goes in *source* (None = a new file) and the result.

    Inside the file's ``namespace <form.namespace>`` block, just before its
    closing brace; if the file has no such block, a new one at the end.
    Returns the text to insert, the 0-based line and character to insert it
    at, the whole new source, and the 0-based line where the declaration
    starts (what a scaffold command needs).
    """
    from facetwork.parser import FFLParser, ParseError

    decl = render_declaration(form)
    if not source:
        text = f"namespace {form.namespace} {{\n{decl}}}\n"
        return _result(text, 0, 0, text, form)
    try:
        program = FFLParser().parse(source)
    except ParseError as exc:
        raise DeclarationError(f"the file does not parse ({exc}); fix it first") from exc
    lines = source.split("\n")
    for ns in program.namespaces:
        if ns.name != form.namespace or ns.location is None:
            continue
        declared = [*ns.event_facets, *ns.facets, *ns.workflows]
        if any(d.sig.name == form.name for d in declared):  # type: ignore[attr-defined]
            raise DeclarationError(f"{form.namespace} already declares {form.name}")
        end = ns.location.end_line or ns.location.line
        if (ns.location.end_column or 0) == 1 and end > ns.location.line:
            end -= 1
        close = end - 1  # 0-based line holding the namespace's "}"
        brace = lines[close].rfind("}") if close < len(lines) else -1
        if brace < 0:
            break
        before = lines[close][:brace]
        if before.strip():  # "...stuff }" on one line: break the brace onto its own
            text = "\n" + decl.rstrip("\n") + "\n"
            line, char = close, len(before.rstrip())
        else:
            prev_blank = close > 0 and not lines[close - 1].strip()
            text = ("" if prev_blank else "\n") + decl
            line, char = close, 0
        new_lines = (
            lines[:line] + [lines[line][:char] + text + lines[line][char:]] + lines[line + 1 :]
        )
        return _result(text, line, char, "\n".join(new_lines), form)
    # no block for this namespace yet: append one
    sep = "" if source.endswith("\n") else "\n"
    text = f"{sep}\nnamespace {form.namespace} {{\n{decl}}}\n"
    line = len(lines) - 1
    return _result(text, line, len(lines[-1]), source + text, form)


def _result(
    text: str, line: int, char: int, new_source: str, form: EventFacetForm
) -> dict[str, Any]:
    """The insertion, plus where the new declaration starts in the new source."""
    from facetwork.parser import FFLParser

    facet_line = line
    program = FFLParser().parse(new_source)
    for ns in program.namespaces:
        if ns.name == form.namespace:
            for d in ns.event_facets:
                if d.sig.name == form.name and d.location is not None:
                    facet_line = d.location.line - 1
    return {
        "text": text,
        "line": line,
        "character": char,
        "source": new_source,
        "facet_line": facet_line,
    }
