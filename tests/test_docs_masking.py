"""Маскировка контактов в передаваемых PDF/DOCX (дефект 2).

Проверяем, что ``make_transmitted_copy`` создаёт отдельную копию, в которой:
- контакты (телефон, email, ссылка, @username) заменены плейсхолдерами;
- метаданные документа (PDF /Info и XMP, DOCX docProps) вычищены;
- исходный файл и его sha256 не изменились;
- файлы без контактов тоже передаются (не падают), а EXIF-очистка JPEG цела.
"""
from __future__ import annotations

import hashlib
import io
import uuid
import zipfile
import zlib
from pathlib import Path

import pytest
from docx import Document
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    EncodedStreamObject,
    NameObject,
    NumberObject,
)

from app.config import get_settings
from app.db import SessionLocal
from app.models import FindingFile, User
from app.services.files import (
    FileValidationError,
    make_transmitted_copy,
    strip_image_metadata,
)
from app.services.redaction import _find_unicode_font, find_contacts
from tests.helpers import make_admin

PDF_MIME = "application/pdf"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

SECRET_PHONE = "+7 916 555-44-33"
SECRET_EMAIL = "agent.secret@example.com"
SECRET_USER = "@username"
SECRET_URL = "https://t.me/agent"
SECRET_TEXT = f"Agent contact {SECRET_PHONE} {SECRET_EMAIL} {SECRET_USER} {SECRET_URL}"

PLACEHOLDERS = ("[телефон скрыт]", "[email скрыт]", "[ссылка скрыта]", "[контакт скрыт]")
SECRETS = (SECRET_PHONE, SECRET_EMAIL, SECRET_USER, "t.me/agent")


# ---------------------------------------------------------------------------
# Генерация тестовых документов
# ---------------------------------------------------------------------------

