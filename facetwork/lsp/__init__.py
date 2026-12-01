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

"""A Language Server for FFL.

The validator already produces everything an editor needs — a stable
``rule_id``, a ``docs_uri``, a message, a line and a column — but you only see
any of it by running a command. That gap is most of what makes FFL hard to
author: 63 rules, and you meet them one round-trip at a time. This surfaces the
same diagnostics as you type, adds the facet signatures as completions, and puts
the rule docs behind hover.

Run it::

    fw ffl lsp            # or: python -m facetwork.lsp

**Hand-rolled JSON-RPC, deliberately.** LSP framing is Content-Length headers
around JSON bodies, which is little enough code that taking a dependency
(``pygls``) to avoid it would cost more than it saves: the compiler's only
runtime dependency is lark, and an editor integration is a poor reason to
change that. The subset implemented here is the subset editors need:
diagnostics, completion, hover.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, BinaryIO

from facetwork import parse
from facetwork.parser import FFLParser, ParseError
from facetwork.validator import validate

logger = logging.getLogger("facetwork.lsp")

# LSP DiagnosticSeverity
_ERROR = 1
_WARNING = 2

# The docs live next to the rule ids; hover reads them straight off disk so the
# server and `fw://docs/rules/{id}` can never drift apart.
_RULES_DIR = Path(__file__).resolve().parent.parent.parent / "docs" / "reference" / "rules"

# A word under the cursor, for hover and for resolving a partial completion.
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")


# ---------------------------------------------------------------------------
# Workspace: the files a `use` refers to
# ---------------------------------------------------------------------------

# Directories never searched for FFL: build output and vendored trees (a
# virtualenv can hold a second copy of every domain's FFL, which would shadow
# the source being edited).
_SKIP_DIRS = frozenset(
    {
        ".venv",
        "venv",
        "site-packages",
        "build",
        "dist",
        ".eggs",
        ".tox",
        "__pycache__",
        "node_modules",
        ".git",
        ".idea",
        ".gradle",
        "target",
        "out",
    }
)
_DOTTED = re.compile(r"\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")
_NS_DEF = re.compile(r"^\s*namespace\s+([\w.]+)", re.M)
# How long a scan of the search roots is trusted before files are looked at again.
_INDEX_TTL_S = 5.0


def _uri_path(uri: str) -> Path | None:
    """The local path of a ``file://`` URI, or None for anything else."""
    from urllib.parse import unquote, urlparse

    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None
    return Path(unquote(parsed.path)).resolve()


def ffl_files_under(root: Path) -> list[Path]:
    """Every ``.ffl`` below *root*, pruning build output and vendored trees."""
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.endswith(".egg-info")]
        out.extend(Path(dirpath, f) for f in filenames if f.endswith(".ffl"))
    return sorted(out)


def default_search_roots(workspace: list[Path]) -> list[Path]:
    """Where ``use``d namespaces are looked for, in priority order.

    The editor's own workspace first, so a namespace being edited wins over an
    installed copy; then every domain checkout beside it (``FWH_HANDLERS_ROOT``,
    default ``~/fw_handlers``), which is where ``fw install domain`` puts them
    and where a domain's dependencies live (fwh_osm_lz uses fwh_osm's
    namespaces); then the built-in ``fw.*`` facets that ship with facetwork.
    """
    roots: list[Path] = list(workspace)
    handlers = Path(os.environ.get("FWH_HANDLERS_ROOT", str(Path.home() / "fw_handlers")))
    if handlers.is_dir():
        roots += sorted(p for p in handlers.iterdir() if p.is_dir() and p.name.startswith("fwh_"))
    roots.append(Path(__file__).resolve().parent.parent / "ffl")
    seen: set[Path] = set()
    unique: list[Path] = []
    for r in roots:
        rr = r.resolve()
        if rr not in seen and rr.is_dir():
            seen.add(rr)
            unique.append(rr)
    return unique


