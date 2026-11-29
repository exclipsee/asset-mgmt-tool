"""Where the real data lives, and how it is backed up."""
import sqlite3
from datetime import datetime
from pathlib import Path

DATA_DIR = Path(__file__).with_name("data")
INVENTORY_DB = DATA_DIR / "inventory.db"
BACKUP_DIR = DATA_DIR / "backups"
KEEP_BACKUPS = 30


def backup_database(db: Path, label: str):
    """Copy the database into data/backups and keep only the newest copies."""
    if not db.exists():
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    target = BACKUP_DIR / f"{db.stem}_{stamp}_{label}.db"
    # SQLite's own backup function: a safe copy even if the app is running
    src, dst = sqlite3.connect(db), sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()
    # Names start with the date, so sorting by name sorts by age
    for old in sorted(BACKUP_DIR.glob(f"{db.stem}_*.db"))[:-KEEP_BACKUPS]:
        old.unlink()
    return target
