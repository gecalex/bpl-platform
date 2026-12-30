"""Кабинет агента: находки, файлы, обращения, заявка на вознаграждение, подписка, профиль."""
from __future__ import annotations

import re
from datetime import date, datetime
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from app.auth import csrf_protect, require_agent
from app.config import get_settings as get_config
from app.constants import (
    FINDING_COMPLETED,
    FINDING_CONFIRMED,
    FINDING_RECEIVED,
    LISTING_PUBLISHED,
    TICKET_AGENT_ADMIN,
)
from app.db import get_db
from app.models import (
    AuditEvent,
    Finding,
    FindingFile,
    Listing,
    Notification,
    RewardClaim,
    Subscription,
    Ticket,
    User,
)
from app.regions import REGION_BY_NAME, REGION_BY_SLUG, REGIONS, region_name
from app.security import add_flash, new_token, sign_value, unsign_value
from app.services.audit import audit
from app.services.email import send_email
from app.services.files import (
    FileValidationError,
    next_version_info,
    uploads_path,
    validate_and_store,
)
from app.services.ids import next_public_id
from app.services.notifications import notify_admins, notify_org
from app.services.settings import get_int_setting
from app.services.tickets import add_message, ensure_tickets
from app.templating import render
from app.timeutil import now_utc

router = APIRouter()

EMAIL_RX = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
FREQUENCIES = (("daily", "Ежедневно"), ("weekly", "Еженедельно"))
FREQUENCY_VALUES = {key for key, _label in FREQUENCIES}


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
    if isinstance(raw, (list, tuple)):
        return any(str(v).strip().lower() in {"1", "true", "yes", "on"} for v in raw)
    return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}


def _uploads(form, key: str = "files") -> list[UploadFile]:
    return [f for f in form.getlist(key) if isinstance(f, UploadFile) and f.filename]


def _parse_discovered_at(raw: str) -> datetime | None:
    """Необязательная дата фактического обнаружения (YYYY-MM-DD) → наивный UTC."""
    value = (raw or "").strip()
    if not value:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Дата обнаружения указана неверно.") from exc
    if parsed > now_utc().date():
        raise ValueError("Дата обнаружения не может быть в будущем.")
    return datetime(parsed.year, parsed.month, parsed.day)


PROFILE_HISTORY_LABELS = {
    "auth.register": "Регистрация",
    "auth.phone_verified": "Телефон подтверждён",
    "auth.login": "Вход",
    "auth.logout": "Выход",
    "auth.password_reset": "Восстановление доступа",
    "profile.update": "Изменение профиля",
    "profile.email_confirm_sent": "Отправлено письмо для подтверждения email",
    "profile.email_confirmed": "Email подтверждён",
    "subscription.request": "Запрос/изменение подписки",
    "subscription.confirm": "Подписка подтверждена",
    "subscription.unsubscribe": "Отписка от рассылки",
    "finding.create": "Создана находка",
    "finding.file_added": "Добавлен файл к находке",
    "message.create": "Сообщение в обращении",
    "reward.claim": "Заявка на вознаграждение",
}


def _profile_email_confirm_url(profile: User) -> str:
    """Ссылка подтверждения текущего email профиля (та же, что уходит в письме)."""
    token = sign_value(f"{profile.public_id}|{profile.email}", "agent-email-confirm")
    base_url = get_config().public_base_url.rstrip("/")
    return f"{base_url}/agent/email/confirm/{token}"


def _send_profile_email_confirmation(db: Session, profile: User, request: Request) -> None:
    """Отправляет письмо со ссылкой подтверждения текущего email профиля."""
    confirm_url = _profile_email_confirm_url(profile)
    body = (
        "Здравствуйте!\n\n"
        f"Подтвердите email в профиле агента БПЛ ({profile.email}):\n{confirm_url}\n\n"
        "Ссылка действует 7 дней. Если вы не меняли email, просто проигнорируйте письмо."
    )
    send_email(
        db, profile.email, "Подтвердите email в профиле БПЛ", body,
        template="profile_email_confirm", user_id=profile.id,
    )
    audit(
        db, profile, "profile.email_confirm_sent", "user", profile.public_id,
        after={"email": profile.email}, related_ids=[profile.public_id], request=request,
    )


def _own_finding(db: Session, user: User, fd: str) -> Finding:
    finding = (
        db.query(Finding)
        .filter(Finding.public_id == fd, Finding.agent_id == user.id)
        .first()
    )
    if finding is None:
        raise HTTPException(status_code=404, detail="Находка не найдена")
    return finding


def _agent_ticket(db: Session, finding: Finding) -> Ticket | None:
    return (
        db.query(Ticket)
        .filter(Ticket.finding_id == finding.id, Ticket.flow == TICKET_AGENT_ADMIN)
        .first()
    )


