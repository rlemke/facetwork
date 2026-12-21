"""Shared helpers for the fleet controller (Phase 3): MongoDB discovery and an
encrypted secret store. Imported by `fleet`, `fleet-agent`, `fleet-advertise`.

Discovery: a server should find MongoDB with no explicit endpoint. resolve_mongo
tries, in order, explicit → FW_MONGODB_URL → mDNS (if `zeroconf` is installed) →
the conventional `afl-mongodb` hostname (DNS/`/etc/hosts`), returning the first
that actually answers a ping. MinIO is then learned from `fleet_config`, with a
conventional `afl-minio` fallback.

Secret store: MinIO credentials live encrypted in the `fleet_secrets` collection
(Fernet symmetric encryption). Each host needs only the fleet key (FW_FLEET_KEY)
— one bootstrap secret, rotatable — not the actual creds. Set once centrally.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
from urllib.parse import urlparse

CONVENTIONAL_MONGO = "mongodb://afl-mongodb:27017"
CONVENTIONAL_MINIO = "http://afl-minio:9000"


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def _mongo_ok(url: str, timeout_ms: int = 5000) -> bool:
    try:
        from pymongo import MongoClient

        from facetwork.mongo_auth import with_credentials

        MongoClient(with_credentials(url), serverSelectionTimeoutMS=timeout_ms).admin.command("ping")
        return True
    except Exception:
        return False


def lan_ip() -> str | None:
    """This host's primary LAN IPv4 (UDP-connect trick — no packet is sent).
    Used to replace a loopback self-resolution with an address that is valid
    fleet-wide and reachable from containers."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.0.2.1", 9))  # TEST-NET; routing lookup only
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return None


def _tcp_ok(endpoint: str, timeout: float = 2.0) -> bool:
    try:
        u = urlparse(endpoint)
        host = u.hostname or endpoint
        port = u.port or (443 if u.scheme == "https" else 80)
        socket.create_connection((host, port), timeout=timeout).close()
        return True
    except Exception:
        return False


def mdns_lookup(service_type: str, timeout: float = 2.0) -> str | None:
    """Return host:port for the first instance of an mDNS service, or None if
    zeroconf isn't installed or nothing answers."""
    try:
        from zeroconf import ServiceBrowser, Zeroconf
    except Exception:
        return None
    found: list[str] = []

    class _L:
        def add_service(self, zc, type_, name):
            info = zc.get_service_info(type_, name, timeout=int(timeout * 1000))
            if info and info.addresses:
                ip = socket.inet_ntoa(info.addresses[0])
                found.append(f"{ip}:{info.port}")

        def update_service(self, *a):
            pass

        def remove_service(self, *a):
            pass

    zc = Zeroconf()
    try:
        ServiceBrowser(zc, service_type, _L())
        import time

        time.sleep(timeout)
    finally:
        zc.close()
    return found[0] if found else None


#: Hosts that mean "this machine" — correct for the process doing the lookup,
#: and WRONG for every container it launches (loopback inside a container is the
#: container). A literal one of these must never reach a runner's environment.
_LOOPBACK_HOSTS = ("127.", "localhost", "::1", "[::1]")


def _is_loopback_host(host: str) -> bool:
    h = host.strip().lower()
    return h == "localhost" or h == "::1" or h == "[::1]" or h.startswith("127.")


def _deloop(url: str, *, say=None) -> str:
    """Rewrite a LITERAL loopback host in *url* to this host's LAN IP.

    Why this is unconditional rather than a caller's job: the discovered URL is
    handed to runner containers, where loopback resolves to the container
    itself. A runner then starts, fails to reach Mongo, exits 0, and restarts —
    forever, while the host's own checks all pass because loopback IS correct
    for the host. That failure took 21 of 22 runners off an infra host for 17
    hours, invisible to `fleet status`, because the agent resolved once at
    startup and cached the poisoned value for its lifetime.

    Only *literal* loopback is rewritten. A stable NAME (``afl-mongodb``) is
    left alone on purpose: containers map those via ``extra_hosts`` to the infra
    IP, so the name is the more drift-proof form.

    If the LAN address can't be determined or isn't reachable, the original URL
    is returned — a working host-local URL beats a broken guess, and the caller
    still logs what it chose.
    """
    try:
        from urllib.parse import urlsplit, urlunsplit

        parts = urlsplit(url)
        host = parts.hostname or ""
        if not _is_loopback_host(host):
            return url
        lan = lan_ip()
        if not lan or _is_loopback_host(lan):
            if say:
                say(f"  (loopback {host} in {url} but no LAN IP to substitute — leaving as-is)")
            return url
        netloc = f"{lan}:{parts.port}" if parts.port else lan
        if parts.username:
            cred = parts.username + (f":{parts.password}" if parts.password else "")
            netloc = f"{cred}@{netloc}"
        rewritten = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
        if not _mongo_ok(rewritten):
            if say:
                say(f"  (loopback→{lan} rewrite of {url} not reachable — leaving as-is)")
            return url
        if say:
            say(f"  loopback {host} → {lan} (a container cannot reach loopback)")
        return rewritten
    except Exception:  # never let the guard break discovery
        return url


