"""Тесты админ-ядра C: вознаграждения, тикеты-обзор, аудит/CSV, настройки, доступы.

Данные создаются напрямую через SessionLocal (модели + сервисы), клиенты — через
TestClient с реальным входом по телефону. Все пользователи получают актуальные
согласия, иначе middleware уводит их на /consent.
"""
from __future__ import annotations

import io
import json
from contextlib import ExitStack
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import text

from app.auth import active_grant
from app.db import SessionLocal
from app.main import app
from app.models import (
    AdminPermission,
    AuditEvent,
    ConsentAcceptance,
    ConsentVersion,
    Equipment,
    Finding,
    FindingFile,
    Listing,
    Message,
    Notification,
    Organization,
    OrganizationMember,
    RewardClaim,
    RewardDecision,
    SensitiveAccessGrant,
    Ticket,
    User,
)
from app.security import hash_password, normalize_phone, verify_password
from app.services.ids import next_public_id
from app.services.settings import get_setting
from app.services.tickets import add_message, ensure_tickets
from app.timeutil import now_utc
from tests.helpers import get_csrf, login, make_admin, post_form

AGENT_PHONE = "+79990000101"
OWNER_PHONE = "+79990000102"
MANAGER_PHONE = "+79990000103"
MANAGER_NO_PHONE = "+79990000104"

SUPER_PHONE = "+79990000210"
ADMIN_PHONES = {
    "all": "+79990000211",
    "rewards": "+79990000212",
    "findings": "+79990000213",
    "tickets": "+79990000214",
    "audit": "+79990000215",
    "users": "+79990000216",
    "limited": "+79990000217",
}

AGENT_NAME = "Агент Секретный"
AGENT_EMAIL = "agent.secret@example.test"
OWNER_NAME = "Владелец Секретный"
OWNER_EMAIL = "owner.secret@example.test"
ORG_CONTACT_EMAIL = "org.secret@example.test"
ORG_CONTACT_PHONE = "+7 495 000-00-00"
ORG_CONTACT_PERSON = "Контакт Секретный"
SENSITIVE_MARKERS = [
    AGENT_PHONE, AGENT_EMAIL, AGENT_NAME,
    OWNER_EMAIL, OWNER_NAME,
    ORG_CONTACT_EMAIL, ORG_CONTACT_PHONE, ORG_CONTACT_PERSON,
    "55.7558", "37.6173",
]


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------
def _accept_all_consents(user_id: int) -> None:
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


def _new_user(db, role: str, phone: str, name: str, *, email: str | None = None,
              contact_info: str | None = None) -> User:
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


def _png_bytes() -> bytes:
    img = Image.new("RGB", (8, 8), (10, 20, 30))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _post(client, path: str, data: dict | None = None, *, follow: bool = False):
    return post_form(client, path, data or {}, csrf_path="/", follow=follow)


def _post_files(client, path: str, data: dict, files: dict, *, follow: bool = False):
    payload = dict(data)
    payload["csrf_token"] = get_csrf(client, "/")
    return client.post(path, data=payload, files=files, follow_redirects=follow)


def _claim_snapshot(rw: str) -> dict:
    with SessionLocal() as db:
        claim = db.query(RewardClaim).filter(RewardClaim.public_id == rw).first()
        assert claim is not None
        return {
            "id": claim.id,
            "status": claim.status,
            "amount_rub": claim.amount_rub,
            "payment_document": claim.payment_document,
            "paid_at": claim.paid_at,
            "paid_recorded_by_id": claim.paid_recorded_by_id,
            "decisions": [
                (d.decision, d.reason, d.document, d.author_id)
                for d in (claim.decisions or [])
            ],
        }


def _set_claim(rw: str, **fields) -> None:
    with SessionLocal() as db:
        claim = db.query(RewardClaim).filter(RewardClaim.public_id == rw).first()
        assert claim is not None
        for key, value in fields.items():
            setattr(claim, key, value)
        db.commit()


def _audit_events(action: str | None = None, object_public_id: str | None = None) -> list[AuditEvent]:
    with SessionLocal() as db:
        q = db.query(AuditEvent)
        if action is not None:
            q = q.filter(AuditEvent.action == action)
        if object_public_id is not None:
            q = q.filter(AuditEvent.object_public_id == object_public_id)
        return q.order_by(AuditEvent.id.asc()).all()


def _notifications(user_id: int | None = None, link: str | None = None) -> list[Notification]:
    with SessionLocal() as db:
        q = db.query(Notification)
        if user_id is not None:
            q = q.filter(Notification.user_id == user_id)
        if link is not None:
            q = q.filter(Notification.link == link)
        return q.order_by(Notification.id.asc()).all()


def _ticket_message_count(ticket_id: int) -> int:
    with SessionLocal() as db:
        return db.query(Message).filter(Message.ticket_id == ticket_id).count()


def _add_event(action: str, *, object_type: str = "listing", object_public_id: str = "PL-000001",
               actor: User | None = None, at=None, related_ids: list | None = None,
               before: dict | None = None, after: dict | None = None,
               reason: str | None = None, legal_basis: str = "Основание теста",
               ip: str | None = None) -> int:
    with SessionLocal() as db:
        row = AuditEvent(
            at=at or now_utc(),
            actor_id=actor.id if actor is not None else None,
            actor_public_id=actor.public_id if actor is not None else None,
            actor_role=actor.role if actor is not None else None,
            action=action,
            object_type=object_type,
            object_public_id=object_public_id,
            related_ids=related_ids or [],
            before=before,
            after=after,
            ip=ip,
            legal_basis=legal_basis,
            reason=reason,
        )
        db.add(row)
        db.commit()
        return row.id


# ---------------------------------------------------------------------------
# Фикстуры
# ---------------------------------------------------------------------------
@pytest.fixture()
def world():
    with SessionLocal() as db:
        agent = _new_user(db, "agent", AGENT_PHONE, AGENT_NAME, email=AGENT_EMAIL,
                          contact_info="telegram @agent_secret")
        owner = _new_user(db, "customer", OWNER_PHONE, OWNER_NAME, email=OWNER_EMAIL)
        manager = _new_user(db, "customer", MANAGER_PHONE, "Менеджер Суммы",
                            email="manager@example.test")
        manager_no = _new_user(db, "customer", MANAGER_NO_PHONE, "Менеджер Без Сумм",
                               email="managerno@example.test")

        org = Organization(
            public_id=next_public_id(db, "organization"),
            name="ООО Тест-Лизинг",
            inn="7700000001",
            verification_status="verified",
            verified_at=now_utc(),
            contact_person=ORG_CONTACT_PERSON,
            contact_phone=ORG_CONTACT_PHONE,
            contact_email=ORG_CONTACT_EMAIL,
        )
        db.add(org)
        db.flush()
        db.add(OrganizationMember(public_id=owner.public_id, organization_id=org.id,
                                  user_id=owner.id, role="owner", view_reward_amounts=True))
        db.add(OrganizationMember(public_id=manager.public_id, organization_id=org.id,
                                  user_id=manager.id, role="manager", view_reward_amounts=True))
        db.add(OrganizationMember(public_id=manager_no.public_id, organization_id=org.id,
                                  user_id=manager_no.id, role="manager", view_reward_amounts=False))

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
            description="Техника в лизинге, розыск.",
            public_title="Экскаватор JCB 3CX",
            public_description="Разыскивается лизинговая техника.",
            reward_terms="50 000 ₽ после подтверждения",
            published_at=now_utc(),
        )
        db.add(listing)
        db.flush()
        finding = Finding(
            public_id=next_public_id(db, "finding"),
            listing_id=listing.id,
            agent_id=agent.id,
            status="confirmed",
            description="Найдена техника на стоянке.",
            location_text="Москва, промзона",
            lat=55.7558,
            lng=37.6173,
            reliability_confirmed=True,
            idempotency_key="idem-ops-1",
            server_time=now_utc(),
            conditions_confirmed_at=now_utc(),
        )
        db.add(finding)
        db.flush()
        claim = RewardClaim(
            public_id=next_public_id(db, "reward"),
            finding_id=finding.id,
            listing_id=listing.id,
            organization_id=org.id,
            agent_id=agent.id,
            created_by_id=agent.id,
            status="claimed",
            conditions_confirmed_at=now_utc(),
        )
        db.add(claim)
        db.flush()
        agent_ticket, customer_ticket = ensure_tickets(db, finding)
        db.flush()
        db.commit()

        ids = {
            "agent_id": agent.id, "owner_id": owner.id,
            "manager_id": manager.id, "manager_no_id": manager_no.id,
        }
        ticket_ids = {"agent_ticket_id": agent_ticket.id, "customer_ticket_id": customer_ticket.id}
        finding_id = finding.id
        org_id = org.id
        listing_id = listing.id
        org_public = org.public_id
        listing_public = listing.public_id
        finding_public = finding.public_id
        claim_public = claim.public_id

    for uid in ids.values():
        _accept_all_consents(uid)

    superadmin = make_admin(phone=SUPER_PHONE, role="superadmin")
    _accept_all_consents(superadmin.id)
    admins = {"super": superadmin}
    perms_map = {
        "all": ["rewards", "findings", "tickets", "audit", "users"],
        "rewards": ["rewards"],
        "findings": ["findings"],
        "tickets": ["tickets"],
        "audit": ["audit"],
        "users": ["users"],
        "limited": ["listings"],
    }
    for key, perms in perms_map.items():
        u = make_admin(phone=ADMIN_PHONES[key], role="admin", permissions=perms)
        _accept_all_consents(u.id)
        admins[key] = u

    return SimpleNamespace(
        agent_id=ids["agent_id"], owner_id=ids["owner_id"],
        manager_id=ids["manager_id"], manager_no_id=ids["manager_no_id"],
        org_id=org_id, org_public=org_public,
        listing_id=listing_id, listing_public=listing_public,
        finding_id=finding_id, finding_public=finding_public,
        claim_public=claim_public,
        agent_ticket_id=ticket_ids["agent_ticket_id"],
        customer_ticket_id=ticket_ids["customer_ticket_id"],
        admins=admins,
        super_id=superadmin.id, super_phone=SUPER_PHONE, super_public=superadmin.public_id,
    )


