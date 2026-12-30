# Развёртывание и эксплуатация БПЛ

Инструкция для учебного прототипа по фактам кода (`app/config.py`, `app/main.py`, `alembic.ini`, `migrations/env.py`, `scripts/*`, `pyproject.toml`). Производственная эксплуатация требует отдельных решений по SLA, нагрузкам, SMS/email, HTTPS и правовой модели (ТЗ §10, §23, §26).

## Окружение

- Python ≥ **3.13** (`requires-python = ">=3.13"` в `pyproject.toml`), изолированное окружение `.venv` (`uv venv .venv --python 3.13` или `python3.13 -m venv .venv`).
- Установка: `.venv/bin/pip install -e .` (или `uv pip install -e . --python .venv/bin/python`). Состав зависимостей: `fastapi>=0.115`, `uvicorn[standard]>=0.30`, `sqlalchemy>=2.0`, `jinja2>=3.1`, `python-multipart>=0.0.9`, `itsdangerous>=2.2`, `alembic>=1.13`, `pillow>=10`, `pytest-xdist>=3` (dev, параллельный запуск pytest), `pypdf>=7`, `python-docx>=1.2`, `reportlab>=4`, `lxml>=5` (последние четыре — маскировка текста и метаданных передаваемых PDF/DOCX и запасная пересборка PDF; после обновления кода окружение обновить: `.venv/bin/pip install -e .` или `uv pip install -e . --python .venv/bin/python`).
- `var/` и `.env` исключены из git (`.gitignore`). **`.env` не коммитить**; секреты передавать через переменные окружения сервиса или файл с правами `0600` вне репозитория.

### Переменные окружения (`app/config.py` и сервисы)

| Переменная | По умолчанию | Назначение |
| --- | --- | --- |
| `BPL_ENV` | `dev` | Имя окружения |
| `BPL_DATA_DIR` | `<корень проекта>/var` | Каталог данных: `bpl.sqlite3`, `uploads/` (включая `uploads/orgs/` — документы организаций), `outbox/`, `backups/`, `secret.key` |
| `DATABASE_URL` | пусто → `sqlite:///$BPL_DATA_DIR/bpl.sqlite3` | URL БД; для Postgres `postgresql+psycopg://...` |
| `BPL_SECRET_KEY` | пусто → `$BPL_DATA_DIR/secret.key` (создаётся с `0600`) | Ключ подписи сессий и токенов; в проде задавать явно |
| `BPL_PUBLIC_URL` | `http://127.0.0.1:8090` | Публичный базовый URL в письмах (ссылки подтверждения/отписки/дайджеста) |
| `BPL_SESSION_MAX_AGE` | `43200` (12 ч) | Срок жизни cookie-сессии, секунд |
| `BPL_COOKIE_SECURE` | `false` (`1/true/yes/on` → true) | `https_only` для cookie; **включить за HTTPS** |
| `BPL_SMS_CODE_TTL_MIN` | `10` | Срок жизни SMS-кода, минут |
| `BPL_SMS_RESEND_COOLDOWN` | `60` | Пауза между повторными отправками, секунд |
| `BPL_SMS_MAX_ATTEMPTS` | `5` | Максимум неверных попыток ввода кода |
| `BPL_SMS_LOCK_MINUTES` | `15` | Блокировка ввода кода после исчерпания попыток, минут |
| `BPL_MAX_FILE_SIZE` | `20971520` (20 МБ) | Максимальный размер одного файла, байт |
| `BPL_MAX_FILES_PER_FINDING` | `20` | Максимум оригиналов на находку |
| `BPL_MAX_PHOTOS_PER_LISTING` | `30` | Максимум фото на объявление |
| `BPL_LEGAL_BASIS` | «Обеспечение безопасности платформы, рассмотрение споров и обращений (законный интерес)» | Правовое основание, попадает в `audit_events.legal_basis` |
| `BPL_MAIL_FROM` | `no-reply@bpl.local` | Адрес отправителя в адаптере писем |
| `BPL_AV_SCAN_CMD` | пусто | Внешняя команда антивирусной проверки (например, `clamscan --no-summary --infected`); файл передаётся последним аргументом, ненулевой код → отказ |
| `BPL_BACKUP_KEEP_DAYS` | `30` | Ротация бэкапов в `scripts/backup.py` |

Дополнительно применяются настройки из таблицы `settings` (`/admin/settings`): `sms_*`, `max_file_size_mb`, `max_files_per_finding`, `max_photos_per_listing`, `legal_basis`, `contact_admin`, `notification_templates`. Переменные `BPL_BASE_URL`, `BPL_CHROMIUM_PATH`, `BPL_SCREENS_DIR`, `BPL_SMOKE_*` используются только `scripts/web_smoke.sh`/`web_smoke.mjs`.

## Миграции БД

