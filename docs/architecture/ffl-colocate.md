# FFL: steps that must run on the same host (`with Colocate`) (design)

Status: **design, not built** (2026-12-11). Item 11 in
[agentic-landscape-2026.md §5](agentic-landscape-2026.md) ("a co-location group
for steps") and open item 1.1 in
[open-items.md](../operations/open-items.md).

## 1. The problem

A step that writes local files and a later step that reads them must run on the
same host, and FFL cannot say so. Between the two steps only a path string flows.
That string means nothing on another host.

### 1.1 What it cost

`osm.planet.ExtractRegions` writes an extract tree under `out`, and
`osm.planet.PublishExtracts` uploads that tree. In September 2026 the publish
step was claimed by a host whose `out` was empty. It uploaded nothing and
reported success, so the US state tier came back **36% refreshed with every step
green**.

Two repairs shipped. Neither one is the fix:

- `bace3c5`: `PublishExtracts` now fails when it publishes none of what it was
  asked for. The run is no longer silent, but it still fails.
- `c74ed50`: `RefreshChain` gives the publish step the same
  `Requires(dataset_planet_gb = 80)` as the extract step. That works only
  because exactly one host advertises that dimension. The commit message says so:
  "This is a pin, not a cure."

### 1.2 Where it is still exposed

Measured in `fwh_osm` `osmplanet.ffl` on 2026-12-11, three workflows still pass
a local tree to an unpinned `PublishExtracts`:

| workflow | why it is exposed |
|---|---|
| `BuildPlanetExtracts` | no `Requires` on either step |
| `BuildAdminExtracts` | no `Requires` on either step |
| `BuildRegionExtracts` | deliberately "runs ANYWHERE"; there is no unique dimension to pin to |

Since `bace3c5` these fail loudly when the publish lands on the wrong host,
instead of passing. They still fail, and how often depends on how many hosts run
the osm handlers.

### 1.3 The workaround everyone uses

The workaround is to merge the steps into one handler. `BuildAdminSet` does
extract and publish in one task "so there's no cross-host local-file handoff".
It works, but the merged steps lose three things:

- **Their own retry.** A failed upload re-runs the extract.
- **Their own timeout and floor.** The task needs the larger of each.
- **Visibility.** The dashboard shows one step where there are two.

Every domain that meets this problem re-merges by hand.

## 2. When NOT to use it

The first answer to "two steps share files" is the **object store**. A step that
writes to `s3://` hands off to any host, and storage is pluggable for exactly
this reason. Use co-location only when the local hand-off IS the point:

- The data is too large or too numerous to round-trip through the store, such as
  a 20 GB extract tree of thousands of files that the next step uploads anyway.
- The second step is itself the upload (`PublishExtracts`). Staging through the
  store would upload the data twice.
- A tool needs a local working directory across steps, such as an osmium tree or
  a GraphHopper graph build.

## 3. The FFL surface

A runtime mixin, the same family as `Requires`, `Placement` and `Budget`. It
needs no grammar change:

```ffl
extract = osm.planet.ExtractRegions(regions = polys.regions, out = $.out)
              with Colocate(group = "tree")
pub = osm.planet.PublishExtracts(out = extract.out, bucket = $.bucket)
              with Colocate(group = "tree")
```

It means: **every step labelled `tree` in this block instance runs on the host
whose scratch volume the first one used.**

### 3.1 Validator rules (each with a `docs/reference/rules/` page)

| rule_id | wrong | why |
|---|---|---|
| `COLOCATE_SINGLE_MEMBER` | a group with one step | it pins nothing; almost always a typo in the label |
| `COLOCATE_CROSS_BLOCK` | members in different blocks | a group is scoped to one block instance, like step references |
| `COLOCATE_NO_ENTRY` | two members that do not depend on a common first member | see §3.2 |
| `COLOCATE_LABEL_NOT_LITERAL` | `group = $.name` | the grouping must be known at compile time |
| `COLOCATE_ON_NON_EVENT` | on a step with no task (a plain facet or a composed workflow) | only a task can be placed |

### 3.2 One entry step

Every member except one must depend on that one: by a reference, transitively, or
by `after`. That member is the group's **entry**. The rule is Quilt's (§2.8 of
the landscape note), and it makes the runtime simple:

- Only the entry is ever claimed with the host still open, so there is no race
  between two members to fix the host.
- Every other member's task is created after the entry completes (it depends on
  it). Its host is therefore already known when the task is written.