class Workspace:
    """Maps namespace names to the files that define them.

    The scan is a regex over the text, not a parse, so it
    costs milliseconds across every domain checkout and can be redone often:
    a namespace added in another file is seen within ``_INDEX_TTL_S``.
    """

    def __init__(self, roots: list[Path]):
        self.roots = roots
        self._index: dict[str, list[Path]] = {}
        self._built = 0.0

    def files_by_namespace(self) -> dict[str, list[Path]]:
        """Namespace -> the files that declare it, from the first root that has any.

        Taking only the first root with a namespace keeps a domain's checkout
        from merging with a second copy elsewhere (the workspace being edited
        wins over the sibling checkout of the same repo).
        """
        now = time.monotonic()
        if not self._index or now - self._built > _INDEX_TTL_S:
            index: dict[str, list[Path]] = {}
            owner: dict[str, Path] = {}
            for root in self.roots:
                for f in ffl_files_under(root):
                    try:
                        text = f.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    for ns in set(_NS_DEF.findall(text)):
                        if owner.setdefault(ns, root) == root:
                            index.setdefault(ns, []).append(f.resolve())
            self._index = index
            self._built = now
        return self._index

    def files(self) -> list[Path]:
        """The workspace's own ``.ffl`` files (not the libraries)."""
        own: list[Path] = []
        for root in self.roots[:1]:
            own += ffl_files_under(root)
        return own


def _resolve(program: Any, path: Path, source: str, workspace: Workspace) -> Any:
    """*program* with the files it depends on merged in from *workspace*.

    Not ``DependencyResolver``, which loads ONE file per namespace and only for
    namespaces not already defined. A namespace is often split across files
    (fwh_osm declares ``osm.types`` in several), so this loads EVERY file that
    defines a namespace the program uses or itself declares, to a fixpoint.
    """
    from facetwork.ast import Program
    from facetwork.resolver import _collect_qualified_namespace_refs

    by_ns = workspace.files_by_namespace()
    me = path.resolve()
    loaded: set[Path] = {me}
    programs = [program]
    texts = [source]
    parser = FFLParser()
    merged = program
    for _ in range(20):
        wanted: set[str] = set()
        for ns in merged.namespaces:
            wanted.add(ns.name)
            wanted.update(u.name for u in ns.uses)
        wanted.update(_collect_qualified_namespace_refs(merged) & by_ns.keys())
        # Qualified TYPE names (``=> (f: osm.Roads.RoadFeatures)``) are not calls
        # and need no ``use``, so neither of the above sees them: take every
        # dotted name in the text whose prefix is a known namespace.
        for text in texts:
            for dotted in _DOTTED.findall(text):
                parts = dotted.split(".")
                for i in range(len(parts) - 1, 0, -1):
                    if ".".join(parts[:i]) in by_ns:
                        wanted.add(".".join(parts[:i]))
                        break
        texts = []
        new = [f for ns in sorted(wanted) for f in by_ns.get(ns, []) if f not in loaded]
        if not new:
            break
        for f in dict.fromkeys(new):
            loaded.add(f)
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
                programs.append(parser.parse(text, filename=str(f), source_id=f"file://{f}"))
                texts.append(text)
            except (ParseError, OSError):
                # A broken library is reported in its own editor; here it only
                # means its names stay unknown.
                logger.debug("skipping unparseable library %s", f, exc_info=True)
        merged = Program.merge(programs)
    return merged


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------


def diagnostics_for(
    source: str, path: Path | None = None, workspace: Workspace | None = None
) -> list[dict[str, Any]]:
    """Validate *source* and return LSP diagnostics.

    A parse error and a validation error are reported the same way, because to
    the person typing they are the same event: something is wrong on this line.

    With a *path* and a *workspace*, the namespaces the file ``use``s are loaded
    from the files that define them, as ``fw ffl compile --library`` would, and
    only problems located in THIS file are reported. Without them the file is
    checked alone, so every reference into another file is reported unknown.
    """
    source_id = f"file://{path}" if path is not None else None
    try:
        program = FFLParser().parse(source, filename=str(path or "<string>"), source_id=source_id)
    except ParseError as exc:
        return [_diagnostic(exc.line, exc.column, str(exc), _ERROR, "PARSE_ERROR", len(source))]
    except Exception as exc:  # noqa: BLE001 - a server must not die on bad input
        logger.debug("parse failed", exc_info=True)
        return [_diagnostic(1, 1, f"could not parse: {exc}", _ERROR, "PARSE_ERROR", len(source))]

    if path is not None and workspace is not None:
        try:
            program = _resolve(program, path, source, workspace)
        except Exception:  # noqa: BLE001 - a broken library must not hide this file's problems
            logger.debug("resolve failed; checking the file alone", exc_info=True)

    try:
        result = validate(program)
    except Exception:  # noqa: BLE001
        logger.debug("validate failed", exc_info=True)
        return []

    def mine(item: Any) -> bool:
        # A library's own problems belong to that file's editor, not this one.
        return source_id is None or item.source_id in (None, source_id)

    out: list[dict[str, Any]] = []
    for item in result.errors:
        if mine(item):
            out.append(_from_validation(item, _ERROR, source))
    for item in result.warnings:
        if mine(item):
            out.append(_from_validation(item, _WARNING, source))
    return out


