"""Файлы: валидация, антивирусный хук, безопасное хранение, версии, EXIF-очистка."""
from __future__ import annotations

import hashlib
import io
import mimetypes
import os
import shlex
import shutil
import subprocess
import tempfile
import uuid
import zipfile
from datetime import datetime
from pathlib import Path

from PIL import ExifTags, Image, ImageOps
from sqlalchemy.orm import Session

from app.config import get_settings
from app.constants import ALLOWED_DOC_EXT, ALLOWED_FILE_EXT, ALLOWED_FILE_MIME, ALLOWED_IMAGE_EXT, FORBIDDEN_EXT
from app.models import FindingFile, User
from app.services.redaction import DocumentMaskingError, mask_docx_contacts, mask_pdf_contacts
from app.timeutil import now_utc

EICAR = b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE"


class FileValidationError(ValueError):
    pass


def file_ext(filename: str | None) -> str:
    return Path(filename or "").suffix.lower()


def _guess_mime(filename: str) -> str:
    return mimetypes.guess_type(filename or "")[0] or "application/octet-stream"


def _normalize_mime(content_type: str | None, filename: str) -> str:
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct in {"image/jpg", "image/pjpeg"}:
        ct = "image/jpeg"
    if not ct or ct == "application/octet-stream":
        ct = _guess_mime(filename)
    return ct


