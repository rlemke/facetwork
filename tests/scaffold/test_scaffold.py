"""Tests for the handler-gap scaffolder (facetwork.scaffold)."""

import json

import pytest

from facetwork.scaffold import (
    FacetSpec,
    detect_missing_facets,
    parse_pairs,
    scaffold_facet,
    scaffold_handler,
    scaffold_test,
)

WF = """namespace t {
    event facet DoX(a: String) => (b: String)
    workflow W(a: String = "x") => (b: String) andThen {
        d = DoX(a = $.a)
        yield W(b = d.b)
    }
}"""


def _program(src):
    from facetwork.ast import Program
    from facetwork.emitter import JSONEmitter
    from facetwork.parser import FFLParser

    merged = Program.merge([FFLParser().parse(src)])
    return json.loads(JSONEmitter(include_locations=False).emit(merged))


def test_parse_pairs():
    assert parse_pairs("a:String, b:Int") == [("a", "String"), ("b", "Int")]
    assert parse_pairs("x") == [("x", "String")]  # default type
    assert parse_pairs("") == []


def test_module_stem_is_acronym_aware():
    assert FacetSpec("osm.Filters.FilterGeoJSONByTagContains").module_stem == (
        "filter_geo_json_by_tag_contains_handler"
    )
    assert FacetSpec("ns.DoX").module_stem == "do_x_handler"


def test_detect_missing_facets():
    prog = _program(WF)
    # nothing registered -> the workflow's event facet is a gap
    assert detect_missing_facets(prog, "W", set()) == ["t.DoX"]
    # registered (qualified) -> no gap
    assert detect_missing_facets(prog, "W", {"t.DoX"}) == []
    # registered by short name -> no gap
    assert detect_missing_facets(prog, "W", {"DoX"}) == []


def test_scaffold_facet_declares_signature():
    spec = FacetSpec("ns.MyFilter", [("input_path", "String"), ("k", "String")], [("result", "R")])
    ffl = scaffold_facet(spec)
    assert "event facet MyFilter(input_path: String, k: String) => (result: R)" in ffl
    assert "namespace ns" in ffl  # placement hint


def test_scaffold_handler_is_valid_python_and_registers():
    spec = FacetSpec("ns.MyFilter", [("x", "String")], [("result", "R")])
    src = scaffold_handler(spec)
    ns: dict = {"__file__": "/tmp/my_filter_handler.py"}  # a real module has __file__
    exec(compile(src, "my_filter_handler.py", "exec"), ns)  # must be valid Python

    # body is a stub until implemented
    with pytest.raises(NotImplementedError):
        ns["handle"]({"x": "v"})

    # register_handlers wires the right facet name + entrypoint
    calls = []

    class _Runner:
        def register_handler(self, **kw):
            calls.append((kw["facet_name"], kw["entrypoint"]))

    ns["register_handlers"](_Runner())
    assert calls == [("ns.MyFilter", "handle")]


DEMO_FFL = """namespace demo.Text {
    schema Stats { words: Long }
    /**
     * Count the words.
     * @param path Where the document is
     * @return stats The counts
     */
    event facet CountWords(path: String, top: Int, tags: [String], prior: Stats) => (stats: Stats, n: Long)
    facet Plain(a: String)
}
"""


@pytest.fixture
def demo_ffl(tmp_path):
    p = tmp_path / "demo.ffl"
    p.write_text(DEMO_FFL)
    return p


def test_spec_from_ffl_reads_signature_and_docs(demo_ffl):
    from facetwork.scaffold.ffl_source import spec_from_ffl

    spec = spec_from_ffl([demo_ffl], "CountWords")  # short name is enough when unique
    assert spec.qualified_name == "demo.Text.CountWords"
    assert spec.params == [
        ("path", "String"),
        ("top", "Int"),
        ("tags", "[String]"),
        ("prior", "Stats"),
    ]
    assert spec.returns == [("stats", "Stats"), ("n", "Long")]
    assert spec.doc == "Count the words."
    assert spec.param_docs["path"] == "Where the document is"
    assert spec.return_docs["stats"] == "The counts"
    assert spec.top_namespace == "demo"


def test_spec_from_ffl_refuses_missing_and_plain_facets(demo_ffl):
    from facetwork.scaffold.ffl_source import FacetNotFound, spec_from_ffl

    with pytest.raises(FacetNotFound, match="no facet"):
        spec_from_ffl([demo_ffl], "Nope")
    with pytest.raises(FacetNotFound, match="not an event facet"):
        spec_from_ffl([demo_ffl], "demo.Text.Plain")


def test_python_handler_lists_returns_and_test_checks_them(demo_ffl):
    from facetwork.scaffold.ffl_source import spec_from_ffl

    spec = spec_from_ffl([demo_ffl], "CountWords")
    src = scaffold_handler(spec)
    ns: dict = {"__file__": "/tmp/count_words_handler.py"}
    exec(compile(src, "count_words_handler.py", "exec"), ns)
    assert ns["RETURNS"] == {"stats", "n"}
    assert 'path: str = payload["path"]  # FFL String — Where the document is' in src
    assert "set(handle(dict(SAMPLE))) == RETURNS" in scaffold_test(spec)


@pytest.mark.parametrize("lang", ["java", "scala"])
def test_jvm_scaffold_reads_params_and_names_returns(demo_ffl, lang):
    from facetwork.scaffold.ffl_source import spec_from_ffl
    from facetwork.scaffold.jvm import jvm_files

    files = jvm_files(spec_from_ffl([demo_ffl], "CountWords"), lang)
    ext = "java" if lang == "java" else "scala"
    handler = files[f"src/main/{ext}/demo/text/CountWordsHandler.{ext}"]
    agent = files[f"src/main/{ext}/demo/text/CountWordsAgent.{ext}"]
    assert "package demo.text" in handler
    assert '"demo.Text.CountWords"' in handler
    if lang == "java":
        assert 'int top = ((Number) params.get("top")).intValue();' in handler
        assert 'Set.of("stats", "n")' in handler
        assert '.withTaskList("demo")' in agent
        assert "pom.xml" in files
    else:
        assert 'val top: Int = params("top").asInstanceOf[Number].intValue' in handler
        assert 'Set("stats", "n")' in handler
        assert 'taskList = "demo"' in agent
        assert "build.sbt" in files
    assert "Where the document is" in handler


def test_cli_from_ffl_never_overwrites(demo_ffl, tmp_path, capsys):
    from facetwork.scaffold.__main__ import main

    out = tmp_path / "agent"
    args = ["CountWords", "--from-ffl", str(demo_ffl), "--lang", "java", "--out", str(out)]
    assert main(args) == 0
    handler = out / "src/main/java/demo/text/CountWordsHandler.java"
    handler.write_text("// my work")
    assert main(args) == 0
    assert handler.read_text() == "// my work"
    assert "kept  src/main/java/demo/text/CountWordsHandler.java" in capsys.readouterr().out
    assert not (out / "CountWords.ffl").exists()  # the declaration already exists


def test_scaffold_test_imports_the_handler_module():
    spec = FacetSpec("ns.MyFilter", [("x", "String")], [("result", "R")])
    t = scaffold_test(spec)
    assert "from my_filter_handler import RETURNS, handle" in t
    assert "NotImplementedError" in t
