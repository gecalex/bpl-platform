"""Файлы: whitelist, антивирус, лимиты, EXIF-очистка копий, версии."""
from __future__ import annotations

import io
import zipfile

import pytest
from PIL import Image

from app.config import get_settings
from app.db import SessionLocal
from app.models import Finding, FindingFile, Listing, User
from app.services.files import (
    FileValidationError,
    make_transmitted_copy,
    strip_image_metadata,
    validate_and_store,
)


def _jpeg_with_exif() -> bytes:
    img = Image.new("RGB", (64, 48), (180, 60, 40))
    exif = Image.Exif()
    exif[0x010F] = "SecretCameraMake"   # Make
    exif[0x0110] = "SecretModel"        # Model
    exif[0x010E] = "SecretDescription"  # ImageDescription
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif)
    return buf.getvalue()


def test_validate_rejects_forbidden_and_bad_files(tmp_path):
    with pytest.raises(FileValidationError):
        validate_and_store(b"hello", "virus.exe", "application/octet-stream", subdir="t")
    with pytest.raises(FileValidationError):
        validate_and_store(b"PK\x03\x04", "archive.zip", "application/zip", subdir="t")
    with pytest.raises(FileValidationError):
        validate_and_store(b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*",
                           "eicar.txt", "text/plain", subdir="t")
    with pytest.raises(FileValidationError):
        validate_and_store(b"%PDF-1.4\n/JavaScript alert(1)", "bad.pdf", "application/pdf", subdir="t")
    with pytest.raises(FileValidationError):
        validate_and_store(b"", "empty.jpg", "image/jpeg", subdir="t")
    with pytest.raises(FileValidationError):
        validate_and_store(b"not an image", "photo.jpg", "image/jpeg", subdir="t", images_only=True)


def test_validate_docx_macro_rejected():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", "<w:document/>")
        zf.writestr("word/vbaProject.bin", "macro")
    with pytest.raises(FileValidationError):
        validate_and_store(buf.getvalue(), "doc.docx",
                           "application/vnd.openxmlformats-officedocument.wordprocessingml.document", subdir="t")


def test_validate_size_limit(monkeypatch):
    from app.services import files as files_mod
    monkeypatch.setattr(files_mod.get_settings(), "max_file_size", 10)
    with pytest.raises(FileValidationError) as exc:
        validate_and_store(b"x" * 11, "doc.pdf", "application/pdf", subdir="t")
    assert "размер" in str(exc.value).lower()


def test_store_ok_and_limits():
    data = _jpeg_with_exif()
    res = validate_and_store(data, "photo.JPG", "image/jpeg", subdir="findings/test", images_only=True)
    assert res["stored_path"].startswith("findings/test/")
    assert res["content_type"] == "image/jpeg"
    assert res["size_bytes"] == len(data)
    assert (get_settings().uploads_dir / res["stored_path"]).exists()
    # PDF без активного содержимого принимается
    pdf = validate_and_store(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n", "act.pdf", "application/pdf",
                             subdir="findings/test")
    assert pdf["content_type"] == "application/pdf"


def test_exif_stripped_on_copy_and_source_unchanged():
    orig = _jpeg_with_exif()
    with Image.open(io.BytesIO(orig)) as img:
        assert img.getexif().get(0x010F) == "SecretCameraMake"
    clean, mime, ext, processing = strip_image_metadata(orig, "photo.jpg", "image/jpeg")
    assert processing == "exif_stripped" and ext == ".jpg"
    with Image.open(io.BytesIO(clean)) as img:
        exif = img.getexif()
        assert len(exif) == 0, dict(exif)
        assert img.size == (64, 48)
    assert clean != orig


def test_make_transmitted_copy_creates_new_file_and_keeps_original():
    orig = _jpeg_with_exif()
    stored = validate_and_store(orig, "photo.jpg", "image/jpeg", subdir="findings/test", images_only=True)
    admin = None
    with SessionLocal() as db:
        from tests.helpers import make_admin
        admin = make_admin("+79995550010")
        u = db.get(User, admin.id)
        # минимальные связанные сущности для FindingFile: finding_id допускает NULL
        src = FindingFile(finding_id=None, message_id=None, uploaded_by_id=u.id, kind="photo",
                          original_filename="photo.jpg", stored_path=stored["stored_path"],
                          content_type="image/jpeg", size_bytes=stored["size_bytes"],
                          sha256=stored["sha256"], version_group="g1", version=1)
        db.add(src)
        db.flush()
        copy_row = make_transmitted_copy(db, src, uploader=u, message_id=None, finding_id=None)
        db.commit()
        assert copy_row.id != src.id
        assert copy_row.is_copy is True and copy_row.source_file_id == src.id
        assert copy_row.stored_path != src.stored_path
        assert copy_row.processing == "exif_stripped"
        # исходник не изменился
        src_path = get_settings().uploads_dir / src.stored_path
        assert src_path.read_bytes() == orig
        # у копии нет EXIF
        with Image.open(get_settings().uploads_dir / copy_row.stored_path) as img:
            assert len(img.getexif()) == 0
        # sha256 отличается (метаданные удалены)
        assert copy_row.sha256 != src.sha256
