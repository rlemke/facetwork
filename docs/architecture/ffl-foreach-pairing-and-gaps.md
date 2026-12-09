# FFL: pairing two lists, and fan-outs that finish with gaps

Status: **built** (2026-12-09), except the retry and stats items listed in §6. Item 12 in
[agentic-landscape-2026.md §5](agentic-landscape-2026.md) ("zip and keyed-join
`foreach`, and an explicit missing-item result").

Two gaps, one note, because both are about what a `foreach` iterates over and
what it reports at the end.

## 1. What is missing today

### 1.1 Pairing needs a handler

`foreach` takes ONE list. Pairing two lists, by position or by a key, has no
FFL form, so domains write a handler whose only job is to pair:

- `fwh_pypsa_data` `MirrorPairs` builds (primary, archive) pairs from the
  catalogue so `VerifyMirror` can fan out over them.
- `fwh_osm` `PlanCityPairs` builds city pairs for routing.
- `fwh_census_us` `JoinGeo` joins ACS rows to TIGER geometry inside a handler.

Each one re-decides what happens to an item with no partner, and nothing in
the run shows the answer. Pairing by position also silently misaligns when
one list is a row shorter (the failure `fw.compare` reports as "records
matched by file position").

### 1.2 A fan-out is all-or-nothing

When one iteration errors, the `foreach` waits for the rest and then errors as
a whole (`block_execution.py`, "Foreach block has N errored sub-block(s)").
So a 3,167-county run with one bad county has no result at all, and the
`+=` aggregate of 3,166 good maps is thrown away.

The workarounds, measured across the `fwh_*` repos:

- **Counting failures inside the handler.** 154 return fields named
  `ok`/`failed`/`error`/`status`/`skipped`/`missing`; `euclid`,
  `pds`, `unimatch`, `peloton` and `genomics` return `failed: Long`. The
  failure becomes data, but only inside one handler, and a chunked handler
  hides WHICH items failed.
- **A `catch` on every step in the body** (`save_earth` builds
  `detail = "failed: " ++ $.error`). It works, but it is per step, and
  nothing marks the iteration as missing; it reads as a success with a
  string in it.

Both are the repo's own rule broken by the language: an unmeasured value
should be `None`, never `0.0`, and a gap should be reported, never folded
into the result.

## 2. Proposal A: pairing as built-in facets (no grammar)

```ffl
namespace fw.list {
    /** Pair by position. Lists of different length FAIL the step. */
    event facet Zip(left: Json, right: Json) => (pairs: Json, count: Long)

    /** Pair by key. Every unmatched item is RETURNED, never dropped. */
    event facet Join(
        left: Json, right: Json,
        left_key: String, right_key: String = "",   // "" = same as left_key
        duplicates: String = "fail"                 // "fail" | "all" (every combination)
    ) => (pairs: Json, left_only: Json, right_only: Json, count: Long)
}
```

Each pair is `{"left": …, "right": …}`, so the body reads `$.p.left.url` and
`$.p.right.url`. `left_only`/`right_only` are ordinary returns: the workflow
yields them, fans out over them or fails on them, and the decision is visible
in the FFL rather than buried in a handler.

```ffl
j = fw.list.Join(left = cat.primary, right = cat.archive, left_key = "name")
checked = VerifyEach(pairs = j.pairs)
yield Verify(ok = checked.ok, unpaired = j.left_only)
```

Why facets and not syntax:

- FFL expressions have no function calls, so `foreach a, b in zip(…)`
  would be the first one. Facets compose with everything that already
  exists (`fw_capabilities` finds them, the LSP completes them, the
  validator type-checks their arguments).
- The unmatched items need somewhere to go. As returns they have names; as
  `foreach` syntax they would need new implicit attributes.
- Cost: one extra task (~2.6 s step overhead) per pairing, negligible next to
  the fan-out it feeds.

What syntax would buy and facets do not: compile-time checking that both
sides are lists. Facets get that from the declared `Json` type only loosely.

## 3. Proposal B: `partial` — a fan-out that finishes with gaps

```ffl
children = ListCounties(prefix = $.prefix)
    andThen foreach cty in $.counties limit 8 partial into missing {
        leaf = BuildCountyAtlas(county_key = $.cty)
        yield BuildAtlasFanout(built += leaf.html_path)
    }
```

- `partial into NAME` (contextual keywords, like `limit`): an iteration
  that errors becomes **missing** instead of failing the fan-out. `NAME`
  must be a declared return of the containing facet (validator rule
  `FOREACH_PARTIAL_UNKNOWN_RETURN`, like `YIELD_INVALID_TARGET`), and it
  receives one record per missing iteration, in iteration order:
  `{index, item, step, facet, error}`.
- A missing iteration contributes nothing to `+=`, so `built` holds the
  3,166 that worked. Because aggregates are no longer position-aligned with
  the input, the record carries `index` and `item`.
- **Everything missing is still a failure.** If every iteration errors, the
  step fails as today. Otherwise a run whose data source is down would go
  green with an empty result (the "green is not done" trap).
  `partial max N` tightens this: more than N missing fails the step.
- The step log and `fw maint workflow-stats` count missing iterations, so a
  partial run says so on the run page, not just in its outputs.
- Retry is unchanged: an iteration only becomes missing after its tasks
  exhaust their retries, exactly when it would have failed the fan-out today.
- Dashboard **Retry All Errors** retries the missing iterations, and on
  success they leave `missing`. (A re-run must recompute `missing`, not
  append to it.)

What it deliberately does not do: no "skip silently" form. A gap is always
written somewhere the workflow names.

## 4. Decisions (2026-12-09)

All four went the proposed way:

1. Pairing is built-in facets (`fw.list.Zip` / `Join`), not `foreach` syntax.
2. `Zip` of lists with different lengths fails the step.
3. The gaps go to `partial into NAME`, a declared return the validator checks.
4. Every iteration missing still fails the step; `max N` tightens it.

## 5. Build order once decided

1. `fw.list` facets + handlers + canonical example (independent, small).
2. `partial`: grammar + AST + emitter round-trip, validator rule + rule doc,
   runtime in `_continue_foreach` (both the capped and uncapped paths), `+=`
   skipping missing iterations, step-log + workflow-stats counts.
3. Convert one real fan-out (county-atlas or pypsa-data's `MirrorPairs`) and
   run it with one item forced to fail.

## 6. As built

**`fw.list`** (`facetwork/ffl/list.ffl`, `facetwork/handlers/list_handlers.py`,
example `21-builtin-list-facets.ffl`). Pure handlers; every refusal is a
`PermanentError`, so a bad input dead-letters at once instead of using the
retry budget on an answer that will not change. Choices beyond §2:

- `Join` keys compare EXACTLY, including type: `"06001"` does not match
  `6001`, and `true` does not match `1`. Coercing would silently strip the
  leading zeros of FIPS codes, which is the failure this facet exists to make
  visible.
- An item without the key fails the step, naming its side and position. It is
  a schema problem, not an unmatched item.
- A dotted key (`"props.geoid"`) reads a nested field. A key whose value is an
  object or a list fails.
- Order: pairs follow `left` (with `duplicates = "all"`, each left item's
  matches in `right` order); `left_only` and `right_only` keep their own
  list's order.

**`partial`**:

- *Grammar.* The modifiers after the iterable are one flat run of words
  (`foreach_word*`) that the transformer reads as `limit N`, `partial into
  NAME` and `max N`, each at most once, in either order. Separate rules are
  not LALR: `limit x` and `partial into …` both start IDENT IDENT, and a bare
  IDENT is a complete step reference. All four words stay usable as names.
  A malformed clause is a `ParseError` with line and column; this change also
  stopped transformer errors (the `limit` one included) from escaping as a raw
  lark `VisitError`.
- *Emitter.* `"partial": {"into", "facet", "max"?}`. `facet` is the
  declaration whose body holds the foreach, because a step-body foreach
  (`s = F() andThen foreach …`) belongs to step `s` at run time while NAME
  is a return of the facet around it. Absent when there is no `partial`, so
  existing compiled ASTs are unchanged.
- *Validator.* `FOREACH_PARTIAL_UNKNOWN_RETURN`, `FOREACH_PARTIAL_RETURN_YIELDED`
  (the body may not also yield into NAME), `FOREACH_PARTIAL_MAX_NOT_INTEGER`; a
  `max` reference is checked like any other reference.
- *Runtime.* `_continue_foreach` (both the capped and uncapped paths reach the
  same terminal check) decides when every iteration is terminal: fail if all
  failed or more than `max`, otherwise stash `{into, facet, records}` on the
  block step and complete. Statement capture assigns the records to NAME on the
  step running `facet`, routed by name like a yield, so a CALLED facet's own
  `partial` stays with it. The records are assigned, never merged, and
  written on every completion, empty included, so NAME is always set.
  `StatementBlocksContinue` no longer counts an errored iteration whose
  foreach block COMPLETED: that block already judged it. Without `partial` a
  foreach never completes with an errored iteration, so nothing else changes.
- *Finishing the run.* Found in the first live test: the run stayed `running`
  with every step terminal, because the runner's all-tasks-terminal guard did
  not count `dead_letter` as terminal (the periodic finalisation pass did, so
  it would have finished after ~15 min). A run that completes with a
  dead-lettered task is new with `partial` (before, only `catch` produced
  one). Fixed by counting dead letters as terminal, and by finishing the run
  after a dead-lettered task is saved, since the workflow can complete before
  that save lands.
- *Visibility.* The foreach block gets a WARNING step-log entry ("finished with
  N of M iteration(s) missing …") and the runner logs the same with the block
  and workflow ids. The failed steps stay errored, so the run page shows them.
- Tests: `tests/handlers/test_list_handlers.py` (12),
  `tests/test_foreach_partial_syntax.py` (17), `tests/runtime/test_foreach_partial.py`
  (11: records and aggregate, none missing, empty collection, all missing,
  `max` both ways, without `partial`, the step log, the step-body form, a
  called facet's records, Re-run From Here).

**Not built**, contrary to §3:

- **Retry / Retry All Errors.** A run with gaps is COMPLETE, and Retry, Retry
  All Errors and Reset Block reset only *errored* ancestors. So they re-run a
  missing iteration, but the completed foreach block is never re-evaluated and
  `missing` and the `+=` aggregate keep their old values. **Re-run From Here
  on the failed step does work**: it resets every terminal ancestor, so the
  foreach finishes again, `missing` is recomputed and the aggregate rebuilt
  (tested). An agent does the same through the `fw_rerun_step` MCP tool,
  which calls the dashboard's implementation (`facetwork/runtime/rerun.py`). Making it work needed one capture fix, which applies to any
  fan-out: a `+=` aggregate is now REBUILT from all the yields on each
  capture instead of appended to, and iteration sub-blocks are merged after
  the top-level blocks. Before that, re-running one step of a completed
  `+=` fan-out turned `[a, c]` into `[a, c, a, c, b]`.
- **`fw maint workflow-stats`** (added 2026-12-09) prints `missing iterations
  N — accepted by foreach partial into 'NAME' (index …)` and the same under
  `missing_iterations` in `--json`. Their failed tasks still count in `err`.
- **Dead letters** (added 2026-12-09). A missing iteration's task exhausted its
  retries, so it is a dead letter. `fw maint dead-letters` now lists it under
  *accepted gaps* and never fails on it, so a partial run no longer trips
  `fw svc selfcheck` a day later. Classification is DERIVED, not stamped
  (`dead_letters.is_accepted_gap`): walk up from the task's step, and it is a
  gap when an ERRORED iteration sits directly under a COMPLETED foreach block
  that has records. So Re-run From Here un-accepts it until the block
  completes again, and a dead letter inside an iteration that completed anyway
  (a `catch`) is not one. `--retry` and `--drop` still reach it; the
  report reminds you that only Re-run From Here updates the result.
- **A real fan-out converted** (§5 step 3): not yet. The runtime tests drive
  real FFL through the evaluator with chosen iterations failed; no runner or
  fleet run has exercised it.
