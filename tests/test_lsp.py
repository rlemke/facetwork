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

"""The FFL language server.

Two layers are tested separately because they fail differently. The analysis
functions can be wrong about FFL; the JSON-RPC layer can be wrong about the
protocol, and a protocol bug looks to the user like "the extension does
nothing" — no error, no diagnostics, no clue. The framing is hand-rolled (no
pygls, to keep lark the compiler's only runtime dependency), so it is exercised
end to end over real byte streams rather than by calling handlers directly.
"""

from __future__ import annotations

import io
import json

import pytest

from facetwork.lsp import LanguageServer, diagnostics_for, facet_completions, hover_for

GOOD = """
namespace demo {
    event facet Fetch(code: String) => (path: String, count: Int)
    workflow W(code: String) => (n: Int) andThen {
        fetched = Fetch(code = $.code)
        yield W(n = fetched.count)
    }
}
"""

BAD = """
namespace demo {
    event facet Fetch(code: String) => (path: String, count: Int)
    workflow W(code: String) => (n: Int) andThen {
        fetched = Fetch(code = $.code)
        yield W(n = fetchd.count)
    }
}
"""


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------


def test_valid_source_reports_nothing():
    assert diagnostics_for(GOOD) == []


def test_a_bad_reference_is_reported_with_its_rule_id_and_docs():
    diags = diagnostics_for(BAD)
    assert len(diags) == 1
    d = diags[0]
    assert d["code"] == "REF_UNDEFINED_STEP"
    assert d["severity"] == 1
    assert d["codeDescription"]["href"].endswith("REF_UNDEFINED_STEP")
    assert "did you mean 'fetched'?" in d["message"]


def test_positions_are_zero_based():
    """LSP counts from 0, the compiler from 1.

    Getting this wrong puts every squiggle one line off, which reads as a broken
    extension rather than as an off-by-one.
    """
    d = diagnostics_for(BAD)[0]
    # 'fetchd' is on source line 6, so LSP line 5.
    assert d["range"]["start"]["line"] == 5
    assert d["range"]["start"]["character"] >= 0


def test_a_syntax_error_is_a_diagnostic_not_a_crash():
    """Half-typed source is the normal state of a file being edited."""
    diags = diagnostics_for("namespace demo { workflow W( }")
    assert diags and diags[0]["code"] == "PARSE_ERROR"


def test_unparseable_source_still_offers_no_completions_rather_than_raising():
    assert facet_completions("namespace demo { workflow W( }") == []


def test_completions_carry_the_signature():
    labels = {c["label"]: c["detail"] for c in facet_completions(GOOD)}
    assert labels["Fetch"] == "(code: String) => (path: String, count: Int)"
    assert "W" in labels


def test_hover_on_a_facet_shows_its_signature():
    # line 2 (0-based), column 16 — the `Fetch` in its declaration.
    text = hover_for(GOOD, 2, 16)
    assert text and "Fetch(code: String)" in text


def test_hover_works_at_the_call_site_too():
    """Where it is actually wanted: reading someone else's workflow and asking
    "what does this facet take?" without navigating to the declaration."""
    text = hover_for(GOOD, 4, 20)
    assert text and "event facet" in text


def test_hover_on_a_parameter_name_says_nothing():
    """Silence beats guessing. A parameter is not a facet, and returning the
    enclosing facet's card here would be confidently wrong."""
    assert hover_for(GOOD, 2, 22) is None


def test_hover_on_a_bad_line_prefers_the_rule_doc():
    """When something is wrong here, the rule doc is what the author needs —
    not the signature of whatever token is under the cursor."""
    text = hover_for(BAD, 5, 22)
    assert text and "REF_UNDEFINED_STEP" in text


# ---------------------------------------------------------------------------
# The protocol, over real byte streams
# ---------------------------------------------------------------------------


def _frame(payload: dict) -> bytes:
    body = json.dumps(payload).encode()
    return f"Content-Length: {len(body)}\r\n\r\n".encode() + body


def _run(messages: list[dict]) -> list[dict]:
    """Feed framed messages to a server and decode everything it writes back."""
    stdin = io.BytesIO(b"".join(_frame(m) for m in messages))
    stdout = io.BytesIO()
    server = LanguageServer(stdin, stdout)
    try:
        server.serve()
    except SystemExit:
        pass

    out, raw = [], stdout.getvalue()
    while b"Content-Length:" in raw:
        header, _, rest = raw.partition(b"\r\n\r\n")
        length = int(header.split(b"Content-Length:")[1].split(b"\r\n")[0])
        out.append(json.loads(rest[:length]))
        raw = rest[length:]
    return out


