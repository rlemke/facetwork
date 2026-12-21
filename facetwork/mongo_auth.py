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

"""Credentials for the fleet's MongoDB, kept out of URLs until a client connects.

Each host keeps the credentials in its private ``~/.facetwork/fleet-secrets.env``
as ``FW_MONGODB_USERNAME`` and ``FW_MONGODB_PASSWORD`` (and optionally
``FW_MONGODB_AUTH_SOURCE``, default ``admin``). URLs everywhere else stay
credential-free: discovery builds them from IPs, ``.env.fleet`` and the server
catalog carry none, and logs print them. :func:`with_credentials` adds the
credentials at the point a client connects, or where a URL is handed to a
process that cannot read the secrets file (a runner container's environment).

A URL that already names a user is left alone, so an explicit
``mongodb://user:pw@host`` always wins. A loopback URL gets no credentials
unless ``FW_MONGODB_AUTH_LOOPBACK=1``: loopback is a standalone or test MongoDB
(``fw mode local``, a developer's database), which does not have the fleet's
users, and MongoDB refuses a login for a user it does not have even when it
does not require one. With no credentials in the
environment every function is the identity, so a deployment without
authentication behaves exactly as before.

:func:`redact` replaces the password in a URL with ``***``; use it for every
URL that is printed or logged.
"""

from __future__ import annotations

import os
import re
from urllib.parse import quote_plus

__all__ = ["credentials_from_env", "has_credentials", "redact", "with_credentials"]

_SCHEME = re.compile(r"^(mongodb(?:\+srv)?://)(.*)$", re.IGNORECASE)


_FILE_KEYS = ("FW_MONGODB_USERNAME", "FW_MONGODB_PASSWORD", "FW_MONGODB_AUTH_SOURCE")


def _default_secrets_path() -> str:
    """This host's secrets file. A function so tests can point it away from the
    real one even when they clear the whole environment."""
    return os.path.expanduser("~/.facetwork/fleet-secrets.env")


def _secrets_file_values() -> dict[str, str]:
    """The Mongo keys from this host's secrets file (``FW_SECRETS_FILE`` overrides).

    A process started by launchd, cron, an IDE or an MCP client has not sourced
    the file, and it should not need wiring of its own to reach the database.
    Only the three Mongo keys are read; everything else in the file is ignored.
    """
    path = os.environ.get("FW_SECRETS_FILE") or _default_secrets_path()
    out: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("export "):
                    line = line[7:].lstrip()
                key, sep, val = line.partition("=")
                if sep and key.strip() in _FILE_KEYS:
                    out[key.strip()] = val.strip().strip("'\"")
    except OSError:
        return {}
    return out


def credentials_from_env(env: dict[str, str] | None = None) -> tuple[str, str, str] | None:
    """``(username, password, auth_source)`` from the environment, or None if unset.

    With no ``env`` given, this host's secrets file wins over the process
    environment, and the environment is used only when the file has none. The
    file is re-read on every call because it is the one place a rotation lands:
    a long-running process that sourced it at start (the fleet-agent wrapper
    does) holds a stale copy in its environment. Measured 2026-12-21: after a
    rotation, one host's agent kept handing its 9 runners the retired user from
    its environment while every other host read the new one from the file. To
    override deliberately, put the user in the URL.
    """
    e: dict[str, str] | os._Environ[str] = os.environ if env is None else env
    if env is None:
        fv = _secrets_file_values()
        if fv.get("FW_MONGODB_USERNAME") and fv.get("FW_MONGODB_PASSWORD"):
            e = {**os.environ, **fv}
    user = (e.get("FW_MONGODB_USERNAME") or "").strip()
    pw = e.get("FW_MONGODB_PASSWORD") or ""
    if not user or not pw:
        return None
    return user, pw, (e.get("FW_MONGODB_AUTH_SOURCE") or "admin").strip() or "admin"


def _split(url: str) -> tuple[str, str, str] | None:
    """``(scheme, authority, rest)`` of a mongodb URL, or None if it is not one."""
    m = _SCHEME.match(url or "")
    if not m:
        return None
    body = m.group(2)
    cut = len(body)
    for ch in "/?":
        i = body.find(ch)
        if i != -1:
            cut = min(cut, i)
    return m.group(1), body[:cut], body[cut:]


def _is_loopback(authority: str) -> bool:
    """True when every host in the authority is a loopback name or address."""
    hosts = []
    for h in authority.split(","):
        h = h.strip()
        if h.startswith("["):
            hosts.append(h[1 : h.find("]")] if "]" in h else h[1:])
        else:
            hosts.append(h.rsplit(":", 1)[0] if h.count(":") == 1 else h)
    return bool(hosts) and all(
        x.lower() in ("localhost", "::1", "ip6-localhost") or x.startswith("127.") for x in hosts
    )


def has_credentials(url: str) -> bool:
    """True when the URL carries a user (``mongodb://user[:pw]@host``)."""
    parts = _split(url)
    return bool(parts and "@" in parts[1])


def with_credentials(url: str, env: dict[str, str] | None = None) -> str:
    """The URL with the environment's credentials added, if it has none of its own."""
    creds = credentials_from_env(env)
    parts = _split(url)
    if not creds or not parts or "@" in parts[1]:
        return url
    scheme, authority, rest = parts
    e = os.environ if env is None else env
    if _is_loopback(authority) and e.get("FW_MONGODB_AUTH_LOOPBACK", "") not in (
        "1",
        "true",
        "yes",
    ):
        return url
    user, pw, source = creds
    if "authsource=" not in rest.lower():
        if "?" in rest:
            rest = rest + ("" if rest.endswith(("?", "&")) else "&") + f"authSource={source}"
        else:
            rest = (rest if rest.startswith("/") else "/" + rest) + f"?authSource={source}"
    return f"{scheme}{quote_plus(user)}:{quote_plus(pw)}@{authority}{rest}"


def redact(url: str) -> str:
    """The URL with its password replaced by ``***`` (safe to print)."""
    if not isinstance(url, str):
        return url
    return re.sub(r"(mongodb(?:\+srv)?://[^:/@\s]+):[^@\s]*@", r"\1:***@", url, flags=re.IGNORECASE)
