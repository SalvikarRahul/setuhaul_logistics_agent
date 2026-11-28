import os
import shutil
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
# Pristine demo data: committed, never written to.
SEED_DB_PATH = DATA_DIR / "setuhaul_seed.db"
# Working database the app writes to: gitignored, created from the seed on first use.
DEFAULT_DB_PATH = DATA_DIR / "setuhaul_freight_operations.db"

_create_lock = threading.Lock()


def get_db_path() -> Path:
    override = (os.environ.get("SETUHAUL_DB_PATH") or "").strip()
    if override:
        return Path(override)
    if os.environ.get("VERCEL"):
        # Serverless: the bundle is read-only, only /tmp is writable (and ephemeral).
        return Path("/tmp/setuhaul.db")
    return DEFAULT_DB_PATH


def ensure_database(path: Path | None = None) -> Path:
    """Create the working DB from the seed if it doesn't exist yet."""
    path = path or get_db_path()
    if not path.exists():
        with _create_lock:
            if not path.exists():
                tmp = path.with_suffix(".tmp")
                shutil.copyfile(SEED_DB_PATH, tmp)
                os.replace(tmp, path)
    return path


def reset_database(path: Path | None = None) -> Path:
    """Replace the working DB with a fresh copy of the seed (demo reset)."""
    path = path or get_db_path()
    tmp = path.with_suffix(".tmp")
    shutil.copyfile(SEED_DB_PATH, tmp)
    os.replace(tmp, path)
    return path


def get_connection() -> sqlite3.Connection:
    # isolation_level=None -> autocommit; we drive BEGIN/COMMIT/ROLLBACK explicitly
    # so that request_appointment can use BEGIN IMMEDIATE to grab the write lock
    # up front and let the unique indexes (not a lock error) decide the race.
    conn = sqlite3.connect(ensure_database(), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection | None = None):
    """Yield a connection inside a BEGIN IMMEDIATE / COMMIT block.

    BEGIN IMMEDIATE (not the default deferred BEGIN) takes the write lock
    at the start of the transaction, so two concurrent callers serialize on
    entry and the loser sees the unique-index conflict deterministically
    instead of racing on which SELECT ran first.
    """
    owns_conn = conn is None
    if owns_conn:
        conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE;")
        yield conn
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    finally:
        if owns_conn:
            conn.close()