def _own_ticket(db: Session, user: User, ticket_id: int) -> Ticket:
    ticket = db.get(Ticket, ticket_id)
    if ticket is None or ticket.flow != TICKET_AGENT_ADMIN or ticket.finding_id is None:
        raise HTTPException(status_code=404, detail="Обращение не найдено")
    finding = db.get(Finding, ticket.finding_id)
    if finding is None or finding.agent_id != user.id:
        raise HTTPException(status_code=404, detail="Обращение не найдено")
    return ticket


def _normalize_region(raw: str) -> str | None:
    value = (raw or "").strip()
    if not value:
        return None
    if value in REGION_BY_SLUG:
        return value
    if value in REGION_BY_NAME:
        return REGION_BY_NAME[value]["slug"]
    return None


def _parse_coord(raw: str, *, limit: float) -> float | None:
    value = (raw or "").strip().replace(",", ".")
    if not value:
        return None
    try:
        num = float(value)
    except ValueError:
        raise ValueError("не число") from None
    if not (-limit <= num <= limit):
        raise ValueError("вне диапазона")
    return num


def _finding_files(db: Session, finding: Finding, agent_ticket: Ticket | None) -> list[FindingFile]:
    """Оригиналы находки + файлы, привязанные к агентской ветке (включая копии админа)."""
    originals = (
        db.query(FindingFile)
        .filter(FindingFile.finding_id == finding.id, FindingFile.is_copy.is_(False))
        .order_by(FindingFile.id.asc())
        .all()
    )
    seen = {f.id for f in originals}
    out = list(originals)
    msg_ids = [m.id for m in (agent_ticket.messages if agent_ticket else [])]
    if msg_ids:
        branch = (
            db.query(FindingFile)
            .filter(FindingFile.message_id.in_(msg_ids))
            .order_by(FindingFile.id.asc())
            .all()
        )
        for f in branch:
            if f.id not in seen:
                seen.add(f.id)
                out.append(f)
    return out


def _file_limit(db: Session) -> int:
    return get_int_setting(db, "max_files_per_finding", 20)


def _originals_count(db: Session, finding: Finding) -> int:
    return (
        db.query(func.count(FindingFile.id))
        .filter(FindingFile.finding_id == finding.id, FindingFile.is_copy.is_(False))
        .scalar()
        or 0
    )


# ---------------------------------------------------------------------------
# Находки
# ---------------------------------------------------------------------------
@router.get("/agent/findings")
def findings_page(
    request: Request,
    user: User = Depends(require_agent),
    db: Session = Depends(get_db),
):
    rows = (
        db.query(Finding)
        .filter(Finding.agent_id == user.id)
        .order_by(Finding.server_time.desc(), Finding.id.desc())
        .all()
    )
    ids = [f.id for f in rows]
    counts: dict[int, int] = {}
    tickets: dict[int, Ticket] = {}
    if ids:
        for fid, cnt in (
            db.query(FindingFile.finding_id, func.count(FindingFile.id))
            .filter(FindingFile.finding_id.in_(ids), FindingFile.is_copy.is_(False))
            .group_by(FindingFile.finding_id)
            .all()
        ):
            counts[fid] = int(cnt)
        for t in (
            db.query(Ticket)
            .filter(Ticket.finding_id.in_(ids), Ticket.flow == TICKET_AGENT_ADMIN)
            .all()
        ):
            tickets[t.finding_id] = t
    items = [
        {
            "finding": f,
            "listing": f.listing,
            "files_count": counts.get(f.id, 0),
            "ticket": tickets.get(f.id),
        }
        for f in rows
    ]
    return render(request, "agent/findings.html", items=items)


def _finding_intro(listing: Listing, description: str, location_text: str,
                   discovered_at: datetime | None) -> str:
    """Первое сообщение в деле: текст агента, а если описание не заполнено — сводка по полям.

    Поле «Описание находки» необязательно (ТЗ стр. 09 требует только подтверждение
    достоверности); без текста администрация всё равно получает в деле осмысленную сводку.
    """
    if description:
        return description
    title = listing.public_title or listing.title
    parts = [f"Находка по объявлению {listing.public_id}" + (f" «{title}»" if title else "")]
    if location_text:
        parts.append(f"Место: {location_text}")
    if discovered_at:
        parts.append(f"Дата обнаружения: {discovered_at:%d.%m.%Y}")
    return ". ".join(parts) + "."


