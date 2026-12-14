# Copyright 2025 Ralph Lemke
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Handlers for the picture-to-video example (``pic2video.*``).

The FFL is the recipe; these are the hands. Two things are pluggable, and both
are chosen on the RUNNER by environment variables, never by the workflow:

**The LLM** (DescribePicture, WriteMotionPrompt): any server speaking the
OpenAI chat-completions API, which Ollama, LM Studio, llama.cpp's server and
vLLM all do:

    FW_P2V_LLM_URL       e.g. http://localhost:11434/v1   (unset = stand-in)
    FW_P2V_LLM_MODEL     the text model, e.g. llama3.1
    FW_P2V_VISION_MODEL  a model that accepts images, e.g. llama3.2-vision
                         (defaults to FW_P2V_LLM_MODEL)

**The video model** (GenerateClip): ``FW_P2V_VIDEO_BACKEND``:

    stub     (default) a pan or zoom over the picture, made with ffmpeg. No GPU.
             The seed picks the camera move, so four seeds give four takes.
    comfyui  submit a workflow exported from ComfyUI ("Save (API Format)") to
             FW_P2V_COMFYUI_URL. FW_P2V_COMFYUI_WORKFLOW is that JSON file, with
             the placeholders {{image}} {{prompt}} {{negative}} {{seed}}
             {{seconds}} where the values go.
    command  run FW_P2V_VIDEO_COMMAND, a JSON argv list with the placeholders
             {image} {prompt} {negative} {seed} {seconds} {out}; it must write
             the clip to {out}. For a diffusers script or any other CLI.

A configured backend that does not answer is an ERROR (retried, then
dead-lettered), never a quiet fall back to the stand-in: a run that silently
made pan-and-zoom clips instead of model output would look like success. The
stand-ins are used only when nothing is configured, and every output records
which backend made it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from facetwork.runtime.errors import PermanentError
from facetwork.runtime.handler_context import HandlerCancelled, HandlerContext

log = logging.getLogger(__name__)

NAMESPACE = "pic2video"
SIDECAR = ".meta.json"

#: Budget for one take, in minutes. A real image-to-video model on a consumer
#: GPU takes minutes per clip; the stand-in takes about a second.
CLIP_TIMEOUT_MIN = int(os.environ.get("FW_P2V_CLIP_TIMEOUT_MIN", "60"))
#: Budget for one LLM call, in seconds. A local model loading from disk on its
#: first call can take a minute before it answers.
LLM_TIMEOUT_S = float(os.environ.get("FW_P2V_LLM_TIMEOUT_S", "300"))
#: How often to heartbeat while waiting on a process or a server.
HEARTBEAT_S = float(os.environ.get("FW_P2V_HEARTBEAT_S", "5"))
#: How often to ask ComfyUI whether the prompt has finished.
COMFY_POLL_S = float(os.environ.get("FW_P2V_COMFYUI_POLL_S", "2"))
#: The stand-in's output: long side in pixels, and frames per second.
STUB_LONG_SIDE = 768
STUB_FPS = 24


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------


def _require(params: dict, key: str) -> str:
    value = str(params.get(key) or "").strip()
    if not value:
        raise PermanentError(f"{key} is required; a retry cannot supply a missing parameter")
    return value


def _int(params: dict, key: str, default: int) -> int:
    # An explicit None check: "x or default" would turn a caller's 0 into the default.
    value = params.get(key, default)
    return default if value is None else int(value)


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_sidecar(path: str, meta: dict) -> None:
    tmp = f"{path}{SIDECAR}.{uuid.uuid4().hex}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path + SIDECAR)


