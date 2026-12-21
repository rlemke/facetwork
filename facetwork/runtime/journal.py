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

"""Per-call journal: a re-run step replays the model and tool calls it already made.

Delivery is at-least-once (docs/reference/execution-semantics.md). When a
runner dies, is drained by a rollout, or times out, its task is claimed again
and the handler runs from the start. For an agent step that means every model
call is made again: it is paid for twice, and the second answer can differ
from the first, so the run is no longer reproducible.

The journal records each call a handler makes through it, keyed by
``(step_id, seq, request_hash)``:

* **seq** is the call's position in this execution (0, 1, 2, ...);
* **request_hash** is a SHA-256 of the exact request (for a model call, the
  whole ``messages.create`` arguments, conversation included).

A later execution of the same step that makes the same request at the same
position gets the recorded answer back without calling out. A different
request (a prompt that changed, a tool that returned something new) is a live
call, recorded beside the old one. So replay never substitutes an answer to a
question that was not asked.

**When answers are kept.** An execution that was LOST (reclaim, drain, timeout)
leaves its journal for the next attempt: nothing refuted those answers. An
execution whose handler RAISED after receiving them discards them: a retry
with the same answers would most likely fail the same way. The exception is a
failure of a journaled call itself (an API error, a tool that raised): the
recorded answers before it were fine, so they are kept. **Re-run From Here**
clears the journal of every step it resets, because that is how an operator
asks for a fresh answer.

**Two executions at once.** A runner the reaper declared dead can still be
running. If both executions make the same call, both pay (nothing can stop
that), but the first one recorded wins: the other gets the recorded answer, so
the two continue on the same conversation instead of diverging.

**Spend.** A replayed call is not charged to the run's cost ledger: it was not
paid for. Each replay is noted in the step log.

Entries expire after 30 days (a TTL index); a step that needs them longer than
that has bigger problems. A response larger than 4 MB is not journaled.
``FW_CALL_JOURNAL=0`` turns journaling off on a runner.
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import logging
import os
import threading
import uuid
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

#: A response larger than this is not journaled (a Mongo document is 16 MB).
MAX_ENTRY_BYTES = 4_000_000

#: How long an entry is kept (the Mongo TTL index).
TTL_DAYS = 30


def to_jsonable(obj: Any) -> Any:
    """A JSON-able copy of a request or response: SDK models, dataclasses, objects."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_jsonable(v) for v in obj]
    dump = getattr(obj, "model_dump", None)
    if callable(dump):
        try:
            return to_jsonable(dump(mode="json"))
        except TypeError:
            return to_jsonable(dump())
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return to_jsonable(dataclasses.asdict(obj))
    if hasattr(obj, "__dict__"):
        return {k: to_jsonable(v) for k, v in vars(obj).items() if not k.startswith("_")}
    return repr(obj)


