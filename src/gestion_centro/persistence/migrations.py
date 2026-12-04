"""Inicialización versionada del esquema local mediante Alembic."""

import logging.config  # noqa: F401 - fuerza su inclusión en el ejecutable PyInstaller
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect

from gestion_centro.persistence.backups import create_backup
from gestion_centro.paths import DataPaths
from sqlalchemy.engine import Engine


def migration_root() -> Path:
    # En PyInstaller --onedir, los recursos se incluyen en _internal (sys._MEIPASS).
    if getattr(sys, "frozen", False):
        bundle_root = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
        return bundle_root
    return Path(__file__).resolve().parents[3]


def _migration_config() -> Config:
    resource_root = migration_root()
    ini_path = resource_root / "alembic.ini"
    migrations_path = resource_root / "migrations"
    if not ini_path.is_file() or not migrations_path.is_dir():
        raise RuntimeError(
            "No se encuentran los archivos de migración. La distribución portable "
            "debe incluir alembic.ini y la carpeta migrations."
        )
    config = Config(str(ini_path))
    config.set_main_option("script_location", str(migrations_path).replace("%", "%%"))
    return config


def upgrade_database(engine: Engine) -> None:
    config = _migration_config()
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")


def upgrade_database_with_backup(engine: Engine, paths: DataPaths) -> Path | None:
    """Preserve existing data before any schema change; fail closed on backup errors."""
    config = _migration_config()
    target = set(ScriptDirectory.from_config(config).get_heads())
    with engine.connect() as connection:
        tables = inspect(connection).get_table_names()
        current = set(MigrationContext.configure(connection).get_current_heads())
    if current == target:
        return None
    backup = None
    if tables:
        # Release pooled handles before backup and subsequent schema changes.
        engine.dispose()
        backup = create_backup(paths, kind="pre_operation")
    upgrade_database(engine)
    return backup


def upgrade_restored_database(database: Path, source: str, target: str) -> None:
    """Upgrade only a staged copy along a known ancestor path to the installed head."""
    from gestion_centro.persistence.database import build_engine

    config = _migration_config()
    scripts = ScriptDirectory.from_config(config)
    try:
        if target != scripts.get_current_head():
            raise ValueError("La base instalada no está en la revisión actual")
        ancestors = {revision.revision for revision in scripts.iterate_revisions(target, "base")}
        if source not in ancestors or source == target:
            raise ValueError("La revisión de origen no es anterior y compatible")
    except Exception as exc:
        raise ValueError("La copia tiene una versión de esquema distinta o desconocida") from exc
    engine = build_engine(database)
    try:
        with engine.connect() as connection:
            if MigrationContext.configure(connection).get_current_heads() != (source,):
                raise ValueError("La revisión de la copia no coincide")
        upgrade_database(engine)
        with engine.connect() as connection:
            if MigrationContext.configure(connection).get_current_heads() != (target,):
                raise ValueError("La migración de la copia no alcanzó la revisión esperada")
            if connection.exec_driver_sql("PRAGMA integrity_check").scalar() != "ok":
                raise ValueError("La copia migrada no supera la comprobación de integridad")
            if connection.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
                raise ValueError("La copia migrada contiene relaciones inválidas")
    finally:
        engine.dispose()
