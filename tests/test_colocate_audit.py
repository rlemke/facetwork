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

"""Tests for the unpinned-local-handoff warning in ``fw util ffl-audit``.

The positive case is the osm planet pipeline before ``with Colocate``: an
extract writing to its scratch directory (``out = ""``) and a publish reading
``extract.out`` on whichever host claimed it. The negative cases are the ones
measured as noise on the real domain repos.
"""

from __future__ import annotations

import pathlib
import sys

from facetwork.colocate_audit import handoffs_in_files
from facetwork.ffl_audit import audit

FACETS = """
    event facet Extract(out: String = "") => (out: String)
    event facet Publish(out: String = "", n: Long = 0) => (n: Long)
    event facet Build(output_dir: String) => (result: Json)
    event facet Tile(geojson_path: String, layer_name: String = "") => (n: Long)
    event facet Gate(bucket: String = "b") => (n: Long)
"""


def _src(params: str, body: str) -> str:
    return (
        "namespace demo {\n"
        + FACETS
        + f"    workflow W({params}) => (n: Long) andThen {{\n{body}\n    }}\n}}\n"
    )


def _hits(tmp_path: pathlib.Path, params: str, body: str) -> list[str]:
    f = tmp_path / "w.ffl"
    f.write_text(_src(params, body))
    return handoffs_in_files([str(f)])


def test_the_unpinned_osm_shape_is_reported(tmp_path):
    hits = _hits(
        tmp_path,
        "",
        "        e = Extract()\n        p = Publish(out = e.out)\n        yield W(n = p.n)",
    )
    assert len(hits) == 1
    assert "'p' uses 'e's local out (e.out)" in hits[0]


def test_a_shared_colocate_group_silences_it(tmp_path):
    body = (
        '        e = Extract() with Colocate(group = "tree")\n'
        '        p = Publish(out = e.out) with Colocate(group = "tree")\n'
        "        yield W(n = p.n)"
    )
    assert _hits(tmp_path, "", body) == []


def test_an_object_store_location_is_not_reported(tmp_path):
    body = '        e = Extract(out = "s3://bucket/x")\n        p = Publish(out = e.out)\n        yield W(n = p.n)'
    assert _hits(tmp_path, "", body) == []


def test_a_host_path_is_local_and_a_relative_one_is_not(tmp_path):
    """A relative path is resolved by the handler (osm puts it in the shared
    store), which is why osm_lz's country workflow uses one."""
    body = '        e = Extract(out = "{v}")\n        p = Publish(out = e.out)\n        yield W(n = p.n)'
    assert len(_hits(tmp_path, "", body.format(v="/scratch/out"))) == 1
    assert _hits(tmp_path, "", body.format(v="lz-country")) == []


def test_a_dollar_default_is_followed(tmp_path):
    body = "        e = Extract(out = $.base)\n        p = Publish(out = e.out)\n        yield W(n = p.n)"
    assert len(_hits(tmp_path, 'base: String = ""', body)) == 1
    # No default: the submitter decides (TESS submits an s3:// work_dir).
    assert _hits(tmp_path, "base: String", body) == []


def test_the_same_dollar_location_with_an_ordering_is_reported(tmp_path):
    body = (
        "        e = Extract(out = $.base)\n"
        "        p = Publish(out = $.base, n = 1) after e\n"
        "        yield W(n = p.n)"
    )
    hits = _hits(tmp_path, 'base: String = "/scratch/x"', body)
    assert any("same $.base" in h for h in hits)


def test_parallel_siblings_sharing_a_base_are_not_a_handoff(tmp_path):
    """osm_lz builds each country into one base dir with no ordering between
    them; counting that gave 82 warnings on one repo."""
    body = (
        "        a = Extract(out = $.base)\n"
        "        b = Extract(out = $.base)\n"
        "        yield W(n = 1)"
    )
    assert _hits(tmp_path, 'base: String = "/scratch/x"', body) == []


def test_after_alone_counts_only_for_a_step_given_a_location(tmp_path):
    """RefreshChain's gate waits on the publish but reads the BUCKET."""
    gate = "        e = Extract()\n        g = Gate() after e\n        yield W(n = g.n)"
    assert _hits(tmp_path, "", gate) == []
    pub = "        e = Extract()\n        p = Publish() after e\n        yield W(n = p.n)"
    assert len(_hits(tmp_path, "", pub)) == 1


def test_a_shared_reference_in_a_non_location_argument_is_ignored(tmp_path):
    body = (
        '        b = Build(output_dir = "/scratch/" ++ $.slug)\n'
        "        t = Tile(geojson_path = $.src, layer_name = $.slug) after b\n"
        "        yield W(n = t.n)"
    )
    hits = _hits(tmp_path, 'slug: String = "x", src: String = "s3://b/x.geojson"', body)
    assert all("same $.slug" not in h for h in hits)


def test_a_nested_location_return_is_followed(tmp_path):
    """osm_lz: `lz.result.output_dir` where the facet returns one record."""
    body = (
        '        b = Build(output_dir = "/scratch/lz")\n'
        '        t = Tile(geojson_path = b.result.output_dir ++ "/roads.geojson")\n'
        "        yield W(n = t.n)"
    )
    hits = _hits(tmp_path, "", body)
    assert len(hits) == 1 and "b.result.output_dir" in hits[0]


def test_only_primary_files_are_reported(tmp_path):
    lib = tmp_path / "lib.ffl"
    lib.write_text(
        _src(
            "", "        e = Extract()\n        p = Publish(out = e.out)\n        yield W(n = p.n)"
        )
    )
    own = tmp_path / "own.ffl"
    own.write_text(
        "namespace other {\n    workflow V() => (n: Long) andThen {\n        yield V(n = 1)\n    }\n}\n"
    )
    assert handoffs_in_files([str(own)], [str(lib)]) == []


def test_an_unparseable_source_yields_no_warnings(tmp_path):
    f = tmp_path / "bad.ffl"
    f.write_text("namespace demo { workflow W( ")
    assert handoffs_in_files([str(f)]) == []


def test_the_audit_reports_it_as_a_warning_not_a_failure(tmp_path):
    repo = tmp_path / "fwh_demo"
    repo.mkdir()
    (repo / "w.ffl").write_text(
        _src(
            "", "        e = Extract()\n        p = Publish(out = e.out)\n        yield W(n = p.n)"
        )
    )
    root = pathlib.Path(__file__).resolve().parent.parent
    [result] = audit([str(tmp_path)], check_contracts=False, python=sys.executable, cwd=str(root))
    assert result.status == "ok", result.errors
    assert len(result.handoffs) == 1 and "w.ffl:" in result.handoffs[0]
    assert not result.failed
    [quiet] = audit(
        [str(tmp_path)],
        check_contracts=False,
        check_handoffs=False,
        python=sys.executable,
        cwd=str(root),
    )
    assert quiet.handoffs == []
