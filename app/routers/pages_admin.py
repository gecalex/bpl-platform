"""Админ-ядро A: дашборд, проверка организаций, модерация объявлений, пользователи."""
from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, joinedload

from app.auth import ForbiddenError, csrf_protect, get_admin_permissions, require_admin, require_user
from app.constants import (
    LISTING_PAUSED,
    LISTING_PENDING,
    LISTING_PUBLISHED,
    LISTING_REJECTED,
    LISTING_RETURNED,
    ORG_VERIFY_PENDING,
    ORG_VERIFY_REJECTED,
    ORG_VERIFY_VERIFIED,
)
from app.db import get_db
from app.models import (
    Finding,
    Listing,
    ListingRevision,
    Organization,
    OrganizationDocument,
    RewardClaim,
    User,
)
from app.security import add_flash, normalize_phone
from app.services.audit import audit
from app.services.files import uploads_path
from app.services.notifications import notify_org
from app.services.redaction import mask_report
from app.services.settings import get_setting
from app.statuses import TransitionError, transition
from app.templating import render
from app.timeutil import now_utc

router = APIRouter()

# Находки «в работе» — те же статусы, по которым считается просрочка в дайджесте.
IN_WORK_FINDING_STATUSES = ("received", "on_review", "clarification_requested")
# Заявки на вознаграждение, ещё не получившие финального решения.
ACTIVE_CLAIM_STATUSES = ("claimed", "under_review", "disputed")
ORG_VERIFY_TABS = ("pending", "unverified", "verified", "rejected")
# Поля объявления, в которых контакты опасны: публичные попадают в каталог,
# внутренние — в карточку модератора и рискуют утечь при публикации/передаче.
CONTACT_RISK_FIELDS = (
    ("title", "Название (внутреннее)"),
    ("description", "Описание (внутреннее)"),
    ("public_title", "Публичный заголовок"),
    ("public_description", "Публичное описание"),
    ("internal_notes", "Внутренние заметки"),
    ("reward_terms", "Условия вознаграждения"),
)


def _size_label(size_bytes: int | None) -> str:
    size = int(size_bytes or 0)
    if size < 1024:
        return f"{size} Б"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} КБ"
    return f"{size / (1024 * 1024):.1f} МБ"


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------
def _iso(dt) -> str | None:
    return dt.isoformat() + "Z" if dt is not None else None


def _resolve_status(raw: str | None, default: str) -> str:
    """None → статус по умолчанию; пусто/`all` → все статусы; иначе как передано."""
    if raw is None:
        return default
    raw = raw.strip()
    if raw in ("", "all"):
        return "all"
    return raw


def _template_text(db: Session, key: str, default: str) -> str:
    templates = get_setting(db, "notification_templates")
    if isinstance(templates, dict) and templates.get(key):
        return str(templates[key])
    return default


def _org_or_404(db: Session, lc_id: str) -> Organization:
    org = db.query(Organization).filter(Organization.public_id == lc_id).first()
    if org is None:
        raise HTTPException(status_code=404, detail="Организация не найдена")
    return org


def _listing_or_404(db: Session, pl_id: str) -> Listing:
    listing = db.query(Listing).filter(Listing.public_id == pl_id).first()
    if listing is None:
        raise HTTPException(status_code=404, detail="Объявление не найдено")
    return listing


def _user_or_404(db: Session, public_id: str) -> User:
    target = db.query(User).filter(User.public_id == public_id).first()
    if target is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    return target


def _review_redirect(pl_id: str) -> RedirectResponse:
    return RedirectResponse(f"/admin/moderation/listings/{pl_id}", status_code=303)


def _listing_state(listing: Listing) -> dict:
    return {
        "status": listing.status,
        "moderation_comment": listing.moderation_comment,
        "published_at": _iso(listing.published_at),
        "closed_at": _iso(listing.closed_at),
        "closed_reason": listing.closed_reason,
    }