@pytest.fixture()
def clients():
    stack = ExitStack()

    def make(phone: str):
        c = stack.enter_context(TestClient(app))
        login(c, phone)
        return c

    yield make
    stack.close()


# ---------------------------------------------------------------------------
# ВОЗНАГРАЖДЕНИЯ: список, карточка, права
# ---------------------------------------------------------------------------
def test_rewards_list_and_permissions(world, clients):
    _set_claim(world.claim_public, status="approved", amount_rub=50000)

    for key in ("super", "all", "rewards", "findings"):
        phone = world.super_phone if key == "super" else ADMIN_PHONES[key]
        r = clients(phone).get("/admin/rewards")
        assert r.status_code == 200, (key, r.status_code, r.text[:300])

    for key in ("tickets", "audit", "users", "limited"):
        r = clients(ADMIN_PHONES[key]).get("/admin/rewards")
        assert r.status_code == 403, key
    assert clients(AGENT_PHONE).get("/admin/rewards").status_code == 403
    assert clients(OWNER_PHONE).get("/admin/rewards").status_code == 403

    page = clients(ADMIN_PHONES["rewards"]).get("/admin/rewards").text
    assert world.claim_public in page
    assert world.finding_public in page
    with SessionLocal() as db:
        agent = db.get(User, world.agent_id)
        agent_public = agent.public_id
    assert agent_public in page
    assert world.org_public in page
    assert "50000" in page
    assert "Согласовано" in page

    # Фильтр по статусу.
    page_other = clients(ADMIN_PHONES["rewards"]).get("/admin/rewards?status=rejected").text
    assert world.claim_public not in page_other
    page_ok = clients(ADMIN_PHONES["rewards"]).get("/admin/rewards?status=approved").text
    assert world.claim_public in page_ok


def test_reward_detail_forms_and_no_sensitive_data(world, clients):
    _set_claim(world.claim_public, status="approved", amount_rub=50000)
    admin = clients(ADMIN_PHONES["rewards"])
    r = admin.get(f"/admin/rewards/{world.claim_public}")
    assert r.status_code == 200
    html = r.text
    assert world.claim_public in html
    assert world.finding_public in html
    assert world.org_public in html
    assert "50000" in html
    assert "Условия вознаграждения" in html
    assert "50000" in html and "50 000 ₽ после подтверждения" in html
    # Формы текущего статуса: выплата и закрытие.
    assert f"/admin/rewards/{world.claim_public}/paid" in html
    assert f"/admin/rewards/{world.claim_public}/close" in html
    # Чувствительные данные другой стороны в карточку не попадают.
    for marker in SENSITIVE_MARKERS:
        assert marker not in html, marker

    assert admin.get("/admin/rewards/RW-999999").status_code == 404
    limited = clients(ADMIN_PHONES["limited"])
    assert limited.get(f"/admin/rewards/{world.claim_public}").status_code == 403
    assert clients(AGENT_PHONE).get(f"/admin/rewards/{world.claim_public}").status_code == 403


# ---------------------------------------------------------------------------
# ВОЗНАГРАЖДЕНИЯ: approve / reject / dispute / paid / close
# ---------------------------------------------------------------------------
def test_reward_approve_chain_amount_decisions_audit_notifications(world, clients):
    admin = clients(ADMIN_PHONES["rewards"])
    r = _post(admin, f"/admin/rewards/{world.claim_public}/approve",
              {"amount_rub": "75 000", "reason": "Проверено, сумма согласована"})
    assert r.status_code == 303
    assert r.headers["location"] == f"/admin/rewards/{world.claim_public}"

    snap = _claim_snapshot(world.claim_public)
    assert snap["status"] == "approved"
    assert snap["amount_rub"] == 75000
    decisions = snap["decisions"]
    assert [d[0] for d in decisions] == ["under_review", "approved"]
    assert decisions[0][1] == "взято в работу"
    assert decisions[1][1] == "Проверено, сумма согласована"
    assert all(d[3] == world.admins["rewards"].id for d in decisions)

    # Аудит: тематическое событие + обобщённое reward.decision.
    approve = _audit_events("reward.approve", world.claim_public)
    assert len(approve) == 1
    assert approve[0].object_type == "reward"
    assert approve[0].actor_id == world.admins["rewards"].id
    assert approve[0].reason == "Проверено, сумма согласована"
    assert approve[0].after["status"] == "approved"
    assert approve[0].after["amount_rub"] == 75000
    assert approve[0].before["status"] == "claimed"
    assert world.finding_public in approve[0].related_ids
    assert len(_audit_events("reward.decision", world.claim_public)) >= 1

    # Уведомления: агент -> /rewards; владелец и менеджер с правом сумм -> /rewards/RW;
    # менеджер без права видеть суммы не уведомляется.
    agent_notes = _notifications(user_id=world.agent_id)
    assert len(agent_notes) == 1
    assert agent_notes[0].link == "/rewards"
    assert "75000" in agent_notes[0].body

    owner_notes = _notifications(user_id=world.owner_id, link=f"/rewards/{world.claim_public}")
    assert len(owner_notes) == 1
    manager_notes = _notifications(user_id=world.manager_id, link=f"/rewards/{world.claim_public}")
    assert len(manager_notes) == 1
    manager_no_notes = _notifications(user_id=world.manager_no_id)
    assert manager_no_notes == []


def test_reward_approve_requires_amount_and_valid_status(world, clients):
    admin = clients(ADMIN_PHONES["rewards"])
    path = f"/admin/rewards/{world.claim_public}/approve"

    for payload in (
        {"reason": "без суммы"},
        {"amount_rub": "0", "reason": "ноль"},
        {"amount_rub": "-100", "reason": "минус"},
        {"amount_rub": "abc", "reason": "текст"},
        {"amount_rub": "0.5", "reason": "дробь"},
    ):
        r = _post(admin, path, payload)
        assert r.status_code == 303
        snap = _claim_snapshot(world.claim_public)
        assert snap["status"] == "claimed", payload
        assert snap["amount_rub"] is None
        assert snap["decisions"] == []
    assert _audit_events("reward.approve", world.claim_public) == []
    assert _notifications(user_id=world.agent_id) == []

    # Недопустимый статус: уже выплачено/закрыто/согласовано.
    for bad_status in ("approved", "paid", "closed", "rejected"):
        _set_claim(world.claim_public, status=bad_status, amount_rub=50000)
        r = _post(admin, path, {"amount_rub": "50000", "reason": "повтор"})
        assert r.status_code == 303
        assert _claim_snapshot(world.claim_public)["status"] == bad_status
    assert _audit_events("reward.approve", world.claim_public) == []

    # Flash с ошибкой виден после редиректа.
    _set_claim(world.claim_public, status="claimed", amount_rub=None)
    r = post_form(admin, path, {"reason": "без суммы"}, csrf_path=f"/admin/rewards/{world.claim_public}",
                  follow=True)
    assert "Укажите сумму вознаграждения" in r.text


