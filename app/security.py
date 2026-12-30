"""Пароли, телефоны, коды SMS, подписанные токены, сессия."""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.config import get_settings

_SCRYPT_N = 2 ** 14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_LEN = 32


def normalize_phone(raw: str | None) -> str:
    """Канонический телефон +7XXXXXXXXXX. Бросает ValueError на мусор."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 10:
        digits = "7" + digits
    elif len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    if not (len(digits) == 11 and digits.startswith("7") and digits[1] == "9"):
        raise ValueError("Укажите российский мобильный номер в формате +7 9XX XXX-XX-XX")
    return "+" + digits


def mask_phone(phone: str | None) -> str:
    if not phone:
        return "—"
    digits = re.sub(r"\D", "", phone)
    if len(digits) < 7:
        return "—"
    return f"+{digits[0]} {digits[1:4]} ***-**-{digits[-2:]}"


def hash_password(password: str) -> str:
    if len(password) < 8:
        raise ValueError("Пароль должен быть не короче 8 символов")
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R,
                        p=_SCRYPT_P, dklen=_SCRYPT_LEN)
    return "scrypt${}${}${}${}${}".format(
        _SCRYPT_N, _SCRYPT_R, _SCRYPT_P,
        base64.b64encode(salt).decode(), base64.b64encode(dk).decode(),
    )


def verify_password(password: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        return False
    try:
        _, n, r, p, salt_b64, dk_b64 = stored.split("$")
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        got = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=int(n), r=int(r),
                             p=int(p), dklen=len(expected))
        return hmac.compare_digest(got, expected)
    except (ValueError, TypeError):
        return False


def generate_sms_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_sms_code(phone: str, purpose: str, code: str) -> str:
    secret = get_settings().secret_key.encode("utf-8")
    msg = f"{phone}:{purpose}:{code}".encode("utf-8")
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


def new_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def _serializer(salt: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().secret_key, salt=salt)


def sign_value(value: str, salt: str) -> str:
    return _serializer(salt).dumps(value)


def unsign_value(token: str, salt: str, max_age: int | None = None) -> str | None:
    try:
        return _serializer(salt).loads(token, max_age=max_age)
    except (BadSignature, SignatureExpired):
        return None


# Совместимость с простыми ссылками подтверждения email/отписки:
# токен — случайная строка, хранится в БД; срок не ограничен (отписка без входа).
def login_session(request, user_id: int) -> None:
    request.session["uid"] = int(user_id)
    request.session["csrf"] = new_token()
    request.session["auth_at"] = datetime.utcnow().isoformat()


def logout_session(request) -> None:
    request.session.clear()


def session_csrf(request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = new_token()
        request.session["csrf"] = token
    return token


def add_flash(request, level: str, text: str) -> None:
    items = request.session.get("flash") or []
    items.append({"level": level, "text": text})
    request.session["flash"] = items[-8:]


def pop_flashes(request) -> list[dict]:
    items = request.session.get("flash") or []
    if items:
        request.session["flash"] = []
    return items


def cooldown_remaining(last_dt: datetime | None, cooldown_seconds: int) -> int:
    if not last_dt:
        return 0
    from app.timeutil import now_utc
    end = last_dt + timedelta(seconds=cooldown_seconds)
    rem = (end - now_utc()).total_seconds()
    return max(0, int(rem))
