"""Детект и маскирование контактов (телефон, email, ссылки, @username).

Кроме текста сообщений модуль умеет маскировать контакты в передаваемых
документах PDF/DOCX (и вычищать метаданные этих документов). Исходные
байты документов не меняются: на выходе всегда новая копия.
"""
from __future__ import annotations

import io
import os
import re
import zipfile
from dataclasses import dataclass, field

from lxml import etree
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NumberObject,
    StreamObject,
    TextStringObject,
)

try:  # внутренний API pypdf, нужен только чтобы декодировать простые шрифты PDF
    from pypdf.generic._font import Font as _PdfFont
except Exception:  # pragma: no cover - зависит от версии pypdf
    _PdfFont = None

# Порядок важен: сначала URL/email, затем телефон, затем @username.
_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    ("url", re.compile(r"(?:https?://|www\.)[^\s<>\"']+", re.IGNORECASE), "[ссылка скрыта]"),
    ("email", re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"), "[email скрыт]"),
    ("phone", re.compile(
        r"(?<![\dA-Za-z])(?:\+?7|8)?[\s\-\(]*\d{3}[\s\-\)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}(?![\dA-Za-z])"
    ), "[телефон скрыт]"),
    ("contact", re.compile(r"(?<![\w.])@[A-Za-z0-9_]{4,}"), "[контакт скрыт]"),
]


@dataclass(frozen=True)
class ContactMatch:
    kind: str
    value: str
    start: int
    end: int


def find_contacts(text: str | None) -> list[ContactMatch]:
    if not text:
        return []
    found: list[ContactMatch] = []
    seen: set[tuple[int, int]] = set()
    for kind, rx, _repl in _PATTERNS:
        for m in rx.finditer(text):
            span = (m.start(), m.end())
            if span in seen:
                continue
            # Не считаем контактом то, что уже перекрыто более приоритетным шаблоном.
            if any(a <= m.start() < b or a < m.end() <= b for a, b in seen):
                continue
            seen.add(span)
            found.append(ContactMatch(kind=kind, value=m.group(0), start=m.start(), end=m.end()))
    return sorted(found, key=lambda x: x.start)


def mask_text(text: str | None) -> str:
    """Вернуть копию текста с заменёнными контактами; исходник не меняется."""
    if not text:
        return ""
    result = text
    for _kind, rx, repl in _PATTERNS:
        result = rx.sub(repl, result)
    return result


def mask_report(text: str | None) -> dict:
    """Сводка для админ-интерфейса: найденные контакты и маскированная копия."""
    matches = find_contacts(text)
    return {
        "matches": [{"kind": m.kind, "value": m.value} for m in matches],
        "kinds": sorted({m.kind for m in matches}),
        "masked": mask_text(text),
    }


# ---------------------------------------------------------------------------
# Общая часть: маскировка контактов в последовательности текстовых фрагментов
# (абзац DOCX может состоять из нескольких <w:t>, а PDF — из нескольких
# строковых операндов Tj/TJ). Контакт может быть разбит на несколько
# фрагментов, поэтому собираем текст абзаца/строки целиком и раскладываем
# замену обратно по фрагментам.
# ---------------------------------------------------------------------------

_PLACEHOLDER_BY_KIND: dict[str, str] = {kind: repl for kind, _rx, repl in _PATTERNS}
_PLACEHOLDER_CHARS: frozenset[str] = frozenset("".join(_PLACEHOLDER_BY_KIND.values()))
_PLACEHOLDER_RX = re.compile(
    "|".join(re.escape(text) for text in sorted(set(_PLACEHOLDER_BY_KIND.values()), key=len, reverse=True))
)


class DocumentMaskingError(ValueError):
    """Документ нельзя безопасно замаскировать: передавать его копию нельзя."""


def _chunk_replacements(chunks: list[str]) -> list[list[tuple[int, int, str]]]:
    """Найти контакты в объединённом тексте фрагментов.

    Возвращает для каждого фрагмента список замен ``(start, end, replacement)``
    в координатах этого фрагмента. Плейсхолдер ставится во фрагмент, где
    начинается контакт; из остальных фрагментов его символы удаляются.
    """
    if not chunks:
        return []
    starts: list[int] = []
    pos = 0
    for chunk in chunks:
        starts.append(pos)
        pos += len(chunk)
    full = "".join(chunks)

    spans: list[tuple[int, int, str]] = [(m.start, m.end, m.kind) for m in find_contacts(full)]
    for idx, chunk in enumerate(chunks):
        offset = starts[idx]
        for match in find_contacts(chunk):
            spans.append((offset + match.start, offset + match.end, match.kind))

    # Объединяем перекрывающиеся находки (разные эвристики на границе фрагментов).
    spans.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    merged: list[tuple[int, int, str]] = []
    for start, end, kind in spans:
        if merged and start < merged[-1][1]:
            prev_start, prev_end, prev_kind = merged[-1]
            if end > prev_end:
                merged[-1] = (prev_start, end, prev_kind)
        else:
            merged.append((start, end, kind))

    result: list[list[tuple[int, int, str]]] = []
    for idx, chunk in enumerate(chunks):
        chunk_start = starts[idx]
        chunk_end = chunk_start + len(chunk)
        repairs: list[tuple[int, int, str]] = []
        for start, end, kind in merged:
            if end <= chunk_start or start >= chunk_end:
                continue
            local_start = max(start, chunk_start) - chunk_start
            local_end = min(end, chunk_end) - chunk_start
            replacement = _PLACEHOLDER_BY_KIND[kind] if start >= chunk_start else ""
            repairs.append((local_start, local_end, replacement))
        result.append(repairs)
    return result


