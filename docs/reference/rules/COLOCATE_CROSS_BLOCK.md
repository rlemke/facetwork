# COLOCATE_CROSS_BLOCK — a Colocate group lives in one block

## Wrong

```ffl
workflow W(xs: [Long]) => (n: Long) andThen {
    a = demo.A(x = 1) with Colocate(group = "tree")
    b = demo.A(x = 2) with Colocate(group = "tree") after a
    yield W(n = 1)
} andThen foreach v in $.xs {
    c = demo.A(x = $.v) with Colocate(group = "tree")
    d = demo.A(x = 3) with Colocate(group = "tree") after c
    yield W(n = 1)
}
```

## Correct

Give each block's group its own name (`"tree"`, `"per_item"`).

## Why

A group is scoped to one block *instance*: inside a `foreach` every
iteration is its own group, so iterations still spread across the fleet. The
same name in two blocks reads as one group but is two, which is the kind of
mistake that is only noticed when files are missing on the wrong host.

See [ffl-colocate.md](../../architecture/ffl-colocate.md).
