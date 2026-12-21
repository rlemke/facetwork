# Execution semantics: what the runtime guarantees, and what your handler must

This states the delivery contract precisely, because "distributed workflow
engine" implies things Facetwork does not do. Every claim here was checked
against the code on 2026-09-03; the reproduction command is given wherever a
number appears.

> **In one line:** task delivery is **at-least-once**. Workflow state is fenced
> by a per-claim **`attempt`** counter, but the data plane (object store) is not
> fenced unless the handler writes under `ctx.attempt_path(...)`. The control
> plane (MongoDB) and the data plane are **separate systems with no transaction
> between them**. Handler idempotency is therefore a requirement, not an
> optimisation.

---

## 1. Delivery is at-least-once

A task can execute more than once. There are four paths, and they are not
equally likely.

### 1.1 Lease expiry — guarded, but only by an ordering invariant

A claimed task carries a lease. If it expires, another runner may claim the task
while the first is still executing it.

That is prevented by making the lease outlast the execution timeout:

```
lease = max(DEFAULT_LEASE_MS, execution_timeout + RECLAIM_GRACE_MS)
      = max(5 min,            15 min          + 1 min)             = 16 min
```

An explicit `FW_LEASE_DURATION_MS` below that floor is **clamped up**, with a
warning, rather than honoured — see `facetwork/runtime/mongo_store/base.py`
(`_lease_ms`). This is a correctness invariant, not a preference: a 5-minute
lease beside a 15-minute execution timeout means the work runs twice, and
"reasonable-looking" settings produced exactly that. The floor is recomputed
from the *current* execution timeout on every call, so raising the timeout for
one domain raises that domain's lease floor too.

The same grace is held above **all three** reclaim paths (lease expiry, the
per-task stuck reap, the default stuck reap) so the owning runner always acts
first on its own wedged task.

### 1.2 The dead-server reaper — the real at-least-once window

`reap_orphaned_tasks()` resets tasks whose claiming server has not pinged within
`FW_REAPER_TIMEOUT_MS` (default 2 min), and marks that server `shutdown`.

⚠️ **"Has not pinged" is not the same as "is not running."** A runner that is
alive but partitioned from MongoDB, or paused, or whose host suspended, stops
pinging while its handler keeps working. The reaper then hands the task to
another runner, and **the first one keeps running and writing**.

