"""Настройки платформы (таблица settings + значения по умолчанию)."""
from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.constants import ADMIN_PERMS, CONSENT_KINDS, CONSENT_LABELS
from app.models import Setting, User

DEFAULTS: dict[str, Any] = {
    "sms_max_attempts": 5,
    "sms_lock_minutes": 15,
    "sms_code_ttl_minutes": 10,
    "sms_resend_cooldown_seconds": 60,
    "max_file_size_mb": 20,
    "max_files_per_finding": 20,
    "max_photos_per_listing": 30,
    "legal_basis": "Обеспечение безопасности платформы, рассмотрение споров и обращений (законный интерес)",
    "contact_admin": "Администрация БПЛ: admin@bpl.local, Telegram @bpl_admin",
    "notification_templates": {
        "listing_published": "Объявление опубликовано",
        "finding_new": "Новая находка",
        "result_transferred": "Заказчику переданы результаты",
        "reward_decision": "Изменён статус вознаграждения",
        "subscription_digest": "Новые объявления в ваших регионах",
    },
}

EDITABLE_SETTINGS = (
    "sms_max_attempts", "sms_lock_minutes", "sms_code_ttl_minutes", "sms_resend_cooldown_seconds",
    "max_file_size_mb", "max_files_per_finding", "max_photos_per_listing",
    "legal_basis", "contact_admin",
)


def get_setting(db: Session, key: str, default: Any = None) -> Any:
    row = db.get(Setting, key)
    if row is not None and row.value is not None:
        return row.value
    return DEFAULTS.get(key, default)


def set_setting(db: Session, key: str, value: Any, actor: User | None = None) -> Setting:
    row = db.get(Setting, key)
    if row is None:
        row = Setting(key=key, value=value, updated_by_id=actor.id if actor else None)
        db.add(row)
    else:
        row.value = value
        row.updated_by_id = actor.id if actor else None
    db.flush()
    return row


def get_int_setting(db: Session, key: str, fallback: int) -> int:
    try:
        return int(get_setting(db, key, fallback))
    except (TypeError, ValueError):
        return fallback


def bootstrap_defaults(db: Session) -> None:
    """Создать недостающие настройки и стартовые версии согласий."""
    from app.models import ConsentVersion
    from app.timeutil import now_utc

    for key, value in DEFAULTS.items():
        if db.get(Setting, key) is None:
            db.add(Setting(key=key, value=value))
    for kind in CONSENT_KINDS:
        current = (
            db.query(ConsentVersion)
            .filter(ConsentVersion.kind == kind, ConsentVersion.is_current.is_(True))
            .first()
        )
        if current is None:
            title = CONSENT_LABELS[kind]
            body = (
                f"{title} (редакция 1.0). Документ опубликован для платформы БПЛ. "
                "Текст фиксированный, последующие редакции публикует суперадминистратор; "
                "факт согласия с версией сохраняется в журнале."
            )
            db.add(ConsentVersion(kind=kind, version="1.0", title=title, body=body, is_current=True))
    db.flush()
