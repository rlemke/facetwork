# Facetwork compared with Temporal, Camunda, Airflow, Dagster, Prefect, Snakemake and Nextflow

*Written 2026-12-21. Statements about the other engines carry a link and are
taken from their own documentation and release notes, read on that date. A
release stage (preview, GA) is the vendor's label. Statements about Facetwork
come from this repository. The measurements in §3 are the ones the thesis
experiments made. No Temporal, Camunda, Airflow, Dagster or Prefect workflow has
been written and timed here, so nothing in this document is a measured
comparison with those five.*

Related comparisons: [comparison-to-production-platforms.md](../operations/comparison-to-production-platforms.md)
(Hadoop, Spark, Kubernetes: the deployment machinery),
[comparison-to-comfyui.md](comparison-to-comfyui.md) (one-process GPU graphs),
[agentic-landscape-2026.md](agentic-landscape-2026.md) (agent runtimes and
protocols), and thesis Chapter 13 (Snakemake and Nextflow, in more depth).

---

## 1. Four families, and where Facetwork sits

The seven engines solve four different problems:

| Family | Engines | The unit | What it promises |
|---|---|---|---|
| **Durable execution** | Temporal | a function in a general-purpose language | the function runs to completion through crashes; every activity result is recorded and replayed |
| **Process orchestration** | Camunda 8 | a BPMN process model, drawn as a diagram | a business process runs to completion through people, timers, messages and failures, and every instance can be audited |
| **Data orchestration** | Airflow, Dagster, Prefect | a scheduled DAG of tasks, or a set of data assets | the right tasks run at the right time, with retries, history and a UI; Dagster and Airflow 3 model the *data* the tasks produce |
| **Scientific pipelines** | Snakemake, Nextflow | a rule or process over files | a pipeline over many files, on a laptop, a cluster or a cloud batch service, resumable and reproducible |

Facetwork borrows from all four:
- a persisted step state machine and recorded call results, like durable
  execution;
- a durable human approval, like a process engine's user task;
- a catalog, a dashboard and repair actions, like data orchestration;
- fan-out over files, environments and placement on heterogeneous machines, like
  scientific pipelines.

What none of the seven has is its particular combination:
- a small, typed and compiler-validated workflow language;
- a catalog of stored workflows, re-checked against the current library;
- a leaderless runtime on machines that come and go.

The combination was designed for workflows that an LLM writes and a person
reviews (see
[future-thoughts-positioning-dissent.md](../thesis/future-thoughts-positioning-dissent.md)).

---

## 2. Side by side

