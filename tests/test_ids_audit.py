"""Публичные ID, неизменяемость аудита, базовые сервисы."""
from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DatabaseError

from app.db import SessionLocal, engine
from app.models import AuditEvent, User
from app.services.audit import audit
from app.services.ids import next_public_id
from app.security import hash_password
from tests.helpers import make_admin


def test_public_ids_are_unique_and_increment():
    with SessionLocal() as db:
        a1 = next_public_id(db, "agent")
        a2 = next_public_id(db, "agent")
        l1 = next_public_id(db, "listing")
        f1 = next_public_id(db, "finding")
        r1 = next_public_id(db, "reward")
        assert a1 == "AG-000001" and a2 == "AG-000002"
        assert l1 == "PL-000001"
        assert f1 == "FD-000001"
        assert r1 == "RW-000001"
        # разные префиксы не влияют друг на друга
        assert next_public_id(db, "agent") == "AG-000003"
        db.rollback()


def test_audit_event_fields_and_append_only():
    with SessionLocal() as db:
        actor = User(public_id=next_public_id(db, "staff"), role="superadmin", phone="+79995550001",
                     email="a@example.test", password_hash=hash_password("password123"), name="Аудитор")
        db.add(actor)
        db.flush()
        e = audit(db, actor, "test.action", "listing", "PL-000001", before={"status": "draft"},
                  after={"status": "pending_moderation"}, related_ids=[1, "FD-000001"], ip="127.0.0.1",
                  reason="проверка")
        db.commit()
        assert e.at is not None and e.actor_public_id == actor.public_id
        assert e.before == {"status": "draft"} and e.after == {"status": "pending_moderation"}
        eid = e.id
    with SessionLocal() as db:
        ev = db.get(AuditEvent, eid)
        ev.action = "hacked"
        with pytest.raises(DatabaseError) as exc:
            db.commit()
        assert "append-only" in str(exc.value).lower()
        db.rollback()
    with SessionLocal() as db:
        ev = db.get(AuditEvent, eid)
        db.delete(ev)
        with pytest.raises(DatabaseError) as exc:
            db.commit()
        assert "append-only" in str(exc.value).lower()
        db.rollback()
    with engine.connect() as conn:
        with pytest.raises(DatabaseError):
            conn.execute(text("DELETE FROM audit_events"))
        conn.rollback()


def test_audit_survives_and_is_ordered():
    with SessionLocal() as db:
        admin = make_admin("+79995550002")
        audit(db, admin, "test.one", "finding", "FD-000001", request=None)
        audit(db, admin, "test.two", "finding", "FD-000002")
        db.commit()
        events = db.query(AuditEvent).filter(AuditEvent.action.like("test.%")).order_by(AuditEvent.id).all()
        assert [e.action for e in events] == ["test.one", "test.two"]
        assert all(e.legal_basis for e in events)
