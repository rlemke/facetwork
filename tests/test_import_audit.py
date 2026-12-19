"""Static own-code import check (facetwork/import_audit.py, in `fw util ffl-audit`).

Served is not runnable: a handler that imports its worker code inside the
function body registers fine, the serve check counts its facet, and the first
task dead-letters. fwh_osm had four such imports (2026-12-18). The check must
catch that shape AND stay quiet on legitimate ones, or it gets ignored.
"""

from __future__ import annotations

import pathlib
import textwrap

from facetwork.ffl_audit import audit
from facetwork.import_audit import scan_imports


def _repo(tmp_path: pathlib.Path, files: dict[str, str]) -> pathlib.Path:
    repo = tmp_path / "fwh_demo"
    for rel, body in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(body))
    return repo


BASE = {
    "src/demo/__init__.py": "",
    "src/demo/handlers/__init__.py": "",
    "src/demo/handlers/routes/__init__.py": "",
    "src/demo/handlers/routes/extractor.py": """
        HAS_OSMIUM = True
        def extract_ways(path): ...
        if HAS_OSMIUM:
            def extract_fast(path): ...
        try:
            import osmium as _osmium
        except ImportError:
            _osmium = None
    """,
}


def _names(findings):
    return sorted((f.target, f.name, f.lazy, f.guarded) for f in findings)


def test_a_lazy_import_of_a_name_never_written_is_found(tmp_path):
    repo = _repo(
        tmp_path,
        {
            **BASE,
            "src/demo/handlers/source.py": """
        def handle(params):
            from .routes.extractor import extract_routes
            return extract_routes(params["path"])
    """,
        },
    )
    (f,) = scan_imports(repo)
    assert (f.target, f.name, f.lazy, f.guarded) == (
        "demo.handlers.routes.extractor",
        "extract_routes",
        True,
        False,
    )
    assert "invisible at registration" in str(f)
    assert f.path == "src/demo/handlers/source.py" and f.line == 3


def test_a_missing_module_and_a_guarded_import_are_found(tmp_path):
    repo = _repo(
        tmp_path,
        {
            **BASE,
            "src/demo/handlers/filters.py": """
        try:
            from .boundary_extractor import HAS_OSMIUM
        except ImportError:
            HAS_OSMIUM = False
        def handle(params):
            import demo.handlers.nothere
    """,
        },
    )
    got = _names(scan_imports(repo))
    assert got == [
        ("demo.handlers.boundary_extractor", "", False, True),
        ("demo.handlers.nothere", "", True, False),
    ]


def test_legitimate_imports_are_not_reported(tmp_path):
    repo = _repo(
        tmp_path,
        {
            **BASE,
            "src/demo/handlers/star.py": "from .routes.extractor import *\n",
            "src/demo/handlers/lazy_mod.py": "def __getattr__(name): ...\n",
            "src/demo/handlers/ok.py": """
            import os
            from collections import OrderedDict
            from requests import Session          # someone else's package
            from . import routes                  # a subpackage
            from .routes import extractor         # a submodule
            from .routes.extractor import extract_ways, extract_fast, HAS_OSMIUM, _osmium
            from demo.handlers.routes.extractor import extract_ways as ew
            import demo.handlers.routes.extractor
            from .star import anything            # star re-export: may provide it
            from .lazy_mod import whatever        # module __getattr__
            def handle(params):
                from ..handlers.routes.extractor import extract_ways
        """,
        },
    )
    assert scan_imports(repo) == []


def test_test_code_is_not_scanned(tmp_path):
    repo = _repo(
        tmp_path,
        {
            **BASE,
            "src/demo/handlers/tests/test_x.py": """
        def test_it():
            from ..routes.extractor import not_written_yet
    """,
        },
    )
    assert scan_imports(repo) == []


def test_ffl_audit_fails_the_repo_on_an_unresolved_import(tmp_path):
    repo = _repo(
        tmp_path,
        {
            **BASE,
            "src/demo/handlers/source.py": """
        def handle(params):
            from .routes.extractor import extract_routes
    """,
        },
    )
    (r,) = audit([], repo_paths=[str(repo)], check_handoffs=False)
    assert r.status == "no-ffl"
    assert r.failed
    assert len(r.import_hits) == 1 and "extract_routes" in r.import_hits[0]

    (r,) = audit([], repo_paths=[str(repo)], check_handoffs=False, check_imports=False)
    assert not r.failed