def test_reward_approve_from_under_review_by_findings_admin(world, clients):
    _set_claim(world.claim_public, status="under_review", amount_rub=None)
    admin = clients(ADMIN_PHONES["findings"])
    r = _post(admin, f"/admin/rewards/{world.claim_public}/approve",
              {"amount_rub": "12345", "reason": "ok"})
    assert r.status_code == 303
    snap = _claim_snapshot(world.claim_public)
    assert snap["status"] == "approved"
    assert snap["amount_rub"] == 12345
    assert [d[0] for d in snap["decisions"]] == ["approved"]
    assert snap["decisions"][0][3] == world.admins["findings"].id
    assert _audit_events("reward.approve", world.claim_public)[0].actor_id == world.admins["findings"].id


def test_reward_reject_requires_reason_and_notifies(world, clients):
    admin = clients(ADMIN_PHONES["rewards"])
    path = f"/admin/rewards/{world.claim_public}/reject"
    _set_claim(world.claim_public, status="under_review")

    r = _post(admin, path, {"reason": "   "})
    assert r.status_code == 303
    snap = _claim_snapshot(world.claim_public)
    assert snap["status"] == "under_review"
    assert snap["decisions"] == []
    assert _notifications(user_id=world.agent_id) == []

    r = _post(admin, path, {"reason": "Условия не выполнены"})
    assert r.status_code == 303
    snap = _claim_snapshot(world.claim_public)
    assert snap["status"] == "rejected"
    assert snap["decisions"] == [("rejected", "Условия не выполнены", None, world.admins["rewards"].id)]
    ev = _audit_events("reward.reject", world.claim_public)
    assert len(ev) == 1 and ev[0].reason == "Условия не выполнены"
    assert ev[0].after["status"] == "rejected"
    assert _notifications(user_id=world.agent_id)[0].link == "/rewards"
    assert _notifications(user_id=world.owner_id, link=f"/rewards/{world.claim_public}")

    # Из claimed — автоматически через under_review.
    _set_claim(world.claim_public, status="claimed")
    r = _post(admin, path, {"reason": "Дубликат"})
    assert r.status_code == 303
    snap = _claim_snapshot(world.claim_public)
    assert snap["status"] == "rejected"
    assert [d[0] for d in snap["decisions"][-2:]] == ["under_review", "rejected"]


def test_reward_dispute_requires_reason(world, clients):
    admin = clients(ADMIN_PHONES["rewards"])
    path = f"/admin/rewards/{world.claim_public}/dispute"
    _set_claim(world.claim_public, status="under_review")

    r = _post(admin, path, {})
    assert r.status_code == 303
    assert _claim_snapshot(world.claim_public)["status"] == "under_review"

    r = _post(admin, path, {"reason": "Заказчик оспаривает факт находки"})
    assert r.status_code == 303
    snap = _claim_snapshot(world.claim_public)
    assert snap["status"] == "disputed"
    assert snap["decisions"][-1][0] == "disputed"
    assert snap["decisions"][-1][1] == "Заказчик оспаривает факт находки"
    ev = _audit_events("reward.dispute", world.claim_public)
    assert len(ev) == 1 and ev[0].after["status"] == "disputed"
    assert _notifications(user_id=world.agent_id)[0].link == "/rewards"

    # Из disputed повторный спор недопустим.
    r = _post(admin, path, {"reason": "ещё раз"})
    assert r.status_code == 303
    assert _claim_snapshot(world.claim_public)["status"] == "disputed"


def test_reward_paid_requires_document_and_sets_fields(world, clients):
    admin = clients(ADMIN_PHONES["rewards"])
    path = f"/admin/rewards/{world.claim_public}/paid"
    _set_claim(world.claim_public, status="under_review", amount_rub=50000)
    r = _post(admin, path, {"document": "ПП №1"})
    assert r.status_code == 303
    assert _claim_snapshot(world.claim_public)["status"] == "under_review"

    _set_claim(world.claim_public, status="approved", amount_rub=50000)
    r = _post(admin, path, {"reason": "без документа"})
    assert r.status_code == 303
    snap = _claim_snapshot(world.claim_public)
    assert snap["status"] == "approved"
    assert snap["paid_at"] is None
    assert snap["payment_document"] is None

    r = _post(admin, path, {"document": "ПП №42 от 01.01.2026", "reason": "Выплачено"})
    assert r.status_code == 303
    snap = _claim_snapshot(world.claim_public)
    assert snap["status"] == "paid"
    assert snap["payment_document"] == "ПП №42 от 01.01.2026"
    assert snap["paid_at"] is not None
    assert snap["paid_recorded_by_id"] == world.admins["rewards"].id
    assert snap["amount_rub"] == 50000
    assert snap["decisions"][-1] == ("paid", "Выплачено", "ПП №42 от 01.01.2026", world.admins["rewards"].id)
    ev = _audit_events("reward.paid", world.claim_public)
    assert len(ev) == 1
    assert ev[0].after["status"] == "paid"
    assert ev[0].after["payment_document"] == "ПП №42 от 01.01.2026"
    assert _notifications(user_id=world.agent_id)[0].link == "/rewards"
    assert _notifications(user_id=world.owner_id, link=f"/rewards/{world.claim_public}")


def test_reward_close_matrix(world, clients):
    admin = clients(ADMIN_PHONES["rewards"])
    path = f"/admin/rewards/{world.claim_public}/close"

    _set_claim(world.claim_public, status="claimed")
    r = _post(admin, path, {"reason": "нельзя"})
    assert r.status_code == 303
    assert _claim_snapshot(world.claim_public)["status"] == "claimed"

    # approved -> closed требует причину (матрица).
    _set_claim(world.claim_public, status="approved", amount_rub=50000)
    r = _post(admin, path, {})
    assert r.status_code == 303
    assert _claim_snapshot(world.claim_public)["status"] == "approved"
    r = _post(admin, path, {"reason": "Заявка закрыта по соглашению"})
    assert r.status_code == 303
    snap = _claim_snapshot(world.claim_public)
    assert snap["status"] == "closed"
    assert snap["decisions"][-1][0] == "closed"
    ev = _audit_events("reward.close", world.claim_public)
    assert len(ev) == 1 and ev[0].after["status"] == "closed"
    assert _notifications(user_id=world.agent_id)[0].link == "/rewards"

    # paid -> closed без причины допустимо матрицей.
    _set_claim(world.claim_public, status="paid", amount_rub=50000, paid_at=now_utc())
    r = _post(admin, path, {})
    assert r.status_code == 303
    assert _claim_snapshot(world.claim_public)["status"] == "closed"

    # rejected -> closed.
    _set_claim(world.claim_public, status="rejected")
    r = _post(admin, path, {})
    assert r.status_code == 303
    assert _claim_snapshot(world.claim_public)["status"] == "closed"


def test_reward_transition_generic_contract(world, clients):
    admin = clients(ADMIN_PHONES["rewards"])
    path = f"/admin/rewards/{world.claim_public}/transition"
    _set_claim(world.claim_public, status="under_review", amount_rub=None)

    r = _post(admin, path, {"to_status": "approved", "amount_rub": "80000", "reason": "через матрицу"})
    assert r.status_code == 303
    snap = _claim_snapshot(world.claim_public)
    assert snap["status"] == "approved"
    assert snap["amount_rub"] == 80000
    assert snap["decisions"][-1][0] == "approved"
    ev = _audit_events("reward.decision", world.claim_public)
    assert ev and ev[-1].after["status"] == "approved"

    # approved -> paid без документа запрещён.
    r = _post(admin, path, {"to_status": "paid"})
    assert r.status_code == 303
    assert _claim_snapshot(world.claim_public)["status"] == "approved"
    r = _post(admin, path, {"to_status": "paid", "document": "Док №7"})
    assert r.status_code == 303
    snap = _claim_snapshot(world.claim_public)
    assert snap["status"] == "paid"
    assert snap["payment_document"] == "Док №7"
    assert snap["paid_at"] is not None
    assert snap["paid_recorded_by_id"] == world.admins["rewards"].id

    # Недопустимый переход и неверный статус — без изменений.
    r = _post(admin, path, {"to_status": "approved"})
    assert r.status_code == 303
    assert _claim_snapshot(world.claim_public)["status"] == "paid"
    r = _post(admin, path, {"to_status": "nonsense"})
    assert r.status_code == 303
    assert _claim_snapshot(world.claim_public)["status"] == "paid"


# ---------------------------------------------------------------------------
# ТИКЕТЫ-ОБЗОР
# ---------------------------------------------------------------------------
def _seed_ticket_messages(world):
    with SessionLocal() as db:
        agent = db.get(User, world.agent_id)
        owner = db.get(User, world.owner_id)
        at = db.get(Ticket, world.agent_ticket_id)
        ct = db.get(Ticket, world.customer_ticket_id)
        add_message(db, at, agent, "AGENT-BRANCH-SECRET-1", kind="user")
        add_message(db, ct, owner, "CUSTOMER-BRANCH-SECRET-1", kind="user")
        db.commit()


