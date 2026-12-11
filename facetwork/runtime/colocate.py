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

"""`with Colocate(group = "…")`: steps that must run where their files are.

Design: docs/architecture/ffl-colocate.md. In short:

- Every step labelled with the same group in one block INSTANCE runs on the
  runners that share one scratch volume. Inside a `foreach` each iteration is
  its own group.
- The validator guarantees one ENTRY member that every other member depends
  on. Only the entry is placed freely; it carries the largest literal
  `Requires` floor of the whole group, so it cannot land on a host that a
  later member could not run on.
- The pin is a RESOURCE DIMENSION, `scratchvol_<id>`, which only runners that
  read the same `.fw-scratch-id` file advertise. Claim routing (direct and
  through the per-host claimer), the in-memory store and `fw maint
  unsatisfiable` already handle "a dimension only some runners advertise", so a
  pinned task needs no new claim machinery.
- When no live runner advertises a pinned task's volume for
  `FW_COLOCATE_LOST_MS`, the stuck-step sweep re-runs the group from its entry
  (at most `FW_COLOCATE_MAX_REBINDS` times), then fails the member with a named
  error. A pin to a host that has gone never waits forever.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

#: Resource-dimension prefix of a scratch-volume pin. A runner advertises
#: ``scratchvol_<id>: 1``; a pinned task requires the same key.
SCRATCH_DIM_PREFIX = "scratchvol_"
#: Key in a task's ``data`` holding its group membership.
DATA_KEY = "_fw_colocate"
#: Dimension used when the entry's volume could not be found. No runner
#: advertises it, so the task is treated as lost and the group re-runs.
UNBOUND_DIM = SCRATCH_DIM_PREFIX + "unbound"
_ID_FILE = ".fw-scratch-id"
_ID_RE = re.compile(r"^[0-9a-f]{12,32}$")


def lost_ms() -> int:
    """How long a pinned task may have no live runner before its group re-runs."""
    return int(os.environ.get("FW_COLOCATE_LOST_MS", "600000"))


def max_rebinds() -> int:
    """How many times a group may re-run from its entry before a member fails."""
    return int(os.environ.get("FW_COLOCATE_MAX_REBINDS", "2"))


def keep_days() -> float:
    """How long a group directory of a run that did not complete is kept."""
    return float(os.environ.get("FW_GROUP_DIR_KEEP_DAYS", "3"))


# -- the scratch volume -------------------------------------------------------


def scratch_root() -> str:
    """Where this runner stages local files: ``FW_LOCAL_SCRATCH``, else a
    per-user temp dir (shared by processes on one host, private to a
    container that binds nothing, which is exactly who can see its files)."""
    return os.environ.get("FW_LOCAL_SCRATCH") or os.path.join(tempfile.gettempdir(), "fw-scratch")


_ID_CACHE: dict[str, str | None] = {}


def scratch_id(root: str | None = None) -> str | None:
    """The identity of this runner's scratch volume, created on first use.

    Containers that bind the same host directory read the same file, so they
    get the same id; a different bind, host or disk gets a different one. None
    when the directory cannot be written (the runner then advertises no
    volume and never takes a pinned task, which is the safe direction).
    """
    root = root or scratch_root()
    if root in _ID_CACHE:
        return _ID_CACHE[root]
    sid: str | None = None
    try:
        os.makedirs(root, exist_ok=True)
        path = os.path.join(root, _ID_FILE)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            fd = -1
        if fd >= 0:
            with os.fdopen(fd, "w") as fh:
                fh.write(uuid.uuid4().hex[:16] + "\n")
        with open(path) as fh:
            raw = fh.read().strip()
        sid = raw if _ID_RE.match(raw) else None
        if sid is None:
            logger.warning("Ignoring malformed scratch id in %s", path)
    except OSError as exc:
        logger.warning(
            "No scratch-volume identity for %s (%s): pinned tasks skip this runner", root, exc
        )
        sid = None
    _ID_CACHE[root] = sid
    return sid


def scratch_dimension(root: str | None = None) -> str | None:
    """``scratchvol_<id>`` for this runner's volume, or None."""
    sid = scratch_id(root)
    return f"{SCRATCH_DIM_PREFIX}{sid}" if sid else None


