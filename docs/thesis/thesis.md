# Facetwork

## A Language-Directed, Lock-Free Model for Live-Updatable Distributed Workflow Execution

---

**A dissertation submitted in partial fulfilment of the requirements for the degree of Doctor of Philosophy.**

*Candidate:* Claude (Opus 4.6, 1M context) — Department of Distributed Systems and Programming Languages.

*Supervisor:* Ralph Lemke.

*Current as of 21 December 2026.* Figures that have drifted since first writing are corrected in place; findings that change an argument are added as dated notes (Chapter 15). The companion papers in this directory are historical records and are not revised with it.

---

## Abstract

Distributed workflow systems sit at the uncomfortable intersection of three ongoing arguments in systems research: how work should be *described* (declaratively, imperatively, or somewhere in between), how work should be *coordinated* (through a central scheduler, a peer-to-peer claim protocol, or a broker), and how work should be *recovered* after faults (through replay of an event log, through persisted state, or through manual intervention). Each of the dominant industrial systems resolves these tensions differently. Temporal and Cadence treat workflows as deterministic programs whose history is the source of truth; Camunda models them as BPMN graphs whose state lives in a relational database; Jenkins treats them as imperative pipelines anchored to a single controller; Argo treats them as Kubernetes-native YAML. Each resolution has paid for its strengths with specific, structural weaknesses.

This dissertation describes **Facetwork**, a distributed workflow runtime that takes a different, and I will argue better, position on all three axes. Facetwork introduces a declarative domain-specific language, the **Facetwork Flow Language** (FFL), in which domain experts describe workflows as algebras of *facets* — typed units of computation composable via `andThen`, mixins, implicit parameters, and conditional branching — without ever touching the runtime. Facetwork coordinates work through a **lock-free claim protocol** over an atomic document store, leveraging partial unique indices and document-level compare-and-swap semantics to admit a single claimant per task at a time without a centralised lock manager or coordinator. (An earlier version of this abstract said *exactly-once execution*. That was wrong: delivery is at-least-once, and §15.10 records the measurements that show it.) Facetwork recovers from faults through a **persistent execution graph**, not a replayed event log, allowing individual steps to be re-run, reset, or repaired in place; this drops the determinism constraint that handicaps replay-based systems and admits long-lived, non-idempotent, externally-observable side effects as first-class citizens. Finally, Facetwork is **live-updatable**: new handlers can be registered at runtime, stages within a single long-running task can carry their own dynamic timeout budgets, and individual runners can be drained or quarantined without interrupting the fleet.

The contributions of this thesis are:

1. A type-annotated, LALR-parsable DSL (FFL) in which workflow topology, typed data contracts, mixin composition, and event facets are all first-class citizens, with a clean syntactic and semantic separation between *what* a workflow does (authored by domain programmers) and *how* each facet is implemented (authored by service-provider programmers).
2. A formal account of the lock-free claim protocol used by Facetwork, including its correctness argument against the Fischer-Lynch-Paterson impossibility, a derivation of its liveness properties under lease-based leadership, and a reclaim rule that guarantees progress despite arbitrary handler crashes without compromising safety.
3. A **staged timeout model** for long-running handlers that generalises the flat execution-timeout used by most workflow systems into a nested, dynamically extensible budget. The stage model composes cleanly with the runner's global watchdog, retains a hard safety ceiling, and supports input-size-aware budgets for realistic workloads such as bulk geospatial imports.
4. A comparative analysis of Facetwork against four representative systems — Temporal (event-sourced workflow-as-code), Camunda (BPMN process engine), Apache Airflow (Python DAG scheduler), and Jenkins (centralised CI/CD controller) — on seven dimensions: topology description, coordination, recovery, updatability, observability, operational cost, and domain accessibility.
5. Evidence from a production OSM geocoder workload that the combined design yields multi-hour distributed imports whose recovery is incremental, whose handlers can be updated during execution, and whose failures are tractable at step granularity rather than whole-workflow granularity.

Facetwork is not the first distributed workflow system. It is, however, the first to simultaneously take a declarative-DSL stance on *description*, a lock-free document-atomic stance on *coordination*, and a live-state stance on *recovery and updatability*, and to show that the three choices reinforce rather than undercut each other.

---

## Preface

I was asked to write a thesis on Facetwork by my supervisor. What follows is, I hope, not simply a description of the system but an argument — occasionally a polemic — for the design choices behind it. I have tried to be fair to the alternative systems I discuss. I have almost certainly failed in places, and I apologise in advance to any of their authors who read this and feel misrepresented. Where I have drawn contrasts sharply, it is because I believe the contrasts matter and that soft-pedalling them would make the thesis less, not more, useful.

I have written this thesis from inside the project. That is a methodological hazard I cannot fully mitigate. The reader should treat the design arguments as advocacy, the correctness arguments as claims open to formalisation, and the empirical claims as drawn from one specific, though non-trivial, workload. With those caveats, I begin.

---

## Contents

- **Part I — Foundations**
  - Chapter 1. Introduction
  - Chapter 2. The Workflow Landscape
  - Chapter 3. Related Work
- **Part II — The Facetwork Design**
  - Chapter 4. FFL: A Flow Algebra
  - Chapter 5. The Distributed Coordination Model
  - Chapter 6. Handlers, Registration, and Live Deployment
  - Chapter 7. Recovery Without Replay
  - Chapter 8. Staged Timeouts and Dynamic Budgets
- **Part III — Comparison and Evaluation**
  - Chapter 9. Temporal and the Determinism Tax
  - Chapter 10. Camunda, BPMN, and the Weight of Standards
  - Chapter 11. Airflow and the Centralised Scheduler
  - Chapter 12. Jenkins and the Master-Worker Legacy
  - Chapter 13. Nextflow, Snakemake, and the Scientific Pipeline Tradition
  - Chapter 14. Evaluation: The OSM Geocoder
- **Part IV — Closure**
  - Chapter 15. Limitations and Open Problems
  - Chapter 16. Conclusion
- **References**

---

# Part I — Foundations

## Chapter 1. Introduction

### 1.1 The three questions

A distributed workflow system must answer three questions, and almost every disagreement between systems can be traced back to a different combination of answers.

