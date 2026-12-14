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

"""Tests for the picture-to-video example.

Three layers:

* the pure parts (choosing a take, reading an LLM's reply, filling a command);
* each backend against something that behaves like the real thing: ffmpeg for
  the stand-in, a fake OpenAI-compatible server, a fake ComfyUI, a command;
* the whole workflow, run in memory through the real evaluator: three takes,
  one fails, a person picks one, it is finished and a manifest is written.

The ffmpeg tests skip themselves on a host without ffmpeg.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from facetwork.runtime.errors import PermanentError

_ROOT = Path(__file__).resolve().parents[1]
_HANDLER = _ROOT / "handlers" / "p2v_handlers.py"
FFL = _ROOT / "ffl" / "picture_to_video.ffl"


def _load():
    spec = importlib.util.spec_from_file_location("p2v_handlers_under_test", _HANDLER)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


p2v = _load()

FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg/ffprobe not installed on this host")


@pytest.fixture(autouse=True)
def _no_backends(monkeypatch):
    """Every test starts with nothing configured: the stand-ins."""
    for var in (
        "FW_P2V_LLM_URL",
        "FW_P2V_LLM_MODEL",
        "FW_P2V_VISION_MODEL",
        "FW_P2V_VIDEO_BACKEND",
        "FW_P2V_VIDEO_COMMAND",
        "FW_P2V_COMFYUI_URL",
        "FW_P2V_COMFYUI_WORKFLOW",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(p2v, "COMFY_POLL_S", 0.01)


@pytest.fixture
def picture(tmp_path):
    if not FFMPEG:
        pytest.skip("ffmpeg/ffprobe not installed on this host")
    pic = tmp_path / "harbour.png"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x480",
            "-frames:v",
            "1",
            str(pic),
        ],
        check=True,
    )
    return str(pic)


def _dims(path: str) -> tuple[int, int]:
    return p2v._probe(path)


# --- the FFL itself ---------------------------------------------------------


def test_the_ffl_compiles_and_validates():
    from facetwork import emit_dict, parse
    from facetwork.ast_utils import find_workflow
    from facetwork.validator import validate

    ast = parse(FFL.read_text())
    result = validate(ast)
    assert not result.errors, [str(e) for e in result.errors]
    program = emit_dict(ast)
    for wf in ("pic2video.PictureToVideo", "pic2video.PreviewTakes"):
        assert find_workflow(program, wf) is not None


def test_every_event_facet_has_a_handler():
    """A facet without a handler would leave its task pending for ever."""
    declared = set()
    for line in FFL.read_text().splitlines():
        line = line.strip()
        if line.startswith("event facet "):
            declared.add("pic2video." + line.split()[2].split("(")[0])
    assert declared == set(p2v._DISPATCH)


# --- the pure parts ---------------------------------------------------------


@pytest.mark.parametrize(("choice", "take"), [("2", 2), ("take 3, the pan", 3), ("#1", 1)])
def test_pick_take_reads_the_number(choice, take):
    out = p2v.pick_take({"clips": ["a", "b", "c"], "choice": choice})
    assert out == {"clip": "abc"[take - 1], "take": take}


def test_pick_take_refuses_to_guess():
    with pytest.raises(PermanentError, match="names no take"):
        p2v.pick_take({"clips": ["a", "b"], "choice": "looks good"})


def test_pick_take_with_one_take_needs_no_number():
    assert p2v.pick_take({"clips": ["only"], "choice": ""}) == {"clip": "only", "take": 1}


def test_pick_take_out_of_range():
    with pytest.raises(PermanentError, match="does not exist"):
        p2v.pick_take({"clips": ["a", "b"], "choice": "5"})


def test_prompt_is_read_from_fenced_json():
    text = 'Sure!\n```json\n{"prompt": "waves roll in", "negative": "text"}\n```'
    assert p2v._parse_prompt(text) == ("waves roll in", "text")


def test_a_reply_that_is_not_json_becomes_the_prompt():
    prompt, negative = p2v._parse_prompt("waves roll in slowly")
    assert prompt == "waves roll in slowly"
    assert negative == p2v._DEFAULT_NEGATIVE


def test_command_placeholders_survive_braces_in_the_prompt():
    argv = p2v._fill(
        ["gen", "--prompt", "{prompt}", "--out", "{out}"],
        {"prompt": "a {weird} prompt {out}", "out": "/x.mp4"},
    )
    assert argv == ["gen", "--prompt", "a {weird} prompt /x.mp4", "--out", "/x.mp4"]


@pytest.mark.parametrize(
    ("video", "prompt", "mode"),
    [
        ("stub", "stub", "mock"),
        ("comfyui", "stub", "mixed"),
        ("stub", "llm", "mixed"),
        ("comfyui", "llm", "live"),
    ],
)
def test_run_mode_comes_from_what_made_the_clip(video, prompt, mode):
    assert p2v._run_mode({"video_backend": video, "prompt_backend": prompt}) == mode


def test_unknown_video_backend_is_permanent(monkeypatch):
    monkeypatch.setenv("FW_P2V_VIDEO_BACKEND", "sora")
    with pytest.raises(PermanentError, match="stub, comfyui or command"):
        p2v._video_backend()


def test_llm_url_without_a_model_is_permanent(monkeypatch):
    monkeypatch.setenv("FW_P2V_LLM_URL", "http://127.0.0.1:1/v1")
    with pytest.raises(PermanentError, match="FW_P2V_LLM_MODEL"):
        p2v._llm()


# --- the stand-in, with real ffmpeg ------------------------------------------


@needs_ffmpeg
def test_prepare_copies_and_records_the_picture(picture, tmp_path):
    out = p2v.prepare({"image": picture, "out_dir": str(tmp_path / "run")})
    assert (out["width"], out["height"]) == (640, 480)
    meta = p2v._read_sidecar(out["picture"])
    assert meta["sha256"] == out["sha256"]
    assert meta["source_path"] == picture


@needs_ffmpeg
def test_stub_take_is_a_video_and_asking_again_reuses_it(picture, tmp_path):
    params = {
        "picture": picture,
        "prompt": "waves",
        "seed": 2,
        "seconds": 1,
        "out_dir": str(tmp_path),
        "prompt_backend": "stub",
    }
    first = p2v.generate_clip(dict(params))
    assert first["reused"] is False and first["backend"] == "stub"
    assert _dims(first["clip"]) == (768, 576)
    meta = p2v._read_sidecar(first["clip"])
    assert meta["seed"] == 2 and meta["prompt"] == "waves" and meta["video_backend"] == "stub"

    again = p2v.generate_clip(dict(params))
    assert again["reused"] is True and again["clip"] == first["clip"]

    other = p2v.generate_clip(dict(params, prompt="clouds"))
    assert other["clip"] != first["clip"], "a new prompt must not reuse the old take"


@needs_ffmpeg
def test_contact_sheet_and_finish(picture, tmp_path):
    clips = [
        p2v.generate_clip(
            {
                "picture": picture,
                "prompt": "p",
                "seed": s,
                "seconds": 1,
                "prompt_backend": "stub",
                "out_dir": str(tmp_path),
            }
        )["clip"]
        for s in (0, 1)
    ]
    sheet = p2v.contact_sheet({"clips": clips, "out_dir": str(tmp_path)})
    assert _dims(sheet["sheet"]) == (640, 240)  # two 320x240 frames side by side
    assert "1. " in sheet["listing"] and "2. " in sheet["listing"]

    music = tmp_path / "tone.wav"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=3",
            str(music),
        ],
        check=True,
    )
    done = p2v.finish(
        {"clip": clips[1], "music": str(music), "out_dir": str(tmp_path), "upscale": 2}
    )
    assert (done["width"], done["height"]) == (1536, 1152)
    assert done["run_mode"] == "mock"
    streams = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type",
            "-of",
            "csv=p=0",
            done["video"],
        ],
        capture_output=True,
        text=True,
    )
    assert sorted(streams.stdout.split()) == ["audio", "video"]


# --- the command backend ----------------------------------------------------


def test_command_backend_gets_every_value(tmp_path, monkeypatch):
    pic = tmp_path / "p.png"
    pic.write_bytes(b"not really a png")
    script = tmp_path / "gen.py"
    script.write_text(
        "import json, sys\nopen(sys.argv[-1], 'w').write(json.dumps(sys.argv[1:-1]))\n"
    )
    monkeypatch.setenv("FW_P2V_VIDEO_BACKEND", "command")
    monkeypatch.setenv(
        "FW_P2V_VIDEO_COMMAND",
        json.dumps(
            [sys.executable, str(script), "{image}", "{prompt}", "{seed}", "{seconds}", "{out}"]
        ),
    )
    monkeypatch.setattr(p2v, "_probe", lambda path: (0, 0))
    out = p2v.generate_clip(
        {
            "picture": str(pic),
            "prompt": "a {curly} sky",
            "seed": 7,
            "seconds": 3,
            "out_dir": str(tmp_path),
        }
    )
    assert json.loads(Path(out["clip"]).read_text()) == [str(pic), "a {curly} sky", "7", "3"]
    assert out["backend"] == "command"


def test_command_that_fails_is_retryable_not_permanent(tmp_path, monkeypatch):
    pic = tmp_path / "p.png"
    pic.write_bytes(b"x")
    monkeypatch.setenv("FW_P2V_VIDEO_BACKEND", "command")
    monkeypatch.setenv(
        "FW_P2V_VIDEO_COMMAND",
        json.dumps(
            [sys.executable, "-c", "import sys; print('CUDA out of memory'); sys.exit(3)", "{out}"]
        ),
    )
    with pytest.raises(RuntimeError, match="out of memory") as exc:
        p2v.generate_clip({"picture": str(pic), "prompt": "p", "seed": 1, "out_dir": str(tmp_path)})
    assert not isinstance(exc.value, PermanentError)
    assert not list((tmp_path / "takes").glob("*.mp4")), "a failed take must leave no clip"


# --- fake servers -----------------------------------------------------------


class _Server:
    """A tiny HTTP server in a thread, answering from a routing function."""

    def __init__(self, route):
        outer = self
        self.requests: list[tuple[str, str, bytes]] = []

        class H(BaseHTTPRequestHandler):
            def _answer(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                outer.requests.append((self.command, self.path, body))
                code, payload = route(self.command, self.path, body)
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _answer

            def log_message(self, *a):  # quiet
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


def test_llm_backend_sends_the_picture_and_reads_the_prompt(tmp_path, monkeypatch):
    pic = tmp_path / "p.jpg"
    pic.write_bytes(b"\xff\xd8 fake jpeg")
    replies = iter(
        [
            "A harbour at dusk with fishing boats.",
            '```json\n{"prompt": "boats rock gently, slow push in", "negative": "people"}\n```',
        ]
    )

    def route(method, path, body):
        assert path == "/v1/chat/completions"
        return 200, {"choices": [{"message": {"content": next(replies)}}]}

    srv = _Server(route)
    try:
        monkeypatch.setenv("FW_P2V_LLM_URL", srv.url + "/v1")
        monkeypatch.setenv("FW_P2V_LLM_MODEL", "llama3.1")
        monkeypatch.setenv("FW_P2V_VISION_MODEL", "llama3.2-vision")
        seen = p2v.describe_picture({"picture": str(pic)})
        motion = p2v.write_motion_prompt(
            {"description": seen["description"], "goal": "make it feel calm"}
        )
    finally:
        srv.close()
    assert seen == {
        "description": "A harbour at dusk with fishing boats.",
        "backend": "llm",
        "model": "llama3.2-vision",
    }
    assert motion["prompt"] == "boats rock gently, slow push in"
    assert motion["negative"] == "people" and motion["model"] == "llama3.1"
    first = json.loads(srv.requests[0][2])
    assert first["model"] == "llama3.2-vision"
    image_part = first["messages"][1]["content"][1]
    assert image_part["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_a_configured_llm_that_is_down_is_an_error_not_a_stand_in(tmp_path, monkeypatch):
    monkeypatch.setenv("FW_P2V_LLM_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("FW_P2V_LLM_MODEL", "llama3.1")
    with pytest.raises(RuntimeError, match="did not answer"):
        p2v.write_motion_prompt({"description": "d", "goal": "g"})


def test_comfyui_backend_round_trip(tmp_path, monkeypatch):
    pic = tmp_path / "p.png"
    pic.write_bytes(b"png bytes")
    wf = tmp_path / "wf.json"
    wf.write_text(
        json.dumps(
            {
                "1": {"class_type": "LoadImage", "inputs": {"image": "{{image}}"}},
                "2": {
                    "class_type": "Text",
                    "inputs": {"text": "{{prompt}}, cinematic", "neg": "{{negative}}"},
                },
                "3": {
                    "class_type": "Sampler",
                    "inputs": {"seed": "{{seed}}", "length": "{{seconds}}"},
                },
            }
        )
    )
    submitted: dict = {}
    polls = {"n": 0}

    def route(method, path, body):
        if path == "/upload/image":
            assert b'filename="p.png"' in body and b"png bytes" in body
            return 200, {"name": "p.png", "subfolder": "", "type": "input"}
        if path == "/prompt":
            submitted.update(json.loads(body))
            return 200, {"prompt_id": "abc"}
        if path == "/history/abc":
            polls["n"] += 1
            if polls["n"] < 2:
                return 200, {}
            return 200, {
                "abc": {
                    "status": {"status_str": "success", "completed": True},
                    "outputs": {
                        "9": {
                            "gifs": [
                                {"filename": "out_00001.mp4", "subfolder": "", "type": "output"}
                            ]
                        }
                    },
                }
            }
        if path.startswith("/view?"):
            assert "filename=out_00001.mp4" in path
            return 200, b"VIDEO BYTES"
        return 404, {"error": path}

    srv = _Server(route)
    try:
        monkeypatch.setenv("FW_P2V_VIDEO_BACKEND", "comfyui")
        monkeypatch.setenv("FW_P2V_COMFYUI_URL", srv.url)
        monkeypatch.setenv("FW_P2V_COMFYUI_WORKFLOW", str(wf))
        out = p2v.generate_clip(
            {
                "picture": str(pic),
                "prompt": "waves",
                "negative": "text",
                "seed": 42,
                "seconds": 5,
                "out_dir": str(tmp_path),
            }
        )
    finally:
        srv.close()
    assert Path(out["clip"]).read_bytes() == b"VIDEO BYTES"
    nodes = submitted["prompt"]
    assert nodes["1"]["inputs"]["image"] == "p.png"
    assert nodes["2"]["inputs"] == {"text": "waves, cinematic", "neg": "text"}
    assert nodes["3"]["inputs"] == {"seed": 42, "length": 5}, (
        "whole-value placeholders keep their type"
    )


def test_comfyui_workflow_without_an_image_placeholder_is_refused(tmp_path, monkeypatch):
    wf = tmp_path / "wf.json"
    wf.write_text(json.dumps({"2": {"inputs": {"text": "{{prompt}}"}}}))
    monkeypatch.setenv("FW_P2V_COMFYUI_WORKFLOW", str(wf))
    with pytest.raises(PermanentError, match=r"\{\{image\}\}"):
        p2v._comfy_workflow({"image": "x", "prompt": "y"})


# --- the whole workflow, in memory ------------------------------------------


def _drive(tmp_path, picture, decide, fail_seeds=()):
    """Run PictureToVideo to the end with the real handlers.

    Event steps are answered by calling their handler with the step's own
    parameters, as a runner would; the approval is answered by *decide*.
    """
    from facetwork import emit_dict, parse
    from facetwork.ast_utils import find_workflow
    from facetwork.handlers.provenance_handlers import handle_manifest
    from facetwork.runtime import Evaluator, ExecutionStatus, MemoryStore, Telemetry

    program = emit_dict(parse(FFL.read_text()))
    wf = find_workflow(program, "pic2video.PictureToVideo")
    store = MemoryStore()
    ev = Evaluator(persistence=store, telemetry=Telemetry(enabled=False))
    inputs = {
        "image": picture,
        "goal": "make the harbour feel calm",
        "seeds": [1, 2, 3],
        "seconds": 1,
        "out_dir": str(tmp_path / "run"),
    }
    result = ev.execute(wf, inputs=inputs, program_ast=program)
    handlers = dict(p2v._DISPATCH)
    handlers["fw.provenance.Manifest"] = handle_manifest
    answered: set[str] = set()
    for _ in range(100):
        if result.status != ExecutionStatus.PAUSED:
            return result, store
        waiting = [
            s
            for s in store.get_all_steps()
            if not s.is_terminal
            and str(s.id) not in answered
            and (s.facet_name in handlers or s.facet_name == "fw.human.Approve")
        ]
        assert waiting, "paused with nothing to answer"
        for s in waiting:
            answered.add(str(s.id))
            params = {n: a.value for n, a in s.attributes.params.items()}
            if s.facet_name == "fw.human.Approve":
                ev.continue_step(str(s.id), decide(params))
                continue
            if s.facet_name.endswith("GenerateClip") and params["seed"] in fail_seeds:
                ev.fail_step(str(s.id), f"CUDA out of memory (seed {params['seed']})")
                continue
            params["_facet_name"] = s.facet_name
            ev.continue_step(str(s.id), handlers[s.facet_name](params))
        result = ev.resume(result.workflow_id, wf, program, inputs)
    raise AssertionError("run did not settle")


@needs_ffmpeg
def test_whole_workflow_one_take_fails_a_person_picks_and_it_is_finished(tmp_path, picture):
    from facetwork.runtime import ExecutionStatus

    asked: dict = {}

    def decide(params):
        asked.update(params)
        return {"approved": True, "decided_by": "friend", "decided_at": 1, "comment": "2"}

    result, _store = _drive(tmp_path, picture, decide, fail_seeds={2})
    assert result.status == ExecutionStatus.COMPLETED, result
    out = result.outputs

    # Three takes asked for, one failed: two clips, one recorded gap.
    assert len(out["clips"]) == 2
    assert [f["item"] for f in out["failed"]] == [2]
    assert "out of memory" in out["failed"][0]["error"]
    # The approver was shown the takes, numbered.
    assert "1. " in asked["payload"] and "2. " in asked["payload"]
    # "2" is the second SURVIVING take: seed 3, since seed 2 failed.
    assert out["approved"] is True and out["decided_by"] == "friend"
    assert p2v._read_sidecar(out["video"])["take"]["seed"] == 3
    assert _dims(out["video"]) == (1536, 1152)
    # The manifest knows where the picture came from, and that this was a mock run.
    assert out["complete"] is True
    manifest = json.loads(Path(out["manifest"]).read_text())
    assert manifest["run"]["run_mode"] == "mock"
    assert manifest["inputs"][0]["source_path"] == picture


@needs_ffmpeg
def test_whole_workflow_rejected_finishes_nothing(tmp_path, picture):
    from facetwork.runtime import ExecutionStatus

    result, _store = _drive(
        tmp_path,
        picture,
        lambda p: {
            "approved": False,
            "decided_by": "friend",
            "decided_at": 1,
            "comment": "none are right",
        },
    )
    assert result.status == ExecutionStatus.COMPLETED, result
    out = result.outputs
    assert out["approved"] is False and out["video"] == "" and out["manifest"] == ""
    assert len(out["clips"]) == 3
    assert not (tmp_path / "run" / "final").exists()


def test_registration_covers_every_facet():
    class FakeRunner:
        def __init__(self):
            self.calls = []

        def register_handler(self, **kw):
            self.calls.append(kw)

    r = FakeRunner()
    p2v.register_handlers(r)
    assert {c["facet_name"] for c in r.calls} == set(p2v._DISPATCH)
    long = {c["facet_name"] for c in r.calls if c["timeout_ms"] == 0}
    assert "pic2video.GenerateClip" in long and "pic2video.PickTake" not in long
