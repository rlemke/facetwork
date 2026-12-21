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

ComfyUI details are from its public source and documentation, checked against
ComfyUI 0.48.0 (2026-12-14, repository now `Comfy-Org/ComfyUI`); check them
against the version you run. Facetwork details are from this repo. How ComfyUI
works inside, which parts are AI, and how to install it are in the
[addendum](#addendum-how-comfyui-works-inside).

*For Facetwork against workflow engines (Temporal, Camunda, Airflow, Dagster, Prefect,
Snakemake, Nextflow), see [comparison-to-workflow-engines.md](comparison-to-workflow-engines.md).*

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
| **Control flow** | a DAG at heart. Lazy inputs and node expansion (2024) made conditionals and loops possible; core now ships switch / and / or / not nodes and a loop node that unrolls its body into copies of the graph; subgraphs group nodes | in the language: `foreach` (with `limit` for concurrency and `partial into` for tolerated failures), `andThen when` branches, `catch`, composed facets, `after` for invisible dependencies |
| **Concurrency** | one prompt at a time per server (an in-memory priority queue). Several GPUs in one machine can share one sampling run (core's *MultiGPU CFG Split* node); more machines means more servers, distributed by add-ons or Comfy's hosted products | as many runners as you start, on as many hosts; work routed by facet name, environment, and resource floors (memory, CPUs, scratch disk) |
| **Durability** | the queue is a Python list in the server process (`PromptQueue` in `execution.py`); a restart loses queued and running prompts. Its SQLite database holds assets and settings, not the queue | every run, step and task is a database document; a runner dying mid-step is detected and the step re-run elsewhere; a run waiting for a person survives restarts |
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

## Addendum: how ComfyUI works inside

Checked against ComfyUI 0.48.0 on 2026-12-14: its `requirements.txt` and
source tree, and a copy installed on an Apple Silicon Mac (section A6), whose
`/object_info` endpoint listed every node type it offers.

### A1. The pieces

| Piece | What it is |
|---|---|
| **Server** | a Python web server (aiohttp). Serves the page, takes graphs on `POST /prompt`, reports progress over a WebSocket, serves results on `/view` |
| **Frontend** | a separate package (`comfyui-frontend-package`): the canvas in the browser. It only edits the graph and shows results; nothing runs in the browser |
| **Queue and executor** | `execution.py`: a priority queue of submitted graphs, one run at a time. It works out which nodes the outputs need, skips those whose inputs did not change since last time (results are kept in RAM, evicted under memory pressure), and runs the rest in order |
| **Model management** | `comfy/model_management.py` plus Comfy's own `comfy-aimdo` ("AI Model Dynamic Offloader"): decides which model weights sit in GPU memory, streams the rest from RAM, offloads what is not needed. This is how it runs large models on small GPUs |
| **Model code** | `comfy/ldm/`: ComfyUI's own implementations of about 55 model architectures (Flux, Wan, HunyuanVideo, LTX, Qwen-Image, SD3, SAM 3, …), plus `comfy/text_encoders/` for the text encoders. The **architectures** are code in the repo; the **weights** are not |
| **Samplers** | `comfy/k_diffusion/` and `comfy/samplers.py`: the numerical solvers that turn noise into a picture step by step |
| **Node library** | `nodes.py` and `comfy_extras/`: each node a Python class. 1,130 node types in this install, of which 415 are *partner nodes* that call hosted models over the internet |
| **Model files** | nothing is bundled. You download weights (`.safetensors` files, from a few hundred MB to tens of GB) into `models/`, one folder per kind: `checkpoints`, `diffusion_models`, `text_encoders`, `vae`, `loras`, `controlnet`, `clip_vision`, `upscale_models`, `frame_interpolation`, `background_removal`, … |

### A2. Which parts are ordinary libraries and which are AI

The useful split is three ways, not two: ordinary software, machine-learning
**plumbing** (code that runs models but is not a model), and the **models**
themselves (trained weights).

**Ordinary libraries** (from `requirements.txt`; nothing here is AI):

| Library | Used for |
|---|---|
| aiohttp, yarl, requests | the web server and API; downloads |
| Pillow, numpy, scipy | loading and saving images, array maths |
| av (PyAV, which wraps FFmpeg) | reading and writing video and audio |
| SQLAlchemy, alembic | a local database of assets and settings |
| pyyaml, pydantic, psutil, tqdm, filelock, blake3 | configuration, validation, memory checks, progress bars, locking, hashing |
| simpleeval | the math-expression node |
| PyOpenGL, comfy-angle | GLSL shader nodes and 3D rendering |

**Machine-learning plumbing** (needed to run models, but trained on nothing):

| Library | Used for |
|---|---|
| torch, torchvision | tensors and GPU execution: CUDA on NVIDIA, MPS on Apple Silicon, ROCm on AMD |
| safetensors | the file format the weights come in |
| einops | reshaping tensors inside the model code |
| transformers, tokenizers, sentencepiece | tokenisers (text to token ids) and some text-encoder code |
| torchsde | the stochastic ("SDE") samplers |
| kornia | classical image operations on the GPU (the Canny edge node is kornia, not a model) |
| spandrel | recognises and loads upscaler architectures (ESRGAN and relatives) from a weights file |
| comfy-kitchen | Comfy's fast GPU kernels |

**The AI** is the weights you put in `models/`, run through ComfyUI's own
architecture code. A typical generation uses three or four separate models:

| Model | What it does | Examples |
|---|---|---|
| **Text encoder** | turns the prompt into numbers the image model understands | CLIP-L and CLIP-G (SD1.5, SDXL), T5-XXL (Flux.1, SD3.5), UMT5 (Wan), small LLMs used as encoders (Qwen, Llama, Gemma in newer models) |
| **Diffusion model** | the big one: starting from noise, predicts at each step how to make it look more like the prompt. A U-Net in older models, a transformer (DiT) in current ones | SD1.5, SDXL, Flux.1/2, Qwen-Image, Wan 2.2, LTX-Video, HunyuanVideo |
| **VAE** | compresses pixels into a small "latent" image the diffusion model works on, and decodes it back | one per model family |
| **Image encoder** (image-to-image/video) | describes an input picture for the diffusion model | CLIP Vision, SigLIP |
| Add-ons | change what the diffusion model does | LoRA (small fine-tunes), ControlNet (follow edges, depth or pose), IP-Adapter / style models (follow a reference image) |

The **sampler** that drives the diffusion model (Euler, DPM++, …) is a
numerical ODE/SDE solver, not a trained model: ordinary maths that calls the
network once per step, which is why "steps" and "scheduler" are settings.

Following one text-to-image graph through, with what each node runs:

```
Load Checkpoint          read weights from disk                   plumbing
CLIP Text Encode         prompt -> conditioning                   AI: text encoder
Empty Latent Image       a blank latent of the chosen size        ordinary
KSampler                 20-50 steps of: model predicts,           AI: diffusion model
                           solver updates the latent                 + solver maths
VAE Decode               latent -> pixels                          AI: VAE
Save Image               PNG with the graph embedded               ordinary
```

An image-to-video graph (Wan 2.2, say) is the same shape: Load Image
(ordinary), an image encoder and the VAE encode the picture (**AI**), UMT5
encodes the prompt (**AI**), the video diffusion model samples a latent with a
time axis (**AI**), the VAE decodes it to frames (**AI**), and *Create Video* /
*Save Video* encode an MP4 with PyAV (ordinary).

Counting this install's node types by whether they take or return a model
object (`MODEL`, `CLIP`, `VAE`, `LATENT`, `CONDITIONING`,
`CONTROL_NET`, …):

| | Node types |
|---|---|
| partner nodes: call a hosted, usually paid, model over the internet | 415 |
| local, handle a model or its data | 434 (31 of them loaders) |
| local, no model type: image adjust/crop/blend, masks, video concat, audio, 3D mesh, text, maths, logic | 281 |

The last count is approximate in one direction: a few nodes run a model
internally while passing only images (depth estimation, for example).

### A3. Which models for which graphic options

The families ComfyUI 0.48.0 supports natively (from its README and
`comfy/ldm/`); custom nodes add more:

| Option | Models | Notes |
|---|---|---|
| Text to image | SD1.5, SDXL, SD3.5, Flux.1 / Flux.2, Qwen-Image, Z-Image, HiDream, Hunyuan Image 2.1, Lumina 2, Chroma, Kandinsky 5, … | SD1.5/SDXL run on modest GPUs and have the most LoRAs; Flux/Qwen-class need more memory |
| Image editing ("change X in this photo") | Flux Kontext, Flux.2 Klein, Qwen Image Edit, HiDream E1.1, OmniGen2, … | an instruction plus an image |
| Inpainting / outpainting | the image models above with a mask, or their inpaint variants | the mask nodes are ordinary code |
| Guided generation | ControlNets per model family; their inputs come from Canny (ordinary edge detection), Depth Anything 3 / MoGe / Marigold (**depth models**), pose estimators (**models**) | |
| **Image to video / text to video** | **Wan 2.1 / 2.2, LTX-Video 2 / 2.3, HunyuanVideo 1.5, Kandinsky 5 Video, CogVideoX, Cosmos Predict2, Mochi** | the family your friend's recipe would use; Wan and LTX are the common local choices |
| Video with sound | LTX-AV, MiniMax H3 | |
| Upscaling | ESRGAN-family upscalers (via spandrel), SeedVR2, SUPIR (diffusion-based restoration), LTX latent upsampler | plain lanczos/bicubic resize nodes are ordinary code |
| Frame interpolation (smoother video) | FILM, RIFE (IFNet) | |
| Segmentation, detection, background removal | SAM 3 / 3.1, RT-DETR, BiRefNet | |
| 3D | Hunyuan3D 2.1, TripoSplat, Trellis 2 | |
| Audio | ACE-Step 1.5, Stable Audio 3, MiniMax Music 3, Yue 2 | |
| Text generation | Gemma 3/4, Qwen3, Qwen3.5, Qwen3-VL (sees images) | ComfyUI can now run the LLM step itself; picture-to-video keeps it separate so any OpenAI-compatible server works |
| Closed models | Nano Banana, Seedance, … through partner nodes | network calls; `--offline` turns them off |

### A4. Is its workflow component specialised to organising these models?

Yes. It is a general dataflow engine in form, but nearly every design choice
serves one job: running neural-network inference graphs on one machine's GPU.

- **The types are model objects.** 434 of 715 local node types take or return
  a model, a latent or a conditioning. Those values are tensors in GPU memory
  and cannot leave the process, which is exactly what makes ComfyUI fast and
  what makes it single-machine.
- **The executor is built around GPU memory.** Its distinctive features
  (skipping unchanged nodes, keeping results in RAM under memory pressure,
  streaming and offloading weights, interrupting a sampler mid-step) exist
  because reloading a 20 GB model or re-running a 5-minute sampler is the cost
  that matters.
- **The scheduling is for one person at one machine.** One graph at a time, in
  a queue held in memory, with the person watching.
- **What it lacks is what orchestration needs**: no state that survives a
  restart, no retries, no spreading a graph over machines, no waiting for a
  decision without someone at the screen, no record of inputs beyond the
  embedded graph.

It is **becoming more general**: core now has switch and boolean logic nodes, a
maths-expression node, string and JSON nodes, a loop node (it unrolls the loop
body into copies of the graph before running it), subgraphs, and *App Mode*,
which puts a simple form in front of a graph. Custom nodes can run any Python.
So you *can* make ComfyUI fetch files or call an API, the way you *can* make
Facetwork run a sampler: it works, and you give up what the tool is good at.
The division in [section 5](#5-recommendation) stands: ComfyUI's graph
organises models; Facetwork's organises jobs.

### A5. ComfyUI's own products

The open-source engine is one of several products from Comfy Org: **Comfy
Desktop** (an installer app for Windows and macOS), **Comfy Cloud** (hosted
GPUs), a **Developer Platform** (a workflow deployed as a scalable API
endpoint), **Comfy CLI**, a **Comfy MCP** server, and **Comfy Agent** (builds
graphs from a description). The hosted ones answer "more machines" by renting
them, not by changing the engine.

### A6. Installing ComfyUI with Homebrew (macOS)

There is no Homebrew *formula* for ComfyUI itself, and none for `comfy-cli`.
There are two Homebrew routes.

**1. The desktop app (Homebrew cask):**

```bash
brew install --cask comfy        # "Comfy Desktop"; Apple Silicon, macOS 13 or newer
```

The cask is named `comfy` (version 1.2.5 on 2026-12-14). It installs
*Comfy Desktop.app*, which sets up its own Python and PyTorch on first launch
and updates itself. This route was **not** tried here, since it installs into
/Applications.

**2. From source, with Homebrew's Python** (tried here: about 100 s and 2.1 GB
on an Apple Silicon Mac):

```bash
brew install python@3.12 git
git clone https://github.com/Comfy-Org/ComfyUI.git
cd ComfyUI
python3.12 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install torch torchvision torchaudio     # the regular build includes Apple's GPU (MPS) support
pip install -r requirements.txt
python main.py                               # then open http://127.0.0.1:8188
```

What came up: ComfyUI 0.48.0, PyTorch 2.15.0, device `mps` (the Mac's GPU),
1,130 node types. ComfyUI's own guide says to use the PyTorch **nightly** build
on Macs; the regular build was enough to start and serve the API, but no image
was generated here, because no model was downloaded. If a model fails on Apple
Silicon, try the nightly
(`pip install --pre torch torchvision torchaudio --index-url https://download.pytorch.org/whl/nightly/cpu`).

**Then get a model.** Nothing works until weights are in `models/`. The
easiest start is a built-in template (*Workflow → Browse Templates*), which
names the files it needs. Video models are large (several to tens of GB) and
slow on a Mac compared with a recent NVIDIA GPU; start with a small one (an
LTX-Video or a Wan 2.2 5B variant) to check the pipeline.

**Mac-specific limits.** No CUDA, so custom nodes that need it will not load;
memory is shared between the CPU and GPU, so a 64 GB Mac can hold models a
24 GB graphics card cannot, but computes them more slowly.

**To use it from picture-to-video**, start it as above and point the runner at
it: `FW_P2V_COMFYUI_URL=http://127.0.0.1:8188` (the default), and follow
stage 3 of [SETUP.md](../../examples/picture-to-video/SETUP.md).

**Other routes:** `pip install comfy-cli && comfy install` (Comfy's CLI, via
pip); on Linux and Windows with an NVIDIA card, the same manual steps with
`pip install torch torchvision torchaudio --extra-index-url https://download.pytorch.org/whl/cu130`;
on Windows, the portable build or the desktop installer.
