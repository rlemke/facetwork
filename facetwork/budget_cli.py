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

"""``fw ffl budget``: what runs spent on model calls, and their budgets.

* ``fw ffl budget``               runs with a ledger, held ones first
* ``fw ffl budget RUN``           one run's spend by model, its budget, held tasks
* ``fw ffl budget RUN --usd N``   set the run's budget (0 = no limit); releases
                                   the run when its spend is now below it
* ``fw ffl budget --check``       0 ok / 1 a run has been held > 24 h / 2 could
                                   not ask (offline must not alarm)

A held run waits for a person, like an approval; a hold nobody looks at is a
run that silently never finishes, which is why ``--check`` exists.
See docs/architecture/run-cost-ledger.md.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

from facetwork.runtime import cost

#: A run held this long is reported as forgotten by --check.
FORGOTTEN_HOURS = 24.0


def _db(url: str):
    import pymongo

    name = os.environ.get("FW_MONGODB_DATABASE") or "facetwork"
    from facetwork.mongo_auth import with_credentials

    return pymongo.MongoClient(with_credentials(url), serverSelectionTimeoutMS=5000)[name]


def _store(url: str):
    from facetwork.runtime.mongo_store import MongoStore

    name = os.environ.get("FW_MONGODB_DATABASE") or "facetwork"
    return MongoStore(url, name, create_indexes=False)


def _resolve(db, prefix: str) -> str | None:
    if len(prefix) >= 36:
        return prefix
    hits = list(
        db.run_costs.find({"runner_id": {"$regex": "^" + prefix}}, {"runner_id": 1}).limit(2)
    )
    if len(hits) == 1:
        return hits[0]["runner_id"]
    doc = db.runners.find_one({"uuid": {"$regex": "^" + prefix}}, {"uuid": 1})
    return doc["uuid"] if doc else None


def _name(db, runner_id: str) -> str:
    doc = db.runners.find_one({"uuid": runner_id}, {"workflow.name": 1, "workflow_ast.mixins": 1})
    return ((doc or {}).get("workflow") or {}).get("name") or runner_id[:12]


def _budget(db, ledger: dict) -> float | None:
    doc = db.runners.find_one({"uuid": ledger.get("runner_id")}, {"workflow_ast.mixins": 1}) or {}
    return cost.effective_budget(ledger, doc.get("workflow_ast"))


def _usd(v) -> str:
    return f"${float(v or 0):.4f}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="fw ffl budget",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("run", nargs="?", help="runner id (or a unique prefix)")
    ap.add_argument("--usd", type=float, help="set this run's budget in USD (0 = no limit)")
    ap.add_argument("--check", action="store_true", help="exit 1 if a run has been held > 24 h")
    ap.add_argument("--json", action="store_true")
    ap.add_argument(
        "--mongo", default=os.environ.get("FW_MONGODB_URL") or "mongodb://localhost:27017"
    )
    a = ap.parse_args(argv)

    try:
        db = _db(a.mongo)
        db.command("ping")
    except Exception as exc:  # noqa: BLE001
        print(f"could not reach {a.mongo}: {type(exc).__name__}", file=sys.stderr)
        return 2
    now = int(time.time() * 1000)

    if a.check:
        held = list(db.run_costs.find({"held": True}))
        old = [d for d in held if (now - int(d.get("held_at") or now)) / 3600000 >= FORGOTTEN_HOURS]
        for d in old:
            hours = (now - int(d["held_at"])) / 3600000
            print(
                f"held {hours:.0f}h: {_name(db, d['runner_id'])} ({d['runner_id']}) "
                f"spent {_usd(d.get('usd'))} — fw ffl budget {d['runner_id']} --usd N"
            )
        if not old:
            print(f"{len(held)} held run(s), none older than {FORGOTTEN_HOURS:.0f}h.")
        return 1 if old else 0

    if not a.run:
        if a.usd is not None:
            print("--usd needs a run id", file=sys.stderr)
            return 2
        rows = list(
            db.run_costs.find({}, {"_id": 0}).sort([("held", -1), ("updated", -1)]).limit(50)
        )
        if a.json:
            print(json.dumps(rows, indent=2, default=str))
            return 0
        if not rows:
            print("no run has recorded model usage.")
            return 0
        print(f"{'run':<14}{'spent':>12}{'budget':>10}{'calls':>7}  {'state':<6}workflow")
        print("-" * 90)
        for d in rows:
            b = _budget(db, d)
            print(
                f"{d['runner_id'][:12]:<14}{_usd(d.get('usd')):>12}"
                f"{(f'${b:.2f}' if b else '-'):>10}{int(d.get('calls') or 0):>7}  "
                f"{('HELD' if d.get('held') else ''):<6}{_name(db, d['runner_id'])[:40]}"
            )
        return 0

    rid = _resolve(db, a.run)
    if not rid:
        print(f"no run matching {a.run!r}", file=sys.stderr)
        return 2

    if a.usd is not None:
        if a.usd < 0:
            print("--usd must be >= 0 (0 = no limit)", file=sys.stderr)
            return 2
        r = cost.set_budget(_store(a.mongo), rid, a.usd)
        label = f"${r['budget_usd']:.2f}" if r["budget_usd"] else "no limit"
        print(f"{_name(db, rid)}: spent {_usd(r['run_usd'])}, budget {label}")
        if r["released"]:
            print(f"released {r['released']} held task(s); the run continues.")
        elif r["newly_held"]:
            print(f"already over this budget: held {r['newly_held']} pending task(s).")
        elif r["held"]:
            print("still held: spend is at or above the budget.")
        return 0

    d = db.run_costs.find_one({"runner_id": rid}, {"_id": 0}) or {"runner_id": rid}
    if a.json:
        print(json.dumps(d, indent=2, default=str))
        return 0
    b = _budget(db, d)
    held_tasks = db.tasks.count_documents({"runner_id": rid, "budget_hold": True})
    print(f"=== {_name(db, rid)} ===  run {rid}")
    print(
        f"  spent {_usd(d.get('usd'))} over {int(d.get('calls') or 0)} call(s); "
        f"budget {f'${b:.2f}' if b else 'none'}"
        + (" (override)" if d.get("budget_usd") is not None else "")
    )
    if d.get("estimated_usd"):
        print(
            f"  of which {_usd(d['estimated_usd'])} ESTIMATED: model(s) not in the price "
            f"table, charged at the highest known rate"
        )
    if d.get("held"):
        print(
            f"  HELD since {time.strftime('%Y-%m-%d %H:%M', time.localtime(int(d.get('held_at') or 0) / 1000))}"
            f" at {_usd(d.get('held_at_usd'))}; {held_tasks} task(s) waiting."
            f" Raise: fw ffl budget {rid} --usd N"
        )
    for model, m in sorted(
        (d.get("by_model") or {}).items(), key=lambda kv: -float(kv[1].get("usd") or 0)
    ):
        print(
            f"  {model:<22}{_usd(m.get('usd')):>12}  calls {int(m.get('calls') or 0):<5}"
            f" in {int(m.get('input_tokens') or 0):,}  out {int(m.get('output_tokens') or 0):,}"
            f"  cache r/w {int(m.get('cache_read_tokens') or 0):,}/"
            f"{int(m.get('cache_write_tokens') or 0) + int(m.get('cache_write_1h_tokens') or 0):,}"
            + (
                f"  web searches {int(m['web_search_requests']):,}"
                if m.get("web_search_requests")
                else ""
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
