"""Публичные страницы: главная, карточка, поиск, идентификаторы, карта, пагинация."""
from __future__ import annotations

import html
import itertools
import re
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from app.db import SessionLocal
from app.models import Equipment, Listing, ListingPhoto, Organization, User
from app.normalize import normalize_identifier
from app.security import hash_password
from app.serializers import customer_result
from app.services.ids import next_public_id
from app.services.redaction import mask_text
from app.timeutil import now_utc
from tests.helpers import get_csrf, register

_seq = itertools.count(1)


def make_listing(
    *,
    title: str = "Ивановец КамАЗ КС-45717",
    public_title: str | None = None,
    brand: str = "КамАЗ",
    model: str = "КС-45717",
    category: str = "Экскаваторы",
    region: str = "moscow",
    status: str = "published",
    vin: str = "X1234567890123456",
    factory_no: str = "FN-001",
    plate: str = "А123ВС77",
    public_description: str = "Разыскивается лизинговая техника.",
    description: str = "Внутреннее описание: звонить +7 999 111-22-33.",
    customer_name: str = "Секретный Заказчик",
    customer_email: str = "secret-customer@example.test",
    org_name: str = "ООО Секрет-Лизинг",
) -> str:
    """Создать объявление с оборудованием напрямую в БД; вернуть PL-ID."""
    suffix = next(_seq) % 10_000_000
    with SessionLocal() as db:
        customer = User(
            public_id=next_public_id(db, "staff"),
            role="customer",
            phone=f"+7995{suffix:07d}",
            email=customer_email,
            password_hash=hash_password("password123"),
            name=customer_name,
            phone_verified_at=now_utc(),
        )
        db.add(customer)
        db.flush()
        org = Organization(
            public_id=next_public_id(db, "organization"),
            name=org_name,
            contact_phone=f"+7994{suffix:07d}",
            contact_email="org-secret@example.test",
            verification_status="verified",
            verified_at=now_utc(),
        )
        db.add(org)
        db.flush()
        eq = Equipment(
            public_id=next_public_id(db, "equipment"),
            organization_id=org.id,
            category=category,
            brand=brand,
            model=model,
            year=2021,
            color="жёлтый",
            vin=vin,
            factory_no=factory_no,
            plate=plate,
            region=region,
            vin_norm=normalize_identifier(vin),
            factory_norm=normalize_identifier(factory_no),
            plate_norm=normalize_identifier(plate),
        )
        db.add(eq)
        db.flush()
        listing = Listing(
            public_id=next_public_id(db, "listing"),
            organization_id=org.id,
            equipment_id=eq.id,
            created_by_id=customer.id,
            status=status,
            title=title,
            description=description,
            public_title=public_title if public_title is not None else title,
            public_description=public_description,
            reward_terms="50 000 ₽ после подтверждения",
            internal_notes="Внутренняя заметка: звонить +7 999 000-00-00",
            published_at=now_utc() if status in ("published", "paused", "closed") else None,
        )
        db.add(listing)
        db.commit()
        return listing.public_id


def test_home_has_search_categories_and_regions(client):
    make_listing(title="КамАЗ КС-45717 Ивановец", category="Экскаваторы", region="moscow")
    r = client.get("/")
    assert r.status_code == 200
    text = r.text
    assert 'action="/catalog"' in text
    assert 'name="q"' in text
    assert 'type="search"' in text
    assert "/catalog?category=" in text
    assert "/catalog?region=moscow" in text
    assert "Экскаваторы" in text
    # сохранены свежие объявления и статистика
    assert "Свежие объявления" in text
    assert "опубликованных объявлений" in text