def _listing_snapshot(listing: Listing) -> dict:
    return {
        "status": listing.status,
        "title": listing.title,
        "description": listing.description,
        "public_title": listing.public_title,
        "public_description": listing.public_description,
        "reward_terms": listing.reward_terms,
        "internal_notes": listing.internal_notes,
        "moderation_comment": listing.moderation_comment,
        "closure_requested_at": _iso(listing.closure_requested_at),
        "submitted_at": _iso(listing.submitted_at),
        "published_at": _iso(listing.published_at),
        "closed_at": _iso(listing.closed_at),
        "closed_reason": listing.closed_reason,
    }


def _add_listing_revision(db: Session, listing: Listing, user: User, note: str) -> None:
    db.add(ListingRevision(listing_id=listing.id, editor_id=user.id, note=note,
                           snapshot=_listing_snapshot(listing)))


def _listing_related_ids(listing: Listing) -> list:
    related: list = []
    if listing.organization is not None:
        related.append(listing.organization.public_id)
    if listing.equipment is not None:
        related.append(listing.equipment.public_id)
    return related


def _notify_listing_org(db: Session, listing: Listing, kind: str, title: str,
                        body: str | None = None) -> None:
    notify_org(
        db,
        listing.organization_id,
        kind,
        title,
        body=body,
        link=f"/customer/listings/{listing.public_id}",
        roles=("owner", "manager"),
    )


def _apply_listing_transition(db: Session, listing: Listing, user: User, to_status: str,
                              provided: dict | None = None) -> str | None:
    """Переход по матрице; при отказе возвращает текст ошибки (без изменения объекта)."""
    try:
        transition(db, "listing", listing, to_status, [user.role], provided)
    except TransitionError as exc:
        return str(exc)
    return None


def _moderate_with_reason(
    request: Request,
    db: Session,
    user: User,
    listing: Listing,
    *,
    to_status: str,
    action: str,
    reason: str,
    notify_kind: str,
    notify_title: str,
    notify_body: str,
    success_text: str,
    revision_note: str,
    comment: bool = False,
    close: bool = False,
) -> RedirectResponse:
    """Общий обработчик решений модерации, требующих причину (return/reject/pause/resume/close)."""
    reason = (reason or "").strip()
    if not reason:
        add_flash(request, "error", "Укажите причину решения: без причины действие запрещено.")
        return _review_redirect(listing.public_id)
    before = _listing_state(listing)
    error = _apply_listing_transition(db, listing, user, to_status, {"reason": reason})
    if error:
        add_flash(request, "error", error)
        return _review_redirect(listing.public_id)
    if comment:
        listing.moderation_comment = reason
    if close:
        listing.closed_at = now_utc()
        listing.closed_reason = reason
    after = _listing_state(listing)
    audit(
        db,
        user,
        action,
        "listing",
        listing.public_id,
        before=before,
        after=after,
        related_ids=_listing_related_ids(listing),
        reason=reason,
        request=request,
    )
    _add_listing_revision(db, listing, user, revision_note)
    _notify_listing_org(db, listing, notify_kind, notify_title,
                        body=notify_body.format(pl=listing.public_id, reason=reason))
    db.commit()
    add_flash(request, "success", success_text.format(pl=listing.public_id))
    return _review_redirect(listing.public_id)