def _apply_chunk_replacements(chunk: str, replacements: list[tuple[int, int, str]]) -> str:
    if not replacements:
        return chunk
    parts: list[str] = []
    cursor = 0
    for start, end, replacement in replacements:
        parts.append(chunk[cursor:start])
        parts.append(replacement)
        cursor = end
    parts.append(chunk[cursor:])
    return "".join(parts)


def mask_text_chunks(chunks: list[str]) -> list[str]:
    """Замаскировать контакты в группе текстовых фрагментов одного абзаца."""
    replacements = _chunk_replacements(chunks)
    return [
        _apply_chunk_replacements(chunk, repairs)
        for chunk, repairs in zip(chunks, replacements)
    ]


# ---------------------------------------------------------------------------
# PDF: маскировка в content-stream (Tj/TJ, литеральные и hex-строки,
# FlateDecode) с проверкой извлечённого текста; при сложной кодировке
# (CID/Type0, шрифты без глифов) — пересборка текстового PDF через reportlab.
# ---------------------------------------------------------------------------

_SHOW_OPS = {b"Tj", b"TJ", b"'", b'"'}
_SIMPLE_FONT_SUBTYPES = {"/Type1", "/MMType1", "/TrueType"}

# Имена глифов для символов, из которых состоят плейсхолдеры маскировки
# (стандартная Adobe Glyph List; кириллица — afii100xx).
_GLYPH_NAMES: dict[str, str] = {
    "[": "bracketleft",
    "]": "bracketright",
    " ": "space",
    "a": "a",
    "e": "e",
    "i": "i",
    "l": "l",
    "m": "m",
    "а": "afii10065",
    "е": "afii10070",
    "к": "afii10076",
    "л": "afii10077",
    "н": "afii10079",
    "о": "afii10080",
    "р": "afii10082",
    "с": "afii10083",
    "т": "afii10084",
    "ф": "afii10086",
    "ы": "afii10093",
}


@dataclass
class _PdfFontState:
    font: DictionaryObject
    subtype: str
    simple: bool
    api: object | None = None
    used: set[int] = field(default_factory=set)
    reuse: dict[str, int] = field(default_factory=dict)
    free: list[int] = field(default_factory=list)
    codes: dict[str, int] = field(default_factory=dict)
    diffs: list = field(default_factory=list)


def _resolve_pdf(obj):
    if obj is None:
        return None
    try:
        return obj.get_object()
    except AttributeError:
        return obj


def _raw_pdf_bytes(value: object) -> bytes:
    original = getattr(value, "original_bytes", None)
    if isinstance(original, (bytes, bytearray)):
        return bytes(original)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("latin-1", "replace")
    return b""


def _iter_string_operands(operands):
    """(путь, строковый операнд) для всех строк в операндах оператора показа."""
    for idx, value in enumerate(operands):
        if isinstance(value, (TextStringObject, ByteStringObject)):
            yield (idx,), value
        elif isinstance(value, ArrayObject):
            for j, item in enumerate(value):
                if isinstance(item, (TextStringObject, ByteStringObject, str, bytes)):
                    yield (idx, j), item


def _prepare_pdf_font_reuse(state: _PdfFontState) -> None:
    """Найти существующие коды, которыми уже можно нарисовать символы плейсхолдеров."""
    api = state.api
    reuse: dict[str, int] = {}
    character_map = getattr(api, "character_map", None) or {}
    if character_map:
        # Шрифт с ToUnicode: переиспользуем только коды из его реальной карты,
        # иначе есть риск взять код, которого нет в подмножестве шрифта.
        for code, value in character_map.items():
            try:
                code_int = int(code)
            except (TypeError, ValueError):
                continue
            if not (0 < code_int <= 255) or not isinstance(value, str) or len(value) != 1:
                continue
            reuse.setdefault(value, code_int)
    else:
        encoding = getattr(api, "encoding", None) or {}
        if isinstance(encoding, dict):
            for code, value in encoding.items():
                try:
                    code_int = int(code)
                except (TypeError, ValueError):
                    continue
                if not (0 < code_int <= 255) or not isinstance(value, str) or len(value) != 1:
                    continue
                reuse.setdefault(value, code_int)
    state.reuse = {char: code for char, code in reuse.items() if char in _PLACEHOLDER_CHARS}


