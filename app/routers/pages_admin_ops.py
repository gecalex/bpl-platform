"""Админ-ядро C: вознаграждения, обзор тикетов, аудит, настройки, доступы.

Ключевые инварианты:
  * суммы вознаграждений доступны только администратору с правом rewards/findings;
  * каждый переход статуса заявки фиксируется в RewardDecision и журнале аудита;
  * тикет-обзор показывает сообщения ТОЛЬКО выбранной ветки, без данных противоположной стороны;
  * журнал аудита append-only, фильтры и CSV (только суперадмин), никаких секретов;
  * настройки меняет только суперадмин, consent-версии — отдельным маршрутом;
  * гранты и права администраторов выдаёт/отзывает только суперадмин, права действуют сразу.
"""
from __future__ import annotations

import csv
import io
import json
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import String, cast, or_
from sqlalchemy.orm import Session

from app.auth import (
    csrf_protect,
    require_admin,
    require_admin_any,
    require_superadmin,
)
from app.constants import (
    ADMIN_PERM_LABELS,
    ADMIN_PERMS,
    CONSENT_KINDS,
    CONSENT_LABELS,
    GRANT_SCOPE_LABELS,
    GRANT_SCOPES,
    REWARD_STATUSES,
    REWARD_STATUS_LABELS,
    TICKET_AGENT_ADMIN,
    TICKET_CUSTOMER_ADMIN,
    TICKET_FLOW_LABELS,
)
from app.db import get_db
from app.models import (
    AdminPermission,
    AuditEvent,
    ConsentVersion,
    FindingFile,
    Message,
    Organization,
    OrganizationMember,
    RewardClaim,
    RewardDecision,
    SensitiveAccessGrant,
    Ticket,
    User,
)
from app.security import add_flash, hash_password, normalize_phone
from app.services.audit import audit
from app.services.files import FileValidationError, validate_and_store
from app.services.ids import next_public_id
from app.services.notifications import notify, notify_org
from app.services.settings import (
    DEFAULTS,
    EDITABLE_SETTINGS,
    get_setting,
    set_setting,
)
from app.services.tickets import add_message
from app.statuses import TRANSITIONS, TransitionError, transition
from app.templating import render
from app.timeutil import MSK, as_utc, now_utc

router = APIRouter()

REWARDS_ANY = require_admin_any("rewards", "findings")
TICKETS_ANY = require_admin_any("tickets", "findings")
AUDIT_ADMIN = require_admin("audit")
ACCESS_ANY = require_admin_any("audit", "users")
SUPERADMIN = require_superadmin

ROLE_LABELS = {
    "agent": "Агент",
    "customer": "Заказчик",
    "admin": "Администратор",
    "superadmin": "Суперадминистратор",
}

# --- настройки -----------------------------------------------------------------
INT_KEYS = [k for k in EDITABLE_SETTINGS if isinstance(DEFAULTS.get(k), int)]
STRING_KEYS = [k for k in EDITABLE_SETTINGS if isinstance(DEFAULTS.get(k), str)]
TEMPLATE_KEYS = tuple(DEFAULTS["notification_templates"].keys())
INT_BOUNDS: dict[str, tuple[int, int]] = {
    "sms_max_attempts": (1, 50),
    "sms_lock_minutes": (1, 10080),
    "sms_code_ttl_minutes": (1, 1440),
    "sms_resend_cooldown_seconds": (0, 86400),
    "max_file_size_mb": (1, 1024),
    "max_files_per_finding": (1, 1000),
    "max_photos_per_listing": (1, 1000),
}
SETTING_HINTS = {
    "sms_max_attempts": "Сколько попыток ввода SMS-кода допускается до блокировки.",
    "sms_lock_minutes": "На сколько минут блокируется ввод кода после исчерпания попыток.",
    "sms_code_ttl_minutes": "Срок жизни SMS-кода в минутах.",
    "sms_resend_cooldown_seconds": "Пауза между повторными отправками кода, секунд.",
    "max_file_size_mb": "Максимальный размер одного файла, МБ.",
    "max_files_per_finding": "Максимум файлов-оригиналов в одной находке.",
    "max_photos_per_listing": "Максимум фотографий в одном объявлении.",
    "legal_basis": "Правовое основание обработки, попадает в журнал аудита.",
    "contact_admin": "Контакты администрации для пользователей.",
}
MAX_STRING_SETTING = 1000
MAX_TEMPLATE_LEN = 300


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url=url, status_code=303)


def _text(form, key: str) -> str:
    return str(form.get(key) or "").strip()


def _flash_all(request: Request, errors: list[str]) -> None:
    for err in errors:
        add_flash(request, "error", err)


# =============================================================================
# ВОЗНАГРАЖДЕНИЯ
# =============================================================================
def _claim_or_404(db: Session, rw_id: str) -> RewardClaim:
    claim = db.query(RewardClaim).filter(RewardClaim.public_id == rw_id).first()
    if claim is None and rw_id.upper() != rw_id:
        claim = db.query(RewardClaim).filter(RewardClaim.public_id == rw_id.upper()).first()
    if claim is None:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    return claim


def _parse_amount(raw) -> int | None:
    """Целое число рублей > 0. Допускает пробелы/₽/запятые как разделители разрядов."""
    if raw is None:
        return None
    s = str(raw).strip().replace("\u00a0", "").replace(" ", "").replace("₽", "").replace(",", "")
    if not s or not s.isdigit():
        return None
    try:
        value = int(s)
    except ValueError:
        return None
    if value <= 0 or value > 100_000_000:
        return None
    return value


def _claim_state(claim: RewardClaim) -> dict:
    return {
        "status": claim.status,
        "amount_rub": claim.amount_rub,
        "payment_document": claim.payment_document,
    }


def _add_reward_decision(db: Session, claim: RewardClaim, user: User, decision: str,
                         *, reason: str | None = None, document: str | None = None) -> RewardDecision:
    row = RewardDecision(
        claim_id=claim.id,
        author_id=user.id,
        decision=decision,
        reason=reason or None,
        document=document or None,
    )
    db.add(row)
    db.flush()
    return row


def _reward_body(claim: RewardClaim, text: str) -> str:
    fd = claim.finding.public_id if claim.finding is not None else "—"
    body = f"Заявка {claim.public_id} по находке {fd}: {text}"
    if claim.amount_rub is not None:
        body += f" Сумма вознаграждения: {claim.amount_rub} ₽."
    return body


def _notify_reward(db: Session, claim: RewardClaim, title: str, body: str) -> None:
    """Агент — ссылка /rewards; владелец и менеджеры с правом видеть суммы — /rewards/{RW}."""
    notify(db, claim.agent_id, "reward", title, body, link="/rewards")
    members = (
        db.query(OrganizationMember)
        .filter(OrganizationMember.organization_id == claim.organization_id)
        .order_by(OrganizationMember.id.asc())
        .all()
    )
    seen: set[int] = set()
    for m in members:
        if not (m.role == "owner" or (m.role == "manager" and m.view_reward_amounts)):
            continue
        if m.user_id in seen:
            continue
        seen.add(m.user_id)
        notify(db, m.user_id, "reward", title, body, link=f"/rewards/{claim.public_id}")


