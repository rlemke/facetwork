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

"""Task CRUD operations mixin for MongoStore."""

import logging
import os
import re
from collections.abc import Sequence
from typing import Any

try:
    from pymongo import ReturnDocument
except ImportError:
    try:
        from mongomock.collection import ReturnDocument
    except ImportError:

        class ReturnDocument:  # type: ignore[no-redef]
            AFTER = True
            BEFORE = False


from ..entities import TaskDefinition
from ._internals import _MixinBase
from .base import _current_time_ms, _reset_task_to_pending, _stale_heartbeat_or

logger = logging.getLogger(__name__)


class TaskMixin(_MixinBase):
    """Task CRUD and reaping operations."""

    def get_task(self, task_id: str) -> TaskDefinition | None:
        """Get a task by ID."""
        return self._find_decoded(self._db.tasks, {"uuid": task_id}, self._doc_to_task)

    def get_task_for_step(self, step_id: str) -> TaskDefinition | None:
        """Get the most recent task associated with a step.

        Uses ``find_one`` with a sort rather than ``_find_decoded`` so the
        ``sort=`` kwarg is preserved — the helper only takes a query.
        """
        doc = self._db.tasks.find_one(
            {"step_id": step_id},
            sort=[("created", -1)],
        )
        return self._doc_to_task(doc) if doc else None

    def get_tasks_by_step(self, step_id: str) -> Sequence[TaskDefinition]:
        """Get all tasks associated with a step."""
        docs = self._db.tasks.find({"step_id": step_id})
        return [self._doc_to_task(doc) for doc in docs]

    def get_pending_pinned_tasks(self, prefix: str) -> Sequence[TaskDefinition]:
        """Pending tasks requiring a dimension that starts with ``prefix``.

        Matches on ``requires_dims`` (the parallel list written with every task),
        so the query needs no ``$expr``. The pending-state index keeps it cheap.
        """
        docs = self._db.tasks.find(
            {"state": "pending", "requires_dims": {"$regex": f"^{re.escape(prefix)}"}}
        )
        return [self._doc_to_task(doc) for doc in docs]

    def decide_pending_task(
        self,
        task_id: str,
        name: str,
        *,
        state: str,
        data_key: str,
        value: dict,
        now_ms: int,
        error: dict | None = None,
    ) -> bool:
        """Atomic pending -> ``state`` with ``data[data_key] = value``; see
        :meth:`PersistenceAPI.decide_pending_task`. One conditional update, so
        exactly one of any number of concurrent deciders wins."""
        doc = self._db.tasks.find_one({"uuid": task_id}, {"data": 1})
        if doc is None:
            return False
        update: dict = {"state": state, "updated": now_ms}
        if isinstance(doc.get("data"), dict):
            update[f"data.{data_key}"] = value
        else:
            update["data"] = {data_key: value}
        if error is not None:
            update["error"] = error
        won = self._db.tasks.find_one_and_update(
            {"uuid": task_id, "name": name, "state": "pending"}, {"$set": update}
        )
        return won is not None

    def has_active_task_for_step(self, step_id: str) -> bool:
        """Return True if any task for ``step_id`` is pending or running.

        Uses ``count_documents(limit=1)`` so the check is short-circuited
        on the first match instead of materializing the whole result set.
        """
        return (
            self._db.tasks.count_documents(
                {"step_id": step_id, "state": {"$in": ["pending", "running"]}},
                limit=1,
            )
            > 0
        )

    def last_completed_task_time_for_step(self, step_id: str) -> int:
        """``updated`` of the step's newest completed task, or 0 (see base docstring)."""
        doc = self._db.tasks.find_one(
            {"step_id": step_id, "state": "completed"},
            {"updated": 1},
            sort=[("updated", -1)],
        )
        return int((doc or {}).get("updated") or 0)

    def has_dead_letter_task_for_step(self, step_id: str) -> bool:
        """Return True if ``step_id`` has a dead-lettered task (see base docstring).

        Lets the sweep fail a permanently-abandoned step instead of resurrecting
        it with a fresh retry_count=0 task.
        """
        return (
            self._db.tasks.count_documents(
                {"step_id": step_id, "state": "dead_letter"},
                limit=1,
            )
            > 0
        )

    def delete_pending_continuations_for_step(self, step_id: str, except_task_id: str = "") -> int:
        """Delete PENDING continuation tasks for ``step_id`` except the given one
        (claim-time continuation coalescing). See the base-class docstring."""
        from ..continuation import CONTINUATION_TASK_NAME

        query: dict = {
            "step_id": step_id,
            "name": CONTINUATION_TASK_NAME,
            "state": "pending",
        }
        if except_task_id:
            query["uuid"] = {"$ne": except_task_id}
        result = self._db.tasks.delete_many(query)
        return result.deleted_count

    def get_pending_tasks(self, task_list: str) -> Sequence[TaskDefinition]:
        """Get pending tasks for a task list."""
        docs = self._db.tasks.find({"task_list_name": task_list, "state": "pending"})
        return [self._doc_to_task(doc) for doc in docs]

    def save_task(self, task: TaskDefinition) -> None:
        """Save a task."""
        self._upsert_by_uuid(self._db.tasks, self._task_to_doc(task))

    def save_task_if_owned(self, task: TaskDefinition, expected_server_id: str) -> bool:
        """Save a task only if its current ``server_id`` still matches.

        Used by handlers writing terminal state (completed/failed) to
        prevent the documented lease-reclaim race (thesis §5.6): a handler
        whose lease expired while it was running shouldn't be able to
        overwrite the task document the reclaimer has since taken ownership
        of. Returns ``True`` if the write went through, ``False`` if the
        task was reclaimed (caller should treat as silently dropped).

        For initial-create-and-claim flows (``expected_server_id == ""``)
        this is equivalent to a plain ``save_task`` upsert.
        """
        doc = self._task_to_doc(task)
        # Strict ownership: write only if the doc still has expected_server_id.
        # If expected is "", we allow the upsert path so initial creation works.
        if expected_server_id == "":
            self._upsert_by_uuid(self._db.tasks, doc)
            return True
        query: dict[str, Any] = {"uuid": task.uuid, "server_id": expected_server_id}
        # The attempt fence. server_id alone cannot tell two claims by the SAME
        # runner apart: a runner the reaper declared dead re-registers under its
        # old id, re-claims the reset task, and the first execution's late write
        # would match. A task claimed before the counter existed (attempt 0) is
        # fenced by server_id only, as before.
        if task.attempt > 0:
            query["attempt"] = task.attempt
        result = self._db.tasks.replace_one(query, doc, upsert=False)
        return result.matched_count > 0

    def claim_task(
        self,
        task_names: list[str],
        task_list: str | list[str] = "default",
        server_id: str = "",
        provided_environments: list[str] | None = None,
        known_features: list[str] | None = None,
        resources: dict | None = None,
        reclaim_expired: bool = True,
    ) -> TaskDefinition | None:
        """Atomically claim a pending task matching one of the given names.

        Uses find_one_and_update for atomic PENDING -> RUNNING transition.
        The partial unique index on (step_id, state=running) ensures only
        one agent processes an event per step.

        Also claims tasks whose lease has expired (i.e. still ``running``
        but ``lease_expires < now``), allowing automatic failover without
        relying solely on the orphan reaper. ``reclaim_expired=False`` skips
        that second query (see ``claim_any`` for why a poll loop paces it).
        """
        return self.claim_any(
            [(task_names, task_list)],
            server_id=server_id,
            provided_environments=provided_environments,
            known_features=known_features,
            resources=resources,
            reclaim_expired=reclaim_expired,
        )

    def claim_any(
        self,
        claims: Sequence[tuple],
        server_id: str = "",
        provided_environments: list[str] | None = None,
        known_features: list[str] | None = None,
        resources: dict | None = None,
        script_environments: Sequence[str] | None = None,
        reclaim_expired: bool = True,
        script_claims: Sequence[tuple] | None = None,
    ) -> TaskDefinition | None:
        """Claim ONE task matching any of several (names, task lists) specs.

        A poll cycle used to issue one ``claim_task`` per kind of work (handler
        events, resumes, built-ins, continuations, script tasks), each costing a
        pending query PLUS a lease-reclaim query even when nothing was pending —
        measured 2026-10-20: ~190 findAndModify/s from 34 idle runners with zero
        pending tasks. This folds them into one ``$or`` per query (each branch
        self-contained, so the planner can serve every clause from an index).

        A ``claims`` entry may carry a third element, a dict of capability
        overrides (``provided_environments`` / ``known_features`` /
        ``resources``) for that entry alone. The per-host claimer
        (``facetwork.runtime.claimer``) merges several runners' specs into one
        query this way: a single global capability set would let one runner's
        features or memory claim work for another that cannot run it.

        ``script_environments`` adds the ``claim_script_task`` branch, under
        the default capabilities; ``script_claims`` adds one such branch per
        ``(environments, caps)`` pair, each under its own runner's features and
        memory (the claimer's form). A script task's floor is checked exactly as
        a handler task's: before 2026-10-21 this branch filtered on environment
        alone, so a 30 GB script task was claimed by a runner with 20 GB free. Lease
        reclaim keeps ``claim_task``'s semantics for the name branches (script
        tasks were never lease-reclaimed) and is skipped when
        ``reclaim_expired`` is False: a lease is >= 5 min, so a caller polling
        every second can check it far less often without changing failover.
        """
        now = _current_time_ms()
        lease_ms = self._lease_ms()
        update: dict[str, Any] = {
            "state": "running",
            "updated": now,
            "lease_expires": now + lease_ms,
        }
        if server_id:
            update["server_id"] = server_id

        # Backoff filter: skip tasks still in their retry cooldown window.
        retry_eligible = {
            "$or": [
                {"next_retry_after": {"$exists": False}},
                {"next_retry_after": 0},
                {"next_retry_after": {"$lte": now}},
            ]
        }
        # A run over its `with Budget(usd = N)` holds its pending tasks
        # (facetwork/runtime/cost.py); nobody claims them until it is raised.
        not_held = {"budget_hold": {"$ne": True}}
        default_caps = {
            "provided_environments": provided_environments,
            "known_features": known_features,
            "resources": resources,
        }
        specs = []
        for entry in claims:
            names, tl = entry[0], entry[1]
            if not names:
                continue
            caps = {**default_caps, **(entry[2] if len(entry) > 2 and entry[2] else {})}
            env_ok, feat_ok, res_ok = self._claim_capability_filters(
                caps["provided_environments"], caps["known_features"], caps["resources"]
            )
            specs.append((list(names), tl, env_ok, feat_ok, res_ok))
        # NOTE: each $and below combines several top-level ``$or`` filters —
        # spreading them into one dict would silently drop all but the last
        # (duplicate key), e.g. making the runner claim *any* pending task
        # regardless of name.
        pending_branches: list[dict] = [
            {
                "state": "pending",
                "task_list_name": self._task_list_filter(tl),
                "$and": [
                    self._name_filter(names),
                    retry_eligible,
                    not_held,
                    env_ok,
                    feat_ok,
                    res_ok,
                ],
            }
            for names, tl, env_ok, feat_ok, res_ok in specs
        ]
        scripts: list[tuple] = []
        if script_environments:
            scripts.append((script_environments, {}))
        scripts.extend(c for c in script_claims or [] if c and c[0])
        for envs, overrides in scripts:
            caps = {**default_caps, **(overrides or {})}
            _env, feat_ok, res_ok = self._claim_capability_filters(
                None, caps["known_features"], caps["resources"]
            )
            pending_branches.append(
                {
                    "state": "pending",
                    "kind": "script",
                    "environment_hash": {"$in": list(envs)},
                    "$and": [retry_eligible, not_held, feat_ok, res_ok],
                }
            )
        if not pending_branches:
            return None

        doc = self._db.tasks.find_one_and_update(
            pending_branches[0] if len(pending_branches) == 1 else {"$or": pending_branches},
            {"$set": update, "$inc": {"attempt": 1}},
            return_document=ReturnDocument.AFTER,
        )
        if doc:
            return self._doc_to_task(doc)
        if not reclaim_expired or not specs:
            return None

        # Then try to reclaim a running task whose lease has expired. This is a
        # RETRY (the previous holder died without renewing its lease), so bump
        # retry_count — otherwise a handler that keeps dying ping-pongs on lease
        # expiry forever and never reaches dead-letter. Only reclaim while the
        # task still has budget (max_retries <= 0 means unlimited); an exhausted
        # task is left running-with-expired-lease for the orphan reaper /
        # stuck-watchdog, which reset it to pending -> _dead_letter_overdue.
        # The lease duration itself (>= 5 min) paces this failover.
        within_budget = {
            "$or": [
                {"max_retries": {"$lte": 0}},
                {
                    "$expr": {
                        "$lt": [
                            {"$ifNull": ["$retry_count", 0]},
                            {"$ifNull": ["$max_retries", 5]},
                        ]
                    }
                },
            ]
        }
        # A reclaim is a claim: the same feature and resource floors apply. They
        # were computed for this branch and then dropped, so a 10 GB task whose
        # lease expired could be taken by a runner the pending path refuses.
        reclaim_branches: list[dict] = [
            {
                "state": "running",
                "task_list_name": self._task_list_filter(tl),
                "lease_expires": {"$lt": now, "$gt": 0},
                "$and": [self._name_filter(names), env_ok, feat_ok, res_ok, within_budget],
            }
            for names, tl, env_ok, feat_ok, res_ok in specs
        ]
        doc = self._db.tasks.find_one_and_update(
            reclaim_branches[0] if len(reclaim_branches) == 1 else {"$or": reclaim_branches},
            {"$set": update, "$inc": {"retry_count": 1, "attempt": 1}},
            return_document=ReturnDocument.AFTER,
        )
        return self._doc_to_task(doc) if doc else None

    @staticmethod
    def _task_list_filter(task_list: str | list[str]) -> Any:
        """A runner may poll several lists at once (the namespaces of its
        handlers) — match any of them."""
        return {"$in": list(task_list)} if isinstance(task_list, (list, tuple, set)) else task_list

    @staticmethod
    def _name_filter(task_names: list[str]) -> dict:
        # Build a query that matches exact names or names that start with
        # one of the given prefixes (e.g. "fw:execute" matches "fw:execute:MyWorkflow").
        # The prefix is a LITERAL, so re.escape it: qualified names contain "."
        # (a regex wildcard — "osm.cache.Download:" would else also match
        # "osmXcacheXDownload:…"), and a name with an unbalanced "(" or a "$"/"+"
        # would make MongoDB's regex engine throw and fail the whole claim.
        name_conditions: list[dict] = [{"name": {"$in": task_names}}]
        for tn in task_names:
            name_conditions.append({"name": {"$regex": f"^{re.escape(tn)}:"}})
        name_filter = {"$or": name_conditions} if len(name_conditions) > 1 else name_conditions[0]
        return name_filter

    @staticmethod
    def _claim_capability_filters(
        provided_environments: list[str] | None,
        known_features: list[str] | None,
        resources: dict | None,
    ) -> tuple[dict, dict, dict]:
        """The environment / feature / resource routing filters, in that order."""
        # Environment routing (script-environments.md §3): tasks tagged with a
        # non-default environment_hash are claimable only by runners providing
        # that manifest; untagged tasks by everyone. Keep in behavioral
        # lockstep with MemoryStore.claim_task.
        env_ok: dict[str, Any] = {
            "$or": [
                {"environment_hash": {"$exists": False}},
                {"environment_hash": ""},
            ]
        }
        if provided_environments:
            env_ok["$or"].append({"environment_hash": {"$in": list(provided_environments)}})

        # Feature routing (ffl-after-clause.md §8): a task whose workflow uses AST
        # constructs carries them in `required_features`; a runner may claim it
        # only if it understands EVERY one. Otherwise an executor that doesn't
        # know a construct runs the workflow with those semantics SILENTLY
        # DROPPED — e.g. missing `after` edges become a race. Untagged tasks are
        # claimable by everyone, so this is inert for existing work.
        # `$not: {$elemMatch: {$nin: known}}` == "no element outside known" == subset.
        # Keep in behavioral lockstep with MemoryStore.claim_task.
        feat_ok: dict[str, Any] = {
            "$or": [
                {"required_features": {"$exists": False}},
                {"required_features": []},
            ]
        }
        if known_features:
            feat_ok["$or"].append(
                {"required_features": {"$not": {"$elemMatch": {"$nin": list(known_features)}}}}
            )

        # Resource routing: a task carrying `requires` is claimable only by a
        # runner whose MEASURED capacity meets every dimension. Unlike the two
        # filters above this is a numeric comparison, not set membership, but the
        # contract is identical — absent/empty means unconstrained, so this is
        # inert for every task created before it existed.
        #
        # Motivation, measured 2026-08-26: a laptop (7.75 GiB VM) and the infra host
        # (13.63 GiB) are BOTH in the `heavy` server group, so group-based
        # placement could not tell them apart. The laptop claimed a Kreise split,
        # OOM'd at a 5.8 GB budget, failed, and only then retried onto the infra host.
        # A floor of memory_gb=10 would have skipped the laptop at claim time
        # instead of accepting work it could not finish.
        #
        # An unknown dimension is NOT silently ignored: a runner that advertises
        # no value for a dimension the task demands cannot claim it. Ignoring it
        # would reintroduce exactly the accept-then-fail this prevents.
        # Keep in behavioral lockstep with MemoryStore.claim_task.
        res_conditions: list[dict] = [
            {"requires": {"$exists": False}},
            {"requires": {}},
        ]
        have = {k: v for k, v in (resources or {}).items() if isinstance(v, (int, float))}
        if have:
            # Two halves, and BOTH are needed:
            #   1. every dimension the task names is one we advertise, expressed
            #      with the same `$not/$elemMatch/$nin` subset trick as
            #      required_features above (hence the parallel `requires_dims`
            #      array — a `$expr`/`$setIsSubset` form is unavailable in the
            #      in-memory test double, and an operator we cannot test is not
            #      one to depend on);
            #   2. each named dimension is within capacity.
            # Half 1 is what makes an UNKNOWN dimension decline rather than pass:
            # a runner that cannot measure something must not assume it fits.
            per_dim: list[dict] = [
                {"requires_dims": {"$not": {"$elemMatch": {"$nin": list(have)}}}}
            ]
            per_dim += [
                {
                    "$or": [
                        {f"requires.{dim}": {"$exists": False}},
                        {f"requires.{dim}": {"$lte": cap}},
                    ]
                }
                for dim, cap in have.items()
            ]
            res_conditions.append({"$and": per_dim})
        res_ok: dict[str, Any] = {"$or": res_conditions}
        return env_ok, feat_ok, res_ok

    def update_task_state(self, task_id: str, state: str) -> None:
        """Update task state."""
        self._db.tasks.update_one(
            {"uuid": task_id}, {"$set": {"state": state, "updated": _current_time_ms()}}
        )

    def get_all_tasks(
        self, limit: int = 100, task_list: str | None = None
    ) -> Sequence[TaskDefinition]:
        """Get all tasks, most recently created first.

        When *task_list* is given, only tasks on that list are returned.
        """
        query: dict[str, Any] = {}
        if task_list:
            query["task_list_name"] = task_list
        docs = self._db.tasks.find(query).sort("created", -1).limit(limit)
        return [self._doc_to_task(doc) for doc in docs]

    def get_tasks_by_state(
        self, state: str, task_list: str | None = None
    ) -> Sequence[TaskDefinition]:
        """Get tasks by state, optionally narrowed to a single task list."""
        query: dict[str, Any] = {"state": state}
        if task_list:
            query["task_list_name"] = task_list
        docs = self._db.tasks.find(query).sort("created", -1)
        return [self._doc_to_task(doc) for doc in docs]

    # -- fast-host placement (facetwork/runtime/placement.py) ---------------------

    def record_task_timing(
        self, facet: str, server_name: str, seconds: float, cpus: float = 0.0
    ) -> None:
        """Record how long one placement task's handler ran on a host."""
        if not facet or not server_name or seconds <= 0:
            return
        self._db.task_timings.insert_one(
            {
                "facet": facet,
                "server_name": server_name,
                "cpus": float(cpus or 0.0),
                "seconds": float(seconds),
                "at": _current_time_ms(),
            }
        )

    def facet_timings(
        self, facet: str, cpus: float = 0.0, per_host: int = 20
    ) -> dict[str, list[float]]:
        """Recent handler seconds per host for a facet at one CPU floor."""
        out: dict[str, list[float]] = {}
        docs = (
            self._db.task_timings.find(
                {"facet": facet, "cpus": float(cpus or 0.0)},
                {"_id": 0, "server_name": 1, "seconds": 1},
            )
            .sort("at", -1)
            .limit(50 * per_host)
        )
        for d in docs:
            secs = out.setdefault(d.get("server_name", ""), [])
            if len(secs) < per_host:
                secs.append(float(d.get("seconds", 0.0)))
        out.pop("", None)
        return out

    def prefer_fast_demand(self) -> dict[str, tuple[int, float]]:
        """``{facet: (pending count, requires.cpus)}`` for waiting fast-placement tasks."""
        counts: dict[str, int] = {}
        cpus: dict[str, dict[float, int]] = {}
        for d in self._db.tasks.find(
            {"state": "pending", "placement.prefer": "fast"},
            {"_id": 0, "name": 1, "requires.cpus": 1},
        ):
            name = d.get("name", "")
            counts[name] = counts.get(name, 0) + 1
            c = float((d.get("requires") or {}).get("cpus") or 0.0)
            cpus.setdefault(name, {})[c] = cpus.setdefault(name, {}).get(c, 0) + 1
        return {n: (k, max(cpus[n].items(), key=lambda kv: kv[1])[0]) for n, k in counts.items()}

    def live_host_cpus(self, facet: str, fresh_ms: int = 300_000) -> dict[str, float]:
        """Hosts with a live runner for ``facet`` -> advertised CPUs (0 if unknown)."""
        out: dict[str, float] = {}
        for s in self._db.servers.find(
            {
                "state": "running",
                "handlers": facet,
                "ping_time": {"$gte": _current_time_ms() - fresh_ms},
            },
            {"_id": 0, "server_name": 1, "resources": 1},
        ):
            name = s.get("server_name", "")
            c = (s.get("resources") or {}).get("cpus")
            if name:
                out[name] = max(
                    out.get(name, 0.0), float(c) if isinstance(c, (int, float)) else 0.0
                )
        return out

    def cpus_held_on_host(self, server_name: str) -> float:
        """CPUs that tasks RUNNING on one host asked for (``requires.cpus``).

        A host is every server record with this ``server_name`` (its runners
        and its claimer). The resource floor is checked against capacity, and
        capacity is the same however many tasks a host already runs: measured
        2026-11-14, a stitched search asking for 8 CPUs ran 10 chunks at once on
        a 12-CPU host. Claims subtract this from capacity to offer only the CPUs
        still free. Tasks with no ``cpus`` floor hold nothing.
        """
        if not server_name:
            return 0.0
        ids = [
            d["uuid"]
            for d in self._db.servers.find({"server_name": server_name}, {"uuid": 1, "_id": 0})
            if d.get("uuid")
        ]
        if not ids:
            return 0.0
        pipeline: list[dict[str, Any]] = [
            {
                "$match": {
                    "state": "running",
                    "server_id": {"$in": ids},
                    "requires.cpus": {"$gt": 0},
                }
            },
            {"$group": {"_id": None, "n": {"$sum": "$requires.cpus"}}},
        ]
        rows = list(self._db.tasks.aggregate(pipeline))
        return float(rows[0]["n"]) if rows else 0.0

    def duplicate_completion_count(self) -> int:
        """Count step_ids that have more than one ``completed`` task document.

        This is the exactly-once-completion check: in normal operation
        the partial unique index on ``(step_id, state="running")`` plus
        ownership-gated terminal writes (``save_task_if_owned``) keep
        this at 0. Bootstrap tasks (which have empty ``step_id``) are
        excluded so they aren't conflated as duplicates.
        """
        pipeline: list[dict[str, Any]] = [
            {"$match": {"state": "completed", "step_id": {"$ne": ""}}},
            {"$group": {"_id": "$step_id", "n": {"$sum": 1}}},
            {"$match": {"n": {"$gt": 1}}},
            {"$count": "dupes"},
        ]
        for doc in self._db.tasks.aggregate(pipeline):
            return int(doc.get("dupes", 0))
        return 0

    def task_list_counts(self) -> dict[str, int]:
        """Return ``{task_list_name: count}`` across all tasks.

        Used by the dashboard to render a per-list filter with sizes so
        operators can see how routing is distributing work at a glance.
        """
        out: dict[str, int] = {}
        for doc in self._db.tasks.aggregate(
            [{"$group": {"_id": "$task_list_name", "count": {"$sum": 1}}}]
        ):
            name = doc.get("_id") or "default"
            out[name] = doc["count"]
        return out

    def get_tasks_by_runner(self, runner_id: str) -> Sequence[TaskDefinition]:
        """Get all tasks for a runner."""
        docs = self._db.tasks.find({"runner_id": runner_id})
        return [self._doc_to_task(doc) for doc in docs]

    def get_tasks_by_workflow(self, workflow_id: str) -> Sequence[TaskDefinition]:
        """Get all tasks for a workflow."""
        docs = self._db.tasks.find({"workflow_id": workflow_id})
        return [self._doc_to_task(doc) for doc in docs]

    def get_tasks_by_server_id(self, server_id: str, limit: int = 200) -> Sequence[TaskDefinition]:
        """Get tasks claimed by a specific server, most recent first."""
        docs = self._db.tasks.find({"server_id": server_id}).sort("updated", -1).limit(limit)
        return [self._doc_to_task(doc) for doc in docs]

    def get_tasks_by_facet_name(
        self, facet_name: str, states: list[str] | None = None
    ) -> Sequence[TaskDefinition]:
        """Get tasks matching a facet name, optionally filtered by states."""
        query: dict[str, Any] = {"name": facet_name}
        if states:
            query["state"] = {"$in": states}
        docs = self._db.tasks.find(query).sort("created", -1)
        return [self._doc_to_task(doc) for doc in docs]

    def reap_orphaned_tasks(self, down_timeout_ms: int = 300_000) -> list[dict[str, str]]:
        """Reset tasks whose claiming server is dead.

        A server is dead if its state is running/startup but its ping_time
        is older than *down_timeout_ms*.  Both running and pending tasks
        pinned to dead servers are reset — running tasks go back to PENDING,
        and pending tasks have their ``server_id`` cleared so any healthy
        runner can claim them.  Dead servers are also marked as ``shutdown``
        to prevent them from appearing as ghost runners.

        Returns a list of dicts describing each reaped task so callers can
        emit step logs.
        """
        now = _current_time_ms()
        cutoff = now - down_timeout_ms

        # Find servers that are effectively down
        dead_servers = list(
            self._db.servers.find(
                {
                    "state": {"$in": ["running", "startup"]},
                    "$or": [
                        {"ping_time": 0},
                        {"ping_time": {"$lt": cutoff}},
                    ],
                },
                {"uuid": 1, "ping_time": 1},
            )
        )
        dead_ids = [doc["uuid"] for doc in dead_servers]

        # ⚠️ A server whose RECORD IS GONE is invisible to the query above, and its
        # tasks are stranded until the lease expires.
        #
        # The scan looks for records with a stale ping. A deleted record has no
        # ping to be stale — it simply is not in the collection — so `dead_ids`
        # never names it. Measured 2026-09-25: a fleet rollout destroyed the
        # container running a 45-minute low-zoom step, its server record was
        # pruned, and the task sat `state=running` with a lease **473 minutes** in
        # the future and nothing able to reclaim it. Every rollout can strand
        # whatever was running at that moment, for the better part of a day.
        #
        # Derive them from the tasks rather than the servers: an owner that does
        # not exist cannot be making progress. Scoped to the server_ids actually
        # referenced by live tasks, so this stays a handful of ids however large
        # the fleet grows. The same stale-task-heartbeat guard below still
        # applies, which is what makes it safe — a runner whose record was pruned
        # while it is alive RE-REGISTERS on its next heartbeat, and its task
        # heartbeat would be fresh.
        referenced = [
            sid for sid in self._db.tasks.distinct("server_id", {"state": "running"}) if sid
        ]
        if referenced:
            known = {
                doc["uuid"]
                for doc in self._db.servers.find({"uuid": {"$in": referenced}}, {"uuid": 1})
            }
            vanished = [sid for sid in referenced if sid not in known]
            if vanished:
                dead_ids.extend(vanished)

        if not dead_ids:
            return []

        # Build server_id -> last_ping lookup for diagnostics
        server_pings: dict[str, int] = {
            doc["uuid"]: doc.get("ping_time", 0) for doc in dead_servers
        }

        # Find running tasks whose server is dead AND whose task-level
        # heartbeat is also stale (or never set).  Tasks with a recent
        # task_heartbeat are still making progress even if the server
        # heartbeat is stale.
        heartbeat_cutoff = now - down_timeout_ms
        stale_heartbeat_filter = _stale_heartbeat_or(heartbeat_cutoff)
        # ONE filter for both the report and the reset below. The reset used to
        # rebuild it without the stage-budget clause, so tasks this comment
        # promises to protect were reset to pending anyway (only left out of the
        # report), handing a mid-stage task to a second runner.
        orphan_filter = {
            "state": "running",
            "server_id": {"$in": dead_ids},
            # NB: both clauses below are $or's, so they must be combined
            # under $and — spreading one and then adding the other as a
            # second "$or" key silently DROPS the first (a dict literal
            # keeps the last value for a repeated key), which quietly
            # removes the task-heartbeat guard.
            # An ACTIVE stage budget wins over server-heartbeat staleness.
            # A declared long phase means the handler legitimately stops
            # heartbeating — and the heavy work that motivates declaring one
            # (a multi-GB osmium scan) is exactly what saturates a host until
            # its SERVER heartbeat starves too. Without this, both signals go
            # stale for the same benign reason and the task is handed to a
            # second runner mid-stage, duplicating hours of work.
            #
            # The cost is deliberate: if the host really is dead, its
            # budgeted task waits for the budget to expire before being
            # recovered. That is bounded and self-healing, and the lease
            # (which also covers the budget) already made this the behaviour
            # for lease-expiry reclaim — this aligns the third clock with the
            # other two. See paper-timeout-interactions.md §3 (I3).
            "$and": [
                stale_heartbeat_filter,
                {
                    "$or": [
                        {"stage_budget_expires": {"$exists": False}},
                        {"stage_budget_expires": 0},
                        {"stage_budget_expires": {"$lt": now}},
                    ]
                },
            ],
        }
        orphan_cursor = self._db.tasks.find(
            orphan_filter,
            {"step_id": 1, "workflow_id": 1, "name": 1, "server_id": 1, "updated": 1},
        )
        reaped: list[dict[str, str]] = [
            {
                "step_id": doc.get("step_id", ""),
                "workflow_id": doc.get("workflow_id", ""),
                "name": doc.get("name", ""),
                "server_id": doc.get("server_id", ""),
                "task_started_ms": str(doc.get("updated", 0)),
                "last_ping_ms": str(server_pings.get(doc.get("server_id", ""), 0)),
            }
            for doc in orphan_cursor
        ]

        # Also find pending tasks pinned to dead servers — these are stuck
        # because only the (now-dead) server could claim them.
        pinned_cursor = self._db.tasks.find(
            {
                "state": "pending",
                "server_id": {"$in": dead_ids},
            },
            {"step_id": 1, "workflow_id": 1, "name": 1, "server_id": 1, "updated": 1},
        )
        for doc in pinned_cursor:
            reaped.append(
                {
                    "step_id": doc.get("step_id", ""),
                    "workflow_id": doc.get("workflow_id", ""),
                    "name": doc.get("name", ""),
                    "server_id": doc.get("server_id", ""),
                    "task_started_ms": str(doc.get("updated", 0)),
                    "last_ping_ms": str(server_pings.get(doc.get("server_id", ""), 0)),
                }
            )

        # Reset running tasks: increment retry_count and set back to pending
        self._db.tasks.update_many(
            orphan_filter,
            {
                "$set": _reset_task_to_pending(now),
                "$inc": {"retry_count": 1},
            },
        )
        self._dead_letter_overdue(now)

        # Clear server_id on pending tasks pinned to dead servers
        self._db.tasks.update_many(
            {
                "state": "pending",
                "server_id": {"$in": dead_ids},
            },
            {
                "$set": {
                    "server_id": "",
                    "updated": now,
                },
            },
        )

        # Mark dead servers as shutdown so they don't appear as ghost runners
        self._db.servers.update_many(
            {"uuid": {"$in": dead_ids}},
            {"$set": {"state": "shutdown", "ping_time": now}},
        )

        return reaped

    def get_pending_script_environment_demand(self) -> list[tuple[str, str]]:
        """Distinct (environment_hash, workflow_id) of pending script tasks.

        Keep in behavioral lockstep with MemoryStore."""
        out: list[tuple[str, str]] = []
        for doc in self._db.tasks.aggregate(
            [
                {
                    "$match": {
                        "state": "pending",
                        "kind": "script",
                        "environment_hash": {"$nin": ["", None]},
                    }
                },
                {"$group": {"_id": "$environment_hash", "workflow_id": {"$first": "$workflow_id"}}},
            ]
        ):
            out.append((doc["_id"], doc.get("workflow_id") or ""))
        return sorted(out)

    def claim_script_task(
        self,
        provided_environments,
        server_id: str = "",
        known_features: list[str] | None = None,
        resources: dict | None = None,
    ) -> TaskDefinition | None:
        """Atomically claim a pending env-routed script task (see base class).

        Keep in behavioral lockstep with MemoryStore.claim_script_task.
        """
        if not provided_environments:
            return None
        _env, feat_ok, res_ok = self._claim_capability_filters(None, known_features, resources)
        now = _current_time_ms()
        update: dict[str, Any] = {
            "state": "running",
            "updated": now,
            "lease_expires": now + self._lease_ms(),
        }
        if server_id:
            update["server_id"] = server_id
        doc = self._db.tasks.find_one_and_update(
            {
                "state": "pending",
                "kind": "script",
                "environment_hash": {"$in": list(provided_environments)},
                "$and": [
                    {
                        "$or": [
                            {"next_retry_after": {"$exists": False}},
                            {"next_retry_after": 0},
                            {"next_retry_after": {"$lte": now}},
                        ]
                    },
                    {"budget_hold": {"$ne": True}},
                    feat_ok,
                    res_ok,
                ],
            },
            {"$set": update, "$inc": {"attempt": 1}},
            return_document=ReturnDocument.AFTER,
        )
        return self._doc_to_task(doc) if doc else None

    def reap_stuck_tasks(self, default_stuck_ms: int = 14_400_000) -> list[dict[str, str]]:
        """Reset tasks stuck in RUNNING state beyond their timeout.

        Catches two cases:

        1. **Explicit timeout** -- the task has ``timeout_ms > 0`` and its last
           activity (``max(task_heartbeat, updated)``) exceeds that timeout.
        2. **Default timeout** -- the task has no explicit timeout (``timeout_ms``
           is 0 or missing) and its last activity exceeds *default_stuck_ms*.

        Unlike ``reap_orphaned_tasks`` (which checks for dead *servers*), this
        method catches tasks stuck on *live* servers -- e.g. a handler blocked
        on an unresponsive downstream service.

        Returns a list of dicts describing each reaped task so callers can
        emit step logs.
        """
        now = _current_time_ms()
        reaped: list[dict[str, str]] = []
        stuck_uuids: list[str] = []

        # --- Pass 1: tasks with an explicit timeout_ms ---
        candidates = self._db.tasks.find(
            {"state": "running", "timeout_ms": {"$gt": 0}},
            {
                "uuid": 1,
                "step_id": 1,
                "workflow_id": 1,
                "name": 1,
                "server_id": 1,
                "updated": 1,
                "task_heartbeat": 1,
                "timeout_ms": 1,
                "stage_budget_expires": 1,
            },
        )
        for doc in candidates:
            last_activity = max(doc.get("task_heartbeat", 0), doc.get("updated", 0))
            stage_budget = doc.get("stage_budget_expires", 0) or 0
            if stage_budget > now:
                continue  # inside an active stage budget — don't reap
            # + grace: this threshold is the SAME timeout_ms the owning runner
            # dispatches on, so without it the reap and the owner's own timeout
            # fire together and the task can be handed to a second runner while
            # the first is still winding down. The owner acts first, always.
            if now - last_activity > doc["timeout_ms"] + self.RECLAIM_GRACE_MS:
                stuck_uuids.append(doc["uuid"])
                reaped.append(
                    {
                        "step_id": doc.get("step_id", ""),
                        "workflow_id": doc.get("workflow_id", ""),
                        "name": doc.get("name", ""),
                        "server_id": doc.get("server_id", ""),
                        "task_started_ms": str(doc.get("updated", 0)),
                        "reason": "timeout",
                        "timeout_ms": str(doc.get("timeout_ms", 0)),
                    }
                )

        # --- Pass 2: tasks without explicit timeout, using default ---
        # Clamp the default up to the execution timeout + grace, the same
        # derivation the lease uses. These are independently-configured knobs
        # (FW_STUCK_TIMEOUT_MS vs FW_TASK_EXECUTION_TIMEOUT_MS) with a required
        # ordering: a stuck-timeout at or below the execution timeout lets this
        # reaper reset a task that its owner is still legitimately executing —
        # the same double-execution hazard as a short lease. The stock defaults
        # (30min vs 15min) happen to satisfy it; a deployment that raises the
        # execution timeout without raising this one does not.
        exec_timeout_ms = int(
            os.environ.get("FW_TASK_EXECUTION_TIMEOUT_MS", str(self.DEFAULT_EXECUTION_TIMEOUT_MS))
        )
        effective_stuck_ms = max(default_stuck_ms, exec_timeout_ms + self.RECLAIM_GRACE_MS)
        cutoff = now - effective_stuck_ms
        default_cursor = self._db.tasks.find(
            {
                "state": "running",
                "$or": [{"timeout_ms": 0}, {"timeout_ms": {"$exists": False}}],
                "updated": {"$lt": cutoff},
                "$and": [
                    _stale_heartbeat_or(cutoff),
                    {
                        "$or": [
                            {"stage_budget_expires": {"$exists": False}},
                            {"stage_budget_expires": 0},
                            {"stage_budget_expires": {"$lt": now}},
                        ]
                    },
                ],
            },
            {
                "uuid": 1,
                "step_id": 1,
                "workflow_id": 1,
                "name": 1,
                "server_id": 1,
                "updated": 1,
            },
        )
        for doc in default_cursor:
            stuck_uuids.append(doc["uuid"])
            reaped.append(
                {
                    "step_id": doc.get("step_id", ""),
                    "workflow_id": doc.get("workflow_id", ""),
                    "name": doc.get("name", ""),
                    "server_id": doc.get("server_id", ""),
                    "task_started_ms": str(doc.get("updated", 0)),
                    "reason": "stuck",
                    "timeout_ms": str(effective_stuck_ms),
                }
            )

        if not stuck_uuids:
            return []

        # Reset stuck tasks: increment retry_count and set back to pending
        self._db.tasks.update_many(
            {"uuid": {"$in": stuck_uuids}, "state": "running"},
            {
                "$set": _reset_task_to_pending(now),
                "$inc": {"retry_count": 1},
            },
        )
        self._dead_letter_overdue(now, uuids=stuck_uuids)
        return reaped

    def _dead_letter_overdue(self, now_ms: int, uuids: list[str] | None = None) -> None:
        """Move pending tasks whose ``retry_count`` reached ``max_retries`` to
        ``dead_letter``. Optionally narrowed to a specific set of UUIDs (used
        by ``reap_stuck_tasks`` so it doesn't sweep tasks reset by other
        passes in the same tick).
        """
        query: dict[str, Any] = {
            "state": "pending",
            "max_retries": {"$gt": 0},
            "$expr": {"$gte": ["$retry_count", "$max_retries"]},
        }
        if uuids is not None:
            query["uuid"] = {"$in": uuids}
        self._db.tasks.update_many(
            query,
            {"$set": {"state": "dead_letter", "updated": now_ms}},
        )

    # =========================================================================
    # Serialization Helpers — Tasks
    # =========================================================================

    def _task_to_doc(self, task: TaskDefinition) -> dict:
        """Convert TaskDefinition to MongoDB document."""
        return {
            "uuid": task.uuid,
            "name": task.name,
            "runner_id": task.runner_id,
            "workflow_id": task.workflow_id,
            "flow_id": task.flow_id,
            "step_id": task.step_id,
            "state": task.state,
            "created": task.created,
            "updated": task.updated,
            "error": task.error,
            "task_list_name": task.task_list_name,
            "data_type": task.data_type,
            "data": task.data,
            "server_id": task.server_id,
            "timeout_ms": task.timeout_ms,
            "retry_count": task.retry_count,
            "attempt": task.attempt,
            "max_retries": task.max_retries,
            "next_retry_after": task.next_retry_after,
            "stage_budget_expires": task.stage_budget_expires,
            "stage_name": task.stage_name,
            # ⚠️ The heartbeat fields were MISSING from both directions, the
            # required_features shape again. A read dropped task_heartbeat, so
            # the runner's execution-timeout watchdog measured from the CLAIM
            # and killed every task at 4 h however recently it heartbeated
            # (measured 2026-10-13: a US low-zoom build reset at 4h00m while
            # reporting progress each minute). And save_task REPLACES the doc,
            # so every save erased the heartbeat and lease that heartbeats had
            # written.
            "task_heartbeat": task.task_heartbeat,
            "lease_expires": task.lease_expires,
            "progress_pct": task.progress_pct,
            "progress_message": task.progress_message,
            "environment_hash": task.environment_hash,
            "kind": task.kind,
            # ⚠️ required_features was MISSING here: the claim filter queries it,
            # but nothing wrote it, so feature routing was inert — 0 of 15,600
            # live task docs carried the field (measured 2026-08-27). It fails
            # open, so nothing broke; the guarantee simply did not exist.
            "required_features": list(task.required_features or []),
            "requires": dict(task.requires or {}),
            # Parallel key list so the claim filter can express "no dimension
            # outside what this runner advertises" with operators the
            # in-memory double also supports. Derived, never authored.
            "requires_dims": sorted(task.requires or {}),
            "placement": dict(getattr(task, "placement", None) or {}),
            # Written only when set, so a task outside any budget is unchanged.
            **({"budget_hold": True} if getattr(task, "budget_hold", False) else {}),
        }

    def _doc_to_task(self, doc: dict) -> TaskDefinition:
        """Convert MongoDB document to TaskDefinition."""
        return TaskDefinition(
            uuid=doc["uuid"],
            name=doc["name"],
            runner_id=doc["runner_id"],
            workflow_id=doc["workflow_id"],
            flow_id=doc["flow_id"],
            step_id=doc["step_id"],
            state=doc.get("state", "pending"),
            created=doc.get("created", 0),
            updated=doc.get("updated", 0),
            error=doc.get("error"),
            task_list_name=doc.get("task_list_name", "default"),
            data_type=doc.get("data_type", ""),
            data=doc.get("data"),
            server_id=doc.get("server_id", ""),
            timeout_ms=doc.get("timeout_ms", 0),
            retry_count=doc.get("retry_count", 0),
            attempt=doc.get("attempt") or 0,
            max_retries=doc.get("max_retries", 5),
            next_retry_after=doc.get("next_retry_after", 0),
            stage_budget_expires=doc.get("stage_budget_expires", 0),
            stage_name=doc.get("stage_name", ""),
            task_heartbeat=doc.get("task_heartbeat") or 0,
            lease_expires=doc.get("lease_expires") or 0,
            progress_pct=doc.get("progress_pct"),
            progress_message=doc.get("progress_message"),
            environment_hash=doc.get("environment_hash", ""),
            kind=doc.get("kind", ""),
            required_features=list(doc.get("required_features") or []),
            requires=dict(doc.get("requires") or {}),
            placement=dict(doc.get("placement") or {}),
            budget_hold=bool(doc.get("budget_hold", False)),
        )