Members after the entry may run concurrently with each other. They share the
host, so the claim-time memory and CPU booking that already exists keeps them from
overcommitting it.

### 3.3 Inside a `foreach`

A group belongs to one block **instance**. Inside a `foreach` body each
iteration is its own group: iterations still spread across the fleet, and each
one keeps its own steps together. That is the shape the county tier needs
(extract one county, then publish it).

## 4. Runtime

### 4.1 Pin to a scratch volume, not a hostname

Pinning to the hostname is not enough. Fleet runners set
`hostname: ${FW_FLEET_HOST}`, so `server_name` is the host. But different
runner containers on one host mount different directories: the osm runners mount
`…/osm-scratch:/scratch`, and other roles mount their own volumes or none. Two
containers on the same machine can therefore still miss each other's files.

So the pin is a **scratch identity**:

- At start-up a runner reads `$FW_LOCAL_SCRATCH/.fw-scratch-id`, creating it with
  a random UUID if it is absent.
- It advertises that ID on its server record next to `resources`.
- Containers that bind the same host directory read the same file, so they get
  the same ID. A different bind, a different host or a replaced disk gives a
  different ID.

This pins exactly the property that matters (can this runner see those files),
and it needs no configuration.

### 4.2 Binding and claiming

1. **The entry task** is created as usual, with one addition: its `requires` is
   the element-wise **maximum** of the literal `Requires` floors of every member.
   Otherwise the entry could land on a host that cannot run a later member.
   A floor that depends on a value only known at run time (`"$.gb"`) cannot be
   included and is listed in the step log.
2. **When the entry completes,** the runtime records the binding
   `{run, block instance, group, scratch_id, host, generation}` on the block step.
   The values come from the server record of the runner that completed the task.
   The write is conditioned on the task's `attempt`, so a superseded execution
   cannot bind the group.
3. **Each later member task** is written with `pin_scratch = <scratch_id>`.
4. **Claim filter:** `claim_any` matches only when `pin_scratch` is absent or
   equals the claiming runner's ID. This adds one branch to the existing `$or`,
   with the same "absent means unconstrained" contract as `requires`.
5. **Old runners must not claim pinned tasks.** A runner on an image without this
   change would ignore `pin_scratch` and claim the task anywhere, which is the
   original bug. The emitter therefore stamps a `colocate` AST feature, and
   claim-side feature routing (`required_features`, as for `partial` and
   `Approve`) keeps those tasks away from runners that do not know it.

### 4.3 The shared directory

The runtime offers `ctx.group_dir()`:

```
$FW_LOCAL_SCRATCH/fw-groups/<run>/<block-instance>/<group>/<generation>/
```

- A handler may still write wherever its params say. `group_dir()` is the
  default for new handlers.
- The `generation` part means a group that was re-bound (§5) never reads a
  half-written tree from its earlier generation. This is the data-side fence,
  matching `ctx.attempt_path`.
- When the block completes, the directory is deleted. On failure it is kept for
  `FW_GROUP_DIR_KEEP_DAYS` (default 3) for inspection, then swept.

## 5. Failure cases

