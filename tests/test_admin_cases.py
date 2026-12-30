"""Тесты админ-ядра B: дела, ветки обращений, передача материалов, модерация, гранты.

Данные создаются напрямую через SessionLocal (модели + сервисы), файлы — через
validate_and_store, JPEG с EXIF — через Pillow. Доступ к страницам/файлам — через
TestClient с реальными сессиями (логин по телефону).
"""
from __future__ import annotations

import hashlib
import io
from contextlib import ExitStack
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.db import SessionLocal
from app.main import app
from app.models import (
    AuditEvent,
    ConsentAcceptance,
    ConsentVersion,
    Equipment,
    Finding,
    FindingFile,
    Listing,
    Message,
    MessageRedaction,
    Notification,
    Organization,
    OrganizationMember,
    SensitiveAccessGrant,
    Ticket,
    User,
)
from app.security import hash_password, normalize_phone
from app.services.files import extract_file_metadata, uploads_path, validate_and_store
from app.services.ids import next_public_id
from app.services.redaction import mask_text
from app.services.tickets import add_message, ensure_tickets
from app.timeutil import now_utc
from tests.helpers import get_csrf, login, make_admin

# Телефоны/имена/почты — маркеры чувствительных данных (не должны течь в обычный HTML).
AGENT_PHONE = "+79990000001"
OWNER_PHONE = "+79990000002"
SUPER_PHONE = "+79990000090"
ADMIN_PHONE = "+79990000091"      # admin с правами findings/tickets/materials
LIMITED_PHONE = "+79990000092"    # admin только с правом listings

AGENT_EMAIL = "agent.secret@example.test"
AGENT_CONTACT = "telegram @secret_agent"
AGENT_NAME = "Агент Секретов"
OWNER_EMAIL = "owner.secret@example.test"
OWNER_NAME = "Владелец Организации"
ORG_CONTACT_PERSON = "Иван Контактный"
ORG_CONTACT_PHONE = "+7 495 777-88-99"
ORG_CONTACT_EMAIL = "org.secret@example.test"
LAT, LNG = 55.7558, 37.6173

SENSITIVE_MARKERS = {
    "agent_phone": AGENT_PHONE,
    "agent_email": AGENT_EMAIL,
    "agent_contact": AGENT_CONTACT,
    "agent_name": AGENT_NAME,
    "owner_email": OWNER_EMAIL,
    "owner_name": OWNER_NAME,
    "org_contact_person": ORG_CONTACT_PERSON,
    "org_contact_phone": ORG_CONTACT_PHONE,
    "org_contact_email": ORG_CONTACT_EMAIL,
    "lat": "55.7558",
    "lng": "37.6173",
}


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------
def _accept_all_consents(user_id: int) -> None:
    """Прямо созданные пользователи не проходили /register — отмечаем актуальные согласия,
    иначе middleware уводит на /consent."""
    with SessionLocal() as db:
        versions = db.query(ConsentVersion).filter(ConsentVersion.is_current.is_(True)).all()
        have = {
            a.version_id
            for a in db.query(ConsentAcceptance).filter(ConsentAcceptance.user_id == user_id).all()
        }
        for v in versions:
            if v.id not in have:
                db.add(ConsentAcceptance(user_id=user_id, version_id=v.id, accepted_at=now_utc()))
        db.commit()


def _new_user(db, role: str, phone: str, name: str, *, email=None, contact_info=None) -> User:
    user = User(
        public_id=next_public_id(db, "agent" if role == "agent" else "staff"),
        role=role,
        phone=normalize_phone(phone),
        email=email,
        password_hash=hash_password("password123"),
        name=name,
        contact_info=contact_info,
        phone_verified_at=now_utc(),
    )
    db.add(user)
    db.flush()
    return user


def _jpeg_with_exif() -> bytes:
    img = Image.new("RGB", (48, 32), (200, 30, 30))
    exif = Image.Exif()
    exif[0x010F] = "BPLTestCam"
    exif[0x0110] = "SecretModel"
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes(), quality=95)
    return buf.getvalue()


def _store_file_row(db, finding: Finding, uploader: User, *, message: Message | None = None,
                    data: bytes | None = None, name: str = "photo.jpg") -> FindingFile:
    data = data if data is not None else _jpeg_with_exif()
    info = validate_and_store(data, name, "image/jpeg", subdir="findings/test")
    row = FindingFile(
        finding_id=finding.id,
        message_id=message.id if message is not None else None,
        uploaded_by_id=uploader.id,
        kind="photo",
        original_filename=info["original_filename"],
        stored_path=info["stored_path"],
        content_type=info["content_type"],
        size_bytes=info["size_bytes"],
        sha256=info["sha256"],
        version_group=f"v-{finding.id}",
        version=1,
        is_copy=False,
    )
    db.add(row)
    db.flush()
    return row


def _add_file(world, finding_id: int, uploader_id: int, *, message_id: int | None = None,
              data: bytes | None = None, name: str = "photo.jpg") -> int:
    with SessionLocal() as db:
        finding = db.get(Finding, finding_id)
        uploader = db.get(User, uploader_id)
        message = db.get(Message, message_id) if message_id else None
        row = _store_file_row(db, finding, uploader, message=message, data=data, name=name)
        db.commit()
        return row.id


def _add_msg(ticket_id: int, author_id: int, body: str, *, kind: str = "user",
             approved: bool = False) -> int:
    with SessionLocal() as db:
        ticket = db.get(Ticket, ticket_id)
        author = db.get(User, author_id)
        msg = add_message(db, ticket, author, body, kind=kind,
                          approved_for_transfer=approved)
        db.commit()
        return msg.id


def _new_finding(world, status: str = "on_review", key: str = "idem-2",
                 description: str = "Найден экскаватор на стоянке.") -> dict:
    with SessionLocal() as db:
        finding = Finding(
            public_id=next_public_id(db, "finding"),
            listing_id=world.listing_id,
            agent_id=world.agent_id,
            status=status,
            description=description,
            location_text="Москва, ул. Тверская, 1",
            lat=LAT,
            lng=LNG,
            reliability_confirmed=True,
            idempotency_key=key,
        )
        db.add(finding)
        db.flush()
        agent_t, customer_t = ensure_tickets(db, finding)
        db.commit()
        return {"id": finding.id, "fd": finding.public_id,
                "agent_ticket_id": agent_t.id, "customer_ticket_id": customer_t.id}


