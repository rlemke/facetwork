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

"""MongoDB per-call journal: one ``call_journal`` document per recorded call.

See facetwork/runtime/journal.py. The unique index on
``(step_id, seq, request_hash)`` is what makes two concurrent executions of a
step converge on one answer: the second insert fails and reads the first.
"""

from __future__ import annotations

import datetime
from collections.abc import Sequence
from typing import Any

from pymongo.errors import DuplicateKeyError

from ._internals import _MixinBase


class JournalMixin(_MixinBase):
    """Recorded model and tool calls, replayed by a later execution of the same step."""

    def get_call_journal(self, step_id: str, seq: int, request_hash: str) -> dict | None:
        doc = self._db.call_journal.find_one(
            {"step_id": step_id, "seq": int(seq), "request_hash": request_hash}, {"_id": 0}
        )
        return dict(doc) if doc else None

    def put_call_journal(self, entry: dict) -> dict | None:
        doc: dict[str, Any] = dict(entry)
        doc["seq"] = int(doc["seq"])
        # A Date, not epoch ms: the TTL index only expires BSON dates.
        doc["created_at"] = datetime.datetime.now(datetime.UTC)
        try:
            self._db.call_journal.insert_one(doc)
        except DuplicateKeyError:
            existing = self.get_call_journal(entry["step_id"], doc["seq"], entry["request_hash"])
            return existing
        doc.pop("_id", None)
        return doc

    def delete_call_journal(
        self, step_ids: Sequence[str], *, max_attempt: int | None = None
    ) -> int:
        ids = list(step_ids)
        if not ids:
            return 0
        query: dict[str, Any] = {"step_id": {"$in": ids}}
        if max_attempt is not None:
            query["attempt"] = {"$lte": int(max_attempt)}
        return int(self._db.call_journal.delete_many(query).deleted_count)
