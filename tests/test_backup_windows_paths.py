"""Portable Windows path validation, independent of the host OS."""
import zipfile

import pytest

from gestion_centro.persistence.backups import _safe_archive_name, verify_backup


@pytest.mark.parametrize("name", [
    "documents/CON.pdf", "documents/aux", "documents/NUL .txt",
    "images/COM1.png", "images/LPT².png", "documents/CONIN$",
    "documents/file.pdf.", "documents/folder /file.pdf",
    "documents/file?.pdf", "documents/file*.pdf", "documents/a|b.pdf",
    'documents/a"b.pdf', "documents/a<b.pdf", "documents/a>b.pdf",
    "documents/a\x01.pdf", "documents/" + "a" * 256,
])
def test_reject_nonportable_names(name):
    assert not _safe_archive_name(name)


@pytest.mark.parametrize("name", [
    "documents/expediente 01/Informe médico.pdf",
    "images/niño.png", "documents/CONVOCATORIA.pdf",
    "documents/COM10.pdf", "database/centro.db",
])
def test_accept_portable_names(name):
    assert _safe_archive_name(name)


@pytest.mark.parametrize("names", [
    ("documents/Informe.pdf", "documents/informe.pdf"),
    ("documents/Carpeta/a.pdf", "documents/carpeta/b.pdf"),
    ("documents/archivo", "documents/archivo/a.pdf"),
    ("documents/archivo/a.pdf", "documents/ARCHIVO"),
])
def test_verify_rejects_collisions_before_manifest(tmp_path, names):
    archive = tmp_path / "ambiguous.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        for name in names:
            bundle.writestr(name, b"synthetic fixture")
    with pytest.raises(ValueError, match="rutas duplicadas o incompatibles"):
        verify_backup(archive)


def test_verify_rejects_reserved_name_before_manifest(tmp_path):
    archive = tmp_path / "reserved.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("documents/AUX.pdf", b"synthetic fixture")
    with pytest.raises(ValueError, match="rutas no seguras"):
        verify_backup(archive)
