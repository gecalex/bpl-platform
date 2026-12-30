"""Каталог: поиск по VIN/номеру с пробелами/дефисами/регистром, фильтры, отсутствие PII."""
from __future__ import annotations

import uuid

from app.db import SessionLocal
from app.models import Equipment, Listing, Organization, User
from app.normalize import normalize_identifier
from app.security import hash_password
from app.services.ids import next_public_id
from app.timeutil import now_utc
from tests.helpers import make_admin


def _make_listing(*, vin="X1234567890123456", plate="А123ВС77", factory="FN-001",
                  region="moscow", category="Экскаваторы", status="published",
                  title="Экскаватор-погрузчик JCB 3CX", public_title=None,
                  public_description="Разыскивается техника.",
                  description="Внутреннее описание с телефоном +7 999 111-22-33 и email secret@example.test"):
    suffix = uuid.uuid4().int % 10_000_000
    with SessionLocal() as db:
        customer = User(public_id=next_public_id(db, "staff"), role="customer", phone=f"+7999{suffix:07d}",
                        email="secret-customer@example.test", password_hash=hash_password("password123"),
                        name="Секретный Заказчик", phone_verified_at=now_utc())
        db.add(customer)
        db.flush()
        org = Organization(public_id=next_public_id(db, "organization"), name="ООО Секрет-Лизинг",
                           contact_phone=f"+7998{suffix:07d}", contact_email="org-secret@example.test",
                           verification_status="verified", verified_at=now_utc())
        db.add(org)
        db.flush()
        eq = Equipment(public_id=next_public_id(db, "equipment"), organization_id=org.id, category=category,
                       brand="JCB", model="3CX", year=2021, color="жёлтый", vin=vin, factory_no=factory,
                       plate=plate, region=region, vin_norm=normalize_identifier(vin),
                       factory_norm=normalize_identifier(factory), plate_norm=normalize_identifier(plate))
        db.add(eq)
        db.flush()
        listing = Listing(public_id=next_public_id(db, "listing"), organization_id=org.id, equipment_id=eq.id,
                          created_by_id=customer.id, status=status, title=title, description=description,
                          public_title=public_title if public_title is not None else title,
                          public_description=public_description, reward_terms="50 000 ₽",
                          internal_notes="Внутренняя заметка: звонить +7 999 000-00-00",
                          published_at=now_utc() if status == "published" else None)
        db.add(listing)
        db.commit()
        return listing.public_id


def test_search_vin_plate_case_spaces_dashes(client):
    pl = _make_listing()
    # точный VIN
    r = client.get("/api/listings", params={"q": "X1234567890123456"})
    assert r.status_code == 200 and r.json()["total"] == 1
    # VIN в нижнем регистре, с пробелами и дефисами
    r = client.get("/api/listings", params={"q": "x1234 567-890 123456"})
    assert r.json()["total"] == 1, r.json()
    # госномер с пробелами/дефисами и строчными буквами
    r = client.get("/api/listings", params={"q": "а 123 - вс 77"})
    assert r.json()["total"] == 1, r.json()
    # заводской номер
    r = client.get("/api/listings", params={"q": "fn 001"})
    assert r.json()["total"] == 1, r.json()
    # марка/модель
    r = client.get("/api/listings", params={"q": "jcb"})
    assert r.json()["total"] == 1
    # фильтры комбинируются
    r = client.get("/api/listings", params={"region": "moscow", "category": "Экскаваторы"})
    assert r.json()["total"] == 1
    r = client.get("/api/listings", params={"region": "spb"})
    assert r.json()["total"] == 0
    # нет совпадений — пустая выдача, а не ошибка
    r = client.get("/api/listings", params={"q": "нет-такого"})
    assert r.status_code == 200 and r.json()["total"] == 0
    # пагинация сохраняет фильтр
    r = client.get("/api/listings", params={"q": "jcb", "page": 1, "per_page": 5})
    assert r.json()["page"] == 1


def test_catalog_hides_internal_contacts_and_private_fields(client):
    pl = _make_listing()
    r = client.get("/api/listings")
    text = r.text
    for secret in ("secret-customer@example.test", "Секретный Заказчик", "+7 999 111-22-33",
                   "+79995650001", "+79995650002", "org-secret@example.test", "Внутренняя заметка",
                   "ООО Секрет-Лизинг", "internal_notes", "organization_id", "created_by_id"):
        assert secret not in text, f"утечка {secret} в API каталога"
    items = r.json()["items"]
    assert items and items[0]["public_id"] == pl
    assert set(items[0]).issubset({"public_id", "title", "category", "brand", "model", "year", "region",
                                   "region_name", "reward_terms", "published_at", "url",
                                   "photo_url", "vin", "factory_no", "plate"})
    # карточка объявления
    r2 = client.get(f"/catalog/{pl}")
    assert r2.status_code == 200
    for secret in ("Внутренняя заметка", "+7 999 111-22-33", "secret-customer@example.test",
                   "Секретный Заказчик", "ООО Секрет-Лизинг"):
        assert secret not in r2.text, f"утечка {secret} в карточке"
    # неопубликованное не показывается
    hidden = _make_listing(vin="HIDDENVIN1234567", status="draft", title="Черновик Скрытый")
    assert client.get(f"/catalog/{hidden}").status_code == 404
    assert "Черновик Скрытый" not in client.get("/catalog").text
    assert client.get("/api/listings", params={"q": "HIDDENVIN"}).json()["total"] == 0


def test_map_api_has_only_regions_no_exact_coords(client):
    _make_listing()
    r = client.get("/api/map")
    assert r.status_code == 200
    data = r.json()
    assert data["total"] == 1
    region = [x for x in data["regions"] if x["slug"] == "moscow"][0]
    assert region["count"] == 1
    # в ответе нет полей точных координат находок/объектов
    for item in region["items"]:
        assert "lat" not in item and "lng" not in item and "location_text" not in item
    # публичные координаты региона — только центр региона
    assert isinstance(region["lat"], float)