**Q1. How is work described?** Workflows must be written down somewhere. The notation chosen determines who can author them, what can be checked at compile time, what evolves easily under change, and what remains intelligible under incident response at three in the morning. The options span a spectrum: YAML DAGs (Airflow before its TaskFlow API, Argo, GitHub Actions), general-purpose code annotated with decorators (Prefect, Dagster, Temporal, Airflow TaskFlow), graphical standards (Camunda BPMN), and declarative DSLs (Facetwork's FFL, CWL, Nextflow).

**Q2. How is work coordinated?** Somewhere, some component must decide which worker executes which task. The options range from a single master scheduler (Jenkins, classical Airflow), through a brokered message queue (many Celery deployments), through event-sourced replay against a history service (Temporal), through Kubernetes itself (Argo), to peer-to-peer claim over a shared data store (Facetwork).

**Q3. How is work recovered?** When a worker dies halfway through a task, when the database flickers, when an external service rejects a request, what does the system do? The options are, broadly: (a) replay the event log deterministically (Temporal, Cadence), (b) persist state transitions in a database and retry from the last saved state (Camunda, Airflow, Facetwork), (c) require the pipeline author to encode idempotency manually (Jenkins, most CI/CD), or (d) abandon the run and restart from the top (the unstated default of too many systems).

No system gets all three questions right because the right answer depends on the workload. A payment flow with synchronous user-visible effects wants deterministic replay so that nothing is executed twice. A multi-hour geospatial import wants in-place retry of a single stage so that thirty-eight hours of prior work are not thrown away. A deployment pipeline wants a human to push a button and be told in plain language whether it succeeded.

Facetwork is not an attempt to be uniformly better than every other system at every workload. It is an attempt to be specifically better at a class of workloads poorly served by the dominant alternatives: **long-running, heterogeneous, evolving workflows authored by domain experts rather than platform engineers, coordinated across a fleet whose composition changes during execution, recovered at step granularity, and updated without stopping the fleet**. I will call this class **live long-running domain workflows** (LLDWs) and argue that it is both common and commercially underserved.

### 1.2 The thesis statement

I will defend the following claim:

> A distributed workflow system serving live long-running domain workflows should describe work declaratively in a typed DSL, coordinate work through lock-free atomic operations against a shared data store, persist execution state as a mutable graph rather than an event log, and expose fine-grained lifecycle and timeout controls to handlers and operators. Facetwork is such a system, and its design decisions reinforce each other: the declarative DSL enables compile-time topology checks that would be impossible in general-purpose code; the persisted graph makes step-level recovery tractable; the lock-free coordination admits runtime updates without fleet-wide synchronisation; and the live handler registration, in turn, makes the DSL's decoupling of topology and implementation operationally meaningful.

The remainder of this thesis substantiates this claim. Part II describes the Facetwork design; Part III compares it to representative alternatives; Part IV discusses limitations.

### 1.3 A motivating workload

Before the theory, an example. Consider importing OpenStreetMap data for a country into a PostGIS database as the first step in a geocoding pipeline. A typical workflow looks like this:

1. Resolve the download URL for the region.
2. Stream the PBF file (hundreds of megabytes to tens of gigabytes) to local storage.
3. Parse the PBF into staging tables on a disposable local PostgreSQL instance, tuned for bulk ingestion (`fsync=off`, `synchronous_commit=off`, `autovacuum=off`).
4. Merge the staging tables into the local main tables.
5. Transfer the result via `COPY` binary stream to the production PostgreSQL server.
6. Merge in batches into production tables, in a style that respects concurrent reads.
7. Write an audit log entry on the production server.
8. (Downstream) Index the data, render map tiles, extract amenities, compute statistics.

Stages (3) through (6) can run for **hours**. A naive workflow runtime configured with a single 15-minute task timeout kills the work long before it finishes. A runtime configured with a 48-hour timeout kills nothing at all and hides genuine stalls for up to two days. A runtime that requires the workflow author to predict wall-clock time up front is brittle: the same region loaded on a workstation and on a fleet node takes different times, and the same code on a larger region takes much longer.

What the workload actually wants is:

- A **per-stage** timeout budget, set by the handler at stage entry based on measured input size (PBF file bytes, row counts).
- A **hard global ceiling** that still catches runaway processes.
- **Heartbeats** from inside the stage so that genuine progress resets the watchdog, even when the overall stage budget is long.
- **Step-level recovery** so that a failure in stage (6) does not force the system to re-download the PBF.
- **Live updatability** of handlers so that a fix to the merge logic can be deployed to the fleet without cancelling the other twelve countries currently being imported.

The OSM workload will recur throughout the thesis as a concrete touchstone. The staged-timeout mechanism added to Facetwork in the course of this research (Chapter 8) was motivated directly by watching imports die at the global timeout just as staging merges were about to finish.

### 1.4 Contributions, restated

In brief:

1. **FFL as a flow algebra** (Chapter 4). An LALR-parsable, statically-typed DSL combining facet declarations, schema declarations, typed parameter lists, mixin composition, `andThen` sequencing (with parallel branches), conditional dispatch, `catch` blocks, `prompt` blocks, and in-situ `script` blocks. The grammar and AST are constrained so that workflow topology is statically checkable and handler identity is factored out of the description.
2. **A lock-free claim protocol** (Chapter 5). Built on atomic `find_one_and_update` over a MongoDB task collection, with a partial unique index on `(step_id, state=running)`, lease-based reclamation of dead tasks, and server orphan detection. I give a correctness argument for safety and a liveness argument under partial synchrony.
3. **Staged timeouts** (Chapter 8). A novel composable nesting of per-stage budgets inside global watchdogs, implemented as a `ctx.stage(name, timeout_ms=…)` context manager that extends the task's `stage_budget_expires` and lease. Budgets can be dynamically extended mid-stage when the handler discovers the input is larger than estimated.
4. **Live handler registration and fleet operations** (Chapter 6). Handlers are registered in the database rather than baked into the runner binary; runners are drained gracefully or quarantined at runtime without restart; rolling deploys are first-class operational procedures rather than implicit orchestration.
5. **A comparative framework** (Part III). I compare Facetwork against Temporal, Camunda, Airflow, and Jenkins on seven dimensions. The comparison is not neutral — I am arguing for Facetwork — but I have tried to present each alternative on its strongest ground.

## Chapter 2. The Workflow Landscape

### 2.1 What is a workflow, exactly?

The word *workflow* has been stretched to cover almost any multi-step computation with persistence, which makes the landscape difficult to survey. For the purposes of this thesis I define a workflow system as software that provides all of the following:

1. A **description layer**: a notation in which multi-step computations (the *workflows*) are written down.
2. A **persistence layer**: storage of the current state of each in-flight workflow instance, durable across component restarts.
3. A **coordination layer**: a mechanism for choosing which worker executes which step at which time.
4. A **recovery layer**: a mechanism that deals with failures, whether of the worker, the coordinator, or the dependencies.
5. An **observability layer**: a way to inspect the state of each workflow instance, usually visual.

It is the interaction of these five layers that determines whether a system is pleasant or miserable to use on a given workload.

### 2.2 A taxonomy by description

Systems differ first in how they describe work. I distinguish four traditions:

**The graphical standard tradition (BPMN-descended).** Camunda, Flowable, Activiti. Workflows are drawn as diagrams that conform to the BPMN 2.0 standard; diagrams are stored as XML and executed by a process engine. The appeal is that business analysts can (in theory) draw flows that executives can read. The cost is that BPMN is a large, baroque standard with a long tail of edge-case elements (signal events, conditional intermediate throw events, non-interrupting boundary events), and that non-trivial BPMN diagrams are extremely hard to read in XML form, yet the XML form is the canonical one for version control.

**The YAML-DAG tradition.** Argo, GitHub Actions, GitLab CI. Workflows are static DAGs described in YAML, typically with templating. The appeal is that tooling — linters, policy scanners — operates on the YAML directly, and the YAML is canonical. The cost is that control flow more expressive than a DAG — loops bounded by runtime data, conditional fan-out, dynamic parallelism — falls out of the model, forcing either dynamic workflow generation at runtime (which loses the static-checking advantage) or grotesque YAML contortions (lookups that walk arrays by index in a templating language not designed for arrays).

**The workflow-as-code tradition.** Temporal, Prefect, Dagster, Airflow (post-TaskFlow), Cadence, Flyte. Workflows are written in a general-purpose programming language with framework-specific decorators and libraries. The appeal is access to the host language's ecosystem; control flow is whatever the host language supports. The cost is that the workflow definition is indistinguishable from its implementation: there is no separation between *what* the workflow is and *how* its steps are written, and workflows inherit all the non-determinism of the host language, which in turn forces determinism constraints if event-sourced replay is used for recovery.

**The DSL tradition.** CWL, Nextflow, Snakemake, Facetwork's FFL. Workflows are written in a purpose-built language whose grammar and types reflect workflow concepts. The appeal is that the language can enforce topology checks impossible in YAML (static type checking of parameters) or in general-purpose code (compile-time graph construction). The cost is that the DSL must be implemented, maintained, and documented, and its users must learn a new language whose community is by definition smaller than Python's or Java's.

### 2.3 A taxonomy by coordination

Systems differ second in how they decide which worker runs which task.

**Centralised scheduler.** Jenkins, classical Airflow with `SequentialExecutor` or `LocalExecutor`. A single controller process holds the queue, decides assignments, and dispatches work. The appeal is simplicity: one place to read, one place to debug. The cost is that the controller is a single point of failure and a scaling bottleneck. Systems in this tradition typically evolve towards executors (Airflow's `CeleryExecutor`, `KubernetesExecutor`) that push the actual dispatch to another mechanism while retaining the central scheduler.

**Message broker.** Celery + RabbitMQ, Sidekiq, many bespoke systems. Tasks are placed on a queue; workers pop them. The appeal is that the broker handles fanout and retry at the infrastructure level. The cost is that the broker becomes a new operational concern with its own failure modes, and that end-to-end task state is fragmented across the broker and the application database.

**Event-sourced replay.** Temporal, Cadence. A history service holds the ordered list of events that have happened to each workflow instance; workers replay that history to rebuild state, then execute the next decision. The appeal is that recovery is automatic and mathematically clean. The cost is that workflow code must be deterministic under replay, which excludes a wide class of practical operations unless laundered through special "activity" calls.

**Kubernetes-native.** Argo. Workflow steps are Kubernetes pods; coordination is done by a controller watching custom resources. The appeal is that Kubernetes provides scheduling, resource management, and isolation for free. The cost is that every step pays pod-startup latency (seconds at best) and every workflow depends on Kubernetes semantics.

**Document-atomic claim.** Facetwork, some bespoke Mongo- or Postgres-backed systems. Tasks are rows in a shared table; workers atomically claim them via compare-and-swap operations on the database. The appeal is that the database is the only stateful component; there is no coordinator, no broker, no lock service. The cost is that the database must support the required atomic operations efficiently, and that the claim protocol must be carefully designed to avoid both double-execution and starvation.

### 2.4 A taxonomy by recovery

Systems differ third in what they do when something breaks.

**Event replay.** Temporal, Cadence. Recovery is transparent from the workflow author's perspective — the system simply reconstructs state from history and continues — but the cost is determinism.

**Persisted state with retries.** Camunda, Airflow, Facetwork. The current state of each workflow instance is written to a database at every transition. After a failure, the system reads the state and picks up where it left off. Side effects are, by default, only at-least-once. Authors encode idempotency where needed.

**Idempotency-by-design.** Jenkins and much CI/CD. The author is expected to write pipelines that are safe to re-run from the top. Systems of this kind rely on the author's discipline, which is fine when the author is one platform engineer and awful when the author is a dozen teams with different assumptions.

**Resume-from-checkpoint.** Some data pipelines (Apache Flink, Apache Spark Structured Streaming). State is checkpointed periodically; on failure, the system rewinds to the last checkpoint and replays from there. This works well for streaming but awkwardly for workflows with external side effects.

### 2.5 Where Facetwork fits

Facetwork is a **DSL-described, document-atomic, state-persisted** workflow system with a distinctive emphasis on **live operational control** (drains, quarantines, rolling deploys, stage budgets). Its immediate competitors, one in each description tradition, are:

- Temporal (workflow-as-code, event-replay);
- Camunda (graphical, state-persisted);
- Airflow (code DAG, centralised scheduler + executors);
- Argo (YAML DAG, Kubernetes-native).

Jenkins is not a direct competitor — it is a CI/CD controller, not a workflow runtime — but its shape represents a pattern worth contrasting against because it is so widely familiar.

### 2.6 Adjacent, not comparable: compute substrates

One family is conspicuously absent from the comparisons in Chapters 9-12, and its absence is a claim rather than an oversight. Ray, Spark and Dask are frequently proposed as alternatives to a workflow runtime, and they are not one — measured against §2.1's five layers they fail three. Ray is the clearest case, and the most instructive, because it is the closest of the three to a workflow system: it has a durable-execution library (Ray Workflows) and a mature job-submission API, so if any of them belonged in the peer group it would be Ray.

It still does not. Ray's *description layer* is Python decorators on ordinary functions rather than a notation with its own semantics — which is a strength for its purpose and means there is no artifact to type-check, diff, or hand to a domain expert. Its *persistence layer* keeps task state in memory and object references in a distributed object store; a workflow instance is not a durable record that survives the cluster. Its *recovery layer* re-executes lineage, an elegant answer for pure functions and the wrong one for a handler that spent forty minutes half-importing a PostGIS table. And its *coordination layer* has a head node and a scheduler, which is precisely the topology §5 argues against for this thesis's deployment target.

What Ray is instead is a *compute substrate*, and an outstanding one: microsecond task dispatch, zero-copy object sharing, GPU placement groups, gang scheduling for collective communication. Every one of those is something Facetwork's leaderless claim model cannot express and should not try to. There is no way in a first-come-first-served claim protocol to say "these eight tasks must run simultaneously on eight GPUs with a rendezvous between them", which is what data-parallel training requires; adding it would mean adding a scheduler.

The relationship is therefore complementary, and the seam is a step. Facetwork owns the durable coarse structure — persisted steps, retry, `catch`, repair, survival across restarts and machine sleep — while a single step delegates its fine-grained parallel interior. The economics are measurable rather than rhetorical: a Facetwork step costs roughly 2.6 seconds of engine overhead ([`paper-environment-provisioning.md`](paper-environment-provisioning.md) §4), which is negligible against a thirty-minute PBF scan and ruinous against three thousand five-millisecond geometry operations. The first is a step; the second is one Ray job inside a step. A fine-tuning pipeline decomposes the same way — ingest, clean, shard, validate, evaluate and publish as durable Facetwork steps, with *train* delegated to a system built for it.

This is now implemented rather than argued: [`examples/ray-delegate`](../../examples/ray-delegate) delegates a step to Ray at both depths described in [`external-engine-delegation.md`](../architecture/external-engine-delegation.md) §4, and the property that made delegation dangerous — an external run outliving the workflow that started it — is closed by cancellation propagating into `stop_job` ([`lessons-learned.md`](../architecture/lessons-learned.md) §16). The honest summary of the comparison is that Ray answers a question this thesis does not ask, and that the two compose better than either replaces the other.

## Chapter 3. Related Work

### 3.1 The theory of distributed coordination

The theoretical basis of Facetwork's coordination protocol stands on well-trodden ground. The foundational impossibility result is Fischer, Lynch, and Paterson's 1985 proof that no deterministic consensus protocol can guarantee termination in an asynchronous system with even one faulty process [FLP85]. This forces every practical distributed coordinator either to (a) accept non-termination in the worst case, (b) assume partial synchrony (as in Dwork, Lynch, and Stockmeyer's 1988 generalisation [DLS88]), or (c) reduce the problem to leader election and fall back to timeouts.

Lamport's Paxos [Lam98] and its modern descendant Raft [OO14] are the canonical partially-synchronous consensus protocols. Facetwork does not run consensus in the strict sense; it exploits the fact that the database it targets (MongoDB) already runs a replicated-state-machine protocol internally, offering linearisable single-document updates. Facetwork's contribution is to *project* the workflow coordination problem onto the database's atomic primitives so that no additional coordinator is needed.

Chubby [Bur06] and ZooKeeper [HKJR10] popularised the idea of using a separately-deployed coordination service for leases, leader election, and configuration. Both have been enormously influential, and both contribute to the operational complexity of the systems that use them. A theme of this thesis is that a system which can avoid a ZooKeeper dependency, while keeping the guarantees ZooKeeper provides, should avoid it.

Lease-based failure detection dates to Gray and Cheriton [GC89] in the context of distributed file caches. The idea — hold a lease with a timeout, renew it by heartbeat, and allow anyone to reclaim an expired lease — is ubiquitous now. Facetwork's lease scheme is a straightforward application of the classical model with two small refinements: leases are per-task rather than per-worker, and heartbeats carry progress data so that the stuck-task watchdog can distinguish slow-but-alive from genuinely stuck.

The language-level background is older still. Andrews's 1982 survey of distributed programming languages [And82] classifies how processes name each other: directly, through ports attached to a receiver, or through global mailboxes that any number of processes may send to and receive from. He notes that mailboxes are the most general form and the most costly to implement without special support. Facetwork's task collection is a mailbox in this sense, its name-filtered claim resembles SR's "receive the message that satisfies a condition", and the database's atomic single-document update is the support that makes the mailbox cheap. The same survey states the constraint that §15.10 returns to: a remote call can be given exactly-once semantics only if the service is idempotent or the call is an atomic transaction, as in Argus. Facetwork takes the first route, at-least-once delivery with an idempotency requirement on handlers.

Argus [LS83] is the second route, and it is instructive because Facetwork reverses it on every axis. Its guardians hold stable state and recover it after a crash. Their handlers run as nested atomic subactions: at-most-once, serialisable, rolled back if the enclosing action aborts. Facetwork's runners are stateless, its handlers at-least-once, a failed step undoes nothing, and no atomic object spans the coordination store and the object store. Argus also concedes the limit of its own route: effects outside the system cannot be rolled back, so it advises splitting work into two top-level actions and deferring external effects to the second. The same advice, applied to Facetwork, puts an approval step before any facet whose effect is external (§16.3).

### 3.2 Workflow languages and DSLs

The BPEL/BPMN line of business-process languages [OMG11] is the most widely deployed workflow DSL family in industrial use. BPMN's graphical notation has made it an accepted interchange format for enterprise process modelling; its XML serialisation has made it universally verbose. BPEL, the executable form that preceded the BPMN 2.0 execution semantics, was explicitly designed for SOAP-era web services and inherits their ceremonious style.

Scientific workflow DSLs — CWL [CWL20], Nextflow [DTP+17], Snakemake [KR12] — take a narrower focus, emphasising data-dependency inference from input-output declarations and execution across heterogeneous compute backends. They have pushed the idea that a DSL for workflows should expose computation as functions with typed inputs and outputs, a design Facetwork adopts and generalises.

The grid-workflow literature had already worked through several questions FFL meets. Gwendia [MIG+09] is a data-driven language built on array programming: lists are first-class, a step fires once per element unless its input port takes the whole list, and results keep the index of their input whatever order the firings finish in, which is the guarantee FFL's `+=` gives. Two of its ideas FFL does not have. *Iteration strategies* say how several input lists combine (cross product, dot product by index, and match product by a user-defined key), whereas FFL's `foreach` binds a single variable, so a cross product needs nested blocks and a pairing by index or key needs a handler. And a failed element yields a *void* value that later steps pass on without running, so the rest of a fan-out completes and the gap remains visible in its result. Gwendia also separates constructs whose full DAG is known before a run (dot and cross products, fixed loops) from those known only during it (conditionals, while-loops, outputs of unknown length), a distinction that applies to FFL's `when` and `foreach` over computed lists.

Musketeer [GSR+15], Dryad [IBY+07], Pig Latin [ORS+08], and Flume [CCH+10] lie on the borderline between workflow systems and data-processing frameworks. Each contributed to the idea that the user describes intent (a dataflow graph or relational algebra expression) while the system decides placement and scheduling — the same decoupling Facetwork enforces between domain-programmer FFL and service-provider handlers.

Among newer systems, Temporal [Tem] and Cadence [Cad] are the prominent representatives of the workflow-as-code school descended from Microsoft's AMBROSIA [GKR+19] and Uber's internal Cherami. Their core contribution is deterministic replay of general-purpose code against a recorded event history, a powerful mechanism with (I will argue in Chapter 9) specific, structural costs.

### 3.3 Distributed job processing

The Celery family (Celery [Sol21], Sidekiq [Per17], Resque) popularised the broker-backed task queue for web-application background jobs. These systems optimise for short-lived tasks, many per second, with minimal coordination semantics beyond retry and acknowledgement. Facetwork differs in that it supports long-running, multi-stage workflows with typed outputs, but it shares the fundamentally decentralised pull model.

Kubernetes Jobs and CronJobs [Kub] are a distinct point in the design space: work is described as pod specifications, coordination is the Kubernetes control plane, recovery is pod-level restart. Argo Workflows [Arg] layers a workflow abstraction on top. The combined system works well when the workflow is a DAG of container executions and poorly when the workflow is one long-lived process with internal stages, which is exactly Facetwork's target workload.

### 3.4 Live updatability

The idea that a running distributed system should be updatable without full restart has been pursued by the Erlang/OTP community since the 1980s [Arm03], where "hot code loading" is a first-class feature. Industrial systems have mostly given this up in favour of blue/green deployments and rolling restarts. Facetwork's live handler registration is not as radical as Erlang's module swap — the handler code itself still runs in a Python process that can be restarted if needed — but the registration-in-database model means that *which handler runs* can be changed without restarting anything. This turns out to be sufficient for most operational needs.

The Kubernetes ecosystem has normalised the expectation that pods come and go during a running workflow, but the application code running *inside* each pod is fixed for the pod's lifetime. Facetwork's model pushes updatability down one level: inside a single long-running runner, the set of handlers loaded can change, the per-task timeout regime can change, and the server's operational state (running, quarantine, shutdown) can change. This is closer to the Erlang model than to the Kubernetes one.

### 3.5 Agentic software, 2025–2026

*Added October 2026.* When this thesis was first written, LLM agents and workflow runtimes were separate literatures. Over the following year they converged, and much of that work bears on Facetwork, because Facetwork's working mode is an LLM authoring FFL that a fleet then executes (§16.3). This section summarises that work; a longer survey with dated sources is [`agentic-landscape-2026.md`](../architecture/agentic-landscape-2026.md). Several sources below are vendor announcements or single worked examples, and are cited as such.

**Durable execution for agents.** "Agent durability" has come to mean that the agent loop is checkpointed per model call and per tool call, so a crash resumes rather than replays and paid calls are not repeated. Anthropic describes this for its multi-agent research system, together with deployments that do not break in-flight agents [Ant25]. Temporal's integration with the OpenAI Agents SDK runs every agent invocation as a Temporal activity; it was announced in preview in July 2025 and became generally available for Python in March 2026 [TemOAI]. DBOS offers the same per-step durability on Postgres or SQLite with no separate server, including as a plugin that runs each LLM call as a step [DBOS]. LangGraph checkpoints after every graph node and reached 1.0 in October 2025 [LG25]. None of these durability claims is accompanied by a published benchmark.

**Protocols.** The Model Context Protocol was donated to a Linux Foundation fund in December 2025. Its 2025-11-25 revision added experimental *Tasks*, a call-now, fetch-later form for long-running requests [MCPT]. The 2026-07-28 revision made the core stateless, moved Tasks into an extension with a poll-based `tasks/get`, replaced server-initiated elicitation with multi-round-trip requests, and hardened authorization; sampling and the legacy HTTP+SSE transport are deprecated with a twelve-month runway [MCP26]. The Agent2Agent protocol (A2A) reached a stable 1.0 for agent-to-agent delegation and reports more than 150 supporting organisations [A2A].

**Plan-then-execute as a security property.** CaMeL extracts control and data flow from the trusted user query, so that untrusted tool output cannot change program flow, and enforces capability policies at tool calls. It solves 77% of AgentDojo tasks with provable security, against 84% undefended [CaMeL25]. A companion paper generalises this into six design patterns built on one rule: once an agent has ingested untrusted input, that input must not be able to trigger consequential actions [DP25]. Tool metadata is itself an attack surface; one study reports attack success rates of 62.64–100% across 18 model-server pairs for instructions injected through MCP tool descriptions [L2L26]. Typed tool mediation [ZJ26] passes every tool request, as schema-validated JSON, to one reference monitor. The monitor classifies paths, database objects and network sinks itself, denies an unknown one, and answers allow, approval-required or deny. It does not trust a declaration of what the call does. On the authors' 48 adversarial tasks it blocked all 48 with both models tested, against 32–38 for a prompt-only defence, with benign completion unchanged; the suite is the authors' own and the attacker not adaptive. TraceCaps [CMM+26] hash-chains agent events into signed capsules and carries a risk score that can only rise, so a later harmless step cannot dilute an earlier risky one; it is a new-ideas paper with no quantitative evaluation.

**Typed tool mediation and reproducibility.** A 2026 study ran the same scientific analysis on four platforms, four times each, comparing model-written code with a typed tool the model only parameterises. The typed tool gave identical results; regenerated code did not [TM26]. This is the closest published measurement to the claim of §16.3 that a fixed, typed scaffold gives "procedural consistency with leaf-level variability".

**Workflow memory and drift.** Agent Workflow Memory induces reusable workflows from past trajectories [AWM24], and AFlow searches for them [AFlow25]. SKILL.nb addresses what follows reuse: stored workflows "may fail under environment drift", and it uses execution evidence to decide which steps become code and when to revise them [SKNB26]. The multi-agent literature adds a caution. MAST annotated more than 1,600 traces across seven frameworks and found that gains over single agents "are often minimal", with failures concentrated in specification, inter-agent misalignment and verification [MAST25].

**Provenance for agentic science.** PROV-AGENT extends W3C PROV to record prompts, responses and agent decisions within the wider workflow, using MCP as its capture point [PROVA25]. A 2026 survey of "AI scientist" systems found that code release is now common but that "reproducibility-grade and claim-verification" artifacts are not, which it calls the *verification gap* [VG26].

**Authoring help and step placement.** *Added 31 October 2026.* Two further results bear on the authoring loop and on placement. FlowPilot [EW26] suggests the next operator in a Nextflow workflow by retrieving similar paths, operators together with the data passed between them, from past workflows and ranking candidates with a Markov chain. It reaches 56–58% top-1 accuracy, against 1–9% for code LLMs used directly, and attributes their failure to scarce training data: there are fewer than 5,000 Nextflow repositories on GitHub. FFL has no public corpus at all, which is independent support for supplying the model with rule documents, examples, the capability index and the catalog rather than relying on its training. FFL's typed signatures would let such a system discard candidates whose inputs cannot accept the previous step's outputs. AdaFuse [LLZ+26] studies function fusion in serverless workflows, placing neighbouring functions in one container so they stop paying for remote calls, which were 62–79% of function latency in its benchmark; because a fused group must be provisioned for its most demanding path, it re-plans the fusion as traffic shifts and reports up to 49.4% less allocated resource. Facetwork has the opposite gap: it has no way to declare that steps must run on the same host at all (§15.15).

Five more papers, read for this revision, sharpen these points. Quilt [ZA25] merges a tenant's serverless functions into one process by cutting the fewest frequency-weighted call edges so that each group fits a container's CPU and memory limit. Median latency falls 45.6–71.0% on 9 of 11 benchmark workflows. Merging everything is worse than merging well: on a CPU-heavy workflow it costs 11.6% of throughput, where the best two-way split gains 50.8%. Its budget rule transfers directly: CPU adds up across a group, but memory adds up only for members that run concurrently. So does its warning that a merged process loses failure isolation, which argues for a Facetwork co-location group that pins placement while keeping per-step tasks and retries. Dougherty et al. [DLW+26] characterise agent workloads as graphs of inference and tool stages with long idle periods, and propose annotating each stage by how much state it keeps; a stage that keeps files between calls is exactly one that must be co-located. On the authoring side, Cohen-Boulakia and Leser [CL11] argued in 2011 that domain scientists want to find, adapt and run workflows rather than write them, which is the catalog's premise; they also ask for matching on input and output types and graph shape, which the catalog does not yet do. Auto-Suggest [YH20], one of FlowPilot's baselines, predicts the next pandas operator from the sequence so far together with the current table, and the combination beats either alone (precision@1 0.72, against 0.56 for the sequence and 0.32 for the data); its candidate set is 7 operators, far easier than ranking a facet library. Ristov et al. [RGU+26] evaluate four LLMs generating serverless workflows with error feedback over up to ten iterations. Claude 3.5 Sonnet was the most reliable, and reviewers judged none of the code production-ready, but success was defined as "ran" and trial counts are not reported. That is the measurement a composition harness for Facetwork must improve on (§15.15).

**Where Facetwork stands.** It matches this work in four places, and in each case it reached the shape for authoring reasons rather than security or reproducibility ones.

- *Plans are programs, separate from data.* An LLM writes FFL, the validator checks it with structured rule identifiers, and deterministic handlers do the work. That is the plan-then-execute shape of [CaMeL25] and [DP25], and the typed mediation [TM26] measured as reproducible. The catalog's review gate puts a human between generation and effect.
- *Durable, leaderless execution with stated semantics.* Step state is persisted, tasks are leased and reclaimed, and the written contract states at-least-once delivery with no fencing token (§15.10). Most agent-framework documentation asserts durability without stating its duplicate-execution window.
- *A memory of solved requests.* Catalog revisions are content-hashed, append-only and pinned per run, and `fw_catalog_match` returns a reuse, review or author-new verdict before anything is written (§16.3). This is the idea of [AWM24] and [SKNB26], with the added guarantee that a reused workflow cannot change underneath a run.
- *Provenance as a built-in.* `fw.provenance.Manifest` reports inputs with no recorded provenance instead of omitting them, and `fw.compare` reports the level at which two outputs agree rather than a boolean (§13.4b, §13.4c). That addresses the verification gap of [VG26] more directly than most agent frameworks, though no external study has assessed it.

It lags in the interfaces the ecosystem has standardised on. Its MCP server is stdio-only and pinned below version 2 of the SDK, so it has no Tasks, no HTTP transport and no authorization. It exports no OpenTelemetry. Its control plane is unauthenticated. An LLM loop inside a handler was one task, not journaled per call, so a reclaim paid for it again (per-call journaling has since been built; see the 21 December 2026 note in §15.15). Human approval happened in the chat session rather than as a durable runtime step (a durable approval facet has since been built; see the December 2026 note in §15.15). And its central composition claim has not been measured; by the standard [MAST25] sets, it is an assertion. These are listed as limitations in §15.15 and as future work in §16.3. The plan/data separation is also only a partial defence: the plan is fixed, but nothing yet stops a value derived from untrusted input reaching a mutating facet's arguments, which is the problem CaMeL's capability tracking addresses.

---

# Part II — The Facetwork Design

## Chapter 4. FFL: A Flow Algebra

### 4.1 Design goals

The Facetwork Flow Language is designed with four goals in mind:

1. **Authorable by domain experts.** An epidemiologist describing a genomic analysis pipeline, an urban planner describing a geocoding workflow, or an operations engineer describing a deployment cadence should be able to write and read FFL without being a Python programmer. This constrains the syntax to remain shallow.
2. **Statically checkable.** The parser and type checker should catch as many topology and typing errors as possible before execution. This implies a typed grammar with compile-time resolution of facet references.
3. **Implementation-agnostic.** FFL describes *what* each facet should do, typed by its parameters and return clause, but does not describe *how* it is implemented. A facet is implemented by a handler, and the handler is picked up by the runtime at execution time. The same FFL declaration can bind to a Python handler, a Scala handler, a remote service handler, or — in a special case — a language-model prompt.
4. **Composable.** Sub-workflows, mixins, implicit facets, and parallel branches all compose without tricky operator precedence. A reader should be able to trace the data flow with a finger.

### 4.2 Core constructs

An FFL program consists of **namespace declarations** containing **facet** and **schema** declarations. A facet is a typed computational unit; a schema is a typed record. An **event facet** (prefixed with `event`) is one whose computation is performed by an external handler rather than inline. A **workflow** is a facet designated as an entry point for execution.

A facet has a name, a parameter list, and either an inline body or a return clause. In the inline case, the facet is derived entirely from its parameters. In the event-facet case, the implementation is delegated to a handler registered by name. In the workflow case, the facet is marked as executable and triggers the runtime to create a `fw:execute:<WorkflowName>` task.

```ffl
namespace osm.ops {

  schema OSMCache {
    url: String
    path: String
    date: String
    size: Int
    wasInCache: Bool
  }

  event facet PostGisImport(cache: OSMCache, region: String, force: Bool)
    => (output: OSMCache)

  workflow ImportRegion(region: String, force: Bool) => (output: OSMCache) andThen {
    c = DownloadPBF(region = $.region)
    s = PostGisImport(cache = c, region = $.region, force = $.force)
    yield ImportRegion(output = s.output)
  }

}
```

A workflow's signature is `=> (name: Type, ...)` declaring its typed return fields, followed by an `andThen { ... }` block that is the workflow's body. Inside a block, the `$` sigil denotes the block's **immediate container** — the step, facet, or workflow whose body or clause the block is — and `$.name` reads one of that container's attributes: its parameters and, once produced, its declared return fields alike, treated uniformly as fields on the container's record. In this top-level body the container is the workflow itself, so `$.region` and `$.force` are the workflow's parameters; locally-defined assignments (`c`, `s`) are reached by bare name. The `$` thus distinguishes *reaching out of the current block into its container* from *reaching across statements within the current block*, and the distinction is enforced by the compiler. A block may also reach further out: `$$` denotes the container's container, `$$$` one beyond that, and so on, one lexical hop per extra `$` — a generalisation that only becomes visible once blocks nest inside one another (§4.3.2). This is the simple case; the power of FFL comes in composition.

### 4.3 Composition: `andThen`, `foreach`, and `when`

`andThen { ... }` introduces a **block** — a lexical scope containing a set of assignments. Two rules govern blocks:

1. **Statements within a block share a scope.** Any assignment in the block may reference any other assignment in the *same* block by name, and the runtime orders execution according to the resulting data-dependency partial order.
2. **Statements cannot reach across block boundaries.** An assignment in one block cannot name an assignment in a sibling block or an outer block. To reference values from the block's immediate container — its parameters, its declared return fields — the block uses the container-attribute syntax `$.name`, and to reach a container further out it adds one `$` per level (`$$`, `$$$`, …; §4.3.2). What it cannot do is name a *step* in another block by that step's binding.

Sibling blocks — two `andThen { ... }` blocks attached to the same container, or two `andThen foreach` expansions in the same scope — execute concurrently with each other. Consequently, a workflow that wants analysis to happen *after* extraction cannot place the two in separate sibling blocks; it must either place them in the *same* block (letting data flow order the work) or chain the blocks so that the later block sees the earlier block's outputs through the container scope.

The single-block form is usually what you want:

```ffl
schema RouteStats    { count: Int, total_length_km: Float }
schema AmenityStats  { count: Int, by_type: Map[String, Int] }
schema BuildingStats { count: Int, total_area_m2: Float }

event facet ExtractRoutes(source: OSMCache)       => (result: RouteFeatures)
event facet ExtractAmenities(source: OSMCache)    => (result: AmenityFeatures)
event facet ExtractBuildings(source: OSMCache)    => (result: BuildingFeatures)
event facet RouteStatistics(routes: RouteFeatures)        => (result: RouteStats)
event facet AmenityStatistics(amenities: AmenityFeatures) => (result: AmenityStats)
event facet BuildingStatistics(buildings: BuildingFeatures) => (result: BuildingStats)

workflow ImportAndAnalyse(region: String)
    => (routes: RouteStats, amenities: AmenityStats, buildings: BuildingStats)
    andThen {
  c             = DownloadPBF(region = $.region)
  s             = PostGisImport(cache = c, region = $.region)
  routes        = ExtractRoutes(source = s.output)
  amenities     = ExtractAmenities(source = s.output)
  buildings     = ExtractBuildings(source = s.output)
  routeStats    = RouteStatistics(routes = routes.result)
  amenityStats  = AmenityStatistics(amenities = amenities.result)
  buildingStats = BuildingStatistics(buildings = buildings.result)
  yield ImportAndAnalyse(
    routes    = routeStats.result,
    amenities = amenityStats.result,
    buildings = buildingStats.result,
  )
}
```

Two features of this example deserve explicit commentary, because they are easy for new FFL authors to get wrong.

**First, a step is not a value.** `routes`, `amenities`, `buildings` — these names bind to *steps*, not to their outputs. A step is a node in the execution graph; it has a lifecycle (pending, running, completed, errored) and, on completion, exposes its declared return fields as named attributes. You therefore cannot `yield routes`; you can only yield the *attributes* of a step. Every event facet declares its return as `=> (name: Type, ...)`, and downstream code reads a completed step's values via `stepName.fieldName`. In this example, the extraction facets declare `=> (result: ...Features)`, the statistics facets declare `=> (result: ...Stats)`, and the `PostGisImport` facet (from §4.2) declared `=> (output: OSMCache)` — so we see the importer's output as `s.output` and each statistic as `routeStats.result`, `amenityStats.result`, `buildingStats.result`.

**Second, the workflow is its own facet.** A workflow's return clause declares the fields a caller of the workflow sees, and the `yield` statement is a constructor-like call on the workflow's own name assigning values to those fields. Here the workflow declares three return fields (`routes`, `amenities`, `buildings`), each with its own schema, and the `yield ImportAndAnalyse(...)` populates them from the completed statistics steps. A consumer calling `ImportAndAnalyse` from another workflow would then see a value with `.routes`, `.amenities`, `.buildings` — all three statistic schemas available in parallel — and could reach into any of them.

With those two rules in hand, the execution plan follows from data flow: `c` runs first; `s` runs after `c`; the three `Extract*` facets run concurrently once `s` completes; each `*Statistics` step runs after its corresponding extraction; and the workflow yields once all three statistics steps have produced their `result` attributes. The source order of the eight assignments has no bearing on the schedule; reordering them would produce an identical plan.

If the same workflow *were* written with two sibling `andThen` blocks, it would be broken, because the second block cannot see `routes` or `amenities`:

```ffl
// INCORRECT — do not do this
workflow BadImportAndAnalyse(region: String) => (stats: RouteStats) andThen {
  c = DownloadPBF(region = $.region)
  s = PostGisImport(cache = c, region = $.region)
} andThen {
  // ERROR: `s`, `routes`, `amenities` are not in scope here;
  // only $.region (a container attribute) is visible.
  ...
}
```

The two `andThen` blocks run concurrently; the second block has no access to names defined in the first. The only way for the second block to observe an upstream result is if that result has been promoted to a container attribute — a pattern that a few workflows use but most avoid in favour of the single-block form.

#### 4.3.1 When to use several sibling `andThen` blocks

If statements cannot cross block boundaries, and if a single block is already a data-flow-ordered concurrent computation, one might ask what the *point* of multiple sibling `andThen` blocks is. The answer is **independence and readability**.

Consider a workflow whose inputs split naturally into several unrelated processing tracks — for example, one that ingests a PBF file on one track and a CSV file on another, each producing a different piece of the final result. One could cram all of the statements into a single block and rely on the data-flow partial order to separate the tracks. For a handful of statements this is fine. For more, it becomes a wall of assignments whose independence is only discoverable by tracing variable names across lines. A reader who wants to understand the CSV branch has no syntactic signal of where it begins and ends; it is intermixed textually with the PBF branch even though the two never interact.

Multiple sibling `andThen` blocks let the author *show* that independence. Each block is its own scope, each runs concurrently with its siblings, and — this is the key — **each block ends in its own `yield`, populating a different field of the workflow's declared return**:

```ffl
workflow SummariseRegion(region: String, census_csv: String)
    => (geo: GeoSummary, demo: DemoSummary)
    andThen {
  c     = DownloadPBF(region = $.region)
  s     = PostGisImport(cache = c, region = $.region)
  geo   = GeoSummariser(source = s.output)
  yield SummariseRegion(geo = geo.result)
} andThen {
  rows  = LoadCensus(path = $.census_csv)
  stats = DemographicStats(rows = rows.result)
  yield SummariseRegion(demo = stats.result)
}
```

The two blocks share only the workflow's container attributes (`$.region`, `$.census_csv`) and the workflow's declared return fields (`geo`, `demo`). They run at the same time — `DownloadPBF` and `LoadCensus` are both emitted as soon as the workflow starts — and each block independently contributes one field of the final return by yielding into it. When both blocks have yielded, the workflow is complete and its return is `{ geo: ..., demo: ... }` populated from both tracks.

The contrast with a single-block equivalent is instructive:

```ffl
// Works, but harder to read as the workflow grows:
workflow SummariseRegion(region: String, census_csv: String)
    => (geo: GeoSummary, demo: DemoSummary)
    andThen {
  c     = DownloadPBF(region = $.region)
  s     = PostGisImport(cache = c, region = $.region)
  geo   = GeoSummariser(source = s.output)
  rows  = LoadCensus(path = $.census_csv)
  stats = DemographicStats(rows = rows.result)
  yield SummariseRegion(geo = geo.result, demo = stats.result)
}
```

Both forms produce the same execution plan. The multi-block form makes the structural independence of the two processing tracks visible at the top level of the workflow, and it localises each track's internal names (`c`, `s`, `geo` vs. `rows`, `stats`) to the scope where they matter. The single-block form mixes them.

A rule of thumb: **use separate `andThen` blocks when separate output fields are produced by wholly independent work**. Use a single block when there is real data flow tying the statements together. Blocks, then, are a notation not only for scope but for intent — the author tells the reader, by reaching for a second `andThen`, that this is a distinct track of work whose only interaction with its siblings is through the workflow's return.

One caveat: each `yield` assigns only the fields it names. A workflow that declares `=> (geo: GeoSummary, demo: DemoSummary)` and has two sibling blocks, one yielding `geo` and the other yielding `demo`, is complete only when both blocks have yielded. A yield that omits a declared field does not clear it; a field that is never yielded remains unset and the workflow does not complete. The compiler verifies that, across all reachable `yield` statements, every declared return field has at least one assignment.

`andThen foreach` iterates over a collection, creating one parallel branch per element, with the iteration variable exposed through the container:

```ffl
workflow ImportAllCountries(regions: [String]) andThen foreach region in $.regions {
  r = ImportRegion(region = $.region, force = false)
}
```

The runtime creates one child execution per region; they execute concurrently, subject to the fleet's concurrency budget.

`andThen when` is the conditional dispatch:

```ffl
result = s andThen when {
  case s.size > 1000000000 => { LargeRegionAnalysis(data = s) }
  case s.size > 100000000  => { MediumRegionAnalysis(data = s) }
  case _                   => { SmallRegionAnalysis(data = s) }
}
```

The `andThen when` expression evaluates exactly one branch. Together, `andThen`, `andThen foreach`, and `andThen when` provide enough control flow for all the workflows we have encountered without needing general-purpose loops. The absence of unbounded loops is not an accident; it is a deliberate restriction that makes topology statically tractable. Bounded iteration (foreach) is sufficient because the collections it iterates over are themselves either the result of upstream facets (and thus have known size at the iteration point) or parameters to the workflow.

#### 4.3.2 Nested blocks and the up-level operators

Everything so far has needed only `$` (the immediate container) and bare names (same-block siblings). Both suffice as long as blocks do not nest. But FFL blocks *do* nest: a step may carry its own body — `s = F(...) andThen { ... }`, `andThen foreach`, or `andThen when` attached to a step — and those bodies can themselves contain steps that carry bodies. Each level of nesting introduces a new immediate container, and `$` always binds to the *nearest* one. To reach an enclosing container from inside a nested block, FFL adds one `$` per level: `$$` is the container's container, `$$$` one beyond that, and so on. Each extra `$` is exactly one lexical hop outward; there is no operator for hopping *down* into an inner block or *sideways* into a sibling one, because neither is ever in scope.

A real workflow makes the mechanism concrete. This facet resolves a list of region names and then, for each resolved subregion in parallel, downloads its data and extracts populated places:

```ffl
facet ExtractPlacesAcrossSubregions(
  region_names: [String], min_population: Long, cache_policy: String
) => (place_paths: [String]) andThen {
  resolved = osm.Region.ResolveRegions(names = $.region_names, expand = "subregions")
    andThen foreach r in $.regions {
      cache  = osm.cache.Download(region = $.r, cache_policy = $$.cache_policy)
      places = osm.Population.AllPopulatedPlaces(cache = cache.cache,
                                                 min_population = $$.min_population)
      yield ExtractPlacesAcrossSubregions(place_paths = [places.result.output_path])
    }
}
```

Read the sigils level by level:

- In the outer block, `$` is the facet, so `$.region_names` reads the facet's parameter.
- The `foreach` is attached to the step `resolved`, so *inside the loop body the immediate container is `resolved`*. There, `$.regions` reads `resolved`'s own output field (`ResolveRegions` returns `regions`), and `$.r` reads the loop variable — the iteration variable lives on the loop's immediate frame alongside the container step's attributes.
- `$$.cache_policy` and `$$.min_population` walk one level out, past `resolved`, to the enclosing facet's parameters — which is where those names actually live. `resolved` has no `cache_policy`, so `$` would not find it; the up-level is not stylistic, it is the only spelling that resolves.

That last point is the crux: **the up-level operators are load-bearing, not sugar.** They earn their place when a name is shadowed — when an inner container and an outer one both declare an attribute of the same name and a step genuinely needs the outer one. The following minimal program is the case that forces them:

```ffl
event facet One(input: Int) => (output: Int)

workflow w1(input: Int) => (output: Int) andThen {
  o1 = One(input = $.input) andThen {
    o2 = One(input = $.input) andThen {
      o3 = One(input = $$$.input)
    }
  }
  yield w1(output = o1.output)
}
```

Three containers each expose an attribute named `input`: the workflow `w1`, the step `o1`, and the step `o2`. Inside `o2`'s body, `o3` can name all three, and only the up-level count distinguishes them: `$.input` is `o2`'s, `$$.input` is `o1`'s, `$$$.input` is the workflow's. Without the operators the three would collide and only one would be reachable; with them, each is spelled unambiguously and there is *no other spelling available*, precisely because the containing step is not nameable. Walking past the outermost container is a compile-time error (`REF_DOLLAR_OVERFLOW`): `$$$$.input` here has nowhere to resolve and is rejected by the validator.

**The pyramid is a smell, and the fix is decomposition, not deeper nesting.** Nesting steps merely to stack them in one another's scope is almost always the wrong reason to nest. It buys visibility at the cost of parallelism: five steps stacked five deep so the innermost can see all four outer results are thereby *serialised*, even when they share no data dependency. When a step needs to see several prior results, the idiom is to pass those priors as **facet-typed parameters** (§4.4.2) to a small gating facet, keeping the producers as flat siblings:

```ffl
event facet BuildImage(ref: String)  => (image: String)
event facet RunTests(ref: String)    => (passed: Boolean)
event facet AnalyzeRisk(ref: String) => (level: String)
event facet Ship(image: String, passed: Boolean, level: String) => (result: String)

facet Deploy(build: BuildImage, tests: RunTests, risk: AnalyzeRisk)
  => (status: String) andThen {
    s = Ship(image = $.build.image, passed = $.tests.passed, level = $.risk.level)
    yield Deploy(status = s.result)
}

workflow Release(ref: String) => (status: String) andThen {
  b = BuildImage(ref = $.ref)
  t = RunTests(ref = $.ref)
  r = AnalyzeRisk(ref = $.ref)
  d = Deploy(build = b, tests = t, risk = r)
  yield Release(status = d.status)
}
```

`b`, `t`, and `r` stay siblings in one block — the runtime runs them concurrently — and `Deploy` gates on all three by *naming them in its signature*, reading each as `$.build.image`, `$.tests.passed`, `$.risk.level`, every reference exactly one level deep. The dependency is documented in the type rather than buried in the shape of the nesting; the gating facet is reusable; and, tellingly, this construction validates identically under flat and relative scoping because it never reaches across scopes at all. The up-level operators exist for the genuine shadowing case above; the decomposition idiom is what keeps them rare.

### 4.4 Data-dependency semantics: concurrency by default

A defining property of FFL, and one that distinguishes it sharply from imperative workflow-as-code, is that **the textual order of statements in an `andThen` block does not determine execution order**. Execution order is determined solely by data dependencies inferred from the expressions.

Consider:

```ffl
workflow CompareStates() => (result: ComparisonReport) andThen {
  ca = Download(input = "ca.pdf")
  wa = Download(input = "wa.pdf")
  comparison = Compare(input1 = ca.output, input2 = wa.output)
  yield CompareStates(result = comparison.report)
}
```

The two `Download` facets have no data dependency on each other. FFL's semantics are that they execute *concurrently*: the workflow evaluator emits two tasks immediately, either of which may be claimed and executed by a different runner on a different host. The `Compare` facet references the outputs of both downloads; it is blocked until both have produced their typed results. When both have completed, the `Compare` task is emitted, claimed by whichever runner is next to poll, and executed.

The important negative claim is that the source order `ca; wa; comparison` does not *cause* `ca` to run before `wa`. Swapping the first two lines would not change the execution plan. A reader wishing to understand the runtime shape of a workflow should trace its data flow, not its statement order — and, in an FFL program, the data flow is written directly in the expressions.

This semantic is the same discipline that pure functional languages adopt with respect to let-binding order, and it is adopted here for the same reason: it frees the runtime to schedule work as aggressively as the data constraints permit, without the author having to reason about which statements they should write in which order. Imperative workflow-as-code systems approximate this through framework-specific constructs — a Temporal workflow that wants two activities to run in parallel must say so with something like `futures = [activity_a.execute_async(), activity_b.execute_async()]; workflow.wait_for_all(futures)`, and Airflow's TaskFlow API must be nudged with explicit `.expand()` or DAG-level parallelism settings. FFL needs no such ceremony because concurrency is the default and *sequencing* is what requires an explicit data dependency.

The `yield` at the workflow's tail declares the return value. The runtime computes the transitive closure of that value's dependencies and schedules them with maximal parallelism; anything not reachable from a yielded value is, semantically, unused and will typically be flagged as a compile-time warning. For authors who want explicit sequencing between steps that do not share a natural data dependency — for example, two operations with ordering requirements via external side effects — FFL offers successive `andThen` blocks rather than relying on source order. This makes the dependency visible: if a step must precede another, the source says so by placing them in successive `andThen` blocks rather than in the same block.

A single `andThen` block, then, is best understood as an **unordered set of assignments with a data-flow partial order** rather than a sequence of statements. The runtime schedules the set respecting that partial order; the reader reasons about the set respecting that partial order; the compiler verifies the partial order is well-formed.

#### 4.4.1 Yield semantics: immutable during execution, aggregated on block completion

FFL's block-mediated coordination (§5.8) has a corresponding data-model discipline worth making explicit. **During the execution of a block's steps, the block's input and output attributes are immutable.** Every step in the block sees the same snapshot of container attributes (`$.region`, `$.census_csv`, and so on) and the same bindings to its siblings; nothing a step does while running can change what another step in the same block observes. There is no mid-execution mutation for an author to reason about, and therefore no data race for the implementation to defend against.

**Yields do not mutate; they accumulate.** A `yield` statement does not write into the container's output fields the moment it is executed. Instead, yields are **collected** as the block's steps complete, and when the block as a whole is complete, the accumulated yields are **applied to the container's declared return fields as a single atomic assignment**. The model is closer to a transactional commit at the block boundary than to imperative assignment: no partially-yielded state is ever visible to another block, another step, or the workflow evaluator.

This discipline is what makes sibling `andThen` blocks safe to run in parallel without any coordination between them. Two blocks that yield into different return fields of the same workflow cannot race, because neither yield is visible until its own block has finished; and the block evaluator of §5.8 processes the aggregated yields serially as each block completes.

**Collection and map return fields aggregate across multiple yields.** If a workflow declares a return field whose type is `[T]` or `Map[K, V]`, and the field receives more than one yield — across sibling blocks, across iterations of `andThen foreach`, or across branches of an `andThen when` that each contribute to it — the yields are merged rather than overwriting each other. For `[T]`, the contributions are appended; for `Map[K, V]`, the contributions are unioned, with later keys taking precedence over earlier ones. This is the semantic that makes `andThen foreach` useful as an aggregate reducer: each iteration's yield adds to the collection, and the final field is the merged result of all iterations.

A worked example:

```ffl
workflow AllRegionStats(regions: [String])
    => (stats: [RegionStats])
    andThen foreach region in $.regions {
  s = ImportRegion(region = $.region, force = false)
  r = RegionStatistics(source = s.output)
  yield AllRegionStats(stats = [r.result])
}
```

Each iteration yields a single-element list into `stats`. The workflow's final `stats` is the concatenation of every iteration's yield. Scalar return fields do not aggregate in this way — a workflow that yields a scalar twice is a compile-time error, because there is no ambiguity-free merge of two scalars of unrelated provenance. Aggregation is opt-in through the return field's declared type.

The practical effect of these rules is that `yield`, viewed from inside the language, behaves like the commit phase of a transaction scoped to a block, and viewed from outside the language, behaves like a reducer that absorbs contributions from every path that reaches it. Both views are correct; neither requires the author to reason about interleaved concurrent writes.

#### 4.4.2 Pass-by-step: parameters typed as facets

The reference forms presented so far carry a single value — `s1.field` selects one attribute, `$.field` reads one of the immediate container's attributes (and `$$.field` one of an outer container's). FFL admits a third form: when a parameter's declared type is itself a facet name, the argument bound to that parameter is **a reference to a whole step** rather than a copy of one of its fields.

```ffl
facet Value(input: String) => (output: String)

facet Consumer(facetRef: Value) => (output: String) andThen {
    yield Consumer(output = $.facetRef.output)
}

workflow Demo(input: String) => (output: String) andThen {
    s1 = Value(input = $.input)
    s2 = Consumer(facetRef = s1)
    yield Demo(output = s2.output)
}
```

`facetRef: Value` declares that `Consumer`'s `facetRef` parameter expects a step whose call target is the facet `Value`. The argument is the bare step name `s1`, not `s1.output`. Inside the consumer body — and inside its handler, if it is an event facet — `facetRef` is a **FacetRef**: a small immutable record carrying the upstream step's identity (`step_id`, `workflow_id`, `facet_name`). The reference's contents are resolved lazily: `$.facetRef.output` causes the evaluator to load the upstream step's record on first use and read the named attribute from it; subsequent reads in the same evaluation context are served from a per-tick cache. Both bound input attributes and computed output attributes are accessible through this path, because the dependency tracker blocks the consumer's task from being claimed until the upstream step is in a terminal completed state with both kinds of attribute persisted.

The motivation is the same as the motivation for any reference type: avoiding the need for the producer to project every potentially-interesting field into the signature in advance. A pipeline that hands a whole `OSMCache` step downstream can let each consumer read just the fields it needs, without the producer enumerating them. The cost is paid in the consumer's own evaluation, not at the call site, and the reference is **read-only by construction** — there is no write API on the FacetRef and no way for a consumer to mutate the upstream step. A handler that wishes to derive a new value from a referenced step does so by returning its own outputs, which become the handler's own step record, distinct from the upstream's.

The validator enforces facet-name match (rule `STEP_REF_FACET_MISMATCH`): passing a step of a different facet to a FacetRef parameter is a compile-time error. **Mixin compatibility** is now part of the match — a step is acceptable if its call target is either the declared facet itself or any of that facet's declared mixin targets (transitive through nested mixin compositions). This treats `with M()` on a facet sig as a structural "extends" relationship for reference-typing purposes, so a step that declares `MyFacet with Auditable()` can be passed where an `Auditable` is expected without re-projecting it.

This third reference form composes naturally with the data-dependency discipline introduced above. A FacetRef is, for the purposes of dependency analysis, a reference to its target step exactly as `s1.field` would be; the dependency tracker reads `path[0]` regardless of whether the path is bare or dotted. Concurrency-by-default and block-scoped immutability of inputs (§4.4) hold without modification. The new form simply extends the kinds of value an `andThen` block can pass around, without altering the rules by which the runtime decides what runs when.

A facet signature may declare mixins with the syntax `with M() as <alias>`, and a consumer that holds a FacetRef can then address each aliased mixin's sub-step through `$.fref.<alias>.<field>`. This makes the per-mixin work visible to downstream consumers without forcing the producing facet to re-project mixin outputs into its own returns. The alias shares the consumer-side namespace with the facet's own params and returns; a compile-time rule rejects collisions — for instance, `facet F3(m1: String) with M1() as m1` is illegal because the alias `m1` shadows a primary parameter. Mixins declared without an `as` alias are deliberately unreachable from FacetRef consumers: they remain part of the facet's composition but are private to it, the namespace-discipline analogue of an unexported method. Aliases therefore serve two purposes at once — they give consumers a stable name to address mixin sub-steps, and they form an opt-in surface boundary that determines what a facet exposes through pass-by-step.

The same `with` keyword that attaches mixins to a signature also chains additional targets in a `yield` statement, so the producing facet's body reads symmetrically with its declaration:

```ffl
facet F2(input: String) => (output: String)
    with M1() as m1
    with M2() as m2
    andThen {
        yield F2(output = $.input)
            with M1(output = $.input)
            with M2(output = $.input)
    }
```

A single `yield F2(...) with M1(...) with M2(...)` is parsed as one statement per target — the compiler unpacks the chain into independent yields, each subject to the usual yield-target rules. The chained form removes the visual asymmetry between a signature that lists its mixins on stacked lines and a body that would otherwise need three separate `yield` statements to fan results back across them.

Each aliased mixin a consumer sees through `$.fref.<alias>` is a **separately-executed sub-step**, persisted as a real row under the parent and visible in the dashboard tree. When the parent's `FACET_INIT_BEGIN` runs, the sig-level mixin args (`with M(x = $.input) as alias` on the facet declaration) are evaluated in the parent's scope and become the mixin sub-step's bound params. The sub-step then walks its own state machine — initialising from those pre-bound params, running the mixin facet's own `andThen` body with `$.` isolated to the mixin's own attributes (no workflow-root inheritance, no reach-out to the parent), capturing any yields onto its returns, and terminating before the parent's body begins. Multiple aliased mixins on the same parent run concurrently. A mixin that errors halts the parent.

The producing facet's body sees the mixin's executed returns through `$.alias.field` — at the boundary between mixin execution and parent-body execution, the runtime snapshots each mixin sub-step's `{params, returns}` into `parent.params[alias]`, refreshing the FACET_INIT nested dict with the post-execution view. From the parent body's side, the alias is just another attribute on the container. From a downstream FacetRef consumer's side, the alias is a sub-step lookup: `$.fref.alias.field` resolves to the live persisted sub-step (so any parent-body yields that target the alias — `yield aliasName(...)` or the chained `yield F(...) with M(...)` form — appear in the consumer's view, since they are written to the sub-step at the parent's STATEMENT_CAPTURE_BEGIN). The consumer-side resolver checks the alias path first, then the parent's `returns` and `params`, so the live sub-step beats the parent-side snapshot whenever the two would disagree — which is exactly when a parent-yield override has happened.

Two equivalent producer-side forms exist for writing to a mixin sub-step from the parent's body: a chained `yield F2(...) with M1(out = ...)` (which the parser unpacks into independent yields, one per target) and an explicit `yield m1(out = ...)` addressed by alias. The chained form remains valid when at most one alias points at a given mixin facet; when two aliases point at the same target the chained form is ambiguous and the validator (`YIELD_TARGET_AMBIGUOUS`) requires the alias-named form. Either way the routing is by alias, not by facet name. Un-aliased mixins do not have a sub-step at all — they remain pure configuration, their sig-args flat-merged into the parent's params per the v0.21.0 contract, and they are deliberately unreachable from FacetRef consumers (`REF_INVALID_FACET_REF_ATTRIBUTE`).

### 4.5 Mixins, implicits, and inheritance-by-composition

Mixins let one facet be defined as the combination of several others:

```ffl
event facet EnrichedImport(cache: OSMCache) => (result: OSMCache)
  with PostGisImport(cache = $.cache, region = $.cache.region)
  with IndexSpatial(source = $.cache)
  with PublishAudit(source = $.cache)
```

Mixins are not inheritance in the object-oriented sense — FFL has no classes — but they serve a similar purpose: factoring shared sub-computations out of many specific ones.

#### 4.5.1 Execution phases: mixins, primary facet, step-level blocks

The full execution model for a call with mixins, a primary-facet body, and a step-level `andThen` is a layered, phase-by-phase evaluation. It is easiest to see in a worked example with deliberately small names.

```ffl
event facet LoadA(key: String) => (a: Int)
event facet LoadB(key: String) => (b: Int)
event facet LoadC(key: String) => (c: Int)
event facet Sum(a: Int, b: Int) => (total: Int)
event facet Label(a: Int, b: Int, tag: String) => (text: String)
event facet Format(a: Int, b: Int, c: Int, doubled: Int, tagged: String)
    => (result: String)

// A composite facet:
//   - two mixins (LoadA, LoadB), each contributing one output field
//   - two primary andThen blocks, each contributing another output field
facet Gather(key: String)
    => (a: Int, b: Int, doubled: Int, tagged: String)
    with LoadA(key = $.key)
    with LoadB(key = $.key)
    andThen {
      s = Sum(a = $.a, b = $.b)
      yield Gather(doubled = s.total * 2)
    } andThen {
      m = Label(a = $.a, b = $.b, tag = $.key)
      yield Gather(tagged = m.text)
    }

// A workflow that uses Gather as a step and post-processes with a
// step-level andThen attached to the call site.
workflow Report(key: String) => (message: String) andThen {
  g = Gather(key = $.key) andThen {
    c = LoadC(key = $$.key)
    f = Format(a = $.a, b = $.b, c = c.c, doubled = $.doubled, tagged = $.tagged)
    yield Report(message = f.result)
  }
}
```

When `g = Gather(...)` is evaluated, the runtime proceeds in three distinct phases:

**Phase 1 — Mixin phase.** The two mixins declared by `with LoadA(...)` and `with LoadB(...)` execute **concurrently**. Each mixin sees only `Gather`'s *input* attributes (`$.key`) and contributes to a different output field of `Gather` (`a` from `LoadA`, `b` from `LoadB`). The mixin phase completes only when every `with` clause has yielded. At the boundary between Phase 1 and Phase 2, the output fields yielded by mixins — here, `a` and `b` — are atomically applied to `Gather`'s container attributes.

**Phase 2 — Primary facet phase.** The primary facet's `andThen` blocks are now eligible to run. Crucially, at this point `$.a` and `$.b` *are* readable from inside Phase 2, because the mixin phase has committed them to the container. The two primary `andThen` blocks execute concurrently with each other (they are sibling blocks per §4.3), each reading `$.a` and `$.b` and contributing a different output field (`doubled` and `tagged`). Neither primary block can read the other's yields — scalar outputs yielded in sibling blocks do not become visible to each other mid-phase — but both can freely read mixin outputs. When both primary blocks complete, their yields are atomically applied to the container, so that by the end of Phase 2, `Gather`'s four output fields (`a`, `b`, `doubled`, `tagged`) are all populated.

**Phase 3 — Step-level block (attached to the step).** The `andThen { ... }` appended to the call `g = Gather(key = $.key)` is the *step-level* block. (The call's own argument, `key = $.key`, is evaluated in the workflow's top-level block, where `$` is `Report`.) It executes after Phases 1 and 2 have fully completed. Under relative scoping the block's **immediate container is the step `g` itself**: `$` denotes `g`, so the fully-assembled step output is read as `$.a`, `$.b`, `$.doubled`, `$.tagged` — the container step is not nameable from inside its own body, so one writes `$.a`, never `g.a`. The enclosing workflow `Report` is one hop further out, reached with `$$`; that is why `LoadC(key = $$.key)` walks up past `g` (a `Gather`, whose own `key` `$.key` would also name, but the intent here is the workflow's input) to `Report`'s parameter. In this example the block performs a fresh `LoadC` call — its own sibling, read by bare name `c.c` — and then calls `Format` using all of the container step's outputs plus the newly-loaded `c`.

Three visibility rules follow, which taken together capture the whole model:

1. **Phase 1 sees only inputs.** Mixins cannot see the primary facet's yields or other mixins' yields. They are pure functions of the container's inputs.
2. **Phase 2 sees inputs plus Phase-1 yields.** Primary `andThen` blocks can read every attribute yielded by any mixin, because Phase 1 has already committed. They cannot read sibling primary-block yields — those are still accumulating — and they cannot read attributes that will only be produced by the step-level block.
3. **Phase 3 sees the completed step.** The step-level block's immediate container is the step it is attached to, so it reads that step's assembled attributes as `$.fieldName` (the step is not nameable from inside its own body) and reaches the enclosing workflow's attributes with `$$`. It only runs after every field has been assigned by Phase 1 or Phase 2.

The model composes cleanly with everything said earlier. The atomicity described in §4.4.1 — "yields are collected and applied atomically at block completion" — now has a richer story: it applies at every phase boundary, not just at the end of a single block. Phase 1's aggregated yields are committed atomically to the container; Phase 2's aggregated yields are committed atomically; Phase 3 sees the committed total. No phase ever observes a half-populated step, and no concurrent writers within a phase can race because the phase's yields are accumulated and applied only at its boundary.

This is the whole of the composition model, stated as plainly as the author can manage. A reader who has absorbed it can then read arbitrarily complex FFL with confidence: mixins are the "before" contributions, primary `andThen` blocks are the "during" contributions, step-level `andThen` is the "after" block at the caller's site, and every transition between phases is an atomic commit of the phase's accumulated yields.

#### 4.5.2 Aliased mixins: sub-steps, not flat contributors

The phase model in §4.5.1 frames mixins as "before" contributions that flat-merge into the container's attributes. That picture is accurate for the historical use of mixins as configuration carriers and for un-aliased mixins today — `with RetryPolicy(max = 3)` writes nothing to the dashboard tree, and its sig-args are just evaluated in the parent's scope and folded into `parent.params`. An **aliased** mixin (`with M(x = $.input) as alias`) is more than that. It is a real persisted sub-step whose lifecycle is a small instance of the same machine the parent walks: it initialises from its sig-args (pre-bound by the parent at the parent's `FACET_INIT_BEGIN`), runs the mixin facet's own `andThen` body with `$.` isolated to its own attributes, captures its yields onto its returns, and terminates before the parent's body runs. Sibling aliased mixins run concurrently. A mixin sub-step that errors propagates to the parent.

The atomic commit at the Phase-1/Phase-2 boundary still applies, but in a refined form: rather than flat-merging mixin yields into the container's attributes, the runtime takes a `{params, returns}` snapshot of each aliased mixin sub-step and writes it under `parent.params[alias]`, replacing the FACET_INIT-era nested dict of sig-args. The parent's andThen body then reads `$.alias.field` against this snapshot. A downstream FacetRef consumer, on the other hand, reads through a separate path that bypasses the snapshot and resolves directly to the live persisted mixin sub-step — which is why parent-yield overrides applied at the parent's `STATEMENT_CAPTURE_BEGIN` are visible to consumers but not to the parent's own snapshot read.

The result is a precise vocabulary for what a facet exposes to its consumers. The facet's own returns belong to the facet — they are the public surface in the conventional sense. The facet's aliased mixins belong to those mixins as named sub-surfaces — each one a separately-failing, separately-retrievable unit of work, addressed by alias. Un-aliased mixins remain private composition state, accessible only to the parent at the parent's `FACET_INIT_BEGIN` time (as sig-args flat-merged into params). The three modes give the author a graded vocabulary for visibility: public-by-name (a primary return), public-by-alias (an aliased mixin's sub-step), and private (an un-aliased mixin). The compile-time rule `MIXIN_ALIAS_NAME_CONFLICT` ensures the three name-spaces stay disjoint on any one facet.


Implicit facets are parameters resolved by name rather than by position:

```ffl
workflow ImportWithImplicitLogger(region: String) => (result: OSMCache) andThen {
  implicit logger = AuditLogger(region = $.region)
  c = DownloadPBF(region = $.region)
  s = PostGisImport(cache = c, region = $.region)
  // The logger is implicitly passed to any facet that declares it
  yield ImportWithImplicitLogger(result = s.output)
}
```

Implicit facets dramatically reduce the parameter-threading overhead of workflows with shared concerns (logging, metrics, authentication). They are resolved statically at compile time: the compiler matches implicit declarations to facet parameters by name and type, erroring if more than one candidate or none match. This gives implicit resolution the static checking that runtime service-locator patterns lack.

### 4.6 Error handling: `catch` and `catch when`

FFL makes error handling part of the flow language rather than relegating it to handler internals:

```ffl
s = DownloadPBF(region = $.region) catch when {
  case $.error_type == "NetworkError" => {
    retried = DownloadPBF(region = $$.region, mirror = "backup")
  }
  case $.error_type == "DiskFullError" => {
    cleared = CleanCache()
    retried = DownloadPBF(region = $$.region)
  }
  case _ => { failed = FailWorkflow(reason = $.error) }
}
```

A `catch when` clause is itself a block, and under relative scoping (§4.3.2) its immediate container is the **caught step** — here `s` — so `$` denotes that step. On top of the step's ordinary attributes the runtime exposes two synthetic fields inside a catch clause: `$.error_type` (the error's type) and `$.error` (its message). The enclosing workflow is one hop further out, so its own inputs are reached with `$$` — that is why the retries call `DownloadPBF(region = $$.region)`. `catch when` cases are statically matched against a typed error schema; the compiler verifies that every case is reachable and that the final catch-all is present if the cases are not exhaustive. This lifts error handling from a handler-internal `try/except` — invisible to the orchestrator — into a topology-visible construct that the dashboard renders and that the compiler can type-check.

