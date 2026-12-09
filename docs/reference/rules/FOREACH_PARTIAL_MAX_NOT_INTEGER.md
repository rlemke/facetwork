# FOREACH_PARTIAL_MAX_NOT_INTEGER — `partial … max N` must be an integer

## Wrong

```ffl
andThen foreach c in $.counties partial into missing max "10" { … }
```

→ `partial … max must be an integer literal, got string`

## Correct

```ffl
// At most 10 iterations may fail; an 11th fails the step.
andThen foreach c in $.counties partial into missing max 10 { … }

// Or let the caller decide.
facet BuildAll(counties: Json, tolerate: Int = 10) => (built: Json, missing: Json)
    andThen foreach c in $.counties partial into missing max $.tolerate { … }
```

## Why

`max N` is how many failed iterations the author accepts before the fan-out
fails after all. Without it, a `partial` foreach fails only when EVERY
iteration fails, which still keeps a dead data source from producing a green
run with an empty result, but lets 3,000 of 3,167 failures through.

`max 0` is allowed and means "record nothing, fail on the first error", the
same as no `partial` at all. A reference is checked when the fan-out starts:
a value that is not an integer, or is negative, fails the run rather than
being ignored.
