"""Тесты исправлений админ-ядра BPL (дефекты 3, 16 и замечания).

Покрытие:
  * выход из тупика «Запрошено уточнение» и полный цикл до completed;
  * EQ-ID техники в карточке дела;
  * риск раскрытия контактов на странице модерации объявления;
  * before/after (исходный → очищенный текст) в событии message.transfer/forward;
  * документы организации у админа и скачивание только с правом orgs.

Данные создаются напрямую через SessionLocal (модели + сервисы), клиенты — через
TestClient с реальными сессиями (логин по телефону).
"""
from __future__ import annotations

from contextlib import ExitStack
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.db import SessionLocal
from app.main import app
from app.models import (
    AuditEvent,
    Equipment,
    Finding,
    Listing,
    Message,
    MessageRedaction,
    Organization,
    OrganizationDocument,
    OrganizationMember,
    Ticket,
    User,
)
from app.security import hash_password, normalize_phone
from app.services.files import validate_and_store
from app.services.ids import next_public_id
from app.services.redaction import mask_text
from app.services.tickets import add_message, ensure_tickets
from app.timeutil import now_utc
from tests.helpers import accept_current_consents, get_csrf, login, make_admin

SUPER_PHONE = "+79990000290"
CASES_ADMIN_PHONE = "+79990000291"   # findings/tickets/materials, без orgs
ORGS_ADMIN_PHONE = "+79990000292"    # только orgs
AGENT_PHONE = "+79990000201"
OWNER_PHONE = "+79990000202"


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------
def _new_user(db, role: str, phone: str, name: str) -> User:
    user = User(
        public_id=next_public_id(db, "agent" if role == "agent" else "staff"),
        role=role,
        phone=normalize_phone(phone),
        email=f"{role}@example.test",
        password_hash=hash_password("password123"),
        name=name,
        phone_verified_at=now_utc(),
    )
    db.add(user)
    db.flush()
    return user


def _new_finding(world, status: str = "on_review", key: str = "fix-1") -> tuple[str, int]:
    with SessionLocal() as db:
        finding = Finding(
            public_id=next_public_id(db, "finding"),
            listing_id=world.listing_id,
            agent_id=world.agent_id,
            status=status,
            description="Найдена техника на стоянке.",
            location_text="Москва, ул. Тверская, 1",
            reliability_confirmed=True,
            idempotency_key=key,
        )
        db.add(finding)
        db.flush()
        ensure_tickets(db, finding)
        db.commit()
        return finding.public_id, finding.id


def _new_listing(world, *, title: str, description: str = "",
                 public_title: str | None = None, public_description: str = "",
                 internal_notes: str = "", reward_terms: str = "",
                 status: str = "pending_moderation") -> str:
    with SessionLocal() as db:
        equipment = Equipment(
            public_id=next_public_id(db, "equipment"),
            organization_id=world.org_id,
            category="Экскаваторы",
            brand="CAT",
            model="320",
            year=2020,
            region="moscow",
        )
        db.add(equipment)
        db.flush()
        listing = Listing(
            public_id=next_public_id(db, "listing"),
            organization_id=world.org_id,
            equipment_id=equipment.id,
            created_by_id=world.owner_id,
            status=status,
            title=title,
            description=description,
            public_title=title if public_title is None else public_title,
            public_description=public_description,
            internal_notes=internal_notes,
            reward_terms=reward_terms,
            submitted_at=now_utc(),
        )
        db.add(listing)
        db.commit()
        return listing.public_id


def _post_status(client, fd: str, to_status: str, reason: str = ""):
    csrf = get_csrf(client, f"/admin/cases/{fd}")
    return client.post(
        f"/admin/cases/{fd}/status",
        data={"csrf_token": csrf, "to_status": to_status, "reason": reason},
        follow_redirects=False,
    )


def _add_org_document(world, *, filename: str = "устав.pdf",
                      data: bytes = b"%PDF-1.4\n% test doc\n%%EOF") -> tuple[int, bytes]:
    info = validate_and_store(data, filename, "application/pdf", subdir="orgs/test")
    with SessionLocal() as db:
        doc = OrganizationDocument(
            organization_id=world.org_id,
            original_filename=info["original_filename"],
            stored_path=info["stored_path"],
            content_type=info["content_type"],
            size_bytes=info["size_bytes"],
            uploaded_by_id=world.owner_id,
        )
        db.add(doc)
        db.commit()
        return doc.id, data


