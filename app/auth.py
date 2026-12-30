"""Зависимости: текущий пользователь, роли, организация, права, CSRF, гранты."""
from __future__ import annotations

import hmac
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.constants import ADMIN_PERMS
from app.db import get_db
from app.models import AdminPermission, Organization, OrganizationMember, SensitiveAccessGrant, User
from app.timeutil import now_utc

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


class AuthRequired(Exception):
    """HTML-маршрут без входа: обрабатывается редиректом на /login."""


class ForbiddenError(Exception):
    """Нет прав; обрабатывается страницей 403 или JSON 403."""


async def csrf_protect(request: Request) -> None:
    if request.method in SAFE_METHODS:
        return
    token = request.headers.get("x-csrf-token")
    if not token:
        ctype = request.headers.get("content-type", "")
        if "form" in ctype:
            try:
                form = await request.form()
                raw = form.get("csrf_token")
                token = str(raw) if raw is not None else None
            except Exception:
                token = None
    expected = request.session.get("csrf") if "session" in request.scope else None
    if not expected or not token or not hmac.compare_digest(str(token), str(expected)):
        raise HTTPException(status_code=400, detail="CSRF-токен отсутствует или неверен. Обновите страницу.")


def get_user(request: Request) -> User | None:
    return getattr(request.state, "user", None)


def require_user(request: Request) -> User:
    user = get_user(request)
    if user is None:
        raise AuthRequired()
    return user


def require_agent(request: Request) -> User:
    user = require_user(request)
    if user.role != "agent":
        raise ForbiddenError("Раздел доступен только агенту")
    return user


ACTIVE_ORG_SESSION_KEY = "active_org"


@dataclass
class OrgContext:
    user: User
    organization: Organization
    membership: OrganizationMember

    def can_view_rewards(self) -> bool:
        return self.membership.role == "owner" or bool(self.membership.view_reward_amounts)


def customer_memberships(
    db: Session, user: User
) -> list[tuple[OrganizationMember, Organization]]:
    """Все членства заказчика вместе с организациями (по возрастанию id)."""
    return (
        db.query(OrganizationMember, Organization)
        .join(Organization, OrganizationMember.organization_id == Organization.id)
        .filter(OrganizationMember.user_id == user.id)
        .order_by(OrganizationMember.id.asc())
        .all()
    )


def set_active_org(request: Request, organization_public_id: str | None) -> None:
    """Запомнить активную организацию заказчика в сессии (None — сбросить выбор)."""
    if "session" not in request.scope:
        return
    if organization_public_id:
        request.session[ACTIVE_ORG_SESSION_KEY] = organization_public_id
    else:
        request.session.pop(ACTIVE_ORG_SESSION_KEY, None)


def get_org_context(request: Request, db: Session) -> OrgContext:
    user = require_user(request)
    if user.role != "customer":
        raise ForbiddenError("Раздел доступен только заказчику")
    rows = customer_memberships(db, user)
    if not rows:
        raise ForbiddenError("Учётная запись не привязана к организации")
    active = request.session.get(ACTIVE_ORG_SESSION_KEY) if "session" in request.scope else None
    chosen: tuple[OrganizationMember, Organization] | None = None
    if active:
        for member, org in rows:
            # active_org хранит public_id организации; дополнительно принимаем
            # id/public_id членства, чтобы сессия переживала любые изменения.
            if (
                org.public_id == str(active)
                or str(member.id) == str(active)
                or member.public_id == str(active)
            ):
                chosen = (member, org)
                break
    if chosen is None:
        chosen = rows[0]
    membership, organization = chosen
    # Переключатель организаций в base.html. Пользователь в шаблоне — detached
    # объект из middleware, поэтому кладём срез организаций прямо в него.
    user.org_choices = [
        {
            "org_public_id": org.public_id,
            "org_name": org.name,
            "role": member.role,
            "active": member.id == membership.id,
        }
        for member, org in rows
    ]
    return OrgContext(user=user, organization=organization, membership=membership)


def require_customer(roles: tuple[str, ...] | None = None):
    """Зависимость: пользователь-заказчик с членством в организации."""

    def dep(request: Request, db: Session = Depends(get_db)) -> OrgContext:
        ctx = get_org_context(request, db)
        if roles and ctx.membership.role not in roles:
            raise ForbiddenError("Недостаточно прав сотрудника организации")
        return ctx

    return dep


def require_org_context(request: Request, db: Session, roles: tuple[str, ...] | None = None) -> OrgContext:
    ctx = get_org_context(request, db)
    if roles and ctx.membership.role not in roles:
        raise ForbiddenError("Недостаточно прав сотрудника организации")
    return ctx


def get_admin_permissions(db: Session, user: User) -> set[str]:
    if user.role == "superadmin":
        return set(ADMIN_PERMS)
    if user.role != "admin":
        return set()
    row = db.query(AdminPermission).filter(AdminPermission.user_id == user.id).first()
    return set((row.permissions or []) if row else [])


def require_admin(permission: str | None = None):
    def dep(request: Request, db: Session = Depends(get_db)) -> User:
        user = require_user(request)
        if user.role not in ("admin", "superadmin"):
            raise ForbiddenError("Раздел доступен только администратору")
        if user.role == "admin" and permission is not None:
            if permission not in get_admin_permissions(db, user):
                raise ForbiddenError(f"Нет права администратора: {permission}")
        return user

    return dep


def require_admin_any(*permissions: str):
    """Администратор с любым из перечисленных прав (суперадмин — всегда)."""

    def dep(request: Request, db: Session = Depends(get_db)) -> User:
        user = require_user(request)
        if user.role == "superadmin":
            return user
        if user.role != "admin":
            raise ForbiddenError("Раздел доступен только администратору")
        have = get_admin_permissions(db, user)
        if permissions and not (have & set(permissions)):
            raise ForbiddenError("Нет права администратора для этого раздела")
        return user

    return dep


def require_superadmin(request: Request) -> User:
    user = require_user(request)
    if user.role != "superadmin":
        raise ForbiddenError("Действие доступно только суперадминистратору")
    return user


def active_grant(db: Session, admin_id: int, scope: str) -> SensitiveAccessGrant | None:
    now = now_utc()
    return (
        db.query(SensitiveAccessGrant)
        .filter(
            SensitiveAccessGrant.admin_id == admin_id,
            SensitiveAccessGrant.scope == scope,
            SensitiveAccessGrant.revoked_at.is_(None),
            SensitiveAccessGrant.expires_at > now,
        )
        .order_by(SensitiveAccessGrant.id.desc())
        .first()
    )


def require_sensitive_grant(scope: str):
    def dep(request: Request, db: Session = Depends(get_db)) -> User:
        user = require_user(request)
        if user.role == "superadmin":
            return user
        if user.role != "admin":
            raise ForbiddenError("Доступ к чувствительным данным запрещён")
        if active_grant(db, user.id, scope) is None:
            raise ForbiddenError("Нет действующего гранта доступа к чувствительным данным")
        return user

    return dep
