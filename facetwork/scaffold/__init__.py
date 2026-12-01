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

"""Handler-gap scaffolder.

When a natural-language request needs a capability no existing facet provides,
the catalog preflight (or ``fw_validate``) flags a *named gap*. This module turns
that gap into **review-ready scaffolds** — an FFL event-facet declaration, a
Python handler stub (with registration), and a pytest stub — so a service-provider
(or Claude) can implement + review + register the new handler. It never deploys
anything: capability extension goes through human review.

See ``docs/architecture/extending-with-new-handlers.md`` for the full process.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass
class FacetSpec:
    """The signature of a facet to scaffold."""

    qualified_name: str  # e.g. "osm.Filters.FilterGeoJSONByTagContains"
    params: list[tuple[str, str]] = field(default_factory=list)  # [(name, type)]
    returns: list[tuple[str, str]] = field(default_factory=list)  # [(field, type)]
    doc: str = ""
    # @param / @return text from the FFL doc comment, when there is one
    param_docs: dict[str, str] = field(default_factory=dict)
    return_docs: dict[str, str] = field(default_factory=dict)

    @property
    def namespace(self) -> str:
        return self.qualified_name.rsplit(".", 1)[0] if "." in self.qualified_name else ""

    @property
    def short_name(self) -> str:
        return self.qualified_name.rsplit(".", 1)[-1]

    @property
    def module_stem(self) -> str:
        # CamelCase -> snake_case (acronym-aware: GeoJSON -> geo_json)
        s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", self.short_name)
        s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s)
        return f"{s.lower()}_handler"

    @property
    def top_namespace(self) -> str:
        """The task list a task for this facet lands on (task_list_routing)."""
        return self.qualified_name.split(".", 1)[0] if "." in self.qualified_name else "default"

    @property
    def return_names(self) -> list[str]:
        return [n for n, _ in self.returns] or ["ok"]


def parse_pairs(spec: str) -> list[tuple[str, str]]:
    """Parse ``"name:Type,other:Type2"`` -> ``[("name","Type"), ...]``."""
    out: list[tuple[str, str]] = []
    for part in (p.strip() for p in spec.split(",")):
        if not part:
            continue
        name, _, typ = part.partition(":")
        out.append((name.strip(), (typ.strip() or "String")))
    return out


# ---------------------------------------------------------------------------
# Gap detection
# ---------------------------------------------------------------------------


def detect_missing_facets(
    program_dict: dict, entry_workflow: str, registered: set[str]
) -> list[str]:
    """Event facets reachable from ``entry_workflow`` that have no registered
    handler — i.e. the gaps a run would hit. ``registered`` is the set of facet
    names the fleet advertises (from ``list_handler_registrations``)."""
    from facetwork.catalog.service import _entry_event_facets

    needed = _entry_event_facets(program_dict, entry_workflow)
    short = {r.rsplit(".", 1)[-1] for r in registered}
    return sorted(q for q in needed if q not in registered and q.rsplit(".", 1)[-1] not in short)


# ---------------------------------------------------------------------------
# Scaffold generators
# ---------------------------------------------------------------------------


def scaffold_facet(spec: FacetSpec) -> str:
    """The FFL ``event facet`` declaration (the typed contract)."""
    params = ", ".join(f"{n}: {t}" for n, t in spec.params) or ""
    returns = ", ".join(f"{n}: {t}" for n, t in spec.returns) or "ok: Boolean"
    doc = spec.doc or f"TODO: describe what {spec.short_name} does."
    return (
        f"// Add inside `namespace {spec.namespace} {{ ... }}` in the package's FFL\n"
        f"// (e.g. handlers/<area>/ffl/<area>.ffl). Keep types in sync with the handler.\n"
        f"/** {doc} */\n"
        f"event facet {spec.short_name}({params}) => ({returns})\n"
    )


_PY_TYPES = {
    "String": "str",
    "Int": "int",
    "Long": "int",
    "Double": "float",
    "Boolean": "bool",
    "Json": "Any",
}


def py_type(ffl_type: str) -> str:
    """The Python type a param of this FFL type arrives as."""
    if ffl_type.startswith("["):
        return "list"
    return _PY_TYPES.get(ffl_type, "dict")  # a schema arrives as a dict


def _doc_suffix(docs: dict[str, str], name: str) -> str:
    return f"  # {docs[name]}" if docs.get(name) else ""


def scaffold_handler(spec: FacetSpec) -> str:
    """A standalone Python handler stub with RegistryRunner registration."""
    reads = (
        "\n".join(
            f'    {n}: {py_type(t)} = payload["{n}"]  # FFL {t}'
            + (f" — {spec.param_docs[n]}" if spec.param_docs.get(n) else "")
            for n, t in spec.params
        )
        or "    pass"
    )
    returns_set = ", ".join(f'"{n}"' for n in spec.return_names)
    ret_lines = "\n".join(
        f'    #     "{n}": ...,  # FFL {t}'
        + (f" — {spec.return_docs[n]}" if spec.return_docs.get(n) else "")
        for n, t in (spec.returns or [("ok", "Boolean")])
    )
    doc = spec.doc or "TODO: say what this facet does."
    return f'''"""Handler for {spec.qualified_name} — SCAFFOLD. Implement + review before registering.

