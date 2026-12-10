# BUDGET_USD_INVALID — `Budget` needs a positive `usd` literal

## Wrong

```ffl
workflow Summarise(docs: Json) => (out: Json) with Budget(usd = 0) andThen { … }

workflow Summarise(docs: Json) => (out: Json) with Budget(dollars = 5) andThen { … }

workflow Summarise(docs: Json, cap: Double) => (out: Json) with Budget(usd = $.cap) andThen { … }
```

→ `Budget on workflow 'Summarise': usd must be a positive number literal`

## Correct

```ffl
workflow Summarise(docs: Json) => (out: Json) with Budget(usd = 5) andThen { … }
```

## Why

`with Budget(usd = N)` caps what a run may spend on model calls, in US
dollars. When the run's ledger reaches N its remaining tasks are HELD (not
failed) until someone raises the budget (`fw ffl budget RUN --usd N`) or
terminates the run.

A budget the runtime cannot read would leave the run with no ceiling while the
source says it has one, so a malformed budget is an error rather than ignored.
The value is a literal because it is read once, from the workflow the run
started with; to choose a budget per run, submit the run and then set it with
`fw ffl budget`. `0` is not "no budget": omit the mixin for that.

See [run-cost-ledger.md](../../architecture/run-cost-ledger.md).
