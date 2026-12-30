# БПЛ — База предметов лизинга

Учебный демо-прототип веб-платформы розыска и возврата лизингового имущества по ТЗ FL.ru 5532931 ред. 1.2 (`ТЗ.md`). Заказчики размещают технику в розыск, поисковые агенты отправляют сведения о находках, администрация БПЛ выступает обязательным посредником: прямой чат и раскрытие контактов между агентом и заказчиком не предусмотрены. Прототип не предназначен для коммерческой эксплуатации.

## О проекте

- **Учебный демо-прототип, не клиентский заказ и не коммерческий продукт.** Сделан по открытому ТЗ, опубликованному на FL.ru: заказ №5532931, рабочая редакция 1.2 от 19.12.2026. Заказ ушёл в архив; заказчик в работе не участвовал, договора и оплаты не было. Текст ТЗ приложен (`ТЗ.md`) и используется как учебное задание.
- **Данные вымышленные:** телефоны `+799900000xx`, адреса `@bpl.local` / `@demo-leasing.test`, организация «ООО «Демо-Лизинг»»; фото — Wikimedia Commons со свободными лицензиями (`scripts/seed_media/SOURCES.md`). Прототип не предназначен для коммерческой эксплуатации.

## Стек

- Python ≥ 3.13, FastAPI, SQLAlchemy 2, Jinja2 (SSR) + vanilla JS/CSS без CDN, Alembic.
- БД: SQLite по умолчанию (`$BPL_DATA_DIR/bpl.sqlite3`, где `BPL_DATA_DIR` по умолчанию — `var/`); PostgreSQL через `DATABASE_URL` (драйвер `psycopg` отдельно, см. `docs/DEPLOY.md`).
- Загрузки — `$BPL_DATA_DIR/uploads`,	dev-outbox писем — `$BPL_DATA_DIR/outbox` и таблица `email_outbox`.
- Тесты: pytest + httpx; web-smoke: Playwright (`scripts/web_smoke.sh` + `scripts/web_smoke.mjs`).
- Зависимости: `pyproject.toml` (`fastapi`, `uvicorn[standard]`, `sqlalchemy`, `jinja2`, `python-multipart`, `itsdangerous`, `alembic`, `pillow`).

## Быстрый старт

```bash
git clone https://github.com/gecalex/bpl-platform.git
cd bpl-platform
uv venv .venv --python 3.13    # пропустить, если .venv уже есть
.venv/bin/pip install -e .     # или: uv pip install -e . --python .venv/bin/python
.venv/bin/python scripts/seed_demo.py
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8090
```

- Проверка живости: `GET http://127.0.0.1:8090/healthz` → `{"status":"ok","version":"0.1.0","time":"...Z"}`; главная — `http://127.0.0.1:8090/`.
- При старте `app.main:init_db()` создаёт таблицы, устанавливает SQLite-триггеры append-only на `audit_events`, заполняет настройки по умолчанию, стартовые версии согласий и матрицу переходов статусов. Миграции: `.venv/bin/alembic upgrade head`.
- Демо-данные: `python scripts/seed_demo.py` (в репозитории запускать как `.venv/bin/python scripts/seed_demo.py`). Повторный запуск не дублирует данные (проверка по суперадмину). Пароль **всех** демо-аккаунтов: `demo12345` (только локальный стенд).
- Демо-фото: `scripts/seed_media/` — реальные снимки техники с Wikimedia Commons (свободные лицензии CC BY / CC BY-SA / CC0); источники, авторы и лицензии — `scripts/seed_media/SOURCES.md`. Фото приведены к 4:3 (1200×900), EXIF удалён; у находки FD-1 демо-EXIF добавляется при сидировании и снимается в переданной копии.
- Демо-SMS: реальная SMS-отправка не подключена. На демо-стенде (`BPL_ENV` ≠ `prod`, по умолчанию `dev`) актуальный код подтверждения/восстановления показывается прямо на страницах `/verify` и `/reset` в блоке «Демо-стенд» (с пометкой, что это демо); в `BPL_ENV=prod` или при `BPL_DEMO_MODE=0` блок скрыт. Коды также пишутся в `$BPL_DATA_DIR/outbox/sms.log`.

