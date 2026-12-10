"""Task (async queue entry) entity definitions."""

from dataclasses import dataclass, field


class TaskState:
    """Task state constants."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    IGNORED = "ignored"
    CANCELED = "canceled"
    DEAD_LETTER = "dead_letter"


@dataclass
class TaskDefinition:
    """Async task queue entry.

    Stored in the `tasks` collection.
    """

    uuid: str
    name: str
    runner_id: str
    workflow_id: str
    flow_id: str
    step_id: str
    state: str = TaskState.PENDING
    created: int = 0  # Creation timestamp (ms)
    updated: int = 0  # Last updated timestamp (ms)
    error: dict | None = None
    task_list_name: str = "default"
    data_type: str = ""
    data: dict | None = None
    server_id: str = ""  # Claiming server's ID (for orphan detection)
    timeout_ms: int = 0  # Handler timeout (0 = use registration default)
    task_heartbeat: int = 0  # Handler-level heartbeat timestamp (ms)
    lease_expires: int = 0  # Epoch ms; renewed by each heartbeat
    progress_pct: int | None = None  # Last handler-reported progress (0-100)
    progress_message: str | None = None  # Last handler-reported progress text
    retry_count: int = 0  # Number of times this task has been retried
    # Claim counter: incremented atomically by EVERY claim (pending or lease
    # reclaim), never reset. It is the fencing token for this task. A terminal
    # write is accepted only while the stored value still equals the one this
    # execution claimed with, so a runner the reaper declared dead cannot land
    # a result after the task was claimed again, even by the same server. 0 =
    # claimed by code that predates the counter; the fence then falls back to
    # server_id alone. See execution-semantics.md §1.2.
    attempt: int = 0
    max_retries: int = 5  # Max retries before dead-lettering (0 = infinite)
    next_retry_after: int = 0  # Epoch ms; task not claimable until this time
    stage_budget_expires: int = 0  # Epoch ms; extends watchdog deadline for the current stage
    stage_name: str = ""  # Human-readable name of the stage that owns the current budget
    environment_hash: str = ""  # Manifest hash of the facet's environment ("" = default env)
    kind: str = ""  # "" = handler task; "script" = env-routed script task
    # AST features this task's workflow needs its executor to understand
    # (facetwork/ast_features.py). Empty = any runner. A runner claims a task
    # only when it knows EVERY listed feature, so a runner too old to honor a
    # construct waits instead of executing it with the construct silently
    # dropped. Same shape as environment routing: a capability the claim
    # filters on, not something the handler reads.
    required_features: list[str] = field(default_factory=list)
    # Resource floor this task needs, e.g. {"memory_gb": 10, "scratch_gb": 60}.
    # Claim-side routing keeps it away from runners that cannot serve it, so a
    # runner never accepts work it will only fail. Empty = unconstrained, the
    # same "absent means anyone" rule environment_hash and required_features use.
    requires: dict = field(default_factory=dict)
    # Placement preference, e.g. {"prefer": "fast"}: a slower host claims the
    # task only when it would finish it sooner than the faster hosts could get
    # to it (facetwork/runtime/placement.py). Empty = no preference.
    placement: dict = field(default_factory=dict)
    # Held by its run's `with Budget(usd = N)` (facetwork/runtime/cost.py):
    # skipped by every claim until the budget is raised. Written only when set.
    budget_hold: bool = False