def resolve_mongo(explicit: str | None = None, *, log=None) -> str:
    """Discover a reachable MongoDB URL. Order: explicit → FW_MONGODB_URL →
    mDNS (_afl-mongo._tcp) → conventional afl-mongodb. Raises if none answer."""

    def _say(m):
        if log:
            log(m)

    candidates: list[tuple[str, str]] = []
    if explicit:
        candidates.append(("explicit", explicit))
    env = os.environ.get("FW_MONGODB_URL")
    if env and env != explicit:
        candidates.append(("FW_MONGODB_URL", env))
    # Server catalog (servers.json): resolve the infra entry's stable NAME to
    # its current IP — survives DHCP drift without /etc/hosts edits. Sits
    # before the conventional alias, which depends on a hand-maintained (and
    # historically stale) /etc/hosts mapping.
    # LOOPBACK GUARD: on the infra host itself the name resolves to 127.0.0.1,
    # which is host-reachable but POISON for anything that hands the URL to a
    # container (loopback inside a container is the container). A loopback
    # resolution means WE ARE the infra host, so substitute this host's LAN IP
    # — valid fleet-wide and reachable from containers.
    try:
        from facetwork.servers import catalog as _srv_catalog

        # Prefer whichever entry CLAIMS the afl-mongodb alias — since 2026-09-13
        # that is no longer necessarily the infra host (MongoDB moved off it;
        # MinIO stayed on the infra host). Falls through to the infra entry when
        # no entry claims the alias, i.e. unchanged for a one-infra-host fleet.
        _mongo_entry = _srv_catalog.find("afl-mongodb")
        _infra = _srv_catalog.infra()
        for _label, _entry in (
            ("server catalog (afl-mongodb)", _mongo_entry),
            ("server catalog (infra)", _infra),
        ):
            _ip = _srv_catalog.resolve_ip(_entry) if _entry else None
            if _ip and (_ip.startswith("127.") or _ip == "::1"):
                _ip = lan_ip() or _ip
            _url = f"mongodb://{_ip}:27017" if _ip else None
            if _url and _url not in [u for _h, u in candidates]:
                candidates.append((_label, _url))
    except Exception:
        pass
    hp = mdns_lookup("_afl-mongo._tcp.local.")
    if hp:
        candidates.append(("mDNS", f"mongodb://{hp}"))
    candidates.append(("afl-mongodb hostname", CONVENTIONAL_MONGO))

    for how, url in candidates:
        if _mongo_ok(url):
            url = _deloop(url, say=_say)
            _say(f"discovered MongoDB via {how}: {url}")
            return url
        _say(f"  (no MongoDB via {how}: {url})")
    raise RuntimeError(
        "could not discover MongoDB — tried explicit/--mongo, FW_MONGODB_URL, "
        "mDNS, and the afl-mongodb hostname. Pass --mongo or add an /etc/hosts entry."
    )


def resolve_minio(from_config: str | None) -> str | None:
    """MinIO endpoint: the fleet_config value if reachable, else the conventional
    afl-minio hostname if reachable, else the config value (let preflight report)."""
    if from_config and _tcp_ok(from_config):
        return from_config
    if _tcp_ok(CONVENTIONAL_MINIO):
        return CONVENTIONAL_MINIO
    return from_config


# ---------------------------------------------------------------------------
# Infra-IP drift self-heal — keep runner containers' afl-* /etc/hosts current
# ---------------------------------------------------------------------------
#
# Runner containers reach Mongo/MinIO by the stable names afl-mongodb / afl-minio,
# mapped to the infra host's IP by docker `extra_hosts` — baked into /etc/hosts at
# container creation and NEVER refreshed. When the infra host's DHCP lease drifts,
# that entry goes stale and every runner loses Mongo (can't claim tasks) and MinIO.
# pymongo/boto3 already re-resolve the NAME on each reconnect, so the only stale
# thing is /etc/hosts. The fleet-agent runs on the HOST (it can resolve the server
# catalog / mDNS even while the container is DB-blind), so it patches the entry and
# the existing clients auto-reconnect — no runner code change, no recreation.

INFRA_HOST_NAMES = ("afl-mongodb", "afl-minio", "afl-postgres", "afl-extracts")


def resolve_infra_ip(*, log=None) -> str | None:
    """Current NUMERIC IP of the infra host from the server catalog, with the
    loopback→LAN guard (on the infra host the stable name resolves to 127.0.0.1,
    which is poison inside a container).

    This is the address to write into a RUNNING container's /etc/hosts. For the
    value compose bakes in at create time use :func:`container_infra_ip`, which
    prefers Docker's gateway alias when infra is this machine."""
    try:
        from facetwork.servers import catalog as _srv

        infra = _srv.infra()
        ip = _srv.resolve_ip(infra) if infra else None
        if ip and (ip.startswith("127.") or ip == "::1"):
            ip = lan_ip() or ip
        return ip
    except Exception as exc:  # noqa: BLE001
        if log:
            log(f"infra-IP resolve failed: {exc}")
        return None


