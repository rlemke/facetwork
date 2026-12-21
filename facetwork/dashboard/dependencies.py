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

"""Dependency injection for the dashboard routes."""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING

from fastapi import Depends, Request

if TYPE_CHECKING:
    from facetwork.runtime.entities import User
    from facetwork.runtime.mongo_store import MongoStore

# Cookie that records the "acting as" user (email). No passwords — this is a
# lightweight identity selector for an internal team tool, not access control.
CURRENT_USER_COOKIE = "afl_current_user"
ANONYMOUS_EMAIL = "anonymous@facetwork.local"


@lru_cache(maxsize=1)
def _get_store(config_path: str | None = None) -> MongoStore:
    """Create or return the singleton MongoStore instance."""
    from facetwork.config import load_config
    from facetwork.runtime.mongo_store import MongoStore

    config = load_config(config_path)
    from facetwork.mongo_auth import redact

    print(f"Connecting to MongoDB: {redact(config.mongodb.url)}/{config.mongodb.database}")
    return MongoStore.from_config(config.mongodb)


def get_store(request: Request) -> MongoStore:
    """FastAPI dependency — returns the shared MongoStore."""
    config_path = getattr(request.app.state, "config_path", None)
    return _get_store(config_path)


def get_current_user(request: Request, store: MongoStore = Depends(get_store)) -> User:
    """FastAPI dependency — the acting user.

    Identity resolution:

    1. A valid **login session** (``/login``, signed ``fw_session`` cookie)
       always wins.
    2. With no session: if ANY user has a password set, authentication is
       considered active and the caller is **anonymous** — the legacy
       acting-as cookie no longer confers identity (it would let anyone
       impersonate a rights holder from a dropdown).
    3. Legacy deployments with no passwords anywhere keep the original
       acting-as-cookie behavior (attribution only, no access control).
    """
    from facetwork.runtime.entities import User
    from facetwork.runtime.entities.user import KIND_ANONYMOUS, STATUS_ACTIVE

    from .auth import read_session

    session_email = read_session(request)
    if session_email:
        user = store.get_user(session_email)
        if user is not None and user.status == STATUS_ACTIVE:
            return user

    if not store.any_user_has_password():
        email = request.cookies.get(CURRENT_USER_COOKIE, "")
        if email:
            user = store.get_user(email)
            if user is not None:
                return user
    anon = store.get_user(ANONYMOUS_EMAIL)
    return anon or User(email=ANONYMOUS_EMAIL, first_name="Anonymous", kind=KIND_ANONYMOUS)
