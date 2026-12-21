# CLAUDE.md — Facetwork

Facetwork is a platform for defining and executing distributed workflows. You write workflows in **FFL** (Facetwork Flow Language), and the runtime handles execution, dependency resolution, retries, and monitoring.

## Getting Started

| Guide | Audience | What You'll Learn |
|-------|----------|-------------------|
| **[First-time Install](docs/getting-started/install.md)** | Brand-new users (no tools, nothing cloned) | Zero-to-running from a blank machine — what the pieces are, prerequisites, which repo to clone, and four setups: one machine, your-machine-as-hub + teammate runners, shared infra on dedicated servers, and company/cloud deployment |
| **[Beginner's Guide](docs/getting-started/beginners-guide.md)** | New users | Local setup, running your first workflow from the UI, writing basic FFL |
| **[README](README.md)** | Developers | Installation, Docker setup, parser/emitter API, CLI usage |
| **[Full Technical Reference](#full-technical-reference)** | Contributors | Compiler internals, runtime architecture, all commands, code conventions |

## The `fw` CLI — single front-door for every operation

**All operational tooling lives behind one command: `fw <group> <command>`** (the
`fw` executable is at the repo root). The old flat `scripts/<name>` paths **no
longer exist** — `scripts/` now contains only `scripts/lib/<group>/<command>`,
which `fw` dispatches to. Start with `fw help` to see the groups, `fw <group>` to
list a group's commands:

```bash
fw help                       # list all groups
fw fleet                      # list the fleet commands (with one-line blurbs)
fw runner start --domain osm-geocoder -- --log-format text
fw runner list                # the fleet (was scripts/list-runners)
fw ffl seed                   # seed examples (was scripts/seed-examples)
fw db postgis vacuum          # nested groups work
```

Groups: **`install`** (toolchain/venv/examples/**check**) · **`single`** (local dev stack:
up/down/rebuild) · **`db`** (mongo/postgres/import-pg/check/**auth** + `postgis` subgroup) ·
**`runner`** (start/stop/drain/list/**scale**) · **`fleet`** (status/get/set/secret/
agent/**rollout**/**verify-baked**/**agent-image**/**scale**/**registry-setup**/**allow-restart**/**router**/rolling-deploy/simulate) · **`ffl`**
(compile/run/publish/seed/scaffold/catalog/**bake-envs**/**lsp**/**approvals**/**approve**/**reject**) · **`maint`** (disk-guard/**disk-recover**/repair-workflow/
terminate-workflow/cache-index/**purge-servers**/**dead-letters**/**unsatisfiable**/**workflow-stats**/task-liveness/backup-mongo/path-check) · **`svc`** (dashboard/mcp/grafana/maps/**selfcheck**/**osm-report**/**stocks-snapshot**/**tess-update**/**nfl-update**/**sports-update**/**airisk-update**/**osm-extracts**/**osm-replicate**/**osm-watchdog**/**osm-admin-regen**) ·
**`util`** (check-doc-links/**site-scan**/serve-map/thesis-pdf/**memory-sync**/**gen-compose**/**ffl-audit**) ·
**`mode`** (day-cluster/night-local switch: status/local/cluster/join/leave).

Notes for working with `fw`:
- It's just a thin dispatcher: each command is a file under `scripts/lib/<group>/`,
  `exec`'d with your args verbatim. The filesystem is the registry; `# fw-summary:`
  comments drive the listings. Path resolution is via `scripts/lib/_helpers/_bootstrap.sh`.
- The bolded commands above (`fw fleet rollout`, `fw fleet scale`, `fw fleet
  registry-setup`, `fw runner scale`, `fw maint purge-servers`) are the standard
  fleet/runner ops — prefer them over raw `docker`/`pymongo`. Most take `--dry`.
- Mongo-touching commands default to `localhost:27017`; on a runner host that isn't
  the DB, pass `--mongo mongodb://afl-mongodb:27017` (resolved through the server
  catalog) or set `FW_MONGODB_URL`.
- ⚠️ **No host name, address or personal path is committed — anywhere.** They
  come from site configuration: the server catalog (`servers.json`, gitignored;
  `servers.example.json` is the template; `fw fleet servers --push` distributes
  it), `.env`/`.env.fleet`, and for tests `tests/_site.py` (reads an uncommitted
  `tests/site.local.json`, else generates reserved-range values). Scripts look a
  service's host up with `fw_service_host afl-<service>` (in `_bootstrap.sh`),
  never a literal default. Docs and comments name machines by ROLE ("the infra
  host", "the database host"). `tests/test_no_site_identifiers.py` enforces the
  test side; `facetwork/sitescan.py` the whole repo AND every `fwh_*` repo (a step in
  facetwork CI and in the shared domain-ci workflow). `fw util site-scan --domains`
  runs it locally, adding the real host names from the local catalog (never echoed). A new host gets the catalog via `setup-ubuntu-fleet-host.sh
  --infra-host NAME --catalog FILE`.
- **`fw install check [--install]`** — host-readiness analyzer, three sections.
  (1) Statically scans `tests/` + `examples/` for imported modules (incl.
  `pytest.importorskip`) and reports what isn't importable here. (2) Lists the
  catalog's domain packages vs what's installed (read from `domains.json`, same
  source as `fw install domain`). (3) **Script-environment coverage** — every
  declared `environment` (swept from `examples/` + the domain checkouts) against
  what this host actually provides under `FW_ENV_ROOT`. That third one is the
  silent gap: an environment is a claim-routing dimension, so a host missing one
  never *claims* its script tasks — no error, the work just doesn't run here.
  `--install` fixes all of it (domain modules via `fw install domain`, `boto3` via
  the `[s3]` extra, else pip; missing environments materialized the same way
  `fw ffl bake-envs` and the image bake do, so every host converges on the same
  content-addressed venv; PEP 668-aware). Run it to bring a new runner host to
  full coverage instead of discovering gaps through failing test runs. A host
  with no repo `.venv` (system Homebrew python is PEP 668-locked) needs `fw install repo`
  first to create one; if `FW_ENV_ROOT` (default `/opt/fw_envs`) isn't writable,
  point it somewhere that is and export the same value for the runners.
- **`fw db auth create-users | push HOST… | status`** — MongoDB authentication.
  Two users (`fw_app`: readWriteAnyDatabase + clusterMonitor; `fw_admin`: root);
  credentials live ONLY in each host's chmod-600 `~/.facetwork/fleet-secrets.env`
  (`mongo-admin.env` for the admin) and are added at connect time by
  `facetwork.mongo_auth.with_credentials` (that file, re-read per connect, wins over the env: a process that sourced it holds a stale copy after a rotation), so URLs,
  `.env.fleet`, the catalog and logs stay credential-free. The fleet agent hands
  containers the credentialed URL, so runners and the polyglot agents need no
  change. Loopback URLs get no credentials (a local database lacks the users).
  ⚠️ Order is the zero-downtime property: create users → push → roll out →
  `status` shows 0 unauthenticated → only then add `--auth` to mongod. Credentials
  for a user that does not exist fail every login; users nobody requires change
  nothing. Measured 2026-12-21 before any of it: 59 connections, 0 authenticated.
  See [docs/operations/mongo-auth.md](docs/operations/mongo-auth.md).
- **`fw fleet allow-restart [--user U] [--check] [--uninstall]`** — install a polkit
  rule so this host's owner can restart/stop/start **and** enable/disable the
  fleet-agent with **no sudo**. Run it ONCE per host, under sudo, at provisioning
  time; every later reload works over plain ssh. The agent is a systemd *system*
  unit, so without this every "reload the agent after a code change" needs an
  interactive password on that specific machine — which does not scale past a
  handful of hosts. Deliberately narrow: one user, one unit, an enumerated verb
  list. ⚠️ **`mask`/`unmask` are excluded on purpose** — making a unit unstartable
  belongs with the administrator, not routine ops. ⚠️ **`--check` verifies as the
  USER, never root** (root is always permitted by polkit, so a privileged check
  proves nothing), and it reports **two** dimensions: an unprivileged restart AND
  `is-enabled`. Boot persistence is a *different* polkit action
  (`manage-unit-files`), so a host can pass the restart check and still never
  return from a reboot — measured on a light-tier host, which ran for days active and
  disabled with nothing reporting it. Exits non-zero naming whichever leg failed.
  Refuses on macOS, where launchd already needs no sudo (`launchctl kickstart -k
  gui/$UID/com.facetwork.fleet-agent`). Full rationale and the 10 -> 1000 machine
  path: [docs/operations/zero-sudo-operations.md](docs/operations/zero-sudo-operations.md).
- **`domains.json` (catalog) + `fw util gen-compose`** — the domain/example set is
  defined ONCE in `domains.json`, not hardcoded in scripts. Each domain entry:
  `repo`, `extras`, `description`, and (for domains with a compose runner)
  `service`, `task_list`, `compose_extras`/`extras_var`, `server_group_arg`,
  `fleet_default` (in the default `--fleet` set), `scaled` (runs at the throughput
  knob vs one replica). A top-level **`defaults` block** sets replica counts:
  `{"replicas": 1, "scaled_replicas": 3}` — `replicas` for single-replica domain
  runners, `scaled_replicas` for the `scaled` tier (the env `FW_OSM_REPLICAS` still
  overrides the scaled tier per host). `fw install domain`, `migrate.py`,
  `runner/start`/`start-all` defaults, `rebuild-runners`, and fleet validation all
  read the catalog via `facetwork/domains/catalog.py`; `fw util gen-compose [--check]`
  **generates** each domain's full `runner-<service>` block (from its `compose`
  object) into `docker-compose.full-stack.yml` between the GENERATED markers
  (non-domain services — `runner-gh-router`, `runner-ffl` — stay hand-written).
  **Per-deployment
  override without editing any command:** set `FW_DOMAINS_FILE=/path` (full replace)
  or drop a gitignored `domains.local.json` (merged over the defaults — entries
  add/replace by key; top-level `"_remove": […]` drops standard ones). Run
  `gen-compose` after editing the catalog.
- **`fw svc osm-report [--publish] [--tree-dir DIR] [--json] [--install]`** —
  status page for the OSM extract stores: size and count per tier, when each
  tier was last written, when its DATA was last current, and what is missing.
  ⚠️ **"Last updated" is two different clocks and the report keeps them apart.**
  mtime is when we WROTE the file; the replication `timestamp` in the sibling
  `-updates/state.txt` is when the DATA was current. Measured here they differ
  by up to **53 days**, and only the second answers "is this stale?".
  **1,105 extracts cannot answer it at all** (empty or partial `state.txt` —
  the 415 German Kreise carry an EMPTY one), so *age unknown* is its own
  category, never folded into "old" and never assumed fresh. ⚠️ Both stores are
  always shown side by side (see the `osm-two-extract-stores` trap): the bucket
  is 5 days behind the served tree, and they name the same continent
  `australia-oceania` vs `oceania`. Every gap states the RULE that produced it,
  and deliberate scope is reported as **not attempted**, never as missing — 229
  country extracts have no sub-region tier because no set covers them, and in a
  bare file listing that is indistinguishable from loss. Expected sizes come
  from `expect` in `_osm-admin-sets.json` (declared, not parsed out of the
  prose); a set with no `expect` is reported **unchecked**, not passing.
  ⚠️ Exit **0** = written, **2** = could not survey; there is deliberately no
  **1** — this describes, `osm-watchdog` alarms. `osm-replicate` and the nightly
  re-split call it when they finish; `osm-admin-regen` deliberately does NOT
  (it only *submits*, so refreshing there would stamp a fresh time on the
  pre-run state). The timer on the generator host is the backstop, and
  **`--check`** (0 fresh / 1 stale / 2 unverifiable, run by `fw svc selfcheck`)
  alarms when the report itself stops being regenerated — reading the
  **published** report, since only the generator writes one locally and a
  local-file check would alarm on every other host for not being the generator.
  ⚠️ It separates **stale** from **stale forever**: `left_behind` flags an extract
  whose siblings were written by a more recent rebuild of its tier and which was
  not. Measured 2026-09-04 — `rest-of-world` rebuilt five continents and **47**
  country extracts kept their old vintage, exactly the count each run warned was
  *"NOT reproducible at admin_level=2"*. 644 US counties are in the same state.
  ⚠️ The `state.txt` shape (timestamp-only = a third-party download; empty = an
  earlier path of ours) is **provenance, not prognosis** — the report deliberately
  makes no reproducibility claim. Inferring one was wrong: a `us-counties` re-run
  on 2026-09-05 regenerated **0 of the 645**, because those counties have no
  usable `admin_level=6` boundary in OSM (Wyoming yielded 10 polygons for 23
  counties, Virginia 118 of 129). Only the RUN can say what it cannot rebuild.
  It also carries the **rebuild runbook**: the tier chain (planet → continents →
  countries → US states → counties, each cut from the tier above so order is a
  correctness property), the per-set command table **derived from
  `_osm-admin-sets.json`** rather than typed out, what a new host needs before it
  can claim this work (handler + environment hash + resource floor — a
  half-provisioned host silently never claims rather than failing), and the
  standing timers whose absence is invisible from the data.
  ⚠️ The rendered files carry **no hostnames, endpoints, IPs or ports** — stores
  are named by ROLE and the generating machine by a stable `host-<6hex>` hash,
  which preserves "did two different hosts generate this?" (the signal that
  caught a second generator writing to a different store) without naming either.
  Real names go to **stdout only**, which never leaves the machine.
  ⚠️ `--install` **refuses** an unreachable endpoint rather than installing a
  timer that fails every tick, and it does **not guess** which store is the
  fleet's: a laptop's leftover standalone MinIO answers on `localhost:9000` with
  an `osm-extracts` bucket of its own, so an auto-fallback pinned the job to a
  stale parallel world and reported it authoritatively.
- **`fw svc osm-watchdog [--install] [--every-hours N] [--status]`** — an
  INDEPENDENT agent (12h) that runs the chain check and alarms if the OSM
  stream or an index has stalled. It exists because `osm-replicate`'s own
  post-publish check catches a job that RUNS and finds a problem, but cannot
  catch a job that never runs — a process cannot observe its own absence, and
  that failure has occurred here (a fixed nightly time never fired on a
  sleeping laptop). Deliberately trivial: it publishes nothing and mutates
  nothing. ⚠️ Exit codes are load-bearing — `--check` returns **0** healthy,
  **1** stalled, **2** could-not-verify (offline), and only **1** alarms.
  Alarming when merely offline would train you to ignore the alarm, which is
  how the original silent failure survived in the first place. It also alarms
  when the nightly **re-split** (`osm-maintain`) last failed, or last succeeded
  more than 36h ago (`FW_OSM_MAINTAIN_MAX_AGE_HOURS`), read from the
  `maintain-health.txt` that wrapper now writes — because the chain check reads
  the published stream, which the 6-hourly publisher keeps green, so a re-split
  erroring for weeks is invisible from the stream alone. Skipped entirely where
  that file is absent, so hosts that do not run maintain never alarm about it.
- **`fw svc osm-admin-regen [--region R] [--level N] [--install] [--status]`** —
  refreshes the **sub-region** extracts in `osm-extracts`. That bucket holds two
  things with different lifecycles: the 8 continent extracts (kept current by
  the nightly re-split) and ~3,877 country/state/county extracts that **nothing
  refreshed** — they sat at a July vintage for 33 days while the continents were
  same-day. Submits a workflow chosen **per named set** (`--set`), so it returns in
  seconds and the fan-out is dashboard-visible; `--install` adds a weekly launchd timer
  (Wed 08:17, `RunAtLoad` false — installing a timer must not launch a
  multi-hour job). ⚠️ Scope is a **pilot by default** (one COUNTRY,
  `europe/france` @ `admin_level 4`): the county tier is a 3,167-way fan-out that
  has frozen before and needs `foreach limit`, so widen only after a tier
  completes. The old `<continent>` @ 2 default could never produce anything —
  under a `country_prefix`, levels <= 4 are SUBDIVISIONS and must carry ISO
  3166-2, so every COUNTRY (ISO 3166-1, no hyphen) was dropped as island noise.
  ⚠️ `osmfr_fallback` is forced **off** — the straggler fallback fetches from
  OSM France, which `osm_offline: true` forbids fleet-wide, so leaving it on
  fails those regions anyway; off under-produces visibly instead. ⚠️ **Three tiers,
  three workflows, three different KEYING rules** — a set names its own, since they
  cannot be expressed as one shape: `BuildAdminSetWorkflow` keys from OSM admin
  boundaries prefixed by `source_region` (continent→countries, single-host by
  design); `BuildPlanetExtracts(scope=subnational)` has Census **TIGER construct** the key
  `north-america/us/<state>` (the US state tier — osmfr has no per-state polys and
  Geofabrik is banned, so it is the only route below the US country tier); and
  `BuildAdminFanout` runs one `BuildAdminSet` per child **across the fleet**
  (states→counties). A continent source can only key children directly under that
  continent, so `north-america`@4 yields `north-america/<state>` and never
  `north-america/us/<state>` — that mismatch published 99 extracts one tier too
  shallow. `BuildAdminFanout` formerly lacked `osmfr_fallback`; `fwh_osm c90c72b`
  added it plus `refresh_after_days`/`force_refresh`/`width` (a `foreach limit`),
  so the county tier fans out instead of serialising on one host.
  Skips a tick while the nightly re-split holds its lock
  (same external volume, and the split rewrites the extracts this reads).
- **`fw svc osm-replicate [--days N] [--install] [--status]`** — publishes new
  per-region OSM replication diffs (fwh_osm's producer); `--install` adds a
  **nightly launchd timer at 03:15 local**, which is after OSM's ~00:18 UTC
  daily publish in both DST halves. Being current is a RATE, not a state:
  without this the stream simply stops advancing and nothing reports it, which
  is how the extracts silently reached 39 days stale in the first place.
  Defaults to `--days 4` so a missed night heals itself. ⚠️ Two launchd traps,
  both hit here: a bare `python3` resolves to **Xcode's sandboxed 3.9**, which
  raises "Operation not permitted" on an external volume and has none of the
  deps — always exec the venv interpreter; and `Path.glob` silently returns
  EMPTY when a directory cannot be enumerated, so set
  `FW_OSM_SELFHOST_REGIONS` and never let a scheduled job depend on readdir.
- **`fw svc osm-extracts [--install|--uninstall|--status] [--container] [--port N]`** — serves
  the self-hosted planet-split tree (`<region>-latest.osm.pbf` +
  `<region>-updates/`) over HTTP: **our Geofabrik**. This is what the
  `osmosis_replication_base_url` stamped into every extract points at, so
  without it the stamp is a promise nothing keeps — a consumer reads our URL
  from the PBF header, gets connection-refused, and silently falls back to
  re-downloading whole multi-GB extracts from a third party. Binds `0.0.0.0`
  because the stamped URL is a hostname other fleet members fetch from.
  ⚠️ The launchd plist deliberately sets **no `WorkingDirectory`**: the tree is
  on an external volume and launchd chdir-ing there before the job starts fails
  with *"getcwd: Operation not permitted"*; the wrapper cd's itself after
  waiting for the mount. Producer side: `fwh_osm`'s
  `publish-replication.sh` (see that repo's `docs/replication-publishing.md`).
  ⚠️ **`--container` (nginx) is the right mode on some hosts, and the infra host is
  one.** macOS Sequoia withholds Local Network permission from native processes
  unless something can prompt for it, which a launchd job cannot — there, the
  python server answered `localhost` with 200 and **timed out from every other
  machine**, while Docker-published ports (Mongo/MinIO/registry) were fine
  because Docker Desktop holds the permission. TCP still connects, so `nc -z`,
  `lsof` and `launchctl` all report healthy; **only a fetch from another host
  detects it**, which is why `--status` prints that command instead of implying
  reachability it cannot verify. The container mode also gains HTTP **Range**
  support, which `python -m http.server` has never implemented — on multi-GB
  PBFs that is the difference between resuming a broken download and restarting
  it. It refuses to start against an unmounted tree rather than serving an empty
  directory (404-for-everything reads as "the stream was deleted"), and if the
  volume ever mounts *after* Docker the fix is to **recreate**, not restart.
- **`fw svc stocks-snapshot [--install|--uninstall|--status] [--at HH:MM]`** —
  marks every OPEN paper-trading group to market (submits
  `stocks.workflows.SnapshotStockGroups` with a blank `group_id`, the form the
  FFL calls "the daily cron entry"). `--install` writes a weekday **launchd**
  timer (`com.facetwork.stocks-snapshot`) firing at **23:30 local**, which is
  after the US close in every DST alignment — ET and Central European time
  normally sit 6h apart but switch on different dates, so the gap is 5h for a
  few weeks each spring/autumn. Safe to re-run: the snapshot key is the
  US/Eastern calendar date and the write is an **upsert**, so a second run the
  same day REPLACES that day's mark instead of adding a point. ⚠️ Without this
  timer nothing marks the groups — they simply stop having a series, with no
  error anywhere.
- **`fw svc tess-update [--install|--uninstall|--status|--check] [--sectors N…] [--dry]`** —
  searches each newly released TESS sector: submits `tess.workflows.SearchSectors`
  (planet + TCE/no-TCE sample) and `tess.workflows.FalseAlarms` (the same sample
  upside down) to `s3://afl-cache/cache/tess/sectors`. A sector counts as
  released only when BOTH its SPOC single-sector TCE table is listed on MAST and
  its 2-minute light curves are in the public bucket. MAST publishes no calendar
  (measured 2026: a sector every 3-6 weeks, s104-s108 on 07-13/08-17/09-10/10-01/11-12),
  so `--install` adds a **daily** timer (09:20 local); a day with nothing new is
  two HTTP requests. State (which sectors are done, against which TCE table) is
  `~/.facetwork/tess-update.json`, seeded once with `--seed-through N`;
  `--install` refuses without it, since the first tick would otherwise submit every
  sector MAST has. ⚠️ Being current is a RATE: `--check` (run by `fw svc selfcheck`)
  alarms when no new sector has appeared for 70 days or the timer has not run for
  3, exits 2 when it cannot tell, and passes on a host with no state. ⚠️ MAST
  reprocesses old sectors in place (48-55, 56-65); a changed TCE table name is
  REPORTED, never re-run unattended (`--sectors N` re-runs deliberately). ⚠️ The TOI
  catalogue lags the data by months (on 2026-11-23 no TOI listed a sector after 97),
  so a new sector's planet sample is usually EMPTY; that is expected, and it is what
  exposed the zero-iteration `foreach` bug fixed with this command.
- **`fw util ffl-audit [--root PATH] [--json] [--no-contracts] [--no-handoffs]`** — sweep every
  `fwh_*` domain repo for drift against the CURRENT runtime, and exit non-zero
  if any is found (CI-usable). Domain packages live in their own repos and
  deploy baked into an image, so nothing forces them to keep up when a rule
  changes: they keep compiling, keep deploying, and fail only when someone
  finally runs the workflow. Two checks. (1) **FFL validation** — catches rules
  that shipped after the FFL was written (relative `$`-scoping, `after`, yield
  aggregation). Choosing the library set is the hard part and both naive answers
  produce ~90 phantom errors, so it is **derived** per repo (supply only repos
  providing a namespace this one *uses* but does not *define*) and the audit
  prints what it supplied. (2) **Handler contracts** — obsolete runtime APIs in
  handler Python; currently `_step_log.append(…)`, since `_step_log` is a
  **callback** (`step_log(msg, level=…)`) and `.append` kills the handler at its
  first log line. ⚠️ That second check exists because a domain's OWN TESTS DO
  NOT CATCH IT — they pass `params` without `_step_log`, so the branch never
  runs; `fwh_sensor_monitoring` had all six handlers dead with 48 tests green.
  Use `--root /opt` **inside a runner container** to audit the BAKED domains,
  which is what the fleet actually executes — local checkouts can be behind.
  It also WARNS (never fails; `--no-handoffs` to skip) on a likely
  **unpinned local hand-off**: a step writing to a location the source settles
  as local (`""` or a host path; relative paths and parameters without a
  default are left alone) and a later step that depends on it receiving that
  location, with no shared `Colocate` group. Measured 2026-12-12: 9 warnings in
  3 repos; the 6 real ones (`fwh_osm_lz`) are fixed, the other 3 are false
  positives. See [ffl-colocate.md §11](docs/architecture/ffl-colocate.md).
  (3) **Own-code imports** (`--no-imports` to skip; `facetwork/import_audit.py`) —
  every import of a repo's OWN packages, relative or absolute, must name a module
  and a name that exist on disk. Static: imports nothing, so it runs on a bare
  checkout and on `--root /opt`. ⚠️ **Served is not runnable**: a handler that
  imports its worker inside the function body still registers, the catalog serve
  check counts it, and the first task dead-letters. Checked against `fwh_osm` as
  it was before 2026-12-18: it finds all four such imports (`extract_routes`
  never written, reached by 38 catalog workflows). 2026-12-19: 0 across 39 repos.
- **`fw util memory-sync [-m MSG] [--dry]`** — commit + push this project's Claude
  memory directory (`~/.claude/projects/<slug>/memory`, where `<slug>` is the repo
  path with `/` and `_` replaced by `-`; override with `FW_MEMORY_DIR`) to its
  `origin` remote. The memory repo is version-controlled separately from this repo
  (private GitHub repo `rlemke/claude-memory-facetwork`). No-op when nothing changed,
  but still pushes any unpushed commits; `-m` sets the commit message, `--dry`
  previews. Run it after editing memory so changes are backed up — it is **not**
  automatic. Only does real work on the host where Claude runs (it errors cleanly on
  hosts with no memory repo).

## Running Workflows from the Dashboard

Open http://localhost:8080 → **New run** → pick a workflow, fill parameters, watch the live execution graph. Full UI reference: [docs/reference/dashboard.md](docs/reference/dashboard.md).

## Key Concepts

| Term | Meaning |
|------|---------|
| **Workflow** | Entry point for execution — defined in FFL with `andThen` steps |
| **Event Facet** | A step that requires a handler (external code) to execute |
| **Handler** | Python module that implements an event facet's logic |
| **Runner** | Service that picks up tasks and dispatches them to handlers |
| **Step** | A single unit of work within a workflow execution |
| **Source Adapter** | Namespace that extracts features from a specific data source (PBF, PostGIS, GeoJSON) into GeoJSON for downstream analysis |

### Source Adapter Pattern

The osm-geocoder example demonstrates a **source adapter pattern** that decouples data extraction (PBF / PostGIS / GeoJSON inputs) from analysis (statistics, filtering, rendering). The detailed contract — namespace layout, schema unification, and composed workflows — lives in the [osm-geocoder repo's CLAUDE.md](https://github.com/rlemke/fwh_osm/blob/main/CLAUDE.md).

When building a new domain pipeline that ingests from multiple data sources, mirror this pattern: one source namespace per input format, all producing the same category-specific output schemas so downstream analysis is source-agnostic.

## Documentation Map

| Topic | Document |
|-------|----------|
| **Dashboard (v3 UI)** — navigation, pages, the global **Filters** page (persisted Flow/Workflow filters), Users/Teams + acting-as, domain apps; v3 is the default and the only UI (v2 + legacy non-prefixed pages removed; only `/namespaces` + `/sources` remain outside `/v3`) | [docs/reference/dashboard.md](docs/reference/dashboard.md) |
| FFL syntax | [docs/reference/language/grammar.md](docs/reference/language/grammar.md) |
| **Editing FFL (`fw ffl lsp`)** — language server: validator diagnostics inline as you type (with `rule_id` + rule-doc link), completion of declared facets with signatures, hover showing a signature or the rule doc, a **Generate Python/Java/Scala handler** code action on an `event facet` (writes the `fw ffl scaffold --from-ffl` files to `scaffold/<Facet>/<lang>/`, never overwriting); Neovim/VS Code/Helix setup; **IntelliJ plugin** (`editors/intellij-ffl`, via LSP4IJ: TextMate colouring from `editors/vscode-ffl` + an FFL Catalog tool window) and the server's own `ffl/catalog*` requests (search/get/save/publish/run over the same connection, on a worker thread so diagnostics never wait on Mongo). ⚠️ Gradle's JDK auto-detection is OFF in the plugin build: it RUNS every installed JDK, and old unnotarized ones trip macOS's malware warning | [docs/guides/editor-setup.md](docs/guides/editor-setup.md) |
| **`foreach … limit N`** (**cleared** — leaf-stranding root cause fixed; the 3,167-county national fan-out that originally froze at 628 was re-run capped and completed unattended: 3,173/3,173 tasks, 0 failed, 0 non-terminal steps, surviving a 7.4h host hibernation mid-run. county-atlas carries its cap again. Untested since the fix: multi-**host** contention — both acceptance runs were single-host) — bulkhead on fan-out width: at most N iterations in flight, slots refilled as they finish. Same elements, same result — only concurrency changes. Cap may be a literal or a reference (`limit $.width`); `limit 1` serialises, omitting is unbounded. `limit` is a **contextual** keyword (still valid as a param name). Canonical example `13-foreach-limit.ffl` | [docs/architecture/ffl-foreach-limit.md](docs/architecture/ffl-foreach-limit.md) |
| **`after` clause** — explicit ordering for **invisible** dependencies (state passed through a shared cache/object store/scratch dir, so no value flows and the compiler can't see the edge). Replaces the `dependency_signal` idiom; expresses fan-in after a `foreach`. Canonical example `12-step-after.ffl`; codemod: `fw ffl migrate-after` | [docs/architecture/ffl-after-clause.md](docs/architecture/ffl-after-clause.md) |
| **Execution semantics — what is guaranteed** — delivery is **at-least-once**; workflow state is fenced by a per-claim **`attempt`** counter (every claim `$inc`s it, the completing write is gated on it, so a superseded execution — even a re-claim by the SAME runner id — cannot complete the step), but **data writes are not fenced** unless a handler writes under `ctx.attempt_path(base)` (`<base>/<step_id>/<attempt>`); Mongo (control) / object store (data) have **no transaction between them**, so handler idempotency is a REQUIREMENT. ⚠️ The real duplicate-execution window is the dead-server reaper, not lease expiry: a runner that is alive but partitioned/paused stops pinging while its handler keeps working, so a handler must be safe to run twice **concurrently**. **Per-call journal** (`facetwork/runtime/journal.py`, §4.1): model and tool calls made through `ctx.create_message(client, …)` / `ctx.journaled(kind, request, call)` (`LLMHandler` does it itself) are recorded by `(step_id, seq, request_hash)`, so a re-run of a LOST execution replays them unpaid; a handler that raised after its answers discards them, Re-run From Here clears them, concurrent executions converge on the first recorded answer Effect classes, per-class idempotency rules, and what to measure before trusting it in production | [docs/reference/execution-semantics.md](docs/reference/execution-semantics.md) |
| **How work moves (tasks, runners, servers, DB)** — there is no message bus: every hand-off is a MongoDB document. Which process writes which collection, the seven kinds of task, the task state machine, and sequence diagrams of a run, a claim through the per-host claimer (with the memory ledger) and an external agent; the liveness signals with their real defaults | [docs/reference/task-flow.md](docs/reference/task-flow.md) |
| Runtime execution model | [docs/reference/runtime.md](docs/reference/runtime.md) |
| Distributed step processing | [docs/reference/runtime.md §10.3.1](docs/reference/runtime.md) |
| Runtime implementation details | [docs/reference/runtime-impl.md](docs/reference/runtime-impl.md) |
| Building handlers | [docs/reference/agent-sdk.md](docs/reference/agent-sdk.md) |
| **Starting a new handler** — the FFL `event facet` is the form; three ways in (IntelliJ *File > New > Facetwork Handler*, the *Generate Python/Java/Scala handler* quick fix on an event facet in any `fw ffl lsp` editor, `fw ffl scaffold --from-ffl --lang`) over one generator; files to `scaffold/<Facet>/<lang>/`, never overwritten; typed param reads + `RETURNS` + a contract test that fails when handler and FFL drift; lifecycle states + verification status | [docs/guides/new-handlers.md](docs/guides/new-handlers.md) |
| **Python scripts & environments — when to use them vs handlers** — the capability/logic tier decision rule, script contract + sandbox, environment declaration/freeze/bake/lazy lifecycle, the osm.emergency migration numbers, gotchas. ⚠️ The `script {}` sandbox is defence in depth, NOT a trust boundary: the subprocess env is scrubbed and credentials are granted per import (`fsspec`/`s3fs`/`boto3` → object-store keys, `anthropic` → API key); a syntax check + guarded `getattr` + read-only module views block the known escapes (12 of 15 worked before 2026-10-23, incl. reading the Mongo URL in 3 lines). Use f-strings, not `.format()` | [docs/guides/scripts-and-environments.md](docs/guides/scripts-and-environments.md) |
| **Delegating a step to Ray** — hand one step's parallel interior to a Ray cluster while Facetwork keeps durable structure; when it pays (step overhead ~2.6s, so 5ms×3,000 belongs in one job) and when it does not (training needs gang scheduling); D2 blocking handler vs D3 watcher; ⚠️ D3 also needs a runner polling that task list for `fw:resume`, and a finished workflow reads `running` for up to 15min until the finalisation pass | [docs/guides/delegating-to-ray.md](docs/guides/delegating-to-ray.md) |
| **Multi-language (polyglot) handlers** — Java/Go/Scala/TS handlers alongside Python via the Mongo-coordinated agent protocol (name-filtered claim → coexistence); worked example: the embedded-GraphHopper Java agent (`fwh_osm/java/osm-gh-router`). ⚠️ A polyglot agent ships its OWN image, which must be **multi-arch** (the fleet mixes arm64 + x86; a wrong-arch image pulls fine and crash-loops `exec format error`) — publish with `fw fleet agent-image <role>`; `fleet set` and the fleet-agent refuse an image missing a host's platform | [docs/guides/multi-language-handlers.md](docs/guides/multi-language-handlers.md) |
| LLM integration | [docs/guides/llm-integration.md](docs/guides/llm-integration.md) |
| **Long-running handlers** — heartbeats, batch boundaries, staging tables, and **cooperative cancellation** (`ctx.raise_if_cancelled()` / `ctx.is_cancelled`: stop when a run is terminated, a watchdog already failed the task, or a reclaim made this execution a zombie; a cancelled handler is a clean stop — no retry, no failed step) | [docs/guides/long-running-handlers.md](docs/guides/long-running-handlers.md) |
| FFL examples | [docs/reference/examples.md](docs/reference/examples.md) |
| Execution traces | [docs/reference/execution-traces.md](docs/reference/execution-traces.md) |
| Build & run reference | [docs/reference/cli.md](docs/reference/cli.md) |
| Non-functional requirements | [docs/reference/nonfunctional.md](docs/reference/nonfunctional.md) |
| Architecture overview | [docs/architecture/overview.md](docs/architecture/overview.md) |
| **`/ffl-first`** — fulfill a request as a reviewed FFL workflow (discover→reuse→gated-author→gated-scaffold→FFL-only data→run); two review gates (workflow shown before run, handler shown before use); `fw ffl run` is its dashboard-visible run mechanism | [docs/guides/ffl-first.md](docs/guides/ffl-first.md) |
| Claude workflow catalog (store/version/run FFL with no file; `fw_catalog_*` MCP tools) | [docs/architecture/claude-workflow-catalog.md](docs/architecture/claude-workflow-catalog.md) |
| **Catalog drift re-validation** — `fw ffl catalog check` recompiles every stored revision against the current library and marks the ones whose REACHED declarations broke `stale` (never matched as reuse, refused by an unattended run); `retire` / `ack` triage; `--check` is a `fw svc selfcheck` leg. Plus **serve**, computed when read: can a live runner (pinged within 180 s) run every event facet the workflow reaches? ⚠️ Compiling is not serving: the first check found 62 of 167 published workflows unservable, 32 of them osm workflows calling facets that `fwh_osm` declared but never implemented | [docs/architecture/catalog-drift-revalidation.md](docs/architecture/catalog-drift-revalidation.md) |
| **Catalog match evaluation** — `fw ffl catalog eval-match`: a labelled set of requests (literal / paraphrase / negative) scored against `fw_catalog_match` on a frozen catalog snapshot (no database; `--live` for the stored one), with a baseline the tests hold it to. ⚠️ First result 2026-12-19: 96% of literal requests but **3% of paraphrases** get the right decision, because 140 of 144 stored workflows carry no summary, description or tags, and matching was by substring (`low` hit `workflows`). After the matcher fix (words not substrings, CamelCase-split slugs, a small stemmer and synonym table, prose-only words at 3/4, libraries never candidates): paraphrases 43% top-1 / 17% verdict, false reuse 2 → **0**. Then `fw ffl catalog backfill-summaries --apply` filled 169 empty summaries from the workflows' doc comments (`import-package` now stores them itself): paraphrase top-5 60% → **83%**, still 0 false reuse, but 4 of 12 negatives now get `review` (accepted, new baseline). Optional **semantic similarity** (`facetwork/catalog/semantic.py`, `pip install -e '.[semantic]'`: a local fastembed model, requests never leave the machine) blended at weight 0.5: paraphrase top-1 57% → **77%**, still 0 false reuse; similarity alone gave 2, so it never decides on its own. `--semantic` has its own baseline; without the model, matching is words only. The free arm of the composition harness; the paid authoring arms run only on request | [docs/architecture/catalog-match-eval.md](docs/architecture/catalog-match-eval.md) |
| `use` resolution: file-based compile vs. the catalog (hermetic pinned-dep model) | [docs/architecture/catalog-use-resolution.md](docs/architecture/catalog-use-resolution.md) |
| Extending with new handlers (NL needs a capability no facet provides → detect gap → scaffold facet+handler+test) — `fw ffl scaffold` | [docs/architecture/extending-with-new-handlers.md](docs/architecture/extending-with-new-handlers.md) |
| **Server catalog (`servers.json`)** — ⚠️ **site configuration, NEVER committed** (it names this deployment's machines; `servers.example.json` is the template; distribute edits with `fw fleet servers --push`). Machines by STABLE NAME + aliases (`afl-mongodb`, `afl-minio`, `afl-extracts`, `afl-registry`, `afl-backup`; `fw fleet servers --service-host NAME` → the host serving it, else the infra host); resolved to the current IP at startup/reconcile so DHCP drift self-heals (no `/etc/hosts` edits). `fw fleet servers` | [docs/reference/server-catalog.md](docs/reference/server-catalog.md) |
| **Domain/example catalog (`domains.json`)** — single source of truth for the domain set + per-domain attributes (repo/extras/service/task_list/scaled/fleet_default…) + `defaults` replica counts; field reference, file resolution + `domains.local.json`/`FW_DOMAINS_FILE` override, and add-a-domain / per-deployment walkthroughs. Read by install/migrate/gen-compose/runner-start/fleet | [docs/reference/domain-catalog.md](docs/reference/domain-catalog.md) |
| Composable facet library (design): orthogonal/complete/discoverable/distributed primitives for LLM-composed workflows + the memory-of-solved-requests moat | [docs/architecture/composable-facet-library.md](docs/architecture/composable-facet-library.md) |
| **Script environments (SHIPPED + fleet-verified)**: named `environment` decls (language + frozen dep manifest) + `in environment` on script-bearing decls; environment = claim-routing dimension (tasks carry the manifest hash, runners advertise provided envs); venvs baked at image build (`facetwork.envbake`) or lazily materialized on demand; foreign languages ride the polyglot agent protocol; canonical example `11-environment-script.ffl` | [docs/architecture/script-environments.md](docs/architecture/script-environments.md) |
| Approximate freeway routing (`osm.Network`, design): in-process graph search over a tiny noded-freeway artifact — no engine daemon, read-once-per-runner | [docs/architecture/approximate-freeway-routing.md](docs/architecture/approximate-freeway-routing.md) |
| Emergency-Access Atlas (`osm.emergency`, design): 4-level fan-out/fan-in showcase; key decisions locked in the doc | [docs/architecture/emergency-access-atlas.md](docs/architecture/emergency-access-atlas.md) |
| **County Atlas (`fwh_county_atlas`, design + as-built)** — a map per US county over one catalog-driven generic renderer (`layers.json` = the whole integration surface); §9 records the shipped reality: 8 source adapters / 7 fetch patterns, self-contained SVG renderer, the **3,167-county national fan-out** (0 failed), fleet bake, MinIO full-set + curated GitHub subset, and operational lessons | [docs/architecture/county-atlas.md](docs/architecture/county-atlas.md) |
| **`ffl-runner` orchestration tier (design)**: split the step-state-machine/continuation processing into a dedicated leaderless `ffl-runner` role (hybrid: handler runners keep inline dispatch but stop polling the shared `_fw_continue` backlog; the tier owns the backlog + stuck-step sweep + version gate) → shrinks the fleet-wide blast radius of engine changes and bulkheads orchestration from heavy handlers, still decentralized | [docs/architecture/ffl-runner-orchestration-tier.md](docs/architecture/ffl-runner-orchestration-tier.md) |
| **FFL as a front end to other workflow systems (design)** — **delegation**: Facetwork stays the orchestrator and an event facet's handler submits to Temporal/Airflow and waits. Key insight: an adapter is the **polyglot agent protocol pointed at a workflow engine** (claim → submit → park → `fw:resume`), so no new runtime concept is needed. Covers the three delegation depths (D1 fire-and-describe, as `examples/aws-lambda` does today / D2 blocking+heartbeat / **D3 detached, recommended**), parking a task safely via the **stage budget**, and **idempotent submission by deriving the external run id from `step_id`**. ⚠️ Delegation gives reach, **not portability** (that is transpilation, a non-goal here); cancellation propagation is a stated prerequisite. **Two D2 adapters ship**: `examples/ray-delegate` (a job API — derived submission id, `stop_job`) and `examples/snakemake-delegate` (**no job registry at all** — a local process recording completion in the FILESYSTEM, so idempotency is the target engine's own incremental model and terminate means killing a process *group*). The contrast between the two is the useful part when writing a third | [docs/architecture/external-engine-delegation.md](docs/architecture/external-engine-delegation.md) |
| **Capability-tiered server groups (heterogeneous fleet)** — per-role `server_groups` in the central fleet config (`fw fleet set --role-groups ROLE:g1,g2` / `--server-groups`) + a `fleet-agent` gate so a host only *starts* roles whose group includes its `FW_SERVER_GROUP`; keeps heavy domains (osm PBF/wide fan-outs) off under-provisioned hosts. No-op by default (no groups → every role everywhere); routing already capability-scoped so correctness is unchanged. **§6 "Assigning handlers to servers by capability"** is the capacity-aware placement policy: profile each server (CPU/RAM/scratch-disk/arch-emulation/binaries/credentials), the per-domain **resource matrix** (demand + tier), the placement procedure, and the current fleet's worked assignment (osm/gh-router→`heavy`, light domains everywhere) | [docs/architecture/server-groups.md](docs/architecture/server-groups.md) |
| Deployment guide | [docs/operations/deployment.md](docs/operations/deployment.md) |
| Full-stack Docker Compose (one runner per fwh_* domain) | [docs/operations/full-stack-compose.md](docs/operations/full-stack-compose.md) |
| **Multi-server fleet** (`fleet`/`fleet-agent`/`start-runner --fleet`: shared external MinIO+MongoDB, central config, encrypted secrets, discovery) **+ local simulation** (`fw fleet simulate`) | [#multi-server-runner-fleet--local-simulation](#multi-server-runner-fleet--local-simulation) · [docs/operations/deployment.md](docs/operations/deployment.md) |
| **Fleet rollouts & runner lifecycle** — image-based change deployment (buildx→registry→`fleet set --image`), what happens to running tasks during a rollout (graceful drain → reaper recovery → retry/dead-letter), start/stop/drain runners from the CLI, and how this auto-deploy compares to Kubernetes/Temporal-grade pipelines | [docs/operations/fleet-rollouts.md](docs/operations/fleet-rollouts.md) |
| **Informal fleet — your team's own machines as the cluster** — only central MongoDB+MinIO must be stable; runner machines (desktops/laptops) are stateless & disposable and can come/go (reaper → re-claim); who this model is for (small/research teams); large-scale data-center operation is architecturally **possible but untested** — treat it as a real engineering investment (hardening/scheduling/observability), not a config change | [docs/operations/informal-fleet.md](docs/operations/informal-fleet.md) |
| **Per-region GraphHopper routers (`fw fleet router`)** — one router PER REGION, placed by leaderless lease claims (`fleet_routers` desired → `fleet_router_slots`, one claim per agent per cycle, 5-min lease, a dead host's slots move); handlers resolve the router from the region in their graph path, keep only replicas THEY can reach, else fall back to `GRAPHHOPPER_API_URL`. ⚠️ A Docker Desktop Mac's published ports were unreachable from other hosts (Local Network permission) | [docs/operations/region-routers.md](docs/operations/region-routers.md) |
| **Mounting a data disk on a fleet host** — name the filesystem by **UUID, never a device path** (measured: the database host's root fs is `nvme0n1p2` booted but `nvme1n1p2` in the initramfs — two identical NVMes swap names by context, and `sda`/`sdb` has the same exposure); `nofail` + `x-systemd.device-timeout` so an absent disk cannot drop a headless host to an emergency shell; and **order Docker after the mount** (`RequiresMountsFor`) — a bind whose source mounts 4.5 min after Docker silently resolves to the empty dir *underneath* it and containers write to the wrong disk. ⚠️ `mount -a` proves the entry parses, not that it survives a boot — only a reboot does. macOS (Docker Desktop file-sharing) equivalent included | [docs/operations/mounting-a-data-disk.md](docs/operations/mounting-a-data-disk.md) |
| **Open items** — what is outstanding and why, ordered by consequence: known defects with no fix yet (no co-location primitive; capability advertisement cannot see a lazy import; nothing rewrites absolute paths after a migration; 53 permanently-stale country extracts), deployment hygiene, the parked `fw:sys` control channel, and queued ideas. The architectural roadmap in lessons-learned.md tracks DESIGN work; this tracks what accumulates in practice | [docs/operations/open-items.md](docs/operations/open-items.md) |
| **Prompts for working with Facetwork** — ready-to-use Claude Code prompts by task: what to install for your situation (own handlers only / a subset of domains), the four deployment shapes, swapping the object store or database (**with the honest cost** — storage is genuinely pluggable; `PersistenceAPI` is 68 methods and a green test suite would NOT prove a new backend correct), writing facets in your own repo, environments, Docker operations, and diagnosis prompts drawn from real failures. Every prompt asks for what was MEASURED | [docs/getting-started/prompts.md](docs/getting-started/prompts.md) |
| **Research papers** — nine standalone write-ups grounded in this fleet's operating record, indexed by theme. Most relevant to operations: **Moving State** (relocating a database and 298 GB of bulk data; storage-identity failures and **seven probes that reported health while the system was broken**), **An Informal Fleet**, and **Green Is Not Done**. ⚠️ Papers are historical records — they are NOT retrofitted when the system changes | [docs/thesis/README.md](docs/thesis/README.md) |
| **Local maps gallery (`fw svc maps`)** — browse every map straight from MinIO (read-only proxy, streamed on demand; no git repo, no bucket-policy change), grouped by domain. Decouples *keeping* maps (big/tiled/data stay in the object store) from *publishing* selected ones to the public `facetwork-maps` site. `http://localhost:8090/` | [docs/operations/local-maps-gallery.md](docs/operations/local-maps-gallery.md) |
| **`fw mode` — day-cluster / night-local switch** — two SEPARATE models: **join/leave** (Model A — stop/start lending this machine to the cluster as a runner; near-free, reaper re-claims; the common "night" case) and **local/cluster** (Model B — flip WHERE infra lives via gitignored `mode.{local,cluster}.json` profiles + recreate runners; `cluster` REFUSES if the target infra is unreachable so it can't strand the box). ⚠️ Model B does NOT merge state — local and cluster are separate Mongo+object-store worlds. **Runbooks for going standalone for travel and coming back** (pause auto-starting drivers, back up the cluster DB, probe binds, `fw mode local`, bring the local fleet + dashboard onto the current image, verify; on return restart every agent, `fw mode cluster`, stop local infra) + a table of the measured traps. Built on the standalone-laptop setup | [docs/operations/fw-mode.md](docs/operations/fw-mode.md) |
| **Agentic-software landscape, late 2026** — research note: durable execution for agents, MCP 2026-07-28 / A2A, plan-then-execute security (CaMeL), typed tool mediation, workflow memory + drift, agent provenance; where Facetwork already matches (FFL as a typed plan, durable leaderless runtime, immutable catalog, `fw.provenance`) and where it lags (stdio-only MCP pinned <2, no OpenTelemetry, unauthenticated control plane, no taint tracking; status 2026-12-21: durable approval, budgets, per-call journaling and the catalog lifecycle have been built from its list since); a ranked list of 10 future features (plus 4 from 15 ACM papers downloaded by hand and read in full, incl. attempt-fenced step outputs from Durable Functions/Boki/Halfmoon and a co-location budget rule from Quilt) and 28 papers. ⚠️ dl.acm.org returns 403 to automated fetches — ACM work is found via Crossref; full text needs a manual download (scanned pages have no text layer: render and read them as images) | [docs/architecture/agentic-landscape-2026.md](docs/architecture/agentic-landscape-2026.md) |
| **Comparison to ComfyUI** — both run graphs of typed Python nodes, but ComfyUI passes live GPU tensors inside ONE process (warm models, input-keyed cache, live canvas) while Facetwork passes stored values + file paths between processes on many machines (durability, retries, routing, approvals, provenance). Facetwork should CALL ComfyUI as one step (`examples/picture-to-video`), not mirror it node for node (~2.6 s/step, tensors through disk, no canvas). Use ComfyUI to find a recipe, Facetwork to run it | [docs/architecture/comparison-to-comfyui.md](docs/architecture/comparison-to-comfyui.md) |
| **Comparison to Temporal, Camunda, Airflow, Dagster, Prefect, Snakemake, Nextflow** — four families (durable execution / BPMN process orchestration / data orchestration / scientific pipelines) side by side on how a workflow is written, who coordinates, recovery, double side effects, reuse, human waits, model calls, placement, mid-run code change and running cost. Measured only against Snakemake and Nextflow (same handler code in all three: 4.4-4.8 s vs 3.8-5.9 s at laptop scale, identical outputs; the pypsa ports; make-style reuse missing a changed algorithm). Where each is better (thesis §13.7 stands: for a bulk pipeline on your own machines, Snakemake/Nextflow), the six properties that hold up for Facetwork, and how in 2026 Temporal (model calls as activities), Camunda (an AI Agent connector bounded by a BPMN ad-hoc sub-process; user tasks richer than `fw.human.Approve`), Airflow 3.4 (`common.ai`, HITL) and Nextflow 26.04 (types for code-generation loops) moved onto the same ground, so no single AI feature is a reason to choose Facetwork | [docs/architecture/comparison-to-workflow-engines.md](docs/architecture/comparison-to-workflow-engines.md) |
| **Comparison to Hadoop / Spark / Kubernetes** — honest assessment of our install/deploy machinery against platforms solving the same shape of problem at a different scale of assurance. Where we match them (desired state in a DB + per-host reconcile loop = kubelet; leaderless, so there is no master to lose; Temporal-style capability-filtered claiming; immutable image deploys; drain-before-stop) and where we are behind, ordered by consequence — ⚠️ **the control plane is unauthenticated** (measured: Mongo `authenticatedUsers: []`, MinIO default creds, plain-HTTP registry), no rollback or readiness gating on deploy, no metrics pipeline, `fleet_config` is mutable state rather than a versioned spec. Ends with a ranked list of what to actually fix, and what NOT to build. Re-measured 2026-12-21: authentication, rollback, metrics, versioned config and secret rotation are all unchanged and none of the six fixes is done, while placement moved most (free memory, CPU booking, `Placement`, `Colocate`; still no global scheduler) | [docs/operations/comparison-to-production-platforms.md](docs/operations/comparison-to-production-platforms.md) |
| **Operating a fleet without sudo** — privilege ESTABLISHES a host, it must never OPERATE one. Inventory of every root-requiring action with where it belongs and what deferring it costs (measured: an `enable` nobody verified, 23 bind sources Docker invented as root, a polkit rule missing so every restart needed a password); the three mechanisms (scoped polkit rule / containerised agent / user unit + linger) with their trade-offs; and the 10 → 100 → 1000 path, where all three tiers run the SAME idempotent script — if the 1000-machine path needs a different mechanism, the small one was manual work wearing a script's clothes | [docs/operations/zero-sudo-operations.md](docs/operations/zero-sudo-operations.md) |
| **Diagnosis field notes** — traps that have actually cost time here, organised by the MISTAKE not the component: the **probe that cannot fail** (10 measured instances — `timeout` absent on macOS, `pgrep` matching its own command line, `stat -f` succeeding on Linux with a *filesystem* report), **stale artifacts read as current** (a checksum 8 weeks old, a log 4 days stale, a daemon running 3-day-old code), BSD/GNU divergence, the four ways a 298 GB migration was incomplete, and Docker bind/mount ordering | [docs/operations/diagnosis-field-notes.md](docs/operations/diagnosis-field-notes.md) |
| Tutorial | [docs/getting-started/tutorial.md](docs/getting-started/tutorial.md) |
| Tools + handlers pattern (per-domain CLI + `_<pkg>_tools/` + shim) | [agent-spec/tools-pattern.agent-spec.yaml](agent-spec/tools-pattern.agent-spec.yaml) |
| Cache layout (sidecars, namespaces, cache types) | [agent-spec/cache-layout.agent-spec.yaml](agent-spec/cache-layout.agent-spec.yaml) |
| MCP context-engineering design (rule_ids, docs URIs) | [docs/architecture/mcp-context-engineering.md](docs/architecture/mcp-context-engineering.md) |
| Validator rule docs (one file per rule_id) | [docs/reference/rules/](docs/reference/rules/) |
| **Built-in `fw.file` facets** — list/read/write/copy/hash/delete with NO handler to write; storage-aware (same workflow on local, `s3://`, `hdfs://`); `List` is the enumerate-then-`foreach` primitive. Ships in `facetwork/ffl/file.ffl`, auto-registered by every runner. A `script {}` block CANNOT do file I/O (no `open`, no `os`/`pathlib` import) — bind `in environment fw.file.FileOps` to get `fsspec` in a script | [examples/canonical/14-builtin-file-facets.ffl](examples/canonical/14-builtin-file-facets.ffl) |
| **Built-in `fw.http` facets** — `Fetch` / `Get` / `GetJson` / `Provenance`, also no handler to write. The value is the **reuse decision**: a cached artifact is reused only when provably current — conditional GET (`If-None-Match` → 304), or `checksum_url` for publishers that ship a .md5/.sha256, or `max_age_hours` the domain sets; integrity checked before reuse. Every fetch writes `<dest>.meta.json` (digest, source URL, validators, `fetched_at`) so a DERIVED artifact can detect its input changed. Motivated by the audit: 14 of 23 domains hand-rolled this, one froze on a moving `-latest` target, one recorded a key it never compared. Storage-aware `dest`; stdlib-only (no `requests`) | [examples/canonical/15-builtin-http-facets.ffl](examples/canonical/15-builtin-http-facets.ffl) |
| **Built-in `fw.archive` facets** — `Extract` / `List` / `ReadMember` (9 of 23 domains hand-roll this across 17 sites). Three recurring shapes: extract-then-glob, read the one member whose name moves each release (`pattern`, not a pinned literal), walk a tar by suffix. Format detected from **content** not extension; members that would land outside `dest` refused (on 3.12 a tar `../x` really escapes and a symlink member is created — zip sanitises but silently flattens). Storage-aware; composes as **fetch → extract → `foreach`** | [examples/canonical/16-builtin-archive-facets.ffl](examples/canonical/16-builtin-archive-facets.ffl) |
| **Built-in `fw.exec` facets** — `Run` / `Which`: Facetwork's answer to Snakemake's `shell:`. **argv list, never a shell** (so a path containing a space/quote/`$( )` can't change what runs), and **host-gated**: `command` must be a bare name listed in that runner's `FW_EXEC_ALLOW` (unset = refuse, as a `PermanentError` so a policy refusal doesn't burn the retry budget). The gate exists because the `script {}` sandbox already decided the FFL author isn't fully trusted — bare names only, else `fw.file.WriteText` could plant a binary. Child env is **scrubbed** (PATH/HOME/LANG/TMPDIR + explicit `env`) so runner credentials don't leak into wrapped tools; output capped-and-drained; timeout kills the process **group**. Registered with `timeout_ms=0` (a wrapped tool legitimately runs for hours) | [examples/canonical/17-builtin-exec-facets.ffl](examples/canonical/17-builtin-exec-facets.ffl) |
| **Built-in `fw.compare` facets** — `Tabular` / `Summarise`, for "did this pipeline reproduce that published result?". Reports the **highest level at which two outputs agree** (exists → schema → cardinality → keys → values → bytes) rather than a boolean. The level names what DID match, locating the first thing that did not — **`keys` is the most informative rung**: the same records exist on both sides and their VALUES differ, so nothing broke in transfer and the disagreement is about METHOD (a verdict of `cardinality` or lower usually means something broke before the science started). ⚠️ Key columns define what "the same record" means and are a substantive claim: without them records match BY FILE POSITION, so one inserted row misaligns everything after it. ⚠️ **`abs_tolerance` for interval scales** (°F/°C, dates, elevations) — a *relative* tolerance is meaningless where zero is arbitrary: a constant −0.9 °F error fails in January (2% of 25.2 = 0.50) and passes in July (2% of 77.5 = 1.55), because a checksum is the wrong predicate: measured on `fwh_gridbuilder`, two orchestrators produced byte-different files containing identical data (unstable nested key order upstream). ⚠️ Normalisations are **declared and reported** in `normalised_by` — silently sorting until two files match manufactures a reproduction rather than demonstrating one. A missing record does not hide the rest: with `key_columns` the intersection is characterised too ("13,978 identical, 1 missing"). `Summarise` reports the **weakest** pair, and an empty verdict list is **not** success. ⚠️ **`out_of_scope` separates scope from content** — unmatched records lying in a key partition (first key column) the other artifact does not cover **at all**. Measured on GIAB HG001: of 242,958 records the ladder called "retired", **99,980 (41.2%) are chrX**, which the newer release simply does not include (`CHROM1-X` vs `1_22`). Reporting content differences between artifacts spanning **different key space** is the ladder's own failure mode one level up, and it runs green. `split_columns` explodes a **delimited multi-value column** into one row per element (a VCF `ALT` of `A,ATTTACAACC` is two alleles sharing a row) — it CHANGES the unit of the counts, so it says so in `normalised_by` with before/after | [examples/canonical/18-builtin-compare-facets.ffl](examples/canonical/18-builtin-compare-facets.ffl) |
| **Built-in `fw.provenance` facets** — `Manifest` / `Verify`: the RUN-level answer to "what produced this, from what, with which software". `fw.http` already writes a per-artifact `<dest>.meta.json`; this records the workflow, step, software (facetwork + every installed `fwh_*`), container, input provenance, and per-output SHA-256. ⚠️ An input with **no recorded provenance is REPORTED**, never omitted — it comes back in `incomplete` and `complete` is false, because a manifest listing only the inputs it understood looks complete while being least trustworthy exactly where it matters. ⚠️ `run_mode` is **declared, never inferred**: a run that fell back to synthetic data cannot be detected from its outputs afterwards. `Verify` re-checks a manifest against disk | [examples/canonical/19-builtin-provenance-facets.ffl](examples/canonical/19-builtin-provenance-facets.ffl) |
| **Built-in `fw.human.Approve`** — durable human approval. The step's task is an ordinary PENDING task no runner claims (no handler, declared handler-less in `facetwork/handlers/__init__.py`), so a wait of weeks survives restarts, rollouts and `fw mode` switches. Decided on `/v3/approvals` (needs the `approve` right; decider = the acting user, never a form value) or `fw ffl approve/reject ID` (as `git user.email`); MCP can only LIST (`fw_list_approvals`) and `fw_continue_step` refuses Approve steps. The decision is a FENCE on the task (`decide_pending_task`: one conditional update, one winner, the loser told who won), stored in `task.data.fw_decision`, then returns + `fw:resume` — replayable, and the stuck-step sweep REPLAYS a decided-but-unapplied approval instead of recreating (= reopening) it. A rejection is `approved = false`, a value; `on_timeout = "fail"` is the only error. `fw ffl approvals --check` (in `fw svc selfcheck`) alarms past 24 h. ⚠️ Runners need an image with this change to run a workflow that uses it | [docs/architecture/ffl-human-approval.md](docs/architecture/ffl-human-approval.md) · [examples/canonical/20-human-approve.ffl](examples/canonical/20-human-approve.ffl) |
| **Built-in `fw.list` facets + `foreach … partial into NAME`** — pairing two lists without a handler: `Zip` by position (lists of different length FAIL, since pairing by position silently misaligns after a gap), `Join` by key (exact comparison, so `"06001"` ≠ `6001`; a duplicate key fails unless `duplicates = "all"`; unmatched items RETURNED as `left_only`/`right_only`, never dropped). And a fan-out that finishes with gaps: failed iterations become records in a declared return, `+=` keeps the rest, all-failed or more than `max N` still fails. The step log of the foreach block says how many are missing. To fill a gap, use **Re-run From Here** on the failed step (dashboard, or the `fw_rerun_step` MCP tool): Retry / Retry All Errors re-run it but do not update the result, because they reset only errored ancestors and the run is complete. Their failed tasks are listed by `fw maint dead-letters` as **accepted gaps** and never alarm (derived from the steps, so a re-run un-accepts them); `fw maint workflow-stats` reports the missing-iteration count | [docs/architecture/ffl-foreach-pairing-and-gaps.md](docs/architecture/ffl-foreach-pairing-and-gaps.md) · [21-builtin-list-facets.ffl](examples/canonical/21-builtin-list-facets.ffl) · [22-foreach-partial.ffl](examples/canonical/22-foreach-partial.ffl) |
| **Run cost ledger + `with Budget(usd = N)`** — handlers report each model call with `ctx.record_usage(model, resp.usage)` (`LLMHandler` does it itself); the runtime prices it (`facetwork/runtime/cost.py`, Anthropic first-party rates, `FW_PRICING_FILE` to override) and adds it with one atomic `$inc` to a per-run document in `run_costs` (NOT the runner doc, which `save_runner` replaces whole). At the budget the run is **HELD, not failed**: pending handler tasks get `budget_hold` and no claim takes them, tasks created later are written held, running ones finish (so overshoot = what was in flight); protocol `fw:`/`_fw_` tasks are never held. `fw ffl budget [RUN] [--usd N]` shows spend and raises a hold (`0` = no limit); `--check` (in `fw svc selfcheck`) alarms on a hold > 24 h. ⚠️ An unknown model is charged at the HIGHEST known rate and marked estimated, never as free. Web searches are charged per request ($10/1,000) on top of tokens. ⚠️ `fwh_anthropic` does not report usage yet, so its spend is invisible to a budget until it calls `ctx.record_usage` (`fwh_airisk` does) | [docs/architecture/run-cost-ledger.md](docs/architecture/run-cost-ledger.md) · [23-run-budget.ffl](examples/canonical/23-run-budget.ffl) |
| **`with Colocate(group = "…")` — steps that must run where their files are** — a step that writes LOCAL files and a later one that reads them carry the same group label. The group's first step (its entry; COLOCATE_NO_ENTRY requires exactly one that every other member depends on) is placed freely but carries the largest literal `Requires` floor of the group; every later member is pinned to the **scratch volume** of the runner that ran the entry: a `scratchvol_<id>` resource dimension that only runners reading the same `$FW_LOCAL_SCRATCH/.fw-scratch-id` advertise (containers binding one host directory = one volume; hostname is NOT enough, since roles mount different dirs). Each `foreach` iteration is its own group; handlers get `ctx.group_dir()`; group members never dispatch inline. ⚠️ A lost volume (no live runner for `FW_COLOCATE_LOST_MS`, 10 min) re-runs the group from its entry, at most `FW_COLOCATE_MAX_REBINDS` (2) times, then the member fails with a named error; a volume that is up but has no runner for the member's facet fails it. Prefer the object store when the data can round-trip; use a group when the local hand-off is the point. Runners need an image with this change (the `colocate` AST feature keeps old ones off the work) | [docs/architecture/ffl-colocate.md](docs/architecture/ffl-colocate.md) · [24-colocate.ffl](examples/canonical/24-colocate.ffl) |
| Canonical FFL examples | [examples/canonical/](examples/canonical/) |

## Writing and fixing FFL — the validator-driven loop

The validator emits structured `rule_id`s with `docs_uri` pointers. Use this loop instead of guessing:

1. Run `fw_validate` (MCP) or `facetwork <file> --check` on the source.
2. For each error, fetch `fw://docs/rules/{rule_id}` for paired wrong/right examples and a "why".
3. Apply the fix and re-validate.

When writing new FFL, start from a canonical example under [`examples/canonical/`](examples/canonical/) — every file there is a small, validator-clean template. The MCP server also exposes them at `fw://examples/canonical/{name}`.

Key constraints the rule docs cover (and the language enforces):

- **Workflows and schemas must live inside a namespace** (`WORKFLOW_AT_TOP_LEVEL`, `SCHEMA_AT_TOP_LEVEL`).
- **References are always `step.field` form** — bare step names are not valid expressions (`REF_INVALID_STEP_FORMAT`).
- **Relative `$`-scoping** — `$` is a block's immediate container; `$.attr` reads its params/returns, `$$`/`$$$`… walk up (past the outermost = `REF_DOLLAR_OVERFLOW`). A block sees only `$…` container attributes + **same-block** steps; it may not name the containing step (`REF_CONTAINING_STEP_BY_NAME` — use `$`) or a sibling block's step (`REF_CROSS_BLOCK_STEP`, incl. `andThen when`). Gate on several prior steps by passing them as facet-typed params, not by nesting. Default on; `FW_FFL_RELATIVE_SCOPING=0` for the legacy flat model. See [ffl-relative-scoping.md](docs/architecture/ffl-relative-scoping.md).
- **`foreach` loop variables are accessed via `$.<varname>`** inside the block (bound on the loop body's `$` surface). Add **`limit N`** to bound how many iterations run at once (`foreach c in $.counties limit 8`) — reach for it when iterations contend for a shared resource (scratch disk, an API rate limit, PostGIS connections), not merely because the fan-out is wide. A literal cap is checked at compile time (`FOREACH_LIMIT_NOT_POSITIVE`, `FOREACH_LIMIT_NOT_INTEGER`); an unresolvable cap **fails the run** rather than silently reverting to unbounded. A cap taken as a **parameter** treats `0` as unbounded (`width: Int = 0`), so one facet covers capped and uncapped — a literal `limit 0` is still an error. Add **`partial into NAME [max N]`** to let a fan-out finish when some iterations fail: each failed one becomes a record `{index, item, step, facet, error}` in the declared return NAME (`FOREACH_PARTIAL_UNKNOWN_RETURN`; the body may not also yield into it, `FOREACH_PARTIAL_RETURN_YIELDED`) and `+=` collects only the iterations that worked. Every iteration failing still fails the step, and `max N` fails it past N missing. To fan out over **pairs** of two lists, pair them first with `fw.list.Zip` (by position; different lengths fail) or `fw.list.Join` (by key; unmatched items returned as `left_only`/`right_only`).
- **Yield targets** must be the containing facet OR one of its declared mixins (`YIELD_INVALID_TARGET`).
- **Yielding from inside a `foreach` — use `+=` to AGGREGATE.** `yield F(xs += item)` accumulates across iterations (a scalar appends, a list extends, so a nested fan-out composes without wrapping); `yield F(xs = item)` *assigns*, so each iteration overwrites the last and the result is the **final** iteration's value. Both compile and every iteration's step still runs, so the bare form silently under-reports a fan-out (measured: 3 files → 1 digest vs 3) — the validator warns on it for step-derived values (`YIELD_FOREACH_OVERWRITES`); literals like `status = "partial"` are deliberate last-wins and not flagged. `+=` outside a yield is an error (`YIELD_APPEND_OUTSIDE_YIELD`). Aggregation follows **iteration order**, not completion order, so a fan-out's result is reproducible. For a fan-in over *artifacts* rather than returned values, order a later step with `after` and have it read the store.
- **`when` blocks need a default case, last** (`WHEN_MISSING_DEFAULT`, `WHEN_DEFAULT_NOT_LAST`); attach a `when` to the step it gates.
- **No truthy/falsy coercion** — comparisons return Boolean, and `&&`/`||`/`!` only accept Boolean operands.
- **Ordering comes from references — `after` is only for what the compiler can't see.** A step that consumes another's result is already ordered behind it; never write `after` for that (`AFTER_REDUNDANT`). Use `step = F(…) after a, b` **only** when the dependency is invisible — the producer wrote a shared cache/object store/scratch dir and no value flows — including fan-in after a `foreach`, where `after <fan-out step>` waits for every iteration. Same scoping as step references: same block, backward only (`AFTER_UNKNOWN_STEP`, `AFTER_FORWARD_STEP`, `AFTER_SELF`, `AFTER_CROSS_BLOCK`); targets are bare step names, never `step.field` (`AFTER_NOT_A_STEP`). The old workaround — passing an unread `dependency_signal` value — is **removed** (gone from all 7 domains and their docs); migrate legacy sources with `fw ffl migrate-after`. Start from [`examples/canonical/12-step-after.ffl`](examples/canonical/12-step-after.ffl). See [ffl-after-clause.md](docs/architecture/ffl-after-clause.md).
- **Steps that share LOCAL files** — label them `with Colocate(group = "name")` so they run on one scratch volume; one first step every other member depends on (`COLOCATE_NO_ENTRY`), at least two members (`COLOCATE_SINGLE_MEMBER`), a string-literal name (`COLOCATE_LABEL_NOT_LITERAL`), event facets only (`COLOCATE_ON_NON_EVENT`), one block per name (`COLOCATE_CROSS_BLOCK`). If the data can go through the object store instead, do that. See [ffl-colocate.md](docs/architecture/ffl-colocate.md).
- **Script environments** — `environment Name { language, requires }` (inside a namespace) + `in environment Name` on script-bearing declarations; absent = default env. `script { … }` braces take RAW code (a quoted string inside braces is a silent no-op). Rules: `ENV_UNKNOWN`, `ENV_MISSING_LANGUAGE`, `ENV_LANGUAGE_SCRIPT_MISMATCH`, `ENV_AT_TOP_LEVEL`. See [script-environments.md](docs/architecture/script-environments.md).

When adding a new validator check, give it a `rule_id` AND write the matching `docs/reference/rules/{rule_id}.md` in the same change. Coverage is currently exact (all 74 emitted rule_ids documented, plus `PARSE_ERROR`); the script that diffs them lives in [docs/architecture/mcp-context-engineering.md](docs/architecture/mcp-context-engineering.md).

## Standalone domain packages

Domain pipelines ship as separate pip-installable packages declaring the
`facetwork.domains` entry point (`DomainPackage`), discovered by
`fw runner start --domain <name>` and `fw ffl seed`. (In-repo teaching demos
under `examples/<name>/` are the separate "examples" family — `--example <name>`,
`example:` seed prefix; the pluggable `fwh_*` production pipelines are "domains".)
See `domain-template/` for the standalone package layout (incl. the **GitHub
topics convention** — tag every new `fwh_*` repo `facetwork` + `facetwork-domain`
+ its domain topics, and give it a one-line source→output description, so it
surfaces under `topic:facetwork` alongside the framework). To clone + install one
(or all) of the standalone domains, use the registry-driven helper:

```bash
fw install domain --list              # see what's registered
fw install domain anthropic --check   # clone, pip install -e, verify
fw install domain --all               # install every registered domain
fw install anthropic --all --check     # convenience wrapper for the
                                            # anthropic package — picks pip
                                            # extras (agent_sdk, mcp) and
                                            # reports env readiness
```

It clones into `~/fw_handlers/` (override via `--dir` or
`FWH_HANDLERS_ROOT`), `pip install -e`s each repo against the current
venv (auto-detected as `.venv/` if present), and the `--check` flag
confirms the domain surfaces in `facetwork.domains`'s entry-point
discovery.

The following domains have been extracted into their own repos and
surface as `--domain <name>`:

- [osm-geocoder](https://github.com/rlemke/fwh_osm) — production-scale OSM ingestion
- [osm-lz](https://github.com/rlemke/fwh_osm_lz) — pure-FFL workflow catalog over `fwh_osm`
- [noaa-weather](https://github.com/rlemke/fwh_noaa_weather) — NOAA GHCN/NDBC climate trends
- [jenkins](https://github.com/rlemke/fwh_jenkins) — CI/CD mixin composition demo
- [census-us](https://github.com/rlemke/fwh_census_us) — US Census ACS + TIGER
- [genomics](https://github.com/rlemke/fwh_genomics) — foreach fan-out, joint genotyping
- [sensor-monitoring](https://github.com/rlemke/fwh_sensor_monitoring) — sensor pipelines, RegistryRunner-first
- [anthropic](https://github.com/rlemke/fwh_anthropic) — wrappers for Anthropic surfaces (16 facets + `DocumentQA` composition workflow)
- [save-earth](https://github.com/rlemke/fwh_save_earth) — open environmental + infrastructure datasets → cached GeoJSON → MapLibre HTML maps
- [sentinel2-landchange](https://github.com/rlemke/fwh_sentinel2) — Sentinel-2 land-cover change → NDVI/classify → XYZ-tiled MapLibre map
- [conflict](https://github.com/rlemke/fwh_conflict) — UCDP armed-conflict world choropleth (5 metrics + displacement overlays)
- [osm-mapping](https://github.com/rlemke/fwh_osm_mapping) — OSM mapping-equity maps: "under-mapping vs population"
- [h1b](https://github.com/rlemke/fwh_h1b) — US H-1B visa approvals by state & county, FY2009-2023
- [health](https://github.com/rlemke/fwh_health) — disease-burden choropleths (US + world) incl. a 5-map NHSN respiratory time-slider family
- [migration](https://github.com/rlemke/fwh_migration) — world net-migration choropleth with year slider + play, 1960-2025
- [cancer](https://github.com/rlemke/fwh_cancer) — cancer gene-prioritization evidence graph (not a map): ranked, explainable per-type gene table from open genomics (TCGA/GDC, GTEx, intOGen)
- [congress](https://github.com/rlemke/fwh_congress) — US congressional (voting) districts colored by sitting-rep party (Census CD119 + congress-legislators)
- [amr](https://github.com/rlemke/fwh_amr) — antibiotic-resistance gene spread (country × year × species) from NCBI Pathogen Detection: world resistance-prevalence map (year slider + drug-class dropdown) + ranked gene × species table; ingests precomputed AMRFinderPlus calls (no assemblies)
- [pypsa-data](https://github.com/rlemke/fwh_pypsa_data) — PyPSA-Eur's data-retrieval layer as FFL: its `data/versions.csv` catalogue (59 datasets × primary/archive) drives ONE `foreach` over the built-in `fw.http.Fetch`, replacing **1,631 lines and 73 Snakemake rules** — the rules are near-copies because a rule's outputs are static. `Catalog`/`MirrorPairs` are the only handlers. Beyond parity: `retrieve.smk` has no checksum/`ancient()`/`protected()` and its rules declare no file inputs, so nothing can make an output stale; `VerifyMirror` compares the archive mirror against its primary (**58 pairs nothing checks**). ⚠️ Tested offline against a checked-in catalogue + ONE live 26MB fetch — a full run is several GB, none of it OSM
- [pypsa-earth](https://github.com/rlemke/fwh_pypsa_earth) — PyPSA-Earth's **OSM stage** as FFL (`build_shapes` → `download_osm_data` → `clean_osm_data` → `build_osm_network`): raw OSM power infrastructure → grid topology (buses/lines/converters/transformers). **3 rules of ~60** — the rest is sector coupling/solving and needs ERA5 + an LP solver. ⚠️ **No collapse ratio, unlike pypsa-data**: these are three distinct algorithms (2,168 lines), so it is ~1 facet per rule — exactly what the cost-of-change experiment predicted about `script:`-shaped rules. Handlers CALL upstream's `clean_data`/`built_network`, so the payload stays theirs — which surfaced that those cores are **not actually callable** (two module-globals + one attribute access that only Snakemake satisfies). Local-planet workarounds for both blocked sources: `shape_source="osm"` (GADM unreachable here) and `local_extracts` (serve earth_osm from our own planet split). NOT fleet-deployed — needs a checkout (`FW_PYPSA_EARTH_DIR`) + ~178 MiB of upstream deps
- [gridbuilder](https://github.com/rlemke/fwh_gridbuilder) — OSM power infrastructure (substations, transmission lines) → model-ready grid CSV/GeoJSON per country, for PyPSA-Eur/PyPSA-Earth. The **FFL equivalent of [PyPSA grid-builder](https://github.com/PyPSA/grid-builder)** (Snakemake), calling the same `earth_osm` extractor so the comparison is between orchestrators, not payloads — verified same-data against it (832 rows, 0 differing). Ports only the *retrieve* stage, which is all upstream implements. **Fleet-deployed** (`service: runner-gridbuilder`, `task_list: grid`) — verified 2026-09-01 running on all four hosts. ⚠️ Each retrieval downloads a regional PBF, so `FW_GRIDBUILDER_DATA_DIR` points the earth-osm cache at the mounted data volume: a container-local cache re-downloads every restart and grows the Docker VM disk, which is how a concurrent fan-out previously took Mongo down with it
- [county-atlas](https://github.com/rlemke/fwh_county_atlas) — a map per US county over one catalog-driven generic renderer (`layers.json` is the whole integration surface); the 3,167-county national fan-out completed 0-failed. Fleet-deployed (`runner-county-atlas`). Design + as-built: [county-atlas.md](docs/architecture/county-atlas.md)
- [livability](https://github.com/rlemke/fwh_livability) — equal-weight US county livability composite (ACS + CDC PLACES + FEMA NRI + EPA AQI) → choropleth + top-50 rankings. ⚠️ Census GEOIDs here are AFF-style (`0500000US…`), so a bare-FIPS join silently yields an empty result rather than an error
- [energy](https://github.com/rlemke/fwh_energy) — US energy trade + prices (EIA) → dashboard. Reads EIA's **bulk NDJSON zips** rather than the API, so it needs no API key
- [uspanel](https://github.com/rlemke/fwh_uspanel) — US state × year multi-source data panel (Census ACS/PEP + BLS); 1,020 rows, 2005–2024. Needs `CENSUS_API_KEY`; PEP migration components exist only for 2010–2019
- [gibraltar](https://github.com/rlemke/fwh_gibraltar) — *The Hollow Mountain*: measuring what OpenStreetMap **cannot** see. Gibraltar's and Jersey's tunnel networks, where OSM holds ~12% of 55 km of known galleries. ⚠️ Where no total is published it returns `None`, never `0.0` — an unmeasured quantity is not a measured zero
- [road-safety](https://github.com/rlemke/fwh_road_safety) — US fatal-crash RATE by state: NHTSA FARS fatalities over FHWA VM-2 vehicle-miles travelled; reproduces NHTSA's published 1.26 per 100M VMT for 2023. ⚠️ Fatal crashes only — not a dangerous-roads measure
- [tess](https://github.com/rlemke/fwh_tess) — an independent transit re-search of TESS 2-minute light curves: spline detrending with gated pre-whitening, then iterative BLS, scored on two references kept apart: SPOC's single-sector TCEs (agreement, false alarms included) and the TOI catalogue (planets). Sectors 1-13: **682 of 707** planets SPOC detected in the same sector found again (96.5%); **all 108 released sectors** searched by 2026-11-23 (56-108 untuned: 2,734 / 2,797 = 97.7%), and new ones as MAST releases them (`fw svc tess-update`); results page at `space/tess-sector1/` on the maps site (sectors 1-108). Signals no catalogue claims (no TCE, TOI, CTOI or confirmed planet at that period or a harmonic) are listed in the repo's `docs/unclaimed.md`, sorted by each star's own upside-down search and by repeats in independent sectors; 7 repeat with nothing upside down; followed up one by one, each is on a star that already has a TOI, and none is claimed as a planet. The steps are the CLI's own stages (`Plan` → `foreach SearchChunk` → `MatchSector`), so a workflow run and a CLI run write the same files. **Two years stitched** (sectors 1-13 + 27-39 or 14-26 + 40-55, SDE 18): 22 of 22 planets in range over three samples, 4.6% of no-TCE stars give a signal upside down. `tess.workflows.StitchedSample` runs a stitched sample on the fleet (`stitch.Plan` → `foreach stitch.SearchChunk`, observed + upside down in one step → 2× `stitch.Match`); 300 stars took 21.8 h over six hosts. Re-run three times on the fleet, a 140-star sample gave the same signals every time (SDE differing in the first or second decimal) in 12.3-14.9 h, against 11.3 h on the fastest host alone. Every CLI tool has a workflow (`FalseAlarms`, `Completeness`, `VetPlanets`, `TimeTOIs`, `BuildPage`; the repo's `docs/workflows.md`), each checked against its CLI to identical files, and the published page rebuilds from its 140 runs byte for byte ⚠️ A chunk of tens of stars per step for single sectors (a search is ~5 s, a step costs ~2.6 s), but 3 stars per step for stitches (a stitched star is ~1,000-3,500 s per pass). ⚠️ No `service`: runs on the generalist runner, and the OSM runners claim its chunks too because the image carries every handler
- [euclid](https://github.com/rlemke/fwh_euclid) — ESA Euclid DR1 on the sky. The archive counts its own catalogue (876.9M objects after spurious ones are removed) on a 10 x 10 grid per tile, one anonymous TAP query per tile, so nothing is downloaded in bulk; the counts become HiPS layers drawn by Aladin Lite over real sky imagery, with the brightest galaxies as measured ellipses when zoomed in. Also checks Euclid's labels on **6,715** spectroscopically confirmed quasars: 97% are detected, the photometric quasar flag is set for **none**, and Euclid's spectra call 8% quasars. Page at `space/euclid-dr1/` on the maps site. Steps: `Plan` → `foreach CountChunk`/`SampleChunk` (capped by `width`) → `BuildSky`. ⚠️ The archive sorts NaN above every number, the archive's description of `phz_classification` contradicts the data-product document, and class −1 has every bit set. ⚠️ No `service`: runs on the generalist runner
- unimatch (`fwh_unimatch`, private repo) — applicant profile → universities whose PUBLISHED admission requirements it satisfies (IPEDS Admissions + Institutional Characteristics): evidence-backed likely/target/reach bands and the unmet requirements, never an admission probability
- [peloton](https://github.com/rlemke/fwh_peloton) — group cycling photos → per-rider enhanced portraits (detect → crop → enhance; 16-bit TIFF, NEF→TIF)
- [groupphoto](https://github.com/rlemke/fwh_groupphoto) — posed group photos: deblur + glare/highlight correction + optional background replacement, one output per input

  ⚠️ `peloton` and `groupphoto` are **catalogued but deliberately skipped at image bake** (CV domains, heavy deps) — they run from a local checkout, not the fleet image. `energy`, `gibraltar` and `uspanel` are baked but carry **no `service`**, so they have no dedicated runner; their work is claimed by the generalist runner.

- [pds](https://github.com/rlemke/fwh_pds) — the NASA Planetary Data System archive through its registry (90.7M products, 9 archive sites): a **checksum audit** (a uniform random sample per site, drawn by sorting on MD5 from a random start, fetched and compared with the registered size + MD5) and **per-body coverage maps** from registry bounding boxes. First run, 360 products: **no corrupted content**; every failure was a locator problem (Cassini files moved one directory deeper on the rings node, about 1.8M registered URLs answering 404 for files that exist). Only 0.48% of products carry a bounding box, and `Mars`/`MARS` split Mars data in two under exact-match search. ⚠️ Data and label files are judged SEPARATELY (40% of sampled atmospheres-node labels no longer match the registry while the data verifies); a byte count is reported as *size only*, never as verified. Fleet-deployed via the generalist runner (fleet config v544, 7 hosts)

- [nfl](https://github.com/rlemke/fwh_nfl) — NFL players, teams and game predictions (not a map), shown in the dashboard at `/nfl`. Data comes from nflverse: every game since 1999 and every player-week of stats. Teams are rated with FiveThirtyEight's NFL Elo, without its quarterback adjustment, and the ratings are **scored against the betting line on the same games**. Out of sample (2015–2025, 3,028 games) it picks 64.2% of winners against the line's 66.1%, so it is useful but does not beat the market. A Monte Carlo of the rest of the season, using the league's real tiebreakers, gives playoff, bracket and Super Bowl odds. The tiebreaker code reproduces **48/48** real conference seedings since 2002, and a live test re-checks it. Predictions are **frozen before kickoff**, so the live record cannot use hindsight. `fw svc nfl-update --install` sets up the refresh (06:30 and 23:30 local, so a game day's finals show the same night); each run submits `nfl.publish.UpdateSite`, which updates the data and then republishes the static copy (~10 MB, 99 pages, deterministic so an unchanged day commits nothing) to the maps site under `nfl/` (`ffl/nfl_site.ffl`, through the census Pages publisher, so the host needs the fwh_census_us checkout; `--no-publish` = data only). ⚠️ The model cannot see quarterback changes or injuries. The two "combined ranking of points" tiebreak steps are not implemented; when one would have decided a tie, the code uses net points instead


- [sports](https://github.com/rlemke/fwh_sports) — the NBA, WNBA, MLB, MLS and NWSL from ONE engine: each league is a config (sources, Elo constants, tiebreakers, bracket), not code. Data is ESPN results: sportsdataverse's nightly extracts for basketball, and the soccer scoreboard, which answers **one date per request**, so a season is walked date by date. Also the MLB Stats API and American Soccer Analysis. No betting line is open for these leagues, so the model is scored out of sample against "home team" and "better record". It beats both everywhere: about 9 points over "home team" in basketball and 3 in baseball, but only 1.5–3 points over "better record" (NBA 65.2% vs 63.5%), but in soccer its most likely result is rarely a draw, so its Brier score is the fair comparison there. The tiebreakers reproduce the official seeds in every checked season, but the current formats are young: 2–6 seasons each. The WNBA publishes no league-wide seed, so it is checked on first-round pairings. Once a regular season ends, the official seeds are used, and real postseason results are never re-simulated. `fw svc sports-update --install` sets up the refresh (06:45 and 23:45 local): `sports.publish.UpdateAll` runs a `foreach` over the leagues, then makes ONE publish commit to `nba/ wnba/ mlb/ mls/ nwsl/` on the maps site (the host needs the fwh_census_us checkout). ⚠️ The NBA's unresolved Cup knockout games (ESPN's negative "TBD" team ids) are dropped until they are drawn

- [airisk](https://github.com/rlemke/fwh_airisk) — the **AI Risk Clock**: the ways AI could harm humanity (raw capability, loss of control, cyber and bio misuse, economic disempowerment, race dynamics), each paired with open, dated indicators — Epoch AI compute/cost/capability index, METR task time horizons, Cybench, Remote Labor Index, GPQA Diamond, OWID private investment, AI Incident Database reports by MIT risk domain, the Doomsday Clock and AI Impacts surveys. For each it reports the PACE (doubling time or yearly gain) over the last window against the window before — accelerating / steady / slowing — and renders a pace board, a paper whose numbers are filled in from the data at build time, and a data page with how each pace has itself changed. ⚠️ It deliberately computes **no probability of doom** (no data supports one), and no open series tracks the mitigation side (safety spend, safeguards, compute oversight), so the board shows how fast the drivers move, not whether the brakes keep up. `fw svc airisk-update --install` = daily 07:15, submits `airisk.publish.UpdateSite` (bundle `ai-risk/`; needs the fwh_census_us checkout). The "outages and hacks blamed on AI" list is curated in `data/events.json`; `fw svc airisk-events` runs `airisk.publish.RefreshEvents` **on request only** (no timer since 2026-12-11: work that spends API credits is never scheduled), in which Claude (Sonnet 5.5) with web search proposes additions and updates, each source must come from its own searches, and what passes goes to an overlay in the store (`events-auto.json`) marked on the page, never into the curated file (about $8 a run on Opus 5.5, measured 2026-12-11, so roughly half on Sonnet 5.5; the facet requires `ANTHROPIC_API_KEY`). The ~120 MB incident snapshot is stored under ONE name, so weekly snapshots do not accumulate

- [cookbook](https://github.com/rlemke/fwh_cookbook) — **The Low-Carb Kitchen** (not a map, though it has one): 206 low-carb recipes (112 desserts, plus mains, sides and BBQ sauces, rubs and marinades), each dairy-free as written or with a dairy-free swap for EVERY dairy ingredient. Recipes are JSON data validated at build time: the build fails on an unknown ingredient, a unit with no weight for that ingredient, a dairy ingredient with no swap, or a swap that still contains dairy. Nutrition per serving, as written and dairy-free, is computed from USDA FoodData Central SR Legacy (fetched with `fw.http.Fetch`). Sweeteners, coconut flour and dairy-free products are not in SR Legacy, so they use typical label values and are named on each recipe. Net carbs = carbs − fibre − sugar alcohols/allulose, with the polyol grams always shown. Each dish is pinned where its kind of dish comes from (116 places, 12 regions), and disputed origins say they are disputed. Dinner menus (Thanksgiving, Christmas, family dinner, outdoor BBQ) in `data/menus.json` give the dishes by course, batches per guest count, a plate total and a plan-ahead timeline; every nutrition table also carries a rough "not low-carb" estimate (`data/traditional.json`). Published once by `cookbook.publish.PublishBook` (bundle `cookbook/`; needs the fwh_cookbook and fwh_census_us checkouts). There is no timer, because SR Legacy is a frozen 2018 release. ⚠️ The recipes are **not kitchen-tested**, and the site says so

- [stocks](https://github.com/rlemke/fwh_stocks) — **paper-trading** stock-group tracker (not a map): factor screen + analyst consensus + optional LLM re-rank picks a group, entry prices are recorded, daily snapshots mark it to market, and close writes per-position and overall P/L **vs a benchmark**. Dashboard app at `/stocks`; pluggable `PriceProvider` (yfinance default, `stub` for offline tests); the full ranked candidate list is retained so unpicked names stay comparable

Full per-domain descriptions live in `domains.json` and each repo's README/CLAUDE.md.

**Every `fwh_*` repo carries an FFL example gallery.** Its README opens with an
"FFL at a glance" section (one short, runnable snippet against that domain's own
facets) linking to **`docs/ffl-examples.md`** — 6–9 complete, compile-checked
scenarios per domain: the minimal workflow, `$`-scoping, `foreach` fan-out,
`dependency_signal` sequencing, call-time mixins, `catch`, `when`, cross-domain
composition, plus a syntax cheat sheet. Point people there for "show me the
language" before the grammar reference. Keep the convention when adding a domain,
and re-check the blocks after changing a facet signature — every fenced ```ffl
block is meant to compile against the repo's own FFL (`fw ffl compile --check
--primary <block> --library <domain .ffl>`).

## Domain pipelines — tools / handlers / cache pattern

Every domain ingestion pipeline (osm-geocoder, noaa-weather, …) follows one contract: a `tools/` dir of Python CLIs + shell wrappers backed by `tools/_<pkg>_tools/`, FFL handlers that call into the same `_<pkg>_tools/` via a `handlers/shared/<domain>_utils.py` shim, and a sidecar-backed cache under `$FW_CACHE_ROOT/<namespace>/`. Canonical examples:

- [github.com/rlemke/fwh_osm](https://github.com/rlemke/fwh_osm) — OSM PBF → GeoJSON → tiles → HTML maps (standalone repo)
- [github.com/rlemke/fwh_noaa_weather](https://github.com/rlemke/fwh_noaa_weather) — NOAA GHCN → station CSVs → climate trends (standalone repo; `pip install -e ~/fw_handlers/fwh_noaa_weather`)

When building or modifying a domain pipeline, read [`agent-spec/tools-pattern.agent-spec.yaml`](agent-spec/tools-pattern.agent-spec.yaml) first — it defines the directory layout, CLI contract (argparse / stderr / stdout / exit codes), `_<pkg>_tools/` vs handler split, cache sidecar protocol, and test-writing rules.

---

## Full Technical Reference

*Everything below is detailed reference for contributors and operators.*

### Terminology
- **Facetwork**: The platform (compiler + runtime + agents)
- **FFL**: Facetwork Flow Language — the `.ffl` DSL for defining workflows
- **RegistryRunner** (recommended): Universal runner that auto-loads handlers from DB. Register handlers via `register_handler()` or the MCP `afl_manage_handlers` tool.

### Authoring roles

- **Domain programmers** write FFL to define workflows, facets, schemas, and composition logic — no Python needed.
- **Service provider programmers** write handler implementations (Python modules) for event facets.
- **Claude** can author both FFL definitions and handler implementations from requirements descriptions.

### Core constructs
- **Facet**: typed attribute structure with parameters and optional return clause
- **Event Facet**: facet prefixed with `event` — triggers agent execution
- **Workflow**: facet designated as an entry point for execution
- **Step**: assignment of a call expression within an `andThen` block
- **Schema**: named typed structure (`schema Name { field: Type }`) — must be defined inside a namespace

### Reserved task names

The `afl:` prefix is reserved for internal runtime tasks. User workflows, handlers, and external processes must **not** create tasks with names starting with `afl:`. The runner treats these as built-in protocol tasks with special dispatch and claiming logic.

Current internal tasks:
- `fw:execute:<WorkflowName>` — bootstrap task that starts a workflow execution (created by dashboard/CLI)
- `fw:resume:<FacetName>` — signals the RunnerService to resume a workflow after an external agent has completed a step (created by agent SDKs)

### Task claiming — a runner only takes tasks it can run

A runner **only claims tasks for facets it has a handler for**, plus the
`fw:execute` / `fw:resume` protocol tasks (every runner can bootstrap a
workflow and process resume tasks). `claim_task()` is name-filtered server-side
(exact match or `<name>:` prefix), so a runner never picks up a task outside the
set of names it polls for. A `--registry` runner advertises a facet only if its
handler module is *importable in that process* (`preload(verify=True)`), so in a
one-runner-per-example deployment each runner claims just its own example's
facets. If a task does land on a runner with no handler for it, the runner
releases it back to `pending` (with backoff) rather than failing it — it is
failed only after retries are exhausted, i.e. no runner in the fleet could
service it. See [docs/reference/runtime-impl.md §17.1.1](docs/reference/runtime-impl.md).

### Per-runner polling — runners do not contend

Each runner is an autonomous process; all coordination goes through MongoDB.
`claim_task()` is a single atomic `find_one_and_update` — there is no shared
in-process dispatcher, no leader, no queue lock. Two consequences:

- **Different filters → disjoint pools.** RunnerA polling for `osm.*` and
  RunnerB polling for `anthropic.*` issue different Mongo queries and never
  see each other's tasks. A 1000-task `osm` backlog adds zero latency to an
  `anthropic` claim.
- **Same filters → race, not queue.** When multiple runners can handle a task,
  they race on the atomic claim; exactly one wins, the rest get `None` and
  poll again. There is no fairness, no FIFO across runners — just per-poll
  first-come-first-served on whatever is pending.

Task creation is also lock-free: each task has a unique `uuid` and is written
once by its creator, so there's no write contention either. Opt-in per host
(`fw fleet set --claimer HOST,...|all|off`): a **claimer** container polls for
every runner there with ONE merged `claim_any`, hands each task over with an
ownership-gated write, and keeps a memory ledger so two big tasks cannot fit one
free gap; a runner that cannot reach it claims directly. See
[docs/reference/runtime-impl.md §17.1.3](docs/reference/runtime-impl.md).

### Task-list routing — derived from the facet namespace

Tasks carry a `task_list_name` for per-domain queue isolation (so a flooded
`osm` queue can't starve `anthropic` claims), and it is **derived from the
facet's top-level namespace** — never configured. The same intrinsic fact (the
qualified name) is used on **both** sides of the queue, so the label can't
desync from where the handler lives:

- **Producing** — a task for `osm.cache.Download` is tagged with list `osm`
  (`namespace_of`); submission tags the `fw:execute:<Workflow>` bootstrap with
  the workflow's namespace.
- **Consuming** — a runner polls the namespaces of the handlers it loaded
  (`namespaces_for`) plus its `--task-list` (default `"default"`, for shared/
  unnamespaced work). An `osm.*` runner polls `osm`.

A task is claimed only if it's on one of the runner's namespace lists **and**
the runner has its handler, so work always reaches a runner that can serve it.
Continuation tasks (`_fw_continue`) stay on a shared internal list every runner
polls (step-state-machine machinery, not handler work). There is **no**
`FW_WORKFLOW_TASK_LIST_MAP` and no `--task-list` plumbing for routing — the
namespace is the routing key. See
[facetwork/runtime/task_list_routing.py](facetwork/runtime/task_list_routing.py).

### Agent execution models
- **RegistryRunner** (recommended): auto-loads handlers from DB
- **AgentPoller**: standalone agent services with `register()` callback
- **RunnerService**: distributed orchestration with thread pool and heartbeat
- **ClaudeAgentRunner**: LLM-driven in-process execution via Claude API

### Language feature reference

Composition (mixins, implicit facets, andThen/yield/foreach, catch, prompt/script blocks) and expression syntax are specified in [docs/reference/language/grammar.md](docs/reference/language/grammar.md); start new FFL from [examples/canonical/](examples/canonical/).

### All commands

`fw help` / `fw <group>` are self-listing; the full build & run reference is [docs/reference/cli.md](docs/reference/cli.md).

### Environment configuration
Copy `.env.example` to `.env` to configure MongoDB, scaling, overlays, and data directories. All `scripts/` commands source `_env.sh` which loads `.env` without overriding already-set vars. See `docs/reference/cli.md` for the full variable reference.

MongoDB, HDFS, PostGIS, and the shared MinIO object store run on external/infra servers (defined in `/etc/hosts`): `afl-mongodb`, `afl-hadoop-hdfs`, `afl-hadoop-yarn`, `afl-postgres`, `afl-minio` — they are **not** managed by Docker Compose. `afl-minio` is the fleet-wide S3 endpoint default (`FW_S3_ENDPOINT=http://afl-minio:9000`); add an `/etc/hosts` entry on each server pointing it at the infra host (`<infra-host-ip> afl-minio`, where `<infra-host-ip>` is your fleet's infra host — the `FW_INFRA_IP` from `.env.fleet`). For Docker runner containers (which don't read the host's `/etc/hosts`), `docker-compose.fleet.yml` maps `afl-minio`/`afl-mongodb` to the infra host via `extra_hosts` (defaulting `FW_INFRA_IP` to the infra IP), and the bundled `docker-compose.full-stack.yml` exposes MinIO under the `afl-minio` network alias.

### Durable storage backend (cache + outputs)

Handler caches and outputs live on a backend selected by `FW_STORAGE` + `FW_DATA_ROOT`: `local` (a path such as `/Volumes/afl_data`), `hdfs://`, or `s3://` — AWS S3 or a self-hosted **MinIO**. On `s3`/`hdfs`, step payloads carry portable `s3://`/`hdfs://` URIs that any runner on any host can resolve, so a multi-server fleet needs no shared disk; object stores don't do partial writes, so handlers stage to a local scratch dir and finalize on close (keep `FW_OUTPUT_BASE`/`FW_LOCAL_SCRATCH` **local**).

`docker-compose.full-stack.yml` **bundles a MinIO service** and the OSM runners (`osm-geocoder`, `osm-lz`) default to it — durable cache + output go to `s3://afl-cache` (console http://localhost:9001, `minioadmin`/`minioadmin`), **no external disk**. The legacy local cache at `/Volumes/afl_data/cache` was migrated into the bundled MinIO with `scripts/lib/_helpers/_cache_to_minio_move.py` (host-driven, verify-before-delete, idempotent). Full setup, the env contract, and the cache-migration recipe live in [docs/operations/deployment.md](docs/operations/deployment.md) → **S3 / MinIO Integration**.

### Multi-server operation + fleet

⚠️ **`.env.fleet` does not configure fleet-managed runners.** `fw fleet agent`
builds its compose environment from **`fleet_config` in Mongo** — Mongo/S3
endpoints and credentials, `FW_DATA_DIR`, `FW_OSM_REPLICAS`, the image tags,
`FW_SERVER_GROUP`, `FW_REGISTRY_RUNNER_ARGS` and `FW_OSM_OFFLINE` — and writes
only those to the temp env file it hands to compose. It never reads
`.env.fleet`. Every `${VAR:-default}` in the compose files that is NOT on that
list therefore resolves to its **default**, not to what `.env.fleet` says. Add a
new knob by teaching `fleet_config` + the agent about it (as `--osm-offline`
does), never by putting it in the file. `.env.fleet` is read
by `fw runner start`, `fw mode`, and the fleet-agent *wrapper* (for `--mongo` /
`--data-dir`) — so a value there governs a locally-started runner while a
fleet-managed one silently ignores it. This cost real debugging time:
`FW_OSM_OFFLINE=1` sat in `.env.fleet` looking like active enforcement while
every fleet container ran with it empty. To change what fleet runners get,
change `fleet_config` (`fw fleet set`), not a file.


There is no "master": infra services (MongoDB, MinIO, Dashboard) are URL-addressed only, and every Facetwork server is a homogeneous, stateless, leaderless runner — any runner with Mongo access can seed (`fw ffl seed`). Remote DB access (bind `0.0.0.0`, `/etc/hosts` entries for `afl-mongodb`/`afl-postgres`), the fleet controller (`fw runner start --fleet`, `fw fleet set/status/secret`, `fw fleet agent apply|watch`), joining a new server, and the one-box simulation (`fw fleet simulate`) are all in [docs/operations/deployment.md](docs/operations/deployment.md) and [docs/operations/join-fleet-from-new-server.md](docs/operations/join-fleet-from-new-server.md).

Set `ANTHROPIC_API_KEY` to enable live Claude API calls for prompt-block event facets. Set `FW_POSTGIS_URL` (e.g. `postgresql://afl:afl@afl-postgres:5432/afl_gis`) for PostGIS imports — without it the importer falls back to a hardcoded default that may not match your setup.

### Runner resilience tuning

| Variable | Default | Description |
|----------|---------|-------------|
| `FW_REAPER_TIMEOUT_MS` | `120000` (2min) | Dead-server detection threshold |
| `FW_STUCK_TIMEOUT_MS` | `1800000` (30min) | Stuck-task watchdog timeout |
| `FW_TASK_EXECUTION_TIMEOUT_MS` | `900000` (15min) | Per-task execution timeout; timed-out tasks reset to pending |
| `FW_LEASE_DURATION_MS` | derived: `max(5min, execution_timeout + 1min)` = **16min** by default | Task lease; renewed by handler heartbeat. The 5min is only a *floor* — the lease must outlast the execution timeout so the owning runner's watchdog resets a wedged task before another runner's lease-expiry reclaim runs it a **second time**. An explicit value below that floor is **clamped up** (with a one-time warning) rather than honoured: it's a correctness invariant, not a preference. See [paper-timeout-interactions.md](docs/thesis/paper-timeout-interactions.md) §4.1 |
| `FW_REQUIRE_REPLICATED` | unset | Refuse to start against a **standalone** MongoDB (a production profile). Independently of it, every `MongoStore` refuses `w=0` on any topology and a below-majority write concern on a replica set/sharded cluster — an acknowledged claim must survive a step-down. Standalone is otherwise a one-time warning. See [execution-semantics.md](docs/reference/execution-semantics.md) §5.1 |

Examples/domains can override these defaults — local examples via a `runner.env` file in their directory, standalone domain packages via `runner_env={...}` on their `DomainPackage`. The `start-runner` script applies them automatically. Handlers that perform blocking I/O (where heartbeats cannot fire) should register with `timeout_ms=0` and rely on the global execution timeout instead.

### MCP server

The MCP server (`python -m facetwork.mcp`) exposes FFL compiler tools, runtime management, and a PostGIS query tool. Configure it in `.mcp.json` for Claude Code integration.

**Facet capability index** (`fw_capabilities`): the facet-level analogue of `fw_catalog_search` (which finds workflows). Searches the deployed/seeded facet library plus the shipped built-in `fw.*` facets (always indexed, since every runner serves them) — or an FFL `source` snippet you're authoring — and returns ranked facets `{qualified_name, purpose, signature, params, returns, namespace, is_event, effect, cost}` so an LLM discovers composable primitives by *intent* ("what operates on a GeoJSON path?", "reverse geocode") instead of guessing names. Facets may declare **effect/cost** via `with Effect(kind="pure"|"external"|"io")` / `with Cost(tier="free".."expensive")` mixins (cost is also inferred from a `with Timeout(minutes=…)`); `fw_capabilities(effect=, max_cost=)` filters on them so the composer prefers pure/cheap primitives and sees which steps hit an engine. Built from the compiled FFL (`emit_dict` / a flow's `compiled_ast`) by `facetwork/capabilities/`; pairs with a domain tag vocabulary (e.g. `osm.Vocab.ResolveTag`, NL term → `key=value`) for NL→tag, together turning compose-a-workflow into *lookup-then-compose*. See [docs/architecture/composable-facet-library.md](docs/architecture/composable-facet-library.md) §6.

**Reuse-first catalog matching** (`fw_catalog_match`): the workflow-level counterpart — before authoring, match an NL `request` against the catalog **by intent** (each revision's authoring `summary`, weighted over title/tags/description/facets) and get a `reuse` / `review` / `author_new` verdict + the best candidate's `param_schema` to fill. Reuse an existing workflow (run via `fw_catalog_run`) instead of re-authoring; a miss → author one, which then joins the catalog. See `CatalogService.match`.

**PostGIS query tool** (`afl_postgis_query`): runs read-only SQL against the OSM database. Write operations are blocked at two levels (SQL keyword filter + `default_transaction_read_only=on`). Schema:
- `osm_nodes` (osm_id, region, tags JSONB, geom Point)
- `osm_ways` (osm_id, region, tags JSONB, geom LineString)
- `osm_import_log` (region, node_count, way_count, imported_at)

Tags are JSONB — query with `tags->>'key'` or `tags?'key'`. Common tags: `amenity`, `shop`, `highway`, `building`, `name`, `cuisine`. Use `ST_*` functions for spatial queries.

osm2pgsql-compatible views (zero-storage, auto-created by `ensure_schema`):
- `planet_osm_point` — nodes with flattened tag columns (name, amenity, shop, highway, building, tourism, place, etc.)
- `planet_osm_line` — ways with flattened tag columns (highway, railway, waterway, surface, lanes, etc.)
- `planet_osm_roads` — filtered ways where `highway` or `railway` is present

### Step recovery actions

The dashboard step detail page has four recovery actions (Retry / Retry All Errors / Reset Block / Re-run From Here) — see [docs/reference/dashboard.md](docs/reference/dashboard.md). **Re-run From Here** is the primary tool after changing data or handler code: downstream steps are deleted and cleanly re-created. It lives in `facetwork/runtime/rerun.py` and is also the MCP tool `fw_rerun_step`.

### PostGIS data management + local-first import

Moved to the `postgis-import` skill (`.claude/skills/postgis-import/SKILL.md`) — vacuum/tune/kill-vacuum and the disposable local import instance (`FW_IMPORT_POSTGIS_URL`).

### Workflow repair

When a workflow gets stuck (e.g. after server restarts, MongoDB downtime, or premature runner completion), use `repair-workflow` to diagnose and fix all issues at once:

```bash
fw maint repair-workflow <runner_id>         # apply repairs
fw maint repair-workflow --dry <runner_id>   # preview without changes
```

Also available as a dashboard button ("Repair Workflow" on workflow detail page) and MCP tool (`afl_repair_workflow`).

The repair performs seven checks:
1. **Runner state** — if completed/failed but has non-terminal work (or the repair
   re-queued some), resets to running. ⚠️ Judged LAST, after the steps are reset:
   reopening first let a live runner see the still-errored root and fail the run again
   in the same second (2026-12-18, a sports publish that then completed all 209 tasks and
   still read `failed`). A failed run whose root step completed and whose work is all
   terminal is corrected to `completed`. `fw maint dead-letters --retry` goes through the
   same path (`MongoStore.retry_dead_letters`), so it now resets the step + ancestors and
   reopens the run instead of re-enqueuing only the task
2. **Orphaned tasks** — running tasks on dead/shutdown servers → pending
3. **Transient step errors** — connection/timeout errors → retry (EventTransmit)
4. **Ancestor blocks** — resets errored ancestors so execution resumes
5. **Dead-lettered tasks** — re-enqueued with the retry count reset, steps + ancestors fixed
6. **Inconsistent steps** — steps marked Complete but with failed tasks → reset to EventTransmit
7. **Stranded block steps** — every task terminal, nothing errored, yet block-level steps
   never cascaded, so the runner stays `running` indefinitely. Checks 1–6 all look
   elsewhere, so this state used to report *"No issues found"*: the national
   county-atlas fan-out sat like that for **49 hours** with 3,290/3,290 tasks complete
   and 314 steps at `blocks.Begin`/`block.execution.Continue`. Detection is
   conservative — it requires EVERY task terminal, excludes `EventTransmit` (that means
   "awaiting a task"), and ignores steps younger than 15 min so a live cascade is never
   mistaken for a stall. It also terminalises the runner once every step and task is
   terminal, so a repaired run stops showing as active. The CLI exits non-zero if it
   detects stranded steps it could not resume.

All three surfaces — CLI, dashboard button, `fw_repair_workflow` MCP tool — go through
`facetwork.runtime.workflow_repair.repair_workflow`, which is where the resume lives
(the store only *detects* check 7; advancing a step needs the evaluator, which the
persistence layer must not import). Call that helper, never `store.repair_workflow`
directly, or the surface will report stranded steps without fixing them.

**Preventative**: Runners now verify all tasks are terminal before marking a workflow as completed (`dead_letter` counts as terminal, so a run that completes with a dead-lettered task — `catch`, `foreach … partial` — finishes at once).

### Resource-aware claim routing

A runner claims only work it can actually finish. A task may carry a resource
floor (`requires: {memory_gb, scratch_gb, …}`); a runner advertises its
**measured** capacity (`resources` on its server record, read from the cgroup
limit inside a container — the number the OOM killer enforces); `claim_task`
filters. This is the third capability dimension alongside `environment_hash` and
`required_features`, and follows their contract exactly: **absent means
unconstrained**, so it is inert for work that does not use it.

Motivating measurement (2026-08-26): a laptop (7.75 GiB Docker VM) and the infra host
(13.63 GiB) are BOTH in the `heavy` server group, so group-based placement could
not tell them apart. The laptop claimed a German Kreise split, OOM'd at a 5.8 GB
budget, failed, and only then retried onto the infra host. A floor of `memory_gb=10`
skips the laptop at claim time instead.

Set a floor with a `Requires` mixin, on the facet or at the call site (call site
wins, exactly like `Timeout`). Values may be literals or reference one of the
step's OWN params — which is what makes a requirement **dynamic**:

```
probe = osm.Probe(region = $.region)                 => (size_gb)
split = osm.Split(gb = probe.size_gb) with Requires(memory_gb = "$.gb")
```

A task is created only AFTER its upstream steps complete, so by then the params
are resolved to values and the requirement is data, not an expression to
evaluate at claim time.

⚠️ **A requirement nothing can meet is a new way to disappear** — such a task is
never claimed, never errors, never dead-letters. `fw maint unsatisfiable`
compares pending tasks against every live runner on **both routing dimensions** —
the resource floor in `requires` AND the `environment_hash` of a script task —
and exits **1** when it finds one. ⚠️ The environment dimension was added
2026-09-02 after it stranded three rollouts: an `environment` declared outside
`examples/canonical/` was never baked (the Dockerfile copied only that dir), and
`fw.file.FileOps` survived in images purely as a **stale cached layer** that the
first invalidating change removed. In both cases script tasks carried a hash no
runner advertised, sat pending forever, and this check said "OK" because it was
looking at the wrong field (**2** = could not tell, e.g. no live servers — so an offline fleet
does not cry wolf). A dimension name no runner advertises declines everywhere by
design; that is reported rather than silently ignored.
⚠️ **Capacity is not availability.** Runners claim against
`min(capacity, free-now)`, so a floor that fits some host's capacity can still
wait forever if idle runners hold the memory (measured 2026-10-16: a 13 GB zoom
build pending 111 min, zero tasks running, this check said OK). Runners now
publish live free memory on every heartbeat (`servers.free_resources`), and a
memory-floored task waiting longer than `--starved-minutes` (60) with no
capable host having it FREE is reported **STARVED** (exit 1). Judged only when
every capable host reports a fresh reading — an old-image host may have the
memory free, so it yields no verdict rather than a false alarm.

⚠️ **CPUs are booked.** A `cpus` floor is offered capacity MINUS the
`requires.cpus` of every task running on that host (`cpus_held_on_host`, by
`server_name`; the claimer does it for the whole host, a runner claiming
directly does it itself). Before this, capacity alone was checked and a 12-CPU
host ran ten 8-CPU stitched searches at once (measured 2026-11-14, chunks 8x
slower than on an unloaded host). So a `cpus` floor now means "this many CPUs
of mine": declare what the step actually uses (`Requires(cpus = "$.workers")`),
not a large number to keep it off small hosts, or the host runs fewer copies
than it could. `FW_CLAIM_LIVE_CPUS=0` = capacity-only. A host that is also
someone's desktop keeps cores for itself with `fw fleet set --cpu-reserve
HOST=N` (runners advertise their cores minus N, and respect a container
`cpu.max`): measured 2026-11-19, the fastest host ran at load ~21 on 16 cores
once placement kept all its slots full, and its desktop tools stalled. See
[task-flow.md §6.5](docs/reference/task-flow.md).

⚠️ **Slow hosts can hold the last tasks: `with Placement(prefer = "fast")`.**
A slower host claims such a task only if it would finish it before the hosts
faster than it could get to it (the HEFT earliest-finish test). It uses
handler times measured per host and stored in `task_timings`, and
`cpus // requires.cpus` slots per host. So a long queue uses every host, and
near the end of a run only the fast ones take work. Measured 2026-11-17: one
star-pass of the stitched TESS search took 635 s on the fastest host and
1,772-4,481 s on the other four. With chunks spread evenly, the run ended
waiting about 7.5 h per chunk on the slowest host. A host with no timing yet
claims as before, and the fastest host never declines.
`FW_CLAIM_PLACEMENT=0` = off. See
[task-flow.md §6.6](docs/reference/task-flow.md).

⚠️ Advertised capacity is **static per process** and does not account for what a
runner is already doing, so it is a floor against catastrophic placement, not a
scheduler. Real numbers: BuildAdminSet's own adaptive batcher measured
3.76 GB/region against a *starting estimate* of 2.15 GB — off by 75%.

### Dead letters — the failures that stopped telling you

`fw maint dead-letters` reports tasks that exhausted their retries and were then
forgotten. `repair-workflow` can re-enqueue them, but it is invoked per workflow
by someone who already suspects a problem; nothing asked the standing question
*is anything dead and unattended?*

The cost of that gap, measured: a `DownloadNuclearReactors` task met ONE
transient `503 HeadObject` from the object store (MinIO was **not** down — seven
other tasks completed in the same window), retried five times, dead-lettered,
and sat untouched for **ten days**. A single retry then completed it in seconds.
The first sweep found **27 dead letters across 19 facets**, the oldest 22 days.

- A failed iteration of a completed `foreach … partial into NAME` is listed
  as an **accepted gap** and never fails the check — the workflow already
  recorded it in a declared return.
- Exit **0** if nothing is forgotten, **1** if any is older than 24h. Recent ones
  are shown but do not fail the check — a noisy check gets ignored, which is how
  the ten-day-old one survived in the first place.
- **Reports; does not retry.** A dead letter has already proved it fails, so
  re-driving the set unattended would spend the budget again on whatever is
  genuinely broken and bury the transient ones worth rescuing.
  `--retry <facet>` is the deliberate act, with the error in front of you.
- Retry resets `retry_count` and clears `server_id`, not just the state:
  otherwise the task dead-letters again on its first hiccup and reads as "the
  retry did not work" rather than "it was never given a budget".

### Workflow statistics — where a run actually spent its time

`fw maint workflow-stats <runner_id> [--events N] [--json]` reports, for a
finished or running workflow: the servers that took part, wall time and busy
time per server (with a parallelism ratio), task and error counts, the facets
each host ran, and optionally the per-host event timeline.

Two things it does deliberately, because both were wrong in the obvious
implementation:

- **Attribution follows the CLAIM HISTORY, not `task.server_id`.** That field
  holds only the LAST holder, so a task reclaimed after a timeout would credit
  all of its time to whichever host happened to finish it. The `Task claimed`
  step-log lines carry the full sequence, so time is split across the hosts that
  actually held it, and tasks with no claim line are reported as
  `(unattributed)` rather than assigned to a guess.
- **Capacity is not usage.** Facetwork records what a server ADVERTISES
  (`servers.resources`, what the claim router matches on); nothing samples RSS
  or disk during a handler. So advertised capacity is labelled as such, and
  peak-memory / transfer figures are PARSED FROM HANDLER LOG TEXT where a
  handler chose to log them (osm's adaptive batcher does; most facets do not).
  The report says plainly what is not measured. Peak is shown with the median
  beside it and flagged when within 15% of the advertised ceiling — a run whose
  median is 8.7 GB can still peak at 20.4 and OOM a 14 GiB VM.

### Terminating abandoned workflows

For runs that retry/repair can't recover (e.g. a test that failed at the
handler layer because of a missing API key or removed binary), use
`fw maint terminate-workflow` to mark the runner, all non-terminal steps,
and pending/running tasks as terminal so the stuck-step sweep stops
re-processing them.

```bash
fw maint terminate-workflow <runner_id> [<runner_id> ...]
fw maint terminate-workflow --workflow osm.UnitedStates.analysis.AnalyzeRegion  # all stuck runs of this workflow
fw maint terminate-workflow --workflow Foo --workflow Bar --dry                 # preview
```

Use this only after deciding the work isn't recoverable — `repair-workflow`
is the right call for transient failures.

### Graceful runner shutdown
Use `fw runner drain` instead of `fw runner stop` when you need running tasks reset to pending. Each drained task gets a step log entry for audit visibility.

### How Claude should build and review

**Proactive design review:** When building or modifying any component, apply distributed systems best practices (Kleppmann, Nygard, Temporal) proactively. Before implementing, flag design decisions that violate known patterns — don't wait for bugs to surface. Specifically:
- For every state transition: "what if this crashes halfway?" Design the recovery path.
- For every timeout: make it heartbeat-aware. Distinguish start-to-close from last-activity.
- For every retry: add a max count and backoff. No infinite loops.
- For every shared resource (thread pool, connection, queue): consider isolation/bulkheads.
- For every log message at WARNING+: include a qualified human-readable name, not just IDs.
- For every ID: distinguish definition IDs (shared/immutable) from execution IDs (unique per run).
- For every network binding: default to `0.0.0.0`, not `127.0.0.1`.
- For every error handler: never silently return empty defaults. Fail explicitly or re-raise.

**Domain research before implementation:** Before building any handler, workflow, or integration, research the domain's established best practices, data models, and known pitfalls. For example:
- OSM/geospatial: osmium processing patterns, PostGIS indexing strategies, coordinate system conventions, bulk import best practices (COPY vs INSERT, WAL tuning, autovacuum management).
- Genomics: GATK best practices, reference genome conventions, VCF format requirements.
- Financial/risk: market data vendor conventions, time series storage patterns, numerical precision requirements.
- ETL/data pipelines: idempotent loads, schema-on-read vs schema-on-write, backfill strategies.

Apply this research to the design before writing code. Flag domain-specific constraints that affect architecture (e.g. "PostGIS bulk imports should disable autovacuum during load" or "OSM PBF files must be processed in a single pass — no random access").

See `docs/architecture/lessons-learned.md` for the full catalogue of requirements and the future roadmap.

### How Claude should review changes

**Language/compiler correctness:**
- Parsing errors must include line/column
- Grammar must be LALR-compatible (no conflicts)
- AST nodes must use dataclasses
- Emitter output uses `declarations` only (not categorized keys)

**Testing requirements:**
- All grammar constructs must have parser tests
- Error cases must verify line/column reporting
- Emitter must round-trip all AST node types

**Code quality:**
- Type hints on all functions
- Docstrings on public API
- No runtime dependencies beyond lark (dashboard, mcp deps are optional)
