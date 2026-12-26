import os
import re

from langgraph.version import __version__

# Runtime edition detection
# Not in public docs: LANGGRAPH_RUNTIME_EDITION is internal, set by packaging/entrypoint
_RUNTIME_EDITION = os.getenv("LANGGRAPH_RUNTIME_EDITION", "inmem")
IS_POSTGRES_BACKEND = _RUNTIME_EDITION == "postgres"
IS_INMEM_BACKEND = _RUNTIME_EDITION == "inmem"
# Server-side kill switch for the Protocol v2 event-streaming surface
# (#3296). When false, the v2 routes are not registered (clients hit a
# 404), and ``_create_or_resume_run`` rejects any direct call with a
# clear ``unsupported`` envelope so a misbehaving v2 hot path can be
# disabled without a redeploy. Defaults on — v2 is the protocol the SDK
# targets — operators flip to false to roll back.
FF_V2_EVENT_STREAMING = os.getenv("FF_V2_EVENT_STREAMING", "true").lower() in (
    "true",
    "1",
    "yes",
)
# Gates the transcript API: ``GET /threads/{id}/transcript`` and the
# ``transcript`` thread stream mode.
FF_TRANSCRIPT_API = os.getenv("FF_TRANSCRIPT_API", "false").lower() in (
    "true",
    "1",
    "yes",
)


# When true on the postgres runtime, use ``GrpcCheckpointer``.
# Inmem edition always uses ``GrpcCheckpointer``.
# Custom checkpointer (``backend=custom`` in ``LANGGRAPH_CHECKPOINTER``) and
# Mongo (``backend=mongo``) is also unaffected.
PREFER_GRPC_CHECKPOINTER = os.getenv("PREFER_GRPC_CHECKPOINTER", "true").lower() in (
    "true",
    "1",
    "yes",
)

# Strip prerelease suffixes (e.g. "0a5" -> 0) so versions like 1.2.0a5 still
# parse correctly; fall back to (0, 0, 0) only if no leading digits at all.
_LEADING_DIGITS = re.compile(r"^\d+")
try:
    LANGGRAPH_PY_PATCH = tuple(
        int(_LEADING_DIGITS.match(p).group()) for p in __version__.split(".")[:3]
    )
except AttributeError, ValueError:
    LANGGRAPH_PY_PATCH = (0, 0, 0)

# Resuming drained runs requires langgraph >= 1.2.15, which checks a step's
# interrupt_before breakpoints before a drain request
# (langchain-ai/langgraph#9281). Earlier versions drain in front of a
# breakpoint, and the resume then runs past it.
DRAIN_RESUME_SUPPORT = LANGGRAPH_PY_PATCH >= (1, 2, 15)

# v1 runs stream `tools` events from langgraph 1.2.19. Before it, a tool that
# pauses on `interrupt()` is reported as failed, and an awaited `@task` in a
# subgraph returns None while the tools handler runs.
TOOLS_STREAM_SUPPORT = LANGGRAPH_PY_PATCH >= (1, 2, 19)

# A run's `strict_resume` works only on langgraph >= 1.2.20, which has the check.
STRICT_RESUME_SUPPORT = LANGGRAPH_PY_PATCH >= (1, 2, 20)