{doc}

Generated by `fw ffl scaffold`. ``handle`` raises NotImplementedError until
filled in. For a domain pipeline, put reusable logic in the package's
`_<pkg>_tools/` and call it here (see agent-spec/tools-pattern.agent-spec.yaml).
"""

from __future__ import annotations

import os
from typing import Any

from facetwork.runtime.handler_context import HandlerContext, PermanentError

FACET = "{spec.qualified_name}"

# The return fields the FFL declares. `handle` must return exactly these keys;
# the generated test checks it, so a later change to the FFL shows up there.
RETURNS = {{{returns_set}}}


def handle(payload: dict) -> dict:
    """Implements {spec.qualified_name}.

    ``ctx.step_log(msg)`` writes to the step's log in the dashboard;
    ``ctx.heartbeat(progress_message=...)`` keeps a long task's lease alive;
    ``ctx.raise_if_cancelled()`` stops cleanly when the run was terminated.
    Raise ``PermanentError`` for input no retry can fix; any other exception
    is retried.
    """
    ctx = HandlerContext.from_payload(payload)
{reads}

    # TODO: implement, then return a dict with exactly the RETURNS keys:
    # return {{
{ret_lines}
    # }}
    raise NotImplementedError("scaffold: implement {spec.qualified_name}")


def register_handlers(runner) -> None:
    """Register this handler with a RegistryRunner (writes a HandlerRegistration)."""
    runner.register_handler(
        facet_name=FACET,
        module_uri=f"file://{{os.path.abspath(__file__)}}",
        entrypoint="handle",
    )
'''


_PY_SAMPLES = {
    "String": '""',
    "Int": "0",
    "Long": "0",
    "Double": "0.0",
    "Boolean": "False",
    "Json": "{}",
}


def _py_sample(ffl_type: str) -> str:
    if ffl_type.startswith("["):
        return "[]"
    return _PY_SAMPLES.get(ffl_type, "{}")


def scaffold_test(spec: FacetSpec) -> str:
    """A pytest stub: the not-implemented check now, the contract check later."""
    sample = ", ".join(f'"{n}": {_py_sample(t)}' for n, t in spec.params)
    return f'''"""Contract test for {spec.qualified_name} — SCAFFOLD."""

import pytest

from {spec.module_stem} import RETURNS, handle

# Replace these with realistic inputs once the handler does something.
SAMPLE = {{{sample}}}


def test_{spec.short_name.lower()}_not_yet_implemented():
    # Delete this test once `handle` is implemented.
    with pytest.raises(NotImplementedError):
        handle(dict(SAMPLE))


@pytest.mark.skip(reason="enable once handle() is implemented")
def test_{spec.short_name.lower()}_returns_exactly_the_declared_fields():
    # Fails when the FFL return clause and the handler disagree.
    assert set(handle(dict(SAMPLE))) == RETURNS
'''


def review_checklist(spec: FacetSpec, lang: str = "python") -> str:
    """The human-facing steps to take the scaffold to a deployed handler."""
    if lang == "python":
        impl = f"""1. [ ] Implement `handle()` in {spec.module_stem}.py (fill the body; put reusable
       logic in the package's `_<pkg>_tools/` per agent-spec/tools-pattern).
2. [ ] Add the `event facet` declaration to the package's FFL if it is not there yet,
       keeping param/return types in sync with the handler.
3. [ ] Wire registration: either keep this module's `register_handlers(runner)`, or
       add `{spec.short_name}` to the area's FACETS list + dispatch (match the
       package's existing pattern, e.g. road_handlers.py / filter_handlers.py).
4. [ ] Delete the not-implemented test, enable the contract test, and add real ones.
5. [ ] `fw_validate` the package FFL (the new facet resolves) + run the tests.
6. [ ] Code review + commit to the handler package (the human gate for new code).
7. [ ] Deploy: `pip install -e <pkg>` + (re)start the runner so it registers the
       handler. Confirm with `fw runner list` / the catalog preflight.
8. [ ] `fw ffl catalog import-package <pkg>` to expose the facet in the catalog
       library, then author/validate/publish the workflow that uses it."""
    else:
        build = "mvn test" if lang == "java" else "sbt test"
        run = "mvn -q compile exec:java" if lang == "java" else "sbt run"
        sdk = (
            "agents/java/fw-agent && mvn install"
            if lang == "java"
            else ("agents/scala/fw-agent && sbt publishLocal")
        )
        impl = f"""1. [ ] Once per machine, make the agent SDK available to the build:
       `(cd <facetwork>/{sdk})`.
2. [ ] Implement `handle` in {spec.short_name}Handler. Its params are already read
       into typed variables; return exactly the keys in RETURNS.
3. [ ] Delete the not-implemented test, enable the contract test, add real ones;
       `{build}`.
4. [ ] Code review + commit (the human gate for new code).
5. [ ] Run it: `{run}` with FW_MONGODB_URL pointing at the fleet's database. It
       polls the `{spec.top_namespace}` task list for {spec.qualified_name}.
6. [ ] For the fleet, ship it as its own MULTI-ARCH image (`fw fleet agent-image`;
       see docs/guides/multi-language-handlers.md). A wrong-arch image pulls fine
       and then crash-loops.
7. [ ] Make sure no Python runner also registers {spec.qualified_name}: both would
       race for its tasks."""
    return f"""# Review + deploy checklist: {spec.qualified_name} ({lang})

This is NEW executable capability (arbitrary code on the fleet), so it is a
reviewed code contribution, not a catalog-only change.

{impl}
"""


def scaffold_files(
    spec: FacetSpec,
    lang: str = "python",
    package: str | None = None,
    include_ffl: bool = True,
) -> dict[str, str]:
    """Relative path -> content: everything ``fw ffl scaffold`` writes for one facet.

    ``include_ffl`` adds the ``event facet`` declaration; leave it out when the
    signature was read from a declaration that already exists.
    """
    files: dict[str, str] = {}
    if include_ffl:
        files[f"{spec.short_name}.ffl"] = scaffold_facet(spec)
    if lang == "python":
        files[f"{spec.module_stem}.py"] = scaffold_handler(spec)
        files[f"test_{spec.module_stem}.py"] = scaffold_test(spec)
    else:
        from .jvm import jvm_files

        files.update(jvm_files(spec, lang, package))
    files["REVIEW.md"] = review_checklist(spec, lang)
    return files


def handler_file(spec: FacetSpec, lang: str, package: str | None = None) -> str:
    """The path (relative, as in :func:`scaffold_files`) of the handler itself."""
    if lang == "python":
        return f"{spec.module_stem}.py"
    from .jvm import default_package

    path = (package or default_package(spec)).replace(".", "/")
    ext = "java" if lang == "java" else "scala"
    return f"src/main/{ext}/{path}/{spec.short_name}Handler.{ext}"
