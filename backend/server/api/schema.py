from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal, NotRequired, Optional, TypeAlias
from uuid import UUID

from langchain_core.runnables.config import RunnableConfig
from typing_extensions import TypedDict

from server.api.serde import Fragment

MetadataInput = dict[str, Any] | None
MetadataValue = dict[str, Any]

RunStatus = Literal["pending", "running", "error", "success", "timeout", "interrupted"]

ThreadStatus = Literal["idle", "busy", "interrupted", "error"]

ServiceHealth = Literal["healthy", "unhealthy", "skipped"]

StreamMode = Literal[
    "values",
    "messages",
    "updates",
    "events",
    "debug",
    "tasks",
    "checkpoints",
    "custom",
    "messages-tuple",
    "tools",
    "lifecycle",
]

ThreadStreamMode = Literal["lifecycle", "run_modes", "state_update"]

MultitaskStrategy = Literal["reject", "rollback", "interrupt", "enqueue"]

OnConflictBehavior = Literal["raise", "do_nothing"]

OnCompletion = Literal["delete", "keep"]

IfNotExists = Literal["create", "reject"]

All = Literal["*"]

Context: TypeAlias = dict[str, Any]


class Config(TypedDict, total=False):
    tags: list[str]
    """
    Tags for this call and any sub-calls (eg. a Chain calling an LLM).
    You can use these to filter calls.
    """

    recursion_limit: int
    """
    Maximum number of times a call can recurse. If not provided, defaults to 25.
    """

    configurable: dict[str, Any]
    """
    Runtime values for attributes previously made configurable on this Runnable,
    or sub-Runnables, through .configurable_fields() or .configurable_alternatives().
    Check .output_schema() for a description of the attributes that have been made
    configurable.
    """

    __encryption_context__: dict[str, Any]
    """
    Internal: Encryption context for encryption/decryption operations.
    Not exposed to users.
    """


class PostgresPoolStats(TypedDict, total=False):
    """Postgres connection pool metrics. All keys optional for merge/partial results."""

    pool_max: int
    pool_size: int
    pool_available: int
    requests_queued: int
    requests_errors: int


class RedisPoolStats(TypedDict, total=False):
    """Redis connection pool metrics. All keys optional for merge/partial results."""

    idle_connections: int
    in_use_connections: int
    max_connections: int
    max_connections_per_node: int


class PoolStats(TypedDict, total=False):
    """Top-level pool stats: optional postgres and/or redis sections."""

    postgres: PostgresPoolStats
    redis: RedisPoolStats


class Checkpoint(TypedDict):
    thread_id: str
    checkpoint_ns: NotRequired[str]
    checkpoint_id: str | None
    checkpoint_map: NotRequired[dict[str, Any] | None]


class Assistant(TypedDict, total=False):
    """Assistant model."""

    assistant_id: UUID
    """The ID of the assistant."""
    graph_id: str
    """The ID of the graph."""
    name: str
    """The name of the assistant."""
    description: str | None
    """The description of the assistant."""
    config: Config
    """The assistant config."""
    context: Fragment
    """The static context of the assistant."""
    created_at: datetime
    """The time the assistant was created."""
    updated_at: datetime
    """The last time the assistant was updated."""
    metadata: Fragment
    """The assistant metadata."""
    version: int
    """The assistant version."""


class Interrupt(TypedDict):
    id: str | None
    """The ID of the interrupt."""
    value: Any
    """The value of the interrupt."""
    response_schema: NotRequired[dict[str, Any]]
    """JSON Schema for the value expected when resuming the interrupt, if the graph provided one."""


class DeprecatedInterrupt(TypedDict, total=False):
    """We document this old interrupt format internally, but not in API spec.

    Should be dropped with lg-api v1.0.0.
    """

    id: str | None
    """The ID of the interrupt."""
    value: Any
    """The value of the interrupt."""
    resumable: bool
    """Whether the interrupt is resumable."""
    ns: Sequence[str] | None
    """The optional namespace of the interrupt."""
    when: Literal["during"]
    """When the interrupt occurred, always "during"."""


class ThreadTTLInfo(TypedDict, total=False):
    """TTL information for a thread. Only present when ?include=ttl is passed."""

    strategy: Literal["delete", "keep_latest"]
    """The TTL strategy."""
    ttl_minutes: float
    """The TTL in minutes."""
    expires_at: datetime
    """When the thread will expire."""