def test_initialize_advertises_the_capabilities_it_implements():
    replies = _run([{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}])
    caps = replies[0]["result"]["capabilities"]
    assert caps["textDocumentSync"] == 1
    assert caps["hoverProvider"] is True
    assert "completionProvider" in caps


def test_opening_a_document_publishes_diagnostics():
    replies = _run(
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {"textDocument": {"uri": "file:///a.ffl", "text": BAD}},
            },
        ]
    )
    published = [r for r in replies if r.get("method") == "textDocument/publishDiagnostics"]
    assert published, "no diagnostics were published on open"
    assert published[0]["params"]["diagnostics"][0]["code"] == "REF_UNDEFINED_STEP"


def test_editing_republishes_against_the_new_text():
    replies = _run(
        [
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {"textDocument": {"uri": "file:///a.ffl", "text": BAD}},
            },
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didChange",
                "params": {
                    "textDocument": {"uri": "file:///a.ffl"},
                    "contentChanges": [{"text": GOOD}],
                },
            },
        ]
    )
    published = [r for r in replies if r.get("method") == "textDocument/publishDiagnostics"]
    assert len(published) == 2
    assert published[0]["params"]["diagnostics"], "the broken version reported nothing"
    assert published[1]["params"]["diagnostics"] == [], "the fix did not clear the squiggle"


def test_closing_clears_the_diagnostics():
    """A closed file's problems must not linger in the panel as if still live."""
    replies = _run(
        [
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {"textDocument": {"uri": "file:///a.ffl", "text": BAD}},
            },
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didClose",
                "params": {"textDocument": {"uri": "file:///a.ffl"}},
            },
        ]
    )
    published = [r for r in replies if r.get("method") == "textDocument/publishDiagnostics"]
    assert published[-1]["params"]["diagnostics"] == []


def test_an_unknown_request_is_still_answered():
    """Leaving a request outstanding hangs some clients, which the user sees as
    a crashed server rather than an unimplemented method."""
    replies = _run([{"jsonrpc": "2.0", "id": 7, "method": "textDocument/formatting"}])
    assert replies and replies[0]["id"] == 7


def test_a_malformed_message_does_not_end_the_session():
    """One bad message must not take the server down mid-edit."""
    replies = _run(
        [
            {"jsonrpc": "2.0", "method": "textDocument/didChange", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}},
        ]
    )
    assert any(r.get("id") == 2 for r in replies), "the server stopped after a bad message"


def test_exit_after_shutdown_is_a_clean_stop():
    with pytest.raises(SystemExit) as caught:
        stdin = io.BytesIO(
            _frame({"jsonrpc": "2.0", "id": 1, "method": "shutdown"})
            + _frame({"jsonrpc": "2.0", "method": "exit"})
        )
        LanguageServer(stdin, io.BytesIO()).serve()
    assert caught.value.code == 0


# ---------------------------------------------------------------------------
# Catalog requests (ffl/catalog*)
# ---------------------------------------------------------------------------


class _FakeCatalog:
    """Stands in for CatalogService; records what the server asked of it."""

    def __init__(self):
        self.saved = []

    def list_all(self):
        return [{"slug": "demo.a", "kind": "workflow"}, {"slug": "lib.b", "kind": "library"}]

    def search(self, query, kind=None):
        return [{"slug": "demo.a", "kind": "workflow", "query": query}]

    def get(self, slug, version=None):
        return None if slug == "missing" else {"slug": slug, "ffl_source": GOOD}

    def save(self, slug, **kw):
        from facetwork.catalog.service import SaveResult

        self.saved.append((slug, kw))
        if "broken" in kw["ffl_source"]:
            return SaveResult(ok=False, slug=slug, error="parse error at line 1")
        return SaveResult(ok=True, slug=slug, version=3)


def _run_catalog(messages, factory):
    from facetwork.lsp import CatalogRequests

    stdin = io.BytesIO(b"".join(_frame(m) for m in messages))
    stdout = io.BytesIO()
    server = LanguageServer(stdin, stdout, catalog=CatalogRequests(factory))
    server.serve()
    server._pool.shutdown(wait=True)  # catalog replies come from a worker
    out, raw = [], stdout.getvalue()
    while b"Content-Length:" in raw:
        header, _, rest = raw.partition(b"\r\n\r\n")
        length = int(header.split(b"Content-Length:")[1].split(b"\r\n")[0])
        out.append(json.loads(rest[:length]))
        raw = rest[length:]
    return {r["id"]: r for r in out if "id" in r}