### 4.7 Prompt blocks: first-class LLM integration

A prompt block is a facet whose implementation is an LLM invocation:

```ffl
event facet TriageIncident(logs: [String]) => (report: TriageReport) {
  prompt {
    system "You are an experienced site reliability engineer."
    template "Given these log lines, identify the probable root cause: {{$.logs}}"
    model "claude-opus-4-6"
  }
}
```

Prompt blocks are event facets whose handler is the Facetwork runtime itself rather than user code. The runtime handles the API call, retries, token accounting, and response parsing against the declared return schema. This is a concrete example of FFL's decoupling of *what* from *how*: the prompt facet declares a typed input and typed output, and the implementation is supplied by the runtime via a generic LLM-call handler.

One subtler point worth noting: the introducer (`prompt`) and the three directive words (`system`, `template`, `model`) are deliberately **soft keywords** — recognised only in the prompt-block position via a contextual lexer plus a semantic check in the AST builder. The same identifiers remain available everywhere else in the grammar: as parameter names (`event facet CreateMessage(prompt: String, system: String, model: String)`), as schema field names, as named-argument keys. This matters once a package like the Anthropic SDK wrapper, where `prompt` and `system` are the natural names for the request payload, becomes part of the ecosystem: hard-reserving those words would force every such package to use awkward synonyms (`user_prompt`, `system_prompt`). Soft keywords are also a small concession to AI-generated FFL, where the surface vocabulary an LLM reaches for overlaps almost exactly with the prompt-block lexicon.

### 4.8 Script blocks: controlled escape hatch

Occasionally a pure-FFL description is not enough, and the workflow author genuinely needs to compute something:

```ffl
s = ComputeDerivedSize {
  script python """
    return {"size": cache.size * multiplier}
  """
}
```

Script blocks are executed in a sandboxed Python subprocess with a controlled input/output boundary. They are the escape hatch of last resort. (An earlier version said the compiler warns on their use; it does not. The validator checks only that a block is non-empty and names a supported language.) Most FFL programs contain none; the ones that contain many are a code smell indicating that too much logic is escaping the language.

*Update (October 2026).* Two things have changed. First, a script can now be bound to a named `environment` that declares its language and a frozen dependency list (canonical example `11-environment-script.ffl`). The environment's content hash becomes a claim-routing dimension, so only a runner that provides that environment claims the task (§5.6, [`script-environments.md`](../architecture/script-environments.md)). Second, an audit of the sandbox found that 12 of 15 well-known CPython escapes worked, one of them reading the database URL in three lines. The subprocess environment is now an allowlist, credentials are granted per import, and a syntax check plus guarded attribute access close the known escapes; all 48 existing script blocks still pass. The sandbox is documented as defence in depth, not a trust boundary, and should be read that way here.

### 4.9 Type system

FFL has a Hindley-Milner-flavoured type system specialised to workflow concepts. The primitive types are `String`, `Int`, `Float`, `Bool`, `Null`. Compound types include `List[T]`, `Map[K, V]`, and record types declared via `schema`. There is no parametric polymorphism on user-defined facets — every facet has a concrete type signature — but schemas can be recursive, and the type checker handles structural subtyping on record literals, so that a value of type `{ name: String, size: Int, extra: String }` can be passed where `{ name: String, size: Int }` is expected.

The type checker runs before emission. Its job is to verify that every facet call's parameters match its declared signature, that implicit resolution is unambiguous, that `yield` values are compatible with the workflow's declared return, and that `catch when` cases exhaust the error type. Compilation errors include line and column numbers, so that error messages can be rendered in the dashboard as clickable anchors in the FFL source.

### 4.10 Why a DSL, not a library?

The natural question is why Facetwork needs a new language at all. Why not simply expose the facet/workflow abstractions as a Python library with decorators? This is the Temporal/Prefect/Dagster approach. I give three reasons why the DSL choice is not merely aesthetic but functional.

**First, compile-time topology checking.** In a library-based system, the workflow graph is constructed by running Python code. Static analysers can be written that do some checking (Dagster's linter, Temporal's workflow-sandbox), but they are always playing catch-up with what the dynamic language actually allows. In FFL, the graph is the parse tree. Type errors, unreachable branches, and misnamed facet references are caught by a parser with <1 KLOC of Lark grammar.

**Second, compile-time separation of concerns.** The author of a workflow should not need to know how any particular facet is implemented. In a library-based system, the workflow code imports the step implementations directly; refactoring the implementation affects the workflow author. In FFL, the workflow author references facets by qualified name; the binding to a handler happens at registration time. An operator can swap the implementation of `osm.Source.PostGIS.ExtractRoutes` without touching any workflow.

**Third, IDE and dashboard tooling.** FFL's small, fixed grammar makes it feasible to build language servers, syntax-aware dashboards, and visual editors in a way that general-purpose code does not. One now exists: `fw ffl lsp` reports the validator's diagnostics as the author types, each with its `rule_id` (64 are emitted, each with its own rule document) and a link to that rule's explanation. The Facetwork dashboard renders FFL source inline with execution state, linking each step's current status to the corresponding source line. An equivalent affordance for Python workflow code would require running a debugger.

The cost of a DSL is real — users must learn it, documentation must be maintained, the compiler must be kept correct — but the benefits accrue monotonically as workflows grow in number and authors multiply. In the limit of one workflow written by one author, there is no reason to use a DSL. In the limit of fifty workflows written by ten authors across five domains, there is no reason not to.

## Chapter 5. The Distributed Coordination Model

### 5.1 Overview

Facetwork's coordination model has four moving parts:

1. **Tasks**: rows in a MongoDB collection representing pending or in-flight work.
2. **Runners**: long-running server processes that claim tasks.
3. **Handlers**: functions within a runner that execute a specific facet.
4. **The workflow evaluator**: a component within each runner that, on completion of a step, updates the workflow graph and enqueues the next tasks.

The central design property is: **there is no coordinator**. No master scheduler, no message broker, no lock service. Every runner is symmetrical; the database is the only shared state; coordination decisions are made by atomic database operations.

### 5.2 The task document

Each task is one MongoDB document. The relevant fields are:

```
uuid: str                      # task identifier
name: str                      # facet name to dispatch
runner_id: str                 # workflow instance id
workflow_id: str               # workflow definition id
flow_id: str                   # sub-flow id within the workflow
step_id: str                   # execution step id
state: str                     # "pending" | "running" | "completed" | ...
created, updated: int (ms)
lease_expires: int (ms)        # lease held by the claimer
task_heartbeat: int (ms)       # last heartbeat from the handler
server_id: str                 # current claimer's server uuid
retry_count, max_retries: int
timeout_ms: int                # per-handler timeout (0 = use default)
stage_budget_expires: int (ms) # per-stage timeout extension (Chapter 8)
stage_name: str                # name of active stage, for diagnostics
data: dict                     # serialised handler input
error: dict | None             # set on failure
```

The invariant we maintain is: **for every `(step_id, state="running")` pair, there is at most one task document**. This invariant is enforced by a *partial unique index* on that pair. MongoDB's partial index feature means the uniqueness applies only to documents matching the filter (`state = "running"`), which is exactly what we want: many tasks may be pending, but only one may be running per step at any time.

### 5.3 The claim protocol

A runner claims work by issuing a `find_one_and_update`:

```python
doc = tasks.find_one_and_update(
    {
        "state": "pending",
        "name": {"$in": eligible_task_names},
        "task_list_name": self.task_list,
        "$or": [
            {"next_retry_after": {"$exists": False}},
            {"next_retry_after": 0},
            {"next_retry_after": {"$lte": now}},
        ],
    },
    {
        "$set": {
            "state": "running",
            "updated": now,
            "lease_expires": now + lease_ms,
            "server_id": self.server_id,
        }
    },
    return_document=ReturnDocument.AFTER,
)
```

The update is atomic at the document level: `find_one_and_update` is a compare-and-swap on one document, so no two runners can both see the document as pending and both claim it. That property does not depend on replication. (An earlier version of this sentence attributed it to a *majority* write concern. The evaluated deployment is a single standalone MongoDB node with no replica set, where the write concern does not arise. The cost of that choice is that the coordination store is a single point of failure; see §15.10. A start-up check now enforces the replicated case: on a replica set, a write concern below majority is refused, and so is `w=0` on any topology; see `docs/reference/execution-semantics.md` §5.1.) The partial unique index provides a second-level defence: if two concurrent `find_one_and_update` calls somehow raced past the atomic selection — they will not, but defence in depth is cheap — the unique index would reject the duplicate `running` document.

This is the entire claim protocol. There is no broker. There is no coordinator. There is no leader election. There is not even a task distribution algorithm in the usual sense: each runner asks the database for a task and is given one or not.

### 5.4 Per-runner fetch and workload partitioning

The claim protocol of §5.3 describes a single atomic transition. The fleet-wide behaviour follows from each runner executing that transition independently. There is no central dispatcher, no work-stealing queue, and no inter-runner channel: each runner's poll loop is a closed feedback circuit between itself and the database.

**Polling is local.** Every runner runs its own poll loop, with its own period (configurable; default one second). RunnerA's poll cadence has no effect on RunnerB's; a runner that is busy executing a long task is the only thread blocked, and other runners continue claiming and dispatching normally. There is no shared in-memory data structure to contend on between processes — even processes on the same physical machine coordinate only through the database.

**Eligibility is a query, not a routing decision.** A runner's claim issues the find_one_and_update with three filter components:

1. `name ∈ <handler-set> ∪ {fw:execute, fw:resume}` — only tasks for facets this runner can dispatch, plus the protocol tasks every runner participates in.
2. `task_list_name = <runner's configured list>` — a single string identifier; default `"default"`.
3. `state = "pending" ∧ retry_eligible` — claimable in the lifecycle sense.

The handler-set filter is built once at runner startup. A registry-mode runner enumerates the `handler_registrations` collection (§6.1), verifies that each entry's module is importable in *this* process, and registers a proxy only for those that load. In a per-example deployment — one container per `fwh_*` package — each container's handler set is exactly that package's facets, and the name filter alone produces deterministic routing: no other runner's filter can match the same task.

**Two regimes follow.** When two runners' filters intersect (both can dispatch the same name on the same list), a claim races between them; MongoDB's per-document atomicity ensures exactly one wins and the other returns `None` and polls again. No fairness is guaranteed across the racers; whichever finishes the database round-trip first claims. When two runners' filters are disjoint, their queries return tasks from non-overlapping subsets of the collection and they cannot race at all. The expected throughput of a runner is independent of the load on a runner whose filter does not intersect — a thousand-task backlog on an `osm` runner adds zero latency to claims on an `anthropic` runner, because the latter's query never sees those documents.

**Workload partitioning via `task_list_name`.** The `task_list_name` field partitions queues so unrelated workloads — say, fast LLM calls and slow PBF imports — cannot starve one another. The label is *derived*, not configured: it is the **top-level namespace of the facet** (`osm.cache.Download` → `osm`), computed identically on both sides of the queue. A task's producer stamps it with the namespace of the facet being invoked; a consumer polls the namespaces of the handlers it has loaded. Because both sides read the same intrinsic fact — the qualified name — the partition label can never desync from where the handler lives: a task is claimed only if it is on one of the runner's namespace lists *and* the runner advertises its facet. Partitioning is therefore an emergent property of the handler set, requiring no operator configuration and no per-workflow routing table.

The partitioning is preserved end-to-end by three properties: bootstrap tasks are stamped at submission time using the resolver against the qualified workflow name; child event tasks created by completion handlers read the same configuration in the runner's process; and the per-document atomicity of the claim ensures that exactly one runner — necessarily one whose `--task-list` matches the stamped value — ever dispatches a given task.

**Task creation is also lock-free.** The dual of the claim — task creation — has the same lock-free property. Each task carries a unique `uuid` generated by the producer, and is written through `save_task` as a single `replace_one(upsert=True)`. The orchestrating runner is the sole writer for the step tasks it generates from its own workflow execution; bootstrap and resume tasks are written once by their submitters. No two writers compete for the same document, so there is no producer-side contention to coordinate around either.

**Implications for the coordinator-free thesis.** A natural objection to coordinator-free designs is that they trade simplicity for the inability to partition or prioritise. Facetwork's partitioning shows that the trade is not forced: a coordinator was never needed for routing, because routing reduces to a query filter that the database evaluates atomically per claim. The same is true of recovery (§5.5), correctness (§5.6), and block-mediated advancement (§5.8). The pattern generalises: every place where a classical design would reach for a coordinator, Facetwork instead reaches for the database's per-document atomicity primitive, which it pays for once and reuses everywhere.

The cost is paid in two places. First, the database carries every claim request, every continuation, every state transition — its throughput must scale with the fleet, and an under-provisioned cluster bottlenecks the whole system. In practice, MongoDB's compound indices on `(state, name, task_list_name)` make per-list claims cheap enough that the bottleneck shows up only at fleet sizes well beyond the design target. Second, the rules of partitioning are encoded in operator-facing configuration rather than runtime API; misconfiguration (a runner polling a list that no submission writes to, or vice versa) produces silent idleness rather than an error. The dashboard surfaces per-list task counts and per-runner claim statistics so misconfiguration is observable, but it is not enforced at startup. This is a deliberate operational simplification: the same flexibility that allows the operator to partition by namespace also allows ad-hoc partitions (one-off cleanup runners, isolated test queues) without coordinator changes.

#### 5.4.1 Horizontal scaling within a partition

The partitioning model in this chapter pairs naturally with horizontal scaling *within* a partition: N identical replicas, all configured with the same `--task-list`, all running the same handler set. The claim protocol does not change. Each replica polls independently; each claim is the same atomic `find_one_and_update`; the partial unique index on `(step_id, state="running")` ensures that even under contention the database admits exactly one claimer per task. Adding a replica is therefore equivalent to adding another concurrent caller of the claim primitive — no leader election, no in-fleet handshake, no schema change.

In practice the throughput scales linearly with replicas up to the point where the database becomes the bottleneck. A small empirical check is illustrative. With three `osm-geocoder` replicas polling a single `osm` list, ten concurrent `AnalyzeRegion` runs against the Liechtenstein extract dispatched 330 step tasks across the fleet, distributed 112 / 109 / 109 (34% / 33% / 33%). The expected distribution is uniform, because every replica's claim is symmetric: same query, same atomicity guarantee, same race conditions. The measured distribution is within 1% of uniform, with no fairness mechanism beyond per-document atomicity. The slight asymmetry comes from a small variance in poll-loop phase: a replica that wins a claim early in a cycle finishes its handler, returns to the poll loop, and sometimes wins the next claim before its peers have re-polled. The variance is bounded by the ratio of handler duration to poll period, and it converges to uniform as either ratio narrows.

There is no fairness guarantee — a single very-fast replica could in principle out-claim its peers — but in workloads where handler durations exceed the poll period (the common case), the imbalance is small and self-correcting. For workloads where strict fairness matters, the operator's recourse is to push concurrency further down into the handler (smaller granularity → more atomic claims → smaller imbalance) rather than to introduce a scheduler. The author has not yet encountered a workload where this trade was unsatisfactory in practice.

A small but real operational benefit follows from replicas being symmetric and unnamed: an operator can scale up or down in place without coordinating with the running fleet. `docker compose up -d --scale runner-osm-geocoder=3` brings two new replicas online; each registers itself with MongoDB, immediately starts polling, and begins claiming tasks. `--scale runner-osm-geocoder=1` removes two; their in-flight tasks fail their lease and are reclaimed under §5.5's protocol. There is no "drain" step, no leader transfer, no membership change to gossip. The fleet is whatever set of replicas is currently heartbeating to the servers collection.

### 5.5 Lease-based reclamation

If a runner claims a task and then dies — kernel panic, OOM, power failure, a human kicking the plug — the task is lost. Recovery is the dual of claiming: after a timeout, any runner may reclaim the task by issuing a similar `find_one_and_update` that matches `state = "running"` and `lease_expires < now`:

```python
doc = tasks.find_one_and_update(
    {
        "state": "running",
        "name": {"$in": eligible_task_names},
        "task_list_name": self.task_list,
        "lease_expires": {"$lt": now, "$gt": 0},
    },
    {
        "$set": {
            "state": "running",
            "updated": now,
            "lease_expires": now + lease_ms,
            "server_id": self.server_id,
        }
    },
    return_document=ReturnDocument.AFTER,
)
```