| | Temporal | Camunda 8 | Airflow 3 | Dagster | Prefect 3 | Snakemake | Nextflow | Facetwork |
|---|---|---|---|---|---|---|---|---|
| **A workflow is written as** | code (Go, Java, Python, TypeScript, .NET, Rust) | a BPMN 2.0 diagram (stored as XML), DMN tables for decisions; job workers in any language | Python; since 3.4 also TypeScript, Java, Go | Python assets and ops | Python functions with `@flow`/`@task` | rules over file patterns | processes joined by channels | FFL: typed facets and `andThen` blocks; handlers in any language |
| **What decides the graph** | the code as it runs | the process model | the DAG file, parsed by the scheduler | asset dependencies | the code as it runs | the files a target needs, worked backwards | the dataflow | references between steps, plus `after` for edges no value carries |
| **Who coordinates** | Temporal Server (a cluster, or Temporal Cloud) | the Zeebe brokers of the Orchestration Cluster (a partitioned, replicated log), or Camunda SaaS | the scheduler and its metadata database | a daemon and its database | Prefect server or Prefect Cloud | the one process that started the run | the one process that started the run | nobody: runners claim tasks from MongoDB with an atomic update |
| **Recovery** | replay the event history; the workflow code must be deterministic | the engine keeps instance state; a job that runs out of retries raises an *incident*, which an operator resolves in Operate | retry the task; clear and re-run from the UI | re-materialise the asset | retry; a transaction's result record is reused by its cache key | outputs on disk, compared by time | the cache of task hashes, `-resume` | step state in the database; a lost task is claimed again; Re-run From Here |
| **A side effect that runs twice** | activities are at-least-once; their *results* are recorded, so a replay does not repeat them | job workers are at-least-once | at-least-once | at-least-once | at-least-once; a committed transaction is skipped | re-runs the rule | re-runs the task | at-least-once; completion is fenced by `attempt`; model and tool calls routed through the journal are replayed (execution-semantics.md §4.1) |
| **Reuse of earlier results** | not its model | not its model | none built in | asset freshness policies | cache keys over inputs and code | timestamps | task hash of inputs and script | none in the runtime; `fw.http` and the domains decide reuse from provenance |
| **A person in the loop** | signals and updates; any wait is durable | user tasks are a BPMN element: forms, assignment and a Tasklist UI | `HITLOperator` since 3.1 | no built-in approval step | pause and resume a flow with input | none | none | `fw.human.Approve`: a durable task, decided on the dashboard or the CLI |
| **Model calls** | the OpenAI Agents SDK integration runs model calls as activities | the AI Agent connector, choosing tools inside a BPMN ad-hoc sub-process (8.7–8.10) | the `common.ai` provider since 3.4 (`@task.llm`, `AgentOperator`) | through Python | through Python; Prefect's FastMCP for tools | through rules | through processes | prompt blocks, `LLMHandler`, the run cost ledger and `with Budget`, the per-call journal |
| **Placement on unlike machines** | task queues per worker pool | job types: a worker subscribes to the types it serves | queues and pools per executor | run launchers, executors | work pools | executor plugins (SLURM, cloud batch, …) | executors (SLURM, AWS Batch, Kubernetes, …) | claim filters on facet, environment hash, features and resource floors; free memory, booked CPUs, `Placement(prefer="fast")`, `Colocate` |
| **Changing code mid-run** | Worker Versioning, GA 2026-03-30 | process versions; running instances can be migrated to a new version | a run finishes on the DAG version it started with (3.0) | redeploy the code location | redeploy | stop and re-run | stop and re-run | handlers reload from the registry; a running workflow picks up the new code |
| **What it takes to run** | a server and its database, or the hosted service | the Orchestration Cluster plus a secondary store for Operate and Tasklist, or SaaS; self-managed production use needs a licence since 8.6 | scheduler, API server, metadata database, executor | webserver, daemon, database | server and database, or the hosted service | `pip install` | a JVM | MongoDB, an object store and runners |
| **Community** | large | large, mostly enterprise | very large | large | large | large in bioinformatics | the lingua franca of bioinformatics (nf-core) | one team |

