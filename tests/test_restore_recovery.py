"""Recovery from interrupted restore operations using synthetic data."""
import sqlite3

import pytest

from gestion_centro.paths import data_paths, ensure_data_directories
from gestion_centro.persistence import backups


def fixture_paths(tmp_path):
    paths = data_paths(tmp_path)
    ensure_data_directories(paths)
    with sqlite3.connect(paths.database) as connection:
        connection.execute("CREATE TABLE sample (value TEXT)")
        connection.execute("INSERT INTO sample VALUES ('original')")
    (paths.documents / "original.txt").write_text("original")
    (paths.images / "original.txt").write_text("original")
    return paths


def test_recovery_restores_original_snapshot(tmp_path):
    paths = fixture_paths(tmp_path)
    archive = backups.create_backup(paths, kind="pre_operation")
    backups._mark_restore_pending(paths, archive)
    (paths.documents / "original.txt").unlink()
    (paths.documents / "other.txt").write_text("other")
    with sqlite3.connect(paths.database) as connection:
        connection.execute("UPDATE sample SET value='other'")
    assert backups.recover_interrupted_restore(paths)
    assert (paths.documents / "original.txt").read_text() == "original"
    assert not (paths.documents / "other.txt").exists()
    with sqlite3.connect(paths.database) as connection:
        assert connection.execute("SELECT value FROM sample").fetchone()[0] == "original"
    assert not backups.restoration_pending(paths)
    assert not backups.recover_interrupted_restore(paths)


def test_recovery_can_retry_after_interruption(tmp_path, monkeypatch):
    paths = fixture_paths(tmp_path)
    archive = backups.create_backup(paths, kind="pre_operation")
    backups._mark_restore_pending(paths, archive)
    original_replace = backups.os.replace
    def fail_database(source, destination):
        if destination == paths.database:
            raise OSError("simulated failure")
        return original_replace(source, destination)
    with monkeypatch.context() as patch:
        patch.setattr(backups.os, "replace", fail_database)
        with pytest.raises(OSError):
            backups.recover_interrupted_restore(paths)
    assert backups.restoration_pending(paths)
    assert backups.recover_interrupted_restore(paths)
    assert not backups.restoration_pending(paths)


def test_missing_recovery_archive_keeps_marker(tmp_path):
    paths = fixture_paths(tmp_path)
    archive = backups.create_backup(paths, kind="pre_operation")
    backups._mark_restore_pending(paths, archive)
    archive.unlink()
    with pytest.raises(FileNotFoundError):
        backups.recover_interrupted_restore(paths)
    assert backups.restoration_pending(paths)
