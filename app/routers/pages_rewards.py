"""Вознаграждения: просмотр заявок агентом и заказчиком.

Правила доступа:
  * агент видит только свои заявки (RewardClaim.agent_id) и их условия;
  * заказчик — только заявки своей организации (RewardClaim.organization_id);
    сумма показывается лишь при праве ``ctx.can_view_rewards()`` (владелец или
    член организации с ``view_reward_amounts``), иначе выводится «Сумма скрыта»;
  * администратор/суперадминистратор уводится на /admin/rewards (303);
  * гость — на /login (через обработчик AuthRequired);
  * чужая заявка в детали отдаёт 404, чтобы не раскрывать её существование.

Заказчику не показываются имя/контакты агента; агенту — данные организации
(кроме публичного названия объявления).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth import AuthRequired, get_org_context, get_user
from app.constants import REWARD_STATUS_LABELS
from app.db import get_db
from app.models import RewardClaim, User
from app.templating import render

router = APIRouter()

ADMIN_ROLES = ("admin", "superadmin")
ROLE_AGENT = "agent"
ROLE_CUSTOMER = "customer"


def _listing_title(claim: RewardClaim) -> str:
    listing = claim.listing
    if listing is None:
        return ""
    return listing.public_title or listing.title


def _row(claim: RewardClaim, *, can_view_amounts: bool) -> dict:
    """Строка списка. Сумма не попадает в контекст шаблона, если права нет."""
    listing = claim.listing
    finding = claim.finding
    return {
        "public_id": claim.public_id,
        "fd": finding.public_id if finding is not None else "—",
        "pl": listing.public_id if listing is not None else "—",
        "listing_title": _listing_title(claim),
        "reward_terms": listing.reward_terms if listing is not None else None,
        "status": claim.status,
        "status_label": REWARD_STATUS_LABELS.get(claim.status, claim.status),
        "amount_rub": claim.amount_rub if can_view_amounts else None,
        "amount_hidden": not can_view_amounts,
        "created_at": claim.created_at,
        "url": f"/rewards/{claim.public_id}",
    }


@router.get("/rewards")
def rewards_list(request: Request, db: Session = Depends(get_db)):
    user = get_user(request)
    if user is None:
        raise AuthRequired()
    if user.role in ADMIN_ROLES:
        return RedirectResponse("/admin/rewards", status_code=303)

    if user.role == ROLE_AGENT:
        role = "agent"
        can_view_amounts = True
        claims = (
            db.query(RewardClaim)
            .filter(RewardClaim.agent_id == user.id)
            .order_by(RewardClaim.created_at.desc(), RewardClaim.id.desc())
            .all()
        )
    elif user.role == ROLE_CUSTOMER:
        ctx = get_org_context(request, db)
        role = "customer"
        can_view_amounts = ctx.can_view_rewards()
        claims = (
            db.query(RewardClaim)
            .filter(RewardClaim.organization_id == ctx.organization.id)
            .order_by(RewardClaim.created_at.desc(), RewardClaim.id.desc())
            .all()
        )
    else:
        raise HTTPException(status_code=404, detail="Страница не найдена")

    rows = [_row(c, can_view_amounts=can_view_amounts) for c in claims]
    return render(
        request,
        "rewards/list.html",
        rows=rows,
        role=role,
        can_view_rewards=can_view_amounts,
        statuses=REWARD_STATUS_LABELS,
    )


@router.get("/rewards/{rw_id}")
def reward_detail(rw_id: str, request: Request, db: Session = Depends(get_db)):
    user = get_user(request)
    if user is None:
        raise AuthRequired()
    if user.role in ADMIN_ROLES:
        return RedirectResponse(f"/admin/rewards/{rw_id}", status_code=303)

    claim = db.query(RewardClaim).filter(RewardClaim.public_id == rw_id).first()
    if claim is None:
        raise HTTPException(status_code=404, detail="Заявка не найдена")

    if user.role == ROLE_AGENT:
        if claim.agent_id != user.id:
            raise HTTPException(status_code=404, detail="Заявка не найдена")
        role = "agent"
        can_view_amounts = True
        finding_url = (
            f"/agent/findings/{claim.finding.public_id}" if claim.finding is not None else None
        )
    elif user.role == ROLE_CUSTOMER:
        ctx = get_org_context(request, db)
        if claim.organization_id != ctx.organization.id:
            raise HTTPException(status_code=404, detail="Заявка не найдена")
        role = "customer"
        can_view_amounts = ctx.can_view_rewards()
        finding_url = (
            f"/customer/listings/{claim.listing.public_id}/results"
            if claim.listing is not None else None
        )
    else:
        raise HTTPException(status_code=404, detail="Заявка не найдена")

    listing = claim.listing
    finding = claim.finding
    view = {
        "public_id": claim.public_id,
        "status": claim.status,
        "status_label": REWARD_STATUS_LABELS.get(claim.status, claim.status),
        "amount_rub": claim.amount_rub if can_view_amounts else None,
        "amount_hidden": not can_view_amounts,
        "created_at": claim.created_at,
        "conditions_confirmed_at": claim.conditions_confirmed_at,
        "paid_at": claim.paid_at,
        "finding_public_id": finding.public_id if finding is not None else "—",
        "finding_url": finding_url,
        "listing_public_id": listing.public_id if listing is not None else "—",
        "listing_title": _listing_title(claim),
        "listing_url": f"/catalog/{listing.public_id}" if listing is not None else None,
        "reward_terms": listing.reward_terms if listing is not None else None,
        # Публичный номер агента — только для самого агента; заказчику не отдаём.
        "agent_public_id": (
            claim.agent.public_id if role == "agent" and claim.agent is not None else None
        ),
    }

    decisions = []
    for d in claim.decisions or []:
        author = db.get(User, d.author_id) if d.author_id else None
        decisions.append({
            "at": d.created_at,
            "decision": d.decision,
            "decision_label": REWARD_STATUS_LABELS.get(d.decision, d.decision),
            "amount": claim.amount_rub if can_view_amounts else None,
            "amount_hidden": not can_view_amounts,
            "reason": d.reason,
            "document": d.document,
            # «Админ — без лишнего»: только публичный номер, без имени и контактов.
            "author": author.public_id if author is not None else "—",
        })

    return render(
        request,
        "rewards/detail.html",
        view=view,
        decisions=decisions,
        role=role,
        can_view_rewards=can_view_amounts,
    )
