"""Settings, read once from the environment (Go: `config.LoadConfig`).

The standard names are DATABASE_URI/POSTGRES_URI, REDIS_URI and
LSD_GRPC_SERVER_ADDRESS.  The CORE_SERVER_* names take precedence so the core
can be pointed at its dependencies independently of the API process.
"""

from __future__ import annotations

import os
from pathlib import Path


def _env(*names: str, default: str = "") -> str:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return default


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes")


BIND = _env("CORE_SERVER_BIND", "LSD_GRPC_SERVER_ADDRESS", default="0.0.0.0:50052")
POSTGRES_URI = _env("CORE_SERVER_POSTGRES_URI", "DATABASE_URI", "POSTGRES_URI")
REDIS_URI = _env("CORE_SERVER_REDIS_URI", "REDIS_URI", default="redis://localhost:6379")
REDIS_KEY_PREFIX = os.environ.get("REDIS_KEY_PREFIX", "")

MAX_MSG_BYTES = _int("LSD_GRPC_SERVER_MAX_RECV_MSG_BYTES", 300 * 1024 * 1024)
POOL_MIN = _int("CORE_SERVER_POOL_MIN", 2)
POOL_MAX = _int("POSTGRES_POOL_MAX_SIZE", 50)
REDIS_MAX_CONNECTIONS = _int("REDIS_MAX_CONNECTIONS", 500)

# Go: CoreApi.MigrationByCoreApi -- core owns the schema since 0.19.
MIGRATE = _bool("DB_MIGRATION_BY_CORE_API", True)
# backend/ -- this file is backend/server/core_server/config.py.
_backend = Path(__file__).resolve().parents[2]
MIGRATIONS_PATH = _env("MIGRATIONS_PATH") or next(
    (
        str(p)
        for p in (Path("storage/migrations"), _backend / "storage" / "migrations")
        if p.is_dir()
    ),
    "storage/migrations",
)

# Go: CoreApi.Stream.ResumableTTLSeconds -- how long published events stay replayable.
STREAM_TTL_SECS = _int("RESUMABLE_STREAM_TTL_SECONDS", 120)
# TTL of the "last event a reader will get" marker (observed constant: 3720s).
STREAM_LAST_SENT_TTL_SECS = 3720
# Per-thread structural event log (see streamer.py): entries beyond the cap are
# trimmed (approximate, O(1)) and the key expires after a week of inactivity.
# The log exists for replay (history panes, reconnects, SDK stream rotations),
# not archival; durable truth stays in Postgres.  A full multi-subagent run is
# ~50 structural entries, so the cap holds dozens of runs per thread.
THREAD_EVENTS_MAXLEN = _int("THREAD_EVENTS_MAXLEN", 8192)
THREAD_EVENTS_TTL_SECS = _int("THREAD_EVENTS_TTL_SECONDS", 7 * 24 * 3600)
# Go: CoreApi.BackgroundJob.Heartbeat -- a running run with no heartbeat for this
# long is considered abandoned and re-queued by the runs sweeper.
HEARTBEAT_TTL_SECS = _int("BG_JOB_HEARTBEAT", 120)
BG_JOB_MAX_RETRIES = _int("BG_JOB_MAX_RETRIES", 3)

RUNS_SWEEP_INTERVAL_SECS = 120
THREAD_TTL_SWEEP_INTERVAL_SECS = _int("THREAD_TTL_SWEEP_INTERVAL_MINUTES", 5) * 60
STORE_TTL_SWEEP_INTERVAL_SECS = _int("STORE_TTL_SWEEP_INTERVAL_MINUTES", 5) * 60
CHECKPOINT_DELETE_POLL_SECS = 5
CHECKPOINT_DELETE_BATCH = 25
ENABLE_ADMIN_APIS = _bool("ENABLE_ADMIN_APIS", True)
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
