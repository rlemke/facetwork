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

"""Path exclusions shared by every ``fw util ffl-audit`` scan.

Kept in one place on purpose: the FFL scan and the contract scan once used
different exclusion sets, so a build artifact was invisible to one and
poisoned the other.
"""

from __future__ import annotations

import pathlib

# Directories that hold COPIES of a repo's own sources, or other people's code.
COPY_DIRS = frozenset(
    {
        ".venv",
        "venv",
        "site-packages",
        "build",
        "dist",
        "sdist",
        ".eggs",
        ".tox",
        "__pycache__",
        "node_modules",
        ".git",
    }
)


def is_vendored(path: pathlib.Path) -> bool:
    """True for a path inside a build artifact or vendored dependency tree."""
    return any(part in COPY_DIRS or part.endswith(".egg-info") for part in path.parts)


def is_test_path(path: pathlib.Path) -> bool:
    """True for test code, which may construct broken shapes on purpose."""
    return any(p in ("tests", "test") for p in path.parts) or path.name.startswith("test_")
