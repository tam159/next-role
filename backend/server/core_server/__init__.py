"""Python reconstruction of the Go `core-api-grpc` data-plane server.

The data plane owns *all* persistence: schema migrations,
assistants/threads/runs/crons, the run queue, run streaming, checkpoints and
the long-term store.  This package implements that gRPC surface on top of
Postgres + Redis; the API server (`server/api`) talks to nothing else.

Layout mirrors the Go module (`github.com/langchain-ai/langgraph-api/core`):

    config.py        config/                      env -> settings
    db.py            internal/persistence/db      Postgres pool
    migrations.py    .../db/postgres/schema.go    schema_migrations runner
    rds.py           internal/redis + pubsub keys Redis client, keys, locks
    queue.py         internal/queue               per-thread ticket queue
    streamer.py      internal/pubsub/redis        run event stream (XADD+PUBLISH)
    control.py       internal/pubsub/redis        run control channel + heartbeats
    checkpoint.py    internal/persistence/checkpoint
    store.py         internal/persistence/store
    servers/         internal/core-api/servers    gRPC handlers
    background.py    internal/background          sweepers
"""

__version__ = "0.19.1"