| Роль / кабинет | Телефон для входа | E-mail | Примечание |
| --- | --- | --- | --- |
| Суперадминистратор | `+79990000099` | `superadmin@bpl.local` | все права, settings/access, экспорт аудита |
| Администратор | `+79990000098` | `admin@bpl.local` | 8 прав, кроме суперадминских settings/access |
| Заказчик-владелец (owner) | `+79990000002` | `owner@demo-leasing.test` | ООО «Демо-Лизинг», `verified` |
| Менеджер (manager) | `+79990000003` | `manager@demo-leasing.test` | суммы вознаграждений скрыты |
| Наблюдатель (observer) | `+79990000004` | `observer@demo-leasing.test` | только просмотр |
| Агент | `+79990000001` | `agent@bpl.local` | подтверждённая подписка; есть `FD-…` в статусе `confirmed` и заявка `RW-…` |
| Агент-2 | `+79990000005` | `agent2@bpl.local` | — |

- Дайджест подписчикам: `.venv/bin/python scripts/digest.py --period daily` (`--period weekly`, `--with-admin` — сводка админам по просроченным находкам старше 24 ч; `--db-url` переопределяет БД). Письма пишутся в `email_outbox` и `$BPL_DATA_DIR/outbox/email.log`.

## Роли и кабинеты

- **Гость**: главная, каталог, карточка объявления, `/map`, `/api/listings`, `/api/map`, `/help`, `/docs/{kind}`, регистрация и вход.
- **Агент** (`role=agent`, публичный ID `AG-…`): профиль `/agent/profile`, находки `/agent/findings`, тикеты `/agent/tickets`, подписки `/agent/subscriptions`, вознаграждения `/rewards`.
- **Заказчик** (`role=customer`, организация `LC-…`): права сотрудника в `organization_members` — `owner` (все действия, управление сотрудниками и реквизитами, суммы вознаграждений), `manager` (создание/правка объявлений, результаты, тикеты, запрос закрытия; суммы — только при `view_reward_amounts`), `observer` (только просмотр объявлений, статусов и переданных результатов). Кабинет: `/customer/profile`, `/customer/staff`, `/customer/listings`, `/customer/tickets`, `/rewards`.
- **Администратор** (`role=admin`, `US-…`): права из `admin_permissions` — `orgs`, `listings`, `findings`, `tickets`, `materials`, `rewards`, `audit`, `users`. Проверяет организации и объявления, ведёт дела, маршрутизирует сообщения, модерирует материалы, выносит решения по вознаграждениям, блокирует пользователей, смотрит аудит.
- **Суперадминистратор** (`role=superadmin`): все 8 прав + `/admin/settings`, `/admin/access`, экспорт аудита CSV, публикация новых версий согласий, выдача/отзыв временных грантов к чувствительным данным.
- **Гранты чувствительных данных** (`sensitive_access_grants`): scope `contacts`, `coords`, `identity`; выдаются только с основанием (`reason`) и сроком (`expires_at` / `hours`), отзываются; каждый просмотр через `?reveal=` в карточке дела фиксируется событием `sensitive.access` в аудите.

## 23 страницы (каталог ТЗ §3 → маршруты кода)