# ---------------------------------------------------------------------------
# Фикстура: одна организация, объявление, техника, находка и клиенты
# ---------------------------------------------------------------------------
@pytest.fixture()
def world():
    superadmin = make_admin(phone=SUPER_PHONE, role="superadmin")
    cases_admin = make_admin(
        phone=CASES_ADMIN_PHONE, role="admin",
        permissions=["findings", "tickets", "materials"],
    )
    orgs_admin = make_admin(phone=ORGS_ADMIN_PHONE, role="admin", permissions=["orgs"])

    with SessionLocal() as db:
        agent = _new_user(db, "agent", AGENT_PHONE, "Агент Фиксов")
        owner = _new_user(db, "customer", OWNER_PHONE, "Владелец Фиксов")
        org = Organization(
            public_id=next_public_id(db, "organization"),
            name="ООО Фикс-Лизинг",
            verification_status="verified",
            verification_submitted_at=now_utc(),
        )
        db.add(org)
        db.flush()
        db.add(OrganizationMember(
            public_id=owner.public_id, organization_id=org.id, user_id=owner.id,
            role="owner", view_reward_amounts=True,
        ))
        equipment = Equipment(
            public_id=next_public_id(db, "equipment"),
            organization_id=org.id,
            category="Экскаваторы",
            brand="JCB",
            model="3CX",
            year=2021,
            region="moscow",
        )
        db.add(equipment)
        db.flush()
        listing = Listing(
            public_id=next_public_id(db, "listing"),
            organization_id=org.id,
            equipment_id=equipment.id,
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
            description="Найдена техника на стоянке.",
            location_text="Москва, ул. Тверская, 1",
            reliability_confirmed=True,
            idempotency_key="fix-world-1",
        )
        db.add(finding)
        db.flush()
        agent_ticket, customer_ticket = ensure_tickets(db, finding)
        for user in (superadmin, cases_admin, orgs_admin, agent, owner):
            accept_current_consents(db, user)
        db.commit()

        w = SimpleNamespace(
            superadmin_id=superadmin.id,
            cases_admin_id=cases_admin.id,
            orgs_admin_id=orgs_admin.id,
            agent_id=agent.id,
            owner_id=owner.id,
            org_id=org.id,
            org_public_id=org.public_id,
            equipment_public_id=equipment.public_id,
            listing_id=listing.id,
            listing_pid=listing.public_id,
            finding_id=finding.id,
            fd=finding.public_id,
            agent_ticket_id=agent_ticket.id,
            customer_ticket_id=customer_ticket.id,
        )

    with ExitStack() as stack:
        def make_client(phone: str):
            c = stack.enter_context(TestClient(app))
            login(c, phone)
            return c

        w.superadmin = make_client(SUPER_PHONE)
        w.cases_admin = make_client(CASES_ADMIN_PHONE)
        w.orgs_admin = make_client(ORGS_ADMIN_PHONE)
        w.agent = make_client(AGENT_PHONE)
        w.owner = make_client(OWNER_PHONE)
        yield w


