# COLOCATE_NO_ENTRY — a Colocate group needs one first step

## Wrong

```ffl
a = demo.Build(part = "a") with Colocate(group = "work")
b = demo.Build(part = "b") with Colocate(group = "work")
```

→ `Colocate group 'work' needs one first step that every other member depends on …; 'a', 'b' depend on no other member.`

## Correct

```ffl
a = demo.Build(part = "a") with Colocate(group = "work")
b = demo.Build(part = "b") with Colocate(group = "work") after a
```

## Why

The runtime places the group's first step (its *entry*) anywhere it fits,
then pins every other member to the scratch volume of the runner that ran the
entry. That only works if every other member runs after the entry, by a
reference, an `after`, or a chain of either through other steps. Two members
that could start at the same time could start on different hosts, and nothing
would say which one fixes the place.

See [ffl-colocate.md](../../architecture/ffl-colocate.md).
