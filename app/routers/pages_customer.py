"""Кабинет заказчика: объявления, результаты, обращения, профиль, сотрудники."""
from __future__ import annotations

from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from app.auth import (
    OrgContext,
    csrf_protect,
    customer_memberships,
    require_customer,
    set_active_org,
)
from app.constants import (
    FINDING_CONFIRMED,
    FINDING_COMPLETED,
    FINDING_DISPUTED,
    FINDING_TRANSFERRED,
    LISTING_DRAFT,
    LISTING_PAUSED,
    LISTING_PUBLISHED,
    LISTING_RETURNED,
    LISTING_STATUSES,
    LISTING_STATUS_LABELS,
    ORG_MANAGER,
    ORG_OBSERVER,
    ORG_OWNER,
    ORG_VERIFY_LABELS,
    ORG_VERIFY_PENDING,
    ORG_VERIFY_REJECTED,
    ORG_VERIFY_VERIFIED,
    REWARD_STATUS_LABELS,
    TICKET_CUSTOMER_ADMIN,
)
from app.db import get_db
from app.models import (
    Equipment,
    Finding,
    FindingFile,
    Listing,
    ListingPhoto,
    ListingRevision,
    OrganizationDocument,
    OrganizationMember,
    Organization,
    RewardClaim,
    Ticket,
    User,
)
from app.normalize import normalize_identifier
from app.regions import REGION_BY_NAME, REGION_BY_SLUG, REGIONS, region_name
from app.security import add_flash, normalize_phone
from app.serializers import customer_result
from app.services.audit import audit
from app.services.files import FileValidationError, validate_and_store
from app.services.ids import next_public_id
from app.services.notifications import notify, notify_admins
from app.services.redaction import mask_text
from app.services.settings import get_int_setting
from app.services.tickets import add_message
from app.statuses import TransitionError, transition
from app.templating import render
from app.timeutil import now_utc

router = APIRouter()

ORG_ROLE_LABELS = {
    ORG_OWNER: "Владелец",
    ORG_MANAGER: "Менеджер",
    ORG_OBSERVER: "Наблюдатель",
}
ORG_ROLE_CHOICES = (ORG_MANAGER, ORG_OBSERVER)
VISIBLE_FINDING_STATUSES = (
    FINDING_TRANSFERRED, FINDING_CONFIRMED, FINDING_DISPUTED, FINDING_COMPLETED,
)
TITLE_PLACEHOLDER = "Черновик"
LISTINGS_PER_PAGE = 20


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------
def _text(form, key: str) -> str:
    raw = form.get(key)
    if raw is None or isinstance(raw, UploadFile):
        return ""
    return str(raw).strip()


def _flag(form, key: str) -> bool:
    raw = form.get(key)
    if isinstance(raw, UploadFile):
        return False
    return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}


def _require_manager(ctx: OrgContext) -> None:
    if ctx.membership.role not in (ORG_OWNER, ORG_MANAGER):
        raise HTTPException(status_code=403, detail="Недостаточно прав сотрудника организации")


def _require_owner(ctx: OrgContext) -> None:
    if ctx.membership.role != ORG_OWNER:
        raise HTTPException(status_code=403, detail="Действие доступно только владельцу организации")


def _org_listing(db: Session, ctx: OrgContext, pl_id: str) -> Listing:
    listing = (
        db.query(Listing)
        .filter(Listing.public_id == pl_id,
                Listing.organization_id == ctx.organization.id)
        .first()
    )
    if listing is None:
        raise HTTPException(status_code=404, detail="Объявление не найдено")
    return listing


def _org_finding(db: Session, listing: Listing, fd_id: str) -> Finding:
    finding = (
        db.query(Finding)
        .filter(Finding.public_id == fd_id, Finding.listing_id == listing.id)
        .first()
    )
    if finding is None:
        raise HTTPException(status_code=404, detail="Результат не найден")
    return finding


def _org_ticket(db: Session, ctx: OrgContext, ticket_id: int) -> Ticket:
    ticket = db.get(Ticket, ticket_id)
    if ticket is None or ticket.flow != TICKET_CUSTOMER_ADMIN:
        raise HTTPException(status_code=404, detail="Обращение не найдено")
    finding = db.get(Finding, ticket.finding_id) if ticket.finding_id else None
    if finding is None:
        raise HTTPException(status_code=404, detail="Обращение не найдено")
    listing = db.get(Listing, finding.listing_id)
    if listing is None or listing.organization_id != ctx.organization.id:
        raise HTTPException(status_code=404, detail="Обращение не найдено")
    return ticket


def _customer_ticket(db: Session, finding: Finding) -> Ticket | None:
    return (
        db.query(Ticket)
        .filter(Ticket.finding_id == finding.id, Ticket.flow == TICKET_CUSTOMER_ADMIN)
        .first()
    )


def _customer_branch_files(db: Session, ticket: Ticket | None) -> list[FindingFile]:
    """Только переданные копии, привязанные к сообщениям customer_admin-ветки."""
    if ticket is None:
        return []
    msg_ids = [m.id for m in ticket.messages]
    if not msg_ids:
        return []
    return (
        db.query(FindingFile)
        .filter(FindingFile.is_copy.is_(True), FindingFile.message_id.in_(msg_ids))
        .order_by(FindingFile.id.asc())
        .all()
    )


def _customer_result_description(ticket: Ticket | None) -> str:
    """Описание результата для заказчика: ТОЛЬКО одобренные администратором сообщения.

    Сырое описание находки (finding.description) заказчику не передаётся никогда:
    если администратор ещё не передал материалы, описание остаётся пустым.
    """
    if ticket is None:
        return ""
    approved = [
        m for m in (ticket.messages or [])
        if m.kind == "admin" and m.is_copy and m.approved_for_transfer
    ]
    if not approved:
        return ""
    approved.sort(key=lambda m: m.id)
    return mask_text(approved[-1].body or "").strip()


