"""Админ-ядро B: дела по находкам, ветки обращений, передача материалов, модерация.

Ключевые инварианты:
  * чувствительные данные (контакты/координаты/личность) отдаются ТОЛЬКО по активному
    гранту (или суперадмину) и каждый такой доступ пишется в аудит `sensitive.access`;
  * при передаче агент→заказчик и возврате заказчик→агент текст ВСЕГДА проходит
    mask_text, а файлы копируются через make_transmitted_copy (EXIF-очистка, is_copy=True);
  * исходные сообщения и файлы не изменяются (кроме флага approved_for_transfer у сообщения).
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import String, cast, or_
from sqlalchemy.orm import Session, aliased

from app.auth import active_grant, csrf_protect, require_admin_any
from app.constants import (
    FINDING_STATUS_LABELS,
    FINDING_STATUSES,
    GRANT_SCOPE_LABELS,
    GRANT_SCOPES,
    ORG_VERIFY_LABELS,
    TICKET_AGENT_ADMIN,
    TICKET_CUSTOMER_ADMIN,
    TICKET_FLOW_LABELS,
)
from app.db import get_db
from app.models import (
    AuditEvent,
    Finding,
    FindingFile,
    Listing,
    Message,
    MessageRedaction,
    Organization,
    OrganizationMember,
    RewardClaim,
    Ticket,
    User,
)
from app.security import add_flash
from app.services.audit import audit
from app.services.files import (
    FileValidationError,
    extract_file_metadata,
    make_transmitted_copy,
    uploads_path,
    validate_and_store,
)
from app.services.notifications import notify, notify_org
from app.services.redaction import mask_report, mask_text
from app.services.settings import get_setting
from app.services.tickets import add_message, ensure_tickets, ticket_for
from app.statuses import TransitionError, transition
from app.templating import render
from app.timeutil import now_utc

router = APIRouter()

# Доступ к делам: любой из прав админ-ядра B.
CASES_ANY = require_admin_any("findings", "tickets", "materials", "rewards")
# Очередь модерации материалов.
MATERIALS_ANY = require_admin_any("materials", "tickets", "findings")

# Разрешённые админу переходы статуса находки (по матрице app/statuses.py).
ADMIN_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "received": ("on_review",),
    "on_review": ("clarification_requested", "transferred", "rejected"),
    # Возврат из «Запрошено уточнение»: агент дал пояснения — админ продолжает проверку
    # и снова может передавать материалы заказчику.
    "clarification_requested": ("on_review",),
    "confirmed": ("completed",),
    "disputed": ("on_review",),
}
# Переходы, для которых причина обязательна (подсказка форме; проверяет matrix).
REASON_REQUIRED = {("on_review", "clarification_requested"), ("on_review", "rejected"),
                   ("disputed", "on_review")}

ROLE_LABELS = {
    "agent": "Агент",
    "customer": "Заказчик",
    "admin": "Администратор",
    "superadmin": "Суперадминистратор",
}


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------
def _finding_or_404(db: Session, fd_id: str) -> Finding:
    finding = db.query(Finding).filter(Finding.public_id == fd_id).first()
    if finding is None:
        raise HTTPException(status_code=404, detail="Дело не найдено")
    return finding


def _template_text(db: Session, key: str, default: str) -> str:
    templates = get_setting(db, "notification_templates")
    if isinstance(templates, dict) and templates.get(key):
        return str(templates[key])
    return default


def _parse_int_ids(form: Any, key: str) -> list[int]:
    raw = form.getlist(key) if hasattr(form, "getlist") else []
    out: list[int] = []
    for value in raw:
        for part in str(value).split(","):
            part = part.strip()
            if part.isdigit() and int(part) not in out:
                out.append(int(part))
    return out


def _card_url(finding: Finding) -> str:
    return f"/admin/cases/{finding.public_id}"


def _redirect_card(finding: Finding) -> RedirectResponse:
    return RedirectResponse(_card_url(finding), status_code=303)


def _author_label(db: Session, author_id: int | None) -> tuple[str, str | None]:
    """(подпись роли, публичный ID) без имён/контактов — они только через reveal."""
    if author_id is None:
        return "Система", None
    author = db.get(User, author_id)
    if author is None:
        return "Система", None
    return ROLE_LABELS.get(author.role, author.role), author.public_id


def _message_dicts(db: Session, ticket: Ticket) -> list[dict]:
    messages = (
        db.query(Message)
        .filter(Message.ticket_id == ticket.id)
        .order_by(Message.id.asc())
        .all()
    )
    out: list[dict] = []
    for m in messages:
        label, public_id = _author_label(db, m.author_id)
        files = (
            db.query(FindingFile)
            .filter(FindingFile.message_id == m.id)
            .order_by(FindingFile.id.asc())
            .all()
        )
        out.append({
            "id": m.id,
            "body": m.body,
            "kind": m.kind,
            "is_copy": m.is_copy,
            "approved_for_transfer": m.approved_for_transfer,
            "source_message_id": m.source_message_id,
            "author_label": label,
            "author_public_id": public_id,
            "created_at": m.created_at,
            "files": [
                {
                    "id": f.id,
                    "name": f.original_filename,
                    "is_copy": f.is_copy,
                    "kind": f.kind,
                    "processing": f.processing,
                    "metadata": _file_metadata(f),
                }
                for f in files
            ],
        })
    return out


def _file_metadata(f: FindingFile) -> list[dict]:
    """Метаданные исходника для карточки дела/очереди (EXIF, PDF, DOCX)."""
    try:
        path = uploads_path(f.stored_path)
        if not path.exists():
            return []
        return extract_file_metadata(path.read_bytes(), f.original_filename, f.content_type)
    except Exception:
        return []


def _file_dicts(db: Session, files: list[FindingFile]) -> list[dict]:
    out: list[dict] = []
    for f in files:
        uploader = db.get(User, f.uploaded_by_id)
        out.append({
            "id": f.id,
            "name": f.original_filename,
            "kind": f.kind,
            "content_type": f.content_type,
            "size_bytes": f.size_bytes,
            "is_copy": f.is_copy,
            "processing": f.processing,
            "metadata": _file_metadata(f),
            "uploaded_by": uploader.public_id if uploader else "—",
            "uploaded_by_role": uploader.role if uploader else "",
            "uploaded_by_id": f.uploaded_by_id,
            "message_id": f.message_id,
            "created_at": f.created_at,
        })
    return out


def _org_member_ids(db: Session, org_id: int) -> set[int]:
    rows = db.query(OrganizationMember.user_id).filter(OrganizationMember.organization_id == org_id).all()
    return {int(r[0]) for r in rows}


def _reveal_payload(db: Session, finding: Finding, scope: str) -> list[dict] | None:
    """Собрать чувствительные данные строго по scope; НЕ вызывать без проверки гранта."""
    agent = finding.agent
    listing = finding.listing
    org = listing.organization if listing else None
    owner = None
    if org is not None:
        m = (
            db.query(OrganizationMember)
            .filter(OrganizationMember.organization_id == org.id, OrganizationMember.role == "owner")
            .order_by(OrganizationMember.id.asc())
            .first()
        )
        if m is not None:
            owner = db.get(User, m.user_id)
    if scope == "contacts":
        rows = [
            ("Телефон агента", agent.phone if agent else None),
            ("Email агента", agent.email if agent else None),
            ("Контактная информация агента", agent.contact_info if agent else None),
            ("Контактное лицо организации", org.contact_person if org else None),
            ("Телефон организации", org.contact_phone if org else None),
            ("Email организации", org.contact_email if org else None),
        ]
    elif scope == "coords":
        rows = [
            ("Широта", finding.lat),
            ("Долгота", finding.lng),
        ]
    elif scope == "identity":
        rows = [
            ("ФИО агента", agent.name if agent else None),
            ("Email агента", agent.email if agent else None),
            ("ФИО заказчика (владелец)", owner.name if owner else None),
            ("Email заказчика (владелец)", owner.email if owner else None),
        ]
    else:
        return None
    return [{"label": label, "value": value if value not in (None, "") else "—"} for label, value in rows]


# ---------------------------------------------------------------------------
# GET /admin/cases — список дел
# ---------------------------------------------------------------------------
@router.get("/admin/cases")
def cases_list(request: Request, db: Session = Depends(get_db), user: User = Depends(CASES_ANY)):
    status = (request.query_params.get("status") or "").strip()
    q = (request.query_params.get("q") or "").strip()
    if status and status not in FINDING_STATUSES:
        status = ""
    AgentU = aliased(User)
    ListingA = aliased(Listing)
    OrgA = aliased(Organization)
    query = (
        db.query(Finding)
        .join(ListingA, ListingA.id == Finding.listing_id)
        .join(OrgA, OrgA.id == ListingA.organization_id)
        .join(AgentU, AgentU.id == Finding.agent_id)
    )
    if status:
        query = query.filter(Finding.status == status)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(
            Finding.public_id.ilike(like),
            Finding.description.ilike(like),
            Finding.location_text.ilike(like),
            ListingA.public_id.ilike(like),
            ListingA.title.ilike(like),
            OrgA.public_id.ilike(like),
            OrgA.name.ilike(like),
            AgentU.public_id.ilike(like),
        ))
    findings = query.order_by(Finding.created_at.desc(), Finding.id.desc()).limit(300).all()
    items: list[dict] = []
    for f in findings:
        listing = f.listing
        org = listing.organization if listing else None
        assigned = db.get(User, f.assigned_admin_id) if f.assigned_admin_id else None
        items.append({
            "fd": f.public_id,
            "pl": listing.public_id if listing else "—",
            "status": f.status,
            "status_label": FINDING_STATUS_LABELS.get(f.status, f.status),
            "agent": f.agent.public_id if f.agent else "—",
            "org": org.public_id if org else "—",
            "org_name": org.name if org else "",
            "created_at": f.created_at,
            "assigned": assigned.public_id if assigned else "не назначен",
            "description": (f.description or "")[:140],
        })
    return render(request, "admin/cases.html", cases=items, status=status, q=q)


# ---------------------------------------------------------------------------
# GET /admin/cases/{FD} — карточка дела
# ---------------------------------------------------------------------------
@router.get("/admin/cases/{fd_id}")
def case_card(fd_id: str, request: Request, db: Session = Depends(get_db), user: User = Depends(CASES_ANY)):
    finding = _finding_or_404(db, fd_id)
    agent_ticket, customer_ticket = ensure_tickets(db, finding)
    db.commit()

    listing = finding.listing
    org = listing.organization if listing else None
    equipment = listing.equipment if listing else None
    agent = finding.agent
    assigned = db.get(User, finding.assigned_admin_id) if finding.assigned_admin_id else None

    # --- чувствительные данные: только по гранту (суперадмин — всегда), с аудитом ---
    reveal = (request.query_params.get("reveal") or "").strip()
    revealed: dict | None = None
    if reveal:
        if reveal not in GRANT_SCOPES:
            add_flash(request, "error", "Неизвестный тип чувствительных данных.")
        else:
            grant = None if user.role == "superadmin" else active_grant(db, user.id, reveal)
            if user.role != "superadmin" and grant is None:
                add_flash(request, "error",
                          "Нет действующего гранта доступа к чувствительным данным. Запрос отклонён.")
            else:
                reason = "superadmin" if user.role == "superadmin" else (grant.reason if grant else "")
                audit(
                    db, user, "sensitive.access", "finding", finding.public_id,
                    related_ids=[finding.id],
                    request=request, reason=reason,
                    legal_basis=get_setting(db, "legal_basis"),
                )
                db.commit()
                revealed = {
                    "scope": reveal,
                    "label": GRANT_SCOPE_LABELS.get(reveal, reveal),
                    "reason": reason,
                    "rows": _reveal_payload(db, finding, reveal) or [],
                }

    # --- безопасная проекция находки: без lat/lng, контактов и личностей ---
    case = {
        "fd": finding.public_id,
        "pl": listing.public_id if listing else "—",
        "eq_public_id": equipment.public_id if equipment else "—",
        "title": (listing.public_title or listing.title) if listing else "—",
        "org_public_id": org.public_id if org else "—",
        "org_name": org.name if org else "—",
        "org_verify": ORG_VERIFY_LABELS.get(org.verification_status, org.verification_status) if org else "—",
        "agent_public_id": agent.public_id if agent else "—",
        "status": finding.status,
        "status_label": FINDING_STATUS_LABELS.get(finding.status, finding.status),
        "description": finding.description,
        "location_text": finding.location_text,
        "reliability_confirmed": finding.reliability_confirmed,
        "server_time": finding.server_time,
        "discovered_at": finding.discovered_at,
        "created_at": finding.created_at,
        "assigned_public_id": assigned.public_id if assigned else "не назначен",
        "reason": finding.reason,
        "clarification_reason": finding.clarification_reason,
        "transferred_at": finding.transferred_at,
        "confirmed_at": finding.confirmed_at,
        "disputed_at": finding.disputed_at,
        "completed_at": finding.completed_at,
        "closed_at": finding.closed_at,
    }

    agent_messages = _message_dicts(db, agent_ticket)
    customer_messages = _message_dicts(db, customer_ticket)

    all_files = (
        db.query(FindingFile)
        .filter(FindingFile.finding_id == finding.id)
        .order_by(FindingFile.id.asc())
        .all()
    )
    originals = _file_dicts(db, [f for f in all_files if not f.is_copy])
    # Оригиналы агента этого дела (кандидаты на передачу).
    agent_originals = [
        f for f in originals
        if f["is_copy"] is False and f["uploaded_by_id"] == finding.agent_id
    ]
    # Оригиналы заказчика (кандидаты на возврат агенту).
    member_ids = _org_member_ids(db, listing.organization_id) if listing else set()
    customer_originals = [
        f for f in originals
        if f["uploaded_by_id"] in member_ids or (f["message_id"] in {m["id"] for m in customer_messages})
    ]

    claim_row = db.query(RewardClaim).filter(RewardClaim.finding_id == finding.id).first()
    claim = None
    if claim_row is not None:
        claim = {
            "public_id": claim_row.public_id,
            "status": claim_row.status,
            "amount_rub": claim_row.amount_rub,
            "created_at": claim_row.created_at,
        }

    admins = (
        db.query(User)
        .filter(User.role.in_(("admin", "superadmin")), User.is_blocked.is_(False))
        .order_by(User.id.asc())
        .all()
    )
    admin_options = [
        {"id": a.id, "public_id": a.public_id, "role_label": ROLE_LABELS.get(a.role, a.role)}
        for a in admins
    ]

    transitions = []
    for to_status in ADMIN_TRANSITIONS.get(finding.status, ()):
        label = FINDING_STATUS_LABELS.get(to_status, to_status)
        if finding.status == "clarification_requested" and to_status == "on_review":
            label = "Вернуть на проверку"
        transitions.append({
            "value": to_status,
            "label": label,
            "needs_reason": (finding.status, to_status) in REASON_REQUIRED,
        })

    # Журнал передачи материалов: исходный (до маскирования) и очищенный (переданный) тексты.
    msg_ids = [m["id"] for m in agent_messages] + [m["id"] for m in customer_messages]
    transfer_history: list[dict] = []
    if msg_ids:
        redactions = (
            db.query(MessageRedaction)
            .filter(or_(MessageRedaction.source_message_id.in_(msg_ids),
                        MessageRedaction.target_message_id.in_(msg_ids)))
            .order_by(MessageRedaction.id.asc())
            .all()
        )
        for r in redactions:
            label, public_id = _author_label(db, r.edited_by_id)
            transfer_history.append({
                "id": r.id,
                "created_at": r.created_at,
                "original_body": r.original_body,
                "masked_body": r.masked_body,
                "reason": r.reason or "",
                "source_message_id": r.source_message_id,
                "target_message_id": r.target_message_id,
                "edited_by": public_id or "—",
                "edited_by_label": label,
            })

    # История аудита по делу — только тем, у кого есть право audit (или суперадмин).
    audit_history: list[dict] = []
    admin_perms = getattr(request.state, "admin_perms", set()) or set()
    if user.role == "superadmin" or "audit" in admin_perms:
        events = (
            db.query(AuditEvent)
            .filter(or_(
                AuditEvent.object_public_id == finding.public_id,
                cast(AuditEvent.related_ids, String).like(f'%"{finding.public_id}"%'),
            ))
            .order_by(AuditEvent.id.desc())
            .limit(30)
            .all()
        )
        audit_history = [
            {
                "at": e.at,
                "action": e.action,
                "actor": e.actor_public_id or "система",
                "reason": e.reason,
                "before": e.before,
                "after": e.after,
            }
            for e in events
        ]

    return render(
        request,
        "admin/case.html",
        case=case,
        revealed=revealed,
        agent_messages=agent_messages,
        customer_messages=customer_messages,
        agent_ticket_id=agent_ticket.id,
        customer_ticket_id=customer_ticket.id,
        originals=originals,
        agent_originals=agent_originals,
        customer_originals=customer_originals,
        claim=claim,
        admin_options=admin_options,
        transitions=transitions,
        transfer_history=transfer_history,
        audit_history=audit_history,
        now=now_utc(),
    )


# ---------------------------------------------------------------------------
# POST /admin/cases/{FD}/assign — назначить ответственного
# ---------------------------------------------------------------------------
@router.post("/admin/cases/{fd_id}/assign", dependencies=[Depends(csrf_protect)])
async def case_assign(fd_id: str, request: Request, db: Session = Depends(get_db),
                      user: User = Depends(CASES_ANY)):
    finding = _finding_or_404(db, fd_id)
    form = await request.form()
    raw = str(form.get("admin_id") or "").strip()
    if not raw.isdigit():
        add_flash(request, "error", "Выберите ответственного администратора.")
        return _redirect_card(finding)
    target = db.get(User, int(raw))
    if target is None or target.role not in ("admin", "superadmin") or target.is_blocked:
        add_flash(request, "error", "Назначить можно только действующего администратора.")
        return _redirect_card(finding)
    before_id = finding.assigned_admin_id
    finding.assigned_admin_id = target.id
    audit(
        db, user, "case.assign", "finding", finding.public_id,
        before={"assigned_admin_id": before_id},
        after={"assigned_admin_id": target.id, "assigned_public_id": target.public_id},
        related_ids=[finding.id], request=request,
    )
    db.commit()
    add_flash(request, "success", f"Ответственный назначен: {target.public_id}.")
    return _redirect_card(finding)


# ---------------------------------------------------------------------------
# POST /admin/cases/{FD}/tickets/{ticket_id}/reply — ответ админа в ветку
# ---------------------------------------------------------------------------
@router.post("/admin/cases/{fd_id}/tickets/{ticket_id}/reply", dependencies=[Depends(csrf_protect)])
async def case_reply(fd_id: str, ticket_id: int, request: Request, db: Session = Depends(get_db),
                     user: User = Depends(CASES_ANY)):
    finding = _finding_or_404(db, fd_id)
    ticket = db.get(Ticket, ticket_id)
    if ticket is None or ticket.finding_id != finding.id or ticket.flow not in (
        TICKET_AGENT_ADMIN, TICKET_CUSTOMER_ADMIN,
    ):
        raise HTTPException(status_code=404, detail="Обращение не найдено")
    form = await request.form()
    body = str(form.get("body") or "").strip()
    uploads = [f for f in form.getlist("files") if getattr(f, "filename", "")]
    if not body and not uploads:
        add_flash(request, "error", "Введите текст сообщения или приложите файл.")
        return _redirect_card(finding)

    stored: list[dict] = []
    for up in uploads:
        data = await up.read()
        try:
            info = validate_and_store(
                data, up.filename, getattr(up, "content_type", None),
                subdir=f"cases/{finding.public_id}",
            )
        except FileValidationError as exc:
            add_flash(request, "error", f"Файл «{up.filename}»: {exc}")
            return _redirect_card(finding)
        stored.append(info)

    msg = add_message(db, ticket, user, body, kind="admin")
    for info in stored:
        db.add(FindingFile(
            finding_id=finding.id,
            message_id=msg.id,
            uploaded_by_id=user.id,
            kind="attachment",
            original_filename=info["original_filename"],
            stored_path=info["stored_path"],
            content_type=info["content_type"],
            size_bytes=info["size_bytes"],
            sha256=info["sha256"],
            version_group=f"m{msg.id}",
            version=1,
            is_copy=True,
        ))
    db.flush()
    audit(
        db, user, "message.create", "message", f"MSG-{msg.id}",
        related_ids=[finding.public_id, ticket.id], request=request,
        after={"flow": ticket.flow, "kind": "admin", "attachments": len(stored)},
    )
    listing = finding.listing
    if ticket.flow == TICKET_AGENT_ADMIN:
        notify(
            db, finding.agent, "message",
            f"Ответ администратора по делу {finding.public_id}",
            (body or "Вам ответили в обращении.")[:500],
            link=f"/agent/findings/{finding.public_id}",
        )
    else:
        notify_org(
            db, listing.organization_id if listing else 0, "message",
            f"Ответ администратора по делу {finding.public_id}",
            (body or "Вам ответили в обращении.")[:500],
            link=f"/customer/listings/{listing.public_id}/results" if listing else "/customer/listings",
            roles=("owner", "manager"),
        )
    db.commit()
    add_flash(request, "success", "Ответ отправлен.")
    return _redirect_card(finding)


# ---------------------------------------------------------------------------
# POST /admin/cases/{FD}/transfer — передача агент → заказчик
# ---------------------------------------------------------------------------
@router.post("/admin/cases/{fd_id}/transfer", dependencies=[Depends(csrf_protect)])
async def case_transfer(fd_id: str, request: Request, db: Session = Depends(get_db),
                        user: User = Depends(CASES_ANY)):
    finding = _finding_or_404(db, fd_id)
    if finding.status not in ("on_review", "transferred"):
        add_flash(request, "error",
                  "Передача материалов доступна только из статуса «На проверке» или «Передано заказчику».")
        return _redirect_card(finding)
    form = await request.form()
    agent_ticket = ticket_for(db, finding, TICKET_AGENT_ADMIN)
    customer_ticket = ticket_for(db, finding, TICKET_CUSTOMER_ADMIN)

    source: Message | None = None
    raw_source = str(form.get("source_message_id") or "").strip()
    if raw_source:
        if not raw_source.isdigit():
            add_flash(request, "error", "Некорректное исходное сообщение.")
            return _redirect_card(finding)
        source = db.get(Message, int(raw_source))
        if source is None or source.ticket_id != agent_ticket.id:
            add_flash(request, "error", "Исходное сообщение не найдено в ветке агента по этому делу.")
            return _redirect_card(finding)

    masked_body = str(form.get("masked_body") or "")
    reason = str(form.get("reason") or "").strip()
    edited = (masked_body or (source.body if source else "")).strip()
    body = mask_text(edited)

    files: list[FindingFile] = []
    skipped = 0
    for fid in _parse_int_ids(form, "file_ids"):
        f = db.get(FindingFile, fid)
        if (f is None or f.finding_id != finding.id or f.is_copy
                or f.uploaded_by_id != finding.agent_id):
            skipped += 1
            continue
        files.append(f)

    if not body and not files:
        add_flash(request, "error", "Нечего передавать: укажите текст или выберите файлы агента.")
        return _redirect_card(finding)

    now = now_utc()
    target = add_message(
        db, customer_ticket, user, body, kind="admin", is_copy=True,
        source_message_id=source.id if source else None, approved_for_transfer=True,
    )
    if source is not None:
        db.add(MessageRedaction(
            source_message_id=source.id,
            target_message_id=target.id,
            original_body=source.body,
            masked_body=body,
            edited_by_id=user.id,
            reason=reason or None,
        ))
        source.approved_for_transfer = True
        db.flush()

    copies = [
        make_transmitted_copy(db, f, uploader=user, message_id=target.id, finding_id=finding.id)
        for f in files
    ]

    transitioned = False
    if finding.status == "on_review":
        try:
            transition(db, "finding", finding, "transferred", [user.role])
        except TransitionError as exc:  # матрица не даёт перейти — откатываем передачу
            db.rollback()
            add_flash(request, "error", str(exc))
            return _redirect_card(finding)
        finding.transferred_at = now
        transitioned = True

    related = [finding.public_id, target.id] + ([source.id] if source is not None else []) + [c.id for c in copies]
    audit(
        db, user, "message.transfer", "message", f"MSG-{target.id}",
        related_ids=related, request=request, reason=reason or None,
        before={
            "body": source.body if source is not None else None,
            "source_message_id": source.id if source else None,
        },
        after={
            "body": body,
            "target_message_id": target.id,
            "flow": TICKET_CUSTOMER_ADMIN,
            "source_message_id": source.id if source else None,
            "masked": True,
            "files": [
                {
                    "id": c.id,
                    "name": c.original_filename,
                    "source_file_id": c.source_file_id,
                    "processing": c.processing,
                }
                for c in copies
            ],
            "file_ids": [c.id for c in copies],
            "skipped_file_ids": skipped,
        },
    )
    if transitioned:
        audit(
            db, user, "finding.status", "finding", finding.public_id,
            before={"status": "on_review"}, after={"status": "transferred", "transferred_at": now},
            related_ids=[finding.id], request=request, reason=reason or None,
        )

    listing = finding.listing
    notify_org(
        db, listing.organization_id if listing else 0, "result",
        _template_text(db, "result_transferred", "Заказчику переданы результаты"),
        f"По делу {finding.public_id} переданы материалы для ознакомления.",
        link=f"/customer/listings/{listing.public_id}/results" if listing else "/customer/listings",
        roles=("owner", "manager"),
    )
    db.commit()
    add_flash(request, "success",
              "Материалы переданы заказчику" + ("; статус дела — «Передано заказчику»." if transitioned else "."))
    return _redirect_card(finding)


# ---------------------------------------------------------------------------
# POST /admin/cases/{FD}/forward — возврат заказчик → агент
# ---------------------------------------------------------------------------
@router.post("/admin/cases/{fd_id}/forward", dependencies=[Depends(csrf_protect)])
async def case_forward(fd_id: str, request: Request, db: Session = Depends(get_db),
                       user: User = Depends(CASES_ANY)):
    finding = _finding_or_404(db, fd_id)
    form = await request.form()
    agent_ticket = ticket_for(db, finding, TICKET_AGENT_ADMIN)
    customer_ticket = ticket_for(db, finding, TICKET_CUSTOMER_ADMIN)

    source: Message | None = None
    raw_source = str(form.get("source_message_id") or "").strip()
    if raw_source:
        if not raw_source.isdigit():
            add_flash(request, "error", "Некорректное исходное сообщение.")
            return _redirect_card(finding)
        source = db.get(Message, int(raw_source))
        if source is None or source.ticket_id != customer_ticket.id:
            add_flash(request, "error", "Исходное сообщение не найдено в ветке заказчика по этому делу.")
            return _redirect_card(finding)

    masked_body = str(form.get("masked_body") or "")
    reason = str(form.get("reason") or "").strip()
    edited = (masked_body or (source.body if source else "")).strip()
    body = mask_text(edited)

    listing = finding.listing
    member_ids = _org_member_ids(db, listing.organization_id) if listing else set()
    customer_msg_ids = {
        row[0]
        for row in db.query(Message.id).filter(Message.ticket_id == customer_ticket.id).all()
    }
    files: list[FindingFile] = []
    skipped = 0
    for fid in _parse_int_ids(form, "file_ids"):
        f = db.get(FindingFile, fid)
        if f is None or f.finding_id != finding.id or f.is_copy:
            skipped += 1
            continue
        # Оригинал заказчика: загружен сотрудником организации либо привязан к ветке заказчика.
        if f.uploaded_by_id in member_ids or (
            f.message_id in customer_msg_ids and f.uploaded_by_id != finding.agent_id
        ):
            files.append(f)
        else:
            skipped += 1

    if not body and not files:
        add_flash(request, "error", "Нечего возвращать: укажите текст или выберите файлы заказчика.")
        return _redirect_card(finding)

    target = add_message(
        db, agent_ticket, user, body, kind="admin", is_copy=True,
        source_message_id=source.id if source else None, approved_for_transfer=True,
    )
    if source is not None:
        db.add(MessageRedaction(
            source_message_id=source.id,
            target_message_id=target.id,
            original_body=source.body,
            masked_body=body,
            edited_by_id=user.id,
            reason=reason or None,
        ))
        source.approved_for_transfer = True
        db.flush()

    copies = [
        make_transmitted_copy(db, f, uploader=user, message_id=target.id, finding_id=finding.id)
        for f in files
    ]
    related = [finding.public_id, target.id] + ([source.id] if source is not None else []) + [c.id for c in copies]
    audit(
        db, user, "message.forward", "message", f"MSG-{target.id}",
        related_ids=related, request=request, reason=reason or None,
        before={
            "body": source.body if source is not None else None,
            "source_message_id": source.id if source else None,
        },
        after={
            "body": body,
            "target_message_id": target.id,
            "flow": TICKET_AGENT_ADMIN,
            "source_message_id": source.id if source else None,
            "masked": True,
            "files": [
                {
                    "id": c.id,
                    "name": c.original_filename,
                    "source_file_id": c.source_file_id,
                    "processing": c.processing,
                }
                for c in copies
            ],
            "file_ids": [c.id for c in copies],
            "skipped_file_ids": skipped,
        },
    )
    notify(
        db, finding.agent, "message",
        f"Материалы по делу {finding.public_id} возвращены администратором",
        (body or "Вам переданы материалы по делу.")[:500],
        link=f"/agent/findings/{finding.public_id}",
    )
    db.commit()
    add_flash(request, "success", "Материалы возвращены агенту.")
    return _redirect_card(finding)


# ---------------------------------------------------------------------------
# POST /admin/cases/{FD}/status — смена статуса находки (админ-переходы)
# ---------------------------------------------------------------------------
@router.post("/admin/cases/{fd_id}/status", dependencies=[Depends(csrf_protect)])
async def case_status(fd_id: str, request: Request, db: Session = Depends(get_db),
                      user: User = Depends(CASES_ANY)):
    finding = _finding_or_404(db, fd_id)
    form = await request.form()
    to_status = str(form.get("to_status") or "").strip()
    reason = str(form.get("reason") or "").strip()
    before_status = finding.status
    if to_status not in ADMIN_TRANSITIONS.get(before_status, ()):
        add_flash(
            request, "error",
            f"Переход «{FINDING_STATUS_LABELS.get(before_status, before_status)} → "
            f"{FINDING_STATUS_LABELS.get(to_status, to_status or '—')}» не разрешён.",
        )
        return _redirect_card(finding)
    try:
        transition(db, "finding", finding, to_status, [user.role], {"reason": reason})
    except TransitionError as exc:
        db.rollback()
        add_flash(request, "error", str(exc))
        return _redirect_card(finding)

    now = now_utc()
    if reason:
        finding.reason = reason
    if to_status == "clarification_requested":
        finding.clarification_reason = reason
    if before_status == "clarification_requested" and to_status == "on_review":
        # Уточнение получено — снимаем «висящее» предупреждение, причина остаётся в аудите.
        finding.clarification_reason = None
    if to_status == "transferred":
        finding.transferred_at = now
    elif to_status == "completed":
        finding.completed_at = now
        finding.closed_at = now
    elif to_status == "rejected":
        finding.closed_at = now

    agent_ticket = ticket_for(db, finding, TICKET_AGENT_ADMIN)
    audit(
        db, user, "finding.status", "finding", finding.public_id,
        before={"status": before_status},
        after={"status": to_status, "reason": reason or None},
        related_ids=[finding.id], request=request, reason=reason or None,
    )

    listing = finding.listing
    label_to = FINDING_STATUS_LABELS.get(to_status, to_status)
    agent_detail = f"Статус дела {finding.public_id}: {label_to}." + (f" Причина: {reason}." if reason else "")
    notify(
        db, finding.agent, "case", f"Статус дела {finding.public_id}: {label_to}",
        agent_detail, link=f"/agent/findings/{finding.public_id}",
    )
    if to_status == "clarification_requested":
        add_message(
            db, agent_ticket, user,
            f"Требуется уточнение по делу {finding.public_id}: {reason}",
            kind="admin",
        )
    if to_status in ("transferred", "completed", "rejected"):
        org_body = f"Статус дела {finding.public_id}: {label_to}." + (f" Причина: {reason}." if reason else "")
        notify_org(
            db, listing.organization_id if listing else 0, "case",
            f"Статус дела {finding.public_id}: {label_to}",
            org_body,
            link=f"/customer/listings/{listing.public_id}/results" if listing else "/customer/listings",
            roles=("owner", "manager"),
        )
    db.commit()
    add_flash(request, "success", f"Статус дела изменён: {label_to}.")
    return _redirect_card(finding)


# ---------------------------------------------------------------------------
# GET /admin/moderation/materials — очередь модерации материалов (только чтение)
# ---------------------------------------------------------------------------
@router.get("/admin/moderation/materials")
def materials_list(request: Request, db: Session = Depends(get_db), user: User = Depends(MATERIALS_ANY)):
    flow = (request.query_params.get("flow") or "pending").strip()
    if flow not in ("agent", "customer", "all", "pending"):
        flow = "pending"
    flows: list[str]
    if flow == "agent":
        flows = [TICKET_AGENT_ADMIN]
    elif flow == "customer":
        flows = [TICKET_CUSTOMER_ADMIN]
    else:
        flows = [TICKET_AGENT_ADMIN, TICKET_CUSTOMER_ADMIN]

    rows = (
        db.query(Message, Ticket, Finding)
        .join(Ticket, Ticket.id == Message.ticket_id)
        .join(Finding, Finding.id == Ticket.finding_id)
        .filter(
            Ticket.flow.in_(flows),
            Message.is_copy.is_(False),
            Message.approved_for_transfer.is_(False),
            Message.kind == "user",
        )
        .order_by(Message.id.desc())
        .limit(200)
        .all()
    )
    items: list[dict] = []
    for msg, ticket, finding in rows:
        listing = finding.listing
        report = mask_report(msg.body)
        files = (
            db.query(FindingFile)
            .filter(FindingFile.message_id == msg.id)
            .order_by(FindingFile.id.asc())
            .all()
        )
        label, public_id = _author_label(db, msg.author_id)
        items.append({
            "id": msg.id,
            "fd": finding.public_id,
            "pl": listing.public_id if listing else "—",
            "flow": ticket.flow,
            "flow_label": TICKET_FLOW_LABELS.get(ticket.flow, ticket.flow),
            "author_label": label,
            "author_public_id": public_id,
            "created_at": msg.created_at,
            "masked_body": report["masked"],
            "contacts": report["matches"],
            "contact_kinds": report["kinds"],
            "files": [
                {
                    "id": f.id,
                    "name": f.original_filename,
                    "kind": f.kind,
                    "is_copy": f.is_copy,
                    "metadata": _file_metadata(f),
                }
                for f in files
            ],
        })

    tabs = [
        {"value": "agent", "label": "От агента к заказчику"},
        {"value": "customer", "label": "От заказчика к агенту"},
        {"value": "all", "label": "Все ожидающие"},
    ]
    return render(request, "admin/materials.html", items=items, flow=flow, tabs=tabs)