def _req(i, method, params):
    return {"jsonrpc": "2.0", "id": i, "method": method, "params": params}


def test_catalog_requests_reach_the_catalog():
    fake = _FakeCatalog()
    r = _run_catalog(
        [
            _req(1, "ffl/catalogSearch", {}),
            _req(2, "ffl/catalogSearch", {"kind": "library"}),
            _req(3, "ffl/catalogSearch", {"query": "osm"}),
            _req(4, "ffl/catalogGet", {"slug": "demo.a"}),
            _req(5, "ffl/catalogSave", {"slug": "demo.a", "source": GOOD, "tags": ["x"]}),
        ],
        lambda: fake,
    )
    assert [x["slug"] for x in r[1]["result"]] == ["demo.a", "lib.b"]
    assert [x["slug"] for x in r[2]["result"]] == ["lib.b"]
    assert r[3]["result"][0]["query"] == "osm"
    assert r[4]["result"]["ffl_source"] == GOOD
    assert r[5]["result"]["version"] == 3
    assert fake.saved[0][1]["tags"] == ["x"] and fake.saved[0][1]["author"] == "editor"


def test_catalog_failures_are_errors_not_empty_results():
    """An unreachable catalog must not look like an empty one."""

    def down():
        raise ConnectionError("no route to the database host")

    r = _run_catalog([_req(1, "ffl/catalogSearch", {})], down)
    assert "result" not in r[1]
    assert "cannot reach the workflow catalog" in r[1]["error"]["message"]

    fake = _FakeCatalog()
    r = _run_catalog(
        [
            _req(1, "ffl/catalogGet", {"slug": "missing"}),
            _req(2, "ffl/catalogSave", {"slug": "s", "source": "broken"}),
            _req(3, "ffl/catalogGet", {}),
        ],
        lambda: fake,
    )
    assert "no catalog entry" in r[1]["error"]["message"]
    assert "parse error" in r[2]["error"]["message"]
    assert "needs a slug" in r[3]["error"]["message"]


def test_initialize_advertises_the_catalog_methods():
    r = _run_catalog([_req(1, "initialize", {})], _FakeCatalog)
    assert "ffl/catalogSave" in r[1]["result"]["capabilities"]["experimental"]["fflCatalog"]


# -- workspace: the files a `use` refers to ----------------------------------


def _write_ws(tmp_path):
    lib = tmp_path / "lib.ffl"
    lib.write_text(
        "namespace shared.types {\n"
        "    schema Thing {\n        name: String\n    }\n"
        "    event facet Make(name: String) => (thing: Thing)\n"
        "}\n"
    )
    app = tmp_path / "app.ffl"
    app.write_text(
        "namespace app.flows {\n"
        "    use shared.types\n"
        "    workflow Go(name: String) => (thing: Thing) andThen {\n"
        "        m = shared.types.Make(name = $.name)\n"
        "        yield Go(thing = m.thing)\n"
        "    }\n"
        "}\n"
    )
    return lib, app


def test_diagnostics_resolve_used_namespaces_from_the_workspace(tmp_path):
    from facetwork.lsp import Workspace

    _, app = _write_ws(tmp_path)
    alone = diagnostics_for(app.read_text())
    assert any(d.get("code") == "USE_UNKNOWN_NAMESPACE" for d in alone)
    resolved = diagnostics_for(app.read_text(), app.resolve(), Workspace([tmp_path]))
    assert resolved == []


def test_workspace_diagnostics_still_report_this_files_errors(tmp_path):
    from facetwork.lsp import Workspace

    _, app = _write_ws(tmp_path)
    bad = app.read_text().replace("shared.types.Make(", "shared.types.Mak(")
    diags = diagnostics_for(bad, app.resolve(), Workspace([tmp_path]))
    assert [d.get("code") for d in diags] == ["REF_UNKNOWN_FACET"]
    assert diags[0]["range"]["start"]["line"] == 3


def test_a_librarys_own_errors_stay_in_the_library(tmp_path):
    from facetwork.lsp import Workspace

    _, app = _write_ws(tmp_path)
    # a second file of the same namespace, with an error of its own
    (tmp_path / "lib2.ffl").write_text(
        "namespace shared.types {\n"
        "    workflow Broken(name: String) => (x: String) andThen {\n"
        "        y = shared.types.Nope(name = $.name)\n"
        "    }\n"
        "}\n"
    )
    assert diagnostics_for(app.read_text(), app.resolve(), Workspace([tmp_path])) == []


