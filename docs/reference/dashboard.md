# Dashboard (v3 UI)

The Facetwork dashboard is a FastAPI + Jinja server-rendered web app for running
and monitoring workflows. It runs on **http://localhost:8080** (`python -m
facetwork.dashboard`).

The current UI is **v3** and it is the default — opening `/` redirects to
`/v3/workflows`. Every page lives under `/v3/…` and shares one shell
(`templates/v3/base.html` + `static/v3.css`): a left sidebar (navigation + app
switcher + acting-as footer), a top bar (breadcrumb, page actions, density and
theme toggles), and the page body. Theme (dark/light) and density are persisted
in the browser.

> The older **v2** UI and the original non-prefixed page routes have been
> removed. v3 fully supersedes them. The only pages still served outside `/v3`
> are `/namespaces` and `/sources` (no v3 equivalent yet); the JSON `/api/*`
> endpoints, the SSE log streams, and all the POST action endpoints
> (retry/rerun/cancel/…) remain unchanged and are what v3 calls under the hood.

## Navigation

The sidebar is grouped:

| Group | Item | URL | What it shows |
|-------|------|-----|---------------|
| — | **Runs** | `/v3/workflows` | All workflow runs grouped by namespace, with **Running / Completed / Failed** tabs and a name filter |
| — | **Library** | `/v3/flows` | Compiled FFL flows (namespaces/facets/workflows); each row shows when the flow was created |
| — | **Catalog** | `/v3/catalog` | Reusable, versioned workflows/libraries you can run |
| — | **Approvals** | `/v3/approvals` | `fw.human.Approve` steps waiting for a person (oldest first) and a **Decided** tab (who, when, comment). Anyone can look; the Approve/Reject buttons need the `approve` right, and the decider recorded is the acting user, never a form value. A second decision is refused and names who decided first. The payload is shown as JSON text, never rendered or opened. See [ffl-human-approval.md](../architecture/ffl-human-approval.md) |
| — | **Filters** | `/v3/filters` | The global Flow/Workflow filter page (see below) |
| Infrastructure | **Servers** | `/v3/servers` | Runner processes, health, what they're handling |
| Infrastructure | **Handlers** | `/v3/handlers` | Registered event-facet handlers |
| Infrastructure | **Fleet** | `/v3/fleet` | Infra services (MongoDB/MinIO/Dashboard, by URL) + runner roles — there is no master |
| Infrastructure | **Tasks** | `/v3/tasks` | The task queue across runners |
| Infrastructure | **Events** | `/v3/events` | Event-facet work (tasks dispatched to agents) |
| Infrastructure | **Infra** | `/v3/infra` | Links out to the MinIO console (:9001) + mongo-express UI (:8081); URLs derive from the request host or `FW_MINIO_CONSOLE_URL`/`FW_MONGO_UI_URL` |
| Data | **Output** | `/v3/output` | Browse handler output / cached artifacts |
| Data | **PostGIS** | `/v3/postgis` | PostGIS database summary |
| Access | **Users** | `/v3/users` | User management + the **acting-as** selector |
| Access | **Teams** | `/v3/teams` | Team management and membership |

Deep pages: a run's detail (`/v3/workflows/{id}`) shows a live execution graph,
step logs (streamed via SSE), and recovery actions (Pause/Resume/Cancel/Repair,
and per-step Retry/Re-run/Reset). A single step is at `/v3/steps/{id}`. New runs
start at `/v3/workflows/new`.

### Click-through navigation

Every runtime list is click-through — rows show a hover chevron (›) and link to a
detail page, so you can traverse the whole runtime graph by clicking:

| From | Row links to |
|------|--------------|
| **Runs** (`/v3/workflows`) | the run detail (`/v3/workflows/{runner_id}`) |
| **Events** / **Tasks** | the event/task's **step** (`/v3/steps/{step_id}`) — parameters & returns, mixin marker, live logs, duration/heartbeat, workflow; bootstrap rows with no step fall back to the run |
| **Servers** (`/v3/servers`) | the **server detail** (`/v3/servers/{server_id}`) — identity, the script **environments** it provides, the handlers it serves, its tasks |
| **Handlers** (`/v3/handlers`) | the **handler detail** (`/v3/handlers/{facet_name}`) — registration (module/entrypoint/timeout/version), the live servers serving the facet, recent tasks |
| **Fleet hosts** | that host's runner processes (`/v3/servers?host=<host>`) |
| **Fleet roles** | the role's namespace handlers (`/v3/handlers?ns=<namespace>`), or — for roles with no namespace (e.g. ffl-runner) — its runner processes (`/v3/servers?group=<role>`) |

The Servers page also carries a **Script environments** panel — fleet-wide
coverage of the environments in [script-environments.md](../architecture/script-environments.md).
Each row is a manifest hash: green with the providing runners/hosts when at
least one live runner advertises it, **red** when none does. The red rows are
the ones to act on: an environment is a claim-routing dimension, so a pending
script task whose hash nobody provides is never claimed and never fails — it
just sits there. The count column is how many pending tasks are waiting on that
hash. Coverage is computed over live runners regardless of the tab/host filter.
Fix a red row by materializing the environment on a host (`fw install check
--install`, or `fw ffl bake-envs`) or by rolling out an image that bakes it.

The detail pages **cross-link** (server ↔ its handlers ↔ the servers serving them ↔
step detail), and the Servers page supports `?host=` and `?group=` filters
(reachable from the Fleet page). Fleet roles resolve their namespace from the
fleet config's `task_list`, falling back to the domain catalog (`domains.json`) so
every domain runner role is clickable.

### App switcher (domain dashboards)

The sidebar's app switcher (top, under the brand) flips between **Platform**
(the table above) and the domain "apps", each on the same v3 shell:

- **Census Maps** — `/census/maps`
- **Site Selection** — `/site-selection/`
- **Climate Trends** — `/climate-trends/`
- **Stock Groups** — `/stocks/`
- **NFL** — `/nfl/`: this week's games with the model's and the betting line's
  view side by side, the projected playoff bracket and every team's odds, a page
  per team (schedule with win chances, rating since 1999, season-by-season
  results, roster) and per player (career, postseason, game log), and
  `/nfl/model`, which shows how good the predictions have been. Data comes from the
  [`fwh_nfl`](https://github.com/rlemke/fwh_nfl) domain (`nfl_*` collections).
  The Update / Re-simulate / Re-run backtest buttons submit `nfl.workflows.*`
  runs. Nothing on the page writes to the database directly.

## Global filters

The **Filters** page (`/v3/filters`) sets filters that **persist** (in an
`afl_filters` browser cookie) and are applied automatically whenever you view
**Library** (Flows) and **Runs** (Workflows). It has two sections:

**Flows** (applies to `/v3/flows`)
- **Teams** — multi-select; pick several. None selected = **Any team**.
- **Author** — single-select, with **Any author**.
- **Created** — date range (from → to); blank = **Any date**. Backed by the
  flow's real `created_at` (stamped at publish time; legacy flows fall back to
  their earliest workflow date).
- **Tag** — single-select, with **Any**.

**Workflows** (applies to `/v3/workflows`)
- **Teams** — multi-select.
- **Workflows** — the workflows belonging to the selected teams (the list
  filters client-side to the chosen teams); none = **Any workflow**.
- **Ran by** — the runner user who ran it, single-select with **Any user**.
- **Run date** — date range for when the workflow was run.
- **State** — Any / Running / Completed / Failed.
- **Purpose** — Any / production / beta / test / …

Every single-select offers **Any**, and an empty multi-select or blank date
means Any — so with no filters set, both lists show everything. **Apply
filters** saves the cookie; **Clear all** resets it. When a filter is active,
the Library and Runs pages show a banner summarizing it with **Edit** / **Clear**
links, and the Runs tab counts reflect the filtered set.

Filters are evaluated server-side in
[`facetwork/dashboard/viewfilters.py`](../../facetwork/dashboard/viewfilters.py)
(cookie parse, flow/runner matchers, option-list builder) and applied in the
`flows_v3` and `workflow_list_v3` routes.

## Users, teams, and "acting as"

The **Access** group manages identities. Each user has an email, name, teams,
a default team, and optional **rights** (per-user capability grants — e.g.
`delete_runs` gates run deletion and `approve` gates deciding approvals; both
granted via checkboxes on the user form). ⚠️ Before the first password exists,
the acting-as cookie is attribution only, so the `approve` right is a guard rail
there, not a security boundary — the same as `delete_runs`.
Teams have a leader and members. These are the same identities used by the run
form's team tagging and by the global filters' author/runner-user selects.

**Signing in.** Browsers authenticate at `/login` (email + password; the first
sign-in for a user sets their password — stdlib scrypt hash on the user
document). A successful login sets a signed `fw_session` cookie which (a)
resolves the acting identity for attribution and rights checks and (b)
satisfies the mutation guard, so logged-in humans never handle
`FW_DASHBOARD_TOKEN` (that bearer token remains the machine path for
CLI/scripts). Sessions are signed with `FW_DASHBOARD_SECRET` (falls back to
`FW_DASHBOARD_TOKEN`; with neither set, sessions reset on dashboard restart).

**Auth activation & the legacy acting-as selector.** Until the FIRST password
exists anywhere, the dashboard keeps the historical no-auth behavior: the
acting-as footer link / **Act as** button set a plain identity cookie
(attribution only, no access control). The moment any user sets a password,
identity comes from login sessions only — the acting-as cookie no longer
confers identity, closing dropdown impersonation of rights holders.

## Implementation notes

- v3 routes: `facetwork/dashboard/routes/v3/` (registered in
  `routes/__init__.py`). They reuse shared view-data builders in
  `facetwork/dashboard/viewdata.py` and helpers in `helpers.py`.
- The dashboard image is a local build (`docker/Dockerfile.dashboard`); redeploy
  with `docker compose -f docker-compose.full-stack.yml build dashboard` then
  `up -d --no-deps --force-recreate dashboard`.
- Flow `created_at` is stamped once at publish time by `MongoStore.save_flow`
  and preserved on later saves; all publish paths (catalog publish, CLI submit,
  example seeding) go through it.
