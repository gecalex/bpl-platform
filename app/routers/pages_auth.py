"""Регистрация, SMS-подтверждение, вход, восстановление пароля, согласия, документы."""
from __future__ import annotations

import re
from datetime import timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth import csrf_protect, get_user, require_user
from app.config import get_settings
from app.constants import CONSENT_KINDS, CONSENT_LABELS
from app.db import get_db
from app.models import (
    AuditEvent,
    ConsentAcceptance,
    ConsentVersion,
    Organization,
    OrganizationMember,
    Subscription,
    User,
)
from app.security import (
    add_flash,
    hash_password,
    login_session,
    logout_session,
    new_token,
    normalize_phone,
    verify_password,
)
from app.services.audit import audit, client_ip
from app.services.email import send_email
from app.services.ids import next_public_id
from app.services.sms import (
    SmsCooldown,
    SmsError,
    SmsLocked,
    last_code_from_outbox,
    latest_code,
    send_code,
    verify_code,
)
from app.services.settings import get_int_setting, get_setting
from app.templating import render
from app.timeutil import MSK, as_utc, now_utc

router = APIRouter()
EMAIL_RX = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")


def safe_next(value: str | None, default: str) -> str:
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return default

def _login_failures(db: Session, phone_norm: str, user: User | None) -> int:
    """Сколько неверных попыток входа по этому телефону за окно блокировки (после последнего успеха)."""
    window = get_int_setting(db, "login_lock_minutes", 15)
    since = now_utc() - timedelta(minutes=window)
    q = db.query(AuditEvent).filter(
        AuditEvent.action == "auth.login_failed",
        AuditEvent.at >= since,
    )
    if user is not None:
        last_ok = (
            db.query(AuditEvent)
            .filter(
                AuditEvent.action == "auth.login",
                AuditEvent.actor_id == user.id,
                AuditEvent.at >= since,
            )
            .order_by(AuditEvent.id.desc())
            .first()
        )
        if last_ok is not None:
            q = q.filter(AuditEvent.at > last_ok.at)
    rows = q.order_by(AuditEvent.id.desc()).limit(500).all()
    return sum(1 for ev in rows if (ev.after or {}).get("phone") == phone_norm)


def _login_lock_message(db: Session) -> str:
    minutes = get_int_setting(db, "login_lock_minutes", 15)
    return f"Слишком много неверных попыток входа. Повторите через {minutes} мин."



