"""R8: consistent SQLite backup helper for maintenance and restore drills."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "backup_database.py"


def make_database(path: Path) -> None:
    connection = sqlite3.connect(str(path))
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
    connection.execute(
        "CREATE TABLE child (id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES parent(id))"
    )
    connection.execute("INSERT INTO parent (id) VALUES (1)")
    connection.execute("INSERT INTO child (id, parent_id) VALUES (1, 1)")
    connection.commit()
    connection.close()


def run(source: Path, destination: Path):
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(source), str(destination)],
        capture_output=True, text=True,
    )


def test_backup_creates_verified_private_copy(tmp_path):
    source = tmp_path / "source.sqlite3"
    destination = tmp_path / "backups" / "copy.sqlite3"
    make_database(source)
    result = run(source, destination)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["integrity_check"] == "ok"
    assert payload["foreign_key_check"] == []
    assert payload["sha256"] == __import__("hashlib").sha256(destination.read_bytes()).hexdigest()
    assert destination.is_file()
    if sys.platform == "win32":
        # Windows stat mirrors the read-only attribute into all three mode
        # fields. Check the actual DACL for access by other accounts instead.
        script = """
        $ErrorActionPreference = 'Stop'
        $acl = [System.IO.File]::GetAccessControl($env:BACKUP_TEST_COPY)
        $sid = [System.Security.Principal.SecurityIdentifier]
        $owner = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        if ($acl.GetOwner($sid).Value -ne $owner) { throw 'unexpected owner' }
        $rules = $acl.GetAccessRules($true, $true, $sid)
        foreach ($rule in $rules) {
            $id = $rule.IdentityReference.Value
            # Owner, OWNER RIGHTS, SYSTEM and administrators only.
            if ($rule.AccessControlType -eq 'Allow' -and
                $id -notin @($owner, 'S-1-3-4', 'S-1-5-18', 'S-1-5-32-544')) { throw "unexpected grant $id" }
        }
        """
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                       env={**os.environ, "BACKUP_TEST_COPY": str(destination)}, check=True)
        assert os.access(destination, os.R_OK | os.W_OK)
    else:
        assert destination.stat().st_mode & 0o777 == 0o600
    connection = sqlite3.connect(str(destination))
    assert connection.execute("SELECT COUNT(*) FROM child").fetchone() == (1,)
    assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    connection.close()


def test_backup_refuses_to_overwrite_an_existing_destination(tmp_path):
    source = tmp_path / "source.sqlite3"
    destination = tmp_path / "existing.sqlite3"
    make_database(source)
    destination.write_text("keep me", encoding="utf-8")
    result = run(source, destination)
    assert result.returncode != 0
    assert "already exists" in result.stderr
    assert destination.read_text(encoding="utf-8") == "keep me"


def test_backup_refuses_missing_source_and_same_path(tmp_path):
    missing = run(tmp_path / "missing.sqlite3", tmp_path / "out.sqlite3")
    assert missing.returncode != 0
    assert "does not exist" in missing.stderr
    source = tmp_path / "source.sqlite3"
    make_database(source)
    same = run(source, source)
    assert same.returncode != 0
    assert "different files" in same.stderr