| case | what happens |
|---|---|
| A member fails and retries | It stays pinned, because the files are still there. Its retry budget is its own. |
| A member's runner dies, and the reaper re-queues it | It stays pinned. Any runner sharing the scratch ID (another replica) may take it. |
| **The bound host is gone** (dead, or the volume replaced) | No live runner has advertised the scratch ID for `FW_COLOCATE_LOST_MS` (default 10 min, well over the 2 min reaper). The runtime re-runs the group from its entry (Re-run From Here machinery) with the binding cleared and `generation + 1`. |
| The host is lost again | After `max_rebinds` (default 2) the member **fails** with "group 'tree' lost its host 2 times (last: host-…)". A group that cannot finish fails; it never waits forever. |
| The host is alive but none of its runners serves a later member's facet | The member is **failed when its task is created**, naming the facet and the host, instead of pending forever. `fw maint unsatisfiable` reports it too, as a fourth dimension. |
| The host is alive but busy | The member waits, because no other host can run it. `fw maint unsatisfiable` reports starvation only past the existing threshold. |
| Re-run From Here on a member | If the binding is alive it is kept; otherwise the group re-runs from its entry. |
| The run is terminated | Pinned tasks are cancelled like any others. The directory is swept. |

The rebind case is what separates a group from today's pin. A `Requires` pin on a
host that has gone becomes a task that is never claimed and never errors, which is
the "new way to disappear" that `fw maint unsatisfiable` exists for.

## 6. Visibility

- The step detail page shows "group `tree` on host-… (generation 1)" for every
  member, and why a pending member is waiting ("pinned; bound host has 0 free
  slots").
- `fw maint workflow-stats` lists each group instance with its host and any
  rebinds.
- The step log of the block records the binding and each rebind.

## 7. Alternatives considered

| alternative | why not |
|---|---|
| Keep merging steps into one handler | Loses per-step retry, timeout, floor and visibility (§1.3). Every domain re-implements it. |
| `Requires` on a dimension only one host has | Works only when such a dimension exists. `BuildRegionExtracts` has none. A lost host means a task that never runs. |
| A block form, `colocate { … }` | Needs new grammar and a decision on whether the block is a new `$` scope. The mixin gives the same semantics with no scoping change. If the labels prove error-prone, the block can be added later as syntax for the same runtime. |
| Pin to hostname | Two containers on one host can mount different directories (§4.1). |
| A run-wide group (across blocks) | Breaks the scoping rules, and inside a `foreach` it would put every iteration on one host. |

## 8. Migration once built

1. `fwh_osm` `osmplanet.ffl`: add `Colocate(group = "tree")` to the extract and
   publish steps of `BuildPlanetExtracts`, `BuildAdminExtracts` and
   `BuildRegionExtracts`. Replace `c74ed50`'s pin on `RefreshChain`'s publish
   step with the group (the extract step keeps its own `Requires`).
2. Leave `BuildAdminSet` merged. It works, and splitting it is a separate decision.
3. `fw util ffl-audit`: report an event-facet param named `out`/`dir`/`path`
   that flows into a later step **without** a group or an `s3://` default, as a
   likely unpinned local hand-off. A warning, not an error.

## 9. Test plan (all on one machine)

Two runner processes with **different `FW_LOCAL_SCRATCH`** stand in for two hosts.

1. Entry on runner A; the member is never claimed by B, even when B polls first.
2. Inside a `foreach` of 6: iterations bind to both runners, and each iteration's
   members follow its own entry.
3. Kill A after the entry completes: the group re-runs from its entry on B with
   generation 2, and nothing reads generation 1.
4. Kill both twice: the member fails with the named error after `max_rebinds`.
5. A runner without the `colocate` feature never claims a pinned task.
6. A bound host whose runners lack a member's facet fails that member when its
   task is created.
7. The entry carries the maximum floor of all members.
8. Validator: one positive and one negative test per rule_id in §3.1, plus the rule
   docs.
9. Both stores: `MemoryStore` and Mongo (the claim filter is a query change).

Size: **M** (about 1–3 weeks). Runners need an image with this change before any
workflow uses it.

## 10. Open questions for the user

1. **Mixin or block?** This note proposes `with Colocate(group = "…")`.
2. **Rebind default:** re-run from the entry automatically (proposed, with
   `max_rebinds = 2`), or fail at once and leave the re-run to a person?
3. **`ctx.group_dir()`:** offer it now, or leave paths entirely to the handlers'
   params?