def _demo_sms(db: Session, phone: str | None, purpose: str) -> dict | None:
    """Демо-стенд: вернуть актуальный SMS-код из заглушки, чтобы показать его на странице.

    В production-режиме (``demo_mode`` выключен) всегда None: код не покидает SMS-канал.
    Код не показывается, если он уже использован, истёк или ввод временно заблокирован.
    """
    if not get_settings().demo_mode or not phone:
        return None
    row = latest_code(db, phone, purpose)
    now = now_utc()
    if row is None or row.consumed_at is not None:
        return None
    if row.attempts >= row.max_attempts or (row.locked_until and row.locked_until > now):
        return None
    if row.expires_at <= now:
        return None
    code = last_code_from_outbox(phone, purpose)
    if not code:
        return None
    minutes = max(1, int((row.expires_at - now).total_seconds() // 60))
    return {
        "code": code,
        "expires_msk": as_utc(row.expires_at).astimezone(MSK).strftime("%H:%M МСК"),
        "minutes": minutes,
    }


def home_for(user: User) -> str:
    if user.role == "agent":
        return "/agent/findings"
    if user.role == "customer":
        return "/customer/listings"
    return "/admin"


def _current_consents(db: Session) -> list[ConsentVersion]:
    return (
        db.query(ConsentVersion)
        .filter(ConsentVersion.is_current.is_(True))
        .order_by(ConsentVersion.kind)
        .all()
    )


def _record_acceptance(
    db: Session, user: User, version: ConsentVersion, ip: str | None
) -> ConsentAcceptance | None:
    """Записать принятие редакции; вернуть новую запись или None, если уже принято."""
    exists = (
        db.query(ConsentAcceptance)
        .filter(ConsentAcceptance.user_id == user.id, ConsentAcceptance.version_id == version.id)
        .first()
    )
    if exists is not None:
        return None
    acceptance = ConsentAcceptance(
        user_id=user.id, version_id=version.id, accepted_at=now_utc(), ip=ip
    )
    db.add(acceptance)
    db.flush()
    return acceptance


def _audit_acceptance(
    db: Session, user: User, version: ConsentVersion, acceptance: ConsentAcceptance, request: Request
) -> None:
    """Событие журнала на каждое реально записанное согласие (с версией и временем)."""
    audit(
        db, user, "consent.accept", "consent", f"{version.kind}:{version.version}",
        after={
            "kind": version.kind,
            "version": version.version,
            "accepted_at": acceptance.accepted_at,
        },
        request=request,
    )


@router.get("/register")
def register_page(request: Request):
    if get_user(request):
        return RedirectResponse(home_for(get_user(request)), status_code=303)
    return render(request, "public/register.html", form=None, demo_mode=get_settings().demo_mode)


@router.post("/register", dependencies=[Depends(csrf_protect)])
async def register_submit(
    request: Request,
    db: Session = Depends(get_db),
    role: str = Form("agent"),
    name: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    password: str = Form(""),
    password2: str = Form(""),
    org_name: str = Form(""),
    inn: str = Form(""),
    agree_rules: str = Form(""),
    agree_privacy: str = Form(""),
    agree_rewards: str = Form(""),
):
    form = dict(role=role, name=name, phone=phone, email=email, org_name=org_name, inn=inn)
    errors: list[str] = []
    if role not in ("agent", "customer"):
        errors.append("Выберите роль: агент или заказчик.")
    name = (name or "").strip()
    if len(name) < 2:
        errors.append("Укажите имя (не короче 2 символов).")
    try:
        phone_norm = normalize_phone(phone)
    except ValueError as exc:
        phone_norm = ""
        errors.append(str(exc))
    email_norm = (email or "").strip().lower()
    if email_norm and not EMAIL_RX.match(email_norm):
        errors.append("Укажите корректный email или оставьте поле пустым.")
    if len(password or "") < 8:
        errors.append("Пароль должен быть не короче 8 символов.")
    if password != password2:
        errors.append("Пароли не совпадают.")
    if not (agree_rules and agree_privacy and agree_rewards):
        errors.append("Нужны согласия с правилами, политикой ПДн и условиями вознаграждений.")
    if role == "customer" and len((org_name or "").strip()) < 2:
        errors.append("Для заказчика укажите название организации.")
    if phone_norm and db.query(User).filter(User.phone == phone_norm).first():
        errors.append("Этот телефон уже зарегистрирован. Войдите или восстановите пароль.")
    if errors:
        for e in errors:
            add_flash(request, "error", e)
        return render(request, "public/register.html", form=form, demo_mode=get_settings().demo_mode,
                      status_code=422)

    user = User(
        public_id=next_public_id(db, "agent" if role == "agent" else "staff"),
        role=role,
        phone=phone_norm,
        email=email_norm or None,
        password_hash=hash_password(password),
        name=name[:160],
        home_region=None,
    )
    db.add(user)
    db.flush()
    if role == "customer":
        org = Organization(
            public_id=next_public_id(db, "organization"),
            name=(org_name or "").strip()[:200],
            inn=(inn or "").strip() or None,
            contact_person=name[:200],
            contact_phone=phone_norm,
            contact_email=email_norm or None,
        )
        db.add(org)
        db.flush()
        db.add(OrganizationMember(
            public_id=user.public_id,
            organization_id=org.id,
            user_id=user.id,
            role="owner",
            view_reward_amounts=True,
        ))
    ip = client_ip(request)
    for version in _current_consents(db):
        acceptance = _record_acceptance(db, user, version, ip)
        if acceptance is not None:
            _audit_acceptance(db, user, version, acceptance, request)
    audit(db, user, "auth.register", "user", user.public_id,
          after={"role": role, "phone": user.phone, "name": user.name}, request=request)
    db.commit()

    try:
        send_code(db, phone_norm, "register")
        db.commit()
    except SmsError as exc:
        db.rollback()
        add_flash(request, "error", str(exc))
        return RedirectResponse("/register", status_code=303)
    request.session["pending_uid"] = user.id
    add_flash(request, "info", "Аккаунт создан. Мы отправили SMS с кодом подтверждения.")
    return RedirectResponse("/verify", status_code=303)


@router.get("/verify")
def verify_page(request: Request, db: Session = Depends(get_db)):
    uid = request.session.get("pending_uid")
    if not uid:
        add_flash(request, "warning", "Сначала зарегистрируйтесь или войдите.")
        return RedirectResponse("/login", status_code=303)
    user = db.get(User, int(uid))
    if user is None:
        request.session.pop("pending_uid", None)
        return RedirectResponse("/register", status_code=303)
    return render(request, "public/verify.html", phone=user.phone, purpose="register",
                  demo_code=_demo_sms(db, user.phone, "register"),
                  demo_mode=get_settings().demo_mode)


@router.post("/verify", dependencies=[Depends(csrf_protect)])
def verify_submit(request: Request, code: str = Form(""), db: Session = Depends(get_db)):
    uid = request.session.get("pending_uid")
    if not uid:
        return RedirectResponse("/login", status_code=303)
    user = db.get(User, int(uid))
    if user is None:
        request.session.pop("pending_uid", None)
        return RedirectResponse("/register", status_code=303)
    try:
        verify_code(db, user.phone, "register", code)
    except SmsError as exc:
        # фиксируем счётчик неверных попыток/блокировку (verify_code уже изменил запись)
        db.commit()
        add_flash(request, "error", str(exc))
        return RedirectResponse("/verify", status_code=303)
    user.phone_verified_at = now_utc()
    audit(db, user, "auth.phone_verified", "user", user.public_id, request=request)
    db.commit()
    request.session.pop("pending_uid", None)
    login_session(request, user.id)
    add_flash(request, "success", "Телефон подтверждён. Добро пожаловать!")
    return RedirectResponse(home_for(user), status_code=303)


@router.post("/verify/resend", dependencies=[Depends(csrf_protect)])
def verify_resend(request: Request, db: Session = Depends(get_db)):
    uid = request.session.get("pending_uid")
    if not uid:
        return RedirectResponse("/login", status_code=303)
    user = db.get(User, int(uid))
    if user is None:
        return RedirectResponse("/register", status_code=303)
    try:
        send_code(db, user.phone, "register")
        db.commit()
        add_flash(request, "info", "Код отправлен повторно.")
    except SmsError as exc:
        db.rollback()
        add_flash(request, "error", str(exc))
    return RedirectResponse("/verify", status_code=303)


@router.get("/login")
def login_page(request: Request, next: str = ""):
    user = get_user(request)
    if user:
        return RedirectResponse(safe_next(next, home_for(user)), status_code=303)
    return render(request, "public/login.html", next=next)


@router.post("/login", dependencies=[Depends(csrf_protect)])
def login_submit(request: Request, db: Session = Depends(get_db), phone: str = Form(""), password: str = Form(""),
                 next: str = Form("")):
    try:
        phone_norm = normalize_phone(phone)
    except ValueError:
        add_flash(request, "error", "Неверный телефон или пароль.")
        return RedirectResponse("/login", status_code=303)
    user = db.query(User).filter(User.phone == phone_norm).first()
    max_attempts = get_int_setting(db, "login_max_attempts", 5)
    if _login_failures(db, phone_norm, user) >= max_attempts:
        audit(db, None, "auth.login_locked", "user", None,
              after={"phone": phone_norm, "minutes": get_int_setting(db, "login_lock_minutes", 15)},
              request=request)
        db.commit()
        add_flash(request, "error", _login_lock_message(db))
        return RedirectResponse("/login", status_code=303)
    if user is None or not verify_password(password, user.password_hash):
        audit(db, None, "auth.login_failed", "user", None, after={"phone": phone_norm}, request=request)
        db.flush()
        if _login_failures(db, phone_norm, user) >= max_attempts:
            audit(db, None, "auth.login_locked", "user", None,
                  after={"phone": phone_norm, "minutes": get_int_setting(db, "login_lock_minutes", 15)},
                  request=request)
            db.commit()
            add_flash(request, "error", _login_lock_message(db))
            return RedirectResponse("/login", status_code=303)
        db.commit()
        add_flash(request, "error", "Неверный телефон или пароль.")
        return RedirectResponse("/login", status_code=303)
    if user.is_blocked:
        add_flash(request, "error", "Учётная запись заблокирована. Обратитесь к администрации.")
        return RedirectResponse("/login", status_code=303)
    if user.phone_verified_at is None:
        request.session["pending_uid"] = user.id
        try:
            send_code(db, user.phone, "register")
            db.commit()
            add_flash(request, "info", "Подтвердите телефон: мы отправили SMS с кодом.")
        except SmsError as exc:
            db.rollback()
            add_flash(request, "error", str(exc))
        return RedirectResponse("/verify", status_code=303)
    user.last_login_at = now_utc()
    audit(db, user, "auth.login", "user", user.public_id, request=request)
    db.commit()
    login_session(request, user.id)
    add_flash(request, "success", f"Здравствуйте, {user.name}!")
    return RedirectResponse(safe_next(next, home_for(user)), status_code=303)


@router.post("/logout", dependencies=[Depends(csrf_protect)])
def logout_submit(request: Request, db: Session = Depends(get_db)):
    user = get_user(request)
    if user:
        audit(db, user, "auth.logout", "user", user.public_id, request=request)
        db.commit()
    logout_session(request)
    return RedirectResponse("/", status_code=303)


@router.get("/forgot")
def forgot_page(request: Request):
    return render(request, "public/forgot.html")


@router.post("/forgot", dependencies=[Depends(csrf_protect)])
def forgot_submit(request: Request, phone: str = Form(""), db: Session = Depends(get_db)):
    try:
        phone_norm = normalize_phone(phone)
    except ValueError:
        add_flash(request, "error", "Укажите корректный телефон.")
        return RedirectResponse("/forgot", status_code=303)
    user = db.query(User).filter(User.phone == phone_norm).first()
    request.session["reset_phone"] = phone_norm
    if user is not None:
        try:
            send_code(db, phone_norm, "reset")
            db.commit()
            add_flash(request, "info", "Если номер зарегистрирован, мы отправили код. Введите его ниже.")
        except SmsError as exc:
            db.rollback()
            add_flash(request, "error", str(exc))
            return RedirectResponse("/forgot", status_code=303)
    else:
        add_flash(request, "info", "Если номер зарегистрирован, мы отправили код. Введите его ниже.")
    return RedirectResponse("/reset", status_code=303)


@router.get("/reset")
def reset_page(request: Request, db: Session = Depends(get_db)):
    phone = request.session.get("reset_phone", "")
    return render(request, "public/reset.html", phone=phone,
                  demo_code=_demo_sms(db, phone or None, "reset"),
                  demo_mode=get_settings().demo_mode)


@router.post("/reset", dependencies=[Depends(csrf_protect)])
def reset_submit(request: Request, db: Session = Depends(get_db), phone: str = Form(""), code: str = Form(""),
                 password: str = Form(""), password2: str = Form("")):
    try:
        phone_norm = normalize_phone(phone)
    except ValueError:
        add_flash(request, "error", "Укажите корректный телефон.")
        return RedirectResponse("/reset", status_code=303)
    user = db.query(User).filter(User.phone == phone_norm).first()
    if user is None:
        add_flash(request, "error", "Не удалось сбросить пароль. Проверьте номер и код.")
        return RedirectResponse("/reset", status_code=303)
    if len(password or "") < 8:
        add_flash(request, "error", "Пароль должен быть не короче 8 символов.")
        return RedirectResponse("/reset", status_code=303)
    if password != password2:
        add_flash(request, "error", "Пароли не совпадают.")
        return RedirectResponse("/reset", status_code=303)
    try:
        verify_code(db, phone_norm, "reset", code)
    except SmsError as exc:
        db.commit()
        add_flash(request, "error", str(exc))
        return RedirectResponse("/reset", status_code=303)
    user.password_hash = hash_password(password)
    user.last_login_at = now_utc()
    audit(db, user, "auth.password_reset", "user", user.public_id, request=request)
    db.commit()
    request.session.pop("reset_phone", None)
    add_flash(request, "success", "Пароль изменён. Войдите с новым паролем.")
    return RedirectResponse("/login", status_code=303)


@router.get("/consent")
def consent_page(request: Request, db: Session = Depends(get_db)):
    user = require_user(request)
    versions = _current_consents(db)
    rows = (
        db.query(ConsentAcceptance, ConsentVersion)
        .join(ConsentVersion, ConsentAcceptance.version_id == ConsentVersion.id)
        .filter(ConsentAcceptance.user_id == user.id)
        .order_by(ConsentAcceptance.accepted_at.desc(), ConsentAcceptance.id.desc())
        .all()
    )
    accepted = {version.id: acceptance for acceptance, version in rows}
    accepted_rows = [{"acceptance": acceptance, "version": version} for acceptance, version in rows]
    pending = [v for v in versions if v.id not in accepted]
    return render(request, "public/consent.html", versions=versions, pending=pending,
                  accepted=accepted, accepted_ids=set(accepted),
                  accepted_rows=accepted_rows)


@router.post("/consent", dependencies=[Depends(csrf_protect)])
async def consent_submit(request: Request, db: Session = Depends(get_db)):
    user = require_user(request)
    form = await request.form()
    ip = client_ip(request)
    versions = _current_consents(db)
    for v in versions:
        if form.get(f"agree_{v.id}"):
            acceptance = _record_acceptance(db, user, v, ip)
            if acceptance is not None:
                _audit_acceptance(db, user, v, acceptance, request)
    db.commit()
    add_flash(request, "success", "Согласия сохранены.")
    return RedirectResponse("/", status_code=303)


@router.get("/docs/{kind}")
def doc_page(kind: str, request: Request, db: Session = Depends(get_db)):
    if kind not in CONSENT_KINDS:
        raise HTTPException(status_code=404, detail="Документ не найден")
    version = (
        db.query(ConsentVersion)
        .filter(ConsentVersion.kind == kind, ConsentVersion.is_current.is_(True))
        .first()
    )
    if version is None:
        raise HTTPException(status_code=404, detail="Документ не найден")
    return render(request, "public/doc.html", version_obj=version, title=CONSENT_LABELS.get(kind, version.title))


@router.get("/help")
def help_page(request: Request, db: Session = Depends(get_db)):
    return render(request, "public/help.html", contact_admin=get_setting(db, "contact_admin"))


@router.get("/unsubscribe/{token}")
def unsubscribe(token: str, request: Request, db: Session = Depends(get_db)):
    sub = db.query(Subscription).filter(Subscription.unsubscribe_token == token).first()
    if sub is None:
        return render(request, "public/unsubscribed.html", ok=False, email=None, status_code=404)
    if sub.unsubscribed_at is None:
        sub.unsubscribed_at = now_utc()
        sub.is_confirmed = False
        audit(db, None, "subscription.unsubscribe", "subscription", f"SB-{sub.id}",
              related_ids=[sub.user_id], request=request)
        db.commit()
    return render(request, "public/unsubscribed.html", ok=True, email=sub.email)


@router.get("/subscriptions/confirm/{token}")
def confirm_subscription(token: str, request: Request, db: Session = Depends(get_db)):
    sub = db.query(Subscription).filter(Subscription.confirm_token == token).first()
    user = get_user(request)
    if sub is None:
        add_flash(request, "error", "Ссылка подтверждения недействительна.")
        return RedirectResponse("/", status_code=303)
    if not sub.is_confirmed and sub.unsubscribed_at is None:
        sub.is_confirmed = True
        sub.consent_confirmed = True
        sub.confirmed_at = now_utc()
        audit(db, user, "subscription.confirm", "subscription", f"SB-{sub.id}",
              related_ids=[sub.user_id], request=request)
        db.commit()
        add_flash(request, "success", "Подписка подтверждена. Дайджест будет приходить на указанный email.")
    elif sub.unsubscribed_at is not None:
        add_flash(request, "warning", "Подписка была отменена. Оформите её заново в личном кабинете.")
    else:
        add_flash(request, "info", "Подписка уже подтверждена.")
    return RedirectResponse("/agent/subscriptions" if user and user.role == "agent" else "/", status_code=303)
