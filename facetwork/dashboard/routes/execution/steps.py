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

"""Step routes — list and detail."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import RedirectResponse

from facetwork.runtime.mixin_alias import is_mixin_sub_step as _is_mixin_sub_step

from ...dependencies import get_store

router = APIRouter(prefix="/steps")


def _resolve_step_names(step, store) -> dict:
    """Resolve human-readable names for step hierarchy fields."""
    names: dict[str, str] = {}

    # Workflow name: find a runner whose workflow_id matches
    runner = None
    if step.workflow_id:
        try:
            runners = store.get_all_runners()
            for r in runners:
                if r.workflow_id == step.workflow_id:
                    runner = r
                    names["workflow"] = r.workflow.name
                    break
        except Exception:
            pass

    # Facet name on this step
    if step.facet_name:
        names["facet"] = step.facet_name

    # Statement name: prefer persisted statement_name, fall back to AST resolution
    if step.statement_name:
        names["statement"] = step.statement_name
    elif step.statement_id and runner:
        try:
            stmt_name = _resolve_statement_name(step.statement_id, runner, store)
            if stmt_name:
                names["statement"] = stmt_name
        except Exception:
            pass

    # Container: look up the container step
    if step.container_id:
        try:
            container = store.get_step(step.container_id)
            if container:
                parts = [container.object_type]
                if container.facet_name:
                    parts.append(container.facet_name)
                names["container"] = " — ".join(parts)
        except Exception:
            pass

    # Block: look up the block step
    if step.block_id:
        try:
            block = store.get_step(step.block_id)
            if block:
                parts = [block.object_type]
                if block.facet_name:
                    parts.append(block.facet_name)
                names["block"] = " — ".join(parts)
        except Exception:
            pass

    return names


def _resolve_statement_name(statement_id: str, runner, store) -> str | None:
    """Look up the statement name from the flow's compiled AST."""
    import json

    flow = store.get_flow(runner.workflow.flow_id)
    if not flow:
        return None

    from facetwork.ast_utils import find_all_workflows

    if flow.compiled_ast:
        program_dict = flow.compiled_ast
    elif flow.compiled_sources:
        from facetwork.emitter import JSONEmitter
        from facetwork.parser import FFLParser

        parser = FFLParser()
        ast = parser.parse(flow.compiled_sources[0].content)
        emitter = JSONEmitter(include_locations=False)
        program_dict = json.loads(emitter.emit(ast))
    else:
        return None

    for wf in find_all_workflows(program_dict):
        body = wf.get("body")
        if not body:
            continue
        result = _find_statement_in_block(statement_id, body)
        if result:
            return result

    return None


def _find_statement_in_block(statement_id: str, block: dict) -> str | None:
    """Recursively search a block AST for a statement by ID."""
    for stmt in block.get("steps", []):
        if stmt.get("id") == statement_id:
            name = stmt.get("name", "")
            facet = stmt.get("call", {}).get("target", "")
            if name and facet:
                return f"{name} = {facet}()"
            elif name:
                return name
            elif facet:
                return facet
        # Check nested bodies
        nested = stmt.get("body")
        if nested:
            result = _find_statement_in_block(statement_id, nested)
            if result:
                return result

    # Check yield
    yield_stmt = block.get("yield")
    if yield_stmt and yield_stmt.get("id") == statement_id:
        target = yield_stmt.get("call", {}).get("target", "")
        return f"yield {target}()" if target else "yield"

    return None


def _get_heartbeat_ts(step, store) -> int | None:
    """Return the last heartbeat timestamp (ms) for a running step's task, or None."""
    try:
        task = store.get_task_for_step(step.id)
    except Exception:
        return None
    if not task or task.state != "running":
        return None
    return task.task_heartbeat or task.updated or task.created


