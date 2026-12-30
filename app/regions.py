"""Справочник регионов и их публичных координат (уровень региона, не объекта)."""
from __future__ import annotations

# Публичные координаты центра региона — не являются местоположением техники.
REGIONS: list[dict] = [
    {"slug": "moscow", "name": "Москва", "lat": 55.7558, "lon": 37.6173},
    {"slug": "spb", "name": "Санкт-Петербург", "lat": 59.9343, "lon": 30.3351},
    {"slug": "mo", "name": "Московская область", "lat": 55.7558, "lon": 37.8},
    {"slug": "lo", "name": "Ленинградская область", "lat": 59.9, "lon": 30.8},
    {"slug": "krasnodar", "name": "Краснодарский край", "lat": 45.0355, "lon": 38.9753},
    {"slug": "rostov", "name": "Ростовская область", "lat": 47.2357, "lon": 39.7015},
    {"slug": "tatarstan", "name": "Республика Татарстан", "lat": 55.7963, "lon": 49.1088},
    {"slug": "sverdlovsk", "name": "Свердловская область", "lat": 56.8389, "lon": 60.6057},
    {"slug": "novosibirsk", "name": "Новосибирская область", "lat": 55.0084, "lon": 82.9357},
    {"slug": "samara", "name": "Самарская область", "lat": 53.1959, "lon": 50.1002},
    {"slug": "nizhny", "name": "Нижегородская область", "lat": 56.3269, "lon": 44.0059},
    {"slug": "krasnoyarsk", "name": "Красноярский край", "lat": 56.0153, "lon": 92.8932},
]
REGION_NAMES = [r["name"] for r in REGIONS]
REGION_BY_NAME = {r["name"]: r for r in REGIONS}
REGION_BY_SLUG = {r["slug"]: r for r in REGIONS}


def region_name(value: str | None) -> str:
    if not value:
        return ""
    if value in REGION_BY_NAME:
        return value
    r = REGION_BY_SLUG.get(value)
    return r["name"] if r else value
