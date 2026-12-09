"""`foreach … partial into NAME [max N]`: grammar, AST, emitter and validator.

The modifiers are contextual keywords read out of a flat run of words after
the iterable (see the grammar comment), so the tests pin both orders, the
error positions, and that `partial`/`into`/`max` stay usable as names.
"""

from __future__ import annotations

import pytest

from facetwork import emit_dict, parse
from facetwork.ast import ForeachClause, ForeachPartial, Literal, Reference
from facetwork.parser import ParseError
from facetwork.validator import validate

HEAD = """namespace t {
  event facet Build(k: String) => (out: String)
  workflow Fan(ks: Json, width: Int = 2, cap: Int = 1) => (built: Json, missing: Json)
    andThen foreach k in $.ks %s {
      b = Build(k = $.k)
      yield Fan(built += b.out)
    }
}"""


def _clause(mods: str) -> ForeachClause:
    program = parse(HEAD % mods)
    return program.namespaces[0].workflows[0].body.foreach


def _emitted(mods: str) -> dict:
    found: list[dict] = []

    def walk(o):
        if isinstance(o, dict):
            if o.get("type") == "ForeachClause":
                found.append(o)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(emit_dict(parse(HEAD % mods), include_locations=False))
    assert len(found) == 1
    return found[0]


def test_partial_into_parses():
    c = _clause("partial into missing")
    assert isinstance(c.partial, ForeachPartial)
    assert c.partial.into == "missing" and c.partial.max is None
    assert c.limit is None


def test_partial_with_literal_and_reference_max():
    assert isinstance(_clause("partial into missing max 3").partial.max, Literal)
    ref = _clause("partial into missing max $.cap").partial.max
    assert isinstance(ref, Reference) and ref.path == ["cap"]


@pytest.mark.parametrize(
    "mods", ["limit 4 partial into missing max 2", "partial into missing max 2 limit 4"]
)
def test_limit_and_partial_in_either_order(mods):
    c = _clause(mods)
    assert c.limit is not None and c.limit.value.value == 4
    assert c.partial.into == "missing" and c.partial.max.value == 2


def test_emitter_carries_partial_and_the_declaring_facet():
    d = _emitted("limit $.width partial into missing max 2")
    assert d["limit"] == {"type": "InputRef", "path": ["width"]}
    assert d["partial"] == {"into": "missing", "facet": "Fan", "max": {"type": "Int", "value": 2}}


def test_no_partial_emits_no_key():
    assert "partial" not in _emitted("limit 2")


@pytest.mark.parametrize(
    ("mods", "message"),
    [
        ("partial missing", "Expected `partial into <NAME>`"),
        ("partial into", "Expected `partial into <NAME>`"),
        ("partial into missing max", "Expected a value after `max`"),
        ("limit", "Expected a value after `limit`"),
        ("sideways 3", "got `sideways …`"),
    ],
)
def test_malformed_modifiers_are_parse_errors_with_a_position(mods, message):
    with pytest.raises(ParseError) as exc:
        parse(HEAD % mods)
    assert message in str(exc.value)
    assert exc.value.line == 4
    assert exc.value.column is not None


def test_the_words_stay_usable_as_names():
    src = """namespace t {
      event facet F(partial: String, into: String, max: Int, limit: Int) => (missing: String)
    }"""
    parse(src)


def _rules(mods: str, returns: str = "built: Json, missing: Json", extra: str = "") -> list[str]:
    src = HEAD.replace("built: Json, missing: Json", returns) % mods
    if extra:
        src = src.replace("yield Fan(built += b.out)", extra)
    return [e.rule_id for e in validate(parse(src)).errors]


def test_validator_accepts_a_declared_return():
    assert _rules("partial into missing max $.cap") == []


def test_unknown_return_is_an_error():
    assert _rules("partial into gaps") == ["FOREACH_PARTIAL_UNKNOWN_RETURN"]


def test_yielding_into_the_partial_target_is_an_error():
    assert _rules("partial into missing", extra="yield Fan(built += b.out, missing += b.out)") == [
        "FOREACH_PARTIAL_RETURN_YIELDED"
    ]


def test_non_integer_max_is_an_error():
    assert _rules('partial into missing max "2"') == ["FOREACH_PARTIAL_MAX_NOT_INTEGER"]


def test_unresolvable_max_reference_is_an_error():
    assert _rules("partial into missing max $.nope") != []
