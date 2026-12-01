"""Postgres runtime edition.

The core (`server/core_server/`) owns Postgres, Redis and the schema, so with
`PREFER_GRPC_CHECKPOINTER=true` and `DB_MIGRATION_BY_CORE_API=true` (the only
supported configuration) this package only has to hand `server.runtime` the
five modules it looks up.  Each one re-exports the shared, core-backed
implementation in `server/api/runtime/`.

Deliberately absent -- anything that would talk to Postgres/Redis directly:
a Python `Checkpointer`, Python-side migrations, vector-index DDL for the
store, and cloud IAM auth for Postgres/Redis connections.
"""

from server.runtime_postgres import (
    checkpoint,
    database,
    encryption,
    routes,
    store,
)

__all__ = [
    "checkpoint",
    "database",
    "encryption",
    "routes",
    "store",
]