def test_tickets_overview_permissions_and_filters(world, clients):
    for key in ("super", "all", "tickets", "findings"):
        phone = world.super_phone if key == "super" else ADMIN_PHONES[key]
        r = clients(phone).get("/admin/tickets")
        assert r.status_code == 200, key
    for key in ("rewards", "audit", "users", "limited"):
        assert clients(ADMIN_PHONES[key]).get("/admin/tickets").status_code == 403, key
    assert clients(AGENT_PHONE).get("/admin/tickets").status_code == 403

    admin = clients(ADMIN_PHONES["tickets"])
    page = admin.get("/admin/tickets").text
    assert f"/admin/tickets/{world.agent_ticket_id}" in page
    assert f"/admin/tickets/{world.customer_ticket_id}" in page
    assert f"/admin/cases/{world.finding_public}" in page
    assert "Агент ↔ администратор" in page
    assert "Заказчик ↔ администратор" in page

    page_agent = admin.get("/admin/tickets?flow=agent_admin").text
    assert f"/admin/tickets/{world.agent_ticket_id}" in page_agent
    assert f"/admin/tickets/{world.customer_ticket_id}" not in page_agent
    page_customer = admin.get("/admin/tickets?flow=customer_admin").text
    assert f"/admin/tickets/{world.customer_ticket_id}" in page_customer
    assert f"/admin/tickets/{world.agent_ticket_id}" not in page_customer

    # Статус: закрываем агентскую ветку.
    with SessionLocal() as db:
        t = db.get(Ticket, world.agent_ticket_id)
        t.status = "closed"
        t.closed_at = now_utc()
        db.commit()
    page_open = admin.get("/admin/tickets?status=open").text
    assert f"/admin/tickets/{world.customer_ticket_id}" in page_open
    assert f"/admin/tickets/{world.agent_ticket_id}" not in page_open
    page_closed = admin.get("/admin/tickets?status=closed").text
    assert f"/admin/tickets/{world.agent_ticket_id}" in page_closed
    assert f"/admin/tickets/{world.customer_ticket_id}" not in page_closed
    page_all = admin.get("/admin/tickets").text
    assert f"/admin/tickets/{world.agent_ticket_id}" in page_all
    assert f"/admin/tickets/{world.customer_ticket_id}" in page_all


def test_ticket_detail_branch_isolation(world, clients):
    _seed_ticket_messages(world)
    admin = clients(ADMIN_PHONES["tickets"])

    customer = admin.get(f"/admin/tickets/{world.customer_ticket_id}")
    assert customer.status_code == 200
    html = customer.text
    assert "CUSTOMER-BRANCH-SECRET-1" in html
    assert "AGENT-BRANCH-SECRET-1" not in html
    for marker in (AGENT_PHONE, AGENT_EMAIL, AGENT_NAME):
        assert marker not in html, marker

    agent = admin.get(f"/admin/tickets/{world.agent_ticket_id}")
    assert agent.status_code == 200
    html = agent.text
    assert "AGENT-BRANCH-SECRET-1" in html
    assert "CUSTOMER-BRANCH-SECRET-1" not in html
    for marker in (OWNER_EMAIL, OWNER_NAME, ORG_CONTACT_EMAIL, ORG_CONTACT_PHONE, ORG_CONTACT_PERSON):
        assert marker not in html, marker

    # Чужой/несуществующий тикет и тикет с неизвестной веткой — 404.
    assert admin.get("/admin/tickets/999999").status_code == 404
    with SessionLocal() as db:
        bad = Ticket(finding_id=world.finding_id, listing_id=world.listing_id,
                     flow="unknown_flow", subject="bad", created_by_id=world.owner_id,
                     status="open")
        db.add(bad)
        db.commit()
        bad_id = bad.id
    assert admin.get(f"/admin/tickets/{bad_id}").status_code == 404

    limited = clients(ADMIN_PHONES["limited"])
    assert limited.get(f"/admin/tickets/{world.agent_ticket_id}").status_code == 403


def test_ticket_reply_agent_branch(world, clients):
    _seed_ticket_messages(world)
    admin = clients(ADMIN_PHONES["tickets"])
    before_customer = _ticket_message_count(world.customer_ticket_id)
    r = _post(admin, f"/admin/tickets/{world.agent_ticket_id}/messages",
              {"body": "Ответ агенту по существу"})
    assert r.status_code == 303
    assert r.headers["location"] == f"/admin/tickets/{world.agent_ticket_id}"

    with SessionLocal() as db:
        msgs = db.query(Message).filter(Message.ticket_id == world.agent_ticket_id).order_by(Message.id).all()
        assert msgs[-1].kind == "admin"
        assert msgs[-1].body == "Ответ агенту по существу"
        assert msgs[-1].author_id == world.admins["tickets"].id
        assert msgs[-1].is_copy is False
    assert _ticket_message_count(world.customer_ticket_id) == before_customer

    ev = _audit_events("message.create")
    assert len(ev) == 1
    assert ev[0].object_type == "message"
    assert ev[0].after["flow"] == "agent_admin"
    assert ev[0].after["kind"] == "admin"
    assert world.finding_public in ev[0].related_ids

    notes = _notifications(user_id=world.agent_id)
    assert len(notes) == 1
    assert notes[0].link == f"/agent/tickets/{world.agent_ticket_id}"
    assert "Ответ агенту по существу" in notes[0].body
    assert _notifications(user_id=world.owner_id) == []

    page = admin.get(f"/admin/tickets/{world.agent_ticket_id}").text
    assert "Ответ агенту по существу" in page
    assert "CUSTOMER-BRANCH-SECRET-1" not in page


def test_ticket_reply_customer_branch_with_attachment(world, clients):
    _seed_ticket_messages(world)
    admin = clients(ADMIN_PHONES["tickets"])
    before_agent = _ticket_message_count(world.agent_ticket_id)
    png = _png_bytes()
    r = _post_files(
        admin,
        f"/admin/tickets/{world.customer_ticket_id}/messages",
        {"body": "Ответ заказчику с вложением"},
        {"files": ("photo.png", png, "image/png")},
    )
    assert r.status_code == 303

    with SessionLocal() as db:
        msgs = db.query(Message).filter(Message.ticket_id == world.customer_ticket_id).order_by(Message.id).all()
        msg = msgs[-1]
        assert msg.kind == "admin" and msg.body == "Ответ заказчику с вложением"
        files = db.query(FindingFile).filter(FindingFile.message_id == msg.id).all()
        assert len(files) == 1
        f = files[0]
        assert f.finding_id == world.finding_id
        assert f.uploaded_by_id == world.admins["tickets"].id
        assert f.kind == "attachment"
        assert f.is_copy is True
        assert f.original_filename == "photo.png"
        file_id = f.id
    assert _ticket_message_count(world.agent_ticket_id) == before_agent

    ev = _audit_events("message.create")
    assert len(ev) == 1
    assert ev[0].after["flow"] == "customer_admin"
    assert ev[0].after["attachments"] == 1
    assert world.finding_public in ev[0].related_ids

    for uid in (world.owner_id, world.manager_id, world.manager_no_id):
        notes = _notifications(user_id=uid)
        assert len(notes) == 1, uid
        assert notes[0].link == f"/customer/tickets/{world.customer_ticket_id}"
    assert _notifications(user_id=world.agent_id) == []

    page = admin.get(f"/admin/tickets/{world.customer_ticket_id}").text
    assert "Ответ заказчику с вложением" in page
    assert f"/files/{file_id}" in page
    assert "photo.png" in page
    assert "AGENT-BRANCH-SECRET-1" not in page


def test_ticket_reply_validation_errors(world, clients):
    admin = clients(ADMIN_PHONES["tickets"])
    free_before = _ticket_message_count(world.customer_ticket_id)

    # Пустое сообщение без вложений.
    r = _post(admin, f"/admin/tickets/{world.customer_ticket_id}/messages", {})
    assert r.status_code == 303
    assert _ticket_message_count(world.customer_ticket_id) == free_before

    # Запрещённый тип файла — сообщение не создаётся.
    r = _post_files(
        admin,
        f"/admin/tickets/{world.customer_ticket_id}/messages",
        {"body": "с вирусом"},
        {"files": ("evil.exe", b"MZ\x90\x00test", "application/octet-stream")},
    )
    assert r.status_code == 303
    assert _ticket_message_count(world.customer_ticket_id) == free_before
    assert _audit_events("message.create") == []

    # Несуществующий тикет.
    r = _post(admin, "/admin/tickets/999999/messages", {"body": "нет"})
    assert r.status_code == 404

    # Права: только findings/tickets.
    limited = clients(ADMIN_PHONES["limited"])
    r = _post(limited, f"/admin/tickets/{world.customer_ticket_id}/messages", {"body": "нельзя"})
    assert r.status_code == 403
    assert _ticket_message_count(world.customer_ticket_id) == free_before