Notice that this is a state-to-state transition: `running` → `running`. The atomic update ensures that even if two runners see the expired lease concurrently, only one successfully overwrites it (because the `find_one_and_update` is atomic over the single document and the `lease_expires` field value seen by the first runner would no longer match after the second runner's update). The partial unique index makes the dual guarantee: no two documents can both be `running` for the same `step_id`.

The handler renews its own lease by heartbeating. The heartbeat endpoint on the store writes both `task_heartbeat` and `lease_expires = now + lease_ms`. A handler that keeps heartbeating keeps its lease; a handler that stops — whether because it is stuck or because the process has died — lets its lease expire.

An empirical check confirms the protocol end-to-end. Running three `osm-geocoder` replicas, the author submitted a workflow and `docker kill`ed the replica that had just claimed the first task. The kill landed at *t* = 2 s after submission; the workflow ran to completion at *t* = 129 s, distributed across the two surviving replicas (17 and 16 tasks respectively, with zero tasks credited to the killed replica). The 127-second gap matches the configured reaper timeout (`FW_REAPER_TIMEOUT_MS = 120 s`) plus a few seconds for the survivor to claim, dispatch, and complete. Recovery requires no operator intervention and no coordination among the survivors — the reaper sweep is a single atomic update against the orphan task, run periodically by every runner.

### 5.6 Correctness arguments

**Safety.** At most one handler executes a given task at a given time. The argument is as follows. A task is *executable* when its state is `running` and its lease is unexpired. The partial unique index ensures that at any instant, at most one document exists with state `running` per `(step_id)`. The atomicity of `find_one_and_update` ensures that no two runners can concurrently transition that document from pending to running. The atomicity of lease reclamation similarly ensures that no two runners can concurrently overwrite `server_id` on an expired lease. Therefore, at any instant, at most one runner *believes* it holds the task. In particular, the previous holder's `server_id` has been overwritten; its subsequent writes will either be rejected (if the update filter includes the old `server_id`, which Facetwork's heartbeat update does implicitly via the `state = "running"` match on the *current* document) or be harmless (if they write stale progress fields that will be overwritten).