def _from_validation(item: Any, severity: int, source: str) -> dict[str, Any]:
    # The message may explain itself over several lines (the `$`-scoping
    # ladder). Editors show the whole thing in the hover/problems panel, so it
    # is passed through intact rather than truncated to the summary.
    return _diagnostic(
        item.line or 1,
        item.column or 1,
        item.message,
        severity,
        item.rule_id,
        len(source),
        docs_uri=item.docs_uri,
    )


def _diagnostic(
    line: int | None,
    column: int | None,
    message: str,
    severity: int,
    rule_id: str,
    _source_len: int,
    docs_uri: str | None = None,
) -> dict[str, Any]:
    # LSP is 0-based in both axes; the compiler is 1-based in both. Getting this
    # wrong puts every squiggle one line off, which looks like a broken server
    # rather than an off-by-one.
    ln = max((line or 1) - 1, 0)
    col = max((column or 1) - 1, 0)
    diag: dict[str, Any] = {
        "range": {
            "start": {"line": ln, "character": col},
            # The compiler reports a point, not a span. Underlining a single
            # character is nearly invisible, so extend to a short run — enough
            # to see, short enough not to swallow the rest of the line.
            "end": {"line": ln, "character": col + 1},
        },
        "severity": severity,
        "source": "ffl",
        "message": message,
    }
    if rule_id and rule_id != "UNKNOWN":
        diag["code"] = rule_id
        if docs_uri:
            diag["codeDescription"] = {"href": docs_uri}
    return diag


def facet_completions(source: str) -> list[dict[str, Any]]:
    """Completion items for every facet declared in *source*.

    Signatures come from the AST rather than from a name index, so what the
    editor offers is what this file actually declares — including the
    parameter list, which is the part an author is most likely to get wrong.
    """
    try:
        program = parse(source)
    except Exception:  # noqa: BLE001 - half-typed source is the normal case here
        return []

    items: list[dict[str, Any]] = []
    for ns in getattr(program, "namespaces", []) or []:
        ns_name = getattr(ns, "name", "") or ""
        # Declarations are grouped by kind on the namespace, not held in one
        # list, and the kind is worth showing: "event facet" tells the author a
        # handler is required, which "facet" does not.
        for attr, kind in (
            ("event_facets", "event facet"),
            ("facets", "facet"),
            ("workflows", "workflow"),
        ):
            for decl in getattr(ns, attr, None) or []:
                sig = getattr(decl, "sig", None)
                name = getattr(sig, "name", None)
                if not name:
                    continue
                params = ", ".join(
                    f"{p.name}: {_type_name(p.type)}" for p in (getattr(sig, "params", None) or [])
                )
                returns_clause = getattr(sig, "returns", None)
                returns = ", ".join(
                    f"{r.name}: {_type_name(r.type)}"
                    for r in (getattr(returns_clause, "params", None) or [])
                )
                detail = f"({params})" + (f" => ({returns})" if returns else "")
                items.append(
                    {
                        "label": name,
                        # 3 = Function. Facets are called, so the function icon
                        # is the honest one.
                        "kind": 3,
                        "detail": detail,
                        "documentation": {
                            "kind": "markdown",
                            "value": (
                                f"**{ns_name}.{name}** — {kind}\n\n```ffl\n{name}{detail}\n```"
                            ),
                        },
                        # Insert the call with its parens so the cursor lands
                        # where arguments go.
                        "insertText": f"{name}(",
                    }
                )
    return items