def service_ips(*, log=None, strict: bool = False) -> dict[str, str]:
    """Map each ``INFRA_HOST_NAMES`` entry to the IP it should resolve to.

    ⚠️ These names used to ALL point at the single ``infra: true`` host, because
    Mongo, MinIO, PostGIS and the extract server did all live on one box. They no
    longer do: the fleet's MongoDB moved to its own host on 2026-09-13 while
    MinIO stayed put (it stayed on the infra host). Collapsing the
    four names onto one address would therefore point ``afl-minio`` at the Mongo
    host and take the object store out fleet-wide.

    So each name is resolved INDEPENDENTLY through the server catalog: if some
    entry carries the name as an alias, that entry's IP wins. A name no entry
    claims falls back to the infra host, which is exactly the previous
    behaviour — so this is inert for any fleet that still runs one infra box.

    ⚠️ ``strict=True`` is for callers that ACT destructively on the answer. A
    name whose catalog entry exists but does not resolve right now (its host's
    WiFi dropped, mDNS was slow) is then LEFT OUT rather than given the infra
    host's address. Measured 2026-10-14: the Mongo host's lookup failed
    intermittently, the fallback named the infra host, and the env-drift check
    recreated all 24 runners on a host 8 times, restarting a 3-hour build each
    time. "Could not resolve" is not "moved to the infra host".
    """
    out: dict[str, str] = {}
    infra_ip = resolve_infra_ip(log=log)
    try:
        from facetwork.servers import catalog as _srv

        for name in INFRA_HOST_NAMES:
            entry = _srv.find(name)
            ip = None
            if entry:
                ip = _srv.resolve_ip(entry)
                # Same loopback guard as resolve_infra_ip: on the host that OWNS
                # the service the name resolves to 127.0.0.1, which inside a
                # container is the container itself.
                if ip and (ip.startswith("127.") or ip == "::1"):
                    ip = lan_ip() or ip
            if not ip:
                if entry and strict:
                    if log:
                        log(f"{name}: its host did not resolve; left unjudged")
                    continue
                ip = infra_ip
            if ip:
                out[name] = ip
    except Exception as exc:  # noqa: BLE001
        if strict:
            if log:
                log(f"service-IP resolve failed ({exc}); nothing judged this time")
            return {}
        if log:
            log(f"service-IP resolve failed ({exc}); falling back to one infra IP")
        if infra_ip:
            out = dict.fromkeys(INFRA_HOST_NAMES, infra_ip)
    return out


def resolve_mongo_ip(*, log=None) -> str | None:
    """IP of the host serving ``afl-mongodb`` — its own catalog entry if one
    claims that alias, else the infra host."""
    return service_ips(log=log).get("afl-mongodb") or resolve_infra_ip(log=log)


def container_service_ip(name: str, *, log=None) -> str | None:
    """What container ``extra_hosts`` should map ONE afl-* name to.

    Same contract as :func:`container_infra_ip` (Docker's ``host-gateway`` alias
    when that service runs on THIS machine, so it is immune to our own DHCP
    drift) but resolved per service, so afl-mongodb and afl-minio can differ."""
    try:
        from facetwork.servers import catalog as _srv

        if _srv.find(name):
            return _srv.container_ip(name)
    except Exception as exc:  # noqa: BLE001
        if log:
            log(f"container-IP resolve for {name} failed: {exc}")
    return container_infra_ip(log=log)


def container_infra_ip(*, log=None) -> str | None:
    """What container ``extra_hosts`` should map the afl-* names to: Docker's
    ``host-gateway`` alias when infra is this machine (immune to this host's own
    DHCP drift), else the resolved infra IP. See servers.catalog.container_ip."""
    try:
        from facetwork.servers import catalog as _srv

        return _srv.container_ip()
    except Exception as exc:  # noqa: BLE001
        if log:
            log(f"container-IP resolve failed: {exc}")
        return resolve_infra_ip(log=log)


