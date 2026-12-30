"""In-app уведомления и email-рассылки по событиям."""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import AdminPermission, Notification, OrganizationMember, User
from app.services.email import send_email

DEFAULT_TEMPLATES = {
    "listing_published": "Объявление опубликовано",
    "finding_new": "Новая находка",
    "result_transferred": "Заказчику переданы результаты",
    "reward_decision": "Изменён статус вознаграждения",
    "subscription_digest": "Новые объявления в ваших регионах",
}


def notify(
    db: Session,
    user: User | int | None,
    kind: str,
    title: str,
    body: str | None = None,
    link: str | None = None,
    *,
    email: bool = False,
    email_template: str | None = None,
    subject: str | None = None,
) -> Notification | None:
    if user is None:
        return None
    if isinstance(user, int):
        user = db.get(User, user)
        if user is None:
            return None
    row = Notification(user_id=user.id, kind=kind, title=title[:240], body=body, link=link)
    db.add(row)
    db.flush()
    if email and user.email:
        send_email(
            db,
            user.email,
            subject or title[:300],
            body or title,
            template=email_template or kind,
            user_id=user.id,
        )
    return row


def notify_org(
    db: Session,
    organization_id: int,
    kind: str,
    title: str,
    body: str | None = None,
    link: str | None = None,
    *,
    roles: tuple[str, ...] | None = None,
    email: bool = False,
) -> list[Notification]:
    q = db.query(OrganizationMember).filter(OrganizationMember.organization_id == organization_id)
    if roles:
        q = q.filter(OrganizationMember.role.in_(roles))
    out: list[Notification] = []
    sent: set[int] = set()
    for m in q.all():
        if m.user_id in sent:
            continue
        sent.add(m.user_id)
        n = notify(db, m.user_id, kind, title, body, link, email=email)
        if n is not None:
            out.append(n)
    return out


def notify_admins(db: Session, permission: str | None, title: str, body: str | None = None,
                  link: str | None = None, *, exclude_user_id: int | None = None) -> list[Notification]:
    """Уведомить суперадминистраторов и администраторов с нужным правом."""
    q = db.query(User).filter(User.role.in_(("admin", "superadmin")), User.is_blocked.is_(False))
    out: list[Notification] = []
    for user in q.all():
        if exclude_user_id is not None and user.id == exclude_user_id:
            continue
        if user.role == "admin" and permission is not None:
            row = db.query(AdminPermission).filter(AdminPermission.user_id == user.id).first()
            if not row or permission not in (row.permissions or []):
                continue
        n = notify(db, user, "admin", title, body, link)
        if n is not None:
            out.append(n)
    return out
