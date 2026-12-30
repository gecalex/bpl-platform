"""Журнал аудита: append-only, запись событий, установка SQLite-триггеров."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AuditEvent, User
from app.services.settings import get_setting


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat() + "Z"
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def client_ip(request: Any) -> str | None:
    if request is None:
        return None
    try:
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            return fwd.split(",")[0].strip()[:64]
        return (request.client.host if request.client else None)
    except Exception:
        return None


def audit(
    db: Session,
    actor: User | None,
    action: str,
    object_type: str,
    object_public_id: str | None = None,
    *,
    before: dict | None = None,
    after: dict | None = None,
    related_ids: list | None = None,
    request: Any = None,
    ip: str | None = None,
    legal_basis: str | None = None,
    reason: str | None = None,
    actor_public_id: str | None = None,
    actor_role: str | None = None,
) -> AuditEvent:
    if legal_basis is None:
        try:
            legal_basis = get_setting(db, "legal_basis")
        except Exception:
            legal_basis = get_settings().legal_basis
    event = AuditEvent(
        at=__import__("app.timeutil", fromlist=["now_utc"]).now_utc(),
        actor_id=actor.id if actor else None,
        actor_public_id=(actor.public_id if actor else actor_public_id),
        actor_role=(actor.role if actor else actor_role),
        action=action,
        object_type=object_type,
        object_public_id=object_public_id,
        related_ids=_jsonable(related_ids or []),
        before=_jsonable(before) if before is not None else None,
        after=_jsonable(after) if after is not None else None,
        ip=ip if ip is not None else client_ip(request),
        legal_basis=legal_basis,
        reason=reason,
    )
    db.add(event)
    db.flush()
    return event


def install_audit_triggers(engine: Engine) -> None:
    """Запретить UPDATE/DELETE audit_events на уровне БД (SQLite)."""
    if not str(engine.url).startswith("sqlite"):
        return
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TRIGGER IF NOT EXISTS audit_events_no_update "
            "BEFORE UPDATE ON audit_events BEGIN "
            "SELECT RAISE(ABORT, 'audit_events is append-only: UPDATE запрещён'); END"
        ))
        conn.execute(text(
            "CREATE TRIGGER IF NOT EXISTS audit_events_no_delete "
            "BEFORE DELETE ON audit_events BEGIN "
            "SELECT RAISE(ABORT, 'audit_events is append-only: DELETE запрещён'); END"
        ))