def _make_pdf_font_state(font: DictionaryObject) -> _PdfFontState:
    subtype = str(font.get("/Subtype", "/Unknown"))
    simple = subtype in _SIMPLE_FONT_SUBTYPES
    api = None
    if simple and _PdfFont is not None:
        try:
            api = _PdfFont.from_font_resource(font)
        except Exception:
            api = None
    if api is None:
        simple = False
    state = _PdfFontState(font=font, subtype=subtype, simple=simple, api=api)
    if simple:
        _prepare_pdf_font_reuse(state)
    return state


def _finalize_pdf_font_state(state: _PdfFontState) -> None:
    if not state.simple:
        return
    reserved: set[int] = set(state.used)
    reserved.update(state.reuse.values())
    encoding = _resolve_pdf(state.font.get("/Encoding"))
    if isinstance(encoding, DictionaryObject):
        diffs = _resolve_pdf(encoding.get("/Differences"))
        if isinstance(diffs, ArrayObject):
            current_code = None
            for item in diffs:
                resolved = _resolve_pdf(item)
                if isinstance(resolved, int):
                    current_code = int(resolved)
                    reserved.add(current_code)
                elif current_code is not None:
                    # Имя глифа занимает текущий код и сдвигает следующий.
                    reserved.add(current_code)
                    current_code += 1
    character_map = getattr(state.api, "character_map", None) or {}
    for code in character_map:
        try:
            reserved.add(int(code))
        except (TypeError, ValueError):
            continue
    pool = [code for code in range(128, 256) if code not in reserved]
    pool += [code for code in range(1, 128) if code not in reserved]
    state.free = pool


def _encode_pdf_placeholder(state: _PdfFontState, text: str) -> bytes:
    out = bytearray()
    for char in text:
        code = state.reuse.get(char)
        if code is None:
            code = state.codes.get(char)
        if code is None:
            glyph = _GLYPH_NAMES.get(char)
            if glyph is None:
                raise DocumentMaskingError(
                    f"PDF: не удалось подобрать глиф для символа {char!r} при маскировке"
                )
            if not state.free:
                raise DocumentMaskingError(
                    "PDF: в шрифте не осталось свободных кодов для плейсхолдера маскировки"
                )
            code = state.free.pop(0)
            state.codes[char] = code
            state.diffs.extend([NumberObject(code), NameObject("/" + glyph)])
        if not 0 <= code <= 255:
            raise DocumentMaskingError("PDF: некорректный код символа для маскировки")
        out.append(code)
    return bytes(out)


def _apply_pdf_font_diffs(state: _PdfFontState) -> None:
    if not state.diffs:
        return
    font = state.font
    encoding = _resolve_pdf(font.get("/Encoding"))
    if isinstance(encoding, DictionaryObject):
        new_encoding = DictionaryObject()
        for key, value in encoding.items():
            new_encoding[NameObject(str(key))] = value
        existing = _resolve_pdf(new_encoding.get("/Differences"))
        base_diffs = list(existing) if isinstance(existing, ArrayObject) else []
    elif isinstance(encoding, str) and encoding:
        new_encoding = DictionaryObject({
            NameObject("/Type"): NameObject("/Encoding"),
            NameObject("/BaseEncoding"): NameObject(str(encoding)),
        })
        base_diffs = []
    else:
        new_encoding = DictionaryObject({NameObject("/Type"): NameObject("/Encoding")})
        base_diffs = []
    new_encoding[NameObject("/Differences")] = ArrayObject(base_diffs + list(state.diffs))
    font[NameObject("/Encoding")] = new_encoding


def _pdf_page_fonts(page) -> dict[str, tuple[tuple, DictionaryObject]]:
    node = page
    resources = None
    seen: set[int] = set()
    for _ in range(64):
        resources = _resolve_pdf(node.get("/Resources"))
        if isinstance(resources, DictionaryObject):
            break
        parent = node.get("/Parent")
        if parent is None:
            break
        node = _resolve_pdf(parent)
        if not isinstance(node, DictionaryObject) or id(node) in seen:
            break
        seen.add(id(node))
    if not isinstance(resources, DictionaryObject):
        return {}
    fonts = _resolve_pdf(resources.get("/Font"))
    if not isinstance(fonts, DictionaryObject):
        return {}
    result: dict[str, tuple[tuple, DictionaryObject]] = {}
    for name in fonts:
        ref = fonts[name]
        font_obj = _resolve_pdf(ref)
        if not isinstance(font_obj, DictionaryObject):
            continue
        key = ("ref", ref.idnum) if isinstance(ref, IndirectObject) else ("obj", id(font_obj))
        result[str(name)] = (key, font_obj)
    return result


