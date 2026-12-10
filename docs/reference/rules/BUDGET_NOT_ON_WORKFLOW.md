# BUDGET_NOT_ON_WORKFLOW — `Budget` belongs on a workflow

## Wrong

```ffl
event facet Ask(q: String) => (a: String) with Budget(usd = 1)
```

→ `'with Budget' on 'Ask' has no effect: a budget caps a RUN, so it belongs on the workflow declaration.`

## Correct

```ffl
event facet Ask(q: String) => (a: String)

workflow AskAll(qs: Json) => (answers: Json) with Budget(usd = 1)
    andThen foreach q in $.qs {
        a = Ask(q = $.q)
        yield AskAll(answers += a.a)
    }
```

## Why

A budget caps the spend of a whole run: every model call its tasks report is
added to one ledger, and the run is held when the ledger reaches the budget.
The runtime reads it from the workflow the run started, so on a facet or an
event facet it would be silently ignored. A per-step ceiling is a different
thing; an LLM handler can stop itself early when `ctx.record_usage(...)`
returns `held: true`.

See [run-cost-ledger.md](../../architecture/run-cost-ledger.md).
