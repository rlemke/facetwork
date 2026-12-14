# picture-to-video: turning a found recipe into a workflow

Someone makes short videos from photos with a local image-to-video model,
steering it with prompts. Finding a recipe that works is trial and error, and
FFL does not help with that part. This example is the step after: the recipe
that worked, written down so it runs again on the next picture.

```
picture ─► Prepare ─► DescribePicture ─► WriteMotionPrompt ─► GenerateClip × seeds ─► ContactSheet
           (record     (LLM, vision)      (LLM)                 (GPU, limit 1,            │
            source)                                              failures kept apart)      ▼
                                                                          fw.human.Approve (a person picks a take)
                                                                                           │
                                                          Finish (upscale, music) ◄─ PickTake
                                                                    │
                                                          fw.provenance.Manifest
```

## What FFL adds to doing it by hand

| By hand | In the workflow |
|---|---|
| Re-typing the prompt chain for each picture | `PictureToVideo(image, goal)`: the chain is the recipe, the picture is a parameter |
| Starting takes one by one so the GPU is not overloaded | `foreach s in $.seeds limit $.gpu_slots`: four seeds queue themselves, one at a time (two with a second GPU) |
| An out-of-memory crash on take 3 losing the batch | `partial into failed max $.tolerate`: the takes that worked are kept, the failed one is a record with its error |
| Waiting at the screen to pick a take | `fw.human.Approve`: the run waits, through restarts, until someone picks; queue overnight, choose in the morning |
| Upscaling every take, or forgetting which was which | only the chosen take is finished; asking again for a take that exists reuses it instead of spending the GPU twice |
| "How did I make that one?" | each take records its prompt, seed, model and input picture (`.meta.json` beside it); the final video gets a run manifest |

## Run it without a GPU or an LLM

Starting from nothing (install, database, runner)? Follow [SETUP.md](SETUP.md).

With nothing configured, both models are stand-ins: a template prompt, and a
pan or zoom over the picture made with ffmpeg (the seed picks the camera move).
That is enough to see the whole workflow work. Needs `ffmpeg`.

```bash
fw runner start --example picture-to-video --no-dashboard
fw ffl run examples/picture-to-video/ffl/picture_to_video.ffl \
  --workflow pic2video.PictureToVideo \
  --inputs '{"image": "/abs/path/photo.jpg", "goal": "make the harbour feel calm"}'

fw ffl approvals                 # the waiting approval shows the takes and a contact sheet
fw ffl approve <id> -m "2"       # the comment is the number of the take to finish
fw ffl reject  <id> -m "none"    # or finish none; the run still completes, approved = false
```

`pic2video.PreviewTakes` is the same without the approval and finishing: try a
recipe on a picture, or make takes for a batch to look at later.

The outputs land in `out_dir` (default `/tmp/fw-picture-to-video`):
`input/`, `takes/`, `sheets/`, `final/`. The manifest's `run_mode` says
`mock` when stand-ins made the video, so a stand-in run can never be mistaken
for a real one later.

## Connect your own models

Set these on the **runner** (the workflow does not change):

| Variable | What |
|---|---|
| `FW_P2V_LLM_URL` | an OpenAI-compatible server: Ollama `http://localhost:11434/v1`, LM Studio `http://localhost:1234/v1`, llama.cpp, vLLM |
| `FW_P2V_LLM_MODEL` | the text model for the motion prompt, e.g. `llama3.1` |
| `FW_P2V_VISION_MODEL` | a model that can see pictures, e.g. `llama3.2-vision` (defaults to the text model) |
| `FW_P2V_VIDEO_BACKEND` | `stub` (default), `comfyui` or `command` |
| `FW_P2V_COMFYUI_URL` | default `http://127.0.0.1:8188` |
| `FW_P2V_COMFYUI_WORKFLOW` | your ComfyUI image-to-video workflow, saved with **Save (API Format)**, with `{{image}}` `{{prompt}}` `{{negative}}` `{{seed}}` `{{seconds}}` typed where those values go. `{{image}}` and `{{prompt}}` are required |
| `FW_P2V_VIDEO_COMMAND` | for `command`: a JSON argv list, e.g. `["python", "/opt/i2v/run.py", "--image", "{image}", "--prompt", "{prompt}", "--seed", "{seed}", "--out", "{out}"]`. Run without a shell; it must write the clip to `{out}` |
| `FW_P2V_CLIP_TIMEOUT_MIN` | budget per take, default 60 |

A configured model that does not answer is an **error** (retried, then
dead-lettered), never a quiet switch to the stand-in.

The finishing step upscales with ffmpeg's lanczos filter as a placeholder. A
real upscaler (Real-ESRGAN, a video upscaling model) is one command to swap in
`finish()`.

## Limits

- **Files are local.** `out_dir` must be readable by every runner doing this
  work: one machine (the usual case, with one GPU), or a shared mount.
- **The ComfyUI and LLM backends were tested against fake servers** that
  answer like ComfyUI and an OpenAI-compatible server do, not against the real
  programs. The stand-in and the command backend were run for real.
- A take is reused when the same picture, prompt, negative prompt, seed,
  length and model are asked for again. Two runners asked for the same take at
  the same moment would both make it (the second rename wins); with
  `limit 1` on one GPU that does not happen.

## Tests

```bash
python -m pytest examples/picture-to-video/tests -q      # 29 tests; ffmpeg ones skip without ffmpeg
```

Two of them run the whole `PictureToVideo` workflow through the real evaluator
with the real handlers: three takes, one failing with an out-of-memory error, a
person approving "2" (the second take that *survived*, seed 3), finishing, and a
complete manifest; and the same run rejected, which finishes nothing.