def _decode_pdf_text(raw: bytes, state: _PdfFontState) -> tuple[str, list[int]]:
    """Декодировать байты показанного текста так же, как это делает pypdf."""
    api = state.api
    if api is None:
        return "", []
    chars: list[str] = []
    byte_map: list[int] = []
    for idx, byte in enumerate(raw):
        try:
            decoded = api.get_unicode_characters(chr(byte))
        except Exception as exc:
            raise DocumentMaskingError("PDF: не удалось декодировать текст шрифта") from exc
        pieces: list[str] = []
        for item in decoded:
            if isinstance(item, str):
                pieces.append(item)
            elif isinstance(item, int) and 0 <= item <= 0x10FFFF:
                pieces.append(chr(item))
            else:
                pieces.append(str(item))
        for char in "".join(pieces):
            chars.append(char)
            byte_map.append(idx)
    return "".join(chars), byte_map


def _apply_pdf_byte_replacements(
    raw: bytes,
    byte_map: list[int],
    replacements: list[tuple[int, int, str]],
    state: _PdfFontState,
) -> bytes:
    out = bytearray()
    cursor = 0
    for start, end, replacement in replacements:
        if start >= len(byte_map):
            continue
        start_byte = byte_map[start]
        end_byte = byte_map[min(end - 1, len(byte_map) - 1)] + 1 if end > 0 else start_byte
        if start_byte < cursor:
            start_byte = cursor
        if start_byte > len(raw):
            start_byte = len(raw)
        if start_byte > cursor:
            out.extend(raw[cursor:start_byte])
            cursor = start_byte
        if end_byte < cursor:
            end_byte = cursor
        end_byte = min(end_byte, len(raw))
        if replacement:
            out.extend(_encode_pdf_placeholder(state, replacement))
        cursor = max(cursor, end_byte)
    if cursor < len(raw):
        out.extend(raw[cursor:])
    return bytes(out)


def _strip_pdf_metadata(writer: PdfWriter) -> None:
    try:
        writer.metadata = None
    except Exception:
        try:
            writer._info = None
        except Exception:
            pass
    try:
        writer.xmp_metadata = None
    except Exception:
        pass
    root = getattr(writer, "_root_object", None)
    if isinstance(root, DictionaryObject):
        root.pop("/Metadata", None)


def _redact_pdf_graph(writer: PdfWriter) -> None:
    """Пройти по объектам документа и замаскировать контакты вне content-stream.

    Это добивает строки в аннотациях/ссылках, закладках, именах и т.п., а также
    удаляет XMP-метаданные, прикреплённые к любым словарям.
    """
    root = getattr(writer, "_root_object", None)
    if not isinstance(root, DictionaryObject):
        return
    seen: set[tuple] = set()

    def mask_value(value):
        if isinstance(value, TextStringObject):
            text = str(value)
        elif isinstance(value, ByteStringObject):
            text = bytes(value).decode("latin-1", "replace")
        else:
            return value, False
        masked = mask_text(text)
        if masked == text:
            return value, False
        return TextStringObject(masked), True

    def visit(obj, depth: int = 0) -> None:
        if depth > 64 or obj is None or isinstance(obj, StreamObject):
            return
        if isinstance(obj, IndirectObject):
            key = ("ref", getattr(obj, "idnum", id(obj)))
            if key in seen:
                return
            seen.add(key)
            try:
                visit(obj.get_object(), depth + 1)
            except Exception:
                return
            return
        if isinstance(obj, DictionaryObject):
            key = ("dict", id(obj))
            if key in seen:
                return
            seen.add(key)
            for name in list(obj.keys()):
                if name in ("/Parent", "/P", "/Prev", "/Next"):
                    continue
                if name == "/Metadata":
                    try:
                        del obj[name]
                    except Exception:
                        pass
                    continue
                value = obj[name]
                new_value, changed = mask_value(value)
                if changed:
                    obj[name] = new_value
                else:
                    visit(value, depth + 1)
            return
        if isinstance(obj, ArrayObject):
            key = ("arr", id(obj))
            if key in seen:
                return
            seen.add(key)
            for idx, item in enumerate(list(obj)):
                new_value, changed = mask_value(item)
                if changed:
                    obj[idx] = new_value
                else:
                    visit(item, depth + 1)

    visit(root)