@router.get("/agent/findings/new")
def finding_new_page(
    request: Request,
    listing: str = "",
    user: User = Depends(require_agent),
    db: Session = Depends(get_db),
):
    selected = None
    if listing:
        selected = (
            db.query(Listing)
            .filter(Listing.public_id == listing, Listing.status == LISTING_PUBLISHED)
            .first()
        )
        if selected is None:
            add_flash(request, "error", "Объявление не найдено или не опубликовано.")
    published = (
        db.query(Listing)
        .filter(Listing.status == LISTING_PUBLISHED)
        .order_by(Listing.published_at.desc(), Listing.id.desc())
        .limit(100)
        .all()
    )
    return render(
        request,
        "agent/finding_new.html",
        listings=published,
        selected=selected,
        idempotency_key=new_token(16),
    )


@router.post("/agent/findings/new", dependencies=[Depends(csrf_protect)])
async def finding_create(
    request: Request,
    user: User = Depends(require_agent),
    db: Session = Depends(get_db),
):
    form = await request.form()
    listing_public_id = _text(form, "listing_public_id")
    description = _text(form, "description")
    location_text = _text(form, "location_text")
    discovered_raw = _text(form, "discovered_at")
    lat_raw = _text(form, "lat")
    lng_raw = _text(form, "lng")
    reliability = _flag(form, "reliability_confirmed")
    idempotency_key = _text(form, "idempotency_key")
    uploads = _uploads(form)

    def back(message: str) -> RedirectResponse:
        add_flash(request, "error", message)
        return RedirectResponse("/agent/findings/new", status_code=303)

    # Идемпотентность: повтор с тем же ключом возвращает существующую находку.
    if idempotency_key:
        existing = (
            db.query(Finding)
            .filter(Finding.agent_id == user.id, Finding.idempotency_key == idempotency_key)
            .first()
        )
        if existing is not None:
            add_flash(request, "info", "Находка с этим ключом уже создана.")
            return RedirectResponse(f"/agent/findings/{existing.public_id}", status_code=303)

    listing = (
        db.query(Listing)
        .filter(Listing.public_id == listing_public_id, Listing.status == LISTING_PUBLISHED)
        .first()
    )
    if listing is None:
        return back("Объявление не найдено или не опубликовано.")
    if not reliability:
        return back("Подтвердите, что информация о находке достоверна.")
    try:
        discovered_at = _parse_discovered_at(discovered_raw)
    except ValueError as exc:
        return back(str(exc))
    try:
        lat = _parse_coord(lat_raw, limit=90.0)
        lng = _parse_coord(lng_raw, limit=180.0)
    except ValueError:
        return back("Координаты указаны неверно.")

    limit = _file_limit(db)
    if len(uploads) > limit:
        return back(f"Достигнут лимит файлов на находку: {limit}.")
    if not idempotency_key:
        idempotency_key = new_token(16)[:80]

    finding = Finding(
        public_id=next_public_id(db, "finding"),
        listing_id=listing.id,
        agent_id=user.id,
        status=FINDING_RECEIVED,
        description=description,
        location_text=location_text or None,
        discovered_at=discovered_at,
        lat=lat,
        lng=lng,
        reliability_confirmed=True,
        server_time=now_utc(),
        idempotency_key=idempotency_key,
    )
    db.add(finding)
    db.flush()
    agent_ticket, _customer_ticket = ensure_tickets(db, finding)
    first_message = _finding_intro(listing, description, location_text, discovered_at)
    message = add_message(db, agent_ticket, user, first_message, kind="user")

    stored: list[dict] = []
    errors: list[str] = []
    for upload in uploads:
        data = await upload.read()
        try:
            info = validate_and_store(
                data, upload.filename, upload.content_type,
                subdir=f"findings/{finding.id}",
                images_only=False,
            )
        except FileValidationError as exc:
            errors.append(f"{upload.filename}: {exc}")
            continue
        stored.append(info)
    if errors:
        # Находка не должна остаться без валидных файлов: откатываем всё.
        listing_public_id = listing.public_id
        db.rollback()
        for info in stored:
            try:
                uploads_path(info["stored_path"]).unlink(missing_ok=True)
            except OSError:
                pass
        for err in errors:
            add_flash(request, "error", err)
        add_flash(
            request, "error",
            f"Находка по объявлению {listing_public_id} не создана: исправьте файлы и попробуйте снова.",
        )
        return RedirectResponse("/agent/findings/new", status_code=303)

    audit(
        db, user, "finding.create", "finding", finding.public_id,
        after={
            "listing": listing.public_id,
            "status": finding.status,
            "server_time": finding.server_time,
            "discovered_at": finding.discovered_at,
            "reliability_confirmed": True,
            "location_text": finding.location_text,
            "files": len(stored),
        },
        related_ids=[listing.public_id, f"TK-{agent_ticket.id}"],
        request=request,
    )
    for info in stored:
        file_row = FindingFile(
            finding_id=finding.id,
            message_id=message.id,
            uploaded_by_id=user.id,
            kind="photo",
            original_filename=info["original_filename"],
            stored_path=info["stored_path"],
            content_type=info["content_type"],
            size_bytes=info["size_bytes"],
            sha256=info["sha256"],
            version_group=f"m{message.id}",
            version=1,
            is_copy=False,
        )
        db.add(file_row)
        db.flush()
        audit(
            db, user, "finding.file_added", "finding", finding.public_id,
            after={"file_id": file_row.id, "original_filename": file_row.original_filename,
                   "kind": file_row.kind, "version": file_row.version},
            related_ids=[finding.public_id],
            request=request,
        )
    notify_admins(
        db, "findings", "Новая находка",
        f"Дело {finding.public_id}: {first_message[:200]}",
        link=f"/admin/cases/{finding.public_id}",
    )
    db.commit()
    add_flash(request, "success", f"Находка {finding.public_id} создана. Администрация проверит её.")
    return RedirectResponse(f"/agent/findings/{finding.public_id}", status_code=303)


