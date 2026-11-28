"""Reset the working database to the pristine demo seed.

Backs up the current working DB first (data/setuhaul_freight_operations.<timestamp>.bak.db),
then copies data/setuhaul_seed.db over it. Migrations re-apply on the next app start.

    venv/bin/python scripts/reset_db.py
"""
import shutil
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import get_db_path, reset_database  # noqa: E402

path = get_db_path()
if path.exists():
    backup = path.with_name(f"{path.stem}.{datetime.now():%Y%m%d-%H%M%S}.bak.db")
    shutil.copyfile(path, backup)
    print(f"backed up current DB to {backup.name}")
reset_database(path)
print(f"reset {path.name} from setuhaul_seed.db (restart the server to apply migrations)")
