-- NextRole Agent Server — migration 000003: run status events and refused resumes.
--
-- Applied by core-server at boot (server/core_server/migrations.py). Additive and
-- idempotent: constant-default columns, so the table is not rewritten and a server
-- that predates them keeps working.

-- Set when strict resume refused the run's answer to an interrupt before anything
-- ran: the run failed, but its thread is still waiting on the same interrupt.
ALTER TABLE run ADD COLUMN IF NOT EXISTS refused_resume BOOLEAN NOT NULL DEFAULT false;

-- Status change count. Every write that changes a run's status adds one in the same
-- UPDATE, so it follows commit order and orders the run's `run_status` events.
ALTER TABLE run ADD COLUMN IF NOT EXISTS status_generation BIGINT NOT NULL DEFAULT 0;
