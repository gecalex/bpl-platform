"""Тесты среза заказчика: объявления, фото, результаты, обращения, профиль, сотрудники."""
from __future__ import annotations

import io
import uuid

from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.main import app
from app.models import (
    AuditEvent,
    ConsentVersion,
    Finding,
    FindingFile,
    Listing,
    ListingPhoto,
    ListingRevision,
    Message,
    Notification,
    Organization,
    OrganizationMember,
    RewardClaim,
    Ticket,
    User,
)
from app.normalize import normalize_identifier
from app.security import hash_password, normalize_phone
from app.services.files import uploads_path
from app.services.ids import next_public_id
from app.services.settings import set_setting
from app.services.tickets import ensure_tickets
from app.timeutil import now_utc
from tests.helpers import (
    add_staff,
    get_csrf,
    login,
    make_admin,
    org_of,
    post_form,
    register,
    user_by_phone,
    verify_org_direct,
)

OWNER_PHONE = "+79990000002"

FULL = {
    "title": "Экскаватор-погрузчик JCB 3CX",
    "description": "Техника в лизинге, объявлена в розыск.",
    "public_title": "",
    "public_description": "",
    "reward_terms": "50 000 ₽ после подтверждения",
    "internal_notes": "",
    "category": "Экскаваторы",
    "brand": "JCB",
    "model": "3CX",
    "year": "2021",
    "color": "жёлтый",
    "vin": "X1234567890123456",
    "factory_no": "FN-001",
    "plate": "А123ВС77",
    "region": "moscow",
}


# ---------------------------------------------------------------------------
# Вспомогательные функции тестов
# ---------------------------------------------------------------------------
def _png(color: str = "red") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, format="PNG")
    return buf.getvalue()


def _accept_consents(client) -> None:
    with SessionLocal() as db:
        vids = [
            v.id for v in db.query(ConsentVersion).filter(ConsentVersion.is_current.is_(True)).all()
        ]
    data = {"csrf_token": get_csrf(client, "/consent")}
    for vid in vids:
        data[f"agree_{vid}"] = "1"
    r = client.post("/consent", data=data, follow_redirects=False)
    assert r.status_code == 303


def _login_as(client, phone: str) -> None:
    login(client, phone)
    _accept_consents(client)


def _create_draft(client, data: dict | None = None) -> str:
    payload = dict(FULL)
    if data:
        payload.update(data)
    r = post_form(client, "/customer/listings/new", payload,
                  csrf_path="/customer/listings/new")
    assert r.status_code == 303, (r.status_code, r.text[:800])
    return r.headers["location"].rstrip("/").split("/")[-1]


def _set_status(pl_id: str, status: str, **fields) -> None:
    with SessionLocal() as db:
        listing = db.query(Listing).filter(Listing.public_id == pl_id).first()
        assert listing is not None
        listing.status = status
        for key, value in fields.items():
            setattr(listing, key, value)
        db.commit()


def _make_bare_customer(phone: str = "+79990000111", name: str = "Будущий Сотрудник") -> int:
    """Пользователь-заказчик без членства в организации (для добавления в штат)."""
    with SessionLocal() as db:
        user = User(
            public_id=next_public_id(db, "staff"),
            role="customer",
            phone=normalize_phone(phone),
            email="bare@example.test",
            password_hash=hash_password("password123"),
            name=name,
            phone_verified_at=now_utc(),
        )
        db.add(user)
        db.commit()
        return user.id


def _make_agent(phone: str = "+79990000101", name: str = "Агент Секретов",
                email: str = "agent.secret@example.test") -> dict:
    with SessionLocal() as db:
        user = User(
            public_id=next_public_id(db, "agent"),
            role="agent",
            phone=normalize_phone(phone),
            email=email,
            password_hash=hash_password("password123"),
            name=name,
            contact_info="+7 999 555-55-55",
            phone_verified_at=now_utc(),
        )
        db.add(user)
        db.commit()
        return {
            "id": user.id,
            "public_id": user.public_id,
            "name": user.name,
            "phone": user.phone,
            "email": user.email,
            "contact": user.contact_info,
        }