def _reward_audit(db: Session, user: User, request: Request, claim: RewardClaim, action: str,
                  before: dict, after: dict, reason: str) -> None:
    related = [x for x in (claim.public_id, claim.finding.public_id if claim.finding is not None else None) if x]
    audit(db, user, action, "reward", claim.public_id, before=before, after=after,
          related_ids=related, request=request, reason=reason or None)
    # Обобщённое событие reward.decision для истории решений.
    if action != "reward.decision":
        audit(db, user, "reward.decision", "reward", claim.public_id, before=before, after=after,
              related_ids=related, request=request, reason=reason or None)


def _reward_list_row(claim: RewardClaim, org: Organization | None) -> dict:
    return {
        "public_id": claim.public_id,
        "fd": claim.finding.public_id if claim.finding is not None else "—",
        "ag": claim.agent.public_id if claim.agent is not None else "—",
        "lc": org.public_id if org is not None else "—",
        "org_name": org.name if org is not None else "—",
        "amount_rub": claim.amount_rub,
        "status": claim.status,
        "status_label": REWARD_STATUS_LABELS.get(claim.status, claim.status),
        "created_at": claim.created_at,
    }


@router.get("/admin/rewards")
def rewards_list(request: Request, status: str = "", db: Session = Depends(get_db),
                 user: User = Depends(REWARDS_ANY)):
    status = (status or "").strip()
    q = db.query(RewardClaim)
    if status in REWARD_STATUSES:
        q = q.filter(RewardClaim.status == status)
    else:
        status = ""
    claims = q.order_by(RewardClaim.created_at.desc(), RewardClaim.id.desc()).all()
    org_ids = {c.organization_id for c in claims}
    orgs = {o.id: o for o in db.query(Organization).filter(Organization.id.in_(org_ids)).all()} if org_ids else {}
    rows = [_reward_list_row(c, orgs.get(c.organization_id)) for c in claims]
    return render(
        request,
        "admin/rewards.html",
        rows=rows,
        status=status,
        statuses=REWARD_STATUS_LABELS,
    )


@router.get("/admin/rewards/{rw_id}")
def reward_detail(rw_id: str, request: Request, db: Session = Depends(get_db),
                  user: User = Depends(REWARDS_ANY)):
    claim = _claim_or_404(db, rw_id)
    finding = claim.finding
    listing = claim.listing
    org = db.get(Organization, claim.organization_id)
    agent = claim.agent

    decisions = []
    for d in claim.decisions or []:
        author = db.get(User, d.author_id) if d.author_id else None
        decisions.append({
            "at": d.created_at,
            "decision": d.decision,
            "decision_label": REWARD_STATUS_LABELS.get(d.decision, d.decision),
            "author": author.public_id if author is not None else "—",
            "reason": d.reason,
            "document": d.document,
        })

    # Доступные переходы по матрице (для общей формы /transition).
    targets: list[dict] = []
    seen: set[str] = set()
    for entity, frm, to, role, required, _notify in TRANSITIONS:
        if entity != "reward" or frm != claim.status or role != user.role or to in seen:
            continue
        seen.add(to)
        targets.append({
            "value": to,
            "label": REWARD_STATUS_LABELS.get(to, to),
            "needs_reason": "reason" in (required or []),
            "needs_document": "document" in (required or []),
        })

    st = claim.status
    view = {
        "claim": {
            "public_id": claim.public_id,
            "status": st,
            "status_label": REWARD_STATUS_LABELS.get(st, st),
            "amount_rub": claim.amount_rub,
            "created_at": claim.created_at,
            "conditions_confirmed_at": claim.conditions_confirmed_at,
            "payment_document": claim.payment_document,
            "paid_at": claim.paid_at,
            "paid_recorded_by": (db.get(User, claim.paid_recorded_by_id).public_id
                                 if claim.paid_recorded_by_id else "—"),
        },
        "finding": {
            "fd": finding.public_id if finding is not None else "—",
            "status": finding.status if finding is not None else "—",
            "description": finding.description if finding is not None else "",
            "location_text": finding.location_text if finding is not None else None,
            "server_time": finding.server_time if finding is not None else None,
            "created_at": finding.created_at if finding is not None else None,
        },
        "agent": {"ag": agent.public_id if agent is not None else "—"},
        "organization": {
            "lc": org.public_id if org is not None else "—",
            "name": org.name if org is not None else "—",
        },
        "listing": {
            "pl": listing.public_id if listing is not None else "—",
            "title": (listing.public_title or listing.title) if listing is not None else "—",
            "reward_terms": listing.reward_terms if listing is not None else None,
        },
        "can_review": st in ("claimed", "under_review", "disputed"),
        "can_dispute": st in ("claimed", "under_review"),
        "can_paid": st == "approved",
        "can_close": st in ("approved", "rejected", "paid"),
    }
    return render(
        request,
        "admin/reward_detail.html",
        view=view,
        decisions=decisions,
        targets=targets,
    )


def _reward_error(request: Request, message: str, rw_id: str) -> RedirectResponse:
    add_flash(request, "error", message)
    return _redirect(f"/admin/rewards/{rw_id}")


@router.post("/admin/rewards/{rw_id}/approve", dependencies=[Depends(csrf_protect)])
async def reward_approve(rw_id: str, request: Request, db: Session = Depends(get_db),
                         user: User = Depends(REWARDS_ANY)):
    claim = _claim_or_404(db, rw_id)
    rw = claim.public_id
    form = await request.form()
    amount = _parse_amount(form.get("amount_rub"))
    reason = _text(form, "reason")
    if amount is None:
        return _reward_error(request, "Укажите сумму вознаграждения: целое число рублей больше нуля.", rw)
    if claim.status not in ("claimed", "under_review", "disputed"):
        return _reward_error(request, "Согласовать можно только заявку в статусе «Заявлено», "
                                      "«Проверяется» или «Оспаривается».", rw)
    before = _claim_state(claim)
    try:
        if claim.status == "claimed":
            transition(db, "reward", claim, "under_review", [user.role], {})
            db.flush()
            _add_reward_decision(db, claim, user, "under_review", reason="взято в работу")
        transition(db, "reward", claim, "approved", [user.role], {"reason": reason})
        claim.amount_rub = amount
        db.flush()
        _add_reward_decision(db, claim, user, "approved", reason=reason)
        _reward_audit(db, user, request, claim, "reward.approve", before, _claim_state(claim), reason)
        _notify_reward(
            db, claim,
            f"Заявка {claim.public_id}: вознаграждение согласовано",
            _reward_body(claim, "вознаграждение согласовано."),
        )
        db.commit()
    except TransitionError as exc:
        db.rollback()
        return _reward_error(request, str(exc), rw)
    add_flash(request, "success", f"Заявка {rw}: вознаграждение согласовано, сумма {amount} ₽.")
    return _redirect(f"/admin/rewards/{rw}")


