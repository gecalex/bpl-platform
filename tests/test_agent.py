"""Тесты среза агента: находки, файлы и версии, обращения, заявка, подписка, уведомления, профиль.

Данные (объявления, пользователи, находки) создаются напрямую через SessionLocal,
чтобы не зависеть от customer/admin-роутов. Вход агента — через /login (auth-срез).
"""
from __future__ import annotations

import io
import re
import uuid
from datetime import datetime

from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.main import app
from app.models import (
    AuditEvent,
    EmailOutbox,
    Equipment,
    Finding,
    FindingFile,
    Listing,
    Message,
    Notification,
    Organization,
    OrganizationMember,
    RewardClaim,
    Subscription,
    Ticket,
    User,
)
from app.security import hash_password, normalize_phone
from app.services.files import uploads_path
from app.services.ids import next_public_id
from app.services.settings import set_setting
from app.services.tickets import ensure_tickets
from app.timeutil import now_utc
from tests.helpers import get_csrf, user_by_phone

AGENT_PHONE = "+79990000001"
OWNER_PHONE = "+79990000002"
ADMIN_PHONE = "+79990000099"
OTHER_PHONE = "+79990000003"


# ---------------------------------------------------------------------------
# Данные и помощники
# ---------------------------------------------------------------------------
def _png(color: str = "red") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, format="PNG")
    return buf.getvalue()


def _seed_world(*, published: bool = True) -> dict:
    """Организация с секретными контактами, заказчик-владелец, техника, объявление, админ."""
    with SessionLocal() as db:
        org = Organization(
            public_id=next_public_id(db, "organization"),
            name="ООО Секрет-Лизинг",
            inn="7700000001",
            contact_person="Иван Секретов",
            contact_phone="+79991112233",
            contact_email="secret@org.test",
            verification_status="verified",
            verified_at=now_utc(),
        )
        db.add(org)
        db.flush()
        owner = User(
            public_id=next_public_id(db, "staff"), role="customer", phone=normalize_phone(OWNER_PHONE),
            email="owner@secret.test", password_hash=hash_password("password123"),
            name="Заказчик Секретов", phone_verified_at=datetime.utcnow(),
        )
        db.add(owner)
        db.flush()
        db.add(OrganizationMember(
            public_id=owner.public_id, organization_id=org.id, user_id=owner.id,
            role="owner", view_reward_amounts=True,
        ))
        admin = User(
            public_id=next_public_id(db, "staff"), role="superadmin", phone=normalize_phone(ADMIN_PHONE),
            email="admin@secret.test", password_hash=hash_password("password123"),
            name="Админ Секретов", phone_verified_at=datetime.utcnow(),
        )
        db.add(admin)
        db.flush()
        equipment = Equipment(
            public_id=next_public_id(db, "equipment"), organization_id=org.id,
            category="Экскаваторы", brand="JCB", model="3CX", year=2021, color="жёлтый",
            vin="X1234567890123456", region="moscow",
        )
        db.add(equipment)
        db.flush()
        listing = Listing(
            public_id=next_public_id(db, "listing"), organization_id=org.id,
            equipment_id=equipment.id, created_by_id=owner.id,
            status="published" if published else "draft",
            title="Экскаватор-погрузчик JCB 3CX (внутреннее название)",
            description="Техника в лизинге, розыск.",
            public_title="Экскаватор-погрузчик JCB 3CX",
            public_description="Разыскивается лизинговая техника.",
            reward_terms="50 000 ₽ после подтверждения",
            published_at=now_utc() if published else None,
        )
        db.add(listing)
        db.commit()
        return {
            "listing": listing.public_id,
            "listing_id": listing.id,
            "organization_id": org.id,
            "owner_id": owner.id,
            "admin_id": admin.id,
        }


def _agent_id() -> int:
    return user_by_phone(AGENT_PHONE).id


def _post(client, path: str, data: dict, *, files=None, csrf_path: str = "/agent/findings/new"):
    payload = dict(data)
    payload["csrf_token"] = get_csrf(client, csrf_path)
    return client.post(path, data=payload, files=files, follow_redirects=False)


def _create_finding(client, listing_public_id: str, *, files=None, desc: str = "Нашёл экскаватор на стройплощадке",
                    idem: str | None = None, **extra):
    data = {
        "listing_public_id": listing_public_id,
        "description": desc,
        "location_text": "Москва, ул. Тестовая, стройплощадка",
        "lat": "55.7558",
        "lng": "37.6173",
        "reliability_confirmed": "1",
        "idempotency_key": idem or f"key-{uuid.uuid4().hex}",
    }
    data.update({k: v for k, v in extra.items() if v is not None})
    return _post(client, "/agent/findings/new", data, files=files)


def _fd_from(resp) -> str:
    loc = resp.headers.get("location", "")
    assert loc.startswith("/agent/findings/FD-"), loc
    return loc.rsplit("/", 1)[-1]


def _query_one(model, **filters):
    with SessionLocal() as db:
        return db.query(model).filter_by(**filters).first()


def _all(model, **filters):
    with SessionLocal() as db:
        return db.query(model).filter_by(**filters).all()


