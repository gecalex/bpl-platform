"""Единое время: храним и показываем UTC, для людей — также МСК."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

MSK = timezone(timedelta(hours=3))


def now_utc() -> datetime:
    """Наивный UTC для хранения в БД (SQLite не хранит tz)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fmt_utc(dt: datetime | None) -> str:
    if not dt:
        return "—"
    u = as_utc(dt)
    return u.strftime("%d.%m.%Y %H:%M UTC")


def fmt_both(dt: datetime | None) -> str:
    if not dt:
        return "—"
    u = as_utc(dt)
    return f"{u.strftime('%d.%m.%Y %H:%M UTC')} / {u.astimezone(MSK).strftime('%H:%M МСК')}"


def fmt_date(dt: datetime | None) -> str:
    if not dt:
        return "—"
    return as_utc(dt).strftime("%d.%m.%Y")
