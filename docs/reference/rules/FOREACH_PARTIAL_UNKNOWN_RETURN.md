# FOREACH_PARTIAL_UNKNOWN_RETURN — `partial into NAME` must name a declared return

## Wrong

```ffl
workflow BuildAll(counties: Json) => (built: Json)
    andThen foreach c in $.counties partial into missing {
        atlas = BuildCountyAtlas(fips = $.c)
        yield BuildAll(built += atlas.path)
    }
```

→ `partial into missing: 'missing' is not a return of 'BuildAll'`

## Correct

```ffl
workflow BuildAll(counties: Json) => (built: Json, missing: Json)
    andThen foreach c in $.counties partial into missing {
        atlas = BuildCountyAtlas(fips = $.c)
        yield BuildAll(built += atlas.path)
    }
```

## Why

`partial` lets a fan-out finish when some iterations fail, and the price is
that every failure is written somewhere the workflow names: one record per
failed iteration, `{index, item, step, facet, error}`, in iteration order.
NAME is that place, so it has to exist.

There is deliberately no form that skips failed iterations silently. A gap
nobody can see reads as a complete result.

NAME is a return of the facet whose body holds the foreach. That includes a
step-body foreach (`s = F() andThen foreach … partial into NAME`): NAME
belongs to the facet around `s`, not to `F`.

See [ffl-foreach-pairing-and-gaps.md](../../architecture/ffl-foreach-pairing-and-gaps.md).
