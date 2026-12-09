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

"""``fw ffl approvals`` / ``fw ffl approve`` / ``fw ffl reject``.

Lists and decides ``fw.human.Approve`` steps. The decider is this shell's
identity (``git config user.email``, else ``$USER@host``), recorded with
``source = "cli"``. That trusts whoever has a shell and database access,
which is the control plane's trust model today (it is unauthenticated); the
dashboard, with its ``approve`` right, is the narrower door.

``approvals --check`` exits 0 when nothing is forgotten, 1 when an approval has
waited more than 24 h, 2 when it could not ask (offline must not alarm).
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time

from facetwork.runtime import approvals


def _identity() -> str:
    try:
        email = subprocess.run(
            ["git", "config", "user.email"], capture_output=True, text=True, timeout=5
        ).stdout.strip()
    except Exception:  # noqa: BLE001
        email = ""
    if email:
        return email
    return f"{os.environ.get('USER', 'unknown')}@{socket.gethostname().split('.')[0]}"


def _store(url: str):
    from facetwork.runtime.mongo_store import MongoStore

    db = os.environ.get("FW_MONGODB_DATABASE") or "facetwork"
    return MongoStore(url, db, create_indexes=False)


def _age(hours: float) -> str:
    return f"{hours / 24:.1f}d" if hours >= 48 else f"{hours:.1f}h"


def _when(ms: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ms / 1000)) if ms else "-"


def _print_pending(rows: list, now: int) -> None:
    print(f"{'id':<14}{'waited':>8}  {'deadline':<17}{'workflow':<34}subject")
    print("-" * 100)
    for a in rows:
        mark = "  <-- FORGOTTEN" if a.age_hours(now) >= approvals.FORGOTTEN_HOURS else ""
        print(
            f"{a.task_id[:12]:<14}{_age(a.age_hours(now)):>8}  {_when(a.deadline or 0):<17}"
            f"{(a.workflow_name or a.workflow_id[:12])[:33]:<34}{a.subject[:60]}{mark}"
        )
        if a.approvers:
            print(f"{'':<24}approvers: {', '.join(a.approvers)}")


def _print_decided(rows: list) -> None:
    print(f"{'id':<14}{'decided':<17}{'outcome':<10}{'by':<32}subject")
    print("-" * 100)
    for a in rows:
        d = a.decision or {}
        outcome = "FAILED" if d.get("fail") else ("approved" if d.get("approved") else "rejected")
        print(
            f"{a.task_id[:12]:<14}{_when(d.get('decided_at', 0)):<17}{outcome:<10}"
            f"{str(d.get('decided_by', ''))[:31]:<32}{a.subject[:50]}"
        )
        if d.get("comment"):
            print(f'{"":<14}"{d["comment"][:80]}"')


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="fw ffl approvals")
    p.add_argument("action", choices=["list", "approve", "reject"])
    p.add_argument("id", nargs="?", default="", help="approval id (a prefix is enough)")
    p.add_argument("-m", "--comment", default="")
    p.add_argument("--all", action="store_true", help="list decided approvals too")
    p.add_argument("--check", action="store_true", help="exit 1 if one waited > 24 h")
    p.add_argument("--show", action="store_true", help="print one approval's payload")
    p.add_argument("--json", action="store_true")
    p.add_argument(
        "--mongo", default=os.environ.get("FW_MONGODB_URL") or "mongodb://localhost:27017"
    )
    a = p.parse_args(argv)

    try:
        store = _store(a.mongo)
        if a.action == "list":
            if a.show:
                if not a.id:
                    p.error("--show needs an approval id")
                one = approvals.find_by_prefix(store, a.id)
                print(json.dumps({**one.__dict__, "deadline": one.deadline}, indent=2, default=str))
                return 0
            pending = approvals.list_pending(store)
            decided = approvals.list_decided(store) if a.all else []
    except approvals.ApprovalError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 — offline is "could not verify", never "alarm"
        print(f"could not query {a.mongo}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    now = int(time.time() * 1000)
    if a.action == "list":
        forgotten = [x for x in pending if x.age_hours(now) >= approvals.FORGOTTEN_HOURS]
        if a.json:
            print(
                json.dumps(
                    {
                        "pending": [x.__dict__ for x in pending],
                        "decided": [x.__dict__ for x in decided],
                    },
                    default=str,
                    indent=2,
                )
            )
        else:
            if pending:
                print(f"{len(pending)} approval(s) waiting:\n")
                _print_pending(pending, now)
            else:
                print("no approvals waiting.")
            if decided:
                print(f"\n{len(decided)} decided (newest first):\n")
                _print_decided(decided)
            if pending:
                print(
                    "\nDecide:  fw ffl approve <id> [-m COMMENT]   |   fw ffl reject <id> [-m COMMENT]"
                )
        if a.check and forgotten:
            print(
                f"\n{len(forgotten)} approval(s) have waited more than "
                f"{approvals.FORGOTTEN_HOURS:.0f} h — nobody is looking at them."
            )
            return 1
        return 0

    if not a.id:
        p.error(f"{a.action} needs an approval id (see: fw ffl approvals)")
    who = _identity()
    try:
        target = approvals.find_by_prefix(store, a.id)
        d = approvals.decide(
            store,
            target.task_id,
            approved=a.action == "approve",
            decided_by=who,
            comment=a.comment,
            source="cli",
        )
    except approvals.AlreadyDecided as exc:
        print(f"not decided: {exc}", file=sys.stderr)
        return 1
    except approvals.ApprovalError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    verb = "approved" if d["approved"] else "rejected"
    print(f"{verb}: {target.subject}  ({target.task_id[:12]}, as {who})")
    print("The workflow continues on the next runner poll.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