class Thread(TypedDict):
    thread_id: UUID
    """The ID of the thread."""
    created_at: datetime
    """The time the thread was created."""
    updated_at: datetime
    """The last time the thread was updated."""
    state_updated_at: datetime
    """The last time the thread state was updated."""
    metadata: Fragment
    """The thread metadata."""
    config: Fragment
    """The thread config."""
    status: ThreadStatus
    """The status of the thread. One of 'idle', 'busy', 'interrupted', "error"."""
    values: Fragment
    """The current state of the thread."""
    interrupts: dict[str, list[Interrupt]]
    """The current interrupts of the thread, a map of task_id to list of interrupts."""
    run_priority: int | None
    """The queue priority level of the thread's runs, from -5 (highest priority) to 5
    (lowest priority). Set at the thread's first run; None until then."""
    fairness_group: str | None
    """A label for the thread's runs, such as a tenant or customer ID, kept for sharing
    workers fairly between tenants; scheduling doesn't use it yet. Set at the thread's
    first run with a default of "default"; None until then."""
    error: Any
    """The error of the thread's latest failed run, or None."""
    ttl: NotRequired[ThreadTTLInfo]
    """TTL information if set for this thread. Only present when ?include=ttl is passed."""
    extracted: NotRequired[dict[str, Any]]
    """Extracted values from thread JSONB columns, populated when extract is specified."""


class ThreadTask(TypedDict):
    id: str
    name: str
    path: tuple[str | int | tuple, ...]
    error: str | None
    interrupts: list[Interrupt]
    checkpoint: Checkpoint | None
    state: Optional["ThreadState"]
    result: Any


class ThreadState(TypedDict):
    values: dict[str, Any]
    """The state values."""
    next: Sequence[str]
    """The name of the node to execute in each task for this step."""
    checkpoint: Checkpoint
    """The checkpoint keys. This object can be passed to the /threads and /runs
    endpoints to resume execution or update state."""
    metadata: Fragment
    """Metadata for this state"""
    created_at: str | None
    """Timestamp of state creation"""
    parent_checkpoint: Checkpoint | None
    """The parent checkpoint. If missing, this is the root checkpoint."""
    tasks: Sequence[ThreadTask]
    """Tasks to execute in this step. If already attempted, may contain an error."""
    interrupts: list[Interrupt]
    """The interrupts for this state."""
    checkpoint_id: str | None
    """Deprecated: use checkpoint["checkpoint_id"]."""
    parent_checkpoint_id: str | None
    """Deprecated: use parent_checkpoint["checkpoint_id"]."""


class RunKwargs(TypedDict):
    config: RunnableConfig
    context: dict[str, Any]
    input: dict[str, Any] | None
    command: dict[str, Any] | None
    stream_mode: StreamMode
    interrupt_before: Sequence[str] | str | None
    interrupt_after: Sequence[str] | str | None
    webhook: str | None
    feedback_keys: Sequence[str] | None
    temporary: bool
    subgraphs: bool
    resumable: bool
    checkpoint_during: bool
    durability: str | None
    strict_resume: NotRequired[bool]


class Run(TypedDict):
    run_id: UUID
    """The ID of the run."""
    thread_id: UUID
    """The ID of the thread."""
    assistant_id: UUID
    """The assistant that was used for this run."""
    created_at: datetime
    """The time the run was created."""
    updated_at: datetime
    """The last time the run was updated."""
    status: RunStatus
    """The status of the run. One of 'pending', 'error', 'success'."""
    metadata: Fragment
    """The run metadata."""
    kwargs: RunKwargs
    """The run kwargs."""
    multitask_strategy: MultitaskStrategy
    """Strategy to handle concurrent runs on the same thread."""
    langsmith_session_name: str | None
    """LangSmith tracing session (project) name for this run, if tracing is enabled."""
    cancel_reason: str | None
    """Why the run was cancelled, if it was. Server-generated."""
    priority: int
    """Queue priority level of the run, from -5 to 5; a lower level starts first."""
    refused_resume: bool
    """Whether strict resume refused the run's answer before anything ran."""


class RunSend(TypedDict):
    node: str
    input: dict[str, Any] | None


class RunCommand(TypedDict, total=False):
    goto: str | RunSend | Sequence[RunSend | str] | None
    update: dict[str, Any] | Sequence[tuple[str, Any]] | None
    resume: Any | None


