# Run cost ledger and `with Budget(usd = N)`

Item 9 of [agentic-landscape-2026.md](agentic-landscape-2026.md) §5, built
2026-12-09. Code: `facetwork/runtime/cost.py`; example:
[`23-run-budget.ffl`](../../examples/canonical/23-run-budget.ffl).

## 1. The problem

A wide `foreach` over a step that calls a model had no ceiling. Token usage was
counted only inside `LLMHandler` / `ClaudeAgentRunner` objects, per process, and
thrown away; nothing added up what a RUN cost, and nothing could stop one. The
first accidental 3,000-way LLM fan-out would have found out the price
afterwards.

## 2. What it does

- **A ledger per run.** A handler reports each model call:

  ```python
  resp = client.messages.create(model=MODEL, ...)
  ctx.record_usage(MODEL, resp.usage)        # or payload["_record_usage"](...)
  ```

  All three runners (RegistryRunner, AgentPoller, RunnerService) inject the
  callback. `LLMHandler` reports on its own. The call is priced and added with
  ONE atomic `$inc` to a document in the new `run_costs` collection, keyed by
  runner id: total USD, calls, input/output/cache-read/cache-write tokens, and
  the same per model. Concurrent tasks of one run on different hosts cannot lose
  each other's spend.
- **A budget per run.** `workflow W(…) with Budget(usd = 5)`. Read from the
  workflow AST the run snapshotted at start, so it cannot drift. An operator
  override (`fw ffl budget RUN --usd N`, `0` = no limit) lives in the ledger
  and wins.
- **Pause, not fail** (decided 2026-12-09). When spend reaches the budget the
  ledger is marked `held` and every PENDING handler task of the run gets
  `budget_hold: true`. Every claim query skips held tasks, and a task the run
  creates later is written held (checked at commit). Running tasks finish.
  Raising the budget releases them; terminating the run ends it.
- **`fw ffl budget`** lists runs by spend (held first), shows one run by model,
  and sets a budget. `--check` is a `fw svc selfcheck` leg: exit 1 when a run
  has been held more than 24 h. A hold nobody sees is a run that silently never
  finishes, which is the failure the approval inbox also guards against.

## 3. Decisions (2026-12-09)

| Question | Decision |
|---|---|
| On exceed | **Pause**: hold the run's pending tasks until raised or terminated |
| Coverage | **Core only**: runtime, the three runners, `LLMHandler`, `ClaudeAgentRunner` (prices its totals into `token_usage["usd"]`). `fwh_anthropic` / `fwh_airisk` adopt `ctx.record_usage` in a follow-up |
| Unknown model | **Highest known rate**, flagged `estimated` (ledger `estimated_usd`), so a new model name cannot bypass a budget |
| Model tier on the facet | **Deferred** to the domain adoption |

## 4. Choices worth knowing

- **Separate collection, not the runner document.** `save_runner` replaces the
  whole runner document, so a counter there would be overwritten by any writer
  holding an older copy. `run_costs` is new, so no older image can disagree
  about its index (an index change on an existing collection once took the
  fleet down, because older images validate indexes at startup).
- **Spend is what was paid.** Delivery is at-least-once; a task that runs twice
  records twice. The ledger answers "what did this run cost", and a duplicate
  execution was paid for.
- **Overshoot is bounded by what is in flight, not by one call.** The hold
  stops new tasks. A handler making many calls can stop early itself:
  `record_usage` returns `held: true` once the run is held.
- **Protocol tasks are never held** (`fw:`, `_fw_`): a resume only lands work
  already paid for, and holding it would strand a finished step.
- **Never raises into the handler.** A ledger write that fails is logged; the
  model call was made and paid for either way.
- **Validator.** `BUDGET_USD_INVALID` (not a positive literal, or an unknown
  argument) and `BUDGET_NOT_ON_WORKFLOW` (a facet would silently ignore it).
  `Budget` joins `Timeout`/`Requires`/`Placement` as a runtime-read mixin.

## 5. Prices

Anthropic first-party rates per million tokens as of 2026-11-03, in
`cost.PRICES`. Cache reads default to 0.1x input and 5-minute cache writes to
1.25x input where a model lists no rate; 1-hour writes are 2x input; fast mode
(`usage.speed == "fast"`) 2x; `batch=True` 0.5x. Server-side web searches
(`usage.server_tool_use.web_search_requests`) are a flat $10 per 1,000 on top
of tokens, not scaled by fast mode or batch, and counted in the ledger as
`web_search_requests`; web fetch has no fee beyond tokens. Bedrock/Vertex prices differ
and are not modelled. Extend or override with `FW_PRICING_FILE` (JSON, same
shape). ⚠️ Haiku 5.5's higher rate above 100K-token prompts is not modelled.

## 6. Not built

- Domain adoption, `fwh_anthropic`: until it calls `ctx.record_usage`, its
  spend is not in any ledger and a budget cannot see it. `fwh_airisk` reports
  every turn of its weekly search (2026-12-11).
- Dashboard: the run page does not show spend or a held state yet; use
  `fw ffl budget`.
- Model tier on the facet.
- Live run on a runner: covered by tests on MemoryStore and MongoStore
  (mongomock), including the claim filter and the commit-time hold; no fleet
  image carries it yet.

Tests: `tests/runtime/test_cost_ledger.py` (22).
