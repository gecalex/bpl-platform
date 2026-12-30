"""Демо-ссылки подтверждения email и подписки на демо-стенде.

Требование (30.12.2026): заказчику не нужно читать ``email.log`` —
на демо-стенде ссылки подтверждения email в профиле агента и ссылки
подтверждения/отписки подписки показываются прямо на страницах в жёлтом блоке
«Демо-стенд». В production-режиме (``demo_mode=False``) блоков и ссылок нет.
"""
from __future__ import annotations

import re

from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import SessionLocal
from app.main import app
from app.models import Subscription, User
from tests.helpers import get_csrf, register

_EMAIL_CONFIRM_RX = re.compile(r'href="([^"]*/agent/email/confirm/[^"]+)"')
_SUB_CONFIRM_RX = re.compile(r'href="([^"]*/subscriptions/confirm/[^"]+)"')
_UNSUBSCRIBE_RX = re.compile(r'href="([^"]*/unsubscribe/[^"]+)"')


def _save_profile(client, *, email: str, name: str = "Демо Профиль") -> None:
    r = client.post(
        "/agent/profile",
        data={
            "csrf_token": get_csrf(client, "/agent/profile"),
            "name": name,
            "email": email,
            "contact_info": "Telegram: @demo_link",
            "home_region": "Москва",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303, (r.status_code, r.text[:300])
    assert r.headers["location"] == "/agent/profile"


def _request_subscription(client, *, email: str, regions: list[str]) -> None:
    r = client.post(
        "/agent/subscriptions",
        data={
            "csrf_token": get_csrf(client, "/agent/subscriptions"),
            "email": email,
            "regions": regions,
            "frequency": "daily",
            "consent_confirmed": "1",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303, (r.status_code, r.text[:300])
    assert r.headers["location"] == "/agent/subscriptions"


def test_profile_demo_email_confirm_link_and_confirm(client):
    register(client, role="agent", phone="+79990000021", name="Демо Профиль")
    _save_profile(client, email="demo-profile@example.test")

    page = client.get("/agent/profile")
    assert page.status_code == 200
    assert "не подтверждён" in page.text
    assert "Демо-стенд" in page.text
    assert "data-demo-email-link" in page.text
    assert "письмо не отправляется по-настоящему" in page.text
    assert "/agent/email/confirm/" in page.text
    m = _EMAIL_CONFIRM_RX.search(page.text)
    assert m, "демо-ссылка подтверждения email не показана на странице профиля"
    demo_url = m.group(1)

    # ссылка реально подтверждает email
    r = client.get(demo_url, follow_redirects=True)
    assert r.status_code == 200
    assert "Email подтверждён" in r.text
    assert "подтверждён" in r.text
    assert "data-demo-email-link" not in r.text
    assert "/agent/email/confirm/" not in r.text
    with SessionLocal() as db:
        u = db.query(User).filter(User.email == "demo-profile@example.test").one()
        assert u.email_verified_at is not None


def test_subscription_demo_confirm_and_unsubscribe_links(client):
    register(client, role="agent", phone="+79990000022", name="Демо Подписка")
    _request_subscription(client, email="demo-sub@example.test", regions=["moscow", "spb"])

    page = client.get("/agent/subscriptions")
    assert page.status_code == 200
    assert "ожидает подтверждения" in page.text
    assert "Демо-стенд" in page.text
    assert "data-demo-email-link" in page.text
    assert "письма не отправляются по-настоящему" in page.text
    assert "/subscriptions/confirm/" in page.text
    m_confirm = _SUB_CONFIRM_RX.search(page.text)
    assert m_confirm, "демо-ссылка подтверждения подписки не показана"
    confirm_url = m_confirm.group(1)
    m_unsub = _UNSUBSCRIBE_RX.search(page.text)
    assert m_unsub, "демо-ссылка отписки не показана"
    unsub_url = m_unsub.group(1)

    # подтверждение по демо-ссылке (залогиненный агент)
    r = client.get(confirm_url, follow_redirects=True)
    assert r.status_code == 200
    assert "Подписка активна" in r.text
    assert "data-demo-email-link" in r.text
    assert "/subscriptions/confirm/" not in r.text, "ссылка подтверждения должна исчезнуть"
    assert "/unsubscribe/" in r.text, "ссылка отписки должна остаться"
    with SessionLocal() as db:
        sub = db.query(Subscription).one()
        assert sub.is_confirmed is True
        assert sub.confirmed_at is not None

    # отписка отдельным неавторизованным клиентом по демо-ссылке
    with TestClient(app) as guest:
        r = guest.get(unsub_url)
        assert r.status_code == 200
        assert "Вы отписаны" in r.text
    with SessionLocal() as db:
        sub = db.query(Subscription).one()
        assert sub.unsubscribed_at is not None

    # на странице агента — статус «отписана», демо-блока больше нет
    page = client.get("/agent/subscriptions")
    assert "Подписка отписана" in page.text
    assert "data-demo-email-link" not in page.text
    assert "/subscriptions/confirm/" not in page.text
    assert "/unsubscribe/" not in page.text


def test_prod_mode_does_not_show_demo_email_links(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "demo_mode", False)
    register(client, role="agent", phone="+79990000023", name="Прод Режим")

    # профиль с неподтверждённым email
    _save_profile(client, email="prod-profile@example.test", name="Прод Режим")
    page = client.get("/agent/profile")
    assert page.status_code == 200
    assert "не подтверждён" in page.text
    assert "Демо-стенд" not in page.text
    assert "data-demo-email-link" not in page.text
    assert "/agent/email/confirm/" not in page.text

    # подписка в ожидании подтверждения
    _request_subscription(client, email="prod-sub@example.test", regions=["moscow"])
    page = client.get("/agent/subscriptions")
    assert page.status_code == 200
    assert "ожидает подтверждения" in page.text
    assert "Демо-стенд" not in page.text
    assert "data-demo-email-link" not in page.text
    assert "/subscriptions/confirm/" not in page.text
    assert "/unsubscribe/" not in page.text
