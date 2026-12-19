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

"""Static check that a repo's imports of ITSELF name things that exist.

Served is not runnable. A runner advertises a facet when its handler MODULE
imports, and ``check_loadable`` / the catalog serve check test the same thing.
Handlers routinely import their worker code inside the function body, so a
name that was never written is invisible until the first task runs and
dead-letters. Measured in ``fwh_osm`` 2026-12-18: ``osm.Source.PBF.ExtractRoutes``
imported an ``extract_routes`` that had never existed, two more handlers
imported names from the wrong module, and 38 catalog workflows reached them.

This resolves every import of the repo's OWN packages — relative imports and
absolute ones naming a package the repo ships — against the files on disk and
the names each target module binds at top level. It imports nothing, so it is
safe on a checkout with no dependencies installed and on the baked ``/opt``
tree. Imports of other packages are not its business.

Deliberately conservative, because a check that cries wolf gets ignored: a
target module with a ``from x import *`` or a module-level ``__getattr__`` is
treated as able to provide any name.
"""

from __future__ import annotations

import ast
import importlib.util
import pathlib
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from facetwork.ffl_audit_paths import is_test_path, is_vendored


@dataclass(frozen=True)
class ImportFinding:
    path: str  # repo-relative
    line: int
    target: str  # dotted module the import resolves to
    name: str  # the missing name ("" when the module itself is missing)
    lazy: bool  # inside a function body (invisible at registration)
    guarded: bool  # inside try/except ImportError

    def __str__(self) -> str:
        what = f"{self.target} has no {self.name!r}" if self.name else f"no module {self.target}"
        tags = []
        if self.lazy:
            tags.append("inside a function: invisible at registration")
        if self.guarded:
            tags.append("guarded by except ImportError: the fallback always runs")
        tail = f"  ({'; '.join(tags)})" if tags else ""
        return f"unresolved-import  {self.path}:{self.line}  {what}{tail}"


_Hit = tuple["ast.Import | ast.ImportFrom", bool, bool]


