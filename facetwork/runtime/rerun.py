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

"""Re-run From Here: reset one step and delete what depends on it.

One implementation for every surface — the dashboard's step page and the
`fw_rerun_step` MCP tool — the way `workflow_repair.repair_workflow` serves
the repair surfaces. It was dashboard-only, and the evaluator carried a second
copy (`Evaluator.rerun_step`) that infers dependents by scanning parameter
VALUES, which by then are resolved values rather than step references; this
one reads the real reference graph from the compiled AST.

Re-run differs from retry in what it resets. Retry resets only ERRORED
ancestors; re-run resets every TERMINAL ancestor, so the blocks above the step
finish again. That is what fills a gap left by `foreach … partial into NAME`:
the run is complete, the foreach block completes again, `missing` is
recomputed and the `+=` aggregate rebuilt. Retry on the same step re-runs it
and changes nothing the run reports.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from .mixin_alias import is_mixin_sub_step as _is_mixin_sub_step

logger = logging.getLogger(__name__)


class StepNotFound(LookupError):
    """No step with that id."""


def compiled_ast_for_workflow(workflow_id: str, store) -> dict | None:
    """The compiled AST for a workflow run (from its runner), or None."""
    runner = store.get_runner(workflow_id)
    if runner is None or not getattr(runner, "compiled_ast", None):
        runner = next(
            (
                r
                for r in store.get_runners_by_workflow(workflow_id)
                if getattr(r, "compiled_ast", None)
            ),
            None,
        )
    return getattr(runner, "compiled_ast", None) if runner else None


def iter_ast_blocks(node):
    """Yield every andThen-block dict (has a 'steps' list) in the compiled AST."""
    if isinstance(node, dict):
        if isinstance(node.get("steps"), list):
            yield node
        for v in node.values():
            yield from iter_ast_blocks(v)
    elif isinstance(node, list):
        for item in node:
            yield from iter_ast_blocks(item)


def find_downstream_by_name(
    target_name: str,
    all_steps: list,
    block_id: str,
    stmt_name_to_id: dict[str, str],
    compiled_ast: dict | None,
) -> set[str]:
    """Runtime statement IDs (in this block) that TRANSITIVELY depend on
    ``target_name``, computed from the compiled AST's real ``step.field``
    references — not by start_time.

    The old timestamp heuristic deleted every sibling that *started* after the
    target, destroying unrelated parallel-block work. We now build the block's
    real dependency graph (reusing the runtime's ``DependencyGraph``), reverse
    it, and BFS out from the target so only true dependents are removed. If the
    AST is unavailable or the block can't be located we return the empty set —
    a safe under-delete (only the target itself resets) rather than the previous
    over-delete.
    """
    if not compiled_ast or not target_name:
        return set()
    try:
        from .dependency import DependencyGraph
    except Exception:
        return set()

    # A statement name is unique within its block but MAY recur across blocks,
    # so among candidate AST blocks containing the target pick the one whose
    # statement names best overlap this runtime block's names.
    block_names = set(stmt_name_to_id.keys())
    best_graph = None
    best_overlap = -1
    for block_ast in iter_ast_blocks(compiled_ast):
        try:
            graph = DependencyGraph.from_ast(block_ast, set(), compiled_ast)
        except Exception:
            continue
        if target_name not in graph.name_to_id:
            continue
        overlap = len(block_names & set(graph.name_to_id.keys()))
        if overlap > best_overlap:
            best_overlap, best_graph = overlap, graph

    if best_graph is None:
        return set()

    # Reverse the dependency edges (id -> dependents) and BFS from the target.
    reverse: dict[str, set[str]] = {}
    for sid, dep_ids in best_graph.dependencies.items():
        for d in dep_ids:
            reverse.setdefault(d, set()).add(sid)

    downstream_ids: set[str] = set()
    queue = [best_graph.name_to_id[target_name]]
    while queue:
        cur = queue.pop(0)
        for dependent in reverse.get(cur, set()):
            if dependent not in downstream_ids:
                downstream_ids.add(dependent)
                queue.append(dependent)

    # Map graph ids -> names -> this block's runtime statement IDs.
    id_to_name = {v: k for k, v in best_graph.name_to_id.items()}
    result: set[str] = set()
    for gid in downstream_ids:
        name = id_to_name.get(gid)
        rid = stmt_name_to_id.get(name) if name else None
        if rid:
            result.add(rid)
    return result


def reset_ancestors_to_continue(step, store) -> None:
    """Reset ancestor blocks/containers to continue state (any terminal state).

    When the immediate descendant being re-run is a mixin sub-step, the
    container resumes at ``MIXIN_BLOCKS_CONTINUE`` so it re-waits on the
    aliased mixin instead of skipping past the mixin phase entirely.
    """
    from .states import StepState

    seen: set[str] = set()

    current_id = step.block_id
    while current_id and current_id not in seen:
        seen.add(current_id)
        ancestor = store.get_step(current_id)
        if ancestor is None:
            break
        if StepState.is_terminal(ancestor.state):
            ancestor.state = StepState.BLOCK_EXECUTION_CONTINUE
            ancestor.transition.current_state = StepState.BLOCK_EXECUTION_CONTINUE
            ancestor.transition.clear_error()
            ancestor.transition.request_transition = False
            ancestor.transition.changed = True
            store.save_step(ancestor)
        current_id = ancestor.block_id

    current_id = step.container_id
    immediate_child = step
    while current_id and current_id not in seen:
        seen.add(current_id)
        ancestor = store.get_step(current_id)
        if ancestor is None:
            break
        if StepState.is_terminal(ancestor.state):
            resume_state = container_resume_state(ancestor, immediate_child)
            ancestor.state = resume_state
            ancestor.transition.current_state = resume_state
            ancestor.transition.clear_error()
            ancestor.transition.request_transition = False
            ancestor.transition.changed = True
            store.save_step(ancestor)
        next_id = ancestor.block_id or ancestor.container_id
        immediate_child = ancestor
        current_id = next_id


def container_resume_state(ancestor, child) -> str:
    """Return the resume state for an errored container step depending
    on whether the immediate child being restarted is a mixin sub-step
    (errored at the parent's mixin phase) or a regular body step
    (errored at the parent's statement-block phase)."""
    from .states import StepState

    # The walk advances by ``block_id or container_id`` and so passes through
    # andThen BLOCK steps. A block must resume at its own continue state: the
    # block state machine has no exit from the statement one, and the changer
    # spins on it forever (see _reset_errored_ancestors).
    if ancestor.is_block:
        return StepState.BLOCK_EXECUTION_CONTINUE
    if _is_mixin_sub_step(child):
        return StepState.MIXIN_BLOCKS_CONTINUE
    return StepState.STATEMENT_BLOCKS_CONTINUE


def rerun_step(store: Any, step_id: str, force: bool = False) -> dict[str, Any]:
    """Reset *step_id* to run again and delete its downstream dependents.

    Returns ``{"success": True, "step_id", "previous_state", "deleted",
    "forced_running"}``, or ``{"success": False, "error": "running_dependents",
    "message", "blockers"}`` when a dependent's task is RUNNING and *force* is
    false: deleting it would leave a runner mid-handler with no step to write
    back to. Raises :class:`StepNotFound`.
    """
    from .entities import StepLogEntry, StepLogLevel, StepLogSource, TaskState
    from .states import StepState
    from .types import generate_id

    step = store.get_step(step_id)
    if not step:
        raise StepNotFound(step_id)

    prev_state = step.state
    block_id = step.block_id

    # Mixin sub-steps don't live in a block, so the normal
    # find-downstream-in-the-same-block path skips them entirely.  We
    # re-target the search at the parent step (the mixin's container)
    # so the rerun picks up everything that depended on the parent's
    # output — typically the natural intent of "re-run this mixin".
    # The mixin sub-step itself is reset to CREATED below in the same
    # path as a regular target, just with a different reset state.
    search_step = step
    if _is_mixin_sub_step(step) and step.container_id:
        parent = store.get_step(step.container_id)
        if parent is not None:
            search_step = parent
            block_id = parent.block_id

    # Find all steps in the workflow
    all_steps = list(store.get_steps_by_workflow(step.workflow_id))

    # Build parent->children maps
    by_block: dict[str, list[str]] = {}
    by_container: dict[str, list[str]] = {}
    for s in all_steps:
        if s.block_id:
            by_block.setdefault(s.block_id, []).append(s.id)
        if s.container_id:
            by_container.setdefault(s.container_id, []).append(s.id)

    # Find downstream sibling steps in the same block of search_step
    # (the parent step when target is a mixin sub-step, otherwise the
    # target itself).  A step is downstream if it was created after
    # search_step's statement and depends on its results.
    target_stmt_id = str(search_step.statement_id) if search_step.statement_id else ""
    downstream_step_ids: list[str] = []

    if block_id and target_stmt_id:
        # Get sibling step names for dependency inference
        stmt_name_to_id: dict[str, str] = {}
        for s in all_steps:
            if s.block_id == block_id and s.statement_name:
                stmt_name_to_id[s.statement_name] = str(s.statement_id)

        # Find steps that transitively depend on search_step, from the real
        # reference graph in the compiled AST (not a start_time heuristic).
        target_name = search_step.statement_name or ""
        compiled_ast = compiled_ast_for_workflow(step.workflow_id, store)
        downstream_stmts = find_downstream_by_name(
            target_name,
            all_steps,
            block_id,
            stmt_name_to_id,
            compiled_ast,
        )

        # Collect downstream step IDs and all their descendants
        for s in all_steps:
            if s.block_id == block_id and str(s.statement_id) in downstream_stmts:
                downstream_step_ids.append(s.id)
                # Collect descendants
                stack = [s.id]
                seen: set[str] = {s.id}
                while stack:
                    sid = stack.pop()
                    for child_id in by_block.get(sid, []) + by_container.get(sid, []):
                        if child_id not in seen:
                            seen.add(child_id)
                            downstream_step_ids.append(child_id)
                            stack.append(child_id)

    # When re-running a mixin sub-step we also need to clear the
    # parent's body so the parent's andThen re-executes fresh against
    # the new mixin returns.  Otherwise the body's already-completed
    # child steps stay put and the parent skips them on the second
    # pass.  Delete the parent's body block(s) and their descendants;
    # the parent will re-create them when it walks STATEMENT_BLOCKS
    # again.
    if _is_mixin_sub_step(step) and step.container_id:
        body_block_ids = [
            s.id
            for s in all_steps
            if s.container_id == step.container_id
            and s.id != step.id  # don't delete the mixin sub-step itself
            and not s.statement_name  # skip sibling mixin sub-steps
        ]
        for bid in body_block_ids:
            if bid not in downstream_step_ids:
                downstream_step_ids.append(bid)
            stack = [bid]
            seen = {bid}
            while stack:
                sid = stack.pop()
                for child_id in by_block.get(sid, []) + by_container.get(sid, []):
                    if child_id not in seen:
                        seen.add(child_id)
                        if child_id not in downstream_step_ids:
                            downstream_step_ids.append(child_id)
                        stack.append(child_id)

    # Safety: refuse to delete dependents that have a running task unless
    # the caller explicitly forces.  Re-running a step while a dependent is
    # mid-handler would orphan that handler (its step row would vanish).
    if downstream_step_ids and not force:
        running_blockers: list[dict] = []
        for ds_id in downstream_step_ids:
            ds_task = store.get_task_for_step(ds_id)
            if ds_task is not None and ds_task.state == TaskState.RUNNING:
                ds_step = store.get_step(ds_id)
                running_blockers.append(
                    {
                        "step_id": ds_id,
                        "facet_name": (ds_step.facet_name if ds_step else "") or "",
                        "task_uuid": ds_task.uuid,
                    }
                )
        if running_blockers:
            return {
                "success": False,
                "error": "running_dependents",
                "message": (
                    f"{len(running_blockers)} dependent step(s) have running tasks. "
                    "Pass force=true to stop and delete them."
                ),
                "blockers": running_blockers,
            }

    # Delete downstream steps
    forced_running: list[str] = []
    if downstream_step_ids:
        if force:
            forced_running = [
                ds_id
                for ds_id in downstream_step_ids
                if (t := store.get_task_for_step(ds_id)) is not None
                and t.state == TaskState.RUNNING
            ]
            for ds_id in forced_running:
                ds_step = store.get_step(ds_id)
                forced_entry = StepLogEntry(
                    uuid=generate_id(),
                    step_id=ds_id,
                    workflow_id=(ds_step.workflow_id if ds_step else step.workflow_id),
                    facet_name=(ds_step.facet_name if ds_step else "") or "",
                    source=StepLogSource.FRAMEWORK,
                    level=StepLogLevel.WARNING,
                    message=(
                        f"Forcibly removed by re-run of upstream step {step_id} "
                        f"while task was RUNNING"
                    ),
                    time=int(time.time() * 1000),
                )
                store.save_step_log(forced_entry)
        store.delete_step_logs_for_steps(downstream_step_ids)
        store.delete_tasks_for_steps(downstream_step_ids)
        store.delete_steps(downstream_step_ids)

    # Reset the target step.  Mixin sub-steps reset to CREATED so they
    # walk the whole STEP_TRANSITIONS lifecycle again (re-bind params,
    # re-run body, re-capture); other steps reset to EVENT_TRANSMIT,
    # matching the regular evaluator.retry_step semantics.
    if _is_mixin_sub_step(step):
        step.state = StepState.CREATED
        step.transition.current_state = StepState.CREATED
    else:
        step.state = StepState.EVENT_TRANSMIT
        step.transition.current_state = StepState.EVENT_TRANSMIT
    step.transition.clear_error()
    step.transition.request_transition = False
    step.transition.changed = True
    # Clear old return values so downstream steps get fresh data
    step.attributes.returns = {}
    store.save_step(step)

    # When the rerun target is a mixin sub-step, also clear the parent's
    # returns so the parent's body re-yields fresh results.  The parent's
    # body was deleted above (via downstream_step_ids), so capture will
    # rebuild returns from scratch on the second pass.
    if _is_mixin_sub_step(step) and step.container_id:
        parent = store.get_step(step.container_id)
        if parent is not None:
            parent.attributes.returns = {}
            store.save_step(parent)

    # A re-run asks for a FRESH answer: drop the recorded model and tool calls
    # of the target and of every downstream step (journal.py), or the re-run
    # would replay exactly what it is being re-run to replace.
    try:
        store.delete_call_journal([step_id, *downstream_step_ids])
    except Exception as exc:  # noqa: BLE001 - a journal outage must not block a re-run
        logger.warning(
            "re-run of step %s (%s): could not clear its call journal, so it may "
            "replay recorded answers: %s",
            step_id,
            step.facet_name,
            exc,
        )

    # Reset associated task
    task = store.get_task_for_step(step_id)
    if task is not None:
        task.state = "pending"
        task.error = None
        store.save_task(task)

    # Reset ancestor blocks to continue state
    reset_ancestors_to_continue(step, store)

    # Log
    entry = StepLogEntry(
        uuid=generate_id(),
        step_id=step_id,
        workflow_id=step.workflow_id,
        facet_name=step.facet_name or "",
        source=StepLogSource.FRAMEWORK,
        level=StepLogLevel.WARNING,
        message=(
            f"Step re-run (was {prev_state}): {len(downstream_step_ids)} downstream step(s) deleted"
        ),
        time=int(time.time() * 1000),
    )
    store.save_step_log(entry)

    return {
        "success": True,
        "step_id": step_id,
        "previous_state": prev_state,
        "deleted": len(downstream_step_ids),
        "forced_running": forced_running,
    }
