-- NextRole Agent Server — migration 000002: run lifecycle, priority, and
-- core-owned persistence columns.
--
-- Applied by core-server at boot (server/core_server/migrations.py). Every
-- statement is additive and idempotent (IF NOT EXISTS; nullable or
-- constant-default columns, so no table is rewritten), so it is safe on a
-- database that already holds threads, runs and checkpoints.

-- ---------------------------------------------------------------------------
-- run: tracing session, cancellation state, queue priority, claim counters
-- ---------------------------------------------------------------------------

ALTER TABLE run ADD COLUMN IF NOT EXISTS langsmith_session_name TEXT;

-- What a cancel request asked of a running run ('interrupt' | 'rollback'); the
-- worker reports the final status. A run whose cancellation was requested ends
-- `interrupted` even if it raced to completion.
ALTER TABLE run ADD COLUMN IF NOT EXISTS cancel_action TEXT;

-- Why a run was cancelled, when it was. Server-generated, never user input.
ALTER TABLE run ADD COLUMN IF NOT EXISTS cancel_reason TEXT;

-- The run's queue priority level, from -5 (most urgent) to 5; a lower level
-- runs first.
ALTER TABLE run ADD COLUMN IF NOT EXISTS priority SMALLINT NOT NULL DEFAULT 0;

-- Claim and drain counters. A claim increments `attempts` in the same UPDATE
-- that sets status = 'running'; a worker that hands a run back at shutdown
-- increments `drains`.
ALTER TABLE run ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE run ADD COLUMN IF NOT EXISTS drains INTEGER NOT NULL DEFAULT 0;

-- Liveness for running runs. The runs sweeper treats a missing or stale row as
-- an abandoned run and re-queues it. No FK: a worker may heartbeat a run_id
-- around the moment its row is settled or deleted.
CREATE TABLE IF NOT EXISTS run_heartbeat (
    run_id UUID PRIMARY KEY,
    heartbeat_at TIMESTAMPTZ NOT NULL
);

-- ---------------------------------------------------------------------------
-- thread: the two inputs of the derived status, and priority settings
-- ---------------------------------------------------------------------------

-- Whether the thread's graph has next steps, as of the latest snapshot. NULL
-- means unknown (rows older than this column): status re-derivation then keeps
-- the stored status rather than treating unknown as "no next steps".
ALTER TABLE thread ADD COLUMN IF NOT EXISTS has_next BOOLEAN;

-- Whether the thread's last reported run failed. NULL means unknown, handled
-- like has_next. `thread.error` now holds only real failures; status reads this
-- column, not the error payload.
ALTER TABLE thread ADD COLUMN IF NOT EXISTS failed BOOLEAN;

-- The thread's priority settings, written at its first run and NULL until
-- then. `priority` is the level its runs take (-5..5); `fairness_group` lets
-- the queue group threads.
ALTER TABLE thread
    ADD COLUMN IF NOT EXISTS priority SMALLINT,
    ADD COLUMN IF NOT EXISTS fairness_group TEXT;

-- ---------------------------------------------------------------------------
-- checkpoint_writes: task ordering for replay
-- ---------------------------------------------------------------------------

-- Path of the task that made the write; replay orders a checkpoint's writes by
-- it. '' for writes made outside a task and for rows older than this column.
ALTER TABLE checkpoint_writes ADD COLUMN IF NOT EXISTS task_path TEXT NOT NULL DEFAULT '';

-- ---------------------------------------------------------------------------
-- store: exact TTL
-- ---------------------------------------------------------------------------

-- Exact, possibly fractional TTL used to refresh expires_at, and the updated_at
-- of the write that set it. A later write that does not set it leaves the two
-- mismatched, so refresh falls back to ttl_minutes.
ALTER TABLE store
    ADD COLUMN IF NOT EXISTS ttl_minutes_exact DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS ttl_minutes_exact_at TIMESTAMP WITH TIME ZONE;