def _mask_pdf_inplace(data: bytes) -> bytes:
    reader = PdfReader(io.BytesIO(data), strict=False)
    if getattr(reader, "is_encrypted", False):
        try:
            decrypted = reader.decrypt("")
        except Exception as exc:
            raise DocumentMaskingError("PDF защищён паролем: маскировка невозможна") from exc
        if not decrypted:
            raise DocumentMaskingError("PDF защищён паролем: маскировка невозможна")
    writer = PdfWriter(clone_from=reader)

    states: dict[tuple, _PdfFontState] = {}

    def state_for(key, font_obj):
        state = states.get(key)
        if state is None:
            state = _make_pdf_font_state(font_obj)
            states[key] = state
        return state

    # Проход 1: собрать все используемые коды шрифтов, чтобы выбрать свободные.
    for page in writer.pages:
        fonts = _pdf_page_fonts(page)
        contents = page.get_contents()
        if contents is None:
            continue
        current = None
        for operands, operator in contents.operations:
            if operator == b"Tf":
                current = fonts.get(str(operands[0])) if operands else None
                if current is not None:
                    state_for(*current)
            elif operator in _SHOW_OPS and current is not None:
                state = state_for(*current)
                if state.simple:
                    for _path, raw_obj in _iter_string_operands(operands):
                        state.used.update(_raw_pdf_bytes(raw_obj))

    for state in states.values():
        _finalize_pdf_font_state(state)

    # Проход 2: переписать строки с контактами, группируя текстовые фрагменты страницы.
    unhandled_text = False
    for page in writer.pages:
        fonts = _pdf_page_fonts(page)
        contents = page.get_contents()
        if contents is None:
            continue
        current = None
        new_ops: list[tuple[list, bytes]] = []
        group: list[dict] = []
        changed_page = False

        def flush_group() -> None:
            nonlocal changed_page
            if not group:
                return
            texts = [entry["text"] for entry in group]
            repairs_list = _chunk_replacements(texts)
            for entry, repairs in zip(group, repairs_list):
                if not repairs:
                    continue
                new_raw = _apply_pdf_byte_replacements(
                    entry["raw"], entry["byte_map"], repairs, entry["state"]
                )
                if new_raw != entry["raw"]:
                    entry["container"][entry["index"]] = ByteStringObject(new_raw)
                    changed_page = True
            group.clear()

        for operands, operator in contents.operations:
            if operator == b"Tf":
                current = fonts.get(str(operands[0])) if operands else None
                new_ops.append((operands, operator))
                continue
            if operator not in _SHOW_OPS:
                new_ops.append((operands, operator))
                continue
            if current is None:
                unhandled_text = True
                flush_group()
                new_ops.append((operands, operator))
                continue
            state = state_for(*current)
            if not state.simple:
                # Type0/CID/Type3 и т.п.: надёжно перекодировать плейсхолдеры
                # в таком шрифте нельзя — не рискуем и уходим в пересборку.
                unhandled_text = True
                flush_group()
                new_ops.append((operands, operator))
                continue
            copied_operands = list(operands)
            for idx, value in enumerate(copied_operands):
                if isinstance(value, (TextStringObject, ByteStringObject)):
                    raw = _raw_pdf_bytes(value)
                    text, byte_map = _decode_pdf_text(raw, state)
                    group.append({
                        "container": copied_operands, "index": idx, "raw": raw,
                        "text": text, "byte_map": byte_map, "state": state,
                    })
                elif isinstance(value, ArrayObject):
                    arr = ArrayObject(list(value))
                    copied_operands[idx] = arr
                    for j, item in enumerate(arr):
                        if isinstance(item, (TextStringObject, ByteStringObject)):
                            raw = _raw_pdf_bytes(item)
                            text, byte_map = _decode_pdf_text(raw, state)
                            group.append({
                                "container": arr, "index": j, "raw": raw,
                                "text": text, "byte_map": byte_map, "state": state,
                            })
            new_ops.append((copied_operands, operator))

        flush_group()
        if changed_page:
            contents.operations = new_ops
            page.replace_contents(contents)

    if unhandled_text:
        raise DocumentMaskingError(
            "PDF: в документе есть текст в шрифте сложного типа (CID/Type0/Type3) — "
            "нужна безопасная пересборка текста"
        )

    for state in states.values():
        _apply_pdf_font_diffs(state)

    _strip_pdf_metadata(writer)
    _redact_pdf_graph(writer)
    # Убираем осиротевшие объекты (старые /Info, XMP и т.п.), иначе они
    # остаются в файле, хотя уже недостижимы из трейлера.
    writer.compress_identical_objects(remove_duplicates=True, remove_unreferenced=True)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _find_unicode_font() -> str | None:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans.ttf",
        "/usr/local/share/fonts/DejaVuSans.ttf",
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    names = {"dejavusans.ttf", "liberationsans-regular.ttf", "notosans-regular.ttf", "freesans.ttf"}
    for base in (
        "/usr/share/fonts",
        "/usr/local/share/fonts",
        os.path.expanduser("~/.fonts"),
        os.path.expanduser("~/.local/share/fonts"),
    ):
        if not os.path.isdir(base):
            continue
        for root, _dirs, files in os.walk(base):
            for name in files:
                if name.lower() in names:
                    return os.path.join(root, name)
    # NixOS: системные шрифты лежат в /nix/store/*dejavu*/share/fonts/truetype/
    try:
        import glob

        found = glob.glob("/nix/store/*dejavu*/share/fonts/truetype/DejaVuSans.ttf")
        if found:
            return sorted(found)[0]
    except Exception:
        pass
    return None