def test_guest_card_reports_finding_via_login_next(client):
    pl = make_listing(title="Гостевая карточка КамАЗ")
    r = client.get(f"/catalog/{pl}")
    assert r.status_code == 200
    assert "Сообщить о находке" in r.text
    assert f"/login?next=/catalog/{pl}" in r.text
    # гостя больше не отправляем на регистрацию агента
    assert "/register?role=agent" not in r.text

    # Вход с возвратом к карточке (next поддержан в pages_auth).
    register(client, role="agent", phone="+79990000201", name="Агент Возврат")
    client.post("/logout", data={"csrf_token": get_csrf(client)}, follow_redirects=False)
    guest = client.get(f"/catalog/{pl}")
    assert f"/login?next=/catalog/{pl}" in guest.text
    login_page = client.get(f"/login?next=/catalog/{pl}")
    assert login_page.status_code == 200
    assert f'name="next" value="/catalog/{pl}"' in login_page.text
    csrf = get_csrf(client, f"/login?next=/catalog/{pl}")
    r2 = client.post(
        "/login",
        data={
            "csrf_token": csrf,
            "phone": "+79990000201",
            "password": "password123",
            "next": f"/catalog/{pl}",
        },
        follow_redirects=False,
    )
    assert r2.status_code == 303
    assert r2.headers["location"] == f"/catalog/{pl}"
    agent_card = client.get(f"/catalog/{pl}")
    assert f"/agent/findings/new?listing={pl}" in agent_card.text


def test_customer_card_has_no_finding_form(customer_client):
    pl = make_listing(title="Карточка для заказчика")
    r = customer_client.get(f"/catalog/{pl}")
    assert r.status_code == 200
    assert "/agent/findings/new" not in r.text
    assert "только зарегистрированные агенты" in r.text


def test_closed_listing_visible_without_finding_form(client):
    pl = make_listing(title="Архивная единица", status="closed", vin="CLOSEDVIN1234567")
    r = client.get(f"/catalog/{pl}")
    assert r.status_code == 200
    assert "Закрыто" in r.text
    assert "badge-closed" in r.text
    assert "Сообщить о находке" not in r.text
    assert "/agent/findings/new" not in r.text
    assert "/login?next=" not in r.text


def test_paused_listing_visible_without_finding_form(client):
    pl = make_listing(title="Временная единица", status="paused", vin="PAUSEDVIN1234567")
    r = client.get(f"/catalog/{pl}")
    assert r.status_code == 200
    assert "Приостановлено" in r.text
    assert "badge-paused" in r.text
    assert "Сообщить о находке" not in r.text
    assert "/agent/findings/new" not in r.text
    assert "/login?next=" not in r.text


@pytest.mark.parametrize("status", ["draft", "pending_moderation", "returned", "rejected"])
def test_non_public_statuses_still_404(client, status):
    pl = make_listing(status=status)
    assert client.get(f"/catalog/{pl}").status_code == 404


def test_closed_card_hides_private_fields(client):
    pl = make_listing(status="closed", title="Закрытая карточка", vin="CLOSEDSECRET12345")
    text = client.get(f"/catalog/{pl}").text
    for secret in (
        "+7 999 111-22-33",
        "secret-customer@example.test",
        "Секретный Заказчик",
        "org-secret@example.test",
        "ООО Секрет-Лизинг",
        "Внутренняя заметка",
        "internal_notes",
    ):
        assert secret not in text, f"утечка {secret} в закрытой карточке"


def test_public_card_does_not_fall_back_to_internal_description(client):
    pl = make_listing(title="Карточка без публичного описания", public_description="")
    text = client.get(f"/catalog/{pl}").text
    assert "+7 999 111-22-33" not in text
    assert "Внутреннее описание" not in text
    assert "Описание не указано" in text


def test_search_cyrillic_case_hyphen(client):
    pl = make_listing(title="Ивановец КамАЗ КС-45717", brand="КамАЗ", model="КС-45717", plate="А123ВС77")
    for q in ("ивановец", "камаз", "кс-45717", "КС45717", "кс 45717"):
        api = client.get("/api/listings", params={"q": q})
        assert api.status_code == 200
        data = api.json()
        assert data["total"] >= 1, q
        assert any(item["public_id"] == pl for item in data["items"]), q
        page = client.get("/catalog", params={"q": q})
        assert page.status_code == 200, q
        assert pl in page.text, q
        assert 'class="list-card"' in page.text, q
    assert client.get("/api/listings", params={"q": "нет-такого"}).json()["total"] == 0