class Cron(TypedDict):
    """Cron model."""

    cron_id: UUID
    """The ID of the cron."""
    assistant_id: UUID
    """The ID of the assistant."""
    thread_id: UUID | None
    """The ID of the thread."""
    on_run_completed: NotRequired[Literal["delete", "keep"] | None]
    """What to do with the thread after the run completes."""
    end_time: datetime | None
    """The end date to stop running the cron."""
    schedule: str
    """The schedule to run, cron format."""
    timezone: str | None
    """IANA timezone for the cron schedule (e.g. 'America/New_York'). Defaults to null, which is treated as UTC."""
    created_at: datetime
    """The time the cron was created."""
    updated_at: datetime
    """The last time the cron was updated."""
    user_id: str | None
    """The ID of the user (string identity)."""
    payload: Fragment
    """The run payload to use for creating new run."""
    next_run_date: datetime
    """The next run date of the cron."""
    metadata: Fragment
    """The cron metadata."""
    now: NotRequired[datetime]
    """The current time (present in internal next() only)."""
    enabled: bool
    """Whether the cron is enabled."""


class ThreadUpdateResponse(TypedDict):
    """Response for updating a thread."""

    checkpoint: Checkpoint
    checkpoint_id: NotRequired[str]
    """Deprecated: use checkpoint["checkpoint_id"]."""


class QueueLevelStats(TypedDict):
    """One priority level's part of the queue: its runs that can start (each thread's
    oldest pending run that is due, on threads with nothing running), and its running
    runs."""

    priority: int
    """The level, from -5 to 5, where a lower level starts first."""
    n_startable: int
    startable_runs_wait_time_max_secs: float | None
    startable_runs_wait_time_med_secs: float | None
    n_running: int


class QueueStats(TypedDict):
    n_pending: int
    n_running: int
    pending_runs_wait_time_max_secs: float | None
    pending_runs_wait_time_med_secs: float | None
    pending_unblocked_runs_wait_time_max_secs: float | None
    by_priority: NotRequired[list[QueueLevelStats]]
    """Every level, most urgent (-5) first; only on a deployment with a priority callback."""


class RunCancelProgress(TypedDict):
    """Targets of a cancel-by-boundary still in flight."""

    not_yet_reached: int
    """Targets with no cancel intent yet."""
    finishing: int
    """Targets that have a cancel intent and haven't stopped yet."""


# Canonical field sets for select= validation and type aliases for ops

# Assistant select fields (intentionally excludes 'context')
AssistantSelectField = Literal[
    "assistant_id",
    "graph_id",
    "name",
    "description",
    "config",
    "context",
    "created_at",
    "updated_at",
    "metadata",
    "version",
]
ASSISTANT_FIELDS: set[str] = set(AssistantSelectField.__args__)

# Thread select fields
ThreadSelectField = Literal[
    "thread_id",
    "created_at",
    "updated_at",
    "state_updated_at",
    "metadata",
    "config",
    "status",
    "values",
    "interrupts",
    "run_priority",
    "fairness_group",
]
THREAD_FIELDS: set[str] = set(ThreadSelectField.__args__)

# Thread state (history entry) select fields
ThreadStateSelectField = Literal[
    "values",
    "next",
    "tasks",
    "checkpoint",
    "metadata",
    "created_at",
    "parent_checkpoint",
    "interrupts",
]
THREAD_STATE_FIELDS: set[str] = set(ThreadStateSelectField.__args__)

# Run select fields
RunSelectField = Literal[
    "run_id",
    "thread_id",
    "assistant_id",
    "created_at",
    "updated_at",
    "status",
    "metadata",
    "kwargs",
    "multitask_strategy",
    "langsmith_session_name",
    "cancel_reason",
    "priority",
    "refused_resume",
]
RUN_FIELDS: set[str] = set(RunSelectField.__args__)

# Cron select fields
CronSelectField = Literal[
    "cron_id",
    "assistant_id",
    "thread_id",
    "on_run_completed",
    "end_time",
    "schedule",
    "timezone",
    "created_at",
    "updated_at",
    "user_id",
    "payload",
    "next_run_date",
    "metadata",
    "enabled",
]
CRON_FIELDS: set[str] = set(CronSelectField.__args__)