# ---------------------------------------------------------------------------
# Дашборд
# ---------------------------------------------------------------------------
@router.get("/admin")
def admin_dashboard(request: Request, db: Session = Depends(get_db)):
    user = require_user(request)
    if user.role not in ("admin", "superadmin"):
        raise ForbiddenError("Раздел доступен только администратору")
    perms = get_admin_permissions(db, user)

    stats: list[dict] = []
    if "orgs" in perms:
        count = (
            db.query(func.count(Organization.id))
            .filter(Organization.verification_status == ORG_VERIFY_PENDING)
            .scalar()
            or 0
        )
        stats.append({"key": "orgs_pending", "label": "Организации на проверке",
                      "count": count, "link": "/admin/orgs"})
    if "listings" in perms:
        count = (
            db.query(func.count(Listing.id))
            .filter(Listing.status == LISTING_PENDING)
            .scalar()
            or 0
        )
        stats.append({"key": "listings_pending", "label": "Объявления на модерации",
                      "count": count, "link": "/admin/moderation/listings"})
    if "findings" in perms:
        count = (
            db.query(func.count(Finding.id))
            .filter(Finding.status.in_(IN_WORK_FINDING_STATUSES))
            .scalar()
            or 0
        )
        stats.append({"key": "findings_in_work", "label": "Находки в работе",
                      "count": count, "link": "/admin/cases"})
        cutoff = now_utc() - timedelta(hours=24)
        overdue = (
            db.query(func.count(Finding.id))
            .filter(
                Finding.status.in_(IN_WORK_FINDING_STATUSES),
                Finding.server_time < cutoff,
            )
            .scalar()
            or 0
        )
        stats.append({"key": "findings_overdue", "label": "Просроченные находки (> 24 ч)",
                      "count": overdue, "link": "/admin/cases"})
    if "rewards" in perms:
        count = (
            db.query(func.count(RewardClaim.id))
            .filter(RewardClaim.status.in_(ACTIVE_CLAIM_STATUSES))
            .scalar()
            or 0
        )
        stats.append({"key": "rewards_open", "label": "Заявки на вознаграждение в работе",
                      "count": count, "link": "/admin/rewards"})

    sections: list[dict] = []
    if "orgs" in perms:
        sections.append({"label": "Организации", "href": "/admin/orgs",
                         "desc": "Проверка реквизитов и верификация"})
    if "listings" in perms:
        sections.append({"label": "Модерация объявлений", "href": "/admin/moderation/listings",
                         "desc": "Очередь объявлений и решения"})
    if perms & {"findings", "tickets", "materials"}:
        sections.append({"label": "Дела по находкам", "href": "/admin/cases",
                         "desc": "Ветки переписки, статусы, материалы"})
    if "materials" in perms:
        sections.append({"label": "Модерация материалов", "href": "/admin/moderation/materials",
                         "desc": "Очередь сообщений и вложений"})
    if "rewards" in perms:
        sections.append({"label": "Вознаграждения", "href": "/admin/rewards",
                         "desc": "Заявки, решения и споры"})
    if "users" in perms:
        sections.append({"label": "Пользователи", "href": "/admin/users",
                         "desc": "Поиск, блокировка и разблокировка"})
    if "audit" in perms:
        sections.append({"label": "Журнал аудита", "href": "/admin/audit",
                         "desc": "События, фильтры и выгрузка"})
    if user.role == "superadmin":
        sections.append({"label": "Настройки", "href": "/admin/settings",
                         "desc": "Лимиты, шаблоны и версии документов"})
        sections.append({"label": "Доступы", "href": "/admin/access",
                         "desc": "Администраторы, права и гранты"})

    return render(request, "admin/index.html", stats=stats, sections=sections, perms=perms)


# ---------------------------------------------------------------------------
# Организации: очередь и верификация
# ---------------------------------------------------------------------------
@router.get("/admin/orgs")
def admin_orgs(request: Request, status: str | None = None, db: Session = Depends(get_db),
               user: User = Depends(require_admin("orgs"))):
    current = _resolve_status(status, ORG_VERIFY_PENDING)
    query = db.query(Organization)
    if current != "all":
        query = query.filter(Organization.verification_status == current)
    orgs = query.order_by(Organization.id.asc()).all()
    org_ids = [org.id for org in orgs]
    org_documents: dict[int, list[dict]] = {org_id: [] for org_id in org_ids}
    if org_ids:
        documents = (
            db.query(OrganizationDocument)
            .filter(OrganizationDocument.organization_id.in_(org_ids))
            .order_by(OrganizationDocument.id.asc())
            .all()
        )
        public_ids = {org.id: org.public_id for org in orgs}
        for doc in documents:
            org_documents.setdefault(doc.organization_id, []).append({
                "id": doc.id,
                "name": doc.original_filename,
                "content_type": doc.content_type,
                "size_bytes": doc.size_bytes,
                "size_label": _size_label(doc.size_bytes),
                "created_at": doc.created_at,
                "url": f"/admin/orgs/{public_ids.get(doc.organization_id, '')}/documents/{doc.id}",
            })
    return render(request, "admin/orgs.html", orgs=orgs, status=current,
                  org_documents=org_documents)


