"""Матрица переходов: запреты, причины, роли."""
from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models import Listing
from app.statuses import TransitionError, can_transition, seed_transitions, transition


class Dummy:
    def __init__(self, status):
        self.status = status


def test_seed_idempotent_and_matrix_present():
    with SessionLocal() as db:
        before = db.query(__import__("app.models", fromlist=["StatusTransition"]).StatusTransition).count()
        seed_transitions(db)
        after = db.query(__import__("app.models", fromlist=["StatusTransition"]).StatusTransition).count()
        assert before == after and before > 20


def test_invalid_transition_rejected():
    with SessionLocal() as db:
        with pytest.raises(TransitionError):
            can_transition(db, "listing", "draft", "published", ["owner"])
        with pytest.raises(TransitionError):
            can_transition(db, "finding", "received", "confirmed", ["owner"])
        # админ не может публиковать из черновика
        with pytest.raises(TransitionError):
            can_transition(db, "listing", "draft", "published", ["admin"])


def test_reason_required_for_return_and_reject():
    with SessionLocal() as db:
        with pytest.raises(TransitionError) as exc:
            can_transition(db, "listing", "pending_moderation", "returned", ["admin"], {})
        assert "reason" in str(exc.value)
        row = can_transition(db, "listing", "pending_moderation", "returned", ["admin"], {"reason": "мало данных"})
        assert row.to_status == "returned"
        with pytest.raises(TransitionError):
            can_transition(db, "finding", "on_review", "rejected", ["admin"], {})
        with pytest.raises(TransitionError):
            can_transition(db, "finding", "on_review", "rejected", ["agent"], {"reason": "x"})


def test_reward_paid_requires_document():
    with SessionLocal() as db:
        with pytest.raises(TransitionError):
            can_transition(db, "reward", "approved", "paid", ["admin"], {})
        row = can_transition(db, "reward", "approved", "paid", ["admin"], {"document": "п/п №1"})
        assert row.to_status == "paid"
        # агент не может двигать вознаграждение
        with pytest.raises(TransitionError):
            can_transition(db, "reward", "under_review", "approved", ["agent"], {})


def test_transition_mutates_and_owner_flow():
    with SessionLocal() as db:
        obj = Dummy("draft")
        transition(db, "listing", obj, "pending_moderation", ["owner"])
        assert obj.status == "pending_moderation"
        transition(db, "listing", obj, "returned", ["admin"], {"reason": "нужны фото"})
        assert obj.status == "returned"
        transition(db, "listing", obj, "pending_moderation", ["manager"])
        assert obj.status == "pending_moderation"
