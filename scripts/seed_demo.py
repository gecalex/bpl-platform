#!/usr/bin/env python3
"""Демо-данные БПЛ для живого стенда: пользователи, организации, объявления, находки, заявка, подписка.

Запуск: .venv/bin/python scripts/seed_demo.py
Пароль всех демо-аккаунтов: demo12345 (только для локального стенда!).
Скрипт идемпотентен: если суперадминистратор уже есть, повторно ничего не создаёт.
"""
from __future__ import annotations

import io
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# Демо-фото: свободные лицензии (Wikimedia Commons), источники и авторы — scripts/seed_media/SOURCES.md
SEED_MEDIA = ROOT / "scripts" / "seed_media"

from PIL import Image  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db import SessionLocal  # noqa: E402
from app.models import (  # noqa: E402
    AdminPermission,
    AuditEvent,
    ConsentAcceptance,
    ConsentVersion,
    Equipment,
    Finding,
    FindingFile,
    Listing,
    Message,
    Notification,
    Organization,
    OrganizationMember,
    RewardClaim,
    Subscription,
    Ticket,
    User,
)
from app.normalize import normalize_identifier  # noqa: E402
from app.security import hash_password  # noqa: E402
from app.services.audit import audit  # noqa: E402
from app.services.files import validate_and_store  # noqa: E402
from app.services.ids import next_public_id  # noqa: E402
from app.services.tickets import ensure_tickets  # noqa: E402
from app.timeutil import now_utc  # noqa: E402

PASSWORD = "demo12345"
ADMIN_PHONE = "+79990000099"
OTHER_PHONES = ["+79990000098", "+79990000002", "+79990000003", "+79990000004",
                "+79990000001", "+79990000005"]


def _user(db: Session, *, role: str, phone: str, name: str, email: str) -> User:
    u = User(
        public_id=next_public_id(db, "agent" if role == "agent" else "staff"),
        role=role, phone=phone, email=email, password_hash=hash_password(PASSWORD),
        name=name, phone_verified_at=now_utc(), email_verified_at=now_utc(),
    )
    db.add(u)
    db.flush()
    return u


def _consents(db: Session, user: User) -> None:
    versions = db.query(ConsentVersion).filter(ConsentVersion.is_current.is_(True)).all()
    have = {a.version_id for a in db.query(ConsentAcceptance).filter(ConsentAcceptance.user_id == user.id)}
    for v in versions:
        if v.id not in have:
            db.add(ConsentAcceptance(user_id=user.id, version_id=v.id, accepted_at=now_utc(), ip="127.0.0.1"))


def _listing(db: Session, org: Organization, creator: User, *, title: str, category: str, brand: str,
             model: str, year: int, color: str, vin: str, factory: str, plate: str, region: str,
             reward: str, public_description: str, photo: str, published: bool = True,
             days_ago: int = 2) -> Listing:
    eq = Equipment(
        public_id=next_public_id(db, "equipment"), organization_id=org.id, category=category,
        brand=brand, model=model, year=year, color=color, vin=vin, factory_no=factory, plate=plate,
        region=region, vin_norm=normalize_identifier(vin), factory_norm=normalize_identifier(factory),
        plate_norm=normalize_identifier(plate),
    )
    db.add(eq)
    db.flush()
    published_at = now_utc() - timedelta(days=days_ago) if published else None
    l = Listing(
        public_id=next_public_id(db, "listing"), organization_id=org.id, equipment_id=eq.id,
        created_by_id=creator.id, status="published" if published else "pending_moderation",
        title=title, description=f"{title}. Техника передана в лизинг, требуется розыск и возврат.",
        public_title=title, public_description=public_description,
        reward_terms=reward, internal_notes="Демо-заметка заказчика: контакт для связи +7 999 000-00-02.",
        submitted_at=published_at, published_at=published_at,
    )
    db.add(l)
    db.flush()
    # демо-фото из scripts/seed_media (реальное фото техники, без EXIF)
    photo_bytes = (SEED_MEDIA / photo).read_bytes()
    photo_name = Path(photo).name
    stored = validate_and_store(photo_bytes, photo_name, "image/jpeg",
                                subdir=f"listings/{l.id}", images_only=True)
    from app.models import ListingPhoto
    db.add(ListingPhoto(listing_id=l.id, original_filename=photo_name,
                        stored_path=stored["stored_path"], content_type="image/jpeg",
                        size_bytes=stored["size_bytes"], sort_order=0, uploaded_by_id=creator.id))
    return l


