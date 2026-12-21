# MongoDB authentication

The fleet database ran with **no users**: on 2026-12-21, `fw db auth status`
listed 59 connections from 8 machines and their containers, none of them
authenticated. Anyone who can reach port 27017 can rewrite `fleet_config`, and
`fleet_config` decides which image every host runs, so an open database is an
open door to every runner host, not just to the data.

This page is the procedure for closing it without taking the fleet down, and
the design it relies on.

## 1. Design

* **Two users**, both in `admin`:
  * `fw_app` — `readWriteAnyDatabase` + `clusterMonitor`. Every runner,
    agent, dashboard, tool and domain connects as this user. `clusterMonitor` is
    needed for the start-up write-concern check (`getDefaultRWConcern`) and
    `currentOp`.
  * `fw_admin` — `root`. Used for user management and `mongodump`. Only
    the operator's machine and the database host hold it.
* **Credentials live in one private file per host**, never in a URL that is
  written down. `fw_app` is in `~/.facetwork/fleet-secrets.env` (chmod 600,
  already the home of the fleet's API keys) as `FW_MONGODB_USERNAME` /
  `FW_MONGODB_PASSWORD`. `fw_admin` is in `~/.facetwork/mongo-admin.env`.
  Passwords are 48 hex characters, so they are safe unquoted in a URL and in a
  shell file.
* **URLs stay credential-free.** Discovery, `.env.fleet`, the server catalog
  and every log line keep `mongodb://host:27017`.
  `facetwork.mongo_auth.with_credentials` adds the credentials when a client
  connects. It re-reads this host's secrets file on every connect and falls back
  to the environment only when the file has none, so a process started by
  launchd, cron, an IDE or an MCP client needs no wiring of its own, and a
  long-running process that sourced the file at start cannot keep a rotated
  password (that happened on the first rotation). The one place a URL carries the credentials is where it is handed to
  a process that cannot read the host's file: the fleet agent puts the
  credentialed URL into each runner container's `FW_MONGODB_URL`. That covers
  the Python runners and the Java, Go, Scala and TypeScript agents, with no code
  change in any of them.
* **Loopback is left alone.** A `localhost` URL is a standalone or test
  database (`fw mode local`, a developer's machine) that does not have the
  fleet's users, and MongoDB refuses a login for a user it does not know even
  when it requires none. `FW_MONGODB_AUTH_LOOPBACK=1` overrides.
* **An explicit user in a URL wins**, so `mongodb://other:pw@host` is never
  rewritten.
* **Nothing prints a password.** `fw db auth` writes credentials to files and
  sends them over ssh stdin. `backup-mongo` hands the password to
  `mongodump` through a `--config` file fed on stdin, never on a command
  line, where other users of the database host could read it in `ps`.
  `mongo_auth.redact(url)` is for any URL that might carry one.

## 2. Procedure

The order is what makes this zero-downtime. Users that exist but are not yet
required change nothing; credentials naming a user that does not exist fail
every login. So:

| Step | Command | Effect |
|---|---|---|
| 1 | `fw db auth create-users` | `fw_admin` + `fw_app` created; enforcement still off |
| 2 | `fw db auth push HOST…` (`--admin` for the database host) | each host's secrets file gets the credentials |
| 3 | roll out (`fw fleet rollout`) | runners are recreated with the credentialed URL |
| 4 | restart anything not fleet-managed (dashboard, mongo-express, MCP, timers) | — |
| 5 | `fw db auth status` until **0 unauthenticated** | lists the stragglers by address and driver |
| 6 | enforce: add `--auth` to the mongod command on the database host, recreate the container | refuses unauthenticated clients |

**Rollback of step 6:** remove `--auth` and recreate the container. Steps 1–5
need no rollback: with enforcement off, an authenticated connection and an
unauthenticated one behave the same.

**Rotating the application password.** Once a user exists, MongoDB rejects a
client that presents a wrong password even while enforcement is off, so
changing `fw_app`'s password in place (`--rotate`) breaks every new
connection until each client is recreated. Rotate with a second user instead:

1. `fw db auth create-users --app-user fw_app2 --only fw_app2`
2. `fw db auth push HOST…`
3. roll out (and restart what the fleet does not manage)
4. confirm in the mongod log that new connections authenticate as `fw_app2`
5. `fw db auth drop-user fw_app`, after which the old password opens nothing

This was first needed on 2026-12-21, an hour after the users were created: three
places printed the URL the agent hands containers (`runner/start`, the runner
entrypoints and the Java gh-router), which wrote the `fw_app` password into
the fleet-agent log on every host and into each container's log. They print
through `fw_redact_url` (shell) and `mongo_auth.redact` (Python) now; a new
print of a Mongo URL must do the same.

## 3. `fw db auth status`

Exit **0** when enforcement is on, **1** when it is off, **2** when it cannot
tell; with `--log`, 0 means no straggler. Lists the users and whether
enforcement is on, and groups the open connections by client address and driver. ⚠️ **`currentOp` cannot say who is
authenticated**: idle connections carry no user at all, and every driver keeps
monitoring connections (the streaming `hello`) that never log in, by design.
Measured 2026-12-21 after the rollout: every runner process authenticated, and
`currentOp` still showed all but one connection without a user. The
authoritative record is mongod's own log, where each new connection either logs
`Successfully authenticated` (id 5286306) or does not: PyMongo opens two
unauthenticated monitoring connections per authenticated pool connection, the
Java driver three. A client address with connections in the log and **no**
authentication at all is a straggler. `status --log` reads it on the database
host over ssh.

## 4. What this does not cover

* **MinIO** still uses its root credentials, which are shared with every runner.
  Giving runners a non-root user with a read-write policy, then rotating the
  root password, is the next step.
* **The image registry** is plain HTTP without authentication, so a host on
  the network can push an image tagged as the fleet's.
* **Transport** is unencrypted: credentials cross the LAN in the clear (SCRAM
  does not send the password itself, but the traffic is readable). TLS on
  mongod is separate work.