@router.get("/admin/orgs/{lc_id}/documents/{doc_id}")
def admin_org_document(lc_id: str, doc_id: int, request: Request, db: Session = Depends(get_db),
                       user: User = Depends(require_admin("orgs"))):
    """Скачивание документа организации — только админу с правом orgs."""
    org = _org_or_404(db, lc_id)
    doc = db.get(OrganizationDocument, doc_id)
    if doc is None or doc.organization_id != org.id:
        raise HTTPException(status_code=404, detail="Документ организации не найден")
    base = uploads_path("").resolve()
    path = uploads_path(doc.stored_path).resolve()
    if not path.is_relative_to(base) or not path.is_file():
        raise HTTPException(status_code=404, detail="Файл документа отсутствует в хранилище")
    audit(db, user, "file.download", "org_doc", f"OD-{doc.id}",
          related_ids=[org.public_id], request=request)
    db.commit()
    return FileResponse(path, media_type=doc.content_type or "application/octet-stream",
                        filename=doc.original_filename,
                        content_disposition_type="attachment")


@router.post("/admin/orgs/{lc_id}/verify", dependencies=[Depends(csrf_protect)])
def admin_org_verify(lc_id: str, request: Request, db: Session = Depends(get_db),
                     user: User = Depends(require_admin("orgs"))):
    org = _org_or_404(db, lc_id)
    if org.verification_status == ORG_VERIFY_VERIFIED:
        add_flash(request, "info", f"Организация {org.public_id} уже проверена.")
        return RedirectResponse("/admin/orgs", status_code=303)
    member_ids = [m.user_id for m in org.members]
    before = {
        "verification_status": org.verification_status,
        "verification_reason": org.verification_reason,
        "verified_at": _iso(org.verified_at),
        "verified_by_id": org.verified_by_id,
    }
    org.verification_status = ORG_VERIFY_VERIFIED
    org.verified_at = now_utc()
    org.verified_by_id = user.id
    org.verification_reason = None
    after = {
        "verification_status": org.verification_status,
        "verification_reason": org.verification_reason,
        "verified_at": _iso(org.verified_at),
        "verified_by_id": org.verified_by_id,
    }
    audit(db, user, "org.verify", "organization", org.public_id, before=before, after=after,
          related_ids=member_ids, request=request)
    notify_org(
        db,
        org.id,
        "org_verified",
        "Организация проверена",
        body=f"Организация «{org.name}» прошла проверку. Теперь можно отправлять объявления на модерацию.",
        link="/customer/profile",
        roles=("owner",),
    )
    db.commit()
    add_flash(request, "success", f"Организация {org.public_id} подтверждена.")
    return RedirectResponse("/admin/orgs", status_code=303)


@router.post("/admin/orgs/{lc_id}/reject", dependencies=[Depends(csrf_protect)])
def admin_org_reject(lc_id: str, request: Request, reason: str = Form(""),
                     db: Session = Depends(get_db),
                     user: User = Depends(require_admin("orgs"))):
    org = _org_or_404(db, lc_id)
    reason = (reason or "").strip()
    if not reason:
        add_flash(request, "error", "Укажите причину отклонения организации.")
        return RedirectResponse("/admin/orgs", status_code=303)
    if org.verification_status == ORG_VERIFY_REJECTED:
        add_flash(request, "info", f"Организация {org.public_id} уже отклонена.")
        return RedirectResponse("/admin/orgs", status_code=303)
    member_ids = [m.user_id for m in org.members]
    before = {
        "verification_status": org.verification_status,
        "verification_reason": org.verification_reason,
        "verified_at": _iso(org.verified_at),
        "verified_by_id": org.verified_by_id,
    }
    org.verification_status = ORG_VERIFY_REJECTED
    org.verification_reason = reason
    org.verified_at = None
    org.verified_by_id = None
    after = {
        "verification_status": org.verification_status,
        "verification_reason": org.verification_reason,
        "verified_at": _iso(org.verified_at),
        "verified_by_id": org.verified_by_id,
    }
    audit(db, user, "org.reject", "organization", org.public_id, before=before, after=after,
          related_ids=member_ids, reason=reason, request=request)
    notify_org(
        db,
        org.id,
        "org_rejected",
        "Верификация организации отклонена",
        body=f"Организация «{org.name}» не прошла проверку. Причина: {reason}",
        link="/customer/profile",
        roles=("owner",),
    )
    db.commit()
    add_flash(request, "success", f"Организация {org.public_id} отклонена.")
    return RedirectResponse("/admin/orgs", status_code=303)


