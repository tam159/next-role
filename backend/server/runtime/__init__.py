"""Edition-selected runtime modules.

Each ``server.runtime.<name>`` stub replaces itself in ``sys.modules`` with the
active edition's module on first import.
"""

import importlib
import importlib.util
import os
import sys


def _alias(name: str) -> None:
    edition = os.environ.get("LANGGRAPH_RUNTIME_EDITION")
    if not edition:
        raise ValueError(
            "LANGGRAPH_RUNTIME_EDITION environment variable is not set."
            " Expected LANGGRAPH_RUNTIME_EDITION to be set to one of:\n"
            " - inmem\n"
            " - postgres\n",
        )
    # Editions live in this repo as `server.runtime_<edition>` packages; `inmem`
    # is the shared `server.api.runtime` itself.
    package = "server.api.runtime" if edition == "inmem" else f"server.runtime_{edition}"
    if importlib.util.find_spec(package) is None:
        raise ImportError(
            f"Unknown runtime edition {edition!r}: there is no `{package}` package.",
        )
    sys.modules[name] = importlib.import_module(f"{package}.{name.rpartition('.')[2]}")
