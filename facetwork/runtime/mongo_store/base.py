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

"""MongoDB store base: connection management and index creation."""

import logging
import os
import time
from typing import TYPE_CHECKING, Any, ClassVar, Self

try:
    from pymongo import ASCENDING, MongoClient
    from pymongo.database import Database

    PYMONGO_AVAILABLE = True
except ImportError:
    PYMONGO_AVAILABLE = False

    # Fallback constants so MongoStore works with mongomock without pymongo
    ASCENDING = 1

if TYPE_CHECKING:
    from ...config import MongoDBConfig


logger = logging.getLogger(__name__)


def _current_time_ms() -> int:
    """Get current time in milliseconds."""
    return int(time.time() * 1000)


def _compute_next_retry_after(retry_count: int, now_ms: int) -> int:
    """Compute the next eligible retry time with exponential backoff.

    Backoff: 5s, 10s, 20s, 40s, 80s, 160s, 300s (capped at 5 minutes).
    """
    delay = min(5000 * (2**retry_count), 300_000)
    return now_ms + delay


def _stale_heartbeat_or(cutoff_ms: int) -> dict:
    """Mongo filter clause matching tasks with no recent heartbeat.

    A task's heartbeat is considered stale if ``task_heartbeat`` is absent,
    zero, or older than ``cutoff_ms``. Used by both reapers to avoid
    resetting tasks that are actively making progress.
    """
    return {
        "$or": [
            {"task_heartbeat": {"$exists": False}},
            {"task_heartbeat": 0},
            {"task_heartbeat": {"$lt": cutoff_ms}},
        ]
    }


def _reset_task_to_pending(
    now_ms: int,
    *,
    clear_error: bool = False,
    reset_retries: bool = False,
) -> dict:
    """Standard ``$set`` payload for resetting a task to ``pending``.

    Used by the orphan/stuck reapers and by the workflow-repair flow when
    a task needs to go back into the claim queue. The two flags cover the
    variations: ``clear_error`` blanks the prior error string, and
    ``reset_retries`` zeros ``retry_count`` (used only by the dead-letter
    re-enqueue path, which deliberately gives the task a fresh budget).
    """
    payload: dict[str, Any] = {
        "state": "pending",
        "server_id": "",
        "task_heartbeat": 0,
        "updated": now_ms,
    }
    if clear_error:
        payload["error"] = None
    if reset_retries:
        payload["retry_count"] = 0
    return payload


