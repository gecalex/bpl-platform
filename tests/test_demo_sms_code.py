"""Демо-SMS: код подтверждения/восстановления показывается прямо на странице с пометкой «демо».

Требование (30.12.2026): заказчик не должен читать лог через CLI —
на демо-стенде код готов и подписан как демо. В production-режиме код не показывается.
"""
from __future__ import annotations

from app.config import get_settings
from app.services.sms import last_code_from_outbox
from tests.helpers import get_csrf, login, register


def _register_unverified(client, phone: str, role: str = "agent", name: str = "Демо Код") -> None:
    data = {
        "csrf_token": get_csrf(client, "/register"),
        "role": role,
        "name": name,
        "phone": phone,
        "email": "",
        "password": "password123",
        "password2": "password123",
        "agree_rules": "1",
        "agree_privacy": "1",
        "agree_rewards": "1",
    }
    if role == "customer":
        data["org_name"] = "ООО Демо-Код"
    r = client.post("/register", data=data, follow_redirects=False)
    assert r.status_code == 303, (r.status_code, r.text[:300])
    assert r.headers["location"].startswith("/verify")


def _code_block(html: str, code: str) -> bool:
    return f"<b>{code}</b>" in html


def test_verify_page_shows_demo_code_with_demo_mark(client):
    _register_unverified(client, "+79990000011")
    code = last_code_from_outbox("+79990000011", "register")
    assert code, "код не записался в outbox"
    page = client.get("/verify")
    assert page.status_code == 200
    assert "Демо-стенд" in page.text
    assert "SMS не отправляется" in page.text
    assert "data-demo-sms-code" in page.text
    assert _code_block(page.text, code), "код не показан на странице /verify"
    # код с этой страницы действительно принимается
    r = client.post(
        "/verify",
        data={"csrf_token": get_csrf(client, "/verify"), "code": code},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/agent/findings"


def test_verify_page_hides_code_while_input_locked(client):
    _register_unverified(client, "+79990000012")
    code = last_code_from_outbox("+79990000012", "register")
    assert code
    for _ in range(5):
        r = client.post(
            "/verify",
            data={"csrf_token": get_csrf(client, "/verify"), "code": "000000"},
            follow_redirects=False,
        )
        assert r.status_code == 303
    page = client.get("/verify")
    assert page.status_code == 200
    assert "data-demo-sms-code" in page.text
    assert "Действующего кода сейчас нет" in page.text
    assert not _code_block(page.text, code), "заблокированный код не должен показываться"


def test_reset_page_shows_demo_code_and_hides_it_after_use(client):
    register(client, role="agent", phone="+79990000013", name="Сброс Демо")
    csrf = get_csrf(client, "/")
    client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
    r = client.post(
        "/forgot",
        data={"csrf_token": get_csrf(client, "/forgot"), "phone": "+79990000013"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/reset"
    code = last_code_from_outbox("+79990000013", "reset")
    assert code, "reset-код не записался в outbox"
    page = client.get("/reset")
    assert page.status_code == 200
    assert "Демо-стенд" in page.text
    assert "data-demo-sms-code" in page.text
    assert _code_block(page.text, code), "reset-код не показан на странице /reset"
    r = client.post(
        "/reset",
        data={
            "csrf_token": get_csrf(client, "/reset"),
            "phone": "+79990000013",
            "code": code,
            "password": "newpassword1",
            "password2": "newpassword1",
        },
        follow_redirects=True,
    )
    assert r.status_code == 200
    assert "Пароль изменён" in r.text
    # после использования код больше не показывается (страница /reset без активного кода)
    page = client.get("/reset")
    assert "data-demo-sms-code" in page.text
    assert "Действующего кода сейчас нет" in page.text
    assert not _code_block(page.text, code)
    login(client, "+79990000013", "newpassword1")


def test_prod_mode_does_not_show_demo_code(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "demo_mode", False)
    page = client.get("/register")
    assert "На демо-стенде" not in page.text
    _register_unverified(client, "+79990000014")
    code = last_code_from_outbox("+79990000014", "register")
    assert code
    page = client.get("/verify")
    assert page.status_code == 200
    assert "Мы отправили SMS" in page.text
    assert "Демо-стенд" not in page.text
    assert "data-demo-sms-code" not in page.text
    assert not _code_block(page.text, code), "в prod-режиме код не должен показываться"
