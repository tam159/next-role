"""Local adaptations of the agent server that an upgrade must not lose.

The server packages are replaced wholesale on upgrades and a handful of
deliberate differences are re-applied by hand afterwards. Each one is pinned
here so a missed re-application fails at `uv run pytest` time.
"""

import re
from pathlib import Path

import pytest

SERVER = Path(__file__).resolve().parents[2] / "server"

_UPSTREAM_MODULES = (
    r"(?:langgraph_api|langgraph_runtime|langgraph_runtime_postgres|langgraph_grpc_common"
    r"|langgraph_license)"
)
_STALE_IMPORT = re.compile(
    rf"^[ \t]*(?:from|import)[ \t]+(?:{_UPSTREAM_MODULES}|core_server)(?:[ \t.]|$)",
    re.MULTILINE,
)
_STALE_DOTTED = re.compile(rf"(?<![\w./-]){_UPSTREAM_MODULES}\.[A-Za-z_]")


def _sources() -> list[Path]:
    return [
        p
        for p in SERVER.rglob("*")
        if p.suffix in {".py", ".pyi", ".json"}
        and "proto" not in p.parts
        and "__pycache__" not in p.parts
    ]


def _read(relative: str) -> str:
    return (SERVER / relative).read_text()


# --- import paths ------------------------------------------------------------


def test_no_stale_upstream_module_references() -> None:
    stale = []
    for path in _sources():
        text = path.read_text()
        stale += [
            f"{path.relative_to(SERVER)}: {match.group(0).strip()}"
            for match in [*_STALE_IMPORT.finditer(text), *_STALE_DOTTED.finditer(text)]
        ]
    assert stale == []


def test_non_module_names_were_not_renamed() -> None:
    # Only import paths change. These are wire/data names other software reads.
    assert '"langgraph_api_version"' in _read("api/stream.py")
    assert ".langgraph_api" in _read("api/js/ui.py")
    assert 'Symbol.for("langgraph_api:url")' in _read("api/js/client.mts")


def test_logging_config_points_at_the_local_formatter() -> None:
    assert '"class": "server.api.logging.Formatter"' in _read("logging.json")


# --- edition router ------------------------------------------------------------


def test_postgres_edition_routes_to_the_in_repo_runtime(run_server_python) -> None:
    result = run_server_python(
        "import server.runtime_postgres as rp\n"
        "from server.runtime import checkpoint, database, encryption, routes, store\n"
        "assert database is rp.database\n"
        "assert checkpoint is rp.checkpoint\n"
        "assert encryption is rp.encryption\n"
        "assert routes is rp.routes\n"
        "assert store is rp.store\n",
    )
    assert result.returncode == 0, result.stderr


def test_missing_edition_is_a_clear_error(run_server_python) -> None:
    result = run_server_python(
        "import os; os.environ.pop('LANGGRAPH_RUNTIME_EDITION'); import server.runtime.database",
    )
    assert result.returncode != 0
    assert "LANGGRAPH_RUNTIME_EDITION environment variable is not set" in result.stderr


def test_unknown_edition_is_a_clear_error(run_server_python) -> None:
    result = run_server_python(
        "import server.runtime.database",
        LANGGRAPH_RUNTIME_EDITION="community",
    )
    assert result.returncode != 0
    assert "Unknown runtime edition 'community'" in result.stderr


# --- module names matched as strings ---------------------------------------------


def test_platform_failures_are_classified_as_internal(run_server_python) -> None:
    # The classifier matches traceback module names, which an import rename misses:
    # with stale names every platform failure would count as the graph's own error.
    result = run_server_python(
        "from server.api.run_error_category import run_error_category\n"
        "from server.grpc_common.conversion.struct import struct_from_dict\n"
        "try:\n"
        "    struct_from_dict(object())\n"
        "except Exception as e:\n"
        "    assert run_error_category(e) == 'internal', run_error_category(e)\n"
        "else:\n"
        "    raise SystemExit('expected a failure')\n",
    )
    assert result.returncode == 0, result.stderr


# --- in-process SDK client ----------------------------------------------------------


def test_sdk_client_without_a_url_reaches_this_server(run_server_python) -> None:
    # The SDK looks for the server by its upstream module name. Steering and
    # background subagents make such clients while a run is going.
    result = run_server_python(
        "import server.api\n"
        "from server.api.sdk_loopback import LoopbackTransport\n"
        "from langgraph_sdk import get_client\n"
        "transport = get_client().http.client._transport\n"
        "from server.api.server import app\n"
        "assert transport.app is app, transport.app\n"
        "assert type(transport) is LoopbackTransport, type(transport)\n",
    )
    assert result.returncode == 0, result.stderr


def test_upstream_name_loads_no_second_copy_of_the_server(run_server_python) -> None:
    result = run_server_python(
        "import server.api\n"
        "try:\n"
        "    import langgraph_api.config\n"
        "except ModuleNotFoundError:\n"
        "    pass\n"
        "else:\n"
        "    raise SystemExit('langgraph_api.config was importable')\n",
    )
    assert result.returncode == 0, result.stderr


# --- optional subsystems stay off -------------------------------------------------


def test_transcript_api_and_harness_are_off_by_default(run_server_python) -> None:
    result = run_server_python(
        "import server.api.config as c, server.api.feature_flags as ff\n"
        "assert ff.FF_TRANSCRIPT_API is False\n"
        "assert c.HARNESS_COMMAND is None\n",
    )
    assert result.returncode == 0, result.stderr


def test_persistence_defaults_go_through_the_core(run_server_python) -> None:
    # The API process needs neither Redis nor a database of its own.
    result = run_server_python(
        "import server.api.config as c, server.api.feature_flags as ff\n"
        "assert c.DB_MIGRATION_BY_CORE_API is True\n"
        "assert ff.PREFER_GRPC_CHECKPOINTER is True\n"
        "assert c.REDIS_URI == ''\n",
    )
    assert result.returncode == 0, result.stderr


