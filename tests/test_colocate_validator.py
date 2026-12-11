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

"""Validator rules for `with Colocate(group = "…")` (docs/architecture/ffl-colocate.md §3.1)."""

from __future__ import annotations

import pytest

from facetwork import emit_dict, parse
from facetwork.validator import validate

HEAD = """
namespace t {
    event facet A(x: Long) => (out: String)
    event facet B(p: String) => (n: Long)
    facet P(p: String) => (n: Long)
"""


def _rules(body: str, params: str = "x: Long") -> list[str]:
    src = (
        HEAD
        + f"    workflow W({params}) => (n: Long) andThen {{\n{body}\n        yield W(n = 1)\n    }}\n}}\n"
    )
    return [e.rule_id for e in validate(parse(src)).errors]


def test_a_valid_group_by_reference_and_after():
    assert (
        _rules(
            """
        a = t.A(x = $.x) with Colocate(group = "tree")
        b = t.B(p = a.out) with Colocate(group = "tree")
        c = t.B(p = "x") with Colocate(group = "tree") after b
        """
        )
        == []
    )


def test_two_groups_in_one_block_are_independent():
    assert (
        _rules(
            """
        a = t.A(x = 1) with Colocate(group = "one")
        b = t.B(p = a.out) with Colocate(group = "one")
        c = t.A(x = 2) with Colocate(group = "two")
        d = t.B(p = c.out) with Colocate(group = "two")
        """
        )
        == []
    )


def test_the_entry_may_be_reached_through_a_step_outside_the_group():
    assert (
        _rules(
            """
        a = t.A(x = 1) with Colocate(group = "tree")
        mid = t.B(p = a.out)
        b = t.A(x = mid.n) with Colocate(group = "tree")
        """
        )
        == []
    )


@pytest.mark.parametrize(
    "body, rule",
    [
        ('a = t.A(x = 1) with Colocate(group = "tree")', "COLOCATE_SINGLE_MEMBER"),
        (
            'a = t.A(x = 1) with Colocate(group = "tree")\n'
            '        b = t.A(x = 2) with Colocate(group = "tree")',
            "COLOCATE_NO_ENTRY",
        ),
        (
            "a = t.A(x = 1) with Colocate(group = $.g)\n"
            "        b = t.B(p = a.out) with Colocate(group = $.g)",
            "COLOCATE_LABEL_NOT_LITERAL",
        ),
        ('a = t.A(x = 1) with Colocate(name = "tree")', "COLOCATE_LABEL_NOT_LITERAL"),
        (
            'a = t.A(x = 1) with Colocate(group = "tree")\n'
            '        b = t.P(p = a.out) with Colocate(group = "tree")',
            "COLOCATE_ON_NON_EVENT",
        ),
    ],
)
def test_wrong_groups_are_errors(body, rule):
    assert rule in _rules(body, params="x: Long, g: String")


def test_a_group_name_reused_in_another_block():
    src = (
        HEAD
        + """
    workflow W(xs: [Long]) => (n: Long) andThen {
        a = t.A(x = 1) with Colocate(group = "tree")
        b = t.A(x = 2) with Colocate(group = "tree") after a
        yield W(n = 1)
    } andThen foreach v in $.xs {
        c = t.A(x = $.v) with Colocate(group = "tree")
        d = t.A(x = 3) with Colocate(group = "tree") after c
        yield W(n = 1)
    }
}
"""
    )
    assert [e.rule_id for e in validate(parse(src)).errors] == ["COLOCATE_CROSS_BLOCK"]


def test_using_it_stamps_the_colocate_feature():
    src = (
        HEAD
        + """
    workflow W(x: Long) => (n: Long) andThen {
        a = t.A(x = $.x) with Colocate(group = "tree")
        b = t.B(p = a.out) with Colocate(group = "tree")
        yield W(n = b.n)
    }
}
"""
    )
    assert "colocate" in emit_dict(parse(src)).get("features", [])


def test_every_colocate_rule_has_a_doc():
    from pathlib import Path

    docs = Path(__file__).resolve().parents[1] / "docs" / "reference" / "rules"
    for rule in (
        "COLOCATE_SINGLE_MEMBER",
        "COLOCATE_CROSS_BLOCK",
        "COLOCATE_NO_ENTRY",
        "COLOCATE_LABEL_NOT_LITERAL",
        "COLOCATE_ON_NON_EVENT",
    ):
        assert (docs / f"{rule}.md").is_file(), rule