def _listing_matches_query(listing: Listing, query: str) -> bool:
    """Поиск по названию и идентификаторам без учёта регистра/пробелов/дефисов."""
    needle = normalize_identifier(query)
    if not needle:
        return True
    eq = listing.equipment
    values = (
        listing.public_id, listing.title, listing.public_title,
        listing.description, listing.public_description,
        eq.public_id if eq else None,
        eq.vin if eq else None, eq.factory_no if eq else None, eq.plate if eq else None,
        eq.vin_norm if eq else None, eq.factory_norm if eq else None,
        eq.plate_norm if eq else None,
    )
    return any(needle in normalize_identifier(v) for v in values if v)


def _safe_referer(request: Request, default: str = "/") -> str:
    """Локальный путь из Referer (для возврата после переключения организации)."""
    raw = request.headers.get("referer") or ""
    if not raw:
        return default
    parts = urlsplit(raw)
    if parts.scheme and parts.scheme not in ("http", "https"):
        return default
    if parts.netloc and parts.netloc != request.url.netloc:
        return default
    path = parts.path or default
    if not path.startswith("/") or path.startswith("//") or "\\" in path:
        return default
    if parts.query:
        path = f"{path}?{parts.query}"
    return path


def _normalize_region(raw: str) -> str | None:
    value = (raw or "").strip()
    if not value:
        return None
    if value in REGION_BY_SLUG:
        return value
    if value in REGION_BY_NAME:
        return REGION_BY_NAME[value]["slug"]
    return None


def _parse_year(raw: str) -> int | None:
    value = (raw or "").strip()
    if not value:
        return None
    try:
        year = int(value)
    except ValueError:
        return None
    if 1900 <= year <= 2100:
        return year
    return None


def _listing_snapshot(listing: Listing, equipment: Equipment) -> dict:
    return {
        "public_id": listing.public_id,
        "status": listing.status,
        "title": listing.title,
        "description": listing.description,
        "public_title": listing.public_title,
        "public_description": listing.public_description,
        "reward_terms": listing.reward_terms,
        "internal_notes": listing.internal_notes,
        "category": equipment.category,
        "brand": equipment.brand,
        "model": equipment.model,
        "year": equipment.year,
        "color": equipment.color,
        "vin": equipment.vin,
        "factory_no": equipment.factory_no,
        "plate": equipment.plate,
        "region": equipment.region,
        "submitted_at": listing.submitted_at.isoformat() + "Z" if listing.submitted_at else None,
    }


def _apply_listing_form(form, listing: Listing, equipment: Equipment) -> None:
    equipment.category = _text(form, "category")[:120]
    equipment.brand = _text(form, "brand")[:120]
    equipment.model = _text(form, "model")[:120]
    equipment.year = _parse_year(_text(form, "year"))
    equipment.color = _text(form, "color")[:80] or None
    equipment.vin = _text(form, "vin")[:64] or None
    equipment.factory_no = _text(form, "factory_no")[:64] or None
    equipment.plate = _text(form, "plate")[:32] or None
    equipment.region = _normalize_region(_text(form, "region"))
    equipment.vin_norm = normalize_identifier(equipment.vin) or None
    equipment.factory_norm = normalize_identifier(equipment.factory_no) or None
    equipment.plate_norm = normalize_identifier(equipment.plate) or None

    listing.title = _text(form, "title")[:240] or TITLE_PLACEHOLDER
    listing.description = _text(form, "description") or None
    listing.public_title = _text(form, "public_title")[:240] or None
    listing.public_description = _text(form, "public_description") or None
    listing.reward_terms = _text(form, "reward_terms") or None
    listing.internal_notes = _text(form, "internal_notes") or None


def _find_duplicates(db: Session, org_id: int, listing: Listing,
                     equipment: Equipment) -> list[str]:
    """Предупреждения о дублях по нормализованным VIN/заводскому/госномеру.

    Сравниваем только с объявлениями своей организации, чтобы не раскрывать
    существование объявлений других заказчиков.
    """
    warnings: list[str] = []
    others = (
        db.query(Listing)
        .filter(Listing.organization_id == org_id, Listing.id != listing.id)
        .all()
    )
    checks = (
        ("VIN", equipment.vin_norm, "vin_norm"),
        ("заводскому номеру", equipment.factory_norm, "factory_norm"),
        ("госномеру", equipment.plate_norm, "plate_norm"),
    )
    for title, value, attr in checks:
        if not value:
            continue
        matches = [o for o in others if getattr(o.equipment, attr, None) == value]
        if matches:
            ids = ", ".join(o.public_id for o in matches[:3])
            warnings.append(
                f"Возможный дубликат по {title}: в вашей организации уже есть объявление {ids}."
            )
    return warnings


def _add_revision(db: Session, listing: Listing, editor: User, note: str) -> None:
    db.add(ListingRevision(
        listing_id=listing.id,
        editor_id=editor.id,
        note=note,
        snapshot=_listing_snapshot(listing, listing.equipment),
    ))


def _revisions(db: Session, listing: Listing) -> list[ListingRevision]:
    return (
        db.query(ListingRevision)
        .filter(ListingRevision.listing_id == listing.id)
        .order_by(ListingRevision.id.desc())
        .limit(30)
        .all()
    )


