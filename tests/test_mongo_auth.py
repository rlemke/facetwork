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

"""Mongo credentials: added at connect time, never to loopback, never printed."""

from __future__ import annotations

import pytest

from facetwork.config import MongoDBConfig
from facetwork.mongo_auth import credentials_from_env, has_credentials, redact, with_credentials

CREDS = {"FW_MONGODB_USERNAME": "fw_app", "FW_MONGODB_PASSWORD": "s3cr3t"}


def test_no_credentials_in_the_environment_changes_nothing():
    assert with_credentials("mongodb://afl-mongodb:27017", {}) == "mongodb://afl-mongodb:27017"
    assert credentials_from_env({"FW_MONGODB_USERNAME": "u"}) is None  # no password


@pytest.mark.parametrize(
    "url, want",
    [
        (
            "mongodb://afl-mongodb:27017",
            "mongodb://fw_app:s3cr3t@afl-mongodb:27017/?authSource=admin",
        ),
        (
            "mongodb://afl-mongodb:27017/",
            "mongodb://fw_app:s3cr3t@afl-mongodb:27017/?authSource=admin",
        ),
        (
            "mongodb://afl-mongodb:27017/facetwork",
            "mongodb://fw_app:s3cr3t@afl-mongodb:27017/facetwork?authSource=admin",
        ),
        (
            "mongodb://h:27017/?w=majority",
            "mongodb://fw_app:s3cr3t@h:27017/?w=majority&authSource=admin",
        ),
        (
            "mongodb://h:27017/?authSource=other",
            "mongodb://fw_app:s3cr3t@h:27017/?authSource=other",
        ),
        (
            "mongodb://a:1,b:2/?replicaSet=rs",
            "mongodb://fw_app:s3cr3t@a:1,b:2/?replicaSet=rs&authSource=admin",
        ),
    ],
)
def test_credentials_are_added(url, want):
    assert with_credentials(url, CREDS) == want


def test_an_explicit_user_in_the_url_wins():
    url = "mongodb://other:pw@h:27017"
    assert with_credentials(url, CREDS) == url


def test_special_characters_are_escaped():
    out = with_credentials(
        "mongodb://h:27017", {"FW_MONGODB_USERNAME": "a@b", "FW_MONGODB_PASSWORD": "p:w/x"}
    )
    assert out.startswith("mongodb://a%40b:p%3Aw%2Fx@h:27017/")


@pytest.mark.parametrize(
    "url", ["mongodb://localhost:27017", "mongodb://127.0.0.1:27017", "mongodb://[::1]:27017"]
)
def test_loopback_gets_no_credentials_unless_asked(url):
    # a standalone or test database does not have the fleet's users, and Mongo
    # refuses a login for an unknown user even when it requires none
    assert with_credentials(url, CREDS) == url
    assert has_credentials(with_credentials(url, {**CREDS, "FW_MONGODB_AUTH_LOOPBACK": "1"}))


def test_not_a_mongo_url_is_left_alone():
    assert with_credentials("http://afl-minio:9000", CREDS) == "http://afl-minio:9000"


def test_redact_hides_the_password_only():
    url = with_credentials("mongodb://h:27017", CREDS)
    assert redact(url) == "mongodb://fw_app:***@h:27017/?authSource=admin"
    assert "s3cr3t" not in redact(f"connecting to {url} now")
    assert redact("mongodb://h:27017") == "mongodb://h:27017"


@pytest.fixture(autouse=True)
def _no_host_secrets(monkeypatch, tmp_path):
    # never read this machine's real secrets file
    monkeypatch.setenv("FW_SECRETS_FILE", str(tmp_path / "absent.env"))


def test_the_secrets_file_is_read_when_the_environment_has_none(monkeypatch, tmp_path):
    from facetwork.mongo_auth import credentials_from_env as cfe

    monkeypatch.delenv("FW_MONGODB_USERNAME", raising=False)
    monkeypatch.delenv("FW_MONGODB_PASSWORD", raising=False)
    f = tmp_path / "s.env"
    f.write_text(
        "# c\nexport ANTHROPIC_API_KEY=x\nexport FW_MONGODB_USERNAME=fw_app\nFW_MONGODB_PASSWORD='ab12'\n"
    )
    monkeypatch.setenv("FW_SECRETS_FILE", str(f))
    assert cfe() == ("fw_app", "ab12", "admin")
    # the file wins: an environment copy goes stale when the file is rotated
    monkeypatch.setenv("FW_MONGODB_USERNAME", "stale")
    monkeypatch.setenv("FW_MONGODB_PASSWORD", "copy")
    assert cfe() == ("fw_app", "ab12", "admin")
    monkeypatch.setenv("FW_SECRETS_FILE", str(tmp_path / "none.env"))
    assert cfe() == ("stale", "copy", "admin")  # no file: the environment
    assert cfe({}) is None  # an explicit env never falls back to the file


def test_config_connection_string_uses_its_own_or_the_environment_credentials(monkeypatch):
    monkeypatch.delenv("FW_MONGODB_USERNAME", raising=False)
    monkeypatch.delenv("FW_MONGODB_PASSWORD", raising=False)
    assert MongoDBConfig(url="mongodb://h:27017").connection_string() == "mongodb://h:27017"
    cfg = MongoDBConfig(url="mongodb://h:27017", username="u", password="p")
    assert cfg.connection_string() == "mongodb://u:p@h:27017/?authSource=admin"
    monkeypatch.setenv("FW_MONGODB_USERNAME", "e")
    monkeypatch.setenv("FW_MONGODB_PASSWORD", "q")
    assert (
        MongoDBConfig(url="mongodb://h:27017").connection_string()
        == "mongodb://e:q@h:27017/?authSource=admin"
    )


def test_mongostore_connects_with_the_credentials(monkeypatch):
    from facetwork.runtime.mongo_store import base

    seen = {}

    class FakeClient:
        def __init__(self, url, *a, **k):
            seen["url"] = url

        def __getitem__(self, name):
            return object()

    monkeypatch.setattr(base, "MongoClient", FakeClient)
    monkeypatch.setenv("FW_MONGODB_USERNAME", "fw_app")
    monkeypatch.setenv("FW_MONGODB_PASSWORD", "s3cr3t")
    from facetwork.runtime.mongo_store import MongoStore

    MongoStore("mongodb://afl-mongodb:27017", create_indexes=False)
    assert seen["url"] == "mongodb://fw_app:s3cr3t@afl-mongodb:27017/?authSource=admin"
