"""Тесты исправлений согласий: журнал аудита и время принятия (дефект 12)."""
from __future__ import annotations

from app.db import SessionLocal
from app.models import AuditEvent, ConsentAcceptance, ConsentVersion, User
from app.timeutil import fmt_both
from tests.helpers import get_csrf, register


def _user(phone: str) -> User:
    with SessionLocal() as db:
        return db.query(User).filter(User.phone == phone).one()


def _current_versions() -> dict[str, ConsentVersion]:
    with SessionLocal() as db:
        return {
            v.kind: v
            for v in db.query(ConsentVersion).filter(ConsentVersion.is_current.is_(True)).all()
        }


def test_register_writes_consent_audit_events(client):
    register(client, phone="+79990000301", name="Согласие Аудит")
    user = _user("+79990000301")
    versions = _current_versions()
    with SessionLocal() as db:
        acceptances = (
            db.query(ConsentAcceptance)
            .filter(ConsentAcceptance.user_id == user.id)
            .all()
        )
        assert len(acceptances) == len(versions) == 3
        assert {a.version_id for a in acceptances} == {v.id for v in versions.values()}
        events = (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "consent.accept", AuditEvent.actor_id == user.id)
            .all()
        )
        assert len(events) == 3
        by_kind = {}
        for e in events:
            assert e.object_type == "consent"
            assert e.actor_public_id == user.public_id
            after = e.after or {}
            kind = after.get("kind")
            assert kind in versions
            version = versions[kind]
            assert after.get("version") == version.version
            assert e.object_public_id == f"{kind}:{version.version}"
            assert after.get("accepted_at")
            by_kind[kind] = e
        assert set(by_kind) == {"rules", "privacy", "reward_terms"}


def test_consent_page_shows_accepted_version_and_time(client):
    register(client, phone="+79990000302", name="Согласие Время")
    user = _user("+79990000302")
    with SessionLocal() as db:
        rows = (
            db.query(ConsentAcceptance, ConsentVersion)
            .join(ConsentVersion, ConsentAcceptance.version_id == ConsentVersion.id)
            .filter(ConsentAcceptance.user_id == user.id)
            .all()
        )
        assert len(rows) == 3
        accepted_rows = [(acc, ver) for acc, ver in rows]
    r = client.get("/consent")
    assert r.status_code == 200
    html = r.text
    for acc, ver in accepted_rows:
        assert ver.version in html
        assert ver.title in html
        assert fmt_both(acc.accepted_at) in html
    assert "Принято:" in html
    assert "История принятых согласий" in html


def test_consent_post_new_version_records_audit_and_time(client):
    register(client, phone="+79990000303", name="Согласие Новая Редакция")
    user = _user("+79990000303")
    with SessionLocal() as db:
        old = (
            db.query(ConsentVersion)
            .filter(ConsentVersion.kind == "rules", ConsentVersion.is_current.is_(True))
            .one()
        )
        new = ConsentVersion(
            kind="rules", version="2.0", title="Правила платформы",
            body="Новая редакция правил.", is_current=True,
        )
        old.is_current = False
        db.add(new)
        db.commit()
        new_id = new.id

    # Страница согласий требует принять новую редакцию.
    r = client.get("/catalog", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/consent"
    r = client.get("/consent")
    assert r.status_code == 200
    assert f'name="agree_{new_id}"' in r.text
    assert "2.0" in r.text

    csrf = get_csrf(client, "/consent")
    r = client.post("/consent", data={"csrf_token": csrf, f"agree_{new_id}": "1"},
                    follow_redirects=False)
    assert r.status_code == 303

    with SessionLocal() as db:
        acc = db.query(ConsentAcceptance).filter(
            ConsentAcceptance.user_id == user.id,
            ConsentAcceptance.version_id == new_id,
        ).one()
        events = (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "consent.accept", AuditEvent.actor_id == user.id)
            .all()
        )
        # 3 согласия при регистрации + новое.
        assert len(events) == 4
        new_event = [
            e for e in events
            if e.object_public_id == "rules:2.0"
        ]
        assert len(new_event) == 1
        after = new_event[0].after or {}
        assert after.get("kind") == "rules"
        assert after.get("version") == "2.0"
        assert after.get("accepted_at")
        accepted_at = acc.accepted_at

    # На странице появилось время принятия новой редакции.
    r = client.get("/consent")
    assert r.status_code == 200
    assert fmt_both(accepted_at) in r.text
    assert "Принято:" in r.text

    # Повторная отправка уже принятого согласия не плодит события аудита.
    csrf = get_csrf(client, "/consent")
    r = client.post("/consent", data={"csrf_token": csrf, f"agree_{new_id}": "1"},
                    follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(AuditEvent).filter(
            AuditEvent.action == "consent.accept", AuditEvent.actor_id == user.id
        ).count() == 4
