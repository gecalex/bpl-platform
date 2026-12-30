"""Конфигурация приложения (env + разумные значения по умолчанию)."""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    base_dir: Path = BASE_DIR
    env: str = os.getenv("BPL_ENV", "dev")
    # Демо-стенд: показывать SMS-код прямо на странице подтверждения/восстановления
    # (реальная SMS-отправка не подключена). BPL_DEMO_MODE=1/0 переопределяет;
    # по умолчанию включено везде, кроме BPL_ENV=prod.
    demo_mode: bool = _env_bool("BPL_DEMO_MODE", os.getenv("BPL_ENV", "dev") != "prod")
    data_dir: Path = Path(os.getenv("BPL_DATA_DIR", str(BASE_DIR / "var")))
    database_url: str = os.getenv("DATABASE_URL", "")
    secret_key: str = os.getenv("BPL_SECRET_KEY", "")
    public_base_url: str = os.getenv("BPL_PUBLIC_URL", "http://127.0.0.1:8090")
    session_max_age: int = int(os.getenv("BPL_SESSION_MAX_AGE", str(60 * 60 * 12)))
    sms_code_ttl_minutes: int = int(os.getenv("BPL_SMS_CODE_TTL_MIN", "10"))
    sms_resend_cooldown_seconds: int = int(os.getenv("BPL_SMS_RESEND_COOLDOWN", "60"))
    sms_max_attempts: int = int(os.getenv("BPL_SMS_MAX_ATTEMPTS", "5"))
    sms_lock_minutes: int = int(os.getenv("BPL_SMS_LOCK_MINUTES", "15"))
    max_file_size: int = int(os.getenv("BPL_MAX_FILE_SIZE", str(20 * 1024 * 1024)))
    max_files_per_finding: int = int(os.getenv("BPL_MAX_FILES_PER_FINDING", "20"))
    max_photos_per_listing: int = int(os.getenv("BPL_MAX_PHOTOS_PER_LISTING", "30"))
    legal_basis: str = os.getenv(
        "BPL_LEGAL_BASIS",
        "Обеспечение безопасности платформы, рассмотрение споров и обращений (законный интерес)",
    )
    mail_from: str = os.getenv("BPL_MAIL_FROM", "no-reply@bpl.local")
    # Публичный адрес сайта для писем; в тестах подменяется.
    cookie_secure: bool = _env_bool("BPL_COOKIE_SECURE", False)

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def outbox_dir(self) -> Path:
        return self.data_dir / "outbox"

    @property
    def db_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{self.data_dir / 'bpl.sqlite3'}"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.outbox_dir.mkdir(parents=True, exist_ok=True)


def _load_secret(data_dir: Path) -> str:
    env_secret = os.getenv("BPL_SECRET_KEY", "").strip()
    if env_secret:
        return env_secret
    # Для dev: стабильный секрет в var/secret.key, чтобы сессии не рвались при рестарте.
    data_dir.mkdir(parents=True, exist_ok=True)
    key_file = data_dir / "secret.key"
    if key_file.exists():
        return key_file.read_text(encoding="utf-8").strip()
    value = secrets.token_urlsafe(48)
    key_file.write_text(value, encoding="utf-8")
    try:
        os.chmod(key_file, 0o600)
    except OSError:
        pass
    return value


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        s = Settings()
        s.data_dir.mkdir(parents=True, exist_ok=True)
        s.secret_key = s.secret_key or _load_secret(s.data_dir)
        s.ensure_dirs()
        _settings = s
    return _settings


def reset_settings() -> None:
    """Только для тестов: перечитать окружение."""
    global _settings
    _settings = None
