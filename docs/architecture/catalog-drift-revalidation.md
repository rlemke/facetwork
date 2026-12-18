# Catalog drift re-validation (design)

**Status:** steps 1–5 of §9 built 2026-12-15/16 (attributed compile verdict,
`claude_workflow_checks` + `fw ffl catalog check`, the `run` gate with
`allow_stale` and the `match` demotion, `retired` + `retire` / `ack`, the backlog
triage, `check --check` as a `fw svc selfcheck` leg) and step 6, `serve`, on 2026-12-17
(§5.1). Not yet: signatures (step 7). This is item 8 of the ranked list in
[agentic-landscape-2026.md](agentic-landscape-2026.md) §5. The semantic-match half
of that item is a separate piece of work and is not covered here.

## 1. The problem, measured

A catalog revision is frozen on purpose. Its FFL, its pinned library revisions
and its compiled flow never change ([claude-workflow-catalog.md](claude-workflow-catalog.md),
[catalog-use-resolution.md](catalog-use-resolution.md)). The runtime and the
fleet keep changing around it, though, and nothing re-checks the frozen body
against them. `fw_catalog_match` then says **reuse** for a workflow that no longer
runs, and `CatalogService.run` posts it.

Measured on the fleet catalog, 2026-12-15:

| What | Count |
|---|---|
| Catalog entries | 179 (161 workflows, 18 libraries) |
| Revisions | 189: 181 published and valid when saved, 8 invalid drafts |
| Newest revision | 2026-06-29. Nothing has been saved or re-checked since. |
| Published revisions that fail when compiled with today's compiler | **148 of 181 (82%)** |
| Distinct programs compiled to find that | 48, in 4.4 s total (largest: 1.3 s) |

Every failure is a scoping rule that shipped after the revisions were saved:
`REF_CROSS_BLOCK_STEP` (134 revisions), `REF_CONTAINING_STEP_BY_NAME` (27),
`REF_UNDEFINED_STEP` (7), `REF_INVALID_INPUT` (7), `REF_AMBIGUOUS_FACET` (1).
Relative scoping is on in the runtime as well as the validator
(`facetwork/runtime/relative_scope.py`, default on), so a June flow referring
to a sibling block's step is not only rejected by a fresh compile; the current
runtime resolves that reference differently. *Not verified by running one.*

### 1.1 The whole-program verdict is mostly wrong

The 148 overstates the damage. 125 of the published workflows are **thin**
entries: no FFL of their own, one pin on the `osm-geocoder` package library.
That library has **11** errors, in **11** declarations. A thin entry fails the
whole-program compile if *any* of the library's 987 declarations fails, even
one it never calls.

Attributing each error to its declaration and walking the call graph from each
entry workflow:

| Published workflow revisions | Count |
|---|---|
| Compile clean and every event facet is served by a live runner | 78 |
| Compile clean, but some event facet has no live runner | 62 |
| Reach a declaration that no longer compiles | **21** (12 of them osm) |
| ...of which also unservable | 9 |

So reporting by whole program would mark 148 as stale where about 21 are. A
check that cries wolf seven times out of eight gets switched off. **Attribution
to the entry workflow's reachable declarations is the core of this design, not
an optimisation.** (Line-to-declaration attribution in this measurement was
done by scanning the source, so treat 21 as approximate.)

### 1.2 Two more things drift, at different rates

- **Who can serve a facet.** Measured: 71 of 161 published workflows call an
  event facet that no live runner advertises. Most are in-repo teaching examples
  (`hiv`, `debate`, `deploy`, `doc`, `sitesel`, ...) that the fleet does not
  run. That is a property of the **deployment**, not of the revision, and it can
  change in a minute by starting a runner. It must not be stored as if it were
  permanent.
  - ⚠️ `handler_registrations` is the wrong source for this: 754 registrations
    against 629 facets advertised by the 45 live runners, with 160 registered and
    advertised by nobody, and 35 advertised and not registered. The registration
    collection is a write-once snapshot (lessons-learned "handler-registry seam").
    Use what live runners advertise (`servers.handlers`), as `fw maint
    unsatisfiable` does.