`alembic.ini` содержит заглушку `sqlalchemy.url = sqlite:///var/bpl.sqlite3`; **`migrations/env.py` берёт URL из `get_settings().db_url`**, то есть из `DATABASE_URL` / `BPL_DATA_DIR`, а метаданные — из `app.models.Base.metadata`. Для SQLite включён `render_as_batch=True`, `compare_type=True`.

```bash
# SQLite (по умолчанию), каталог данных можно переопределить:
BPL_DATA_DIR=/var/lib/bpl .venv/bin/alembic upgrade head

# PostgreSQL:
DATABASE_URL='postgresql+psycopg://bpl:password@127.0.0.1:5432/bpl' \
BPL_SECRET_KEY='<длинная случайная строка>' \
  .venv/bin/alembic upgrade head
```

**`psycopg` в `pyproject.toml` не включён** — для PostgreSQL установить отдельно: `.venv/bin/pip install "psycopg[binary]"` (или системный пакет `python3-psycopg` с доступом для venv). Текущая голова: `2801efe5bc21_org_verification_documents_and_finding_.py` (добавляет `organization_documents` и `findings.discovered_at`; предыдущая — `919d7bfc9816_initial_schema.py`, 26 таблиц; всего 27 таблиц, см. `docs/ER.md`). Для действующей БД — `.venv/bin/alembic upgrade head`. При первом старте `app.main:init_db()` дополнительно вызывает `create_all()`, `install_audit_triggers(engine)` (только для SQLite), `bootstrap_defaults()` и `seed_transitions()`.

## Запуск uvicorn

**Разработка**:

```bash
BPL_SECRET_KEY='dev-secret' .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8090 --reload
```

**Прод (за reverse proxy)**:

```bash
BPL_DATA_DIR=/var/lib/bpl \
BPL_SECRET_KEY='<секрет>' \
BPL_PUBLIC_URL='https://bpl.example.org' \
BPL_COOKIE_SECURE=1 \
  .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8090 --workers 1
```

- **`--workers 1` обязателен для SQLite** (один процесс-писатель, без конфликтов блокировок и рассинхрона WAL); при переходе на PostgreSQL число workers можно увеличить, но сессии на подписанных cookie не требуют разделяемого storage.
- Снаружи — reverse proxy (nginx/Caddy) с TLS, проксированием `/` и `/static/` на `127.0.0.1:8090`, передачей `X-Forwarded-For` (используется в `audit_events.ip`), `X-Forwarded-Proto: https`. При включении `BPL_COOKIE_SECURE=1` приложение ставит `https_only` на сессионную cookie, поэтому HTTP без TLS ломает вход.
- Пример systemd-сервиса см. в `docs/BACKUP.md` (юнит `bpl.service` с `Environment=BPL_DATA_DIR=...`, `BPL_SECRET_KEY=...`, `WorkingDirectory=<корень проекта>`, `ExecStart=<корень>/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8090 --workers 1`, `Restart=on-failure`).

## Системный пользователь, каталоги и права

```bash
sudo useradd --system --home-dir /var/lib/bpl --shell /usr/sbin/nologin bpl
sudo install -d -m 700 -o bpl -g bpl /var/lib/bpl /var/lib/bpl/uploads /var/lib/bpl/outbox /var/lib/bpl/backups
sudo chown -R bpl:bpl /opt/bpl-platform/.venv   # если сервис читает venv из каталога проекта
```

- Владелец `$BPL_DATA_DIR` — сервисный пользователь `bpl`; каталог и `uploads/` — `0700`, файлы `bpl.sqlite3`, `secret.key` и загруженные вложения — `0600` (загружаемые файлы и `secret.key` создаются с `chmod 0o600` кодом).
- Код и `.venv` должны быть доступны на чтение/исполнение пользователю `bpl`; запись в каталог проекта не требуется (кроме `var/screens/` при запуске `web_smoke.sh`).
- `secret.key` и `BPL_SECRET_KEY` — секреты: не коммитить, не включать в бэкап без шифрования (см. `docs/BACKUP.md`).

## Регламентные задачи

**Бэкап** (ежедневно 03:00, подробности и systemd timer — `docs/BACKUP.md`):

```cron
0 3 * * * BPL_DATA_DIR=/var/lib/bpl BPL_BACKUP_KEEP_DAYS=30 /opt/bpl-platform/scripts/backup.sh >> /var/log/bpl-backup.log 2>&1
```

**Дайджест подписчикам и сводка админам** (например, ежедневно 08:00; скрипт `.venv/bin/python scripts/digest.py --period daily --with-admin` отбирает подтверждённые подписки с нужной периодичностью, новые `published` за 24 ч / 7 дней по регионам и пишет письма в `email_outbox` + `$BPL_DATA_DIR/outbox/email.log`; `--with-admin` добавляет сводку по находкам в `received`/`on_review`/`clarification_requested` старше 24 ч):

