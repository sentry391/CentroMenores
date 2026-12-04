"""Copias de seguridad verificables de la carpeta portable."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from uuid import uuid4

from gestion_centro.paths import DataPaths, ensure_data_directories


# Límites defensivos para verificar/restaurar ZIP sin impedir copias locales grandes.
MAX_BACKUP_ENTRIES = 50_000
MAX_BACKUP_TOTAL_UNCOMPRESSED_BYTES = 8 * 1024**3
MAX_BACKUP_MEMBER_UNCOMPRESSED_BYTES = 2 * 1024**3
MAX_BACKUP_MANIFEST_BYTES = 8 * 1024**2


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"COM{digit}" for digit in "123456789¹²³"),
    *(f"LPT{digit}" for digit in "123456789¹²³"),
}


def _safe_archive_name(name: str) -> bool:
    if not isinstance(name, str) or not name:
        return False
    for part in name.split("/"):
        if not part or part in {".", ".."} or part.endswith((".", " ")):
            return False
        if any(ord(char) < 32 or char in '<>:"\\|?*' for char in part):
            return False
        if part.split(".", 1)[0].rstrip(" ").upper() in _WINDOWS_RESERVED:
            return False
        # Reject components that exceed the common NTFS UTF-16 limit.
        try:
            if len(part.encode("utf-16-le")) // 2 > 255:
                return False
        except UnicodeEncodeError:
            return False
    return not PurePosixPath(name).is_absolute()


def _validate_archive_paths(infos: list[zipfile.ZipInfo]) -> None:
    """Reject ambiguous Windows paths, including directory/file collisions."""
    nodes: dict[tuple[str, ...], tuple[tuple[str, ...], bool]] = {}
    for info in infos:
        name = info.filename
        if info.orig_filename != name or not _safe_archive_name(name):
            raise ValueError("El backup contiene rutas no seguras")
        parts = tuple(name.split("/"))
        for length in range(1, len(parts) + 1):
            original = parts[:length]
            key = tuple(part.casefold() for part in original)
            is_file = length == len(parts)
            previous = nodes.get(key)
            if previous is not None:
                if previous != (original, is_file) or is_file:
                    raise ValueError("El backup contiene rutas duplicadas o incompatibles con Windows")
            else:
                nodes[key] = (original, is_file)


def verify_backup(archive: Path, *, work_root: Path | None = None) -> dict:
    """Comprueba estructura, hashes y la integridad SQLite sin extraer el backup."""
    if not archive.is_file():
        raise FileNotFoundError(archive)
    with zipfile.ZipFile(archive, "r") as bundle:
        infos = bundle.infolist()
        names = [info.filename for info in infos]
        if len(infos) > MAX_BACKUP_ENTRIES:
            raise ValueError("El backup supera el número máximo de archivos permitido")
        if len(names) != len(set(names)):
            raise ValueError("El backup contiene rutas duplicadas")
        _validate_archive_paths(infos)
        total_size = sum(info.file_size for info in infos)
        if total_size > MAX_BACKUP_TOTAL_UNCOMPRESSED_BYTES:
            raise ValueError("El backup supera el tamaño total descomprimido permitido")
        if any(info.file_size > MAX_BACKUP_MEMBER_UNCOMPRESSED_BYTES for info in infos):
            raise ValueError("El backup contiene un archivo demasiado grande")
        manifest_info = next((info for info in infos if info.filename == "manifest.json"), None)
        if manifest_info is None or manifest_info.file_size > MAX_BACKUP_MANIFEST_BYTES:
            raise ValueError("El manifiesto del backup falta o supera el tamaño permitido")
        for info in infos:
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise ValueError("El backup contiene enlaces simbólicos")
            if info.flag_bits & 0x1:
                raise ValueError("El backup contiene archivos cifrados no compatibles")
        # No descomprimir ni probar CRC hasta haber limitado y clasificado el contenido.
        if bundle.testzip() is not None:
            raise ValueError("El ZIP contiene un miembro dañado")
        if "manifest.json" not in names or "database/centro.db" not in names:
            raise ValueError("El backup está incompleto")
        try:
            manifest = json.loads(bundle.read("manifest.json"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("El manifiesto del backup no es válido") from exc
        if not isinstance(manifest, dict) or manifest.get("format") != 1:
            raise ValueError("Formato de manifiesto no compatible")
        files = manifest.get("files")
        if not isinstance(files, dict) or "database/centro.db" not in files:
            raise ValueError("El manifiesto no contiene la base de datos")
        expected_names = set(files) | {"manifest.json"}
        if set(names) != expected_names:
            raise ValueError("El contenido del ZIP no coincide con el manifiesto")
        for name, expected in files.items():
            allowed_root = (
                name == "database/centro.db"
                or name.startswith("documents/")
                or name.startswith("images/")
            ) if isinstance(name, str) else False
            if (not allowed_root or not _safe_archive_name(name)
                    or not isinstance(expected, str)):
                raise ValueError(f"Entrada no válida en el manifiesto: {name}")
            digest = hashlib.sha256()
            with bundle.open(name, "r") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            if digest.hexdigest() != expected:
                raise ValueError(f"Integridad incorrecta en {name}")
        # No sensitive SQLite snapshot is written to the system temporary directory.
        root = work_root if work_root is not None else archive.parent
        with tempfile.TemporaryDirectory(prefix="centro-verify-", dir=root) as directory:
            temp_path = Path(directory) / "centro.db"
            with bundle.open("database/centro.db", "r") as source, temp_path.open("wb") as target:
                shutil.copyfileobj(source, target, length=1024 * 1024)
            with closing(sqlite3.connect(temp_path)) as connection:
                result = connection.execute("PRAGMA integrity_check").fetchone()[0]
                if result != "ok":
                    raise ValueError("La base de datos del backup no supera integrity_check")
        return manifest


def create_backup(paths: DataPaths, *, kind: str = "manual",
                  external_root: Path | None = None,
                  now: datetime | None = None, keep_daily: int = 30) -> Path:
    """Crea snapshot SQLite coherente y empaqueta documentos e imágenes."""
    if kind not in {"manual", "daily", "pre_operation"}:
        raise ValueError("Tipo de backup no válido")
    ensure_data_directories(paths)
    if not paths.database.is_file():
        raise FileNotFoundError("No existe la base de datos")
    moment = now or datetime.now(timezone.utc)
    stamp = moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = paths.backups / f"{kind}-{stamp}-{uuid4().hex[:8]}.zip"
    temporary_archive = paths.backups / f".{target.name}.tmp"
    try:
        with tempfile.TemporaryDirectory(prefix="centro-backup-", dir=paths.root) as temp_dir:
            snapshot = Path(temp_dir) / "centro.db"
            source = sqlite3.connect(paths.database)
            destination = sqlite3.connect(snapshot)
            try:
                source.backup(destination)
                check = destination.execute("PRAGMA integrity_check").fetchone()[0]
                if check != "ok":
                    raise ValueError("La base de datos no supera integrity_check")
            finally:
                destination.close()
                source.close()
            files: dict[str, str] = {}
            with zipfile.ZipFile(temporary_archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
                bundle.write(snapshot, "database/centro.db")
                files["database/centro.db"] = _sha256(snapshot)
                for label, root in (("documents", paths.documents), ("images", paths.images)):
                    if root.is_symlink():
                        raise ValueError(f"La carpeta {label} no puede ser un enlace simbólico")
                    if root.exists():
                        for file in sorted(root.rglob("*")):
                            if file.is_symlink():
                                raise ValueError(f"Se ha detectado un enlace simbólico en {label}")
                            if not file.is_file():
                                continue
                            name = f"{label}/{file.relative_to(root).as_posix()}"
                            if not _safe_archive_name(name):
                                raise ValueError("Ruta de archivo no segura")
                            bundle.write(file, name)
                            files[name] = _sha256(file)
                manifest = {
                    "format": 1, "kind": kind, "created_at": moment.astimezone(timezone.utc).isoformat(),
                    "files": files,
                }
                bundle.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        try:
            verify_backup(temporary_archive)
            os.replace(temporary_archive, target)
        except Exception:
            temporary_archive.unlink(missing_ok=True)
            raise
    
    except Exception:
        temporary_archive.unlink(missing_ok=True)
        raise
    if external_root is not None:
        external_temporary = external_root / f".{target.name}.tmp"
        try:
            external_root.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, external_temporary)
            verify_backup(external_temporary, work_root=paths.root)
            os.replace(external_temporary, external_root / target.name)
        except Exception:
            # La copia interna ya está verificada: un fallo en el USB no debe
            # invalidarla ni dejar un archivo externo parcial.
            external_temporary.unlink(missing_ok=True)
            _mark_pending(paths, target)
    else:
        _mark_pending(paths, target)
    if kind == "daily":
        prune_daily_backups(paths, keep_daily=keep_daily)
    return target


def prune_daily_backups(paths: DataPaths, *, keep_daily: int = 30) -> None:
    """Keep the newest daily backups and every copy awaiting external sync."""
    if keep_daily < 1:
        raise ValueError("Debe conservarse al menos una copia diaria")
    pending_file = paths.backups / "external-pending.json"
    try:
        entries = json.loads(pending_file.read_text(encoding="utf-8"))
        if not isinstance(entries, list) or any(
            not isinstance(name, str) or not _safe_archive_name(name)
            or "/" in name or not name.endswith(".zip") for name in entries
        ):
            return
    except (OSError, ValueError):
        # Without a reliable queue, never assume that an archive was synced.
        return
    pending = set(entries)
    daily = sorted(paths.backups.glob("daily-*.zip"),
                   key=lambda item: (item.stat().st_mtime, item.name), reverse=True)
    for old in daily[keep_daily:]:
        if old.name not in pending:
            old.unlink(missing_ok=True)


def ensure_daily_backup(paths: DataPaths, *, now: datetime | None = None) -> Path | None:
    """Make at most one valid daily snapshot per UTC day under the instance lock."""
    if restoration_pending(paths):
        return None
    moment = now or datetime.now(timezone.utc)
    stamp = moment.astimezone(timezone.utc).strftime("%Y%m%d")
    for archive in paths.backups.glob(f"daily-{stamp}T*.zip"):
        try:
            manifest = verify_backup(archive)
            if manifest.get("kind") == "daily":
                return None
        except (OSError, ValueError, sqlite3.Error, zipfile.BadZipFile, RuntimeError, EOFError):
            # Preserve damaged copies for diagnosis and create a valid replacement.
            continue
    return create_backup(paths, kind="daily", now=moment)


def _write_pending(paths: DataPaths, entries: list[str]) -> None:
    """Guarda la cola de sincronización sin riesgo de truncarla al interrumpirse."""
    pending = paths.backups / "external-pending.json"
    temporary = paths.backups / f".{pending.name}.{uuid4().hex}.tmp"
    try:
        temporary.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, pending)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _mark_pending(paths: DataPaths, archive: Path) -> None:
    pending = paths.backups / "external-pending.json"
    entries = []
    if pending.exists():
        try:
            loaded = json.loads(pending.read_text(encoding="utf-8"))
            if not isinstance(loaded, list) or any(
                not isinstance(name, str) or not _safe_archive_name(name)
                or "/" in name or not name.endswith(".zip") for name in loaded
            ):
                raise ValueError("La cola de copias pendientes no es válida")
            entries = loaded
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("No se pudo leer la cola de copias pendientes") from exc
    if archive.name not in entries:
        entries.append(archive.name)
    _write_pending(paths, entries)


def sync_pending_backups(paths: DataPaths, external_root: Path) -> list[Path]:
    """Copia al USB las copias pendientes y verifica cada destino."""
    pending = paths.backups / "external-pending.json"
    if not pending.exists():
        return []
    entries = json.loads(pending.read_text(encoding="utf-8"))
    if not isinstance(entries, list) or any(
        not isinstance(name, str) or Path(name).name != name or not name.endswith(".zip")
        for name in entries
    ):
        raise ValueError("La cola de copias pendientes no es válida")
    external_root.mkdir(parents=True, exist_ok=True)
    completed = []
    remaining = []
    for name in entries:
        if Path(name).name != name:
            raise ValueError("Nombre de backup pendiente no válido")
        source = paths.backups / name
        if not source.is_file():
            remaining.append(name)
            continue
        target = external_root / name
        temporary = external_root / f".{name}.tmp"
        try:
            shutil.copy2(source, temporary)
            verify_backup(temporary, work_root=paths.root)
            os.replace(temporary, target)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        completed.append(target)
    _write_pending(paths, remaining)
    return completed



def restoration_pending(paths: DataPaths) -> bool:
    return (paths.root / ".restore-pending.json").exists()


def _mark_restore_pending(paths: DataPaths, backup: Path) -> None:
    marker = paths.root / ".restore-pending.json"
    if marker.exists():
        raise RuntimeError("Existe una restauración pendiente de recuperación")
    temporary = marker.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump({"backup": backup.name}, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, marker)


def _clear_restore_pending(paths: DataPaths) -> None:
    (paths.root / ".restore-pending.json").unlink(missing_ok=True)


def recover_interrupted_restore(paths: DataPaths) -> bool:
    """Roll back to the verified pre-operation snapshot before opening SQLite.

    Keep the marker until all replacements succeed. Repeating recovery after
    another interruption is safe because the original ZIP is never modified.
    The caller must hold the application instance lock.
    """
    marker = paths.root / ".restore-pending.json"
    if not marker.exists():
        return False
    payload = json.loads(marker.read_text(encoding="utf-8"))
    name = payload.get("backup") if isinstance(payload, dict) else None
    if (not isinstance(name, str) or not name.startswith("pre_operation-")
            or not name.endswith(".zip") or Path(name).name != name
            or not _safe_archive_name(name)):
        raise ValueError("Registro de recuperación no válido")
    archive = paths.backups / name
    verify_backup(archive)
    with tempfile.TemporaryDirectory(prefix="centro-recovery-", dir=paths.root) as temp:
        stage = Path(temp)
        with zipfile.ZipFile(archive) as bundle:
            for info in bundle.infolist():
                target = stage.joinpath(*PurePosixPath(info.filename).parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(info) as source, target.open("wb") as destination:
                    shutil.copyfileobj(source, destination)
        for label, live in (("documents", paths.documents), ("images", paths.images)):
            prepared = stage / label
            prepared.mkdir(exist_ok=True)
            if live.exists():
                os.replace(live, stage / ("discard-" + label))
            os.replace(prepared, live)
        os.replace(stage / "database" / "centro.db", paths.database)
    _clear_restore_pending(paths)
    return True


def restore_backup(paths: DataPaths, archive: Path) -> Path:
    """Restaura un conjunto completo tras validar y conservar el estado actual.

    Conserva los registros de auditoría actuales que no existan en la copia.
    Rechaza copias cuyo esquema no sea compatible con la base instalada.
    """
    if restoration_pending(paths):
        raise RuntimeError("Existe una restauración pendiente de recuperación")
    manifest = verify_backup(archive, work_root=paths.root)
    ensure_data_directories(paths)
    # La copia previa es obligatoria y queda verificada antes de tocar nada.
    pre_restore = create_backup(paths, kind="pre_operation")
    with tempfile.TemporaryDirectory(prefix="centro-restore-", dir=paths.root) as temp_dir:
        stage = Path(temp_dir)
        with zipfile.ZipFile(archive, "r") as bundle:
            for info in bundle.infolist():
                if not _safe_archive_name(info.filename):
                    raise ValueError("El archivo contiene rutas no seguras")
                if info.is_dir():
                    continue
                target = stage.joinpath(*PurePosixPath(info.filename).parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(info) as source, target.open("wb") as destination:
                    shutil.copyfileobj(source, destination)

        staged_db = stage / "database" / "centro.db"
        if not staged_db.is_file():
            raise ValueError("La copia no contiene la base de datos")
        # Migrate only the extracted copy, with no SQLite handles held open.
        def schema_revision(database: Path) -> str:
            with closing(sqlite3.connect(database)) as connection:
                try:
                    rows = connection.execute("SELECT version_num FROM alembic_version").fetchall()
                except sqlite3.Error as exc:
                    raise ValueError("No se puede verificar la versión de esquema") from exc
                if len(rows) != 1 or not isinstance(rows[0][0], str) or not rows[0][0]:
                    raise ValueError("No se puede verificar la versión de esquema")
                return rows[0][0]

        source_version = schema_revision(staged_db)
        target_version = schema_revision(paths.database)
        if source_version != target_version:
            from gestion_centro.persistence.migrations import upgrade_restored_database
            upgrade_restored_database(staged_db, source_version, target_version)

        with closing(sqlite3.connect(staged_db)) as restored, closing(sqlite3.connect(paths.database)) as current:
            restored_check = restored.execute("PRAGMA integrity_check").fetchone()[0]
            if restored_check != "ok":
                raise ValueError("La base restaurada no supera integrity_check")
            current_tables = {r[0] for r in current.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            restored_tables = {r[0] for r in restored.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "alembic_version" not in current_tables or "alembic_version" not in restored_tables:
                raise ValueError("No se puede verificar la versión del esquema")
            current_version = current.execute("SELECT version_num FROM alembic_version").fetchone()
            restored_version = restored.execute("SELECT version_num FROM alembic_version").fetchone()
            if not current_version or not restored_version or current_version[0] != restored_version[0]:
                raise ValueError("La copia tiene una versión de esquema distinta. Restauración cancelada.")
            if "access_audit" not in current_tables or "access_audit" not in restored_tables:
                raise ValueError("No se puede garantizar la conservación de auditoría")
            current_cols = {r[1] for r in current.execute("PRAGMA table_info(access_audit)")}
            restored_cols = {r[1] for r in restored.execute("PRAGMA table_info(access_audit)")}
            required = {"id", "account_id", "username_snapshot", "event", "occurred_at", "details"}
            if not required.issubset(current_cols) or not required.issubset(restored_cols):
                raise ValueError("La estructura de auditoría no es compatible")
            # Las referencias de cuenta inexistentes se convierten en NULL,
            # conservando usuario, evento, fecha y detalle originales.
            restored.execute("ATTACH DATABASE ? AS current_db", (str(paths.database),))
            restored.execute(
                """INSERT OR IGNORE INTO access_audit
                (id, account_id, username_snapshot, event, occurred_at, details)
                SELECT a.id,
                    CASE WHEN a.account_id IS NOT NULL AND EXISTS
                        (SELECT 1 FROM user_accounts u WHERE u.id=a.account_id)
                    THEN a.account_id ELSE NULL END,
                    a.username_snapshot, a.event, a.occurred_at, a.details
                FROM current_db.access_audit a"""
            )
            restored.commit()
            foreign_errors = restored.execute("PRAGMA foreign_key_check").fetchall()
            if foreign_errors:
                raise ValueError("La base restaurada contiene relaciones inválidas")
            restored.execute("DETACH DATABASE current_db")

        # Prepara directorios completos antes de sustituirlos.
        staged_docs = stage / "documents"
        staged_images = stage / "images"
        staged_docs.mkdir(exist_ok=True)
        staged_images.mkdir(exist_ok=True)
        backup_hold = stage / "previous"
        backup_hold.mkdir()
        operations = [
            (paths.documents, backup_hold / "documents", staged_docs),
            (paths.images, backup_hold / "images", staged_images),
        ]
        _mark_restore_pending(paths, pre_restore)
        moved = []
        installed = []
        try:
            for live, old, new in operations:
                if live.exists():
                    os.replace(live, old)
                    moved.append((live, old))
                os.replace(new, live)
                installed.append(live)
            staged_live_db = stage / "database" / "restore.db"
            os.replace(staged_db, staged_live_db)
            os.replace(staged_live_db, paths.database)
        except Exception as original_error:
            rollback_errors = []
            for live in reversed(installed):
                try:
                    if live.is_dir():
                        shutil.rmtree(live)
                    elif live.exists():
                        live.unlink()
                except OSError as rollback_error:
                    rollback_errors.append(f"{live}: {rollback_error}")
            for live, old in reversed(moved):
                try:
                    if old.exists():
                        os.replace(old, live)
                except OSError as rollback_error:
                    rollback_errors.append(f"{live}: {rollback_error}")
            if rollback_errors:
                raise RuntimeError(
                    "Falló la restauración y también parte de la reversión. "
                    "No vuelvas a iniciar la aplicación; conserva la copia previa "
                    f"{pre_restore.name} y solicita recuperación técnica. "
                    + "; ".join(rollback_errors)
                ) from original_error
            _clear_restore_pending(paths)
            raise
        _clear_restore_pending(paths)
    return pre_restore

def cleanup_backup_workdirs(paths: DataPaths) -> None:
    """Remove abandoned scratch directories after successful startup recovery."""
    if restoration_pending(paths):
        return
    for root in (paths.root, paths.backups):
        for prefix in ("centro-backup-", "centro-verify-", "centro-recovery-", "centro-restore-"):
            for folder in root.glob(prefix + "*"):
                if folder.is_dir() and not folder.is_symlink():
                    shutil.rmtree(folder)