- **Facet signatures.** Comparing the 271 event facets declared in the pinned
  `osm-geocoder` library with the same facets in today's `fwh_osm` checkout:
  268 identical, 2 with a changed parameter type or default
  (`osm.Roads.ZoomBuilder.BuildZoomLayers`, `osm.viz.RenderTiledMap`), 1 gone
  (`handlers.AddOne`). Rare, but when it happens the handler receives parameters
  shaped for a declaration it no longer has.

## 2. Goals and non-goals

**Goals**

1. For every revision, a verdict on whether it would still work **today**, with
   the reason: which rule, which declaration, which facet.
2. `fw_catalog_match` never returns **reuse** for a revision that no longer
   compiles.
3. An unattended run of a revision that no longer compiles is refused, before a
   task is posted.
4. A standing check alarms when a published revision **becomes** stale, without
   alarming forever about a backlog someone has already looked at.

**Non-goals**

- **Never rewrite a revision.** Not its FFL, not its pins, not its flow.
  Immutability is the catalog's whole point. Fixing a stale revision means a new
  revision, made by a person or by Claude and reviewed like any other.
- **Never auto-rematerialize.** `rematerialize` exists for restore. Running it to
  make a stale revision "pass" would change what a published version means
  without review.
- **Never auto-unpublish.** A person decides (§6). This matches `fw maint
  dead-letters`, which reports and does not retry.
- Upgrading pinned libraries. A newer library revision existing is not drift;
  it is the hermetic model working. It is reported as information only.

## 3. Verdicts

A check produces, per revision, one record with independent dimensions. Each
dimension is `ok`, `fail` or `unknown` (could not tell), never folded into one
boolean.

| Dimension | Question | Source of truth | Fails when | Lifetime of the answer |
|---|---|---|---|---|
| **compile** | Does the frozen source still compile? | Today's parser and validator over own FFL + pinned library FFL (`_gather_sources`, `_compile`) | A validator error lies in a declaration **reachable from the entry workflow** | Changes only when the compiler changes, so it is stored |
| **serve** | Can the fleet run every event facet it reaches? | Union of `servers.handlers` over runners pinged within 180 s, plus the ambient `fw.*` facets | A reachable event facet has no live runner | Changes minute to minute, so it is computed when asked, never stored as permanent |
| **signature** | Does each reached event facet still have the parameters and returns the revision was compiled against? | The facet's current declaration from the installed domain packages (`facetwork.domains` entry points), as `fw util ffl-audit` reads it | A required parameter was added, a parameter removed, a return renamed or retyped | Warning only, never `stale`, see §3.2 |
| **deps** | Is there a newer published revision of a pinned library? | Catalog | Never fails | Information only |

A revision is **stale** when `compile` fails. `serve` failing makes it
**unservable here** (a separate word, because the fix is to start a runner, not
to change the revision). Libraries have no entry workflow, so for a library the
check reports each failing declaration and the verdict is per declaration.

### 3.1 Attribution, precisely

Today `_compile` returns error strings and `include_locations=False`. The check
needs, for each validator error, the declaration that contains it:

- Compile with locations on, and keep `source_id` per input source (own FFL vs
  each pinned library), so a line number is read against the right text.
- Map each error to its innermost `workflow`/`facet` declaration by the AST's
  location spans, not by scanning text backwards (the measurement above did the
  latter and is approximate for that reason).
- Walk calls from the entry workflow over facets and workflows, including
  `andThen` bodies, `when` arms, `catch` bodies and `foreach` bodies. The
  existing `_build_call_graph` / `_entry_event_facets` in `service.py` already do
  this for the handler preflight; reuse them rather than writing a third walk
  (a fleet-wide hot loop in 2026-11 came from the dashboard's third copy of
  the ancestor walk).
- An error that cannot be attributed to any declaration (a parse error, a
  namespace-level `use` error) fails **every** entry of that program. Count it as
  reachable rather than dropping it.

### 3.2 Why signature drift is a warning, not stale

The pinned library *is* the declaration the revision was reviewed against. A
handler that has moved on is a deployment problem (the fleet now runs a
different contract than the catalog froze), and it may be backwards compatible:
both measured changes were a type or default, with no parameter added or
removed. Raising it to `stale` would require judging compatibility per change.
Report the difference and let the reviewer decide. Promote one class to `fail`
only when there is evidence: a new **required** parameter with no default
definitely breaks every call that does not pass it.

