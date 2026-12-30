"""SMS-адаптер: коды подтверждения, попытки, блокировка, dev-outbox."""
from __future__ import annotations

import json
import re
from datetime import timedelta

from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import SmsCode
from app.security import generate_sms_code, hash_sms_code
from app.services.settings import get_int_setting
from app.timeutil import now_utc


class SmsError(RuntimeError):
    pass


class SmsCooldown(SmsError):
    def __init__(self, seconds: int):
        self.seconds = seconds
        super().__init__(f"Повторная отправка кода возможна через {seconds} с")


class SmsLocked(SmsError):
    def __init__(self, minutes: int):
        self.minutes = minutes
        super().__init__(f"Слишком много неверных кодов. Повторите через {minutes} мин")


def _outbox_write(phone: str, purpose: str, code: str) -> None:
    settings = get_settings()
    settings.outbox_dir.mkdir(parents=True, exist_ok=True)
    with (settings.outbox_dir / "sms.log").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "at": now_utc().isoformat() + "Z",
            "phone": phone,
            "purpose": purpose,
            "code": code,
        }, ensure_ascii=False) + "\n")


def latest_code(db: Session, phone: str, purpose: str) -> SmsCode | None:
    return (
        db.query(SmsCode)
        .filter(SmsCode.phone == phone, SmsCode.purpose == purpose)
        .order_by(SmsCode.id.desc())
        .first()
    )


def send_code(db: Session, phone: str, purpose: str) -> SmsCode:
    settings = get_settings()
    now = now_utc()
    latest = latest_code(db, phone, purpose)
    if latest and latest.locked_until and latest.locked_until > now:
        raise SmsLocked(get_int_setting(db, "sms_lock_minutes", settings.sms_lock_minutes))
    cooldown = get_int_setting(db, "sms_resend_cooldown_seconds", settings.sms_resend_cooldown_seconds)
    if latest and (now - latest.sent_at).total_seconds() < cooldown:
        rem = int(cooldown - (now - latest.sent_at).total_seconds())
        raise SmsCooldown(max(1, rem))
    ttl = get_int_setting(db, "sms_code_ttl_minutes", settings.sms_code_ttl_minutes)
    max_attempts = get_int_setting(db, "sms_max_attempts", settings.sms_max_attempts)
    code = generate_sms_code()
    row = SmsCode(
        phone=phone,
        purpose=purpose,
        code_hash=hash_sms_code(phone, purpose, code),
        attempts=0,
        max_attempts=max_attempts,
        expires_at=now + timedelta(minutes=ttl),
        sent_at=now,
    )
    db.add(row)
    db.flush()
    _outbox_write(phone, purpose, code)
    return row


def verify_code(db: Session, phone: str, purpose: str, code: str) -> SmsCode:
    """Проверить код. Бросает SmsError с причиной; при успехе помечает consumed."""
    if not code or not re.fullmatch(r"\d{6}", code.strip()):
        raise SmsError("Введите 6 цифр кода")
    now = now_utc()
    row = (
        db.query(SmsCode)
        .filter(SmsCode.phone == phone, SmsCode.purpose == purpose, SmsCode.consumed_at.is_(None))
        .order_by(SmsCode.id.desc())
        .first()
    )
    if row is None:
        raise SmsError("Код не запрашивался или уже использован")
    if row.locked_until and row.locked_until > now:
        minutes = max(1, int((row.locked_until - now).total_seconds() // 60) + 1)
        raise SmsLocked(minutes)
    if row.expires_at < now:
        raise SmsError("Срок действия кода истёк. Запросите новый код")
    if row.attempts >= row.max_attempts:
        row.locked_until = now + timedelta(minutes=get_int_setting(db, "sms_lock_minutes", 15))
        db.flush()
        raise SmsLocked(get_int_setting(db, "sms_lock_minutes", 15))
    if hash_sms_code(phone, purpose, code.strip()) != row.code_hash:
        row.attempts += 1
        if row.attempts >= row.max_attempts:
            row.locked_until = now + timedelta(minutes=get_int_setting(db, "sms_lock_minutes", 15))
            db.flush()
            raise SmsLocked(get_int_setting(db, "sms_lock_minutes", 15))
        db.flush()
        left = row.max_attempts - row.attempts
        raise SmsError(f"Неверный код. Осталось попыток: {left}")
    row.consumed_at = now
    db.flush()
    return row


def last_code_from_outbox(phone: str, purpose: str) -> str | None:
    """Только dev/тесты и демо-стенд: прочитать код из outbox-файла."""
    path = get_settings().outbox_dir / "sms.log"
    if not path.exists():
        return None
    code = None
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if item.get("phone") == phone and item.get("purpose") == purpose:
            code = item.get("code")
    return code