| № ТЗ | Страница | Маршруты |
| --- | --- | --- |
| 01 | Главная | `GET /` |
| 02 | Регистрация и вход | `GET/POST /register`, `GET/POST /verify`, `POST /verify/resend`, `GET/POST /login`, `POST /logout`, `GET/POST /forgot`, `GET/POST /reset` |
| 03 | Профиль агента | `GET/POST /agent/profile` |
| 04 | Профиль заказчика | `GET/POST /customer/profile`, `POST /customer/profile/submit-verification`, `GET /customer/staff`, `POST /customer/staff/add`, `POST /customer/staff/{member_id}/update`, `POST /customer/staff/{member_id}/remove` |
| 05 | Каталог объявлений | `GET /catalog`, `GET /api/listings` |
| 06 | Карточка розыска | `GET /catalog/{public_id}`, `GET /media/listing/{photo_id}` |
| 07 | Создание объявления | `GET/POST /customer/listings/new`, `POST /customer/listings/{pl_id}/photos` |
| 08 | Мои объявления | `GET /customer/listings`, `GET/POST /customer/listings/{pl_id}`, `POST /customer/listings/{pl_id}/submit`, `POST /customer/listings/{pl_id}/close-request` |
| 09 | Форма находки | `GET/POST /agent/findings/new` |
| 10 | Мои находки | `GET /agent/findings`, `GET /agent/findings/{fd}`, `POST /agent/findings/{fd}/files` |
| 11 | Дело по находке | `GET /admin/cases`, `GET /admin/cases/{fd_id}`, `POST /admin/cases/{fd_id}/assign`, `.../status`, `.../transfer`, `.../forward`, `.../tickets/{ticket_id}/reply` |
| 12 | Сообщения агент—администратор | `GET /agent/tickets`, `GET /agent/tickets/{ticket_id}`, `POST /agent/tickets/{ticket_id}/messages`; админ-сторона `GET /admin/tickets?flow=agent_admin`, `GET /admin/tickets/{ticket_id}`, `POST /admin/tickets/{ticket_id}/messages` |
| 13 | Сообщения заказчик—администратор | `GET /customer/tickets`, `GET /customer/tickets/{ticket_id}`, `POST /customer/tickets/{ticket_id}/messages`; админ-сторона `GET /admin/tickets?flow=customer_admin` и тот же тикетный маршрут |
| 14 | Вознаграждения | `GET /rewards`, `GET /rewards/{rw_id}`, `POST /agent/findings/{fd}/claim`; админ: `GET /admin/rewards`, `GET /admin/rewards/{rw_id}`, `POST /admin/rewards/{rw_id}/{approve,reject,dispute,paid,close,transition}` |
| 15 | Подписки и уведомления | `GET/POST /agent/subscriptions`, `POST /agent/notifications/read-all`, `POST /agent/notifications/{notif_id}/read`, `GET /subscriptions/confirm/{token}`, `GET /unsubscribe/{token}`, CLI `scripts/digest.py` |
| 16 | Админ-панель | `GET /admin`, `GET /admin/orgs`, `GET /admin/users`, `GET /admin/moderation/listings`, `GET /admin/moderation/materials`, `GET /admin/tickets`, `GET /admin/cases` |
| 17 | Модерация объявлений | `GET /admin/moderation/listings`, `GET /admin/moderation/listings/{pl_id}`, `POST /admin/moderation/listings/{pl_id}/{publish,return,reject,pause,resume,close}` |
| 18 | Модерация материалов | `GET /admin/moderation/materials?flow=pending`, `POST /admin/cases/{fd_id}/transfer`, `POST /admin/cases/{fd_id}/forward`, `GET /files/{file_id}` |
| 19 | Карта | `GET /map`, `GET /api/map` |
| 20 | Справка, правила, документы | `GET /help`, `GET /docs/{kind}` (`rules`, `privacy`, `reward_terms`), `GET/POST /consent` |
| 21 | Результаты по объявлению | `GET /customer/listings/{pl_id}/results`, `POST /customer/listings/{pl_id}/results/{fd_id}/confirm`, `.../dispute` |
| 22 | Журнал аудита | `GET /admin/audit`, `GET /admin/audit.csv`, `GET /admin/audit/export.csv` (только суперадмин) |
| 23 | Настройки и роли администраторов | `GET/POST /admin/settings`, `POST /admin/settings/docs`, `GET /admin/access`, `POST /admin/access`, `POST /admin/access/grants`, `POST /admin/access/{grant_id}/revoke`, `POST /admin/access/grants/{grant_id}/revoke`, `POST /admin/access/admins`, `POST /admin/access/admins/{target}/permissions` |

