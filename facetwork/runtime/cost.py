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

"""Per-run cost ledger and `with Budget(usd = N)`.

A wide `foreach` over a step that calls a model had no ceiling: the first
accidental 3,000-way LLM fan-out would find out the price afterwards. This
module gives every run a ledger and an optional budget.

* **Recording.** A handler reports each model call with
  ``ctx.record_usage(model, response.usage)`` (or the flat payload key
  ``_record_usage``). The runtime prices it from the table below and adds it
  to the run's ledger: one document per run in the ``run_costs`` collection,
  updated with an atomic increment, so concurrent tasks on different hosts
  cannot lose each other's spend. ``LLMHandler`` reports automatically.
* **Budget.** ``workflow W(…) with Budget(usd = 5)`` caps the run. It is read
  from the workflow AST the run snapshotted at start, so it cannot drift; an
  operator override (``fw ffl budget RUN --usd N``) is stored in the ledger.
* **Pause, not fail.** When spend reaches the budget the run is HELD: every
  pending handler task of the run is marked ``budget_hold`` and no runner
  claims it, and tasks the run creates later are held as they are written.
  Tasks already running finish (their spend still counts, so a run can end
  above its budget by what was in flight). Nothing is lost: raising the budget
  releases the tasks, terminating the run ends it. Protocol tasks (``fw:``,
  ``_fw_``) are never held, so a step whose task already finished still
  lands.
* **Spend is what was PAID.** Delivery is at-least-once, so a task that runs
  twice records twice. That is deliberate: the ledger answers "what did this
  run cost", and a duplicate execution was paid for.
* **Unknown models are charged, not skipped.** A model missing from the table is
  priced at the most expensive rate in it and flagged ``estimated``: a budget
  that a new model name could bypass would not be a budget.

Prices are Anthropic first-party API rates per million tokens (as of
2026-11-03). Override or extend them with a JSON file at ``FW_PRICING_FILE``
of the same shape as :data:`PRICES`.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

#: USD per million tokens. ``cache_read`` defaults to 0.1x input and
#: ``cache_write`` (5-minute TTL) to 1.25x input where not listed.
PRICES: dict[str, dict[str, float]] = {
    "claude-fable-5-2": {"input": 8.00, "output": 40.00, "cache_read": 0.20},
    "claude-mythos-5-2": {"input": 8.00, "output": 40.00, "cache_read": 0.20},
    "claude-fable-5-1": {"input": 10.00, "output": 50.00},
    "claude-mythos-5-1": {"input": 10.00, "output": 50.00},
    "claude-fable-5": {"input": 10.00, "output": 50.00},
    "claude-opus-5-5": {"input": 4.00, "output": 20.00, "cache_read": 0.20},
    "claude-opus-5": {"input": 5.00, "output": 25.00},
    "claude-opus-4-8": {"input": 5.00, "output": 25.00},
    "claude-opus-4-7": {"input": 5.00, "output": 25.00},
    "claude-opus-4-6": {"input": 5.00, "output": 25.00},
    "claude-sonnet-5-5": {"input": 2.00, "output": 10.00, "cache_read": 0.10},
    "claude-sonnet-5": {"input": 2.00, "output": 10.00},
    "claude-sonnet-4-6": {"input": 3.00, "output": 15.00},
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50},
    "claude-haiku-4-5": {"input": 1.00, "output": 5.00},
}

#: Fast mode multiplies the rate (Opus 5.5: $8/$40, i.e. 2x).
FAST_MULTIPLIER = 2.0
#: Message Batches are billed at half price.
BATCH_MULTIPLIER = 0.5
#: 1-hour cache writes cost 2x input (5-minute writes 1.25x).
CACHE_WRITE_1H_MULTIPLIER = 2.0
#: The server-side web search tool: $10 per 1,000 searches, on top of the
#: tokens its results add. A flat fee, so fast mode and batch do not scale it.
#: Web fetch has no fee beyond tokens.
WEB_SEARCH_USD_PER_REQUEST = 0.01

#: Task names never held by a budget: protocol work that only lands results.
_UNHELD_PREFIXES = ("fw:", "_fw_", "afl:")

_DATE_SUFFIX = re.compile(r"(-\d{8}|@\d{8})$")
_PROVIDER_PREFIX = re.compile(r"^(?:[a-z]+\.)?anthropic\.")


def is_holdable(task_name: str) -> bool:
    """Whether a budget may hold this task (protocol tasks are never held)."""
    return not str(task_name or "").startswith(_UNHELD_PREFIXES)


def _load_prices() -> dict[str, dict[str, float]]:
    prices = {k: dict(v) for k, v in PRICES.items()}
    path = os.environ.get("FW_PRICING_FILE")
    if path:
        try:
            with open(path) as fh:
                extra = json.load(fh)
            for model, rates in (extra or {}).items():
                prices[str(model)] = {k: float(v) for k, v in dict(rates).items()}
        except Exception as exc:  # noqa: BLE001
            # A broken override must not silently zero every price: keep the
            # built-in table and say so.
            logger.warning("FW_PRICING_FILE %s unreadable (%s); using built-in prices", path, exc)
    return prices


def normalize_model(model: str) -> str:
    """``us.anthropic.claude-opus-5-5`` / ``claude-x-20250514`` -> table key."""
    m = str(model or "").strip().lower()
    m = _PROVIDER_PREFIX.sub("", m)
    m = _DATE_SUFFIX.sub("", m)
    return m


def _usage_field(usage: Any, name: str) -> int:
    if usage is None:
        return 0
    v = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def usage_tokens(usage: Any) -> dict[str, int]:
    """Token counts from an SDK ``usage`` object or an equivalent dict.

    Reads the API's own field names (``input_tokens``, ``output_tokens``,
    ``cache_read_input_tokens``, ``cache_creation_input_tokens``, and the
    per-TTL split under ``cache_creation`` when present), and the count of
    server-side web searches under ``server_tool_use``, which is billed per
    search rather than per token.
    """
    write_total = _usage_field(usage, "cache_creation_input_tokens")
    split = (
        usage.get("cache_creation")
        if isinstance(usage, dict)
        else getattr(usage, "cache_creation", None)
    )
    write_1h = _usage_field(split, "ephemeral_1h_input_tokens") if split is not None else 0
    server = (
        usage.get("server_tool_use")
        if isinstance(usage, dict)
        else getattr(usage, "server_tool_use", None)
    )
    return {
        "input_tokens": _usage_field(usage, "input_tokens"),
        "output_tokens": _usage_field(usage, "output_tokens"),
        "cache_read_tokens": _usage_field(usage, "cache_read_input_tokens"),
        "cache_write_tokens": max(0, write_total - write_1h),
        "cache_write_1h_tokens": write_1h,
        "web_search_requests": _usage_field(server, "web_search_requests"),
    }


def price_usage(
    model: str,
    usage: Any,
    *,
    batch: bool = False,
    prices: dict[str, dict[str, float]] | None = None,
) -> tuple[float, bool, dict[str, int]]:
    """Price one call: ``(usd, estimated, tokens)``.

    ``estimated`` is True when the model is not in the table; it is then
    priced at the most expensive rate in it (see the module docstring).
    """
    table = prices if prices is not None else _load_prices()
    tokens = usage_tokens(usage)
    key = normalize_model(model)
    rates = table.get(key)
    estimated = rates is None
    if rates is None:
        rates = max(table.values(), key=lambda r: (r.get("output", 0), r.get("input", 0)))
    rin = float(rates.get("input", 0.0))
    rout = float(rates.get("output", 0.0))
    rread = float(rates.get("cache_read", rin * 0.1))
    rwrite = float(rates.get("cache_write", rin * 1.25))
    usd = (
        tokens["input_tokens"] * rin
        + tokens["output_tokens"] * rout
        + tokens["cache_read_tokens"] * rread
        + tokens["cache_write_tokens"] * rwrite
        + tokens["cache_write_1h_tokens"] * rin * CACHE_WRITE_1H_MULTIPLIER
    ) / 1_000_000
    speed = usage.get("speed") if isinstance(usage, dict) else getattr(usage, "speed", None)
    if str(speed or "") == "fast":
        usd *= FAST_MULTIPLIER
    if batch:
        usd *= BATCH_MULTIPLIER
    usd += tokens["web_search_requests"] * WEB_SEARCH_USD_PER_REQUEST
    return usd, estimated, tokens


def budget_from_ast(workflow_ast: dict | None) -> float | None:
    """``with Budget(usd = N)`` on the workflow declaration, or None."""
    for mixin in (workflow_ast or {}).get("mixins") or []:
        target = mixin.get("target", "") if isinstance(mixin, dict) else ""
        if target != "Budget" and not target.endswith(".Budget"):
            continue
        for arg in mixin.get("args") or []:
            if arg.get("name") != "usd":
                continue
            raw = arg.get("value")
            if isinstance(raw, dict):
                raw = raw.get("value")
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
                return float(raw)
    return None


def effective_budget(ledger: dict | None, workflow_ast: dict | None) -> float | None:
    """The operator override if one was set, else the workflow's own Budget."""
    if ledger and ledger.get("budget_usd") is not None:
        value = float(ledger["budget_usd"])
        return value if value > 0 else None
    return budget_from_ast(workflow_ast)


