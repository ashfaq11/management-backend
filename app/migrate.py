"""Tiny forward-only migrations: migrations/NNN_name.sql, each applied once, in numeric order.

Runs under an advisory lock, so several API processes starting together cannot race.
Each applied file's checksum is recorded; if an already-applied file is edited later, a warning is logged
(set MANAGEMENT_STRICT_MIGRATIONS=1 to refuse to start instead). Never edit an applied migration: add a new one.
"""
import hashlib
import logging
import os
import pathlib
import re

import psycopg
from psycopg import sql

DIR = pathlib.Path(__file__).resolve().parent.parent / "migrations"
LOCK_KEY = 7_411_902  # arbitrary app-wide constant
log = logging.getLogger("management.migrate")


def order_key(path: pathlib.Path):
    """Numeric prefix first (so 1000_x sorts after 999_x), then the name; unnumbered files sort last."""
    m = re.match(r"(\d+)_", path.name)
    return (int(m.group(1)) if m else float("inf"), path.name)


def migration_files(directory: pathlib.Path = DIR) -> list[pathlib.Path]:
    return sorted(directory.glob("*.sql"), key=order_key)


def checksum(path: pathlib.Path) -> str:
    text = path.read_text().replace("\r\n", "\n")
    return hashlib.sha256(text.encode()).hexdigest()


def migrate(dsn: str, schema: str) -> list[str]:
    applied = []
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))  # released when the connection closes
        if schema == "management":  # databases created before the rename keep their data: the old schema is renamed in place
            old, new = (c.execute("SELECT to_regnamespace('spa') IS NOT NULL, to_regnamespace('management') IS NOT NULL").fetchone())
            if old and not new:
                c.execute("ALTER SCHEMA spa RENAME TO management")
                log.info("renamed legacy schema spa to management")
        c.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
        c.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        c.execute("""CREATE TABLE IF NOT EXISTS schema_migrations(
                       version TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now(), checksum TEXT)""")
        c.execute("ALTER TABLE schema_migrations ADD COLUMN IF NOT EXISTS checksum TEXT")
        done = {r[0]: r[1] for r in c.execute("SELECT version, checksum FROM schema_migrations")}
        for f in migration_files():
            digest = checksum(f)
            if f.name in done:
                if done[f.name] is None:  # applied before checksums existed: trust the file as it is now
                    c.execute("UPDATE schema_migrations SET checksum=%s WHERE version=%s", (digest, f.name))
                elif done[f.name] != digest:
                    msg = f"migration {f.name} was edited after it was applied; add a new migration instead"
                    if os.environ.get("MANAGEMENT_STRICT_MIGRATIONS") == "1":
                        raise RuntimeError(msg)
                    log.warning(msg)
                continue
            with c.transaction():
                c.execute(f.read_text())
                c.execute("INSERT INTO schema_migrations(version, checksum) VALUES (%s, %s)", (f.name, digest))
            applied.append(f.name)
    return applied
