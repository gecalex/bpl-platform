"""Админ-ядро A: доступ, организации, модерация объявлений, пользователи."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.db import SessionLocal
from app.main import app
from app.models import AuditEvent, Listing, Notification, Organization, User
from app.security import normalize_phone
from app.timeutil import now_utc
from tests.helpers import (
    create_published_listing,
    get_csrf,
    login,
    make_admin,
    org_of,
    register,
    user_by_phone,
    verify_org_direct,
)


def _admin_client(role="superadmin", permissions=None, phone="+79990000099"):
    from tests.helpers import make_admin as mk
    with SessionLocal() as db:
        exists = db.query(User).filter(User.phone == normalize_phone(phone)).first() is not None
    if not exists:
        mk(phone, role=role, permissions=permissions)
    c = TestClient(app)
    login(c, phone)
    return c


def _customer_and_pending(client, phone="+79990000101", org_name="ООО Модерация-Тест", submit=False):
    register(client, role="customer", phone=phone, name="Заказчик Модерации", org_name=org_name)
    csrf = get_csrf(client, "/customer/listings/new")
    r = client.post("/customer/listings/new", data={
        "csrf_token": csrf, "title": "Экскаватор JCB 3CX", "description": "Техника в лизинге.",
        "public_title": "Экскаватор JCB 3CX", "public_description": "Разыскивается техника, регион Москва.",
        "reward_terms": "50 000 ₽", "category": "Экскаваторы", "brand": "JCB", "model": "3CX",
        "year": "2021", "color": "жёлтый", "vin": "X1234567890123456", "factory_no": "FN-777",
        "plate": "А123ВС77", "region": "moscow",
    }, follow_redirects=False)
    assert r.status_code == 303, (r.status_code, r.text[:500])
    pl = r.headers["location"].rstrip("/").split("/")[-1]
    if submit:
        verify_org_direct(org_of(user_by_phone(phone)))
        csrf2 = get_csrf(client, f"/customer/listings/{pl}")
        r2 = client.post(f"/customer/listings/{pl}/submit", data={"csrf_token": csrf2}, follow_redirects=False)
        assert r2.status_code == 303, (r2.status_code, r2.text[:500])
    return pl


def _submit_org_for_verification(org):
    with SessionLocal() as db:
        o = db.get(Organization, org.id)
        o.verification_status = "pending"
        o.verification_submitted_at = now_utc()
        db.commit()


def _audit_actions():
    with SessionLocal() as db:
        return [e.action for e in db.query(AuditEvent).order_by(AuditEvent.id).all()]


def test_guest_agent_and_limited_admin_access():
    c = TestClient(app)
    r = c.get("/admin", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")

    register(c, role="agent", phone="+79990000102", name="Агент Без Доступа")
    assert c.get("/admin").status_code == 403

    limited = _admin_client(role="admin", permissions=["listings"], phone="+79990000103")
    assert limited.get("/admin").status_code == 200
    assert limited.get("/admin/moderation/listings").status_code == 200
    assert limited.get("/admin/orgs").status_code == 403
    assert limited.get("/admin/users").status_code == 403
    assert "Организации" not in limited.get("/admin").text

    superadmin = _admin_client(phone="+79990000099")
    for path in ("/admin", "/admin/orgs", "/admin/moderation/listings", "/admin/users"):
        assert superadmin.get(path).status_code == 200, path


def test_org_verify_and_reject_with_reasons():
    cust = TestClient(app)
    _customer_and_pending(cust, phone="+79990000104", org_name="ООО Верификация")
    org = org_of(user_by_phone("+79990000104"))
    owner = user_by_phone("+79990000104")
    _submit_org_for_verification(org)

    admin = _admin_client(phone="+79990000099")
    assert "ООО Верификация" in admin.get("/admin/orgs").text

    csrf = get_csrf(admin, "/admin/orgs")
    r = admin.post(f"/admin/orgs/{org.public_id}/reject", data={"csrf_token": csrf, "reason": ""},
                   follow_redirects=True)
    assert "Укажите причину" in r.text
    with SessionLocal() as db:
        assert db.get(Organization, org.id).verification_status == "pending"

    csrf = get_csrf(admin, "/admin/orgs")
    r = admin.post(f"/admin/orgs/{org.public_id}/verify", data={"csrf_token": csrf}, follow_redirects=True)
    assert "подтверждена" in r.text
    with SessionLocal() as db:
        o = db.get(Organization, org.id)
        assert o.verification_status == "verified" and o.verified_at is not None
        notif = db.query(Notification).filter(Notification.user_id == owner.id, Notification.kind == "org_verified").first()
        assert notif is not None and notif.link == "/customer/profile"
    assert "org.verify" in _audit_actions()

    # повторная верификация — идемпотентно
    csrf = get_csrf(admin, "/admin/orgs")
    r = admin.post(f"/admin/orgs/{org.public_id}/verify", data={"csrf_token": csrf}, follow_redirects=True)
    assert "уже проверена" in r.text

    # отклонение с причиной
    cust2 = TestClient(app)
    _customer_and_pending(cust2, phone="+79990000105", org_name="ООО Отказ")
    org2 = org_of(user_by_phone("+79990000105"))
    _submit_org_for_verification(org2)
    admin = _admin_client(phone="+79990000099")
    csrf = get_csrf(admin, "/admin/orgs")
    r = admin.post(f"/admin/orgs/{org2.public_id}/reject", data={"csrf_token": csrf,
                                                                 "reason": "ИНН не подтверждён"},
                   follow_redirects=True)
    assert "отклонена" in r.text.lower()
    with SessionLocal() as db:
        o = db.get(Organization, org2.id)
        assert o.verification_status == "rejected"
        assert "ИНН" in o.verification_reason
    assert "org.reject" in _audit_actions()


def test_moderation_publish_guards_and_transitions():
    cust = TestClient(app)
    pl = _customer_and_pending(cust, phone="+79990000106", org_name="ООО Модерация", submit=True)
    org = org_of(user_by_phone("+79990000106"))
    owner = user_by_phone("+79990000106")
    admin = _admin_client(phone="+79990000099")

    # 1) организация не проверена — публикация запрещена
    with SessionLocal() as db:
        o = db.get(Organization, org.id)
        o.verification_status = "pending"
        db.commit()
    csrf = get_csrf(admin, f"/admin/moderation/listings/{pl}")
    r = admin.post(f"/admin/moderation/listings/{pl}/publish", data={"csrf_token": csrf}, follow_redirects=True)
    assert "не прошла проверку" in r.text
    with SessionLocal() as db:
        assert db.query(Listing).filter(Listing.public_id == pl).one().status == "pending_moderation"

    verify_org_direct(org)

    # 2) пустая публичная версия — запрещено
    with SessionLocal() as db:
        l = db.query(Listing).filter(Listing.public_id == pl).one()
        l.public_title = ""
        db.commit()
    csrf = get_csrf(admin, f"/admin/moderation/listings/{pl}")
    r = admin.post(f"/admin/moderation/listings/{pl}/publish", data={"csrf_token": csrf}, follow_redirects=True)
    assert "не заполнена публичная версия" in r.text
    with SessionLocal() as db:
        l = db.query(Listing).filter(Listing.public_id == pl).one()
        assert l.status == "pending_moderation"
        l.public_title = "Экскаватор JCB 3CX"
        db.commit()

    # 3) успешная публикация: нет причины, уведомление, аудит, ревизия
    csrf = get_csrf(admin, f"/admin/moderation/listings/{pl}")
    r = admin.post(f"/admin/moderation/listings/{pl}/publish", data={"csrf_token": csrf}, follow_redirects=True)
    assert "опубликовано" in r.text.lower()
    with SessionLocal() as db:
        l = db.query(Listing).filter(Listing.public_id == pl).one()
        assert l.status == "published" and l.published_at is not None
        notif = db.query(Notification).filter(Notification.user_id == owner.id, Notification.kind == "listing_published").first()
        assert notif is not None
    assert "listing.publish" in _audit_actions()

    # 4) pause без причины — ошибка
    csrf = get_csrf(admin, f"/admin/moderation/listings/{pl}")
    r = admin.post(f"/admin/moderation/listings/{pl}/pause", data={"csrf_token": csrf}, follow_redirects=True)
    assert "Укажите причину" in r.text
    with SessionLocal() as db:
        assert db.query(Listing).filter(Listing.public_id == pl).one().status == "published"

    # 5) pause → paused; resume → published; close → closed
    for action, expected in (("pause", "paused"), ("resume", "published"), ("close", "closed")):
        csrf = get_csrf(admin, f"/admin/moderation/listings/{pl}")
        r = admin.post(f"/admin/moderation/listings/{pl}/{action}",
                       data={"csrf_token": csrf, "reason": f"причина {action}"}, follow_redirects=True)
        assert r.status_code == 200
        with SessionLocal() as db:
            l = db.query(Listing).filter(Listing.public_id == pl).one()
            assert l.status == expected, (action, l.status)

    # 6) публикация из published/closed — запрещена
    csrf = get_csrf(admin, f"/admin/moderation/listings/{pl}")
    r = admin.post(f"/admin/moderation/listings/{pl}/publish", data={"csrf_token": csrf}, follow_redirects=True)
    assert "только объявление, находящееся на модерации" in r.text
    with SessionLocal() as db:
        assert db.query(Listing).filter(Listing.public_id == pl).one().status == "closed"
    actions = _audit_actions()
    for a in ("listing.pause", "listing.resume", "listing.close"):
        assert a in actions, a


def test_moderation_return_and_reject_require_reason():
    cust = TestClient(app)
    pl1 = _customer_and_pending(cust, phone="+79990000107", org_name="ООО Возврат", submit=True)
    admin = _admin_client(phone="+79990000099")
    for action in ("return", "reject"):
        csrf = get_csrf(admin, f"/admin/moderation/listings/{pl1}")
        r = admin.post(f"/admin/moderation/listings/{pl1}/{action}", data={"csrf_token": csrf},
                       follow_redirects=True)
        assert "Укажите причину" in r.text, action
        with SessionLocal() as db:
            assert db.query(Listing).filter(Listing.public_id == pl1).one().status == "pending_moderation"
    csrf = get_csrf(admin, f"/admin/moderation/listings/{pl1}")
    admin.post(f"/admin/moderation/listings/{pl1}/return",
               data={"csrf_token": csrf, "reason": "Добавьте фото и уточните VIN"}, follow_redirects=False)
    with SessionLocal() as db:
        l = db.query(Listing).filter(Listing.public_id == pl1).one()
        assert l.status == "returned" and "фото" in l.moderation_comment
    # заказчик может редактировать возвращённое и отправить снова
    csrf = get_csrf(cust, f"/customer/listings/{pl1}")
    r = cust.post(f"/customer/listings/{pl1}/submit", data={"csrf_token": csrf}, follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(Listing).filter(Listing.public_id == pl1).one().status == "pending_moderation"


def test_moderation_page_shows_contact_risk_and_masks():
    cust = TestClient(app)
    register(cust, role="customer", phone="+79990000108", name="Заказчик Риска", org_name="ООО Риск")
    csrf = get_csrf(cust, "/customer/listings/new")
    r = cust.post("/customer/listings/new", data={
        "csrf_token": csrf, "title": "Риск-объявление", "description": "Внутреннее описание.",
        "public_title": "Риск-объявление", "public_description": "Звоните +7 916 555-44-33 или пишите secret@risk.test",
        "reward_terms": "10 000 ₽", "category": "Экскаваторы", "brand": "CAT", "model": "320",
        "year": "2020", "color": "жёлтый", "vin": "RISKVIN1234567890", "factory_no": "FN-RISK",
        "plate": "В777ОР77", "region": "moscow",
    }, follow_redirects=False)
    pl = r.headers["location"].rstrip("/").split("/")[-1]
    admin = _admin_client(phone="+79990000099")
    page = admin.get(f"/admin/moderation/listings/{pl}")
    assert page.status_code == 200
    assert "найдены контакты" in page.text
    assert "+7 916 555-44-33" in page.text  # админ видит найденные контакты в предупреждении
    assert "secret@risk.test" in page.text
    # в публичном каталоге объявления нет (оно не опубликовано)
    assert "Риск-объявление" not in cust.get("/catalog").text


def test_users_block_unblock_and_guards():
    reg = TestClient(app)
    register(reg, role="agent", phone="+79990000109", name="Блокируемый Агент")
    target = user_by_phone("+79990000109")
    admin = _admin_client(phone="+79990000099")

    csrf = get_csrf(admin, "/admin/users")
    r = admin.post(f"/admin/users/{target.public_id}/block", data={"csrf_token": csrf, "reason": ""},
                   follow_redirects=True)
    assert "Укажите причину" in r.text
    with SessionLocal() as db:
        assert not db.get(User, target.id).is_blocked

    csrf = get_csrf(admin, "/admin/users")
    r = admin.post(f"/admin/users/{target.public_id}/block",
                   data={"csrf_token": csrf, "reason": "Нарушение правил"}, follow_redirects=True)
    assert "заблокирован" in r.text.lower()
    with SessionLocal() as db:
        u = db.get(User, target.id)
        assert u.is_blocked and u.block_reason == "Нарушение правил"

    csrf = get_csrf(admin, "/admin/users")
    r = admin.post(f"/admin/users/{target.public_id}/unblock", data={"csrf_token": csrf}, follow_redirects=True)
    assert "разблокирован" in r.text.lower()
    with SessionLocal() as db:
        assert not db.get(User, target.id).is_blocked
    assert "user.block" in _audit_actions() and "user.unblock" in _audit_actions()

    # суперадминистратора и себя блокировать нельзя
    sa = user_by_phone("+79990000099")
    csrf = get_csrf(admin, "/admin/users")
    r = admin.post(f"/admin/users/{sa.public_id}/block", data={"csrf_token": csrf, "reason": "x"},
                   follow_redirects=True)
    assert "Нельзя заблокировать" in r.text
    with SessionLocal() as db:
        assert not db.get(User, sa.id).is_blocked

    # без права users — 403
    limited = _admin_client(role="admin", permissions=["listings"], phone="+79990000110")
    csrf = get_csrf(limited, "/admin/moderation/listings")
    assert limited.post(f"/admin/users/{target.public_id}/block",
                        data={"csrf_token": csrf, "reason": "x"}).status_code == 403


def test_csrf_required_on_admin_posts():
    admin = _admin_client(phone="+79990000099")
    r = admin.post("/admin/moderation/listings/PL-000001/publish", data={})
    assert r.status_code == 400
    assert "CSRF" in r.text


def test_create_published_listing_helper_end_to_end():
    cust = TestClient(app)
    register(cust, role="customer", phone="+79990000111", name="Заказчик Хелпер", org_name="ООО Хелпер")
    pl = create_published_listing(cust)
    with SessionLocal() as db:
        l = db.query(Listing).filter(Listing.public_id == pl).one()
        assert l.status == "published"
    assert "Экскаватор-погрузчик JCB 3CX" in cust.get("/catalog").text