A stress test against the running system confirms the safety property under contention. Ten `osm-geocoder` replicas all polling the same task list, 100 concurrent workflows submitted within a 2-second window, produced approximately 3 300 distinct step-level task documents. All 100 bootstrap (`fw:execute:<Workflow>`) tasks completed cleanly. The 10 replicas claimed between 257 and 339 step tasks each — a 1.32× spread, indistinguishable from the per-poll first-come race that drives the distribution. (An earlier iteration of this experiment showed a 25× spread; that was caused by a stable-UUID seed bug on container restart, since fixed in `seed_example_flows`. The bug's mode of failure — bootstrap tasks aborting with "Flow not found" — is the kind of orthogonal issue that empirical work tends to surface, and it tells us nothing about the claim race itself.) Across the entire run, **zero step-level `step_id` values reached a `completed` state through more than one task document**. The partial unique index on `(step_id, state="running")` held perfectly throughout, which is exactly what the safety argument claims. (The lease-reclaim case in the next paragraph remains a theoretical risk — the writeback path is not server-id-gated by construction — but it did not surface in this run.)

There is a subtler issue: the previous holder may still be executing when its lease expires. Facetwork cannot, and does not, kill the previous holder's process — it may be blocked in a C extension that ignores Python's `Future.cancel()`. Instead, Facetwork prevents the previous holder's *results* from affecting the system after reclamation. The handler's terminal write of task state goes through `save_task_if_owned`, which is a `replace_one` filtered on `{uuid, server_id == expected}` with `upsert=False`. If the reclaimer has overwritten `server_id`, the previous holder's write is silently dropped (`matched_count == 0`). The handler logs a warning and exits; the reclaimer's work — already in flight — produces the canonical result. For non-idempotent operations (sending a payment, posting a comment), the handler is still expected either to be idempotent at the external level (idempotency keys) or to encode a two-phase commit, because the *external action* is what we cannot un-perform; but the internal task state can no longer disagree with itself.

A second stress test exercises this directly. Ten replicas, 100 concurrent workflows, **three replicas killed at *t* = 30 s** (after all workflows were clearly in flight). The seven survivors absorbed the orphaned tasks via the lease reclaim protocol of this section; 99 of 100 workflows ran to completion. The one stuck workflow had its bootstrap claimed by a killed replica between starting `evaluator.execute()` and creating the first batch of child tasks — a separate edge case in workflow-level recovery, not in the lease protocol. Across the run, the **duplicate-completion count remained at zero**: the ownership-gated terminal write demonstrably prevents the lease-reclaim writeback race that the previous paragraph describes.

**Liveness.** Under the assumption of eventual synchrony (arbitrarily long but bounded message and processing delays eventually prevail), the system makes progress. If a task is pending and at least one live runner matches its name, that runner's next claim attempt will succeed. If a task is running but its holder has died, the lease will eventually expire and some live runner will reclaim. If every attempt fails indefinitely, either every runner is dead (no liveness is possible) or the database is unreachable (no liveness is possible). Under partial synchrony with at least one live runner and a reachable database, progress is guaranteed.

*Correction (October 2026).* "Matches its name" was the whole claim filter when this argument was written. It no longer is. A task may also carry a script-environment hash and a resource floor, and a runner claims only work whose environment it provides and whose floor it can meet *now*. The argument then holds only for a task some live runner can satisfy, and that premise can fail with no fault anywhere. A task can wait indefinitely because no runner provides its environment. It can also wait because the capacity it needs exists but is held by idle processes. The second case was measured: a 13 GB zoom build sat pending for 111 minutes with no task running anywhere in the fleet. §15.12 gives the episode and what was done about it. Progress is guaranteed for *satisfiable* work; whether a given task is satisfiable is a separate question, which the system now checks (`fw maint unsatisfiable`) rather than assumes.

**Fairness.** Facetwork does not guarantee any particular fairness property across tasks. A greedy runner can monopolise a task list. In practice, per-runner concurrency limits (a thread pool of fixed size) prevent one runner from starving others, but I do not claim mathematical fairness.

### 5.7 Why no coordinator?

Classical distributed-system design instinct reaches for a coordinator: a leader process that maintains authoritative state, hands out work, and adjudicates conflicts. Coordinators simplify the reasoning: there is exactly one actor deciding each thing, and its decisions are canonical.

Coordinators also fail, and when they fail, they take the system with them. The practical cost of a coordinator is threefold:

1. **Single point of failure.** A coordinator crash stops new work. Mitigations (replicated coordinators, leader election) add their own operational complexity.
2. **Scaling bottleneck.** A coordinator that handles every claim must process claim-rate requests per second; at high rates, this dominates the throughput.
3. **Deployment rigidity.** Updating the coordinator requires either downtime or blue-green rollover, because the coordinator's local state must be preserved across restart.

Facetwork has no coordinator. The operational cost is zero: there is no service to update, no leader election to debug, no split-brain to worry about. The database does the coordination, and the database is already replicated and live-maintained by the DBA team.

This decision is not free. The main cost is that Facetwork relies on MongoDB's atomicity guarantees, specifically `find_one_and_update` and partial unique indices. A Facetwork port to a database without these primitives would be an undertaking. PostgreSQL with `SELECT ... FOR UPDATE SKIP LOCKED` would work; so would CockroachDB; so would FoundationDB. Systems without document-atomic compare-and-swap would require a different approach entirely — likely a coordinator after all.

### 5.8 Block-mediated step advancement

The claim protocol in §5.3 governs how individual tasks move from `pending` to `running`. A second coordination question arises above it: when a task completes, what decides which *next* tasks are created? The concurrency-by-default semantics of §4.4 sharpen the question. In a workflow that has just finished two parallel `Download` facets, some component must decide that both prerequisites of `Compare` are now satisfied and that `Compare` should be enqueued. Which component, and how?

A natural-seeming answer is: the runner that just finished the task. On completing step `ca`, the runner evaluates the containing `andThen` block, observes that `wa` is also complete, determines that `Compare` is now ready, and creates its task. This approach has an obvious flaw. If `ca` and `wa` complete simultaneously on different runners, both runners evaluate the same block at the same time; both observe that the block is now fully satisfied; both attempt to create the `Compare` task. The resulting race must be prevented, either by a lock across runners (reintroducing a coordinator) or by another atomic primitive (duplicating the claim-protocol machinery at a higher level, with all the implementation and correctness cost that entails).

Facetwork takes a different approach, and it is the key insight of this chapter. **Completed steps do not themselves evaluate the block. They emit a `continue` message to the containing block.** The block — more precisely, the block's evaluator in the workflow graph — processes continue messages **one at a time**. Because a block has at most one evaluator active on its behalf at any instant, the concurrency at the point where "what's next" is decided is *zero*. There is nothing to race.

#### 5.7.1 Mechanism

The workflow evaluator is itself identified with a task (`fw:resume:<FacetName>` in the runtime, reserved under the `fw:` namespace; user code cannot forge these). Continue messages are enqueued as claimable tasks targeted at that evaluator. The ordinary claim protocol of §5.3 applies: exactly one runner claims each continue task. The claiming runner becomes the evaluator for one pass: it reads the current state of the block from the database, decides what (if anything) is newly ready, enqueues those tasks as pending, and marks itself complete.

The subtle case is when multiple steps complete in quick succession. Each emits its own continue message; several continue tasks may sit pending for the same block. When the first is claimed and processed, it may observe that *all* prerequisite steps are already complete and correctly enqueue the full next wave. A second runner then claims the next continue message, reads the now-updated block state, observes that nothing new is ready (because the previous evaluator already handled it), and terminates as a no-op. This is safe — no work is done twice — and it is cheap: a no-op evaluator is a single database read against the block state. In practice, step completions cluster within tens of milliseconds, and one productive evaluator pass coalesces many completions into a single dispatch wave, with any redundant continue messages handled as trivial no-ops thereafter.

#### 5.7.2 The pattern, generalised

What this describes is precisely the **actor model** [Hew73, Agh86] applied to workflow evaluation. The block is an actor. Continue messages are mailbox messages. The actor processes its mailbox serially. Redundant messages become idempotent no-ops. The actor's mailbox discipline — exactly one message in flight at a time — is enforced not by an in-memory lock but by the claim protocol itself: only one runner ever holds the claim to the block's evaluator task. The lock-freedom of Facetwork's coordination extends cleanly from the individual task to the block, and by induction to the entire workflow graph.

The advantage over the each-runner-decides-what's-next alternative is that the race condition simply cannot occur: only one runner ever evaluates a given block at a time. The advantage over an explicit lock-based alternative is that the serialisation is implicit in the claim protocol — no extra mutex, no coordinator process, no leader election per block. The same atomic `find_one_and_update` that guarantees exactly-one execution of a leaf task also, by being applied to the evaluator task, guarantees exactly-one evaluation of the block at a time.

The pattern has an additional observability benefit. The continue message is a first-class task visible in the dashboard; an operator can see exactly when a block was last evaluated, what state it was in, and whether there are continue messages still pending. A lock-based alternative would hide this information inside the held-by metadata of the lock. Facetwork makes the evaluation pipeline itself observable, consistent with the thesis's broader commitment to state-centric visibility.

#### 5.7.3 Safety and liveness

**Safety.** The invariant we maintain is: at any instant, at most one evaluator is actively computing "which tasks should be created next" for a given block. This follows from the claim protocol's per-task exactly-one-claim guarantee applied to the block's `fw:resume:<FacetName>` task. Redundant continue messages are safe because each evaluator's operation is read-modify-enqueue against the canonical block state in the database, and because newly-enqueued tasks are uniquely keyed on `step_id` — an evaluator that attempts to enqueue a step whose task already exists is a no-op at the store level, by construction.

**Liveness.** A continue message that is enqueued is eventually claimed under the liveness guarantees of the claim protocol (§5.6). Each evaluator makes progress: it either enqueues new tasks or terminates as a no-op. Continue messages therefore do not accumulate indefinitely. In the worst case, a block with *k* prerequisite steps completing simultaneously produces *k* continue messages, of which one is productive and *k-1* are no-ops. The cost is linear in the fan-in of the block, which is bounded by the workflow author's design — and amortised over productive work that had to happen anyway.

**Bounded staleness.** There is one timing subtlety worth naming. An evaluator reads the block state at the moment it claims its continue task. If a prerequisite step completes *after* the read but before the evaluator finishes enqueueing, that completion will itself have emitted a continue message that is already queued behind the current evaluator. The current evaluator will not see the late completion, but its successor will, and will correctly handle it. The system never misses a completion; it only occasionally splits the handling of a wave of completions across two evaluator passes. This is the actor model's standard staleness property, and it is both sound and operationally benign.

#### 5.7.4 A note on choice of mechanism

There are many possible implementations of "serialise work per block." Facetwork's choice — a per-block evaluator task claimed through the same protocol as any other task — has the virtue of reusing machinery that has to exist anyway. No new lock service, no new queue, no new primitive. The workflow graph itself is the coordination structure; the claim protocol is the synchronisation primitive; the database is the arbiter. Adding block-mediated advancement cost zero new infrastructure, and in the author's experience that economy is among the most satisfying design outcomes of the project.

#### 5.7.5 Coalescing at scale

The liveness argument of §5.7.3 bounds the redundant work of one completion wave at *k−1* no-op evaluator passes, linear in a block's fan-in. That bound is benign for the fan-ins a workflow author writes by hand — two prerequisites, a handful. It is **not** automatically benign for a wide `andThen foreach`, where the block whose children emit continue messages is the foreach container and *k* is the number of iterations: a continent-scale import fans out to several hundred branches. There a naive reading of "emit one continue message per child completion" degrades quadratically. Each of *N* iteration completions emits a continue message targeting the same container; if those messages are allowed to accumulate and each productive pass re-reads the container's *N*-child state, the evaluator performs O(N) work O(N) times — an O(N²) storm that saturates the runner's executor with no-op passes and starves the very leaf tasks the workflow exists to run. The actor discipline is still *correct* — one evaluator per block, redundant messages idempotent — but "redundant messages are cheap no-ops" stops holding when there are *N* of them and each no-op is itself an O(N) read.

The realised system preserves the actor model and makes its mailbox genuinely bounded, by coalescing continue messages at two points:

- **At generation.** Before enqueueing a continue message for a block, the producer checks whether that block already has a *pending* continue message and, if so, suppresses the new one (`get_pending_continuation_step_ids`). At most one continue message per block is ever pending. The check is on pending state only — a completion that arrives *after* the block's message has been claimed still enqueues a fresh message — so the bounded-staleness property of §5.7.3 (never miss a completion) is retained exactly.
- **At claim.** When a runner claims a block's continue message and becomes its evaluator, it first deletes any *other* pending continue messages for the same block (`delete_pending_continuations_for_step`). This closes the residual race in which two producers both observe "no pending message" and both enqueue: whichever evaluator runs first absorbs the rest, because its single read of the block already reflects every completion they were reporting. This is the claim-time half of the same coalescing, and it is the more fundamental half — the claim is the authoritative moment at which the block's state is read, so it is the right place to declare the siblings redundant.

Together these reduce the mailbox of any block to at most one pending message plus at most one in-flight evaluator, independent of fan-in. The total evaluator work for a foreach of *N* iterations falls from O(N²) to O(N): one productive pass per genuine state change, with no accumulated backlog. The recovery sweep that exists to re-drive steps whose continue message was genuinely lost (server crash, dropped write) is likewise bounded — it processes a capped number of stuck steps per invocation and yields entirely when the runner's executor is saturated — so the safety net can never reintroduce the starvation it exists to prevent.

The lesson generalises past this one defect. The actor model buys *correctness* under message redundancy for free; it does not buy *efficiency*. An unbounded mailbox of idempotent no-ops is still an unbounded mailbox. Where fan-in is author-bounded the distinction is academic; where fan-in is *data*-bounded — a foreach over a runtime collection whose size the author does not control — coalescing the mailbox is precisely what keeps the linear-in-fan-in cost of §5.7.3 from compounding into the quadratic cost of *N* independent waves. It was the 255-region conversion of Chapter 14 that surfaced the distinction in practice, on a fleet that had run every hand-written workflow without incident.

### 5.9 Task resumption and the resume protocol

A sub-case of the claim protocol handles external agents that execute a facet *outside* the runner fleet. A Scala agent on a JVM host may be the canonical implementation of `osm.ops.SpatialIndex`. Facetwork's runner claims the task, serialises the parameters, and invokes an external process; when the external process completes, it writes the result back to the store and emits a resume task (`fw:resume:<FacetName>`) that the runner picks up. This elegantly turns the external process into a participant in the same claim protocol without requiring it to embed the Python runtime.

The resume task is special: its handler is not a user handler but a runtime method that unpacks the result, updates the step state, and continues workflow evaluation. The `fw:` prefix is reserved; user code cannot create `fw:*` tasks. This prefix reservation is enforced at schema registration time.

## Chapter 6. Handlers, Registration, and Live Deployment

### 6.1 Handler registration

A handler is a Python function (or equivalent in another language) bound to a qualified facet name. Registration creates a document in the `handler_registrations` collection:

```
facet_name: str
module_uri: str         # file://path/to/module.py
entrypoint: str         # name of the callable
timeout_ms: int         # per-handler timeout (0 = global)
metadata: dict
```

The registration is read by every runner on startup. When a runner is asked to handle `osm.ops.PostGisImport`, it looks up the registration, dynamically imports the module, resolves the entrypoint, and invokes it with the task's parameters plus a set of injected callbacks (`_step_log`, `_task_heartbeat`, `_set_stage_budget`, and so on).

The **crucial design decision** is that registration lives in the database, not in the runner's code. A new handler is deployed by:

1. Pushing the module code to the runners' file systems (via `rsync`, Ansible, or Kubernetes configmap).
2. Calling `register_handler(...)` through the MCP server or the dashboard or a CLI script.

Step 2 takes effect on every runner that re-reads registrations (done on each poll cycle, a few times per second). There is no fleet-wide restart.

### 6.2 Handler invocation contract

The injected payload a handler receives contains:

- The typed parameters declared by the facet.
- `_step_log`: a callback for emitting log entries visible in the dashboard.
- `_task_heartbeat`: a callback for signalling liveness and optionally reporting progress percentage.
- `_set_stage_budget`: a callback for declaring a stage's timeout budget (Chapter 8).
- `_task_uuid`, `_retry_count`, `_is_retry`: metadata so the handler can detect retry scenarios.
- `_ctx`: a `HandlerContext` object that wraps the above in a typed interface.

A handler returns a dictionary conforming to the facet's declared return schema. The runtime validates the return against the schema; a mismatch fails the step with a specific error.

### 6.3 The `HandlerContext`

A handler that takes the typed context route looks like this:

```python
def handle(payload: dict) -> dict:
    ctx = HandlerContext.from_payload(payload)

    if ctx.is_retry:
        ctx.step_log(f"Retry #{ctx.retry_count}: checking prior work")

    with ctx.stage("pbf_scan", timeout_ms=scan_budget_ms) as s:
        collector = CombinedCollector(..., heartbeat=s.heartbeat)
        collector.apply_file(pbf_path, locations=True)

    return {"result": ...}
```

The context provides four capabilities in a single typed object: liveness signalling, structured logging, stage budget declaration, and retry introspection. Earlier versions of Facetwork exposed these as flat keys on the payload dict; the context object was introduced to improve discoverability and to provide a stable interface that could evolve without breaking every handler.

### 6.4 Handlers in the supported languages

Because the handler contract is described at the protocol level — a named facet, a parameter dict, a returned dict of named output fields — it is portable across language runtimes. Facetwork ships client libraries for **Python**, **Go**, **Java**, **Scala**, and **TypeScript**, all of which implement the same poll / claim / execute / yield / heartbeat cycle against the same MongoDB-backed task collection. An author writes a handler in whichever language fits the problem; the FFL workflow that references the handler by name is identical regardless of the language it eventually binds to.

The canonical "hello-world" handler in each supported language is small enough to fit on one page. All five versions implement the same facet: `ns.MyFacet`, taking one `input: String` parameter and returning `{ result: <input> + " processed" }`.

**Python** (RegistryRunner, in-process):

```python
from facetwork.runtime import RegistryRunner

runner = RegistryRunner.from_environment()


@runner.handler("ns.MyFacet")
def my_facet(payload: dict) -> dict:
    return {"result": payload["input"] + " processed"}


runner.run()
```

**Go**:

```go
package main

import (
    "context"
    "log"

    aflagent "github.com/facetwork/fw-agent"
)

func main() {
    cfg := aflagent.FromEnvironment()
    poller := aflagent.NewAgentPoller(cfg)

    poller.Register("ns.MyFacet", func(params map[string]interface{}) (map[string]interface{}, error) {
        input := params["input"].(string)
        return map[string]interface{}{"result": input + " processed"}, nil
    })

    if err := poller.Start(context.Background()); err != nil {
        log.Fatal(err)
    }
}
```

**Java**:

```java
import afl.agent.AgentPoller;
import afl.agent.AgentPollerConfig;
import java.util.Map;

public class MyAgent {
    public static void main(String[] args) throws Exception {
        AgentPoller poller = new AgentPoller(AgentPollerConfig.fromEnvironment());

        poller.register("ns.MyFacet", params -> {
            String input = (String) params.get("input");
            return Map.of("result", input + " processed");
        });

        poller.start();
    }
}
```

**Scala**:

```scala
import afl.agent.{AgentPoller, AgentPollerConfig}

@main def run(): Unit =
  val poller = AgentPoller(AgentPollerConfig.fromEnvironment())

  poller.register("ns.MyFacet") { params =>
    val input = params("input").toString
    Map("result" -> (input + " processed"))
  }

  poller.start()
```

**TypeScript**:

```typescript
import { AgentPoller, resolveConfig, Handler } from "@afl/agent";

const poller = new AgentPoller(resolveConfig());

const myHandler: Handler = async (params) => ({
  result: (params.input as string) + " processed",
});

poller.register("ns.MyFacet", myHandler);
await poller.start();
```

Four features are worth noticing across these examples.

**First, the handler body is always about the problem, not the transport.** In every language, the handler is a function from a parameter map to a result map. The framework deals with the MongoDB claim protocol, the lease renewal, the heartbeat, the retry machinery, and the workflow-evaluator resume message — none of that leaks into the author's code. An engineer writing their first Facetwork handler has no protocol knowledge to acquire beyond "take a dict, return a dict".

**Second, the registration is by qualified facet name.** None of the examples mentions a workflow. The handler does not know which workflows call it, which parameters the caller might have filled from which upstream step, or which sibling `andThen` block it will sit in. That separation is what §4.10 argued for at the language level; here it is what the handler contract delivers at the runtime level. A handler can be written, registered, and exercised in isolation; FFL authors compose it later without touching its code.

**Third, the shape is identical across languages.** Go, Java, Scala, and TypeScript use the **AgentPoller** model — a standalone process connected to the same MongoDB instance as the Python runners, claiming tasks whose registered facet name matches those it has registered. Python has the additional **RegistryRunner** model, which shares the process with other Python handlers and avoids an extra hop, but the handler function itself looks the same. The choice between AgentPoller and RegistryRunner is a deployment decision, invisible to handler and workflow authors. (The *shape* was identical; the *guarantees* were not. Until October 2026 the four non-Python agents claimed without a lease or a retry limit. §15.13 records the audit that found this and the conformance suite that now binds all five implementations.)

**Fourth, the configuration is uniform.** All five clients resolve their MongoDB connection through the same chain — an explicit config path, the `FW_CONFIG` environment variable, an `facetwork.config.json` file in standard locations, direct `FW_MONGODB_URL` / `FW_MONGODB_DATABASE` environment variables, and finally built-in defaults. A team running handlers in multiple languages configures them all the same way, which matters more in production than any single one of the language-level details.

A handler in a more sophisticated handler — one that uses the typed context — reaches for the language's equivalent of `ctx.step_log`, `ctx.heartbeat`, and `ctx.stage(...)`. The Python API is the canonical form, with matching idioms in the other four clients. A long-running Scala handler that wants to declare a PBF-scan stage budget writes:

```scala
poller.register("osm.ops.PostGisImport") { (params, ctx) =>
  val fileSize = params("file_size_bytes").asInstanceOf[Long]
  ctx.stage("pbf_scan", timeoutMs = math.max(30 * 60_000L, fileSize * 20L / 1_000_000)) { s =>
    val result = scanPbf(params, onProgress = s.heartbeat)
    Map("result" -> result)
  }
}
```

with exactly the same behaviour the Python `with ctx.stage(...)` context manager delivers. The portability of the handler contract, down to the richer parts of the context, is one of the quieter but most consequential design properties of Facetwork: a team can change its mind about what language a given facet is implemented in, without the workflow that uses it ever being rewritten.

### 6.5 Agent models

Facetwork supports four handler execution models, each with a distinct operational shape:

1. **RegistryRunner**: the default, Python-only. The runner process reads registrations from the database and loads handler modules dynamically. This is the highest-throughput, lowest-latency model, suitable for handlers that fit comfortably in the Python runtime.

2. **AgentPoller**: the external-process model. A standalone agent service polls for tasks matching registered facets and returns results. This model is used when the handler cannot be run in the Python runtime, for example because it is written in Scala and runs on the JVM, or because it requires specific native libraries or CUDA support. AgentPoller provides multi-language client libraries that handle the poll/execute/resume cycle.

3. **RunnerService**: a heavier internal runner with per-task thread pools, heartbeat daemons, and explicit lifecycle management. Used for long-running, memory-intensive tasks that need isolation.

4. **ClaudeAgentRunner**: handlers whose implementation is an LLM call. The runner dispatches to the Anthropic API based on a declared prompt block in FFL. This model is both a convenience (no Python code needed for LLM-backed facets) and a policy enforcement point (every LLM call goes through a single rate-limit, cost-accounting, and audit pipeline).

The decomposition into four models is an operational decision; from the FFL author's perspective, it is invisible. A facet is a facet. The choice of agent model is made at handler registration time.

### 6.6 Graceful drain and quarantine

Two operational primitives distinguish Facetwork's fleet management from that of most workflow systems.

**Drain.** `fw runner drain` stops runners and resets their in-flight tasks back to pending. The tasks are picked up by other runners; no work is lost. Drain emits a step log for each reset task, so that the audit trail records *why* a task was re-executed. Drain is the standard operational tool for fleet upgrades and planned maintenance.

**Quarantine.** A quarantined runner stays alive — it keeps heartbeating, it renews task leases for work it has already claimed — but it stops claiming *new* tasks. This is the right tool when an operator suspects a specific server is misbehaving and wants to stop it acquiring more work without killing its in-flight tasks. The runner can be un-quarantined to resume normal operation, or the operator can drain it after its current tasks finish. Quarantine is implemented as a per-server state (`ServerState.QUARANTINE`) stored in the `servers` collection; the runner's claim loop checks this state on each poll cycle.

The combination of drain and quarantine gives operators three lifecycle levers — running, quarantine, shutdown — rather than the binary alive/dead of most systems. The distinction matters because the recovery cost of a reclaimed task is not zero: a task that has run for thirty minutes and is interrupted must restart from scratch in the next claim (unless handlers encode their own checkpointing, which few do). Quarantine lets operators wait for natural task completion rather than forcing interruption.

### 6.7 Rolling deployment

A rolling deployment in Facetwork follows this recipe:

1. Push the new handler code to all runners.
2. For each runner (or a subset at a time):
    a. Quarantine the runner.
    b. Wait for its in-flight tasks to complete.
    c. Stop the runner.
    d. Restart the runner with the new code loaded.
    e. Un-quarantine the runner.

Alternatively, for handlers whose implementation has not changed but whose registration metadata has (for example, a per-handler timeout adjustment), step 2 is not needed at all: the `register_handler` call is enough.

This recipe is implemented in `fw fleet rolling-deploy`. The interesting property is that the fleet's total throughput decreases during the deploy but never reaches zero: at any instant, some subset of runners is available to claim work. A fleet of ten runners doing a rolling deploy with one-at-a-time replacement maintains nine tenths of its throughput throughout; compare this with a Jenkins controller restart, which is a hard zero.

### 6.8 Fleet inspection

A distinguishing feature of Facetwork's operational model is that the fleet is genuinely observable. `fw runner list` produces a live view of every registered runner, its state, its ping time, its currently-claimed tasks, and its loaded handlers. The dashboard's servers page (`/v3/servers`; the v2 interface has since been removed) renders the same information graphically, with quarantine toggles on each row. The combination of a live, inspectable fleet and per-server lifecycle primitives turns fleet operations from a black art into a visible, scriptable practice.

### 6.9 Examples as standalone pip packages

The handler-registration model of §6.3 is agnostic about *where* the registered code lives. The framework finds handlers via a Python entry-point group — `facetwork.examples` when this was written, now `facetwork.domains` for standalone packages, with in-repo teaching examples kept as a separate family — and any package that declares one is discovered, loaded, and registered without changes to the framework. Internal `examples/<name>/` directories use this same mechanism; nothing about them is privileged.

In practice this has let entire example packages graduate out of the framework monorepo into their own pip-installable repositories. At the time of writing there are eight such packages: `fwh_osm` (OSM extraction, the canonical case study of Chapter 14), `fwh_osm_lz` (a pure FFL workflow catalog that consumes `fwh_osm`'s facets without contributing any handlers of its own), `fwh_noaa_weather`, `fwh_jenkins`, `fwh_census_us`, `fwh_genomics`, `fwh_sensor_monitoring`, and `fwh_anthropic` (a multi-area wrapper around the public surfaces at github.com/anthropics — Messages, Batch, Files, Agent SDK, Claude Code, Computer Use). Each is installable with one `pip install -e` and discoverable by every Facetwork runner via the entry point. *Update (October 2026):* the catalogue (`domains.json`) now lists thirty-six domain packages, from OSM ingestion to sports forecasting, a NASA archive audit and a recipe collection; §14.6 summarises what they show and what they do not.

The shape that emerges is that examples are not example *folders* but example *packages*. A team that wants to ship a domain to production builds a `fwh_<domain>` repo with the same internal layout as the in-repo examples — `ffl/`, `handlers/`, `tools/_<pkg>_tools/`, `tests/` — adds a `pyproject.toml` declaring the entry point, and is operationally indistinguishable from the in-tree case from the framework's perspective. The development workflow this enables is also worth noting: a single Docker Compose file in the framework repository (`docker-compose.full-stack.yml`) starts one dedicated runner per `fwh_*` package, each bind-mounting its source directory and pip-installing it editable at container start, so that handler edits land in the running runner without a rebuild. (That remains the development setup. The fleet no longer works this way: every fleet-deployed domain is baked into one multi-architecture runner image, so a handler change reaches the fleet through an image rollout, §6.7, rather than a per-start install.) The framework provides the entry-point discovery; the example packages provide their own dependency closure (the OSM package pulls `osmium` and `pyproj`, the Anthropic package pulls `anthropic` and optional SDK extras), and the framework remains free of any of them.

This is, in a small way, the original §4.10 argument paying off downstream: because workflows reference facets by qualified name and handlers register themselves into a typed registry, the boundary between framework-code and example-code is something operators can move at will without disturbing FFL authors. The same workflow that referenced an in-tree `osm.ops.PostGisImport` last year today refers to a facet shipped from a separate Git repository on a separate release cadence; the FFL source did not change.

## Chapter 7. Recovery Without Replay

### 7.1 Two recovery traditions

There are two ways to recover a distributed workflow after failure, and the choice between them drives much of the rest of the system design.

**Replay.** The canonical recovery mechanism in Temporal and Cadence. Every decision made by the workflow is recorded in an event history. When a worker resumes a workflow (because the previous worker died), it fetches the full history and re-executes the workflow code, feeding in events one at a time, until it reaches the point where the history ends; it then continues from there. The price is determinism: the workflow code must produce the same decisions when fed the same history, which means the code cannot use the current wall clock, cannot invoke random number generators directly, cannot iterate over maps with non-deterministic order, and so on. Systems that use replay typically provide sandboxed alternatives for these operations (`workflow.now()`, `workflow.random()`), but the constraint remains and is deeply felt.

**State.** The canonical recovery mechanism in Camunda, Airflow, and Facetwork. The current state of each step (pending, running, completed, errored) is written to the database on every transition. When a worker resumes, it reads the state and decides what to do next. There is no replay, no history reconstruction, no determinism constraint. The price is that the workflow description must be explicit about what state needs to survive — essentially, every piece of data that informs a future decision must flow through a facet's typed return value.

The two traditions are closer than they look. Burckhardt et al. [BGJ+21] formalise Azure Durable Functions in both. In a *compute-storage* model, volatile workers commit each work item's result atomically and only if the stored state is still what they read. A *replay* model rebuilds orchestration state from a message history. They prove the replay model bisimilar to the compute-storage one, and the compute-storage one a simulation of a fault-free, exactly-once specification. Replay is therefore an implementation of the state model, chosen so that orchestration can be written as ordinary code, and determinism is the price of that choice rather than of durability. Facetwork is the compute-storage model without the replay layer: FFL, not general-purpose code, describes the orchestration, so nothing needs to be replayed.

Facetwork is firmly in the state-recovery tradition. The design argument for this position is threefold.

### 7.2 Why state wins for long-running work

**First, the determinism constraint is incompatible with a large and important class of real workloads.** The OSM import workflow, our motivating example, reads the size of a downloaded file (non-deterministic: the file may be different between runs), queries the current row count in the database (non-deterministic: other concurrent writers may have changed it), and times an external `COPY` operation (non-deterministic under any reasonable model). Rewriting this handler to thread everything through a deterministic activity-call model would be possible but would substantially complicate the code and the mental model. More importantly, the *whole point* of a state-persisted model is that the handler does not need to know it might be replayed — because it will not be.

**Second, the recovery granularity is step-level, not workflow-level.** In a replay system, recovery necessarily reconstructs the whole history. This is linear in the number of events, which for long workflows is thousands of events and significant CPU. In a state system, recovery is a single database lookup: *what is the state of this step?* Followed by *are there downstream steps that need to run?* The dashboard's `Retry`, `Retry All Errors`, `Reset Block`, and `Re-run From Here` actions operate at the step level — the operator can re-run exactly the step that failed, re-run a whole sub-block, or re-run from a point and discard everything downstream. In a replay system, the operator's options are more limited: either restart from the top or patch the history manually, both unpleasant.

**Third, observability is easier.** A state-persisted workflow's current status is a single row in a database. A replay-system workflow's current status requires interpreting an event history, a job that dashboards handle by essentially running the replay themselves. Debugging a step that failed in a state-persisted system means looking at that step's row. Debugging in a replay system means reading the history up to the failure point, which is harder.

### 7.3 The cost of state recovery

State recovery has real costs that I will not hide.

**Idempotence is the handler author's problem.** If a handler sends a payment to an external system and then crashes, a state-recovery system will re-run the handler, potentially sending the payment twice. The handler author must either make the handler idempotent (typically by threading an idempotency key through to the external API) or implement manual cleanup on retry. Replay systems dodge this by ensuring that external calls happen in "activities" that are recorded exactly once.

**State evolution is harder.** If the state schema for a step changes between Facetwork versions, migrations must be applied to the database. Replay systems handle schema changes somewhat more gracefully because the workflow code is what changes; the history format is more stable.

**Undocumented dependencies on mutable state can lurk.** A handler that reads a configuration value on first execution and acts on it — then gets reclaimed and reads a different value on second execution — will behave inconsistently. Replay systems would replay the original read. State systems expect handlers to be read-your-own-writes clean.

These costs are real but manageable. For long-running, heterogeneous workflows they are, on balance, a favourable trade against the cost of the determinism constraint. For short, high-throughput workflows with strong exactly-once external semantics, the trade goes the other way, and Temporal or Cadence is the correct choice.

### 7.4 The workflow-repair mechanism

Facetwork's step-level recovery actions (`Retry`, `Re-run From Here`, `Reset Block`) are manual tools for operators, but there is also an automated repair mechanism. `fw maint repair-workflow` (or the equivalent dashboard button) diagnoses and fixes a stuck workflow through five checks:

1. **Runner state.** A workflow is marked completed but has non-terminal work; reset to running.
2. **Orphaned tasks.** Running tasks on dead or shutdown servers; reset to pending.
3. **Transient step errors.** Errors whose message matches network or connection patterns; retry (EventTransmit).
4. **Ancestor blocks.** Errored ancestors that need to be reset so downstream execution resumes.
5. **Inconsistent steps.** Steps marked complete but with failed tasks; reset to EventTransmit.

Repair is idempotent: running it twice on an already-repaired workflow is a no-op. Repair is also preventative: runners check their own completion status before marking a workflow as done, reducing the chance that state inconsistencies arise in the first place.

The existence of the repair tool is, in a sense, an admission that the state model can reach inconsistent states. I do not think this is a mark against the model; rather, it reflects the honest acknowledgement that distributed state transitions are subtle and that operators occasionally need a tool to restore invariants. The replay model hides this by reconstructing from history; when the history is itself inconsistent (a corrupted event, a ghost activity result), replay systems have their own tools for manual history patching, which are strictly less ergonomic than Facetwork's repair.

### 7.5 Step recovery semantics

The four dashboard recovery actions deserve explicit semantic treatment:

- **Retry.** Applies only to errored steps. Resets the step from `Errored` to `EventTransmit` (the state at which a handler is dispatched). Upstream data is unchanged. The handler re-runs with the original inputs.

- **Retry All Errors.** Applies to a block. Recursively finds every errored leaf step under the block and retries each.

- **Reset Block.** Applies to a block. Deletes all descendant steps, tasks, and logs under the block and restarts the block from scratch. Semantically: discard everything the block has done, do it again.

- **Re-run From Here.** Applies to any completed or errored step. Resets the step, clears its results, deletes all steps *downstream* of it (that is, steps that depend on its output), and re-executes from the step onwards. This is the operator's tool for patching a handler and re-running only the affected portion of a workflow; upstream work is preserved.

Together, these four actions cover the common operator needs: "something transient failed, try again", "this block is broken, start it over", "I changed the handler, re-run from here". Each action produces a step log entry recording the operator, time, and action type, so that the audit trail captures manual interventions.

## Chapter 8. Staged Timeouts and Dynamic Budgets

### 8.1 The flat timeout problem

Most workflow systems treat timeouts as a single scalar per task. Airflow has `execution_timeout`; Celery has `soft_time_limit` and `time_limit`; Temporal has `StartToCloseTimeout`. Each is a single duration: if the task exceeds it, the task is killed.

This flat model is wrong for multi-stage handlers. Consider again the OSM import:

| Stage | Typical duration (France-scale) |
|---|---|
| Prior-import check | < 1 s |
| Local PG setup | ~10 s |
| PBF scan | 2–6 h |
| Staging merge (local) | 10–30 min |
| Transfer to main | 30 min – 2 h |
| Main-table merge | 10–45 min |
| Audit log | < 1 s |

A flat timeout either must be at least 8 hours (the maximum plausible total), which means that a truly stuck handler runs for 8 hours before the watchdog intervenes, or it must be shorter than the PBF scan, in which case the handler dies partway. Neither is correct.

The correct treatment is: **each stage has its own timeout budget, chosen from the nature of that stage**.

### 8.2 The `stage()` context manager

Facetwork exposes staged timeouts through the handler context:

```python
with ctx.stage("pbf_scan", timeout_ms=scan_budget_ms) as s:
    collector.apply_file(pbf_path, locations=True)

with ctx.stage("staging_merge", timeout_ms=merge_budget_ms) as s:
    merge_staging_to_main(conn, region)

with ctx.stage("transfer_to_main", timeout_ms=transfer_budget_ms) as s:
    copy_binary_stream(local_conn, main_conn, region)
```

On stage entry, the handler computes a budget (optionally from measured input size) and calls `ctx.stage()`. This invokes the injected `_set_stage_budget` callback, which writes `stage_budget_expires = now + budget_ms` on the task document and renews the lease. The runner's global watchdog, on its next poll, reads this field and treats the stage budget as an override: the task is killed only when *both* the global execution timeout and the stage deadline have elapsed.

On stage exit (normal or exceptional), the context manager clears the stage budget. The task is then subject to the normal global timeout.

### 8.3 Dynamic extension

A stage handle exposes `extend(extra_ms)`, which pushes the deadline out. This is used when the handler discovers, partway through, that the input is larger than estimated:

```python
with ctx.stage("pbf_scan", timeout_ms=estimated_budget) as s:
    collector = CombinedCollector(..., heartbeat=s.heartbeat)
    for chunk in chunks:
        collector.process(chunk)
        if collector.scanned_more_than_expected():
            s.extend(30 * 60_000)  # add 30 minutes
```

The extension renews the budget and the lease; the watchdog re-reads on its next cycle. The total budget at any moment is the sum of the initial budget and all extensions to date; the stage handle tracks this for logging purposes.

### 8.4 Composition with heartbeats

Stage budgets do not replace heartbeats; they complement them. A heartbeat is a *liveness signal*: "I am still running." The runner's watchdog uses heartbeats to distinguish active handlers from stuck ones, but it cannot distinguish active-but-slow from active-and-making-progress. A stage budget declares: "This stage should take up to this long; do not kill me during it."

Best practice is:

- For fast stages (seconds): heartbeat only, rely on the global timeout.
- For medium stages (minutes to an hour): heartbeat frequently and declare a stage budget matching expected duration.
- For long stages (hours): heartbeat at regular intervals, declare a stage budget sized from input, and extend mid-stage if the input turns out larger than estimated.

The OSM PBF scan is the canonical long-stage case: budget is `max(30 min, file_size_mb × 20 s/MB)`, heartbeats fire per processed node batch, and the handler extends the budget if the pyosmium scan reports more nodes than the file size alone suggests.

### 8.5 Why the watchdog respects stage budgets

A natural question is: why not simply set a very long global timeout and rely on heartbeats? The answer is that a stuck handler may still be heartbeating — heartbeat is a background thread in some frameworks, and it can keep running after the main logic has deadlocked. The global timeout is the backstop: if a task has been running for more than *N* hours without observable progress, something is probably wrong. Stage budgets *extend* the global timeout for specific, pre-declared reasons; they do not replace it. A handler that declares a 48-hour stage budget and then deadlocks immediately will eventually trip either the global timeout (if heartbeats stop) or the stage deadline (if they continue to the end of the budget). Either way, the task is released.

This is the distinguishing property of Facetwork's staged-timeout model: it is **additive**, not *replacing*. The global timeout and the stage budget both apply; a task is killed only when neither can justify continued execution.

### 8.6 Environment-scoped defaults

The OSM importer declares stage budget defaults via environment variables, so that operational tuning does not require handler code changes:

```
FW_OSM_SCAN_MS_PER_MB   = 20000         # 20 s per MB of PBF
FW_OSM_SCAN_FLOOR_MS    = 1800000       # 30 min minimum
FW_OSM_MERGE_MS_PER_MB  = 4000          # 4 s per MB
FW_OSM_MERGE_FLOOR_MS   = 900000        # 15 min minimum
FW_OSM_TRANSFER_MS_PER_MB = 2000
FW_OSM_TRANSFER_FLOOR_MS  = 1800000
```

These defaults can be adjusted per-example through `runner.env` files, per-environment through the deployment configuration, or even per-task through FFL parameters. The flexibility is there; the default values encode what has worked empirically.

### 8.7 Compared with flat timeouts

| Property | Flat timeout | Facetwork staged timeout |
|---|---|---|
| Handles fast+slow stages in one task | Awkward | Native |
| Adapts to input size | No | Yes (via heuristics or handler logic) |
| Mid-execution extension | No | Yes (`s.extend(extra_ms)`) |
| Preserves global safety net | — | Yes (global timeout still applies as ceiling) |
| Handler-visible | — | Yes (typed `stage()` context manager) |
| Dashboard-visible | — | Yes (stage name + budget rendered per task) |

No system known to the author offers an equivalent construct in its public API. Temporal's `StartToCloseTimeout` is per-activity; one could approximate staged timeouts by breaking the handler into many activities, but this interacts badly with the determinism constraint (each activity call is a decision point whose order must be reproducible) and imposes substantial boilerplate. Airflow tasks have `execution_timeout` but the task boundary is an Airflow scheduling concept; splitting one long handler into five tasks changes the DAG shape. Camunda has timer boundary events but they are designed for human-in-the-loop waits, not for internal stage budgets within a service task.

Staged timeouts, then, are a small but genuine contribution: a composition of existing mechanisms (per-task timeouts, lease renewal, heartbeats) into a construct that handlers use naturally and that the runtime enforces correctly.

---

# Part III — Comparison and Evaluation

## Chapter 9. Temporal and the Determinism Tax

### 9.1 Temporal in brief

Temporal is the leading representative of the workflow-as-code, event-sourced recovery tradition. Workflows are written in a general-purpose language (Go, Java, TypeScript, Python, .NET); the Temporal server records every decision the workflow makes in an immutable event history; on failure, any replica can reconstruct the workflow's state by replaying the history deterministically.

The Temporal model's elegance is undeniable. The developer writes code that looks like an ordinary imperative program — `result = activity.do_thing(); if result: activity.do_other_thing()` — and the system handles all the distributed concerns transparently. A crashed worker resumes on another node; the workflow code never sees the crash.

### 9.2 The determinism constraint

Temporal workflows must be deterministic. Every decision the workflow code makes must be reproducible given the same event history. This means:

- No wall-clock time reads (`time.time()` is forbidden; use `workflow.now()`).
- No random numbers (`random.random()` is forbidden; use `workflow.random()`).
- No network calls directly (must be wrapped in activities).
- No iteration order over unordered collections (maps, sets).
- No unsynchronised global state.
- No blocking on external synchronisation primitives.

Temporal provides wrappers for the legitimate uses and a strict mode that detects most violations at development time. The constraint is enforced by the replay model itself: a workflow that violates it will simply produce wrong results on replay, which the server will detect by comparing the replayed decisions against the recorded history.

The constraint is non-trivial to satisfy. A handler written for a state-recovery system, translated naively to Temporal, will almost certainly violate determinism somewhere. Translation requires rethinking every source of non-determinism — which is many sources, in modern Python or Java code — and either replacing it with a deterministic equivalent or extracting it into an activity. The total engineering cost is substantial, and the resulting code is sometimes harder to read than the original: the mental overhead of "is this call a workflow call or an activity call" is non-zero.

### 9.3 When determinism pays off

Determinism is not a pure cost; it buys real things.

First, it buys **automatic recovery without operator intervention**. When a Temporal worker dies mid-workflow, another worker resumes the workflow exactly where the previous one left off. No step is re-executed, no side effect is duplicated, no history is lost. This is genuinely valuable for workloads where every side effect matters — payments, message sends, external-API calls with billable effects.

Second, it buys **time-travel debugging**. A developer can replay any workflow history locally, step through the code, and see exactly what decisions were made and why. This is an under-appreciated Temporal feature.

Third, it buys **schema-flexible persistence**. The recovery protocol does not care what the workflow's state looks like internally, only that the history determines it. Schema changes to internal workflow state do not require database migrations.

These benefits are real and have won Temporal a deserved place in many architectures.

### 9.4 When determinism loses

Determinism loses when the workflow's work is dominated by non-deterministic external interactions: operations whose results depend on time, on the current database state, on file sizes, on the contents of a message from an external service.

The OSM import is not a pathological case; it is typical for data processing, bioinformatics, media processing, and many scientific workflows. Each stage reads data from the outside world (the PBF file, the database, the filesystem) and makes decisions based on what it finds. Rewriting each decision as an activity call is possible but noisy, and the resulting code is dominated by activity boilerplate rather than by the logic the scientist or engineer is trying to express.

Facetwork's state-recovery model, by contrast, lets the handler read the world freely, makes the results available to downstream facets through typed return values, and delegates idempotence (where it matters) to the handler's external interaction. For long-running, data-heavy, non-deterministic workloads, this is a materially better fit.

### 9.5 The operational shape

Temporal requires a separately-deployed server: the Temporal frontend, history, matching, and worker services, backed by a datastore (PostgreSQL, MySQL, Cassandra). Running Temporal in production means running and operating a distributed system with its own operational characteristics, separate from the database the application uses for its own state.

Facetwork requires MongoDB. That is the operational shape. A team already running MongoDB for application purposes adds no new operational component; a team not already running MongoDB adds one, but the MongoDB ecosystem is mature and the operational knowledge is widely distributed.

For teams of any size, the Temporal operational cost is a non-trivial overhead. This is not a criticism of Temporal — a mature workflow system needs an infrastructure of its own — but it is a relevant consideration in the choice.

### 9.6 Table of contrasts

| Dimension | Temporal | Facetwork |
|---|---|---|
| Workflow description | Code (Go, Java, TypeScript, Python, .NET) | FFL DSL |
| Code determinism constraint | Yes | No |
| Recovery mechanism | Event-sourced replay | State persistence + retry |
| External infrastructure | Temporal cluster + datastore | MongoDB only |
| Runtime handler updatability | Requires worker restart (usually) | Live via DB registration |
| Multi-language handlers | Yes, via Temporal SDKs | Yes, via AgentPoller |
| Timeout model | Flat per-activity | Staged with dynamic budgets |
| Compile-time topology check | Partial (via SDK) | Full (via FFL parser) |
| Primary workload fit | High-throughput, short, exactly-once | Long-running, heterogeneous, at-least-once |

Temporal and Facetwork are not direct competitors in every workload. They are near-optimal answers to adjacent questions.

## Chapter 10. Camunda, BPMN, and the Weight of Standards

### 10.1 Camunda in brief

Camunda is a process engine for BPMN 2.0. Workflows are drawn as BPMN diagrams in a modeller tool, serialised as XML, and executed by a process engine. The engine persists workflow state in a relational database (PostgreSQL, MySQL, Oracle) at every step boundary. Service tasks can invoke external workers through a job worker protocol.

Camunda has legitimate strengths. BPMN is an interchange standard: a diagram drawn in Camunda's modeller can be opened (in principle) in any BPMN 2.0 tool. The persisted state model is familiar to relational-database operators. The engine has been deployed at enterprise scale for years and has well-understood operational characteristics.

### 10.2 The standards cost

BPMN 2.0 is 538 pages of specification [OMG11]. The executable subset is smaller but still substantial. Conforming implementations must handle a long tail of esoteric elements — transaction subprocesses, compensation boundaries, event subprocesses, message correlation, signal throw events — that most users never touch but that every implementation must implement.

The practical effect is that Camunda, and BPMN in general, is a heavy system. Simple workflows are not simple to author; the minimum viable BPMN diagram includes a start event, some service tasks, gateways, and an end event, all drawn and wired. The FFL equivalent is three lines of code. For workflows that fit BPMN's sweet spot — enterprise business processes with human-in-the-loop tasks, timer-based escalations, and compensating transactions — the weight is justified. For workflows that are simply "do X, then Y, then Z", it is not.

### 10.3 XML as canonical form

BPMN diagrams are canonically XML. This means:

- Workflows are not readable in the terminal.
- Workflow diffs in pull requests are almost useless.
- Textual editors cannot productively edit workflows.
- Refactoring tools are limited to what the graphical modeller supports.

FFL's canonical form is source code. A pull request touching an FFL workflow is a normal code review. A diff shows exactly what changed. A grep across the workflows finds all uses of a given facet. These are not minor conveniences; they are the difference between workflow code that can be maintained by a software engineering team and workflow code that requires a dedicated BPMN modeller operator.

### 10.4 The graphical-first assumption

BPMN's design assumes that workflows are primarily designed and maintained in a graphical tool. For some audiences — especially non-programmers in large enterprises — this assumption holds. For software engineering teams, it does not. Engineers are better served by code; they read, review, refactor, and test code with much better tools than any graphical modeller provides.

Facetwork's dashboard renders workflow topology graphically — the operator can see the step dependency graph, the live state of each step, and the data flowing between them — but the canonical form is FFL source. The graphical view is a projection of the source, not the other way around. This is the right arrangement for software engineering teams.

### 10.5 State model similarities and differences

Under the hood, Camunda and Facetwork are more similar than different: both persist workflow state in a database, both support step-level retry, both have live observability dashboards. The differences are:

- **Language.** BPMN XML vs. FFL.
- **Coordination.** Camunda uses a job executor that polls the database; Facetwork uses atomic claim. The mechanisms are similar in principle; Facetwork's is more strictly lock-free and its claim semantics are documented at the primitive level. Camunda's are correct in practice but less crisply specified in the documentation.
- **Live updatability.** Camunda supports process definition versioning but changing a running definition is complex. Facetwork's handler registration model lets the *implementation* of a facet change without touching the workflow or restarting any runner.
- **Target workloads.** Camunda excels at human-in-the-loop enterprise processes. Facetwork excels at long-running data and compute workflows.

The right choice between Camunda and Facetwork depends on workload, not on technical merit: a bank reconciliation workflow with approval steps and audit requirements may well be correct in Camunda; a genomic pipeline with hour-long compute steps is almost certainly correct in Facetwork.

## Chapter 11. Airflow and the Centralised Scheduler

### 11.1 Airflow in brief

Apache Airflow is the most widely deployed workflow system in the open-source data ecosystem. Workflows (DAGs) are written in Python; a centralised scheduler reads the DAGs, computes execution plans, and dispatches tasks to workers via executors (`SequentialExecutor`, `LocalExecutor`, `CeleryExecutor`, `KubernetesExecutor`, and others).

Airflow's cultural influence on the data-pipeline space is enormous. Its DAG-in-Python model has been copied by Prefect, Dagster, and many bespoke systems. Its operational model — scheduler plus executors plus database plus web UI — is the default mental model for modern data-engineering teams.

### 11.2 The centralised scheduler

The Airflow scheduler is a single process per deployment. It reads DAG definitions, evaluates schedule triggers, computes which tasks are runnable, and dispatches them. For years this was a hard single point of failure and a throughput bottleneck; the scheduler could only run one DAG evaluation at a time, and DAG complexity directly affected throughput.

Airflow 2.0 introduced scheduler high-availability: multiple schedulers can run concurrently, coordinating through the database. This was a substantial improvement but also an acknowledgement that the single-scheduler model had hit its limits. The HA scheduler is itself a coordination protocol layered on top of PostgreSQL.

Facetwork has no scheduler. Runners directly claim work from the database. There is no process whose job is to decide what to run next; the decision is made by the workflow evaluator as a consequence of step completion, and the next task is placed in the database immediately. This is structurally simpler and has no single point of failure to replicate.

### 11.3 The DAG-as-code legacy

Airflow DAGs are Python code. This has been both a strength and a weakness.

**Strength:** Airflow inherits Python's ecosystem. Data engineers write DAGs using their familiar tools. DAG authors can factor shared logic into Python modules and import them.

**Weakness:** The DAG is only a DAG *after* the Python code has been executed. The scheduler re-executes the DAG file on every parse cycle to get the current structure. This means:

- DAG parse time affects throughput.
- DAG code runs repeatedly, in the scheduler context, which creates security and resource-isolation concerns.
- DAG code must be importable in the scheduler process, which implies it must be lightweight and free of heavy dependencies.
- Dynamic DAG generation — a common idiom — leads to DAGs that are hard to reason about because the shape depends on runtime state.

Facetwork's FFL is parsed once and the parse tree is the canonical form. The dashboard renders the parse tree directly. The parser is an order of magnitude faster than Python DAG parsing. Dynamic workflow generation is expressed through `andThen foreach` and `catch when`, which are statically analysable.

### 11.4 The TaskFlow API

Airflow 2.0's TaskFlow API narrows the gap between Airflow's original model and systems like Temporal or Prefect. With TaskFlow, a workflow is written as a Python function, decorated tasks are called as if they were functions, and the dependency graph is inferred from the data flow. This is closer to workflow-as-code in the Temporal sense.

TaskFlow is a genuine improvement but it does not change Airflow's central architectural choices: the scheduler is still central, the execution model is still DAG-based (TaskFlow compiles to a DAG), and the runtime does not support non-DAG control flow. Facetwork's FFL supports conditional dispatch and parallel composition that do not reduce cleanly to a DAG; `andThen when` cases are evaluated at runtime based on the values of preceding facets.

### 11.5 Live updatability

Airflow supports updating DAG code on the file system and having the scheduler pick up the change. This works for DAG structure changes but not for mid-execution adjustments: a running DAG continues with the DAG as it was when it started. Facetwork's handler registration model allows implementations to be updated mid-execution, with each new task picking up the latest registration.

For workflows that are themselves long-running — a single DAG run taking hours — the difference matters. An operator fixing a bug in Airflow must either wait for the current run to finish (potentially hours) or kill it and restart. In Facetwork, the fix takes effect on the next task; current stages complete, downstream stages use the new handler.

## Chapter 12. Jenkins and the Master-Worker Legacy

### 12.1 Jenkins in brief

Jenkins is a continuous-integration server whose architectural model dates to the mid-2000s. A central controller (historically called "master") holds job definitions, schedules builds, and dispatches them to agents (historically called "slaves"). Pipelines are described in Groovy-based Jenkinsfiles, stored alongside the project source.

Jenkins is not primarily a workflow system — it is a CI/CD controller — but its shape is widely familiar, and many teams use Jenkins for workflow-like tasks that would be better served by a workflow runtime. It represents the centralised-controller tradition in its purest form.

### 12.2 The single controller

Jenkins has one controller. If the controller is down, no new builds start, no pipeline progresses past its current stage, no one can push a new job. The controller is also the web UI, the job queue, the pipeline interpreter, and the audit log. Every concern of the system is funnelled through the single controller process.

This model is simple. It is also fragile at scale. Large Jenkins deployments accumulate plugins, accumulate job definitions, and accumulate memory pressure until the controller becomes the limiting factor for the whole CI/CD effort.

Facetwork has no controller. Every runner is symmetrical. A fleet of ten runners is neither more nor less critical than a fleet of two; fleet members can be drained, quarantined, and restarted individually. The dashboard is a separate service whose failure does not affect execution. The only shared state is the database, which is already replicated by its own operational team.

### 12.3 The imperative pipeline model

Jenkinsfiles are imperative Groovy scripts. A pipeline is a sequence of stages, each a block of code. The pipeline describes the execution directly: "do this, then this, then this". There is no separation between pipeline structure and step implementation — the pipeline *is* the code that does the work.

This is the opposite extreme from FFL. FFL describes only the structure; handlers implement the work. Jenkinsfiles conflate the two. The effect is that Jenkins pipelines quickly become intractable: ten-thousand-line pipelines are not rare, and they embody the structure, the implementation, the configuration, and the policy all at once. Refactoring such a pipeline is a months-long project; abandoning and rewriting is the typical path.

### 12.4 The weakness of the comparison

Comparing Facetwork to Jenkins is, in a sense, a category mistake: Jenkins is a CI/CD system, and Facetwork is a workflow runtime. They solve different problems. But the contrast is instructive because Jenkins embodies a set of architectural choices — centralised controller, imperative pipelines, tight coupling of scheduling and execution — that Facetwork deliberately avoids, and many teams reach for Jenkins when what they actually need is a workflow runtime. Teams running long data pipelines in Jenkins routinely run into:

- Controller memory pressure from large pipeline state.
- Agent-to-controller communication overhead.
- Pipeline code that has grown into an unmaintainable monolith.
- Recovery semantics that amount to "restart from the top".

A workflow runtime with Facetwork's shape is the appropriate replacement for these cases. Teams running short build-and-test cycles in Jenkins are not the target audience; Jenkins is the right tool for that job.

## Chapter 13. Nextflow, Snakemake, and the Scientific Pipeline Tradition

### 13.1 Why this chapter is the hardest one

Chapters 9-12 compare Facetwork against systems whose designs differ from it fundamentally: Temporal's determinism contract, Camunda's graphical standard, Airflow's central scheduler, Jenkins's single controller. This chapter is different, and more uncomfortable, because Nextflow and Snakemake are the *closest* relatives in the landscape. They are declarative workflow DSLs, they infer dependency graphs from typed inputs and outputs, they run heterogeneous work across whatever compute is available, and they are used overwhelmingly for exactly the shape of work this thesis's own evaluation uses — bulk geospatial and genomic pipelines that fan out over a collection and merge. Jenkins gets a chapter and is explicitly not a competitor. Nextflow genuinely is one, and it has tens of thousands of users to Facetwork's zero.

The comparison below is therefore measured rather than argued. Snakemake 9.25.1 and Nextflow 26.04.6 were installed on the same host that runs this thesis's fleet, and the same pipeline — a twelve-way fan-out of three-second tasks followed by a merge — was written three times and run.

### 13.2 What the two systems are

**Snakemake** [KR12] descends from `make`. A rule declares output patterns, input patterns and a shell body; the engine works backwards from a requested target, matching wildcards against file paths to infer which rules must run. Dependency inference is *filesystem-shaped*: a file's existence and modification time answer the question "is this step done?".

**Nextflow** [DTP+17] descends from dataflow programming. Processes are connected by channels; a process runs once per item arriving on its input channel, in an isolated work directory. Completion is recorded in a session cache keyed by a hash of the task's inputs, code and container, and `-resume` consults that cache.

Both target the same operational reality Facetwork does — long jobs, heterogeneous binaries, a cluster you do not own — and both solve it by submitting to a scheduler (SLURM, Kubernetes, a cloud batch service) rather than by having workers claim work.

### 13.3 Measurements

| | cold run | re-run, nothing changed | resume after interruption |
|---|---|---|---|
| **Snakemake** (`-j 4`) | 12.4s | **0.5s** | 1.7s — re-ran only the 4 missing shards |
| **Nextflow** | 6.2s | 2.1s (`cached=13`) | 5.4s — re-ran **all 13** (`cached=0`) |
| **Facetwork** | see §14 | re-runs — no *runtime* output cache; see below | resumed exactly the remaining work after `SIGKILL`, and after a 7.4-hour host hibernation |

Three things in that table deserve care.

**The re-run column is the one that most repays being read carefully**, because the obvious reading of it is wrong.

Snakemake answers "nothing to do" in half a second because the outputs are on disk and newer than their inputs. Facetwork has no runtime equivalent: a new submission is a new execution, so it re-runs. Measured on the 50-way state-capitals workflow of [`experiments/state-capitals`](experiments/state-capitals/), with every output already present and the shared cache warm:

| re-run, nothing changed | |
|---|---|
| **Snakemake** | **0.63s** — "Nothing to be done" |
| **Facetwork** | **4.61s** — and it created **157 steps and 53 tasks** to discover the handlers had nothing to do |

The temptation is to call this a feature gap. It is better described as a trade, and the reason is that **an existing output is not evidence that the output is complete, or current, or produced by the algorithm now in the file.** A path and an mtime say only that something was written there once. Skipping on that basis is sound exactly when the recipe is fixed, and unsound the moment it is not.

That is demonstrable rather than theoretical. Taking the same state-capitals workflow and editing `capitals_lib.py` — the module that computes every per-state result — Snakemake 9.25 reported **"Nothing to be done (all requested files are present and up to date)"** and served the previous outputs. The algorithm had changed; the answer was stale; nothing said so. Editing the rule's own `shell:` string, by contrast, re-ran all fifty jobs immediately.

That pair locates the boundary precisely: Snakemake's `code` rerun-trigger sees **the rule's own directive text and nothing transitively behind it**. It is not a bug — it cannot read the contents of a program it merely invokes — but note where the blind spot falls. It falls on `shell:` calling an external CLI, which is the very pattern that separates an algorithm team from a workflow team (§13.5). The cleaner that separation, the more of the algorithm is invisible to the staleness check.

Facetwork acquired the same capability while this was being written — `fw.exec.Run` invokes an external CLI from FFL (§13.4b) — so it is worth being explicit that it does not acquire the same blind spot, and why. Not because Facetwork can see inside the invoked binary; it cannot, and no orchestrator can. It is because the two systems default in opposite directions: Snakemake asks "may I skip this?" and answers from what it can see, so anything it cannot see reads as *unchanged*; Facetwork re-derives unless a handler produces a key saying otherwise, so anything it cannot see reads as *changed*. The blind spot is identical. Only its direction of failure differs, and that is the whole of §13.3's argument restated on a new facet.

**What is actually required is a key binding an output to the algorithm that produced it**, not a timestamp comparing it to its inputs. Facetwork's sidecars carry one. Every cached artifact is written with a companion `.meta.json`:

```json
{ "relative_path": "reactors.geojson",
  "sha256": "55c974ee6bbf5d81b9d72deca65ffb8bf5ccf42d639e4daf083cdf4d67c35bc0",
  "size_bytes": 608376,
  "generated_at": "2026-08-11T16:29:04Z",
  "tool":   { "name": "nuclear", "version": "1.0" },
  "source": { "url": "https://overpass-api.de/api/interpreter", "license": "ODbL 1.0" } }
```

A content hash, the producing tool *and its version*, and the upstream it came from. A handler consulting that can answer a question mtime cannot even express: *was this produced by this version of this algorithm, from this source?* It can also encode policy no engine could infer — `nuclear.download(max_age_hours=720)` says a reactor fleet changes slowly, which is a domain fact, not a scheduling one.

The osm domain states the resulting rule as a contract rather than leaving it to each caller (`pbf_download.agent-spec.yaml`, `cache_validity`): a cached extract may be skipped only when the *re-fetched* upstream checksum still equals the recorded one, **and** the file exists, **and** its size matches the sidecar. Presence is one of three conditions, not the condition — the question being asked is not "did this download once finish" but "is what we hold still what upstream says it is". That contract also enumerates what a new extract invalidates (`pbf_geojson`, `pbf_shapefile`, the routing graphs), which is the part a timestamp cannot represent at all: when a root artifact changes, every artifact derived from it is stale although nothing about *those* artifacts changed. A derived cache_type records the upstream `sha256` at derivation time and compares it against the upstream's current sidecar before reuse, so a fresh PBF cannot silently coexist with tiles built from the previous one.

The two designs therefore fail in opposite directions, and this is the substance of the trade:

* **Engine-side mtime fails unsafely.** It skips work that should have run, and reports success. The wrong answer is silent and survives into whatever consumes it.
* **Handler-side validity fails safely.** A handler that implements no check simply does the work again — slower, and correct. The slowness is visible; the staleness would not have been.

Which settles what the *default* should be. **Assume the algorithm has changed: re-derive by default, and treat skipping as the exception that must be earned by a key identifying the output.** The opposite framing — skip unless something proves the output stale — puts the burden of proof on the party least able to discharge it, because nothing on disk records that the code which wrote it has since been edited. An artifact cannot testify to its own currency.

For an orchestrator whose claim is durability, failing towards *correct but slow* is the right default. What Facetwork pays for it is the 4.61 seconds and 157 steps above: bookkeeping to discover there is nothing to do. That cost is real and scales with width — at county-atlas width it is thousands of steps and minutes of cascade even when every handler returns instantly — but it is a **performance** debt, not a correctness one, and the two should not be traded at par.

The honest cost is elsewhere, and it is a burden on people rather than on the machine. Incremental recomputation in Facetwork is **handler-author work, repeated per domain, and only as good as the author's understanding of how their data is produced**. Whoever writes the handler must know what makes an output stale — an upstream revision, a schema change, an algorithm version — and choose a key that captures it. Every `fwh_*` domain in this project does this and does it differently. Snakemake gives its users a weaker guarantee, but gives it to everyone, for free, without their having to think about it. That is a real advantage of the make model and it should not be argued away; the point of this section is only that the guarantee is weaker than it looks, and that the strong version cannot be had from a timestamp.

An audit of that burden across the 23 domain packages found what "repeated per domain" costs in practice. **Fourteen of the twenty-three hand-roll download-plus-cache**, and they disagree on the one decision that matters — whether what is already on disk may be reused. One froze permanently on a moving `…-latest.osm.pbf` target, because the file existed and nothing asked upstream whether it had changed. One recorded a cache key and never compared it against anything. Nineteen call sites skip work on file existence alone, which is the very assumption this section has just spent several pages dismantling — reproduced inside the system that dismantles it, because each author reimplemented the check and each got a slightly different amount of it right.

That finding is a criticism of the "leave it to the handler author" position, not a vindication of it, and the fix is to move the decision into the framework rather than to keep asking each author to rediscover it. A built-in `fw.http.Fetch` now makes the sound reuse decision the *default*: a conditional GET carrying `If-None-Match`, where a 304 is upstream itself stating that what we hold is still current; or a re-fetched published checksum for publishers that ship one; or a `max_age_hours` window, which remains a **domain** fact and stays a domain decision. Size and source URL are verified before reuse, so a truncated download cannot be served as complete, and every fetch writes a sidecar recording the digest, the source and the fetch time.

This narrows the gap with Snakemake's position without closing it, and the residue is worth stating precisely. What is now free-and-uniform is the *upstream* half — has the input changed? What is still per-domain author work is the *downstream* half: when a root artifact changes, every artifact derived from it is stale although nothing about those artifacts changed, and only the domain knows what derives from what. The framework can hand the author the fact (the input's digest, in the sidecar); it cannot know that the tiles were built from that PBF. So the correct claim is narrower than "solved": the most-repeated and most-often-wrong check is now framework-owned, and the genuinely domain-specific one is not.

**The same argument, in someone else's codebase.** Every measurement above is on a workflow I wrote, which is the right way to isolate an orchestrator and also a way to flatter one. So the retrieve stage of [PyPSA's `grid-builder`](https://github.com/PyPSA/grid-builder) — a Snakemake workflow in the PyPSA organisation, not written for this thesis — was ported to FFL and both were run against the same OpenStreetMap extract. They produce the **same data**: identical columns, 832 identical ids, zero rows differing (the full comparison, and the byte-level caveat about `earth_osm`'s unstable tag ordering, are in [`experiments/grid-builder`](experiments/grid-builder/)).

What matters here is what its retrieve rule declares: **no file inputs**. Nothing can therefore make its outputs stale, so after the first successful run the rule is permanently up to date and re-running the workflow a year later serves year-old OSM data, reporting success. That is not a hypothetical constructed to make the point — it is the shape the make model produces when a rule's real input is a remote resource rather than a file, and it is why `force_redownload` exists in its config, to be set by a human who already suspected. The FFL port re-derives unprompted, because the extractor's version no longer matches the one recorded beside the artifact.

The port also cost three defects that only appeared on a fleet — a storage claim that was true on a laptop and false against an object store, a fan-out racing on a shared cache file, and a fork deadlock inside a multi-threaded runner. They are catalogued in the experiment because they are the honest other side of this section: the reuse guarantee argued for here is claimed in the same setting that produces those failures, and a comparison that reports only the favourable half is not a comparison.

**The interruption column favours Facetwork, but not for the reason it first appears.** Nextflow's `-resume` re-ran everything after a mid-run `SIGTERM` in this test, while a graceful interrupt closer to completion cached all thirteen tasks; whether the difference is cache-flush timing rather than a limitation is not established here, and it would be unfair to present one sample as a defect in a mature system. The durable point is *where completion is recorded*: Snakemake records it in the filesystem, Nextflow in a session cache belonging to the run, and Facetwork in a task and step store that no participant owns. Only the third survives the loss of the machine that started the run, which is why the hibernation result has no counterpart in the other two columns — the question does not arise for a system whose orchestrator is a process on someone's laptop.

**At county-atlas width, both scale without strain.** The same 3,167-way fan-out — the width of §14's evaluation, with the per-task work removed so the measurement is dispatch only — completes in 44.8s under Snakemake (14 ms/task; the 3,167-job DAG builds in 2.1s) and 109.3s under Nextflow (35 ms/task). Neither system is troubled by the scale that this thesis treats as a stress case.

Facetwork's equivalent number was not a throughput figure at all, and the attempt to produce one found a defect. A 200-wide fan-out of no-op steps reported a workflow duration of 844 seconds, which divides out to a superficially damning 4.2 seconds per step. The records say otherwise: **every leaf task completed within 2.1 seconds**, and step completions then froze — flat for over eight minutes — before a single burst finished all 602 steps in the last fifteen seconds. The executors were idle for 98% of the run.

The burst was the periodic stuck-step sweep. The cause was in the resume path: a resume is per *step*, but the mechanism that keeps handler threads from blocking on a contended workflow recorded only the *workflow*. When two hundred leaves finished at once, one thread won the per-workflow lock and the other 199 registered a marker whose only effect was to make the holder re-run its own step's resume. Their resumes were discarded. Nothing cascaded the block steps above them, and the workflow waited for the sweep to walk its stuck steps and drain them.

Keying the deferral by step id — so identical requests still coalesce but distinct steps all run — removes the stall:

| 200-wide no-op fan-out | stalled | resume fixed | + read caching |
|---|---|---|---|
| wall-clock | 844.6s | 71.6s | **55.8s** |
| execution (submit → last handler task done) | 2.1s | 2.1s | 2.1s |
| cascade (last task → workflow terminal) | 842.5s | 69.6s | 53.6s |

Execution was never the bottleneck and does not change; the bookkeeping behind it drops by 15×. The third column is a second, independent fix: the cascade re-read the same step documents constantly — 11,709 `get_step` calls over a 157-step workflow in one measured run — and caching those reads for the duration of an iteration removed a further 22%. What remains is a real per-step cost — the cascade advances at roughly nine steps per second, each step being an evaluator pass with its own persistence round-trip — and that, not the stall, is the honest measure of Facetwork's coarse-grained bias. It is still two orders of magnitude slower per unit of work than Snakemake's 14ms dispatch.

Two things are worth keeping from the defect itself. First, the symptom was not "slow" but "finished, yet still reported as running" — the work completed promptly and the workflow said `running` for a quarter of an hour afterwards, which is harder to recognise than a throughput deficit and sends an operator looking at executors that are idle. Second, the failure mode was a safety net silently doing the routine work: the sweep exists to catch steps that were missed, so when it began catching *all* of them the system still produced correct results and simply became slow. That is the same shape as the defects catalogued in [`paper-liveness-coverage-drift.md`](paper-liveness-coverage-drift.md) §8, and it is the recurring hazard of recovery mechanisms that are too good at their job.

**The cold column favours them, and this is the cost of the durability above.** Both engines dispatch a task in milliseconds. A Facetwork step costs roughly 2.6 seconds of engine overhead — a bootstrap task, a persisted step row, a task row, a claim poll — which is why §2.6 argues for delegating fine-grained work to a compute substrate rather than modelling it as steps. For a twelve-task pipeline of three-second tasks, Snakemake and Nextflow are simply the right tools and Facetwork is the wrong one.

### 13.4 The completion signal, and a demonstration

The most consequential difference is not performance but what each system trusts as evidence that a step finished.

Snakemake trusts the output file. To see what that means, `out/05.txt` was truncated to zero bytes — simulating a write interrupted by a full disk, an OS kill, or a network filesystem glitch — and the pipeline re-run. Snakemake reported nothing to do, and the file remained empty. The shard was not re-executed, because the file exists and is newer than its inputs. This is not a bug; it is `make` semantics working as designed, and Snakemake provides `--rerun-incomplete` plus its own incomplete-file metadata for the cases it knows about. But damage that happens *outside* the engine's knowledge is invisible to it, and the pipeline will happily build a merged output from a truncated shard.

Facetwork's step is Complete because the runtime recorded a state transition, not because an artifact appeared. The corresponding failure — a handler that wrote a truncated file and returned success — is equally possible, and Facetwork would equally believe it; the difference is that the *engine's* notion of completion cannot be forged by touching the filesystem, and the step's returns, task state and logs remain as evidence. This is a genuine architectural distinction and a modest one. It matters most in the case this thesis cares about: a run whose machine died halfway.

### 13.4a Discovery: where the work list comes from

A pipeline rarely knows its work list in advance; it discovers it. Snakemake
discovers with `glob_wildcards`, Nextflow with `Channel.fromPath` — both
evaluated by the driver process, on the machine that launched the run, against
that machine's filesystem. FFL discovers with a **step**:

```ffl
found = fw.file.List(path = $.prefix, pattern = "*.geojson")
    andThen foreach p in found.paths { … }
```

`fw.file.List` is one of a set of facets that ship with the framework and are
registered by every runner, so this costs one line and no handler — the same
economy as `glob_wildcards`. What differs is where it runs and what it can see.
The path resolves through the storage abstraction, so a local directory, an
`s3://` prefix and `hdfs://` are the same call; and the call executes on a
runner that holds the store's credentials, not on the submitting host.

The consequence is measurable rather than stylistic. `glob_wildcards` pointed at
`s3://bucket/data/{sample}.txt` returns an empty list — no error, no warning —
so `expand` yields no targets, the DAG has no jobs, and Snakemake 9.25 reports
`1 of 1 steps (100%) done` with exit code 0. Complete success, zero samples
processed. That is the same silent-success family as the stale-output result in
§13.3, and for a fleet whose data lives in an object store it is the more likely
of the two to bite: the workflow is not wrong about the answer, it never
computed one.

None of this makes the enumeration infallible — an FFL step that finds nothing
also fans out over nothing. The differences are that the search happened where
the data is, that its result is a value recorded in the step store rather than
an absence inferred from a DAG that was never built, and that a handler or a
`sys.assert` can refuse an empty result outright.

### 13.4b The built-in facet library, and the `shell:` question

`fw.file.List` is one member of a library that grew in response to the audit in
§13.3, and the shape of that growth is itself an argument. Twenty-five facets
across six namespaces now ship with the framework and are registered by every
runner with no handler for anyone to write (twenty-one across four when this
section was first written):

| Namespace | Facets | What it replaces in the domains |
|---|---|---|
| `fw.file` | 12 — `List`, `Stat`, `Hash`, `ReadText`, `WriteJson`, `Copy`, … | ad-hoc `pathlib` handlers; enumeration (§13.4a) |
| `fw.http` | 4 — `Fetch`, `Get`, `GetJson`, `Provenance` | download-plus-cache, hand-rolled in **14 of 23** domains |
| `fw.archive` | 3 — `Extract`, `List`, `ReadMember` | zip/tar handling, hand-rolled in **9 of 23** across 17 sites |
| `fw.exec` | 2 — `Run`, `Which` | *nothing* — see below |
| `fw.compare` | 2 — `Tabular`, `Summarise` | ad-hoc "did it reproduce?" checks; see §13.4c |
| `fw.provenance` | 2 — `Manifest`, `Verify` | nothing that existed; run-level provenance had no owner |

The selection rule is visible in the last column, and only the first three rows
satisfy it. The last two were added later for a third reason: reproduction and
provenance are claims a workflow makes about its own outputs, and an engine that
cannot state what produced an artifact leaves that claim to each author. Each was chosen because a survey found the same non-domain logic
rewritten many times *and getting it wrong differently each time*: the reuse
decision in §13.3, and in the archive case a set of small recurring shapes —
extract-then-glob for a shapefile, read the one member whose name carries a
version that moves each release, walk a tar filtering by suffix. None of that is
domain knowledge, and a framework that leaves it to twenty-three authors is
choosing to have twenty-three slightly different answers.

`fw.exec` is the exception that clarifies the rule, because it removes no
duplication at all. All forty-eight `subprocess` call sites in the domain
packages are inside Python handlers, where `subprocess` is already one import
away. It exists for a different reason — it is FFL's answer to Snakemake's
`shell:`, the escape hatch for an author who writes no Python — and comparing
the two is more instructive than the file facets are.

Snakemake's `shell:` is a **string**, with wildcards interpolated into it and a
shell to parse the result. That is where its quoting and injection bugs live: a
file name containing a space, a quote, or `$(…)` changes what runs. `fw.exec.Run`
takes an **argv list** and never invokes a shell, so an argument cannot be
reinterpreted as syntax. That is a straightforward win and I claim it as one.

The second difference is not a win but a deliberate asymmetry, and it costs
something. `Run` executes only commands named in that runner's `FW_EXEC_ALLOW`;
unset means refuse. Snakemake has no such gate and needs none — the person who
writes the Snakefile is the person who owns the machine. Facetwork has already
assumed otherwise: a `script { }` block has no `open` builtin and a fixed import
allowlist precisely because the FFL author is not fully trusted (§8), and an
ungated exec would erase that in one facet. So the gate follows the model script
environments already use — the host advertises a capability, and work needing it
runs where the capability is provided. The cost is real and should not be hidden:
a workflow that runs on a colleague's laptop under Snakemake needs a
provisioning step under Facetwork, and "it works on the host that was set up for
it" is a worse property than "it works". The compensating facet is `Which`,
which reports the gate's answer without running anything, so a workflow can fail
once, naming the cause, instead of fanning out three thousand identical failures.

There is a cost to the library as a whole, separate from any facet in it. It is
surface the framework now owns and must keep coherent, and the coherence problem
is the same late-and-distant one this thesis argues against elsewhere: a facet
declared in the shipped FFL with no handler behind it compiles, dispatches, and
dies on a runner hours later with "no handler for facet". Registration therefore
cross-checks the shipped declarations against the handler dispatch and refuses to
start on drift. Building the library also exposed two real gaps in the compiler
and runtime — `use fw.file` was rejected as an unknown namespace, and the runtime
resolved facets only against the workflow's stored AST, which by construction
does not contain the built-ins — both of which were latent the moment ambient
declarations existed at all, and neither of which any test had covered.

### 13.4c Porting, delegating and reproducing: what the later comparisons added

The comparisons above were made in August 2026. Four later pieces of work tested them against code and data that were not written for this thesis.

**A port with no collapse ratio.** The retrieve stage of PyPSA-Eur collapsed from 73 Snakemake rules into one `foreach` over a catalogue (§13.3), because those rules were near-copies of one another. The OSM stage of PyPSA-Earth was predicted *not* to collapse, and it did not: three rules of about sixty, 2,168 lines of three distinct algorithms, ported at roughly one facet per rule. That is the useful half of the result. The tax the built-in library removes is charged on near-identical download rules, and rules whose body *is* a program gain nothing from a catalogue. The port's handlers call upstream's own functions so the payload stays theirs. That surfaced three couplings Snakemake hides: functions documented as path-in, path-out that read module globals set only under `__main__`, and an argument accessed as an attribute that only Snakemake's object provides. Each is invisible when the engine and the code share one process, and each is now pinned by a test so that an upstream fix fails loudly instead of drifting. A delegation would not have found them; only a port does.

The same port also contains a defect of my own, worth reporting because of its shape. To avoid a prerequisite rule I changed a default that upstream sets the other way. The run did not produce less; it produced wrong output: 36 buses with no country, and a two-country fan-out that dead-lettered on a shape mismatch. The port is therefore claimed as *plumbing*, not data parity.

**Delegation depth is a property of the other engine's handle.** Running an existing Snakefile as a single Facetwork step ([`examples/snakemake-delegate`](../../examples/snakemake-delegate)) is the useful contrast with the Ray adapter of §2.6. Ray has a job API, so a submission identifier derived from the step id makes redelivery *attach* to the running job instead of starting a second one. Snakemake has no registry: completion is recorded in the filesystem by a local process. Idempotency is therefore Snakemake's own incremental model, and the adapter returns "nothing to be done" explicitly so a workflow can tell a no-op from a run. Termination has to kill the process group. The detached mode, in which another host completes a parked task, needs a durable handle that can be re-derived, and a local process has none: PIDs are reused and an empty lock file names no owner. The adapter therefore stays at the blocking depth. The design rule this yields is that the deepest delegation an engine admits is fixed by what its handle survives, not by the orchestrator.

**Reproducing a published result: the trap is scope.** "Retrieve a published dataset, re-run the analysis, compare and document the discrepancies" turned out to need no domain handlers. It is `fw.http.Fetch` plus `fw.compare.Tabular`, which reports the highest level at which two outputs agree (exists, schema, cardinality, keys, values, bytes) rather than a boolean. Two studies show why the level matters more than the verdict.

- *GIAB HG001* (two releases, 3.6 M and 3.9 M variants). The comparison reported 242,958 variants "retired". 99,980 of them, 41.2%, were on chromosome X, which the newer release does not cover at all. Corrected, the retired count is 146,127 and site-level carryover is 95.9%, not 93.2%. The comparison was arithmetically right and answered a question about content when the difference was one of scope. That published page was wrong twice, both times with a number that was correct and meant something other than its label.
- *NOAA climate normals*, recomputed from daily observations at twelve stations. At New York every residual fell inside a generous tolerance, and every one fell on the same side of zero per column. A tolerance is a per-value predicate and cannot see direction, yet direction is what shows the method differs.

The comparison facet now reports records that lie outside the other artifact's key space separately from records that differ. That is the same move as §13.3: the engine should report what it did not check, not only what it found.

**An archive whose bytes outlast its locators.** An audit of the NASA Planetary Data System through its registry (90.7 million products) took a uniform random sample per archive site, fetched each product from the recorded URL, and compared it against the recorded size and MD5. Of 360 products, none came back corrupted, and 48 failed because the recorded *location* was wrong. On one node, files had moved one directory deeper, so about 1.8 million registered URLs answer 404 for files that still exist. This bears on §13.4's question of what to trust as evidence. The archive's content checks held; its record of where things are did not. A re-run that trusts an index entry as proof an artifact exists is making the error of §13.4 at archive scale. The audit was run first locally and then across four fleet hosts. Both runs were the same sampled workflow, and they gave identical results.

### 13.5 The seven dimensions

| Dimension | Snakemake | Nextflow | Facetwork |
|---|---|---|---|
| **Topology description** | rules with wildcard file patterns; graph inferred backwards from a target | processes wired by channels; graph is the dataflow | facets and `andThen` blocks; graph inferred from references, with `after` for invisible edges |
| **Coordination** | one process expands the DAG and submits | one process expands the DAG and submits | leaderless; runners claim atomically, no submitter |
| **Recovery** | outputs on disk; timestamp comparison | session cache of task hashes; `-resume` | persisted step state machine; recovery is re-reading state |
| **Updatability** | edit the Snakefile, re-run | edit the script, re-run | handlers hot-reload from the registry; a running workflow picks up new handler code |
| **Observability** | logs and the DAG render | an execution report and trace file, well-developed | a live execution graph, step logs, and a repair surface |
| **Operational cost** | very low — a Python package | low — a JVM launcher | high — MongoDB, an object store, and runners |
| **Domain accessibility** | high for anyone comfortable with `make` and shell | high in bioinformatics, where it is the lingua franca | unproven; the DSL is smaller but its community is zero |

The row that should be read most carefully is operational cost. Snakemake is `pip install snakemake` and a text file. Facetwork is a database, an object store, a fleet, and this thesis. For the single-machine bulk pipeline that is the scientific tradition's bread and butter, that difference is not a rounding error — it is the whole decision.

### 13.6 Where Facetwork is genuinely different

Three properties survive the comparison, and only three.

**Live updatability.** A Snakemake or Nextflow run executes the workflow definition it started with; changing the pipeline means stopping and re-running. Facetwork's handlers are registered in a database and reloaded, so a handler fix reaches an in-flight workflow (§6). For a run measured in hours across thousands of shards — the county atlas of §14 — that is the difference between fixing a bug and restarting a day's work.

**Leaderless execution.** Both comparators have a submitting process that owns the run. Facetwork's coordination is an atomic claim on a document, so runners are disposable and the machine that submitted the workflow is not special. This buys the informal-fleet model this thesis argues for, and it costs the per-step overhead measured above.

**Step-level recovery independent of artifacts.** Recovery does not depend on what is on disk, which is what makes `Re-run From Here`, the repair surface, and mid-run reclaim possible.

Everything else on the comparison — dependency inference, typed step interfaces, heterogeneous execution, fan-out — the scientific tradition already had, and in several respects had better. The defense's concessions stand: CWL's file-object type system is more developed than FFL's, Snakemake's wildcard pattern-matching has no FFL analogue, and Nextflow's runtime workflow expansion is a capability gap. This chapter adds one more: incremental recomputation, which both comparators provide as a runtime guarantee and Facetwork leaves to handler authors.

### 13.7 The honest recommendation

If the work is a bulk pipeline on machines you control, and the failure mode you fear is "a step crashed and I want to resume", Snakemake or Nextflow is the better choice and the cheaper one. If the workflow must survive the loss of the machine that launched it, must be updatable while running, or must spread across borrowed hardware that comes and goes, the comparison changes — and those are the conditions under which the rest of this thesis is written.

## Chapter 14. Evaluation: The OSM Geocoder

### 14.1 The workload

The evaluation workload is Facetwork's OSM geocoder example, a workflow that:

1. Downloads OpenStreetMap PBF files for a list of regions.
2. Imports each into a local-first disposable PostgreSQL instance, then transfers to the production PostgreSQL server.
3. Extracts multiple feature categories (routes, amenities, roads, parks, buildings, boundaries, population, POIs) from the imported data.
4. Renders statistical summaries and map tiles for each category.
5. Publishes an audit entry per region.

The workload is representative of data-import workflows broadly: heterogeneous I/O, long-running stages, external side effects, fan-out by region.

### 14.2 Observed behaviour

In a representative run (France + California + Germany, on a three-runner fleet), the workflow exhibited:

- Per-region PBF imports of 90 minutes to 6 hours.
- Staging merges of 15 to 45 minutes.
- Transfer-to-main of 30 minutes to 2 hours.
- Per-category extractions of 5 to 60 minutes.
- Total workflow runtime of approximately 18 hours elapsed, with extensive concurrency.

Failures observed during the run:

- One runner was OOM-killed during a France PBF scan. The lease expired; another runner reclaimed the task and re-ran the PBF scan. The cost was approximately 3 hours of re-work, which is the lower bound for a state-recovery system on a single large stage.
- A transient database connection failure during a staging merge was caught by the workflow's `catch when` block and retried. The retry succeeded on first attempt.
- A handler bug in the `ExtractAmenities` facet (discovered during the run) was fixed, redeployed via `rolling-deploy`, and the failed steps were retried via `Re-run From Here`. Other in-flight extractions continued unaffected.

These three scenarios exercise, respectively, lease-based recovery, FFL error handling, and live-updatable deployment. The workflow survived all three.

### 14.3 Staged-timeout impact

Before the staged-timeout mechanism (Chapter 8) was added, the same workflow consistently died during the PBF scan for larger regions because the global execution timeout was shorter than the scan duration. The operational response was to raise the global timeout to an unreasonable value (48 hours), which made genuine stalls indistinguishable from active work.

After staged timeouts were introduced, the same workflow runs to completion on the same regions, with the global timeout restored to 4 hours. The PBF scan's stage budget (scaled from file size) keeps the watchdog off the handler during legitimate work; the global timeout still catches genuine stalls. This is the staged-timeout model's intended effect.

### 14.4 Dashboard observability

Throughout the run, the dashboard rendered:

- Per-step status (pending / running / completed / errored).
- Per-step logs, including handler emission from `ctx.step_log(...)`.
- Active-task counts per runner.
- Heartbeat and stage-budget status per in-flight task.
- `Re-run From Here` / `Retry` / `Reset Block` buttons for operator recovery.

An operator could see, at any moment, which regions were still importing, which extractions had failed, and which recovery action was appropriate. No operator needed to SSH to a runner or tail a log file. This level of first-class observability is a direct consequence of the state-recovery model: every significant event flows through the database and is visible in the dashboard.

### 14.5 Summary

The OSM geocoder demonstrates that Facetwork's design decisions pay off on a representative long-running distributed workload:

- The DSL encoding of the workflow is concise (approximately 300 lines of FFL for the whole pipeline, versus an order of magnitude more in equivalent Python code).
- The state-recovery model survives handler crashes, runner OOMs, database hiccups, and handler bugs without losing more than one stage's work.
- Live updatability lets operators fix handlers without stopping the fleet.
- Staged timeouts let long stages run while retaining a global safety net.
- The dashboard gives operators the information they need to drive recovery.

A later extension of the same workload — converting every cached region's PBF to GeoJSON through a single 255-way `andThen foreach`, the widest single fan-out the fleet had run — exercised an axis the original pipeline had not, and in doing so surfaced (and drove the fix of) the continuation-coalescing edge recorded in §5.7.5 and §15.5. That the design's next latent limit was found by re-running the evaluation workload at a new point, rather than by a contrived stress test, is itself a small endorsement of using a real domain pipeline as the evaluation vehicle.

Whether the same design would perform similarly on a fundamentally different workload — say, a high-throughput payment processor — is addressed in the next chapter.

### 14.6 Breadth: the domain portfolio as operational evidence

*Added October 2026.* The evaluation above rests on one workload. Since it was written, the same runtime has carried thirty-six catalogued domain packages (§6.9) on a fleet that, at the time of writing, reports eight hosts and about forty-five runners. What follows is **operational evidence, not a controlled evaluation**. There is no baseline system run on the same work, the workloads were chosen by what the project needed rather than to test the design, and the figures are the domains' own measurements. Where a figure measures a model rather than the runtime, I say so.

- **Width.** The county atlas fanned out to 3,167 US counties. Under `foreach … limit` it completed 3,173 of 3,173 tasks with none failed, unattended, across a 7.4-hour hibernation of its host (§15.14). A world road-map build fanned out from continent to country to region and produced 1,673 maps in one run (§15.3).
- **Long-lived, scheduled work.** Several domains now run unattended on timers: an NFL forecasting site refreshed twice daily, a five-league sports site, an AI-risk indicator board, and the nightly OSM replication chain. These test the runtime as a service that must keep running, not as a batch job.
- **Domain results that are checked against something external.** The NFL domain's Elo ratings pick 64.2% of winners out of sample (2015–2025, 3,028 games) against the betting line's 66.1%, so the model is useful but does not beat the market. Its tiebreaker code reproduces 48 of 48 real conference seedings since 2002. The sports domain's tiebreakers reproduce the official seeds in every checked season, though the current league formats are young, two to six seasons each. These measure the domain models, not Facetwork; their relevance here is that the runtime carried them to a checkable result.
- **Ports and reproductions.** The PyPSA-Eur retrieve stage, 73 Snakemake rules and 1,631 lines, became one `foreach` over a catalogue (§13.3). A grid-builder port produced the same data as the Snakemake original it mirrors (832 rows, none differing). A NASA Planetary Data System audit of 360 sampled products found none corrupted and 48 with wrong locations, and gave identical results run locally and across four fleet hosts (§13.4c).
- **Collapse to one host.** An antibiotic-resistance domain ingested 2.35 million isolates and rendered its outputs in eighty-five seconds on a single machine (§15.9).

What this breadth supports is narrow. It shows that the language and runtime were general enough for domains the design did not anticipate, and that the failures they surfaced were absorbed as the notes of Chapter 15 describe. It does not show that Facetwork performs better than an alternative on any of them, and it does not test the composition claim of §16.3, which needs the controlled comparison described there. Not every package is fleet-deployed: two computer-vision domains with heavy dependencies and the PyPSA-Earth port run only from a local checkout.

---

# Part IV — Closure

## Chapter 15. Limitations and Open Problems

### 15.1 Workloads where Facetwork is not the right tool

Facetwork is designed for long-running, heterogeneous, domain-authored workflows. For workloads with different characteristics, other systems are better:

- **Exactly-once payment processing.** Temporal's determinism and automatic replay-based recovery guarantee that an activity is executed once from the workflow's perspective, which is the right semantic for billable operations. Facetwork's at-least-once execution requires the handler to implement idempotence via external idempotency keys. Both are viable; Temporal's is more automatic.

- **High-throughput job queues.** Celery and Sidekiq are optimised for thousands of short-lived tasks per second. Facetwork's MongoDB-backed claim protocol is adequate at hundreds of tasks per second but was not designed for thousands. A Facetwork port to a higher-throughput atomic store is conceivable but has not been attempted.

- **Heavy business-process workflows.** Camunda and BPMN are the right answer for enterprise processes dominated by human-in-the-loop steps, timer escalations, compensation transactions, and audit requirements specific to regulatory regimes. Facetwork lacks the BPMN interchange layer that these environments often require contractually.

- **Short CI/CD pipelines.** Jenkins, GitHub Actions, and GitLab CI are the right tools for build-test-deploy cycles. Facetwork is over-engineered for that use case.

Acknowledging these boundaries is important. A workflow system that claims to be universally best is generally a workflow system that is actually best only for its authors' personal workloads.

### 15.2 Open problems in the Facetwork design

The Facetwork design has open problems and the honest account of them is part of the thesis.

**Idempotence enforcement.** Facetwork relies on handler authors to make external effects idempotent where needed. There is no compiler check, no runtime enforcement, no default mechanism. A principled solution would be a typed `@idempotent` annotation on handlers, a framework for idempotency keys, and a runtime check that flags non-idempotent facets that are being retried. This has not been implemented.

**Schema migration across handler versions.** When a handler's return schema changes, in-flight workflows may have steps whose persisted state is in the old schema. Facetwork's current practice is to avoid breaking schema changes by adding fields but not removing or renaming them. A more principled solution would be typed schema migrations as first-class FFL constructs; this is future work.

**Cross-workflow dependencies.** A primitive for cross-workflow composition already exists, and it is more elegant than the term "limitation" suggests: **any workflow can be invoked from another workflow exactly as if it were an event facet**. A workflow is, after all, just a facet designated as an entry point; its typed parameters are the workflow's inputs, its `yield` is the workflow's output, and its `andThen` body is its computation. From the caller's perspective there is no syntactic distinction between calling a sub-workflow and calling a leaf event facet:

```ffl
workflow RegionalReport(region: String) => (report: Report) andThen {
  imported = ImportRegion(region = $.region, force = false)   // another workflow
  enriched = EnrichWithPopulation(source = imported)          // leaf event facet
  stats    = RegionalStatistics(data = enriched)              // another workflow
  yield RegionalReport(report = stats.report)
}
```

The data-dependency semantics of §4.4 extend uniformly: a sub-workflow reached through a parallel branch runs concurrently with its siblings, and downstream facets that reference its result block until it completes. The block-mediated advancement of §5.8 applies at every level of the call tree — each sub-workflow has its own evaluator and its own continue-message discipline — so composed workflows inherit the same lock-free coordination as monolithic ones. This makes workflows first-class reusable units: a team can publish a workflow alongside its event facets, and downstream teams can consume it by name, substituting implementations at the handler level without touching the consumer's FFL.

A concrete demonstration of this came together as the standalone-package pattern of §6.9 matured. The `fwh_anthropic` package declares `anthropic.messages.CreateMessage` and a small companion `anthropic.compose.DocumentQA` workflow (upload a file via the Files API, ask Claude about it via the Messages API — the canonical retrieval-augmented-generation shape). The framework's in-repo `research-agent` example was then ported to consume `anthropic.messages.CreateMessage` from `fwh_anthropic` rather than declaring its own prompt-block facets — the domain workflow plans, decomposes, gathers, analyses, drafts, and reviews entirely by issuing `CreateMessage` calls against system prompts that demand JSON, and parsing the responses through small typed `Parse<Schema>` event facets. From the FFL author's perspective there is no syntactic distinction between `anthropic.messages.CreateMessage` and any local facet; the discovery is operational (which runner has the matching handler) rather than linguistic. This is precisely the cross-package composition that §4.10 argued the language would enable; thirteen standalone packages and one cross-package consumer later (thirty-six catalogued packages by October 2026), it is no longer hypothetical.

What remains genuinely under-specified is the *cross-instance* case: when two independently-triggered top-level workflow instances need to share state, await each other's completion based on runtime-discovered identities, or serialise access to an external resource. Composition via facet-like invocation handles the static case well; the dynamic, instance-to-instance case — analogous to `signal`, `query`, and `waitForExternalEvent` primitives in Temporal — is future work.

**Global observability across the fleet.** The dashboard renders per-workflow and per-server state; it does not yet render fleet-wide metrics (total throughput, queue depth, aggregate lag, SLO adherence). Grafana integration covers database-level metrics well but workflow-level metrics less well. A proper fleet dashboard is future work. More fundamentally, the runtime exports no metrics or traces in any standard form; §15.15 returns to this.

**The MongoDB dependency.** Facetwork is tightly coupled to MongoDB's atomicity primitives. A port to PostgreSQL (using `SELECT ... FOR UPDATE SKIP LOCKED`) is plausible and would widen Facetwork's applicability, but the porting work is non-trivial because the claim protocol, the partial unique index, and the heartbeat model all assume MongoDB semantics.

### 15.3 Scale limits

Facetwork has been exercised with:

- Fleets of up to twelve runners across four physical hosts.
- Workflows of up to several hundred steps per run.
- Single-block fan-out — one `andThen foreach` — of up to 255 concurrent branches. Reaching this width required the continuation-coalescing fix of §5.7.5 and §15.5; below roughly a few dozen branches the un-coalesced evaluator behaved acceptably, and the O(N²) edge only became load-bearing at the hundreds-of-branches scale.
- Concurrent run counts of up to approximately one hundred.
- Per-step task sizes from milliseconds to hours.

*Update (October 2026).* Each of those figures has since been exceeded, on the same informal hardware:

- **Fleet.** Eight hosts of mixed architecture (arm64 and x86) at a peak of 108 runner processes. After cold domains were consolidated into one generalist runner, 45 live server records remained, which is still the fleet's shape at the end of October 2026: eight hosts, about forty-five runners.
- **Fan-out width.** 3,167 branches: one county atlas per US county. It ran first unbounded, then under `foreach … limit` (§15.13), where it completed 3,173 of 3,173 tasks with none failed. That run survived a 7.4-hour hibernation of its host part-way through.
- **Run depth.** A world low-zoom road build, fanning out from continent to country to region, produced 1,673 maps in one run.
- **Workflow history.** The store holds about 2,450 workflow runs, 40,000 steps and 28,500 tasks.

The bound that turned out to matter first was not the claim rate under load but the claim rate at *idle*. With 37 runners doing no work, the fleet issued 190 `find_one_and_update` calls per second, every one of them a poll that found nothing. §15.11 records how that was cut to 2.1 per second without adding a coordinator.

Beyond this scale, I do not have empirical data. The claim protocol's throughput is bounded by MongoDB's `find_one_and_update` rate, which on modest hardware is in the hundreds to low thousands per second. The dashboard's rendering is bounded by the cursor paging; pages of ten thousand steps become slow. Neither bound has been hit in production use, but they exist.

Scaling past these bounds is plausible but would require either partitioning the task collection (so that each runner only reads a shard), sharded MongoDB deployments, or optimistic claim protocols that batch work per call. None of these changes affect the design arguments of this thesis; they are operational refinements.

### 15.4 Issues identified and resolved in cross-package validation (note added in proof)

The cross-package demonstration of §15.2 — porting `research-agent` to consume `anthropic.messages.CreateMessage` from `fwh_anthropic` — surfaced three latent runtime issues that the original OSM-only evaluation had not exercised. All three were corrected; they are worth recording briefly both because they illustrate the kinds of bug the state-recovery model makes visible and because the fixes themselves form part of the current codebase.

The first was a self-recursion in the AgentPoller's `_safe_save_task` retry wrapper — the function called itself rather than the underlying `persistence.save_task`, so every transient save failure spiralled into a recursive retry loop. The bug had been latent because production MongoDB rarely returns transient errors; it surfaced when MongoDB hiccuped under the multi-runner Compose stack of §6.9 and the dashboard's log stream made the recursion visible immediately.

The second was a gap in `resume_step`, the event-driven cascade that propagates child-completion notifications up through enclosing blocks. The cascade marks the parent block as dirty when a child progresses, but it did not also re-queue *sibling* steps of the dirtied block that were parked at `FacetInitBegin` with `_StepNotReady` raised against a cross-sub-block step reference. The original OSM workflow's fan-out happened entirely inside `andThen foreach` blocks, where iteration boundaries forced the right re-queue order by accident; the research-agent's three parallel `g0 = GatherSources(...) andThen { f0 = ... }; g1 = ...; g2 = ...; synth = SynthesizeFindings(all_findings = [f0.findings, f1.findings, f2.findings])` pattern exposed the gap. The fix re-queues stuck siblings whenever a block becomes dirty, finding them by both `block_id` and `container_id` so that block-level children of a workflow root are included.

The third was an over-strict completion check in cross-block reference resolution. The `get_completed_step_by_name` helper required `step.is_complete`, which deadlocked the standard inline-andThen back-reference pattern `g0 = Gather(...) andThen { f0 = Extract(sources = g0.sources) }`: `g0` cannot reach `STATEMENT_COMPLETE` until `f0` finishes (the inline block is part of `g0`'s own lifecycle), and `f0` cannot start until `g0.sources` resolves. The fix accepts any step whose `attributes.returns` has been populated — which happens at the EventTransmit transition, well before STATEMENT_COMPLETE — preserving the §4.4 data-flow semantics without the false circularity.

Each of these three issues has a regression test in the runtime test suite, exercising the patterns that surfaced them (statement-level fan-out, foreach iteration, inline-andThen back-references). Together they advance the §14.5 evaluation claim — that the design survives crashes, hiccups, and handler bugs without losing more than one stage's work — by an additional point: the state-recovery model also makes *internal* runtime bugs diagnosable through the dashboard rather than through gdb.

### 15.5 Continuation coalescing under data-bounded fan-out (note added in proof)

A fourth note-in-proof issue surfaced from a workload the Chapter 14 evaluation had not previously run at *width*: converting every cached region's PBF to GeoJSON in a single `andThen foreach` over the cache listing — 255 parallel branches, the widest single fan-out the fleet had executed. Every hand-written workflow to that point fanned out to at most a few dozen branches, and the block-mediated advancement of §5.8 had carried them without incident. At 255 the actor model's *correctness* held but its *efficiency* did not: the runners filled with `resume_step` passes that did no productive work (logging `iterations=0`), the foreach's leaf conversions stopped being claimed, and throughput collapsed after the first few dozen completions.

The cause was the un-coalesced continuation mailbox analysed in §5.7.5. Each of the 255 child completions emitted a continue message targeting the same foreach container; the messages were deduplicated only within a single generation pass, carried distinct identifiers, and were marked complete rather than deleted after processing — so they accumulated, and each productive evaluator pass re-read the full 255-child state. The work was O(N²), and it monopolised the runners' executors. A second contributor was the stuck-step recovery sweep, which processed every actionable step of the workflow synchronously on the poll thread; on a 255-step workflow it ran longer than the poll interval and starved the claim loop that would otherwise have drained the conversions — so the recovery path, intended as a safety net, was itself holding the system in the stalled state it was meant to repair.

The fix is the two-point coalescing of §5.7.5 — suppress a continue message at generation when the block already has one pending (`get_pending_continuation_step_ids`), and delete the redundant siblings at the moment of claim (`delete_pending_continuations_for_step`) — together with bounding the recovery sweep to a fixed step count and wall-clock budget per invocation and skipping it entirely when the runner's executor is already full. With the mailbox bounded the storm vanished: `resume_step` activity fell from hundreds of passes per second to effectively none, and the conversion finalised steadily to the object store. The behaviour is covered by regression tests asserting the per-block pending-continuation bound, the claim-time sibling deletion, and the sweep's step/time cap and at-capacity skip.

The episode sharpens the §14.5 evaluation claim in a direction the OSM-only workload could not: the design survives not only crashes and handler bugs but its own *scaling* defects, and for the same reason — the state lives in the database and the pipeline is observable, so an O(N²) blow-up announces itself as a flood of visible no-op tasks rather than as an opaque hang. The deeper lesson, recorded in §5.7.5, is that an actor mailbox that is provably correct under redundancy is not thereby provably *bounded* under redundancy; where fan-in is data-bounded rather than author-bounded, the mailbox must be coalesced explicitly. It is also a reminder that the same evaluation workload, re-run at a new point on a different axis — width rather than depth or duration — remains the most reliable way to find the design's next latent edge.

### 15.6 A handler-side resource ceiling, and the value of a typed parameter (note added in proof)

The same 255-region conversion surfaced a second, quite different limit — one that belongs to the *handler*, not to Facetwork. Whole-region GeoJSON export via `osmium` holds a node-location index whose footprint grows with the region; the largest extracts (continents, large countries) either exhausted the memory of a modest host or, with a disk-backed index, thrashed it off the operating system's page cache down to a few kilobytes per second. No amount of runtime tuning addresses this: it is the memory profile of an external tool against a fixed machine, orthogonal to the coordination model this thesis argues for. The episode is worth recording *because* it is orthogonal — it marks the boundary of what the runtime is responsible for. Facetwork schedules, recovers, and observes the work; it does not, and should not, try to make a memory-bound external tool fit in less memory.

What it does do is make the *mitigation* cheap, and that is the point worth drawing out. The fix was a single typed parameter on the conversion facet — `max_pbf_mb` — that skips any region whose cached input exceeds a size threshold, returning a `skipped` result rather than attempting the export. Because facets are typed structures with declared parameters (Chapter 4), adding the gate touched only the facet signature, its handler, and a one-line thread-through in the two workflows that call it; nothing in the runtime, the claim protocol, the recovery machinery, or any other workflow changed. An operator caps a run already in flight by setting the threshold (or an environment fallback the handler honours), and the fan-out simply converts what fits and skips what does not — the skipped regions appearing as terminal `skipped` steps rather than as failures or hangs. The separation this thesis argues for — topology and coordination in the language and runtime, domain logic in the handler — is exactly what turned a host-specific resource limit into a domain-level configuration knob instead of a systemic problem. The regions too large for the host are not lost; they are a documented follow-up, convertible unchanged on a machine with more memory by raising the same parameter.

### 15.7 An upstream-availability failure, absorbed as a provider knob (note added in proof)

A third note-in-proof episode arrived from the OSM workload's first stage rather than its widest — the data acquisition that §14.1 lists as step one. The geocoder downloads its PBF extracts from Geofabrik; during a cache refresh, concurrent whole-region update runs tripped Geofabrik's rate limit and the provider banned the fleet's shared egress IP outright — TCP 443 refused from every host, while every other upstream (planet.osm.org, OpenStreetMap France, BBBike) stayed reachable. This is a failure the coordination model cannot touch: no amount of lease recovery, retry, or live redeployment conjures a data source that has closed its door to the caller's IP.

The episode first presented as a small dent in the observability claim of §14.5. A refresh against the now-unreachable provider ran *fast and without error* and wrote nothing — when the downloader cannot revalidate a region against the upstream it treats the cached copy as current and skips it, and a skip is not an error. The state-lives-in-the-database property still made the truth recoverable, but through the *absence* of a freshness change rather than through a raised failure: the real signal was that the object store's per-region modification time and the cache sidecar's source timestamp had not advanced, not that any step had gone red. The lesson is narrow but worth recording — a system whose failures normally announce themselves can still have a class of *non-event* (work correctly declined) that an operator must check for positively, by verifying progress rather than by waiting for an alarm.

The fix is the §15.6 pattern again. A single provider abstraction — an extract-provider environment switch — routes downloads to OpenStreetMap France instead, resolved entirely inside the download tool and its companion handler: the remote URL is chosen per provider, the missing upstream checksum is tolerated (integrity falls back to the locally computed SHA-256 the cache already records), and a deterministic region-name transform bridges the two providers' spelling conventions. The cache layout, the manifest, the claim protocol, the recovery machinery, and every workflow that consumes the cache are untouched; a re-fetched extract even carries the new provider's own replication header, so subsequent delta updates follow the new source without further configuration. What this does *not* do is pretend the substitution is complete: OpenStreetMap France publishes a French-centric subset, and only some 132 of the 255 cached regions have an equivalent there — the remainder are genuinely absent and a refresh skips them by name. The fallback is a partial mitigation, honestly bounded, not a drop-in replacement. But the shape of the fix is the point the thesis keeps making: an availability failure in an external dependency, wholly outside the runtime's remit, was absorbed as a typed, operator-set configuration knob in the handler layer — topology and coordination in the runtime, domain reality in the handler — rather than as a change to the system this thesis argues for.

### 15.8 From a homogeneous fleet to capability-tiered server groups (note added in proof)

A fourth episode came not from the workload's width or its upstream but from the *hardware* the fleet happened to run on. The evaluation fleet is an informal one — ordinary desktops and laptops, not provisioned servers (§15.3, [`informal-fleet.md`](../operations/informal-fleet.md)). Running several wide region fan-outs concurrently on one of the weaker hosts exhausted its container VM's disk; the local MongoDB on that box hit a storage-engine panic and crash-looped, taking the host out of the fleet until its volumes were pruned. As with §15.6 this is, at root, a provisioning limit rather than a defect in the coordination model — the machine was not built for that load — and the immediate response was operational (prune, serialize the heavy fan-outs, a disk-usage guard). But it sharpened a structural question the homogeneous-fleet assumption had left implicit: every runner server brought up the *same* set of roles, so every host, however modest, was asked to carry the resource profile of the heaviest domain it ran.

The resolution is a near-free consequence of a property the thesis already argued for. Because task routing is **capability-scoped** — a runner claims only tasks for facets whose handlers it loaded, on task lists derived from the facet namespace (§5, §13) — a heterogeneous fleet is already *safe*: a host that does not run the heavy domain simply never sees its tasks, with no risk of misrouting. The only thing missing was a way to *express* that intent centrally. A per-role `server_groups` list in the central fleet config, paired with a host group tag the per-host agent already records, supplies it: a role is started on a host only when the host's group is named in the role's list, and a role with no list runs everywhere (so a fleet that sets none behaves exactly as before). With it, the heavy domains are pinned to the capable machines in one central setting; the under-provisioned hosts run only the light ones; and nothing in the runtime, the claim protocol, or the recovery machinery changes — the fleet of §15.3 becomes explicitly **capability-tiered** rather than homogeneous. It is the same separation the whole thesis turns on, applied one level out: topology and coordination in the runtime, and now the fleet's *shape* in the config, with routing still guaranteeing that every task reaches a host that can serve it. The design write-up is [`docs/architecture/server-groups.md`](../architecture/server-groups.md); it generalizes the role-split first taken by the `ffl-runner` tier (§5, [`ffl-runner-orchestration-tier.md`](../architecture/ffl-runner-orchestration-tier.md)) from one special orchestration role to arbitrary capability tiers.

### 15.9 A late domain that instrumented two claims at once: single-box collapse and composition-by-reuse (note added in proof)

A final episode is not a failure absorbed but a construction that, built late and in a single sitting, happened to instrument two of this thesis's claims in one artifact. A new standalone domain (§6.9) — antibiotic-resistance gene spread across country, year, and species, drawn from NCBI Pathogen Detection's open per-isolate metadata — was authored, deployed, and published in one working session, and it serves as a datapoint for both the fleet's *shape* and the language's *composition* argument. Two companion papers develop each in full; this note records how one domain touched both.

For the fleet, it reads §15.3's scale ceiling from the opposite end: not how large the model grows but how small it collapses. The domain ingested 2.35 million bacterial isolates across fourteen heterogeneous public datasets — streaming each organism's metadata file, the largest 840 MB, at bounded memory — and rendered a world resistance map plus a 23,270-row gene-by-species table in eighty-five seconds on a single host, no fleet and no containers involved. It sits beside a companion campaign in which a 3,167-way `andThen foreach` — one map per US county — was serviced by seven native runner processes on one machine, every task claimed and completed with none failed, arbitrated by the very same atomic single-document claim (§5.6) that spreads work across the fleet. The property that makes the fleet disposable (no runner is special) is exactly the one that lets it fold onto a laptop: *how many* runners and *where* are deployment knobs, not architecture. The experience report [`paper-informal-fleet.md`](paper-informal-fleet.md) collects both datapoints alongside the fleet's incident catalog.

For the language, the same domain measures how much of a new pipeline is *lookup* rather than *generation*. Its genuinely new code was confined to the source-specific core — the NCBI streaming ingest, a gene-to-drug-class classifier, a geography-to-ISO join — while its scaffolding was reuse: the backend-aware storage layer and the year-slider map renderer adapted from a sibling migration domain, the fan-out workflow shape and the fetch-once shared cache taken from the county atlas, the gallery publish imported verbatim from the census domain. Two of those borrowings were *themselves this project's earlier solved requests*: request *N* (the county atlas) measurably became substrate for request *N+1*, the compounding a capability catalog is meant to produce (§6.9, [`composable-facet-library.md`](../architecture/composable-facet-library.md)). The reuse is **graded** — literal import of framework primitives, template copy-and-adapt of sibling structure, verbatim reuse of a publish tool — and honesty requires naming the grade, because a copied template is still maintained per-domain. The companion paper [`paper-llm-composition.md`](paper-llm-composition.md) develops this into the argument that, given a discoverable, effect/cost-annotated facet library, composing a workflow becomes *lookup-then-compose* rather than code generation, and it states plainly the controlled experiment the claim still needs. Neither result changes the runtime; both are the design of §4.10 and §6.9 observed one more time, from a domain the thesis had not anticipated.

### 15.10 Delivery is at-least-once, and the coordination store is one node (correction)

The abstract and §5.3 originally claimed more than the system does, and this note corrects both. Facetwork guarantees one claimant per task *at a time*. It does not guarantee that a task's work is performed once. The written contract ([`execution-semantics.md`](../reference/execution-semantics.md)) is at-least-once delivery with no fencing token. A step may therefore run twice, and handler idempotency is a requirement, not an optimisation.

The lease path of §5.5 is guarded by an ordering invariant: the lease is held above the execution timeout, so the owning runner's watchdog acts before another runner's reclaim. The real window is the dead-server reaper. A runner whose heartbeat stops for two minutes is declared dead and its tasks are re-queued. "Stopped pinging" is not "stopped running". A paused, partitioned or hibernating host keeps executing, and nothing stops its writes to the object store. `save_task_if_owned` (§5.5) protects the *task document* from the superseded executor, but not the artifacts that executor writes. The informal fleet makes this routine rather than theoretical: one county-atlas host hibernated for 7.4 hours mid-run, which from the database is indistinguishable from death.

The serverless literature shows what is missing. Durable Functions [BGJ+21], Boki [JW21] and Halfmoon [QFL+25] all make a duplicate execution harmless with two pieces. The first is a commit in the control store that succeeds only if the step is still in the state the worker read. The second is a per-step sequence number that the data store checks before accepting a write: Boki's workflow library writes only when the stored version is older than the step's log position. Halfmoon names Facetwork's case exactly, an instance the runtime presumes crashed that is still running, and proves that exactly-once needs only one side of the operations logged. Facetwork has the first piece: `save_task_if_owned` is a conditional commit, though keyed by runner rather than by attempt. It lacks the second, so the object store cannot tell the superseded execution's writes from the winner's. An attempt number stamped on every claim, required by the completion update and used in output paths, would supply it (§16.3). Halfmoon's millisecond savings do not matter at Facetwork's step granularity, and both Boki and Halfmoon assume deterministic functions, which Facetwork handlers are not; the fencing does not depend on that assumption.

A second path was found in October 2026. In 11 of 666 event tasks, all inside capped fan-outs, a second task was created for a step 15–162 ms after the first had completed, sometimes by another server. The handlers were idempotent, so the only cost was a re-run. The commit path now refuses a stale event task before writing. I could not pin down the precise stale-read sequence, because the logs were lost to container recreation; the guard closes the window without explaining it, and I record it as such.

The coordination store also deserves a plainer statement than the thesis gave it. "No coordinator" (§5.7) is true of the runners and false of the deployment. The evaluated fleet coordinates through one standalone MongoDB node: no replica set, no authentication, no TLS. Every runner is replaceable; the database is not. Measured episodes since §14 include relocating the database to another host (the subject of [`paper-moving-state.md`](paper-moving-state.md)) and a live index migration that took the fleet down because older images validated indexes at start-up. A single bad write to shared state once took the fleet from 108 runners to 23. None of this contradicts the claim protocol, which assumes a linearisable store and gets one. It does bound what "leaderless" buys: the design has no master *process* to lose, but it has a master *store*. A replicated, authenticated store is the first thing a production deployment would need, and the evaluated one has neither ([`comparison-to-production-platforms.md`](../operations/comparison-to-production-platforms.md)).

### 15.11 The cost of polling, and a per-host claimer that is not a coordinator (note added in proof)

§5.4 argued that runners do not contend: each issues its own claim and the database arbitrates. That is true of *correctness*. It was not true of *load*, and the load came from the case the argument did not examine, which is idleness. Every runner polls every list it serves, so the database answers a fixed rate of empty claims per runner whether or not there is work. With 37 idle runners the fleet issued 190 `find_one_and_update` calls per second and held 342 connections.

Two changes cut that to 2.1 per second.

- **Agent protocol v1.2** (§14.13) made polling back off when it finds nothing, which brought the rate to 9.5 per second.
- **One claimer per host.** The runners on a machine ask a local claimer process, which issues *one* merged `claim_any` for all of them and hands each task over with the ownership-gated write of §5.5.

Enabled on all eight hosts, the claimer took the idle rate from 8.8 to 4.3 per second. Moving the Java agents onto it took the rate to 2.1. The Scala, Go and TypeScript agent libraries now claim through it too, so every agent library in the repository uses the claimer. Through all of this, 16 test workflows completed across seven hosts, each task handed out by a claimer and none released.

The design question is whether this reintroduces the coordinator the thesis argued against. I think it does not, for three reasons.

- **It is per machine, not per fleet.** Two claimers race on the same atomic claim exactly as two runners did.
- **It holds nothing durable.** A claimer that dies loses only the offers it was holding open.
- **A runner can do without it.** One that cannot reach its claimer within a timeout claims directly, as before.

The protocol of §5.3 is unchanged; the claimer is a cache in front of it, not a replacement for it. It did have one measurable cost. Backing off to one query per five seconds made a claimer host lose races for generic work to hosts still polling directly, and in a mixed fleet 13 of 13 test runs went elsewhere. The imbalance disappeared once every host had a claimer.

### 15.12 Capacity is not availability (note added in proof)

§15.8 described how capability-tiered server groups keep heavy work off small hosts. Group membership turned out to be too coarse: a laptop with a 7.75 GiB container VM and a server with 13.6 GiB were both "heavy". A task may now carry a resource floor (`with Requires(memory_gb = …)`, which can reference the step's own parameters, so a floor can scale with input size). A runner advertises *measured* capacity, read from the cgroup limit the OOM killer enforces, and a dimension it cannot measure makes it decline rather than accept.

Three failures followed, and they are more instructive than the mechanism.

- **Idle runners held the capacity.** On the world low-zoom build, an Africa region's zoom build with a 13 GB floor waited 111 minutes with *zero* tasks running anywhere. Every host had the capacity; no host had it free. Idle runner processes held 1.4–5 GB each, and with about twenty per host that was the host. The unsatisfiability check compared floors against advertised capacity and reported "OK" throughout. It now reads the free memory runners publish with every heartbeat, and reports a floored task as starved after an hour.
- **A floor is checked, not reserved.** After idle runners were restarted, one host showed 15 GB free and claimed three 11–12 GB builds within seconds, because each claim saw the same free memory. The fix is a reservation: each host's claimer (§15.11) keeps a ledger and subtracts handed-out floors from what it offers next. Its first live test found a further defect. The script-task branch of `claim_any` filtered on environment alone and ignored the floor, so three 30 GB test tasks started at once on a 20 GB host. Once that was fixed, they ran one at a time, the next starting in the same five-second sample in which its predecessor finished.
- **An estimate is not a measurement.** A floor of 11 GB, from a size-only model fitted on two US states, met a Brazilian state that peaked at 15.7 GB and was OOM-killed five times in succession. Raising the floor would trade those kills for stalls like the first item's. A floor guards against catastrophic placement; it is not a scheduler, and the thesis should not be read as offering one.

The general lesson matches §15.5. Admission control that checks a quantity without reserving it is correct for one claimant and wrong for several. The check that should catch the failure must observe the same quantity the claim does, or it will report health while the system is stuck.

### 15.13 A protocol defined by one implementation is not a protocol (note added in proof)

§6.4 claimed that the Go, Java, Scala and TypeScript agents share "the same shape" as the Python runner. An audit in October 2026 found that the shape was shared and the guarantees were not. All four non-Python agent libraries claimed with a bare `{state, name, task_list}` filter. They set no `server_id` and no lease, and ignored both the retry cooldown and the resource floor. The consequences:

- A dead agent's task was recovered only by the slower stuck-task watchdog.
- A handler error was written as `failed`, which the stuck-step sweep recreated at retry count zero, so a failing handler retried without bound and never reached the dead-letter state.
- Memory floors were ignored entirely.

Nothing had caught this because nothing outside the Python implementation stated the protocol.

The fix gave the protocol a machine-readable statement: version 1.2, with shared constants and conformance cases (claims and retries) that every library must pass. At the time they passed 35 (Java), 107 (Scala), 57 (Go) and 63 (TypeScript); Python runs the same cases. The rollout found one more trap. The Java agent's image fetched its SDK in a cached build layer, so an SDK-only change rebuilt to the same tag with the old SDK. The tag now carries the SDK commit.

After the rollout, a killed agent's task was reclaimed by the reaper at 124 seconds and finished on another host, and a failing task reached the dead-letter state at its retry limit. This is the parity-gap result of [`paper-parity-gaps.md`](paper-parity-gaps.md) one level up. A test suite run against a single implementation cannot show that a second implementation keeps the same promises.

### 15.14 A bulkhead that amplified a latent liveness defect (note added in proof)

FFL gained `foreach … limit N`, a cap on how many iterations of a fan-out are in flight at once. It changes concurrency only; the elements and the result are the same. Its first use at width exposed a defect that the unbounded form had been absorbing.

Leaf steps whose tasks had completed occasionally stayed parked instead of advancing. Unbounded, this was survivable: a 3,167-county run stranded about 13% of its leaves and still finished, with none failed. Capped, it was fatal. Stranded iterations held every slot in the window, admission stopped, and the run froze at 628 of 3,167, and again at 1,368 after a rollout.

The cause was two defects that were each harmless alone. The evaluator discarded the update that records a step's request to be re-queued, and the store never persisted that flag in the first place. The one designed wake-up path therefore read a field that was always false.

After the fix, a 60-iteration run capped at six, with its runner killed mid-flight, completed with one reaper reclaim. The full 3,167-county run, capped, then completed 3,173 of 3,173 tasks unattended, across the 7.4-hour hibernation of §15.10.

The lesson generalises beyond FFL. A bulkhead converts a slow leak of capacity into a hard stop. That is the right failure mode for a resource limit, but it means introducing one is also a test of every liveness path behind it.

### 15.15 Gaps against the current agentic ecosystem (note added October 2026)

§3.5 compared Facetwork with the agent-runtime work of 2025–2026. The comparison found the core design on the side of the evidence and the interfaces behind it. Six gaps follow, each measured against the repository rather than inferred.

- **The MCP server is a generation old.** It serves over stdio only and pins the MCP SDK below version 2. It therefore has no HTTP transport, no authorization, and no MCP Task for a running workflow: a caller of `fw_catalog_run` polls by hand. It cannot be offered to a remote agent or a hosted agent runtime.
- **No telemetry export.** There is no OpenTelemetry and no metrics endpoint. The step log is detailed but visible only through the dashboard, so Facetwork runs are invisible to the observability systems an organisation already operates.
- **The control plane is unauthenticated.** §15.10 records this for the database; it applies equally to the object store and the image registry. The gap matters more once LLM-authored workflows can reach that control plane, because one injected instruction in a fetched document would then act with the whole fleet's access.
- **Agent loops are not journaled per call.** An LLM handler that runs a multi-turn tool loop does so inside one task. If the task is reclaimed, the whole loop runs again: the model calls are paid for twice and may return a different answer. This is the at-least-once window of §15.10 applied to the most expensive and least deterministic kind of handler.
- **Approval lives in the chat.** The two review gates of the authoring loop (workflow shown before it runs, handler shown before use) happen in the Claude session. If the session ends, the approval state is lost, and there is no durable record of who approved what. Comparable systems treat a human wait as a durable step.
- **The composition claim is unmeasured.** §16.3 argues that composing from a catalog beats generating code. The controlled comparison that would test it — the same requests authored with the catalog, with the library alone, and as free code — has not been run. One worked example (§15.9) is not that test.

Two smaller gaps sit beside these. Catalog search was keyword-ranked until December 2026 (the second note below). Until December 2026 nothing re-validated a stored revision when the library under it changed, which is the drift that [SKNB26] identifies; `fw util ffl-audit` performed that check for domain repositories but not for catalog revisions (the note below records what was built). And values derived from untrusted input are not tracked, so the plan is fixed but its arguments are not (§3.5). Two gaps concern the language itself (§3.2, §3.5). There is no co-location primitive, so steps that hand over local files must be merged into one handler by hand; an unpinned publish step that ran on a host with an empty output directory reported success while a tier came back 36% refreshed. Merging by hand also gives up the per-step retry and visibility that Quilt [ZA25] identifies as the open cost of merging. And `foreach` takes one list, so pairing two lists by index or key needs a handler, and a fan-out has no value that marks one element as missing.

None of these changes the design argument. All of them bear on whether a team could adopt the system as it stands.

**Status, December 2026.** Four of the gaps above (approval, catalog drift, co-location and list pairing) have since been closed, along with two items from §16.3 (the cost ledger and the attempt number). One result changed what the catalog claim means.

- *Approval.* `fw.human.Approve` is a built-in facet whose task no runner claims. It waits as an ordinary pending task, survives restarts and rollouts, and is decided from a dashboard inbox or the CLI. The decision is a conditional update on the task, so two deciders cannot both win, and a rejection is a value rather than an error.
- *Cost.* Handlers report each model call; the runtime prices it and adds it to a per-run ledger. `with Budget(usd = N)` holds a run at its limit instead of failing it: pending work is not claimed, and work already running finishes.
- *Co-location and pairing.* `with Colocate(group = …)` pins the members of a group to the scratch volume of the runner that ran its first step. `fw.list.Zip` and `fw.list.Join` pair two lists by position or key, and `foreach … partial into NAME` lets a fan-out finish with its failed iterations recorded as values.
- *The data-side fence.* Every claim increments an attempt counter, the completing write is conditional on it, and handlers can write under an attempt-specific path (§15.10).
- *Catalog drift.* A standing check recompiles every stored revision against the current library, attributes each error to the declarations a workflow actually reaches, and marks revisions stale. A stale revision is never offered for reuse and is refused by an unattended run. A second dimension, computed when read, asks whether a live runner serves every event facet the workflow reaches.

The serve dimension found a failure that compilation cannot. On its first run, 62 of 167 published workflows were unservable on the live fleet, and 32 of the 62 were OSM workflows. They compiled cleanly against facets that the domain package declared but no handler implemented. The package held 80 such declarations, none of which had ever run. The workflows were rewritten to call the source adapters that do the work, the 79 unused declarations were deleted (one more was a misnamed declaration of a served facet), and no OSM workflow is now unservable. A catalog that only checks that its revisions compile can therefore offer, as reusable, a workflow that no runner can execute. The catalog claim holds only when "valid" includes "served".

**Status, 21 December 2026.** Per-call journaling and semantic catalog matching are built, and the free arm of the composition evaluation has been run.

- *Per-call journaling.* A handler's model and tool calls, when made through the runtime's journal (`LLMHandler` does so itself), are recorded by step, position in the execution and a hash of the request. When an execution is lost — reclaimed, drained by a rollout, timed out — the re-run receives the recorded answers for the same requests at the same positions, without calling or charging for them again. A different request is a live call, so a recorded answer is never given to a question that was not asked. A handler that raises after receiving its answers discards them, Re-run From Here clears them, and two concurrent executions converge on the first recorded answer. The fleet's one paid agent loop, the AI-incident search of `fwh_airisk`, uses it. Two limits remain: a call in flight when the execution died is made again, and the work between journaled calls is redone. This is narrower than Temporal's event history, which records every activity; it is the part of §15.10's at-least-once window where a repeat costs money and may change the answer.
- *Catalog matching, measured.* A labelled set of literal, paraphrased and negative requests is scored against the catalog's reuse verdicts on a frozen snapshot. At first, 3% of paraphrased requests got the right decision, because most stored workflows had no summary and matching was by substring. Matching by words, summaries taken from the workflows' doc comments, and an optional local embedding model raised the share of paraphrases whose correct workflow ranks first to 77%. No request was ever wrongly offered a workflow for reuse; similarity alone would have done so twice, so it never decides on its own. This tests retrieval only. The controlled comparison of authoring with and without the catalog is still not run, so the composition claim of §16.3 remains unmeasured.
- *The comparison, re-checked.* During 2026 the systems of Part III and Chapter 13 added counterparts to most of Facetwork's AI-facing features. Temporal runs model calls as activities that are not repeated on replay; Camunda's AI Agent connector chooses tools inside a BPMN ad-hoc sub-process; Airflow 3.4 has LLM and agent tasks with human approval; Nextflow 26.04 adds records and static types whose errors are meant for code-generation loops. No single one of these features distinguishes Facetwork any more. What does is the combination argued in this thesis: a plan language restricted enough to validate, a catalog that re-checks its revisions, and a runtime with no coordinator. Chapters 9–13 are not rewritten; the current side-by-side, with sources, is `docs/architecture/comparison-to-workflow-engines.md`. The interface and safety gaps at the top of this section (MCP, telemetry, authentication, taint) are all still open.

## Chapter 16. Conclusion

### 16.1 What has been argued

This thesis has argued for a specific position in the distributed workflow design space:

- Workflows should be described in a **typed DSL**, not in general-purpose code and not in graphical standards. The DSL separates topology from implementation, enables compile-time topology checks, and supports domain-expert authorship.

- Work should be coordinated through **lock-free atomic operations** over a shared data store, not through a central scheduler or a broker or a replay service. This eliminates the single point of failure, reduces operational complexity, and scales proportionally with the underlying store.

- Workflow state should be **persisted as a mutable graph**, not as an immutable event log. This allows step-level recovery, drops the determinism constraint, and accommodates the non-deterministic, side-effect-heavy nature of realistic handlers.

- Fleet operations should be **live and granular**. Handlers should be registerable at runtime. Runners should be drainable and quarantinable individually. Timeouts should be composable, with per-stage budgets nested inside global ceilings. Deployments should roll without downtime.

Each of these claims has been illustrated by Facetwork's design and evaluated against the major alternative systems in the space (Temporal, Camunda, Airflow, Jenkins). The design choices reinforce rather than undercut each other: the DSL's separation of topology and implementation only matters if handlers can be changed live; the state-recovery model only scales if recovery is step-level; the step-level recovery only works if the topology graph is statically available. Facetwork arrives at a coherent point where all four are simultaneously true.

### 16.2 What has not been claimed

I have not claimed that Facetwork is better than every alternative on every workload. I have claimed that on a specific class of workload — live long-running domain workflows — Facetwork is structurally better than each of the major alternatives, for reasons I have attempted to justify rather than assert.

I have not claimed that Facetwork's lock-free protocol is novel in a deep sense. It is a straightforward application of atomic document operations, which have been available in databases for decades. The novelty, such as it is, is in the *combination* with the other design elements: the DSL, the state recovery, the live updatability, the staged timeouts.

I have not claimed that FFL is the best possible DSL. It is one reasonable point in the design space; others exist; the design choices I defended are not the only defensible ones. A proper comparative evaluation of workflow DSLs is future work.

I have not claimed exactly-once execution, although an earlier version of the abstract did. What the protocol provides is one claimant per task at a time. A task's work can run more than once, and a fleet whose hosts sleep makes that ordinary (§15.10). Nor have I claimed a highly available control plane: the runners are leaderless, but the store they coordinate through was, throughout the evaluation, a single unauthenticated node. Of the corrections in Chapter 15's later notes, these two matter most. They change what a reader should expect of a deployment, not of the design argument. Finally, I have not claimed that composing workflows from a catalog has been shown to outperform generating them; §16.3 argues it, and §15.15 records that the experiment has not been run.

### 16.3 Where the design goes next

Five directions seem most promising for further development.

**First, typed idempotence.** Adding `@idempotent` annotations to handler registrations, with compile-time and runtime checks, would eliminate one of the real costs of state-recovery semantics. The groundwork exists; the typing discipline is well-understood; the implementation is straightforward.

**Second, cross-workflow coordination.** A workflow that waits on another workflow's completion, or that blocks until a condition holds in a shared external store, is expressible today but not elegantly. A first-class `await` construct in FFL, coupled with a runtime signal mechanism, would clean this up.

**Third, federated fleets.** The current design assumes one fleet per MongoDB instance. Supporting federation — where multiple fleets share workload boundaries but coordinate through fleet-boundary primitives — would extend Facetwork's applicability to multi-site deployments without compromising the lock-free local claim protocol.

**Fourth, AI authorship and sealed skills.** The thesis frames FFL authorship as a collaboration between domain programmers and service-provider programmers. In practice, during the development of Facetwork, an AI agent produced most of both layers under human direction. The implications are substantial and deserve explicit treatment.

The argument is not the popular one that workflow systems are "deterministic and therefore safe for non-deterministic AI." Facetwork is not deterministic in any of the strong senses the term usually carries (deterministic replay, end-to-end reproducibility); it is deterministic only in its *topology* and *orchestration*. What workflows actually offer agentic systems is **procedural consistency with leaf-level variability**: the same DAG, the same typed interfaces, the same recovery semantics, regardless of which LLM backs each facet. Handlers remain non-deterministic at their leaves; the scaffold around them is reproducible.

If AI agents become the primary authors, the operational shape shifts. The human's role becomes directing intent, reviewing generated artifacts, and curating a library of approved ones. A generated workflow becomes a **sealed skill** — FFL source plus pinned handler registrations plus a contract plus provenance metadata (model, prompt, reviewer, tests) plus a content-addressable identifier plus a signature. Sealed skills are immutable, discoverable, and composable; they form a registry that AI agents query before regenerating. The operational cycle is **AI generates, human reviews, skill seals, fleet executes**.

During the development of Facetwork this stopped being hypothetical: it now ships a **workflow catalog** that realizes the core of this shape — workflows authored, stored, and run without a file, as immutable content-hashed revisions gated `draft → published` by a human reviewer, with shared libraries pinned by revision and discovery before regeneration. A revision carries the sealed-skill provenance directly, including an authoring **summary** that records the request the workflow was generated from and how it addresses it — so the artifact can be *understood*, not merely audited, which is the precondition for a reviewer meaningfully approving AI-generated FFL. The catalog is the substrate to which the refinements below attach. Several of those refinements have since been built on it: a deliberately-designed **composable primitive library** (the `fwh_osm` facets restructured into orthogonal, path-chaining layers) with a **capability index** (`fw_capabilities`) that realizes the skill-discovery-by-contract protocol at the facet level; **reuse-first matching** (`fw_catalog_match`) that finds an existing workflow by recorded intent before regenerating; and a first form of **effect/cost annotations** (`with Effect`/`Cost` mixins surfaced through that index, populated across all 247 osm facets; by October 2026, 610 of the 1,226 facets in the capability index declared an effect, so adoption is about half). The companion `ai-authorship.md` (§7.1) records these in detail.

The design changes that follow are additive rather than relaxing. Effect annotations (`@pure`, `@idempotent`, `@llm`, `@external-side-effect`) on every facet. Refinement types and sum types to tighten return contracts. Pre- and post-conditions verifiable at compile time. Schema inference from examples to stop AI hallucination of shapes. Two-phase generation (typed stubs first, implementations second). Structured docstring annotations (`@purpose`, `@failure-modes`) cross-checked against the code. A content-addressable skill registry with a discovery protocol. Regeneration rendered as semantic diffs for human review. Auto-generated property-based tests as a precondition of sealing. Confidence markers on generated output. Counterfactual replay (re-running a workflow with different LLMs behind a chosen step). Removal of the `script python` escape hatch and of any remaining un-checkable surface.

Two tempting directions must be resisted. The first is making FFL unreadable to humans on the grounds that AI reads and writes it — the machine-readable form is authoritative, and giving up human inspectability forfeits audit, debugging, and ontological portability for a benefit (AI-optimised syntax) whose absence costs essentially nothing. The second is relaxing FFL's restrictions on the grounds that AI can handle more complex grammars — the smallness of FFL serves the *compiler and tooling*, not the author, and the research literature on synthesis-friendly languages consistently argues for *more* constraint, not less, when the author is a program synthesiser. Both temptations mistake what FFL's simplicity is for.

The extended treatment — with concrete feature proposals, detailed arguments against the tempting wrong turns, and a full discussion of the implications for the handler model — appears in the companion document [`ai-authorship.md`](ai-authorship.md) alongside this thesis. That document is the authoritative record of the AI-authorship design direction; this subsection is its summary.

**Fifth, the interfaces the agent ecosystem has standardised on.** §15.15 lists the gaps. The research note behind §3.5 ranks the work that would close them by the risk of leaving each open, and the order is worth recording briefly:

1. An MCP server on the current specification, served over HTTP with authorization, with a workflow run exposed as an MCP Task whose identifier is the run's identifier.
2. *(Built December 2026; §15.15.)* Human approval as a durable runtime step: a built-in facet that parks like a delegated step (§2.6) and is answered from a dashboard inbox or through MCP, so that the review gates become catalog states rather than chat turns.
3. *(Built December 2026; §15.15.)* Per-call journaling inside LLM and agent handlers, keyed by step and turn, so a reclaimed task replays recorded calls instead of paying for them again.
4. OpenTelemetry export using the GenAI conventions, with trace context carried in task documents so a span survives a hop between hosts, and a metrics endpoint alongside it.
5. An authenticated control plane, followed by policy that turns declared effect classes into enforcement: a workflow written or changed by an LLM may not invoke a mutating external facet without an approval step.
6. Taint labels on values from untrusted sources, propagated through references, so that a tainted value cannot reach a mutating facet's sensitive parameters unapproved.
7. A composition evaluation harness that runs the controlled comparison §15.15 says is missing, and keeps it as a regression suite. *(December 2026: the retrieval half is built and measured; the authoring comparison is not.)*
8. Drift re-validation of stored catalog revisions *(built December 2026, with a serve check; §15.15)*, and semantic rather than keyword matching *(built December 2026)*.
9. A per-run cost ledger and budget *(built December 2026)*, with model choice declared on the facet.

The first five are interface and safety work rather than design changes; items 6 and 7 are where the design argument is tested. Of the nine, the evaluation harness matters most to this thesis, because without it the composition claim in this section remains advocacy.

Three language additions follow from the workflow-language work of §3.2 and §3.5: a co-location group, so steps that share local files run as one task on one host; `foreach` forms that pair two lists by index or by key, with an explicit value for an element that failed; and next-facet suggestions in the language server, ranked from the domain repositories and the catalog and filtered by type compatibility. A fourth addition belongs to the runtime rather than the language: an attempt number on every claim, required by the completion update and used in output paths, which is the data-side fence that Durable Functions, Boki and Halfmoon pair with a conditional commit (§15.10). With it, idempotency becomes partly a property of the platform rather than wholly an obligation on each handler author, which is also the first step toward the typed idempotence above. *(December 2026: the co-location group, both pairing forms and the attempt number have been built; next-facet suggestions have not.)*

Each of the five directions is an evolution within the thesis's design position, not a departure from it. Each preserves the DSL, the lock-free coordination, the state-recovery model, and the live updatability. Each extends the applicability of the whole.

### 16.4 Closing

The point of a PhD thesis is not to announce that its author has had the last word. It is to argue a defensible position clearly enough that subsequent work can either build on it or refute it. I have attempted the former. Whether I have succeeded is, in the nature of these things, for the reader to decide.

I close with a concrete claim. A team charged with building a new distributed workflow system today, for a workload that matches the live long-running domain workflow profile, should:

1. Write a typed DSL for its workflows. Resist the temptation to reach for a general-purpose language. The cost of the DSL is paid once; the cost of unbounded code-as-workflow is paid forever.
2. Coordinate work through atomic operations on a shared store. Resist the temptation to introduce a coordinator. Most of the alleged benefits of a coordinator are replicable through careful atomic-store design; most of the costs are structural.
3. Persist state, not history. Resist the temptation to adopt replay-based recovery. For workloads with long, side-effectful stages, state recovery is simpler, faster, and more ergonomic.
4. Treat fleet operations as first-class. Build drain, quarantine, and rolling-deploy primitives from day one. The alternative is to grow them reluctantly under production pressure.

Facetwork is one expression of these principles. I hope this thesis has made the case that they are general.

---

## References

[A2A] Linux Foundation. A2A protocol surpasses 150 organizations, lands in major cloud platforms, and sees enterprise production use in first year. Press release, 2026. https://www.linuxfoundation.org/press/a2a-protocol-surpasses-150-organizations-lands-in-major-cloud-platforms-and-sees-enterprise-production-use-in-first-year

[AFlow25] AFlow: Automating agentic workflow generation. *ICLR*, 2025. arXiv:2410.10762.

[Agh86] Agha, G. *Actors: A Model of Concurrent Computation in Distributed Systems*. MIT Press, 1986.

[And82] Andrews, G.R. Distributed programming languages. *Proceedings of the ACM '82 Conference*, 1982, 113–117. doi:10.1145/800174.809772.

[Ant25] Anthropic. How we built our multi-agent research system. Engineering blog, 13 June 2025. https://www.anthropic.com/engineering/multi-agent-research-system

[Arg] Argo Workflows. https://argoproj.github.io/workflows/

[Arm03] Armstrong, J. *Making reliable distributed systems in the presence of software errors*. PhD thesis, Royal Institute of Technology, Stockholm, 2003.

[AWM24] Agent Workflow Memory. arXiv:2409.07429, 2024.

[BGJ+21] Burckhardt, S., Gillum, C., Justo, D., Kallas, K., McMahon, C., Meiklejohn, C.S. Durable functions: Semantics for stateful serverless. *Proceedings of the ACM on Programming Languages* 5(OOPSLA), Article 133, 2021. doi:10.1145/3485510.

[Bur06] Burrows, M. The Chubby lock service for loosely-coupled distributed systems. *OSDI*, 2006.

[Cad] Cadence Workflow. https://cadenceworkflow.io/

[CaMeL25] Defeating prompt injections by design. arXiv:2503.18813, 2025.

[CCH+10] Chambers, C., Raniwala, A., Perry, F., Adams, S., Henry, R., Bradshaw, R., Weizenbaum, N. FlumeJava: Easy, efficient data-parallel pipelines. *PLDI*, 2010.

[CL11] Cohen-Boulakia, S., Leser, U. Search, adapt, and reuse: The future of scientific workflows. *SIGMOD Record* 40(2), 2011, 6–16. doi:10.1145/2034863.2034865.

[CMM+26] Catarino, A., Mamede, C., Melo, R., Abreu, R. TraceCaps: Inline provenance and risk enforcement for agentic software engineering. *ICSE New Ideas and Emerging Results (ICSE-NIER)*, 2026, 166–170. doi:10.1145/3786582.3786832.

[CWL20] Crusoe, M.R. et al. Methods included: Standardizing computational reuse and portability with the Common Workflow Language. *Communications of the ACM*, 65(6), 2022.

[DBOS] DBOS plugin for Google ADK. https://adk.dev/integrations/dbos/ ; Pydantic AI and DBOS, https://pydantic.dev/articles/pydantic-ai-dbos.md (vendor documentation).

[DLS88] Dwork, C., Lynch, N., Stockmeyer, L. Consensus in the presence of partial synchrony. *Journal of the ACM*, 35(2), 1988.

[DLW+26] Dougherty, I., Lambert, N., Wang, J., Xu, E., Achermann, R., Fedorova, A. Agentic workflows are serverless applications, so deploy them that way! *ACM SIGOPS Operating Systems Review* 60(1), 2026, 30–40. doi:10.1145/3830422.3830426.

[DP25] Design patterns for securing LLM agents against prompt injections. arXiv:2506.08837, 2025.

[DTP+17] Di Tommaso, P., Chatzou, M., Floden, E., Barja, P., Palumbo, E., Notredame, C. Nextflow enables reproducible computational workflows. *Nature Biotechnology*, 35(4), 2017.

[EW26] Esmailoghli, M., Weidlich, M. FlowPilot: A suggestion system for designing scientific workflows. *Proceedings of the ACM on Management of Data* (SIGMOD), 4(1), Article 39, 2026. doi:10.1145/3786653.

[FLP85] Fischer, M., Lynch, N., Paterson, M. Impossibility of distributed consensus with one faulty process. *Journal of the ACM*, 32(2), 1985.

[GC89] Gray, C., Cheriton, D. Leases: An efficient fault-tolerant mechanism for distributed file cache consistency. *SOSP*, 1989.

[GKR+19] Goldstein, J., Abdelhamid, A., Barnett, M., Burckhardt, S., Chandramouli, B., Gehrke, J., Hunter, R. A.M.B.R.O.S.I.A: Providing performant virtual resiliency for distributed applications. *VLDB*, 2020.

[GSR+15] Gog, I., Schwarzkopf, M., Grosvenor, M., Pietzuch, P., Hand, S. Musketeer: all for one, one for all in data processing systems. *EuroSys*, 2015.

[Hew73] Hewitt, C., Bishop, P., Steiger, R. A universal modular ACTOR formalism for artificial intelligence. *IJCAI*, 1973.

[HKJR10] Hunt, P., Konar, M., Junqueira, F.P., Reed, B. ZooKeeper: Wait-free coordination for internet-scale systems. *USENIX ATC*, 2010.

[IBY+07] Isard, M., Budiu, M., Yu, Y., Birrell, A., Fetterly, D. Dryad: Distributed data-parallel programs from sequential building blocks. *EuroSys*, 2007.

[JW21] Jia, Z., Witchel, E. Boki: Stateful serverless computing with shared logs. *SOSP*, 2021, 691–707. doi:10.1145/3477132.3483541.

[KR12] Köster, J., Rahmann, S. Snakemake — a scalable bioinformatics workflow engine. *Bioinformatics*, 28(19), 2012.

[Kub] Kubernetes Jobs. https://kubernetes.io/docs/concepts/workloads/controllers/job/

[L2L26] Log-To-Leak: Prompt injection … via the Model Context Protocol. ACM workshop on agent security, 2026. doi:10.1145/3847320.3847399; arXiv:2610.36108.

[Lam98] Lamport, L. The part-time parliament. *ACM Transactions on Computer Systems*, 16(2), 1998.

[LG25] LangChain. LangGraph 1.0 changelog announcement, 2025. https://changelog.langchain.com/announcements/ann_lxOZRCoFw2Qn9

[LLZ+26] Lin, Z., Liao, J., Zhou, Z., Xu, H., Xu, F., Chen, X., Guo, D. AdaFuse: Adaptive function fusion for dynamic serverless workflows. *ACM Transactions on Architecture and Code Optimization*, 2026. doi:10.1145/3859287.

[LS83] Liskov, B., Scheifler, R. Guardians and actions: Linguistic support for robust, distributed programs. *ACM Transactions on Programming Languages and Systems* 5(3), 1983, 381–404. doi:10.1145/2166.357215.

[MAST25] Cemri, M. et al. Why do multi-agent LLM systems fail? *NeurIPS Datasets and Benchmarks*, 2025. arXiv:2503.13657.

[MCP26] Model Context Protocol. Specification release 2026-07-28. https://blog.modelcontextprotocol.io/posts/2026-07-28/

[MCPT] Model Context Protocol. Specification 2025-11-25: Tasks. https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/tasks

[MIG+09] Montagnat, J., Isnard, B., Glatard, T., Maheshwari, K., Blay-Fornarino, M. A data-driven workflow language for grids based on array programming principles. *Proceedings of the 4th Workshop on Workflows in Support of Large-Scale Science (WORKS)*, 2009. doi:10.1145/1645164.1645171.

[OMG11] Object Management Group. Business Process Model and Notation (BPMN), Version 2.0. Specification, 2011.

[OO14] Ongaro, D., Ousterhout, J. In search of an understandable consensus algorithm. *USENIX ATC*, 2014.

[ORS+08] Olston, C., Reed, B., Srivastava, U., Kumar, R., Tomkins, A. Pig Latin: A not-so-foreign language for data processing. *SIGMOD*, 2008.

[Per17] Perham, M. Sidekiq: Simple, efficient background jobs for Ruby. https://sidekiq.org/

[PROVA25] PROV-AGENT: Unified provenance for … agentic workflows. arXiv:2508.02866, 2025.

[QFL+25] Qi, S., Feng, H., Liu, X., Jin, X. Efficient fault tolerance for stateful serverless computing with asymmetric logging. *ACM Transactions on Computer Systems* 43(1–2), Article 3, 2025. doi:10.1145/3725985.

[RGU+26] Ristov, S., Gritsch, P., Unterhofer, F., Breu, R. Evaluating large language models for automated serverless workflow generation. *DEBS*, 2026, 5–10. doi:10.1145/3809481.3816480.

[SKNB26] SKILL.nb: Selective formalization and gated execution for durable agent workflows. arXiv:2606.08049, 2026.

[Sol21] Solem, A. Celery distributed task queue. https://docs.celeryq.dev/

[Tem] Temporal Workflow. https://temporal.io/

[TemOAI] Temporal Technologies. Announcing the OpenAI Agents SDK integration. Blog, 2025 (preview); generally available for Python March 2026. https://temporal.io/blog/announcing-openai-agents-sdk-integration

[TM26] It's not the language model, it's the tool. arXiv:2605.13245, 2026.

[VG26] Autonomous research agents: … the verification gap. Survey, arXiv:2608.05179, 2026.

[YH20] Yan, C., He, Y. Auto-Suggest: Learning-to-recommend data preparation steps using data science notebooks. *SIGMOD*, 2020, 1539–1554. doi:10.1145/3318464.3389738.

[ZA25] Zhang, Y., Angel, S. Quilt: Resource-aware merging of serverless workflows. *SOSP*, 2025, 907–927. doi:10.1145/3731569.3764830.

[ZJ26] Zhou, J., Jia, T. Introducing safe LLM-agent execution via typed tool mediation and world-effect evaluation. *ASE*, 2026, 3567–3571. doi:10.1145/3832783.3834637.

---

*End of dissertation.*
