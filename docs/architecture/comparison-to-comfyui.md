# Facetwork and ComfyUI compared

ComfyUI and Facetwork both run **graphs of typed nodes whose code is Python**,
and both take a graph as JSON, queue it, and execute it. That resemblance is
real, but they are built for opposite ends of the same job. ComfyUI is a
**workbench**: one process holding models on one GPU, with a canvas you edit
while you watch. Facetwork is an **orchestrator**: many processes on many
machines, coordinating through a database, with a recipe written as text that
is meant to run unattended, survive failures, and say afterwards how its output
was made.

This note compares their architecture, says what each is used for, answers
whether Facetwork could do what ComfyUI does, and names where each one is
clearly the better tool. The short answers:

- **Facetwork can call ComfyUI, and should.** [examples/picture-to-video](../../examples/picture-to-video/README.md)
  does exactly this: ComfyUI makes the clips, Facetwork runs the recipe around
  them (several takes, failures set aside, a person picking one, provenance).
- **Facetwork could be made to do what ComfyUI does only at the coarse level**
  (a step per model stage), and would do it worse than ComfyUI at the fine
  level (a step per sampler, VAE decode, …). The reasons are structural, not
  missing features.

ComfyUI details below are from its public source and documentation as of 2026;
check them against the version you run. Facetwork details are from this repo.

## 1. What each is for

| | ComfyUI | Facetwork |
|---|---|---|
| Typical user | an artist or researcher building an image/video generation pipeline by hand | someone running a data or compute pipeline repeatedly, often for days, across machines |
| Typical session | open the canvas, change a prompt or a node, press Queue, look, repeat | write the recipe once, submit runs with different inputs, look at results later |
| Unit of work | one generation: seconds to minutes on a GPU | a step: seconds to hours on any machine; a run: minutes to weeks |
| Main domain | diffusion models: images, video, audio, 3D | general: geospatial, genomics, astronomy, LLM calls, anything with a handler |
| What "done" means | a picture on screen you like | an output on disk or in an object store, with a record of how it was made |

## 2. Architecture side by side

| Aspect | ComfyUI | Facetwork |
|---|---|---|
| **Graph definition** | drawn on a canvas; saved as UI JSON, and as "API format" JSON (flat node list with literal input values) for submission | written as text in FFL; compiled and validated to JSON before anything runs |
| **Node / step** | a Python class: `INPUT_TYPES`, `RETURN_TYPES`, `FUNCTION` | an `event facet` declared in FFL (typed params and returns) plus a Python handler (or Java, Go, Scala, TypeScript through the agent protocol) |
| **Types** | socket types such as `MODEL`, `CLIP`, `LATENT`, `IMAGE`, `CONDITIONING`: live objects, mostly GPU tensors | `String`, `Int`, `Json`, schemas: values that can be stored in a database. Big data goes as a **path or URI** to a file |
| **What flows between nodes** | in-memory objects, passed by reference inside one process | serialised values in MongoDB; files through local disk or an object store (S3/MinIO/HDFS) |
| **Executor** | one process. A prompt queue; one prompt executes at a time; nodes run in dependency order from the output nodes back | no central executor. Any runner on any host claims a ready step from MongoDB with an atomic update, runs it, writes the result; the next steps become ready |
| **Caching** | node outputs cached in memory and reused when a node's inputs have not changed, so changing a seed re-runs the sampler but not the model load | no general step memoisation. Reuse is per handler (picture-to-video keys each take by a hash of its inputs; `fw.http.Fetch` reuses a download only when provably current) |
| **Model / VRAM management** | central: models are loaded, moved between VRAM and RAM, and offloaded by the core, with low-VRAM modes | none built in. A handler loads what it needs; a long-lived runner process can keep a model loaded between steps, but nothing shares or evicts across handlers |
| **Control flow** | a DAG. Lazy inputs and node expansion (2024) let custom nodes build conditionals and loops; subgraphs group nodes | in the language: `foreach` (with `limit` for concurrency and `partial into` for tolerated failures), `andThen when` branches, `catch`, composed facets, `after` for invisible dependencies |
| **Concurrency** | one prompt at a time per server; more GPUs means more server processes, distributed by add-ons or hosted services | as many runners as you start, on as many hosts; work routed by facet name, environment, and resource floors (memory, CPUs, scratch disk) |
| **Durability** | the queue lives in memory; a restart loses queued and running prompts | every run, step and task is a database document; a runner dying mid-step is detected and the step re-run elsewhere; a run waiting for a person survives restarts |
| **Failure handling** | a node error stops that prompt; you fix it and queue again | retries with backoff, dead letters, `partial into` to finish a fan-out with gaps, and recovery actions (retry, re-run from a step) on a finished run |
| **Human in the loop** | the person is always in the loop: they watch the canvas | `fw.human.Approve`: a run pauses durably (days if needed) until someone decides on the dashboard or the CLI |
| **Provenance** | the graph is embedded in each saved PNG, so dragging the image back reloads the exact graph. Strong, image-centred | `.meta.json` sidecars per artifact and `fw.provenance.Manifest` per run: inputs, software versions, per-output SHA-256, and whether stand-ins were used |
| **API** | HTTP + WebSocket: `/prompt`, `/history`, `/view`, `/upload/image`, `/interrupt`, progress events | CLI (`fw ffl run`), dashboard, MCP tools for LLM agents, and a workflow catalog with versions |
| **UI** | the canvas *is* the product: edit, run and see results in one place | a dashboard that shows runs and their live step graph, but does not edit them. FFL is edited as text, with a language server for diagnostics and completion |
| **Extensions** | custom nodes: a very large ecosystem, installed with ComfyUI-Manager or the registry. Custom nodes run arbitrary Python in the server process, and malicious ones have been published | domain packages (`fwh_*` repos) and examples; also arbitrary Python, but installed deliberately, and `script {}` blocks run in a restricted subprocess |
| **Scale it is built for** | one workstation or one cloud GPU per server | one laptop up to a fleet of mixed machines (this project runs on several), with fan-outs of thousands of steps |

