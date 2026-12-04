"""Diagnóstico técnico local sin extraer ni mostrar contenido personal."""
from __future__ import annotations

import hashlib
from contextlib import closing
import shutil
import sqlite3
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

from gestion_centro.persistence.backups import verify_backup



def check_document_inventory(paths) -> dict:
    """Return counts only; never export filenames or personal contents."""
    counts = dict(registered=0, missing=0, damaged=0, unsafe=0, unreadable=0,
                  orphaned=0, duplicate=0)
    root = paths.documents.resolve()
    referenced = set()
    with closing(sqlite3.connect(paths.database.as_uri() + "?mode=ro", uri=True)) as connection:
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='personal_documents'"
        ).fetchone():
            return {"available": False, **counts}
        rows = connection.execute("SELECT relative_path, size_bytes, sha256 FROM personal_documents")
        for relative, expected_size, expected_hash in rows:
            counts["registered"] += 1
            if not isinstance(relative, str) or not relative:
                counts["unsafe"] += 1
                continue
            candidate = Path(relative)
            windows = PureWindowsPath(relative)
            if (candidate.is_absolute() or windows.drive or windows.root
                    or ".." in windows.parts or ".." in candidate.parts
                    or paths.documents.is_symlink()):
                counts["unsafe"] += 1
                continue
            try:
                raw = paths.root / candidate
                target = raw.resolve()
                if root not in target.parents or any(
                    part.is_symlink() for part in (raw, *raw.parents)
                    if part != paths.root and paths.root in part.parents
                ):
                    counts["unsafe"] += 1
                    continue
                if target in referenced:
                    counts["duplicate"] += 1
                referenced.add(target)
                if not target.is_file():
                    counts["missing"] += 1
                    continue
                with target.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if target.stat().st_size != expected_size or digest != expected_hash:
                    counts["damaged"] += 1
            except (OSError, ValueError, RuntimeError):
                counts["unreadable"] += 1
    if paths.documents.is_dir() and not paths.documents.is_symlink():
        for item in paths.documents.rglob("*"):
            try:
                if item.is_symlink():
                    counts["unsafe"] += 1
                elif item.is_file() and item.resolve() not in referenced:
                    counts["orphaned"] += 1
            except (OSError, ValueError, RuntimeError):
                counts["unreadable"] += 1
    return {"available": True, **counts}


def run_diagnostics(paths) -> dict:
    checks: list[dict[str, str]] = []
    for label, folder in (
        ("Raíz portable", paths.root), ("Base de datos", paths.database.parent),
        ("Documentos", paths.documents), ("Imágenes", paths.images),
        ("Copias", paths.backups), ("Registros", paths.logs),
    ):
        checks.append({
            "name": label,
            "status": "OK" if folder.exists() and folder.is_dir() else "ERROR",
            "detail": "Carpeta disponible" if folder.exists() and folder.is_dir() else "Carpeta ausente",
        })

    if paths.database.is_file():
        try:
            with closing(sqlite3.connect(paths.database.as_uri() + '?mode=ro', uri=True)) as connection:
                integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
                foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
            checks.append({
                "name": "Integridad SQLite",
                "status": "OK" if integrity == "ok" and not foreign_keys else "ERROR",
                "detail": "Integridad correcta y sin relaciones huérfanas" if integrity == "ok" and not foreign_keys
                          else f"Integridad incorrecta; relaciones con errores={len(foreign_keys)}",
            })
        except sqlite3.Error as exc:
            checks.append({"name": "Integridad SQLite", "status": "ERROR", "detail": "No se pudo comprobar la base de datos"})
    else:
        checks.append({"name": "Integridad SQLite", "status": "ERROR", "detail": "Base de datos ausente"})

    try:
        inventory = check_document_inventory(paths)
    except (sqlite3.Error, OSError, ValueError):
        inventory = {"available": False}
    if inventory["available"]:
        errors = sum(inventory[key] for key in ("missing", "damaged", "unsafe", "unreadable", "duplicate"))
        checks.append({
            "name": "Integridad documental",
            "status": "ERROR" if errors else ("AVISO" if inventory["orphaned"] else "OK"),
            "detail": (
                f'{inventory["registered"]} registrados; {inventory["missing"]} ausentes; '
                f'{inventory["damaged"]} dañados; {inventory["unsafe"]} rutas inseguras; '
                f'{inventory["unreadable"]} ilegibles; {inventory["duplicate"]} duplicados; '
                f'{inventory["orphaned"]} sin registro'
            ),
        })
    else:
        checks.append({"name": "Integridad documental", "status": "AVISO",
                       "detail": "Inventario documental no disponible"})
    archives = sorted(paths.backups.glob("*.zip"), key=lambda item: item.stat().st_mtime, reverse=True)
    valid = 0
    invalid = 0
    for archive in archives:
        try:
            verify_backup(archive)
            valid += 1
        except (OSError, ValueError, KeyError, sqlite3.Error, zipfile.BadZipFile, RuntimeError, EOFError, zlib.error):
            invalid += 1
    checks.append({
        "name": "Copias verificables",
        "status": "OK" if archives and invalid == 0 else ("AVISO" if invalid or not archives else "OK"),
        "detail": f"{valid} válidas; {invalid} no válidas; {len(archives)} en total",
    })

    pending_file = paths.backups / "external-pending.json"
    pending = 0
    if pending_file.exists():
        try:
            import json
            entries = json.loads(pending_file.read_text(encoding="utf-8"))
            if not isinstance(entries, list) or any(
                not isinstance(name, str) or Path(name).name != name or not name.endswith(".zip")
                for name in entries
            ):
                pending = -1
            else:
                pending = len(entries)
        except (OSError, ValueError):
            pending = -1
    checks.append({
        "name": "Copia externa pendiente",
        "status": "AVISO" if pending else "OK",
        "detail": "No hay copias pendientes" if pending == 0 else
                  ("No se pudo leer la cola de copias" if pending < 0 else f"{pending} copias pendientes de USB"),
    })

    usage = shutil.disk_usage(paths.root)
    total_files = 0
    total_bytes = 0
    largest_bytes = 0
    for root in (paths.documents, paths.images):
        if root.exists() and not root.is_symlink():
            for item in root.rglob("*"):
                if item.is_symlink():
                    continue
                if item.is_file():
                    try:
                        size = item.stat().st_size
                    except OSError:
                        continue
                    total_files += 1
                    total_bytes += size
                    largest_bytes = max(largest_bytes, size)
    return {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "checks": checks,
        "document_inventory": inventory,
        "disk_total_bytes": usage.total,
        "disk_free_bytes": usage.free,
        "document_file_count": total_files,
        "document_bytes": total_bytes,
        "largest_attachment_bytes": largest_bytes,
        "backup_count": len(archives),
        "valid_backup_count": valid,
        "invalid_backup_count": invalid,
        "pending_external_count": pending,
    }