# ---------------------------------------------------------------------------
# Объявления
# ---------------------------------------------------------------------------
@router.get("/customer/listings")
def listings_page(
    request: Request,
    status: str = "",
    q: str = "",
    page: int = 1,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    status_filter = (status or "").strip()
    if status_filter not in LISTING_STATUSES:
        status_filter = ""
    q_filter = (q or "").strip()
    rows = (
        db.query(Listing)
        .filter(Listing.organization_id == ctx.organization.id)
        .order_by(Listing.id.desc())
        .all()
    )
    if status_filter:
        rows = [r for r in rows if r.status == status_filter]
    if q_filter:
        rows = [r for r in rows if _listing_matches_query(r, q_filter)]
    total = len(rows)
    pages = max(1, (total + LISTINGS_PER_PAGE - 1) // LISTINGS_PER_PAGE)
    try:
        page_num = int(page)
    except (TypeError, ValueError):
        page_num = 1
    page_num = min(max(page_num, 1), pages)
    start = (page_num - 1) * LISTINGS_PER_PAGE
    page_rows = rows[start:start + LISTINGS_PER_PAGE]

    counts: dict[int, tuple[int, int]] = {}
    if page_rows:
        ids = [r.id for r in page_rows]
        total_rows = (
            db.query(Finding.listing_id, func.count(Finding.id))
            .filter(Finding.listing_id.in_(ids))
            .group_by(Finding.listing_id)
            .all()
        )
        visible_rows = (
            db.query(Finding.listing_id, func.count(Finding.id))
            .filter(Finding.listing_id.in_(ids),
                    Finding.status.in_(VISIBLE_FINDING_STATUSES))
            .group_by(Finding.listing_id)
            .all()
        )
        total_counts = {lid: int(cnt) for lid, cnt in total_rows}
        visible = {lid: int(cnt) for lid, cnt in visible_rows}
        counts = {lid: (total_counts.get(lid, 0), visible.get(lid, 0)) for lid in ids}
    items = []
    for listing in page_rows:
        total_cnt, visible_cnt = counts.get(listing.id, (0, 0))
        items.append({
            "listing": listing,
            "findings_count": total_cnt,
            "results_count": visible_cnt,
        })
    filter_params = {}
    if status_filter:
        filter_params["status"] = status_filter
    if q_filter:
        filter_params["q"] = q_filter
    return render(
        request,
        "customer/listings.html",
        items=items,
        org=ctx.organization,
        can_manage=ctx.membership.role in (ORG_OWNER, ORG_MANAGER),
        org_verify_label=ORG_VERIFY_LABELS.get(ctx.organization.verification_status, ""),
        status_filter=status_filter,
        q_filter=q_filter,
        status_choices=LISTING_STATUSES,
        total=total,
        page=page_num,
        pages=pages,
        per_page=LISTINGS_PER_PAGE,
        has_prev=page_num > 1,
        has_next=page_num < pages,
        prev_page=page_num - 1,
        next_page=page_num + 1,
        filter_query=urlencode(filter_params),
    )


@router.get("/customer/listings/new")
def listing_new_page(
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    _require_manager(ctx)
    return render(
        request,
        "customer/listing_form.html",
        listing=None,
        form={},
        regions=REGIONS,
        org=ctx.organization,
        is_new=True,
    )


@router.post("/customer/listings/new", dependencies=[Depends(csrf_protect)])
async def listing_new_submit(
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    _require_manager(ctx)
    form = await request.form()
    equipment = Equipment(
        public_id=next_public_id(db, "equipment"),
        organization_id=ctx.organization.id,
        category="",
        brand="",
        model="",
    )
    listing = Listing(
        public_id=next_public_id(db, "listing"),
        organization_id=ctx.organization.id,
        equipment_id=0,
        created_by_id=ctx.user.id,
        status=LISTING_DRAFT,
        title=TITLE_PLACEHOLDER,
    )
    _apply_listing_form(form, listing, equipment)
    db.add(equipment)
    db.flush()
    listing.equipment_id = equipment.id
    db.add(listing)
    db.flush()

    warnings = _find_duplicates(db, ctx.organization.id, listing, equipment)
    _add_revision(db, listing, ctx.user, "Создание черновика")
    audit(
        db, ctx.user, "listing.create", "listing", listing.public_id,
        after=_listing_snapshot(listing, equipment),
        related_ids=[equipment.public_id],
        request=request,
    )
    db.commit()
    add_flash(request, "success", f"Черновик {listing.public_id} сохранён.")
    for warning in warnings:
        add_flash(request, "warning", warning)
    return RedirectResponse(f"/customer/listings/{listing.public_id}", status_code=303)


@router.get("/customer/listings/{pl_id}")
def listing_detail_page(
    pl_id: str,
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    listing = _org_listing(db, ctx, pl_id)
    equipment = listing.equipment
    can_manage = ctx.membership.role in (ORG_OWNER, ORG_MANAGER)
    can_edit = can_manage and listing.status in (LISTING_DRAFT, LISTING_RETURNED)
    findings_total = (
        db.query(func.count(Finding.id)).filter(Finding.listing_id == listing.id).scalar() or 0
    )
    results_total = (
        db.query(func.count(Finding.id))
        .filter(Finding.listing_id == listing.id,
                Finding.status.in_(VISIBLE_FINDING_STATUSES))
        .scalar() or 0
    )
    return render(
        request,
        "customer/listing_detail.html",
        listing=listing,
        equipment=equipment,
        revisions=_revisions(db, listing),
        can_manage=can_manage,
        can_edit=can_edit,
        can_close_request=can_manage and listing.status in (LISTING_PUBLISHED, LISTING_PAUSED),
        findings_total=findings_total,
        results_total=results_total,
        org=ctx.organization,
        regions=REGIONS,
        region_label=region_name(equipment.region),
        org_verify_label=ORG_VERIFY_LABELS.get(ctx.organization.verification_status, ""),
        status_labels=LISTING_STATUS_LABELS,
    )


@router.post("/customer/listings/{pl_id}", dependencies=[Depends(csrf_protect)])
async def listing_edit_submit(
    pl_id: str,
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    _require_manager(ctx)
    listing = _org_listing(db, ctx, pl_id)
    if listing.status not in (LISTING_DRAFT, LISTING_RETURNED):
        add_flash(request, "error", "Редактировать можно только черновик или объявление, возвращённое на исправление.")
        return RedirectResponse(f"/customer/listings/{listing.public_id}", status_code=303)
    form = await request.form()
    equipment = listing.equipment
    before = _listing_snapshot(listing, equipment)
    _apply_listing_form(form, listing, equipment)
    db.flush()
    after = _listing_snapshot(listing, equipment)
    warnings = _find_duplicates(db, ctx.organization.id, listing, equipment)
    _add_revision(db, listing, ctx.user, "Правка объявления")
    audit(
        db, ctx.user, "listing.update", "listing", listing.public_id,
        before=before, after=after, request=request,
    )
    db.commit()
    add_flash(request, "success", "Изменения сохранены.")
    for warning in warnings:
        add_flash(request, "warning", warning)
    return RedirectResponse(f"/customer/listings/{listing.public_id}", status_code=303)


@router.post("/customer/listings/{pl_id}/submit", dependencies=[Depends(csrf_protect)])
async def listing_submit(
    pl_id: str,
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    _require_manager(ctx)
    listing = _org_listing(db, ctx, pl_id)
    if listing.status not in (LISTING_DRAFT, LISTING_RETURNED):
        add_flash(request, "error", "Отправить на модерацию можно только черновик или возвращённое объявление.")
        return RedirectResponse(f"/customer/listings/{listing.public_id}", status_code=303)
    org = ctx.organization
    if org.verification_status != ORG_VERIFY_VERIFIED:
        label = ORG_VERIFY_LABELS.get(org.verification_status, org.verification_status)
        add_flash(
            request, "error",
            f"Отправка на модерацию доступна только проверенной организации (сейчас: {label}). "
            "Заполните реквизиты в профиле и пройдите проверку.",
        )
        return RedirectResponse(f"/customer/listings/{listing.public_id}", status_code=303)

    equipment = listing.equipment
    missing: list[str] = []
    if not (listing.title or "").strip() or listing.title.strip() == TITLE_PLACEHOLDER:
        missing.append("название")
    if not (listing.description or "").strip():
        missing.append("описание")
    if not (listing.reward_terms or "").strip():
        missing.append("условия вознаграждения")
    if not (equipment.category or "").strip():
        missing.append("категория")
    if not (equipment.brand or "").strip():
        missing.append("марка")
    if not (equipment.model or "").strip():
        missing.append("модель")
    if equipment.region not in REGION_BY_SLUG:
        missing.append("регион")
    if not (
        (equipment.vin or "").strip()
        or (equipment.factory_no or "").strip()
        or (equipment.plate or "").strip()
    ):
        missing.append("VIN / заводской номер / госномер (хотя бы один)")
    if missing:
        add_flash(
            request, "error",
            "Заполните обязательные поля: " + "; ".join(missing) + ". Черновик сохранён.",
        )
        return RedirectResponse(f"/customer/listings/{listing.public_id}", status_code=303)

    if not (listing.public_title or "").strip():
        listing.public_title = listing.title
    if not (listing.public_description or "").strip():
        listing.public_description = listing.description
    before_status = listing.status
    try:
        transition(db, "listing", listing, "pending_moderation",
                   [ctx.membership.role])
    except TransitionError as exc:
        add_flash(request, "error", str(exc))
        return RedirectResponse(f"/customer/listings/{listing.public_id}", status_code=303)
    listing.submitted_at = now_utc()
    _add_revision(db, listing, ctx.user, "Отправлено на модерацию")
    audit(
        db, ctx.user, "listing.submit", "listing", listing.public_id,
        before={"status": before_status},
        after=_listing_snapshot(listing, equipment),
        request=request,
    )
    notify_admins(
        db, "listings",
        "Объявление на модерации",
        f"{listing.public_id} — {listing.title}",
        link=f"/admin/moderation/listings/{listing.public_id}",
    )
    db.commit()
    add_flash(request, "success", "Объявление отправлено на модерацию.")
    return RedirectResponse(f"/customer/listings/{listing.public_id}", status_code=303)


@router.post("/customer/listings/{pl_id}/photos", dependencies=[Depends(csrf_protect)])
async def listing_photos_upload(
    pl_id: str,
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    _require_manager(ctx)
    listing = _org_listing(db, ctx, pl_id)
    if listing.status not in (LISTING_DRAFT, LISTING_RETURNED):
        add_flash(request, "error", "Фотографии можно добавлять только к черновику или возвращённому объявлению.")
        return RedirectResponse(f"/customer/listings/{listing.public_id}", status_code=303)
    form = await request.form()
    uploads = [
        f for f in form.getlist("photos")
        if isinstance(f, UploadFile) and f.filename
    ]
    if not uploads:
        add_flash(request, "error", "Выберите хотя бы одну фотографию.")
        return RedirectResponse(f"/customer/listings/{listing.public_id}", status_code=303)

    limit = get_int_setting(db, "max_photos_per_listing", 30)
    current = (
        db.query(func.count(ListingPhoto.id)).filter(ListingPhoto.listing_id == listing.id).scalar()
        or 0
    )
    added = 0
    errors: list[str] = []
    for upload in uploads:
        if current + added >= limit:
            errors.append(f"Достигнут лимит фотографий: {limit}.")
            break
        data = await upload.read()
        try:
            info = validate_and_store(
                data, upload.filename, upload.content_type,
                subdir=f"listings/{listing.id}", images_only=True,
            )
        except FileValidationError as exc:
            errors.append(f"{upload.filename}: {exc}")
            continue
        photo = ListingPhoto(
            listing_id=listing.id,
            original_filename=info["original_filename"],
            stored_path=info["stored_path"],
            content_type=info["content_type"],
            size_bytes=info["size_bytes"],
            sort_order=int(current) + added,
            uploaded_by_id=ctx.user.id,
        )
        db.add(photo)
        db.flush()
        added += 1
        audit(
            db, ctx.user, "listing.photo_added", "listing", listing.public_id,
            after={"photo_id": photo.id, "original_filename": photo.original_filename},
            related_ids=[listing.public_id], request=request,
        )
    for err in errors:
        add_flash(request, "error", err)
    if added:
        add_flash(request, "success", f"Добавлено фотографий: {added}.")
    db.commit()
    return RedirectResponse(f"/customer/listings/{listing.public_id}", status_code=303)


@router.post("/customer/listings/{pl_id}/close-request", dependencies=[Depends(csrf_protect)])
async def listing_close_request(
    pl_id: str,
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    _require_manager(ctx)
    listing = _org_listing(db, ctx, pl_id)
    if listing.status not in (LISTING_PUBLISHED, LISTING_PAUSED):
        add_flash(request, "error", "Запросить закрытие можно только для опубликованного или приостановленного объявления.")
        return RedirectResponse(f"/customer/listings/{listing.public_id}", status_code=303)
    listing.closure_requested_at = now_utc()
    audit(
        db, ctx.user, "listing.close_requested", "listing", listing.public_id,
        after={"closure_requested_at": listing.closure_requested_at},
        request=request,
    )
    notify_admins(
        db, "listings",
        "Запрос на закрытие объявления",
        f"{listing.public_id} — {listing.title}",
        link=f"/admin/moderation/listings/{listing.public_id}",
    )
    db.commit()
    add_flash(request, "success", "Запрос на закрытие отправлен администрации.")
    return RedirectResponse(f"/customer/listings/{listing.public_id}", status_code=303)


# ---------------------------------------------------------------------------
# Результаты по объявлению
# ---------------------------------------------------------------------------
@router.get("/customer/listings/{pl_id}/results")
def listing_results_page(
    pl_id: str,
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    # Просмотр результатов доступен любому сотруднику организации (включая
    # наблюдателя); управление (подтвердить/оспорить) — только владельцу/менеджеру.
    listing = _org_listing(db, ctx, pl_id)
    findings = (
        db.query(Finding)
        .filter(Finding.listing_id == listing.id,
                Finding.status.in_(VISIBLE_FINDING_STATUSES))
        .order_by(Finding.id.desc())
        .all()
    )
    can_manage = ctx.membership.role in (ORG_OWNER, ORG_MANAGER)
    can_view_rewards = ctx.can_view_rewards()
    items = []
    for finding in findings:
        ticket = _customer_ticket(db, finding)
        files = _customer_branch_files(db, ticket)
        description = _customer_result_description(ticket)
        item = customer_result(finding, files=files, description=description)
        # Локация тоже может содержать контакты — маскируем на всякий случай.
        item["location_text"] = mask_text(item.get("location_text") or "") or None
        item["ticket_id"] = ticket.id if ticket is not None else None
        claim = db.query(RewardClaim).filter(RewardClaim.finding_id == finding.id).first()
        item["reward"] = None
        item["reward_url"] = None
        item["reward_public_id"] = None
        if claim is not None:
            item["reward_url"] = f"/rewards/{claim.public_id}"
            item["reward_public_id"] = claim.public_id
            if can_view_rewards:
                item["reward"] = {
                    "public_id": claim.public_id,
                    "status": claim.status,
                    "status_label": REWARD_STATUS_LABELS.get(claim.status, claim.status),
                    "amount_rub": claim.amount_rub,
                }
        items.append(item)
    return render(
        request,
        "customer/results.html",
        listing=listing,
        results=items,
        can_view_rewards=can_view_rewards,
        can_manage=can_manage,
        org=ctx.organization,
        status_labels=LISTING_STATUS_LABELS,
    )


@router.post("/customer/listings/{pl_id}/results/{fd_id}/confirm",
             dependencies=[Depends(csrf_protect)])
async def result_confirm(
    pl_id: str,
    fd_id: str,
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    _require_manager(ctx)
    listing = _org_listing(db, ctx, pl_id)
    finding = _org_finding(db, listing, fd_id)
    back = f"/customer/listings/{listing.public_id}/results"
    if finding.status != FINDING_TRANSFERRED:
        add_flash(request, "error", "Подтвердить можно только результат, переданный заказчику.")
        return RedirectResponse(back, status_code=303)
    try:
        transition(db, "finding", finding, FINDING_CONFIRMED, [ctx.membership.role])
    except TransitionError as exc:
        add_flash(request, "error", str(exc))
        return RedirectResponse(back, status_code=303)
    finding.confirmed_at = now_utc()
    audit(
        db, ctx.user, "finding.status", "finding", finding.public_id,
        before={"status": FINDING_TRANSFERRED}, after={"status": FINDING_CONFIRMED},
        related_ids=[listing.public_id], request=request,
    )
    notify(
        db, finding.agent, "finding",
        "Заказчик подтвердил находку",
        f"Находка {finding.public_id} по объявлению {listing.public_id} подтверждена заказчиком.",
        link=f"/agent/findings/{finding.public_id}",
    )
    notify_admins(
        db, "findings",
        "Заказчик подтвердил находку",
        f"{finding.public_id} — {listing.public_id}",
        link=f"/admin/cases/{finding.public_id}",
    )
    db.commit()
    add_flash(request, "success", "Результат подтверждён.")
    return RedirectResponse(back, status_code=303)


@router.post("/customer/listings/{pl_id}/results/{fd_id}/dispute",
             dependencies=[Depends(csrf_protect)])
async def result_dispute(
    pl_id: str,
    fd_id: str,
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    _require_manager(ctx)
    listing = _org_listing(db, ctx, pl_id)
    finding = _org_finding(db, listing, fd_id)
    back = f"/customer/listings/{listing.public_id}/results"
    form = await request.form()
    reason = _text(form, "reason")
    if finding.status != FINDING_TRANSFERRED:
        add_flash(request, "error", "Оспорить можно только результат, переданный заказчику.")
        return RedirectResponse(back, status_code=303)
    if not reason:
        add_flash(request, "error", "Укажите причину оспаривания.")
        return RedirectResponse(back, status_code=303)
    try:
        transition(db, "finding", finding, FINDING_DISPUTED, [ctx.membership.role],
                   provided={"reason": reason})
    except TransitionError as exc:
        add_flash(request, "error", str(exc))
        return RedirectResponse(back, status_code=303)
    finding.disputed_at = now_utc()
    finding.reason = reason
    audit(
        db, ctx.user, "finding.status", "finding", finding.public_id,
        before={"status": FINDING_TRANSFERRED}, after={"status": FINDING_DISPUTED},
        related_ids=[listing.public_id], reason=reason, request=request,
    )
    notify(
        db, finding.agent, "finding",
        "Заказчик оспорил находку",
        f"Находка {finding.public_id}: {reason}",
        link=f"/agent/findings/{finding.public_id}",
    )
    notify_admins(
        db, "findings",
        "Заказчик оспорил находку",
        f"{finding.public_id} — {listing.public_id}: {reason}",
        link=f"/admin/cases/{finding.public_id}",
    )
    db.commit()
    add_flash(request, "success", "Спор зафиксирован и передан администрации.")
    return RedirectResponse(back, status_code=303)


# ---------------------------------------------------------------------------
# Обращения (ветка customer_admin)
# ---------------------------------------------------------------------------
@router.get("/customer/tickets")
def tickets_page(
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    rows = (
        db.query(Ticket)
        .join(Finding, Ticket.finding_id == Finding.id)
        .join(Listing, Finding.listing_id == Listing.id)
        .filter(Ticket.flow == TICKET_CUSTOMER_ADMIN,
                Listing.organization_id == ctx.organization.id)
        .order_by(Ticket.id.desc())
        .all()
    )
    items = []
    for ticket in rows:
        finding = ticket.finding
        items.append({
            "ticket": ticket,
            "finding": finding,
            "listing": finding.listing if finding is not None else None,
            "messages_count": len(ticket.messages or []),
        })
    return render(request, "customer/tickets.html", items=items, org=ctx.organization)


@router.get("/customer/tickets/{ticket_id}")
def ticket_detail_page(
    ticket_id: int,
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    ticket = _org_ticket(db, ctx, ticket_id)
    finding = db.get(Finding, ticket.finding_id)
    listing = db.get(Listing, finding.listing_id) if finding is not None else None
    claim = (
        db.query(RewardClaim).filter(RewardClaim.finding_id == finding.id).first()
        if finding is not None else None
    )
    messages = list(ticket.messages or [])
    msg_ids = [m.id for m in messages]
    files = []
    if msg_ids:
        files = (
            db.query(FindingFile)
            .filter(FindingFile.message_id.in_(msg_ids))
            .order_by(FindingFile.id.asc())
            .all()
        )
    by_message: dict[int, list[FindingFile]] = {}
    for f in files:
        by_message.setdefault(f.message_id, []).append(f)
    author_cache: dict[int, User] = {}
    view = []
    for m in messages:
        if m.kind == "admin":
            author = "Администрация"
        else:
            uid = m.author_id
            if uid is not None and uid not in author_cache:
                u = db.get(User, uid)
                if u is not None:
                    author_cache[uid] = u
            u = author_cache.get(uid) if uid is not None else None
            author = u.name if u is not None else "Сотрудник"
        view.append({
            "msg": m,
            "author": author,
            "is_mine": m.author_id is not None and m.author_id == ctx.user.id,
            "is_admin": m.kind == "admin",
            "attachments": by_message.get(m.id, []),
        })
    return render(
        request,
        "customer/ticket_detail.html",
        ticket=ticket,
        finding=finding,
        listing=listing,
        claim=claim,
        messages=view,
        can_write=ctx.membership.role in (ORG_OWNER, ORG_MANAGER),
        org=ctx.organization,
    )


@router.post("/customer/tickets/{ticket_id}/messages", dependencies=[Depends(csrf_protect)])
async def ticket_message_create(
    ticket_id: int,
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    _require_manager(ctx)
    ticket = _org_ticket(db, ctx, ticket_id)
    finding = db.get(Finding, ticket.finding_id)
    if finding is None:
        raise HTTPException(status_code=404, detail="Обращение не найдено")
    form = await request.form()
    body = _text(form, "body")
    uploads = [
        f for f in form.getlist("files")
        if isinstance(f, UploadFile) and f.filename
    ]
    stored: list[dict] = []
    errors: list[str] = []
    for upload in uploads:
        data = await upload.read()
        try:
            info = validate_and_store(
                data, upload.filename, upload.content_type,
                subdir=f"findings/{finding.id}",
            )
        except FileValidationError as exc:
            errors.append(f"{upload.filename}: {exc}")
            continue
        stored.append(info)
    if not body and not stored:
        for err in errors:
            add_flash(request, "error", err)
        add_flash(request, "error", "Введите текст сообщения или приложите файл.")
        return RedirectResponse(f"/customer/tickets/{ticket.id}", status_code=303)

    message = add_message(db, ticket, ctx.user, body or "Вложение", kind="user")
    for info in stored:
        db.add(FindingFile(
            finding_id=ticket.finding_id,
            message_id=message.id,
            uploaded_by_id=ctx.user.id,
            kind="attachment",
            original_filename=info["original_filename"],
            stored_path=info["stored_path"],
            content_type=info["content_type"],
            size_bytes=info["size_bytes"],
            sha256=info["sha256"],
            version_group=f"m{message.id}",
            version=1,
            is_copy=False,
        ))
    db.flush()
    audit(
        db, ctx.user, "message.create", "ticket", f"TK-{ticket.id}",
        after={"message_id": message.id, "attachments": len(stored)},
        related_ids=[finding.public_id, finding.listing_id],
        request=request,
    )
    notify_admins(
        db, "tickets",
        "Новое сообщение от заказчика",
        f"Дело {finding.public_id}: {body[:200]}" if body else f"Дело {finding.public_id}: вложение",
        link=f"/admin/cases/{finding.public_id}",
    )
    db.commit()
    for err in errors:
        add_flash(request, "error", err)
    add_flash(request, "success", "Сообщение отправлено.")
    return RedirectResponse(f"/customer/tickets/{ticket.id}", status_code=303)


# ---------------------------------------------------------------------------
# Профиль организации и верификация
# ---------------------------------------------------------------------------
@router.get("/customer/profile")
def profile_page(
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    org = ctx.organization
    documents = (
        db.query(OrganizationDocument)
        .filter(OrganizationDocument.organization_id == org.id)
        .order_by(OrganizationDocument.id.desc())
        .all()
    )
    return render(
        request,
        "customer/profile.html",
        org=org,
        can_edit=ctx.membership.role == ORG_OWNER,
        can_upload_documents=ctx.membership.role == ORG_OWNER,
        documents=documents,
        verify_status=org.verification_status,
        verify_label=ORG_VERIFY_LABELS.get(org.verification_status, org.verification_status),
        can_submit_verification=(
            ctx.membership.role == ORG_OWNER
            and org.verification_status in ("unverified", ORG_VERIFY_REJECTED)
        ),
    )


@router.post("/customer/profile/documents", dependencies=[Depends(csrf_protect)])
async def profile_documents_upload(
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    """Загрузка документов организации для проверки (PDF/DOCX/изображения).

    По матрице прав раздела 2 ТЗ управление реквизитами и документами организации —
    только у владельца; менеджеру и наблюдателю загрузка запрещена (403).
    """
    _require_owner(ctx)
    org = ctx.organization
    form = await request.form()
    uploads = [
        f for f in form.getlist("documents")
        if isinstance(f, UploadFile) and f.filename
    ]
    if not uploads:
        add_flash(request, "error", "Выберите хотя бы один документ (PDF, DOCX, JPG, PNG).")
        return RedirectResponse("/customer/profile", status_code=303)
    added = 0
    errors: list[str] = []
    for upload in uploads:
        data = await upload.read()
        try:
            info = validate_and_store(
                data, upload.filename, upload.content_type,
                subdir=f"orgs/{org.id}",
            )
        except FileValidationError as exc:
            errors.append(f"{upload.filename}: {exc}")
            continue
        doc = OrganizationDocument(
            organization_id=org.id,
            original_filename=info["original_filename"],
            stored_path=info["stored_path"],
            content_type=info["content_type"],
            size_bytes=info["size_bytes"],
            uploaded_by_id=ctx.user.id,
        )
        db.add(doc)
        db.flush()
        audit(
            db, ctx.user, "org.document_uploaded", "organization", org.public_id,
            after={
                "document_id": doc.id,
                "original_filename": doc.original_filename,
                "size_bytes": doc.size_bytes,
                "content_type": doc.content_type,
            },
            related_ids=[org.public_id],
            request=request,
        )
        added += 1
    for err in errors:
        add_flash(request, "error", err)
    if added:
        add_flash(request, "success", f"Загружено документов: {added}.")
    db.commit()
    return RedirectResponse("/customer/profile", status_code=303)


@router.post("/customer/profile", dependencies=[Depends(csrf_protect)])
async def profile_update(
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    _require_owner(ctx)
    org = ctx.organization
    form = await request.form()
    name = _text(form, "name")
    if len(name) < 2:
        add_flash(request, "error", "Укажите название организации (не короче 2 символов).")
        return RedirectResponse("/customer/profile", status_code=303)
    before = {
        "name": org.name, "inn": org.inn, "ogrn": org.ogrn,
        "requisites": org.requisites, "contact_person": org.contact_person,
        "contact_phone": org.contact_phone, "contact_email": org.contact_email,
    }
    org.name = name[:200]
    org.inn = _text(form, "inn")[:32] or None
    org.ogrn = _text(form, "ogrn")[:32] or None
    org.requisites = _text(form, "requisites") or None
    org.contact_person = _text(form, "contact_person")[:200] or None
    org.contact_phone = _text(form, "contact_phone")[:32] or None
    org.contact_email = _text(form, "contact_email")[:255] or None
    after = {
        "name": org.name, "inn": org.inn, "ogrn": org.ogrn,
        "requisites": org.requisites, "contact_person": org.contact_person,
        "contact_phone": org.contact_phone, "contact_email": org.contact_email,
    }
    audit(db, ctx.user, "org.update", "organization", org.public_id,
          before=before, after=after, request=request)
    db.commit()
    add_flash(request, "success", "Реквизиты организации сохранены.")
    return RedirectResponse("/customer/profile", status_code=303)


@router.post("/customer/profile/submit-verification", dependencies=[Depends(csrf_protect)])
async def profile_submit_verification(
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    _require_owner(ctx)
    org = ctx.organization
    form = await request.form()
    if org.verification_status == ORG_VERIFY_VERIFIED:
        add_flash(request, "info", "Организация уже проверена.")
        return RedirectResponse("/customer/profile", status_code=303)
    if org.verification_status == ORG_VERIFY_PENDING:
        add_flash(request, "info", "Заявка на проверку уже отправлена и ожидает решения администрации.")
        return RedirectResponse("/customer/profile", status_code=303)
    if not _flag(form, "authority_confirmed"):
        add_flash(request, "error", "Подтвердите полномочия подписывать заявку от имени организации.")
        return RedirectResponse("/customer/profile", status_code=303)
    before = {"verification_status": org.verification_status,
              "verification_reason": org.verification_reason}
    org.verification_status = ORG_VERIFY_PENDING
    org.verification_submitted_at = now_utc()
    org.verification_reason = None
    audit(
        db, ctx.user, "org.submit_verification", "organization", org.public_id,
        before=before,
        after={"verification_status": ORG_VERIFY_PENDING,
               "verification_submitted_at": org.verification_submitted_at},
        request=request,
    )
    notify_admins(
        db, "orgs",
        "Организация на проверке",
        f"{org.public_id} — {org.name}",
        link="/admin/orgs",
    )
    db.commit()
    add_flash(request, "success", "Заявка на проверку отправлена администрации.")
    return RedirectResponse("/customer/profile", status_code=303)


# ---------------------------------------------------------------------------
# Сотрудники организации
# ---------------------------------------------------------------------------
@router.get("/customer/staff")
def staff_page(
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    members = (
        db.query(OrganizationMember)
        .filter(OrganizationMember.organization_id == ctx.organization.id)
        .order_by(OrganizationMember.id.asc())
        .all()
    )
    rows = []
    for member in members:
        user = db.get(User, member.user_id)
        rows.append({"member": member, "user": user})
    is_owner = ctx.membership.role == ORG_OWNER
    return render(
        request,
        "customer/staff.html",
        rows=rows,
        org=ctx.organization,
        is_owner=is_owner,
        role_labels=ORG_ROLE_LABELS,
        role_choices=ORG_ROLE_CHOICES,
    )


@router.post("/customer/staff/add", dependencies=[Depends(csrf_protect)])
async def staff_add(
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    _require_owner(ctx)
    form = await request.form()
    phone_raw = _text(form, "phone")
    role = _text(form, "role") or ORG_MANAGER
    if role not in ORG_ROLE_CHOICES:
        add_flash(request, "error", "Допустимые роли: менеджер или наблюдатель.")
        return RedirectResponse("/customer/staff", status_code=303)
    try:
        phone = normalize_phone(phone_raw)
    except ValueError as exc:
        add_flash(request, "error", str(exc))
        return RedirectResponse("/customer/staff", status_code=303)
    user = db.query(User).filter(User.phone == phone).first()
    if user is None or user.role != "customer":
        add_flash(request, "error", "Пользователь с таким телефоном не найден среди заказчиков. Он должен сначала зарегистрироваться.")
        return RedirectResponse("/customer/staff", status_code=303)
    # Проверяем только членство в ТЕКУЩЕЙ организации: заказчик может состоять
    # в нескольких организациях (например, владелец своей и наблюдатель в другой).
    existing = db.query(OrganizationMember).filter(
        OrganizationMember.user_id == user.id,
        OrganizationMember.organization_id == ctx.organization.id,
    ).first()
    if existing is not None:
        add_flash(request, "error", "Этот пользователь уже состоит в этой организации.")
        return RedirectResponse("/customer/staff", status_code=303)
    view_amounts = _flag(form, "view_reward_amounts") and role == ORG_MANAGER
    member = OrganizationMember(
        public_id=user.public_id,
        organization_id=ctx.organization.id,
        user_id=user.id,
        role=role,
        view_reward_amounts=view_amounts,
        created_by_id=ctx.user.id,
    )
    db.add(member)
    db.flush()
    audit(
        db, ctx.user, "staff.add", "staff", user.public_id,
        after={"organization": ctx.organization.public_id, "role": role,
               "view_reward_amounts": view_amounts},
        related_ids=[ctx.organization.public_id],
        request=request,
    )
    db.commit()
    add_flash(request, "success", f"Сотрудник {user.name} добавлен ({ORG_ROLE_LABELS.get(role, role)}).")
    return RedirectResponse("/customer/staff", status_code=303)


def _org_member(db: Session, ctx: OrgContext, member_id: int) -> OrganizationMember:
    member = db.get(OrganizationMember, member_id)
    if member is None or member.organization_id != ctx.organization.id:
        raise HTTPException(status_code=404, detail="Сотрудник не найден")
    return member


@router.post("/customer/staff/{member_id}/update", dependencies=[Depends(csrf_protect)])
async def staff_update(
    member_id: int,
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    _require_owner(ctx)
    member = _org_member(db, ctx, member_id)
    if member.role == ORG_OWNER:
        add_flash(request, "error", "Нельзя изменить владельца организации.")
        return RedirectResponse("/customer/staff", status_code=303)
    form = await request.form()
    role = _text(form, "role") or member.role
    if role not in ORG_ROLE_CHOICES:
        add_flash(request, "error", "Допустимые роли: менеджер или наблюдатель.")
        return RedirectResponse("/customer/staff", status_code=303)
    before = {"role": member.role, "view_reward_amounts": bool(member.view_reward_amounts)}
    view_amounts = _flag(form, "view_reward_amounts") and role == ORG_MANAGER
    member.role = role
    member.view_reward_amounts = view_amounts
    db.flush()
    audit(
        db, ctx.user, "staff.update", "staff", member.public_id,
        before=before,
        after={"role": member.role, "view_reward_amounts": bool(member.view_reward_amounts)},
        related_ids=[ctx.organization.public_id],
        request=request,
    )
    db.commit()
    add_flash(request, "success", "Данные сотрудника обновлены.")
    return RedirectResponse("/customer/staff", status_code=303)


@router.post("/customer/staff/{member_id}/remove", dependencies=[Depends(csrf_protect)])
async def staff_remove(
    member_id: int,
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    _require_owner(ctx)
    member = _org_member(db, ctx, member_id)
    if member.role == ORG_OWNER or member.user_id == ctx.user.id:
        add_flash(request, "error", "Нельзя удалить владельца организации.")
        return RedirectResponse("/customer/staff", status_code=303)
    public_id = member.public_id
    db.delete(member)
    audit(
        db, ctx.user, "staff.remove", "staff", public_id,
        before={"organization": ctx.organization.public_id},
        related_ids=[ctx.organization.public_id],
        request=request,
    )
    db.commit()
    add_flash(request, "success", "Сотрудник удалён из организации.")
    return RedirectResponse("/customer/staff", status_code=303)


# ---------------------------------------------------------------------------
# Переключение активной организации (мульти-организационное членство)
# ---------------------------------------------------------------------------
@router.post("/customer/org/switch", dependencies=[Depends(csrf_protect)])
async def org_switch(
    request: Request,
    ctx: OrgContext = Depends(require_customer()),
    db: Session = Depends(get_db),
):
    form = await request.form()
    target = _text(form, "org")
    chosen: tuple[OrganizationMember, Organization] | None = None
    for member, org in customer_memberships(db, ctx.user):
        if target and (
            org.public_id == target
            or str(member.id) == target
            or member.public_id == target
        ):
            chosen = (member, org)
            break
    if chosen is None:
        add_flash(request, "error", "Организация недоступна для переключения.")
        return RedirectResponse("/", status_code=303)
    member, org = chosen
    set_active_org(request, org.public_id)
    audit(
        db, ctx.user, "org.switch", "organization", org.public_id,
        after={"organization": org.public_id, "role": member.role},
        related_ids=[org.public_id], request=request,
    )
    db.commit()
    add_flash(request, "success", f"Активная организация: {org.name}.")
    return RedirectResponse(_safe_referer(request, "/"), status_code=303)