class _Index:
    """Dotted module name -> source file, for every package a repo ships."""

    def __init__(self, repo: pathlib.Path) -> None:
        self.repo = repo
        self.files: dict[str, pathlib.Path] = {}  # module -> .py (package -> __init__.py)
        self.dirs: set[str] = set()  # packages, incl. namespace dirs below a root
        self.tops: set[str] = set()
        for init in sorted(repo.rglob("__init__.py")):
            if is_vendored(init.relative_to(repo)):
                continue
            pkg = init.parent
            if (pkg.parent / "__init__.py").exists():
                continue  # not a top-level package
            self._add_root(pkg)
        self._names: dict[str, tuple[set[str], bool]] = {}

    def _add_root(self, pkg: pathlib.Path) -> None:
        base = pkg.parent
        if pkg.name in self.tops:
            return  # first copy wins (a stray duplicate tree is not our concern)
        self.tops.add(pkg.name)
        for py in sorted(pkg.rglob("*.py")):
            rel = py.relative_to(base)
            if is_vendored(rel):
                continue
            parts = list(rel.with_suffix("").parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            self.files[".".join(parts)] = py
        for d in [pkg, *[p for p in pkg.rglob("*") if p.is_dir()]]:
            rel = d.relative_to(base)
            if not is_vendored(rel):
                self.dirs.add(".".join(rel.parts))

    def is_module(self, dotted: str) -> bool:
        return dotted in self.files or dotted in self.dirs

    def names(self, dotted: str) -> tuple[set[str], bool]:
        """(names bound at module top level, open) — open = may provide anything."""
        if dotted in self._names:
            return self._names[dotted]
        path = self.files.get(dotted)
        if path is None:  # a namespace directory: provides only submodules
            self._names[dotted] = (set(), False)
            return self._names[dotted]
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            self._names[dotted] = (set(), True)  # cannot judge: do not accuse
            return self._names[dotted]
        bound: set[str] = set()
        is_open = _collect_bindings(tree.body, bound)
        self._names[dotted] = (bound, is_open)
        return self._names[dotted]


def _targets(node: ast.AST, out: set[str]) -> None:
    if isinstance(node, ast.Name):
        out.add(node.id)
    elif isinstance(node, (ast.Tuple, ast.List)):
        for e in node.elts:
            _targets(e, out)
    elif isinstance(node, ast.Starred):
        _targets(node.value, out)


def _collect_bindings(body: list[ast.stmt], out: set[str]) -> bool:
    """Add names a module body binds; return True if it may bind ANY name."""
    is_open = False
    for st in body:
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(st.name)
            if st.name == "__getattr__" and not isinstance(st, ast.ClassDef):
                is_open = True
        elif isinstance(st, ast.Assign):
            for t in st.targets:
                _targets(t, out)
        elif isinstance(st, (ast.AnnAssign, ast.AugAssign)):
            _targets(st.target, out)
        elif isinstance(st, ast.Import):
            for a in st.names:
                out.add(a.asname or a.name.split(".")[0])
        elif isinstance(st, ast.ImportFrom):
            for a in st.names:
                if a.name == "*":
                    is_open = True
                else:
                    out.add(a.asname or a.name)
        elif isinstance(st, (ast.For, ast.AsyncFor)):
            _targets(st.target, out)
            is_open |= _collect_bindings(st.body + st.orelse, out)
        elif isinstance(st, (ast.With, ast.AsyncWith)):
            for item in st.items:
                if item.optional_vars is not None:
                    _targets(item.optional_vars, out)
            is_open |= _collect_bindings(st.body, out)
        elif isinstance(st, ast.If):
            is_open |= _collect_bindings(st.body + st.orelse, out)
        elif _is_try(st):
            tr: Any = st
            for h in tr.handlers:
                if h.name:
                    out.add(h.name)
                is_open |= _collect_bindings(h.body, out)
            is_open |= _collect_bindings(tr.body + tr.orelse + tr.finalbody, out)
        elif isinstance(st, ast.Expr) and isinstance(st.value, ast.NamedExpr):
            _targets(st.value.target, out)
    return is_open


def _catches_import_error(handler: ast.ExceptHandler) -> bool:
    t = handler.type
    if t is None:
        return True
    names = list(t.elts) if isinstance(t, ast.Tuple) else [t]
    return any(
        isinstance(n, ast.Name) and n.id in ("ImportError", "ModuleNotFoundError", "Exception")
        for n in names
    )


def _walk(node: ast.AST, lazy: bool, guarded: bool) -> Iterator[_Hit]:
    """Yield (import-node, lazy, guarded) for every import under ``node``."""
    for child in ast.iter_child_nodes(node):
        yield from _visit(child, lazy, guarded)


def _visit(node: ast.AST, lazy: bool, guarded: bool) -> Iterator[_Hit]:
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        yield node, lazy, guarded
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        yield from _walk(node, True, guarded)
    elif _is_try(node):
        t: Any = node
        g = guarded or any(_catches_import_error(h) for h in t.handlers)
        for st in t.body:
            yield from _visit(st, lazy, g)
        for part in (*t.handlers, *t.orelse, *t.finalbody):
            yield from _visit(part, lazy, guarded)
    else:
        yield from _walk(node, lazy, guarded)


def _is_try(node: ast.AST) -> bool:
    return isinstance(node, ast.Try) or type(node).__name__ == "TryStar"


def scan_imports(repo: pathlib.Path) -> list[ImportFinding]:
    """Every own-package import in ``repo`` that names nothing on disk."""
    repo = pathlib.Path(repo)
    idx = _Index(repo)
    findings: list[ImportFinding] = []
    for module, path in sorted(idx.files.items()):
        rel = path.relative_to(repo)
        if is_test_path(rel):
            continue
        package = module if path.name == "__init__.py" else module.rpartition(".")[0]
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node, lazy, guarded in _walk(tree, False, False):
            for target, names in _resolve(node, package, idx):
                if not idx.is_module(target):
                    # `import pkg.mod` / `from pkg import mod` where only the
                    # parent exists is reported on the parent's missing name.
                    parent, _, last = target.rpartition(".")
                    if names is None and parent and idx.is_module(parent):
                        bound, is_open = idx.names(parent)
                        if is_open or last in bound:
                            continue
                    findings.append(ImportFinding(str(rel), node.lineno, target, "", lazy, guarded))
                    continue
                for name in names or []:
                    if idx.is_module(f"{target}.{name}"):
                        continue
                    bound, is_open = idx.names(target)
                    if is_open or name in bound:
                        continue
                    findings.append(
                        ImportFinding(str(rel), node.lineno, target, name, lazy, guarded)
                    )
    return findings


def _resolve(node: ast.AST, package: str, idx: _Index):
    """Yield (target module, names or None) for imports of the repo's own code."""
    if isinstance(node, ast.ImportFrom):
        if node.level:
            try:
                target = importlib.util.resolve_name(
                    "." * node.level + (node.module or ""), package
                )
            except (ImportError, ValueError):
                return
        else:
            target = node.module or ""
            if target.split(".")[0] not in idx.tops:
                return
        yield target, [a.name for a in node.names if a.name != "*"]
    elif isinstance(node, ast.Import):
        for a in node.names:
            if a.name.split(".")[0] in idx.tops:
                yield a.name, None