@router.post("/{step_id}/retry")
def retry_step(step_id: str, force: bool = False, store=Depends(get_store)):
    """Retry a failed step by resetting it to EVENT_TRANSMIT.

    By default refuses to proceed if the step's own task is currently
    RUNNING — resetting it to pending while a handler is in flight races
    with the live runner. Pass ``force=true`` to clear the running task
    anyway.
    """
    import time as _time

    from fastapi.responses import JSONResponse

    from facetwork.runtime.entities import (
        StepLogEntry,
        StepLogLevel,
        StepLogSource,
        TaskState,
    )
    from facetwork.runtime.states import StepState
    from facetwork.runtime.types import generate_id

    step = store.get_step(step_id)
    if not step:
        return RedirectResponse(url=f"/v3/steps/{step_id}", status_code=303)

    prev_state = step.state
    task = store.get_task_for_step(step_id)

    # Safety: refuse to reset a step whose handler is currently running.
    if task is not None and task.state == TaskState.RUNNING and not force:
        return JSONResponse(
            status_code=409,
            content={
                "error": "step_task_running",
                "message": (
                    "This step's task is currently RUNNING. Pass ?force=true to reset it anyway."
                ),
                "blockers": [
                    {
                        "step_id": step_id,
                        "facet_name": step.facet_name or "",
                        "task_uuid": task.uuid,
                    }
                ],
            },
        )

    # Mixin sub-steps walk the full STEP_TRANSITIONS lifecycle starting
    # from CREATED (FACET_INIT re-binds params, body re-executes, capture
    # rewrites returns).  Resetting to EVENT_TRANSMIT — the default for
    # regular event-facet steps — would skip the body re-execution.
    # Resetting to CREATED makes the retry semantics match the runtime's
    # own creation path written by MixinBlocksBeginHandler.
    if _is_mixin_sub_step(step):
        step.state = StepState.CREATED
        step.transition.current_state = StepState.CREATED
        step.attributes.returns = {}
    else:
        # Reset step state to EVENT_TRANSMIT (matches evaluator.retry_step logic)
        step.state = StepState.EVENT_TRANSMIT
        step.transition.current_state = StepState.EVENT_TRANSMIT
    step.transition.clear_error()
    step.transition.request_transition = False
    step.transition.changed = True
    store.save_step(step)

    # Reset associated task to pending
    if task is not None:
        forced_running = force and task.state == TaskState.RUNNING
        task.state = "pending"
        task.error = None
        store.save_task(task)
        if forced_running:
            forced_entry = StepLogEntry(
                uuid=generate_id(),
                step_id=step_id,
                workflow_id=step.workflow_id,
                facet_name=step.facet_name or "",
                source=StepLogSource.FRAMEWORK,
                level=StepLogLevel.WARNING,
                message="Forcibly retried while task was RUNNING",
                time=int(_time.time() * 1000),
            )
            store.save_step_log(forced_entry)

    # Reset errored ancestor blocks/containers so execution resumes
    _reset_errored_ancestors(step, store)

    # Emit step log entry for the manual retry
    entry = StepLogEntry(
        uuid=generate_id(),
        step_id=step_id,
        workflow_id=step.workflow_id,
        facet_name=step.facet_name or "",
        source=StepLogSource.FRAMEWORK,
        level=StepLogLevel.WARNING,
        message=f"Step manually restarted via dashboard (was {prev_state})",
        time=int(_time.time() * 1000),
    )
    store.save_step_log(entry)
    return RedirectResponse(url=f"/v3/steps/{step_id}", status_code=303)