def _audits(action: str | None = None) -> list[dict]:
    with SessionLocal() as db:
        q = db.query(AuditEvent)
        if action:
            q = q.filter(AuditEvent.action == action)
        rows = q.order_by(AuditEvent.id.asc()).all()
        return [
            {
                "action": e.action, "object_type": e.object_type,
                "object_public_id": e.object_public_id, "actor_id": e.actor_id,
                "related_ids": list(e.related_ids or []), "before": e.before,
                "after": e.after, "reason": e.reason, "legal_basis": e.legal_basis,
            }
            for e in rows
        ]


def _notifications(user_id: int) -> list[dict]:
    with SessionLocal() as db:
        rows = (
            db.query(Notification)
            .filter(Notification.user_id == user_id)
            .order_by(Notification.id.asc())
            .all()
        )
        return [{"kind": n.kind, "title": n.title, "body": n.body, "link": n.link} for n in rows]


def _assert_forbidden(resp) -> None:
    """ForbiddenError в main.py рендерит HTML-403 с кодом 200; принимаем оба варианта."""
    if resp.status_code == 403:
        return
    assert resp.status_code == 200 and "403 — доступ запрещён" in resp.text, (
        resp.status_code, resp.text[:300],
    )


def _csrf(client, path: str) -> str:
    return get_csrf(client, path)


def _post_status(world, fd: str, to_status: str, reason: str = ""):
    csrf = _csrf(world.admin, f"/admin/cases/{fd}")
    return world.admin.post(
        f"/admin/cases/{fd}/status",
        data={"csrf_token": csrf, "to_status": to_status, "reason": reason},
        follow_redirects=False,
    )


# ---------------------------------------------------------------------------
# Фикстура: мир вокруг одного дела
# ---------------------------------------------------------------------------
@pytest.fixture()
def world():
    superadmin = make_admin(phone=SUPER_PHONE, role="superadmin")
    admin = make_admin(phone=ADMIN_PHONE, role="admin",
                       permissions=["findings", "tickets", "materials"])
    limited = make_admin(phone=LIMITED_PHONE, role="admin", permissions=["listings"])

    with SessionLocal() as db:
        agent = _new_user(db, "agent", AGENT_PHONE, AGENT_NAME,
                          email=AGENT_EMAIL, contact_info=AGENT_CONTACT)
        owner = _new_user(db, "customer", OWNER_PHONE, OWNER_NAME, email=OWNER_EMAIL)
        org = Organization(
            public_id=next_public_id(db, "organization"),
            name="ООО Секрет-Лизинг",
            contact_person=ORG_CONTACT_PERSON,
            contact_phone=ORG_CONTACT_PHONE,
            contact_email=ORG_CONTACT_EMAIL,
            verification_status="verified",
        )
        db.add(org)
        db.flush()
        db.add(OrganizationMember(
            public_id=owner.public_id, organization_id=org.id, user_id=owner.id,
            role="owner", view_reward_amounts=True,
        ))
        eq = Equipment(
            public_id=next_public_id(db, "equipment"), organization_id=org.id,
            category="Экскаваторы", brand="JCB", model="3CX", year=2021, region="moscow",
        )
        db.add(eq)
        db.flush()
        listing = Listing(
            public_id=next_public_id(db, "listing"),
            organization_id=org.id,
            equipment_id=eq.id,
            created_by_id=owner.id,
            status="published",
            title="Экскаватор JCB 3CX",
            public_title="Экскаватор JCB 3CX",
            public_description="Разыскивается лизинговая техника.",
            published_at=now_utc(),
        )
        db.add(listing)
        db.flush()
        finding = Finding(
            public_id=next_public_id(db, "finding"),
            listing_id=listing.id,
            agent_id=agent.id,
            status="on_review",
            description="Найден экскаватор на стоянке.",
            location_text="Москва, ул. Тверская, 1",
            lat=LAT,
            lng=LNG,
            reliability_confirmed=True,
            idempotency_key="idem-1",
        )
        db.add(finding)
        db.flush()
        agent_ticket, customer_ticket = ensure_tickets(db, finding)
        db.commit()

        for uid in (superadmin.id, admin.id, limited.id, agent.id, owner.id):
            _accept_all_consents(uid)

        w = SimpleNamespace(
            superadmin_id=superadmin.id, admin_id=admin.id, limited_id=limited.id,
            agent_id=agent.id, owner_id=owner.id, org_id=org.id,
            listing_id=listing.id, listing_pid=listing.public_id,
            finding_id=finding.id, fd=finding.public_id,
            agent_ticket_id=agent_ticket.id, customer_ticket_id=customer_ticket.id,
        )

    with ExitStack() as stack:
        def make_client(phone: str):
            c = stack.enter_context(TestClient(app))
            login(c, phone)
            return c

        w.admin = make_client(ADMIN_PHONE)
        w.superadmin = make_client(SUPER_PHONE)
        w.agent = make_client(AGENT_PHONE)
        w.customer = make_client(OWNER_PHONE)
        w.limited = make_client(LIMITED_PHONE)
        yield w