def _container_resolves(container: str, name: str) -> str | None:
    """The IPv4 ``name`` resolves to INSIDE ``container``, or None.

    ``ahostsv4``, NOT ``hosts``: plain ``getent hosts`` is AF_UNSPEC and prefers
    the AAAA answer, so on an IPv6-enabled compose network it returns the
    service's container address from Docker's embedded DNS and never sees the
    IPv4 /etc/hosts entry we write. Comparing against that made every poll
    report drift and rewrite a file that was already correct — 16 containers,
    forever, with a misleading "drift:" line each time."""
    try:
        out = subprocess.run(
            ["docker", "exec", container, "getent", "ahostsv4", name],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.split()
        return out[0] if out else None
    except Exception:  # noqa: BLE001
        return None


def _container_gateway_ip(container: str) -> str | None:
    """The address ``host-gateway`` resolves to INSIDE ``container`` (Docker
    publishes it as host.docker.internal). ``None`` if it doesn't resolve."""
    return _container_resolves(container, "host.docker.internal")


def _rewrite_hosts(content: str, ip_or_map, names=INFRA_HOST_NAMES) -> str:
    """Return /etc/hosts content with each ``names`` entry pointed at its own
    address (adding any that are missing). Order preserved; other lines
    untouched.

    ``ip_or_map`` is either a single IP — every name gets it, the historical
    one-infra-host behaviour — or a ``{name: ip}`` mapping from
    :func:`service_ips`, which is what lets ``afl-mongodb`` and ``afl-minio``
    live on DIFFERENT machines. A name absent from the mapping is left alone
    rather than guessed at: writing a wrong address is worse than leaving a
    stale one, because the stale one is at least diagnosable.
    """
    mapping = dict.fromkeys(names, ip_or_map) if isinstance(ip_or_map, str) else dict(ip_or_map)
    nameset = set(names)
    seen: set[str] = set()
    out: list[str] = []
    for ln in content.splitlines():
        parts = ln.split()
        if len(parts) >= 2 and parts[1] in nameset and parts[1] in mapping:
            out.append(f"{mapping[parts[1]]}\t{parts[1]}")
            seen.add(parts[1])
        else:
            out.append(ln)
    for n in nameset - seen:
        if n in mapping:
            out.append(f"{mapping[n]}\t{n}")
    return "\n".join(out) + "\n"


# Non-runner containers that also reach the afl-* services and therefore also
# go stale when one moves. They are NOT fleet-agent managed, so nothing else
# maintains their addresses.
#
# ⚠️ The drift self-heal matched `facetwork-runner-` only, on the reasonable
# assumption that runners are what talk to Mongo. They are not the only ones:
# when MongoDB moved off the infra host on 2026-09-13 the DASHBOARD kept
# pointing at the old address and stopped answering on :8080 entirely, because
# it reached Mongo through the stopped container's compose alias. It had to be
# repaired by hand, with a literal IP — which is exactly the kind of pin that
# goes stale on the next DHCP lease and that this function exists to prevent.
_EXTRA_AFL_CONTAINERS = ("facetwork-dashboard", "facetwork-mongo-express")


def _runner_containers() -> list[str]:
    """Containers whose afl-* /etc/hosts entries the agent maintains.

    The runners, plus the infra UIs that consume the same names. Only those
    actually present on THIS host are returned, so a host without a dashboard
    simply gets the runners."""
    names: list[str] = []
    try:
        out = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}", "--filter", "name=facetwork-runner-"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        names = [n for n in out.stdout.split() if n]
    except Exception:
        return []
    for extra in _EXTRA_AFL_CONTAINERS:
        try:
            out = subprocess.run(
                ["docker", "ps", "--format", "{{.Names}}", "--filter", f"name=^{extra}$"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            names += [n for n in out.stdout.split() if n]
        except Exception:
            continue
    return names


def _this_host_addresses() -> set[str]:
    """IPv4 addresses that mean THIS machine (for "does that service run here?")."""
    out: set[str] = set()
    try:
        from facetwork.servers import catalog as _srv  # noqa: PLC0415

        out |= set(_srv._local_addresses())
    except Exception:  # noqa: BLE001
        pass
    ip = lan_ip()
    if ip:
        out.add(ip)
    return out


def refresh_container_hosts(ip_or_map, *, log=None) -> list[str]:
    """Patch each running runner container whose afl-* entries have drifted, so
    those names resolve to their current addresses. Rewrites /etc/hosts in place
    via ``cat > /etc/hosts`` (truncate-in-place works on docker's bind-mounted
    file; ``sed -i`` / rename does not). Returns the names of containers actually
    patched. A no-op when nothing drifted, so it's cheap to call every poll.

    ``ip_or_map`` accepts a single IP (legacy one-infra-host form) or the
    ``{name: ip}`` mapping from :func:`service_ips`.

    ⚠️ Drift is checked across EVERY name, not just ``afl-mongodb``. It used to
    check only that one, on the assumption that all four moved together — true
    while one host served them all, false since MongoDB moved off the infra box
    on 2026-09-13. Under the old check, a MinIO-only move would have been
    invisible: afl-mongodb still matched, so the function returned early and
    left afl-minio pointing at nothing.
    """
    say = log or (lambda _m: None)
    mapping = (
        dict.fromkeys(INFRA_HOST_NAMES, ip_or_map)
        if isinstance(ip_or_map, str)
        else dict(ip_or_map)
    )
    patched: list[str] = []
    for c in _runner_containers():
        try:
            drifted = {}
            for name, want in mapping.items():
                cur = _container_resolves(c, name)
                if cur != want:
                    drifted[name] = (cur, want)
            if not drifted:
                continue
            # Created with `afl-mongodb:host-gateway` (infra is this machine):
            # that mapping is maintained by Docker and can never go stale, so
            # "differs from the LAN IP" is not drift — leave it alone, or we
            # would rewrite it back every poll and downgrade it to an address
            # that dies on the next DHCP lease.
            gw = _container_gateway_ip(c)
            if gw:
                # Names created as `<name>:host-gateway` (that service runs on
                # THIS machine): Docker maintains the mapping and it can never go
                # stale, so "differs from the LAN IP" is not drift — rewriting it
                # would downgrade it to an address that dies on the next lease.
                #
                # ⚠️ Only when the service STILL runs here. A gateway entry for a
                # service that has MOVED is exactly the drift this exists to fix,
                # and skipping it unconditionally hid one (2026-09-29): the OSM
                # extract server moved off the infra host, and the infra host's runners
                # kept resolving afl-extracts to the infra host's own, now-empty server
                # for two weeks while every other host was self-healed.
                mine = _this_host_addresses()
                for name in [n for n, (cur, want) in drifted.items() if cur == gw and want in mine]:
                    drifted.pop(name)
                if not drifted:
                    continue
            content = subprocess.run(
                ["docker", "exec", c, "cat", "/etc/hosts"],
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout
            subprocess.run(
                ["docker", "exec", "-i", c, "sh", "-c", "cat > /etc/hosts"],
                input=_rewrite_hosts(
                    content,
                    {n: mapping[n] for n in drifted} if len(drifted) < len(mapping) else mapping,
                    names=set(drifted) if len(drifted) < len(mapping) else INFRA_HOST_NAMES,
                ),
                text=True,
                check=True,
                timeout=15,
                capture_output=True,
            )
            patched.append(c)
            for name, (cur, want) in drifted.items():
                say(f"drift: {c} {name} {cur} → {want} (runner auto-reconnects)")
        except Exception as exc:  # noqa: BLE001 - one bad container shouldn't stop the rest
            say(f"could not refresh {c}: {exc}")
    return patched


# Hosts that a RUNNER CONTAINER can never reach, however valid they are for a
# process on the host. Inside a bridge-networked container 127.0.0.1 is the
# container itself, so a runner configured this way starts, finds no MongoDB and
# crash-loops -- while `docker ps` reports it Up and the fleet agent reports the
# version applied. Nothing in the fleet notices.
_LOOPBACK_HOSTS = frozenset({"localhost", "::1", "0.0.0.0", "0"})


def container_unusable_host(url: str | None) -> str | None:
    """Return the host of ``url`` when a container could never reach it, else None.

    Kept here, as ONE function used by both the agent and its tests, because the
    bug this catches is a parsing bug: a test that re-implements the extraction
    can pass while the caller still lets the bad value through. (It did: an
    IPv6 literal ``mongodb://[::1]:27017`` slipped past a `split(":")[0]`
    version, which yields ``"["``.)
    """
    if not url:
        return None
    rest = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", url).split("/")[0]
    # Strip any userinfo (user:pw@) before the host.
    rest = rest.rsplit("@", 1)[-1]
    if rest.startswith("["):  # bracketed IPv6 literal
        host = rest[1 : rest.index("]")] if "]" in rest else rest[1:]
    else:
        host = rest.split(":")[0]
    host = host.strip().lower()
    if host in _LOOPBACK_HOSTS or host.startswith("127."):
        return host or url
    return None


# Endpoint variables that may carry a literal infra address. A stale IP in any
# of these makes a runner unreachable in a way /etc/hosts patching cannot fix.
_ENDPOINT_VARS = (
    "FW_MONGODB_URL",
    "FW_S3_ENDPOINT",
    "FW_DASHBOARD_URL",
    "FW_POSTGIS_URL",
    "FW_OSM_SELFHOST_BASE_URL",
)

# Which afl-* service each endpoint variable points at. Needed since MongoDB
# moved off the infra host (2026-09-13): comparing FW_MONGODB_URL against the
# INFRA ip would mark every correctly-configured runner as drifted, and `watch`
# RECREATES on that signal — an endless recreate loop across the whole fleet.
# A var with no entry here is compared against the infra host, as before.
_ENDPOINT_VAR_SERVICE = {
    "FW_MONGODB_URL": "afl-mongodb",
    "FW_S3_ENDPOINT": "afl-minio",
    "FW_POSTGIS_URL": "afl-postgres",
    "FW_OSM_SELFHOST_BASE_URL": "afl-extracts",
}
_IPV4 = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")


def _container_env(name: str) -> dict:
    try:
        out = subprocess.run(
            ["docker", "inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}", name],
            capture_output=True,
            text=True,
            timeout=10,
        )
        env = {}
        for line in out.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                env[k] = v
        return env
    except Exception:
        return {}


_DEFAULT_PORTS = {"mongodb": 27017, "http": 80, "https": 443, "postgresql": 5432, "postgres": 5432}
_answer_cache: dict[tuple[str, int], tuple[float, bool]] = {}


def _endpoint_answers(value: str, ip: str, timeout: float = 3.0) -> bool:
    """Whether ``ip`` accepts a TCP connection on the port ``value`` (a URL)
    names. Cached for a minute; unparseable values count as not answering."""
    import socket
    import time as _time
    from urllib.parse import urlsplit

    try:
        u = urlsplit(value)
        port = u.port or _DEFAULT_PORTS.get(u.scheme.split("+")[0])
    except ValueError:
        return False
    if not port:
        return False
    key = (ip, int(port))
    hit = _answer_cache.get(key)
    if hit and _time.time() - hit[0] < 60:
        return hit[1]
    try:
        with socket.create_connection(key, timeout=timeout):
            ok = True
    except OSError:
        ok = False
    _answer_cache[key] = (_time.time(), ok)
    return ok


def stale_env_containers(ip_or_map, *, log=None) -> list[tuple[str, str, str]]:
    """(container, variable, stale_ip) for env endpoints pinned to the wrong IP.

    ⚠️ THIS IS THE HOLE /etc/hosts PATCHING CANNOT REACH, and it cost a real
    outage. When the infra host's DHCP lease moved, every runner kept
    ``FW_MONGODB_URL=mongodb://<old-ip>:27017`` in its ENVIRONMENT, baked in at
    creation. The containers stayed "Up" for days, logged "Heartbeat failed"
    every 30s, and stopped registering — while `refresh_container_hosts`
    correctly reported "no drift", because the /etc/hosts entries it owns were
    fine. Two places can hold an address; the self-heal only covered one.

    ⚠️ Reports rather than fixes, because a container's environment is IMMUTABLE
    after creation. The only cure is recreation, which belongs to whoever owns
    the compose invocation — so this returns findings and the agent acts.

    ⚠️ A pinned address that still ANSWERS is not drift. Recreating is
    justified only because a stale endpoint means the runner is already dead;
    an address that differs from today's lookup but serves is a live runner.
    Measured 2026-10-15: the Mongo host gained a second address (a new wired
    adapter beside the old one), its name resolved to either, and the agent
    recreated all 24 runners on a host whenever the lookup flipped -- killing
    a running build. So a differing address is probed (TCP connect to its
    port) and reported only if nothing answers there.
    """
    say = log or (lambda _m: None)
    answers = _endpoint_answers
    # Accept a single IP (legacy) or the {name: ip} map from service_ips().
    if isinstance(ip_or_map, str):
        infra_ip, svc = ip_or_map, {}
    else:
        svc = dict(ip_or_map)
        infra_ip = svc.get("afl-minio") or next(iter(svc.values()), None)

    def _want(var: str) -> str | None:
        # A variable whose service is missing from the map is not judged: the
        # map leaves out what it could not resolve (service_ips strict), and
        # filling the gap with the infra IP is what flagged every correct
        # FW_MONGODB_URL as drift. Only the legacy single-IP form and variables
        # with no service of their own compare against the infra IP.
        service = _ENDPOINT_VAR_SERVICE.get(var)
        if service and svc:
            return svc.get(service)
        return infra_ip

    out: list[tuple[str, str, str]] = []
    for c in _runner_containers():
        # One unreadable container must not stop the sweep — the same contract
        # refresh_container_hosts holds. A host with 23 runners should report the
        # 22 it could read, not nothing because the 23rd was mid-restart.
        try:
            env = _container_env(c)
        except Exception as exc:  # noqa: BLE001
            say(f"could not read env of {c}: {exc}")
            continue
        for var in _ENDPOINT_VARS:
            val = env.get(var) or ""
            for found in _IPV4.findall(val):
                # A loopback or container-network address is deliberate, not drift.
                if found.startswith(("127.", "172.", "0.")):
                    continue
                want = _want(var)
                if want and found != want:
                    if answers(val, found):
                        say(
                            f"{c} {var} pins {found} (lookup says {want}) but it answers "
                            f"-- left alone"
                        )
                        continue
                    out.append((c, var, found))
                    say(
                        f"env drift: {c} {var} pins {found}, "
                        f"{_ENDPOINT_VAR_SERVICE.get(var, 'infra')} is {want}"
                    )
    return out


# ---------------------------------------------------------------------------
# Server groups — restrict which roles a host brings up
# ---------------------------------------------------------------------------

DEFAULT_SERVER_GROUP = "runner"


def host_server_group() -> str:
    """This host's server-group label (FW_SERVER_GROUP, default 'runner').

    The group is a deployment-chosen tag; it decides which central roles this
    host actually brings up (see :func:`role_in_group`)."""
    return os.environ.get("FW_SERVER_GROUP") or DEFAULT_SERVER_GROUP


def role_in_group(spec: dict, host_group: str) -> bool:
    """Whether a role with this central-config spec should run on `host_group`.

    A role MAY carry ``server_groups: [name, ...]``. When present and non-empty
    the role runs ONLY on hosts whose group is in the list; when absent or empty
    it runs everywhere. The empty-means-everywhere default is what makes the
    feature backward-compatible — a fleet that sets no ``server_groups`` anywhere
    behaves exactly as it did before groups existed. Routing correctness does not
    depend on this (a runner only ever claims tasks it has a handler for); the
    gate only decides which runners a host bothers to START, so heavy domains can
    be kept off under-provisioned machines."""
    groups = spec.get("server_groups") or []
    return (not groups) or (host_group in groups)


# ---------------------------------------------------------------------------
# Image platforms — a role's image must carry THIS host's architecture
# ---------------------------------------------------------------------------
#
# ⚠️ Why this exists (measured 2026-09-29): the Java gh-router image was pushed
# single-arch (arm64) while the heavy group it runs in had gained three x86
# hosts. Compose pulled it without complaint — a registry serves a single-arch
# manifest to any client — and the container crash-looped `exec format error`
# 46 times on two x86 heavy hosts while `fleet status` reported both hosts
# "up-to-date". The architecture is a property of the IMAGE, knowable before
# anything is started, so it is checked there rather than discovered by a
# restart loop.

_ARCH_ALIASES = {
    "x86_64": "amd64",
    "amd64": "amd64",
    "x64": "amd64",
    "aarch64": "arm64",
    "arm64": "arm64",
    "arm64v8": "arm64",
}


def normalize_arch(arch: str | None) -> str | None:
    """Docker's name for a CPU architecture (``amd64``/``arm64``), or None."""
    if not arch:
        return None
    a = arch.strip().lower()
    if a.startswith("linux/"):
        a = a.split("/", 1)[1]
    return _ARCH_ALIASES.get(a, a or None)


def host_docker_arch() -> str | None:
    """Architecture of the containers THIS host's Docker engine runs natively.

    Asks the engine, not the OS: on Apple Silicon the engine is a linux/arm64
    VM, and that is what an image has to match. Falls back to the host CPU."""
    try:
        out = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Arch}}"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        a = normalize_arch(out.stdout)
        if out.returncode == 0 and a:
            return a
    except Exception:  # noqa: BLE001
        pass
    import platform

    return normalize_arch(platform.machine())


def _split_image_ref(image: str) -> tuple[str, str, str] | None:
    """(registry, repository, tag-or-digest) for a PRIVATE-registry reference.

    None for a Docker Hub reference (no registry host in the first component):
    those need token auth and are not what the fleet pins roles to."""
    first, sep, rest = image.partition("/")
    if not sep or not ("." in first or ":" in first or first == "localhost"):
        return None
    if "@" in rest:
        repo, ref = rest.split("@", 1)
    elif ":" in rest.rsplit("/", 1)[-1]:
        repo, ref = rest.rsplit(":", 1)
    else:
        repo, ref = rest, "latest"
    return first, repo, ref


_MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)


