"""Restoration across known Alembic revisions using synthetic fixtures."""
from contextlib import closing
import sqlite3

import pytest
from alembic import command
from sqlalchemy import text

from gestion_centro.paths import data_paths
from gestion_centro.persistence.database import build_engine
from gestion_centro.persistence.backups import create_backup, restore_backup, restoration_pending
from gestion_centro.persistence.migrations import _migration_config, upgrade_database

OLD = "0035_medication_administration_versions"


def prepare_old_database(tmp_path):
    paths = data_paths(tmp_path)
    engine = build_engine(paths.database)
    try:
        config = _migration_config()
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, OLD)
            connection.execute(text("CREATE TABLE synthetic_probe (value TEXT)"))
            connection.execute(text("INSERT INTO synthetic_probe VALUES ('before')"))
        engine.dispose()
        archive = create_backup(paths)
        upgrade_database(engine)
        with engine.begin() as connection:
            connection.execute(text("UPDATE synthetic_probe SET value='after'"))
    finally:
        engine.dispose()
    return paths, archive


def test_restore_upgrades_known_older_backup(tmp_path):
    paths, archive = prepare_old_database(tmp_path)
    previous = restore_backup(paths, archive)
    assert previous.is_file()
    assert not restoration_pending(paths)
    with closing(sqlite3.connect(paths.database)) as connection:
        assert connection.execute("SELECT value FROM synthetic_probe").fetchone() == ("before",)
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0036_minor_and_diary_simple_fields",)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(minors)")}
        assert "mobile_phone" in columns


def test_migration_failure_leaves_current_data_untouched(tmp_path, monkeypatch):
    paths, archive = prepare_old_database(tmp_path)
    from gestion_centro.persistence import migrations
    def fail(*args):
        raise RuntimeError("simulated migration failure")
    monkeypatch.setattr(migrations, "upgrade_restored_database", fail)
    with pytest.raises(RuntimeError, match="simulated migration failure"):
        restore_backup(paths, archive)
    assert not restoration_pending(paths)
    with closing(sqlite3.connect(paths.database)) as connection:
        assert connection.execute("SELECT value FROM synthetic_probe").fetchone() == ("after",)
