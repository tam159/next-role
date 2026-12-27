"""gRPC data plane of the NextRole agent server.

The data plane owns *all* persistence: schema migrations,
assistants/threads/runs/crons, the run queue, run streaming, checkpoints and
the long-term store.  This package implements that gRPC surface on top of
Postgres + Redis; the API server (`server/api`) talks to nothing else.

Layout:

    __main__.py      startup order and service registration
    config.py        env -> settings
    db.py            Postgres pool
    migrations.py    schema_migrations runner
    rds.py           Redis client, keys, locks
    queue.py         per-thread ticket queue
    streamer.py      run event stream (XADD+PUBLISH)
    control.py       run control channel + heartbeats
    runstatus.py     `run_status` events
    checkpoint.py    checkpoints, blobs, writes, delta-channel history
    convert.py       row <-> proto conversion, auth filters -> SQL
    servers/         gRPC handlers (assistants, threads, runs, crons, store, ...)
    background.py    sweepers
"""

__version__ = "0.20.7"