def _registry_json(url: str, accept: str, timeout: float) -> dict:
    import urllib.request

    req = urllib.request.Request(url, headers={"Accept": accept})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return json.loads(resp.read().decode())


def archs_from_manifest(manifest: dict) -> set[str] | None:
    """Architectures a manifest LIST / OCI index offers, or None for a single
    manifest (whose architecture lives in its config blob, not here).

    Attestation entries (``unknown/unknown``, pushed by buildx provenance) are
    not runnable platforms and are ignored."""
    entries = manifest.get("manifests")
    if entries is None:
        return None
    out = set()
    for m in entries:
        p = m.get("platform") or {}
        if p.get("os") not in (None, "linux"):
            continue
        a = normalize_arch(p.get("architecture"))
        if a and a != "unknown":
            out.add(a)
    return out


def image_archs(image: str, *, timeout: float = 10.0) -> set[str] | None:
    """Architectures ``image`` can run on, read from its registry — or None when
    that cannot be determined (Docker Hub reference, registry unreachable).

    None means "unknown", and callers must treat it as permission, not refusal:
    an offline registry is already fatal to the pull that follows, and refusing
    here too would only replace compose's error with a vaguer one.

    Registries are addressed over plain HTTP first (the fleet registry is an
    insecure registry:2) and HTTPS second. ``host.docker.internal`` is a name
    only containers resolve, so from this host process it means localhost."""
    parts = _split_image_ref(image)
    if not parts:
        return None
    registry, repo, ref = parts
    host = registry.replace("host.docker.internal", "localhost", 1)
    for scheme in ("http", "https"):
        base = f"{scheme}://{host}/v2/{repo}"
        try:
            man = _registry_json(f"{base}/manifests/{ref}", _MANIFEST_ACCEPT, timeout)
        except Exception:  # noqa: BLE001
            continue
        listed = archs_from_manifest(man)
        if listed is not None:
            return listed
        digest = (man.get("config") or {}).get("digest")
        if not digest:
            return None
        try:
            cfg = _registry_json(f"{base}/blobs/{digest}", "*/*", timeout)
        except Exception:  # noqa: BLE001
            return None
        a = normalize_arch(cfg.get("architecture"))
        return {a} if a else None
    return None