def test_check_workspace_request_lists_every_file(tmp_path):
    _, app = _write_ws(tmp_path)
    (tmp_path / "broken.ffl").write_text("namespace x {\n    facet (\n}\n")
    out = _run(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"rootUri": tmp_path.as_uri()},
            },
            {"jsonrpc": "2.0", "id": 2, "method": "ffl/checkWorkspace", "params": {}},
        ]
    )
    reply = [m for m in out if m.get("id") == 2][0]["result"]
    by_name = {f["uri"].rsplit("/", 1)[-1]: f["diagnostics"] for f in reply["files"]}
    assert by_name["app.ffl"] == [] and by_name["lib.ffl"] == []
    assert by_name["broken.ffl"][0]["code"] == "PARSE_ERROR"


# -- handler scaffolds (code actions) ----------------------------------------

_SCAF_SRC = """namespace demo.Text {
    /**
     * Count the words.
     * @param path Where the document is
     */
    event facet CountWords(path: String, top: Int) => (n: Long)

    facet Plain(a: String)
}
"""


def _scaffold_session(tmp_path, *, line, lang="java", show=True, extra=None):
    ffl = tmp_path / "text.ffl"
    ffl.write_text(_SCAF_SRC)
    uri = ffl.as_uri()
    caps = {"window": {"showDocument": {"support": True}}} if show else {}
    msgs = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"rootUri": tmp_path.as_uri(), "capabilities": caps},
        },
        {
            "jsonrpc": "2.0",
            "method": "textDocument/didOpen",
            "params": {"textDocument": {"uri": uri, "text": _SCAF_SRC}},
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "textDocument/codeAction",
            "params": {
                "textDocument": {"uri": uri},
                "range": {
                    "start": {"line": line, "character": 0},
                    "end": {"line": line, "character": 0},
                },
                "context": {"diagnostics": []},
            },
        },
    ]
    return uri, msgs + (extra(uri) if extra else [])


def test_initialize_advertises_code_actions_and_the_scaffold_command():
    caps = _run([{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}])[0]["result"][
        "capabilities"
    ]
    assert caps["codeActionProvider"] == {"codeActionKinds": ["refactor"]}
    assert caps["executeCommandProvider"]["commands"] == ["ffl.scaffoldHandler"]


@pytest.mark.parametrize("line", [1, 3, 5])  # the doc comment, its @param, the signature
def test_an_event_facet_offers_a_handler_in_each_language(tmp_path, line):
    _, msgs = _scaffold_session(tmp_path, line=line)
    actions = next(r for r in _run(msgs) if r.get("id") == 2)["result"]
    assert [a["title"] for a in actions] == [
        "Generate Python handler for CountWords",
        "Generate Java handler for CountWords",
        "Generate Scala handler for CountWords",
    ]
    assert actions[1]["command"]["arguments"][0]["lang"] == "java"
    assert not any("disabled" in a for a in actions)


@pytest.mark.parametrize("line", [0, 7])  # the namespace line; a plain facet
def test_elsewhere_there_is_nothing_to_generate(tmp_path, line):
    _, msgs = _scaffold_session(tmp_path, line=line)
    assert next(r for r in _run(msgs) if r.get("id") == 2)["result"] == []


def _execute(lang):
    return lambda uri: [
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "workspace/executeCommand",
            "params": {
                "command": "ffl.scaffoldHandler",
                "arguments": [{"uri": uri, "line": 5, "lang": lang}],
            },
        },
        # the editor's reply to showDocument must not be mistaken for a request
        {"jsonrpc": "2.0", "id": "srv-1", "result": {"success": True}},
    ]


def test_the_command_writes_the_scaffold_and_opens_the_handler(tmp_path):
    _, msgs = _scaffold_session(tmp_path, line=5, extra=_execute("java"))
    replies = _run(msgs)
    result = next(r for r in replies if r.get("id") == 3)["result"]
    handler = tmp_path / "scaffold/CountWords/java/src/main/java/demo/text/CountWordsHandler.java"
    assert handler.is_file()
    assert 'int top = ((Number) params.get("top")).intValue();' in handler.read_text()
    assert result["handler"] == handler.as_uri()
    assert (tmp_path / "scaffold/CountWords/java/pom.xml").is_file()
    shown = [r for r in replies if r.get("method") == "window/showDocument"]
    assert shown and shown[0]["params"]["uri"] == handler.as_uri()
    assert any(r.get("method") == "window/showMessage" for r in replies)
    # nothing answered the client's own response
    assert len([r for r in replies if r.get("id") == "srv-1"]) == 1


