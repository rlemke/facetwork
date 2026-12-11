# COLOCATE_LABEL_NOT_LITERAL — Colocate takes one string literal

## Wrong

```ffl
workflow W(g: String) => (n: Long) andThen {
    a = demo.Extract(region = "fr") with Colocate(group = $.g)
    b = demo.Publish(out = a.out) with Colocate(name = "tree")
    yield W(n = b.n)
}
```

## Correct

```ffl
a = demo.Extract(region = "fr") with Colocate(group = "tree")
b = demo.Publish(out = a.out) with Colocate(group = "tree")
```

## Why

Which steps belong together is part of the workflow's structure, so the
compiler has to know it: it checks that the group has one entry and computes
the floor the entry must carry for the whole group. A name that only exists at
run time (`$.g`) cannot be checked, and an unknown argument name would be
silently ignored.

See [ffl-colocate.md](../../architecture/ffl-colocate.md).