def test_cards_and_api_expose_identifiers(client):
    pl = make_listing(vin="X1234567890123456", factory_no="FN-001", plate="А123ВС77")
    api = client.get("/api/listings")
    assert api.status_code == 200
    item = next(i for i in api.json()["items"] if i["public_id"] == pl)
    assert item["vin"] == "X1234567890123456"
    assert item["factory_no"] == "FN-001"
    assert item["plate"] == "А123ВС77"
    for secret in (
        "+7 999 111-22-33",
        "secret-customer@example.test",
        "Секретный Заказчик",
        "Внутренняя заметка",
        "internal_notes",
        "organization_id",
        "created_by_id",
    ):
        assert secret not in api.text, f"утечка {secret} в API каталога"
    for path in ("/catalog", f"/catalog/{pl}", "/"):
        text = client.get(path).text
        for value in ("X1234567890123456", "FN-001", "А123ВС77"):
            assert value in text, (path, value)


def test_map_api_filters_by_q_category_region(client):
    moscow = make_listing(
        title="Московский КамАЗ", region="moscow", category="Экскаваторы",
        brand="КамАЗ", model="54901", vin="MAPVIN0000000001",
    )
    spb = make_listing(
        title="Питерский кран", region="spb", category="Краны",
        brand="Ивановец", model="КС-45717", vin="MAPVIN0000000002",
    )

    def regions_by_slug(params=None):
        r = client.get("/api/map", params=params or {})
        assert r.status_code == 200
        data = r.json()
        return data, {reg["slug"]: reg for reg in data["regions"]}

    data, regions = regions_by_slug()
    assert data["total"] == 2
    assert regions["moscow"]["count"] == 1
    assert regions["spb"]["count"] == 1
    # без фильтров на схеме присутствуют все регионы (в т.ч. с нулём)
    assert len(regions) > 2
    assert all(reg["count"] == 0 for slug, reg in regions.items() if slug not in ("moscow", "spb"))

    data, regions = regions_by_slug({"q": "камаз"})
    assert data["total"] == 1
    assert set(regions) == {"moscow"}
    assert regions["moscow"]["count"] == 1
    assert [it["public_id"] for it in regions["moscow"]["items"]] == [moscow]

    data, regions = regions_by_slug({"category": "Краны"})
    assert data["total"] == 1
    assert set(regions) == {"spb"}
    assert regions["spb"]["count"] == 1
    assert [it["public_id"] for it in regions["spb"]["items"]] == [spb]

    data, regions = regions_by_slug({"region": "spb"})
    assert data["total"] == 1
    assert set(regions) == {"spb"}
    assert regions["spb"]["count"] == 1

    data, regions = regions_by_slug({"q": "ивановец", "category": "Краны", "region": "spb"})
    assert data["total"] == 1
    assert set(regions) == {"spb"}
    assert regions["spb"]["count"] == 1

    data, regions = regions_by_slug({"q": "камаз", "region": "spb"})
    assert data["total"] == 0
    assert regions == {}

    data, regions = regions_by_slug({"q": "камаз"})
    for reg in regions.values():
        for item in reg["items"]:
            assert "lat" not in item and "lng" not in item and "location_text" not in item
    # публичные координаты — только центры регионов
    assert isinstance(regions["moscow"]["lat"], float)
    data, regions = regions_by_slug()
    assert isinstance(regions["spb"]["lon"], float)


def test_map_page_has_filters(client):
    make_listing(region="moscow", category="Экскаваторы")
    r = client.get("/map", params={"q": "камаз", "region": "moscow", "category": "Экскаваторы"})
    assert r.status_code == 200
    text = r.text
    assert 'id="map-filters"' in text
    assert 'name="q"' in text
    assert 'value="камаз"' in text
    assert 'name="region"' in text
    assert 'name="category"' in text
    assert 'id="map-root"' in text


def test_map_js_fetches_api_without_reload(client):
    js = client.get("/static/app.js").text
    assert "/api/map" in js
    assert "map-filters" in js
    assert "map-root" in js
    assert "replaceState" in js


def test_map_has_russia_outline_and_legend(client):
    r = client.get("/map")
    assert r.status_code == 200
    text = r.text
    assert 'id="map-outline-data"' in text
    assert 'class="map-outline"' in text
    assert 'd="M' in text
    # cache-busting: статика подключается с версией, иначе после правки JS/CSS
    # браузер держит старый файл (замечание, 30.12.2026).
    assert "/static/app.js?v=" in text
    assert "/static/app.css?v=" in text
    js = client.get("/static/app.js").text
    assert "map-outline-data" in js
    assert "map-outline" in js
    assert "map-count" in js
    assert "spreadDots" in js
    assert "data-map-legend" in js