def image_arch_refusal(image: str, host_arch: str | None = None) -> str | None:
    """Why this host must NOT start ``image`` — or None if it may.

    Refuses only on POSITIVE evidence (the registry lists the image's platforms
    and this host's is not among them); unknown on either side permits."""
    have = image_archs(image)
    me = host_arch or host_docker_arch()
    if have is None or not me or me in have:
        return None
    return (
        f"image {image} is built for {'/'.join(sorted(have)) or 'no platform'} "
        f"only; this host's Docker runs linux/{me} (it would crash-loop "
        f"'exec format error'). Rebuild it multi-arch — for gh-router: "
        f"`fw fleet agent-image gh-router`"
    )


def fleet_archs(server_groups: list[str] | None = None) -> dict[str, str]:
    """{host: arch} from the server catalog, limited to ``server_groups`` when
    given (empty/None = every host — the same rule as :func:`role_in_group`).

    The catalog is the declared fleet, which is what a role image must cover:
    a host that is merely offline today still pulls the image when it returns."""
    here = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.dirname(os.path.dirname(os.path.dirname(here)))
    if repo not in sys.path:
        sys.path.insert(0, repo)
    from facetwork.servers import catalog  # noqa: PLC0415

    out = {}
    for s in catalog.servers():
        if server_groups and s.get("group") not in server_groups:
            continue
        a = normalize_arch((s.get("capacity") or {}).get("arch"))
        if a:
            out[s.get("name", "?")] = a
    return out