def _wrap_pdf_line(line: str, font_name: str, font_size: float, max_width: float) -> list[str]:
    """Разбить строку по ширине страницы, не разрывая плейсхолдеры маскировки."""
    from reportlab.pdfbase import pdfmetrics

    if not line:
        return [""]
    tokens: list[tuple[str, bool]] = []

    def add_plain(text: str) -> None:
        for part in re.split(r"( +)", text):
            if part:
                tokens.append((part, part.strip() == ""))

    pos = 0
    for match in _PLACEHOLDER_RX.finditer(line):
        add_plain(line[pos:match.start()])
        tokens.append((match.group(0), False))
        pos = match.end()
    add_plain(line[pos:])

    result: list[str] = []
    current = ""
    for token, is_space in tokens:
        if is_space:
            current += token
            continue
        candidate = current + token
        if not current.strip() or pdfmetrics.stringWidth(candidate, font_name, font_size) <= max_width:
            current = candidate
        else:
            result.append(current.rstrip())
            current = token
        while pdfmetrics.stringWidth(current, font_name, font_size) > max_width and len(current) > 1:
            cut = len(current)
            while cut > 1 and pdfmetrics.stringWidth(current[:cut], font_name, font_size) > max_width:
                cut -= 1
            result.append(current[:cut])
            current = current[cut:]
    if current.strip() or not result:
        result.append(current.rstrip())
    return result


def _strip_pdf_metadata_bytes(data: bytes) -> bytes:
    reader = PdfReader(io.BytesIO(data), strict=False)
    writer = PdfWriter(clone_from=reader)
    _strip_pdf_metadata(writer)
    _redact_pdf_graph(writer)
    writer.compress_identical_objects(remove_duplicates=True, remove_unreferenced=True)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _rebuild_pdf_with_masked_text(data: bytes) -> bytes:
    """Безопасный запасной вариант: текстовый PDF с замаскированным текстом.

    Используется, когда в исходном PDF контакты не удалось надёжно заменить
    на месте (сложная кодировка CID/Type0, форма с текстом и т.п.). Вёрстка и
    изображения при этом теряются — лучше потерять оформление, чем отдать контакты.
    """
    reader = PdfReader(io.BytesIO(data), strict=False)
    if getattr(reader, "is_encrypted", False):
        try:
            decrypted = reader.decrypt("")
        except Exception as exc:
            raise DocumentMaskingError("PDF защищён паролем: маскировка невозможна") from exc
        if not decrypted:
            raise DocumentMaskingError("PDF защищён паролем: маскировка невозможна")

    pages: list[tuple[float, float, str]] = []
    for page in reader.pages:
        try:
            text = page.extract_text() or ""
        except Exception as exc:
            raise DocumentMaskingError("PDF: не удалось извлечь текст для пересборки") from exc
        width, height = 595.0, 842.0
        try:
            box = page.mediabox
            w, h = float(box.width), float(box.height)
            if w > 0 and h > 0:
                width, height = w, h
        except Exception:
            pass
        pages.append((width, height, mask_text(text)))

    try:
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.pdfgen import canvas
    except Exception as exc:
        raise DocumentMaskingError("PDF: reportlab недоступен для пересборки копии") from exc

    font_path = _find_unicode_font()
    if not font_path:
        raise DocumentMaskingError("PDF: не найден Unicode-шрифт (DejaVu/Liberation) для пересборки")
    font_name = "BplMaskUnicode"
    try:
        if font_name not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(font_name, font_path))
    except Exception as exc:
        raise DocumentMaskingError("PDF: не удалось загрузить Unicode-шрифт для пересборки") from exc

    font_size = 10.0
    leading = 13.0
    margin = 36.0
    buf = io.BytesIO()
    pdf_canvas = canvas.Canvas(buf)
    for width, height, text in pages:
        pdf_canvas.setPageSize((width, height))
        pdf_canvas.setFont(font_name, font_size)
        y = height - margin - font_size
        max_width = max(40.0, width - 2 * margin)
        lines: list[str] = []
        for raw_line in (text.splitlines() or [""]):
            lines.extend(_wrap_pdf_line(raw_line.replace("\t", " "), font_name, font_size, max_width))
        if not lines:
            lines = [""]
        for line in lines:
            if y < margin:
                pdf_canvas.showPage()
                pdf_canvas.setPageSize((width, height))
                pdf_canvas.setFont(font_name, font_size)
                y = height - margin - font_size
            pdf_canvas.drawString(margin, y, line)
            y -= leading
        pdf_canvas.showPage()
    pdf_canvas.save()
    return _strip_pdf_metadata_bytes(buf.getvalue())


