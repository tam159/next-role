"""The schema migrations the core applies at boot (`server.core_server.migrations`)."""

from pathlib import Path

from server.core_server import config
from server.core_server.migrations import load_migrations, split_sql_statements

MIGRATIONS = Path(config.__file__).resolve().parents[2] / "storage" / "migrations"


def test_default_migrations_path_resolves_to_backend_storage() -> None:
    assert MIGRATIONS.is_dir()
    assert Path(config.MIGRATIONS_PATH).resolve() == MIGRATIONS


def test_versions_are_contiguous_from_one() -> None:
    # The runner applies every file above MAX(schema_migrations.version); a gap
    # or a duplicate would silently skip or double-apply a file.
    versions = [version for version, _ in load_migrations(str(MIGRATIONS))]
    assert versions == list(range(1, len(versions) + 1))
    assert len(versions) >= 2


def test_baseline_splits_into_single_statements() -> None:
    # Files run statement by statement in autocommit mode.
    statements = split_sql_statements((MIGRATIONS / "000001_init.up.sql").read_text())
    assert any(s.startswith("CREATE TABLE") and "checkpoints" in s for s in statements)
    assert all(s.strip() for s in statements)
    assert len(statements) > 30


def test_upgrade_migrations_are_idempotent() -> None:
    # Everything after the baseline must be safe to re-run and safe on a
    # database that already holds data.
    for version, path in load_migrations(str(MIGRATIONS)):
        if version == 1:
            continue
        for statement in split_sql_statements(path.read_text()):
            assert "IF NOT EXISTS" in statement.upper(), f"{path.name}: {statement[:60]}"
            assert "DROP " not in statement.upper(), f"{path.name}: {statement[:60]}"


def test_split_respects_dollar_quotes_quotes_and_comments() -> None:
    sql = """
    -- leading comment; with a semicolon
    CREATE FUNCTION f() RETURNS void AS $$ BEGIN PERFORM 1; PERFORM 2; END $$ LANGUAGE plpgsql;
    INSERT INTO t VALUES ('a;b'); /* block; comment */
    CREATE INDEX CONCURRENTLY IF NOT EXISTS i ON t (c);
    -- trailing comment only
    """
    statements = split_sql_statements(sql)
    assert len(statements) == 3
    assert "PERFORM 1; PERFORM 2;" in statements[0]
    assert "'a;b'" in statements[1]
    assert statements[2].endswith("ON t (c)")