# ---------------------------------------------------------------------------
# АУДИТ
# ---------------------------------------------------------------------------
def test_audit_page_permissions_and_display(world, clients):
    actor = world.admins["audit"]
    _add_event("test.audit.event", object_type="reward", object_public_id="RW-777777",
               actor=actor, related_ids=["FD-777777"], before={"status": "claimed"},
               after={"status": "approved", "amount_rub": 1000}, reason="Причина теста",
               legal_basis="Правовое основание теста", ip="10.0.0.1")

    for key in ("super", "all", "audit"):
        phone = world.super_phone if key == "super" else ADMIN_PHONES[key]
        r = clients(phone).get("/admin/audit")
        assert r.status_code == 200, key
    for key in ("rewards", "findings", "tickets", "users", "limited"):
        assert clients(ADMIN_PHONES[key]).get("/admin/audit").status_code == 403, key
    assert clients(AGENT_PHONE).get("/admin/audit").status_code == 403

    page = clients(ADMIN_PHONES["audit"]).get("/admin/audit?action=test.audit.event").text
    assert "test.audit.event" in page
    assert "RW-777777" in page
    assert "FD-777777" in page
    assert "Причина теста" in page
    assert "Правовое основание теста" in page
    assert "10.0.0.1" in page
    assert "<details>" in page
    assert "<summary>before</summary>" in page
    assert "<summary>after</summary>" in page
    assert "status" in page and "approved" in page
    # time UTC+MSK
    assert "UTC" in page and "МСК" in page
    # Секретов/паролей в журнале нет.
    assert "password123" not in page
    assert "scrypt$" not in page


def test_audit_filters(world, clients):
    admin_actor = world.admins["audit"]
    super_actor_user = world.admins["super"]
    _add_event("test.f.actor", object_public_id="PL-ACTOR", actor=admin_actor)
    _add_event("test.f.actor", object_public_id="PL-OTHER", actor=super_actor_user)
    _add_event("test.f.action", object_public_id="PL-ACTION", actor=admin_actor)
    _add_event("test.f.objtype", object_type="reward", object_public_id="RW-OBJ")
    _add_event("test.f.objtype", object_type="listing", object_public_id="PL-OBJ")
    _add_event("test.f.objectid", object_type="finding", object_public_id="FD-REL",
               related_ids=["FD-REL"], actor=admin_actor)

    c = clients(ADMIN_PHONES["audit"])

    page = c.get(f"/admin/audit?actor={admin_actor.public_id}").text
    assert "PL-ACTOR" in page and "PL-OTHER" not in page

    page = c.get("/admin/audit?action=test.f.action").text
    assert "PL-ACTION" in page
    assert "PL-ACTOR" not in page and "RW-OBJ" not in page

    page = c.get("/admin/audit?action=test.f.objtype&object_type=reward").text
    assert "RW-OBJ" in page and "PL-OBJ" not in page

    # object_id по object_public_id и по related_ids.
    page = c.get("/admin/audit?action=test.f.objectid&object_id=FD-REL").text
    assert "FD-REL" in page
    page = c.get("/admin/audit?action=test.f.objectid&object_id=FD-NOPE").text
    assert "FD-REL" not in page
    # Алиас object= (обратная совместимость).
    page = c.get("/admin/audit?action=test.f.objectid&object=FD-REL").text
    assert "FD-REL" in page

    # Некорректная дата не ломает страницу, flash с ошибкой.
    r = c.get("/admin/audit?date_from=not-a-date")
    assert r.status_code == 200
    assert "Некорректная дата" in r.text


def test_audit_date_filters_and_actor_numeric(world, clients):
    now = now_utc()
    old_at = now - timedelta(days=10)
    _add_event("test.d.old", object_public_id="PL-OLD", at=old_at, actor=world.admins["audit"])
    _add_event("test.d.new", object_public_id="PL-NEW", at=now, actor=world.admins["audit"])
    c = clients(ADMIN_PHONES["audit"])

    boundary = (now - timedelta(days=2)).date().isoformat()
    page = c.get(f"/admin/audit?action=test.d.old&date_from={boundary}").text
    assert "PL-OLD" not in page
    page = c.get(f"/admin/audit?action=test.d.new&date_from={boundary}").text
    assert "PL-NEW" in page
    page = c.get(f"/admin/audit?action=test.d.old&date_to={boundary}").text
    assert "PL-OLD" in page
    page = c.get(f"/admin/audit?action=test.d.new&date_to={boundary}").text
    assert "PL-NEW" not in page

    # actor по числовому actor_id.
    page = c.get(f"/admin/audit?action=test.d.new&actor={world.admins['audit'].id}").text
    assert "PL-NEW" in page


def test_audit_pagination(world, clients):
    # 55 событий с уникальным действием, чтобы изолировать выборку.
    with SessionLocal() as db:
        base = now_utc()
        for i in range(1, 56):
            db.add(AuditEvent(
                at=base + timedelta(milliseconds=i), actor_id=None, actor_public_id=None,
                actor_role=None, action="test.bulk", object_type="listing",
                object_public_id=f"PL-BULK-{i:03d}", related_ids=[], before=None, after=None,
                ip=None, legal_basis="Основание", reason=None,
            ))
        db.commit()
    c = clients(ADMIN_PHONES["audit"])
    page1 = c.get("/admin/audit?action=test.bulk").text
    assert "PL-BULK-055" in page1
    assert "PL-BULK-006" in page1
    assert "PL-BULK-005" not in page1
    assert "Страница 1 из 2" in page1
    page2 = c.get("/admin/audit?action=test.bulk&page=2").text
    assert "PL-BULK-005" in page2
    assert "PL-BULK-001" in page2
    assert "PL-BULK-055" not in page2
    assert "Страница 2 из 2" in page2
    # Значение page за пределами — прижимается к последней странице.
    page_big = c.get("/admin/audit?action=test.bulk&page=999").text
    assert "PL-BULK-001" in page_big
    assert "Страница 2 из 2" in page_big
    # Ссылка пагинации сохраняет фильтр.
    assert "action=test.bulk" in page1


def test_audit_csv_superadmin_only_and_export_event(world, clients):
    actor = world.admins["audit"]
    _add_event("test.csv.one", object_type="reward", object_public_id="RW-CSV-1", actor=actor,
               related_ids=["FD-CSV-1"], before={"a": 1}, after={"b": "значение"},
               reason="Причина CSV", legal_basis="Основание CSV", ip="10.1.2.3")
    _add_event("test.csv.two", object_type="listing", object_public_id="PL-CSV-2", actor=actor)

    for key in ("audit", "rewards", "limited", "all"):
        r = clients(ADMIN_PHONES[key]).get("/admin/audit.csv")
        assert r.status_code == 403, key
    assert clients(AGENT_PHONE).get("/admin/audit.csv").status_code == 403

    c = clients(world.super_phone)
    r = c.get("/admin/audit.csv?action=test.csv.one")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    assert "audit.csv" in r.headers["content-disposition"]
    raw = r.content
    assert raw.startswith(b"\xef\xbb\xbf"), "CSV должен быть с UTF-8 BOM"
    text_csv = raw.decode("utf-8-sig")
    lines = text_csv.splitlines()
    header = lines[0]
    assert header == ("id,at_utc,at_msk,actor_public_id,actor_role,action,object_type,"
                      "object_public_id,related_ids,before,after,ip,legal_basis,reason")
    assert len(lines) == 2, lines
    row = lines[1]
    assert "test.csv.one" in row
    assert "RW-CSV-1" in row
    assert "Причина CSV" in row and "Основание CSV" in row
    assert "10.1.2.3" in row
    assert "test.csv.two" not in text_csv
    assert "password123" not in text_csv

    # Экспорт записан в аудит с фильтрами.
    exports = _audit_events("audit.export")
    assert len(exports) == 1
    assert exports[0].actor_id == world.super_id
    assert exports[0].after["filters"]["action"] == "test.csv.one"
    assert exports[0].after["action"] == "test.csv.one"
    assert exports[0].after["rows"] == 1

    # Алиас /admin/audit/export.csv.
    r = c.get("/admin/audit/export.csv?action=test.csv.two")
    assert r.status_code == 200
    assert "test.csv.two" in r.content.decode("utf-8-sig")
    assert len(_audit_events("audit.export")) == 2


