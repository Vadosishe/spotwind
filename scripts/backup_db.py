#!/usr/bin/env python3
"""Online SQLite backup utility with retention cleanup (keeps latest N copies)."""

import os
import sys
import sqlite3
import datetime
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))


def create_backup(
    db_path: Optional[str] = None,
    backup_dir: str = "/var/backups/spotwind",
    keep: int = 14,
    date_str: Optional[str] = None,
) -> Path:
    src_path = Path(db_path or os.getenv("DB_PATH") or (BASE_DIR / "wind_data.sqlite3"))
    if not src_path.exists():
        raise FileNotFoundError(f"Database file not found: {src_path}")

    dest_dir = Path(backup_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    stamp = date_str or datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    dest_file = dest_dir / f"wind-{stamp}.sqlite3"

    src_conn = sqlite3.connect(str(src_path), timeout=30)
    dst_conn = sqlite3.connect(str(dest_file))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    # Prune old backups keeping newest `keep` files
    if keep > 0:
        backups = sorted(
            dest_dir.glob("wind-*.sqlite3"),
            key=lambda p: (p.stat().st_mtime, p.name),
            reverse=True,
        )
        for old_file in backups[keep:]:
            try:
                old_file.unlink()
            except OSError:
                pass

    return dest_file


if __name__ == "__main__":
    target_dir = os.getenv("BACKUP_DIR", "/var/backups/spotwind")
    retention = int(os.getenv("BACKUP_KEEP", "14"))
    out = create_backup(backup_dir=target_dir, keep=retention)
    print(f"Backup created: {out}")
