# Durable human approval: `fw.human.Approve` (design)

Status: **built** (2026-12-08); designed 2026-12-05. Ranked #2 in
[agentic-landscape-2026.md §5](agentic-landscape-2026.md). §12 records where the
build differs from this design and what is not built yet.

## 1. What it is

A built-in event facet that stops a workflow until a person decides, and keeps
the decision:

```ffl
namespace nfl.publish {
    use fw.human

    workflow UpdateSite() => (published: Boolean) andThen {
        built = BuildSite()
        gate = fw.human.Approve(subject = "Publish the NFL site",
                       payload = built.manifest) andThen when {
            case $.approved => {
                // inside the case, $ is the gate step: its params include the payload
                pub = PublishSite(manifest = $.payload)
                yield UpdateSite(published = true)
            }
            case _ => {
                yield UpdateSite(published = false)
            }
        }
    }
}
```

The wait can last minutes or weeks. Nothing needs to be running while it waits:
no handler, no watcher, no held worker slot. Restarts, rollouts and a full
`fw mode` switch do not lose it.

## 2. What exists today, and why it is not enough

- **Gates A and B of `/ffl-first`** (workflow shown before it runs, handler
  shown before it is used) happen in chat. They end with the session and leave no
  record of who approved what.
- **`fw_continue_step`** (MCP) can unblock a step waiting at `EventTransmit` and
  its description even mentions "manual approval". It is not an approval
  mechanism:
  - it writes the step's returns but leaves the step's **task pending**, so the
    task document says the work never happened;
  - it records **no decider and no time**;
  - anyone holding the MCP connection can call it — including the agent whose
    work is being gated;
  - two concurrent answers do not conflict: `continue_step` treats a step
    that is already terminal as a no-op, so the second caller is told nothing.

## 3. The FFL surface

A new built-in FFL file, `human.ffl`, next to `file.ffl` and `exec.ffl`:

```ffl
namespace fw.human {
    event facet Approve(
        subject: String,            // one line, shown in the inbox
        payload: Json = null,       // what is being approved (shown, never executed)
        approvers: Json = [],       // user emails or team names; [] = anyone with the right
        timeout_hours: Int = 0,     // 0 = wait for ever
        on_timeout: String = "reject"   // "reject" | "fail"
    ) => (
        approved: Boolean,
        decided_by: String,         // a user, or "fw:timeout"
        decided_at: Long,           // ms since epoch
        comment: String
    )
}
```

Decisions:

- **A rejection is a value, not an error.** `approved = false` lets the FFL
  branch with `when`; the run completes and says what happened. Failing the step
  instead would put a deliberate "no" on the same path as a crash (retries, the
  error page, `repair-workflow`). Only `on_timeout = "fail"` produces an error,
  for workflows where silence must stop the run loudly.
- **The payload is shown, never interpreted.** It is JSON rendered for a human.
  Links in it are shown as text, so an approval page cannot become a way to make
  the approver open something.
- **Gate with a reference, not `after`.** Downstream steps sit inside the
  `when` case, so the compiler sees the dependency and the gated step cannot
  start before the decision.

## 4. Runtime: a task nobody claims

The key choice: an approval is an **ordinary pending task that no runner can
claim**, completed by whoever decides. It is *not* a D3 park.

**Why not park (D3).** A parked task is `running` with a stage budget, and the
orphan reaper deliberately returns it to `pending` when its claiming server
dies ([external-engine-delegation.md §5](external-engine-delegation.md)). That
needs a live watcher renewing the budget for the whole wait. An approval can
wait days, through rollouts that recreate every runner. A pending task needs
nothing alive: the reapers only reset *running* tasks, or clear a dead
`server_id` on pending ones, and an approval task never has one.

**Why nobody claims it.** Claiming is name-filtered: a runner only claims
facets it has a handler for. `fw.human.Approve` gets **no handler**.
`facetwork/handlers/__init__.py` checks every built-in FFL file against a
handler module, so `human.ffl` is declared there as *handler-less by design*
rather than being left out of the list. That keeps the check able to catch an
accidental omission elsewhere.

