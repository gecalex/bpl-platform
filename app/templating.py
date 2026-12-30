"""Jinja2-шаблоны: рендер с общим контекстом (пользователь, flash, CSRF, права)."""
from __future__ import annotations

from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.auth import get_admin_permissions
from app.config import get_settings
from app.constants import (
    ADMIN_PERM_LABELS,
    CONSENT_LABELS,
    FINDING_STATUS_LABELS,
    GRANT_SCOPE_LABELS,
    LISTING_STATUS_LABELS,
    ORG_VERIFY_LABELS,
    REWARD_STATUS_LABELS,
    TICKET_FLOW_LABELS,
)
from app.regions import REGIONS, REGION_NAMES
from app.security import mask_phone, pop_flashes, session_csrf
from app.timeutil import fmt_both, fmt_date, fmt_utc, now_utc

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.filters.update(fmt_utc=fmt_utc, fmt_both=fmt_both, fmt_date=fmt_date, mask_phone=mask_phone)


def _static_version() -> str:
    """Версия статики для cache-busting: mtime app.js/app.css на старте процесса."""
    static_dir = Path(__file__).resolve().parent / "static"
    try:
        return str(max(int((static_dir / name).stat().st_mtime) for name in ("app.js", "app.css")))
    except OSError:
        return "1"


templates.env.globals.update(
    app_name="БПЛ — База предметов лизинга",
    static_version=_static_version(),
    LISTING_STATUS_LABELS=LISTING_STATUS_LABELS,
    FINDING_STATUS_LABELS=FINDING_STATUS_LABELS,
    REWARD_STATUS_LABELS=REWARD_STATUS_LABELS,
    ORG_VERIFY_LABELS=ORG_VERIFY_LABELS,
    TICKET_FLOW_LABELS=TICKET_FLOW_LABELS,
    ADMIN_PERM_LABELS=ADMIN_PERM_LABELS,
    GRANT_SCOPE_LABELS=GRANT_SCOPE_LABELS,
    CONSENT_LABELS=CONSENT_LABELS,
    REGIONS=REGIONS,
    REGION_NAMES=REGION_NAMES,
    now_utc=now_utc,
)


def render(request: Request, name: str, status_code: int = 200, **ctx):
    user = getattr(request.state, "user", None)
    membership = getattr(request.state, "membership", None)
    admin_perms: set[str] = getattr(request.state, "admin_perms", set())
    ctx.setdefault("user", user)
    ctx.setdefault("membership", membership)
    ctx.setdefault("admin_perms", admin_perms)
    ctx.setdefault("flash", pop_flashes(request))
    ctx.setdefault("csrf_token", session_csrf(request))
    ctx.setdefault("settings", get_settings())
    ctx.setdefault("current_path", request.url.path)
    return templates.TemplateResponse(request=request, name=name, context=ctx, status_code=status_code)
