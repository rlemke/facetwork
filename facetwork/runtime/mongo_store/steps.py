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

"""Step CRUD operations mixin for MongoStore."""

import logging
from collections.abc import Sequence
from typing import Any

try:
    from pymongo import ASCENDING
    from pymongo.errors import DuplicateKeyError
except ImportError:
    ASCENDING = 1
    try:
        from mongomock.collection import DuplicateKeyError
    except ImportError:

        class DuplicateKeyError(Exception):  # type: ignore[no-redef]
            pass


from ..entities import LogDefinition, StepLogEntry
from ..persistence import IterationChanges
from ..states import StepState
from ..step import StepDefinition
from ..types import BlockId, StepId, VersionInfo, WorkflowId
from ._internals import _MixinBase
from .base import _current_time_ms

logger = logging.getLogger(__name__)


class StepMixin(_MixinBase):
    """Step, step log, and log CRUD operations."""

    # =========================================================================
    # Step Operations (PersistenceAPI)
    # =========================================================================

    def get_step(self, step_id: str) -> StepDefinition | None:
        """Fetch a step by ID."""
        return self._find_decoded(self._db.steps, {"uuid": step_id}, self._doc_to_step)

    def get_steps_by_block(self, block_id: StepId | BlockId) -> Sequence[StepDefinition]:
        """Fetch all steps in a block."""
        docs = self._db.steps.find({"block_id": block_id})
        return [self._doc_to_step(doc) for doc in docs]

    def get_steps_by_workflow(self, workflow_id: str) -> Sequence[StepDefinition]:
        """Fetch all steps in a workflow."""
        docs = self._db.steps.find({"workflow_id": workflow_id})
        return [self._doc_to_step(doc) for doc in docs]

    def count_steps_by_state(self, workflow_ids: Sequence[str]) -> dict[str, dict[str, int]]:
        """Step counts per state for many workflows, in ONE aggregate query.

        Returns ``{workflow_id: {state: count}}``; a workflow with no steps is
        absent. For list views that need progress, not steps: loading every
        step of every listed run (one query + full documents per run) made the
        dashboard's completed-runs tab take ~14 s on 94,771 steps.
        """
        ids = [w for w in workflow_ids if w]
        if not ids:
            return {}
        out: dict[str, dict[str, int]] = {}
        pipeline: list[dict[str, Any]] = [
            {"$match": {"workflow_id": {"$in": ids}}},
            {"$group": {"_id": {"w": "$workflow_id", "s": "$state"}, "n": {"$sum": 1}}},
        ]
        for row in self._db.steps.aggregate(pipeline):
            out.setdefault(row["_id"]["w"], {})[row["_id"]["s"]] = row["n"]
        return out

    def get_actionable_steps_by_workflow(self, workflow_id: str) -> Sequence[StepDefinition]:
        """Fetch steps that need processing — DB-level filtering.

        Excludes terminal steps (Complete/Error) and EventTransmit steps
        that do not have ``request_transition`` set.
        """

        docs = self._db.steps.find(
            {
                "workflow_id": workflow_id,
                "$nor": [
                    {"state": StepState.STATEMENT_COMPLETE},
                    {"state": StepState.STATEMENT_ERROR},
                    {"state": StepState.EVENT_TRANSMIT, "request_transition": {"$ne": True}},
                ],
            }
        )
        return [self._doc_to_step(doc) for doc in docs]

    def get_stuck_steps_for_workflow(self, workflow_id: str) -> Sequence[StepDefinition]:
        """Fetch steps needing an external nudge — server-side filtered.

        Queries the canonical ``STUCK_STEP_STATES`` (which includes the CATCH_*
        states): a step stranded at CATCH_BEGIN used to be invisible here even
        though the workflow was selected via its Continue-state ancestors, so
        the sweep resumed the ancestors forever without ever touching the real
        blocker — the continuation-chain liveness stall.
        """
        from ..states import STUCK_STEP_STATES

        docs = self._db.steps.find(
            {
                "workflow_id": workflow_id,
                "state": {"$in": list(STUCK_STEP_STATES)},
            }
        )
        return [self._doc_to_step(doc) for doc in docs]

    def get_pending_resume_workflow_ids(self) -> list[str]:
        """Get workflow IDs with steps that need resume processing.

        Finds workflows with steps at EventTransmit (awaiting result) or
        at intermediate states like StatementBlocksBegin/Continue that
        need the evaluator to advance them to completion.
        """
        from ..states import STUCK_STEP_STATES

        return self._db.steps.distinct(
            "workflow_id",
            {"state": {"$in": list(STUCK_STEP_STATES)}},
        )

    def get_steps_by_state(self, state: str) -> Sequence[StepDefinition]:
        """Fetch all steps in a given state."""
        docs = self._db.steps.find({"state": state})
        return [self._doc_to_step(doc) for doc in docs]

    def get_steps_by_container(self, container_id: str) -> Sequence[StepDefinition]:
        """Fetch all steps with a given container."""
        docs = self._db.steps.find({"container_id": container_id})
        return [self._doc_to_step(doc) for doc in docs]

    def save_step(self, step: StepDefinition) -> None:
        """Save a step to the store."""
        now = _current_time_ms()
        if not step.start_time:
            step.start_time = now
        step.last_modified = now
        self._upsert_by_uuid(self._db.steps, self._step_to_doc(step))

    def delete_steps(self, step_ids: Sequence[str]) -> int:
        """Delete steps by their UUIDs."""
        if not step_ids:
            return 0
        result = self._db.steps.delete_many({"uuid": {"$in": list(step_ids)}})
        return result.deleted_count

    def delete_tasks_for_steps(self, step_ids: Sequence[str]) -> int:
        """Delete tasks associated with the given step IDs."""
        if not step_ids:
            return 0
        result = self._db.tasks.delete_many({"step_id": {"$in": list(step_ids)}})
        return result.deleted_count

    def delete_step_logs_for_steps(self, step_ids: Sequence[str]) -> int:
        """Delete step log entries for the given step IDs."""
        if not step_ids:
            return 0
        result = self._db.step_logs.delete_many({"step_id": {"$in": list(step_ids)}})
        return result.deleted_count

    def get_blocks_by_step(self, step_id: str) -> Sequence[StepDefinition]:
        """Fetch all block steps for a containing step."""
        docs = self._db.steps.find(
            {
                "container_id": step_id,
                # Every block object type — omitting one silently hides its
                # sub-blocks from Continue handlers (AndCatch was missing here,
                # so CatchContinue could never see a completed catch block).
                "object_type": {
                    "$in": ["AndThen", "AndMap", "AndMatch", "AndWhen", "AndCatch", "Block"]
                },
            }
        )
        return [self._doc_to_step(doc) for doc in docs]

    def get_workflow_root(self, workflow_id: str) -> StepDefinition | None:
        """Get the root step of a workflow."""
        return self._find_decoded(
            self._db.steps,
            {"workflow_id": workflow_id, "root_id": None, "container_id": None},
            self._doc_to_step,
        )

    def step_exists(self, statement_id: str, block_id: StepId | BlockId | None) -> bool:
        """Check if a step already exists for a statement in a block."""
        query: dict[str, str | None] = {"statement_id": statement_id}
        if block_id:
            query["block_id"] = block_id
        else:
            query["block_id"] = None
        return self._db.steps.count_documents(query, limit=1) > 0

    def block_step_exists(self, statement_id: str, container_id: StepId) -> bool:
        """Check if a block step already exists for a statement in a container."""
        return (
            self._db.steps.count_documents(
                {"statement_id": statement_id, "container_id": container_id}, limit=1
            )
            > 0
        )

    # =========================================================================
    # Atomic Commit (PersistenceAPI)
    # =========================================================================

    def commit(self, changes: IterationChanges) -> None:
        """Atomically commit all iteration changes.

        Uses a MongoDB transaction when the server supports it (replica set
        or mongos). Falls back to non-transactional writes for standalone
        servers and mongomock.
        """
        try:
            session = self._client.start_session()
        except (NotImplementedError, Exception):
            # mongomock raises NotImplementedError;
            # standalone servers may raise ConfigurationError
            self._commit_changes(changes, session=None)
            return

        try:
            with session:
                with session.start_transaction():
                    self._commit_changes(changes, session=session)
        except Exception as exc:
            # Standalone MongoDB raises OperationFailure (code 20) for
            # transactions. Fall back to non-transactional writes.
            exc_msg = str(exc).lower()
            if "transaction" in exc_msg or "replica set" in exc_msg:
                self._commit_changes(changes, session=None)
            else:
                raise

    def _stale_event_task_steps(self, changes: IterationChanges, kwargs: dict) -> set[str]:
        """Step ids whose new event task in ``changes`` is stale
        (see :func:`facetwork.runtime.persistence.is_stale_event_task`)."""
        from ..persistence import is_stale_event_task

        out: set[str] = set()
        for task in changes.created_tasks:
            sid = task.step_id
            if not sid or sid in out:
                continue
            cur = self._db.steps.find_one({"uuid": sid}, {"state": 1, "last_modified": 1}, **kwargs)
            if cur is None:
                continue
            prior = [
                (d.get("state", ""), int(d.get("updated") or 0))
                for d in self._db.tasks.find(
                    {"step_id": sid, "state": {"$in": ["pending", "running", "completed"]}},
                    {"state": 1, "updated": 1},
                    **kwargs,
                )
            ]
            if is_stale_event_task(cur.get("state"), int(cur.get("last_modified") or 0), prior):
                out.add(sid)
        return out

    def _commit_changes(self, changes: IterationChanges, session: Any = None) -> None:
        """Write all iteration changes to MongoDB."""
        kwargs: dict[str, Any] = {}
        if session is not None:
            kwargs["session"] = session

        skipped_step_ids: set[str] = set()
        # Event tasks this commit must not create, judged against the store
        # BEFORE any of this commit's writes (its own step write would
        # otherwise make a stale copy look fresh). Their step update is
        # dropped too: it is the same stale copy.
        stale_step_ids = self._stale_event_task_steps(changes, kwargs)

        # Stamp when each new step was first stored (save_step does the same):
        # the stuck-step sweep leaves a step this young alone, because a wide
        # fan-out writes all its steps before any of their tasks.
        _stored_at = _current_time_ms()
        for step in changes.created_steps:
            if not step.start_time:
                step.start_time = _stored_at
            doc = self._step_to_doc(step)
            try:
                self._db.steps.insert_one(doc, **kwargs)
            except DuplicateKeyError:
                skipped_step_ids.add(str(step.id))
                logger.debug(
                    "Skipping duplicate step: statement_id=%s block_id=%s container_id=%s",
                    doc.get("statement_id"),
                    doc.get("block_id"),
                    doc.get("container_id"),
                )

        for step in changes.updated_steps:
            if str(step.id) in stale_step_ids:
                continue
            doc = self._step_to_doc(step)
            # Optimistic concurrency: advance the row ONLY if the DB copy is
            # strictly behind our sequence. One atomic conditional replace
            # covers all three legitimate cases:
            #   * normal lock-step advance   — DB at seq-1  (< seq)
            #   * lost-update recovery       — DB further behind (< seq)
            #   * legacy row (pre-versioning)— no version field ($exists:False)
            # Critically it must NOT overwrite a row a concurrent writer already
            # advanced to >= our sequence. The old code detected that CAS miss
            # and then did an UNCONDITIONAL replace — clobbering the very winner
            # it had just detected, defeating optimistic concurrency entirely.
            seq = step.version.sequence if step.version else 0
            if seq > 0:
                result = self._db.steps.replace_one(
                    {
                        "uuid": step.id,
                        "$or": [
                            {"version.sequence": {"$lt": seq}},
                            {"version.sequence": {"$exists": False}},
                        ],
                    },
                    doc,
                    **kwargs,
                )
                if result.matched_count == 0:
                    # A concurrent writer already advanced this step to >= our
                    # sequence. Drop our stale write rather than clobber theirs;
                    # the caller re-derives from the current state on next poll.
                    logger.warning(
                        "Optimistic-concurrency conflict: skipped stale write of "
                        "step %s (our sequence=%d, DB already at >= it)",
                        step.id,
                        seq,
                    )
            else:
                self._db.steps.replace_one({"uuid": step.id}, doc, **kwargs)

        from ..cost import is_holdable

        held_runs = self._held_runner_ids(
            {t.runner_id for t in changes.created_tasks if t.runner_id and is_holdable(t.name)},
            kwargs,
        )
        for task in changes.created_tasks:
            if task.runner_id in held_runs and is_holdable(task.name):
                # The run is over budget: write the task held, so it waits
                # with the rest instead of being claimed and spending more.
                task.budget_hold = True
            if task.step_id and task.step_id in stale_step_ids:
                logger.warning(
                    "Skipping duplicate event task: name=%s step_id=%s (the step's task "
                    "already ran or is running; this commit held a stale copy of the step)",
                    task.name,
                    task.step_id,
                )
                continue
            if task.step_id and task.step_id in skipped_step_ids:
                logger.debug(
                    "Skipping orphan task: name=%s step_id=%s",
                    task.name,
                    task.step_id,
                )
                continue
            doc = self._task_to_doc(task)
            self._db.tasks.insert_one(doc, **kwargs)

        # Continuation tasks — persisted atomically with step changes
        for task in changes.continuation_tasks:
            doc = self._task_to_doc(task)
            try:
                self._db.tasks.insert_one(doc, **kwargs)
            except DuplicateKeyError:
                logger.debug(
                    "Skipping duplicate continuation task: step_id=%s",
                    task.step_id,
                )

    # =========================================================================
    # Log Operations
    # =========================================================================

    def get_logs_by_runner(self, runner_id: str) -> Sequence[LogDefinition]:
        """Get logs for a runner."""
        docs = self._db.logs.find({"runner_id": runner_id}).sort("order", ASCENDING)
        return [self._doc_to_log(doc) for doc in docs]

    def save_log(self, log: LogDefinition) -> None:
        """Save a log entry."""
        doc = self._log_to_doc(log)
        self._db.logs.insert_one(doc)

    # =========================================================================
    # Step Log Operations
    # =========================================================================

    def save_step_log(self, entry: StepLogEntry) -> None:
        """Save a step log entry."""
        doc = self._step_log_to_doc(entry)
        self._db.step_logs.insert_one(doc)

    def get_step_logs_by_step(self, step_id: str) -> Sequence[StepLogEntry]:
        """Get step logs for a step, ordered by time ascending."""
        docs = self._db.step_logs.find({"step_id": step_id}).sort("time", ASCENDING)
        return [self._doc_to_step_log(doc) for doc in docs]

    def get_step_logs_by_workflow(self, workflow_id: str) -> Sequence[StepLogEntry]:
        """Get step logs for a workflow, ordered by time ascending."""
        docs = self._db.step_logs.find({"workflow_id": workflow_id}).sort("time", ASCENDING)
        return [self._doc_to_step_log(doc) for doc in docs]

    def get_step_logs_since(self, step_id: str, since_time: int) -> Sequence[StepLogEntry]:
        """Get step logs for a step newer than the given timestamp."""
        docs = self._db.step_logs.find({"step_id": step_id, "time": {"$gt": since_time}}).sort(
            "time", ASCENDING
        )
        return [self._doc_to_step_log(doc) for doc in docs]

    def get_workflow_logs_since(self, workflow_id: str, since_time: int) -> Sequence[StepLogEntry]:
        """Get step logs for a workflow newer than the given timestamp."""
        docs = self._db.step_logs.find(
            {"workflow_id": workflow_id, "time": {"$gt": since_time}}
        ).sort("time", ASCENDING)
        return [self._doc_to_step_log(doc) for doc in docs]

    def get_step_logs_by_facet(self, facet_name: str, limit: int = 20) -> Sequence[StepLogEntry]:
        """Get recent step logs for a facet, ordered by time descending."""
        docs = self._db.step_logs.find({"facet_name": facet_name}).sort("time", -1).limit(limit)
        return [self._doc_to_step_log(doc) for doc in docs]

    # =========================================================================
    # Serialization Helpers — Steps, Logs, Step Logs
    # =========================================================================

    def _step_to_doc(self, step: StepDefinition) -> dict:
        """Convert StepDefinition to MongoDB document."""
        doc = {
            "uuid": step.id,
            "workflow_id": step.workflow_id,
            "object_type": step.object_type,
            "state": step.state,
            "statement_id": step.statement_id,
            "statement_name": step.statement_name,
            "container_id": step.container_id,
            "root_id": step.root_id,
            "block_id": step.block_id,
            "facet_name": step.facet_name or None,
            "is_block": step.is_block,
            "is_starting_step": getattr(step, "is_starting_step", False),
            "start_time": step.start_time,
            "last_modified": step.last_modified,
            "version": {
                "workflow_version": step.version.workflow_version,
                "step_schema_version": step.version.step_schema_version,
                "runtime_version": step.version.runtime_version,
                "sequence": step.version.sequence,
            }
            if step.version
            else {},
        }

        if step.foreach_var is not None:
            doc["foreach_var"] = step.foreach_var
            doc["foreach_value"] = step.foreach_value
            if step.foreach_index is not None:
                doc["foreach_index"] = step.foreach_index

        if step.attributes:
            from ..types import serialize_attribute_value

            def _attr_doc(v) -> dict:
                d = {
                    "name": v.name,
                    "value": serialize_attribute_value(v.value),
                    "type_hint": v.type_hint,
                }
                # `+=` aggregation flag. Written only when set, so existing
                # step documents are unchanged. It has to survive the round
                # trip: yield capture reads the yield step back FROM the store,
                # so a flag that lives only in memory is a flag that silently
                # does nothing.
                if getattr(v, "append", False):
                    d["append"] = True
                return d

            doc["attributes"] = {
                "params": {k: _attr_doc(v) for k, v in step.attributes.params.items()},
                "returns": {k: _attr_doc(v) for k, v in step.attributes.returns.items()},
            }

        # Persist transition flags so round-tripped steps retain their
        # state-machine control signals (e.g. continue_step setting
        # request_transition=True for an EventTransmit-blocked step).
        if hasattr(step, "transition"):
            doc["request_transition"] = step.transition.request_transition
            # push_me marks a step that deferred itself and needs re-queuing when
            # its dependency lands. resume_step's stuck-sibling scan reads it back
            # off the store, so without this it was always False there and parked
            # steps were never rescued (the leaf-stranding stall).
            doc["push_me"] = step.transition.push_me

        error = getattr(step, "error", None)
        if error is None and hasattr(step, "transition"):
            error = getattr(step.transition, "error", None)
        if error:
            doc["error"] = str(error)

        return doc

    def _doc_to_step(self, doc: dict) -> StepDefinition:
        """Convert MongoDB document to StepDefinition."""
        from ..types import AttributeValue, FacetAttributes, deserialize_attribute_value

        step = StepDefinition(
            id=StepId(doc["uuid"]),
            workflow_id=WorkflowId(doc["workflow_id"]),
            object_type=doc["object_type"],
            state=doc["state"],
        )

        # Restore the persisted request_transition flag.  Old documents
        # without the field default to False — the safe choice that lets
        # each handler decide when to advance.  StepTransition.initial()
        # sets request_transition=True which would cause the state changer
        # to skip the current state's handler and advance immediately,
        # bypassing EventTransmit blocking and block completion checks.
        step.transition.request_transition = doc.get("request_transition", False)
        # Old documents predate the field; False is the safe default (the step is
        # simply not awaiting a re-queue).
        step.transition.push_me = doc.get("push_me", False)

        step.statement_id = doc.get("statement_id")
        step.statement_name = doc.get("statement_name", "")
        step.container_id = StepId(doc["container_id"]) if doc.get("container_id") else None
        step.root_id = StepId(doc["root_id"]) if doc.get("root_id") else None
        step.block_id = BlockId(doc["block_id"]) if doc.get("block_id") else None
        step.facet_name = doc.get("facet_name") or ""
        # is_block is a computed property on StepDefinition; skip setting it.
        # is_starting_step may not exist on all StepDefinition versions.
        if hasattr(step, "is_starting_step"):
            step.is_starting_step = doc.get("is_starting_step", False)
        version_doc = doc.get("version")
        if isinstance(version_doc, dict):
            step.version = VersionInfo(
                workflow_version=version_doc.get("workflow_version", "1.0"),
                step_schema_version=version_doc.get("step_schema_version", "1.0"),
                runtime_version=version_doc.get("runtime_version", "0.1.0"),
                sequence=version_doc.get("sequence", 0),
            )
        else:
            step.version = VersionInfo()

        if "attributes" in doc:
            attrs = doc["attributes"]
            step.attributes = FacetAttributes()
            for k, v in attrs.get("params", {}).items():
                step.attributes.params[k] = AttributeValue(
                    v["name"],
                    deserialize_attribute_value(v["value"]),
                    v.get("type_hint", "Any"),
                    append=bool(v.get("append", False)),
                )
            for k, v in attrs.get("returns", {}).items():
                step.attributes.returns[k] = AttributeValue(
                    v["name"],
                    deserialize_attribute_value(v["value"]),
                    v.get("type_hint", "Any"),
                    append=bool(v.get("append", False)),
                )

        step.foreach_var = doc.get("foreach_var")
        step.foreach_value = doc.get("foreach_value")
        step.foreach_index = doc.get("foreach_index")

        step.start_time = doc.get("start_time", 0)
        step.last_modified = doc.get("last_modified", 0)

        if doc.get("error") and hasattr(step, "transition"):
            step.transition.error = Exception(doc["error"])

        return step

    def _log_to_doc(self, log: LogDefinition) -> dict:
        """Convert LogDefinition to MongoDB document."""
        return {
            "uuid": log.uuid,
            "order": log.order,
            "runner_id": log.runner_id,
            "step_id": log.step_id,
            "object_id": log.object_id,
            "object_type": log.object_type,
            "note_originator": log.note_originator,
            "note_type": log.note_type,
            "note_importance": log.note_importance,
            "message": log.message,
            "state": log.state,
            "line": log.line,
            "file": log.file,
            "details": log.details,
            "time": log.time,
        }

    def _doc_to_log(self, doc: dict) -> LogDefinition:
        """Convert MongoDB document to LogDefinition."""
        return LogDefinition(
            uuid=doc["uuid"],
            order=doc["order"],
            runner_id=doc["runner_id"],
            step_id=doc.get("step_id"),
            object_id=doc.get("object_id", ""),
            object_type=doc.get("object_type", ""),
            note_originator=doc.get("note_originator", "workflow"),
            note_type=doc.get("note_type", "info"),
            note_importance=doc.get("note_importance", 5),
            message=doc.get("message", ""),
            state=doc.get("state", ""),
            line=doc.get("line", 0),
            file=doc.get("file", ""),
            details=doc.get("details", {}),
            time=doc.get("time", 0),
        )

    def _step_log_to_doc(self, entry: StepLogEntry) -> dict:
        """Convert StepLogEntry to MongoDB document."""
        return {
            "uuid": entry.uuid,
            "step_id": entry.step_id,
            "workflow_id": entry.workflow_id,
            "runner_id": entry.runner_id,
            "facet_name": entry.facet_name,
            "source": entry.source,
            "level": entry.level,
            "message": entry.message,
            "details": entry.details,
            "time": entry.time,
        }

    def _doc_to_step_log(self, doc: dict) -> StepLogEntry:
        """Convert MongoDB document to StepLogEntry."""
        return StepLogEntry(
            uuid=doc["uuid"],
            step_id=doc["step_id"],
            workflow_id=doc["workflow_id"],
            runner_id=doc.get("runner_id", ""),
            facet_name=doc.get("facet_name", ""),
            source=doc.get("source", "framework"),
            level=doc.get("level", "info"),
            message=doc.get("message", ""),
            details=doc.get("details", {}),
            time=doc.get("time", 0),
        )