@router.post("/{step_id}/retry-block")
def retry_block(step_id: str, force: bool = False, store=Depends(get_store)):
    """Retry all errored leaf steps under a block recursively.

    By default refuses if any errored leaf's task is currently RUNNING.
    Pass ``force=true`` to reset those tasks alongside the rest.
    """
    import time as _time

    from fastapi.responses import JSONResponse

    from facetwork.runtime.entities import (
        StepLogEntry,
        StepLogLevel,
        StepLogSource,
        TaskState,
    )
    from facetwork.runtime.states import StepState
    from facetwork.runtime.types import generate_id

    root = store.get_step(step_id)
    if not root:
        return RedirectResponse(url=f"/v3/steps/{step_id}", status_code=303)

    # Collect all steps in the workflow
    all_steps = list(store.get_steps_by_workflow(root.workflow_id))

    # Build parent->children maps
    by_block: dict[str, list[Any]] = {}
    by_container: dict[str, list[Any]] = {}
    step_by_id: dict[str, Any] = {}
    for s in all_steps:
        step_by_id[s.id] = s
        if s.block_id:
            by_block.setdefault(s.block_id, []).append(s)
        if s.container_id:
            by_container.setdefault(s.container_id, []).append(s)

    # Walk down to find errored leaf steps
    errored_leaves = []
    stack = [step_id]
    seen: set[str] = set()
    while stack:
        sid = stack.pop()
        if sid in seen:
            continue
        seen.add(sid)
        children = by_block.get(sid, []) + by_container.get(sid, [])
        if not children:
            s = step_by_id.get(sid)
            if s and s.state == StepState.STATEMENT_ERROR:
                errored_leaves.append(s)
        else:
            for child in children:
                if child.state == StepState.STATEMENT_ERROR:
                    stack.append(child.id)

    # Safety: refuse if any errored leaf still has a RUNNING task — its
    # handler is in flight and resetting would race the live runner.
    if errored_leaves and not force:
        running_blockers: list[dict] = []
        for leaf in errored_leaves:
            t = store.get_task_for_step(leaf.id)
            if t is not None and t.state == TaskState.RUNNING:
                running_blockers.append(
                    {
                        "step_id": leaf.id,
                        "facet_name": leaf.facet_name or "",
                        "task_uuid": t.uuid,
                    }
                )
        if running_blockers:
            return JSONResponse(
                status_code=409,
                content={
                    "error": "leaf_task_running",
                    "message": (
                        f"{len(running_blockers)} errored leaf(s) have running tasks. "
                        "Pass ?force=true to reset them anyway."
                    ),
                    "blockers": running_blockers,
                },
            )

    # Retry each leaf.  Mixin sub-steps reset to CREATED (so they walk
    # the full STEP_TRANSITIONS lifecycle and re-execute their body)
    # with cleared returns; regular leaves reset to EVENT_TRANSMIT.  The
    # ancestor-walk below picks MIXIN_BLOCKS_CONTINUE vs
    # STATEMENT_BLOCKS_CONTINUE per the leaf's mixin status.
    for leaf in errored_leaves:
        if _is_mixin_sub_step(leaf):
            leaf.state = StepState.CREATED
            leaf.transition.current_state = StepState.CREATED
            leaf.attributes.returns = {}
        else:
            leaf.state = StepState.EVENT_TRANSMIT
            leaf.transition.current_state = StepState.EVENT_TRANSMIT
        leaf.transition.clear_error()
        leaf.transition.request_transition = False
        leaf.transition.changed = True
        store.save_step(leaf)

        task = store.get_task_for_step(leaf.id)
        if task is not None:
            forced_running = force and task.state == TaskState.RUNNING
            task.state = "pending"
            task.error = None
            store.save_task(task)
            if forced_running:
                forced_entry = StepLogEntry(
                    uuid=generate_id(),
                    step_id=leaf.id,
                    workflow_id=leaf.workflow_id,
                    facet_name=leaf.facet_name or "",
                    source=StepLogSource.FRAMEWORK,
                    level=StepLogLevel.WARNING,
                    message="Forcibly retried during block retry while task was RUNNING",
                    time=int(_time.time() * 1000),
                )
                store.save_step_log(forced_entry)

        _reset_errored_ancestors(leaf, store)

    # Log the bulk retry
    entry = StepLogEntry(
        uuid=generate_id(),
        step_id=step_id,
        workflow_id=root.workflow_id,
        facet_name=root.facet_name or "",
        source=StepLogSource.FRAMEWORK,
        level=StepLogLevel.WARNING,
        message=f"Block retry: {len(errored_leaves)} errored step(s) restarted",
        time=int(_time.time() * 1000),
    )
    store.save_step_log(entry)

    return RedirectResponse(url=f"/v3/steps/{step_id}", status_code=303)