def _make_finding(pl_id: str, agent_id: int, admin_id: int, owner_id: int, *,
                  status: str = "transferred",
                  description: str = "Найдено возле промзоны: погрузчик у забора",
                  location_text: str = "Промзона, въезд со стороны трассы",
                  lat: float = 55.123, lng: float = 37.456) -> dict:
    """Создать находку с содержимым обеих веток напрямую в БД."""
    with SessionLocal() as db:
        listing = db.query(Listing).filter(Listing.public_id == pl_id).first()
        assert listing is not None
        finding = Finding(
            public_id=next_public_id(db, "finding"),
            listing_id=listing.id,
            agent_id=agent_id,
            status=status,
            description=description,
            location_text=location_text,
            lat=lat,
            lng=lng,
            reliability_confirmed=True,
            server_time=now_utc(),
            idempotency_key=f"idem-{uuid.uuid4().hex[:12]}",
            transferred_at=now_utc() if status in (
                "transferred", "confirmed", "disputed", "completed"
            ) else None,
        )
        db.add(finding)
        db.flush()
        agent_ticket, customer_ticket = ensure_tickets(db, finding)

        # Ветка агент ↔ админ: оригинал и копия, которые заказчику не видны.
        agent_msg = Message(
            ticket_id=agent_ticket.id, author_id=agent_id,
            body="Секретное сообщение агента: звонить +7 999 555-55-55",
            kind="user", is_copy=False, created_at=now_utc(),
        )
        db.add(agent_msg)
        db.flush()
        original = FindingFile(
            finding_id=finding.id, message_id=agent_msg.id, uploaded_by_id=agent_id,
            kind="photo", original_filename="original_agent.jpg",
            stored_path="findings/original_agent.jpg", content_type="image/jpeg",
            size_bytes=10, sha256="a" * 64, version_group="v1", version=1,
            is_copy=False,
        )
        db.add(original)
        db.flush()
        agent_branch_copy = FindingFile(
            finding_id=finding.id, message_id=agent_msg.id, uploaded_by_id=admin_id,
            kind="photo", original_filename="agent_branch_copy.jpg",
            stored_path="transmitted/agent_branch_copy.jpg", content_type="image/jpeg",
            size_bytes=10, sha256="c" * 64, version_group="v1", version=1,
            is_copy=True, source_file_id=original.id,
        )
        db.add(agent_branch_copy)
        db.flush()

        # Ветка заказчик ↔ админ: сообщение администрации с переданной копией.
        admin_msg = Message(
            ticket_id=customer_ticket.id, author_id=admin_id,
            body="Переданная копия: найдено возле промзоны",
            kind="admin", is_copy=True, source_message_id=agent_msg.id,
            approved_for_transfer=True, created_at=now_utc(),
        )
        db.add(admin_msg)
        db.flush()
        customer_copy = FindingFile(
            finding_id=finding.id, message_id=admin_msg.id, uploaded_by_id=admin_id,
            kind="photo", original_filename="copy_customer.jpg",
            stored_path="transmitted/copy_customer.jpg", content_type="image/jpeg",
            size_bytes=10, sha256="b" * 64, version_group="v1", version=1,
            is_copy=True, source_file_id=original.id,
        )
        db.add(customer_copy)
        db.flush()

        # Сообщение заказчика и его собственное вложение (не копия) в той же ветке.
        customer_msg = Message(
            ticket_id=customer_ticket.id, author_id=owner_id,
            body="Наше сообщение по делу", kind="user", is_copy=False,
            created_at=now_utc(),
        )
        db.add(customer_msg)
        db.flush()
        customer_own_file = FindingFile(
            finding_id=finding.id, message_id=customer_msg.id, uploaded_by_id=owner_id,
            kind="attachment", original_filename="customer_own.png",
            stored_path="findings/customer_own.png", content_type="image/png",
            size_bytes=10, sha256="d" * 64, version_group=f"m{customer_msg.id}",
            version=1, is_copy=False,
        )
        db.add(customer_own_file)
        db.flush()
        db.commit()
        return {
            "finding_id": finding.id,
            "fd": finding.public_id,
            "customer_ticket_id": customer_ticket.id,
            "agent_ticket_id": agent_ticket.id,
            "original_id": original.id,
            "agent_branch_copy_id": agent_branch_copy.id,
            "customer_copy_id": customer_copy.id,
            "customer_own_file_id": customer_own_file.id,
            "agent_msg_id": agent_msg.id,
            "admin_msg_id": admin_msg.id,
            "customer_msg_id": customer_msg.id,
        }


def _result_scenario(client, *, status: str = "transferred",
                     reward_amount: int | None = None) -> dict:
    pl = _create_draft(client)
    owner = user_by_phone(OWNER_PHONE)
    org = org_of(owner)
    agent = _make_agent()
    admin = make_admin(
        phone="+79990000099", role="admin",
        permissions=["findings", "tickets", "listings", "orgs", "users", "materials", "rewards"],
    )
    data = _make_finding(pl, agent["id"], admin.id, owner.id, status=status)
    if reward_amount is not None:
        with SessionLocal() as db:
            listing = db.query(Listing).filter(Listing.public_id == pl).first()
            claim = RewardClaim(
                public_id=next_public_id(db, "reward"),
                finding_id=data["finding_id"],
                listing_id=listing.id,
                organization_id=org.id,
                agent_id=agent["id"],
                created_by_id=owner.id,
                status="approved",
                amount_rub=reward_amount,
                conditions_confirmed_at=now_utc(),
            )
            db.add(claim)
            db.commit()
            data["claim_id"] = claim.id
    data.update({"pl": pl, "agent": agent, "admin": admin, "owner": owner, "org": org})
    return data


def _upload_photos(client, pl_id: str, files: list):
    csrf = get_csrf(client, f"/customer/listings/{pl_id}")
    return client.post(
        f"/customer/listings/{pl_id}/photos",
        data={"csrf_token": csrf}, files=files, follow_redirects=False,
    )