def test_the_command_never_overwrites_and_the_action_then_says_why(tmp_path):
    handler = tmp_path / "scaffold/CountWords/python/count_words_handler.py"
    handler.parent.mkdir(parents=True)
    handler.write_text("# my work")
    _, msgs = _scaffold_session(tmp_path, line=5, extra=_execute("python"))
    replies = _run(msgs)
    assert handler.read_text() == "# my work"
    result = next(r for r in replies if r.get("id") == 3)["result"]
    assert str(handler) in result["kept"]
    # all python files now exist, so a fresh code action is disabled with a reason
    _, msgs2 = _scaffold_session(tmp_path, line=5)
    actions = next(r for r in _run(msgs2) if r.get("id") == 2)["result"]
    assert "already generated" in actions[0]["disabled"]["reason"]
    assert "disabled" not in actions[1]


def test_scaffold_dir_comes_from_initialization_options(tmp_path):
    out = tmp_path / "elsewhere"

    def extra(uri):
        return _execute("python")(uri)

    _, msgs = _scaffold_session(tmp_path, line=5, extra=extra)
    msgs[0]["params"]["initializationOptions"] = {"scaffoldDir": str(out)}
    _run(msgs)
    assert (out / "CountWords/python/count_words_handler.py").is_file()
    assert not (tmp_path / "scaffold").exists()


# -- New Handler form (ffl/newEventFacet, ffl/types) --------------------------


def _new_facet(tmp_path, form, text=_SCAF_SRC, open_doc=True):
    ffl = tmp_path / "text.ffl"
    if text is not None:
        ffl.write_text(text)
    uri = ffl.as_uri()
    msgs = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"rootUri": tmp_path.as_uri(), "capabilities": {}},
        }
    ]
    if open_doc and text is not None:
        msgs.append(
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {"textDocument": {"uri": uri, "text": text}},
            }
        )
    msgs.append(
        {"jsonrpc": "2.0", "id": 2, "method": "ffl/newEventFacet", "params": {"uri": uri, **form}}
    )
    msgs.append({"jsonrpc": "2.0", "id": 3, "method": "ffl/types", "params": {"uri": uri}})
    replies = _run(msgs)
    return next(r for r in replies if r.get("id") == 2), next(
        r for r in replies if r.get("id") == 3
    )


_FORM = {
    "namespace": "demo.Text",
    "name": "Shout",
    "doc": "Upper-case the text.",
    "params": [{"name": "text", "type": "String", "doc": "what to shout"}],
    "returns": [{"name": "loud", "type": "String"}],
    "effect": "pure",
}


def test_new_event_facet_goes_inside_its_namespace_and_scaffolds_from_there(tmp_path):
    reply, types = _new_facet(tmp_path, _FORM)
    plan = reply["result"]
    assert plan["problems"] == []
    assert plan["qualified_name"] == "demo.Text.Shout"
    src = plan["source"]
    assert 'event facet Shout(text: String) => (loud: String) with Effect(kind = "pure")' in src
    assert "@param text what to shout" in src
    assert src.rstrip().endswith("}") and src.count("namespace demo.Text") == 1
    # the line it reports is where the code action finds the new facet
    from facetwork.lsp import event_facet_at

    assert event_facet_at(src, plan["facet_line"])[0] == "demo.Text.Shout"
    assert types["result"]["namespaces"] == ["demo.Text"]
    assert "String" in types["result"]["builtins"]


def test_new_event_facet_in_a_new_file(tmp_path):
    reply, _ = _new_facet(tmp_path, _FORM, text=None)
    assert reply["result"]["source"].startswith("namespace demo.Text {")


def test_new_event_facet_reports_an_unknown_type_instead_of_inserting_it(tmp_path):
    form = dict(_FORM, returns=[{"name": "loud", "type": "NoSuchSchema"}])
    plan = _new_facet(tmp_path, form)[0]["result"]
    assert plan["problems"], "an unknown type must come back as a problem"


@pytest.mark.parametrize(
    "bad, words",
    [
        ({"name": "CountWords"}, "already declares"),
        ({"name": "bad name"}, "not a name"),
        ({"params": [{"name": "a", "type": "Str ing"}]}, "invalid type"),
        ({"effect": "sometimes"}, "effect must be"),
    ],
)
def test_new_event_facet_rejects_a_bad_form_with_the_reason(tmp_path, bad, words):
    reply, _ = _new_facet(tmp_path, dict(_FORM, **bad))
    assert words in reply["error"]["message"]
