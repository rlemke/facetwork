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

"""MongoDB cost ledger: one ``run_costs`` document per run.

Kept OUT of the runner document on purpose: runners are re-saved whole
(``save_runner`` replaces the document), so a counter living there would be
overwritten by any writer holding an older copy.
"""

from __future__ import annotations

import time
from typing import Any

from pymongo import ReturnDocument

from ._internals import _MixinBase

_UNHELD = {"$not": {"$regex": "^(fw:|_fw_|afl:)"}}


def _key(model: str) -> str:
    """A model name usable as a Mongo field name (no dots, no leading $)."""
    return str(model or "unknown").replace(".", "_").lstrip("$") or "unknown"


class CostMixin(_MixinBase):
    """Per-run spend ledger and budget hold (facetwork/runtime/cost.py)."""

    def record_run_usage(
        self,
        runner_id: str,
        workflow_id: str,
        *,
        model: str,
        usd: float,
        tokens: dict,
        estimated: bool = False,
    ) -> dict:
        m = _key(model)
        inc: dict[str, Any] = {"usd": float(usd), "calls": 1, f"by_model.{m}.usd": float(usd)}
        inc[f"by_model.{m}.calls"] = 1
        for name, value in (tokens or {}).items():
            inc[name] = int(value or 0)
            inc[f"by_model.{m}.{name}"] = int(value or 0)
        if estimated:
            inc["estimated_usd"] = float(usd)
        now = int(time.time() * 1000)
        doc = self._db.run_costs.find_one_and_update(
            {"runner_id": runner_id},
            {
                "$inc": inc,
                "$set": {"updated": now},
                "$setOnInsert": {
                    "runner_id": runner_id,
                    "workflow_id": workflow_id,
                    "created": now,
                },
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return dict(doc or {})

    def get_run_cost(self, runner_id: str) -> dict | None:
        doc = self._db.run_costs.find_one({"runner_id": runner_id}, {"_id": 0})
        return dict(doc) if doc else None

    def set_run_budget_state(
        self,
        runner_id: str,
        *,
        held: bool | None = None,
        held_at_usd: float | None = None,
        budget_usd: float | None = None,
    ) -> None:
        now = int(time.time() * 1000)
        fields: dict[str, Any] = {"updated": now}
        if held is not None:
            fields["held"] = bool(held)
            fields["held_at"] = now if held else 0
        if held_at_usd is not None:
            fields["held_at_usd"] = float(held_at_usd)
        if budget_usd is not None:
            fields["budget_usd"] = float(budget_usd)
        self._db.run_costs.update_one(
            {"runner_id": runner_id},
            {"$set": fields, "$setOnInsert": {"runner_id": runner_id, "created": now, "usd": 0.0}},
            upsert=True,
        )

    def set_run_tasks_held(self, runner_id: str, held: bool) -> int:
        query: dict[str, Any]
        if held:
            query = {"runner_id": runner_id, "state": "pending", "name": _UNHELD}
            res = self._db.tasks.update_many(query, {"$set": {"budget_hold": True}})
        else:
            query = {"runner_id": runner_id, "budget_hold": True}
            res = self._db.tasks.update_many(query, {"$unset": {"budget_hold": ""}})
        return int(res.modified_count)

    def _held_runner_ids(self, runner_ids: set[str], kwargs: dict) -> set[str]:
        """Which of these runs are currently held (one query per commit)."""
        if not runner_ids:
            return set()
        return {
            d["runner_id"]
            for d in self._db.run_costs.find(
                {"runner_id": {"$in": list(runner_ids)}, "held": True}, {"runner_id": 1}, **kwargs
            )
        }