def pinned_dimension(task: Any) -> str | None:
    """The scratch-volume dimension a task is pinned to, if any."""
    for key in getattr(task, "requires", None) or {}:
        if isinstance(key, str) and key.startswith(SCRATCH_DIM_PREFIX):
            return key
    return None


def group_dir(
    workflow_id: str,
    block_id: str,
    group: str,
    entry_task: str,
    generation: int,
    root: str | None = None,
) -> str:
    """``<scratch>/fw-groups/<run>/<block>-<group>/<entry>-a<generation>``.

    The generation is the entry task's claim number when it completed, so a
    group that was re-run (or an entry that was reclaimed) never reads a
    half-written tree from an earlier execution.
    """
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", group) or "group"
    return os.path.join(
        root or scratch_root(),
        "fw-groups",
        workflow_id or "run",
        f"{(block_id or 'block')[:12]}-{safe}",
        f"{(entry_task or 'entry')[:8]}-a{int(generation or 0)}",
    )


# -- the group plan (from the block's dependency graph) ----------------------


def _mixin_target(m: Any) -> str:
    return (m.get("target") or m.get("name") or "") if isinstance(m, dict) else ""


def group_label(mixins: Any) -> str | None:
    """The ``Colocate(group = "…")`` label among a step's call-site mixins."""
    for m in mixins or []:
        target = _mixin_target(m)
        if target != "Colocate" and not target.endswith(".Colocate"):
            continue
        for arg in m.get("args", []) or []:
            if arg.get("name") != "group":
                continue
            v = arg.get("value")
            if isinstance(v, dict):
                v = v.get("value")
            if isinstance(v, str) and v:
                return v
    return None


def literal_floor(mixins: Any) -> dict[str, float]:
    """Literal numeric ``Requires`` floors (a ``"$.param"`` value is unknown
    until that step runs, so it cannot be folded into the entry's floor)."""
    out: dict[str, float] = {}
    for m in mixins or []:
        target = _mixin_target(m)
        if target != "Requires" and not target.endswith(".Requires"):
            continue
        for arg in m.get("args", []) or []:
            v = arg.get("value")
            if isinstance(v, dict):
                v = v.get("value")
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
                continue
            name = arg.get("name", "")
            if name:
                out[name] = max(out.get(name, 0.0), float(v))
    return out


def merge_floor(into: dict, extra: dict) -> dict:
    """Element-wise maximum of two floors."""
    out = dict(into or {})
    for k, v in (extra or {}).items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = max(float(out.get(k, 0.0)), float(v))
    return out


@dataclass
class GroupPlan:
    group: str
    entry_name: str
    is_entry: bool
    members: list[Any] = field(default_factory=list)  # StatementDefinition


def plan_for(stmt: Any, graph: Any) -> GroupPlan | None:
    """This statement's group in its block, or None when it has no group.

    The entry is the one member that depends on no other member (the
    validator rule COLOCATE_NO_ENTRY guarantees there is exactly one). A graph
    that breaks that rule anyway returns None with a warning rather than
    guessing, so the step runs unpinned exactly as before this feature.
    """
    if stmt is None or graph is None:
        return None
    label = group_label(getattr(stmt, "mixins", None))
    if not label:
        return None
    statements = getattr(graph, "statements", {}) or {}
    members = [s for s in statements.values() if group_label(getattr(s, "mixins", None)) == label]
    ids = {m.id for m in members}
    deps = getattr(graph, "dependencies", {}) or {}

    def reaches_member(sid: str) -> bool:
        seen: set[str] = set()
        stack = list(deps.get(sid, ()) or ())
        while stack:
            d = stack.pop()
            if d in seen:
                continue
            seen.add(d)
            if d in ids:
                return True
            stack.extend(deps.get(d, ()) or ())
        return False

    entries = [m for m in members if not reaches_member(m.id)]
    if len(members) < 2 or len(entries) != 1:
        logger.warning(
            "Colocate group '%s' (step %s) has %d member(s) and %d entr(ies); running it unpinned",
            label,
            getattr(stmt, "name", "?"),
            len(members),
            len(entries),
        )
        return None
    entry = entries[0]
    return GroupPlan(
        group=label, entry_name=entry.name, is_entry=entry.id == stmt.id, members=members
    )