@router.post("/admin/rewards/{rw_id}/reject", dependencies=[Depends(csrf_protect)])
async def reward_reject(rw_id: str, request: Request, db: Session = Depends(get_db),
                        user: User = Depends(REWARDS_ANY)):
    claim = _claim_or_404(db, rw_id)
    rw = claim.public_id
    form = await request.form()
    reason = _text(form, "reason")
    if not reason:
        return _reward_error(request, "Укажите причину отклонения заявки.", rw)
    if claim.status not in ("claimed", "under_review", "disputed"):
        return _reward_error(request, "Отклонить можно только заявку в статусе «Заявлено», "
                                      "«Проверяется» или «Оспаривается».", rw)
    before = _claim_state(claim)
    try:
        if claim.status == "claimed":
            transition(db, "reward", claim, "under_review", [user.role], {})
            db.flush()
            _add_reward_decision(db, claim, user, "under_review", reason="взято в работу")
        transition(db, "reward", claim, "rejected", [user.role], {"reason": reason})
        db.flush()
        _add_reward_decision(db, claim, user, "rejected", reason=reason)
        _reward_audit(db, user, request, claim, "reward.reject", before, _claim_state(claim), reason)
        _notify_reward(
            db, claim,
            f"Заявка {claim.public_id}: вознаграждение отклонено",
            _reward_body(claim, "вознаграждение отклонено. Причина: " + reason),
        )
        db.commit()
    except TransitionError as exc:
        db.rollback()
        return _reward_error(request, str(exc), rw)
    add_flash(request, "success", f"Заявка {rw}: вознаграждение отклонено.")
    return _redirect(f"/admin/rewards/{rw}")


@router.post("/admin/rewards/{rw_id}/dispute", dependencies=[Depends(csrf_protect)])
async def reward_dispute(rw_id: str, request: Request, db: Session = Depends(get_db),
                         user: User = Depends(REWARDS_ANY)):
    claim = _claim_or_404(db, rw_id)
    rw = claim.public_id
    form = await request.form()
    reason = _text(form, "reason")
    if not reason:
        return _reward_error(request, "Укажите причину спора по заявке.", rw)
    if claim.status not in ("claimed", "under_review"):
        return _reward_error(request, "Перевести в спор можно только заявку в статусе «Заявлено» "
                                      "или «Проверяется».", rw)
    before = _claim_state(claim)
    try:
        if claim.status == "claimed":
            transition(db, "reward", claim, "under_review", [user.role], {})
            db.flush()
            _add_reward_decision(db, claim, user, "under_review", reason="взято в работу")
        transition(db, "reward", claim, "disputed", [user.role], {"reason": reason})
        db.flush()
        _add_reward_decision(db, claim, user, "disputed", reason=reason)
        _reward_audit(db, user, request, claim, "reward.dispute", before, _claim_state(claim), reason)
        _notify_reward(
            db, claim,
            f"Заявка {claim.public_id}: вознаграждение оспаривается",
            _reward_body(claim, "заявка переведена в статус «Оспаривается». Причина: " + reason),
        )
        db.commit()
    except TransitionError as exc:
        db.rollback()
        return _reward_error(request, str(exc), rw)
    add_flash(request, "success", f"Заявка {rw}: зафиксирован спор.")
    return _redirect(f"/admin/rewards/{rw}")


@router.post("/admin/rewards/{rw_id}/paid", dependencies=[Depends(csrf_protect)])
async def reward_paid(rw_id: str, request: Request, db: Session = Depends(get_db),
                      user: User = Depends(REWARDS_ANY)):
    claim = _claim_or_404(db, rw_id)
    rw = claim.public_id
    form = await request.form()
    document = _text(form, "document")
    reason = _text(form, "reason")
    if claim.status != "approved":
        return _reward_error(request, "Отметить выплату можно только для согласованной заявки.", rw)
    if not document:
        return _reward_error(request, "Укажите документ, подтверждающий выплату (поле «document»).", rw)
    amount = None
    if str(form.get("amount_rub") or "").strip():
        amount = _parse_amount(form.get("amount_rub"))
        if amount is None:
            return _reward_error(request, "Сумма вознаграждения должна быть целым числом рублей больше нуля.", rw)
    before = _claim_state(claim)
    try:
        transition(db, "reward", claim, "paid", [user.role], {"document": document, "reason": reason})
        claim.payment_document = document
        claim.paid_at = now_utc()
        claim.paid_recorded_by_id = user.id
        if amount is not None:
            claim.amount_rub = amount
        db.flush()
        _add_reward_decision(db, claim, user, "paid", reason=reason, document=document)
        _reward_audit(db, user, request, claim, "reward.paid", before, _claim_state(claim), reason)
        _notify_reward(
            db, claim,
            f"Заявка {claim.public_id}: вознаграждение выплачено",
            _reward_body(claim, "вознаграждение выплачено."),
        )
        db.commit()
    except TransitionError as exc:
        db.rollback()
        return _reward_error(request, str(exc), rw)
    add_flash(request, "success", f"Заявка {rw}: выплата отмечена.")
    return _redirect(f"/admin/rewards/{rw}")


@router.post("/admin/rewards/{rw_id}/close", dependencies=[Depends(csrf_protect)])
async def reward_close(rw_id: str, request: Request, db: Session = Depends(get_db),
                       user: User = Depends(REWARDS_ANY)):
    claim = _claim_or_404(db, rw_id)
    rw = claim.public_id
    form = await request.form()
    reason = _text(form, "reason")
    if claim.status not in ("approved", "rejected", "paid"):
        return _reward_error(request, "Закрыть можно только заявку в статусе «Согласовано», "
                                      "«Отклонено» или «Выплачено».", rw)
    before = _claim_state(claim)
    try:
        transition(db, "reward", claim, "closed", [user.role], {"reason": reason})
        db.flush()
        _add_reward_decision(db, claim, user, "closed", reason=reason)
        _reward_audit(db, user, request, claim, "reward.close", before, _claim_state(claim), reason)
        _notify_reward(
            db, claim,
            f"Заявка {claim.public_id}: заявка закрыта",
            _reward_body(claim, "заявка закрыта."),
        )
        db.commit()
    except TransitionError as exc:
        db.rollback()
        return _reward_error(request, str(exc), rw)
    add_flash(request, "success", f"Заявка {rw}: закрыта.")
    return _redirect(f"/admin/rewards/{rw}")


@router.post("/admin/rewards/{rw_id}/transition", dependencies=[Depends(csrf_protect)])
async def reward_transition(rw_id: str, request: Request, db: Session = Depends(get_db),
                            user: User = Depends(REWARDS_ANY)):
    """Общий переход по матрице: to_status, reason, document, amount_rub."""
    claim = _claim_or_404(db, rw_id)
    rw = claim.public_id
    form = await request.form()
    to_status = _text(form, "to_status")
    reason = _text(form, "reason")
    document = _text(form, "document")
    if to_status not in REWARD_STATUSES:
        return _reward_error(request, "Недопустимый статус заявки.", rw)
    amount = None
    if str(form.get("amount_rub") or "").strip():
        amount = _parse_amount(form.get("amount_rub"))
        if amount is None:
            return _reward_error(request, "Сумма вознаграждения должна быть целым числом рублей больше нуля.", rw)
    before = _claim_state(claim)
    try:
        transition(db, "reward", claim, to_status, [user.role],
                   {"reason": reason, "document": document})
        if amount is not None:
            claim.amount_rub = amount
        if to_status == "paid":
            claim.payment_document = document
            claim.paid_at = now_utc()
            claim.paid_recorded_by_id = user.id
        db.flush()
        _add_reward_decision(db, claim, user, to_status, reason=reason, document=document)
        _reward_audit(db, user, request, claim, "reward.decision", before, _claim_state(claim), reason)
        _notify_reward(
            db, claim,
            f"Заявка {claim.public_id}: статус изменён на «{REWARD_STATUS_LABELS.get(to_status, to_status)}»",
            _reward_body(claim, f"статус изменён на «{REWARD_STATUS_LABELS.get(to_status, to_status)}»."),
        )
        db.commit()
    except TransitionError as exc:
        db.rollback()
        return _reward_error(request, str(exc), rw)
    add_flash(request, "success", f"Заявка {rw}: статус изменён на «{REWARD_STATUS_LABELS.get(to_status, to_status)}».")
    return _redirect(f"/admin/rewards/{rw}")


