"""Typed handler context injected into every handler payload.

Provides a structured, discoverable interface to the runtime metadata
that runners inject alongside step parameters. Handlers can use either
the typed ``HandlerContext`` (via ``payload["_ctx"]``) or the flat
``payload["_step_log"]`` / ``payload["_task_heartbeat"]`` keys.

Example usage::

    def handle(payload: dict) -> dict:
        ctx = HandlerContext.from_payload(payload)
        ctx.heartbeat(progress_message="Starting work")

        if ctx.is_retry:
            ctx.step_log(f"Retry #{ctx.retry_count}: checking prior work")

        # Long-running stage with its own timeout budget
        with ctx.stage("pbf_scan", timeout_ms=30 * 60_000) as s:
            scan_pbf(..., on_progress=s.heartbeat)
            # May extend mid-stage if input is larger than expected
            s.extend(15 * 60_000)

        return {"result": ...}
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from .cancellation import CancellationToken, HandlerCancelled, never_cancelled
from .errors import PermanentError

__all__ = [
    "CancellationToken",
    "HandlerCancelled",
    "HandlerContext",
    "PermanentError",
    "StageHandle",
]


@dataclass
class StageHandle:
    """Handle yielded by :meth:`HandlerContext.stage` for mid-stage control.

    Callers can extend the stage budget when they discover the input is
    larger than initially estimated, or emit heartbeats with progress.
    """

    ctx: HandlerContext
    name: str
    timeout_ms: int
    started_ms: float = field(default_factory=lambda: time.monotonic() * 1000.0)

    def extend(self, extra_ms: int) -> None:
        """Grow this stage's budget by ``extra_ms`` from now."""
        if extra_ms <= 0:
            return
        remaining = self._elapsed_buffer_ms()
        self.timeout_ms += int(extra_ms)
        self.ctx._set_stage_budget(remaining + int(extra_ms), self.name)
        self.ctx.step_log(
            f"↻ stage {self.name}: +{extra_ms / 1000:.0f}s extension",
        )

    def heartbeat(
        self,
        progress_pct: int | None = None,
        progress_message: str | None = None,
    ) -> None:
        """Emit a heartbeat scoped to this stage."""
        msg = progress_message
        if msg is not None:
            msg = f"{self.name}: {msg}"
        self.ctx.heartbeat(progress_pct=progress_pct, progress_message=msg)

    def _elapsed_buffer_ms(self) -> int:
        """Remaining budget from the original call, in ms."""
        elapsed = int(time.monotonic() * 1000.0 - self.started_ms)
        return max(0, self.timeout_ms - elapsed)


def _token_from_payload(payload: dict) -> CancellationToken:
    """Rebuild the cancellation token from the flat payload keys.

    Runners inject ``_cancellation_check`` — a *callable* returning a reason or
    None — rather than the token object, so the payload keeps its invariant that
    every injected value is plain data or a callable (handlers rely on that to
    serialise payloads). A token object under ``_cancellation`` is still accepted
    for direct in-process construction.
    """
    token = payload.get("_cancellation")
    if isinstance(token, CancellationToken):
        return token
    check = payload.get("_cancellation_check")
    if callable(check):
        return CancellationToken(_check=check)
    return never_cancelled()


def _noop_stage_budget(timeout_ms: int, stage_name: str = "") -> None:
    return None


def _noop_record_usage(model: str, usage: object, *, batch: bool = False) -> dict:
    """Outside a runner there is no run to charge: price the call, record nothing."""
    from .cost import price_usage

    usd, estimated, _ = price_usage(model, usage, batch=batch)
    return {"usd": usd, "estimated": estimated, "run_usd": None, "budget_usd": None, "held": False}


def _noop_fetch_step(ref: object) -> dict:
    raise RuntimeError(
        "fetch_step is not wired on this HandlerContext — the runner did not "
        "inject _fetch_step. Are you running inside a real handler dispatch?"
    )