def _pdf_extracted_text_contacts(data: bytes) -> list[str]:
    reader = PdfReader(io.BytesIO(data), strict=False)
    found: list[str] = []
    for page in reader.pages:
        text = page.extract_text() or ""
        found.extend(match.kind for match in find_contacts(text))
    return found


def mask_pdf_contacts(data: bytes) -> bytes:
    """Вернуть копию PDF с замаскированными контактами и без метаданных.

    Сначала маскируем текст в content-stream (с проверкой извлечения), при
    невозможности гарантировать результат — пересобираем копию как текстовый
    PDF. Если ни один вариант не прошёл проверку, поднимаем
    :class:`DocumentMaskingError` (в файлах он превращается в FileValidationError).
    """
    if not data:
        raise DocumentMaskingError("PDF: пустой файл")
    errors: list[str] = []
    try:
        candidate = _mask_pdf_inplace(data)
        if not _pdf_extracted_text_contacts(candidate):
            return candidate
        errors.append("встроенная маскировка не убрала контакты из текста")
    except DocumentMaskingError as exc:
        errors.append(str(exc))
    except Exception:
        errors.append("не удалось разобрать структуру PDF")

    try:
        candidate = _rebuild_pdf_with_masked_text(data)
        if not _pdf_extracted_text_contacts(candidate):
            return candidate
        errors.append("пересобранный PDF всё ещё содержит контакты")
    except DocumentMaskingError as exc:
        errors.append(str(exc))
    except Exception:
        errors.append("не удалось пересобрать PDF")

    raise DocumentMaskingError(
        "PDF: контакты не удалось надёжно замаскировать (" + "; ".join(errors) + "); копия не создана"
    )


# ---------------------------------------------------------------------------
# DOCX: перезапись XML внутри zip (document/headers/footers/footnotes/comments,
# docProps/core.xml и app.xml, связи/атрибуты), маскировка абзацев с учётом
# контакта, разбитого на несколько run'ов.
# ---------------------------------------------------------------------------

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_W_P = f"{{{_W_NS}}}p"
_W_T = f"{{{_W_NS}}}t"
_W_INSTR_TEXT = f"{{{_W_NS}}}instrText"
_W_DEL_TEXT = f"{{{_W_NS}}}delText"
_W_TEXT_TAGS = {_W_T, _W_INSTR_TEXT, _W_DEL_TEXT}
_APP_CLEAR = {"Company", "Manager", "HyperlinkBase", "Template"}
_APP_CLEAR_CHILDREN = {"TitlesOfParts", "HeadingPairs"}
# Служебные URL пространств имён/схем OOXML: это не контакты, их нельзя маскировать.
_SCHEMA_URI_PREFIXES = (
    "http://schemas.openxmlformats.org/",
    "http://schemas.microsoft.com/",
    "urn:schemas-microsoft-com:",
    "http://purl.org/",
    "http://www.w3.org/",
)


def _is_schema_identifier(value: str) -> bool:
    return value.startswith(_SCHEMA_URI_PREFIXES)


def _attribute_should_be_masked(key: str, value: str) -> bool:
    if key == _XML_SPACE or _is_type_attr(key):
        return False
    return not _is_schema_identifier(value)


def _is_type_attr(key: str) -> bool:
    try:
        return etree.QName(key).localname in {"Type"}
    except Exception:
        return False


def _parse_xml(raw: bytes):
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    return etree.fromstring(raw, parser=parser)


def _clear_xml_texts(root) -> bool:
    changed = False
    for el in root.iter():
        if el is root:
            continue
        if len(el) == 0 and el.text:
            el.text = None
            changed = True
    return changed


def _clear_app_metadata(root) -> bool:
    changed = False
    for el in root.iter():
        if el is root or not isinstance(el.tag, str):
            continue
        local = etree.QName(el).localname
        if local in _APP_CLEAR:
            if el.text:
                el.text = None
                changed = True
        elif local in _APP_CLEAR_CHILDREN:
            for child in el.iter():
                if child is not el and child.text:
                    child.text = None
                    changed = True
    return changed