Полный список маршрутов, полей форм, кодов ошибок и аудит-событий — в `docs/API.md`.

## Ключевые сценарии

1. **Модерация объявления**: заказчик (`owner`/`manager`) создаёт черновик `POST /customer/listings/new`, прикрепляет фото `POST /customer/listings/{pl}/photos`, отправляет на модерацию `POST /customer/listings/{pl}/submit` (организация должна быть `verified`, заполнены обязательные поля, включая публичную версию). Админ с правом `listings` сравнивает исходную и публичную версии на `/admin/moderation/listings/{pl}` и публикует `POST .../publish` (или возвращает/отклоняет с обязательной `reason`). Публично доступны только `published` и только обезличенные поля (`public_title`, `public_description`, техника, регион, условия вознаграждения). История правок сохраняется в `listing_revisions`, события — в `audit_events`.
2. **Находка → дело → передача → подтверждение → заявка → выплата**: агент отправляет `POST /agent/findings/new` с `reliability_confirmed=1` и `idempotency_key` → получает `FD-…` и серверное время `server_time`, создаются две изолированные ветки (`agent_admin`, `customer_admin`) и первое сообщение с файлами. Админ в `/admin/cases/{fd}` назначает ответственного, меняет статус по матрице (`app/statuses.py`), запрашивает уточнение, маскирует текст (`mask_text`) и создаёт передаваемые копии файлов с очисткой EXIF через `POST .../transfer` (обратно — `POST .../forward`). Заказчик видит только переданные сведения на `/customer/listings/{pl}/results` и подтверждает (`confirm`) или оспаривает (`dispute`) их. При статусе `confirmed`/`completed` агент подаёт заявку `POST /agent/findings/{fd}/claim` с `confirm_terms=1` → `RW-…`. Админ проводит заявку через `under_review → approved → paid` (`approved → paid` требует `document`), фиксируя решения в `reward_decisions` и аудите. Две находки по одному объявлению хранятся отдельно; автоматической выплаты по первенству нет.
3. **Подписка и дайджест**: агент сохраняет `email`, `regions`, `frequency` (`daily`/`weekly`), `consent_confirmed=1` в `POST /agent/subscriptions`; подписка неактивна до перехода по `/subscriptions/confirm/{token}`. `scripts/digest.py --period daily` отбирает подтверждённые подписки с нужной периодичностью, новые опубликованные объявления за 24 ч (7 дней для weekly) в выбранных регионах и пишет письма в outbox; отписка работает без входа через `/unsubscribe/{token}`.
4. **Аудит**: каждое действие пишет `audit_events` с автором, UTC-временем, объектом, `before`/`after`, IP, `legal_basis`, `reason`. В SQLite `UPDATE`/`DELETE` запрещены триггерами (`audit_events_no_update`, `audit_events_no_delete`); просмотр — `/admin/audit` (право `audit`), экспорт CSV — только суперадмин.

## Безопасность и приватность

- **Сессии и CSRF**: подписанная cookie-сессия (`SessionMiddleware`, `same_site=lax`, `https_only=BPL_COOKIE_SECURE`, `max_age=BPL_SESSION_MAX_AGE`, по умолчанию 12 ч); все POST требуют `csrf_token` в форме или `x-csrf-token` в заголовке; пароли — `scrypt` (N=2^14, r=8, p=1); SMS-коды — HMAC-SHA256, 5 попыток / блокировка 15 мин по умолчанию.
- **RBAC и изоляция**: проверки ролей, прав администратора, принадлежности к организации/находке/тикету/файлу выполняются на сервере; проекции `app/serializers.py` — whitelist полей без PII другой стороны; `/api/listings` и `/api/map` отдают только опубликованные объявления и регионы поиска без точных координат находок.
- **Файлы**: JPG/JPEG/PNG/WEBP/HEIC/HEIF, PDF, DOCX; до 20 МБ на файл, 20 оригиналов на находку, 30 фото на объявление (настраивается в `/admin/settings` и env); исполняемые файлы и архивы отклоняются; базовая проверка (EICAR, MZ/ELF/Mach-O, активный PDF, макросы DOCX) + внешний хук `BPL_AV_SCAN_CMD`; передаваемые копии получаются через `make_transmitted_copy` с очисткой EXIF для JPG/PNG/WEBP (`processing=exif_stripped`), HEIC помечается `manual_review` без декодирования.
- **Маскирование**: `mask_text`/`mask_report` применяются к тексту передаваемой копии; `MessageRedaction` хранит исходник, маску, автора и причину; передача между сторонами — только по действию администратора.
- **Согласия**: версии `rules`, `privacy`, `reward_terms` в `consent_versions`; при публикации новой версии middleware перенаправляет на `/consent` (для `/api/*` → 409), принятие фиксируется в `consent_acceptances` и аудите.
- **Аудит append-only** и временные гранты к `contacts`/`coords`/`identity` с обязательным основанием (см. выше).