# =============================================================================
# ОБЗОР ТИКЕТОВ
# =============================================================================
def _ticket_or_404(db: Session, ticket_id: int) -> Ticket:
    ticket = db.get(Ticket, ticket_id)
    if ticket is None or ticket.flow not in (TICKET_AGENT_ADMIN, TICKET_CUSTOMER_ADMIN):
        raise HTTPException(status_code=404, detail="Обращение не найдено")
    return ticket


@router.get("/admin/tickets")
def tickets_overview(request: Request, flow: str = "", status: str = "",
                     db: Session = Depends(get_db), user: User = Depends(TICKETS_ANY)):
    flow = (flow or "").strip()
    status = (status or "").strip()
    q = db.query(Ticket).filter(Ticket.flow.in_((TICKET_AGENT_ADMIN, TICKET_CUSTOMER_ADMIN)))
    if flow in TICKET_FLOW_LABELS:
        q = q.filter(Ticket.flow == flow)
    else:
        flow = ""
    if status in ("open", "closed"):
        q = q.filter(Ticket.status == status)
    else:
        status = ""
    tickets = q.order_by(Ticket.id.desc()).all()
    rows = []
    for t in tickets:
        finding = t.finding
        rows.append({
            "id": t.id,
            "flow": t.flow,
            "flow_label": TICKET_FLOW_LABELS.get(t.flow, t.flow),
            "status": t.status,
            "subject": t.subject,
            "fd": finding.public_id if finding is not None else None,
            "created_at": t.created_at,
            "messages_count": len(t.messages or []),
        })
    return render(
        request,
        "admin/tickets.html",
        rows=rows,
        flow=flow,
        status=status,
        flows=TICKET_FLOW_LABELS,
    )


@router.get("/admin/tickets/{ticket_id}")
def ticket_detail(ticket_id: int, request: Request, db: Session = Depends(get_db),
                  user: User = Depends(TICKETS_ANY)):
    ticket = _ticket_or_404(db, ticket_id)
    finding = ticket.finding
    messages = (
        db.query(Message)
        .filter(Message.ticket_id == ticket.id)
        .order_by(Message.id.asc())
        .all()
    )
    msg_ids = [m.id for m in messages]
    files = (
        db.query(FindingFile)
        .filter(FindingFile.message_id.in_(msg_ids))
        .order_by(FindingFile.id.asc())
        .all()
        if msg_ids else []
    )
    by_message: dict[int, list[dict]] = {}
    for f in files:
        by_message.setdefault(f.message_id, []).append({
            "id": f.id,
            "name": f.original_filename,
            "content_type": f.content_type,
            "kind": f.kind,
            "is_copy": f.is_copy,
        })
    view = []
    for m in messages:
        au = db.get(User, m.author_id) if m.author_id else None
        if m.kind == "admin":
            author_label = "Администратор"
            author_public_id = au.public_id if (au is not None and au.role in ("admin", "superadmin")) else "—"
        elif ticket.flow == TICKET_AGENT_ADMIN:
            author_label = "Агент"
            author_public_id = au.public_id if (au is not None and au.role == "agent") else "—"
        else:
            author_label = "Заказчик"
            author_public_id = au.public_id if (au is not None and au.role == "customer") else "—"
        view.append({
            "id": m.id,
            "author_label": author_label,
            "author_public_id": author_public_id,
            "is_admin": m.kind == "admin",
            "is_copy": m.is_copy,
            "body": m.body,
            "created_at": m.created_at,
            "attachments": by_message.get(m.id, []),
        })
    fd = finding.public_id if finding is not None else None
    return render(
        request,
        "admin/ticket_detail.html",
        ticket_id=ticket.id,
        ticket_subject=ticket.subject,
        ticket_status=ticket.status,
        ticket_created_at=ticket.created_at,
        flow=ticket.flow,
        flow_label=TICKET_FLOW_LABELS.get(ticket.flow, ticket.flow),
        fd=fd,
        case_link=f"/admin/cases/{fd}" if fd else None,
        messages=view,
        now=now_utc(),
    )