def _finding(db: Session, agent: User, listing: Listing, admin: User, *, status: str,
             description: str, location: str, lat: float, lng: float, photo: str,
             days_ago: int = 1, photo_exif: bool = False) -> Finding:
    f = Finding(
        public_id=next_public_id(db, "finding"), listing_id=listing.id, agent_id=agent.id,
        status=status, description=description, location_text=location, lat=lat, lng=lng,
        server_time=now_utc() - timedelta(days=days_ago), conditions_confirmed_at=now_utc() - timedelta(days=days_ago),
        reliability_confirmed=True, idempotency_key=f"seed-{listing.public_id}-{agent.id}-{status}",
    )
    db.add(f)
    db.flush()
    agent_ticket, customer_ticket = ensure_tickets(db, f)
    msg = Message(ticket_id=agent_ticket.id, author_id=agent.id, kind="user",
                  body=description, created_at=f.server_time)
    db.add(msg)
    db.flush()
    # фото находки из scripts/seed_media; в оригинале — демо-EXIF (чтобы демонстрировать
    # очистку копии при передаче), остальные файлы без метаданных
    photo_bytes = (SEED_MEDIA / photo).read_bytes()
    photo_name = Path(photo).name
    if photo_exif:
        img = Image.open(io.BytesIO(photo_bytes))
        exif = Image.Exif()
        exif[0x010F] = "DemoCamera"
        exif[0x010E] = "GPS 55.75,37.61 (демо EXIF)"
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=84, exif=exif)
        photo_bytes = buf.getvalue()
    stored = validate_and_store(photo_bytes, photo_name, "image/jpeg",
                                subdir=f"findings/{f.id}", images_only=True)
    db.add(FindingFile(finding_id=f.id, message_id=msg.id, uploaded_by_id=agent.id, kind="photo",
                       original_filename=photo_name, stored_path=stored["stored_path"],
                       content_type="image/jpeg", size_bytes=stored["size_bytes"],
                       sha256=stored["sha256"], version_group=f"m{msg.id}", version=1, is_copy=False))
    if status in ("transferred", "confirmed", "completed", "disputed"):
        # админская копия-сводка в ветке заказчика (без EXIF, контакты замаскированы)
        cmsg = Message(ticket_id=customer_ticket.id, author_id=admin.id, kind="admin",
                       body="Находка передана заказчику. Координаты и контакты скрыты; фото очищено от EXIF.",
                       is_copy=True, approved_for_transfer=True)
        db.add(cmsg)
        db.flush()
        stage = now_utc() - timedelta(hours=6)
        from app.services.files import make_transmitted_copy
        src = db.query(FindingFile).filter(FindingFile.finding_id == f.id, FindingFile.is_copy.is_(False)).first()
        if src is not None:
            make_transmitted_copy(db, src, uploader=admin, message_id=cmsg.id, finding_id=f.id)
        if status == "transferred":
            f.transferred_at = stage
        elif status in ("confirmed", "completed", "disputed"):
            f.transferred_at = stage
            f.confirmed_at = stage + timedelta(hours=1) if status != "disputed" else None
            f.disputed_at = stage + timedelta(hours=1) if status == "disputed" else None
            if status == "completed":
                f.completed_at = stage + timedelta(hours=2)
    return f


