# COLOCATE_SINGLE_MEMBER — a Colocate group needs at least two steps

## Wrong

```ffl
extract = osm.planet.ExtractRegions(regions = polys.regions) with Colocate(group = "tree")
pub = osm.planet.PublishExtracts(out = extract.out) with Colocate(group = "tre")
```

→ `Colocate group 'tree' has only one step ('extract'), so it pins nothing.`

## Correct

```ffl
extract = osm.planet.ExtractRegions(regions = polys.regions) with Colocate(group = "tree")
pub = osm.planet.PublishExtracts(out = extract.out) with Colocate(group = "tree")
```

## Why

A group says "these steps run where each other's files are". With one member
there is nothing to keep together, so a lone label is almost always a typo in
the other member's group name, which would leave that member unpinned: exactly
the cross-host hand-off the label was written to prevent.

See [ffl-colocate.md](../../architecture/ffl-colocate.md).