# ---------------------------------------------------------------------------
# Доступ и список дел
# ---------------------------------------------------------------------------
def test_access_matrix(world):
    with TestClient(app) as anon:
        r = anon.get("/admin/cases", follow_redirects=False)
        assert r.status_code == 303 and "/login" in r.headers["location"]
        r = anon.get(f"/admin/cases/{world.fd}", follow_redirects=False)
        assert r.status_code == 303 and "/login" in r.headers["location"]

    # агент/заказчик/админ без нужных прав — не пускаем, данные дела не показываем
    for resp in (
        world.agent.get("/admin/cases"),
        world.customer.get("/admin/cases"),
        world.limited.get("/admin/cases"),
        world.limited.get(f"/admin/cases/{world.fd}"),
        world.agent.get(f"/admin/cases/{world.fd}"),
        world.customer.get(f"/admin/cases/{world.fd}"),
        world.limited.get("/admin/moderation/materials"),
        world.agent.get("/admin/moderation/materials"),
        world.customer.get("/admin/moderation/materials"),
    ):
        _assert_forbidden(resp)
        assert world.fd not in resp.text

    # админ с правами findings/tickets/materials — список и карточка открываются
    r = world.admin.get("/admin/cases")
    assert r.status_code == 200
    assert world.fd in r.text and world.listing_pid in r.text
    assert "AG-" in r.text and "LC-" in r.text
    r = world.admin.get(f"/admin/cases/{world.fd}")
    assert r.status_code == 200
    assert "Описание находки" in r.text
    assert world.fd in r.text


def test_list_filters_and_search(world):
    other = _new_finding(world, "received", key="list-2",
                         description="Другая находка: погрузчик на трассе.")
    html = world.admin.get("/admin/cases").text
    assert world.fd in html and other["fd"] in html

    html = world.admin.get("/admin/cases?status=received").text
    assert other["fd"] in html and world.fd not in html

    html = world.admin.get(f"/admin/cases?q={other['fd']}").text
    assert other["fd"] in html and world.fd not in html

    html = world.admin.get("/admin/cases?q=погрузчик").text
    assert other["fd"] in html and world.fd not in html

    html = world.admin.get("/admin/cases?q=нет-такого-текста").text
    assert "Дел не найдено" in html


# ---------------------------------------------------------------------------
# Чувствительные данные и reveal
# ---------------------------------------------------------------------------
def test_card_hides_sensitive_by_default(world):
    html = world.admin.get(f"/admin/cases/{world.fd}").text
    for label, value in SENSITIVE_MARKERS.items():
        assert value not in html, f"утечка {label}: {value!r} в обычном HTML карточки"
    # ссылки на раскрытие есть, но данные без гранта не показываются
    assert "reveal=contacts" in html and "reveal=coords" in html and "reveal=identity" in html
    assert _audits("sensitive.access") == []


def test_reveal_without_grant_denied_and_not_audited(world):
    for scope in ("contacts", "coords", "identity"):
        r = world.admin.get(f"/admin/cases/{world.fd}?reveal={scope}")
        assert r.status_code == 200
        assert "Нет действующего гранта" in r.text
        for label, value in SENSITIVE_MARKERS.items():
            assert value not in r.text, f"утечка {label} по reveal={scope} без гранта"
    # истёкший и отозванный гранты не действуют
    with SessionLocal() as db:
        db.add(SensitiveAccessGrant(
            admin_id=world.admin_id, scope="contacts", reason="Истёкший грант",
            granted_by_id=world.superadmin_id,
            expires_at=now_utc() - timedelta(minutes=1),
        ))
        db.add(SensitiveAccessGrant(
            admin_id=world.admin_id, scope="contacts", reason="Отозванный грант",
            granted_by_id=world.superadmin_id,
            expires_at=now_utc() + timedelta(hours=1),
            revoked_at=now_utc(),
        ))
        db.commit()
    r = world.admin.get(f"/admin/cases/{world.fd}?reveal=contacts")
    assert "Нет действующего гранта" in r.text
    assert AGENT_PHONE not in r.text and AGENT_EMAIL not in r.text
    # неизвестный scope — ошибка, без утечек и без аудита
    r = world.admin.get(f"/admin/cases/{world.fd}?reveal=all")
    assert "Неизвестный тип чувствительных данных" in r.text
    assert _audits("sensitive.access") == []


def test_reveal_with_grant_shows_and_audits(world):
    with SessionLocal() as db:
        for scope, reason in (
            ("contacts", "Проверка контактов по обращению"),
            ("coords", "Проверка координат находки"),
            ("identity", "Проверка личностей сторон"),
        ):
            db.add(SensitiveAccessGrant(
                admin_id=world.admin_id, scope=scope, reason=reason,
                granted_by_id=world.superadmin_id,
                expires_at=now_utc() + timedelta(hours=1),
            ))
        db.commit()

    # contacts: телефон/email/contact_info агента + контакты организации
    html = world.admin.get(f"/admin/cases/{world.fd}?reveal=contacts").text
    for value in (AGENT_PHONE, AGENT_EMAIL, AGENT_CONTACT,
                  ORG_CONTACT_PERSON, ORG_CONTACT_PHONE, ORG_CONTACT_EMAIL):
        assert value in html
    # без явного reveal после этого данные не остаются в контексте
    assert AGENT_PHONE not in world.admin.get(f"/admin/cases/{world.fd}").text

    # coords: точные lat/lng
    html = world.admin.get(f"/admin/cases/{world.fd}?reveal=coords").text
    assert "55.7558" in html and "37.6173" in html

    # identity: ФИО/email агента и заказчика (владельца)
    html = world.admin.get(f"/admin/cases/{world.fd}?reveal=identity").text
    for value in (AGENT_NAME, AGENT_EMAIL, OWNER_NAME, OWNER_EMAIL):
        assert value in html

    evs = _audits("sensitive.access")
    assert len(evs) == 3
    assert {e["reason"] for e in evs} == {
        "Проверка контактов по обращению", "Проверка координат находки",
        "Проверка личностей сторон",
    }
    for e in evs:
        assert e["object_type"] == "finding" and e["object_public_id"] == world.fd
        assert e["actor_id"] == world.admin_id
        assert e["legal_basis"]
        assert world.finding_id in e["related_ids"]


def test_superadmin_reveal_without_grant(world):
    html = world.superadmin.get(f"/admin/cases/{world.fd}?reveal=coords").text
    assert "55.7558" in html and "37.6173" in html
    evs = _audits("sensitive.access")
    assert len(evs) == 1
    assert evs[0]["reason"] == "superadmin"
    assert evs[0]["actor_id"] == world.superadmin_id
    assert evs[0]["object_type"] == "finding" and evs[0]["object_public_id"] == world.fd
    assert evs[0]["legal_basis"]