def scan_bytes(data: bytes, filename: str) -> tuple[bool, str]:
    """Базовая антивирусная проверка + сменный внешний хук (BPL_AV_SCAN_CMD)."""
    ext = file_ext(filename)
    if EICAR in data:
        return False, "Обнаружен тестовый антивирусный файл (EICAR)"
    if data[:2] == b"MZ" or data[:4] == b"\x7fELF" or data[:4] in (b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe"):
        return False, "Исполняемый файл запрещён"
    if ext == ".pdf":
        low = data.lower()
        if b"/javascript" in low or b"/launch" in low or b"/embeddedfile" in low:
            return False, "PDF содержит активное/встроенное содержимое и отклонён"
    if ext == ".docx":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = [n.lower() for n in zf.namelist()]
                if any("vbaproject.bin" in n or "embeddings/" in n for n in names):
                    return False, "DOCX содержит макросы или встроенные объекты и отклонён"
        except zipfile.BadZipFile:
            return False, "DOCX повреждён или не является документом"
    external = os.getenv("BPL_AV_SCAN_CMD", "").strip()
    if external:
        with tempfile.NamedTemporaryFile(delete=False, suffix=ext or ".bin") as tmp:
            tmp.write(data)
            tmp_path = tmp.name
        try:
            argv = shlex.split(external) + [tmp_path]
            res = subprocess.run(argv, capture_output=True, timeout=60)
            if res.returncode != 0:
                return False, "Файл не прошёл антивирусную проверку"
        except (OSError, subprocess.SubprocessError):
            return False, "Антивирусная проверка недоступна"
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return True, ""


def validate_and_store(
    data: bytes,
    filename: str,
    content_type: str | None,
    *,
    subdir: str,
    images_only: bool = False,
    max_size: int | None = None,
) -> dict:
    settings = get_settings()
    ext = file_ext(filename)
    if not data:
        raise FileValidationError("Пустой файл")
    if ext in FORBIDDEN_EXT:
        raise FileValidationError("Этот тип файла запрещён")
    allowed = ALLOWED_IMAGE_EXT if images_only else ALLOWED_FILE_EXT
    if ext not in allowed:
        raise FileValidationError(
            "Недопустимый тип файла. Разрешены: " + ", ".join(sorted(e.lstrip('.') for e in allowed))
        )
    limit = max_size or settings.max_file_size
    if len(data) > limit:
        raise FileValidationError(f"Файл больше допустимого размера ({limit // (1024 * 1024)} МБ)")
    mime = _normalize_mime(content_type, filename)
    if mime not in ALLOWED_FILE_MIME and not (images_only and mime.startswith("image/")):
        raise FileValidationError("Недопустимый MIME-тип файла")
    if ext in {".jpg", ".jpeg", ".png", ".webp"}:
        try:
            with Image.open(io.BytesIO(data)) as img:
                img.verify()
        except Exception:
            raise FileValidationError("Файл не является корректным изображением") from None
    ok, reason = scan_bytes(data, filename)
    if not ok:
        raise FileValidationError(reason)
    target_dir = settings.uploads_dir / subdir
    target_dir.mkdir(parents=True, exist_ok=True)
    name = f"{uuid.uuid4().hex}{ext}"
    target = target_dir / name
    target.write_bytes(data)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    rel = target.relative_to(settings.uploads_dir).as_posix()
    return {
        "original_filename": Path(filename or "file").name[:255],
        "stored_path": rel,
        "content_type": mime,
        "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def uploads_path(rel: str) -> Path:
    return get_settings().uploads_dir / rel


def strip_image_metadata(data: bytes, filename: str, content_type: str | None) -> tuple[bytes, str, str, str]:
    """Вернуть (bytes, content_type, ext, processing) для передаваемой копии.

    Изображения: очистка EXIF. PDF/DOCX: маскировка контактов и метаданных
    документа (processing = ``masked_copy``). Если PDF/DOCX нельзя безопасно
    замаскировать, поднимается :class:`FileValidationError` — копия не создаётся.
    """
    ext = file_ext(filename)
    mime = _normalize_mime(content_type, filename)
    if ext == ".pdf":
        try:
            masked = mask_pdf_contacts(data)
        except DocumentMaskingError as exc:
            raise FileValidationError(str(exc)) from None
        return masked, mime, ext, "masked_copy"
    if ext == ".docx":
        try:
            masked = mask_docx_contacts(data)
        except DocumentMaskingError as exc:
            raise FileValidationError(str(exc)) from None
        return masked, mime, ext, "masked_copy"
    if ext in {".jpg", ".jpeg", ".png", ".webp"}:
        try:
            with Image.open(io.BytesIO(data)) as img:
                img = ImageOps.exif_transpose(img)
                fmt = {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "webp": "WEBP"}[ext.lstrip(".")]
                if fmt == "JPEG":
                    if img.mode not in ("RGB", "L"):
                        img = img.convert("RGB")
                    buf = io.BytesIO()
                    img.save(buf, format="JPEG", quality=90, optimize=True)
                elif fmt == "PNG":
                    buf = io.BytesIO()
                    img.save(buf, format="PNG", optimize=True)
                else:
                    buf = io.BytesIO()
                    if img.mode not in ("RGB", "RGBA"):
                        img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
                    img.save(buf, format="WEBP", quality=90)
                return buf.getvalue(), mime, ext, "exif_stripped"
        except Exception:
            # HEIC/битые файлы: передаём копию как есть, помечаем для ручной проверки.
            return data, mime, ext, "manual_review"
    return data, mime, ext, "copy"


def make_transmitted_copy(
    db: Session,
    source: FindingFile,
    *,
    uploader: User,
    message_id: int | None = None,
    finding_id: int | None = None,
) -> FindingFile:
    """Создать новую копию файла с удалёнными метаданными и скрытыми контактами.

    Изображения проходят EXIF-очистку, PDF/DOCX — маскировку контактов и чистку
    метаданных документа (``processing = "masked_copy"``). Исходник не меняется.
    """
    settings = get_settings()
    src_path = uploads_path(source.stored_path)
    data = src_path.read_bytes()
    clean, mime, ext, processing = strip_image_metadata(data, source.original_filename, source.content_type)
    subdir = f"transmitted/{datetime.utcnow().strftime('%Y/%m')}"
    target_dir = settings.uploads_dir / subdir
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{uuid.uuid4().hex}{ext}"
    target.write_bytes(clean)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    rel = target.relative_to(settings.uploads_dir).as_posix()
    row = FindingFile(
        finding_id=finding_id if finding_id is not None else source.finding_id,
        message_id=message_id,
        uploaded_by_id=uploader.id,
        kind=source.kind,
        original_filename=source.original_filename,
        stored_path=rel,
        content_type=mime,
        size_bytes=len(clean),
        sha256=hashlib.sha256(clean).hexdigest(),
        version_group=source.version_group,
        version=source.version,
        is_copy=True,
        source_file_id=source.id,
        processing=processing,
    )
    db.add(row)
    db.flush()
    return row


def copy_file_row(
    db: Session,
    source: FindingFile,
    *,
    uploader: User,
    message_id: int | None = None,
    processing_label: str = "copy",
) -> FindingFile:
    """Простое копирование файла в новое сообщение (например, для обратной передачи)."""
    settings = get_settings()
    data = uploads_path(source.stored_path).read_bytes()
    ext = file_ext(source.original_filename)
    subdir = f"transmitted/{datetime.utcnow().strftime('%Y/%m')}"
    target_dir = settings.uploads_dir / subdir
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{uuid.uuid4().hex}{ext}"
    target.write_bytes(data)
    rel = target.relative_to(settings.uploads_dir).as_posix()
    row = FindingFile(
        finding_id=source.finding_id,
        message_id=message_id,
        uploaded_by_id=uploader.id,
        kind=source.kind,
        original_filename=source.original_filename,
        stored_path=rel,
        content_type=source.content_type,
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        version_group=source.version_group,
        version=source.version,
        is_copy=True,
        source_file_id=source.id,
        processing=processing_label,
    )
    db.add(row)
    db.flush()
    return row


def next_version_info(db: Session, finding_id: int, base_file: FindingFile) -> tuple[str, int]:
    """Для новой версии: группа источника и следующий номер версии."""
    group = base_file.version_group or f"f{base_file.id}"
    last = (
        db.query(FindingFile)
        .filter(FindingFile.finding_id == finding_id, FindingFile.version_group == group,
                FindingFile.is_copy.is_(False))
        .order_by(FindingFile.version.desc())
        .first()
    )
    return group, (last.version if last else base_file.version) + 1


def copy_for_backup(src_dir: Path, dst_dir: Path) -> None:
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    shutil.copytree(src_dir, dst_dir)


def _gps_degrees(value, ref) -> float | None:
    """GPS-координата из EXIF (градусы/минуты/секунды + N/S/E/W) в десятичные градусы."""
    try:
        if value is None or ref is None:
            return None
        d, m, sec = (float(x) for x in value)
        deg = d + m / 60.0 + sec / 3600.0
        if isinstance(ref, bytes):
            ref = ref.decode("ascii", "ignore")
        if str(ref).upper() in ("S", "W"):
            deg = -deg
        return deg
    except Exception:
        return None


def extract_file_metadata(data: bytes, filename: str | None, content_type: str | None = None) -> list[dict]:
    """Метаданные исходного файла для администратора (п. 18 ТЗ: «метаданные файлов»).

    Возвращает список ``{"label": ..., "value": ...}``: EXIF фото, свойства PDF/DOCX.
    Ошибки чтения не ломают страницу — просто пустой список.
    """
    ext = file_ext(filename)
    out: list[dict] = []

    def add(label: str, value) -> None:
        text = str(value).strip()
        if text:
            out.append({"label": label, "value": text})

    try:
        if ext in {".jpg", ".jpeg", ".png", ".webp"}:
            with Image.open(io.BytesIO(data)) as img:
                exif = img.getexif()
                tags = {ExifTags.TAGS.get(k, str(k)): v for k, v in exif.items()}
                for tag, label in (
                    ("Make", "Камера (Make)"),
                    ("Model", "Модель"),
                    ("Software", "ПО"),
                    ("Artist", "Автор (EXIF)"),
                    ("ImageDescription", "Описание (EXIF)"),
                    ("Orientation", "Ориентация"),
                ):
                    if tags.get(tag) not in (None, "", 0):
                        add(label, tags[tag])
                try:
                    exif_ifd = exif.get_ifd(0x8769) or {}
                except Exception:
                    exif_ifd = {}
                shot = exif_ifd.get(36867) or exif_ifd.get(36868) or tags.get("DateTime")
                if shot:
                    add("Дата съёмки", shot)
                try:
                    gps = exif.get_ifd(0x8825) or {}
                except Exception:
                    gps = {}
                lat = _gps_degrees(gps.get(2), gps.get(1)) if gps else None
                lon = _gps_degrees(gps.get(4), gps.get(3)) if gps else None
                if lat is not None and lon is not None:
                    add("GPS", f"{lat:.6f}, {lon:.6f}")
                info = getattr(img, "info", {}) or {}
                for key, label in (
                    ("Author", "Автор"),
                    ("Artist", "Автор"),
                    ("Comment", "Комментарий"),
                    ("Description", "Описание"),
                    ("Title", "Заголовок"),
                ):
                    raw = info.get(key)
                    if isinstance(raw, bytes):
                        raw = raw.decode("utf-8", "replace")
                    if raw and not any(x["label"] == label for x in out):
                        add(label, raw)
        elif ext == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(data))
            md = reader.metadata or {}
            for key, label in (
                ("/Author", "Автор"),
                ("/Creator", "Создатель"),
                ("/Producer", "Производитель"),
                ("/Title", "Заголовок"),
                ("/Subject", "Тема"),
                ("/CreationDate", "Создан"),
                ("/ModDate", "Изменён"),
            ):
                raw = md.get(key)
                if not raw:
                    continue
                text = str(raw)
                if key in ("/CreationDate", "/ModDate"):
                    text = text.lstrip("D:").replace("'", "")
                add(label, text)
        elif ext == ".docx":
            from docx import Document

            doc = Document(io.BytesIO(data))
            cp = doc.core_properties
            for attr, label in (
                ("author", "Автор"),
                ("last_modified_by", "Изменил"),
                ("created", "Создан"),
                ("modified", "Изменён"),
                ("title", "Заголовок"),
                ("subject", "Тема"),
                ("comments", "Комментарии"),
                ("keywords", "Ключевые слова"),
                ("category", "Категория"),
            ):
                value = getattr(cp, attr, None)
                if not value:
                    continue
                add(label, value.strftime("%Y-%m-%d %H:%M") if hasattr(value, "strftime") else value)
    except Exception:
        return out
    return out