# ---------------------------------------------------------------------------
# Доступ и объявления
# ---------------------------------------------------------------------------
def test_customer_pages_require_login(client):
    r = client.get("/customer/listings", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/login")
    r = client.get("/customer/profile", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/login")


def test_listings_list_only_own_org(customer_client):
    pl = _create_draft(customer_client)
    r = customer_client.get("/customer/listings")
    assert r.status_code == 200
    assert pl in r.text
    assert "Черновик" in r.text
    with TestClient(app) as other:
        register(other, role="customer", phone="+79990000003", name="Чужой Заказчик",
                 email="other@example.test", org_name="ООО Чужое")
        rs = other.get("/customer/listings")
        assert rs.status_code == 200
        assert pl not in rs.text


def test_create_and_edit_draft(customer_client):
    page = customer_client.get("/customer/listings/new")
    assert page.status_code == 200
    assert 'name="csrf_token"' in page.text

    pl = _create_draft(customer_client, {
        "title": "Экскаватор JCB", "description": "В лизинге",
        "reward_terms": "50 000 ₽", "category": "Экскаваторы", "brand": "JCB",
        "model": "3CX", "year": "2021", "color": "жёлтый",
        "vin": "x123 456 789 012 3456", "factory_no": "FN-001",
        "plate": "а123вс77", "region": "moscow",
        "public_title": "", "public_description": "", "internal_notes": "внутреннее",
    })
    with SessionLocal() as db:
        listing = db.query(Listing).filter(Listing.public_id == pl).first()
        assert listing is not None
        assert listing.status == "draft"
        assert listing.title == "Экскаватор JCB"
        assert listing.equipment.region == "moscow"
        assert listing.equipment.vin_norm == normalize_identifier("x123 456 789 012 3456")
        assert listing.equipment.vin_norm == "X1234567890123456"
        assert listing.equipment.plate_norm == "А123ВС77"
        assert listing.equipment.factory_norm == "FN001"
        assert listing.public_title is None
        revisions = (
            db.query(ListingRevision).filter(ListingRevision.listing_id == listing.id).all()
        )
        assert len(revisions) == 1 and revisions[0].note == "Создание черновика"
        assert db.query(AuditEvent).filter(
            AuditEvent.action == "listing.create", AuditEvent.object_public_id == pl
        ).count() == 1
        listing_id = listing.id

    detail = customer_client.get(f"/customer/listings/{pl}")
    assert detail.status_code == 200
    assert pl in detail.text and "Экскаватор JCB" in detail.text

    r = post_form(customer_client, f"/customer/listings/{pl}", {
        "title": "Экскаватор JCB 3CX (обновлено)", "description": "Новое описание",
        "reward_terms": "60 000 ₽", "category": "Экскаваторы", "brand": "JCB",
        "model": "3CX", "year": "2022", "color": "синий",
        "vin": "X1234567890123456", "factory_no": "FN-001", "plate": "А123ВС77",
        "region": "spb", "public_title": "Публичное",
        "public_description": "Публичное описание", "internal_notes": "",
    }, csrf_path=f"/customer/listings/{pl}")
    assert r.status_code == 303
    with SessionLocal() as db:
        listing = db.query(Listing).filter(Listing.public_id == pl).first()
        assert listing.title == "Экскаватор JCB 3CX (обновлено)"
        assert listing.equipment.region == "spb"
        assert listing.equipment.year == 2022
        assert listing.reward_terms == "60 000 ₽"
        assert listing.public_title == "Публичное"
        assert db.query(ListingRevision).filter(
            ListingRevision.listing_id == listing_id).count() == 2
        assert db.query(AuditEvent).filter(
            AuditEvent.action == "listing.update", AuditEvent.object_public_id == pl
        ).count() == 1


def test_new_draft_without_title_uses_placeholder(customer_client):
    pl = _create_draft(customer_client, {
        "title": "", "description": "", "category": "", "brand": "", "model": "",
        "region": "", "vin": "", "factory_no": "", "plate": "",
    })
    with SessionLocal() as db:
        listing = db.query(Listing).filter(Listing.public_id == pl).first()
        assert listing.title == "Черновик"
        assert listing.equipment.region is None
        assert listing.equipment.vin_norm is None


def test_foreign_listing_returns_404(customer_client):
    pl = _create_draft(customer_client)
    with TestClient(app) as other:
        register(other, role="customer", phone="+79990000003", name="Чужой Заказчик",
                 email="other@example.test", org_name="ООО Чужое")
        assert other.get(f"/customer/listings/{pl}").status_code == 404
        r = post_form(other, f"/customer/listings/{pl}", {"title": "Захват"},
                      csrf_path="/customer/listings")
        assert r.status_code == 404
        r = post_form(other, f"/customer/listings/{pl}/submit", {},
                      csrf_path="/customer/listings")
        assert r.status_code == 404
        r = post_form(other, f"/customer/listings/{pl}/close-request", {},
                      csrf_path="/customer/listings")
        assert r.status_code == 404
    with SessionLocal() as db:
        assert db.query(Listing).filter(Listing.public_id == pl).first().title != "Захват"


def test_edit_rbac_and_status_rules(customer_client):
    pl = _create_draft(customer_client)
    org = org_of(user_by_phone(OWNER_PHONE))
    observer = add_staff(org, role="observer", phone="+79990000112", name="Наблюдатель")
    manager = add_staff(org, role="manager", phone="+79990000113", name="Менеджер")
    with TestClient(app) as obs_client:
        _login_as(obs_client, observer.phone)
        assert obs_client.get("/customer/listings/new").status_code == 403
        assert obs_client.get(f"/customer/listings/{pl}").status_code == 200
        r = post_form(obs_client, f"/customer/listings/{pl}", {"title": "Нельзя"},
                      csrf_path=f"/customer/listings/{pl}")
        assert r.status_code == 403
        r = post_form(obs_client, f"/customer/listings/{pl}/submit", {},
                      csrf_path=f"/customer/listings/{pl}")
        assert r.status_code == 403
    with TestClient(app) as mgr_client:
        _login_as(mgr_client, manager.phone)
        r = post_form(mgr_client, f"/customer/listings/{pl}", {
            "title": "Менеджер правит", "description": "ok", "reward_terms": "1 ₽",
            "category": "Экскаваторы", "brand": "JCB", "model": "3CX", "region": "moscow",
        }, csrf_path=f"/customer/listings/{pl}")
        assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(Listing).filter(Listing.public_id == pl).first().title == "Менеджер правит"

    # published — редактировать нельзя
    _set_status(pl, "published", published_at=now_utc())
    r = post_form(customer_client, f"/customer/listings/{pl}", {"title": "Поздно"},
                  csrf_path=f"/customer/listings/{pl}")
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(Listing).filter(Listing.public_id == pl).first().title == "Менеджер правит"

    # returned — можно
    _set_status(pl, "returned")
    r = post_form(customer_client, f"/customer/listings/{pl}", {
        "title": "Исправлено", "description": "ok", "reward_terms": "1 ₽",
        "category": "Экскаваторы", "brand": "JCB", "model": "3CX", "region": "moscow",
    }, csrf_path=f"/customer/listings/{pl}")
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(Listing).filter(Listing.public_id == pl).first().title == "Исправлено"


def test_duplicate_identifiers_warn_but_do_not_block(customer_client):
    vin = "X1234567890123456"
    pl1 = _create_draft(customer_client, {"vin": vin, "plate": "А123ВС77", "factory_no": "FN-001"})
    payload = dict(FULL)
    payload.update({"title": "Дубль", "vin": "x123 456 789 012 3456",
                    "plate": "а 123 вс 77", "factory_no": "fn 001"})
    r = post_form(customer_client, "/customer/listings/new", payload,
                  csrf_path="/customer/listings/new")
    assert r.status_code == 303
    pl2 = r.headers["location"].rstrip("/").split("/")[-1]
    assert pl2 != pl1
    page = customer_client.get(f"/customer/listings/{pl2}")
    assert "Возможный дубликат" in page.text
    assert "по VIN" in page.text
    with SessionLocal() as db:
        assert db.query(Listing).filter(Listing.public_id.in_([pl1, pl2])).count() == 2


# ---------------------------------------------------------------------------
# Отправка на модерацию
# ---------------------------------------------------------------------------
def test_submit_requires_verified_org_and_notifies_admin(customer_client):
    admin = make_admin(phone="+79990000099", role="admin", permissions=["listings"])
    pl = _create_draft(customer_client)

    r = post_form(customer_client, f"/customer/listings/{pl}/submit", {},
                  csrf_path=f"/customer/listings/{pl}")
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(Listing).filter(Listing.public_id == pl).first().status == "draft"
        assert db.query(AuditEvent).filter(AuditEvent.action == "listing.submit").count() == 0
    page = customer_client.get(f"/customer/listings/{pl}")
    assert "проверенной организации" in page.text

    verify_org_direct(org_of(user_by_phone(OWNER_PHONE)))
    r = post_form(customer_client, f"/customer/listings/{pl}/submit", {},
                  csrf_path=f"/customer/listings/{pl}")
    assert r.status_code == 303
    with SessionLocal() as db:
        listing = db.query(Listing).filter(Listing.public_id == pl).first()
        assert listing.status == "pending_moderation"
        assert listing.submitted_at is not None
        assert listing.public_title == listing.title
        assert listing.public_description == listing.description
        event = db.query(AuditEvent).filter(AuditEvent.action == "listing.submit").first()
        assert event is not None and event.object_public_id == pl
        note = db.query(Notification).filter(
            Notification.user_id == admin.id,
            Notification.link == f"/admin/moderation/listings/{pl}",
        ).first()
        assert note is not None

    # повторная отправка уже не из черновика
    r = post_form(customer_client, f"/customer/listings/{pl}/submit", {},
                  csrf_path=f"/customer/listings/{pl}")
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(Listing).filter(Listing.public_id == pl).first().status == "pending_moderation"
        assert db.query(AuditEvent).filter(AuditEvent.action == "listing.submit").count() == 1


def test_submit_incomplete_fields_keeps_draft(customer_client):
    verify_org_direct(org_of(user_by_phone(OWNER_PHONE)))
    pl = _create_draft(customer_client, {
        "title": "", "description": "", "reward_terms": "", "category": "",
        "brand": "", "model": "", "region": "", "vin": "", "factory_no": "", "plate": "",
    })
    r = post_form(customer_client, f"/customer/listings/{pl}/submit", {},
                  csrf_path=f"/customer/listings/{pl}", follow=True)
    assert r.status_code == 200
    assert "Заполните обязательные поля" in r.text
    assert "описание" in r.text
    assert "условия вознаграждения" in r.text
    assert "регион" in r.text
    with SessionLocal() as db:
        listing = db.query(Listing).filter(Listing.public_id == pl).first()
        assert listing.status == "draft"
        assert listing.title == "Черновик"
        assert db.query(AuditEvent).filter(AuditEvent.action == "listing.submit").count() == 0


def test_submit_requires_at_least_one_identifier(customer_client):
    verify_org_direct(org_of(user_by_phone(OWNER_PHONE)))
    pl = _create_draft(customer_client, {"vin": "", "factory_no": "", "plate": ""})
    r = post_form(customer_client, f"/customer/listings/{pl}/submit", {},
                  csrf_path=f"/customer/listings/{pl}", follow=True)
    assert r.status_code == 200
    assert "VIN / заводской номер / госномер" in r.text
    with SessionLocal() as db:
        assert db.query(Listing).filter(Listing.public_id == pl).first().status == "draft"


def test_submit_forbidden_for_observer(customer_client):
    verify_org_direct(org_of(user_by_phone(OWNER_PHONE)))
    pl = _create_draft(customer_client)
    org = org_of(user_by_phone(OWNER_PHONE))
    observer = add_staff(org, role="observer", phone="+79990000130", name="Наблюдатель")
    with TestClient(app) as obs_client:
        _login_as(obs_client, observer.phone)
        r = post_form(obs_client, f"/customer/listings/{pl}/submit", {},
                      csrf_path=f"/customer/listings/{pl}")
        assert r.status_code == 403
    with SessionLocal() as db:
        assert db.query(Listing).filter(Listing.public_id == pl).first().status == "draft"


# ---------------------------------------------------------------------------
# Фотографии и запрос закрытия
# ---------------------------------------------------------------------------
def test_photos_upload_type_limit_rbac_and_foreign(customer_client):
    pl = _create_draft(customer_client)
    png = _png()
    r = _upload_photos(customer_client, pl, [
        ("photos", ("a.png", png, "image/png")),
        ("photos", ("b.png", png, "image/png")),
    ])
    assert r.status_code == 303
    with SessionLocal() as db:
        photos = db.query(ListingPhoto).all()
        assert len(photos) == 2
        assert all(p.stored_path and uploads_path(p.stored_path).exists() for p in photos)
        assert db.query(AuditEvent).filter(AuditEvent.action == "listing.photo_added").count() == 2
        listing_id = photos[0].listing_id

    # неверный тип
    r = _upload_photos(customer_client, pl, [("photos", ("note.txt", b"hello", "text/plain"))])
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(ListingPhoto).filter(ListingPhoto.listing_id == listing_id).count() == 2
    page = customer_client.get(f"/customer/listings/{pl}")
    assert "Недопустимый тип" in page.text

    # лимит фотографий
    with SessionLocal() as db:
        set_setting(db, "max_photos_per_listing", 1)
        db.commit()
    pl2 = _create_draft(customer_client, {"vin": "Y1234567890123456"})
    r = _upload_photos(customer_client, pl2, [
        ("photos", ("c.png", png, "image/png")),
        ("photos", ("d.png", png, "image/png")),
    ])
    assert r.status_code == 303
    with SessionLocal() as db:
        l2 = db.query(Listing).filter(Listing.public_id == pl2).first()
        assert db.query(ListingPhoto).filter(ListingPhoto.listing_id == l2.id).count() == 1
    page = customer_client.get(f"/customer/listings/{pl2}")
    assert "лимит" in page.text.lower()

    # наблюдатель — 403
    org = org_of(user_by_phone(OWNER_PHONE))
    observer = add_staff(org, role="observer", phone="+79990000131", name="Наблюдатель")
    with TestClient(app) as obs_client:
        _login_as(obs_client, observer.phone)
        r = _upload_photos(obs_client, pl, [("photos", ("e.png", png, "image/png"))])
        assert r.status_code == 403

    # чужая организация — 404
    with TestClient(app) as other:
        register(other, role="customer", phone="+79990000004", name="Чужой",
                 email="other4@example.test", org_name="ООО Чужое 4")
        csrf = get_csrf(other, "/customer/listings")
        r = other.post(
            f"/customer/listings/{pl}/photos",
            data={"csrf_token": csrf},
            files=[("photos", ("f.png", png, "image/png"))],
            follow_redirects=False,
        )
        assert r.status_code == 404

    # нечерновик — отклоняется
    _set_status(pl, "pending_moderation")
    with SessionLocal() as db:
        before = db.query(ListingPhoto).filter(ListingPhoto.listing_id == listing_id).count()
    r = _upload_photos(customer_client, pl, [("photos", ("g.png", png, "image/png"))])
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(ListingPhoto).filter(ListingPhoto.listing_id == listing_id).count() == before


def test_close_request_only_published_or_paused(customer_client):
    pl = _create_draft(customer_client)
    r = post_form(customer_client, f"/customer/listings/{pl}/close-request", {},
                  csrf_path=f"/customer/listings/{pl}")
    assert r.status_code == 303
    with SessionLocal() as db:
        listing = db.query(Listing).filter(Listing.public_id == pl).first()
        assert listing.closure_requested_at is None
        assert db.query(AuditEvent).filter(AuditEvent.action == "listing.close_requested").count() == 0

    _set_status(pl, "published", published_at=now_utc())
    r = post_form(customer_client, f"/customer/listings/{pl}/close-request", {},
                  csrf_path=f"/customer/listings/{pl}")
    assert r.status_code == 303
    with SessionLocal() as db:
        listing = db.query(Listing).filter(Listing.public_id == pl).first()
        assert listing.closure_requested_at is not None
        assert listing.status == "published"
        assert db.query(AuditEvent).filter(
            AuditEvent.action == "listing.close_requested",
            AuditEvent.object_public_id == pl,
        ).count() == 1


def test_csrf_required_for_customer_posts(customer_client):
    pl = _create_draft(customer_client)
    r = customer_client.post("/customer/listings/new", data={"title": "Без CSRF"},
                             follow_redirects=False)
    assert r.status_code == 400
    r = customer_client.post(f"/customer/listings/{pl}/submit", follow_redirects=False)
    assert r.status_code == 400
    r = customer_client.post(f"/customer/listings/{pl}", data={"title": "Без CSRF"},
                             follow_redirects=False)
    assert r.status_code == 400
    with SessionLocal() as db:
        assert db.query(Listing).filter(Listing.public_id == pl).first().status == "draft"
        assert db.query(AuditEvent).filter(AuditEvent.action == "listing.submit").count() == 0


# ---------------------------------------------------------------------------
# Результаты по объявлению
# ---------------------------------------------------------------------------
def test_results_projection_hides_agent_and_shows_only_copies(customer_client):
    data = _result_scenario(customer_client, reward_amount=50000)
    r = customer_client.get(f"/customer/listings/{data['pl']}/results")
    assert r.status_code == 200
    html = r.text
    agent = data["agent"]
    # Заказчику показывается только одобренный администрацией текст, не сырое описание.
    assert "Переданная копия: найдено возле промзоны" in html
    assert "погрузчик у забора" not in html
    assert "Промзона, въезд со стороны трассы" in html
    assert data["fd"] in html
    assert f"/files/{data['customer_copy_id']}" in html
    assert f"/files/{data['agent_branch_copy_id']}" not in html
    assert f"/files/{data['original_id']}" not in html
    assert f"/files/{data['customer_own_file_id']}" not in html
    assert f"/customer/tickets/{data['customer_ticket_id']}" in html
    assert "50000" in html
    assert "Согласовано" in html
    for secret in (
        agent["name"], agent["phone"], agent["email"], agent["contact"],
        agent["public_id"], "55.123", "37.456", "Секретное сообщение агента",
        "Секретное сообщение", "звонить +7 999 555-55-55",
    ):
        assert secret not in html, secret


def test_results_reward_amount_visibility_by_flag(customer_client):
    data = _result_scenario(customer_client, reward_amount=50000)
    owner = data["owner"]
    org = data["org"]
    manager_no = add_staff(org, role="manager", phone="+79990000115",
                           name="Менеджер Без Сумм", view_reward_amounts=False)
    manager_yes = add_staff(org, role="manager", phone="+79990000116",
                            name="Менеджер С Суммами", view_reward_amounts=True)
    with TestClient(app) as c_no:
        _login_as(c_no, manager_no.phone)
        r = c_no.get(f"/customer/listings/{data['pl']}/results")
        assert r.status_code == 200
        assert "Переданная копия: найдено возле промзоны" in r.text
        assert "50000" not in r.text
        assert "Согласовано" not in r.text
    with TestClient(app) as c_yes:
        _login_as(c_yes, manager_yes.phone)
        r = c_yes.get(f"/customer/listings/{data['pl']}/results")
        assert r.status_code == 200
        assert "50000" in r.text
        assert "Согласовано" in r.text
    # владелец видит сумму всегда
    r = customer_client.get(f"/customer/listings/{data['pl']}/results")
    assert r.status_code == 200 and "50000" in r.text
    assert owner.id == data["owner"].id


def test_results_observer_read_only_and_foreign_404(customer_client):
    data = _result_scenario(customer_client)
    org = data["org"]
    observer = add_staff(org, role="observer", phone="+79990000117", name="Наблюдатель")
    with TestClient(app) as obs_client:
        _login_as(obs_client, observer.phone)
        # Наблюдатель видит переданные результаты, но управлять ими не может.
        obs_page = obs_client.get(f"/customer/listings/{data['pl']}/results")
        assert obs_page.status_code == 200
        assert "Переданная копия: найдено возле промзоны" in obs_page.text
        assert "Подтвердить результат" not in obs_page.text
        assert "Оспорить результат" not in obs_page.text
        r = post_form(obs_client,
                      f"/customer/listings/{data['pl']}/results/{data['fd']}/confirm", {},
                      csrf_path=f"/customer/listings/{data['pl']}")
        assert r.status_code == 403
        r = post_form(obs_client,
                      f"/customer/listings/{data['pl']}/results/{data['fd']}/dispute",
                      {"reason": "x"}, csrf_path=f"/customer/listings/{data['pl']}")
        assert r.status_code == 403
    with SessionLocal() as db:
        assert db.query(Finding).filter(Finding.public_id == data["fd"]).first().status == "transferred"
    with TestClient(app) as other:
        register(other, role="customer", phone="+79990000005", name="Чужой",
                 email="other5@example.test", org_name="ООО Чужое 5")
        assert other.get(f"/customer/listings/{data['pl']}/results").status_code == 404
        csrf = get_csrf(other, "/customer/listings")
        r = other.post(
            f"/customer/listings/{data['pl']}/results/{data['fd']}/confirm",
            data={"csrf_token": csrf}, follow_redirects=False,
        )
        assert r.status_code == 404


def test_confirm_result(customer_client):
    data = _result_scenario(customer_client)
    r = post_form(customer_client,
                  f"/customer/listings/{data['pl']}/results/{data['fd']}/confirm", {},
                  csrf_path=f"/customer/listings/{data['pl']}")
    assert r.status_code == 303
    with SessionLocal() as db:
        finding = db.query(Finding).filter(Finding.public_id == data["fd"]).first()
        assert finding.status == "confirmed"
        assert finding.confirmed_at is not None
        event = db.query(AuditEvent).filter(
            AuditEvent.action == "finding.status",
            AuditEvent.object_public_id == data["fd"],
        ).first()
        assert event is not None and (event.after or {}).get("status") == "confirmed"
        assert db.query(Notification).filter(
            Notification.user_id == data["agent"]["id"],
            Notification.link == f"/agent/findings/{data['fd']}",
        ).first() is not None
        assert db.query(Notification).filter(
            Notification.user_id == data["admin"].id,
            Notification.link == f"/admin/cases/{data['fd']}",
        ).first() is not None
        events_before = db.query(AuditEvent).filter(AuditEvent.action == "finding.status").count()

    # повторное подтверждение не меняет состояние и не пишет аудит
    r = post_form(customer_client,
                  f"/customer/listings/{data['pl']}/results/{data['fd']}/confirm", {},
                  csrf_path=f"/customer/listings/{data['pl']}")
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(Finding).filter(Finding.public_id == data["fd"]).first().status == "confirmed"
        assert db.query(AuditEvent).filter(
            AuditEvent.action == "finding.status").count() == events_before


def test_dispute_requires_reason(customer_client):
    data = _result_scenario(customer_client)
    url = f"/customer/listings/{data['pl']}/results/{data['fd']}/dispute"
    r = post_form(customer_client, url, {},
                  csrf_path=f"/customer/listings/{data['pl']}")
    assert r.status_code == 303
    with SessionLocal() as db:
        finding = db.query(Finding).filter(Finding.public_id == data["fd"]).first()
        assert finding.status == "transferred"
        assert finding.disputed_at is None
        assert db.query(AuditEvent).filter(AuditEvent.action == "finding.status").count() == 0

    r = post_form(customer_client, url, {"reason": "Техника не на месте"},
                  csrf_path=f"/customer/listings/{data['pl']}")
    assert r.status_code == 303
    with SessionLocal() as db:
        finding = db.query(Finding).filter(Finding.public_id == data["fd"]).first()
        assert finding.status == "disputed"
        assert finding.disputed_at is not None
        assert finding.reason == "Техника не на месте"
        event = db.query(AuditEvent).filter(AuditEvent.action == "finding.status").first()
        assert event is not None and event.reason == "Техника не на месте"
        assert (event.after or {}).get("status") == "disputed"
        assert db.query(Notification).filter(
            Notification.user_id == data["agent"]["id"]).first() is not None
        assert db.query(Notification).filter(
            Notification.user_id == data["admin"].id).first() is not None


def test_confirm_non_transferred_has_no_effect(customer_client):
    data = _result_scenario(customer_client, status="on_review")
    r = post_form(customer_client,
                  f"/customer/listings/{data['pl']}/results/{data['fd']}/confirm", {},
                  csrf_path=f"/customer/listings/{data['pl']}")
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(Finding).filter(Finding.public_id == data["fd"]).first().status == "on_review"
        assert db.query(AuditEvent).filter(AuditEvent.action == "finding.status").count() == 0


# ---------------------------------------------------------------------------
# Обращения (ветка customer_admin)
# ---------------------------------------------------------------------------
def test_tickets_own_branch_only_and_no_agent_data(customer_client):
    data = _result_scenario(customer_client)
    agent = data["agent"]

    tickets_html = customer_client.get("/customer/tickets").text
    assert f"TK-{data['customer_ticket_id']}" in tickets_html
    assert f"TK-{data['agent_ticket_id']}" not in tickets_html

    page = customer_client.get(f"/customer/tickets/{data['customer_ticket_id']}")
    assert page.status_code == 200
    html = page.text
    assert "Переданная копия: найдено возле промзоны" in html
    assert "Администрация" in html
    assert "Наше сообщение по делу" in html
    assert "Секретное сообщение агента" not in html
    assert "звонить +7 999 555-55-55" not in html
    assert f"/files/{data['customer_copy_id']}" in html
    assert f"/files/{data['original_id']}" not in html
    assert data["fd"] in html
    for secret in (
        agent["name"], agent["phone"], agent["email"], agent["contact"], agent["public_id"],
    ):
        assert secret not in html, secret

    # ветка агента недоступна, чужая организация — 404
    assert customer_client.get(f"/customer/tickets/{data['agent_ticket_id']}").status_code == 404
    with TestClient(app) as other:
        register(other, role="customer", phone="+79990000006", name="Чужой",
                 email="other6@example.test", org_name="ООО Чужое 6")
        assert other.get(f"/customer/tickets/{data['customer_ticket_id']}").status_code == 404
        csrf = get_csrf(other, "/customer/listings")
        r = other.post(
            f"/customer/tickets/{data['customer_ticket_id']}/messages",
            data={"csrf_token": csrf, "body": "Взлом"}, follow_redirects=False,
        )
        assert r.status_code == 404


def test_ticket_message_with_attachment(customer_client):
    data = _result_scenario(customer_client)
    tid = data["customer_ticket_id"]
    owner = data["owner"]
    png = _png("blue")
    csrf = get_csrf(customer_client, f"/customer/tickets/{tid}")
    r = customer_client.post(
        f"/customer/tickets/{tid}/messages",
        data={"csrf_token": csrf, "body": "Здравствуйте, прилагаю фото"},
        files=[("files", ("note.png", png, "image/png"))],
        follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        msg = (
            db.query(Message)
            .filter(Message.ticket_id == tid, Message.kind == "user",
                    Message.author_id == owner.id)
            .order_by(Message.id.desc())
            .first()
        )
        assert msg is not None
        assert msg.body == "Здравствуйте, прилагаю фото"
        assert msg.is_copy is False
        row = db.query(FindingFile).filter(FindingFile.message_id == msg.id).one()
        assert row.kind == "attachment"
        assert row.is_copy is False
        assert row.finding_id == data["finding_id"]
        assert row.uploaded_by_id == owner.id
        assert row.version_group == f"m{msg.id}"
        assert row.version == 1
        assert uploads_path(row.stored_path).exists()
        assert db.query(AuditEvent).filter(AuditEvent.action == "message.create").count() == 1
        assert db.query(Notification).filter(
            Notification.user_id == data["admin"].id,
            Notification.link == f"/admin/cases/{data['fd']}",
        ).first() is not None
        messages_before = db.query(Message).filter(Message.ticket_id == tid).count()

    # пустое сообщение — без изменений
    csrf = get_csrf(customer_client, f"/customer/tickets/{tid}")
    r = customer_client.post(
        f"/customer/tickets/{tid}/messages",
        data={"csrf_token": csrf, "body": ""}, follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(Message).filter(Message.ticket_id == tid).count() == messages_before

    # наблюдатель не может писать
    observer = add_staff(data["org"], role="observer", phone="+79990000118",
                         name="Наблюдатель")
    with TestClient(app) as obs_client:
        _login_as(obs_client, observer.phone)
        csrf = get_csrf(obs_client, f"/customer/tickets/{tid}")
        r = obs_client.post(
            f"/customer/tickets/{tid}/messages",
            data={"csrf_token": csrf, "body": "Нельзя"}, follow_redirects=False,
        )
        assert r.status_code == 403


# ---------------------------------------------------------------------------
# Профиль и верификация
# ---------------------------------------------------------------------------
def test_profile_update_owner_only(customer_client):
    owner = user_by_phone(OWNER_PHONE)
    org = org_of(owner)
    page = customer_client.get("/customer/profile")
    assert page.status_code == 200 and org.public_id in page.text

    r = post_form(customer_client, "/customer/profile", {
        "name": "ООО Новое Имя", "inn": "7701234567", "ogrn": "1027700000000",
        "requisites": "р/с 40702810000000000000", "contact_person": "Иван Иванов",
        "contact_phone": "+79990000002", "contact_email": "new@example.test",
    })
    assert r.status_code == 303
    with SessionLocal() as db:
        o = db.get(Organization, org.id)
        assert o.name == "ООО Новое Имя"
        assert o.inn == "7701234567"
        assert o.ogrn == "1027700000000"
        assert o.requisites == "р/с 40702810000000000000"
        assert o.contact_person == "Иван Иванов"
        assert o.contact_email == "new@example.test"
        assert db.query(AuditEvent).filter(
            AuditEvent.action == "org.update", AuditEvent.object_public_id == org.public_id
        ).count() == 1

    manager = add_staff(org, role="manager", phone="+79990000119", name="Менеджер")
    with TestClient(app) as mgr_client:
        _login_as(mgr_client, manager.phone)
        assert mgr_client.get("/customer/profile").status_code == 200
        r = post_form(mgr_client, "/customer/profile", {"name": "Захват"})
        assert r.status_code == 403
        r = post_form(mgr_client, "/customer/profile/submit-verification",
                      {"authority_confirmed": "1"})
        assert r.status_code == 403
    with SessionLocal() as db:
        assert db.get(Organization, org.id).name == "ООО Новое Имя"
        assert db.get(Organization, org.id).verification_status == "unverified"


def test_submit_verification_and_reason_display(customer_client):
    owner = user_by_phone(OWNER_PHONE)
    org = org_of(owner)

    r = post_form(customer_client, "/customer/profile/submit-verification", {})
    assert r.status_code == 303
    with SessionLocal() as db:
        o = db.get(Organization, org.id)
        assert o.verification_status == "unverified"
        assert db.query(AuditEvent).filter(
            AuditEvent.action == "org.submit_verification").count() == 0

    r = post_form(customer_client, "/customer/profile/submit-verification",
                  {"authority_confirmed": "1"})
    assert r.status_code == 303
    with SessionLocal() as db:
        o = db.get(Organization, org.id)
        assert o.verification_status == "pending"
        assert o.verification_submitted_at is not None
        assert db.query(AuditEvent).filter(
            AuditEvent.action == "org.submit_verification",
            AuditEvent.object_public_id == org.public_id,
        ).count() == 1
    page = customer_client.get("/customer/profile")
    assert "На проверке" in page.text

    with SessionLocal() as db:
        o = db.get(Organization, org.id)
        o.verification_status = "rejected"
        o.verification_reason = "ИНН не совпадает с ЕГРЮЛ"
        db.commit()
    page = customer_client.get("/customer/profile")
    assert "ИНН не совпадает с ЕГРЮЛ" in page.text


# ---------------------------------------------------------------------------
# Сотрудники и RBAC
# ---------------------------------------------------------------------------
def test_staff_add_update_remove(customer_client):
    owner = user_by_phone(OWNER_PHONE)
    org = org_of(owner)
    bare_id = _make_bare_customer("+79990000121", "Новый Менеджер")
    r = post_form(customer_client, "/customer/staff/add", {
        "phone": "+79990000121", "role": "manager", "view_reward_amounts": "1",
    })
    assert r.status_code == 303
    with SessionLocal() as db:
        member = db.query(OrganizationMember).filter(
            OrganizationMember.user_id == bare_id).one()
        assert member.role == "manager"
        assert member.view_reward_amounts is True
        assert member.organization_id == org.id
        assert db.query(AuditEvent).filter(
            AuditEvent.action == "staff.add",
            AuditEvent.object_public_id == member.public_id,
        ).count() == 1
        member_id = member.id

    page = customer_client.get("/customer/staff")
    assert "Новый Менеджер" in page.text
    assert "<th>Суммы вознаграждений</th>" in page.text

    # смена роли на наблюдателя снимает флаг сумм
    r = post_form(customer_client, f"/customer/staff/{member_id}/update",
                  {"role": "observer", "view_reward_amounts": "1"})
    assert r.status_code == 303
    with SessionLocal() as db:
        member = db.get(OrganizationMember, member_id)
        assert member.role == "observer"
        assert member.view_reward_amounts is False
        assert db.query(AuditEvent).filter(AuditEvent.action == "staff.update").count() == 1

    # наблюдатель не управляет штатом
    observer = add_staff(org, role="observer", phone="+79990000122", name="Наблюдатель")
    with TestClient(app) as obs_client:
        _login_as(obs_client, observer.phone)
        assert obs_client.get("/customer/staff").status_code == 200
        r = post_form(obs_client, "/customer/staff/add",
                      {"phone": "+79990000123", "role": "manager"})
        assert r.status_code == 403
        r = post_form(obs_client, f"/customer/staff/{member_id}/update", {"role": "manager"})
        assert r.status_code == 403
        r = post_form(obs_client, f"/customer/staff/{member_id}/remove", {})
        assert r.status_code == 403

    # менеджер не управляет штатом
    manager = add_staff(org, role="manager", phone="+79990000128", name="Менеджер")
    with TestClient(app) as mgr_client:
        _login_as(mgr_client, manager.phone)
        assert mgr_client.get("/customer/staff").status_code == 200
        r = post_form(mgr_client, "/customer/staff/add",
                      {"phone": "+79990000129", "role": "manager"})
        assert r.status_code == 403
        r = post_form(mgr_client, f"/customer/staff/{member_id}/update", {"role": "manager"})
        assert r.status_code == 403
        r = post_form(mgr_client, f"/customer/staff/{member_id}/remove", {})
        assert r.status_code == 403

    # владельца нельзя изменить/удалить
    with SessionLocal() as db:
        owner_member = db.query(OrganizationMember).filter(
            OrganizationMember.user_id == owner.id).one()
        owner_member_id = owner_member.id
    r = post_form(customer_client, f"/customer/staff/{owner_member_id}/update",
                  {"role": "observer"})
    assert r.status_code == 303
    r = post_form(customer_client, f"/customer/staff/{owner_member_id}/remove", {})
    assert r.status_code == 303
    with SessionLocal() as db:
        owner_member = db.get(OrganizationMember, owner_member_id)
        assert owner_member is not None and owner_member.role == "owner"

    # удаление сотрудника
    r = post_form(customer_client, f"/customer/staff/{member_id}/remove", {})
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.get(OrganizationMember, member_id) is None
        assert db.query(AuditEvent).filter(AuditEvent.action == "staff.remove").count() == 1


def test_staff_add_other_org_customer_ok_but_rejects_agent_owner_and_unknown(customer_client):
    org = org_of(user_by_phone(OWNER_PHONE))
    with TestClient(app) as other:
        register(other, role="customer", phone="+79990000007", name="Другой Заказчик",
                 email="o7@example.test", org_name="ООО Другое")
    other_user = user_by_phone("+79990000007")
    # Заказчик из другой организации может стать сотрудником этой (вторая запись членства).
    r = post_form(customer_client, "/customer/staff/add",
                  {"phone": other_user.phone, "role": "manager"})
    assert r.status_code == 303
    with SessionLocal() as db:
        memberships = db.query(OrganizationMember).filter(
            OrganizationMember.user_id == other_user.id).all()
        assert len(memberships) == 2
        assert {m.organization_id for m in memberships} != {org.id}
        assert db.query(AuditEvent).filter(AuditEvent.action == "staff.add").count() == 1

    agent = _make_agent(phone="+79990000124", name="Агент Не Сотрудник")
    r = post_form(customer_client, "/customer/staff/add",
                  {"phone": agent["phone"], "role": "manager"})
    assert r.status_code == 303

    bare_id = _make_bare_customer("+79990000125", "Почти Владелец")
    r = post_form(customer_client, "/customer/staff/add", {
        "phone": "+79990000125", "role": "owner", "view_reward_amounts": "1",
    })
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(OrganizationMember).filter(
            OrganizationMember.user_id == bare_id).first() is None
        assert db.query(AuditEvent).filter(AuditEvent.action == "staff.add").count() == 1

    r = post_form(customer_client, "/customer/staff/add",
                  {"phone": "+79990000199", "role": "manager"})
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(AuditEvent).filter(AuditEvent.action == "staff.add").count() == 1
    assert org.id is not None


def test_staff_page_does_not_expose_reward_amounts(customer_client):
    data = _result_scenario(customer_client, reward_amount=77777)
    observer = add_staff(data["org"], role="observer", phone="+79990000126",
                         name="Наблюдатель")
    manager = add_staff(data["org"], role="manager", phone="+79990000127",
                        name="Менеджер")
    for phone in (observer.phone, manager.phone):
        with TestClient(app) as c:
            _login_as(c, phone)
            html = c.get("/customer/staff").text
            assert "77777" not in html
            assert "<th>Суммы вознаграждений</th>" in html
    html = customer_client.get("/customer/staff").text
    assert "77777" not in html
    assert "<th>Суммы вознаграждений</th>" in html