Sources for the 2026 entries:
- Temporal: [Replay 2026 announcements](https://temporal.io/blog/replay-2026-product-announcements)
  (2026-05-06), [OpenAI Agents SDK integration](https://docs.temporal.io/develop/python/openai-agents),
  [feature changelog](https://temporal.io/changelog/type/feature).
- Camunda: [agentic orchestration in 8.8](https://camunda.com/blog/2025/10/enterprise-grade-agentic-automation-is-here/)
  (2025-10), [what's new in 8.10](https://docs.camunda.io/docs/next/reference/announcements-release-notes/8100/whats-new-in-810/)
  (released 2026-10-13), [8.6 licensing](https://camunda.com/blog/2024/04/licensing-update-camunda-8-self-managed/).
  Camunda 7 Community Edition reached end of life with 7.24 on 2025-10-14
  ([announcement](https://forum.camunda.io/t/important-update-camunda-7-community-edition-end-of-life-announced/50921));
  this document compares Camunda 8.
- Airflow: [3.1.0](https://airflow.apache.org/blog/airflow-3.1.0/) (2025-09-25),
  [3.4.0](https://airflow.apache.org/blog/airflow-3.4.0/) (2026-11-06),
  [release notes](https://airflow.apache.org/docs/apache-airflow/stable/release_notes.html).
- Prefect: [transactions](https://docs.prefect.io/v3/advanced/transactions).
- Dagster: [1.13 release](https://dagster.io/blog/dagster-1-13-octopuss-garden).
- Nextflow: [26.04](https://seqera.io/blog/nextflow-26-04) (2026-04-30).

---

## 3. What has been measured here

Three experiments compared Facetwork with Snakemake and Nextflow. In each, all
three engines **called the same handler code**, so they compare orchestrators
rather than three implementations of the same work. They are in
[docs/thesis/experiments/](../thesis/experiments/).

### 3.1 Timing, at laptop scale (2026-08-11)

| Workflow | Facetwork | Snakemake | Nextflow | Outputs |
|---|---|---|---|---|
| nuclear-reactor map, 2 steps, mock data, cold | 4.8 s | 5.9 s | 3.9 s | identical |
| the same, warm re-run | 4.7 s | 3.7 s | 2.8 s (`cached=2`) | identical |
| state capitals, one fetch, a 50-way fan-out, a fan-in | 4.4 s | 5.2 s | 3.8 s | identical, byte for byte |

The totals answer slightly different questions. Snakemake's and Nextflow's
include starting the engine, because for them that *is* the run. Facetwork's
start at submission, because its runner is a service that is already running.
The warm row shows what Facetwork does not do: it has no cache, so a re-run does
the work again. A Facetwork step costs about **2.6 s** of engine overhead in
total, so a fan-out of 3,000 five-millisecond items belongs in one step (or in
one Ray job, [delegating-to-ray.md](../guides/delegating-to-ray.md)), not in
3,000 steps.

### 3.2 Porting real Snakemake workflows

| Port | Upstream | Result |
|---|---|---|
| [`fwh_pypsa_data`](https://github.com/rlemke/fwh_pypsa_data) | PyPSA-Eur's `retrieve.smk`: 1,631 lines, 73 rules | **one `foreach`** over the existing catalogue, because the rules are near-copies |
| [`fwh_pypsa_earth`](https://github.com/rlemke/fwh_pypsa_earth) | PyPSA-Earth's OSM stage, 2,168 lines | **no collapse**: three distinct algorithms, about one facet per rule |
| [`fwh_gridbuilder`](https://github.com/rlemke/fwh_gridbuilder) | PyPSA grid-builder (retrieve stage) | **same data**: 832 rows each, 0 differing |

The cost-of-change study
([pypsa-retrieve-cost-of-change](../thesis/experiments/pypsa-retrieve-cost-of-change/README.md))
read 23 upstream commits. Upstream is already data-driven for the common change:
in 5 of the 23, a dataset changed by an edit to `versions.csv` alone. The port
helps only where a new *plain download* needed a new rule (3 commits, a median of
13 lines each upstream, 0 in the port). Where the request had a bespoke shape (5
commits), both needed code, and the port could not express it at all. The
collapse is real for declarative retrieval and absent for algorithms.

### 3.3 Reuse that cannot see a change

Two of the experiments found the same blind spot in make-style reuse:
- In state capitals, the module that computes every result was edited.
  Snakemake then reported *"Nothing to be done"*, although all fifty outputs were
  stale.
- In grid-builder, `rule retrieve_osm` declares no file inputs. After its first
  run it is up to date for ever, and re-running it a year later would serve
  year-old data.

Nextflow's task hash includes the script text, so it sees a change to a
process's own script. By default it does not see a change in code that the script
only calls. Facetwork's runtime does not try: it re-runs unless a handler can show
from recorded provenance that an output is current (`fw.http`, the osm
`.md5` check). That costs time and cannot cost correctness. This is the
opposite trade from Snakemake and Nextflow, and the warm row in §3.1 is its
price.

---

## 4. Where each engine is clearly better

**Temporal**
- Durability covers *every* activity, not only the calls a handler routes through
  a journal. The workflow function itself is replayed, so its local variables
  survive a crash. Facetwork's per-call journal covers model and tool calls made
  through `ctx.create_message` / `ctx.journaled`. Work between those calls is
  redone.
- Long-lived, interactive workflows: signals, updates, queries, timers, and
  workflows that run for months with continue-as-new.
- Versioning running code. Worker Versioning is GA, and replay tests catch
  non-determinism before a deploy.
- Language reach, a hosted service, and years of production use.

**Camunda**
- Processes that people outside engineering read, change and sign off on: BPMN
  is a diagram that business analysts already know, and DMN puts decision rules
  in tables they can edit.
- Human work as a first-class element: user tasks with forms, assignment,
  deadlines and a task list. `fw.human.Approve` is a yes/no decision by
  comparison.
- The process semantics that long business processes need and FFL does not
  have: timers, message correlation, escalation, compensation, and event
  sub-processes.
- Operations: incidents an operator resolves and resumes, migration of running
  instances to a new process version, and Optimize for process analytics.
- An agent's freedom bounded by the model. The AI Agent connector chooses among
  the tools inside an ad-hoc sub-process, and the surrounding BPMN fixes
  everything else.

**Airflow**
- Scheduling: cron and data-aware schedules, asset partitions (3.2), backfills.
- The integration catalogue: thousands of providers for databases, clouds and
  SaaS.
- A UI that operators already know, and managed services from every large cloud.
- As of 3.4, model calls and agents as ordinary tasks, with human approval of tool
  use.

**Dagster**
- Data assets as the unit, with lineage, freshness policies, asset checks and
  partitions. Facetwork models steps, not the data they produce.

**Prefect**
- The least ceremony for Python: decorate functions and run.
- Transactions with cache keys and rollback hooks give a principled reuse model
  that Facetwork's runtime does not have.

**Snakemake**
- Cost of entry: `pip install` and a text file.
- Wildcard pattern matching, which has no FFL equivalent.
- Incremental re-runs as a runtime guarantee, within the limits of §3.3.

**Nextflow**
- The nf-core library of reviewed pipelines.
- Executors for every HPC scheduler and cloud batch service.
- Expanding the workflow from data at run time.
- A well-developed execution report and trace.
- Since 26.04, records and (in preview) static types, with errors that the
  release notes describe as parseable by a code-generation loop.

Thesis §13.7 concludes: **for a bulk pipeline on machines you control, where the
failure you fear is "a step crashed and I want to resume", Snakemake or Nextflow
is the better and cheaper choice.** That remains true.

---

## 5. Where Facetwork is different

These are the properties that hold up in the comparison. Each is a difference in
kind, not a claim to be better at what the others do well.

1. **No coordinator.** Snakemake and Nextflow have a submitting process that owns
   the run. Temporal, Camunda, Airflow, Dagster and Prefect have a server, or a
   cluster of brokers, that owns its state. Camunda's job workers poll for work
   much as Facetwork's runners do, but the brokers decide what is due. Facetwork's coordination is an atomic claim on a database document, so
   any runner can disappear, and so can the machine that submitted the run. This
   is what makes a fleet of borrowed desktops and laptops workable
   ([informal-fleet.md](../operations/informal-fleet.md)). It costs the per-step
   overhead in §3.1, and the database becomes the one thing that must stay up.
2. **Handlers change under a running workflow.** A fix reaches a run that is
   hours into a 3,000-way fan-out, without restarting it. Temporal can do this
   with versioning discipline, and Camunda by migrating instances to a new process
   version. The other five finish on the code they started
   with, or have to be stopped and re-run.
3. **The plan is a small, typed, validated program, separate from its handlers.**
   - FFL has no general loops and no arbitrary code. References are checked at
     compile time, and every rule a check enforces has a `rule_id` and a
     document of its own.
   - Temporal, Airflow, Dagster and Prefect workflows are general-purpose code,
     so a reviewer of a generated workflow is reviewing a program.
   - Camunda is the closest: BPMN is also a restricted model, written to be
     reviewed rather than executed as code. The differences are that FFL is text,
     which diffs, merges and comes out of a model as easily as code does, and that
     values passed between steps are typed and checked at compile time. In BPMN
     they are untyped process variables read through FEEL expressions, so a
     misspelt variable is found when the instance runs.
   - Snakemake and Nextflow sit in between, closer to FFL.
   - Nextflow 26.04 moves the same way: records, static types, errors meant for
     a code-generation loop.
4. **A memory of solved requests.**
   - The catalog stores immutable revisions and matches a new request against
     them by intent.
   - It re-compiles each revision against today's library, marks one that
     broke as `stale`, and asks whether a live runner can serve it.
   - None of the seven has a catalog of past workflows that it checks for drift
     ([catalog-drift-revalidation.md](catalog-drift-revalidation.md)).
5. **Placement on hardware that differs in software, not just size.**
   - A task names the environment hash it needs, the features it needs and a
     resource floor.
   - A runner claims only what it can finish.
   - Claims count free memory and booked CPUs, can prefer fast hosts, and pin
     steps that share local files to one scratch volume.
   - The batch engines have executors for clusters that already have a
     scheduler. Facetwork brings its own placement, for machines that have none.
6. **Guarantees for paid and human work, in the runtime.**
   - A budget that *holds* a run rather than failing it.
   - A durable approval.
   - A fan-out that finishes with recorded gaps (`foreach … partial`).
   - Replay of journaled model calls.

   Each one exists somewhere else: Temporal records results, Camunda and Airflow
   have human tasks and LLM steps, Prefect has transactions. None of the seven
   has all four as declarations in the workflow language.

---

## 6. 2026: the others moved toward the same ground

Most of what Facetwork built in the last quarter for AI-authored work now has a
counterpart in at least one of the seven:

| Facetwork | Elsewhere, 2026 |
|---|---|
| per-call journal (2026-12-20) | Temporal's OpenAI Agents SDK integration: model calls run as activities and "are not repeated during Workflow replay" ([docs](https://docs.temporal.io/develop/python/openai-agents)); it covers every activity, not only routed calls |
| `fw.human.Approve` (2026-12-08) | Camunda user tasks (a BPMN element from the start, and richer: forms, assignment, deadlines); Airflow `HITLOperator` (3.1), and approval of an agent's tool use in `common.ai` (3.4) |
| a fixed plan, with the model choosing only inside it | Camunda's AI Agent connector in an ad-hoc sub-process (8.7, 2025); in 8.10 agent monitoring and assisted tool configuration |
| prompt blocks, `LLMHandler` | Airflow `@task.llm` / `AgentOperator` (3.4); Temporal's agent integrations |
| typed, validated FFL for generated plans | Nextflow records and static types (26.04), described as producing errors "a code-generation loop can parse" |
| MCP server (`python -m facetwork.mcp`) | Prefect: FastMCP for agent access to tools, now with Dagster under the same company. Prefect agreed to acquire Dagster Labs on 2026-07-13 ([announcement](https://www.businesswire.com/news/home/20260713065285/en/), [Dagster's letter](https://dagster.io/blog/prefect-is-acquiring-dagster)); Dagster keeps its name and licence |

So no single AI feature is a reason to choose Facetwork any more, if any ever
was. What remains distinctive is §5 taken together:
- a plan language restricted enough to validate;
- a catalog that re-checks old plans;
- a runtime that needs no coordinator and runs on whatever machines are
  available.

The gaps in [agentic-landscape-2026.md](agentic-landscape-2026.md) §4 apply here
too: an MCP server a spec generation old, no OpenTelemetry, an unauthenticated
database, no taint tracking. On those, Temporal, Camunda and the hosted Airflow,
Prefect and Dagster services are well ahead.

---

## 7. Choosing

| If the work is… | Use |
|---|---|
| a bulk pipeline over files, on one machine or a cluster with a scheduler | Snakemake or Nextflow |
| a bioinformatics pipeline that nf-core already has | Nextflow |
| scheduled ETL against many external systems | Airflow |
| data assets whose freshness and lineage matter more than the tasks | Dagster |
| Python you want orchestrated with little change | Prefect |
| a business process with people in it, which analysts and auditors must be able to read as a diagram | Camunda |
| a long-lived business process, or an agent whose every step must survive a crash, in a team that can run or buy Temporal | Temporal |
| workflows an LLM writes from a library of typed steps and a person reviews, kept in a catalog, run on machines you already own that come and go | Facetwork |

Facetwork does not have to replace any of them in a mixed setting. A Facetwork
step can **delegate** to another engine. The polyglot agent protocol, pointed at
another engine, submits there, parks the task and resumes when the run
finishes. The engine's run id is derived from `step_id`, so a re-run does not
submit twice. Two adapters ship:
- `examples/ray-delegate` (a job API);
- `examples/snakemake-delegate` (a local process that records completion in
  the filesystem).

[external-engine-delegation.md](external-engine-delegation.md) §8 works through
Temporal and Airflow. Camunda would fit the same D3 shape: start a process
instance whose business key is derived from `step_id`, and resume when it
completes. No Camunda adapter has been built. Delegation gives Facetwork reach into these engines. It
does not make a workflow portable between them: compiling FFL to another engine
is a non-goal, for the reason in §5 item 3.

---

## 8. What this comparison has not measured

- No Temporal, Camunda, Airflow, Dagster or Prefect workflow has been built
  here. Every statement in §2 about those five is from their documentation, not from use.
- The timings in §3.1 are from one laptop with small inputs. They show per-step
  overhead, not throughput at scale.
- Facetwork has run on 8 hosts and fan-outs of about 3,200 tasks. Its behaviour
  at hundreds of hosts is untested
  ([informal-fleet.md](../operations/informal-fleet.md)).
- The claim in §5 item 3, that a restricted plan language makes generated
  workflows easier to validate and review, is argued, not measured. The
  composition evaluation that would test it has its free arm built (catalog
  matching) and its authoring arms not
  ([catalog-match-eval.md](catalog-match-eval.md)).