def _read_sidecar(path: str) -> dict:
    try:
        with open(path + SIDECAR, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _ffmpeg(tool: str = "ffmpeg") -> str:
    found = shutil.which(tool)
    if not found:
        # A deployment fact, not a transient fault: retrying on this host
        # cannot make ffmpeg appear.
        raise PermanentError(f"{tool} is not installed on this runner (brew/apt install ffmpeg)")
    return found


def _probe(path: str) -> tuple[int, int]:
    """Width and height of a picture or video, or (0, 0) when ffprobe is absent."""
    probe = shutil.which("ffprobe")
    if not probe:
        return 0, 0
    out = subprocess.run(
        [
            probe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0:s=x",
            path,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    m = re.match(r"(\d+)x(\d+)", out.stdout.strip())
    if out.returncode != 0 or not m:
        why = out.stdout.strip() or out.stderr.strip()[:200]
        raise PermanentError(f"not a picture or video ffprobe can read: {path} ({why})")
    return int(m.group(1)), int(m.group(2))


def _run(cmd: list[str], ctx: HandlerContext, *, what: str, timeout_s: float) -> str:
    """Run argv (never a shell), heartbeating, honouring cancellation.

    The child gets its own process group so that a cancelled or timed-out take
    kills everything the model spawned, not just the parent.
    """
    proc = subprocess.Popen(  # noqa: S603 - argv list, no shell
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    deadline = time.monotonic() + timeout_s
    next_beat = 0.0
    out = ""
    try:
        while proc.poll() is None:
            try:
                ctx.raise_if_cancelled()
            except HandlerCancelled:
                _kill_group(proc)
                raise
            now = time.monotonic()
            if now > deadline:
                _kill_group(proc)
                raise TimeoutError(f"{what} took longer than {timeout_s:.0f}s")
            if now >= next_beat:
                ctx.heartbeat(progress_message=what)
                next_beat = now + HEARTBEAT_S
            time.sleep(0.05)
    finally:
        try:
            out = proc.communicate(timeout=30)[0] or ""
        except Exception:  # noqa: BLE001
            _kill_group(proc)
    if proc.returncode != 0:
        # Not permanent: a model server can fail once (out of GPU memory while
        # something else held it). The retry budget decides.
        raise RuntimeError(f"{what} exited {proc.returncode}: {out[-800:]}")
    return out


def _kill_group(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(pgid, signal.SIGKILL)
    except OSError:  # pragma: no cover - raced with a natural exit
        pass


# --------------------------------------------------------------------------
# HTTP (stdlib only: facetwork has no runtime dependency on requests)
# --------------------------------------------------------------------------


def _http(
    method: str,
    url: str,
    *,
    body: bytes | None = None,
    headers: dict | None = None,
    timeout: float = 60,
) -> bytes:
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - configured URL
            return resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:500].decode("utf-8", "replace")
        if 400 <= exc.code < 500 and exc.code not in (408, 429):
            # The server understood and refused (unknown model, bad workflow
            # JSON). Asking again will get the same answer.
            raise PermanentError(f"{method} {url} -> HTTP {exc.code}: {detail}") from exc
        raise RuntimeError(f"{method} {url} -> HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise RuntimeError(f"{method} {url} did not answer: {exc}") from exc


def _json(method: str, url: str, payload: Any = None, timeout: float = 60) -> Any:
    body = None if payload is None else json.dumps(payload).encode()
    raw = _http(
        method, url, body=body, headers={"Content-Type": "application/json"}, timeout=timeout
    )
    return json.loads(raw or b"null")


# --------------------------------------------------------------------------
# the LLM: any OpenAI-compatible chat server, or the stand-in
# --------------------------------------------------------------------------


def _llm() -> tuple[str, str, str]:
    url = os.environ.get("FW_P2V_LLM_URL", "").strip().rstrip("/")
    model = os.environ.get("FW_P2V_LLM_MODEL", "").strip()
    vision = os.environ.get("FW_P2V_VISION_MODEL", "").strip() or model
    if url and not model:
        raise PermanentError("FW_P2V_LLM_URL is set but FW_P2V_LLM_MODEL is not")
    return url, model, vision


def _chat(url: str, model: str, messages: list[dict], ctx: HandlerContext) -> str:
    ctx.heartbeat(progress_message=f"asking {model}")
    reply = _json(
        "POST",
        f"{url}/chat/completions",
        {"model": model, "messages": messages, "temperature": 0.7, "stream": False},
        timeout=LLM_TIMEOUT_S,
    )
    try:
        return str(reply["choices"][0]["message"]["content"]).strip()
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"unexpected reply from {url}: {str(reply)[:300]}") from exc


def describe_picture(params: dict) -> dict:
    ctx = HandlerContext.from_payload(params)
    picture = _require(params, "picture")
    if not os.path.isfile(picture):
        raise PermanentError(f"picture does not exist: {picture}")
    url, _model, vision = _llm()
    if not url:
        w, h = _probe(picture)
        text = (
            f"A photograph ({w}x{h}) named {Path(picture).stem!r}. "
            "No vision model is configured, so its content was not looked at."
        )
        ctx.step_log("stand-in description (FW_P2V_LLM_URL not set)", level="warning")
        return {"description": text, "backend": "stub", "model": ""}
    mime = mimetypes.guess_type(picture)[0] or "image/jpeg"
    with open(picture, "rb") as fh:
        data = base64.b64encode(fh.read()).decode()
    text = _chat(
        url,
        vision,
        [
            {
                "role": "system",
                "content": "You describe photographs for a video artist. Be concrete: "
                "subject, setting, light, colours, what could move. Three to five sentences.",
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Describe this picture."},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}},
                ],
            },
        ],
        ctx,
    )
    ctx.step_log(f"described by {vision}: {text[:120]}")
    return {"description": text, "backend": "llm", "model": vision}


_MOTION_SYSTEM = (
    "You write prompts for an image-to-video model. The model animates the given picture; "
    "your prompt says what moves and how the camera moves, in one or two sentences, "
    "present tense, concrete. Answer ONLY with JSON: "
    '{"prompt": "...", "negative": "..."} where negative lists what to avoid.'
)
_DEFAULT_NEGATIVE = "blurry, distorted faces, warped hands, flicker, text, watermark"


def write_motion_prompt(params: dict) -> dict:
    ctx = HandlerContext.from_payload(params)
    description = _require(params, "description")
    goal = _require(params, "goal")
    style = str(params.get("style") or "").strip()
    url, model, _vision = _llm()
    if not url:
        styled = f"Style: {style}. " if style else ""
        prompt = f"{goal}. {styled}Gentle, steady camera movement."
        ctx.step_log("stand-in prompt (FW_P2V_LLM_URL not set)", level="warning")
        return {"prompt": prompt, "negative": _DEFAULT_NEGATIVE, "backend": "stub", "model": ""}
    ask = f"Picture: {description}\nGoal for the video: {goal}\n" + (
        f"Style: {style}\n" if style else ""
    )
    text = _chat(
        url,
        model,
        [
            {"role": "system", "content": _MOTION_SYSTEM},
            {"role": "user", "content": ask},
        ],
        ctx,
    )
    prompt, negative = _parse_prompt(text)
    if prompt == text.strip():
        ctx.step_log(
            "the model did not answer in JSON; using its whole reply as the prompt", level="warning"
        )
    ctx.step_log(f"prompt from {model}: {prompt[:160]}")
    return {"prompt": prompt, "negative": negative, "backend": "llm", "model": model}


def _parse_prompt(text: str) -> tuple[str, str]:
    """The JSON object in a model's reply, tolerating code fences and chatter."""
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            prompt = str(obj.get("prompt") or "").strip()
            if prompt:
                return prompt, str(obj.get("negative") or _DEFAULT_NEGATIVE).strip()
        except (ValueError, AttributeError):
            pass
    return text.strip(), _DEFAULT_NEGATIVE


# --------------------------------------------------------------------------
# Prepare
# --------------------------------------------------------------------------


def prepare(params: dict) -> dict:
    ctx = HandlerContext.from_payload(params)
    image = _require(params, "image")
    out_dir = _require(params, "out_dir")
    if not os.path.isfile(image):
        raise PermanentError(f"image does not exist: {image}")
    width, height = _probe(image)
    digest = _sha256(image)
    dest_dir = Path(out_dir) / "input"
    dest_dir.mkdir(parents=True, exist_ok=True)
    # Named by content, so the same picture prepared twice is one file, and two
    # different pictures with the same name never overwrite each other.
    dest = dest_dir / f"{digest[:12]}-{Path(image).name}"
    if not dest.exists():
        tmp = dest.with_name(dest.name + f".{uuid.uuid4().hex}.tmp")
        shutil.copyfile(image, tmp)
        os.replace(tmp, dest)
    _write_sidecar(
        str(dest),
        {
            "kind": "input picture",
            "source_path": os.path.abspath(image),
            "sha256": digest,
            "size_bytes": os.path.getsize(dest),
            "width": width,
            "height": height,
        },
    )
    ctx.step_log(f"picture {width}x{height} -> {dest}")
    return {"picture": str(dest), "width": width, "height": height, "sha256": digest}


# --------------------------------------------------------------------------
# GenerateClip and its three backends
# --------------------------------------------------------------------------


def _video_backend() -> tuple[str, str]:
    """(backend, model label recorded with each take)."""
    backend = os.environ.get("FW_P2V_VIDEO_BACKEND", "stub").strip().lower() or "stub"
    if backend == "stub":
        return backend, "ffmpeg pan/zoom"
    if backend == "comfyui":
        wf = os.environ.get("FW_P2V_COMFYUI_WORKFLOW", "").strip()
        return backend, f"comfyui:{Path(wf).name}" if wf else "comfyui"
    if backend == "command":
        return backend, f"command:{Path(_command_argv()[0]).name}"
    raise PermanentError(f"FW_P2V_VIDEO_BACKEND must be stub, comfyui or command; got {backend!r}")


def generate_clip(params: dict) -> dict:
    ctx = HandlerContext.from_payload(params)
    picture = _require(params, "picture")
    prompt = _require(params, "prompt")
    out_dir = _require(params, "out_dir")
    negative = str(params.get("negative") or "")
    seed = _int(params, "seed", 0)
    seconds = _int(params, "seconds", 4)
    if seconds <= 0:
        raise PermanentError(f"seconds must be positive, got {seconds}")
    if not os.path.isfile(picture):
        raise PermanentError(f"picture does not exist: {picture}")
    backend, model = _video_backend()

    # The take's identity: everything that changes what the model would make.
    # Asking for the same take again (a retry, a redelivered task, a re-run of
    # the workflow) finds the clip and does not spend the GPU twice. Changing
    # any of it (a new prompt, say) is a new file, so nothing stale is reused.
    picture_sha = _sha256(picture)
    key = hashlib.sha256(
        json.dumps([picture_sha, prompt, negative, seed, seconds, backend, model]).encode()
    ).hexdigest()[:10]
    takes = Path(out_dir) / "takes"
    takes.mkdir(parents=True, exist_ok=True)
    clip = takes / f"take-seed{seed}-{key}.mp4"
    if clip.exists() and clip.stat().st_size > 0 and _read_sidecar(str(clip)):
        ctx.step_log(f"seed {seed}: already made, reusing {clip.name}")
        return {
            "clip": str(clip),
            "seed": seed,
            "backend": backend,
            "reused": True,
            "seconds_taken": 0.0,
        }

    # Write beside the final name and rename at the end, so a take killed
    # halfway never leaves a half-written clip that looks finished.
    tmp = clip.with_name(f".{clip.stem}.{uuid.uuid4().hex}.mp4")
    started = time.monotonic()
    ctx.step_log(f"seed {seed}: generating with {backend} ({model})")
    with ctx.stage(f"take seed {seed}", timeout_ms=CLIP_TIMEOUT_MIN * 60_000):
        try:
            if backend == "stub":
                _stub_clip(picture, seed, seconds, str(tmp), ctx)
            elif backend == "comfyui":
                _comfyui_clip(picture, prompt, negative, seed, seconds, str(tmp), ctx)
            else:
                _command_clip(picture, prompt, negative, seed, seconds, str(tmp), ctx)
            if not tmp.exists() or tmp.stat().st_size == 0:
                raise RuntimeError(f"{backend} finished but wrote no clip")
            os.replace(tmp, clip)
        finally:
            if tmp.exists():
                tmp.unlink()
    took = round(time.monotonic() - started, 2)
    _write_sidecar(
        str(clip),
        {
            "kind": "take",
            "picture": picture,
            "picture_sha256": picture_sha,
            "prompt": prompt,
            "negative": negative,
            "prompt_backend": str(params.get("prompt_backend") or ""),
            "seed": seed,
            "seconds": seconds,
            "video_backend": backend,
            "video_model": model,
            "seconds_taken": took,
            "sha256": _sha256(str(clip)),
        },
    )
    ctx.step_log(f"seed {seed}: {clip.name} in {took:.1f}s", level="success")
    return {
        "clip": str(clip),
        "seed": seed,
        "backend": backend,
        "reused": False,
        "seconds_taken": took,
    }


#: The stand-in's camera moves, one per seed (seed modulo 5). In the zoompan
#: expressions "on" is the output frame number and {n} the frame count.
_MOVES = [
    ("zoom in", "min(1+0.3*on/{n},1.3)", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"),
    ("zoom out", "1.3-0.3*on/{n}", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"),
    ("pan right", "1.2", "(iw-iw/zoom)*on/{n}", "ih/2-(ih/zoom/2)"),
    ("pan left", "1.2", "(iw-iw/zoom)*(1-on/{n})", "ih/2-(ih/zoom/2)"),
    ("rise", "1.2", "iw/2-(iw/zoom/2)", "(ih-ih/zoom)*(1-on/{n})"),
]


def _even(v: float) -> int:
    return max(2, int(round(v / 2)) * 2)


def _stub_clip(picture: str, seed: int, seconds: int, out: str, ctx: HandlerContext) -> None:
    ffmpeg = _ffmpeg()
    w, h = _probe(picture)
    if not w or not h:
        w, h = 1024, 768
    scale = STUB_LONG_SIDE / max(w, h)
    ow, oh = _even(w * scale), _even(h * scale)
    n = seconds * STUB_FPS
    name, z, x, y = _MOVES[seed % len(_MOVES)]
    ctx.step_log(f"stand-in take: {name}, {ow}x{oh}, {seconds}s")
    vf = (
        f"scale={ow * 2}:{oh * 2},"
        f"zoompan=z='{z.format(n=n)}':x='{x.format(n=n)}':y='{y.format(n=n)}'"
        f":d={n}:s={ow}x{oh}:fps={STUB_FPS},format=yuv420p"
    )
    _run(
        [
            ffmpeg,
            "-y",
            "-loglevel",
            "error",
            "-i",
            picture,
            "-vf",
            vf,
            "-frames:v",
            str(n),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            out,
        ],
        ctx,
        what=f"ffmpeg stand-in take seed {seed}",
        timeout_s=CLIP_TIMEOUT_MIN * 60,
    )


def _command_argv() -> list[str]:
    raw = os.environ.get("FW_P2V_VIDEO_COMMAND", "").strip()
    if not raw:
        raise PermanentError(
            "FW_P2V_VIDEO_BACKEND=command needs FW_P2V_VIDEO_COMMAND (a JSON argv list)"
        )
    try:
        argv = json.loads(raw)
    except ValueError as exc:
        raise PermanentError(f"FW_P2V_VIDEO_COMMAND is not JSON: {exc}") from exc
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise PermanentError(
            "FW_P2V_VIDEO_COMMAND must be a JSON list of strings, e.g. "
            '["python", "/opt/i2v/run.py", "--image", "{image}", "--out", "{out}"]'
        )
    return argv


def _fill(argv: list[str], values: dict[str, str]) -> list[str]:
    # Plain replacement, not str.format: a prompt containing { or } must not
    # break the command or reach into other placeholders.
    out = []
    for a in argv:
        for k, v in values.items():
            a = a.replace("{" + k + "}", v)
        out.append(a)
    return out


def _command_clip(
    picture: str, prompt: str, negative: str, seed: int, seconds: int, out: str, ctx: HandlerContext
) -> None:
    argv = _fill(
        _command_argv(),
        {
            "image": picture,
            "prompt": prompt,
            "negative": negative,
            "seed": str(seed),
            "seconds": str(seconds),
            "out": out,
        },
    )
    _run(argv, ctx, what=f"{Path(argv[0]).name} take seed {seed}", timeout_s=CLIP_TIMEOUT_MIN * 60)


def _comfy_url() -> str:
    return os.environ.get("FW_P2V_COMFYUI_URL", "http://127.0.0.1:8188").strip().rstrip("/")


def _comfy_workflow(values: dict[str, Any]) -> dict:
    path = os.environ.get("FW_P2V_COMFYUI_WORKFLOW", "").strip()
    if not path:
        raise PermanentError(
            "FW_P2V_VIDEO_BACKEND=comfyui needs FW_P2V_COMFYUI_WORKFLOW "
            "(a workflow saved from ComfyUI with 'Save (API Format)')"
        )
    try:
        with open(path, encoding="utf-8") as fh:
            wf = json.load(fh)
    except (OSError, ValueError) as exc:
        raise PermanentError(f"cannot read the ComfyUI workflow {path}: {exc}") from exc
    found: set[str] = set()

    def sub(v: Any) -> Any:
        if isinstance(v, dict):
            return {k: sub(x) for k, x in v.items()}
        if isinstance(v, list):
            return [sub(x) for x in v]
        if isinstance(v, str):
            for k, val in values.items():
                token = "{{" + k + "}}"
                if v == token:
                    # A whole-value placeholder keeps its type: ComfyUI wants
                    # the seed as a number, not "3".
                    found.add(k)
                    return val
                if token in v:
                    found.add(k)
                    v = v.replace(token, str(val))
        return v

    wf = sub(wf)
    missing = sorted({"image", "prompt"} - found)
    if missing:
        # Without these the model would animate the workflow's saved picture
        # or prompt, and every take would look plausible and be wrong.
        names = ", ".join("{{" + m + "}}" for m in missing)
        raise PermanentError(
            f"the ComfyUI workflow {path} has no {names} placeholder; "
            "put it where the value should go"
        )
    return wf


def _multipart(field: str, filename: str, data: bytes, extra: dict[str, str]) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    parts = []
    for k, v in extra.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
        )
    mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
        f"Content-Type: {mime}\r\n\r\n".encode()
        + data
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _comfyui_clip(
    picture: str, prompt: str, negative: str, seed: int, seconds: int, out: str, ctx: HandlerContext
) -> None:
    base = _comfy_url()
    with open(picture, "rb") as fh:
        body, ctype = _multipart("image", Path(picture).name, fh.read(), {"overwrite": "true"})
    up = json.loads(
        _http("POST", f"{base}/upload/image", body=body, headers={"Content-Type": ctype})
    )
    image_ref = up["name"] if not up.get("subfolder") else f"{up['subfolder']}/{up['name']}"
    wf = _comfy_workflow(
        {
            "image": image_ref,
            "prompt": prompt,
            "negative": negative,
            "seed": seed,
            "seconds": seconds,
        }
    )
    queued = _json(
        "POST", f"{base}/prompt", {"prompt": wf, "client_id": f"facetwork-{ctx.step_id or 'local'}"}
    )
    pid = (queued or {}).get("prompt_id")
    if not pid:
        raise RuntimeError(f"ComfyUI did not queue the prompt: {str(queued)[:300]}")
    ctx.step_log(f"queued on ComfyUI as {pid}")
    deadline = time.monotonic() + CLIP_TIMEOUT_MIN * 60
    next_beat = 0.0
    try:
        while True:
            ctx.raise_if_cancelled()
            if time.monotonic() > deadline:
                raise TimeoutError(f"ComfyUI prompt {pid} took longer than {CLIP_TIMEOUT_MIN} min")
            hist = (_json("GET", f"{base}/history/{pid}") or {}).get(pid)
            if hist:
                status = hist.get("status") or {}
                if status.get("status_str") == "error":
                    raise RuntimeError(
                        f"ComfyUI failed prompt {pid}: {str(status.get('messages'))[-800:]}"
                    )
                if status.get("completed", True):
                    break
            if time.monotonic() >= next_beat:
                ctx.heartbeat(progress_message=f"ComfyUI prompt {pid}")
                next_beat = time.monotonic() + HEARTBEAT_S
            time.sleep(COMFY_POLL_S)
    except (HandlerCancelled, TimeoutError):
        _comfy_cancel(base, pid)
        raise
    ref = _comfy_output(hist)
    if ref is None:
        raise PermanentError(
            f"ComfyUI prompt {pid} finished but produced no video; does the workflow end in a "
            "node that saves one (e.g. VHS Video Combine, SaveWEBM)?"
        )
    query = urllib.parse.urlencode(
        {
            "filename": ref["filename"],
            "subfolder": ref.get("subfolder", ""),
            "type": ref.get("type", "output"),
        }
    )
    data = _http("GET", f"{base}/view?{query}", timeout=600)
    with open(out, "wb") as fh:
        fh.write(data)


_VIDEO_EXT = (".mp4", ".webm", ".mov", ".mkv", ".gif", ".webp")


def _comfy_output(hist: dict) -> dict | None:
    """The first video file among a finished prompt's outputs.

    Video-saving nodes report under different keys ("gifs" for VideoHelperSuite,
    "videos" or "images" for others), so look at all of them and go by the
    file extension.
    """
    for node in (hist.get("outputs") or {}).values():
        for key in ("videos", "gifs", "images", "animated"):
            for item in node.get(key) or []:
                name = str(item.get("filename", "")) if isinstance(item, dict) else ""
                if name.lower().endswith(_VIDEO_EXT):
                    return item
    return None


def _comfy_cancel(base: str, pid: str) -> None:
    """Take our prompt off ComfyUI's queue; interrupt it only if it is the one running.

    ComfyUI's /interrupt stops whatever is running, so calling it blindly could
    kill someone else's generation on a shared machine.
    """
    try:
        _json("POST", f"{base}/queue", {"delete": [pid]})
        q = _json("GET", f"{base}/queue") or {}
        if any(len(item) > 1 and item[1] == pid for item in q.get("queue_running") or []):
            _http("POST", f"{base}/interrupt", body=b"")
    except Exception as exc:  # noqa: BLE001 - best effort while already unwinding
        log.warning("could not cancel ComfyUI prompt %s: %s", pid, exc)


# --------------------------------------------------------------------------
# ContactSheet, PickTake, Finish
# --------------------------------------------------------------------------


def contact_sheet(params: dict) -> dict:
    ctx = HandlerContext.from_payload(params)
    clips = [str(c) for c in (params.get("clips") or [])]
    out_dir = _require(params, "out_dir")
    if not clips:
        raise PermanentError("no takes to show")
    ffmpeg = _ffmpeg()
    sheets = Path(out_dir) / "sheets"
    sheets.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256("\n".join(clips).encode()).hexdigest()[:10]
    sheet = sheets / f"takes-{key}.jpg"
    inputs: list[str] = []
    for c in clips:
        # A frame from the middle of each take: the first frame of an
        # image-to-video clip is the input picture, the same in every take.
        meta = _read_sidecar(c)
        at = max(0.0, float(meta.get("seconds") or 2) / 2)
        inputs += ["-ss", f"{at:.2f}", "-i", c]
    chains = "".join(f"[{i}:v]scale=-2:240,setsar=1[t{i}];" for i in range(len(clips)))
    joined = "".join(f"[t{i}]" for i in range(len(clips)))
    tail = f"{joined}hstack=inputs={len(clips)}[out]" if len(clips) > 1 else "[t0]null[out]"
    _run(
        [
            ffmpeg,
            "-y",
            "-loglevel",
            "error",
            *inputs,
            "-filter_complex",
            chains + tail,
            "-map",
            "[out]",
            "-frames:v",
            "1",
            "-q:v",
            "3",
            str(sheet),
        ],
        ctx,
        what="contact sheet",
        timeout_s=300,
    )
    lines = [
        f"{len(clips)} take(s). Contact sheet, left to right = take 1..{len(clips)}:",
        f"  {sheet}",
        "",
    ]
    for i, c in enumerate(clips, 1):
        meta = _read_sidecar(c)
        lines.append(
            f"  {i}. {c}  (seed {meta.get('seed', '?')}, {meta.get('video_backend', '?')})"
        )
    lines += ["", "Approve with the take's NUMBER as the comment (e.g. 3). Reject to finish none."]
    ctx.step_log(f"contact sheet of {len(clips)} take(s): {sheet}")
    return {"sheet": str(sheet), "listing": "\n".join(lines)}


def pick_take(params: dict) -> dict:
    clips = [str(c) for c in (params.get("clips") or [])]
    choice = str(params.get("choice") or "").strip()
    if not clips:
        raise PermanentError("no takes to pick from")
    m = re.search(r"\d+", choice)
    if m is None:
        if len(clips) == 1:
            return {"clip": clips[0], "take": 1}
        # Not take 1 by default: a person approved without saying which, and a
        # guess would finish a take nobody chose.
        raise PermanentError(
            f"the approval comment {choice!r} names no take; there are {len(clips)}. "
            "Re-run from the approval step and approve with a number, e.g. 2."
        )
    n = int(m.group(0))
    if not 1 <= n <= len(clips):
        raise PermanentError(f"take {n} does not exist; there are {len(clips)} (1..{len(clips)})")
    return {"clip": clips[n - 1], "take": n}


def _run_mode(meta: dict) -> str:
    """live / mock / mixed, from what actually made the clip and its prompt."""
    stand_ins = [meta.get("video_backend") == "stub", meta.get("prompt_backend") == "stub"]
    if all(stand_ins):
        return "mock"
    return "mixed" if any(stand_ins) else "live"


def finish(params: dict) -> dict:
    ctx = HandlerContext.from_payload(params)
    clip = _require(params, "clip")
    out_dir = _require(params, "out_dir")
    music = str(params.get("music") or "").strip()
    upscale = _int(params, "upscale", 2)
    if upscale < 1:
        raise PermanentError(f"upscale must be 1 or more, got {upscale}")
    if not os.path.isfile(clip):
        raise PermanentError(f"clip does not exist: {clip}")
    if music and not os.path.isfile(music):
        raise PermanentError(f"music does not exist: {music}")
    ffmpeg = _ffmpeg()
    meta = _read_sidecar(clip)
    final = Path(out_dir) / "final"
    final.mkdir(parents=True, exist_ok=True)
    tag = f"x{upscale}" + (f"-music{_sha256(music)[:8]}" if music else "")
    video = final / f"{Path(clip).stem}-{tag}.mp4"
    if not (video.exists() and _read_sidecar(str(video))):
        tmp = video.with_name(f".{video.stem}.{uuid.uuid4().hex}.mp4")
        # lanczos scaling stands in for a real upscaler (Real-ESRGAN, a video
        # upscaling model): swap this command for one and nothing else changes.
        cmd = [ffmpeg, "-y", "-loglevel", "error", "-i", clip]
        if music:
            cmd += ["-i", music, "-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-shortest"]
        cmd += [
            "-vf",
            f"scale=iw*{upscale}:ih*{upscale}:flags=lanczos",
            "-c:v",
            "libx264",
            "-crf",
            "18",
            "-preset",
            "medium",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            str(tmp),
        ]
        try:
            with ctx.stage("finish", timeout_ms=CLIP_TIMEOUT_MIN * 60_000):
                _run(cmd, ctx, what="finishing", timeout_s=CLIP_TIMEOUT_MIN * 60)
            os.replace(tmp, video)
        finally:
            if tmp.exists():
                tmp.unlink()
        _write_sidecar(
            str(video),
            {
                "kind": "final video",
                "from_take": clip,
                "take": meta,
                "upscale": upscale,
                "music": music,
                "music_sha256": _sha256(music) if music else "",
                "sha256": _sha256(str(video)),
            },
        )
    width, height = _probe(str(video))
    mode = _run_mode(meta)
    ctx.step_log(f"final video {width}x{height} ({mode}): {video}", level="success")
    return {"video": str(video), "run_mode": mode, "width": width, "height": height}


# --------------------------------------------------------------------------
# registration
# --------------------------------------------------------------------------

_DISPATCH = {
    f"{NAMESPACE}.Prepare": prepare,
    f"{NAMESPACE}.DescribePicture": describe_picture,
    f"{NAMESPACE}.WriteMotionPrompt": write_motion_prompt,
    f"{NAMESPACE}.GenerateClip": generate_clip,
    f"{NAMESPACE}.ContactSheet": contact_sheet,
    f"{NAMESPACE}.PickTake": pick_take,
    f"{NAMESPACE}.Finish": finish,
}

#: Facets that wait on a model or a long encode: no per-handler timeout, the
#: stage budget and the LLM timeout bound them instead.
_LONG = {
    f"{NAMESPACE}.GenerateClip",
    f"{NAMESPACE}.Finish",
    f"{NAMESPACE}.DescribePicture",
    f"{NAMESPACE}.WriteMotionPrompt",
}


def handle(payload: dict) -> dict:
    """RegistryRunner dispatch entrypoint."""
    facet_name = payload["_facet_name"]
    handler = _DISPATCH.get(facet_name)
    if handler is None:
        raise ValueError(f"Unknown facet: {facet_name}")
    return handler(payload)


def register_handlers(runner) -> None:
    """Register every facet with a RegistryRunner."""
    for facet_name in _DISPATCH:
        runner.register_handler(
            facet_name=facet_name,
            module_uri=f"file://{os.path.abspath(__file__)}",
            entrypoint="handle",
            timeout_ms=0 if facet_name in _LONG else 300_000,
        )


def register_p2v_handlers(poller) -> None:
    """Register every facet with an AgentPoller."""
    for fqn, func in _DISPATCH.items():
        poller.register(fqn, func)
