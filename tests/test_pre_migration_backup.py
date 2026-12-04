"""Regression tests for the pre-migration safety gate."""
from unittest.mock import patch

import pytest
from sqlalchemy import inspect, text

from gestion_centro.paths import data_paths
from gestion_centro.persistence.database import build_engine
from gestion_centro.persistence.migrations import upgrade_database_with_backup


def test_new_database_does_not_need_pre_migration_backup(tmp_path):
    paths = data_paths(tmp_path)
    engine = build_engine(paths.database)
    try:
        with patch("gestion_centro.persistence.migrations.create_backup") as backup:
            assert upgrade_database_with_backup(engine, paths) is None
            backup.assert_not_called()
        assert "alembic_version" in inspect(engine).get_table_names()
        with patch("gestion_centro.persistence.migrations.create_backup") as backup:
            assert upgrade_database_with_backup(engine, paths) is None
            backup.assert_not_called()
    finally:
        engine.dispose()


def test_existing_database_is_preserved_if_backup_fails(tmp_path):
    paths = data_paths(tmp_path)
    engine = build_engine(paths.database)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE legacy_data (value TEXT)"))
            connection.execute(text("INSERT INTO legacy_data VALUES ('fixture')"))
        with patch("gestion_centro.persistence.migrations.create_backup",
                   side_effect=OSError("disk full")) as backup:
            with patch("gestion_centro.persistence.migrations.upgrade_database") as upgrade:
                with pytest.raises(OSError, match="disk full"):
                    upgrade_database_with_backup(engine, paths)
                upgrade.assert_not_called()
            backup.assert_called_once_with(paths, kind="pre_operation")
        with engine.connect() as connection:
            assert connection.execute(text("SELECT value FROM legacy_data")).scalar_one() == "fixture"
    finally:
        engine.dispose()


def test_existing_database_is_backed_up_before_upgrade(tmp_path):
    paths = data_paths(tmp_path)
    engine = build_engine(paths.database)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE legacy_data (value TEXT)"))
        expected = paths.backups / "pre_operation-test.zip"
        calls = []
        def backup(*args, **kwargs):
            calls.append("backup")
            return expected
        def upgrade(*args, **kwargs):
            calls.append("upgrade")
        with patch("gestion_centro.persistence.migrations.create_backup", side_effect=backup):
            with patch("gestion_centro.persistence.migrations.upgrade_database", side_effect=upgrade):
                assert upgrade_database_with_backup(engine, paths) == expected
        assert calls == ["backup", "upgrade"]
    finally:
        engine.dispose()