## 4. Where the verdict is stored

A new collection, `claude_workflow_checks`, one document per revision:

```
{
  revision_id, slug, version,
  checked_at,                 # ms
  checker: {facetwork_version, git_sha},
  compile: {state: ok|fail|unknown, findings: [{rule_id, decl, line, message, docs_uri}]},
  signature: {state, findings: [{facet, change, old, new}]},
  deps: {newer: [{slug, pinned_version, published_version}]},
  stale: bool,                # == compile.state == "fail"
  stale_since: ms | null,     # first check that found it stale; kept across re-checks
  acknowledged: {by, at, note} | null
}
```

- **Not on the revision document.** Revisions are documented as immutable except
  for the review flag. A mutable verdict on them would blur exactly the property
  the catalog sells.
- **`serve` is not stored.** It is computed at read time from live runners,
  because a stored "unservable" is wrong as soon as a runner starts.
- **`stale_since`** turns "is it stale" into "since when". Same reason `fw svc
  osm-report` keeps two clocks: a verdict with no age cannot say whether it is
  news.
- **Skip unchanged work.** A program's compile verdict depends only on its
  sources and the compiler. Key a cache on `(content_hash, git_sha)`, and
  compile each distinct merged program once: one osm compile covers all 125 thin
  entries. The whole catalog measured at 4.4 s cold, so even no caching would be
  fine at today's size; the cache keeps it that way at 10x.

## 5. Who reads it

| Surface | Change |
|---|---|
| **`CatalogService.run`** | Compute **compile** inline for the revision being run (one program, ≤1.3 s measured) rather than trusting a stored verdict, next to the existing handler preflight. Unattended path: a stale revision raises `CatalogRunBlocked` naming the rule, declaration and rule doc. `allow_stale=True` for an attended run, like `allow_unpublished`. |
| **`CatalogService.match`** | Read the stored verdict (match scans the whole catalog, so it cannot compile each candidate). A stale candidate stays in the list with `stale: {since, findings}` and cannot produce **reuse**: the best it gets is **review**, with the reason. Rank current revisions above stale ones at equal score. A candidate with no check yet is `unknown`, not current. |
| **`fw_catalog_get` / `fw_catalog_search`** (MCP) and the dashboard Catalog page | Show the verdict, `stale_since`, the findings with rule-doc links, and `serve` computed now. |
| **`fw_catalog_save`** | No change: a save already compiles. Write a check record for the new revision so it starts `current`, not `unknown`. |

### 5.1 As built: `serve`

`CatalogService.serve_status(rev)` reads the handlers advertised by runners in
state `running` that pinged within 180 s (`SERVE_LIVE_MS`), walks the entry
workflow with the same `_reach` the handler preflight uses (one program index
per flow, shared across the thin entries of a library), and returns
`{state, missing, missing_total, prompt_only, not_judged, live_runners, reason}`.
It is never stored.

- **Shown by** `get`, `search` and `match` (workflows only; a library has no
  entry). In `match`, a best candidate that is unservable cannot be `reuse`:
  it drops to `review` with the reason, and at equal score an unservable
  candidate ranks below a servable one and above a stale one.
- **`fw ffl catalog check`** prints an `UNSERVABLE` line per published workflow
  and a `serve` summary row; `--json` adds `serve` to each published record.
  It never changes an exit code, and `--check` ignores it (§7).
- **`unknown`** when no runner is live, servers cannot be listed, or the
  revision has no compiled program. Never `fail` on an empty fleet.
- **Not judged:** an event facet whose body is a `script {}` block is claimed by
  environment, not handler name, so it is listed in `not_judged` rather than
  `missing`. Facets in the handler-less built-in namespaces (`fw.human`, read
  from `facetwork.handlers._HANDLERLESS_FFL`) are served by a person.
- **`prompt_only`** names missing facets with a `prompt` block. Fleet runners do
  not execute those; only the in-process `ClaudeAgentRunner` does.
- `run` is unchanged: its registry preflight already refuses a facet with no
  loadable registered handler.

