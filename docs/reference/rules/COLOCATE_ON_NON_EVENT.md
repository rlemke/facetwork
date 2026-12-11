# COLOCATE_ON_NON_EVENT — only an event facet can be placed

## Wrong

```ffl
facet Summarise(path: String) => (n: Long)

extract = demo.Extract(region = "fr") with Colocate(group = "tree")
sum = demo.Summarise(path = extract.out) with Colocate(group = "tree")
```

## Correct

```ffl
event facet Summarise(path: String) => (n: Long)
```

or label the event facets inside `Summarise`'s body instead.

## Why

Colocate works by routing a step's *task* to runners that share a scratch
volume. A plain facet or a composed workflow has no task of its own (its
body's steps do), so the label would do nothing and the author would believe
the step was pinned when it was not.

See [ffl-colocate.md](../../architecture/ffl-colocate.md).