def test_audit_table_is_append_only(world):
    _add_event("test.append", object_public_id="PL-APPEND")
    with SessionLocal() as db:
        with pytest.raises(Exception):
            db.execute(text("UPDATE audit_events SET reason='changed' WHERE action='test.append'"))
            db.commit()
        db.rollback()
    with SessionLocal() as db:
        with pytest.raises(Exception):
            db.execute(text("DELETE FROM audit_events WHERE action='test.append'"))
            db.commit()
        db.rollback()
    with SessionLocal() as db:
        row = db.query(AuditEvent).filter(AuditEvent.action == "test.append").first()
        assert row is not None and row.reason is None


# ---------------------------------------------------------------------------
# НАСТРОЙКИ
# ---------------------------------------------------------------------------
def test_settings_page_superadmin_only_and_current_values(world, clients):
    super_c = clients(world.super_phone)
    r = super_c.get("/admin/settings")
    assert r.status_code == 200
    html = r.text
    assert "max_file_size_mb" in html
    assert 'value="20"' in html
    assert "template_listing_published" in html
    assert "Опубликована новая редакция" in html or "/admin/settings/docs" in html

    for key in ("audit", "all", "limited"):
        assert clients(ADMIN_PHONES[key]).get("/admin/settings").status_code == 403, key
    assert clients(AGENT_PHONE).get("/admin/settings").status_code == 403
    assert clients(AGENT_PHONE).post("/admin/settings", data={}).status_code in (400, 403)


def test_settings_update_success_and_audit(world, clients):
    c = clients(world.super_phone)
    r = _post(c, "/admin/settings", {
        "max_file_size_mb": "25",
        "sms_max_attempts": "7",
        "legal_basis": "Новое правовое основание",
        "contact_admin": "Администрация: admin@example.test",
        "template_listing_published": "Объявление опубликовано!",
    })
    assert r.status_code == 303
    assert r.headers["location"] == "/admin/settings"

    with SessionLocal() as db:
        assert get_setting(db, "max_file_size_mb") == 25
        assert get_setting(db, "sms_max_attempts") == 7
        assert get_setting(db, "legal_basis") == "Новое правовое основание"
        assert get_setting(db, "contact_admin") == "Администрация: admin@example.test"
        templates = get_setting(db, "notification_templates")
        assert templates["listing_published"] == "Объявление опубликовано!"
        assert templates["finding_new"] == "Новая находка"  # остальные не потеряны

    ev = _audit_events("settings.update")
    assert len(ev) == 1
    e = ev[0]
    assert e.actor_id == world.super_id
    assert e.object_type == "setting"
    assert e.before["max_file_size_mb"] == 20
    assert e.after["max_file_size_mb"] == 25
    assert e.after["legal_basis"] == "Новое правовое основание"
    assert e.after["notification_templates"]["listing_published"] == "Объявление опубликовано!"
    assert e.before["notification_templates"]["listing_published"] == "Объявление опубликовано"
    assert "max_file_size_mb" in (e.related_ids or [])

    # Повторное сохранение тех же значений не создаёт новое событие.
    r = _post(c, "/admin/settings", {"max_file_size_mb": "25"})
    assert r.status_code == 303
    assert len(_audit_events("settings.update")) == 1


def test_settings_validation_and_forbidden_keys(world, clients):
    c = clients(world.super_phone)
    _post(c, "/admin/settings", {"max_file_size_mb": "25"})
    events_before = len(_audit_events("settings.update"))

    bad_payloads = [
        {"max_file_size_mb": "abc"},
        {"max_file_size_mb": "0"},
        {"max_file_size_mb": "-5"},
        {"max_file_size_mb": "1.5"},
        {"sms_max_attempts": "0"},
        {"sms_max_attempts": "999999"},
        {"legal_basis": "   "},
        {"contact_admin": ""},
        {"template_listing_published": ""},
        {"notification_templates": "not-json"},
        {"notification_templates": json.dumps({"unknown_key": "x"})},
    ]
    for payload in bad_payloads:
        r = _post(c, "/admin/settings", payload)
        assert r.status_code == 303, payload
    with SessionLocal() as db:
        assert get_setting(db, "max_file_size_mb") == 25
        assert get_setting(db, "sms_max_attempts") == 5
        assert get_setting(db, "legal_basis") != "   "
        assert get_setting(db, "contact_admin") != ""
    assert len(_audit_events("settings.update")) == events_before

    # Запрещённые/служебные ключи: вся отправка отклоняется атомарно.
    r = _post(c, "/admin/settings", {
        "max_file_size_mb": "30",
        "sms_max_attempts": "3",
        "is_current": "1",
        "consent_versions": "[]",
        "notification_templates": json.dumps({"listing_published": "ALL"}),
    })
    assert r.status_code == 303
    with SessionLocal() as db:
        assert get_setting(db, "max_file_size_mb") == 25
        assert get_setting(db, "sms_max_attempts") == 5
        assert get_setting(db, "notification_templates")["listing_published"] == "Объявление опубликовано"
        assert db.query(ConsentVersion).count() == 3
    assert len(_audit_events("settings.update")) == events_before

    # После редиректа виден flash об ошибке.
    r = post_form(c, "/admin/settings", {"is_current": "1"}, csrf_path="/admin/settings", follow=True)
    assert "Недопустимый ключ настройки" in r.text

    # JSON-форма шаблонов (алиас email_templates) тоже принимается.
    r = _post(c, "/admin/settings", {
        "email_templates": json.dumps({"finding_new": "Найдена новая техника"}),
    })
    assert r.status_code == 303
    with SessionLocal() as db:
        assert get_setting(db, "notification_templates")["finding_new"] == "Найдена новая техника"
    assert len(_audit_events("settings.update")) == events_before + 1

    # Форма поля в скобках тоже принимается.
    r = _post(c, "/admin/settings", {"notification_templates[listing_published]": "Из бракета"})
    assert r.status_code == 303
    with SessionLocal() as db:
        assert get_setting(db, "notification_templates")["listing_published"] == "Из бракета"
    assert len(_audit_events("settings.update")) == events_before + 2


