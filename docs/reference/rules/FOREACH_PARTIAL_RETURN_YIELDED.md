# FOREACH_PARTIAL_RETURN_YIELDED — the body may not also yield into the `partial` target

## Wrong

```ffl
workflow BuildAll(counties: Json) => (built: Json, missing: Json)
    andThen foreach c in $.counties partial into missing {
        atlas = BuildCountyAtlas(fips = $.c)
        yield BuildAll(built += atlas.path, missing += atlas.skipped)
    }
```

→ `'missing' is the partial into target of this foreach, so the body may not also yield into it`

## Correct

```ffl
workflow BuildAll(counties: Json) => (built: Json, missing: Json, skipped: Json)
    andThen foreach c in $.counties partial into missing {
        atlas = BuildCountyAtlas(fips = $.c)
        yield BuildAll(built += atlas.path, skipped += atlas.skipped)
    }
```

## Why

The runtime writes NAME itself: a list with one record per failed iteration,
recomputed each time the foreach finishes. Values yielded into the same
return would be mixed into that list, and the result would mean neither
"these iterations failed" nor "these items were skipped". Give each its own
return.