@router.post("/admin/tickets/{ticket_id}/messages", dependencies=[Depends(csrf_protect)])
async def ticket_reply(ticket_id: int, request: Request, db: Session = Depends(get_db),
                       user: User = Depends(TICKETS_ANY)):
    ticket = _ticket_or_404(db, ticket_id)
    finding = ticket.finding
    form = await request.form()
    body = _text(form, "body")
    uploads = [f for f in form.getlist("files") if getattr(f, "filename", "")]
    if not body and not uploads:
        add_flash(request, "error", "Введите текст сообщения или приложите файл.")
        return _redirect(f"/admin/tickets/{ticket.id}")

    stored: list[dict] = []
    for up in uploads:
        data = await up.read()
        try:
            info = validate_and_store(
                data, up.filename, getattr(up, "content_type", None),
                subdir=f"tickets/{ticket.id}",
            )
        except FileValidationError as exc:
            add_flash(request, "error", f"Файл «{up.filename}»: {exc}")
            return _redirect(f"/admin/tickets/{ticket.id}")
        stored.append(info)

    msg = add_message(db, ticket, user, body or "Вложение", kind="admin")
    for info in stored:
        db.add(FindingFile(
            finding_id=ticket.finding_id,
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
    related = [x for x in (finding.public_id if finding is not None else None, ticket.id) if x is not None]
    audit(
        db, user, "message.create", "message", f"MSG-{msg.id}",
        related_ids=related, request=request,
        after={"flow": ticket.flow, "kind": "admin", "attachments": len(stored)},
    )
    if finding is not None:
        title = f"Ответ администратора по делу {finding.public_id}"
        if ticket.flow == TICKET_AGENT_ADMIN:
            notify(
                db, finding.agent, "message", title,
                (body or "Вам ответили в обращении.")[:500],
                link=f"/agent/tickets/{ticket.id}",
            )
        else:
            listing = finding.listing
            if listing is not None:
                notify_org(
                    db, listing.organization_id, "message", title,
                    (body or "Вам ответили в обращении.")[:500],
                    link=f"/customer/tickets/{ticket.id}",
                    roles=("owner", "manager"),
                )
    db.commit()
    add_flash(request, "success", "Ответ отправлен.")
    return _redirect(f"/admin/tickets/{ticket.id}")


# =============================================================================
# АУДИТ
# =============================================================================
AUDIT_PAGE_SIZE = 50


def _parse_bound(value: str, *, is_end: bool) -> datetime | None:
    """Граница периода; для даты без времени конец — начало следующих суток (исключая)."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        if len(value) == 10:
            d = date.fromisoformat(value)
            start = datetime(d.year, d.month, d.day)
            return start + timedelta(days=1) if is_end else start
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        if is_end:
            return dt + timedelta(microseconds=1)
        return dt
    except ValueError:
        return None


def _audit_filters(request: Request) -> tuple[dict, list[str]]:
    p = request.query_params
    raw = {
        "actor": (p.get("actor") or "").strip(),
        "action": (p.get("action") or "").strip(),
        "object_type": (p.get("object_type") or "").strip(),
        "object_id": (p.get("object_id") or p.get("object") or "").strip(),
        "date_from": (p.get("date_from") or "").strip(),
        "date_to": (p.get("date_to") or "").strip(),
    }
    errors: list[str] = []
    from_dt = _parse_bound(raw["date_from"], is_end=False)
    to_dt = _parse_bound(raw["date_to"], is_end=True)
    if raw["date_from"] and from_dt is None:
        errors.append("Некорректная дата начала периода (ожидается ГГГГ-ММ-ДД).")
    if raw["date_to"] and to_dt is None:
        errors.append("Некорректная дата окончания периода (ожидается ГГГГ-ММ-ДД).")
    filters = {"raw": raw, "from_dt": from_dt, "to_dt": to_dt}
    return filters, errors


def _audit_query(db: Session, filters: dict):
    raw = filters["raw"]
    q = db.query(AuditEvent)
    if raw["actor"]:
        actor = raw["actor"]
        conds = [AuditEvent.actor_public_id == actor]
        if actor.isdigit():
            conds.append(AuditEvent.actor_id == int(actor))
        q = q.filter(or_(*conds))
    if raw["action"]:
        q = q.filter(AuditEvent.action == raw["action"])
    if raw["object_type"]:
        q = q.filter(AuditEvent.object_type == raw["object_type"])
    if raw["object_id"]:
        oid = raw["object_id"]
        q = q.filter(or_(
            AuditEvent.object_public_id == oid,
            cast(AuditEvent.related_ids, String).like(f'%"{oid}"%'),
        ))
    if filters["from_dt"] is not None:
        q = q.filter(AuditEvent.at >= filters["from_dt"])
    if filters["to_dt"] is not None:
        q = q.filter(AuditEvent.at < filters["to_dt"])
    return q


def _audit_filter_qs(raw: dict) -> str:
    return urlencode({k: v for k, v in raw.items() if v})


def _audit_row(e: AuditEvent) -> dict:
    actor = e.actor_public_id or (f"#{e.actor_id}" if e.actor_id else "система")
    return {
        "id": e.id,
        "at": e.at,
        "at_msk": as_utc(e.at).astimezone(MSK) if e.at else None,
        "actor": actor,
        "actor_role": e.actor_role or "—",
        "action": e.action,
        "object_type": e.object_type,
        "object_public_id": e.object_public_id or "—",
        "related_ids": list(e.related_ids or []),
        "before": json.dumps(e.before, ensure_ascii=False, indent=2) if e.before is not None else "",
        "after": json.dumps(e.after, ensure_ascii=False, indent=2) if e.after is not None else "",
        "ip": e.ip or "—",
        "legal_basis": e.legal_basis or "—",
        "reason": e.reason or "—",
    }


@router.get("/admin/audit")
def audit_page(request: Request, page: str = "", db: Session = Depends(get_db),
               user: User = Depends(AUDIT_ADMIN)):
    filters, errors = _audit_filters(request)
    _flash_all(request, errors)
    q = _audit_query(db, filters)
    total = q.count()
    total_pages = max(1, (total + AUDIT_PAGE_SIZE - 1) // AUDIT_PAGE_SIZE)
    try:
        page_num = int(page) if str(page).strip() else 1
    except ValueError:
        page_num = 1
    page_num = min(max(1, page_num), total_pages)
    events = (
        q.order_by(AuditEvent.id.desc())
        .offset((page_num - 1) * AUDIT_PAGE_SIZE)
        .limit(AUDIT_PAGE_SIZE)
        .all()
    )
    rows = [_audit_row(e) for e in events]
    return render(
        request,
        "admin/audit.html",
        rows=rows,
        total=total,
        page=page_num,
        total_pages=total_pages,
        filters=filters["raw"],
        base_qs=_audit_filter_qs(filters["raw"]),
        is_superadmin=user.role == "superadmin",
    )


def _audit_csv_response(request: Request, db: Session, user: User) -> Response:
    filters, _errors = _audit_filters(request)
    events = _audit_query(db, filters).order_by(AuditEvent.id.desc()).all()
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([
        "id", "at_utc", "at_msk", "actor_public_id", "actor_role", "action",
        "object_type", "object_public_id", "related_ids", "before", "after",
        "ip", "legal_basis", "reason",
    ])
    for e in events:
        at_u = as_utc(e.at)
        writer.writerow([
            e.id,
            at_u.strftime("%Y-%m-%dT%H:%M:%SZ") if at_u else "",
            at_u.astimezone(MSK).strftime("%Y-%m-%dT%H:%M:%S+03:00") if at_u else "",
            e.actor_public_id or "",
            e.actor_role or "",
            e.action,
            e.object_type,
            e.object_public_id or "",
            json.dumps(list(e.related_ids or []), ensure_ascii=False),
            json.dumps(e.before, ensure_ascii=False) if e.before is not None else "",
            json.dumps(e.after, ensure_ascii=False) if e.after is not None else "",
            e.ip or "",
            e.legal_basis or "",
            e.reason or "",
        ])
    content = "\ufeff" + buf.getvalue()
    active_filters = {k: v for k, v in filters["raw"].items() if v}
    audit(
        db, user, "audit.export", "audit", None,
        request=request,
        related_ids=[],
        after={
            **active_filters,
            "filters": active_filters,
            "rows": len(events),
        },
    )
    db.commit()
    return Response(
        content=content.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="audit.csv"'},
    )


@router.get("/admin/audit.csv")
def audit_csv(request: Request, db: Session = Depends(get_db),
              user: User = Depends(SUPERADMIN)):
    return _audit_csv_response(request, db, user)


@router.get("/admin/audit/export.csv")
def audit_export_csv(request: Request, db: Session = Depends(get_db),
                     user: User = Depends(SUPERADMIN)):
    return _audit_csv_response(request, db, user)


# =============================================================================
# НАСТРОЙКИ
# =============================================================================
def _parse_setting_int(raw, key: str) -> tuple[int | None, str | None]:
    s = str(raw if raw is not None else "").strip()
    if not s or not (s.lstrip("-").isdigit()):
        return None, f"Настройка «{key}»: ожидается целое число."
    try:
        value = int(s)
    except ValueError:
        return None, f"Настройка «{key}»: ожидается целое число."
    lo, hi = INT_BOUNDS.get(key, (0, 10**9))
    if not (lo <= value <= hi):
        return None, f"Настройка «{key}»: допустимое значение от {lo} до {hi}."
    return value, None


def _parse_template_payload(raw) -> tuple[dict | None, str | None]:
    """Разобрать JSON-словарь шаблонов писем."""
    if isinstance(raw, dict):
        data = raw
    else:
        text = str(raw or "").strip()
        if not text:
            return {}, None
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            return None, "Шаблоны писем: некорректный JSON."
    if not isinstance(data, dict):
        return None, "Шаблоны писем: ожидается JSON-объект."
    out: dict[str, str] = {}
    for key, value in data.items():
        if key not in TEMPLATE_KEYS:
            return None, f"Шаблоны писем: неизвестный ключ «{key}»."
        val = str(value or "").strip()
        if not val:
            return None, f"Шаблоны писем: пустой шаблон «{key}»."
        if len(val) > MAX_TEMPLATE_LEN:
            return None, f"Шаблоны писем: шаблон «{key}» длиннее {MAX_TEMPLATE_LEN} символов."
        out[key] = val
    return out, None


def _template_bracket_key(key: str) -> str | None:
    """Поддержать имена полей вида notification_templates[listing_published]."""
    for prefix in ("notification_templates[", "email_templates[", "templates_email[",
                   "templates[", "template["):
        if key.startswith(prefix) and key.endswith("]"):
            tk = key[len(prefix):-1]
            if tk in TEMPLATE_KEYS:
                return tk
    return None


@router.get("/admin/settings")
def settings_page(request: Request, db: Session = Depends(get_db),
                  user: User = Depends(SUPERADMIN)):
    values = {k: get_setting(db, k) for k in EDITABLE_SETTINGS}
    templates = get_setting(db, "notification_templates") or {}
    consents = (
        db.query(ConsentVersion)
        .order_by(ConsentVersion.kind.asc(), ConsentVersion.published_at.desc(), ConsentVersion.id.desc())
        .all()
    )
    current_consents = {}
    for kind in CONSENT_KINDS:
        current_consents[kind] = next(
            (c for c in consents if c.kind == kind and c.is_current), None
        )
    return render(
        request,
        "admin/settings.html",
        values=values,
        int_keys=INT_KEYS,
        string_keys=STRING_KEYS,
        int_bounds=INT_BOUNDS,
        template_keys=TEMPLATE_KEYS,
        templates=templates,
        hints=SETTING_HINTS,
        defaults=DEFAULTS,
        consent_kinds=CONSENT_KINDS,
        consent_labels=CONSENT_LABELS,
        current_consents=current_consents,
        consent_history=consents,
    )


@router.post("/admin/settings", dependencies=[Depends(csrf_protect)])
async def settings_update(request: Request, db: Session = Depends(get_db),
                          user: User = Depends(SUPERADMIN)):
    form = await request.form()
    errors: list[str] = []
    updates: dict = {}
    template_updates: dict[str, str] = {}
    body_fields = {k: v for k, v in form.items() if k != "csrf_token"}
    for key, raw in body_fields.items():
        if key in INT_KEYS:
            value, err = _parse_setting_int(raw, key)
            if err:
                errors.append(err)
            else:
                updates[key] = value
        elif key in STRING_KEYS:
            s = str(raw or "").strip()
            if not s:
                errors.append(f"Настройка «{key}» не может быть пустой.")
            elif len(s) > MAX_STRING_SETTING:
                errors.append(f"Настройка «{key}» длиннее {MAX_STRING_SETTING} символов.")
            else:
                updates[key] = s
        elif key in ("notification_templates", "email_templates", "templates_email"):
            parsed, err = _parse_template_payload(raw)
            if err:
                errors.append(err)
            else:
                template_updates.update(parsed or {})
        elif key.startswith("template_") and key[len("template_"):] in TEMPLATE_KEYS:
            tk = key[len("template_"):]
            val = str(raw or "").strip()
            if not val:
                errors.append(f"Шаблон письма «{tk}» не может быть пустым.")
            elif len(val) > MAX_TEMPLATE_LEN:
                errors.append(f"Шаблон письма «{tk}» длиннее {MAX_TEMPLATE_LEN} символов.")
            else:
                template_updates[tk] = val
        elif key.startswith("notification_templates.") and key.split(".", 1)[1] in TEMPLATE_KEYS:
            tk = key.split(".", 1)[1]
            val = str(raw or "").strip()
            if not val:
                errors.append(f"Шаблон письма «{tk}» не может быть пустым.")
            elif len(val) > MAX_TEMPLATE_LEN:
                errors.append(f"Шаблон письма «{tk}» длиннее {MAX_TEMPLATE_LEN} символов.")
            else:
                template_updates[tk] = val
        elif _template_bracket_key(key) is not None:
            tk = _template_bracket_key(key)
            val = str(raw or "").strip()
            if not val:
                errors.append(f"Шаблон письма «{tk}» не может быть пустым.")
            elif len(val) > MAX_TEMPLATE_LEN:
                errors.append(f"Шаблон письма «{tk}» длиннее {MAX_TEMPLATE_LEN} символов.")
            else:
                template_updates[tk] = val
        else:
            errors.append(f"Недопустимый ключ настройки: «{key}». Редактируются только разрешённые настройки.")
    if errors:
        _flash_all(request, errors)
        return _redirect("/admin/settings")

    before: dict = {}
    after: dict = {}
    for key, value in updates.items():
        current = get_setting(db, key)
        if current != value:
            before[key] = current
            after[key] = value
            set_setting(db, key, value, actor=user)
    if template_updates:
        current_templates = dict(get_setting(db, "notification_templates") or {})
        new_templates = dict(current_templates)
        for tk, tv in template_updates.items():
            new_templates[tk] = tv
        if new_templates != current_templates:
            before["notification_templates"] = current_templates
            after["notification_templates"] = new_templates
            set_setting(db, "notification_templates", new_templates, actor=user)
    if not after:
        db.rollback()
        add_flash(request, "info", "Настройки не изменены.")
        return _redirect("/admin/settings")
    audit(db, user, "settings.update", "setting", "settings", before=before, after=after,
          related_ids=sorted(after.keys()), request=request)
    db.commit()
    add_flash(request, "success", "Настройки сохранены.")
    return _redirect("/admin/settings")


@router.post("/admin/settings/docs", dependencies=[Depends(csrf_protect)])
async def settings_publish_consent(request: Request, db: Session = Depends(get_db),
                                   user: User = Depends(SUPERADMIN)):
    form = await request.form()
    kind = _text(form, "kind")
    version = _text(form, "version")
    title = _text(form, "title")
    body = str(form.get("body") or "").strip()
    errors: list[str] = []
    if kind not in CONSENT_KINDS:
        errors.append("Укажите направление согласия: rules, privacy или reward_terms.")
    if not version:
        errors.append("Укажите версию документа (например, 2.0).")
    elif len(version) > 40:
        errors.append("Версия документа слишком длинная (до 40 символов).")
    if not title:
        errors.append("Укажите заголовок документа.")
    elif len(title) > 240:
        errors.append("Заголовок документа длиннее 240 символов.")
    if not body:
        errors.append("Укажите текст документа.")
    if not errors:
        exists = (
            db.query(ConsentVersion)
            .filter(ConsentVersion.kind == kind, ConsentVersion.version == version)
            .first()
        )
        if exists is not None:
            errors.append(f"Версия «{version}» для «{CONSENT_LABELS.get(kind, kind)}» уже существует.")
    if errors:
        _flash_all(request, errors)
        return _redirect("/admin/settings")

    old_current = (
        db.query(ConsentVersion)
        .filter(ConsentVersion.kind == kind, ConsentVersion.is_current.is_(True))
        .order_by(ConsentVersion.id.desc())
        .first()
    )
    old_version = old_current.version if old_current is not None else None
    for row in (
        db.query(ConsentVersion)
        .filter(ConsentVersion.kind == kind, ConsentVersion.is_current.is_(True))
        .all()
    ):
        row.is_current = False
    new_version = ConsentVersion(
        kind=kind,
        version=version,
        title=title,
        body=body,
        is_current=True,
        published_by_id=user.id,
        published_at=now_utc(),
    )
    db.add(new_version)
    db.flush()
    audit(
        db, user, "consent.publish", "consent", f"{kind}:{version}",
        before={"current_version": old_version},
        after={"kind": kind, "version": version, "title": title},
        related_ids=[kind],
        request=request,
    )
    db.commit()
    add_flash(request, "success",
              f"Опубликована новая редакция «{CONSENT_LABELS.get(kind, kind)}»: {version}. "
              "Пользователи со старым согласием будут направлены на /consent.")
    return _redirect("/admin/settings")


# =============================================================================
# ДОСТУПЫ: ГРАНТЫ И ПРАВА АДМИНИСТРАТОРОВ
# =============================================================================
def _grant_rows(db: Session, grants: list[SensitiveAccessGrant], now: datetime) -> list[dict]:
    user_ids = {g.admin_id for g in grants} | {g.granted_by_id for g in grants}
    users = {u.id: u for u in db.query(User).filter(User.id.in_(user_ids)).all()} if user_ids else {}
    rows = []
    for g in grants:
        if g.revoked_at is not None:
            state, state_label = "revoked", "Отозван"
        elif g.expires_at <= now:
            state, state_label = "expired", "Истёк"
        else:
            state, state_label = "active", "Активен"
        admin = users.get(g.admin_id)
        granted_by = users.get(g.granted_by_id)
        rows.append({
            "id": g.id,
            "admin": admin.public_id if admin is not None else f"#{g.admin_id}",
            "admin_name": admin.name if admin is not None else "—",
            "scope": g.scope,
            "scope_label": GRANT_SCOPE_LABELS.get(g.scope, g.scope),
            "reason": g.reason,
            "granted_by": granted_by.public_id if granted_by is not None else f"#{g.granted_by_id}",
            "created_at": g.created_at,
            "expires_at": g.expires_at,
            "revoked_at": g.revoked_at,
            "state": state,
            "state_label": state_label,
        })
    return rows


@router.get("/admin/access")
def access_page(request: Request, db: Session = Depends(get_db),
                user: User = Depends(ACCESS_ANY)):
    is_super = user.role == "superadmin"
    q = db.query(SensitiveAccessGrant).order_by(SensitiveAccessGrant.id.desc())
    if not is_super:
        q = q.filter(SensitiveAccessGrant.admin_id == user.id)
    grants = q.all()
    now = now_utc()
    rows = _grant_rows(db, grants, now)

    admin_options: list[dict] = []
    admin_rows: list[dict] = []
    if is_super:
        admins = (
            db.query(User)
            .filter(User.role.in_(("admin", "superadmin")))
            .order_by(User.id.asc())
            .all()
        )
        perm_rows = {
            row.user_id: list(row.permissions or [])
            for row in db.query(AdminPermission).filter(
                AdminPermission.user_id.in_([a.id for a in admins])
            ).all()
        } if admins else {}
        for a in admins:
            is_super_user = a.role == "superadmin"
            perms = sorted(set(ADMIN_PERMS)) if is_super_user else sorted(set(perm_rows.get(a.id, [])))
            admin_rows.append({
                "id": a.id,
                "public_id": a.public_id,
                "name": a.name,
                "role": a.role,
                "role_label": ROLE_LABELS.get(a.role, a.role),
                "is_super": is_super_user,
                "permissions": set(perms),
                "permissions_list": perms,
                "perm_labels": [ADMIN_PERM_LABELS.get(p, p) for p in perms],
            })
            if a.role == "admin" and not a.is_blocked:
                admin_options.append({
                    "id": a.id,
                    "public_id": a.public_id,
                    "name": a.name,
                    "permissions": perms,
                })
    return render(
        request,
        "admin/access.html",
        rows=rows,
        is_super=is_super,
        admin_options=admin_options,
        admin_rows=admin_rows,
        scopes=GRANT_SCOPES,
        scope_labels=GRANT_SCOPE_LABELS,
        perms=ADMIN_PERMS,
        perm_labels=ADMIN_PERM_LABELS,
        now=now,
    )


def _parse_expiry(expires_raw: str, hours_raw: str) -> tuple[datetime | None, str | None]:
    now = now_utc()
    expires_raw = (expires_raw or "").strip()
    hours_raw = (hours_raw or "").strip()
    if expires_raw:
        try:
            if len(expires_raw) == 10:
                d = date.fromisoformat(expires_raw)
                dt = datetime(d.year, d.month, d.day, 23, 59, 59)
            else:
                dt = datetime.fromisoformat(expires_raw.replace("Z", "+00:00"))
                if dt.tzinfo is not None:
                    dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        except ValueError:
            return None, "Некорректный срок действия гранта (ожидается дата/время)."
        if dt <= now:
            return None, "Срок действия гранта должен быть в будущем."
        return dt, None
    if hours_raw:
        try:
            hours = float(hours_raw.replace(",", "."))
        except ValueError:
            return None, "Некорректная длительность гранта (часы)."
        if hours <= 0 or hours > 24 * 365 * 5:
            return None, "Длительность гранта должна быть положительной (часы)."
        return now + timedelta(hours=hours), None
    return None, "Укажите срок действия гранта (поле «expires_at» или «hours»)."


async def _grant_create(request: Request, db: Session, user: User) -> RedirectResponse:
    form = await request.form()
    scope = _text(form, "scope")
    admin_raw = _text(form, "admin_id")
    reason = _text(form, "reason")
    legal_basis = _text(form, "legal_basis")
    errors: list[str] = []
    if scope not in GRANT_SCOPES:
        errors.append("Недопустимая область доступа. Допустимы: " + ", ".join(GRANT_SCOPES) + ".")
    target = None
    if admin_raw:
        if admin_raw.isdigit():
            target = db.get(User, int(admin_raw))
        if target is None:
            target = db.query(User).filter(User.public_id == admin_raw).first()
    if target is None or target.role not in ("admin", "superadmin"):
        errors.append("Выберите администратора — получателя гранта.")
    if not reason:
        errors.append("Укажите причину (reason) выдачи гранта.")
    expires_at, exp_err = _parse_expiry(_text(form, "expires_at"), _text(form, "hours"))
    if exp_err:
        errors.append(exp_err)
    if errors:
        _flash_all(request, errors)
        return _redirect("/admin/access")
    grant = SensitiveAccessGrant(
        admin_id=target.id,
        scope=scope,
        reason=reason,
        granted_by_id=user.id,
        expires_at=expires_at,
    )
    db.add(grant)
    db.flush()
    audit(
        db, user, "sensitive.grant", "grant", f"GR-{grant.id}",
        related_ids=[target.public_id, scope],
        request=request,
        reason=reason,
        legal_basis=legal_basis or None,
        after={
            "admin_public_id": target.public_id,
            "scope": scope,
            "reason": reason,
            "expires_at": expires_at,
            "legal_basis": legal_basis or None,
        },
    )
    db.commit()
    add_flash(request, "success",
              f"Грант {GRANT_SCOPE_LABELS.get(scope, scope)} выдан администратору {target.public_id} "
              f"до {expires_at.strftime('%d.%m.%Y %H:%M UTC')}.")
    return _redirect("/admin/access")


@router.post("/admin/access", dependencies=[Depends(csrf_protect)])
async def access_grant_create(request: Request, db: Session = Depends(get_db),
                              user: User = Depends(SUPERADMIN)):
    return await _grant_create(request, db, user)


@router.post("/admin/access/grants", dependencies=[Depends(csrf_protect)])
async def access_grant_create_alias(request: Request, db: Session = Depends(get_db),
                                    user: User = Depends(SUPERADMIN)):
    return await _grant_create(request, db, user)


async def _grant_revoke(grant_id: int, request: Request, db: Session, user: User) -> RedirectResponse:
    grant = db.get(SensitiveAccessGrant, grant_id)
    if grant is None:
        raise HTTPException(status_code=404, detail="Грант не найден")
    form = await request.form()
    reason = _text(form, "reason")
    if not reason:
        add_flash(request, "error", "Укажите причину отзыва гранта.")
        return _redirect("/admin/access")
    if grant.revoked_at is not None:
        add_flash(request, "info", "Грант уже отозван.")
        return _redirect("/admin/access")
    target = db.get(User, grant.admin_id)
    now = now_utc()
    before = {"revoked_at": None, "expires_at": grant.expires_at, "scope": grant.scope}
    grant.revoked_at = now
    db.flush()
    audit(
        db, user, "sensitive.revoke", "grant", f"GR-{grant.id}",
        related_ids=[x for x in (target.public_id if target is not None else None, grant.scope) if x],
        request=request,
        reason=reason,
        before=before,
        after={
            "revoked_at": now,
            "revoked_by_public_id": user.public_id,
            "scope": grant.scope,
            "admin_public_id": target.public_id if target is not None else None,
        },
    )
    db.commit()
    add_flash(request, "success", f"Грант #{grant.id} отозван.")
    return _redirect("/admin/access")


@router.post("/admin/access/{grant_id}/revoke", dependencies=[Depends(csrf_protect)])
async def access_grant_revoke(grant_id: int, request: Request, db: Session = Depends(get_db),
                              user: User = Depends(SUPERADMIN)):
    return await _grant_revoke(grant_id, request, db, user)


@router.post("/admin/access/grants/{grant_id}/revoke", dependencies=[Depends(csrf_protect)])
async def access_grant_revoke_alias(grant_id: int, request: Request, db: Session = Depends(get_db),
                                    user: User = Depends(SUPERADMIN)):
    return await _grant_revoke(grant_id, request, db, user)


@router.post("/admin/access/admins", dependencies=[Depends(csrf_protect)])
async def access_admin_create(request: Request, db: Session = Depends(get_db),
                              user: User = Depends(SUPERADMIN)):
    form = await request.form()
    phone_raw = _text(form, "phone")
    name = _text(form, "name")
    password = str(form.get("password") or "")
    email = _text(form, "email") or None
    perms_raw = [str(p) for p in form.getlist("permissions")]
    errors: list[str] = []
    phone = None
    try:
        phone = normalize_phone(phone_raw)
    except ValueError as exc:
        errors.append(str(exc))
    if not name:
        errors.append("Укажите имя администратора.")
    elif len(name) > 160:
        errors.append("Имя администратора длиннее 160 символов.")
    if len(password) < 8:
        errors.append("Пароль администратора должен быть не короче 8 символов.")
    bad_perms = sorted({p for p in perms_raw if p not in ADMIN_PERMS})
    if bad_perms:
        errors.append("Неизвестные права администратора: " + ", ".join(bad_perms) + ".")
    if phone is not None:
        existing = db.query(User).filter(User.phone == phone).first()
        if existing is not None:
            errors.append("Пользователь с таким телефоном уже существует.")
    if errors:
        _flash_all(request, errors)
        return _redirect("/admin/access")
    try:
        password_hash = hash_password(password)
    except ValueError as exc:
        add_flash(request, "error", str(exc))
        return _redirect("/admin/access")
    new_admin = User(
        public_id=next_public_id(db, "staff"),
        role="admin",  # никогда не superadmin, даже если в форме передали другое
        phone=phone,
        email=email,
        password_hash=password_hash,
        name=name,
        phone_verified_at=now_utc(),
    )
    db.add(new_admin)
    db.flush()
    perms = sorted(set(perms_raw) & set(ADMIN_PERMS))
    db.add(AdminPermission(user_id=new_admin.id, permissions=perms, updated_by_id=user.id))
    db.flush()
    audit(
        db, user, "admin.grant", "user", new_admin.public_id,
        related_ids=[new_admin.public_id],
        request=request,
        after={"role": "admin", "permissions": perms},
    )
    db.commit()
    add_flash(request, "success", f"Администратор {new_admin.public_id} создан с правами: "
                                  f"{', '.join(ADMIN_PERM_LABELS.get(p, p) for p in perms) or 'нет прав'}.")
    return _redirect("/admin/access")


@router.post("/admin/access/admins/{target}/permissions", dependencies=[Depends(csrf_protect)])
async def access_admin_permissions(target: str, request: Request, db: Session = Depends(get_db),
                                   user: User = Depends(SUPERADMIN)):
    target_user = db.get(User, int(target)) if str(target).isdigit() else None
    if target_user is None:
        target_user = db.query(User).filter(User.public_id == target).first()
    if target_user is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    form = await request.form()
    perms_raw = [str(p) for p in form.getlist("permissions")]
    if target_user.role == "superadmin":
        add_flash(request, "error", "Нельзя менять права суперадминистратора.")
        return _redirect("/admin/access")
    if target_user.role != "admin":
        add_flash(request, "error", "Права можно менять только у администратора.")
        return _redirect("/admin/access")
    bad_perms = sorted({p for p in perms_raw if p not in ADMIN_PERMS})
    if bad_perms:
        _flash_all(request, ["Неизвестные права администратора: " + ", ".join(bad_perms) + "."])
        return _redirect("/admin/access")
    perms = sorted(set(perms_raw) & set(ADMIN_PERMS))
    row = db.query(AdminPermission).filter(AdminPermission.user_id == target_user.id).first()
    old_perms = sorted(set(row.permissions or [])) if row is not None else []
    if row is None:
        row = AdminPermission(user_id=target_user.id, permissions=perms, updated_by_id=user.id)
        db.add(row)
    else:
        row.permissions = perms
        row.updated_by_id = user.id
    db.flush()
    if old_perms != perms:
        audit(
            db, user, "admin.grant", "user", target_user.public_id,
            related_ids=[target_user.public_id],
            request=request,
            before={"permissions": old_perms},
            after={"permissions": perms},
        )
    db.commit()
    add_flash(request, "success" if old_perms != perms else "info",
              f"Права администратора {target_user.public_id} обновлены: "
              f"{', '.join(ADMIN_PERM_LABELS.get(p, p) for p in perms) or 'нет прав'}.")
    return _redirect("/admin/access")
