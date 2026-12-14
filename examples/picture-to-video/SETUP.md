# Setting up picture-to-video on your own machine

This guide is for someone who already makes videos from pictures with a local
model (ComfyUI, or a script) and a local LLM (Ollama, LM Studio, …), and wants
to try running that recipe as a workflow. It takes you from nothing to a
finished video, in three stages:

1. **Install it and run it with stand-ins**: no GPU and no LLM needed. This
   proves the workflow works on your machine before you connect anything.
2. **Connect your LLM**: it looks at the picture and writes the motion prompt.
3. **Connect your video model**: through ComfyUI, or any command you can run.

What the workflow does, and why, is in [README.md](README.md). Read that first if
you have five minutes.

> Every command below was run on a fresh clone on macOS on 2026-12-13 and 2026-12-14, through
> to a finished, approved video with the stand-ins. Stages 2 and 3 were tested
> only against fake servers that answer like Ollama and ComfyUI do, not against
> the real programs. If something in them does not match what you see, that is
> worth reporting.

## What you need

| Thing | Why | Check |
|---|---|---|
| macOS or Linux | the `fw` command is a bash script. On Windows, use WSL2 (see [Windows](#windows)) | |
| Python 3.11 or newer | Facetwork is Python | `python3 --version` |
| git | to get the code | `git --version` |
| Docker | runs the database (MongoDB) in a container, so you do not install it by hand | `docker --version` |
| ffmpeg | makes the stand-in clips, the contact sheet and the final video | `ffmpeg -version` |

Install what is missing: on macOS `brew install python git ffmpeg` and
Docker Desktop; on Ubuntu/Debian `sudo apt install python3 python3-venv git ffmpeg`
and Docker Engine.

Also set your name in git, if you have not already. When you approve a take,
the decision is recorded as made by your git email:

```bash
git config --global user.email "you@example.com"
```

## Stage 1: install and run with stand-ins

### 1. Get the code and install it

```bash
git clone https://github.com/rlemke/facetwork.git
cd facetwork
./fw install repo        # makes .venv/ and installs Facetwork (about a minute)
```

It ends with a list of checks; `pymongo` (the database driver) should say OK.

### 2. Start the database

```bash
docker run -d --name fw-mongo -p 27017:27017 -v fw-mongo-data:/data/db mongo:7
```

This is where runs, steps and approvals are kept, which is why a run waiting for
you survives a restart. Facetwork looks for it at `localhost:27017`, so
nothing needs configuring. After a reboot, start it again with
`docker start fw-mongo`.

You will see this warning on every command; it is expected on one machine:
`standalone node: no replication … single point of failure`.

### 3. Start a runner (its own terminal)

The runner is the program that does the work: it picks up each step and runs
it. Open a **second terminal**, keep it open, and run:

```bash
cd facetwork
./fw runner start --example picture-to-video --no-dashboard -- --log-format text
```

It prints a log line for every step. Stop it with Ctrl-C. Leave out
`--no-dashboard` to also get the web dashboard at http://localhost:8080,
where you can watch a run's steps as a graph.

### 4. Run it on a picture

Back in the first terminal. Use the **full path** to the picture:

```bash
./fw ffl run examples/picture-to-video/ffl/picture_to_video.ffl \
  --workflow pic2video.PictureToVideo \
  --inputs '{"image": "/Users/you/Pictures/harbour.jpg",
             "goal": "make the harbour feel calm",
             "out_dir": "/Users/you/p2v"}'
```

It prints a Runner ID. Within a few seconds the runner's terminal shows the
steps going by: the picture is copied, described, a motion prompt written, and
four takes made one at a time.

### 5. Pick a take

```bash
./fw ffl approvals                      # lists the waiting approval and its id
./fw ffl approvals <id> --show          # where the contact sheet and the takes are
```

Open the contact sheet (one frame from each take, left to right = take 1, 2, 3,
4) or play the takes, then:

```bash
./fw ffl approve <id> -m "2"            # finish take 2
./fw ffl reject  <id> -m "none"         # or finish none of them
```

The first few characters of the id are enough. The run can wait days for this
(72 hours by default, then it counts as rejected); you can close the runner and
the laptop in the meantime, and it carries on when the runner is started again.

### 6. Look at the result

In `out_dir`:

| Folder | What |
|---|---|
| `input/` | a copy of the picture, so the run does not depend on the original staying put |
| `takes/` | one clip per seed, each with a `.meta.json` saying its prompt, seed, model and source picture |
| `sheets/` | the contact sheet |
| `final/` | the chosen take upscaled (2x), and a `.provenance.json` manifest of the whole run |

With stand-ins the takes are pans and zooms over the picture, and the manifest
says `run_mode: mock`, so a test video can never be mistaken for a real one.

## Stage 2: connect your LLM

Any server that speaks the OpenAI chat API works. Ollama and LM Studio both do.
You need a model that can **see pictures** (for describing the photo), and a text
model for writing the motion prompt (it can be the same one).

With Ollama, for example:

```bash
ollama pull llama3.2-vision
```

Stop the runner (Ctrl-C), then start it again with the settings in front of it:

```bash
export FW_P2V_LLM_URL=http://localhost:11434/v1     # LM Studio: http://localhost:1234/v1
export FW_P2V_LLM_MODEL=llama3.2-vision             # the text model
export FW_P2V_VISION_MODEL=llama3.2-vision          # the seeing model (defaults to the one above)
./fw runner start --example picture-to-video --no-dashboard -- --log-format text
```

The settings belong to the **runner**, not the workflow: the same
`fw ffl run` command now uses your LLM. To avoid typing them each time,
put the same lines without `export` in a file called `.env` in the
`facetwork` folder.

If the LLM is not running, the step **fails** (and is retried) rather than
quietly using the stand-in. The first call can be slow while the model loads;
each call is allowed 5 minutes (`FW_P2V_LLM_TIMEOUT_S`).

To see what it wrote, run `PreviewTakes` instead of `PictureToVideo`
(same inputs, no approval or finishing). Its result includes the prompt.

## Stage 3: connect your video model

Set `FW_P2V_VIDEO_BACKEND` on the runner. Two ways:

### ComfyUI

Use the image-to-video workflow you already have working.

1. In ComfyUI, export it in **API format**: in recent versions *Workflow → Export
   (API)*; in older ones, turn on *Enable Dev mode Options* in the settings, then
   *Save (API Format)*. This is a different JSON from the normal save: a flat
   list of nodes and their input values.
2. Open the file in a text editor and replace the values that change per take
   with placeholders, **including the quotes**:

   | Put | In place of | Usually in |
   |---|---|---|
   | `"{{image}}"` | the picture's file name | the `LoadImage` node's `image` |
   | `"{{prompt}}"` | the positive prompt text | the positive `CLIPTextEncode` `text` |
   | `"{{negative}}"` | the negative prompt text | the negative text node |
   | `"{{seed}}"` | the seed number | the sampler's `seed` / `noise_seed` |

   `{{image}}` and `{{prompt}}` are required; the runner refuses a file
   without them. A placeholder that is the whole value keeps its type, so
   `"{{seed}}"` arrives as a number, as ComfyUI wants. There is also
   `{{seconds}}` (the `seconds` input, 4 by default), but your model
   probably counts **frames**, so leave the frame count as it is in your
   workflow unless you know otherwise.
3. The workflow must end in a node that **saves a video** (VideoHelperSuite's
   *Video Combine*, *SaveWEBM*, …). The runner takes the first video file among
   the outputs.
4. With ComfyUI running, start the runner with:

   ```bash
   export FW_P2V_VIDEO_BACKEND=comfyui
   export FW_P2V_COMFYUI_URL=http://127.0.0.1:8188
   export FW_P2V_COMFYUI_WORKFLOW=/Users/you/comfy/i2v_api.json
   ./fw runner start --example picture-to-video --no-dashboard -- --log-format text
   ```

Each take uploads the picture to ComfyUI, queues your workflow with that take's
prompt and seed, waits for it, and downloads the video. You can watch it in
ComfyUI's own queue. A take is allowed 60 minutes (`FW_P2V_CLIP_TIMEOUT_MIN`);
if a run is cancelled, its prompt is taken off ComfyUI's queue.

### Any other command

If you make clips with a Python script or another program, give the runner the
command as a JSON list (it is run directly, not through a shell):

```bash
export FW_P2V_VIDEO_BACKEND=command
export FW_P2V_VIDEO_COMMAND='["python", "/Users/you/i2v/run.py",
  "--image", "{image}", "--prompt", "{prompt}", "--negative", "{negative}",
  "--seed", "{seed}", "--seconds", "{seconds}", "--out", "{out}"]'
```

The program must write the clip to the path it is given as `{out}`, and exit
with a non-zero code if it fails.

## Changing the run

All of these are inputs to `--inputs`:

| Input | Default | What |
|---|---|---|
| `image` | (required) | full path to the picture |
| `goal` | (required) | what the video should feel like, in your words; the LLM turns it into a motion prompt |
| `style` | `""` | extra style words added to the prompt |
| `seeds` | `[1, 2, 3, 4]` | one take per seed |
| `seconds` | 4 | clip length passed to the model |
| `gpu_slots` | 1 | how many takes run at once; 1 per GPU |
| `tolerate` | 2 | how many takes may fail before the run fails (an out-of-memory take is set aside, the others kept) |
| `music` | `""` | path to an audio file to put under the final video |
| `upscale` | 2 | scale for the final video |
| `timeout_hours` | 72 | how long to wait for you to pick |
| `out_dir` | `/tmp/fw-picture-to-video` | where everything goes; use your own folder, since /tmp is cleared on reboot |

Asking for a take that already exists (same picture, prompt, seed, length and
model) reuses the file instead of using the GPU again, so re-running with one
more seed only makes the new one.

## If something goes wrong

| You see | Why | Do |
|---|---|---|
| `No module named 'pymongo'` | the database driver is not installed (a clone from before 2026-12-14 left it out) | `.venv/bin/pip install -e '.[mongodb]'` |
| `Error connecting to MongoDB` | the database container is not running | `docker start fw-mongo` |
| the run is submitted but nothing happens | no runner is running | start one (step 3) |
| `fw ffl approvals` lists nothing | the takes are still being made, or a step failed | look at the runner's terminal, or the dashboard |
| a take fails with a connection error | the LLM or ComfyUI is not running, or the URL is wrong | start it; the step is retried a few times before giving up |
| `has no {{image}} placeholder` | the ComfyUI file is missing a placeholder | stage 3, step 2 |
| `finished but produced no video` | the ComfyUI workflow does not end in a video-saving node | stage 3, step 3 |
| approving fails to pick a take | the comment has no take number | `-m "3"`, a number from the list |

To start over completely: stop the runner, `docker rm -f fw-mongo` and
`docker volume rm fw-mongo-data`, and delete `out_dir`.

## Windows

Install WSL2 with Ubuntu (`wsl --install` in an administrator PowerShell),
Docker Desktop with its WSL integration turned on, and do everything above
inside the Ubuntu terminal. Use Linux paths (`/mnt/c/Users/you/Pictures/…`)
for pictures. If ComfyUI or Ollama run on Windows rather than inside WSL,
`localhost` reaches them only with WSL's mirrored networking turned on;
otherwise use the Windows machine's IP address in the URLs.