```cron
0 8 * * * BPL_DATA_DIR=/var/lib/bpl BPL_PUBLIC_URL=https://bpl.example.org /opt/bpl-platform/.venv/bin/python /opt/bpl-platform/scripts/digest.py --period daily --with-admin >> /var/log/bpl-digest.log 2>&1
```

Для еженедельной рассылки: `--period weekly` (по подпискам с `frequency=weekly`).

## Проверки (smoke, мониторинг)

- **Мониторинг**: `GET /healthz` → `{"status":"ok","version":"0.1.0","time":"<UTC>Z"}` (200). Дополнительно `GET /api/health` → `{"status":"ok"}`. Проверять с reverse proxy и изнутри хоста; `@app.middleware` не требует сессии для этих путей.
- **Тесты**: `.venv/bin/python -m pytest -q` — набор pytest + httpx (204 теста).
- **Браузерный smoke**: `bash scripts/web_smoke.sh` — поднимает отдельный uvicorn на временной БД, засевает демо (`scripts/seed_demo.py`), проходит страницы через Playwright (`scripts/web_smoke.mjs`), скриншоты — `var/screens/`; даже при занятом `8090` использует отдельный стенд (`BPL_SMOKE_PORT`).
- **Smoke после деплоя**: `curl -fsS <URL>/healthz`, `curl -fsS <URL>/api/listings`, `bash scripts/web_smoke.sh` (живые экраны, если есть Playwright/Chromium) или ручная проверка страниц.
- **Восстановление**: `bash scripts/backup.sh && bash scripts/restore_check.sh`; полная процедура — `docs/BACKUP.md`.

## Ограничения прототипа

- **Реальные SMS и email не подключены**: SMS-коды записываются в таблицу `sms_codes` (hash HMAC-SHA256) и dev-файл `$BPL_DATA_DIR/outbox/sms.log`; письма — в `email_outbox` и `$BPL_DATA_DIR/outbox/email.log`. Для продакшена нужны адаптеры провайдеров (ТЗ §7). В демо-режиме (`BPL_ENV` ≠ `prod`, включён по умолчанию; выключается `BPL_DEMO_MODE=0`) актуальный SMS-код показывается прямо на страницах `/verify` и `/reset` с пометкой «Демо-стенд»; в `BPL_ENV=prod` или при `BPL_DEMO_MODE=0` блок скрыт и код нигде не показывается.
- **Антивирус**: встроенная проверка (EICAR, сигнатуры исполняемых, активный PDF, макросы DOCX) всегда активна; подключение ClamAV/другого сканера опционально через `BPL_AV_SCAN_CMD` (например, `clamscan --no-summary --infected`), при недоступности команды загрузка отклоняется.
- **SQLite по умолчанию**: `--workers 1`, `backup.py` поддерживает только SQLite; для Postgres — `pg_dump` отдельно и установка `psycopg` (см. выше).
- **Нет** онлайн-платежей, OCR VIN, PWA, брендбука, SLA/круглосуточной поддержки; HEIC/HEIF не декодируются и не очищаются от EXIF (`processing=manual_review`). Передаваемые копии PDF/DOCX маскируются (текст, заголовки/футеры, метаданные); при небезопасной пересборке PDF используется запасной текстовый PDF на Unicode-шрифте (`reportlab`), оригинал не меняется. Открытые вопросы ТЗ §10/§26 не закрыты.

## Чек-лист поставки по ТЗ §1, §8

| Пункт ТЗ | Что передаётся / где проверяется |
| --- | --- |
| Исходный код | `app/`, `migrations/`, `scripts/`, `pyproject.toml`, `alembic.ini` |
| Миграции БД | `migrations/env.py`, `migrations/versions/919d7bfc9816_initial_schema.py`, `migrations/versions/2801efe5bc21_org_verification_documents_and_finding_.py`, `.venv/bin/alembic upgrade head` |
| Документация API | `docs/API.md` (все 118 маршрутов, формы, JSON, ошибки, аудит) |
| ER-модель | `docs/ER.md` (27 таблиц, связи, индексы, хранение) |
| Резервное копирование и восстановление | `scripts/backup.py`/`.sh`, `scripts/restore_check.py`/`.sh`, `docs/BACKUP.md` |
| Инструкция по развёртыванию | `docs/DEPLOY.md`, `README.md` |
| Автоматизированные проверки | `tests/` (`pytest -q`), `scripts/web_smoke.sh` |
| Админ-доступ | суперадмин демо-стенда `+79990000099` / `demo12345` (`scripts/seed_demo.py`), права и гранты через `/admin/access` |

Перед передачей проверить отсутствие персональных данных и секретов в примерах (`scripts/seed_demo.py` использует вымышленные демо-номера и общий пароль только для локального стенда), прогнать `.venv/bin/python -m pytest -q`, `bash scripts/web_smoke.sh` (при наличии Playwright/Chromium) и `bash scripts/backup.sh && bash scripts/restore_check.sh`.