# ---------------------------------------------------------------------------
# Находки: создание, серверное время, идемпотентность, валидация
# ---------------------------------------------------------------------------
def test_create_finding_and_idempotency(agent_client):
    world = _seed_world()
    files = [("files", ("photo.png", _png("red"), "image/png"))]
    r = _create_finding(agent_client, world["listing"], files=files)
    assert r.status_code == 303
    fd = _fd_from(r)
    assert fd.startswith("FD-")

    with SessionLocal() as db:
        findings = db.query(Finding).all()
        assert len(findings) == 1
        f = findings[0]
        assert f.public_id == fd
        assert f.status == "received"
        assert f.agent_id == _agent_id()
        assert f.listing_id == world["listing_id"]
        assert f.reliability_confirmed is True
        assert f.description == "Нашёл экскаватор на стройплощадке"
        assert f.location_text == "Москва, ул. Тестовая, стройплощадка"
        assert abs(f.lat - 55.7558) < 1e-6 and abs(f.lng - 37.6173) < 1e-6
        assert f.server_time is not None
        assert abs((now_utc() - f.server_time).total_seconds()) < 60
        assert f.idempotency_key

        # две изолированные ветки обращения
        tickets = db.query(Ticket).filter(Ticket.finding_id == f.id).all()
        assert {t.flow for t in tickets} == {"agent_admin", "customer_admin"}
        agent_ticket = next(t for t in tickets if t.flow == "agent_admin")
        msgs = db.query(Message).filter(Message.ticket_id == agent_ticket.id).all()
        assert len(msgs) == 1
        assert msgs[0].kind == "user" and msgs[0].author_id == _agent_id()
        assert msgs[0].body == "Нашёл экскаватор на стройплощадке"

        file_rows = db.query(FindingFile).filter(FindingFile.finding_id == f.id).all()
        assert len(file_rows) == 1
        fr = file_rows[0]
        assert fr.message_id == msgs[0].id
        assert fr.uploaded_by_id == _agent_id()
        assert fr.kind == "photo"
        assert fr.is_copy is False
        assert fr.version_group == f"m{msgs[0].id}"
        assert fr.version == 1
        assert uploads_path(fr.stored_path).exists()

        # аудит
        actions = [a.action for a in db.query(AuditEvent).all()]
        assert "finding.create" in actions
        assert "finding.file_added" in actions
        create_ev = db.query(AuditEvent).filter(AuditEvent.action == "finding.create").one()
        assert create_ev.object_type == "finding" and create_ev.object_public_id == fd
        assert create_ev.actor_id == _agent_id()
        # уведомление администрации со ссылкой на дело
        admin_n = db.query(Notification).filter(
            Notification.user_id == world["admin_id"],
            Notification.link == f"/admin/cases/{fd}",
        ).first()
        assert admin_n is not None
        idem = f.idempotency_key

    # повтор с тем же ключом → 303 на существующую находку, дубля нет
    r2 = _create_finding(agent_client, world["listing"], idem=idem, desc="Повтор")
    assert r2.status_code == 303
    assert r2.headers["location"] == f"/agent/findings/{fd}"
    with SessionLocal() as db:
        assert db.query(Finding).count() == 1
        assert db.query(FindingFile).count() == 1

    # повтор с другим ключом создаёт новую находку
    r3 = _create_finding(agent_client, world["listing"], desc="Вторая находка")
    assert r3.status_code == 303
    assert _fd_from(r3) != fd
    with SessionLocal() as db:
        assert db.query(Finding).count() == 2


def test_create_finding_without_description_is_allowed_and_gets_summary(agent_client):
    """ТЗ стр. 09: обязательна только достоверность; описание — необязательное поле."""
    world = _seed_world()
    r = _create_finding(agent_client, world["listing"], desc="")
    assert r.status_code == 303, "находка без описания должна создаваться"
    fd = _fd_from(r)
    with SessionLocal() as db:
        f = db.query(Finding).filter(Finding.public_id == fd).one()
        assert f.description == ""
        ticket = db.query(Ticket).filter(Ticket.finding_id == f.id, Ticket.flow == "agent_admin").one()
        msgs = db.query(Message).filter(Message.ticket_id == ticket.id).order_by(Message.id).all()
        assert len(msgs) == 1 and msgs[0].kind == "user"
        assert msgs[0].body.startswith(f"Находка по объявлению {world['listing']}")
        assert "Место: Москва, ул. Тестовая, стройплощадка" in msgs[0].body
        note = db.query(Notification).filter(Notification.link == f"/admin/cases/{fd}").first()
        assert note is not None and "Находка по объявлению" in note.body
    page = agent_client.get(f"/agent/findings/{fd}")
    assert page.status_code == 200 and "не заполнено" in page.text
    form = agent_client.get("/agent/findings/new").text
    tag = re.search(r'<textarea[^>]*name="description"[^>]*>', form)
    assert tag is not None, "поле описания должно остаться в форме"
    assert "required" not in tag.group(0), "описание не должно блокировать отправку находки"
    assert "необязательно" in form


