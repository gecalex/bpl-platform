"""Публичные страницы: главная, каталог, карта, карточка объявления, API выборки."""
from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.db import get_db
from app.models import Equipment, Listing
from app.normalize import search_matches
from app.regions import REGIONS, REGION_BY_SLUG, region_name
from app.serializers import public_listing_card, public_listing_detail
from app.templating import render

router = APIRouter()

CATALOG_PAGE_SIZE = 12
# Публично открываются только эти статусы; черновики/модерация/отклонённые — 404.
PUBLIC_CARD_STATUSES = ("published", "paused", "closed")


def _base_query(db: Session):
    return (
        db.query(Listing)
        .join(Equipment, Listing.equipment_id == Equipment.id)
        .options(joinedload(Listing.equipment), joinedload(Listing.photos))
    )


def _published_query(db: Session):
    return _base_query(db).filter(Listing.status == "published")


def _search_values(listing: Listing) -> tuple[str | None, ...]:
    """Публично искомые поля: идентификаторы, марка/модель, заголовок и описание."""
    eq = listing.equipment
    return (
        listing.public_title,
        listing.title,
        listing.public_description,
        eq.vin,
        eq.factory_no,
        eq.plate,
        eq.vin_norm,
        eq.factory_norm,
        eq.plate_norm,
        eq.brand,
        eq.model,
    )


def _filtered_listings(db: Session, q: str | None, region: str | None, category: str | None):
    """Опубликованные объявления с фильтрами region/category в SQL и поиском в Python.

    SQLite `ilike` не понижает регистр кириллицы, поэтому текстовый поиск идёт
    через нормализацию (`search_matches`): регистр, пробелы и дефисы не важны.
    """
    query = _published_query(db)
    if region:
        query = query.filter(Equipment.region == region)
    if category:
        query = query.filter(Equipment.category == category)
    rows = query.order_by(Listing.published_at.desc(), Listing.id.desc()).all()
    if (q or "").strip():
        rows = [row for row in rows if search_matches(q, *_search_values(row))]
    return rows


def _categories(db: Session) -> list[str]:
    return [
        row[0]
        for row in db.query(Equipment.category)
        .filter(Equipment.category.isnot(None))
        .distinct()
        .order_by(Equipment.category)
        .all()
    ]


def _catalog_href(q: str, region: str, category: str, page: int, per_page: int = CATALOG_PAGE_SIZE) -> str:
    params: list[tuple[str, str]] = []
    if q:
        params.append(("q", q))
    if region:
        params.append(("region", region))
    if category:
        params.append(("category", category))
    if per_page and per_page != CATALOG_PAGE_SIZE:
        params.append(("per_page", str(per_page)))
    params.append(("page", str(page)))
    return "/catalog?" + urlencode(params)


def _pager(q: str, region: str, category: str, page: int, pages: int, per_page: int) -> dict:
    if pages <= 1:
        return {"page": page, "pages": pages, "prev": None, "next": None, "links": []}
    return {
        "page": page,
        "pages": pages,
        "prev": _catalog_href(q, region, category, page - 1, per_page) if page > 1 else None,
        "next": _catalog_href(q, region, category, page + 1, per_page) if page < pages else None,
        "links": [
            {
                "page": p,
                "url": _catalog_href(q, region, category, p, per_page),
                "active": p == page,
            }
            for p in range(1, pages + 1)
        ],
    }


@router.get("/")
def home(request: Request, db: Session = Depends(get_db)):
    latest = (
        _published_query(db)
        .order_by(Listing.published_at.desc(), Listing.id.desc())
        .limit(6)
        .all()
    )
    stats = {
        "published": _published_query(db).count(),
        "regions": _published_query(db).with_entities(func.count(func.distinct(Equipment.region))).scalar() or 0,
    }
    return render(
        request,
        "public/home.html",
        latest=[public_listing_card(x) for x in latest],
        stats=stats,
        categories=_categories(db),
    )


@router.get("/catalog")
def catalog(
    request: Request,
    q: str = "",
    region: str = "",
    category: str = "",
    page: int = Query(1, ge=1),
    per_page: int = Query(CATALOG_PAGE_SIZE, ge=1, le=50),
    db: Session = Depends(get_db),
):
    rows = _filtered_listings(db, q, region or None, category or None)
    total = len(rows)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    start = (page - 1) * per_page
    items = rows[start:start + per_page]
    return render(
        request,
        "public/catalog.html",
        listings=[public_listing_card(x) for x in items],
        q=q,
        region=region,
        category=category,
        categories=_categories(db),
        total=total,
        page=page,
        pages=pages,
        per_page=per_page,
        pager=_pager(q, region, category, page, pages, per_page),
    )


@router.get("/catalog/{public_id}")
def listing_card(public_id: str, request: Request, db: Session = Depends(get_db)):
    listing = (
        _base_query(db)
        .filter(Listing.public_id == public_id, Listing.status.in_(PUBLIC_CARD_STATUSES))
        .first()
    )
    if listing is None:
        raise HTTPException(status_code=404, detail="Объявление не найдено")
    return render(request, "public/listing.html", listing=public_listing_detail(listing))


@router.get("/map")
def map_page(
    request: Request,
    q: str = "",
    region: str = "",
    category: str = "",
    db: Session = Depends(get_db),
):
    total = len(_filtered_listings(db, q, region or None, category or None))
    return render(
        request,
        "public/map.html",
        regions=REGIONS,
        categories=_categories(db),
        q=q,
        region=region,
        category=category,
        total=total,
    )


@router.get("/api/listings")
def api_listings(
    db: Session = Depends(get_db),
    q: str = "",
    region: str = "",
    category: str = "",
    page: int = Query(1, ge=1),
    per_page: int = Query(12, ge=1, le=50),
):
    rows = _filtered_listings(db, q.strip() or None, region or None, category or None)
    total = len(rows)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    items = rows[(page - 1) * per_page: page * per_page]
    return {
        "items": [public_listing_card(x) for x in items],
        "page": page,
        "pages": pages,
        "per_page": per_page,
        "total": total,
    }


@router.get("/api/map")
def api_map(
    db: Session = Depends(get_db),
    q: str = "",
    region: str = "",
    category: str = "",
):
    listings = _filtered_listings(db, q.strip() or None, region or None, category or None)
    filters_active = bool((q or "").strip() or region or category)
    by_region: dict[str, list] = {}
    for listing in listings:
        by_region.setdefault(listing.equipment.region or "", []).append(public_listing_card(listing))
    out = []
    for r in REGIONS:
        items = by_region.get(r["slug"], [])
        # Без фильтров отдаём все регионы (для схемы), при активных фильтрах —
        # только регионы с совпадениями, чтобы карта действительно фильтровалась.
        if filters_active and not items:
            continue
        out.append({
            "slug": r["slug"],
            "name": r["name"],
            "lat": r["lat"],
            "lon": r["lon"],
            "count": len(items),
            "items": items[:8],
        })
    unknown = []
    for slug, items in by_region.items():
        if slug not in REGION_BY_SLUG:
            unknown.append({"slug": slug, "name": region_name(slug), "count": len(items), "items": items[:8]})
    return {"regions": out + unknown, "total": len(listings)}