def make_record_usage(
    persistence: Any,
    *,
    runner_id: str,
    workflow_id: str,
    step_id: str = "",
    facet_name: str = "",
    step_log: Callable[..., None] | None = None,
) -> Callable[..., dict]:
    """Build the ``_record_usage`` callback injected into a handler payload.

    ``record_usage(model, usage, *, batch=False) -> dict`` returns
    ``{usd, estimated, run_usd, budget_usd, held}``. It never raises into the
    handler: a ledger outage must not fail work that already succeeded (the
    model call was made and paid for either way), so failures are logged.
    """
    budget_cache: dict[str, Any] = {}

    def _workflow_ast() -> dict | None:
        if "ast" not in budget_cache:
            try:
                runner = persistence.get_runner(runner_id) if runner_id else None
            except Exception:  # noqa: BLE001
                runner = None
            budget_cache["ast"] = getattr(runner, "workflow_ast", None)
        return budget_cache["ast"]

    def record_usage(model: str, usage: Any, *, batch: bool = False) -> dict:
        usd, estimated, tokens = price_usage(model, usage, batch=batch)
        out = {
            "usd": usd,
            "estimated": estimated,
            "run_usd": None,
            "budget_usd": None,
            "held": False,
        }
        if not runner_id:
            return out
        try:
            ledger = persistence.record_run_usage(
                runner_id,
                workflow_id,
                model=normalize_model(model) or "unknown",
                usd=usd,
                tokens=tokens,
                estimated=estimated,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "cost ledger write failed for %s (runner=%s step=%s): %s",
                facet_name,
                runner_id,
                step_id,
                exc,
            )
            return out
        run_usd = float(ledger.get("usd") or 0.0)
        budget = effective_budget(ledger, _workflow_ast())
        out.update(run_usd=run_usd, budget_usd=budget, held=bool(ledger.get("held")))
        if step_log is not None:
            try:
                step_log(
                    f"usage: {normalize_model(model)} in={tokens['input_tokens']} "
                    f"out={tokens['output_tokens']} cache_read={tokens['cache_read_tokens']} "
                    f"cache_write={tokens['cache_write_tokens'] + tokens['cache_write_1h_tokens']} "
                    f"${usd:.4f}{' (estimated: model not in price table)' if estimated else ''}; "
                    f"run ${run_usd:.4f}" + (f" of ${budget:.2f}" if budget else ""),
                    details={"usd": usd, "run_usd": run_usd, "model": model, **tokens},
                )
            except Exception:  # noqa: BLE001
                pass
        if budget is not None and run_usd >= budget and not ledger.get("held"):
            try:
                n = hold_run(persistence, runner_id, run_usd=run_usd, budget_usd=budget)
            except Exception as exc:  # noqa: BLE001
                logger.warning("could not hold run %s over budget: %s", runner_id, exc)
            else:
                out["held"] = True
                msg = (
                    f"budget reached: run spent ${run_usd:.4f} of ${budget:.2f}; "
                    f"held {n} pending task(s). Raise it with "
                    f"'fw ffl budget {runner_id} --usd N' or terminate the run."
                )
                logger.warning("%s (facet=%s workflow_id=%s)", msg, facet_name, workflow_id)
                if step_log is not None:
                    try:
                        step_log(msg, level="warning")
                    except Exception:  # noqa: BLE001
                        pass
        return out

    return record_usage