@dataclass
class HandlerContext:
    """Typed context injected by the runner into every handler dispatch.

    Attributes:
        facet_name: Qualified event facet name (e.g. ``"osm.ops.PostGisImport"``).
        step_id: Durable id of the step this task serves. Stable across retries,
            which is what makes it the right seed for an external engine's run id.
        task_uuid: Unique task identifier.
        retry_count: Number of prior attempts (0 on first execution).
        is_retry: ``True`` when reclaiming a previously-attempted task.
        attempt: This execution's claim number (1 on the first claim, +1 on every
            re-claim, never reset). It is the fencing token: only the execution
            holding the newest attempt can complete the step. 0 means the task was
            claimed by code that predates the counter.
        step_log: Callback to emit a step log visible in the dashboard.
            Signature: ``(message: str, level: str = "info", details: dict | None = None) -> None``
        heartbeat: Callback to signal liveness and avoid timeout reaping.
            Signature: ``(progress_pct: int | None = None, progress_message: str | None = None) -> None``
        metadata: Handler registration metadata dict (from ``HandlerRegistration.metadata``).
        cancellation: Cooperative cancellation token for this execution. Prefer
            the ``is_cancelled`` / ``raise_if_cancelled()`` helpers below.
    """

    facet_name: str = ""
    step_id: str = ""
    task_uuid: str = ""
    retry_count: int = 0
    is_retry: bool = False
    attempt: int = 0
    #: Shared directory of this step's `with Colocate(group = …)` group on this
    #: runner's scratch volume; "" when the step is in no group.
    colocate_dir: str = ""
    step_log: Callable[..., None] = field(default=lambda *a, **kw: None, repr=False)
    heartbeat: Callable[..., None] = field(default=lambda *a, **kw: None, repr=False)
    _set_stage_budget: Callable[[int, str], None] = field(default=_noop_stage_budget, repr=False)
    _fetch_step: Callable[[object], dict] = field(default=_noop_fetch_step, repr=False)
    _record_usage: Callable[..., dict] = field(default=_noop_record_usage, repr=False)
    #: Per-call journal (journal.py); None outside a runner = calls are not journaled.
    _journal: Any = field(default=None, repr=False)
    metadata: dict[str, Any] = field(default_factory=dict)
    cancellation: CancellationToken = field(default_factory=never_cancelled, repr=False)

    @property
    def is_cancelled(self) -> bool:
        """True once this execution's result would no longer be accepted.

        Check it between units of work in a long handler and return early —
        cancellation is cooperative, so a handler that never looks runs until
        the execution timeout. See :mod:`facetwork.runtime.cancellation`.
        """
        return self.cancellation.is_cancelled

    @property
    def cancellation_reason(self) -> str:
        """Why the execution was cancelled, or "" while healthy."""
        return self.cancellation.reason

    def raise_if_cancelled(self) -> None:
        """Abort with ``HandlerCancelled`` if this execution is cancelled.

        The runner treats that as a clean stop, not a failure: the task keeps
        its cancelled state and is not retried.
        """
        self.cancellation.raise_if_cancelled()

    def attempt_path(self, base: str) -> str:
        """``<base>/<step_id>/<attempt>``: a directory no other execution writes.

        The data-side half of the attempt fence. Under at-least-once delivery
        two executions of a step can run at once (a runner the reaper declared
        dead keeps going), and the store only refuses the loser's terminal
        WRITE. Files it wrote to a shared path would still overwrite the
        winner's. Write mutable outputs here and return the path: only the
        winning execution's result reaches the step, so downstream steps read
        the winner's files, and a loser's are left unreferenced for cleanup.

        Do not use it for content-addressed or cache paths that every attempt
        is meant to share; those are idempotent already. Works for local paths
        and for ``s3://`` / ``hdfs://`` URIs alike (plain string join).
        """
        if not self.step_id:
            raise RuntimeError(
                "attempt_path needs the step id, which the runner did not inject "
                "(_step_id). Are you running inside a real handler dispatch?"
            )
        return f"{base.rstrip('/')}/{self.step_id}/{self.attempt}"

    def group_dir(self) -> str:
        """The shared local directory of this step's ``with Colocate`` group.

        Every member of the group runs on a runner that sees this directory, so
        the entry writes here and later members read here. It is per group
        INSTANCE (one per ``foreach`` iteration) and per entry execution: a
        group re-run after its host was lost gets a new directory, so a member
        never reads a half-written tree. Removed once the run completes. See
        docs/architecture/ffl-colocate.md.
        """
        if not self.colocate_dir:
            raise RuntimeError(
                f"{self.facet_name or 'this step'} is not in a Colocate group: add "
                f'`with Colocate(group = "…")` to it and the steps that share its files.'
            )
        return self.colocate_dir

    def record_usage(self, model: str, usage: object, *, batch: bool = False) -> dict:
        """Charge one model call to this run's cost ledger.

        Call it after every API call, with the model name and the response's
        ``usage`` (the SDK object or an equivalent dict)::

            resp = client.messages.create(model=MODEL, ...)
            ctx.record_usage(MODEL, resp.usage)

        Returns ``{usd, estimated, run_usd, budget_usd, held}``. ``held`` True
        means the run has reached its ``with Budget(usd = N)``: the runtime
        has already held the run's remaining tasks; a handler making many calls
        may stop early and return what it has. It never raises: the call was
        made and paid for whether or not the ledger write lands. See
        :mod:`facetwork.runtime.cost`.
        """
        return self._record_usage(model, usage, batch=batch)

    def journaled(self, kind: str, request: Any, call: Callable[[], Any], **kw: Any) -> Any:
        """Make a call at most once per step: a re-run of this step replays its answer.

        ``request`` is everything that determines the answer (JSON-able, or
        an SDK object); ``call`` makes the call. When an earlier execution
        of this step made the same request at the same position, its recorded
        answer is returned and ``call`` is not run. Use it for tool calls and
        any other paid or side-effecting call whose result is JSON-able::

            rows = ctx.journaled("tool", {"name": "search", "q": q}, lambda: search(q))

        A replayed answer comes back decoded from JSON (dicts readable as
        attributes too). Outside a runner it just calls. See
        :mod:`facetwork.runtime.journal`.
        """
        if self._journal is None:
            return call()
        return self._journal.call(kind, request, call, **kw)

    def create_message(self, client: Any, **kwargs: Any) -> Any:
        """``client.messages.create(**kwargs)``, journaled and charged to the run.

        Use it instead of calling the client directly in an agent loop::

            resp = ctx.create_message(client, model=MODEL, max_tokens=4096, messages=msgs)

        A live call is charged to the run's cost ledger (no separate
        ``record_usage``); a call replayed from the journal is not, because it
        was not paid for. A replayed response is an ``anthropic.types.Message``
        when the SDK is installed.
        """
        if self._journal is None:
            resp = client.messages.create(**kwargs)
            usage = getattr(resp, "usage", None)
            if usage is not None:
                self.record_usage(str(kwargs.get("model", "")), usage)
            return resp
        return self._journal.create_message(client, record_usage=self._record_usage, **kwargs)

    def fetch_step(self, ref: object) -> dict:
        """Fetch a referenced step's data by StepReference.

        Returns a read-only snapshot dict::

            {
                "step_id": "...",
                "facet_name": "...",
                "workflow_id": "...",
                "params": {name: value, ...},
                "returns": {name: value, ...},
            }

        Mutating the returned dict has no effect on the referenced step —
        step references are read-only by convention. Accepts either a
        ``StepReference`` instance or its tagged JSON form (the shape
        passed in the handler payload).
        """
        return self._fetch_step(ref)

    @contextmanager
    def stage(
        self,
        name: str,
        *,
        timeout_ms: int,
        progress: str | None = None,
    ) -> Iterator[StageHandle]:
        """Declare a long-running stage with its own timeout budget.

        While the context is active, the runner watchdog will not reap this
        task for inactivity as long as ``timeout_ms`` has not elapsed — even
        if the global execution timeout would otherwise apply. Renews the
        lease to cover the budget so other runners won't reclaim the task.

        Args:
            name: Short, human-readable stage name (e.g. ``"pbf_scan"``).
            timeout_ms: Budget for this stage, in milliseconds.
            progress: Optional initial progress message.
        """
        self._set_stage_budget(int(timeout_ms), name)
        msg = f"{name}: starting" if progress is None else f"{name}: {progress}"
        self.heartbeat(progress_message=msg)
        self.step_log(f"→ stage {name} (budget {timeout_ms / 1000:.0f}s)")
        handle = StageHandle(ctx=self, name=name, timeout_ms=int(timeout_ms))
        t0 = time.monotonic()
        try:
            yield handle
        finally:
            elapsed = time.monotonic() - t0
            self.step_log(f"← stage {name} ({elapsed:.1f}s)")
            # Clear the budget so subsequent idle time is subject to the
            # normal global timeout again.
            self._set_stage_budget(0, "")

    @classmethod
    def from_payload(cls, payload: dict) -> HandlerContext:
        """Extract a HandlerContext from a handler payload dict.

        Works with both the typed ``_ctx`` key and the flat injected keys,
        preferring ``_ctx`` if present.
        """
        ctx = payload.get("_ctx")
        if isinstance(ctx, HandlerContext):
            return ctx
        return cls(
            facet_name=payload.get("_facet_name", ""),
            step_id=payload.get("_step_id", ""),
            task_uuid=payload.get("_task_uuid", ""),
            retry_count=payload.get("_retry_count", 0),
            is_retry=payload.get("_is_retry", False),
            attempt=payload.get("_attempt", 0),
            colocate_dir=payload.get("_colocate_dir", "") or "",
            step_log=payload.get("_step_log", lambda *a, **kw: None),
            heartbeat=payload.get("_task_heartbeat", lambda *a, **kw: None),
            _set_stage_budget=payload.get("_set_stage_budget", _noop_stage_budget),
            _fetch_step=payload.get("_fetch_step", _noop_fetch_step),
            _record_usage=payload.get("_record_usage", _noop_record_usage),
            _journal=payload.get("_journal"),
            metadata=payload.get("_handler_metadata", {}),
            cancellation=_token_from_payload(payload),
        )

    def to_payload_keys(self) -> dict[str, Any]:
        """Return the flat payload keys for backward compatibility."""
        return {
            "_facet_name": self.facet_name,
            "_step_id": self.step_id,
            "_task_uuid": self.task_uuid,
            "_retry_count": self.retry_count,
            "_is_retry": self.is_retry,
            "_attempt": self.attempt,
            "_colocate_dir": self.colocate_dir,
            "_step_log": self.step_log,
            "_task_heartbeat": self.heartbeat,
            "_set_stage_budget": self._set_stage_budget,
            "_fetch_step": self._fetch_step,
            "_record_usage": self._record_usage,
            "_journal": self._journal,
            "_handler_metadata": self.metadata,
            "_cancellation_check": self.cancellation.check,
            "_ctx": self,
        }
