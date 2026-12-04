"""Daily backup scheduling and retention using synthetic data."""
from datetime import datetime, timezone
from contextlib import closing
import sqlite3

from gestion_centro.paths import data_paths, ensure_data_directories
from gestion_centro.persistence import backups


def prepare(tmp_path):
    paths = data_paths(tmp_path)
    ensure_data_directories(paths)
    with closing(sqlite3.connect(paths.database)) as connection:
        connection.execute("CREATE TABLE sample (value TEXT)")
        connection.execute("INSERT INTO sample VALUES ('fixture')")
        connection.commit()
    return paths


def moment(day):
    return datetime(2026, 12, day, 12, tzinfo=timezone.utc)


def test_one_daily_copy_and_new_day(tmp_path):
    paths = prepare(tmp_path)
    first = backups.ensure_daily_backup(paths, now=moment(1))
    assert first.is_file()
    assert backups.ensure_daily_backup(paths, now=moment(1)) is None
    second = backups.ensure_daily_backup(paths, now=moment(2))
    assert second.is_file()
    assert first != second


def test_invalid_daily_copy_does_not_prevent_valid_replacement(tmp_path):
    paths = prepare(tmp_path)
    bad = paths.backups / "daily-20261201T000000Z-invalid.zip"
    bad.write_bytes(b"not a zip")
    good = backups.ensure_daily_backup(paths, now=moment(1))
    assert good != bad and good.is_file()
    assert bad.exists()
    assert backups.ensure_daily_backup(paths, now=moment(1)) is None


def test_daily_copy_skips_pending_restoration(tmp_path):
    paths = prepare(tmp_path)
    (paths.root / ".restore-pending.json").write_text("{}")
    assert backups.ensure_daily_backup(paths, now=moment(1)) is None
    assert not list(paths.backups.glob("daily-*.zip"))


def test_retention_preserves_pending_older_copies(tmp_path):
    paths = prepare(tmp_path)
    first = backups.create_backup(paths, kind="daily", now=moment(1), keep_daily=1)
    second = backups.create_backup(paths, kind="daily", now=moment(2), keep_daily=1)
    assert first.exists() and second.exists()
    backups.sync_pending_backups(paths, tmp_path / "usb")
    third = backups.create_backup(paths, kind="daily", now=moment(3), keep_daily=1)
    assert third.exists()
    assert not first.exists() and not second.exists()


def test_retention_does_not_delete_when_queue_is_corrupt(tmp_path):
    paths = prepare(tmp_path)
    first = backups.create_backup(paths, kind="daily", now=moment(1))
    second = backups.create_backup(paths, kind="daily", now=moment(2))
    (paths.backups / "external-pending.json").write_text("{")
    backups.prune_daily_backups(paths, keep_daily=1)
    assert first.exists() and second.exists()