**Deciding** performs steps 4-6 of the agent protocol
([task-flow.md §7](../reference/task-flow.md)), in this order:

1. **Fence on the task.** One atomic `find_one_and_update`:
   `{uuid, state: "pending"}` → `state: "completed"`, with the decision stored
   on the task (`decision: {approved, decided_by, decided_at, comment}`). Exactly
   one decider wins. A loser is told who decided first and how.
2. **Write the step's returns** from that stored decision.
3. **Insert `fw:resume:fw.human.Approve`.** Any runner advances the workflow.

A crash between 1 and 3 leaves a completed task with a step still at
`EventTransmit`. Because the decision lives on the task, steps 2-3 can be
replayed idempotently; `repair-workflow` gets an eighth check that does that
(completed `fw.human.Approve` task + step still waiting → apply its decision).
Without that check this state would look like a run waiting for approval
that nobody can give, because the inbox lists only pending tasks.

**Termination.** `fw maint terminate-workflow` already marks pending tasks
terminal, so a terminated run's approval leaves the inbox with no new code.

## 5. Who may decide

- **A new dashboard right, `approve`**, alongside `delete_runs`. Without it a
  user sees the inbox but no buttons.
- **`approvers`** narrows it per call. Emails or team names; empty means
  anyone with the right.
- **The decider is the logged-in dashboard user**, never a value the request
  supplies.
- **MCP can list approvals but not decide them.** The point of the gate is that
  the agent proposing the work is not the one allowing it, and the MCP server
  (stdio, `mcp<2`) has no authenticated identity of the human. A later step is
  MCP elicitation, where the client asks the person directly; that waits for the
  MCP upgrade (#1 in the ranked list).
- **CLI**: `fw ffl approvals [--all]`, `fw ffl approve ID [-m COMMENT]`,
  `fw ffl reject ID [-m COMMENT]`. The decider is `git config user.email`,
  else `$USER@host`, and is marked as CLI-sourced. The CLI trusts whoever has a
  shell and Mongo access; that is today's trust model (the control plane is
  unauthenticated) and the note says so rather than pretending otherwise.

## 6. The inbox

- **`/v3/approvals`**: pending approvals, oldest first. Each row shows the
  subject, workflow and run (linked), who submitted the run, how long it has
  waited, and the deadline if there is one. A count badge in the top bar.
- **Detail**: the payload rendered as JSON (collapsed beyond a size), the
  run's graph with the waiting step highlighted, a comment box, Approve and
  Reject.
- **Decided**: a second tab of decisions, newest first: who, when, comment.
  It reads the tasks, so the audit trail is the task collection itself, not a
  copy that can drift.

## 7. Not forgetting them

An approval no one looks at is the same failure as the dead letter nobody
watched for ten days. So:

- **`fw svc selfcheck`** reports pending approvals older than 24 h (exit 1),
  like `fw maint dead-letters`. Younger ones are listed, not alarmed.
- **Optional notification** when an approval appears: a macOS notification on
  the dashboard host, as the Rubin watch does. Mail or chat later.
- **Timeouts** are decided by the existing periodic sweep in the runners, with
  the same fenced write and `decided_by = "fw:timeout"`. Runner-side, so it
  needs no new process.
- **`fw maint unsatisfiable`** must keep treating these tasks as waiting by
  design. It checks resource floors and environment hashes, which an approval
  task has neither of, so no change is expected; a test pins it.

## 8. What it enables next

- **Catalog gates**: `/ffl-first` Gates A and B become Approve steps
  recorded on the run instead of chat turns.
