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

"""CLI for the handler-gap scaffolder.

    # scaffold a named facet's contract + handler + test stubs (for review)
    python -m facetwork.scaffold osm.Filters.FilterGeoJSONByTagContains \\
        --params "input_path:String,tag_key:String,substring:String" \\
        --returns "result:OSMFilteredFeatures" --out scaffold/

    # the same, read from the declaration you already wrote; Java or Scala too
    python -m facetwork.scaffold Keep --from-ffl osm/filters.ffl --lang java --out keep-agent/

    # detect which event facets a composed workflow needs but the fleet lacks
    python -m facetwork.scaffold --detect-gaps --ffl wf.ffl --entry MyWorkflow \\
        --registered "osm.ops.CacheRegion,osm.viz.RenderMap"
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import (
    FacetSpec,
    detect_missing_facets,
    parse_pairs,
    review_checklist,
    scaffold_facet,
    scaffold_handler,
    scaffold_test,
)
from .ffl_source import FacetNotFound, spec_from_ffl
from .jvm import jvm_files


def _detect(args: argparse.Namespace) -> int:
    import json

    from facetwork.ast import Program
    from facetwork.emitter import JSONEmitter
    from facetwork.parser import FFLParser

    sources = [Path(args.ffl).read_text()]
    for extra in args.also_ffl or []:
        sources.append(Path(extra).read_text())
    parser = FFLParser()
    merged = Program.merge([parser.parse(s) for s in sources])
    program = json.loads(JSONEmitter(include_locations=False).emit(merged))

    reg = args.registered or ""
    if reg.startswith("@"):
        registered = set(Path(reg[1:]).read_text().split())
    else:
        registered = {r.strip() for r in reg.split(",") if r.strip()}

    missing = detect_missing_facets(program, args.entry, registered)
    if not missing:
        print("No handler gaps: every event facet the entry reaches is registered.")
        return 0
    print(f"Handler gaps for '{args.entry}' ({len(missing)}):")
    for m in missing:
        print(
            f"  - {m}  (needs a handler — scaffold with: "
            f"python -m facetwork.scaffold {m} --params '...' --returns '...')"
        )
    return 0


def _spec(args: argparse.Namespace) -> FacetSpec:
    if args.from_ffl:
        if args.params or args.returns:
            raise SystemExit("Error: --from-ffl reads the signature; drop --params/--returns")
        spec = spec_from_ffl(args.from_ffl, args.facet)
        if args.doc:
            spec.doc = args.doc
        return spec
    return FacetSpec(
        qualified_name=args.facet,
        params=parse_pairs(args.params or ""),
        returns=parse_pairs(args.returns or ""),
        doc=args.doc or "",
    )


def _scaffold(args: argparse.Namespace) -> int:
    try:
        spec = _spec(args)
    except FacetNotFound as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    files: dict[str, str] = {}
    if not args.from_ffl:  # with --from-ffl the declaration already exists
        files[f"{spec.short_name}.ffl"] = scaffold_facet(spec)
    if args.lang == "python":
        files[f"{spec.module_stem}.py"] = scaffold_handler(spec)
        files[f"test_{spec.module_stem}.py"] = scaffold_test(spec)
    else:
        files.update(jvm_files(spec, args.lang, args.package))
    files["REVIEW.md"] = review_checklist(spec, args.lang)
    if args.out:
        out = Path(args.out)
        written, kept = [], []
        for name, content in files.items():
            target = out / name
            if target.exists() and not args.force:
                kept.append(name)  # never overwrite work a person has started
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
            written.append(name)
        print(f"Scaffolded {spec.qualified_name} ({args.lang}) -> {out}/")
        for name in written:
            print(f"  wrote {name}")
        for name in kept:
            print(f"  kept  {name} (exists; --force to overwrite)")
        print("These are review stubs: implement, review, register, then deploy (see REVIEW.md).")
    else:
        for name, content in files.items():
            print(f"\n===== {name} =====\n{content}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="scaffold-handler", description=__doc__)
    p.add_argument("facet", nargs="?", help="Qualified facet name, e.g. osm.Filters.NewFilter")
    p.add_argument("--params", default="", help='Comma list "name:Type,name2:Type2"')
    p.add_argument("--returns", default="", help='Comma list "field:Type,field2:Type2"')
    p.add_argument("--doc", default="", help="One-line description for the facet")
    p.add_argument("--out", default=None, help="Write stubs to this dir (else print)")
    p.add_argument(
        "--from-ffl",
        action="append",
        metavar="FILE",
        help="Read the facet's signature from this FFL file (repeatable); "
        "the facet may then be named by its short name",
    )
    p.add_argument(
        "--lang",
        choices=("python", "java", "scala"),
        default="python",
        help="Handler language (java/scala: a Maven/sbt project on the agent SDK)",
    )
    p.add_argument(
        "--package", default=None, help="(java/scala) package; default from the namespace"
    )
    p.add_argument(
        "--force", action="store_true", help="Overwrite files that already exist under --out"
    )
    p.add_argument("--detect-gaps", action="store_true", help="List handler gaps for a workflow")
    p.add_argument("--ffl", default=None, help="(detect) FFL file with the composed workflow")
    p.add_argument("--also-ffl", action="append", help="(detect) extra FFL files to merge (deps)")
    p.add_argument("--entry", default=None, help="(detect) entry workflow name")
    p.add_argument(
        "--registered", default="", help="(detect) registered facets: comma list or @file"
    )
    args = p.parse_args(argv)

    if args.detect_gaps:
        if not args.ffl or not args.entry:
            print("Error: --detect-gaps needs --ffl and --entry", file=sys.stderr)
            return 2
        return _detect(args)
    if not args.facet:
        p.error("provide a facet name to scaffold, or use --detect-gaps")
    return _scaffold(args)


if __name__ == "__main__":
    sys.exit(main())