@router.post("/{step_id}/reset-block")
def reset_block(step_id: str, force: bool = False, store=Depends(get_store)):
    """Reset a block: delete all descendant steps and restart from scratch.

    By default refuses to proceed if any descendant step has a running task —
    deleting it would leave a runner mid-execution with no step to write back
    to. Pass ``force=true`` to stop and delete those running tasks anyway.
    """
    import time as _time

    from fastapi.responses import JSONResponse

    from facetwork.runtime.entities import (
        StepLogEntry,
        StepLogLevel,
        StepLogSource,
        TaskState,
    )
    from facetwork.runtime.states import StepState
    from facetwork.runtime.types import generate_id

    block = store.get_step(step_id)
    if not block:
        return RedirectResponse(url=f"/v3/steps/{step_id}", status_code=303)

    # Collect all descendant step IDs recursively
    all_steps = list(store.get_steps_by_workflow(block.workflow_id))
    by_block: dict[str, list[str]] = {}
    by_container: dict[str, list[str]] = {}
    for s in all_steps:
        if s.block_id:
            by_block.setdefault(s.block_id, []).append(s.id)
        if s.container_id:
            by_container.setdefault(s.container_id, []).append(s.id)

    descendant_ids: list[str] = []
    stack = [step_id]
    seen: set[str] = set()
    while stack:
        sid = stack.pop()
        if sid in seen:
            continue
        seen.add(sid)
        children = by_block.get(sid, []) + by_container.get(sid, [])
        for child_id in children:
            descendant_ids.append(child_id)
            stack.append(child_id)

    # Safety: refuse to delete descendants that have a running task unless
    # the caller explicitly forces.  Wiping a step while its handler is in
    # flight orphans the runner (its step row would vanish).
    if descendant_ids and not force:
        running_blockers: list[dict] = []
        for ds_id in descendant_ids:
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
            return JSONResponse(
                status_code=409,
                content={
                    "error": "running_descendants",
                    "message": (
                        f"{len(running_blockers)} descendant step(s) have running tasks. "
                        "Pass ?force=true to stop and delete them."
                    ),
                    "blockers": running_blockers,
                },
            )

    # Delete descendants
    if descendant_ids:
        if force:
            for ds_id in descendant_ids:
                ds_task = store.get_task_for_step(ds_id)
                if ds_task is not None and ds_task.state == TaskState.RUNNING:
                    ds_step = store.get_step(ds_id)
                    forced_entry = StepLogEntry(
                        uuid=generate_id(),
                        step_id=ds_id,
                        workflow_id=(ds_step.workflow_id if ds_step else block.workflow_id),
                        facet_name=(ds_step.facet_name if ds_step else "") or "",
                        source=StepLogSource.FRAMEWORK,
                        level=StepLogLevel.WARNING,
                        message=(
                            f"Forcibly removed by reset of block {step_id} while task was RUNNING"
                        ),
                        time=int(_time.time() * 1000),
                    )
                    store.save_step_log(forced_entry)
        store.delete_step_logs_for_steps(descendant_ids)
        store.delete_tasks_for_steps(descendant_ids)
        store.delete_steps(descendant_ids)

    # Reset the block to BLOCK_EXECUTION_BEGIN
    block.state = StepState.BLOCK_EXECUTION_BEGIN
    block.transition.current_state = StepState.BLOCK_EXECUTION_BEGIN
    block.transition.clear_error()
    block.transition.request_transition = False
    block.transition.changed = True
    store.save_step(block)

    # Reset errored ancestors
    _reset_errored_ancestors(block, store)

    # Log
    entry = StepLogEntry(
        uuid=generate_id(),
        step_id=step_id,
        workflow_id=block.workflow_id,
        facet_name=block.facet_name or "",
        source=StepLogSource.FRAMEWORK,
        level=StepLogLevel.WARNING,
        message=f"Block reset: {len(descendant_ids)} step(s) deleted, block restarted",
        time=int(_time.time() * 1000),
    )
    store.save_step_log(entry)

    return RedirectResponse(url=f"/v3/steps/{step_id}", status_code=303)


@router.post("/{step_id}/rerun")
def rerun_step(step_id: str, force: bool = False, store=Depends(get_store)):
    """Re-run a step: reset it to EventTransmit and delete downstream dependents.

    By default refuses to proceed if any dependent step has a running task —
    deleting it would leave a runner mid-execution with no step to write back
    to. Pass ``force=true`` to stop and delete those running tasks anyway.
    The work is in :func:`facetwork.runtime.rerun.rerun_step`, shared with the
    ``fw_rerun_step`` MCP tool.
    """
    from fastapi.responses import JSONResponse

    from facetwork.runtime.rerun import StepNotFound
    from facetwork.runtime.rerun import rerun_step as _rerun

    try:
        result = _rerun(store, step_id, force=force)
    except StepNotFound:
        return RedirectResponse(url=f"/v3/steps/{step_id}", status_code=303)
    if not result["success"]:
        return JSONResponse(
            status_code=409,
            content={k: v for k, v in result.items() if k != "success"},
        )
    return RedirectResponse(url=f"/v3/steps/{step_id}", status_code=303)


def _reset_errored_ancestors(step, store) -> None:
    """Reset errored ancestor blocks/containers so execution can resume.

    Delegates to the evaluator's walk so there is ONE implementation. This
    copy had drifted: its container walk passes through andThen BLOCK steps
    (it advances by ``block_id or container_id``) and reset them to the
    statement state ``STATEMENT_BLOCKS_CONTINUE``. The block state machine has
    no transition out of that state, so the block's changer looped forever in
    memory, re-querying its sub-blocks on every pass: on 2026-11-11 a hand
    reset of a failed sports run put every runner in the fleet into that loop
    (~30,000 Mongo queries/s, nothing logged) until the runners were restarted.
    The evaluator's copy had already been fixed (it resumes blocks at
    ``BLOCK_EXECUTION_CONTINUE``); this one never was.
    """
    from facetwork.runtime.evaluator import Evaluator

    Evaluator(persistence=store)._reset_errored_ancestors(step)