def _type_name(node: Any) -> str:
    for attr in ("name", "type_name", "value"):
        got = getattr(node, attr, None)
        if isinstance(got, str):
            return got
    return str(node)


def hover_for(source: str, line: int, character: int) -> str | None:
    """Markdown for the symbol at a position: a rule doc, or a facet signature."""
    lines = source.splitlines()
    if line >= len(lines):
        return None
    word = _word_at(lines[line], character)
    if not word:
        return None

    # A diagnostic on this line wins: if something is wrong here, the rule doc
    # is what the author needs, not the signature of whatever they hovered.
    for diag in diagnostics_for(source):
        if diag["range"]["start"]["line"] == line and diag.get("code"):
            doc = _rule_doc(str(diag["code"]))
            if doc:
                return doc

    for item in facet_completions(source):
        if item["label"] == word.rsplit(".", 1)[-1]:
            return item["documentation"]["value"]
    return None


def _word_at(line_text: str, character: int) -> str | None:
    for match in _WORD.finditer(line_text):
        if match.start() <= character <= match.end():
            return match.group(0)
    return None


def _rule_doc(rule_id: str) -> str | None:
    path = _RULES_DIR / f"{rule_id}.md"
    if not path.is_file():
        return None
    text = path.read_text()
    # Editors render a hover card, not a page. Keep the head — the rule name and
    # the explanation — and drop the long tail of examples.
    return "\n".join(text.splitlines()[:40])


# ---------------------------------------------------------------------------
# Catalog requests (ffl/catalog*)
# ---------------------------------------------------------------------------
#
# Not part of LSP: custom JSON-RPC requests an editor plugin sends over the
# same connection (the IntelliJ plugin's catalog tool window does), so the
# editor needs no second process or server URL to reach the workflow catalog.
# They talk to MongoDB, which can be slow or down, so they run on a worker
# thread: a slow search must not hold up diagnostics for the file being typed.
# A failure is a JSON-RPC error carrying the reason, never an empty result
# that reads as "the catalog is empty".

CATALOG_ERROR = -32001


class CatalogError(Exception):
    """A catalog request failed; the message goes back to the editor."""


def _catalog_service_from_config() -> Any:
    from facetwork.catalog import CatalogService, MongoCatalogStore
    from facetwork.config import load_config
    from facetwork.runtime.mongo_store import MongoStore

    store = MongoStore.from_config(load_config(None).mongodb)
    return CatalogService(MongoCatalogStore(store._db), store)


class CatalogRequests:
    """ffl/catalog* methods over a lazily built CatalogService."""

    METHODS = (
        "ffl/catalogSearch",
        "ffl/catalogGet",
        "ffl/catalogSave",
        "ffl/catalogPublish",
        "ffl/catalogRun",
    )

    def __init__(self, factory: Any = _catalog_service_from_config):
        self._factory = factory
        self._svc: Any = None
        self._lock = threading.Lock()

    def _service(self) -> Any:
        with self._lock:
            if self._svc is None:
                try:
                    self._svc = self._factory()
                except Exception as e:  # noqa: BLE001 - reported to the editor
                    raise CatalogError(f"cannot reach the workflow catalog: {e}") from e
            return self._svc

    def handle(self, method: str, p: dict[str, Any]) -> Any:
        svc = self._service()
        if method == "ffl/catalogSearch":
            query = (p.get("query") or "").strip()
            kind = p.get("kind") or None
            if query:
                return svc.search(query, kind=kind)
            rows = svc.list_all()
            return [r for r in rows if kind is None or r.get("kind") == kind]
        slug = p.get("slug")
        if not slug:
            raise CatalogError(f"{method} needs a slug")
        if method == "ffl/catalogGet":
            detail = svc.get(slug, p.get("version"))
            if detail is None:
                raise CatalogError(f"no catalog entry {slug!r}")
            return detail
        if method == "ffl/catalogSave":
            from dataclasses import asdict

            res = asdict(
                svc.save(
                    slug,
                    ffl_source=p.get("source") or "",
                    kind=p.get("kind") or "workflow",
                    title=p.get("title") or "",
                    description=p.get("description") or "",
                    tags=p.get("tags") or [],
                    depends_on=p.get("depends_on"),
                    entry_workflow=p.get("entry_workflow") or None,
                    author=p.get("author") or "editor",
                    note=p.get("note") or "",
                    summary=p.get("summary") or "",
                )
            )
            if not res.get("ok"):
                raise CatalogError(res.get("error") or f"save of {slug!r} failed")
            return res
        if method == "ffl/catalogPublish":
            rev = svc.publish(slug, p.get("version"))
            return {"slug": rev.slug, "version": rev.version, "status": rev.status}
        if method == "ffl/catalogRun":
            return svc.run(
                slug,
                version=p.get("version"),
                inputs=p.get("inputs") or {},
                allow_unpublished=bool(p.get("allow_unpublished", False)),
            )
        raise CatalogError(f"unknown catalog method {method}")


