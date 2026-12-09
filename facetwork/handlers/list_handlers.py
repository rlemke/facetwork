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

"""Handlers for the built-in ``fw.list`` facets (``facetwork/ffl/list.ffl``).

Pairing two lists by position (``Zip``) or by key (``Join``). Both are pure:
no I/O, no state, so running one twice is harmless.

The rule both follow is that an item which does not pair is never dropped.
``Zip`` refuses lists of different length; ``Join`` returns the unmatched
items. Every refusal is a ``PermanentError``: the same input fails the same way
on every retry, so retrying would only spend the budget.
"""

from __future__ import annotations

import json
from typing import Any

from facetwork.runtime.errors import PermanentError

NAMESPACE = "fw.list"

_MISSING = object()


def _as_list(params: dict[str, Any], name: str) -> list[Any]:
    """Read a ``Json`` list param, which may arrive decoded or as JSON text."""
    raw = params.get(name)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else []
        except ValueError as exc:
            raise PermanentError(f"{name} is not valid JSON: {exc}") from exc
    if raw is None:
        raise PermanentError(f"{name} is null; expected a list")
    if not isinstance(raw, list):
        raise PermanentError(f"{name} must be a list, got {type(raw).__name__}")
    return raw


def handle_zip(params: dict[str, Any]) -> dict[str, Any]:
    left = _as_list(params, "left")
    right = _as_list(params, "right")
    if len(left) != len(right):
        raise PermanentError(
            f"fw.list.Zip: left has {len(left)} items and right has {len(right)}; "
            "pairing by position would misalign every pair after the gap. "
            "If the lists share a key, use fw.list.Join"
        )
    pairs = [{"left": a, "right": b} for a, b in zip(left, right, strict=True)]
    return {"pairs": pairs, "count": len(pairs)}


def _lookup(item: Any, path: str) -> Any:
    cur = item
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return _MISSING
        cur = cur[part]
    return cur


def _key_of(item: Any, path: str, side: str, index: int) -> Any:
    value = _lookup(item, path)
    if value is _MISSING:
        raise PermanentError(
            f"fw.list.Join: {side}[{index}] has no field {path!r}"
            + ("" if isinstance(item, dict) else f" (it is a {type(item).__name__}, not an object)")
        )
    if isinstance(value, (dict, list)):
        raise PermanentError(
            f"fw.list.Join: {side}[{index}].{path} is a {type(value).__name__}; "
            "a key must be a string, number, boolean or null"
        )
    # bool is an int subclass: keep True and 1 apart, as exact comparison promises.
    return (type(value).__name__, value)


def _index(items: list[Any], path: str, side: str, duplicates: str) -> dict[Any, list[int]]:
    out: dict[Any, list[int]] = {}
    for i, item in enumerate(items):
        key = _key_of(item, path, side, i)
        seen = out.setdefault(key, [])
        if seen and duplicates == "fail":
            raise PermanentError(
                f"fw.list.Join: key {path}={key[1]!r} occurs more than once in {side} "
                f'(positions {seen[0]} and {i}); pass duplicates = "all" to pair every combination'
            )
        seen.append(i)
    return out


def handle_join(params: dict[str, Any]) -> dict[str, Any]:
    left = _as_list(params, "left")
    right = _as_list(params, "right")
    left_key = params.get("left_key") or ""
    if not left_key:
        raise PermanentError("fw.list.Join: left_key is required")
    right_key = params.get("right_key") or left_key
    duplicates = params.get("duplicates") or "fail"
    if duplicates not in ("fail", "all"):
        raise PermanentError(
            f'fw.list.Join: duplicates must be "fail" or "all", got {duplicates!r}'
        )

    by_left = _index(left, left_key, "left", duplicates)
    by_right = _index(right, right_key, "right", duplicates)

    pairs: list[dict[str, Any]] = []
    left_only: list[Any] = []
    for i, item in enumerate(left):
        key = _key_of(item, left_key, "left", i)
        if by_left[key][0] != i:
            continue  # a later duplicate: its pairs were emitted with the first
        matches = by_right.get(key)
        if not matches:
            left_only.extend(left[j] for j in by_left[key])
            continue
        for j in by_left[key]:
            pairs.extend({"left": left[j], "right": right[k]} for k in matches)
    # In right's own order, not grouped by key.
    unmatched = sorted(k for key, ks in by_right.items() if key not in by_left for k in ks)
    right_only = [right[k] for k in unmatched]
    return {
        "pairs": pairs,
        "left_only": left_only,
        "right_only": right_only,
        "count": len(pairs),
    }


_DISPATCH: dict[str, Any] = {
    f"{NAMESPACE}.Zip": handle_zip,
    f"{NAMESPACE}.Join": handle_join,
}


def handle(payload: dict) -> dict:
    """RegistryRunner entrypoint — one entrypoint, dispatching on ``_facet_name``."""
    facet = payload["_facet_name"]
    handler = _DISPATCH.get(facet)
    if handler is None:
        raise KeyError(f"no built-in list handler for {facet!r}")
    return handler(payload)


def facet_names() -> list[str]:
    return sorted(_DISPATCH)


__all__ = ["facet_names", "handle", "handle_join", "handle_zip"]
