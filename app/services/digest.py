"""Дайджесты: новые объявления для подписчиков и просроченные находки для админов.

Решения по контракту:
  * ``run_digest(db, period)`` берёт только подтверждённые подписки
    (``is_confirmed=True``, ``unsubscribed_at is None``) с непустым email и
    ``frequency == period``; окно — 24 часа для ``daily`` и 7 дней для ``weekly``
    по ``Listing.published_at`` (статус только ``published``).
  * Письмо уходит подписчику **только если** в окне есть хотя бы одно новое
    объявление в его регионах (пустой список регионов — все регионы). Подписки
    без новых объявлений писем не получают.
  * Тема письма — ``notification_templates["subscription_digest"]`` из настроек,
    запасная — «Новые объявления на БПЛ». Ссылки в теле абсолютные, от
    ``settings.public_base_url``: объявление ``/catalog/{PL}`` и отписка
    ``/unsubscribe/{unsubscribe_token}``.
  * Каждому получателю создаётся in-app ``Notification(kind="digest")`` (если
    пользователь существует) и одна запись аудита ``digest.send`` с
    ``actor=None`` на весь запуск.
  * Возвращаемый словарь: ``emails`` — реально отправленные письма;
    ``subscribers`` — число подходящих подписок за период (кандидатов);
    ``listings`` — число новых опубликованных объявлений в окне; ``period``.
  * ``run_admin_overdue_digest(db)`` ищет находки в статусах
    ``received/on_review/clarification_requested`` старше 24 часов по
    ``Finding.created_at`` и шлёт сводку администраторам/суперадминистраторам с
    email (админу нужно право ``findings``, суперадмин получает всегда),
    ``template="admin_overdue"``; аудит — ``digest.admin_overdue``.
  * Функции только ``flush``-ят изменения; фиксирует транзакцию вызывающий
    (CLI/тест делает ``db.commit()``).
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy.orm import Session

from app.config import get_settings
from app.constants import (
    FINDING_CLARIFICATION,
    FINDING_ON_REVIEW,
    FINDING_RECEIVED,
    FINDING_STATUS_LABELS,
    LISTING_PUBLISHED,
)
from app.models import AdminPermission, Finding, Listing, Subscription, User
from app.regions import REGION_BY_NAME, region_name
from app.services.audit import audit
from app.services.email import send_email
from app.services.notifications import notify
from app.services.settings import get_setting
from app.timeutil import now_utc

DEFAULT_DIGEST_SUBJECT = "Новые объявления на БПЛ"
DEFAULT_ADMIN_OVERDUE_SUBJECT = "БПЛ: находки, ожидающие решения более 24 часов"

PERIOD_WINDOWS = {
    "daily": timedelta(hours=24),
    "weekly": timedelta(days=7),
}
PERIOD_LABELS = {"daily": "сутки", "weekly": "7 дней"}

OVERDUE_FINDING_STATUSES = (
    FINDING_RECEIVED,
    FINDING_ON_REVIEW,
    FINDING_CLARIFICATION,
)
OVERDUE_AFTER = timedelta(hours=24)


def _template_subject(db: Session, key: str, default: str) -> str:
    templates = get_setting(db, "notification_templates", {}) or {}
    if isinstance(templates, dict):
        value = templates.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return default


def _region_slug(value: str | None) -> str:
    """Регион подписки/объявления к slug: принимаем и slug, и человеческое имя."""
    raw = (value or "").strip()
    if not raw:
        return ""
    if raw in REGION_BY_NAME:
        return REGION_BY_NAME[raw]["slug"]
    return raw


def _listing_region(listing: Listing) -> str:
    equipment = listing.equipment
    return _region_slug(equipment.region if equipment is not None else None)


def _listing_matches(listing: Listing, regions: list[str]) -> bool:
    wanted = {_region_slug(r) for r in regions if _region_slug(r)}
    if not wanted:
        return True
    return _listing_region(listing) in wanted


def _format_listing(listing: Listing, base_url: str) -> str:
    title = listing.public_title or listing.title
    region = region_name(listing.equipment.region) if listing.equipment is not None else ""
    suffix = f" ({region})" if region else ""
    return f"• {title}{suffix}\n  {base_url}/catalog/{listing.public_id}"


def _digest_body(listing_lines: list[str], base_url: str, unsubscribe_token: str,
                 period: str) -> str:
    label = PERIOD_LABELS.get(period, period)
    lines = "\n".join(listing_lines)
    return (
        "Здравствуйте!\n\n"
        f"Новые объявления на БПЛ за последние {label}:\n\n"
        f"{lines}\n\n"
        f"Отписаться от рассылки: {base_url}/unsubscribe/{unsubscribe_token}\n\n"
        "Вы получили это письмо, потому что подтвердили подписку на новые объявления БПЛ.\n"
    )


def run_digest(db: Session, period: str = "daily") -> dict:
    """Разослать дайджест новых объявлений подтверждённым подпискам за период.

    Письма уходят только подпискам, у которых в окне есть новые объявления в их
    регионах. Возвращает ``{"emails", "subscribers", "listings", "period"}``.
    """
    if period not in PERIOD_WINDOWS:
        raise ValueError("period должен быть 'daily' или 'weekly'")

    settings = get_settings()
    base_url = settings.public_base_url.rstrip("/")
    now = now_utc()
    cutoff = now - PERIOD_WINDOWS[period]

    listings = (
        db.query(Listing)
        .filter(
            Listing.status == LISTING_PUBLISHED,
            Listing.published_at.is_not(None),
            Listing.published_at >= cutoff,
        )
        .order_by(Listing.published_at.desc(), Listing.id.desc())
        .all()
    )

    subscriptions = (
        db.query(Subscription)
        .filter(
            Subscription.is_confirmed.is_(True),
            Subscription.unsubscribed_at.is_(None),
            Subscription.frequency == period,
            Subscription.email.is_not(None),
        )
        .order_by(Subscription.id.asc())
        .all()
    )
    eligible = [s for s in subscriptions if (s.email or "").strip()]

    subject = _template_subject(db, "subscription_digest", DEFAULT_DIGEST_SUBJECT)
    emails = 0
    notified_users: set[int] = set()
    for sub in eligible:
        matched = [listing for listing in listings if _listing_matches(listing, sub.regions or [])]
        if not matched:
            # Подписка без новых объявлений в её регионах письмо не получает.
            continue
        lines = [_format_listing(listing, base_url) for listing in matched]
        body = _digest_body(lines, base_url, sub.unsubscribe_token, period)
        row = send_email(
            db,
            sub.email.strip(),
            subject,
            body,
            template="subscription_digest",
            user_id=sub.user_id,
        )
        if row is not None:
            emails += 1
        user = db.get(User, sub.user_id) if sub.user_id else None
        if user is not None and user.id not in notified_users:
            notify(
                db,
                user,
                "digest",
                subject,
                f"Новых объявлений: {len(matched)}",
                link="/catalog",
            )
            notified_users.add(user.id)

    result = {
        "emails": emails,
        "subscribers": len(eligible),
        "listings": len(listings),
        "period": period,
    }
    audit(db, None, "digest.send", "digest", period, after=dict(result))
    return result


def _admin_recipients(db: Session) -> list[User]:
    """Администраторы с правом findings и суперадминистраторы — с непустым email."""
    admins = (
        db.query(User)
        .filter(
            User.role.in_(("admin", "superadmin")),
            User.is_blocked.is_(False),
            User.email.is_not(None),
        )
        .order_by(User.id.asc())
        .all()
    )
    out: list[User] = []
    for user in admins:
        if not (user.email or "").strip():
            continue
        if user.role == "admin":
            perm = db.query(AdminPermission).filter(AdminPermission.user_id == user.id).first()
            if not perm or "findings" not in (perm.permissions or []):
                continue
        out.append(user)
    return out


def run_admin_overdue_digest(db: Session) -> dict:
    """Сводка админам по находкам в работе старше 24 часов.

    Возвращает ``{"emails": n, "findings": n}``; письма — ``template="admin_overdue"``.
    """
    settings = get_settings()
    base_url = settings.public_base_url.rstrip("/")
    cutoff = now_utc() - OVERDUE_AFTER

    findings = (
        db.query(Finding)
        .filter(
            Finding.status.in_(OVERDUE_FINDING_STATUSES),
            Finding.created_at < cutoff,
        )
        .order_by(Finding.created_at.asc(), Finding.id.asc())
        .all()
    )
    recipients = _admin_recipients(db)
    subject = _template_subject(db, "admin_overdue", DEFAULT_ADMIN_OVERDUE_SUBJECT)

    emails = 0
    if findings:
        lines = []
        for finding in findings:
            listing = finding.listing
            title = ""
            if listing is not None:
                title = listing.public_title or listing.title
            status_label = FINDING_STATUS_LABELS.get(finding.status, finding.status)
            created = finding.created_at.strftime("%Y-%m-%d %H:%M") if finding.created_at else "—"
            lines.append(
                f"• {finding.public_id} — {title or '—'} — {status_label} — создана {created}\n"
                f"  {base_url}/admin/cases/{finding.public_id}"
            )
        body = (
            "Здравствуйте!\n\n"
            "Находки, ожидающие решения более 24 часов:\n\n"
            + "\n".join(lines)
            + f"\n\nВсего: {len(findings)}\n"
        )
        for admin in recipients:
            row = send_email(
                db,
                admin.email.strip(),
                subject,
                body,
                template="admin_overdue",
                user_id=admin.id,
            )
            if row is not None:
                emails += 1

    result = {"emails": emails, "findings": len(findings)}
    audit(db, None, "digest.admin_overdue", "digest", "admin_overdue", after=dict(result))
    return result