def request_hash(kind: str, request: Any) -> str:
    """SHA-256 of a call's kind and request, independent of dict key order."""
    text = json.dumps(
        {"kind": kind, "request": to_jsonable(request)},
        sort_keys=True,
        separators=(",", ":"),
        default=repr,
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class AttrDict(dict):
    """A dict whose keys also read as attributes: ``block.type`` and ``block["type"]``.

    What a replayed response is decoded to when no richer type is known, so
    handler code written against SDK objects keeps working.
    """

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


def attrify(value: Any) -> Any:
    """Decode recorded JSON into AttrDicts (recursively)."""
    if isinstance(value, dict):
        return AttrDict({k: attrify(v) for k, v in value.items()})
    if isinstance(value, list):
        return [attrify(v) for v in value]
    return value


def decode_message(data: Any) -> Any:
    """A recorded Anthropic response back as an ``anthropic.types.Message`` when possible."""
    try:
        from anthropic.types import Message

        return Message.model_validate(data)
    except Exception:  # noqa: BLE001 - no SDK, or a test double's shape
        return attrify(data)


def journal_enabled() -> bool:
    """False when ``FW_CALL_JOURNAL`` is 0/off/false."""
    return os.environ.get("FW_CALL_JOURNAL", "1").strip().lower() not in {"0", "off", "false", "no"}


class CallJournal:
    """The journal of one execution of one step. Callable: ``journal(kind, request, call)``."""

    def __init__(
        self,
        persistence: Any,
        *,
        step_id: str,
        attempt: int = 0,
        workflow_id: str = "",
        facet_name: str = "",
        step_log: Callable[..., None] | None = None,
        enabled: bool = True,
    ) -> None:
        self.persistence = persistence
        self.step_id = step_id
        self.attempt = int(attempt or 0)
        self.workflow_id = workflow_id
        self.facet_name = facet_name
        self.enabled = bool(enabled and step_id)
        self._step_log = step_log
        self._writer = uuid.uuid4().hex
        self._seq = itertools.count()
        self._lock = threading.Lock()
        #: True while a journaled call is in flight, and after one that raised.
        self._call_failed = False
        #: Whether the most recent call was answered from the journal.
        self.last_replayed = False
        self.replayed = 0
        self.recorded = 0
        self.saved_usd = 0.0

    # -- recording and replay ------------------------------------------------

    def __call__(self, kind: str, request: Any, call: Callable[[], Any], **kw: Any) -> Any:
        return self.call(kind, request, call, **kw)

    def call(
        self,
        kind: str,
        request: Any,
        call: Callable[[], Any],
        *,
        encode: Callable[[Any], Any] = to_jsonable,
        decode: Callable[[Any], Any] = attrify,
        usd: Callable[[Any], float] | None = None,
    ) -> Any:
        """Return the recorded answer to this request, or make the call and record it.

        ``kind`` names the call ("model", "tool", ...); ``request`` is everything
        that determines the answer; ``call`` makes it. ``usd`` prices a live
        answer, stored so a replay can report what it saved.
        """
        self.last_replayed = False
        if not self.enabled:
            return call()
        with self._lock:
            seq = next(self._seq)
        h = request_hash(kind, request)
        entry = self._get(seq, h)
        if entry is not None:
            try:
                value = decode(json.loads(entry["response_json"]))
            except Exception as exc:  # noqa: BLE001 - a bad entry is a live call
                logger.warning(
                    "call journal: unreadable entry for %s #%d: %s", self.step_id, seq, exc
                )
            else:
                self._note_replay(kind, seq, entry)
                return value

        self._call_failed = True
        result = call()
        self._call_failed = False

        try:
            text = json.dumps(encode(result), separators=(",", ":"), default=repr)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "call journal: %s #%d of %s not journaled: %s", kind, seq, self.step_id, exc
            )
            return result
        if len(text) > MAX_ENTRY_BYTES:
            self._log(
                f"journal: {kind} call #{seq} not journaled ({len(text):,} bytes > {MAX_ENTRY_BYTES:,})",
                level="warning",
            )
            return result
        price = 0.0
        if usd is not None:
            try:
                price = float(usd(result) or 0.0)
            except Exception:  # noqa: BLE001
                price = 0.0
        stored = self._put(
            {
                "step_id": self.step_id,
                "seq": seq,
                "request_hash": h,
                "kind": kind,
                "attempt": self.attempt,
                "writer": self._writer,
                "workflow_id": self.workflow_id,
                "facet_name": self.facet_name,
                "usd": price,
                "response_json": text,
            }
        )
        self.recorded += 1
        if stored is not None and stored.get("writer") not in (None, self._writer):
            # A concurrent execution of this step recorded the same call first.
            # Continue on ITS answer so the two do not diverge.
            try:
                return decode(json.loads(stored["response_json"]))
            except Exception:  # noqa: BLE001
                return result
        return result

    def create_message(
        self,
        client: Any,
        *,
        record_usage: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        """``client.messages.create(**kwargs)``, journaled; usage is charged on a live call only."""
        model = str(kwargs.get("model", ""))

        def live() -> Any:
            resp = client.messages.create(**kwargs)
            usage = getattr(resp, "usage", None)
            if record_usage is not None and usage is not None:
                try:
                    record_usage(model, usage)
                except Exception:  # noqa: BLE001 - the ledger never fails a call
                    logger.debug("record_usage failed", exc_info=True)
            return resp

        def price(resp: Any) -> float:
            from .cost import price_usage

            usage = getattr(resp, "usage", None)
            return price_usage(model, usage)[0] if usage is not None else 0.0

        return self.call("model", kwargs, live, decode=decode_message, usd=price)

    # -- failure ---------------------------------------------------------------

    def abandon(self) -> int:
        """The handler raised: drop the answers it received, unless a call itself failed.

        Returns how many entries were deleted. Only entries written by this
        attempt or an earlier one go, so a newer execution's are kept.
        """
        if not self.enabled or self._call_failed or not (self.recorded or self.replayed):
            return 0
        try:
            n = int(self.persistence.delete_call_journal([self.step_id], max_attempt=self.attempt))
        except Exception as exc:  # noqa: BLE001
            logger.warning("call journal: could not discard %s: %s", self.step_id, exc)
            return 0
        if n:
            self._log(
                f"journal: discarded {n} recorded call(s): the handler failed after "
                "receiving them, so a retry asks again"
            )
        return n

    # -- store access, never raising into the handler ----------------------------

    def _get(self, seq: int, h: str) -> dict | None:
        try:
            return self.persistence.get_call_journal(self.step_id, seq, h)
        except Exception as exc:  # noqa: BLE001
            logger.warning("call journal read failed for %s: %s", self.step_id, exc)
            return None

    def _put(self, entry: dict) -> dict | None:
        try:
            return self.persistence.put_call_journal(entry)
        except Exception as exc:  # noqa: BLE001
            logger.warning("call journal write failed for %s: %s", self.step_id, exc)
            return None

    def _note_replay(self, kind: str, seq: int, entry: dict) -> None:
        self.last_replayed = True
        self.replayed += 1
        usd = float(entry.get("usd") or 0.0)
        self.saved_usd += usd
        saved = f", saved ${usd:.4f}" if usd else ""
        self._log(
            f"journal: replayed {kind} call #{seq} (recorded by attempt {entry.get('attempt', '?')}{saved})",
            details={"kind": kind, "seq": seq, "usd": usd},
        )

    def _log(self, msg: str, level: str = "info", details: dict | None = None) -> None:
        if self._step_log is None:
            return
        try:
            if details is None:
                self._step_log(msg, level=level)
            else:
                self._step_log(msg, level=level, details=details)
        except Exception:  # noqa: BLE001
            pass


def make_call_journal(
    persistence: Any,
    *,
    step_id: str,
    attempt: int = 0,
    workflow_id: str = "",
    facet_name: str = "",
    step_log: Callable[..., None] | None = None,
) -> CallJournal:
    """Build the ``_journal`` injected into a handler payload."""
    return CallJournal(
        persistence,
        step_id=step_id,
        attempt=attempt,
        workflow_id=workflow_id,
        facet_name=facet_name,
        step_log=step_log,
        enabled=journal_enabled(),
    )


def abandon_journal(payload: Any) -> None:
    """Runner side: a handler raised, so let its journal decide what to keep."""
    journal = payload.get("_journal") if isinstance(payload, dict) else None
    if isinstance(journal, CallJournal):
        try:
            journal.abandon()
        except Exception:  # noqa: BLE001
            logger.debug("abandon_journal failed", exc_info=True)