# ---------------------------------------------------------------------------
# Модерация объявлений
# ---------------------------------------------------------------------------
@router.get("/admin/moderation/listings")
def admin_moderation_listings(request: Request, status: str | None = None,
                              db: Session = Depends(get_db),
                              user: User = Depends(require_admin("listings"))):
    current = _resolve_status(status, LISTING_PENDING)
    query = (
        db.query(Listing)
        .options(joinedload(Listing.organization), joinedload(Listing.equipment))
    )
    if current != "all":
        query = query.filter(Listing.status == current)
    listings = query.order_by(Listing.id.desc()).all()
    return render(request, "admin/moderation_listings.html", listings=listings, status=current)


@router.get("/admin/moderation/listings/{pl_id}")
def admin_listing_review(pl_id: str, request: Request, db: Session = Depends(get_db),
                         user: User = Depends(require_admin("listings"))):
    listing = _listing_or_404(db, pl_id)
    revisions = (
        db.query(ListingRevision)
        .filter(ListingRevision.listing_id == listing.id)
        .order_by(ListingRevision.id.asc())
        .all()
    )
    editor_ids = {r.editor_id for r in revisions if r.editor_id is not None}
    editors = (
        {u.id: u for u in db.query(User).filter(User.id.in_(editor_ids)).all()}
        if editor_ids else {}
    )
    risk: list[dict] = []
    for field_name, label in CONTACT_RISK_FIELDS:
        report = mask_report(getattr(listing, field_name))
        if report["matches"]:
            risk.append({"field": field_name, "label": label, "report": report})
    status = listing.status
    can = {
        "publish": status == LISTING_PENDING,
        "return": status == LISTING_PENDING,
        "reject": status == LISTING_PENDING,
        "pause": status == LISTING_PUBLISHED,
        "resume": status == LISTING_PAUSED,
        "close": status in (LISTING_PUBLISHED, LISTING_PAUSED),
    }
    return render(request, "admin/listing_review.html", listing=listing, revisions=revisions,
                  editors=editors, risk=risk, can=can)


@router.post("/admin/moderation/listings/{pl_id}/publish", dependencies=[Depends(csrf_protect)])
def admin_listing_publish(pl_id: str, request: Request, db: Session = Depends(get_db),
                          user: User = Depends(require_admin("listings"))):
    listing = _listing_or_404(db, pl_id)
    if listing.status != LISTING_PENDING:
        add_flash(request, "error", "Опубликовать можно только объявление, находящееся на модерации.")
        return _review_redirect(pl_id)
    org = listing.organization
    if org is None or org.verification_status != ORG_VERIFY_VERIFIED:
        add_flash(request, "error",
                  "Публикация невозможна: организация заказчика не прошла проверку (верификацию).")
        return _review_redirect(pl_id)
    if not (listing.public_title or "").strip() or not (listing.public_description or "").strip():
        add_flash(request, "error",
                  "Публикация невозможна: не заполнена публичная версия "
                  "(нужны публичное название и публичное описание).")
        return _review_redirect(pl_id)
    before = _listing_state(listing)
    error = _apply_listing_transition(db, listing, user, LISTING_PUBLISHED)
    if error:
        add_flash(request, "error", error)
        return _review_redirect(pl_id)
    listing.published_at = now_utc()
    listing.moderation_comment = None
    after = _listing_state(listing)
    audit(db, user, "listing.publish", "listing", listing.public_id, before=before, after=after,
          related_ids=_listing_related_ids(listing), request=request)
    _add_listing_revision(db, listing, user, "Объявление опубликовано модератором")
    _notify_listing_org(
        db,
        listing,
        "listing_published",
        _template_text(db, "listing_published", "Объявление опубликовано"),
        body=f"Объявление {listing.public_id} «{listing.public_title}» опубликовано.",
    )
    db.commit()
    add_flash(request, "success", f"Объявление {listing.public_id} опубликовано.")
    return RedirectResponse("/admin/moderation/listings", status_code=303)


