"""Общие помощники тестов: CSRF, регистрация, вход, чтение SMS-кода, создание объявления."""
from __future__ import annotations

import re
from datetime import datetime

from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models import ConsentAcceptance, ConsentVersion, Organization, OrganizationMember, User
from app.security import normalize_phone
from app.services.sms import last_code_from_outbox

_CSRF_RX = re.compile(r'name="csrf_token" value="([^"]+)"')


def get_csrf(client, path: str = "/") -> str:
    html = client.get(path).text
    m = _CSRF_RX.search(html)
    assert m, f"CSRF token not found on {path}"
    return m.group(1)


def accept_current_consents(db: Session, user: User) -> None:
    """Зафиксировать согласия со всеми текущими редакциями (для служебных пользователей тестов)."""
    from app.timeutil import now_utc
    versions = db.query(ConsentVersion).filter(ConsentVersion.is_current.is_(True)).all()
    have = {a.version_id for a in db.query(ConsentAcceptance).filter(ConsentAcceptance.user_id == user.id).all()}
    for v in versions:
        if v.id not in have:
            db.add(ConsentAcceptance(user_id=user.id, version_id=v.id, accepted_at=now_utc()))


def post_form(client, path: str, data: dict, *, csrf_path: str = "/", follow: bool = False):
    payload = dict(data)
    payload["csrf_token"] = get_csrf(client, csrf_path)
    return client.post(path, data=payload, follow_redirects=follow)


def register(client, role: str = "agent", phone: str = "+79990000001", name: str = "Тест Тестов",
             password: str = "password123", email: str | None = None, org_name: str | None = None):
    phone = normalize_phone(phone)
    csrf = get_csrf(client, "/register")
    data = {
        "csrf_token": csrf, "role": role, "name": name, "phone": phone,
        "email": email or "", "password": password, "password2": password,
        "agree_rules": "1", "agree_privacy": "1", "agree_rewards": "1",
    }
    if role == "customer":
        data["org_name"] = org_name or "ООО Тест-Лизинг"
        data["inn"] = "7700000000"
    r = client.post("/register", data=data, follow_redirects=False)
    assert r.status_code == 303, (r.status_code, r.text[:500])
    if r.headers.get("location", "").startswith("/verify"):
        code = last_code_from_outbox(phone, "register")
        assert code, "SMS code not found in outbox"
        csrf2 = get_csrf(client, "/verify")
        r2 = client.post("/verify", data={"csrf_token": csrf2, "code": code}, follow_redirects=False)
        assert r2.status_code == 303, (r2.status_code, r2.text[:500])
        assert "login" not in r2.headers.get("location", ""), r2.headers.get("location")
        return r2
    return r


def login(client, phone: str, password: str = "password123"):
    csrf = get_csrf(client, "/login")
    r = client.post("/login", data={"csrf_token": csrf, "phone": phone, "password": password},
                    follow_redirects=False)
    assert r.status_code == 303
    return r


def user_by_phone(phone: str) -> User:
    with SessionLocal() as db:
        u = db.query(User).filter(User.phone == normalize_phone(phone)).first()
        assert u is not None
        return u


def org_of(user: User) -> Organization:
    with SessionLocal() as db:
        m = db.query(OrganizationMember).filter(OrganizationMember.user_id == user.id).first()
        assert m is not None
        return db.get(Organization, m.organization_id)


def add_staff(org: Organization, role: str = "manager", phone: str = "+79990000003",
              name: str = "Сотрудник", view_reward_amounts: bool = False) -> User:
    """Создать сотрудника организации (пароль password123) и вернуть User."""
    from app.services.ids import next_public_id
    from app.security import hash_password

    with SessionLocal() as db:
        org_db = db.get(Organization, org.id)
        u = User(public_id=next_public_id(db, "staff"), role="customer", phone=normalize_phone(phone),
                 email=f"{role}@example.test", password_hash=hash_password("password123"),
                 name=name, phone_verified_at=datetime.utcnow())
        db.add(u)
        db.flush()
        db.add(OrganizationMember(public_id=u.public_id, organization_id=org_db.id, user_id=u.id,
                                  role=role, view_reward_amounts=view_reward_amounts))
        db.flush()
        accept_current_consents(db, u)
        db.commit()
        return u