# ---------------------------------------------------------------------------
# Назначение ответственного
# ---------------------------------------------------------------------------
def test_assign_responsible(world):
    csrf = _csrf(world.admin, f"/admin/cases/{world.fd}")
    r = world.admin.post(f"/admin/cases/{world.fd}/assign",
                         data={"csrf_token": csrf, "admin_id": world.admin_id},
                         follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/admin/cases/{world.fd}"
    with SessionLocal() as db:
        assert db.get(Finding, world.finding_id).assigned_admin_id == world.admin_id
    evs = _audits("case.assign")
    assert len(evs) == 1
    assert evs[0]["actor_id"] == world.admin_id and evs[0]["object_public_id"] == world.fd
    assert evs[0]["after"]["assigned_admin_id"] == world.admin_id
    assert world.admin.get(f"/admin/cases/{world.fd}").status_code == 200

    # нельзя назначить не-администратора
    r = world.admin.post(f"/admin/cases/{world.fd}/assign",
                         data={"csrf_token": csrf, "admin_id": world.owner_id},
                         follow_redirects=False)
    assert r.status_code == 303
    page = world.admin.get(f"/admin/cases/{world.fd}")
    assert "только действующего администратора" in page.text
    with SessionLocal() as db:
        assert db.get(Finding, world.finding_id).assigned_admin_id == world.admin_id
    assert len(_audits("case.assign")) == 1

    # назначить суперадмина можно
    r = world.admin.post(f"/admin/cases/{world.fd}/assign",
                         data={"csrf_token": csrf, "admin_id": world.superadmin_id},
                         follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.get(Finding, world.finding_id).assigned_admin_id == world.superadmin_id
    assert len(_audits("case.assign")) == 2


# ---------------------------------------------------------------------------
# Передача агент → заказчик
# ---------------------------------------------------------------------------
def test_transfer_masks_messages_copies_files_and_keeps_originals(world):
    secret_body = "Нашёл технику. Звоните +7 999 123-45-67, пишите agent.secret@example.test"
    with SessionLocal() as db:
        finding = db.get(Finding, world.finding_id)
        agent = db.get(User, world.agent_id)
        msg = add_message(db, db.get(Ticket, world.agent_ticket_id), agent, secret_body, kind="user")
        orig = _store_file_row(db, finding, agent, message=msg)
        unselected = _store_file_row(db, finding, agent, message=msg)
        db.commit()
        msg_id, orig_id, unselected_id = msg.id, orig.id, unselected.id
        orig_sha = orig.sha256
        orig_bytes = uploads_path(orig.stored_path).read_bytes()
        orig_stored = orig.stored_path

    # --- ДО передачи: заказчику недоступны ни оригинал файла, ни материалы агента ---
    resp = world.customer.get(f"/files/{orig_id}")
    _assert_forbidden(resp)
    assert resp.content[:2] != b"\xff\xd8"  # вместо JPEG отдана страница ошибки
    results = world.customer.get(f"/customer/listings/{world.listing_pid}/results")
    assert results.status_code == 200
    assert world.fd not in results.text
    assert secret_body not in results.text
    assert "agent.secret@example.test" not in results.text
    with SessionLocal() as db:
        assert db.query(Message).filter(Message.ticket_id == world.customer_ticket_id).count() == 0

    # --- передача: текст маскируется, файл копируется ---
    csrf = _csrf(world.admin, f"/admin/cases/{world.fd}")
    r = world.admin.post(
        f"/admin/cases/{world.fd}/transfer",
        data={"csrf_token": csrf, "source_message_id": msg_id,
              "file_ids": str(orig_id), "reason": "Передача заказчику"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == f"/admin/cases/{world.fd}"

    expected_masked = mask_text(secret_body)
    assert "+7 999 123-45-67" not in expected_masked and "agent.secret@example.test" not in expected_masked

    with SessionLocal() as db:
        # сообщение-копия в ветке заказчика
        target = (
            db.query(Message)
            .filter(Message.ticket_id == world.customer_ticket_id, Message.is_copy.is_(True))
            .one()
        )
        assert target.kind == "admin" and target.author_id == world.admin_id
        assert target.source_message_id == msg_id
        assert target.approved_for_transfer is True
        assert target.body == expected_masked
        assert "[телефон скрыт]" in target.body and "[email скрыт]" in target.body
        # исходное сообщение не изменено, только помечено переданным
        source = db.get(Message, msg_id)
        assert source.body == secret_body
        assert source.approved_for_transfer is True

        # MessageRedaction
        red = db.query(MessageRedaction).one()
        assert red.source_message_id == msg_id and red.target_message_id == target.id
        assert red.original_body == secret_body and red.masked_body == target.body
        assert red.edited_by_id == world.admin_id and red.reason == "Передача заказчику"

        # копия файла: только выбранный оригинал, is_copy=True, EXIF удалён
        copies = db.query(FindingFile).filter(FindingFile.message_id == target.id).all()
        assert len(copies) == 1
        copy = copies[0]
        assert copy.is_copy is True
        assert copy.finding_id == world.finding_id
        assert copy.source_file_id == orig_id
        assert copy.uploaded_by_id == world.admin_id
        assert copy.processing == "exif_stripped"
        assert copy.sha256 != orig_sha
        assert copy.stored_path != orig_stored

        # исходник не изменён: строка и байты на диске
        orig_row = db.get(FindingFile, orig_id)
        assert orig_row.sha256 == orig_sha and orig_row.stored_path == orig_stored
        assert orig_row.is_copy is False and orig_row.processing is None
        assert uploads_path(orig_row.stored_path).read_bytes() == orig_bytes
        assert hashlib.sha256(uploads_path(orig_row.stored_path).read_bytes()).hexdigest() == orig_sha
        # EXIF есть в оригинале и отсутствует в копии
        assert Image.open(io.BytesIO(orig_bytes)).getexif()[0x010F] == "BPLTestCam"
        copy_bytes = uploads_path(copy.stored_path).read_bytes()
        assert hashlib.sha256(copy_bytes).hexdigest() == copy.sha256
        assert len(Image.open(io.BytesIO(copy_bytes)).getexif()) == 0
        copy_id = copy.id
        # невыбранный оригинал копии не получил
        assert db.query(FindingFile).filter(
            FindingFile.source_file_id == unselected_id).count() == 0

        # статус находки: on_review → transferred, transferred_at
        finding = db.get(Finding, world.finding_id)
        assert finding.status == "transferred"
        assert finding.transferred_at is not None

    # аудит: message.transfer + finding.status
    transfer_events = _audits("message.transfer")
    assert len(transfer_events) == 1
    ev = transfer_events[0]
    assert ev["actor_id"] == world.admin_id
    assert ev["object_type"] == "message" and ev["object_public_id"] == f"MSG-{target.id}"
    assert ev["reason"] == "Передача заказчику"
    assert world.fd in ev["related_ids"]
    assert ev["after"]["masked"] is True
    assert ev["after"]["file_ids"] == [copy_id]
    status_events = _audits("finding.status")
    assert len(status_events) == 1
    assert status_events[0]["object_public_id"] == world.fd
    assert status_events[0]["before"]["status"] == "on_review"
    assert status_events[0]["after"]["status"] == "transferred"
    assert status_events[0]["actor_id"] == world.admin_id

    # уведомление заказчику (owner/manager) со ссылкой на результаты
    owner_notifs = _notifications(world.owner_id)
    assert any(
        n["kind"] == "result" and n["link"] == f"/customer/listings/{world.listing_pid}/results"
        for n in owner_notifs
    )

    # --- ПОСЛЕ передачи: копия доступна заказчику, оригинал — нет ---
    after_copy = world.customer.get(f"/files/{copy_id}")
    assert after_copy.status_code == 200
    assert after_copy.content == copy_bytes
    _assert_forbidden(world.customer.get(f"/files/{orig_id}"))
    assert world.agent.get(f"/files/{copy_id}").status_code == 200

    # в результатах заказчика нет незамаскированных данных агента
    results = world.customer.get(f"/customer/listings/{world.listing_pid}/results")
    assert results.status_code == 200
    assert "agent.secret@example.test" not in results.text
    assert "+7 999 123-45-67" not in results.text
    assert secret_body not in results.text


def test_transfer_edited_body_is_still_masked(world):
    csrf = _csrf(world.admin, f"/admin/cases/{world.fd}")
    body = "Звоните +7 916 555-44-33 или пишите boss@case.test"
    r = world.admin.post(
        f"/admin/cases/{world.fd}/transfer",
        data={"csrf_token": csrf, "masked_body": body, "reason": "Свободный текст"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        target = (
            db.query(Message)
            .filter(Message.ticket_id == world.customer_ticket_id, Message.is_copy.is_(True))
            .one()
        )
        assert target.body == mask_text(body)
        assert "+7 916" not in target.body and "boss@case.test" not in target.body
        assert "[телефон скрыт]" in target.body
        assert target.source_message_id is None
        # без исходного сообщения MessageRedaction не создаётся
        assert db.query(MessageRedaction).count() == 0
        assert db.get(Finding, world.finding_id).status == "transferred"
    assert any(e["action"] == "message.transfer" for e in _audits())


def test_transfer_empty_rejected_and_foreign_files_ignored(world):
    csrf = _csrf(world.admin, f"/admin/cases/{world.fd}")
    # пустая передача → ошибка, дело не меняется
    r = world.admin.post(f"/admin/cases/{world.fd}/transfer",
                         data={"csrf_token": csrf, "reason": "пусто"},
                         follow_redirects=False)
    assert r.status_code == 303
    page = world.admin.get(f"/admin/cases/{world.fd}")
    assert "Нечего передавать" in page.text
    with SessionLocal() as db:
        assert db.get(Finding, world.finding_id).status == "on_review"
        assert db.query(Message).filter(Message.ticket_id == world.customer_ticket_id).count() == 0
    assert _audits("message.transfer") == []

    # чужой файл (оригинал другого дела) и копия этого дела — игнорируются
    other = _new_finding(world, "on_review", key="transfer-other")
    foreign_file = _add_file(world, other["id"], world.agent_id)
    r = world.admin.post(f"/admin/cases/{world.fd}/transfer",
                         data={"csrf_token": csrf, "file_ids": str(foreign_file), "reason": "чужой"},
                         follow_redirects=False)
    assert r.status_code == 303
    page = world.admin.get(f"/admin/cases/{world.fd}")
    assert "Нечего передавать" in page.text
    with SessionLocal() as db:
        assert db.query(Message).filter(Message.ticket_id == world.customer_ticket_id).count() == 0
        assert db.get(Finding, world.finding_id).status == "on_review"
    assert _audits("message.transfer") == []

    # текст + чужой файл: сообщение уходит, копия чужого файла не создаётся
    r = world.admin.post(f"/admin/cases/{world.fd}/transfer",
                         data={"csrf_token": csrf, "masked_body": "Текст для заказчика",
                               "file_ids": str(foreign_file), "reason": "смешанный"},
                         follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        target = (
            db.query(Message)
            .filter(Message.ticket_id == world.customer_ticket_id, Message.is_copy.is_(True))
            .one()
        )
        assert target.body == "Текст для заказчика"
        assert db.query(FindingFile).filter(FindingFile.message_id == target.id).count() == 0
        assert db.get(Finding, world.finding_id).status == "transferred"
    ev = _audits("message.transfer")[-1]
    assert ev["after"]["skipped_file_ids"] == 1 and ev["after"]["file_ids"] == []


# ---------------------------------------------------------------------------
# Возврат заказчик → агент
# ---------------------------------------------------------------------------
def test_forward_masks_message_and_copies_customer_file(world):
    finding = _new_finding(world, "transferred", key="fwd-1")
    with SessionLocal() as db:
        owner = db.get(User, world.owner_id)
        cust_body = "Верните агенту: мой номер +7 916 555-44-33, почта owner.secret@example.test"
        msg = add_message(db, db.get(Ticket, finding["customer_ticket_id"]), owner,
                          cust_body, kind="user")
        cust_file = _store_file_row(db, db.get(Finding, finding["id"]), owner, message=msg)
        db.commit()
        msg_id, cust_file_id = msg.id, cust_file.id
        orig_sha = cust_file.sha256
        orig_bytes = uploads_path(cust_file.stored_path).read_bytes()

    csrf = _csrf(world.admin, f"/admin/cases/{finding['fd']}")
    r = world.admin.post(
        f"/admin/cases/{finding['fd']}/forward",
        data={"csrf_token": csrf, "source_message_id": msg_id,
              "file_ids": str(cust_file_id), "reason": "Возврат агенту"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == f"/admin/cases/{finding['fd']}"

    expected_masked = mask_text(cust_body)
    with SessionLocal() as db:
        target = (
            db.query(Message)
            .filter(Message.ticket_id == finding["agent_ticket_id"], Message.is_copy.is_(True))
            .one()
        )
        assert target.kind == "admin" and target.author_id == world.admin_id
        assert target.source_message_id == msg_id
        assert target.approved_for_transfer is True
        assert target.body == expected_masked
        assert "+7 916 555-44-33" not in target.body
        assert "owner.secret@example.test" not in target.body

        source = db.get(Message, msg_id)
        assert source.body == cust_body and source.approved_for_transfer is True

        red = db.query(MessageRedaction).one()
        assert red.source_message_id == msg_id and red.target_message_id == target.id
        assert red.original_body == cust_body and red.masked_body == target.body
        assert red.reason == "Возврат агенту" and red.edited_by_id == world.admin_id

        copy = db.query(FindingFile).filter(FindingFile.message_id == target.id).one()
        assert copy.is_copy is True and copy.source_file_id == cust_file_id
        assert copy.finding_id == finding["id"]
        assert copy.processing == "exif_stripped"
        assert copy.sha256 != orig_sha
        # оригинал заказчика не изменён
        orig_row = db.get(FindingFile, cust_file_id)
        assert orig_row.sha256 == orig_sha and orig_row.is_copy is False
        assert uploads_path(orig_row.stored_path).read_bytes() == orig_bytes
        copy_bytes = uploads_path(copy.stored_path).read_bytes()
        assert len(Image.open(io.BytesIO(copy_bytes)).getexif()) == 0
        copy_id = copy.id

    evs = _audits("message.forward")
    assert len(evs) == 1
    assert evs[0]["actor_id"] == world.admin_id and finding["fd"] in evs[0]["related_ids"]
    assert evs[0]["after"]["masked"] is True and evs[0]["after"]["file_ids"] == [copy_id]

    agent_notifs = _notifications(world.agent_id)
    assert any(n["kind"] == "message" and finding["fd"] in n["title"] for n in agent_notifs)
    # копия доступна агенту
    assert world.agent.get(f"/files/{copy_id}").status_code == 200
    # возврат не меняет статус находки
    with SessionLocal() as db:
        assert db.get(Finding, finding["id"]).status == "transferred"


# ---------------------------------------------------------------------------
# Ответы админа в ветки
# ---------------------------------------------------------------------------
def test_reply_in_both_branches_with_attachment(world):
    csrf = _csrf(world.admin, f"/admin/cases/{world.fd}")

    # ветка агента
    r = world.admin.post(
        f"/admin/cases/{world.fd}/tickets/{world.agent_ticket_id}/reply",
        data={"csrf_token": csrf, "body": "Уточните VIN и приложите фото."},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == f"/admin/cases/{world.fd}"
    with SessionLocal() as db:
        msgs = db.query(Message).filter(Message.ticket_id == world.agent_ticket_id).all()
        assert len(msgs) == 1
        assert msgs[0].kind == "admin" and msgs[0].author_id == world.admin_id
        assert msgs[0].body == "Уточните VIN и приложите фото." and msgs[0].is_copy is False
    assert any(n["kind"] == "message" and world.fd in n["title"]
               for n in _notifications(world.agent_id))

    # ветка заказчика + вложение
    r = world.admin.post(
        f"/admin/cases/{world.fd}/tickets/{world.customer_ticket_id}/reply",
        data={"csrf_token": csrf, "body": "Материалы проверены."},
        files=[("files", ("report.jpg", _jpeg_with_exif(), "image/jpeg"))],
        follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        msg = db.query(Message).filter(Message.ticket_id == world.customer_ticket_id).one()
        assert msg.kind == "admin" and msg.author_id == world.admin_id
        assert msg.is_copy is False and msg.body == "Материалы проверены."
        f = db.query(FindingFile).filter(FindingFile.message_id == msg.id).one()
        assert f.finding_id == world.finding_id
        assert f.is_copy is True and f.uploaded_by_id == world.admin_id
        assert f.kind == "attachment"
        assert f.version_group == f"m{msg.id}" and f.version == 1
    assert any(n["kind"] == "message" and world.fd in n["title"]
               for n in _notifications(world.owner_id))
    create_events = _audits("message.create")
    assert len(create_events) == 2
    assert all(e["actor_id"] == world.admin_id for e in create_events)
    assert all(world.fd in e["related_ids"] for e in create_events)


def test_reply_foreign_ticket_and_bad_file(world):
    other = _new_finding(world, "on_review", key="reply-other")
    csrf = _csrf(world.admin, f"/admin/cases/{world.fd}")

    # чужой тикет другого дела — 404, сообщение не создаётся
    r = world.admin.post(
        f"/admin/cases/{world.fd}/tickets/{other['agent_ticket_id']}/reply",
        data={"csrf_token": csrf, "body": "чужое"},
        follow_redirects=False,
    )
    assert r.status_code == 404
    # несуществующий тикет — 404
    r = world.admin.post(
        f"/admin/cases/{world.fd}/tickets/999999/reply",
        data={"csrf_token": csrf, "body": "нет"},
        follow_redirects=False,
    )
    assert r.status_code == 404
    # запрещённый файл — flash-ошибка, сообщение не создаётся
    r = world.admin.post(
        f"/admin/cases/{world.fd}/tickets/{world.agent_ticket_id}/reply",
        data={"csrf_token": csrf, "body": "с файлом"},
        files=[("files", ("virus.exe", b"MZ\x90\x00bad", "application/octet-stream"))],
        follow_redirects=False,
    )
    assert r.status_code == 303
    page = world.admin.get(f"/admin/cases/{world.fd}")
    assert "запрещён" in page.text
    with SessionLocal() as db:
        assert db.query(Message).filter(Message.ticket_id == world.agent_ticket_id).count() == 0
        assert db.query(Message).filter(Message.ticket_id == other["agent_ticket_id"]).count() == 0
        assert db.query(FindingFile).filter(FindingFile.message_id.isnot(None)).count() == 0
    assert _audits("message.create") == []


# ---------------------------------------------------------------------------
# Переходы статусов находки
# ---------------------------------------------------------------------------
def test_status_transitions_and_reasons(world):
    # 1) received → on_review (без причины)
    f1 = _new_finding(world, "received", key="st-received")
    r = _post_status(world, f1["fd"], "on_review")
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.get(Finding, f1["id"]).status == "on_review"
    evs = _audits("finding.status")
    assert len(evs) == 1 and evs[0]["object_public_id"] == f1["fd"]
    assert evs[0]["before"]["status"] == "received" and evs[0]["after"]["status"] == "on_review"

    # 2) on_review → clarification_requested БЕЗ причины → ошибка, без изменений
    audit_before = len(_audits("finding.status"))
    r = _post_status(world, world.fd, "clarification_requested", "")
    assert r.status_code == 303
    page = world.admin.get(f"/admin/cases/{world.fd}")
    assert "Для перехода обязательно" in page.text
    with SessionLocal() as db:
        f = db.get(Finding, world.finding_id)
        assert f.status == "on_review" and f.clarification_reason is None
    assert len(_audits("finding.status")) == audit_before

    # 3) on_review → clarification_requested С причиной
    r = _post_status(world, world.fd, "clarification_requested", "Нужны фото VIN")
    assert r.status_code == 303
    with SessionLocal() as db:
        f = db.get(Finding, world.finding_id)
        assert f.status == "clarification_requested"
        assert f.clarification_reason == "Нужны фото VIN"
        assert f.reason == "Нужны фото VIN"
        # сообщение агенту в ветку
        assert db.query(Message).filter(Message.ticket_id == world.agent_ticket_id).count() == 1
    ev = _audits("finding.status")[-1]
    assert ev["object_public_id"] == world.fd
    assert ev["before"]["status"] == "on_review"
    assert ev["after"]["status"] == "clarification_requested"
    assert ev["reason"] == "Нужны фото VIN"
    assert any(n["kind"] == "case" and world.fd in n["title"]
               for n in _notifications(world.agent_id))

    # 4) on_review → rejected: без причины нельзя, с причиной — можно
    f2 = _new_finding(world, "on_review", key="st-reject")
    r = _post_status(world, f2["fd"], "rejected", "")
    assert r.status_code == 303
    page = world.admin.get(f"/admin/cases/{f2['fd']}")
    assert "Для перехода обязательно" in page.text
    with SessionLocal() as db:
        assert db.get(Finding, f2["id"]).status == "on_review"

    r = _post_status(world, f2["fd"], "rejected", "Дубликат находки")
    assert r.status_code == 303
    with SessionLocal() as db:
        f = db.get(Finding, f2["id"])
        assert f.status == "rejected" and f.reason == "Дубликат находки"
        assert f.closed_at is not None
    assert any(n["kind"] == "case" and f2["fd"] in n["title"]
               for n in _notifications(world.agent_id))
    assert any(n["kind"] == "case" and f2["fd"] in n["title"]
               for n in _notifications(world.owner_id))

    # 5) confirmed → completed: completed_at, closed_at, уведомления обеим сторонам
    f3 = _new_finding(world, "confirmed", key="st-complete")
    r = _post_status(world, f3["fd"], "completed")
    assert r.status_code == 303
    with SessionLocal() as db:
        f = db.get(Finding, f3["id"])
        assert f.status == "completed"
        assert f.completed_at is not None and f.closed_at is not None
    assert any(n["kind"] == "case" and f3["fd"] in n["title"] for n in _notifications(world.agent_id))
    assert any(n["kind"] == "case" and f3["fd"] in n["title"] for n in _notifications(world.owner_id))

    # 6) disputed → on_review: причина обязательна
    f4 = _new_finding(world, "disputed", key="st-disputed")
    r = _post_status(world, f4["fd"], "on_review", "")
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.get(Finding, f4["id"]).status == "disputed"
    r = _post_status(world, f4["fd"], "on_review", "Проверили ещё раз")
    assert r.status_code == 303
    with SessionLocal() as db:
        f = db.get(Finding, f4["id"])
        assert f.status == "on_review" and f.reason == "Проверили ещё раз"

    # 7) запрещённый переход: received → completed
    f5 = _new_finding(world, "received", key="st-illegal")
    r = _post_status(world, f5["fd"], "completed")
    assert r.status_code == 303
    page = world.admin.get(f"/admin/cases/{f5['fd']}")
    assert "не разрешён" in page.text
    with SessionLocal() as db:
        assert db.get(Finding, f5["id"]).status == "received"

    # 8) on_review → transferred через смену статуса: transferred_at + уведомление заказчику
    f6 = _new_finding(world, "on_review", key="st-transfer")
    r = _post_status(world, f6["fd"], "transferred")
    assert r.status_code == 303
    with SessionLocal() as db:
        f = db.get(Finding, f6["id"])
        assert f.status == "transferred" and f.transferred_at is not None
    assert any(n["kind"] == "case" and f6["fd"] in n["title"]
               for n in _notifications(world.owner_id))

    # аудит: у каждого успешного перехода — событие finding.status
    successful = 1 + 1 + 1 + 1 + 1 + 1
    assert len(_audits("finding.status")) == successful


# ---------------------------------------------------------------------------
# Очередь модерации материалов
# ---------------------------------------------------------------------------
def test_materials_queue_shows_pending_and_is_read_only(world):
    with SessionLocal() as db:
        agent = db.get(User, world.agent_id)
        owner = db.get(User, world.owner_id)
        m_agent = add_message(db, db.get(Ticket, world.agent_ticket_id), agent,
                              "Нашёл технику, звоните +7 999 123-45-67", kind="user")
        add_message(db, db.get(Ticket, world.agent_ticket_id), agent,
                    "Уже передано заказчику", kind="user", approved_for_transfer=True)
        m_customer = add_message(db, db.get(Ticket, world.customer_ticket_id), owner,
                                 "Мой номер +7 916 555-44-33", kind="user")
        f = _store_file_row(db, db.get(Finding, world.finding_id), agent, message=m_agent)
        db.commit()
        counts_before = (
            db.query(Message).count(), db.query(AuditEvent).count(),
            db.query(Notification).count(), db.query(Finding).filter(Finding.status == "on_review").count(),
            db.query(FindingFile).count(),
        )
        agent_msg_id, customer_msg_id, file_id = m_agent.id, m_customer.id, f.id

    html = world.admin.get("/admin/moderation/materials").text
    assert world.fd in html
    assert f"/admin/cases/{world.fd}" in html
    # замаскированный текст и найденные контакты (mask_report)
    assert "[телефон скрыт]" in html
    assert "+7 999 123-45-67" in html and "+7 916 555-44-33" in html
    assert f"/files/{file_id}" in html
    # уже переданное сообщение в очередь не попадает
    assert "Уже передано заказчику" not in html

    # фильтры по ветке
    agent_html = world.admin.get("/admin/moderation/materials?flow=agent").text
    assert "+7 999 123-45-67" in agent_html and "+7 916 555-44-33" not in agent_html
    customer_html = world.admin.get("/admin/moderation/materials?flow=customer").text
    assert "+7 916 555-44-33" in customer_html and "+7 999 123-45-67" not in customer_html
    all_html = world.admin.get("/admin/moderation/materials?flow=all").text
    assert "+7 999 123-45-67" in all_html and "+7 916 555-44-33" in all_html

    # GET ничего не меняет
    with SessionLocal() as db:
        counts_after = (
            db.query(Message).count(), db.query(AuditEvent).count(),
            db.query(Notification).count(), db.query(Finding).filter(Finding.status == "on_review").count(),
            db.query(FindingFile).count(),
        )
        assert counts_after == counts_before
        assert db.get(Message, agent_msg_id).approved_for_transfer is False
        assert db.get(Message, customer_msg_id).approved_for_transfer is False

    # после передачи сообщение уходит из очереди
    csrf = _csrf(world.admin, f"/admin/cases/{world.fd}")
    r = world.admin.post(
        f"/admin/cases/{world.fd}/transfer",
        data={"csrf_token": csrf, "source_message_id": agent_msg_id,
              "file_ids": str(file_id), "reason": "В очередь не должно попадать"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    agent_html = world.admin.get("/admin/moderation/materials?flow=agent").text
    assert "+7 999 123-45-67" not in agent_html
    # а сообщение заказчика всё ещё ждёт возврата
    customer_html = world.admin.get("/admin/moderation/materials?flow=customer").text
    assert "+7 916 555-44-33" in customer_html


def test_extract_file_metadata_jpeg_pdf_docx_and_in_admin_views(world):
    """п. 18 ТЗ: администратор видит метаданные файлов (EXIF, PDF, DOCX) в очереди и деле."""
    from pypdf import PdfWriter
    from docx import Document

    # Единично: JPEG EXIF.
    meta = extract_file_metadata(_jpeg_with_exif(), "photo.jpg", "image/jpeg")
    labels = {m["label"]: m["value"] for m in meta}
    assert labels.get("Камера (Make)") == "BPLTestCam"
    assert labels.get("Модель") == "SecretModel"

    # PDF: свойства документа.
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    w.add_metadata({"/Author": "Иван Автор", "/Producer": "BPL Writer", "/Title": "Секретный отчёт"})
    buf = io.BytesIO()
    w.write(buf)
    pdf_meta = {m["label"]: m["value"] for m in extract_file_metadata(buf.getvalue(), "doc.pdf", "application/pdf")}
    assert pdf_meta.get("Автор") == "Иван Автор"
    assert pdf_meta.get("Производитель") == "BPL Writer"
    assert pdf_meta.get("Заголовок") == "Секретный отчёт"

    # DOCX: core properties.
    doc = Document()
    doc.add_paragraph("Текст")
    doc.core_properties.author = "Пётр Автор"
    doc.core_properties.title = "Черновик"
    dbuf = io.BytesIO()
    doc.save(dbuf)
    docx_meta = {m["label"]: m["value"] for m in extract_file_metadata(dbuf.getvalue(), "doc.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")}
    assert docx_meta.get("Автор") == "Пётр Автор"
    assert docx_meta.get("Заголовок") == "Черновик"

    # В живых админ-экранах: очередь модерации и карточка дела.
    with SessionLocal() as db:
        agent = db.get(User, world.agent_id)
        m_agent = add_message(db, db.get(Ticket, world.agent_ticket_id), agent,
                              "Фото с EXIF во вложении", kind="user")
        f = _store_file_row(db, db.get(Finding, world.finding_id), agent, message=m_agent)
        db.commit()
        file_id = f.id
    queue_html = world.admin.get("/admin/moderation/materials?flow=agent").text
    assert "Метаданные" in queue_html
    assert "BPLTestCam" in queue_html and "SecretModel" in queue_html
    assert f"/files/{file_id}" in queue_html
    case_html = world.admin.get(f"/admin/cases/{world.fd}").text
    assert "Метаданные файла" in case_html
    assert "BPLTestCam" in case_html and "SecretModel" in case_html