@router.post("/admin/moderation/listings/{pl_id}/return", dependencies=[Depends(csrf_protect)])
def admin_listing_return(pl_id: str, request: Request, reason: str = Form(""),
                         db: Session = Depends(get_db),
                         user: User = Depends(require_admin("listings"))):
    listing = _listing_or_404(db, pl_id)
    return _moderate_with_reason(
        request, db, user, listing,
        to_status=LISTING_RETURNED,
        action="listing.return",
        reason=reason,
        notify_kind="listing_returned",
        notify_title="Объявление возвращено на исправление",
        notify_body="Объявление {pl} возвращено на исправление. Причина: {reason}",
        success_text="Объявление {pl} возвращено на исправление.",
        revision_note="Возвращено на исправление модератором",
        comment=True,
    )


@router.post("/admin/moderation/listings/{pl_id}/reject", dependencies=[Depends(csrf_protect)])
def admin_listing_reject(pl_id: str, request: Request, reason: str = Form(""),
                         db: Session = Depends(get_db),
                         user: User = Depends(require_admin("listings"))):
    listing = _listing_or_404(db, pl_id)
    return _moderate_with_reason(
        request, db, user, listing,
        to_status=LISTING_REJECTED,
        action="listing.reject",
        reason=reason,
        notify_kind="listing_rejected",
        notify_title="Объявление отклонено",
        notify_body="Объявление {pl} отклонено. Причина: {reason}",
        success_text="Объявление {pl} отклонено.",
        revision_note="Объявление отклонено модератором",
        comment=True,
    )


@router.post("/admin/moderation/listings/{pl_id}/pause", dependencies=[Depends(csrf_protect)])
def admin_listing_pause(pl_id: str, request: Request, reason: str = Form(""),
                        db: Session = Depends(get_db),
                        user: User = Depends(require_admin("listings"))):
    listing = _listing_or_404(db, pl_id)
    return _moderate_with_reason(
        request, db, user, listing,
        to_status=LISTING_PAUSED,
        action="listing.pause",
        reason=reason,
        notify_kind="listing_paused",
        notify_title="Объявление приостановлено",
        notify_body="Объявление {pl} приостановлено. Причина: {reason}",
        success_text="Объявление {pl} приостановлено.",
        revision_note="Приостановлено модератором",
    )


@router.post("/admin/moderation/listings/{pl_id}/resume", dependencies=[Depends(csrf_protect)])
def admin_listing_resume(pl_id: str, request: Request, reason: str = Form(""),
                         db: Session = Depends(get_db),
                         user: User = Depends(require_admin("listings"))):
    listing = _listing_or_404(db, pl_id)
    return _moderate_with_reason(
        request, db, user, listing,
        to_status=LISTING_PUBLISHED,
        action="listing.resume",
        reason=reason,
        notify_kind="listing_resumed",
        notify_title="Объявление возобновлено",
        notify_body="Объявление {pl} возобновлено. Причина: {reason}",
        success_text="Объявление {pl} возобновлено.",
        revision_note="Возобновлено модератором",
    )


@router.post("/admin/moderation/listings/{pl_id}/close", dependencies=[Depends(csrf_protect)])
def admin_listing_close(pl_id: str, request: Request, reason: str = Form(""),
                        db: Session = Depends(get_db),
                        user: User = Depends(require_admin("listings"))):
    listing = _listing_or_404(db, pl_id)
    return _moderate_with_reason(
        request, db, user, listing,
        to_status="closed",
        action="listing.close",
        reason=reason,
        notify_kind="listing_closed",
        notify_title="Объявление закрыто",
        notify_body="Объявление {pl} закрыто. Причина: {reason}",
        success_text="Объявление {pl} закрыто.",
        revision_note="Закрыто модератором",
        close=True,
    )