def verify_org_direct(org: Organization) -> None:
    from app.timeutil import now_utc
    with SessionLocal() as db:
        org_db = db.get(Organization, org.id)
        org_db.verification_status = "verified"
        org_db.verified_at = now_utc()
        db.commit()


def _customer_phone(client) -> str:
    """Телефон текущего залогиненного заказчика (по сессии TestClient)."""
    from app.security import normalize_phone
    from app.models import User as U
    with SessionLocal() as db:
        # В тестах у клиента один заказчик; берём последнего созданного customer.
        u = db.query(U).filter(U.role == "customer").order_by(U.id.desc()).first()
        assert u is not None
        return u.phone


def create_published_listing(client, *, title: str = "Экскаватор-погрузчик JCB 3CX", vin: str | None = "X1234567890123456",
                             plate: str | None = "А123ВС77", region: str = "moscow",
                             category: str = "Экскаваторы", brand: str = "JCB", model: str = "3CX",
                             reward_terms: str = "50 000 ₽ после подтверждения") -> str:
    """Заказчик создаёт объявление, админ публикует. Возвращает PL-ID."""
    from app.models import Listing
    from app.services.ids import next_public_id
    from app.services.settings import get_int_setting
    from app.services.files import validate_and_store

    csrf = get_csrf(client, "/customer/listings/new")
    data = {
        "csrf_token": csrf, "title": title, "description": "Техника в лизинге, розыск.",
        "public_title": title, "public_description": "Разыскивается лизинговая техника.",
        "reward_terms": reward_terms, "category": category, "brand": brand, "model": model,
        "year": "2021", "color": "жёлтый", "vin": vin or "", "factory_no": "FN-001",
        "plate": plate or "", "region": region,
    }
    r = client.post("/customer/listings/new", data=data, follow_redirects=False)
    assert r.status_code == 303, (r.status_code, r.text[:800])
    loc = r.headers["location"]
    pl_id = loc.rstrip("/").split("/")[-1]
    # для публикации нужна верифицированная организация (проверка — отдельный тест)
    verify_org_direct(org_of(user_by_phone(_customer_phone(client))))
    # отправить на модерацию
    csrf2 = get_csrf(client, f"/customer/listings/{pl_id}")
    r2 = client.post(f"/customer/listings/{pl_id}/submit", data={"csrf_token": csrf2}, follow_redirects=False)
    assert r2.status_code == 303, (r2.status_code, r2.text[:500])
    # опубликовать от имени админа
    publish_listing(pl_id)
    return pl_id


def make_admin(phone: str = "+79990000099", role: str = "superadmin", permissions: list[str] | None = None) -> User:
    from app.services.ids import next_public_id
    from app.security import hash_password

    with SessionLocal() as db:
        u = User(public_id=next_public_id(db, "staff"), role=role, phone=normalize_phone(phone),
                 email=f"{role}@example.test", password_hash=hash_password("password123"),
                 name="Администратор", phone_verified_at=datetime.utcnow())
        db.add(u)
        db.flush()
        if role == "admin" and permissions is not None:
            from app.models import AdminPermission
            db.add(AdminPermission(user_id=u.id, permissions=permissions))
        db.flush()
        accept_current_consents(db, u)
        db.commit()
        return u


def publish_listing(pl_id: str, admin_phone: str | None = None):
    """Опубликовать объявление отдельным админ-клиентом (по умолчанию superadmin)."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.models import User, Organization, Listing

    phone = admin_phone or "+79990000099"
    with SessionLocal() as db:
        if db.query(User).filter(User.phone == normalize_phone(phone)).first() is None:
            make_admin(phone)
    with TestClient(app) as admin:
        login(admin, phone)
        csrf = get_csrf(admin, "/admin/moderation/listings")
        r = admin.post(f"/admin/moderation/listings/{pl_id}/publish",
                       data={"csrf_token": csrf}, follow_redirects=False)
        assert r.status_code == 303, (r.status_code, r.text[:600])
    with SessionLocal() as db:
        listing = db.query(Listing).filter(Listing.public_id == pl_id).first()
        assert listing is not None
        assert listing.status == "published", listing.status