def remove_service_containers(service: str) -> list[str]:
    """Force-remove every container of compose ``service`` on this host.

    For a container that cannot run here at all (wrong architecture): it is
    ``restart: unless-stopped``, so leaving it means a restart loop forever.

    ⚠️ Spares the per-region routers (compose projects ``fw-gh-*``, see
    ``_routers.py``): they run the same ``runner-graphhopper`` SERVICE as the
    legacy fleet-wide router, so a host skipping that legacy role would
    otherwise delete every region router it holds, every cycle."""
    try:
        rows = subprocess.run(
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                f"label=com.docker.compose.service={service}",
                "--format",
                '{{.ID}}\t{{.Label "com.docker.compose.project"}}',
            ],
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.splitlines()
        ids = [
            r.split("\t", 1)[0]
            for r in rows
            if r.strip() and not r.split("\t", 1)[-1].startswith("fw-gh-")
        ]
        if ids:
            subprocess.run(["docker", "rm", "-f", *ids], capture_output=True, timeout=60)
        return ids
    except Exception:  # noqa: BLE001
        return []


def parse_role_groups(value: str) -> tuple[str, list[str]]:
    """Parse a ``ROLE:group1,group2`` CLI value (``ROLE:`` clears the restriction).

    Returns ``(role, groups)``; an empty ``groups`` list means "run everywhere"."""
    role, sep, rest = value.partition(":")
    role = role.strip()
    if not role or not sep:
        raise ValueError(f"--role-groups expects ROLE:group1,group2 (got {value!r})")
    groups = [g.strip() for g in rest.split(",") if g.strip()]
    return role, groups


