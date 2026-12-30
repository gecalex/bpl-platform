"""Закрытые ветки обращения: по одной на сторону, создаются вместе с находкой."""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.constants import TICKET_AGENT_ADMIN, TICKET_CUSTOMER_ADMIN, TICKET_FLOW_LABELS
from app.models import Finding, Message, Ticket, User
from app.timeutil import now_utc


def ensure_tickets(db: Session, finding: Finding) -> tuple[Ticket, Ticket]:
    """Гарантировать две изолированные ветки: агент↔админ и заказчик↔админ."""
    existing = {t.flow: t for t in db.query(Ticket).filter(Ticket.finding_id == finding.id).all()}
    agent_ticket = existing.get(TICKET_AGENT_ADMIN)
    customer_ticket = existing.get(TICKET_CUSTOMER_ADMIN)
    title = finding.listing.public_title or finding.listing.title
    if agent_ticket is None:
        agent_ticket = Ticket(
            finding_id=finding.id,
            listing_id=finding.listing_id,
            flow=TICKET_AGENT_ADMIN,
            subject=f"Дело {finding.public_id} — {title}",
            created_by_id=finding.agent_id,
            status="open",
        )
        db.add(agent_ticket)
        db.flush()
    if customer_ticket is None:
        customer_ticket = Ticket(
            finding_id=finding.id,
            listing_id=finding.listing_id,
            flow=TICKET_CUSTOMER_ADMIN,
            subject=f"Дело {finding.public_id} — {title}",
            created_by_id=finding.agent_id,
            status="open",
        )
        db.add(customer_ticket)
        db.flush()
    return agent_ticket, customer_ticket


def ticket_for(db: Session, finding: Finding, flow: str) -> Ticket:
    ticket = db.query(Ticket).filter(Ticket.finding_id == finding.id, Ticket.flow == flow).first()
    if ticket is None:
        agent_t, customer_t = ensure_tickets(db, finding)
        ticket = agent_t if flow == TICKET_AGENT_ADMIN else customer_t
    return ticket


def add_message(db: Session, ticket: Ticket, author: User, body: str, *, kind: str = "user",
                is_copy: bool = False, source_message_id: int | None = None,
                approved_for_transfer: bool = False) -> Message:
    msg = Message(
        ticket_id=ticket.id,
        author_id=author.id if author else None,
        body=body,
        kind=kind,
        is_copy=is_copy,
        source_message_id=source_message_id,
        approved_for_transfer=approved_for_transfer,
        created_at=now_utc(),
    )
    db.add(msg)
    db.flush()
    return msg


def flow_label(flow: str) -> str:
    return TICKET_FLOW_LABELS.get(flow, flow)