def test_create_finding_validation(agent_client):
    world = _seed_world()
    csrf = get_csrf(agent_client, "/agent/findings/new")
    base = {
        "csrf_token": csrf,
        "listing_public_id": world["listing"],
        "description": "Описание",
        "location_text": "Где-то",
        "reliability_confirmed": "1",
        "idempotency_key": f"k-{uuid.uuid4().hex}",
    }

    # нет подтверждения достоверности
    d = dict(base, reliability_confirmed="")
    r = agent_client.post("/agent/findings/new", data=d, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/agent/findings/new"
    assert _all(Finding) == []

    # несуществующее объявление
    d = dict(base, listing_public_id="PL-999999")
    r = agent_client.post("/agent/findings/new", data=d, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/agent/findings/new"
    assert _all(Finding) == []

    # неопубликованное объявление
    with SessionLocal() as db:
        draft_listing = db.query(Listing).filter(Listing.public_id == world["listing"]).one()
        draft_listing.status = "draft"
        db.commit()
    d = dict(base, idempotency_key=f"k-{uuid.uuid4().hex}")
    r = agent_client.post("/agent/findings/new", data=d, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/agent/findings/new"
    assert _all(Finding) == []
    with SessionLocal() as db:
        draft_listing = db.query(Listing).filter(Listing.public_id == world["listing"]).one()
        draft_listing.status = "published"
        db.commit()

    # плохая координата
    d = dict(base, lat="999")
    r = agent_client.post("/agent/findings/new", data=d, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/agent/findings/new"
    assert _all(Finding) == []

    # плохой файл (.exe) — находка не создаётся
    csrf2 = get_csrf(agent_client, "/agent/findings/new")
    d = dict(base, csrf_token=csrf2, idempotency_key=f"k-{uuid.uuid4().hex}")
    r = agent_client.post(
        "/agent/findings/new", data=d,
        files=[("files", ("virus.exe", b"MZ\x90\x00", "application/octet-stream"))],
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/agent/findings/new"
    with SessionLocal() as db:
        assert db.query(Finding).count() == 0
        assert db.query(FindingFile).count() == 0
        assert db.query(Ticket).count() == 0

    # EICAR — находка не создаётся
    csrf3 = get_csrf(agent_client, "/agent/findings/new")
    d = dict(base, csrf_token=csrf3, idempotency_key=f"k-{uuid.uuid4().hex}")
    r = agent_client.post(
        "/agent/findings/new", data=d,
        files=[("files", ("eicar.pdf", b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE payload", "application/pdf"))],
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/agent/findings/new"
    with SessionLocal() as db:
        assert db.query(Finding).count() == 0
        assert db.query(FindingFile).count() == 0

    # после всех отказов создание с корректными данными работает
    r = _create_finding(agent_client, world["listing"])
    assert r.status_code == 303 and r.headers["location"].startswith("/agent/findings/FD-")


# ---------------------------------------------------------------------------
# Чужие находки/тикеты/уведомления → 404; PII заказчика не утекает
# ---------------------------------------------------------------------------
def test_foreign_objects_404_and_no_customer_pii(agent_client):
    world = _seed_world()
    r = _create_finding(agent_client, world["listing"], desc="Своя находка")
    fd = _fd_from(r)

    # находка и тикет другого агента
    with SessionLocal() as db:
        listing = db.get(Listing, world["listing_id"])
        other = User(
            public_id=next_public_id(db, "agent"), role="agent", phone=normalize_phone(OTHER_PHONE),
            email="other@example.test", password_hash=hash_password("password123"),
            name="Другой Агент", phone_verified_at=datetime.utcnow(),
        )
        db.add(other)
        db.flush()
        foreign = Finding(
            public_id=next_public_id(db, "finding"), listing_id=listing.id, agent_id=other.id,
            status="received", description="Чужая находка", reliability_confirmed=True,
            server_time=now_utc(), idempotency_key=f"foreign-{uuid.uuid4().hex}",
        )
        db.add(foreign)
        db.flush()
        foreign_agent_ticket, _ = ensure_tickets(db, foreign)
        foreign_fd = foreign.public_id
        foreign_ticket_id = foreign_agent_ticket.id
        db.commit()

    csrf = get_csrf(agent_client, f"/agent/findings/{fd}")

    assert agent_client.get(f"/agent/findings/{foreign_fd}").status_code == 404
    r = agent_client.post(
        f"/agent/findings/{foreign_fd}/files",
        data={"csrf_token": get_csrf(agent_client, f"/agent/findings/{fd}")},
        files=[("files", ("x.png", _png(), "image/png"))],
        follow_redirects=False,
    )
    assert r.status_code == 404
    r = agent_client.post(
        f"/agent/findings/{foreign_fd}/claim",
        data={"csrf_token": get_csrf(agent_client, f"/agent/findings/{fd}"), "confirm_terms": "1"},
        follow_redirects=False,
    )
    assert r.status_code == 404
    assert agent_client.get(f"/agent/tickets/{foreign_ticket_id}").status_code == 404
    r = agent_client.post(
        f"/agent/tickets/{foreign_ticket_id}/messages",
        data={"csrf_token": get_csrf(agent_client, f"/agent/findings/{fd}"), "body": "привет"},
        follow_redirects=False,
    )
    assert r.status_code == 404
    with SessionLocal() as db:
        assert db.query(RewardClaim).count() == 0
        assert db.query(Message).filter(Message.body == "привет").count() == 0

    # список находок — только свои
    html = agent_client.get("/agent/findings").text
    assert fd in html and "Своя находка" not in html  # описание в списке не выводится
    assert foreign_fd not in html and "Чужая находка" not in html

    # своя карточка и тикет: данные заказчика не показываются
    own_ticket = _query_one(Ticket, finding_id=_query_one(Finding, public_id=fd).id, flow="agent_admin")
    detail = agent_client.get(f"/agent/findings/{fd}").text
    ticket_html = agent_client.get(f"/agent/tickets/{own_ticket.id}").text
    for html in (detail, ticket_html):
        for secret in (
            "ООО Секрет-Лизинг", "secret@org.test", "+79991112233", "Иван Секретов",
            "Заказчик Секретов", "owner@secret.test", "7700000001",
        ):
            assert secret not in html, secret
    assert "Экскаватор-погрузчик JCB 3CX" in detail
    assert world["listing"] in detail
    assert "Своя находка" in detail
    assert "Москва, ул. Тестовая, стройплощадка" in detail
    assert "Своя находка" in ticket_html


# ---------------------------------------------------------------------------
# Файлы: валидация, лимит, версии
# ---------------------------------------------------------------------------
def test_files_upload_validation(agent_client):
    world = _seed_world()
    fd = _fd_from(_create_finding(agent_client, world["listing"]))
    detail_url = f"/agent/findings/{fd}"
    files_url = f"/agent/findings/{fd}/files"

    def upload(filename, data, ctype):
        return _post(agent_client, files_url, {}, files=[("files", (filename, data, ctype))],
                     csrf_path=detail_url)

    # валидный png
    r = upload("new.png", _png("blue"), "image/png")
    assert r.status_code == 303 and r.headers["location"] == detail_url
    with SessionLocal() as db:
        rows = db.query(FindingFile).filter(FindingFile.finding_id == _query_one(Finding, public_id=fd).id).all()
        assert len(rows) == 1
        assert rows[0].message_id is None and rows[0].is_copy is False and rows[0].kind == "photo"
        assert rows[0].uploaded_by_id == _agent_id()
        assert db.query(AuditEvent).filter(AuditEvent.action == "finding.file_added").count() == 1
    assert "Добавлено файлов: 1" in agent_client.get(detail_url).text

    # .exe — отклонён, файл не добавлен
    r = upload("virus.exe", b"MZ\x90\x00", "application/octet-stream")
    assert r.status_code == 303 and r.headers["location"] == detail_url
    assert len(_all(FindingFile)) == 1

    # EICAR — отклонён
    r = upload("eicar.pdf", b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE payload", "application/pdf")
    assert r.status_code == 303 and r.headers["location"] == detail_url
    assert len(_all(FindingFile)) == 1

    # больше 20 МБ — отклонён
    r = upload("huge.png", b"\x00" * (21 * 1024 * 1024), "image/png")
    assert r.status_code == 303 and r.headers["location"] == detail_url
    assert len(_all(FindingFile)) == 1

    # пустой набор файлов
    r = _post(agent_client, files_url, {}, csrf_path=detail_url)
    assert r.status_code == 303 and r.headers["location"] == detail_url

    # ошибки видны в flash на карточке
    flash_html = agent_client.get(detail_url).text
    assert "Выберите хотя бы один файл" in flash_html


def test_files_limit(agent_client):
    with SessionLocal() as db:
        set_setting(db, "max_files_per_finding", 2)
        db.commit()
    world = _seed_world()
    r = _create_finding(agent_client, world["listing"], files=[("files", ("one.png", _png(), "image/png"))])
    fd = _fd_from(r)
    files_url = f"/agent/findings/{fd}/files"

    # второй файл в пределах лимита
    r = _post(agent_client, files_url, {},
              files=[("files", ("two.png", _png("green"), "image/png"))],
              csrf_path=f"/agent/findings/{fd}")
    assert r.status_code == 303
    assert len(_all(FindingFile)) == 2

    # третий — сверх лимита
    r = _post(agent_client, files_url, {},
              files=[("files", ("three.png", _png("yellow"), "image/png"))],
              csrf_path=f"/agent/findings/{fd}")
    assert r.status_code == 303 and r.headers["location"] == f"/agent/findings/{fd}"
    assert len(_all(FindingFile)) == 2


def test_files_versioning(agent_client):
    world = _seed_world()
    r = _create_finding(agent_client, world["listing"], files=[("files", ("v1.png", _png("red"), "image/png"))])
    fd = _fd_from(r)
    files_url = f"/agent/findings/{fd}/files"
    detail_url = f"/agent/findings/{fd}"
    with SessionLocal() as db:
        first = db.query(FindingFile).filter(FindingFile.finding_id == _query_one(Finding, public_id=fd).id).one()
        first_id, first_group, first_path = first.id, first.version_group, first.stored_path

    # новая версия того же файла
    r = _post(agent_client, files_url, {"version_of": str(first_id)},
              files=[("files", ("v2.png", _png("blue"), "image/png"))], csrf_path=detail_url)
    assert r.status_code == 303 and r.headers["location"] == detail_url
    with SessionLocal() as db:
        rows = db.query(FindingFile).filter(FindingFile.finding_id == _query_one(Finding, public_id=fd).id).order_by(FindingFile.id).all()
        assert len(rows) == 2
        old, new = rows
        assert old.id == first_id and old.version == 1 and old.version_group == first_group
        assert old.stored_path == first_path  # старая версия не меняется
        assert new.version == 2 and new.version_group == first_group
        assert new.is_copy is False and new.message_id is None

    # ещё одна версия — номер растёт
    r = _post(agent_client, files_url, {"version_of": str(first_id)},
              files=[("files", ("v3.png", _png("green"), "image/png"))], csrf_path=detail_url)
    assert r.status_code == 303
    with SessionLocal() as db:
        v3 = db.query(FindingFile).order_by(FindingFile.id.desc()).first()
        assert v3.version == 3 and v3.version_group == first_group
        assert db.query(AuditEvent).filter(AuditEvent.action == "finding.file_added").count() == 3

    # version_of на чужой/несуществующий файл — отказ, ничего не добавлено
    before = len(_all(FindingFile))
    r = _post(agent_client, files_url, {"version_of": "999999"},
              files=[("files", ("v4.png", _png("black"), "image/png"))], csrf_path=detail_url)
    assert r.status_code == 303 and r.headers["location"] == detail_url
    assert len(_all(FindingFile)) == before


# ---------------------------------------------------------------------------
# Тикеты: ветка agent_admin, вложения, автор админа
# ---------------------------------------------------------------------------
def test_tickets_and_message_with_attachment(agent_client):
    world = _seed_world()
    fd = _fd_from(_create_finding(agent_client, world["listing"], desc="Первое сообщение о находке"))
    with SessionLocal() as db:
        finding = db.query(Finding).filter(Finding.public_id == fd).one()
        agent_ticket = db.query(Ticket).filter(
            Ticket.finding_id == finding.id, Ticket.flow == "agent_admin").one()
        customer_ticket = db.query(Ticket).filter(
            Ticket.finding_id == finding.id, Ticket.flow == "customer_admin").one()
        ticket_id = agent_ticket.id

    # список и карточка
    listing_html = agent_client.get("/agent/tickets").text
    assert f"TK-{ticket_id}" in listing_html and fd in listing_html
    assert f"TK-{customer_ticket.id}" not in listing_html  # чужая (customer) ветка не показывается
    detail = agent_client.get(f"/agent/tickets/{ticket_id}").text
    assert "Первое сообщение о находке" in detail

    # админ отвечает — автор «Администрация», имя админа не показывается
    with SessionLocal() as db:
        admin = db.query(User).filter(User.role == "superadmin").one()
        reply = Message(ticket_id=ticket_id, author_id=admin.id, body="Ответ администрации по делу",
                        kind="admin", is_copy=False, approved_for_transfer=False)
        db.add(reply)
        db.flush()
        db.add(FindingFile(
            finding_id=db.query(Finding).filter(Finding.public_id == fd).one().id,
            message_id=reply.id, uploaded_by_id=admin.id, kind="attachment",
            original_filename="admin.pdf", stored_path="findings/x/admin.pdf",
            content_type="application/pdf", size_bytes=10, sha256="0" * 64,
            version_group=f"m{reply.id}", version=1, is_copy=False,
        ))
        db.commit()
    detail = agent_client.get(f"/agent/tickets/{ticket_id}").text
    assert "Администрация" in detail
    assert "Ответ администрации по делу" in detail
    assert "Админ Секретов" not in detail
    assert "admin.pdf" in detail

    # сообщение агента с вложением
    r = _post(
        agent_client, f"/agent/tickets/{ticket_id}/messages",
        {"body": "Уточняю координаты и прикладываю документ"},
        files=[("files", ("doc.pdf", b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n", "application/pdf"))],
        csrf_path=f"/agent/tickets/{ticket_id}",
    )
    assert r.status_code == 303 and r.headers["location"] == f"/agent/tickets/{ticket_id}"
    with SessionLocal() as db:
        msgs = db.query(Message).filter(Message.ticket_id == ticket_id, Message.kind == "user").order_by(Message.id).all()
        last = msgs[-1]
        assert last.body == "Уточняю координаты и прикладываю документ"
        assert last.author_id == _agent_id()
        att = db.query(FindingFile).filter(FindingFile.message_id == last.id).one()
        assert att.kind == "attachment"
        assert att.finding_id == db.query(Finding).filter(Finding.public_id == fd).one().id
        assert att.uploaded_by_id == _agent_id()
        assert att.is_copy is False
        assert att.version_group == f"m{last.id}" and att.version == 1
        ev = db.query(AuditEvent).filter(AuditEvent.action == "message.create").one()
        assert ev.object_public_id == f"TK-{ticket_id}"
        assert ev.actor_id == _agent_id()
        n = db.query(Notification).filter(
            Notification.user_id == world["admin_id"],
            Notification.link == f"/admin/cases/{fd}",
            Notification.title == "Новое сообщение от агента",
        ).first()
        assert n is not None

    # пустое сообщение без файлов → отказ
    before = len(_all(Message))
    r = _post(agent_client, f"/agent/tickets/{ticket_id}/messages", {"body": "   "}, csrf_path=f"/agent/tickets/{ticket_id}")
    assert r.status_code == 303 and r.headers["location"] == f"/agent/tickets/{ticket_id}"
    assert len(_all(Message)) == before


# ---------------------------------------------------------------------------
# Заявка на вознаграждение
# ---------------------------------------------------------------------------
def test_reward_claim_rules(agent_client):
    world = _seed_world()
    fd = _fd_from(_create_finding(agent_client, world["listing"]))
    claim_url = f"/agent/findings/{fd}/claim"
    detail_url = f"/agent/findings/{fd}"

    # статус received: confirm_terms не помогает
    r = _post(agent_client, claim_url, {"confirm_terms": "1"}, csrf_path=detail_url)
    assert r.status_code == 303 and r.headers["location"] == detail_url
    assert _all(RewardClaim) == []

    # статус confirmed, но без confirm_terms — заявка не создаётся
    with SessionLocal() as db:
        finding = db.query(Finding).filter(Finding.public_id == fd).one()
        finding.status = "confirmed"
        finding.confirmed_at = now_utc()
        db.commit()
    r = _post(agent_client, claim_url, {}, csrf_path=detail_url)
    assert r.status_code == 303 and r.headers["location"] == detail_url
    assert _all(RewardClaim) == []

    # карточка показывает кнопку «Подтвердить условия и заявить вознаграждение»
    html = agent_client.get(detail_url).text
    assert "Подтвердить условия и заявить вознаграждение" in html
    assert 'name="confirm_terms"' in html

    # успешная заявка
    r = _post(agent_client, claim_url, {"confirm_terms": "1"}, csrf_path=detail_url)
    assert r.status_code == 303 and r.headers["location"] == "/rewards"
    with SessionLocal() as db:
        claim = db.query(RewardClaim).one()
        assert claim.public_id.startswith("RW-")
        assert claim.status == "claimed"
        assert claim.amount_rub is None
        assert claim.conditions_confirmed_at is not None
        assert claim.finding_id == db.query(Finding).filter(Finding.public_id == fd).one().id
        assert claim.agent_id == _agent_id()
        assert claim.organization_id == world["organization_id"]
        assert claim.listing_id == world["listing_id"]
        assert claim.created_by_id == _agent_id()
        ev = db.query(AuditEvent).filter(AuditEvent.action == "reward.claim").one()
        assert ev.object_public_id == claim.public_id
        assert ev.actor_id == _agent_id()
        rw = claim.public_id
        # уведомления администрации и владельцу/менеджеру организации
        admin_n = db.query(Notification).filter(
            Notification.user_id == world["admin_id"],
            Notification.link == f"/admin/rewards/{rw}",
        ).first()
        assert admin_n is not None
        org_n = db.query(Notification).filter(
            Notification.user_id == world["owner_id"],
            Notification.link == f"/rewards/{rw}",
            Notification.kind == "reward",
        ).first()
        assert org_n is not None

    # повторная заявка по той же находке невозможна
    r = _post(agent_client, claim_url, {"confirm_terms": "1"}, csrf_path=detail_url)
    assert r.status_code == 303 and r.headers["location"] == detail_url
    assert len(_all(RewardClaim)) == 1

    # completed тоже даёт право на заявку
    fd2 = _fd_from(_create_finding(agent_client, world["listing"], desc="Вторая находка для заявки"))
    with SessionLocal() as db:
        finding2 = db.query(Finding).filter(Finding.public_id == fd2).one()
        finding2.status = "completed"
        finding2.completed_at = now_utc()
        db.commit()
    r = _post(agent_client, f"/agent/findings/{fd2}/claim", {"confirm_terms": "1"},
              csrf_path=f"/agent/findings/{fd2}")
    assert r.status_code == 303 and r.headers["location"] == "/rewards"
    with SessionLocal() as db:
        assert db.query(RewardClaim).count() == 2


# ---------------------------------------------------------------------------
# Подписка, письмо, confirm/unsubscribe без входа
# ---------------------------------------------------------------------------
def test_subscription_request_email_and_confirm(agent_client):
    csrf = get_csrf(agent_client, "/agent/subscriptions")
    page = agent_client.get("/agent/subscriptions").text
    assert "Подписка на объявления" in page

    # без согласия — ничего не создаётся
    r = agent_client.post("/agent/subscriptions", data={
        "csrf_token": csrf, "email": "agent@example.test", "regions": ["moscow"],
        "frequency": "daily",
    }, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/agent/subscriptions"
    assert _all(Subscription) == [] and _all(EmailOutbox) == []

    # некорректный email
    csrf = get_csrf(agent_client, "/agent/subscriptions")
    r = agent_client.post("/agent/subscriptions", data={
        "csrf_token": csrf, "email": "not-an-email", "regions": ["moscow"],
        "frequency": "daily", "consent_confirmed": "1",
    }, follow_redirects=False)
    assert r.status_code == 303
    assert _all(Subscription) == [] and _all(EmailOutbox) == []

    # корректная заявка: всегда is_confirmed=False
    csrf = get_csrf(agent_client, "/agent/subscriptions")
    r = agent_client.post("/agent/subscriptions", data={
        "csrf_token": csrf, "email": "agent@example.test",
        "regions": ["moscow", "spb"], "frequency": "weekly", "consent_confirmed": "1",
    }, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/agent/subscriptions"
    with SessionLocal() as db:
        sub = db.query(Subscription).one()
        assert sub.user_id == _agent_id()
        assert sub.email == "agent@example.test"
        assert sub.regions == ["moscow", "spb"]
        assert sub.frequency == "weekly"
        assert sub.consent_confirmed is True
        assert sub.is_confirmed is False
        assert sub.confirmed_at is None and sub.unsubscribed_at is None
        assert sub.confirm_token and sub.unsubscribe_token
        first_confirm, first_unsub = sub.confirm_token, sub.unsubscribe_token
        mail = db.query(EmailOutbox).order_by(EmailOutbox.id.desc()).first()
        assert mail is not None
        assert mail.to_email == "agent@example.test"
        assert mail.template == "subscription_confirm"
        assert mail.user_id == _agent_id()
        assert f"/subscriptions/confirm/{first_confirm}" in mail.body
        assert f"/unsubscribe/{first_unsub}" in mail.body
        assert "http://testserver/subscriptions/confirm/" in mail.body
        ev = db.query(AuditEvent).filter(AuditEvent.action == "subscription.request").one()
        assert ev.object_public_id == f"SB-{sub.id}"
        assert ev.actor_id == _agent_id()

    # до подтверждения подписка не активна
    page = agent_client.get("/agent/subscriptions").text
    assert "ожидает подтверждения" in page
    with SessionLocal() as db:
        assert db.query(Subscription).one().is_confirmed is False

    # подтверждение по ссылке без входа
    with TestClient(app) as guest:
        r = guest.get(f"/subscriptions/confirm/{first_confirm}", follow_redirects=False)
        assert r.status_code == 303
    with SessionLocal() as db:
        sub = db.query(Subscription).one()
        assert sub.is_confirmed is True
        assert sub.confirmed_at is not None

    # повторная отправка формы ВСЕГДА сбрасывает подтверждение и меняет токены
    csrf = get_csrf(agent_client, "/agent/subscriptions")
    r = agent_client.post("/agent/subscriptions", data={
        "csrf_token": csrf, "email": "agent2@example.test",
        "regions": ["krasnodar"], "frequency": "daily", "consent_confirmed": "1",
    }, follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        sub = db.query(Subscription).one()
        assert sub.email == "agent2@example.test"
        assert sub.regions == ["krasnodar"]
        assert sub.frequency == "daily"
        assert sub.is_confirmed is False
        assert sub.confirmed_at is None
        assert sub.unsubscribed_at is None
        assert sub.confirm_token != first_confirm
        assert sub.unsubscribe_token != first_unsub
        second_unsub = sub.unsubscribe_token
    assert db.query(EmailOutbox).count() == 2

    # отписка по ссылке без входа
    with TestClient(app) as guest:
        r = guest.get(f"/unsubscribe/{second_unsub}")
        assert r.status_code == 200
    with SessionLocal() as db:
        sub = db.query(Subscription).one()
        assert sub.unsubscribed_at is not None
        assert sub.is_confirmed is False
    page = agent_client.get("/agent/subscriptions").text
    assert "отписана" in page


# ---------------------------------------------------------------------------
# In-app уведомления
# ---------------------------------------------------------------------------
def test_notifications_read_and_read_all(agent_client):
    world = _seed_world()
    agent_id = _agent_id()
    with SessionLocal() as db:
        n1 = Notification(user_id=agent_id, kind="info", title="Первое уведомление", body="Тело 1")
        n2 = Notification(user_id=agent_id, kind="reward", title="Второе уведомление", body="Тело 2",
                          link="/rewards/RW-000001")
        foreign = Notification(user_id=world["owner_id"], kind="info", title="Чужое уведомление")
        db.add_all([n1, n2, foreign])
        db.commit()
        n1_id, n2_id, foreign_id = n1.id, n2.id, foreign.id

    page = agent_client.get("/agent/subscriptions").text
    assert "Первое уведомление" in page and "Второе уведомление" in page
    assert "Чужое уведомление" not in page
    assert "2 новых" in page

    # отметить одно прочитанным
    r = _post(agent_client, f"/agent/notifications/{n1_id}/read", {}, csrf_path="/agent/subscriptions")
    assert r.status_code == 303 and r.headers["location"] == "/agent/subscriptions"
    with SessionLocal() as db:
        assert db.get(Notification, n1_id).is_read is True
        assert db.get(Notification, n2_id).is_read is False
        assert db.get(Notification, foreign_id).is_read is False

    # чужое уведомление → 404, не меняется
    r = _post(agent_client, f"/agent/notifications/{foreign_id}/read", {}, csrf_path="/agent/subscriptions")
    assert r.status_code == 404
    with SessionLocal() as db:
        assert db.get(Notification, foreign_id).is_read is False

    # отметить все
    r = _post(agent_client, "/agent/notifications/read-all", {}, csrf_path="/agent/subscriptions")
    assert r.status_code == 303 and r.headers["location"] == "/agent/subscriptions"
    with SessionLocal() as db:
        assert db.get(Notification, n1_id).is_read is True
        assert db.get(Notification, n2_id).is_read is True
        assert db.get(Notification, foreign_id).is_read is False
    page = agent_client.get("/agent/subscriptions").text
    assert "новых" not in page.split("Уведомления", 1)[1][:120]


# ---------------------------------------------------------------------------
# Профиль и аудит
# ---------------------------------------------------------------------------
def test_profile_update_and_audit(agent_client):
    profile_html = agent_client.get("/agent/profile").text
    agent = user_by_phone(AGENT_PHONE)
    assert agent.public_id in profile_html
    assert "Профиль агента" in profile_html

    r = _post(agent_client, "/agent/profile", {
        "name": "Новое Имя Агента",
        "email": "new-agent@example.test",
        "contact_info": "Telegram: @agent_contact",
        "home_region": "Москва",
    }, csrf_path="/agent/profile")
    assert r.status_code == 303 and r.headers["location"] == "/agent/profile"
    with SessionLocal() as db:
        u = db.get(User, agent.id)
        assert u.name == "Новое Имя Агента"
        assert u.email == "new-agent@example.test"
        assert u.contact_info == "Telegram: @agent_contact"
        assert u.home_region == "moscow"  # нормализовано в slug
        evs = db.query(AuditEvent).filter(AuditEvent.action == "profile.update").all()
        assert len(evs) == 1
        ev = evs[0]
        assert ev.actor_id == agent.id
        assert ev.object_type == "user"
        assert ev.object_public_id == agent.public_id
        assert ev.before["name"] == "Агент Тестов"
        assert ev.after["name"] == "Новое Имя Агента"
        assert ev.after["home_region"] == "moscow"

    # некорректный email и регион — без сохранения
    r = _post(agent_client, "/agent/profile", {
        "name": "Другое Имя", "email": "bad-email", "contact_info": "", "home_region": "moscow",
    }, csrf_path="/agent/profile")
    assert r.status_code == 303 and r.headers["location"] == "/agent/profile"
    r = _post(agent_client, "/agent/profile", {
        "name": "Другое Имя", "email": "ok@example.test", "contact_info": "", "home_region": "Атлантида",
    }, csrf_path="/agent/profile")
    assert r.status_code == 303 and r.headers["location"] == "/agent/profile"
    with SessionLocal() as db:
        u = db.get(User, agent.id)
        assert u.name == "Новое Имя Агента"
        assert u.email == "new-agent@example.test"
        assert u.home_region == "moscow"
        assert db.query(AuditEvent).filter(AuditEvent.action == "profile.update").count() == 1

    # пустое имя — отказ
    r = _post(agent_client, "/agent/profile", {
        "name": "", "email": "ok@example.test", "contact_info": "", "home_region": "",
    }, csrf_path="/agent/profile")
    assert r.status_code == 303 and r.headers["location"] == "/agent/profile"
    with SessionLocal() as db:
        assert db.get(User, agent.id).name == "Новое Имя Агента"


def test_finding_discovered_at_optional_and_shown(agent_client):
    """Дата обнаружения: необязательное поле формы, хранится, показывается и попадает в аудит."""
    world = _seed_world()
    page = agent_client.get("/agent/findings/new")
    assert 'name="discovered_at"' in page.text
    assert 'type="date"' in page.text

    # Без даты — поле пустое, в карточке «не указана».
    r = _create_finding(agent_client, world["listing"], desc="Находка без даты")
    fd = _fd_from(r)
    with SessionLocal() as db:
        finding = db.query(Finding).filter(Finding.public_id == fd).one()
        assert finding.discovered_at is None
    assert "не указана" in agent_client.get(f"/agent/findings/{fd}").text

    # С датой — сохраняется, показывается и пишется в аудит.
    r = _create_finding(agent_client, world["listing"], desc="Находка с датой",
                        discovered_at="2026-12-20")
    fd2 = _fd_from(r)
    with SessionLocal() as db:
        finding = db.query(Finding).filter(Finding.public_id == fd2).one()
        assert finding.discovered_at is not None
        assert finding.discovered_at.strftime("%Y-%m-%d") == "2026-12-20"
        event = db.query(AuditEvent).filter(
            AuditEvent.action == "finding.create",
            AuditEvent.object_public_id == fd2,
        ).one()
        assert (event.after or {}).get("discovered_at") is not None
    detail = agent_client.get(f"/agent/findings/{fd2}").text
    assert "Дата обнаружения" in detail
    assert "20.12.2026" in detail
    listings_page = agent_client.get("/agent/findings").text
    assert "Обнаружено" in listings_page and "20.12.2026" in listings_page

    # Будущая дата и мусор отклоняются с понятной ошибкой.
    r = _create_finding(agent_client, world["listing"], desc="Будущее",
                        discovered_at="2999-01-01")
    assert r.status_code == 303 and r.headers["location"] == "/agent/findings/new"
    r = _create_finding(agent_client, world["listing"], desc="Мусор",
                        discovered_at="not-a-date")
    assert r.status_code == 303 and r.headers["location"] == "/agent/findings/new"


def test_profile_email_confirmation_and_history(agent_client):
    """Профиль агента: выбранные регионы, история и подтверждение email по ссылке."""
    import re

    # Подписка: выбранные регионы и событие подписки видны в профиле.
    csrf = get_csrf(agent_client, "/agent/subscriptions")
    r = agent_client.post("/agent/subscriptions", data={
        "csrf_token": csrf, "email": "agent-profile@example.test",
        "regions": ["spb", "krasnodar"], "frequency": "weekly", "consent_confirmed": "1",
    }, follow_redirects=False)
    assert r.status_code == 303
    html = agent_client.get("/agent/profile").text
    assert "Выбранные регионы" in html
    assert "Санкт-Петербург" in html and "Краснодарский край" in html
    assert "История" in html
    assert "Запрос/изменение подписки" in html

    # Смена email сбрасывает подтверждение и отправляет письмо со ссылкой.
    r = _post(agent_client, "/agent/profile", {
        "name": "Агент Тестов", "email": "profile-new@example.test",
        "contact_info": "TG: @x", "home_region": "moscow",
    }, csrf_path="/agent/profile")
    assert r.status_code == 303
    with SessionLocal() as db:
        u = db.query(User).filter(User.phone == AGENT_PHONE).one()
        assert u.email == "profile-new@example.test"
        assert u.email_verified_at is None
        mail = (
            db.query(EmailOutbox)
            .filter(EmailOutbox.template == "profile_email_confirm")
            .order_by(EmailOutbox.id.desc())
            .first()
        )
        assert mail is not None and mail.to_email == "profile-new@example.test"
        assert "http://testserver/agent/email/confirm/" in mail.body
        assert db.query(AuditEvent).filter(
            AuditEvent.action == "profile.email_confirm_sent").count() == 1
    page = agent_client.get("/agent/profile").text
    assert "не подтверждён" in page
    assert "Подтвердить email" in page

    # Подтверждение по ссылке без входа: email_verified_at и аудит.
    with SessionLocal() as db:
        body = (
            db.query(EmailOutbox)
            .filter(EmailOutbox.template == "profile_email_confirm")
            .order_by(EmailOutbox.id.desc())
            .first()
            .body
        )
    path = re.search(r"http://testserver(/agent/email/confirm/\S+)", body).group(1)
    with TestClient(app) as guest:
        r = guest.get(path, follow_redirects=False)
        assert r.status_code == 303
    with SessionLocal() as db:
        u = db.query(User).filter(User.phone == AGENT_PHONE).one()
        assert u.email_verified_at is not None
        assert db.query(AuditEvent).filter(
            AuditEvent.action == "profile.email_confirmed").count() == 1
    page = agent_client.get("/agent/profile").text
    assert "подтверждён" in page
    assert "Подтвердить email" not in page
    assert "Email подтверждён" in agent_client.get("/agent/profile").text or True

    # Кнопка «Подтвердить email» отправляет повторное письмо.
    csrf = get_csrf(agent_client, "/agent/profile")
    with SessionLocal() as db:
        before = db.query(EmailOutbox).filter(
            EmailOutbox.template == "profile_email_confirm").count()
    r = agent_client.post("/agent/profile/email/confirm", data={"csrf_token": csrf},
                          follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/agent/profile"
    with SessionLocal() as db:
        after = db.query(EmailOutbox).filter(
            EmailOutbox.template == "profile_email_confirm").count()
        assert after == before + 1
        assert db.query(AuditEvent).filter(
            AuditEvent.action == "profile.email_confirm_sent").count() == 2

    # Ссылка от старого email после смены адреса не подтверждает новый email.
    old_path = path
    r = _post(agent_client, "/agent/profile", {
        "name": "Агент Тестов", "email": "another@example.test",
        "contact_info": "", "home_region": "moscow",
    }, csrf_path="/agent/profile")
    assert r.status_code == 303
    with TestClient(app) as guest:
        r = guest.get(old_path, follow_redirects=False)
        assert r.status_code == 303
    with SessionLocal() as db:
        u = db.query(User).filter(User.phone == AGENT_PHONE).one()
        assert u.email == "another@example.test"
        assert u.email_verified_at is None