Measured on the first run (2026-12-17, 45 live runners): of 167 published
workflows, **105 servable, 62 unservable here**. 32 of the 62 are `osm.*`
workflows reaching facets that `fwh_osm` declares in FFL but registers no
handler for (`osm.Routes.BicycleRoutes`, `ExtractRoutes`, `HikingTrails`,
`osm.Parks.ExtractParks`, `osm.Population.Cities`, …; `route_handlers.py`
registers only `FilterRoutesByType` and `RouteStatistics`). The rest are
in-repo examples not baked into the image (etl, ml, risk, aws.lambda, sitesel)
and prompt-block examples (debate, research, tools, siteselection).

Fixed 2026-12-17/18 in `fwh_osm`: the 38 osm workflows that reached those
facets were rewritten to call the served source adapters
(`osm.Source.PBF.Extract*`, `5ca814b`), and the 79 handler-less declarations
were deleted (`76842b7`; an 80th, `FilterAmenitiesByCategory`, was renamed to
the `FilterByCategory` its handler registers). After re-importing
osm-geocoder (library v5): **143 servable, 24 unservable, 0 unknown**, and none
of the 24 is an osm workflow. They are the unbaked and prompt-block examples
above.

## 6. Triage: `retired`

Today there are two statuses, `draft` and `published`. Add **`retired`**: a
person has looked at a revision and withdrawn it from reuse. A retired revision
is excluded from `match` and from unattended `run`, stays readable and stays
runnable attended (its flow is untouched; old runs keep resolving).

```
fw ffl catalog retire SLUG [--version N] --note "superseded by v3"
```

Without it, a stale revision someone has already decided not to fix has two
outcomes: alarm forever, or be acknowledged into silence where it still matches
as **review**. `acknowledged` (in the check record) remains for "known, fix
pending".

As built:

- Only `status` and a `retired: {by, at, note, prior_status}` record change on
  the revision. `retire --undo` restores `prior_status` exactly, so a retired
  draft comes back a draft, never published. A retired revision cannot be
  published until it is un-retired.
- Without `--version`, `retire` acts on every revision of the slug not already
  retired, and `ack` on every stale, non-retired one. A note is required for
  both; `--undo` reverses either.
- An unpinned reference never resolves to a retired revision while a live one
  exists, so match, search and new dependency pins skip it. `list` and `get`
  still show an entry whose revisions are all retired, marked `retired`.
- An attended run of a retired revision uses the existing `allow_unpublished`
  opt-in with `version` pinned; no new flag.
- `entry.published_version` is recomputed on retire and un-retire.
- `fw ffl catalog check` does not print a STALE line for a retired revision
  (a person has already decided) and counts it on its own summary row.
- `by` is `git config user.email`, else the login name, as `fw ffl approve` records.

## 7. Commands and the standing check

```
fw ffl catalog check [SLUG ...] [--json] [--no-record]
fw ffl catalog check --check          # for fw svc selfcheck
fw ffl catalog retire SLUG [--version N] --note TEXT
fw ffl catalog ack SLUG [--version N] --note TEXT
```

`check` re-validates and records. Without `--json` it prints one line per stale
or unservable revision with the first finding and a count, then a summary in the
same shape as §1.1.

`--check` is the selfcheck leg and follows the repo's exit-code rule:

- **0**: no published, non-retired, non-acknowledged revision is stale.
- **1**: at least one is. Includes a revision that was current at its previous
  check, which is the news this exists to catch.
- **2**: could not tell (Mongo unreachable, or the checker could not import the
  compiler). Never alarms.

`serve` does **not** feed the alarm: whether the fleet runs teaching examples is
a deployment choice, and `fw maint unsatisfiable` already alarms on work that is
actually pending and unclaimable.

**When it runs.** In `fw svc selfcheck` (every 6 h). Also worth running right
after `fw fleet rollout`, since a new image is the moment the compiler and the
baked domains change. Add it to the rollout's closing checks as advisory output,
not a gate.