def test_direct_postgres_checkpointer_is_not_available(run_server_python) -> None:
    result = run_server_python(
        "import server.runtime\n"
        "try:\n"
        "    from server.runtime_postgres.checkpoint import Checkpointer\n"
        "except ImportError as e:\n"
        "    assert 'PREFER_GRPC_CHECKPOINTER' in str(e)\n"
        "else:\n"
        "    raise SystemExit('a direct checkpointer was importable')\n",
    )
    assert result.returncode == 0, result.stderr


# --- REQUIRE_AUTH boot guard -----------------------------------------------------


def test_require_auth_without_auth_config_refuses_to_boot(run_server_python) -> None:
    result = run_server_python("import server.api.config", REQUIRE_AUTH="true")
    assert result.returncode != 0
    assert "REQUIRE_AUTH is set but LANGGRAPH_AUTH is not configured" in result.stderr


def test_require_auth_with_auth_config_boots(run_server_python) -> None:
    result = run_server_python(
        "import server.api.config as c; assert c.REQUIRE_AUTH and c.LANGGRAPH_AUTH",
        REQUIRE_AUTH="true",
        LANGGRAPH_AUTH='{"path": "/deps/next-role/backend/agents/auth.py:auth"}',
    )
    assert result.returncode == 0, result.stderr


# --- no license machinery, no unsolicited telemetry --------------------------------


def test_no_license_machinery_remains() -> None:
    hits = [
        str(p.relative_to(SERVER))
        for p in _sources()
        if re.search(r"langgraph_license|get_license_status", p.read_text())
    ]
    assert hits == []


def test_every_feature_tier_is_on(run_server_python) -> None:
    result = run_server_python(
        "from server.api.metadata import current_plan; assert current_plan() == 'enterprise'",
    )
    assert result.returncode == 0, result.stderr


def test_metadata_module_cannot_phone_home() -> None:
    source = _read("api/metadata.py")
    # No HTTP client, no endpoint: the periodic loop is a no-op by construction.
    assert "http_request" not in source
    assert "beacon" not in source.split('"""', 2)[2]
    assert "metadata/submit" not in source.split('"""', 2)[2]
    assert not (SERVER / "api" / "beacon_data_plane_jwt_auth.py").exists()


async def test_metadata_loop_returns_immediately(monkeypatch) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "_metadata_under_test",
        SERVER / "api" / "metadata.py",
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert await module.metadata_loop() is None
    module.incr_runs()
    module.incr_nodes(None, incr=2)
    assert (module.RUN_COUNTER, module.NODE_COUNTER) == (1, 2)


@pytest.mark.parametrize("module", ["self_hosted_logs", "self_hosted_metrics"])
def test_self_hosted_exporters_are_noops(module: str) -> None:
    source = _read(f"api/{module}.py")
    assert "import" not in source.split('"""', 2)[2]


# --- /mcp SDK requirement ----------------------------------------------------------


def test_mcp_sdk_requirement_needs_no_installed_server_distribution(run_server_python) -> None:
    # The server packages are imported from source; there is no installed
    # distribution to read the SDK requirement from.
    result = run_server_python(
        "import importlib.metadata as m, tomllib, pathlib\n"
        "try:\n"
        "    m.version('langgraph-api')\n"
        "    raise SystemExit('langgraph-api must not be installed')\n"
        "except m.PackageNotFoundError:\n"
        "    pass\n"
        "from server.api.api.mcp import _sdk\n"
        "sdk = _sdk.InstalledSdk.find()\n"
        "assert sdk.is_supported, sdk\n"
        "project = tomllib.loads(pathlib.Path('pyproject.toml').read_text())['project']\n"
        "deps = project['dependencies']\n"
        "from packaging.requirements import Requirement\n"
        "pin = next(Requirement(d) for d in deps if Requirement(d).name == 'mcp')\n"
        "assert pin.specifier == sdk.required.specifier, (pin, sdk.required)\n",
    )
    assert result.returncode == 0, result.stderr or result.stdout


# --- OpenAPI ordering ---------------------------------------------------------------


def test_custom_app_openapi_is_built_before_builtin_routes_are_merged() -> None:
    source = _read("api/server.py")
    calls = [
        m.start() for m in re.finditer(r"^[ \t]+update_openapi_spec\(app\)$", source, re.MULTILINE)
    ]
    assert len(calls) == 1
    assert calls[0] < source.index("app.router.routes = (")


# --- generated stubs ----------------------------------------------------------------


def test_generated_stubs_carry_no_unused_files() -> None:
    # The generator emits four files per proto module; two kinds are dead weight
    # here and are deleted after every regeneration:
    #   * `*_pb2_grpc.pyi` — nothing type-checked reads them (`*_pb2.pyi` stay:
    #     message classes are built dynamically, so the type checker needs them);
    #   * `*_pb2_grpc.py` for a module that defines no service, unless the
    #     package `__init__` imports it.
    proto = SERVER / "grpc_common" / "proto"
    init = (proto / "__init__.py").read_text()

    assert sorted(p.name for p in proto.glob("*_pb2_grpc.pyi")) == []

    dead = [
        p.name
        for p in sorted(proto.glob("*_pb2_grpc.py"))
        if "Servicer" not in p.read_text() and f"import {p.stem}\n" not in init
    ]
    assert dead == []
    # Every message module keeps its runtime file and its type stub.
    modules = sorted(p.stem for p in proto.glob("*_pb2.py"))
    assert modules == sorted(p.stem for p in proto.glob("*_pb2.pyi"))
