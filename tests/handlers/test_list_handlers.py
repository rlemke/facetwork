"""`fw.list` — pairing two lists without a handler, and without dropping anything.

The rule under test: an item that does not pair is never silently lost. Zip
refuses lists of different length; Join returns the unmatched items.
"""

from __future__ import annotations

import json

import pytest

from facetwork.handlers import list_handlers as lh
from facetwork.runtime.errors import PermanentError


def _zip(left, right):
    return lh.handle({"_facet_name": "fw.list.Zip", "left": left, "right": right})


def _join(left, right, **kw):
    return lh.handle({"_facet_name": "fw.list.Join", "left": left, "right": right, **kw})


def test_zip_pairs_by_position():
    r = _zip(["a", "b"], [1, 2])
    assert r == {"pairs": [{"left": "a", "right": 1}, {"left": "b", "right": 2}], "count": 2}


def test_zip_of_different_lengths_fails_naming_both():
    with pytest.raises(PermanentError, match="left has 3 items and right has 2"):
        _zip([1, 2, 3], [1, 2])


def test_zip_accepts_json_text_and_empty_lists():
    assert _zip(json.dumps([1]), "[2]")["pairs"] == [{"left": 1, "right": 2}]
    assert _zip([], [])["count"] == 0


def test_zip_refuses_a_non_list():
    with pytest.raises(PermanentError, match="must be a list"):
        _zip({"a": 1}, [])


def test_join_returns_unmatched_items_on_both_sides():
    left = [{"name": "a", "u": 1}, {"name": "b", "u": 2}, {"name": "c", "u": 3}]
    right = [{"name": "z", "v": 0}, {"name": "c", "v": 3}, {"name": "a", "v": 1}]
    r = _join(left, right, left_key="name")
    assert [(p["left"]["name"], p["right"]["v"]) for p in r["pairs"]] == [("a", 1), ("c", 3)]
    assert r["left_only"] == [{"name": "b", "u": 2}]
    assert r["right_only"] == [{"name": "z", "v": 0}]
    assert r["count"] == 2


def test_join_with_different_key_names_and_a_dotted_path():
    left = [{"geoid": "06001"}]
    right = [{"props": {"GEOID": "06001"}}]
    r = _join(left, right, left_key="geoid", right_key="props.GEOID")
    assert r["count"] == 1 and r["left_only"] == [] and r["right_only"] == []


def test_join_keys_compare_exactly():
    """'06001' and 6001 are different keys: coercing would strip FIPS zeros."""
    r = _join([{"k": "06001"}], [{"k": 6001}], left_key="k")
    assert r["count"] == 0
    assert len(r["left_only"]) == 1 and len(r["right_only"]) == 1
    r = _join([{"k": True}], [{"k": 1}], left_key="k")
    assert r["count"] == 0


def test_join_duplicate_key_fails_by_default():
    with pytest.raises(PermanentError, match="occurs more than once in right"):
        _join([{"k": 1}], [{"k": 1}, {"k": 1}], left_key="k")


def test_join_duplicates_all_pairs_every_combination_in_order():
    left = [{"k": 1, "i": "L0"}, {"k": 2, "i": "L1"}, {"k": 1, "i": "L2"}]
    right = [{"k": 1, "i": "R0"}, {"k": 1, "i": "R1"}]
    r = _join(left, right, left_key="k", duplicates="all")
    got = [(p["left"]["i"], p["right"]["i"]) for p in r["pairs"]]
    assert got == [("L0", "R0"), ("L0", "R1"), ("L2", "R0"), ("L2", "R1")]
    assert r["left_only"] == [{"k": 2, "i": "L1"}]


def test_join_item_without_the_key_is_a_schema_error_not_unmatched():
    with pytest.raises(PermanentError, match=r"right\[1\] has no field 'k'"):
        _join([{"k": 1}], [{"k": 1}, {"x": 2}], left_key="k")


def test_join_refuses_unknown_duplicates_mode_and_object_keys():
    with pytest.raises(PermanentError, match="duplicates must be"):
        _join([], [], left_key="k", duplicates="first")
    with pytest.raises(PermanentError, match="a key must be"):
        _join([{"k": {"a": 1}}], [], left_key="k")


def test_dispatch_covers_the_declared_facets():
    from facetwork.handlers import declared_facets

    declared = {f for f in declared_facets() if f.startswith("fw.list.")}
    assert declared == set(lh.facet_names()) == {"fw.list.Zip", "fw.list.Join"}
