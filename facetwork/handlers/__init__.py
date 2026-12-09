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

"""Handlers that ship with Facetwork itself.

Domain handlers live in their own ``fwh_*`` packages and are registered by
``fw install domain``. These are different: they are part of the framework, so a
workflow can use them without installing anything or writing a handler.

Registration is idempotent and driven from the FFL that declares the facets, so
the two cannot drift — a facet added to ``facetwork/ffl/file.ffl`` without a
handler (or the reverse) is a registration-time error rather than a runtime
"no handler for facet" hours later.
"""

from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

# Built-in facet modules: the handler module, and the FFL that declares its
# facets. Both are listed so registration can CHECK them against each other.
_BUILTIN_MODULES: list[tuple[str, str]] = [
    ("facetwork.handlers.file_handlers", "file.ffl"),
    ("facetwork.handlers.http_handlers", "http.ffl"),
    ("facetwork.handlers.archive_handlers", "archive.ffl"),
    ("facetwork.handlers.exec_handlers", "exec.ffl"),
    ("facetwork.handlers.compare_handlers", "compare.ffl"),
    ("facetwork.handlers.provenance_handlers", "provenance.ffl"),
    ("facetwork.handlers.list_handlers", "list.ffl"),
]

# Built-in FFL with NO handler, on purpose. `fw.human.Approve` must never be
# claimed: its task waits, pending and owned by no one, until a person decides
# it (facetwork/runtime/approvals.py). Listed here rather than simply left out of
# _BUILTIN_MODULES so the check below can still catch a shipped FFL file that
# was forgotten.
_HANDLERLESS_FFL: tuple[str, ...] = ("human.ffl",)

# Generous relative to the work: a Copy or Hash of a large artifact is legitimate
# and must not be cut off by a default sized for a quick computation.
_BUILTIN_TIMEOUT_MS = 600_000


def _ffl_path(filename: str) -> str:
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ffl", filename
    )


def builtin_facets() -> dict[str, str]:
    """Map of facet name -> handler module URI, for every built-in facet."""
    return {facet: uri for facet, (uri, _timeout) in _builtin_entries().items()}


def _builtin_entries() -> dict[str, tuple[str, int]]:
    """facet name -> (module URI, timeout_ms).

    A module may set ``HANDLER_TIMEOUT_MS`` to override the default — 0 disables
    the per-handler execution timeout, which is what a handler wrapping a
    long-running external tool needs (see ``exec_handlers``).
    """
    import importlib

    out: dict[str, tuple[str, int]] = {}
    for module_name, _ffl in _BUILTIN_MODULES:
        module = importlib.import_module(module_name)
        if not module.__file__:  # a namespace package has no file to point a runner at
            raise RuntimeError(f"built-in handler module {module_name} has no __file__")
        uri = f"file://{os.path.abspath(module.__file__)}"
        timeout = getattr(module, "HANDLER_TIMEOUT_MS", _BUILTIN_TIMEOUT_MS)
        for facet in module.facet_names():
            out[facet] = (uri, int(timeout))
    return out


def declared_facets() -> set[str]:
    """Facet names declared in the shipped FFL.

    Parsed rather than hardcoded: the FFL is the contract, and a list repeated
    here would be one more thing to forget to update.
    """
    from facetwork import parse

    names: set[str] = set()
    for _module_name, ffl_name in _BUILTIN_MODULES:
        path = _ffl_path(ffl_name)
        if not os.path.isfile(path):
            continue
        with open(path) as fh:
            program = parse(fh.read())
        for ns in getattr(program, "namespaces", []) or []:
            prefix = f"{ns.name}." if getattr(ns, "name", "") else ""
            for decl in getattr(ns, "event_facets", None) or []:
                sig = getattr(decl, "sig", None)
                name = getattr(sig, "name", None) if sig is not None else None
                if name:
                    names.add(f"{prefix}{name}")
    return names


def unaccounted_builtin_ffl() -> list[str]:
    """Shipped FFL files that are neither paired with a handler module nor
    declared handler-less. Non-empty means a file was added and forgotten."""
    from facetwork.builtin_ffl import builtin_ffl_paths

    known = {ffl for _module, ffl in _BUILTIN_MODULES} | set(_HANDLERLESS_FFL)
    return sorted(
        os.path.basename(p) for p in builtin_ffl_paths() if os.path.basename(p) not in known
    )


def register_builtin_handlers(persistence: Any) -> int:
    """Register the framework's own handlers. Idempotent.

    Called at runner startup, so every runner can serve these regardless of
    which domains it has installed. Returns the number registered.

    Raises when the FFL and the handlers disagree. That check is the point: the
    failure it prevents is a facet that compiles, dispatches, and then dies on a
    runner with "no handler", far from the change that caused it.
    """
    import time

    from facetwork.runtime.entities import HandlerRegistration

    unaccounted = unaccounted_builtin_ffl()
    if unaccounted:
        raise RuntimeError(
            f"shipped FFL with no handler module and not declared handler-less: {unaccounted} — "
            "add it to _BUILTIN_MODULES, or to _HANDLERLESS_FFL if nothing may claim it"
        )

    entries = _builtin_entries()
    handlers = {facet: uri for facet, (uri, _t) in entries.items()}
    declared = declared_facets()
    if declared:
        missing_handler = declared - set(handlers)
        missing_decl = set(handlers) - declared
        if missing_handler or missing_decl:
            raise RuntimeError(
                "built-in facets and handlers disagree — "
                f"declared without a handler: {sorted(missing_handler)}; "
                f"handled but not declared: {sorted(missing_decl)}"
            )

    now = int(time.time() * 1000)  # ms, an int like every other registration path
    count = 0
    for facet_name, (module_uri, timeout_ms) in sorted(entries.items()):
        persistence.save_handler_registration(
            HandlerRegistration(
                facet_name=facet_name,
                module_uri=module_uri,
                entrypoint="handle",
                version="1.0.0",
                checksum="",
                timeout_ms=timeout_ms,
                metadata={"builtin": "true"},
                created=now,
                updated=now,
            )
        )
        count += 1
    logger.info("Registered %d built-in handler(s)", count)
    return count
