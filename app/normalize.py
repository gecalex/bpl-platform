"""Нормализация идентификаторов для поиска и проверки дублей."""
from __future__ import annotations

import re


def normalize_identifier(value: str | None) -> str:
    """VIN/госномер/заводской номер: верхний регистр, только буквы и цифры."""
    if not value:
        return ""
    return re.sub(r"[^0-9A-Za-zА-Яа-яЁё]", "", value).upper()


def normalize_plate(value: str | None) -> str:
    return normalize_identifier(value)


def normalize_vin(value: str | None) -> str:
    return normalize_identifier(value)


def normalize_search(value: str | None) -> str:
    """Нормализованная строка для полнотекстового поиска.

    Регистр (русский и латинский), пробелы, дефисы и пунктуация не важны:
    «КС-45717», «кс 45717» и «кс45717» дают один и тот же ключ.
    """
    return normalize_identifier(value)


def search_matches(query: str | None, *values: str | None) -> bool:
    """True, если нормализованный запрос входит хотя бы в одно из значений.

    Пустой запрос (или запрос без букв/цифр) не фильтрует выдачу.
    """
    needle = normalize_search(query)
    if not needle:
        return True
    return any(needle in normalize_search(value) for value in values if value)