def _mask_word_paragraphs(root) -> bool:
    changed = False
    for paragraph in list(root.iter(_W_P)):
        # Абзац внутри текстового поля обрабатывается отдельно (листовой абзац).
        if any(True for _ in paragraph.iterdescendants(_W_P)):
            continue
        elements = [el for el in paragraph.iter() if el.tag in _W_TEXT_TAGS]
        if not elements:
            continue
        chunks = [el.text or "" for el in elements]
        if not find_contacts("".join(chunks)) and not any(find_contacts(chunk) for chunk in chunks):
            continue
        repairs_list = _chunk_replacements(chunks)
        for el, old, repairs in zip(elements, chunks, repairs_list):
            if not repairs:
                continue
            new = _apply_chunk_replacements(old, repairs)
            if new == old:
                continue
            el.text = new if new else None
            if new and (new[:1].isspace() or new[-1:].isspace()):
                el.set(_XML_SPACE, "preserve")
            changed = True
    return changed


def _mask_xml_contacts(root) -> bool:
    """Замаскировать контакты в оставшихся текстовых узлах и атрибутах."""
    changed = False
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        if el.text and find_contacts(el.text):
            masked = mask_text(el.text)
            if masked != el.text:
                el.text = masked
                changed = True
        if el.tail and find_contacts(el.tail):
            masked = mask_text(el.tail)
            if masked != el.tail:
                el.tail = masked
                changed = True
        for key, value in list(el.attrib.items()):
            if not isinstance(value, str) or not _attribute_should_be_masked(key, value):
                continue
            if find_contacts(value):
                masked = mask_text(value)
                if masked != value:
                    el.set(key, masked)
                    changed = True
    return changed


def _process_docx_part(name: str, raw: bytes) -> bytes:
    if name == "[Content_Types].xml":
        return raw
    low = name.lower()
    if not (low.endswith(".xml") or low.endswith(".rels")):
        return raw
    try:
        root = _parse_xml(raw)
    except Exception:
        # Проверка после сборки увидит неразбираемый XML и не пропустит копию.
        return raw
    changed = False
    if name == "docProps/core.xml":
        changed |= _clear_xml_texts(root)
    elif name == "docProps/app.xml":
        changed |= _clear_app_metadata(root)
    if name.startswith("word/") and not name.startswith("word/_rels/"):
        changed |= _mask_word_paragraphs(root)
    changed |= _mask_xml_contacts(root)
    if not changed:
        return raw
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def _docx_text_contacts(data: bytes) -> list[str]:
    found: list[str] = []
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for name in archive.namelist():
            low = name.lower()
            if name == "[Content_Types].xml" or not (low.endswith(".xml") or low.endswith(".rels")):
                continue
            try:
                root = _parse_xml(archive.read(name))
            except Exception as exc:
                raise DocumentMaskingError(f"DOCX: не удалось разобрать XML-часть {name}") from exc
            for paragraph in root.iter(_W_P):
                if any(True for _ in paragraph.iterdescendants(_W_P)):
                    continue
                text = "".join(el.text or "" for el in paragraph.iter() if el.tag in _W_TEXT_TAGS)
                found.extend(match.kind for match in find_contacts(text))
            for el in root.iter():
                if not isinstance(el.tag, str):
                    continue
                if el.text:
                    found.extend(match.kind for match in find_contacts(el.text))
                if el.tail:
                    found.extend(match.kind for match in find_contacts(el.tail))
                for key, value in el.attrib.items():
                    if isinstance(value, str) and _attribute_should_be_masked(key, value):
                        found.extend(match.kind for match in find_contacts(value))
    return found


def mask_docx_contacts(data: bytes) -> bytes:
    """Вернуть копию DOCX с замаскированными контактами и без личных метаданных."""
    if not data:
        raise DocumentMaskingError("DOCX: пустой файл")
    try:
        source = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise DocumentMaskingError("DOCX повреждён: не удалось открыть архив") from exc
    out = io.BytesIO()
    try:
        with source, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
            target.comment = b""
            for info in source.infolist():
                if info.is_dir():
                    continue
                raw = source.read(info.filename)
                new_raw = _process_docx_part(info.filename, raw)
                info.comment = b""
                target.writestr(info, new_raw)
    except zipfile.BadZipFile as exc:
        raise DocumentMaskingError("DOCX повреждён: не удалось переписать архив") from exc
    result = out.getvalue()
    leaked = _docx_text_contacts(result)
    if leaked:
        raise DocumentMaskingError(
            "DOCX: контакты не удалось надёжно замаскировать (остались: "
            + ", ".join(sorted(set(leaked))) + "); копия не создана"
        )
    return result