# ---------------------------------------------------------------------------
# Пользователи: поиск, блокировка, разблокировка
# ---------------------------------------------------------------------------
@router.get("/admin/users")
def admin_users(request: Request, q: str = "", db: Session = Depends(get_db),
                user: User = Depends(require_admin("users"))):
    needle = (q or "").strip()
    query = db.query(User)
    if needle:
        like = f"%{needle}%"
        conditions = [
            User.name.ilike(like),
            User.public_id.ilike(like),
            User.phone.ilike(like),
        ]
        try:
            phone_norm = normalize_phone(needle)
        except ValueError:
            phone_norm = None
        if phone_norm:
            conditions.append(User.phone == phone_norm)
        query = query.filter(or_(*conditions))
    users = query.order_by(User.id.asc()).limit(200).all()
    rows: list[dict] = []
    for item in users:
        memberships: list[dict] = []
        for member in item.memberships:
            org = member.organization
            memberships.append({
                "org_name": org.name if org else "",
                "org_public_id": org.public_id if org else "",
                "role": member.role,
            })
        rows.append({"user": item, "memberships": memberships})
    return render(request, "admin/users.html", rows=rows, q=needle)


@router.post("/admin/users/{public_id}/block", dependencies=[Depends(csrf_protect)])
def admin_user_block(public_id: str, request: Request, reason: str = Form(""),
                     db: Session = Depends(get_db),
                     user: User = Depends(require_admin("users"))):
    target = _user_or_404(db, public_id)
    reason = (reason or "").strip()
    if not reason:
        add_flash(request, "error", "Укажите причину блокировки: без причины действие запрещено.")
        return RedirectResponse("/admin/users", status_code=303)
    if target.role == "superadmin":
        add_flash(request, "error", "Нельзя заблокировать суперадминистратора.")
        return RedirectResponse("/admin/users", status_code=303)
    if target.id == user.id:
        add_flash(request, "error", "Нельзя заблокировать собственную учётную запись.")
        return RedirectResponse("/admin/users", status_code=303)
    if target.is_blocked:
        add_flash(request, "info", f"Пользователь {target.public_id} уже заблокирован.")
        return RedirectResponse("/admin/users", status_code=303)
    before = {"is_blocked": False, "blocked_at": _iso(target.blocked_at),
              "block_reason": target.block_reason}
    target.is_blocked = True
    target.blocked_at = now_utc()
    target.block_reason = reason
    after = {"is_blocked": True, "blocked_at": _iso(target.blocked_at),
             "block_reason": target.block_reason}
    audit(db, user, "user.block", "user", target.public_id, before=before, after=after,
          reason=reason, request=request)
    db.commit()
    add_flash(request, "success", f"Пользователь {target.public_id} заблокирован.")
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/admin/users/{public_id}/unblock", dependencies=[Depends(csrf_protect)])
def admin_user_unblock(public_id: str, request: Request, db: Session = Depends(get_db),
                       user: User = Depends(require_admin("users"))):
    target = _user_or_404(db, public_id)
    if not target.is_blocked:
        add_flash(request, "info", f"Пользователь {target.public_id} не заблокирован.")
        return RedirectResponse("/admin/users", status_code=303)
    before = {"is_blocked": True, "blocked_at": _iso(target.blocked_at),
              "block_reason": target.block_reason}
    target.is_blocked = False
    target.blocked_at = None
    target.block_reason = None
    after = {"is_blocked": False, "blocked_at": None, "block_reason": None}
    audit(db, user, "user.unblock", "user", target.public_id, before=before, after=after,
          request=request)
    db.commit()
    add_flash(request, "success", f"Пользователь {target.public_id} разблокирован.")
    return RedirectResponse("/admin/users", status_code=303)