# ---------------------------------------------------------------------------
# JSON-RPC over stdio
# ---------------------------------------------------------------------------


class LanguageServer:
    """Minimal LSP server: diagnostics, completion, hover."""

    def __init__(
        self,
        stdin: BinaryIO,
        stdout: BinaryIO,
        catalog: CatalogRequests | None = None,
    ):
        self._in = stdin
        self._out = stdout
        self._docs: dict[str, str] = {}
        self._shutdown = False
        # Set from the client's workspace on `initialize`; None = check each file alone.
        self._workspace: Workspace | None = None
        self._catalog = catalog or CatalogRequests()
        # one worker: catalog calls are serialised among themselves but never
        # block the read loop, so diagnostics keep flowing during a slow query
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ffl-catalog")
        self._write_lock = threading.Lock()

    # -- framing -----------------------------------------------------------

    def _read_message(self) -> dict[str, Any] | None:
        """Read one Content-Length framed JSON body, or None at EOF."""
        headers: dict[str, str] = {}
        while True:
            raw = self._in.readline()
            if not raw:
                return None  # client closed the pipe
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                break  # blank line ends the header block
            if ":" in line:
                key, _, value = line.partition(":")
                headers[key.strip().lower()] = value.strip()

        try:
            length = int(headers.get("content-length", "0"))
        except ValueError:
            return None
        if length <= 0:
            return None
        body = self._in.read(length)
        try:
            return json.loads(body.decode("utf-8"))
        except json.JSONDecodeError:
            logger.debug("undecodable body: %r", body[:200])
            return None

    def _send(self, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        with self._write_lock:  # the catalog worker writes too
            self._out.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii"))
            self._out.write(body)
            self._out.flush()

    def _respond(self, request_id: Any, result: Any) -> None:
        self._send({"jsonrpc": "2.0", "id": request_id, "result": result})

    def _error(self, request_id: Any, code: int, message: str) -> None:
        self._send(
            {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
        )

    def _catalog_request(self, request_id: Any, method: str, params: dict[str, Any]) -> None:
        def work() -> None:
            try:
                self._respond(request_id, self._catalog.handle(method, params))
            except Exception as e:  # noqa: BLE001 - every failure goes back to the editor
                logger.debug("catalog request %s failed", method, exc_info=True)
                self._error(request_id, CATALOG_ERROR, str(e) or type(e).__name__)

        self._pool.submit(work)

    def _notify(self, method: str, params: Any) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    # -- handlers ----------------------------------------------------------

    def _publish(self, uri: str) -> None:
        source = self._docs.get(uri, "")
        self._notify(
            "textDocument/publishDiagnostics",
            {"uri": uri, "diagnostics": self._diagnostics(uri, source)},
        )

    def _diagnostics(self, uri: str, source: str) -> list[dict[str, Any]]:
        path = _uri_path(uri)
        if path is None or self._workspace is None:
            return diagnostics_for(source)
        return diagnostics_for(source, path, self._workspace)

    def _check_workspace(self) -> dict[str, Any]:
        """Every ``.ffl`` in the workspace with its problems (``ffl/checkWorkspace``).

        For an IDE's build step, which wants the whole project at once rather
        than whichever files happen to be open. An open file is checked as it
        stands in the editor, unsaved edits included.
        """
        if self._workspace is None:
            return {"files": []}
        files = []
        for f in self._workspace.files():
            uri = f.resolve().as_uri()
            source = self._docs.get(uri)
            if source is None:
                try:
                    source = f.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
            files.append(
                {"uri": uri, "diagnostics": diagnostics_for(source, f.resolve(), self._workspace)}
            )
        return {"files": files}

    def _handle(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        request_id = msg.get("id")

        if method == "initialize":
            roots = [
                p
                for p in (
                    _uri_path(f.get("uri", "")) for f in (params.get("workspaceFolders") or [])
                )
                if p is not None
            ]
            if not roots and params.get("rootUri"):
                root = _uri_path(params["rootUri"])
                roots = [root] if root is not None else []
            if not roots and params.get("rootPath"):
                roots = [Path(params["rootPath"])]
            if roots:
                self._workspace = Workspace(default_search_roots(roots))
            self._respond(
                request_id,
                {
                    "capabilities": {
                        # 1 = full text on every change. FFL files are small and
                        # the validator is fast; incremental sync would be more
                        # code for no perceptible gain.
                        "textDocumentSync": 1,
                        "completionProvider": {"triggerCharacters": ["."]},
                        "hoverProvider": True,
                        # not standard LSP: the ffl/catalog* requests below
                        "experimental": {
                            "fflCatalog": list(CatalogRequests.METHODS),
                            "fflCheckWorkspace": True,
                        },
                    },
                    "serverInfo": {"name": "facetwork-ffl", "version": "1"},
                },
            )
            return

        if method == "initialized":
            return

        if method == "shutdown":
            self._shutdown = True
            self._respond(request_id, None)
            return

        if method == "ffl/checkWorkspace":
            self._respond(request_id, self._check_workspace())
            return

        if method in CatalogRequests.METHODS:
            self._catalog_request(request_id, method, params)
            return

        if method == "exit":
            raise SystemExit(0 if self._shutdown else 1)

        doc = params.get("textDocument") or {}
        uri = doc.get("uri", "")

        if method == "textDocument/didOpen":
            self._docs[uri] = doc.get("text", "")
            self._publish(uri)
            return

        if method == "textDocument/didChange":
            changes = params.get("contentChanges") or []
            if changes:
                self._docs[uri] = changes[-1].get("text", "")
            self._publish(uri)
            return

        if method == "textDocument/didSave":
            if "text" in params:
                self._docs[uri] = params["text"]
            self._publish(uri)
            return

        if method == "textDocument/didClose":
            self._docs.pop(uri, None)
            # Clear the squiggles: a closed file's problems must not linger in
            # the panel as if they were still live.
            self._notify("textDocument/publishDiagnostics", {"uri": uri, "diagnostics": []})
            return

        if method == "textDocument/completion":
            self._respond(request_id, facet_completions(self._docs.get(uri, "")))
            return

        if method == "textDocument/hover":
            pos = params.get("position") or {}
            markdown = hover_for(
                self._docs.get(uri, ""), pos.get("line", 0), pos.get("character", 0)
            )
            self._respond(
                request_id,
                {"contents": {"kind": "markdown", "value": markdown}} if markdown else None,
            )
            return

        # Unknown request: answer anyway. Leaving a request outstanding hangs
        # some clients, which looks like the server crashed.
        if request_id is not None:
            self._respond(request_id, None)

    def serve(self) -> int:
        while True:
            msg = self._read_message()
            if msg is None:
                return 0
            try:
                self._handle(msg)
            except SystemExit:
                raise
            except Exception:  # noqa: BLE001 - one bad message must not end the session
                logger.debug("handler failed for %s", msg.get("method"), exc_info=True)
                if msg.get("id") is not None:
                    self._respond(msg["id"], None)


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="Language server for FFL")
    ap.add_argument("--log-level", default="WARNING")
    args = ap.parse_args(argv)
    # stdout is the protocol channel — anything else written there corrupts the
    # stream, so logs go to stderr.
    logging.basicConfig(level=args.log_level.upper(), stream=sys.stderr)

    server = LanguageServer(sys.stdin.buffer, sys.stdout.buffer)
    try:
        return server.serve()
    except SystemExit as exc:
        return int(exc.code or 0)
    except KeyboardInterrupt:
        return 0