### The similarities that matter

- **Graph and node code are separate.** In both, the graph says what connects
  to what; the node code says how. ComfyUI's API-format JSON and Facetwork's
  compiled FFL play the same role: a graph a machine can submit.
- **Nodes declare typed inputs and outputs**, and both check connections
  against them (ComfyUI when wiring on the canvas, Facetwork at compile time).
- **Both run in dependency order** and could run independent branches in
  parallel; Facetwork does, ComfyUI mostly runs one prompt's nodes in sequence.
- **Both have a queue and an execution view.** ComfyUI's queue and node
  highlighting, Facetwork's runs page and step graph.
- **Both grow by extension packages** rather than by changing the core.

### The difference everything else follows from

ComfyUI passes **live GPU tensors in memory** between nodes in **one
process**. Facetwork passes **stored values and file paths** between steps
that may run in **different processes on different machines**. That one choice
explains most of the table:

- ComfyUI's in-memory cache and VRAM management are possible because
  everything is in one process. They are also why it cannot survive a crash or
  spread one graph over machines.
- Facetwork's durability, retries, distribution and provenance are possible
  because every hand-off is written down. They are also why each step costs
  about 2.6 s of overhead here, and why a tensor would have to be written to
  disk to move to the next step.

## 3. Could Facetwork do what ComfyUI does?

There are three ways it could, from most to least sensible.

### a. Delegate: Facetwork calls ComfyUI (recommended, and built)

The ComfyUI graph becomes **one step**. Facetwork uploads the input, submits
the API-format JSON with that step's values filled in, waits (heartbeating so
it is not judged dead), downloads the result, and removes the prompt from
ComfyUI's queue if the run is cancelled. This is the
[external-engine delegation](external-engine-delegation.md) pattern, the same
one used for Ray and Snakemake.

Each tool does what it is good at: ComfyUI keeps the models warm and runs the
diffusion graph; Facetwork runs the parts around it that ComfyUI does not do:

- the LLM steps before it (describe the picture, write the prompt),
- several takes queued with a GPU-sized concurrency limit,
- a failed take (out of memory) set aside rather than ending the batch,
- a durable wait for a person to pick, overnight if needed,
- finishing only the chosen take, and reusing takes already made,
- a manifest recording which model, seed and prompt made the final video.