def _build_pdf(
    content: bytes,
    *,
    compress: bool = False,
    metadata: dict[str, str] | None = None,
    xmp: bool = False,
) -> bytes:
    """Минимальный PDF с Helvetica и заданным content-stream."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=200)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    font_ref = writer._add_object(font)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
    })
    if compress:
        stream = EncodedStreamObject()
        stream._data = zlib.compress(content)
        stream[NameObject("/Filter")] = NameObject("/FlateDecode")
    else:
        stream = DecodedStreamObject()
        stream.set_data(content)
    page[NameObject("/Contents")] = writer._add_object(stream)
    if xmp:
        xmp_stream = DecodedStreamObject()
        xmp_stream.set_data(
            b"<x:xmpmeta xmlns:x='adobe:ns:meta/'><x:creator>XmpSecretAuthor</x:creator></x:xmpmeta>"
        )
        writer._root_object[NameObject("/Metadata")] = writer._add_object(xmp_stream)
    if metadata:
        writer.add_metadata(metadata)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _text_pdf(text: str, **kwargs) -> bytes:
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    content = f"BT /F1 12 Tf 50 700 Td ({escaped}) Tj ET".encode("latin-1")
    return _build_pdf(content, **kwargs)


def _xobject_pdf_with_contacts() -> bytes:
    """Контакты спрятаны в Form XObject: in-place их не видит, нужен fallback."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=200)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    font_ref = writer._add_object(font)
    form = DecodedStreamObject()
    form.set_data(
        f"BT /F1 12 Tf 20 20 Td (Form {SECRET_TEXT}) Tj ET".encode("latin-1")
    )
    form[NameObject("/Type")] = NameObject("/XObject")
    form[NameObject("/Subtype")] = NameObject("/Form")
    form[NameObject("/BBox")] = ArrayObject([
        NumberObject(0), NumberObject(0), NumberObject(300), NumberObject(200),
    ])
    form[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
    })
    form_ref = writer._add_object(form)
    content = DecodedStreamObject()
    content.set_data(b"/Fm Do")
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
        NameObject("/XObject"): DictionaryObject({NameObject("/Fm"): form_ref}),
    })
    page[NameObject("/Contents")] = writer._add_object(content)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _build_docx(*, contacts: bool = True, metadata: bool = True) -> bytes:
    """DOCX через python-docx: контакт разбит на run'ы, есть header/footer и метаданные."""
    doc = Document()
    paragraph = doc.add_paragraph()
    if contacts:
        for part in ("Agent ", "+7 916 ", "555-44-33", " ", "agent.secret@", "example.com",
                     " @username ", "https://t.me/agent"):
            paragraph.add_run(part)
    else:
        paragraph.add_run("Обычный текст без контактов.")
    doc.add_paragraph("Второй абзац: звоните 8 (916) 555-44-33 или пишите mail@example.org")
    if contacts:
        section = doc.sections[0]
        section.header.paragraphs[0].text = "Header: +7 916 555-44-33"
        section.footer.paragraphs[0].text = "Footer: agent.secret@example.com"
    if metadata:
        props = doc.core_properties
        props.author = "SecretAuthor"
        props.last_modified_by = "SecretEditor"
        props.title = "SecretTitle"
        props.subject = "SecretSubject"
        props.comments = "SecretComment"
        props.keywords = "secret"
        props.category = "secretcat"
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _minimal_docx_zip(text: str) -> bytes:
    """Копия образца contacts.docx: только три XML-части, без docProps."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '</Types>',
        )
        archive.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="word/document.xml"/></Relationships>',
        )
        archive.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>",
        )
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Инфраструктура: положить файл в uploads и сделать передаваемую копию
# ---------------------------------------------------------------------------

def _transmit(data: bytes, filename: str, content_type: str) -> dict:
    settings = get_settings()
    ext = Path(filename).suffix.lower()
    stored_path = f"findings/test-docs/{uuid.uuid4().hex}{ext}"
    target = settings.uploads_dir / stored_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    with SessionLocal() as db:
        admin = make_admin("+79990000101")
        user = db.get(User, admin.id)
        source = FindingFile(
            finding_id=None,
            message_id=None,
            uploaded_by_id=user.id,
            kind="document",
            original_filename=filename,
            stored_path=stored_path,
            content_type=content_type,
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            version_group="g-docs",
            version=1,
        )
        db.add(source)
        db.flush()
        copy_row = make_transmitted_copy(db, source, uploader=user, message_id=None, finding_id=None)
        db.commit()
        assert copy_row.id != source.id
        assert copy_row.is_copy is True and copy_row.source_file_id == source.id
        assert copy_row.stored_path != source.stored_path
        result = {
            "source_path": settings.uploads_dir / source.stored_path,
            "copy_path": settings.uploads_dir / copy_row.stored_path,
            "source_sha256": source.sha256,
            "copy_sha256": copy_row.sha256,
            "processing": copy_row.processing,
            "copy_id": copy_row.id,
            "source_id": source.id,
        }
    result["copy_bytes"] = result["copy_path"].read_bytes()
    result["source_bytes"] = result["source_path"].read_bytes()
    return result


def _pdf_text(data: bytes) -> str:
    reader = PdfReader(io.BytesIO(data))
    return "\n".join((page.extract_text() or "") for page in reader.pages)


def _docx_text(data: bytes) -> str:
    doc = Document(io.BytesIO(data))
    parts = [paragraph.text for paragraph in doc.paragraphs]
    for section in doc.sections:
        parts.extend(paragraph.text for paragraph in section.header.paragraphs)
        parts.extend(paragraph.text for paragraph in section.footer.paragraphs)
    return "\n".join(parts)


def _assert_masked_text(text: str, *, expect_all: bool = True) -> None:
    assert find_contacts(text) == [], f"В тексте остались контакты: {find_contacts(text)}"
    for secret in SECRETS:
        assert secret not in text, f"Секрет {secret!r} не замаскирован: {text!r}"
    placeholders = [placeholder for placeholder in PLACEHOLDERS if placeholder in text]
    assert placeholders, f"В тексте нет плейсхолдеров маскировки: {text!r}"
    if expect_all:
        assert placeholders == list(PLACEHOLDERS), f"Ожидались все плейсхолдеры: {text!r}"


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------

def test_pdf_copy_masks_contacts_and_keeps_source_untouched():
    original = _text_pdf(SECRET_TEXT)
    result = _transmit(original, "contacts.pdf", PDF_MIME)

    copy_bytes = result["copy_bytes"]
    assert copy_bytes != original
    assert result["copy_sha256"] != result["source_sha256"]
    assert result["source_bytes"] == original
    assert hashlib.sha256(result["source_bytes"]).hexdigest() == hashlib.sha256(original).hexdigest()
    assert result["processing"] == "masked_copy"
    assert result["processing"] != "copy"

    extracted = _pdf_text(copy_bytes)
    _assert_masked_text(extracted)
    assert "Agent contact" in extracted
    # Метаданные pypdf по умолчанию тоже не должны оставаться.
    assert PdfReader(io.BytesIO(copy_bytes)).metadata is None


@pytest.mark.parametrize("variant", ["flate", "hex", "split_tj", "tj_array"])
def test_pdf_compressed_and_split_contacts_are_masked(variant):
    if variant == "flate":
        original = _text_pdf(SECRET_TEXT, compress=True)
    elif variant == "hex":
        hex_text = SECRET_TEXT.encode("latin-1").hex()
        original = _build_pdf(f"BT /F1 12 Tf 50 700 Td <{hex_text}> Tj ET".encode("ascii"))
    elif variant == "split_tj":
        content = (
            b"BT /F1 12 Tf 50 700 Td (Agent contact +7 916 ) Tj "
            b"(555-44-33 agent.secret@example.com ) Tj (@username https://t.me/agent) Tj ET"
        )
        original = _build_pdf(content)
    else:
        content = (
            b"BT /F1 12 Tf 50 700 Td "
            b"[(Agent contact +7 916 ) -20 (555-44-33) -20 ( agent.secret@example.com ) "
            b"-20 (@username https://t.me/agent)] TJ ET"
        )
        original = _build_pdf(content)

    assert find_contacts(_pdf_text(original)), "Исходник должен содержать контакты"
    result = _transmit(original, f"contacts-{variant}.pdf", PDF_MIME)
    assert result["copy_bytes"] != original
    assert result["processing"] == "masked_copy"
    assert result["source_bytes"] == original
    extracted = _pdf_text(result["copy_bytes"])
    _assert_masked_text(extracted)


def test_pdf_without_contacts_is_transmitted_and_metadata_removed():
    original = _build_pdf(
        b"BT /F1 12 Tf 50 700 Td (Hello, no contacts here) Tj ET",
        metadata={"/Author": "SecretAuthor", "/Title": "SecretTitle"},
        xmp=True,
    )
    result = _transmit(original, "no-contacts.pdf", PDF_MIME)
    copy_bytes = result["copy_bytes"]

    assert result["processing"] == "masked_copy"
    assert "Hello, no contacts here" in _pdf_text(copy_bytes)
    reader = PdfReader(io.BytesIO(copy_bytes))
    assert reader.metadata is None
    assert "/Info" not in reader.trailer
    assert "/Metadata" not in reader.trailer["/Root"]
    for marker in (b"SecretAuthor", b"SecretTitle", b"XmpSecretAuthor"):
        assert marker not in copy_bytes
    assert result["source_bytes"] == original


def test_pdf_xobject_leak_falls_back_to_safe_text_copy():
    if not _find_unicode_font():
        pytest.skip("нет Unicode-шрифта для запасной пересборки PDF")
    original = _xobject_pdf_with_contacts()
    assert find_contacts(_pdf_text(original)), "XObject должен содержать контакты"

    result = _transmit(original, "form.pdf", PDF_MIME)
    assert result["copy_bytes"] != original
    assert result["processing"] == "masked_copy"
    extracted = _pdf_text(result["copy_bytes"])
    _assert_masked_text(extracted)
    assert "Form" in extracted
    assert result["source_bytes"] == original


def test_pdf_without_contacts_but_broken_raises_validation_error():
    with pytest.raises(FileValidationError) as exc:
        strip_image_metadata(b"%PDF-1.4\nthis is not a real pdf", "broken.pdf", PDF_MIME)
    assert "PDF" in str(exc.value)


# ---------------------------------------------------------------------------
# DOCX
# ---------------------------------------------------------------------------

def test_docx_copy_masks_split_runs_headers_and_metadata():
    original = _build_docx(contacts=True, metadata=True)
    result = _transmit(original, "contacts.docx", DOCX_MIME)

    copy_bytes = result["copy_bytes"]
    assert copy_bytes != original
    assert result["source_bytes"] == original
    assert result["processing"] == "masked_copy"
    assert result["processing"] != "copy"

    text = _docx_text(copy_bytes)
    _assert_masked_text(text)
    assert "Второй абзац" in text
    assert find_contacts(_docx_text(copy_bytes)) == []

    doc = Document(io.BytesIO(copy_bytes))
    props = doc.core_properties
    assert props.author in (None, "")
    assert props.last_modified_by in (None, "")
    assert props.title in (None, "")
    assert props.subject in (None, "")
    assert props.comments in (None, "")

    with zipfile.ZipFile(io.BytesIO(copy_bytes)) as archive:
        core_xml = archive.read("docProps/core.xml").decode("utf-8")
        app_xml = archive.read("docProps/app.xml").decode("utf-8")
        assert "SecretAuthor" not in core_xml
        assert "SecretTitle" not in core_xml
        assert "SecretEditor" not in core_xml
        assert "Secret" not in app_xml
        for name in archive.namelist():
            if name.endswith(".xml") or name.endswith(".rels"):
                part = archive.read(name).decode("utf-8", "replace")
                for secret in SECRETS:
                    assert secret not in part, (name, secret)
    # Исходный файл на диске не изменился.
    assert result["source_path"].read_bytes() == original


def test_docx_without_contacts_is_transmitted_and_metadata_removed():
    original = _build_docx(contacts=False, metadata=True)
    result = _transmit(original, "clean.docx", DOCX_MIME)

    assert result["processing"] == "masked_copy"
    copy_bytes = result["copy_bytes"]
    doc = Document(io.BytesIO(copy_bytes))
    assert doc.paragraphs[0].text == "Обычный текст без контактов."
    # Второй абзац содержит контакты — он должен быть замаскирован.
    assert doc.paragraphs[1].text == "Второй абзац: звоните [телефон скрыт] или пишите [email скрыт]"
    assert doc.core_properties.author in (None, "")
    assert doc.core_properties.title in (None, "")
    assert result["source_bytes"] == original


def test_docx_sample_like_zip_with_contacts_is_masked():
    original = _minimal_docx_zip(f"Agent contact {SECRET_PHONE} {SECRET_EMAIL}")
    result = _transmit(original, "contacts-min.docx", DOCX_MIME)
    copy_bytes = result["copy_bytes"]
    assert copy_bytes != original
    assert result["processing"] == "masked_copy"
    assert result["source_bytes"] == original

    with zipfile.ZipFile(io.BytesIO(copy_bytes)) as archive:
        document_xml = archive.read("word/document.xml").decode("utf-8")
    assert SECRET_PHONE not in document_xml
    assert SECRET_EMAIL not in document_xml
    assert "[телефон скрыт]" in document_xml
    assert "[email скрыт]" in document_xml
    assert find_contacts(_docx_text(copy_bytes)) == []


def test_broken_docx_raises_validation_error():
    with pytest.raises(FileValidationError) as exc:
        strip_image_metadata(b"PK\x03\x04not a docx", "broken.docx", DOCX_MIME)
    assert "DOCX" in str(exc.value)


# ---------------------------------------------------------------------------
# Изображения: EXIF-очистка не сломана
# ---------------------------------------------------------------------------

def test_jpeg_exif_cleaning_is_not_broken():
    image = Image.new("RGB", (64, 48), (180, 60, 40))
    exif = Image.Exif()
    exif[0x010F] = "SecretCameraMake"
    exif[0x0110] = "SecretModel"
    buf = io.BytesIO()
    image.save(buf, format="JPEG", exif=exif)
    original = buf.getvalue()

    clean, mime, ext, processing = strip_image_metadata(original, "photo.jpg", "image/jpeg")
    assert processing == "exif_stripped"
    assert ext == ".jpg" and mime == "image/jpeg"
    assert clean != original
    with Image.open(io.BytesIO(clean)) as result_image:
        assert len(result_image.getexif()) == 0
    assert original[:2] == b"\xff\xd8"

    transmitted = _transmit(original, "photo.jpg", "image/jpeg")
    assert transmitted["processing"] == "exif_stripped"
    assert transmitted["source_bytes"] == original
    with Image.open(io.BytesIO(transmitted["copy_bytes"])) as copy_image:
        assert len(copy_image.getexif()) == 0