def hold_run(persistence: Any, runner_id: str, *, run_usd: float, budget_usd: float) -> int:
    """Mark a run held and hold its pending handler tasks. Returns how many."""
    persistence.set_run_budget_state(runner_id, held=True, held_at_usd=run_usd)
    return int(persistence.set_run_tasks_held(runner_id, True))


def set_budget(persistence: Any, runner_id: str, usd: float) -> dict:
    """Operator override of a run's budget; ``usd = 0`` means no limit.

    Releases the run when its spend is now below the budget (or there is no
    budget), holds it when the new budget is already spent. Returns
    ``{run_usd, budget_usd, held, released, newly_held}``.
    """
    persistence.set_run_budget_state(runner_id, budget_usd=float(usd))
    ledger = persistence.get_run_cost(runner_id) or {}
    runner = persistence.get_runner(runner_id)
    budget = effective_budget(ledger, getattr(runner, "workflow_ast", None))
    run_usd = float(ledger.get("usd") or 0.0)
    released = newly_held = 0
    if budget is None or run_usd < budget:
        if ledger.get("held"):
            persistence.set_run_budget_state(runner_id, held=False)
            released = int(persistence.set_run_tasks_held(runner_id, False))
        held = False
    else:
        if not ledger.get("held"):
            newly_held = hold_run(persistence, runner_id, run_usd=run_usd, budget_usd=budget)
        held = True
    return {
        "run_usd": run_usd,
        "budget_usd": budget,
        "held": held,
        "released": released,
        "newly_held": newly_held,
    }