⚠️ **Which compiler is "today's".** The checker compiles with the facetwork it
imports. On a host whose checkout is behind the fleet image, it judges against
an older compiler than the runners use, the same trap `ffl-audit` documents. Two
consequences: record `git_sha` in every check, and have `--check` report
`unknown` (exit 2) when that sha is not the one in the current fleet image tag
instead of reaching a verdict with the wrong compiler. The signature dimension
has the same problem with domain packages; run it inside a runner container for
baked truth, as `ffl-audit --root /opt` does.

As built, the comparison is narrower than the full sha. Each `facetwork-runner`
image tag in `fleet_config.roles` starts with the commit it was built from;
`--check` runs `git diff <that commit> -- <compiler paths>` against the working
tree (`drift.COMPILER_PATHS`: grammar, parser, transformer, validator, emitter,
the built-in `ffl/` sources and what they import). Any difference, an image
commit missing from the clone, or no git at all gives exit 2. Comparing the
whole sha would mute the alarm after every unrelated commit until the next
rollout; comparing only the compiler mutes it only when the compiler really
differs. Measured on the first run (2026-12-16): the fleet image 586ca01c
differed from main only by the typing fix in `emitter.py` / `validator.py`
(08fd9cd9), so the leg reports UNKNOWN until the next rollout, as intended.
A Mongo failure gives 2 too, never 1.

## 8. First run: the backlog

The first `check` will report about 21 stale workflows and 9 stale libraries,
all from relative scoping. Two ways to clear them, and the choice is a person's:

- **Re-import.** Most of the catalog came from `import-package` /
  `fw ffl seed` in June. The domains have since migrated to relative scoping
  (`fwh_*` docs rollout, `ffl-audit`), so re-importing today's package FFL
  creates a new library version that compiles. ⚠️ The thin entries are NOT new
  versions: `import-package` rewrites each thin entry's v1 in place (same
  `revision_id`) to pin the new library, so it bypasses revision immutability.
  If the new library were invalid, those v1s would drop to draft, so test-import
  into an in-memory catalog first. The old library versions stay, and should
  then be retired.

Done 2026-12-16. A catalog backup was taken first. Re-importing osm-geocoder
created library v3 (140 thin entries, all current), and v1/v2 were retired. 22
teaching-example slugs were retired whole, including 6 later revisions that
still compiled. Result: published 173 current, 0 stale.
- **Retire.** The teaching-example libraries (`debate`, `sitesel`, ...) that the
  fleet does not run are better retired than fixed.

Do this once, by hand, before enabling the selfcheck leg, so the alarm starts at
0 and every later 1 is news.

## 9. Build order

1. Attributed compile verdict: locations on, per-source `source_id`, error →
   declaration, reachability via the existing call-graph helper. Unit tests:
   an error in an unreachable library declaration leaves a thin entry current;
   one in a reachable declaration makes it stale; an unattributable error makes
   every entry stale.
2. `claude_workflow_checks` store (Mongo + in-memory, behind `CatalogStore`),
   `fw ffl catalog check` with `--json`, `stale_since` preserved across checks.
3. `run` inline compile gate with `allow_stale`; `match` demotion. Test that a
   stale revision never yields **reuse**, and a never-checked one is `unknown`.
4. `retired` status, `retire` / `ack`, exclusion from match and unattended run.
5. Triage the backlog (§8). Then `--check` and the selfcheck leg, with a test
   that strips the stale-detection and shows the check goes green (the assertion
   can fail).
6. `serve` at read time from `servers.handlers`.
7. Signature dimension, warning only.

Steps 1–5 are the useful core (a few days). 6–7 are additive.

## 10. Open questions

- **Should `run` refuse a stale revision by default?** Recommended yes on the
  unattended path, because a compile failure under today's rules almost always
  means the June flow resolves references differently under today's runtime.
  But it is a behaviour change for anyone running catalog workflows by
  `fw_catalog_run` today, and it is not verified by running a stale one.
- **Does attended `allow_stale` make sense at all** if the runtime now resolves
  the reference differently? It is useful for confirming that point once.
- **Thin entries on a fixed library.** After re-importing `osm-geocoder`, 125
  thin entries need new revisions pinned to it. `import-package` already does
  this, but it creates new versions for all 125 even where only 12 were stale.
  Acceptable (their bodies are empty) but noisy in revision history.