def test_catalog_pagination_preserves_filters_in_links(client):
    for i in range(13):
        make_listing(
            title=f"КамАЗ самосвал {i}",
            category="Экскаваторы",
            region="moscow",
            vin=f"PAGEVIN{i:011d}",
            plate=f"А{i:03d}ВС77",
            factory_no=f"FN-{i:03d}",
        )
    params = {"q": "камаз", "region": "moscow", "category": "Экскаваторы"}
    r = client.get("/catalog", params=params)
    assert r.status_code == 200
    assert r.text.count('class="list-card"') == 12
    assert "Страница 1 из 2" in r.text
    page2_links = re.findall(r'href="([^"]*page=2[^"]*)"', r.text)
    assert page2_links, "нет ссылки на вторую страницу"
    href = html.unescape(page2_links[0])
    assert href.startswith("/catalog?")
    query = parse_qs(urlparse(href).query)
    assert query["q"] == ["камаз"]
    assert query["region"] == ["moscow"]
    assert query["category"] == ["Экскаваторы"]
    assert query["page"] == ["2"]

    r2 = client.get("/catalog", params={**params, "page": 2})
    assert r2.status_code == 200
    assert r2.text.count('class="list-card"') == 1
    assert "Страница 2 из 2" in r2.text
    prev_links = re.findall(r'href="([^"]*page=1[^"]*)"', r2.text)
    assert prev_links
    prev_query = parse_qs(urlparse(html.unescape(prev_links[0])).query)
    assert prev_query["q"] == ["камаз"]
    assert prev_query["region"] == ["moscow"]
    assert prev_query["category"] == ["Экскаваторы"]


def test_customer_result_masks_description_contract():
    finding = SimpleNamespace(
        public_id="FD-000001",
        description="Звоните +7 916 555-44-33 или agent.secret@example.com, @agentsecret",
        location_text="Москва, склад",
        status="transferred",
        server_time=now_utc(),
        transferred_at=now_utc(),
        confirmed_at=None,
        disputed_at=None,
        files=[],
    )
    masked = customer_result(finding)
    assert "+7 916 555-44-33" not in masked["description"]
    assert "agent.secret@example.com" not in masked["description"]
    assert "@agentsecret" not in masked["description"]
    assert masked["description"] == mask_text(finding.description)
    assert "Звоните" in masked["description"]

    # description="" (одобренный пустой текст) не подменяется сырым описанием
    empty = customer_result(finding, description="")
    assert empty["description"] == ""
    assert "Звоните" not in empty["description"]

    custom = customer_result(finding, description="Одобрено администратором: +7 916 555-44-33")
    assert custom["description"].startswith("Одобрено администратором")
    assert "+7 916 555-44-33" not in custom["description"]

    for key in (
        "public_id", "location_text", "status", "server_time", "server_time_both",
        "transferred_at", "confirmed_at", "disputed_at", "files",
    ):
        assert key in masked
    assert masked["public_id"] == "FD-000001"


def test_listing_photo_is_exposed_on_home_catalog_and_api(client):
    """Обложка объявления выводится в каталоге, на главной и в /api/listings (живой поиск)."""
    pl_id = make_listing(title="Погрузчик с обложкой", plate="Ф001ФО77")
    with SessionLocal() as db:
        listing = db.query(Listing).filter(Listing.public_id == pl_id).one()
        photo = ListingPhoto(listing_id=listing.id, original_filename="cover.jpg",
                             stored_path="listings/x/cover.jpg", content_type="image/jpeg",
                             size_bytes=12345, sort_order=0, uploaded_by_id=listing.created_by_id)
        db.add(photo)
        db.commit()
        photo_id = photo.id
    media = f"/media/listing/{photo_id}"
    catalog = client.get("/catalog", params={"q": "Погрузчик с обложкой"})
    assert catalog.status_code == 200
    assert media in catalog.text
    assert 'class="card-photo"' in catalog.text
    api = client.get("/api/listings", params={"q": "Погрузчик с обложкой"}).json()
    item = next(x for x in api["items"] if x["public_id"] == pl_id)
    assert item["photo_url"] == media
    home = client.get("/")
    assert home.status_code == 200 and media in home.text