@router.get("/agent/findings/{fd}")
def finding_detail_page(
    fd: str,
    request: Request,
    user: User = Depends(require_agent),
    db: Session = Depends(get_db),
):
    finding = _own_finding(db, user, fd)
    listing = finding.listing
    equipment = listing.equipment if listing else None
    agent_ticket = _agent_ticket(db, finding)
    files = _finding_files(db, finding, agent_ticket)
    originals = [f for f in files if not f.is_copy]
    branch_files = [f for f in files if f.is_copy]
    claim = db.query(RewardClaim).filter(RewardClaim.finding_id == finding.id).first()
    can_claim = (
        finding.status in (FINDING_CONFIRMED, FINDING_COMPLETED)
        and claim is None
        and finding.clarification_reason is None
    )
    limit = _file_limit(db)
    originals_count = _originals_count(db, finding)
    return render(
        request,
        "agent/finding_detail.html",
        finding=finding,
        listing=listing,
        equipment=equipment,
        region_label=region_name(equipment.region) if equipment else "",
        ticket=agent_ticket,
        files=files,
        originals=originals,
        branch_files=branch_files,
        claim=claim,
        can_claim=can_claim,
        file_limit=limit,
        originals_count=originals_count,
    )


@router.post("/agent/findings/{fd}/files", dependencies=[Depends(csrf_protect)])
async def finding_files_add(
    fd: str,
    request: Request,
    user: User = Depends(require_agent),
    db: Session = Depends(get_db),
):
    finding = _own_finding(db, user, fd)
    form = await request.form()
    uploads = _uploads(form)
    version_of_raw = _text(form, "version_of")

    def back(message: str) -> RedirectResponse:
        add_flash(request, "error", message)
        return RedirectResponse(f"/agent/findings/{finding.public_id}", status_code=303)

    if not uploads:
        return back("Выберите хотя бы один файл.")
    base: FindingFile | None = None
    if version_of_raw:
        try:
            base_id = int(version_of_raw)
        except ValueError:
            return back("Некорректная версия файла.")
        base = db.get(FindingFile, base_id)
        if base is None or base.finding_id != finding.id or base.is_copy:
            return back("Файл для новой версии не найден в этой находке.")

    limit = _file_limit(db)
    if _originals_count(db, finding) + len(uploads) > limit:
        return back(f"Достигнут лимит файлов на находку: {limit}.")

    stored: list[dict] = []
    errors: list[str] = []
    for upload in uploads:
        data = await upload.read()
        try:
            info = validate_and_store(
                data, upload.filename, upload.content_type,
                subdir=f"findings/{finding.id}",
                images_only=False,
            )
        except FileValidationError as exc:
            errors.append(f"{upload.filename}: {exc}")
            continue
        stored.append(info)
    if errors:
        for info in stored:
            try:
                uploads_path(info["stored_path"]).unlink(missing_ok=True)
            except OSError:
                pass
        for err in errors:
            add_flash(request, "error", err)
        add_flash(request, "error", "Файлы не добавлены.")
        return RedirectResponse(f"/agent/findings/{finding.public_id}", status_code=303)

    for info in stored:
        if base is not None:
            group, version = next_version_info(db, finding.id, base)
            kind = base.kind or "photo"
        else:
            group, version = f"n{uuid4().hex[:12]}", 1
            kind = "photo"
        file_row = FindingFile(
            finding_id=finding.id,
            message_id=None,
            uploaded_by_id=user.id,
            kind=kind,
            original_filename=info["original_filename"],
            stored_path=info["stored_path"],
            content_type=info["content_type"],
            size_bytes=info["size_bytes"],
            sha256=info["sha256"],
            version_group=group,
            version=version,
            is_copy=False,
        )
        db.add(file_row)
        db.flush()
        audit(
            db, user, "finding.file_added", "finding", finding.public_id,
            after={"file_id": file_row.id, "original_filename": file_row.original_filename,
                   "version_group": file_row.version_group, "version": file_row.version,
                   "version_of": base.id if base is not None else None},
            related_ids=[finding.public_id],
            request=request,
        )
    db.commit()
    add_flash(request, "success", f"Добавлено файлов: {len(stored)}.")
    return RedirectResponse(f"/agent/findings/{finding.public_id}", status_code=303)