## Ограничения и допущения

- Учебный прототип: нет онлайн-платежей и автоматических выплат (только фиксация документов и решений), нет OCR VIN/номеров, реальных SMS/email-провайдеров (коды и письма — в БД/outbox), PWA и индивидуального брендбука. HEIC/HEIF принимаются, но не декодируются и не очищаются от EXIF (помечаются `manual_review`); ClamAV подключается опционально через `BPL_AV_SCAN_CMD`.
- Открытые бизнес-вопросы ТЗ §10 и §26 не домысливались: финансовая модель и комиссия БПЛ, юридический комплект проверки заказчиков, целевые нагрузки/SLA/хостинг, окончательные сроки хранения ПДн и политика удаления, лимиты SMS/OCR, дизайн-макеты и фирменный стиль, спорные случаи (несколько находок, ложные сообщения, отмена розыска).
- Допущения по хранению: сроки хранения ПДн, фото, журналов и документов настраиваются после согласования правовой модели (ТЗ §23); резервные копии — 30 дней (`BPL_BACKUP_KEEP_DAYS`), см. `docs/BACKUP.md`. Анонимизация/управляемое удаление там, где законно допустимо, не реализованы как отдельная процедура; `audit_events` не удаляются.

## Тесты

```bash
.venv/bin/python -m pytest -q          # 204 теста (pytest + httpx, временная БД)
bash scripts/web_smoke.sh              # браузерный smoke: Playwright/Chromium, отдельный стенд
```

Тесты лежат в `tests/` (`conftest.py` с временной БД, `helpers.py` и 20 файлов `test_*.py`); браузерный smoke — `scripts/web_smoke.sh` + `scripts/web_smoke.mjs` (скриншоты в `var/screens/`).

## Структура проекта

```
app/
  main.py, config.py, constants.py, auth.py, security.py, models.py, db.py,
  normalize.py, regions.py, serializers.py, statuses.py, templating.py, timeutil.py
  routers/   # pages_public, pages_auth, pages_agent, pages_customer,
             # pages_rewards, pages_admin, pages_admin_cases, pages_admin_ops,
             # files, api
  services/  # audit, files, redaction, tickets, notifications, settings, digest, ...
  templates/, static/
migrations/  # env.py, versions/ (2 миграции)
scripts/     # seed_demo.py, digest.py, backup.py/.sh, restore_check.py/.sh,
             # web_smoke.sh/.mjs, seed_media/
tests/       # pytest + helpers.py (20 файлов test_*.py)
docs/        # API.md, ER.md, BACKUP.md, DEPLOY.md
alembic.ini, pyproject.toml, ТЗ.md, THIRD_PARTY_NOTICES.md, README.md
var/         # bpl.sqlite3, secret.key, uploads/, outbox/, backups/, screens/ (не коммитится)
```

## Документация

- [API: маршруты, формы, ошибки, аудит](docs/API.md)
- [ER: таблицы, связи, индексы, хранение](docs/ER.md)
- [Резервное копирование и восстановление](docs/BACKUP.md)
- [Развёртывание и эксплуатация](docs/DEPLOY.md)
