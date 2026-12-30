"""Аутентификация: SMS-коды, восстановление, CSRF, согласия, сессия."""
from __future__ import annotations

from tests.helpers import get_csrf, login, post_form, register, user_by_phone
from app.db import SessionLocal
from app.models import AuditEvent, ConsentAcceptance, ConsentVersion, User
from app.security import normalize_phone
from app.services.sms import last_code_from_outbox


def test_phone_normalization():
    assert normalize_phone("8 (999) 000-00-01") == "+79990000001"
    assert normalize_phone("+7 999 000 00 01") == "+79990000001"
    assert normalize_phone("9990000001") == "+79990000001"
    import pytest
    with pytest.raises(ValueError):
        normalize_phone("12345")


def test_csrf_required_for_post(client):
    r = client.post("/login", data={"phone": "+79990000001", "password": "password123"})
    assert r.status_code == 400
    assert "CSRF" in r.text


def test_sms_wrong_codes_lock_then_correct_code_rejected(client):
    csrf = get_csrf(client, "/register")
    r = client.post("/register", data={
        "csrf_token": csrf, "role": "agent", "name": "Блок Тестов", "phone": "+79990000021",
        "password": "password123", "password2": "password123",
        "agree_rules": "1", "agree_privacy": "1", "agree_rewards": "1",
    }, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/verify"
    code = last_code_from_outbox("+79990000021", "register")
    assert code
    # 5 неверных попыток
    for i in range(5):
        c = get_csrf(client, "/verify")
        rr = client.post("/verify", data={"csrf_token": c, "code": "000000" if code != "000000" else "111111"},
                         follow_redirects=True)
        assert rr.status_code == 200
    # даже верный код теперь блокирован
    c = get_csrf(client, "/verify")
    rr = client.post("/verify", data={"csrf_token": c, "code": code}, follow_redirects=True)
    assert "много неверных" in rr.text.lower() or "повторите через" in rr.text.lower()
    with SessionLocal() as db:
        u = db.query(User).filter(User.phone == "+79990000021").one()
        assert u.phone_verified_at is None


def test_password_reset_flow(client):
    register(client, phone="+79990000022", name="Сброс Пароля", email="reset@example.test")
    client.post("/logout", data={"csrf_token": get_csrf(client)}, follow_redirects=False)
    assert get_csrf(client, "/login")
    c = get_csrf(client, "/forgot")
    r = client.post("/forgot", data={"csrf_token": c, "phone": "+79990000022"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/reset"
    code = last_code_from_outbox("+79990000022", "reset")
    assert code
    c = get_csrf(client, "/reset")
    r = client.post("/reset", data={"csrf_token": c, "phone": "+79990000022", "code": code,
                                    "password": "newpassword1", "password2": "newpassword1"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    # старый пароль не работает
    c = get_csrf(client, "/login")
    r = client.post("/login", data={"csrf_token": c, "phone": "+79990000022", "password": "password123"},
                    follow_redirects=True)
    assert "Неверный телефон или пароль" in r.text
    r = login(client, "+79990000022", "newpassword1")
    assert r.headers["location"].startswith("/agent")


def test_new_consent_version_redirects_to_consent(client):
    register(client, phone="+79990000023", name="Согласие Тестов")
    with SessionLocal() as db:
        old = db.query(ConsentVersion).filter(ConsentVersion.kind == "rules", ConsentVersion.is_current.is_(True)).one()
        new = ConsentVersion(kind="rules", version="2.0", title="Правила платформы", body="Новая редакция правил.", is_current=True)
        old.is_current = False
        db.add(new)
        db.commit()
    r = client.get("/catalog", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/consent"
    c = get_csrf(client, "/consent")
    r = client.post("/consent", data={"csrf_token": c, f"agree_{new.id}": "1"}, follow_redirects=False)
    assert r.status_code == 303
    assert client.get("/catalog", follow_redirects=False).status_code == 200
    with SessionLocal() as db:
        u = db.query(User).filter(User.phone == "+79990000023").one()
        acc = db.query(ConsentAcceptance).filter(ConsentAcceptance.user_id == u.id,
                                                ConsentAcceptance.version_id == new.id).first()
        assert acc is not None


def test_blocked_user_session_is_dropped(client):
    register(client, phone="+79990000024", name="Блок Сессии")
    with SessionLocal() as db:
        u = db.query(User).filter(User.phone == "+79990000024").one()
        u.is_blocked = True
        db.commit()
    r = client.get("/consent", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_login_audit_events(client):
    register(client, phone="+79990000025", name="Аудит Входа")
    client.post("/logout", data={"csrf_token": get_csrf(client)}, follow_redirects=False)
    login(client, "+79990000025")
    with SessionLocal() as db:
        actions = {e.action for e in db.query(AuditEvent).all()}
        assert "auth.register" in actions
        assert "auth.phone_verified" in actions
        assert "auth.login" in actions


def test_login_attempts_are_limited(client):
    """§6: ограничения попыток входа — после 5 неверных паролей вход временно блокируется."""
    register(client, phone="+79990000031", name="Лимит Входа")
    client.post("/logout", data={"csrf_token": get_csrf(client)}, follow_redirects=False)
    r = None
    for _ in range(5):
        c = get_csrf(client, "/login")
        r = client.post("/login", data={"csrf_token": c, "phone": "+79990000031",
                                        "password": "wrong-pass-1"}, follow_redirects=True)
    assert r is not None and "Слишком много неверных попыток входа" in r.text
    # Во время блокировки даже верный пароль отклоняется.
    c = get_csrf(client, "/login")
    r = client.post("/login", data={"csrf_token": c, "phone": "+79990000031",
                                    "password": "password123"}, follow_redirects=True)
    assert "Слишком много неверных попыток входа" in r.text
    rr = client.get("/agent/findings", follow_redirects=False)
    assert rr.status_code == 303 and rr.headers["location"].startswith("/login")
    with SessionLocal() as db:
        assert db.query(AuditEvent).filter(AuditEvent.action == "auth.login_failed").count() == 5
        assert db.query(AuditEvent).filter(AuditEvent.action == "auth.login_locked").count() >= 2

    # Успешный вход сбрасывает счётчик: 4 ошибки -> вход -> 1 ошибка -> вход снова работает.
    register(client, phone="+79990000032", name="Сброс Счётчика")
    client.post("/logout", data={"csrf_token": get_csrf(client)}, follow_redirects=False)
    for _ in range(4):
        c = get_csrf(client, "/login")
        client.post("/login", data={"csrf_token": c, "phone": "+79990000032",
                                    "password": "wrong-pass-1"}, follow_redirects=False)
    r = login(client, "+79990000032", "password123")
    assert r.headers["location"].startswith("/agent")
    client.post("/logout", data={"csrf_token": get_csrf(client)}, follow_redirects=False)
    c = get_csrf(client, "/login")
    r = client.post("/login", data={"csrf_token": c, "phone": "+79990000032",
                                    "password": "wrong-pass-1"}, follow_redirects=True)
    assert "Слишком много неверных попыток входа" not in r.text
    r = login(client, "+79990000032", "password123")
    assert r.headers["location"].startswith("/agent")