# ---------------------------------------------------------------------------
# Secret store (Fernet)
# ---------------------------------------------------------------------------


def gen_key() -> str:
    from cryptography.fernet import Fernet

    return Fernet.generate_key().decode()


def _fernet():
    key = os.environ.get("FW_FLEET_KEY")
    if not key:
        raise RuntimeError(
            "FW_FLEET_KEY is not set. Generate one with `fleet secret gen-key`, "
            "then export it on each host (and the admin) to use the secret store."
        )
    try:
        from cryptography.fernet import Fernet

        return Fernet(key.encode() if isinstance(key, str) else key)
    except Exception as exc:
        raise RuntimeError(f"invalid FW_FLEET_KEY: {exc}") from exc


def set_minio_secret(db, access_key: str, secret_key: str) -> None:
    token = _fernet().encrypt(
        json.dumps({"access_key": access_key, "secret_key": secret_key}).encode()
    )
    db.fleet_secrets.update_one(
        {"_id": "default"}, {"$set": {"minio_enc": token.decode()}}, upsert=True
    )


def get_minio_secret(db) -> dict | None:
    """Decrypt the stored MinIO creds, or None if no secret is stored. Raises if
    FW_FLEET_KEY is missing/wrong while a secret exists."""
    doc = db.fleet_secrets.find_one({"_id": "default"})
    if not doc or not doc.get("minio_enc"):
        return None
    return json.loads(_fernet().decrypt(doc["minio_enc"].encode()))
