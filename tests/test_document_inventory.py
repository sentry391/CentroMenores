from contextlib import closing
import hashlib
import sqlite3

import pytest

from gestion_centro.paths import data_paths, ensure_data_directories
from gestion_centro.persistence import backups
from gestion_centro.persistence.diagnostics import run_diagnostics


def test_document_inventory_counts_without_personal_names(tmp_path):
    paths = data_paths(tmp_path)
    ensure_data_directories(paths)
    good = b"synthetic content"
    digest = hashlib.sha256(good).hexdigest()
    for name, content in (("private-good.pdf", good), ("private-bad.pdf", b"changed"),
                          ("private-orphan.pdf", good)):
        (paths.documents / name).write_bytes(content)
    with closing(sqlite3.connect(paths.database)) as conn:
        conn.execute("CREATE TABLE personal_documents (relative_path TEXT, size_bytes INTEGER, sha256 TEXT)")
        for name in ("private-good.pdf", "private-bad.pdf", "private-missing.pdf"):
            conn.execute("INSERT INTO personal_documents VALUES (?, ?, ?)",
                         ((paths.documents / name).relative_to(paths.root).as_posix(), len(good), digest))
        conn.execute("INSERT INTO personal_documents VALUES (?, ?, ?)", ("../outside.pdf", 1, digest))
        conn.commit()
    report = run_diagnostics(paths)
    counts = report["document_inventory"]
    assert counts["registered"] == 4
    assert counts["missing"] == counts["damaged"] == counts["unsafe"] == counts["orphaned"] == 1
    assert "private-" not in str(report)
    assert (paths.documents / "private-orphan.pdf").exists()


def test_verification_temp_stays_in_requested_root(tmp_path, monkeypatch):
    paths = data_paths(tmp_path)
    ensure_data_directories(paths)
    with closing(sqlite3.connect(paths.database)) as conn:
        conn.execute("CREATE TABLE sample (id INTEGER)")
    archive = backups.create_backup(paths)
    original = backups.tempfile.TemporaryDirectory
    seen = []
    def tracked(*args, **kwargs):
        seen.append(kwargs.get("dir"))
        return original(*args, **kwargs)
    monkeypatch.setattr(backups.tempfile, "TemporaryDirectory", tracked)
    backups.verify_backup(archive, work_root=paths.root)
    assert seen == [paths.root]
    assert not list(paths.root.glob("centro-verify-*"))


def test_cleanup_preserves_workdirs_if_recovery_pending(tmp_path):
    paths = data_paths(tmp_path)
    ensure_data_directories(paths)
    scratch = paths.root / "centro-backup-abandoned"
    scratch.mkdir()
    marker = paths.root / ".restore-pending.json"
    marker.write_text("{}")
    backups.cleanup_backup_workdirs(paths)
    assert scratch.exists()
    marker.unlink()
    backups.cleanup_backup_workdirs(paths)
    assert not scratch.exists()