# ---------------------------------------------------------------------------
# Дефект 3: выход из «Запрошено уточнение» и полный цикл дела
# ---------------------------------------------------------------------------
def test_clarification_requested_deadlock_resolved_and_full_cycle(world):
    fd, fid = _new_finding(world, "on_review", key="deadlock-1")

    # on_review → clarification_requested (с причиной)
    r = _post_status(world.cases_admin, fd, "clarification_requested", "Уточните VIN и место")
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.get(Finding, fid).status == "clarification_requested"

    # у админа из этого статуса есть переход «Вернуть на проверку»
    card = world.cases_admin.get(f"/admin/cases/{fd}")
    assert card.status_code == 200
    assert "Вернуть на проверку" in card.text
    assert 'value="on_review"' in card.text
    assert "админ-переходов нет" not in card.text

    # возврат в on_review без причины
    r = _post_status(world.cases_admin, fd, "on_review")
    assert r.status_code == 303
    with SessionLocal() as db:
        finding = db.get(Finding, fid)
        assert finding.status == "on_review"
        assert finding.clarification_reason is None

    # после возврата передача материалов снова доступна
    card = world.cases_admin.get(f"/admin/cases/{fd}")
    assert f"/admin/cases/{fd}/transfer" in card.text
    csrf = get_csrf(world.cases_admin, f"/admin/cases/{fd}")
    r = world.cases_admin.post(
        f"/admin/cases/{fd}/transfer",
        data={"csrf_token": csrf, "masked_body": "Материалы проверены, техника найдена.",
              "reason": "Передача заказчику"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.get(Finding, fid).status == "transferred"

    # заказчик подтверждает → confirmed
    csrf = get_csrf(world.owner, "/")
    r = world.owner.post(
        f"/customer/listings/{world.listing_pid}/results/{fd}/confirm",
        data={"csrf_token": csrf}, follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.get(Finding, fid).status == "confirmed"

    # админ завершает → completed
    r = _post_status(world.cases_admin, fd, "completed")
    assert r.status_code == 303
    with SessionLocal() as db:
        finding = db.get(Finding, fid)
        assert finding.status == "completed"
        assert finding.completed_at is not None and finding.closed_at is not None


# ---------------------------------------------------------------------------
# Дефект 16: EQ-ID техники в карточке дела
# ---------------------------------------------------------------------------
def test_case_card_shows_equipment_public_id(world):
    assert world.equipment_public_id.startswith("EQ-")
    card = world.cases_admin.get(f"/admin/cases/{world.fd}")
    assert card.status_code == 200
    assert world.equipment_public_id in card.text
    assert "Техника (EQ-ID)" in card.text


# ---------------------------------------------------------------------------
# Замечание стр. 17: риск раскрытия контактов при модерации объявления
# ---------------------------------------------------------------------------
def test_moderation_review_shows_contact_risk_in_all_fields(world):
    phone = "+7 916 555-44-33"
    email = "boss.fix@example.test"
    risky_pid = _new_listing(
        world,
        title="Розыск экскаватора",
        description=f"Звоните {phone}",
        public_title="Розыск экскаватора",
        public_description="Разыскивается лизинговая техника.",
        internal_notes=f"Писать на {email}",
        reward_terms="50 000 ₽",
    )
    page = world.superadmin.get(f"/admin/moderation/listings/{risky_pid}")
    assert page.status_code == 200
    assert "Риск раскрытия контактов" in page.text
    assert phone in page.text
    assert email in page.text
    assert "Описание (внутреннее)" in page.text
    assert "Внутренние заметки" in page.text
    assert "При одобрении публикуется только публичная версия" in page.text

    clean_pid = _new_listing(
        world,
        title="Чистое объявление",
        description="Без контактов, только техника.",
        public_title="Чистое объявление",
        public_description="Разыскивается лизинговая техника.",
        internal_notes="Только внутренние детали.",
        reward_terms="50 000 ₽",
    )
    clean_page = world.superadmin.get(f"/admin/moderation/listings/{clean_pid}")
    assert clean_page.status_code == 200
    assert "Контакты не обнаружены" in clean_page.text
    assert "найдены контакты" not in clean_page.text


# ---------------------------------------------------------------------------
# Замечание стр. 18: журнал передачи хранит исходную и очищенную версии текста
# ---------------------------------------------------------------------------
def test_transfer_audit_stores_original_and_masked_versions(world):
    fd, fid = _new_finding(world, "on_review", key="transfer-audit-1")
    original = "Звоните +7 916 555-44-33 или пишите agent.fix@example.test"
    with SessionLocal() as db:
        ticket = (
            db.query(Ticket)
            .filter(Ticket.finding_id == fid, Ticket.flow == "agent_admin")
            .one()
        )
        agent = db.get(User, world.agent_id)
        msg = add_message(db, ticket, agent, original, kind="user")
        db.commit()
        msg_id = msg.id

    csrf = get_csrf(world.cases_admin, f"/admin/cases/{fd}")
    r = world.cases_admin.post(
        f"/admin/cases/{fd}/transfer",
        data={"csrf_token": csrf, "source_message_id": msg_id,
              "reason": "Передача заказчику"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    masked = mask_text(original)

    with SessionLocal() as db:
        event = db.query(AuditEvent).filter(AuditEvent.action == "message.transfer").one()
        assert event.before["body"] == original
        assert event.before["source_message_id"] == msg_id
        assert event.after["body"] == masked
        assert masked == event.after["body"]
        assert "agent.fix@example.test" not in event.after["body"]
        assert event.after["masked"] is True
        assert event.after["target_message_id"] is not None
        redaction = db.query(MessageRedaction).one()
        assert redaction.original_body == original
        assert redaction.masked_body == masked

    # карточка дела показывает журнал обеих версий и детали аудита «до → после»
    card = world.superadmin.get(f"/admin/cases/{fd}")
    assert card.status_code == 200
    assert "Передача материалов: исходный текст → очищенный текст" in card.text
    assert original in card.text
    assert masked in card.text
    assert "message.transfer" in card.text


def test_forward_audit_stores_original_and_masked_versions(world):
    fd, fid = _new_finding(world, "transferred", key="forward-audit-1")
    original = "Верните агенту: мой номер +7 916 555-44-33"
    with SessionLocal() as db:
        ticket = (
            db.query(Ticket)
            .filter(Ticket.finding_id == fid, Ticket.flow == "customer_admin")
            .one()
        )
        owner = db.get(User, world.owner_id)
        msg = add_message(db, ticket, owner, original, kind="user")
        db.commit()
        msg_id = msg.id

    csrf = get_csrf(world.cases_admin, f"/admin/cases/{fd}")
    r = world.cases_admin.post(
        f"/admin/cases/{fd}/forward",
        data={"csrf_token": csrf, "source_message_id": msg_id,
              "reason": "Возврат агенту"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    masked = mask_text(original)

    with SessionLocal() as db:
        event = db.query(AuditEvent).filter(AuditEvent.action == "message.forward").one()
        assert event.before["body"] == original
        assert event.after["body"] == masked
        assert event.after["masked"] is True
        assert event.after["target_message_id"] is not None
        assert "+7 916" not in event.after["body"]


# ---------------------------------------------------------------------------
# Документы организации у админа (дефект 13, поток показа)
# ---------------------------------------------------------------------------
def test_org_documents_listed_and_download_requires_orgs_permission(world):
    doc_id, doc_bytes = _add_org_document(world, filename="устав.pdf")

    with SessionLocal() as db:
        empty_org = Organization(
            public_id=next_public_id(db, "organization"),
            name="ООО Без Документов",
            verification_status="pending",
        )
        db.add(empty_org)
        db.commit()
        empty_org_pid = empty_org.public_id

    page = world.orgs_admin.get("/admin/orgs?status=all")
    assert page.status_code == 200
    assert "устав.pdf" in page.text
    link = f"/admin/orgs/{world.org_public_id}/documents/{doc_id}"
    assert link in page.text
    assert "Документы не загружены" in page.text

    # скачивание с правом orgs: 200, байты совпадают, событие file.download
    r = world.orgs_admin.get(link)
    assert r.status_code == 200
    assert r.content == doc_bytes
    assert "attachment" in r.headers.get("content-disposition", "")
    with SessionLocal() as db:
        event = (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "file.download")
            .order_by(AuditEvent.id.desc())
            .first()
        )
        assert event is not None
        assert event.object_type == "org_doc"
        assert event.object_public_id == f"OD-{doc_id}"
        assert event.actor_id == world.orgs_admin_id
        assert world.org_public_id in (event.related_ids or [])

    # суперадмин имеет право orgs по умолчанию
    assert world.superadmin.get(link).status_code == 200

    # без права orgs — 403 (и страница, и скачивание)
    assert world.cases_admin.get("/admin/orgs?status=all").status_code == 403
    assert world.cases_admin.get(link).status_code == 403

    # документ чужой организации по адресу этой организации — 404
    mismatch = world.orgs_admin.get(
        f"/admin/orgs/{empty_org_pid}/documents/{doc_id}"
    )
    assert mismatch.status_code == 404

    # несуществующий документ — 404
    assert world.orgs_admin.get(
        f"/admin/orgs/{world.org_public_id}/documents/999999"
    ).status_code == 404
