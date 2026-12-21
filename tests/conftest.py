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

"""Suite-wide test isolation."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_host_mongo_credentials(monkeypatch, tmp_path_factory):
    """Tests never see this machine's MongoDB credentials.

    facetwork.mongo_auth reads ~/.facetwork/fleet-secrets.env when the
    environment has no credentials, so on a fleet host a test comparing URLs
    would put the real password into a failure message (it did, 2026-12-21).
    """
    absent = str(tmp_path_factory.getbasetemp() / "no-such-secrets.env")
    monkeypatch.setenv("FW_SECRETS_FILE", absent)
    # and when a test clears os.environ entirely (FW_SECRETS_FILE gone with it)
    from facetwork import mongo_auth

    monkeypatch.setattr(mongo_auth, "_default_secrets_path", lambda: absent)
    for k in ("FW_MONGODB_USERNAME", "FW_MONGODB_PASSWORD", "FW_MONGODB_AUTH_SOURCE"):
        monkeypatch.delenv(k, raising=False)