The price: the ComfyUI graph is opaque to Facetwork (one step, not many), and
you maintain placeholders in an exported JSON file.

### b. Coarse steps: one facet per model stage (feasible)

Write facets such as `TextToImage`, `ImageToVideo`, `Upscale`,
`Interpolate`, each a handler calling a library (diffusers, for example)
and writing a file. This works, and gains Facetwork's routing: an
`ImageToVideo` step can be sent only to hosts with enough memory, and
different stages can run on different machines.

What it needs that Facetwork does not provide today:

- **A GPU resource dimension.** Resource floors cover memory, CPUs and scratch
  disk; a VRAM floor would follow the same pattern but does not exist yet.
- **A warm-model cache in the handler.** The runner process is long-lived, so a
  module-level cache can keep a model loaded between steps; it must be written
  per handler, and two runners on one GPU would each load their own copy.
- **Acceptance of the overhead.** Each stage's output is written to disk and
  read back by the next. For a stage that takes a minute on a GPU, this is
  noise; for a stage that takes 50 ms, it dominates.

### c. Fine steps: one facet per ComfyUI node (not a good fit)

Mirroring ComfyUI node for node (`LoadCheckpoint`, `CLIPTextEncode`,
`KSampler`, `VAEDecode` as separate steps) runs into the structural
difference directly:

- a `MODEL` or `LATENT` is a GPU object, and would have to be
  serialised to storage between steps; models are gigabytes;
- per-step overhead of seconds against nodes that take milliseconds;
- no in-memory cache keyed on inputs, so changing a seed would re-run the model
  load;
- no canvas: you would edit FFL text and re-submit, where ComfyUI shows the
  change at once.

Building those (shared GPU process, in-memory object passing, input-keyed
caching, an editor) would mean building ComfyUI inside Facetwork. The
delegation in (a) gets the benefit without that.

## 4. Where each one excels

### ComfyUI is clearly better at

- **Exploring.** Change a node, press Queue, see the result in seconds, with
  only the changed part re-run. Finding a recipe is trial and error, and this
  loop is what trial and error needs. Facetwork does not help with this part.
- **GPU efficiency on one machine.** Models stay loaded, move between VRAM
  and RAM as needed, and are shared by every node.
- **The generative-media ecosystem.** New models usually get ComfyUI nodes
  within days; Facetwork has none of these and would wrap them.
- **Showing how an image was made, to an artist.** The graph travels inside
  the PNG and reopens on the canvas.

### Facetwork is clearly better at

- **Running a recipe unattended, many times.** The recipe takes the picture
  as a parameter; a batch of a hundred pictures is a `foreach`.
- **Surviving failure.** A crashed runner, a rebooted machine, a GPU
  out-of-memory error on one take: the run continues, retries, or finishes with
  a recorded gap, instead of losing the queue.
- **Waiting for people.** An approval that waits a weekend costs nothing and
  survives restarts.
- **Mixing work that is not diffusion.** LLM calls, file fetching, data
  processing, publishing: all steps in one recipe, on whichever machine suits
  each.
- **Spreading work over machines** with routing by capability, without a
  hosted service.
- **Provenance beyond the image**: inputs with checksums, software versions,
  whether a stand-in was used, for the whole run rather than one picture.

### Neither does well

- **Sharing one GPU between both.** If ComfyUI and a Facetwork handler both
  load models on the same GPU, nothing arbitrates between them; keep model work
  in ComfyUI.
- **Long video as one graph.** Both treat a clip as the unit; stitching scenes
  into a longer piece is ordinary orchestration that Facetwork can do with
  ffmpeg steps, but neither has an editor for it.

## 5. Recommendation

Use ComfyUI to **find** the recipe, and Facetwork to **run** it. Export the
working graph in API format, add the placeholders, and let a Facetwork
workflow call it as one step among the others. That keeps ComfyUI's strengths
(warm models, the node ecosystem, the canvas for the next experiment) and adds
Facetwork's (repetition, failure handling, people in the loop, provenance)
around it. [examples/picture-to-video/SETUP.md](../../examples/picture-to-video/SETUP.md)
walks through exactly that setup.