**What is fenced (since 2026-10-31).** Every claim increments the task's
`attempt` (pending claim, lease reclaim and script claim alike; it is never
reset). The terminal write that completes a step is accepted only while the
stored `server_id` **and** `attempt` still match the ones this execution claimed
with, and workflow state advances only after that write lands. A superseded
execution's result therefore never reaches the step, even when the **same**
runner re-claimed the task. That happens when a paused runner wakes,
re-registers under its old id and claims the reset task again; `server_id`
alone could not see it. `ctx.is_cancelled` reports the same condition ("a newer
attempt holds it"), so a long handler can stop early.

**What is not fenced.** Writes a handler makes *outside* the task document:
object-store files, PostGIS rows, external APIs. Both executions still perform
them. For files the remedy is `ctx.attempt_path(base)`, which returns
`<base>/<step_id>/<attempt>`. Write mutable outputs there and return the path:
only the winning attempt's return value reaches the step, so downstream steps
read the winner's files, and the loser's are left unreferenced instead of
overwriting them. This is the pattern Durable Functions, Boki and Halfmoon use,
a conditional commit plus a per-step sequence number on the data side
([agentic-landscape-2026.md](../architecture/agentic-landscape-2026.md) §2.8).
Content-addressed and cache paths do not need it, because every attempt writes
the same bytes.

Limits:
- A task claimed by code that predates the counter has `attempt` 0, and is
  fenced by `server_id` alone, as before.
- The polyglot agent libraries do not increment it yet, so tasks they claim stay
  at 0.
- Nothing yet garbage-collects a losing attempt's directory.

This is not hypothetical: a host hibernated for 7.4 h mid-run during a
county-atlas fan-out, and from MongoDB that is indistinguishable from death.

The reaper is what makes the informal fleet work — laptops genuinely do
disappear — so this is a deliberate trade, not an oversight. But it means
**a handler must be safe to run twice concurrently**, not merely twice in
sequence.

### 1.3 Retry after failure

A failed task is retried with backoff up to `max_retries`, then dead-lettered.
A handler that failed *after* performing a side effect will repeat that side
effect on retry.

### 1.4 Deliberate re-drive

`fw maint repair-workflow`, `fw maint dead-letters --retry`, and the dashboard's
Retry / Re-run From Here all re-enqueue work on purpose. These are operator
actions, but they land on the same handler with the same guarantees.

---

## 2. What the platform does guarantee

- **A single claimant at a time, under normal operation.** `claim_task()` is one
  atomic `find_one_and_update`; concurrent runners race and exactly one wins.
  There is no queue lock, no leader, no dispatcher.
- **Claims are capability-filtered.** A runner claims only work it can run,
  across three dimensions: the facet **name** (it has the handler), the script
  **`environment_hash`**, and the resource floor in **`requires`**. Absent means
  unconstrained. See `fw maint unsatisfiable` for the failure mode where nothing
  matches — such a task is never claimed, so it never errors and never
  dead-letters.
- **Ordering follows data.** A step that consumes another's result runs after
  it. Where state flows invisibly (a shared cache, an object store, a scratch
  dir), you must say so with `after`; the compiler cannot see it.
- **Cooperative cancellation.** `ctx.raise_if_cancelled()` / `ctx.is_cancelled`
  let a long handler stop cleanly when the run is terminated, when a watchdog
  already failed the task, or when a reclaim made this execution a zombie. A
  cancelled handler is a clean stop: no retry, no failed step.

---

## 3. What the platform does NOT guarantee

| Not guaranteed | What that means for you |
|---|---|
| Exactly-once execution | Make handlers idempotent. See §4. |
| Fencing of a superseded executor's *data* writes | Its result cannot complete the step (the `attempt` fence, §1.2), but its files, rows and API calls still happen. Write mutable outputs under `ctx.attempt_path(base)`, or use content-addressed paths; never "latest wins". |
| Atomicity across MongoDB and the object store | A task can complete in Mongo after its data write, or die between them. Write data first, then record completion; treat a recorded completion as the only source of truth. |
| Ordering between steps that share only storage | Use `after`. |
| That a task will ever be claimed | A requirement no runner meets strands it silently. `fw maint unsatisfiable`. |
| Cross-run reproducibility of an LLM or external API step | Record the model/version/parameters in the output if you need it. Within ONE step, a re-execution replays the calls it already made when they go through the per-call journal (§4.1). |

---

## 4. Effect classes — declare what your facet does

A facet may declare its effect, which is what tells a reader (and an
LLM composing workflows) whether repeating it is safe:

```
event facet Download(url: String) => (path: String)
    with Effect(kind = "io") with Cost(tier = "moderate")
```

`kind` is one of `pure`, `external`, `io` (`facetwork/capabilities/index.py`).
`fw_capabilities(effect=…, max_cost=…)` filters on it.

**Adoption is currently partial: 610 of 1,226 facets declare an effect.**
Reproduce with:

```bash
grep -rho 'with Effect(' ~/fw_handlers/fwh_*/ --include='*.ffl' facetwork/ffl/*.ffl | wc -l
grep -rhoE '^\s*(event )?facet [A-Za-z]' ~/fw_handlers/fwh_*/ --include='*.ffl' facetwork/ffl/*.ffl | wc -l
```

An undeclared facet is not assumed pure — it is simply unknown, and a composer
has to treat it as the worst case.

### Idempotency by effect class

| Effect | Safe to repeat? | What to do |
|---|---|---|
| `pure` | Yes | Nothing. |
| `io` (read) | Yes | Cache on a content hash, not a timestamp. |
| `io` (write) | Only if the write is addressed by content or `step_id` | Derive the output path from `step_id`; never append to a shared file. |
| `external` (read) | Usually, at a cost | Respect rate limits; a duplicate execution doubles spend. |
| `external` (mutate) | **No** | Derive an idempotency key from `step_id` and let the remote service dedupe. This is what the external-engine adapters do. |

⚠️ **The cases that actually bite** are external API mutations, publishing,
file promotion, database writes, long downloads, and paid LLM calls. A retry of
any of these is a second charge, a second row, or a second published artifact.

### 4.1 Paid and side-effecting calls inside a step: the per-call journal

An agent step makes many calls: model turns, and the tools the model asks for.
When its execution is lost (a runner dies, a rollout drains it, the execution
timeout fires), the task is claimed again and the handler starts over. Without
help, every model call is paid for again, every tool runs again, and the second
conversation can end differently from the first.

Make those calls through the journal (`facetwork/runtime/journal.py`) and a
later execution of the same step gets the recorded answers back instead:

```python
ctx = HandlerContext.from_payload(payload)
resp = ctx.create_message(client, model=MODEL, max_tokens=4096, messages=msgs)
rows = ctx.journaled("tool", {"name": "search", "q": q}, lambda: search(q))
```

`LLMHandler` does both itself. The rules:

| Situation | What the journal does |
|---|---|
| Same request at the same position as an earlier execution of this step | Returns the recorded answer; the call is not made and **not charged** (a step-log line says what was saved) |
| A different request (the prompt changed, a tool returned something new) | Live call, recorded beside the old one. Replay never answers a question that was not asked |
| The execution was lost (reclaim, drain, timeout) | Keeps everything for the next attempt |
| The handler raised **after** receiving its answers | Discards them (attempts up to its own only), so a retry does not replay its way into the same failure |
| A journaled call itself raised (an API error, a tool that failed) | Keeps the answers before it |
| Two executions at once (a runner the reaper declared dead keeps going) | Both pay for a call they both miss, but the first one **recorded** wins and the other continues on that answer |
| Re-run From Here | Clears the journal of every step it resets: that is how you ask for a fresh answer |

Requests are matched by a SHA-256 of the whole request (for a model call, the
full `messages.create` arguments, conversation included). Entries live in the
`call_journal` collection and expire after 30 days; a response over 4 MB is not
journaled. `FW_CALL_JOURNAL=0` turns it off on a runner.

⚠️ What it does NOT do: it does not make a call exactly-once. A call in flight
when the execution died was made and is made again, because nothing recorded
its answer. And it covers only calls routed through it: a handler calling
`client.messages.create` directly is still re-run in full. Anthropic's API has
no idempotency key, so there is no server-side half to add.

---

## 5. Cache and storage boundaries

- Handler caches and outputs live on a backend chosen by `FW_STORAGE` +
  `FW_DATA_ROOT`: `local`, `hdfs://`, or `s3://`.
- **Object stores do not do partial writes.** Handlers stage to a local scratch
  dir and finalize on close, so `FW_OUTPUT_BASE` / `FW_LOCAL_SCRATCH` must stay
  local. A crash mid-stage leaves scratch, not a corrupt object.
- **A cached artifact is reused only when provably current.** The built-in
  `fw.http` facets do this properly: conditional GET (`If-None-Match` → 304), a
  `checksum_url` where the publisher offers one, or a domain-set `max_age_hours`
  — and integrity is checked before reuse. Every fetch writes
  `<dest>.meta.json` with the digest, source URL, validators and `fetched_at`,
  so a derived artifact can detect that its input changed.
- ⚠️ A cache keyed on a **moving target** (`-latest`) freezes silently. One
  domain did exactly that, and another recorded a checksum it never compared.

---

### 5.1 The write concern is checked at start-up

A claim is only as durable as the write that recorded it. Every process that
opens a `MongoStore` (runners, claimer, dashboard, CLI) runs
`facetwork/runtime/mongo_store/write_concern.py` once:

| Topology | Write concern | Result |
|---|---|---|
| any | `w=0` (unacknowledged) | **refused**: a runner cannot know whether its claim landed |
| replica set / sharded | below majority (incl. a server default of `w:1`) | **refused**: a step-down can roll back an acknowledged claim and hand the task to a second runner |
| replica set / sharded | `majority`, or a count at or above majority | ok |
| replica set / sharded | not set and the server default unreadable | warning, **unverified** (never reported as safe) |
| standalone | anything else | warning: no rollback, but a single point of failure. **Refused** when `FW_REQUIRE_REPLICATED` is set |

A custom tag-set concern is treated as below majority, since its meaning cannot
be judged from the client. `fw db check` prints the same verdict. The fleet
evaluated here is a standalone node, so it reports the single point of failure.

## 6. Evaluating this for production

The claims above are about the code, not about scale. What has actually been
run is four machines and ~85 runners. Before depending on this in production,
measure, do not extrapolate:

- MongoDB replica-set failover, write concern, and task leases *during*
  failover.
- Behaviour under a network partition — specifically §1.2, since that is where
  duplicate execution comes from.
- Clock behaviour across hosts (leases and reaping are wall-clock based).
- Claims and completions per second against Mongo CPU, IOPS and lock time.
- How often duplicate execution actually happens under your workload.

See [informal-fleet.md](../operations/informal-fleet.md), which is explicit that
data-centre-scale operation is untested.
