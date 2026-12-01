"""Schema migrations (Go: internal/persistence/db/postgres/{schema,migrations}.go).

Since 0.19 the core server -- not the Python API -- applies
`storage/migrations/NNNNNN_name.up.sql`.  Applied versions are recorded one row
per file in `schema_migrations(version, dirty)`; a Redis lock keeps two servers
from migrating at once.  `CREATE INDEX CONCURRENTLY` / `DROP INDEX` cannot run
inside a transaction block, so every file is split into single statements and
executed in autocommit mode.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from server.core_server import config, db, rds

logger = logging.getLogger(__name__)
_FILE_RE = re.compile(r"^(\d+)_.*\.up\.sql$")


def split_sql_statements(sql: str) -> list[str]:
    """Split on top-level `;`, respecting quotes, dollar-quoting and comments."""
    out: list[str] = []
    buf: list[str] = []
    i, n = 0, len(sql)
    dollar: str | None = None
    while i < n:
        ch = sql[i]
        if dollar is not None:
            if sql.startswith(dollar, i):
                buf.append(dollar)
                i += len(dollar)
                dollar = None
            else:
                buf.append(ch)
                i += 1
            continue
        if ch == "-" and sql.startswith("--", i):
            j = sql.find("\n", i)
            j = n if j == -1 else j
            buf.append(sql[i:j])
            i = j
        elif ch == "/" and sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            j = n if j == -1 else j + 2
            buf.append(sql[i:j])
            i = j
        elif ch in ("'", '"'):
            j = i + 1
            while j < n:
                if sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:
                        j += 2
                        continue
                    break
                j += 1
            buf.append(sql[i : j + 1])
            i = j + 1
        elif ch == "$" and (m := re.match(r"\$[A-Za-z_]*\$", sql[i:])):
            dollar = m.group(0)
            buf.append(dollar)
            i += len(dollar)
        elif ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []
            i += 1
        else:
            buf.append(ch)
            i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    # drop chunks that are only comments
    return [s for s in out if re.sub(r"--[^\n]*|/\*.*?\*/", "", s, flags=re.S).strip()]


def load_migrations(path: str) -> list[tuple[int, Path]]:
    files = []
    for f in sorted(Path(path).iterdir()):
        m = _FILE_RE.match(f.name)
        if m:
            files.append((int(m.group(1)), f))
    return files


async def apply_postgres_schema() -> None:
    if not config.MIGRATE:
        logger.info("Skipping migrations (DB_MIGRATION_BY_CORE_API=false)")
        return
    files = load_migrations(config.MIGRATIONS_PATH)
    if not files:
        raise RuntimeError(f"no migrations found in {config.MIGRATIONS_PATH}")
    async with rds.lock(rds.keys.lock_migration(), ttl=300, wait=120) as owned:
        if not owned:
            logger.warning("Could not acquire migration lock; another server is migrating")
            return
        await db.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version BIGINT PRIMARY KEY, dirty BOOLEAN NOT NULL)",
        )
        row = await db.fetchrow("SELECT COALESCE(MAX(version), -1) AS v FROM schema_migrations")
        current = row["v"]
        pending = [(v, f) for v, f in files if v > current]
        if not pending:
            logger.info("Postgres schema is up to date")
            return
        logger.info("Applying Postgres schema migrations (core-server owns migrations)")
        for version, f in pending:
            for stmt in split_sql_statements(f.read_text()):
                try:
                    # psycopg treats % as a placeholder marker only when params are passed.
                    await db.execute(stmt)
                except Exception as exc:
                    raise RuntimeError(
                        f"migration {f.name} failed: {exc}\n\nStatement: {stmt}",
                    ) from exc
            await db.execute(
                "INSERT INTO schema_migrations (version, dirty) VALUES (%s, %s)",
                (version, False),
            )
            logger.info("Applied database migration version=%s file=%s", version, f.name)
