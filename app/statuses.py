"""Матрица допустимых переходов статусов (таблица status_transitions)."""
from __future__ import annotations

from typing import Iterable

from sqlalchemy.orm import Session

from app.models import StatusTransition
from app.timeutil import now_utc


class TransitionError(ValueError):
    pass


# entity, from, to, role, required fields, notify
TRANSITIONS: list[tuple[str, str, str, str, list[str], bool]] = [
    # Объявление
    ("listing", "draft", "pending_moderation", "owner", [], False),
    ("listing", "draft", "pending_moderation", "manager", [], False),
    ("listing", "pending_moderation", "published", "admin", [], True),
    ("listing", "pending_moderation", "published", "superadmin", [], True),
    ("listing", "pending_moderation", "returned", "admin", ["reason"], True),
    ("listing", "pending_moderation", "returned", "superadmin", ["reason"], True),
    ("listing", "pending_moderation", "rejected", "admin", ["reason"], True),
    ("listing", "pending_moderation", "rejected", "superadmin", ["reason"], True),
    ("listing", "returned", "pending_moderation", "owner", [], False),
    ("listing", "returned", "pending_moderation", "manager", [], False),
    ("listing", "published", "paused", "admin", ["reason"], True),
    ("listing", "published", "paused", "superadmin", ["reason"], True),
    ("listing", "published", "closed", "admin", ["reason"], True),
    ("listing", "published", "closed", "superadmin", ["reason"], True),
    ("listing", "paused", "published", "admin", ["reason"], True),
    ("listing", "paused", "published", "superadmin", ["reason"], True),
    ("listing", "paused", "closed", "admin", ["reason"], True),
    ("listing", "paused", "closed", "superadmin", ["reason"], True),
    # Находка
    ("finding", "received", "on_review", "admin", [], False),
    ("finding", "received", "on_review", "superadmin", [], False),
    ("finding", "on_review", "clarification_requested", "admin", ["reason"], True),
    ("finding", "on_review", "clarification_requested", "superadmin", ["reason"], True),
    ("finding", "clarification_requested", "on_review", "agent", [], False),
    ("finding", "clarification_requested", "on_review", "admin", [], False),
    ("finding", "clarification_requested", "on_review", "superadmin", [], False),
    ("finding", "on_review", "transferred", "admin", [], True),
    ("finding", "on_review", "transferred", "superadmin", [], True),
    ("finding", "on_review", "rejected", "admin", ["reason"], True),
    ("finding", "on_review", "rejected", "superadmin", ["reason"], True),
    ("finding", "transferred", "confirmed", "owner", [], True),
    ("finding", "transferred", "confirmed", "manager", [], True),
    ("finding", "transferred", "disputed", "owner", ["reason"], True),
    ("finding", "transferred", "disputed", "manager", ["reason"], True),
    ("finding", "confirmed", "completed", "admin", [], True),
    ("finding", "confirmed", "completed", "superadmin", [], True),
    ("finding", "disputed", "on_review", "admin", ["reason"], False),
    ("finding", "disputed", "on_review", "superadmin", ["reason"], False),
    # Вознаграждение
    ("reward", "claimed", "under_review", "admin", [], False),
    ("reward", "claimed", "under_review", "superadmin", [], False),
    ("reward", "under_review", "approved", "admin", [], True),
    ("reward", "under_review", "approved", "superadmin", [], True),
    ("reward", "under_review", "rejected", "admin", ["reason"], True),
    ("reward", "under_review", "rejected", "superadmin", ["reason"], True),
    ("reward", "under_review", "disputed", "admin", ["reason"], True),
    ("reward", "under_review", "disputed", "superadmin", ["reason"], True),
    ("reward", "disputed", "under_review", "admin", [], False),
    ("reward", "disputed", "under_review", "superadmin", [], False),
    ("reward", "disputed", "approved", "admin", [], True),
    ("reward", "disputed", "approved", "superadmin", [], True),
    ("reward", "disputed", "rejected", "admin", ["reason"], True),
    ("reward", "disputed", "rejected", "superadmin", ["reason"], True),
    ("reward", "approved", "paid", "admin", ["document"], True),
    ("reward", "approved", "paid", "superadmin", ["document"], True),
    ("reward", "approved", "closed", "admin", ["reason"], True),
    ("reward", "approved", "closed", "superadmin", ["reason"], True),
    ("reward", "rejected", "closed", "admin", [], True),
    ("reward", "rejected", "closed", "superadmin", [], True),
    ("reward", "paid", "closed", "admin", [], True),
    ("reward", "paid", "closed", "superadmin", [], True),
]


def seed_transitions(db: Session) -> None:
    if db.query(StatusTransition).count() > 0:
        return
    for entity, frm, to, role, required, notify in TRANSITIONS:
        db.add(StatusTransition(entity=entity, from_status=frm, to_status=to, role=role,
                                required_fields=required, notification=notify))
    db.flush()


def actor_roles(user, membership=None) -> list[str]:
    """Все допустимые ключи роли для пользователя в данном контексте."""
    roles: list[str] = []
    if user is not None:
        if user.role in ("admin", "superadmin"):
            roles.append(user.role)
        if user.role == "agent":
            roles.append("agent")
    if membership is not None:
        roles.append(membership.role)
    return roles


def can_transition(db: Session, entity: str, from_status: str, to_status: str,
                   role_keys: Iterable[str], provided: dict | None = None) -> StatusTransition:
    roles = list(role_keys)
    rows = (
        db.query(StatusTransition)
        .filter(StatusTransition.entity == entity,
                StatusTransition.from_status == from_status,
                StatusTransition.to_status == to_status,
                StatusTransition.role.in_(roles))
        .all()
    )
    if not rows:
        raise TransitionError(
            f"Переход {entity}: {from_status} → {to_status} не разрешён для вашей роли"
        )
    provided = provided or {}
    for row in rows:
        missing = [f for f in (row.required_fields or []) if not str(provided.get(f) or "").strip()]
        if not missing:
            return row
    need = sorted({f for row in rows for f in (row.required_fields or [])})
    raise TransitionError("Для перехода обязательно укажите: " + ", ".join(need))


def transition(db: Session, entity: str, obj, to_status: str, role_keys: Iterable[str],
               provided: dict | None = None) -> StatusTransition:
    row = can_transition(db, entity, obj.status, to_status, role_keys, provided)
    obj.status = to_status
    return row
