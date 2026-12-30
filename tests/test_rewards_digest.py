"""Тесты среза «Вознаграждения (просмотр) и дайджест».

Данные готовятся напрямую через SessionLocal (User/Organization/OrganizationMember/
Equipment/Listing/Finding/RewardClaim/RewardDecision/Subscription); доступ к
HTML — через TestClient с входом по телефону. Дайджест проверяется по outbox-файлу
``email.log``, таблицам Notification/AuditEvent и через CLI-подпроцесс.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import SessionLocal
from app.main import app
from app.models import (
    AuditEvent,
    Base,
    Equipment,
    Finding,
    Listing,
    Notification,
    Organization,
    OrganizationMember,
    RewardClaim,
    RewardDecision,
    Subscription,
    User,
)
from app.security import hash_password, normalize_phone
from app.services.digest import run_admin_overdue_digest, run_digest
from app.services.email import last_emails, outbox_path
from app.services.ids import next_public_id
from app.services.settings import set_setting
from app.timeutil import now_utc
from tests.helpers import accept_current_consents, login, make_admin

ROOT = Path(__file__).resolve().parent.parent

# Уникальные маркеры сумм: по ним проверяем, что скрытая сумма не утекает в HTML.
AMOUNT_1 = 543210
AMOUNT_2 = 135791
AMOUNT_3 = 246802

# PII агента, которое не должно попадать заказчику.
AGENT_SECRET_NAME = "Агент Секретный-Альфа"
AGENT_SECRET_PHONE = "+79990000411"
AGENT_SECRET_EMAIL = "agent.secret@example.test"
AGENT_SECRET_CONTACT = "звонить только через 8-800-СЕКРЕТ"

ORG1_NAME = "ООО Первое Лизинг Секрет"
ORG2_NAME = "ООО Второе Лизинг Секрет"


# ---------------------------------------------------------------------------
# Общие помощники
# ---------------------------------------------------------------------------
def _user(db, role: str, phone: str, name: str, *, email: str | None = None,
          contact_info: str | None = None) -> User:
    user = User(
        public_id=next_public_id(db, "agent" if role == "agent" else "staff"),
        role=role,
        phone=normalize_phone(phone),
        email=email,
        password_hash=hash_password("password123"),
        name=name,
        contact_info=contact_info,
        phone_verified_at=now_utc(),
    )
    db.add(user)
    db.flush()
    return user


@contextmanager
def _logged_in(phone: str):
    with TestClient(app) as client:
        login(client, phone)
        yield client


def _outbox_len() -> int:
    path = outbox_path()
    if not path.exists():
        return 0
    return len([ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()])


def _emails(offset: int = 0) -> list[dict]:
    path = outbox_path()
    if not path.exists():
        return []
    rows = [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return rows[offset:]


def _make_org(db, owner_role_phone: str, name: str, owner_name: str = "Владелец") -> tuple[Organization, User]:
    owner = _user(db, "customer", owner_role_phone, owner_name, email="owner@example.test")
    org = Organization(public_id=next_public_id(db, "organization"), name=name)
    db.add(org)
    db.flush()
    db.add(OrganizationMember(public_id=owner.public_id, organization_id=org.id,
                              user_id=owner.id, role="owner"))
    db.flush()
    accept_current_consents(db, owner)
    return org, owner


def _add_member(db, org: Organization, phone: str, role: str, *, view_reward_amounts: bool = False,
                name: str = "Сотрудник") -> User:
    user = _user(db, "customer", phone, name, email=f"{role}@example.test")
    db.add(OrganizationMember(public_id=user.public_id, organization_id=org.id,
                              user_id=user.id, role=role,
                              view_reward_amounts=view_reward_amounts))
    db.flush()
    accept_current_consents(db, user)
    return user


def _add_agent(db, phone: str, name: str, email: str, contact_info: str | None = None) -> User:
    user = _user(db, "agent", phone, name, email=email, contact_info=contact_info)
    accept_current_consents(db, user)
    return user


def _add_listing(db, org: Organization, owner: User, *, title: str, public_title: str,
                 region: str = "moscow", published_at=None, status: str = "published") -> Listing:
    equipment = Equipment(
        public_id=next_public_id(db, "equipment"),
        organization_id=org.id,
        category="Экскаваторы",
        brand="JCB",
        model="3CX",
        year=2021,
        region=region,
    )
    db.add(equipment)
    db.flush()
    listing = Listing(
        public_id=next_public_id(db, "listing"),
        organization_id=org.id,
        equipment_id=equipment.id,
        created_by_id=owner.id,
        status=status,
        title=title,
        public_title=public_title,
        reward_terms="50 000 ₽ после подтверждения",
        published_at=published_at if published_at is not None else now_utc(),
    )
    db.add(listing)
    db.flush()
    return listing


def _add_finding(db, listing: Listing, agent: User, *, status: str = "transferred",
                 created_at=None) -> Finding:
    finding = Finding(
        public_id=next_public_id(db, "finding"),
        listing_id=listing.id,
        agent_id=agent.id,
        status=status,
        description="Найдено возле промзоны",
        location_text="Промзона, въезд со стороны трассы",
        reliability_confirmed=True,
        server_time=created_at or now_utc(),
        created_at=created_at or now_utc(),
        idempotency_key=f"idem-{uuid.uuid4().hex[:12]}",
    )
    db.add(finding)
    db.flush()
    return finding


def _add_claim(db, finding: Finding, listing: Listing, org: Organization, agent: User,
               created_by: User, *, amount: int, status: str = "approved") -> RewardClaim:
    claim = RewardClaim(
        public_id=next_public_id(db, "reward"),
        finding_id=finding.id,
        listing_id=listing.id,
        organization_id=org.id,
        agent_id=agent.id,
        created_by_id=created_by.id,
        status=status,
        amount_rub=amount,
        conditions_confirmed_at=now_utc(),
    )
    db.add(claim)
    db.flush()
    return claim


def _add_decision(db, claim: RewardClaim, author: User, decision: str, *,
                  reason: str | None = None, document: str | None = None) -> RewardDecision:
    row = RewardDecision(
        claim_id=claim.id,
        author_id=author.id,
        decision=decision,
        reason=reason,
        document=document,
        created_at=now_utc(),
    )
    db.add(row)
    db.flush()
    return row


# ---------------------------------------------------------------------------
# Мир вознаграждений: две организации, три заявки, три агента/роли
# ---------------------------------------------------------------------------
def _rewards_world() -> dict:
    # make_admin открывает собственную сессию и коммитит: создаём админов до
    # основной пишущей транзакции, иначе SQLite отдаёт «database is locked».
    admin = make_admin(phone="+79990000490", role="admin",
                       permissions=["rewards", "findings"])
    superadmin = make_admin(phone="+79990000491", role="superadmin")

    with SessionLocal() as db:
        org1, owner1 = _make_org(db, "+79990000401", ORG1_NAME, "Владелец Первый")
        org2, owner2 = _make_org(db, "+79990000405", ORG2_NAME, "Владелец Второй")

        manager_no = _add_member(db, org1, "+79990000402", "manager", view_reward_amounts=False,
                                 name="Менеджер Без Сумм")
        observer_no = _add_member(db, org1, "+79990000403", "observer", view_reward_amounts=False,
                                  name="Наблюдатель Без Сумм")
        manager_view = _add_member(db, org1, "+79990000404", "manager", view_reward_amounts=True,
                                   name="Менеджер С Суммами")

        agent1 = _add_agent(db, AGENT_SECRET_PHONE, AGENT_SECRET_NAME, AGENT_SECRET_EMAIL,
                            contact_info=AGENT_SECRET_CONTACT)
        agent2 = _add_agent(db, "+79990000412", "Агент Второй", "agent2@example.test")

        # Уникальное имя админа, чтобы проверить, что заказчику уходит только публичный id.
        admin_row = db.get(User, admin.id)
        admin_row.name = "Админ Секретный-Бета"

        l1 = _add_listing(db, org1, owner1, title="Экскаватор-погрузчик JCB 3CX",
                          public_title="Экскаватор JCB на площадке", region="moscow")
        l2 = _add_listing(db, org1, owner1, title="Самосвал КамАЗ",
                          public_title="Самосвал на трассе", region="moscow")
        l3 = _add_listing(db, org2, owner2, title="Автокран Ивановец",
                          public_title="Автокран в Питере", region="spb")

        f1 = _add_finding(db, l1, agent1, status="transferred")
        f2 = _add_finding(db, l2, agent2, status="transferred")
        f3 = _add_finding(db, l3, agent2, status="transferred")

        c1 = _add_claim(db, f1, l1, org1, agent1, owner1, amount=AMOUNT_1, status="paid")
        c2 = _add_claim(db, f2, l2, org1, agent2, owner1, amount=AMOUNT_2, status="approved")
        c3 = _add_claim(db, f3, l3, org2, agent2, owner2, amount=AMOUNT_3, status="claimed")

        _add_decision(db, c1, admin, "approved", reason="Находка подтверждена",
                      document="Акт A-1")
        _add_decision(db, c1, admin, "paid", reason="Выплата по реквизитам",
                      document="ПП №77")
        _add_decision(db, c2, admin, "approved", reason="Согласовано без замечаний")

        db.commit()
        return {
            "org1": org1.id, "org2": org2.id,
            "owner1": {"id": owner1.id, "phone": owner1.phone, "public_id": owner1.public_id},
            "owner2": {"id": owner2.id, "phone": owner2.phone},
            "manager_no": {"phone": manager_no.phone},
            "observer_no": {"phone": observer_no.phone},
            "manager_view": {"phone": manager_view.phone},
            "agent1": {"id": agent1.id, "phone": agent1.phone, "public_id": agent1.public_id},
            "agent2": {"id": agent2.id, "phone": agent2.phone, "public_id": agent2.public_id},
            "admin": {"phone": admin.phone, "public_id": admin.public_id,
                      "name": "Админ Секретный-Бета"},
            "superadmin": {"phone": superadmin.phone, "public_id": superadmin.public_id},
            "c1": {"rw": c1.public_id}, "c2": {"rw": c2.public_id}, "c3": {"rw": c3.public_id},
            "f1": {"fd": f1.public_id}, "f2": {"fd": f2.public_id}, "f3": {"fd": f3.public_id},
            "l1": {"pl": l1.public_id}, "l2": {"pl": l2.public_id}, "l3": {"pl": l3.public_id},
        }


# ===========================================================================
# 1. Страницы вознаграждений
# ===========================================================================
def test_rewards_guest_redirects_to_login():
    with TestClient(app) as client:
        r = client.get("/rewards", follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"].startswith("/login")
        r = client.get("/rewards/RW-000001", follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"].startswith("/login")


def test_agent_sees_only_own_claims_and_conditions():
    w = _rewards_world()
    with _logged_in(w["agent1"]["phone"]) as c:
        r = c.get("/rewards")
        assert r.status_code == 200
        assert w["c1"]["rw"] in r.text
        assert w["f1"]["fd"] in r.text
        assert str(AMOUNT_1) in r.text
        assert "50 000 ₽ после подтверждения" in r.text
        # чужие заявки (другого агента и другой организации) не видны
        assert w["c2"]["rw"] not in r.text
        assert w["c3"]["rw"] not in r.text
        # агент не видит данных организации
        assert ORG1_NAME not in r.text
        assert ORG2_NAME not in r.text

        d = c.get(f"/rewards/{w['c1']['rw']}")
        assert d.status_code == 200
        assert str(AMOUNT_1) in d.text
        assert f"/agent/findings/{w['f1']['fd']}" in d.text
        assert f"/catalog/{w['l1']['pl']}" in d.text
        assert ORG1_NAME not in d.text
        assert ORG2_NAME not in d.text

        # чужие заявки в детали — 404 (не раскрываем существование)
        assert c.get(f"/rewards/{w['c2']['rw']}").status_code == 404
        assert c.get(f"/rewards/{w['c3']['rw']}").status_code == 404
        assert c.get("/rewards/RW-999999").status_code == 404


def test_customer_owner_sees_org_claims_amounts_and_no_agent_pii():
    w = _rewards_world()
    with _logged_in(w["owner1"]["phone"]) as c:
        r = c.get("/rewards")
        assert r.status_code == 200
        assert w["c1"]["rw"] in r.text
        assert w["c2"]["rw"] in r.text
        assert str(AMOUNT_1) in r.text
        assert str(AMOUNT_2) in r.text
        # заявка чужой организации не видна
        assert w["c3"]["rw"] not in r.text
        assert str(AMOUNT_3) not in r.text
        assert ORG2_NAME not in r.text
        # никаких PII агента
        for marker in (AGENT_SECRET_NAME, AGENT_SECRET_PHONE, AGENT_SECRET_EMAIL,
                       AGENT_SECRET_CONTACT):
            assert marker not in r.text

        d = c.get(f"/rewards/{w['c1']['rw']}")
        assert d.status_code == 200
        assert str(AMOUNT_1) in d.text
        assert "Сумма скрыта" not in d.text
        assert f"/customer/listings/{w['l1']['pl']}/results" in d.text
        assert f"/catalog/{w['l1']['pl']}" in d.text
        # история решений: вид, причина, документ, дата, админ (только публичный номер)
        assert "Согласовано" in d.text
        assert "Выплачено" in d.text
        assert "Находка подтверждена" in d.text
        assert "Акт A-1" in d.text
        assert "Выплата по реквизитам" in d.text
        assert "ПП №77" in d.text
        assert w["admin"]["public_id"] in d.text
        assert w["admin"]["name"] not in d.text
        # PII агента заказчику не показывается
        for marker in (AGENT_SECRET_NAME, AGENT_SECRET_PHONE, AGENT_SECRET_EMAIL,
                       AGENT_SECRET_CONTACT):
            assert marker not in d.text
        # чужая заявка — 404
        assert c.get(f"/rewards/{w['c3']['rw']}").status_code == 404
        assert c.get("/rewards/RW-999999").status_code == 404


@pytest.mark.parametrize("who", ["manager_no", "observer_no"])
def test_staff_without_view_reward_amounts_sees_hidden_amount(who):
    w = _rewards_world()
    with _logged_in(w[who]["phone"]) as c:
        r = c.get("/rewards")
        assert r.status_code == 200
        assert w["c1"]["rw"] in r.text
        assert w["c2"]["rw"] in r.text
        assert "Сумма скрыта" in r.text
        assert str(AMOUNT_1) not in r.text
        assert str(AMOUNT_2) not in r.text

        d = c.get(f"/rewards/{w['c1']['rw']}")
        assert d.status_code == 200
        assert "Сумма скрыта" in d.text
        assert str(AMOUNT_1) not in d.text
        # история решений остаётся видна, но сумма в ней скрыта
        assert "Согласовано" in d.text
        assert "Выплачено" in d.text
        assert "Находка подтверждена" in d.text
        assert "Акт A-1" in d.text


def test_staff_with_view_reward_amounts_sees_amount():
    w = _rewards_world()
    with _logged_in(w["manager_view"]["phone"]) as c:
        r = c.get("/rewards")
        assert r.status_code == 200
        assert str(AMOUNT_1) in r.text
        assert str(AMOUNT_2) in r.text
        assert "Сумма скрыта" not in r.text

        d = c.get(f"/rewards/{w['c1']['rw']}")
        assert d.status_code == 200
        assert str(AMOUNT_1) in d.text
        assert "Сумма скрыта" not in d.text
        assert "Акт A-1" in d.text


@pytest.mark.parametrize("who", ["admin", "superadmin"])
def test_admin_redirected_from_rewards_to_admin(who):
    w = _rewards_world()
    with _logged_in(w[who]["phone"]) as c:
        r = c.get("/rewards", follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/admin/rewards"
        d = c.get(f"/rewards/{w['c1']['rw']}", follow_redirects=False)
        assert d.status_code == 303
        assert d.headers["location"] == f"/admin/rewards/{w['c1']['rw']}"


# ===========================================================================
# 2. Дайджест подписок
# ===========================================================================
def _digest_base(db):
    return _make_org(db, "+79990000501", "ООО Дайджест", "Владелец Дайджеста")


def _add_subscriber(db, phone: str, *, email: str, regions: list[str],
                    frequency: str = "daily", confirmed: bool = True,
                    unsubscribed_at=None) -> tuple[User, Subscription]:
    user = _user(db, "agent", phone, f"Подписчик {phone}", email=email or None)
    accept_current_consents(db, user)
    sub = Subscription(
        user_id=user.id,
        email=email,
        regions=list(regions),
        frequency=frequency,
        consent_confirmed=True,
        is_confirmed=confirmed,
        confirm_token=f"confirm-{uuid.uuid4().hex}",
        unsubscribe_token=f"unsub-{uuid.uuid4().hex}",
        confirmed_at=now_utc() if confirmed else None,
        unsubscribed_at=unsubscribed_at,
    )
    db.add(sub)
    db.flush()
    return user, sub


def test_digest_sends_only_to_confirmed_subscribed_with_own_frequency():
    now = now_utc()
    with SessionLocal() as db:
        org, owner = _digest_base(db)
        listing = _add_listing(db, org, owner, region="moscow",
                               published_at=now - timedelta(hours=1),
                               title="Свежий экскаватор",
                               public_title="Свежий экскаватор на площадке")
        pl = listing.public_id

        ok_user, ok_sub = _add_subscriber(db, "+79990000511", email="ok@example.test",
                                          regions=["moscow"])
        ok_token = ok_sub.unsubscribe_token
        _user_unconf, _sub_unconf = _add_subscriber(
            db, "+79990000512", email="unconf@example.test", regions=["moscow"], confirmed=False)
        _user_unsub, _sub_unsub = _add_subscriber(
            db, "+79990000513", email="unsub@example.test", regions=["moscow"],
            unsubscribed_at=now)
        _user_weekly, _sub_weekly = _add_subscriber(
            db, "+79990000514", email="weekly@example.test", regions=["moscow"],
            frequency="weekly")
        _user_noemail, _sub_noemail = _add_subscriber(
            db, "+79990000515", email="", regions=["moscow"])

        db.commit()
        before = _outbox_len()
        result = run_digest(db, "daily")
        db.commit()
        ok_user_id = ok_user.id

    assert result == {"emails": 1, "subscribers": 1, "listings": 1, "period": "daily"}

    sent = _emails(before)
    assert len(sent) == 1
    mail = sent[0]
    assert mail["to"] == "ok@example.test"
    assert mail["template"] == "subscription_digest"
    # тема — из notification_templates["subscription_digest"] (bootstrap_defaults)
    assert mail["subject"] == "Новые объявления в ваших регионах"
    assert f"http://testserver/catalog/{pl}" in mail["body"]
    assert f"http://testserver/unsubscribe/{ok_token}" in mail["body"]

    # письмо реально в outbox и читается через last_emails
    assert any(e["to"] == "ok@example.test" and e["template"] == "subscription_digest"
               for e in last_emails(50))

    with SessionLocal() as db:
        notes = db.query(Notification).filter(Notification.kind == "digest").all()
        assert [n.user_id for n in notes] == [ok_user_id]
        audits = db.query(AuditEvent).filter(AuditEvent.action == "digest.send").all()
        assert len(audits) == 1
        event = audits[0]
        assert event.actor_id is None
        assert event.object_public_id == "daily"
        assert event.after == {"emails": 1, "subscribers": 1, "listings": 1, "period": "daily"}


def test_digest_regional_filter():
    now = now_utc()
    with SessionLocal() as db:
        org, owner = _digest_base(db)
        l_msk = _add_listing(db, org, owner, region="moscow",
                             published_at=now - timedelta(hours=1),
                             title="Москва новая", public_title="Москва новая")
        l_spb = _add_listing(db, org, owner, region="spb",
                             published_at=now - timedelta(hours=1),
                             title="Питер новая", public_title="Питер новая")
        _u_msk, s_msk = _add_subscriber(db, "+79990000521", email="msk@example.test",
                                        regions=["moscow"])
        # Регион подписки, которого нет среди новых объявлений, — письма не будет.
        _u_other, s_other = _add_subscriber(db, "+79990000522", email="other@example.test",
                                            regions=["krasnodar"])
        _u_all, s_all = _add_subscriber(db, "+79990000523", email="all@example.test",
                                        regions=[])
        db.commit()
        msk_pl, spb_pl = l_msk.public_id, l_spb.public_id
        before = _outbox_len()
        result = run_digest(db, "daily")
        db.commit()

    assert result == {"emails": 2, "subscribers": 3, "listings": 2, "period": "daily"}
    sent = _emails(before)
    by_to = {m["to"]: m for m in sent}
    assert set(by_to) == {"msk@example.test", "all@example.test"}
    # московская подписка получает только московское объявление
    assert msk_pl in by_to["msk@example.test"]["body"]
    assert spb_pl not in by_to["msk@example.test"]["body"]
    # пустой список регионов — все регионы
    all_body = by_to["all@example.test"]["body"]
    assert msk_pl in all_body and spb_pl in all_body
    # подписка на регион без новых объявлений письма не получила
    assert "other@example.test" not in by_to


def test_digest_window_daily_vs_weekly():
    now = now_utc()
    with SessionLocal() as db:
        org, owner = _digest_base(db)
        old = _add_listing(db, org, owner, region="moscow",
                           published_at=now - timedelta(days=2),
                           title="Позавчерашнее объявление",
                           public_title="Позавчерашнее объявление")
        _u_daily, _s_daily = _add_subscriber(db, "+79990000531", email="daily@example.test",
                                             regions=["moscow"], frequency="daily")
        _u_weekly, _s_weekly = _add_subscriber(db, "+79990000532", email="weekly@example.test",
                                               regions=["moscow"], frequency="weekly")
        db.commit()
        old_pl = old.public_id

        # daily: 24 часа — объявление старше окна, писем нет
        before_daily = _outbox_len()
        daily = run_digest(db, "daily")
        db.commit()
        assert daily == {"emails": 0, "subscribers": 1, "listings": 0, "period": "daily"}
        assert _emails(before_daily) == []

        # weekly: 7 дней — объявление в окне
        before_weekly = _outbox_len()
        weekly = run_digest(db, "weekly")
        db.commit()
        assert weekly == {"emails": 1, "subscribers": 1, "listings": 1, "period": "weekly"}
        sent = _emails(before_weekly)
        assert len(sent) == 1
        assert sent[0]["to"] == "weekly@example.test"
        assert old_pl in sent[0]["body"]


def test_digest_no_new_listings_sends_nothing():
    now = now_utc()
    with SessionLocal() as db:
        org, owner = _digest_base(db)
        _add_listing(db, org, owner, region="moscow",
                     published_at=now - timedelta(days=3),
                     title="Старое объявление", public_title="Старое объявление")
        _add_subscriber(db, "+79990000541", email="sub@example.test", regions=["moscow"])
        db.commit()
        before = _outbox_len()
        result = run_digest(db, "daily")
        db.commit()

    assert result == {"emails": 0, "subscribers": 1, "listings": 0, "period": "daily"}
    assert _emails(before) == []
    with SessionLocal() as db:
        assert db.query(Notification).filter(Notification.kind == "digest").count() == 0
        assert db.query(AuditEvent).filter(AuditEvent.action == "digest.send").count() == 1


def test_digest_subject_from_settings_and_fallback():
    now = now_utc()
    with SessionLocal() as db:
        org, owner = _digest_base(db)
        _add_listing(db, org, owner, region="moscow",
                     published_at=now - timedelta(hours=1),
                     title="Объявление", public_title="Объявление")
        _add_subscriber(db, "+79990000551", email="subj@example.test", regions=["moscow"])

        set_setting(db, "notification_templates", {"subscription_digest": "Своя тема дайджеста"})
        db.commit()
        before = _outbox_len()
        run_digest(db, "daily")
        db.commit()
        assert _emails(before)[0]["subject"] == "Своя тема дайджеста"

        # ключа нет — дефолт «Новые объявления на БПЛ»
        set_setting(db, "notification_templates", {})
        db.commit()
        before2 = _outbox_len()
        run_digest(db, "daily")
        db.commit()
        assert _emails(before2)[0]["subject"] == "Новые объявления на БПЛ"


def test_digest_unsubscribe_link_works_without_login():
    now = now_utc()
    with SessionLocal() as db:
        org, owner = _digest_base(db)
        _add_listing(db, org, owner, region="moscow",
                     published_at=now - timedelta(hours=1),
                     title="Объявление", public_title="Объявление")
        _u, sub = _add_subscriber(db, "+79990000561", email="unsub@example.test",
                                  regions=["moscow"])
        token = sub.unsubscribe_token
        db.commit()
        before = _outbox_len()
        run_digest(db, "daily")
        db.commit()
        body = _emails(before)[0]["body"]

    link = f"http://testserver/unsubscribe/{token}"
    assert link in body
    path = f"/unsubscribe/{token}"
    with TestClient(app) as anon:  # без входа
        r = anon.get(path)
        assert r.status_code == 200
        # после отписки повторный дайджест письма не шлёт
    with SessionLocal() as db:
        sub_db = db.query(Subscription).filter(Subscription.unsubscribe_token == token).one()
        assert sub_db.unsubscribed_at is not None
        assert sub_db.is_confirmed is False
        before2 = _outbox_len()
        result = run_digest(db, "daily")
        db.commit()
        assert result["emails"] == 0
        assert _emails(before2) == []


# ===========================================================================
# 3. Сводка админам по просроченным находкам
# ===========================================================================
def test_admin_overdue_digest_targets_old_open_findings_and_admins_with_findings_perm():
    now = now_utc()
    superadmin = make_admin(phone="+79990000590", role="superadmin")
    admin_findings = make_admin(phone="+79990000591", role="admin", permissions=["findings"])
    admin_orgs = make_admin(phone="+79990000592", role="admin", permissions=["orgs"])

    with SessionLocal() as db:
        for uid, mail in ((superadmin.id, "super@example.test"),
                          (admin_findings.id, "findings@example.test"),
                          (admin_orgs.id, "orgs@example.test")):
            db.get(User, uid).email = mail
        org, owner = _digest_base(db)
        listing = _add_listing(db, org, owner, region="moscow",
                               published_at=now - timedelta(days=10),
                               title="Старое объявление", public_title="Старое объявление")
        agent = _add_agent(db, "+79990000593", "Агент Дайджеста", "digest.agent@example.test")
        old_received = _add_finding(db, listing, agent, status="received",
                                    created_at=now - timedelta(hours=25))
        old_review = _add_finding(db, listing, agent, status="on_review",
                                  created_at=now - timedelta(hours=30))
        old_clar = _add_finding(db, listing, agent, status="clarification_requested",
                                created_at=now - timedelta(days=2))
        fresh = _add_finding(db, listing, agent, status="received",
                             created_at=now - timedelta(hours=1))
        old_closed = _add_finding(db, listing, agent, status="completed",
                                  created_at=now - timedelta(days=3))
        old_rejected = _add_finding(db, listing, agent, status="rejected",
                                    created_at=now - timedelta(days=3))
        db.commit()
        old_ids = [old_received.public_id, old_review.public_id, old_clar.public_id]
        ignored_ids = [fresh.public_id, old_closed.public_id, old_rejected.public_id]
        before = _outbox_len()
        result = run_admin_overdue_digest(db)
        db.commit()

    assert result == {"emails": 2, "findings": 3}
    sent = _emails(before)
    assert len(sent) == 2
    by_to = {m["to"]: m for m in sent}
    assert set(by_to) == {"super@example.test", "findings@example.test"}
    assert "orgs@example.test" not in by_to
    for mail in sent:
        assert mail["template"] == "admin_overdue"
        for fd in old_ids:
            assert fd in mail["body"]
            assert f"http://testserver/admin/cases/{fd}" in mail["body"]
        for fd in ignored_ids:
            assert fd not in mail["body"]

    with SessionLocal() as db:
        audits = db.query(AuditEvent).filter(AuditEvent.action == "digest.admin_overdue").all()
        assert len(audits) == 1
        assert audits[0].actor_id is None
        assert audits[0].after == {"emails": 2, "findings": 3}


def test_admin_overdue_digest_ignores_fresh_and_closed_findings():
    now = now_utc()
    make_admin(phone="+79990000594", role="superadmin")
    with SessionLocal() as db:
        org, owner = _digest_base(db)
        listing = _add_listing(db, org, owner, region="moscow",
                               published_at=now - timedelta(days=10),
                               title="Старое объявление", public_title="Старое объявление")
        agent = _add_agent(db, "+79990000595", "Агент Дайджеста 2", "digest2.agent@example.test")
        _add_finding(db, listing, agent, status="received", created_at=now - timedelta(hours=1))
        _add_finding(db, listing, agent, status="completed", created_at=now - timedelta(days=3))
        _add_finding(db, listing, agent, status="rejected", created_at=now - timedelta(days=3))
        db.commit()
        before = _outbox_len()
        result = run_admin_overdue_digest(db)
        db.commit()

    assert result == {"emails": 0, "findings": 0}
    assert _emails(before) == []


# ===========================================================================
# 4. CLI scripts/digest.py
# ===========================================================================
def _cli_env(tmp_path: Path) -> dict:
    env = os.environ.copy()
    env["BPL_DATA_DIR"] = str(tmp_path)
    env["BPL_PUBLIC_URL"] = "http://testserver"
    env["BPL_SECRET_KEY"] = "test-secret-key-not-for-prod"
    env.pop("DATABASE_URL", None)
    return env


def test_cli_digest_daily_on_isolated_db(tmp_path):
    """Отдельная БД в tmp_path: CLI сам создаёт схему, рассылает и печатает итог."""
    db_path = tmp_path / "bpl.sqlite3"
    engine = create_engine(f"sqlite:///{db_path}", future=True)
    Base.metadata.create_all(bind=engine)
    Local = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    now = now_utc()
    with Local() as db:
        owner = _user(db, "customer", "+79990000601", "Владелец CLI", email="cli.owner@example.test")
        org = Organization(public_id=next_public_id(db, "organization"), name="ООО CLI")
        db.add(org)
        db.flush()
        db.add(OrganizationMember(public_id=owner.public_id, organization_id=org.id,
                                  user_id=owner.id, role="owner"))
        db.flush()
        listing = _add_listing(db, org, owner, region="moscow",
                               published_at=now - timedelta(hours=1),
                               title="CLI объявление", public_title="CLI объявление")
        _u, sub = _add_subscriber(db, "+79990000611", email="cli.sub@example.test",
                                  regions=["moscow"])
        db.commit()
        pl = listing.public_id

    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "digest.py"), "--period", "daily"],
        cwd=str(ROOT), env=_cli_env(tmp_path), capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Дайджест daily" in proc.stdout
    assert "писем 1" in proc.stdout
    assert "подписок 1" in proc.stdout
    assert "новых объявлений 1" in proc.stdout
    assert "Traceback" not in proc.stderr

    log = tmp_path / "outbox" / "email.log"
    assert log.exists()
    mails = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(mails) == 1
    assert mails[0]["to"] == "cli.sub@example.test"
    assert mails[0]["template"] == "subscription_digest"
    assert f"http://testserver/catalog/{pl}" in mails[0]["body"]

    # --with-admin: печатает и сводку по просроченным находкам, exit 0
    proc2 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "digest.py"), "--period", "weekly",
         "--with-admin"],
        cwd=str(ROOT), env=_cli_env(tmp_path), capture_output=True, text=True, timeout=120,
    )
    assert proc2.returncode == 0, proc2.stderr
    assert "Дайджест weekly" in proc2.stdout
    assert "Просроченные находки" in proc2.stdout