@router.post("/agent/findings/{fd}/claim", dependencies=[Depends(csrf_protect)])
async def finding_claim(
    fd: str,
    request: Request,
    user: User = Depends(require_agent),
    db: Session = Depends(get_db),
):
    finding = _own_finding(db, user, fd)
    form = await request.form()

    def back(message: str) -> RedirectResponse:
        add_flash(request, "error", message)
        return RedirectResponse(f"/agent/findings/{finding.public_id}", status_code=303)

    if not _flag(form, "confirm_terms"):
        return back("Подтвердите условия вознаграждения, чтобы подать заявку.")
    if finding.status not in (FINDING_CONFIRMED, FINDING_COMPLETED):
        return back("Заявить вознаграждение можно только по подтверждённой или завершённой находке.")
    if db.query(RewardClaim).filter(RewardClaim.finding_id == finding.id).first() is not None:
        return back("Заявка на вознаграждение по этой находке уже создана.")

    listing = finding.listing
    claimed_at = now_utc()
    claim = RewardClaim(
        public_id=next_public_id(db, "reward"),
        finding_id=finding.id,
        listing_id=finding.listing_id,
        organization_id=listing.organization_id if listing else None,
        agent_id=user.id,
        created_by_id=user.id,
        status="claimed",
        conditions_confirmed_at=claimed_at,
        amount_rub=None,
    )
    finding.conditions_confirmed_at = claimed_at
    db.add(claim)
    db.flush()
    audit(
        db, user, "reward.claim", "reward", claim.public_id,
        after={
            "finding": finding.public_id,
            "listing": listing.public_id if listing else None,
            "organization": listing.organization.public_id if listing and listing.organization else None,
            "status": claim.status,
            "conditions_confirmed_at": claimed_at,
        },
        related_ids=[finding.public_id, listing.public_id if listing and listing.organization else ""],
        request=request,
    )
    notify_admins(
        db, "rewards", "Новая заявка на вознаграждение",
        f"Дело {finding.public_id}: заявка {claim.public_id}",
        link=f"/admin/rewards/{claim.public_id}",
    )
    if listing is not None:
        notify_org(
            db, listing.organization_id, "reward",
            "Заявка на вознаграждение",
            f"По находке {finding.public_id} агент заявил вознаграждение ({claim.public_id}).",
            link=f"/rewards/{claim.public_id}",
            roles=("owner", "manager"),
        )
    db.commit()
    add_flash(request, "success", f"Заявка {claim.public_id} создана и передана администрации.")
    return RedirectResponse("/rewards", status_code=303)


# ---------------------------------------------------------------------------
# Обращения (ветка agent_admin)
# ---------------------------------------------------------------------------
@router.get("/agent/tickets")
def tickets_page(
    request: Request,
    user: User = Depends(require_agent),
    db: Session = Depends(get_db),
):
    rows = (
        db.query(Ticket)
        .join(Finding, Ticket.finding_id == Finding.id)
        .filter(Ticket.flow == TICKET_AGENT_ADMIN, Finding.agent_id == user.id)
        .order_by(Ticket.id.desc())
        .all()
    )
    items = []
    for ticket in rows:
        finding = ticket.finding or (db.get(Finding, ticket.finding_id) if ticket.finding_id else None)
        items.append({
            "ticket": ticket,
            "finding": finding,
            "listing": finding.listing if finding is not None else None,
            "messages_count": len(ticket.messages or []),
        })
    return render(request, "agent/tickets.html", items=items)


