"""pytest: изолированная БД и данные в temp-каталоге; TestClient с сессией."""
from __future__ import annotations

import os
import re
import tempfile

# Важно: переменные окружения выставляются до импорта app.config.
_TMP = tempfile.mkdtemp(prefix="bpl-test-")
os.environ["BPL_ENV"] = "test"
os.environ["BPL_DATA_DIR"] = _TMP
os.environ["BPL_SECRET_KEY"] = "test-secret-key-not-for-prod"
os.environ["BPL_PUBLIC_URL"] = "http://testserver"
os.environ["BPL_SMS_RESEND_COOLDOWN"] = "1"

import pytest
from fastapi.testclient import TestClient

from app.db import SessionLocal, engine
from app.main import app, init_db
from app.models import Base
from app.services.settings import set_setting
from tests.helpers import register


@pytest.fixture(autouse=True)
def clean_db():
    Base.metadata.drop_all(bind=engine)
    init_db()
    with SessionLocal() as db:
        set_setting(db, "sms_resend_cooldown_seconds", 0)
        set_setting(db, "sms_max_attempts", 5)
        set_setting(db, "sms_lock_minutes", 15)
        set_setting(db, "max_file_size_mb", 20)
        set_setting(db, "max_files_per_finding", 20)
        set_setting(db, "max_photos_per_listing", 30)
        db.commit()
    yield


@pytest.fixture()
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def agent_client(client):
    register(client, role="agent", phone="+79990000001", name="Агент Тестов", email="agent@example.test")
    return client


@pytest.fixture()
def customer_client(client):
    register(client, role="customer", phone="+79990000002", name="Заказчик Тестов",
             email="customer@example.test", org_name="ООО Тест-Лизинг")
    return client
