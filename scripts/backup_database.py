#!/usr/bin/env python3
"""Create and verify a consistent SQLite backup for a maintenance window.

Usage:
    python scripts/backup_database.py SOURCE.sqlite3 DESTINATION.sqlite3

The destination must not exist. The script uses the SQLite online backup API,
verifies PRAGMA integrity_check and PRAGMA foreign_key_check, sets mode 0600,
and prints a JSON summary with the backup SHA-256. Stop all writers before
running this on a production database. Restore by starting a new isolated
instance pointed at the backup copy and the matching uploads/traces/application.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path


def backup_database(source: str | Path, destination: str | Path) -> dict:
    source_path = Path(source)
    destination_path = Path(destination)
    if not source_path.is_file():
        raise ValueError(f"source database does not exist: {source_path}")
    if source_path.resolve() == destination_path.resolve():
        raise ValueError("source and destination must be different files")
    if destination_path.exists():
        raise ValueError(f"destination already exists: {destination_path}")

    destination_path.parent.mkdir(parents=True, exist_ok=True)
    source_conn = None
    destination_conn = None
    try:
        source_conn = sqlite3.connect(str(source_path))
        destination_conn = sqlite3.connect(str(destination_path))
        source_conn.backup(destination_conn)
        integrity = [row[0] for row in destination_conn.execute("PRAGMA integrity_check")]
        if integrity != ["ok"]:
            raise RuntimeError(f"backup integrity_check failed: {integrity}")
        foreign_keys = destination_conn.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_keys:
            raise RuntimeError(f"backup foreign_key_check failed: {foreign_keys[:5]}")
    except BaseException:
        if destination_conn is not None:
            destination_conn.close()
            destination_conn = None
        if source_conn is not None:
            source_conn.close()
            source_conn = None
        if destination_path.exists():
            destination_path.unlink()
        raise
    finally:
        if destination_conn is not None:
            destination_conn.close()
        if source_conn is not None:
            source_conn.close()

    destination_path.chmod(0o600)
    return {
        "source": str(source_path.resolve()),
        "destination": str(destination_path.resolve()),
        "bytes": destination_path.stat().st_size,
        "sha256": hashlib.sha256(destination_path.read_bytes()).hexdigest(),
        "integrity_check": "ok",
        "foreign_key_check": [],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="Existing SQLite database to copy")
    parser.add_argument("destination", help="New backup file (must not exist)")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        result = backup_database(args.source, args.destination)
    except Exception as exc:
        print(f"backup failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