@router.get("/agent/tickets/{ticket_id}")
def ticket_detail_page(
    ticket_id: int,
    request: Request,
    user: User = Depends(require_agent),
    db: Session = Depends(get_db),
):
    ticket = _own_ticket(db, user, ticket_id)
    finding = db.get(Finding, ticket.finding_id) if ticket.finding_id else None
    listing = finding.listing if finding is not None else None
    messages = list(ticket.messages or [])
    msg_ids = [m.id for m in messages]
    files: list[FindingFile] = []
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
    view = []
    for m in messages:
        if m.kind == "admin":
            author = "Администрация"
        else:
            u = db.get(User, m.author_id) if m.author_id is not None else None
            author = u.name if u is not None else "Агент"
        view.append({
            "msg": m,
            "author": author,
            "is_mine": m.author_id is not None and m.author_id == user.id,
            "is_admin": m.kind == "admin",
            "attachments": by_message.get(m.id, []),
        })
    return render(
        request,
        "agent/ticket_detail.html",
        ticket=ticket,
        finding=finding,
        listing=listing,
        messages=view,
    )


@router.post("/agent/tickets/{ticket_id}/messages", dependencies=[Depends(csrf_protect)])
async def ticket_message_create(
    ticket_id: int,
    request: Request,
    user: User = Depends(require_agent),
    db: Session = Depends(get_db),
):
    ticket = _own_ticket(db, user, ticket_id)
    finding = db.get(Finding, ticket.finding_id)
    if finding is None:
        raise HTTPException(status_code=404, detail="Обращение не найдено")
    form = await request.form()
    body = _text(form, "body")
    uploads = _uploads(form)
    stored: list[dict] = []
    errors: list[str] = []
    for upload in uploads:
        data = await upload.read()
        try:
            info = validate_and_store(
                data, upload.filename, upload.content_type,
                subdir=f"findings/{finding.id}",
                images_only=False,
            )
        except FileValidationError as exc:
            errors.append(f"{upload.filename}: {exc}")
            continue
        stored.append(info)
    if not body and not stored:
        for err in errors:
            add_flash(request, "error", err)
        add_flash(request, "error", "Введите текст сообщения или приложите файл.")
        return RedirectResponse(f"/agent/tickets/{ticket.id}", status_code=303)

    message = add_message(db, ticket, user, body or "Вложение", kind="user")
    for info in stored:
        db.add(FindingFile(
            finding_id=ticket.finding_id,
            message_id=message.id,
            uploaded_by_id=user.id,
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
        db, user, "message.create", "ticket", f"TK-{ticket.id}",
        after={"message_id": message.id, "attachments": len(stored)},
        related_ids=[finding.public_id, finding.listing_id],
        request=request,
    )
    notify_admins(
        db, "tickets", "Новое сообщение от агента",
        f"Дело {finding.public_id}: {body[:200]}" if body else f"Дело {finding.public_id}: вложение",
        link=f"/admin/cases/{finding.public_id}",
    )
    db.commit()
    for err in errors:
        add_flash(request, "error", err)
    add_flash(request, "success", "Сообщение отправлено.")
    return RedirectResponse(f"/agent/tickets/{ticket.id}", status_code=303)


# ---------------------------------------------------------------------------
# Подписка и уведомления
# ---------------------------------------------------------------------------
@router.get("/agent/subscriptions")
def subscriptions_page(
    request: Request,
    user: User = Depends(require_agent),
    db: Session = Depends(get_db),
):
    sub = db.query(Subscription).filter(Subscription.user_id == user.id).first()
    notifications = (
        db.query(Notification)
        .filter(Notification.user_id == user.id)
        .order_by(Notification.created_at.desc(), Notification.id.desc())
        .limit(50)
        .all()
    )
    unread = sum(1 for n in notifications if not n.is_read)
    base_url = get_config().public_base_url.rstrip("/")
    demo_confirm_url = None
    demo_unsubscribe_url = None
    if sub is not None:
        if not sub.is_confirmed and not sub.unsubscribed_at:
            demo_confirm_url = f"{base_url}/subscriptions/confirm/{sub.confirm_token}"
        if not sub.unsubscribed_at:
            demo_unsubscribe_url = f"{base_url}/unsubscribe/{sub.unsubscribe_token}"
    return render(
        request,
        "agent/subscriptions.html",
        sub=sub,
        notifications=notifications,
        unread=unread,
        frequencies=FREQUENCIES,
        sub_regions=list(sub.regions or []) if sub else [],
        demo_mode=get_config().demo_mode,
        demo_confirm_url=demo_confirm_url,
        demo_unsubscribe_url=demo_unsubscribe_url,
    )


@router.post("/agent/subscriptions", dependencies=[Depends(csrf_protect)])
async def subscriptions_save(
    request: Request,
    user: User = Depends(require_agent),
    db: Session = Depends(get_db),
):
    form = await request.form()
    email = _text(form, "email")
    frequency = _text(form, "frequency") or "daily"
    consent = _flag(form, "consent_confirmed")
    raw_regions = []
    for item in form.getlist("regions"):
        if isinstance(item, UploadFile):
            continue
        value = str(item).strip()
        if value:
            raw_regions.append(value)
    regions: list[str] = []
    for value in raw_regions:
        slug = _normalize_region(value)
        if slug is None:
            add_flash(request, "error", "Выберите регионы из списка.")
            return RedirectResponse("/agent/subscriptions", status_code=303)
        if slug not in regions:
            regions.append(slug)
    if not email or not EMAIL_RX.match(email):
        add_flash(request, "error", "Укажите корректный email для рассылки.")
        return RedirectResponse("/agent/subscriptions", status_code=303)
    if frequency not in FREQUENCY_VALUES:
        add_flash(request, "error", "Выберите частоту рассылки.")
        return RedirectResponse("/agent/subscriptions", status_code=303)
    if not consent:
        add_flash(request, "error", "Подтвердите согласие на получение рассылки.")
        return RedirectResponse("/agent/subscriptions", status_code=303)

    sub = db.query(Subscription).filter(Subscription.user_id == user.id).first()
    if sub is None:
        sub = Subscription(
            user_id=user.id,
            email=email,
            regions=regions,
            frequency=frequency,
            consent_confirmed=True,
            is_confirmed=False,
            confirm_token=new_token(32),
            unsubscribe_token=new_token(32),
        )
        db.add(sub)
    else:
        sub.email = email
        sub.regions = regions
        sub.frequency = frequency
        sub.consent_confirmed = True
        sub.is_confirmed = False
        sub.confirm_token = new_token(32)
        sub.unsubscribe_token = new_token(32)
        sub.confirmed_at = None
        sub.unsubscribed_at = None
    db.flush()
    base_url = get_config().public_base_url.rstrip("/")
    confirm_url = f"{base_url}/subscriptions/confirm/{sub.confirm_token}"
    unsubscribe_url = f"{base_url}/unsubscribe/{sub.unsubscribe_token}"
    body = (
        "Здравствуйте!\n\n"
        "Вы запросили подписку на рассылку новых объявлений БПЛ.\n"
        f"Подтвердите подписку, перейдя по ссылке: {confirm_url}\n\n"
        f"Отписаться от рассылки: {unsubscribe_url}\n\n"
        "Если вы не запрашивали подписку, просто проигнорируйте это письмо."
    )
    send_email(
        db, email, "Подтвердите подписку на рассылку БПЛ", body,
        template="subscription_confirm", user_id=user.id,
    )
    audit(
        db, user, "subscription.request", "subscription", f"SB-{sub.id}",
        after={"email": email, "regions": regions, "frequency": frequency,
               "consent_confirmed": True, "is_confirmed": False},
        related_ids=[user.public_id],
        request=request,
    )
    db.commit()
    add_flash(
        request, "success",
        "Проверьте почту: мы отправили письмо со ссылкой для подтверждения подписки.",
    )
    return RedirectResponse("/agent/subscriptions", status_code=303)


@router.post("/agent/notifications/read-all", dependencies=[Depends(csrf_protect)])
def notifications_read_all(
    request: Request,
    user: User = Depends(require_agent),
    db: Session = Depends(get_db),
):
    db.query(Notification).filter(
        Notification.user_id == user.id,
        Notification.is_read.is_(False),
    ).update({Notification.is_read: True}, synchronize_session=False)
    db.commit()
    add_flash(request, "success", "Все уведомления отмечены прочитанными.")
    return RedirectResponse("/agent/subscriptions", status_code=303)


@router.post("/agent/notifications/{notif_id}/read", dependencies=[Depends(csrf_protect)])
def notification_read(
    notif_id: int,
    request: Request,
    user: User = Depends(require_agent),
    db: Session = Depends(get_db),
):
    notif = db.get(Notification, notif_id)
    if notif is None or notif.user_id != user.id:
        raise HTTPException(status_code=404, detail="Уведомление не найдено")
    if not notif.is_read:
        notif.is_read = True
        db.commit()
    return RedirectResponse("/agent/subscriptions", status_code=303)


# ---------------------------------------------------------------------------
# Профиль
# ---------------------------------------------------------------------------
@router.get("/agent/profile")
def profile_page(
    request: Request,
    user: User = Depends(require_agent),
    db: Session = Depends(get_db),
):
    profile = db.get(User, user.id)
    subscription = db.query(Subscription).filter(Subscription.user_id == user.id).first()
    selected_regions = [
        region_name(slug) for slug in ((subscription.regions or []) if subscription else [])
    ]
    events = (
        db.query(AuditEvent)
        .filter(or_(
            AuditEvent.actor_id == user.id,
            and_(AuditEvent.object_type == "user",
                 AuditEvent.object_public_id == profile.public_id),
        ))
        .order_by(AuditEvent.id.desc())
        .limit(15)
        .all()
    )
    history = [
        {
            "at": e.at,
            "action": e.action,
            "label": PROFILE_HISTORY_LABELS.get(e.action, e.action),
        }
        for e in events
    ]
    demo_mode = get_config().demo_mode
    demo_email_confirm_url = None
    if demo_mode and profile.email and not profile.email_verified_at:
        demo_email_confirm_url = _profile_email_confirm_url(profile)
    return render(
        request, "agent/profile.html",
        profile=profile,
        subscription=subscription,
        selected_regions=selected_regions,
        history=history,
        frequencies=FREQUENCIES,
        demo_mode=demo_mode,
        demo_email_confirm_url=demo_email_confirm_url,
    )


@router.post("/agent/profile", dependencies=[Depends(csrf_protect)])
async def profile_update(
    request: Request,
    user: User = Depends(require_agent),
    db: Session = Depends(get_db),
):
    profile = db.get(User, user.id)
    form = await request.form()
    name = _text(form, "name")[:160]
    email = _text(form, "email")[:255]
    contact_info = _text(form, "contact_info")
    region_raw = _text(form, "home_region")[:120]

    def back(message: str) -> RedirectResponse:
        add_flash(request, "error", message)
        return RedirectResponse("/agent/profile", status_code=303)

    if not name:
        return back("Укажите имя.")
    if email and not EMAIL_RX.match(email):
        return back("Укажите корректный email.")
    region = _normalize_region(region_raw)
    if region_raw and region is None:
        return back("Выберите регион из списка.")

    old_email = profile.email
    email_changed = (email or None) != (old_email or None)
    before = {
        "name": profile.name,
        "email": profile.email,
        "contact_info": profile.contact_info,
        "home_region": profile.home_region,
    }
    profile.name = name
    profile.email = email or None
    if email_changed:
        # Новый email требует подтверждения по ссылке из письма.
        profile.email_verified_at = None
    profile.contact_info = contact_info or None
    profile.home_region = region
    after = {
        "name": profile.name,
        "email": profile.email,
        "contact_info": profile.contact_info,
        "home_region": profile.home_region,
        "email_verified_at": profile.email_verified_at.isoformat() if profile.email_verified_at else None,
    }
    audit(
        db, profile, "profile.update", "user", profile.public_id,
        before=before, after=after, related_ids=[profile.public_id], request=request,
    )
    db.flush()
    if email_changed and profile.email:
        _send_profile_email_confirmation(db, profile, request)
    db.commit()
    if email_changed and profile.email:
        add_flash(
            request, "success",
            "Профиль сохранён. Мы отправили письмо для подтверждения нового email.",
        )
    else:
        add_flash(request, "success", "Профиль сохранён.")
    return RedirectResponse("/agent/profile", status_code=303)


@router.post("/agent/profile/email/confirm", dependencies=[Depends(csrf_protect)])
def profile_email_confirm_send(
    request: Request,
    user: User = Depends(require_agent),
    db: Session = Depends(get_db),
):
    profile = db.get(User, user.id)
    if not profile.email:
        add_flash(request, "error", "Сначала укажите email в профиле.")
        return RedirectResponse("/agent/profile", status_code=303)
    _send_profile_email_confirmation(db, profile, request)
    db.commit()
    add_flash(request, "success", f"Письмо для подтверждения отправлено на {profile.email}.")
    return RedirectResponse("/agent/profile", status_code=303)


@router.get("/agent/email/confirm/{token}")
def profile_email_confirm(
    token: str,
    request: Request,
    db: Session = Depends(get_db),
):
    value = unsign_value(token, "agent-email-confirm", max_age=7 * 24 * 3600)
    if not value or "|" not in value:
        add_flash(request, "error", "Ссылка подтверждения email недействительна или истекла.")
        return RedirectResponse("/agent/profile", status_code=303)
    public_id, email = value.split("|", 1)
    profile = (
        db.query(User)
        .filter(User.public_id == public_id, User.role == "agent")
        .first()
    )
    if profile is None or not profile.email or profile.email.lower() != email.lower():
        add_flash(
            request, "error",
            "Ссылка устарела: email в профиле уже другой. Запросите новое письмо.",
        )
        return RedirectResponse("/agent/profile", status_code=303)
    if profile.email_verified_at is None:
        profile.email_verified_at = now_utc()
        audit(
            db, profile, "profile.email_confirmed", "user", profile.public_id,
            after={"email": profile.email}, related_ids=[profile.public_id], request=request,
        )
        db.commit()
        add_flash(request, "success", "Email подтверждён.")
    else:
        add_flash(request, "info", "Email уже подтверждён.")
    return RedirectResponse("/agent/profile", status_code=303)