def test_settings_publish_consent_and_redirect_to_consent(world, clients):
    c = clients(world.super_phone)
    r = _post(c, "/admin/settings/docs", {
        "kind": "privacy",
        "version": "2.0",
        "title": "Политика обработки ПДн (ред. 2.0)",
        "body": "Обновлённый текст политики.",
    })
    assert r.status_code == 303
    assert r.headers["location"] == "/admin/settings"

    with SessionLocal() as db:
        rows = db.query(ConsentVersion).filter(ConsentVersion.kind == "privacy").order_by(ConsentVersion.id).all()
        assert [(x.version, x.is_current) for x in rows] == [("1.0", False), ("2.0", True)]
        cur = rows[-1]
        assert cur.title == "Политика обработки ПДн (ред. 2.0)"
        assert cur.published_by_id == world.super_id
        for other_kind in ("rules", "reward_terms"):
            assert db.query(ConsentVersion).filter(
                ConsentVersion.kind == other_kind, ConsentVersion.is_current.is_(True)
            ).count() == 1

    ev = _audit_events("consent.publish")
    assert len(ev) == 1
    assert ev[0].actor_id == world.super_id
    assert ev[0].after["version"] == "2.0"
    assert ev[0].before["current_version"] == "1.0"

    # Пользователь со старым согласием при следующем запросе уходит на /consent.
    owner = clients(OWNER_PHONE)
    r = owner.get("/customer/listings", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/consent"

    # После принятия нового согласия доступ возвращается.
    _accept_all_consents(world.owner_id)
    r = owner.get("/customer/listings", follow_redirects=False)
    assert r.status_code in (200, 303)
    if r.status_code == 303:
        assert "/consent" not in r.headers.get("location", "")


def test_settings_docs_validation(world, clients):
    c = clients(world.super_phone)
    payloads = [
        {"kind": "bad", "version": "2.0", "title": "T", "body": "B"},
        {"kind": "privacy", "version": "", "title": "T", "body": "B"},
        {"kind": "privacy", "version": "2.0", "title": "", "body": "B"},
        {"kind": "privacy", "version": "2.0", "title": "T", "body": ""},
    ]
    for payload in payloads:
        r = _post(c, "/admin/settings/docs", payload)
        assert r.status_code == 303, payload
    with SessionLocal() as db:
        assert db.query(ConsentVersion).filter(ConsentVersion.kind == "privacy").count() == 1
    assert _audit_events("consent.publish") == []

    # Дубликат версии отклоняется.
    with SessionLocal() as db:
        db.add(ConsentVersion(kind="privacy", version="2.0", title="Старая 2.0", body="...", is_current=False))
        db.commit()
    r = _post(c, "/admin/settings/docs", {"kind": "privacy", "version": "2.0", "title": "T", "body": "B"})
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(ConsentVersion).filter(ConsentVersion.kind == "privacy").count() == 2
        assert db.query(ConsentVersion).filter(ConsentVersion.kind == "privacy", ConsentVersion.is_current.is_(True)).count() == 1
    assert _audit_events("consent.publish") == []

    # Не суперадмин — 403.
    admin = clients(ADMIN_PHONES["audit"])
    r = _post(admin, "/admin/settings/docs", {"kind": "privacy", "version": "3.0", "title": "T", "body": "B"})
    assert r.status_code == 403


# ---------------------------------------------------------------------------
# ДОСТУПЫ: ГРАНТЫ
# ---------------------------------------------------------------------------
def _grant_count() -> int:
    with SessionLocal() as db:
        return db.query(SensitiveAccessGrant).count()


def _grant_by_id(gid: int) -> SensitiveAccessGrant | None:
    with SessionLocal() as db:
        return db.get(SensitiveAccessGrant, gid)


def test_access_page_permissions_and_visibility(world, clients):
    # Суперадмин видит управление грантами, админов и права.
    super_c = clients(world.super_phone)
    r = super_c.get("/admin/access")
    assert r.status_code == 200
    html = r.text
    assert "Выдать грант" in html
    assert "Создать администратора" in html
    assert "Администраторы и права" in html
    for a in world.admins.values():
        assert a.public_id in html

    # Админ с audit/users видит страницу, но только собственные гранты и без форм выдачи.
    with SessionLocal() as db:
        audit_admin = db.get(User, world.admins["audit"].id)
        rewards_admin = db.get(User, world.admins["rewards"].id)
        db.add(SensitiveAccessGrant(admin_id=audit_admin.id, scope="contacts",
                                    reason="Мой грант audit", granted_by_id=world.super_id,
                                    expires_at=now_utc() + timedelta(hours=2)))
        db.add(SensitiveAccessGrant(admin_id=rewards_admin.id, scope="coords",
                                    reason="Чужой грант rewards", granted_by_id=world.super_id,
                                    expires_at=now_utc() + timedelta(hours=2)))
        db.commit()

    r = clients(ADMIN_PHONES["audit"]).get("/admin/access")
    assert r.status_code == 200
    html = r.text
    assert "Мой грант audit" in html
    assert "Чужой грант rewards" not in html
    assert "Выдать грант" not in html
    assert "Создать администратора" not in html

    r = clients(ADMIN_PHONES["users"]).get("/admin/access")
    assert r.status_code == 200
    assert "Чужой грант rewards" not in r.text

    for key in ("rewards", "findings", "tickets", "limited"):
        assert clients(ADMIN_PHONES[key]).get("/admin/access").status_code == 403, key
    assert clients(AGENT_PHONE).get("/admin/access").status_code == 403
    assert clients(OWNER_PHONE).get("/admin/access").status_code == 403


def test_grant_create_validations_and_states(world, clients):
    super_c = clients(world.super_phone)
    admin_id = world.admins["rewards"].id
    future = (now_utc() + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
    past = (now_utc() - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")

    # Валидное создание: contacts.
    r = _post(super_c, "/admin/access", {
        "admin_id": str(admin_id), "scope": "contacts", "reason": "Проверка контактов",
        "expires_at": future, "legal_basis": "Рассмотрение спора",
    })
    assert r.status_code == 303
    with SessionLocal() as db:
        grants = db.query(SensitiveAccessGrant).all()
        assert len(grants) == 1
        g = grants[0]
        assert g.admin_id == admin_id
        assert g.scope == "contacts"
        assert g.reason == "Проверка контактов"
        assert g.granted_by_id == world.super_id
        assert g.revoked_at is None
        assert g.expires_at > now_utc()
        gid = g.id
    ev = _audit_events("sensitive.grant")
    assert len(ev) == 1
    e = ev[0]
    assert e.actor_id == world.super_id
    assert e.reason == "Проверка контактов"
    assert e.legal_basis == "Рассмотрение спора"
    assert e.after["scope"] == "contacts"
    assert e.after["admin_public_id"] == world.admins["rewards"].public_id
    assert world.admins["rewards"].public_id in e.related_ids
    assert "contacts" in e.related_ids

    # Невалидные варианты не создают грант.
    bad = [
        {"admin_id": str(admin_id), "scope": "secrets", "reason": "x", "expires_at": future},
        {"admin_id": str(admin_id), "scope": "contacts", "reason": "", "expires_at": future},
        {"admin_id": str(admin_id), "scope": "contacts", "reason": "x", "expires_at": past},
        {"admin_id": str(admin_id), "scope": "contacts", "reason": "x", "expires_at": "2000-01-01"},
        {"admin_id": str(admin_id), "scope": "contacts", "reason": "x", "expires_at": "not-a-date"},
        {"admin_id": str(admin_id), "scope": "contacts", "reason": "x"},
        {"admin_id": str(world.agent_id), "scope": "contacts", "reason": "x", "expires_at": future},
        {"admin_id": "999999", "scope": "contacts", "reason": "x", "expires_at": future},
    ]
    before = _grant_count()
    for payload in bad:
        r = _post(super_c, "/admin/access", payload)
        assert r.status_code == 303, payload
    assert _grant_count() == before == 1
    assert len(_audit_events("sensitive.grant")) == 1

    # Flash с ошибкой прошлого срока.
    r = post_form(super_c, "/admin/access", {
        "admin_id": str(admin_id), "scope": "coords", "reason": "x", "expires_at": past,
    }, csrf_path="/admin/access", follow=True)
    assert "должен быть в будущем" in r.text

    # Алиас: /admin/access/grants с hours.
    r = _post(super_c, "/admin/access/grants", {
        "admin_id": str(admin_id), "scope": "coords", "reason": "Проверка координат", "hours": "3",
    })
    assert r.status_code == 303
    with SessionLocal() as db:
        g2 = db.query(SensitiveAccessGrant).filter(SensitiveAccessGrant.scope == "coords").first()
        assert g2 is not None
        assert g2.expires_at > now_utc() + timedelta(hours=2)
        assert g2.expires_at < now_utc() + timedelta(hours=4)
    assert len(_audit_events("sensitive.grant")) == 2

    # identity тоже допустим; получатель — суперадмин (роль разрешена).
    r = _post(super_c, "/admin/access", {
        "admin_id": str(world.super_id), "scope": "identity", "reason": "Проверка личности",
        "expires_at": (now_utc() + timedelta(days=1)).strftime("%Y-%m-%d"),
    })
    assert r.status_code == 303
    assert _grant_count() == 3


def test_grant_states_in_list_and_revocation(world, clients):
    super_c = clients(world.super_phone)
    admin_id = world.admins["rewards"].id
    now = now_utc()
    with SessionLocal() as db:
        active_g = SensitiveAccessGrant(admin_id=admin_id, scope="contacts", reason="Активный грант",
                                        granted_by_id=world.super_id, expires_at=now + timedelta(hours=2))
        expired_g = SensitiveAccessGrant(admin_id=admin_id, scope="coords", reason="Истёкший грант",
                                         granted_by_id=world.super_id, expires_at=now - timedelta(hours=2))
        revoked_g = SensitiveAccessGrant(admin_id=admin_id, scope="identity", reason="Отозванный грант",
                                         granted_by_id=world.super_id, expires_at=now + timedelta(hours=2),
                                         revoked_at=now - timedelta(hours=1))
        db.add_all([active_g, expired_g, revoked_g])
        db.commit()
        active_id, expired_id, revoked_id = active_g.id, expired_g.id, revoked_g.id

    html = super_c.get("/admin/access").text
    assert "Активный грант" in html and "Активен" in html
    assert "Истёкший грант" in html and "Истёк" in html
    assert "Отозванный грант" in html and "Отозван" in html

    # Отзыв: reason обязателен.
    r = _post(super_c, f"/admin/access/{active_id}/revoke", {})
    assert r.status_code == 303
    assert _grant_by_id(active_id).revoked_at is None

    r = _post(super_c, f"/admin/access/{active_id}/revoke", {"reason": "Задача закрыта"})
    assert r.status_code == 303
    g = _grant_by_id(active_id)
    assert g.revoked_at is not None
    assert g.revoked_at <= now_utc()
    ev = _audit_events("sensitive.revoke")
    assert len(ev) == 1
    assert ev[0].actor_id == world.super_id
    assert ev[0].reason == "Задача закрыта"
    assert ev[0].after["revoked_at"] is not None
    assert ev[0].after["revoked_by_public_id"] == world.super_public
    assert world.admins["rewards"].public_id in ev[0].related_ids

    # active_grant больше не видит отозванный грант.
    with SessionLocal() as db:
        assert active_grant(db, admin_id, "contacts") is None

    # Повторный отзыв не меняет время и не пишет новое событие.
    first_revoked_at = _grant_by_id(active_id).revoked_at
    r = _post(super_c, f"/admin/access/{active_id}/revoke", {"reason": "повторно"})
    assert r.status_code == 303
    assert _grant_by_id(active_id).revoked_at == first_revoked_at
    assert len(_audit_events("sensitive.revoke")) == 1

    # Алиас и отзыв уже отозванного через него.
    r = _post(super_c, f"/admin/access/grants/{revoked_id}/revoke", {"reason": "по договору"})
    assert r.status_code == 303
    assert _grant_by_id(revoked_id).revoked_at is not None

    # Отзыв истёкшего гранта тоже возможен (фиксация факта).
    r = _post(super_c, f"/admin/access/{expired_id}/revoke", {"reason": "истёк"})
    assert r.status_code == 303
    assert _grant_by_id(expired_id).revoked_at is not None

    # Несуществующий грант — 404.
    r = _post(super_c, "/admin/access/999999/revoke", {"reason": "нет"})
    assert r.status_code == 404


def test_grant_create_revoke_only_superadmin(world, clients):
    admin_id = world.admins["rewards"].id
    future = (now_utc() + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
    payload = {"admin_id": str(admin_id), "scope": "contacts", "reason": "нельзя",
               "expires_at": future}
    for key in ("all", "audit", "users", "rewards"):
        c = clients(ADMIN_PHONES[key])
        assert _post(c, "/admin/access", payload).status_code == 403, key
        assert _post(c, "/admin/access/grants", payload).status_code == 403, key
    assert _grant_count() == 0
    assert _audit_events("sensitive.grant") == []

    with SessionLocal() as db:
        g = SensitiveAccessGrant(admin_id=admin_id, scope="contacts", reason="чей-то",
                                 granted_by_id=world.super_id,
                                 expires_at=now_utc() + timedelta(hours=2))
        db.add(g)
        db.commit()
        gid = g.id
    for key in ("all", "audit", "users"):
        c = clients(ADMIN_PHONES[key])
        assert _post(c, f"/admin/access/{gid}/revoke", {"reason": "нельзя"}).status_code == 403, key
        assert _post(c, f"/admin/access/grants/{gid}/revoke", {"reason": "нельзя"}).status_code == 403, key
    assert _grant_by_id(gid).revoked_at is None
    assert _audit_events("sensitive.revoke") == []

    # Права на грант действуют сразу: выданному гранту суперадмин может отозвать,
    # а обычному админу страница доступна только для просмотра своих.
    assert _post(clients(world.super_phone), f"/admin/access/{gid}/revoke",
                 {"reason": "ок"}).status_code == 303
    assert _grant_by_id(gid).revoked_at is not None


# ---------------------------------------------------------------------------
# ДОСТУПЫ: АДМИНИСТРАТОРЫ И ПРАВА
# ---------------------------------------------------------------------------
def test_admin_create_safe_and_permissions_immediate(world, clients):
    super_c = clients(world.super_phone)
    new_phone = "+79990000299"
    r = _post(super_c, "/admin/access/admins", {
        "phone": new_phone,
        "name": "Новый Админ",
        "password": "password123",
        "permissions": ["rewards", "audit"],
        "role": "superadmin",  # попытка повышения прав игнорируется
    })
    assert r.status_code == 303
    with SessionLocal() as db:
        u = db.query(User).filter(User.phone == normalize_phone(new_phone)).first()
        assert u is not None
        assert u.role == "admin"  # никогда не superadmin
        assert u.name == "Новый Админ"
        assert verify_password("password123", u.password_hash)
        perm = db.query(AdminPermission).filter(AdminPermission.user_id == u.id).first()
        assert perm is not None
        assert sorted(perm.permissions) == ["audit", "rewards"]
        new_id = u.id
        new_public = u.public_id
    ev = _audit_events("admin.grant")
    assert len(ev) == 1
    assert ev[0].actor_id == world.super_id
    assert ev[0].object_public_id == new_public
    assert ev[0].after["role"] == "admin"
    assert ev[0].after["permissions"] == ["audit", "rewards"]
    assert "password123" not in json.dumps(ev[0].after)

    # Права действуют сразу после входа.
    _accept_all_consents(new_id)
    c = clients(new_phone)
    assert c.get("/admin/rewards").status_code == 200
    assert c.get("/admin/access").status_code == 200
    assert c.get("/admin/audit").status_code == 200
    assert c.get("/admin/tickets").status_code == 403
    assert c.get("/admin/settings").status_code == 403

    # Смена прав: убираем audit, оставляем users.
    r = _post(super_c, f"/admin/access/admins/{new_id}/permissions", {"permissions": ["users"]})
    assert r.status_code == 303
    with SessionLocal() as db:
        perm = db.query(AdminPermission).filter(AdminPermission.user_id == new_id).first()
        assert perm.permissions == ["users"]
    assert c.get("/admin/audit").status_code == 403
    assert c.get("/admin/access").status_code == 200
    assert c.get("/admin/rewards").status_code == 403

    # Снятие всех прав.
    r = _post(super_c, f"/admin/access/admins/{new_id}/permissions", {})
    assert r.status_code == 303
    with SessionLocal() as db:
        perm = db.query(AdminPermission).filter(AdminPermission.user_id == new_id).first()
        assert perm.permissions == []
    assert c.get("/admin/access").status_code == 403
    assert c.get("/admin/rewards").status_code == 403

    # Аудит изменений прав: before/after.
    perm_events = _audit_events("admin.grant")
    assert len(perm_events) == 3
    assert perm_events[1].before["permissions"] == ["audit", "rewards"]
    assert perm_events[1].after["permissions"] == ["users"]
    assert perm_events[2].after["permissions"] == []
    assert perm_events[1].object_public_id == new_public


def test_admin_create_validation_and_permission_guards(world, clients):
    super_c = clients(world.super_phone)
    base = {"phone": "+79990000298", "name": "Валидация", "password": "password123",
            "permissions": ["rewards"]}

    bad_payloads = [
        {**base, "phone": "12345"},
        {**base, "name": "   "},
        {**base, "password": "short"},
        {**base, "permissions": ["rewards", "superadmin"]},
        {**base, "phone": OWNER_PHONE},  # телефон уже занят
    ]
    before = 0
    for payload in bad_payloads:
        r = _post(super_c, "/admin/access/admins", payload)
        assert r.status_code == 303, payload
    with SessionLocal() as db:
        assert db.query(User).filter(User.phone == normalize_phone("+79990000298")).count() == 0
    assert _audit_events("admin.grant") == []

    # Нельзя менять права суперадмина.
    r = _post(super_c, f"/admin/access/admins/{world.super_id}/permissions",
              {"permissions": ["rewards"]})
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(AdminPermission).filter(AdminPermission.user_id == world.super_id).count() == 0
    assert _audit_events("admin.grant") == []

    # Нельзя менять права не-администратора (агента).
    r = _post(super_c, f"/admin/access/admins/{world.agent_id}/permissions",
              {"permissions": ["rewards"]})
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(AdminPermission).filter(AdminPermission.user_id == world.agent_id).count() == 0

    # Неизвестное право в обновлении отклоняется, старые права не тронуты.
    target = world.admins["rewards"]
    r = _post(super_c, f"/admin/access/admins/{target.id}/permissions",
              {"permissions": ["rewards", "root"]})
    assert r.status_code == 303
    with SessionLocal() as db:
        perm = db.query(AdminPermission).filter(AdminPermission.user_id == target.id).first()
        assert perm.permissions == ["rewards"]
    assert _audit_events("admin.grant") == []

    # Несуществующий пользователь — 404.
    r = _post(super_c, "/admin/access/admins/999999/permissions", {"permissions": ["rewards"]})
    assert r.status_code == 404

    # Только суперадмин может создавать админов и менять права.
    for key in ("all", "audit", "users"):
        c = clients(ADMIN_PHONES[key])
        assert _post(c, "/admin/access/admins", base).status_code == 403, key
        assert _post(c, f"/admin/access/admins/{target.id}/permissions",
                     {"permissions": ["orgs"]}).status_code == 403, key
    with SessionLocal() as db:
        assert db.query(User).filter(User.phone == normalize_phone("+79990000298")).count() == 0
        perm = db.query(AdminPermission).filter(AdminPermission.user_id == target.id).first()
        assert perm.permissions == ["rewards"]

    # Flash после редиректа.
    r = post_form(super_c, "/admin/access/admins", {**base, "password": "short"},
                  csrf_path="/admin/access", follow=True)
    assert "Пароль администратора должен быть не короче 8 символов" in r.text
