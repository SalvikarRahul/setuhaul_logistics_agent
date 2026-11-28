"""Tiny forward-only migration runner.

Applies data/migration_*.sql in filename order, once each, recording them in
schema_migrations. Runs at app startup and in the test fixture, so a fresh
checkout or a copied seed DB is always on the latest schema.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from app.service import now_iso

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "data"


def _applied(conn: sqlite3.Connection) -> set[str]:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    return {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}


def apply_migrations(conn: sqlite3.Connection) -> list[str]:
    """Apply pending migrations. Returns the versions applied this call."""
    done = _applied(conn)
    applied_now = []
    for path in sorted(MIGRATIONS_DIR.glob("migration_*.sql")):
        version = path.stem
        if version in done:
            continue
        conn.execute("BEGIN IMMEDIATE;")
        try:
            # executescript would COMMIT implicitly; run statements one by one
            # so the migration and its bookkeeping row commit together.
            for statement in _split_sql(path.read_text()):
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)", (version, now_iso())
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        applied_now.append(version)
    return applied_now


def _split_sql(script: str) -> list[str]:
    lines = [ln for ln in script.splitlines() if not ln.strip().startswith("--")]
    statements, buf = [], []
    for ln in lines:
        buf.append(ln)
        if ln.rstrip().endswith(";"):
            stmt = "\n".join(buf).strip()
            if sqlite3.complete_statement(stmt):
                statements.append(stmt)
                buf = []
    tail = "\n".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements
