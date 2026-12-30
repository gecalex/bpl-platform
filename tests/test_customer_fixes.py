"""Тесты исправлений кабинета заказчика.

Покрывают: утечку контактов на странице результатов (дефект 1), доступ
наблюдателя к результатам (дефект 4), переход к заявке на вознаграждение
(дефект 15), фильтры в «Моих объявлениях» (дефект 14), добавление сотрудника
из другой организации и переключение организации (дефект 5), документы
организации в профиле (дефект 13).
"""
from __future__ import annotations

import io
import uuid

from fastapi.testclient import TestClient
from PIL import Image

from app.db import SessionLocal
from app.main import app
from app.models import (
    AuditEvent,
    Equipment,
    Finding,
    FindingFile,
    Listing,
    Message,
    Organization,
    OrganizationDocument,
    OrganizationMember,
    RewardClaim,
    User,
)
from app.security import hash_password, normalize_phone
from app.services.files import uploads_path
from app.services.ids import next_public_id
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
)

OWNER_PHONE = "+79990000002"
ADMIN_PERMS = ["findings", "tickets", "listings", "orgs", "users", "materials", "rewards"]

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
# Вспомогательные функции
# ---------------------------------------------------------------------------
def _png(color: str = "red") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, format="PNG")
    return buf.getvalue()


def _pdf(text: str = "Документ организации") -> bytes:
    return (
        b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
        b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\n"
        b"trailer<</Root 1 0 R>>\n%%EOF\n"
    )


def _create_draft(client, *, title: str = FULL["title"], vin: str = FULL["vin"],
                  plate: str = FULL["plate"], category: str = "Экскаваторы") -> str:
    data = dict(FULL)
    data.update(title=title, vin=vin, plate=plate, category=category)
    csrf = get_csrf(client, "/customer/listings/new")
    r = client.post("/customer/listings/new", data={**data, "csrf_token": csrf},
                    follow_redirects=False)
    assert r.status_code == 303, (r.status_code, r.text[:600])
    return r.headers["location"].rstrip("/").split("/")[-1]


def _make_agent(*, phone: str | None = None, name: str = "Агент Секретов",
                email: str = "agent.secret@example.test",
                contact: str = "+7 999 555-55-55") -> dict:
    phone = phone or f"+7999{uuid.uuid4().int % 10_000_000:07d}"
    with SessionLocal() as db:
        user = User(
            public_id=next_public_id(db, "agent"),
            role="agent",
            phone=normalize_phone(phone),
            email=email,
            password_hash=hash_password("password123"),
            name=name,
            contact_info=contact,
            phone_verified_at=now_utc(),
        )
        db.add(user)
        db.commit()
        return {
            "id": user.id,
            "public_id": user.public_id,
            "name": name,
            "phone": phone,
            "email": email,
            "contact": contact,
        }


def _make_finding(pl_id: str, agent_id: int, admin_id: int, owner_id: int, *,
                  status: str = "transferred",
                  description: str = "Найдено возле промзоны: погрузчик у забора",
                  location_text: str = "Промзона, въезд со стороны трассы",
                  admin_body: str = "Передано администрацией: найдено возле промзоны",
                  with_admin_message: bool = True) -> dict:
    """Создать находку и (опционально) одобренное сообщение администрации."""
    with SessionLocal() as db:
        listing = db.query(Listing).filter(Listing.public_id == pl_id).one()
        finding = Finding(
            public_id=next_public_id(db, "finding"),
            listing_id=listing.id,
            agent_id=agent_id,
            status=status,
            description=description,
            location_text=location_text,
            lat=55.123,
            lng=37.456,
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
        admin_msg = None
        copy = None
        if with_admin_message:
            admin_msg = Message(
                ticket_id=customer_ticket.id,
                author_id=admin_id,
                body=admin_body,
                kind="admin",
                is_copy=True,
                approved_for_transfer=True,
                created_at=now_utc(),
            )
            db.add(admin_msg)
            db.flush()
            copy = FindingFile(
                finding_id=finding.id,
                message_id=admin_msg.id,
                uploaded_by_id=admin_id,
                kind="photo",
                original_filename="copy_customer.jpg",
                stored_path="transmitted/copy_customer.jpg",
                content_type="image/jpeg",
                size_bytes=10,
                sha256="b" * 64,
                version_group="v1",
                version=1,
                is_copy=True,
            )
            db.add(copy)
            db.flush()
        db.commit()
        return {
            "finding_id": finding.id,
            "fd": finding.public_id,
            "customer_ticket_id": customer_ticket.id,
            "agent_ticket_id": agent_ticket.id,
            "admin_msg_id": admin_msg.id if admin_msg is not None else None,
            "copy_id": copy.id if copy is not None else None,
        }


def _result_scenario(client, *, status: str = "transferred",
                     reward_amount: int | None = None,
                     with_admin_message: bool = True,
                     description: str | None = None,
                     admin_body: str | None = None,
                     location_text: str | None = None) -> dict:
    pl = _create_draft(client)
    owner = user_by_phone(OWNER_PHONE)
    org = org_of(owner)
    agent = _make_agent()
    admin = make_admin(phone="+79990000099", role="admin", permissions=ADMIN_PERMS)
    kwargs = {"status": status, "with_admin_message": with_admin_message}
    if description is not None:
        kwargs["description"] = description
    if admin_body is not None:
        kwargs["admin_body"] = admin_body
    if location_text is not None:
        kwargs["location_text"] = location_text
    data = _make_finding(pl, agent["id"], admin.id, owner.id, **kwargs)
    data["claim_public_id"] = None
    if reward_amount is not None:
        with SessionLocal() as db:
            listing = db.query(Listing).filter(Listing.public_id == pl).one()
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
            data["claim_public_id"] = claim.public_id
    data.update({"pl": pl, "agent": agent, "admin": admin, "owner": owner, "org": org})
    return data


# ---------------------------------------------------------------------------
# Дефект 1: утечка контактов на странице результатов
# ---------------------------------------------------------------------------
def test_results_use_only_approved_admin_description_and_hide_contacts(customer_client):
    secret_phone = "+7 916 555-44-33"
    secret_email = "agent.secret@example.test"
    secret_telegram = "@agent_secret"
    data = _result_scenario(
        customer_client,
        description=f"Найдено возле промзоны: погрузчик у забора. Звоните {secret_phone}, {secret_email}, {secret_telegram}",
        admin_body="Материалы проверены администрацией: техника найдена, описание согласовано.",
    )
    r = customer_client.get(f"/customer/listings/{data['pl']}/results")
    assert r.status_code == 200
    html = r.text
    # Одобренный администратором текст есть на странице.
    assert "Материалы проверены администрацией" in html
    # Сырое описание находки и контакты — нет.
    assert "погрузчик у забора" not in html
    for secret in (secret_phone, secret_email, secret_telegram, "555-44-33",
                   "Секретное сообщение", data["agent"]["public_id"]):
        assert secret not in html, secret
    # Вложения — только переданные копии.
    assert f"/files/{data['copy_id']}" in html
    assert "copy_customer.jpg" in html


def test_results_mask_contacts_even_in_approved_description(customer_client):
    # Даже если администратор передал текст с контактами, страница их замаскирует.
    data = _result_scenario(
        customer_client,
        description="Сырое описание с +7 916 555-44-33",
        admin_body="Передано: звонить +7 916 555-44-33, писать agent.secret@example.test",
    )
    r = customer_client.get(f"/customer/listings/{data['pl']}/results")
    assert r.status_code == 200
    html = r.text
    assert "Передано:" in html
    assert "+7 916 555-44-33" not in html
    assert "agent.secret@example.test" not in html
    assert "[телефон скрыт]" in html
    assert "[email скрыт]" in html


def test_results_without_approved_message_have_empty_description(customer_client):
    data = _result_scenario(
        customer_client,
        with_admin_message=False,
        description="Секретное сырое описание: звонить +7 916 555-44-33",
    )
    r = customer_client.get(f"/customer/listings/{data['pl']}/results")
    assert r.status_code == 200
    html = r.text
    assert "Секретное сырое описание" not in html
    assert "+7 916 555-44-33" not in html
    assert "Описание администрацией пока не передано" in html
    # Находка и её статус при этом видны.
    assert data["fd"] in html


def test_results_location_text_is_masked(customer_client):
    data = _result_scenario(
        customer_client,
        location_text="Промзона, у забора. Связь: +7 916 555-44-33",
    )
    r = customer_client.get(f"/customer/listings/{data['pl']}/results")
    assert r.status_code == 200
    assert "Промзона, у забора" in r.text
    assert "+7 916 555-44-33" not in r.text


# ---------------------------------------------------------------------------
# Дефект 4: наблюдатель видит результаты, но не управляет ими
# ---------------------------------------------------------------------------
def test_observer_can_view_results_but_cannot_confirm_or_dispute(customer_client):
    data = _result_scenario(customer_client)
    observer = add_staff(data["org"], role="observer", phone="+79990000117",
                         name="Наблюдатель Результатов")

    # Владелец по-прежнему видит кнопки управления.
    owner_html = customer_client.get(f"/customer/listings/{data['pl']}/results").text
    assert "Подтвердить результат" in owner_html
    assert "Оспорить результат" in owner_html
    # Ссылка на результаты видна и на карточке объявления.
    detail_html = customer_client.get(f"/customer/listings/{data['pl']}").text
    assert f"/customer/listings/{data['pl']}/results" in detail_html

    with TestClient(app) as obs:
        login(obs, observer.phone)
        r = obs.get(f"/customer/listings/{data['pl']}/results")
        assert r.status_code == 200
        html = r.text
        assert "Передано администрацией" in html
        assert "Подтвердить результат" not in html
        assert "Оспорить результат" not in html
        assert "Подтверждение и оспаривание результата доступны владельцу и менеджеру организации" in html
        # В списке объявлений наблюдатель тоже видит ссылку на результаты.
        listings_html = obs.get("/customer/listings").text
        assert f"/customer/listings/{data['pl']}/results" in listings_html

        csrf = get_csrf(obs, f"/customer/listings/{data['pl']}/results")
        r = obs.post(
            f"/customer/listings/{data['pl']}/results/{data['fd']}/confirm",
            data={"csrf_token": csrf}, follow_redirects=False,
        )
        assert r.status_code == 403
        r = obs.post(
            f"/customer/listings/{data['pl']}/results/{data['fd']}/dispute",
            data={"csrf_token": csrf, "reason": "Не согласен"}, follow_redirects=False,
        )
        assert r.status_code == 403

    with SessionLocal() as db:
        finding = db.query(Finding).filter(Finding.public_id == data["fd"]).one()
        assert finding.status == "transferred"
        assert finding.confirmed_at is None
        assert finding.disputed_at is None
        assert db.query(AuditEvent).filter(AuditEvent.action == "finding.status").count() == 0


# ---------------------------------------------------------------------------
# Дефект 15: переход к заявке на вознаграждение
# ---------------------------------------------------------------------------
def test_results_and_ticket_link_to_reward_claim(customer_client):
    data = _result_scenario(customer_client, reward_amount=50000)
    rw = data["claim_public_id"]
    assert rw and rw.startswith("RW-")

    results_html = customer_client.get(f"/customer/listings/{data['pl']}/results").text
    assert f"/rewards/{rw}" in results_html
    assert "Согласовано" in results_html
    assert "50000" in results_html

    ticket_html = customer_client.get(f"/customer/tickets/{data['customer_ticket_id']}").text
    assert f"/rewards/{rw}" in ticket_html

    # Менеджер с правом сумм тоже видит ссылку.
    manager = add_staff(data["org"], role="manager", phone="+79990000116",
                        name="Менеджер С Суммами", view_reward_amounts=True)
    with TestClient(app) as mgr:
        login(mgr, manager.phone)
        mgr_html = mgr.get(f"/customer/listings/{data['pl']}/results").text
        assert f"/rewards/{rw}" in mgr_html
        assert "50000" in mgr_html

    # Заявки нет — ссылки нет.
    no_reward = _make_finding(
        data["pl"], data["agent"]["id"], data["admin"].id, data["owner"].id,
        admin_body="Вторая находка без заявки на вознаграждение",
    )
    html = customer_client.get(f"/customer/listings/{data['pl']}/results").text
    assert no_reward["fd"] in html
    assert "/rewards/RW-" in html  # ссылка только у первой находки
    # у второй находки (в её карточке) ссылки на /rewards нет
    assert html.count("/rewards/") == 1


# ---------------------------------------------------------------------------
# Дефект 14: фильтры в «Моих объявлениях»
# ---------------------------------------------------------------------------
def _make_listing_rows(org_id: int, count: int, prefix: str = "PAGE test") -> list[str]:
    owner = user_by_phone(OWNER_PHONE)
    ids: list[str] = []
    with SessionLocal() as db:
        for i in range(count):
            eq = Equipment(
                public_id=next_public_id(db, "equipment"),
                organization_id=org_id,
                category="Экскаваторы",
                brand="Test",
                model="T",
                region="moscow",
            )
            db.add(eq)
            db.flush()
            listing = Listing(
                public_id=next_public_id(db, "listing"),
                organization_id=org_id,
                equipment_id=eq.id,
                created_by_id=owner.id,
                status="draft",
                title=f"{prefix} {i + 1:02d}",
            )
            db.add(listing)
            db.flush()
            ids.append(listing.public_id)
        db.commit()
    return ids


def _set_listing_status(pl: str, status: str) -> None:
    with SessionLocal() as db:
        listing = db.query(Listing).filter(Listing.public_id == pl).one()
        listing.status = status
        db.commit()


def test_listings_filters_by_status_and_query(customer_client):
    pl_draft = _create_draft(customer_client, title="Экскаватор-погрузчик JCB 3CX",
                             vin="X1234567890123456", plate="А123ВС77")
    pl_pub = _create_draft(customer_client, title="Бульдозер CAT D6",
                           vin="Y9876543210987654", plate="В456ЕК77")
    pl_ks = _create_draft(customer_client, title="Погрузчик КС-45717",
                          vin="Z1111222233334444", plate="КС45717")
    _set_listing_status(pl_pub, "published")
    _set_listing_status(pl_ks, "published")
    # Сбрасываем flash-сообщения от создания объявлений.
    assert customer_client.get("/customer/listings").status_code == 200

    # Фильтр по статусу.
    html = customer_client.get("/customer/listings?status=published").text
    assert pl_pub in html and pl_ks in html
    assert pl_draft not in html
    assert 'name="status"' in html

    # Поиск по идентификатору без учёта регистра/пробелов/дефисов.
    for query in ("кс 45717", "КС45717", "кс-45717"):
        html = customer_client.get("/customer/listings", params={"q": query}).text
        assert pl_ks in html, query
        assert pl_pub not in html, query
        assert pl_draft not in html, query

    # Поиск по названию.
    html = customer_client.get("/customer/listings", params={"q": "бульдозер"}).text
    assert pl_pub in html
    assert pl_ks not in html and pl_draft not in html

    # Комбинация статус + поиск; форма сохраняет введённые значения.
    html = customer_client.get(
        "/customer/listings", params={"status": "draft", "q": "экскаватор"}
    ).text
    assert pl_draft in html
    assert pl_pub not in html and pl_ks not in html
    assert 'value="draft" selected' in html
    assert 'value="экскаватор"' in html

    # Неизвестный статус игнорируется, страница не падает.
    html = customer_client.get("/customer/listings?status=unknown").text
    assert pl_draft in html and pl_pub in html and pl_ks in html

    # Пустой результат фильтра — понятное сообщение и сброс.
    html = customer_client.get("/customer/listings", params={"q": "нет-такого-номера"}).text
    assert "По выбранным фильтрам объявлений не найдено" in html
    assert "Сбросить фильтры" in html


def test_listings_filters_preserved_in_pagination(customer_client):
    owner = user_by_phone(OWNER_PHONE)
    org = org_of(owner)
    extra = _make_listing_rows(org.id, 21, prefix="PAGE test")
    assert len(extra) == 21

    html = customer_client.get(
        "/customer/listings", params={"status": "draft", "q": "PAGE"}
    ).text
    assert "Страница 1 из 2" in html
    assert "page=2" in html
    assert "status=draft" in html
    assert "q=PAGE" in html
    # Порядок — от новых к старым: на первой странице 20 свежих, на второй — самая старая.
    assert extra[-1] in html
    assert extra[0] not in html

    html2 = customer_client.get(
        "/customer/listings", params={"status": "draft", "q": "PAGE", "page": 2}
    ).text
    assert "Страница 2 из 2" in html2
    assert extra[0] in html2
    assert extra[-1] not in html2
    assert "page=1" in html2
    assert "status=draft" in html2
    assert "q=PAGE" in html2


# ---------------------------------------------------------------------------
# Дефект 5: добавление сотрудника из другой организации и переключение
# ---------------------------------------------------------------------------
def test_add_staff_from_other_org_and_switch_active_organization(customer_client):
    owner_a = user_by_phone(OWNER_PHONE)
    org_a = org_of(owner_a)
    # Объявление и результат организации A.
    pl_a = _create_draft(customer_client, title="Объявление организации A")
    agent = _make_agent()
    admin = make_admin(phone="+79990000099", role="admin", permissions=ADMIN_PERMS)
    finding_a = _make_finding(
        pl_a, agent["id"], admin.id, owner_a.id,
        admin_body="Результат организации A: техника найдена",
    )

    # Пользователь U регистрируется как заказчик и получает собственную организацию B.
    with TestClient(app) as other:
        register(other, role="customer", phone="+79990000201", name="Пользователь U",
                 email="u@example.test", org_name="ООО Организация B")
        pl_b = _create_draft(other, title="Объявление организации B")
    user_u = user_by_phone("+79990000201")
    org_b = org_of(user_u)
    assert org_a.id != org_b.id

    # Владелец A добавляет U наблюдателем в A.
    r = post_form(customer_client, "/customer/staff/add",
                  {"phone": user_u.phone, "role": "observer"})
    assert r.status_code == 303
    with SessionLocal() as db:
        memberships = (
            db.query(OrganizationMember)
            .filter(OrganizationMember.user_id == user_u.id)
            .order_by(OrganizationMember.id.asc())
            .all()
        )
        assert len(memberships) == 2
        member_a = [m for m in memberships if m.organization_id == org_a.id]
        member_b = [m for m in memberships if m.organization_id == org_b.id]
        assert len(member_a) == 1 and member_a[0].role == "observer"
        assert member_b[0].role == "owner"  # роль в своей организации не изменилась
        event = db.query(AuditEvent).filter(
            AuditEvent.action == "staff.add",
            AuditEvent.object_public_id == user_u.public_id,
        ).one()
        assert (event.after or {}).get("organization") == org_a.public_id
        assert (event.after or {}).get("role") == "observer"
        member_a_id = member_a[0].id

    # Повторное добавление в ту же организацию — понятная ошибка, без новой записи.
    r = post_form(customer_client, "/customer/staff/add",
                  {"phone": user_u.phone, "role": "manager"}, follow=True)
    assert r.status_code == 200
    assert "уже состоит в этой организации" in r.text
    with SessionLocal() as db:
        assert db.query(OrganizationMember).filter(
            OrganizationMember.user_id == user_u.id).count() == 2
        assert db.query(AuditEvent).filter(AuditEvent.action == "staff.add").count() == 1

    # Неизвестный телефон — понятная ошибка.
    r = post_form(customer_client, "/customer/staff/add",
                  {"phone": "+79990000999", "role": "manager"}, follow=True)
    assert "не найден среди заказчиков" in r.text
    with SessionLocal() as db:
        assert db.query(AuditEvent).filter(AuditEvent.action == "staff.add").count() == 1

    # U входит: по умолчанию активна первая организация (B).
    with TestClient(app) as u_client:
        login(u_client, user_u.phone)
        html = u_client.get("/customer/listings").text
        assert org_b.public_id in html
        assert pl_b in html
        assert pl_a not in html
        # Переключатель организаций показывает обе с ролями.
        assert org_a.name in html and org_b.name in html
        assert "Сменить" in html
        assert 'action="/customer/org/switch"' in html
        # Пока активна B, результаты A недоступны.
        assert u_client.get(f"/customer/listings/{pl_a}/results").status_code == 404

        # Переключаемся на A (с возвратом на реферер).
        csrf = get_csrf(u_client, "/customer/listings")
        r = u_client.post(
            "/customer/org/switch",
            data={"csrf_token": csrf, "org": org_a.public_id},
            headers={"referer": "/customer/listings"},
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert r.headers["location"] == "/customer/listings"

        html = u_client.get("/customer/listings").text
        assert org_a.public_id in html
        assert pl_a in html
        assert pl_b not in html
        assert f'value="{org_a.public_id}" selected' in html

        # U видит результаты A как наблюдатель, но не может подтвердить.
        r = u_client.get(f"/customer/listings/{pl_a}/results")
        assert r.status_code == 200
        assert "Результат организации A" in html or "Результат организации A" in r.text
        assert "Подтвердить результат" not in r.text
        csrf = get_csrf(u_client, f"/customer/listings/{pl_a}/results")
        r = u_client.post(
            f"/customer/listings/{pl_a}/results/{finding_a['fd']}/confirm",
            data={"csrf_token": csrf}, follow_redirects=False,
        )
        assert r.status_code == 403
        with SessionLocal() as db:
            assert db.query(Finding).filter(
                Finding.public_id == finding_a["fd"]).one().status == "transferred"

        # Переключение на чужую организацию C запрещено.
        with TestClient(app) as third:
            register(third, role="customer", phone="+79990000202", name="Чужой C",
                     email="c@example.test", org_name="ООО Организация C")
        org_c = org_of(user_by_phone("+79990000202"))
        csrf = get_csrf(u_client, "/customer/listings")
        r = u_client.post(
            "/customer/org/switch",
            data={"csrf_token": csrf, "org": org_c.public_id},
            follow_redirects=False,
        )
        assert r.status_code == 303
        html = u_client.get("/customer/listings").text
        assert pl_a in html  # активная организация осталась A
        assert org_c.public_id not in html

        # Возврат на свою организацию B.
        csrf = get_csrf(u_client, "/customer/listings")
        r = u_client.post(
            "/customer/org/switch",
            data={"csrf_token": csrf, "org": org_b.public_id},
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert r.headers["location"] == "/"
        html = u_client.get("/customer/listings").text
        assert pl_b in html and pl_a not in html
        assert u_client.get(f"/customer/listings/{pl_a}/results").status_code == 404

    # Владелец A может снять U только с членства в A; членство в B остаётся.
    r = post_form(customer_client, f"/customer/staff/{member_a_id}/remove", {})
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.get(OrganizationMember, member_a_id) is None
        assert db.query(OrganizationMember).filter(
            OrganizationMember.user_id == user_u.id).count() == 1
        assert db.query(OrganizationMember).filter(
            OrganizationMember.user_id == user_u.id).one().organization_id == org_b.id


# ---------------------------------------------------------------------------
# Дефект 13: документы организации в профиле
# ---------------------------------------------------------------------------
def test_profile_documents_upload_list_and_rbac(customer_client):
    owner = user_by_phone(OWNER_PHONE)
    org = org_of(owner)
    page = customer_client.get("/customer/profile")
    assert page.status_code == 200
    html = page.text
    assert "Документы для проверки" in html
    assert 'name="documents"' in html
    assert 'type="file"' in html
    assert "multiple" in html
    assert 'accept=".pdf,.docx,.jpg,.jpeg,.png"' in html
    assert "Документы ещё не загружены" in html

    csrf = get_csrf(customer_client, "/customer/profile")
    r = customer_client.post(
        "/customer/profile/documents",
        data={"csrf_token": csrf},
        files=[
            ("documents", ("ustav.png", _png("green"), "image/png")),
            ("documents", ("dogovor.pdf", _pdf(), "application/pdf")),
        ],
        follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        docs = (
            db.query(OrganizationDocument)
            .filter(OrganizationDocument.organization_id == org.id)
            .order_by(OrganizationDocument.id.asc())
            .all()
        )
        assert [d.original_filename for d in docs] == ["ustav.png", "dogovor.pdf"]
        assert all(d.uploaded_by_id == owner.id for d in docs)
        assert all(d.size_bytes > 0 and d.content_type for d in docs)
        assert all(uploads_path(d.stored_path).exists() for d in docs)
        events = db.query(AuditEvent).filter(
            AuditEvent.action == "org.document_uploaded",
            AuditEvent.object_type == "organization",
            AuditEvent.object_public_id == org.public_id,
        ).all()
        assert len(events) == 2
        names = {(e.after or {}).get("original_filename") for e in events}
        assert names == {"ustav.png", "dogovor.pdf"}
        for e in events:
            assert (e.after or {}).get("size_bytes", 0) > 0
            assert (e.after or {}).get("content_type")

    html = customer_client.get("/customer/profile").text
    assert "ustav.png" in html
    assert "dogovor.pdf" in html
    assert "Документы ещё не загружены" not in html

    # Менеджер НЕ может загружать документы: по матрице раздела 2 ТЗ управление
    # реквизитами и документами организации — только у владельца (замечание F-01, 30.12).
    manager = add_staff(org, role="manager", phone="+79990000131", name="Менеджер Документов")
    with TestClient(app) as mgr:
        login(mgr, manager.phone)
        mgr_page = mgr.get("/customer/profile")
        assert mgr_page.status_code == 200
        assert 'name="documents"' not in mgr_page.text
        assert "только владелец организации" in mgr_page.text
        csrf = get_csrf(mgr, "/customer/profile")
        r = mgr.post(
            "/customer/profile/documents",
            data={"csrf_token": csrf},
            files=[("documents", ("mgr.png", _png("blue"), "image/png"))],
            follow_redirects=False,
        )
        assert r.status_code == 403
        assert "только владельцу организации" in r.text
        with SessionLocal() as db:
            assert db.query(OrganizationDocument).filter(
                OrganizationDocument.organization_id == org.id).count() == 2

    # Наблюдатель не может загружать (403), но видит список.
    observer = add_staff(org, role="observer", phone="+79990000132", name="Наблюдатель Документов")
    with TestClient(app) as obs:
        login(obs, observer.phone)
        obs_page = obs.get("/customer/profile")
        assert obs_page.status_code == 200
        assert "ustav.png" in obs_page.text
        assert 'name="documents"' not in obs_page.text
        csrf = get_csrf(obs, "/customer/profile")
        r = obs.post(
            "/customer/profile/documents",
            data={"csrf_token": csrf},
            files=[("documents", ("obs.png", _png("black"), "image/png"))],
            follow_redirects=False,
        )
        assert r.status_code == 403
        with SessionLocal() as db:
            assert db.query(OrganizationDocument).filter(
                OrganizationDocument.organization_id == org.id).count() == 2

    # Недопустимый тип отклоняется с понятной ошибкой, запись не создаётся.
    csrf = get_csrf(customer_client, "/customer/profile")
    r = customer_client.post(
        "/customer/profile/documents",
        data={"csrf_token": csrf},
        files=[("documents", ("note.txt", b"plain text", "text/plain"))],
        follow_redirects=True,
    )
    assert r.status_code == 200
    assert "Недопустимый тип" in r.text
    with SessionLocal() as db:
        assert db.query(OrganizationDocument).filter(
            OrganizationDocument.organization_id == org.id).count() == 2

    # Пустая отправка — ошибка.
    csrf = get_csrf(customer_client, "/customer/profile")
    r = customer_client.post(
        "/customer/profile/documents", data={"csrf_token": csrf}, follow_redirects=True
    )
    assert r.status_code == 200
    assert "Выберите хотя бы один документ" in r.text

    # Чужая организация не видит документы этой организации.
    with TestClient(app) as other:
        register(other, role="customer", phone="+79990000203", name="Чужой Документы",
                 email="docs-other@example.test", org_name="ООО Чужие Документы")
        other_html = other.get("/customer/profile").text
        assert "ustav.png" not in other_html
        assert "dogovor.pdf" not in other_html