class BaseMixin:
    """Connection management, index creation, and from_config classmethod.

    This mixin is intended to be inherited by the final MongoStore class
    along with the other domain-specific mixins.
    """

    # Default lease floor: 5 minutes. The effective default is raised to sit
    # ABOVE the task execution timeout (see _lease_ms) so a slow handler is not
    # reclaimed mid-run and double-executed.
    DEFAULT_LEASE_MS = 300_000
    # Task execution-timeout default, mirrored from RunnerConfig / agent_poller
    # so the lease can be derived from it. Keep in sync with FW_TASK_EXECUTION_TIMEOUT_MS.
    DEFAULT_EXECUTION_TIMEOUT_MS = 900_000
    # Grace that EVERY external reclaim path is held above the owning runner's
    # own bound, so the owner always acts first on its own wedged task and no
    # other party can hand the work to a second runner while it still runs.
    #
    # This governs three paths, all of which used to be able to fire at or
    # before the owner's own deadline:
    #   - lease expiry            (_lease_ms, below)
    #   - the per-task stuck reap (reap_stuck_tasks pass 1 — its threshold is
    #                              the SAME timeout_ms the owner dispatches on,
    #                              so without grace they raced)
    #   - the default stuck reap  (pass 2 — independent of the execution timeout)
    # See docs/thesis/paper-timeout-interactions.md §3.
    RECLAIM_GRACE_MS = 60_000
    # Historical name, kept because it reads correctly at the lease call site.
    LEASE_OVER_EXEC_GRACE_MS = RECLAIM_GRACE_MS

    def _lease_ms(self) -> int:
        """Active task-lease duration.

        Defaults to ``max(DEFAULT_LEASE_MS, execution_timeout + grace)`` so a
        handler that runs for minutes without heartbeating is NOT lease-reclaimed
        by another runner (and thus double-executed) before its own
        execution-timeout watchdog fires. This is only the per-task backstop: a
        genuinely dead SERVER is still recovered promptly by the reaper
        (FW_REAPER_TIMEOUT_MS, ~2min) via heartbeat staleness, independent of the
        lease.

        An explicit ``FW_LEASE_DURATION_MS`` is honoured only when it respects
        that ordering, and is **clamped up** to the derived floor when it does
        not. The ordering is a correctness invariant, not a preference: a lease
        shorter than the execution timeout means another runner may reclaim a
        task while its current claimant is still executing it, so the work runs
        twice — in an external API's rate limit, or a PostGIS import, corrupt.
        Setting a "reasonable" 5-minute lease next to a 15-minute execution
        timeout is exactly how that used to happen, and nothing warned.

        The floor is recomputed from the *current* execution timeout on every
        call, so raising ``FW_TASK_EXECUTION_TIMEOUT_MS`` for one domain also
        raises that domain's lease floor rather than silently inverting the
        invariant. See docs/thesis/paper-timeout-interactions.md §4.1.
        """
        exec_timeout = int(
            os.environ.get("FW_TASK_EXECUTION_TIMEOUT_MS", str(self.DEFAULT_EXECUTION_TIMEOUT_MS))
        )
        floor = max(self.DEFAULT_LEASE_MS, exec_timeout + self.LEASE_OVER_EXEC_GRACE_MS)
        explicit = os.environ.get("FW_LEASE_DURATION_MS")
        if not explicit:
            return floor
        requested = int(explicit)
        if requested >= floor:
            return requested
        self._warn_lease_clamped(requested, floor, exec_timeout)
        return floor

    # Warn once per process: _lease_ms is called on every claim, heartbeat and
    # stage-budget renewal, so an un-throttled warning would be a log flood on
    # the very hosts whose logs an operator is trying to read.
    _lease_clamp_warned: ClassVar[bool] = False

    @classmethod
    def _warn_lease_clamped(cls, requested: int, floor: int, exec_timeout: int) -> None:
        if cls._lease_clamp_warned:
            return
        cls._lease_clamp_warned = True
        logger.warning(
            "FW_LEASE_DURATION_MS=%dms is shorter than the execution timeout "
            "(%dms) plus grace (%dms) — clamping the lease to %dms. A lease "
            "below that floor lets another runner reclaim a task while it is "
            "still executing here, running the work twice. Raise the lease, or "
            "lower FW_TASK_EXECUTION_TIMEOUT_MS, to silence this.",
            requested,
            exec_timeout,
            cls.LEASE_OVER_EXEC_GRACE_MS,
            floor,
        )

    @staticmethod
    def _find_decoded(collection: Any, query: dict, decoder: Any) -> Any:
        """``find_one(query)`` and decode, or return ``None`` if no match.

        Collapses the ``doc = …find_one(…); return decoder(doc) if doc else None``
        pattern that the per-entity ``get_*`` methods repeat verbatim.
        """
        doc = collection.find_one(query)
        return decoder(doc) if doc else None

    @staticmethod
    def _upsert_by_uuid(collection: Any, doc: dict) -> None:
        """``replace_one({"uuid": doc["uuid"]}, doc, upsert=True)``."""
        collection.replace_one({"uuid": doc["uuid"]}, doc, upsert=True)

    def __init__(
        self,
        connection_string: str = "",
        database_name: str = "facetwork",
        create_indexes: bool = True,
        client: Any = None,
    ):
        """Initialize the MongoDB store.

        Args:
            connection_string: MongoDB connection string
            database_name: Database name (default: "facetwork")
            create_indexes: Whether to create indexes on initialization
            client: Optional pre-built MongoClient (e.g. mongomock.MongoClient for testing)
        """
        if client is not None:
            self._client: Any = client
        else:
            if not PYMONGO_AVAILABLE:
                raise ImportError(
                    "pymongo is required for MongoStore. Install it with: pip install pymongo"
                )
            from facetwork.mongo_auth import with_credentials

            self._client = MongoClient(with_credentials(connection_string))

        self._db: Database = self._client[database_name]

        if create_indexes:
            # Only on a connection we opened: an injected client is a test
            # double (mongomock has no ``hello``). Raises on an unsafe concern.
            if client is None:
                self._check_write_concern_once()
            self._ensure_indexes()

    # Checked once per process: every CLI command, the dashboard and each
    # runner build a store, and the topology does not change underneath them.
    _write_concern_checked: ClassVar[bool] = False

    def _check_write_concern_once(self) -> None:
        if BaseMixin._write_concern_checked:
            return
        from .write_concern import check_write_concern

        check_write_concern(self._db)
        BaseMixin._write_concern_checked = True

    @classmethod
    def from_config(
        cls,
        config: "MongoDBConfig",
        create_indexes: bool = True,
    ) -> Self:
        """Create a MongoStore from a MongoDBConfig instance.

        Args:
            config: MongoDB configuration with url, database, etc.
            create_indexes: Whether to create indexes on initialization

        Returns:
            A configured MongoStore instance.
        """
        return cls(
            connection_string=config.connection_string(),
            database_name=config.database,
            create_indexes=create_indexes,
        )

    def _ensure_indexes(self) -> None:
        """Create indexes on all collections."""
        # Steps collection
        steps = self._db.steps
        steps.create_index("uuid", unique=True, name="step_uuid_index")
        steps.create_index("workflow_id", name="step_workflow_id_index")
        steps.create_index("block_id", name="step_block_id_index")
        steps.create_index("container_id", name="step_container_id_index")
        steps.create_index("state", name="step_state_index")
        steps.create_index(
            [("statement_id", 1), ("block_id", 1), ("container_id", 1)],
            unique=True,
            partialFilterExpression={"statement_id": {"$type": "string"}},
            name="step_dedup_index",
        )

        # Flows collection
        flows = self._db.flows
        flows.create_index("uuid", unique=True, name="flow_uuid_index")
        flows.create_index("name.path", name="flow_path_index")
        flows.create_index("name.name", name="flow_name_index")

        # Workflows collection
        workflows = self._db.workflows
        workflows.create_index("uuid", unique=True, name="workflow_uuid_index")
        workflows.create_index("name", name="workflow_name_index")
        workflows.create_index("flow_id", name="workflow_flow_id_index")

        # Runners collection
        runners = self._db.runners
        runners.create_index("uuid", unique=True, name="runner_uuid_index")
        runners.create_index("workflow_id", name="runner_workflow_id_index")
        runners.create_index("state", name="runner_state_index")
        # Every list view sorts runs newest-first. Without this, Mongo sorted
        # in memory and so read every run in FULL (each carries its compiled
        # program, 3.2 GB for 2,652 runs): 4.4 s vs 0.1 s unsorted, measured
        # 2026-11-16. Additive under a NEW name, so old images (which never
        # create it) cannot hit an IndexKeySpecsConflict at startup.
        runners.create_index("start_time", name="runner_start_time_index")

        # Handler run time per host for fast-host placement (placement.py). A
        # NEW collection, so no older image can disagree about its indexes.
        self._db.task_timings.create_index(
            [("facet", 1), ("cpus", 1), ("at", -1)], name="task_timing_facet_index"
        )

        # Per-run cost ledger (cost.py). A NEW collection, so no older image
        # can disagree about its indexes.
        self._db.run_costs.create_index("runner_id", unique=True, name="run_cost_runner_index")

        # Per-call journal (journal.py). A NEW collection, so no older image can
        # disagree about its indexes. The unique key makes concurrent executions
        # of a step converge on the first recorded answer; the TTL drops entries
        # nobody will replay any more.
        journal = self._db.call_journal
        journal.create_index(
            [("step_id", 1), ("seq", 1), ("request_hash", 1)],
            unique=True,
            name="call_journal_key_index",
        )
        journal.create_index(
            "created_at", expireAfterSeconds=30 * 86400, name="call_journal_ttl_index"
        )

        # Tasks collection
        tasks = self._db.tasks
        tasks.create_index("uuid", unique=True, name="task_uuid_index")
        tasks.create_index("runner_id", name="task_runner_id_index")
        tasks.create_index("step_id", name="task_step_id_index")
        tasks.create_index("task_list_name", name="task_list_name_index")
        tasks.create_index("state", name="task_state_index")
        tasks.create_index("name", name="task_name_index")
        # At most one RUNNING task per STEP — the guard against a step being
        # executed twice concurrently.
        #
        # ⚠️ The filter must exclude STEPLESS tasks. It used to be
        # {"state": "running"} alone, which made the empty string a value like
        # any other: bootstrap tasks (fw:execute) all carry step_id "", so only
        # ONE of them could be running fleet-wide, and the second concurrent
        # workflow submission failed to claim. Control tasks with step_id None
        # collided the same way — measured 2026-09-14, that broke a runner's
        # entire poll cycle with a repeating DuplicateKeyError, which reads as a
        # database fault rather than a scheduling one.
        #
        # A task with no step is simply not in this invariant's scope; it was
        # being caught by accident. `$gt: ""` excludes the empty string, and
        # BSON type ordering places null below strings so None is excluded too.
        # Verified both directions: many stepless tasks may run concurrently,
        # while the same real step_id running twice still raises DuplicateKey.
        _step_uniq = "task_step_id_running_unique_index"
        _want_filter = {"state": "running", "step_id": {"$gt": ""}}
        #
        # ⚠️ STARTUP NEVER CHANGES THE FILTER. It creates the index when absent
        # and otherwise leaves whatever is there alone. This is not timidity: an
        # index is shared state that OLDER images validate at startup, and a
        # partial index cannot be altered in place, so "migrate on startup" means
        # the first upgraded runner drops the filter out from under every runner
        # still on the previous image. Their create_index then raises
        # IndexKeySpecsConflict, which kills the seed step, which crash-loops the
        # container. Measured 2026-09-14: applying this filter live took the
        # fleet from ~108 runners to 23, and hosts looked healthy right up until
        # something restarted them.
        #
        # Migrating is therefore an explicit, operator-timed act once the fleet
        # is uniform: `fw maint migrate-task-index`. Expand (tolerate both
        # filters everywhere) → migrate (one shot) → contract.
        try:
            _existing = next(
                (dict(i) for i in tasks.list_indexes() if dict(i).get("name") == _step_uniq),
                None,
            )
            if _existing is None:
                tasks.create_index(
                    "step_id",
                    unique=True,
                    partialFilterExpression=_want_filter,
                    name=_step_uniq,
                )
            elif _existing.get("partialFilterExpression") != _want_filter:
                logger.info(
                    "%s carries the legacy filter %s; run `fw maint migrate-task-index` "
                    "once every runner is on this image to widen it to %s",
                    _step_uniq,
                    _existing.get("partialFilterExpression"),
                    _want_filter,
                )
        except Exception:
            # Never let index bookkeeping stop a runner from starting: without
            # this the guard is merely absent, with it the whole fleet is down.
            logger.warning(
                "could not ensure %s; leaving the existing index in place",
                _step_uniq,
                exc_info=True,
            )
        # Compound indexes for the two claim_task queries. Equality fields
        # first, the single range field last, so each query is fully served by
        # an index instead of a collection scan on the hot tasks collection:
        #   pending claim:  state=pending, task_list_name in, name in/prefix,
        #                   next_retry_after <= now  (the backoff-cooldown range)
        #   lease reclaim:  state=running, task_list_name in, lease_expires range
        # Previously neither next_retry_after nor lease_expires was indexed.
        tasks.create_index(
            [
                ("state", ASCENDING),
                ("task_list_name", ASCENDING),
                ("name", ASCENDING),
                ("next_retry_after", ASCENDING),
            ],
            name="task_claim_pending_index",
        )
        tasks.create_index(
            [
                ("state", ASCENDING),
                ("task_list_name", ASCENDING),
                ("lease_expires", ASCENDING),
            ],
            name="task_reclaim_index",
        )
        # Shed the older (state, name, task_list_name) claim index on upgraded
        # deployments — superseded by task_claim_pending_index. Absent on a
        # fresh DB, so the drop is best-effort.
        try:
            tasks.drop_index("task_claim_index")
        except Exception:
            pass

        # Logs collection
        logs = self._db.logs
        logs.create_index("uuid", unique=True, name="log_uuid_index")
        logs.create_index("runner_id", name="log_runner_id_index")
        logs.create_index("object_id", name="log_object_id_index")

        # Servers collection
        servers = self._db.servers
        servers.create_index("uuid", unique=True, name="server_uuid_index")

        # Published sources collection
        sources = self._db.afl_sources
        sources.create_index("uuid", unique=True, name="source_uuid_index")
        sources.create_index(
            [("namespace_name", ASCENDING), ("version", ASCENDING)],
            unique=True,
            name="source_namespace_version_index",
        )
        sources.create_index("namespaces_defined", name="source_namespaces_defined_index")

        # Step logs collection
        step_logs = self._db.step_logs
        step_logs.create_index("uuid", unique=True, name="step_log_uuid_index")
        step_logs.create_index("step_id", name="step_log_step_id_index")
        step_logs.create_index("workflow_id", name="step_log_workflow_id_index")
        step_logs.create_index("facet_name", name="step_log_facet_name_index")

        # Handler registrations collection
        handler_regs = self._db.handler_registrations
        handler_regs.create_index("facet_name", unique=True, name="handler_reg_facet_name_index")

        # Users collection
        users = self._db.users
        users.create_index("email", unique=True, name="user_email_index")
        users.create_index("status", name="user_status_index")
        users.create_index("teams", name="user_teams_index")

        # Teams collection
        teams = self._db.teams
        teams.create_index("uuid", unique=True, name="team_uuid_index")
        teams.create_index("name", unique=True, name="team_name_index")

        # Seed the built-in principals (system / claude / deleted / anonymous).
        # ``ensure_special_users`` is contributed by UsersMixin; it is always
        # present on the assembled MongoStore and is idempotent.
        self.ensure_special_users()  # type: ignore[attr-defined]

    def try_acquire_lease(self, name: str, holder: str, ttl_ms: int) -> bool:
        """Acquire or renew a singleton lease. True if *holder* now owns it.

        For background work that must run in exactly ONE process even though
        every process is identical and the fleet is deliberately leaderless
        (the dashboard reaper is the first such job: every dashboard instance
        would otherwise run its own copy).

        The lease EXPIRES rather than being assigned. That matters more than it
        looks: the obvious alternative — a config flag naming one instance —
        silently leaves NOBODY doing the work whenever that instance is down,
        which is the exact class of unattended-gap failure the reaper exists to
        catch. Here a dead holder's lease simply lapses and the next caller
        takes over.

        Renewal is re-acquisition by the same holder, so a caller just calls
        this every cycle and reaps only when it returns True.
        """
        from pymongo import ReturnDocument
        from pymongo.errors import DuplicateKeyError

        now = _current_time_ms()
        try:
            doc = self._db.leases.find_one_and_update(
                # Take it if it is ours already, or if whoever held it let it lapse.
                {"_id": name, "$or": [{"holder": holder}, {"expires_at": {"$lte": now}}]},
                {"$set": {"holder": holder, "expires_at": now + ttl_ms}},
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            # The upsert raced a live holder: the filter matched nothing, so it
            # tried to INSERT a _id that already exists. Someone else owns it.
            return False
        return bool(doc and doc.get("holder") == holder)

    def close(self) -> None:
        """Close the MongoDB connection."""
        self._client.close()

    def drop_database(self) -> None:
        """Drop the entire database. Use with caution!"""
        self._client.drop_database(self._db.name)
