"""Role-scoped проекции (whitelist полей). Никаких лишних PII в шаблоны и API."""
from __future__ import annotations

from app.regions import region_name
from app.services.redaction import mask_text
from app.timeutil import fmt_both, fmt_date, fmt_utc


def _iso(dt) -> str | None:
    return (dt.isoformat() + "Z") if dt is not None else None


def public_listing_card(listing) -> dict:
    eq = listing.equipment
    return {
        "public_id": listing.public_id,
        "title": listing.public_title or listing.title,
        "category": eq.category,
        "brand": eq.brand,
        "model": eq.model,
        "year": eq.year,
        "region": eq.region,
        "region_name": region_name(eq.region),
        "reward_terms": listing.reward_terms,
        "published_at": _iso(listing.published_at),
        "url": f"/catalog/{listing.public_id}",
        # Обложка карточки: первое фото объявления (по sort_order), если оно есть.
        "photo_url": (
            f"/media/listing/{min(listing.photos, key=lambda p: (p.sort_order, p.id)).id}"
            if listing.photos else None
        ),
        # Доступные публично идентификаторы техники (без контактов и скрытых полей).
        "vin": eq.vin or None,
        "factory_no": eq.factory_no or None,
        "plate": eq.plate or None,
    }


def public_listing_detail(listing) -> dict:
    eq = listing.equipment
    data = public_listing_card(listing)
    data.update({
        # Только публичное описание: внутреннее `description` может содержать контакты.
        "description": listing.public_description or "",
        "color": eq.color,
        "vin": eq.vin,
        "factory_no": eq.factory_no,
        "plate": eq.plate,
        "status": listing.status,
        "photos": [{"id": p.id, "url": f"/media/listing/{p.id}"} for p in listing.photos],
    })
    return data


def customer_result(finding, files=None, *, description: str | None = None) -> dict:
    """Результат, переданный заказчику: без личности агента, контактов и координат.

    Текст описания ВСЕГДА маскируется: переданный вызывающей стороной
    (одобренный администратором) либо исходный `finding.description`.
    """
    files = files if files is not None else [
        f for f in (finding.files or []) if f.is_copy and f.message_id is not None
    ]
    raw_description = description if description is not None else (finding.description or "")
    return {
        "public_id": finding.public_id,
        "description": mask_text(raw_description),
        "location_text": finding.location_text,
        "status": finding.status,
        "server_time": fmt_utc(finding.server_time),
        "server_time_both": fmt_both(finding.server_time),
        "discovered_at": fmt_date(getattr(finding, "discovered_at", None)),
        "transferred_at": _iso(finding.transferred_at),
        "confirmed_at": _iso(finding.confirmed_at),
        "disputed_at": _iso(finding.disputed_at),
        "files": [
            {
                "id": f.id,
                "url": f"/files/{f.id}",
                "original_filename": f.original_filename,
                "content_type": f.content_type,
                "size_bytes": f.size_bytes,
            }
            for f in files
        ],
    }