def main() -> int:
    from app.main import init_db
    init_db()
    with SessionLocal() as db:
        if db.query(User).filter(User.phone == ADMIN_PHONE).first() is not None:
            print("Демо-данные уже есть (найден суперадминистратор). Повторный запуск не требуется.")
            return 0

        superadmin = _user(db, role="superadmin", phone=ADMIN_PHONE, name="Суперадминистратор Демо",
                           email="superadmin@bpl.local")
        admin = _user(db, role="admin", phone="+79990000098", name="Администратор Модерации",
                      email="admin@bpl.local")
        db.add(AdminPermission(user_id=admin.id, permissions=["orgs", "listings", "findings", "tickets",
                                                              "materials", "rewards", "audit", "users"]))
        owner = _user(db, role="customer", phone="+79990000002", name="Иванов Иван (владелец)",
                      email="owner@demo-leasing.test")
        org = Organization(public_id=next_public_id(db, "organization"), name="ООО «Демо-Лизинг»",
                           inn="7701234567", ogrn="1027700132195",
                           requisites="р/с 40702810000000000001 в ПАО «Демо-Банк», БИК 044525000",
                           contact_person="Иванов Иван", contact_phone="+79990000002",
                           contact_email="owner@demo-leasing.test", verification_status="verified",
                           verification_submitted_at=now_utc() - timedelta(days=5),
                           verified_at=now_utc() - timedelta(days=4), verified_by_id=superadmin.id)
        db.add(org)
        db.flush()
        db.add(OrganizationMember(public_id=owner.public_id, organization_id=org.id, user_id=owner.id,
                                  role="owner", view_reward_amounts=True, created_by_id=owner.id))
        manager = _user(db, role="customer", phone="+79990000003", name="Петров Пётр (менеджер)",
                        email="manager@demo-leasing.test")
        db.add(OrganizationMember(public_id=manager.public_id, organization_id=org.id, user_id=manager.id,
                                  role="manager", view_reward_amounts=False, created_by_id=owner.id))
        observer = _user(db, role="customer", phone="+79990000004", name="Сидоров Сидор (наблюдатель)",
                         email="observer@demo-leasing.test")
        db.add(OrganizationMember(public_id=observer.public_id, organization_id=org.id, user_id=observer.id,
                                  role="observer", view_reward_amounts=False, created_by_id=owner.id))
        agent = _user(db, role="agent", phone="+79990000001", name="Агент Поиска",
                      email="agent@bpl.local")
        agent2 = _user(db, role="agent", phone="+79990000005", name="Второй Агент",
                       email="agent2@bpl.local")
        for u in (superadmin, admin, owner, manager, observer, agent, agent2):
            _consents(db, u)

        l1 = _listing(db, org, owner, title="Экскаватор-погрузчик JCB 3CX", category="Экскаваторы",
                      brand="JCB", model="3CX", year=2021, color="жёлтый",
                      vin="X1234567890123456", factory="FN-001", plate="А123ВС77", region="moscow",
                      reward="50 000 ₽ после подтверждения",
                      public_description="Разыскивается экскаватор-погрузчик JCB 3CX 2021 г. в Москве и области.",
                      photo="listings/jcb-3cx.jpg", days_ago=2)
        l2 = _listing(db, org, owner, title="Автокран Ивановец 25 тонн", category="Автокраны",
                      brand="Ивановец", model="КС-45717", year=2019, color="жёлтый",
                      vin="Y9876543210987654", factory="FN-002", plate="В456ОР77", region="spb",
                      reward="80 000 ₽ после подтверждения",
                      public_description="Разыскивается автокран 25 т, Санкт-Петербург и Ленобласть.",
                      photo="listings/ivanovets-ks-45717.jpg", days_ago=1)
        l3 = _listing(db, org, owner, title="Самосвал КамАЗ 6520", category="Самосвалы",
                      brand="КамАЗ", model="6520", year=2018, color="оранжевый",
                      vin="Z1112223334445556", factory="FN-003", plate="Е789КХ77", region="sverdlovsk",
                      reward="40 000 ₽ после подтверждения",
                      public_description="Разыскивается самосвал КамАЗ 6520, Екатеринбург.",
                      photo="listings/kamaz-6520.jpg", days_ago=4)
        # объявление в очереди модерации (для демонстрации админки)
        pending = _listing(db, org, owner, title="Погрузчик Manitou 625 (на модерации)", category="Погрузчики",
                           brand="Manitou", model="625", year=2022, color="красный",
                           vin="PENDINGVIN0000001", factory="FN-004", plate="К321МН77", region="moscow",
                           reward="60 000 ₽ после подтверждения",
                           public_description="Разыскивается телескопический погрузчик Manitou 625.",
                           photo="listings/manitou-mlt-625.jpg", published=False, days_ago=0)
        pending.status = "pending_moderation"
        pending.submitted_at = now_utc() - timedelta(hours=3)

        f1 = _finding(db, agent, l1, admin, status="confirmed",
                      description="Техника обнаружена на площадке у трассы М-4, координаты уточнены.",
                      location="Московская область, Домодедово, промзона", lat=55.4412, lng=37.7521,
                      photo="findings/finding-jcb-domededovo.jpg", days_ago=2, photo_exif=True)
        f2 = _finding(db, agent, l2, admin, status="on_review",
                      description="Автокран замечен в промзоне, есть фото и свидетели.",
                      location="Санкт-Петербург, Шушары", lat=59.8123, lng=30.3345,
                      photo="findings/finding-crane-shushary.jpg", days_ago=1)
        f3 = _finding(db, agent2, l3, admin, status="transferred",
                      description="Самосвал стоит на закрытой стоянке, номер скрыт.",
                      location="Екатеринбург, Верх-Исетский район", lat=56.8389, lng=60.5975,
                      photo="findings/finding-kamaz-ekb.jpg", days_ago=1)
        f4 = _finding(db, agent, l1, admin, status="received",
                      description="Похожий экскаватор на другой площадке, требуется проверка.",
                      location="Москва, Южный порт", lat=55.6500, lng=37.7300,
                      photo="findings/finding-jcb-yuzhny-port.jpg", days_ago=0)
        db.flush()

        claim = RewardClaim(public_id=next_public_id(db, "reward"), finding_id=f1.id, listing_id=l1.id,
                            organization_id=org.id, agent_id=agent.id, created_by_id=agent.id,
                            status="under_review", amount_rub=None,
                            conditions_confirmed_at=now_utc() - timedelta(hours=10))
        db.add(claim)
        sub = Subscription(user_id=agent.id, email=agent.email, regions=["moscow", "spb"],
                           frequency="daily", consent_confirmed=True, is_confirmed=True,
                           confirm_token="demo-confirm-token", unsubscribe_token="demo-unsubscribe-token",
                           confirmed_at=now_utc() - timedelta(days=1))
        db.add(sub)
        db.add(Notification(user_id=agent.id, kind="info", title="Добро пожаловать в БПЛ",
                            body="Демо-стенд: сообщите о находке или подпишитесь на новые объявления.",
                            link="/agent/findings/new"))
        db.add(Notification(user_id=owner.id, kind="info", title="Демо-объявления опубликованы",
                            body="Три объявления опубликованы; одно ожидает модерации.", link="/customer/listings"))
        db.add(Notification(user_id=admin.id, kind="admin", title="Очередь модерации",
                            body="Есть объявление на модерации и находки в работе.", link="/admin/moderation/listings"))
        audit(db, superadmin, "seed.demo", "system", "DEMO", after={"users": 7, "listings": 4, "findings": 4},
              request=None, reason="Демо-данные для живого стенда")
        db.commit()

    print("Демо-данные созданы. Пароль всех аккаунтов: demo12345")
    print(f"  Суперадмин:      {ADMIN_PHONE} (superadmin@bpl.local)")
    print("  Админ:           +79990000098 (права: все 8, кроме суперадминских settings/access)")
    print("  Заказчик-owner:  +79990000002 (ООО «Демо-Лизинг», verified)")
    print("  Менеджер:        +79990000003 (суммы вознаграждений скрыты)")
    print("  Наблюдатель:     +79990000004")
    print("  Агент:           +79990000001 (подписка подтверждена; FD-1 confirmed + заявка RW-1)")
    print("  Агент-2:         +79990000005")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