- **Effect policy** (#5 in the ranked list): a workflow written or changed by
  an LLM may not reach an `Effect(kind = "external")` mutating facet without
  an approval on the path. The compiler can check "is there an Approve
  between here and there".
- **Taint labels** (#6): the exception that lets an untrusted value through is
  an approval that saw it.

## 9. Failure cases

| Case | Behaviour |
|---|---|
| Two people decide at once | The task fence admits one; the other is told who won and their decision |
| Dashboard crashes mid-decision | Decision is on the task; repair check replays returns + resume |
| Run terminated while waiting | Task terminal; leaves the inbox |
| Every runner restarted / rolled out | Nothing to lose: the task is pending, owned by no one |
| `fw mode` switch while waiting | The approval stays in the world it was created in (worlds do not merge) |
| Approver list names a user who no longer exists | Shown as such; an admin can still decide |
| Deadline passes | Timeout sweep decides reject (or fails the step), same fence |
| Payload is huge | Stored as the step param like any other; inbox collapses it |

## 10. Test plan (all on one machine)

1. Unit: the fence (two concurrent decisions → one wins), returns written from
   the stored decision, replay idempotent, timeout path, right/approvers checks.
2. Registration: `human.ffl` accepted as handler-less; any other FFL without a
   handler still fails registration.
3. Live on a development host: a canonical example `20-human-approve.ffl`; run it, see it in
   the inbox, approve, check the branch taken and the record; run again and
   reject; run a third time and recreate every runner while it waits, then
   approve.

## 11. Decisions (2026-12-08)

1. A rejection is `approved = false`, a value. Only `on_timeout = "fail"` fails
   the step.
2. The person who submitted a run may approve it. A `separate_duties` option can
   come later.
3. The CLI may decide (`fw ffl approve` / `fw ffl reject`), recorded as CLI-sourced.

## 12. As built (2026-12-08)

Where to find it: `facetwork/ffl/human.ffl` (the facet),
`facetwork/runtime/approvals.py` (list / decide / replay / timeouts),
`facetwork/approvals_cli.py` (`fw ffl approvals|approve|reject`),
`facetwork/dashboard/routes/v3/approvals.py` (the inbox), canonical example
`examples/canonical/20-human-approve.ffl`, tests in
`tests/runtime/test_human_approval.py` and `tests/dashboard/test_approvals_ui.py`.

Differences from the design above, and why:

- **The decision lives in `task.data.fw_decision`**, not a top-level
  `decision` field. `save_task` replaces the whole document from the dataclass,
  so a top-level field would be erased by the next ordinary save; `data`
  round-trips. The fence is a new persistence method,
  `decide_pending_task` (one conditional `find_one_and_update` in Mongo; an
  in-process lock in the default used by `MemoryStore`).
- **The stuck-step sweep replays, not only `repair-workflow`.** The sweep
  recreates a task for any step at `EventTransmit` with no pending or running
  task — which is exactly the crash window between the decision and its resume.
  Left alone it would have REOPENED a decided approval. It now replays the stored
  decision instead, so the window heals within one sweep interval; repair
  check 8 is the manual path to the same function.
- **Only a decision newer than the step's last write is replayed.** A step
  written later was reset on purpose (dashboard Retry / Re-run From Here,
  repair) and gets a fresh approval, not the old answer. This is the rule the
  runtime already applies to ordinary tasks (`_prior_tasks_make_step_stale`).
- **The CLI honours `approvers`**, checked against its identity
  (`git config user.email`, else `$USER@host`). That identity is
  self-asserted; it narrows mistakes, not intent.
- **`fw_continue_step` (MCP) refuses Approve steps**, and the new
  `fw_list_approvals` lists only. Without the refusal the MCP tool would have
  been a way around the gate for the very agent it gates.
- **Timeout fail** stores `fail: true` in the decision, marks the task
  `failed`, and fails the step with the workflow's ASTs, so a `catch` on the
  Approve step runs like any other failure.
- **The Tasks page** no longer flags a pending approval as "no matching live
  handler"; it is unclaimable by design.

Not built yet:

- the count badge in the top bar (the nav has an Approvals link);
- the macOS notification when an approval appears;
- `separate_duties` (the submitter may approve their own run, as decided);
- MCP elicitation, waiting on the MCP upgrade.

**Deployment note.** A runner must know `fw.human.Approve` to process a run
that uses it (the facet resolves from the shipped FFL), so a workflow using it
needs runners on an image that includes this change. Old runners fail the step
with "cannot resolve facet".
