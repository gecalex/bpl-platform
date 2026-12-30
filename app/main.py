"""Точка входа FastAPI: middleware сессии, загрузка пользователя, роутеры, ошибки."""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import joinedload
from starlette.middleware.sessions import SessionMiddleware

from app import __version__
from app.auth import AuthRequired, ForbiddenError, get_admin_permissions
from app.config import get_settings
from app.db import SessionLocal, create_all, engine
from app.models import ConsentAcceptance, ConsentVersion, OrganizationMember, User
from app.security import add_flash, new_token
from app.services.audit import install_audit_triggers
from app.services.settings import bootstrap_defaults
from app.statuses import seed_transitions
from app.templating import render
from app.timeutil import now_utc

settings = get_settings()

PUBLIC_PREFIXES = ("/static/", "/healthz", "/consent", "/logout", "/unsubscribe/", "/subscriptions/confirm/", "/docs/", "/api/health")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


def init_db() -> None:
    create_all()
    install_audit_triggers(engine)
    with SessionLocal() as db:
        bootstrap_defaults(db)
        seed_transitions(db)
        db.commit()


app = FastAPI(title="БПЛ — База предметов лизинга", version=__version__, lifespan=lifespan)


def _pending_consents(db, user: User) -> list[ConsentVersion]:
    current = db.query(ConsentVersion).filter(ConsentVersion.is_current.is_(True)).all()
    accepted = {
        row[0]
        for row in db.query(ConsentAcceptance.version_id).filter(ConsentAcceptance.user_id == user.id).all()
    }
    return [c for c in current if c.id not in accepted]


@app.middleware("http")
async def load_user_middleware(request: Request, call_next):
    request.state.user = None
    request.state.membership = None
    request.state.admin_perms = set()
    if "session" in request.scope:
        request.session.setdefault("csrf", new_token())
        uid = request.session.get("uid")
        if uid:
            with SessionLocal() as db:
                user = db.get(User, int(uid))
                if user is None or user.is_blocked:
                    request.session.pop("uid", None)
                    if user is not None and user.is_blocked:
                        add_flash(request, "error", "Учётная запись заблокирована. Обратитесь к администрации.")
                else:
                    membership = (
                        db.query(OrganizationMember)
                        .options(joinedload(OrganizationMember.organization))
                        .filter(OrganizationMember.user_id == user.id)
                        .order_by(OrganizationMember.id.asc())
                        .first()
                    )
                    pending = _pending_consents(db, user)
                    if pending and not request.url.path.startswith(PUBLIC_PREFIXES):
                        if request.url.path.startswith("/api/"):
                            return JSONResponse({"detail": "Требуется актуальное согласие с документами"}, status_code=409)
                        add_flash(request, "warning", "Опубликованы новые редакции документов. Подтвердите согласие, чтобы продолжить.")
                        return RedirectResponse("/consent", status_code=303)
                    user_id = user.id
                    user_role = user.role
                    admin_perms = get_admin_permissions(db, user) if user_role in ("admin", "superadmin") else set()
                    request.state.user = user
                    request.state.membership = membership
                    request.state.admin_perms = admin_perms
                    request.state.user_id = user_id
    response = await call_next(request)
    return response


app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, max_age=settings.session_max_age,
                   same_site="lax", https_only=settings.cookie_secure)

app.mount("/static", StaticFiles(directory=str(Path(__file__).resolve().parent / "static")), name="static")


# ---- Роутеры (подключаются по мере готовности) ----
def _include_routers() -> None:
    from app.routers import api, files, pages_admin, pages_admin_cases, pages_admin_ops, pages_agent, pages_auth, pages_customer, pages_public, pages_rewards

    for mod in (pages_public, pages_auth, files, pages_agent, pages_customer, pages_rewards, pages_admin, pages_admin_cases, pages_admin_ops, api):
        app.include_router(mod.router)


_include_routers()


@app.get("/healthz")
def healthz():
    return {"status": "ok", "version": __version__, "time": now_utc().isoformat() + "Z"}


@app.exception_handler(AuthRequired)
async def auth_required_handler(request: Request, exc: AuthRequired):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "Требуется вход"}, status_code=401)
    add_flash(request, "warning", "Войдите, чтобы продолжить.")
    nxt = request.url.path
    if request.url.query:
        nxt += "?" + request.url.query
    return RedirectResponse(f"/login?next={nxt}", status_code=303)


@app.exception_handler(ForbiddenError)
async def forbidden_handler(request: Request, exc: ForbiddenError):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": str(exc)}, status_code=403)
    up = getattr(request.state, "user", None)
    try:
        return render(request, "errors/403.html", status_code=403, detail=str(exc), user=up)
    except Exception:
        return JSONResponse({"detail": str(exc)}, status_code=403)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    detail = exc.detail if isinstance(exc.detail, str) else "Ошибка запроса"
    if exc.status_code == 404:
        try:
            return render(request, "errors/404.html", status_code=404, user=getattr(request.state, "user", None))
        except Exception:
            return JSONResponse({"detail": detail}, status_code=404)
    try:
        return render(request, "errors/error.html", detail=detail, status_code=exc.status_code,
                      user=getattr(request.state, "user", None))
    except Exception:
        return JSONResponse({"detail": detail}, status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "Некорректные данные запроса"}, status_code=422)
    return render(request, "errors/error.html", detail="Некорректные данные запроса. Проверьте поля формы.",
                  status_code=422, user=getattr(request.state, "user", None))
