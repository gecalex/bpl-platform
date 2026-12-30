"""Дымовые проверки публичных страниц и регистрации."""
from __future__ import annotations

from tests.helpers import get_csrf, login, register


def test_public_pages_ok(client):
    for path in ("/", "/catalog", "/map", "/help", "/docs/rules", "/docs/privacy", "/docs/reward_terms",
                 "/register", "/login", "/forgot", "/healthz", "/api/listings", "/api/map"):
        r = client.get(path)
        assert r.status_code == 200, (path, r.status_code)


def test_register_agent_requires_all_consents(client):
    csrf = get_csrf(client, "/register")
    r = client.post("/register", data={
        "csrf_token": csrf, "role": "agent", "name": "Без Согласия", "phone": "+79990000011",
        "password": "password123", "password2": "password123",
    })
    assert r.status_code == 422
    assert "согласия" in r.text.lower()


def test_register_and_login_agent(client):
    register(client, role="agent", phone="+79990000012", name="Иван Агент", email="ivan@example.test")
    home = client.get("/agent/findings", follow_redirects=False)
    assert home.status_code == 200
    assert "Мои находки" in home.text
    client.post("/logout", data={"csrf_token": get_csrf(client)}, follow_redirects=False)
    login(client, "+79990000012")
    assert client.get("/agent/findings").status_code == 200


def test_customer_registration_creates_org(client):
    register(client, role="customer", phone="+79990000013", name="Пётр Заказчик",
             org_name="ООО Ромашка")
    r = client.get("/customer/profile")
    assert r.status_code == 200
    assert "ООО Ромашка" in r.text