def group_floor(plan: GroupPlan, facet_definition: Any) -> dict[str, float]:
    """Largest literal floor across the group: call-site and facet-level."""
    out: dict[str, float] = {}
    for m in plan.members:
        try:
            fdef = facet_definition(getattr(m, "facet_name", "")) or {}
        except Exception:  # noqa: BLE001 — a floor is best-effort
            fdef = {}
        out = merge_floor(
            out, literal_floor(fdef.get("mixins", []) if isinstance(fdef, dict) else [])
        )
        out = merge_floor(out, literal_floor(getattr(m, "mixins", None)))
    return out


def entry_execution(persistence: Any, block_id: str, entry_name: str) -> tuple[Any, Any]:
    """(entry step, the task that completed it) for one block instance.

    The member depends on the entry, so the entry step is complete; its most
    recently updated task is the execution that completed it. Its state may
    still read "running" for a moment (the result is applied before the task
    row is closed), so the state is not filtered on.
    """
    step = next(
        (s for s in persistence.get_steps_by_block(block_id) if s.statement_name == entry_name),
        None,
    )
    if step is None:
        return None, None
    tasks = [
        t
        for t in persistence.get_tasks_by_step(step.id)
        if not str(getattr(t, "name", "")).startswith(("fw:", "_fw_"))
    ]
    if not tasks:
        return step, None
    return step, max(
        tasks, key=lambda t: (getattr(t, "updated", 0) or 0, getattr(t, "attempt", 0) or 0)
    )


def volume_of(persistence: Any, task: Any) -> str | None:
    """The scratch dimension advertised by the runner that holds/held ``task``."""
    sid = getattr(task, "server_id", "") if task is not None else ""
    if not sid:
        return None
    try:
        server = persistence.get_server(sid)
    except Exception:  # noqa: BLE001
        return None
    for key in (getattr(server, "resources", None) or {}) if server else {}:
        if isinstance(key, str) and key.startswith(SCRATCH_DIM_PREFIX):
            return key
    return None


# -- lost hosts ---------------------------------------------------------------


def live_servers(servers: Any, now_ms: int, timeout_ms: int | None = None) -> list[Any]:
    """Servers that are running and pinged within the reaper timeout."""
    timeout = timeout_ms or int(os.environ.get("FW_REAPER_TIMEOUT_MS", "120000"))
    return [
        s
        for s in servers or []
        if getattr(s, "state", "") == "running"
        and (getattr(s, "ping_time", 0) or 0) >= now_ms - timeout
    ]


def classify(task: Any, live: list[Any], now_ms: int, lost_after_ms: int | None = None) -> str:
    """ "wait", "lost" (no live runner on its volume) or "no_handler"
    (the volume is up, but none of its runners serves this facet)."""
    dim = pinned_dimension(task)
    if not dim:
        return "wait"
    age = now_ms - (getattr(task, "created", 0) or 0)
    if age < (lost_after_ms if lost_after_ms is not None else lost_ms()):
        return "wait"
    holders = [s for s in live if dim in (getattr(s, "resources", None) or {})]
    if not holders:
        return "lost"
    name = getattr(task, "name", "")
    for s in holders:
        handlers = getattr(s, "handlers", None) or []
        if not handlers or name in handlers:
            return "wait"  # serves it, or cannot tell: never fail on a guess
    return "no_handler"


# -- housekeeping -------------------------------------------------------------


def sweep_group_dirs(persistence: Any, now_ms: int | None = None, root: str | None = None) -> int:
    """Delete this volume's group directories of finished runs.

    A completed run's directories go at once; a failed, cancelled or unknown
    run's after ``FW_GROUP_DIR_KEEP_DAYS`` (kept for inspection); a running
    run's are never touched. Returns the number of run directories removed.
    """
    base = os.path.join(root or scratch_root(), "fw-groups")
    try:
        entries = os.listdir(base)
    except OSError:
        return 0
    now_s = (now_ms or int(time.time() * 1000)) / 1000.0
    keep_s = keep_days() * 86400
    removed = 0
    for wf in entries:
        path = os.path.join(base, wf)
        try:
            runners = list(persistence.get_runners_by_workflow(wf))
        except Exception:  # noqa: BLE001 — never delete on a failed read
            continue
        states = {getattr(r, "state", "") for r in runners}
        if "running" in states or "created" in states or "paused" in states:
            continue
        try:
            age = now_s - os.path.getmtime(path)
        except OSError:
            continue
        if states == {"completed"} or age > keep_s:
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
    return removed
