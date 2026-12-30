# API БПЛ — HTTP-маршруты

Справочник сверен с `@router.*` в `app/routers/*.py` и `@app.get("/healthz")` в `app/main.py`: 118 endpoint'ов (117 в роутерах + `/healthz`). Базовый URL по умолчанию — `http://127.0.0.1:8090` (`BPL_PUBLIC_URL`). Приложение — SSR (Jinja2) + несколько JSON-маршрутов; REST API для изменения данных не предоставляется (кроме POST-форм с CSRF).

## Общие правила

- **Сессия**: `SessionMiddleware` (`secret_key=BPL_SECRET_KEY` или `$BPL_DATA_DIR/secret.key`), `same_site=lax`, `https_only=BPL_COOKIE_SECURE`, `max_age=BPL_SESSION_MAX_AGE` (по умолчанию 43200 с = 12 ч). В сессии хранятся `uid`, `csrf`, `flash`, `pending_uid`, `reset_phone`.
- **CSRF**: все `POST`-маршруты, помеченные `dependencies=[Depends(csrf_protect)]`, требуют поле формы `csrf_token` или заголовок `x-csrf-token`, совпадающий с `request.session["csrf"]`. Несовпадение → **400** (`{"detail": "CSRF-токен отсутствует или неверен. Обновите страницу."}` для `/api/*`, иначе страница ошибки 400). GET/HEAD/OPTIONS не проверяются.
- **Согласия**: middleware (`app/main.py`) при наличии не принятых пользователем текущих `consent_versions` перенаправляет HTML-запросы на `GET /consent` (303), а `/api/*` отвечает **409** `{"detail": "Требуется актуальное согласие с документами"}`. Исключения префиксы: `/static/`, `/healthz`, `/consent`, `/logout`, `/unsubscribe/`, `/subscriptions/confirm/`, `/docs/`, `/api/health`.
- **Заблокированный аккаунт**: сессия сбрасывается, flash «Учётная запись заблокирована…».
- **Редиректы**: успешные POST для HTML-маршрутов возвращают `303 See Other`; ошибки показываются flash-сообщением + 303 на исходную страницу (или 422 при рендере формы с ошибками). `/login?next=…` сохраняет целевой путь при `AuthRequired`.
- **Коды ошибок**:
  - `400` — неверный/отсутствующий CSRF-токен;
  - `401` — только для `/api/*` при `AuthRequired` (`{"detail": "Требуется вход"}`); для HTML — 303 на `/login`;
  - `403` — `ForbiddenError`: для `/api/*` JSON `{"detail": "…"}`, для HTML страница `errors/403.html` (недостаточно прав, чужой объект);
  - `404` — объект не найден или недоступен (страница `errors/404.html` / JSON для `/api/*`);
  - `409` — устаревшие согласия на `/api/*`;
  - `422` — некорректные данные формы/запроса (`RequestValidationError` → `errors/error.html` или JSON `{"detail": "Некорректные данные запроса"}` для `/api/*`); часть POST возвращает 422 при рендере формы с ошибками валидации.
- **Обозначения ролей в таблицах**: `Гость` — без входа; `Агент` — `role=agent`; `Заказчик` — `role=customer` с `owner`/`manager`/`observer`; `Админ` — `role=admin` с указанным правом; `Суперадмин` — `role=superadmin` (все права + настройки/доступ). «Все POST» ниже подразумевают CSRF, если не указано иное.

---

## 1. Публичные страницы (`pages_public.py`, `app/main.py`)

| Метод | Путь | Доступ | Поля / параметры | Ответ / редирект |
| --- | --- | --- | --- | --- |
| GET | `/` | Гость, все роли | — | Главная: поиск VIN/номера (`form action="/catalog"`, поле `q`), категории и регионы ссылками, 6 последних опубликованных объявлений, счётчики `published`, `regions` |
| GET | `/catalog` | Гость, все роли | `q`, `region` (slug), `category`, `page` (≥1), `per_page` (1..50, по умолчанию 12) | Опубликованные объявления (по 12 на страницу), фильтры и категории; поиск по названию, описанию, VIN/заводскому/госномеру, марке/модели с нормализацией Unicode (регистр кириллицы/латиницы, пробелы, дефисы); параметры сохраняются в ссылках пагинации |
| GET | `/catalog/{public_id}` | Гость, все роли | `public_id` (`PL-…`) | Обезличенная карточка `public_listing_detail` для статусов `published`/`paused`/`closed` (статус виден бейджем, форма находки только для `published`); для `draft`/`pending_moderation`/`returned`/`rejected` — 404. Гость на карточке видит «Сообщить о находке» → `/login?next=/catalog/{PL}` с возвратом |
| GET | `/map` | Гость, все роли | `q`, `region` (slug), `category` | Страница карты регионов `REGIONS` с фильтрами `#map-filters`; JS обновляет SVG и `/api/map` без перезагрузки и синхронизирует URL (`replaceState`) |
| GET | `/healthz` | Гость | — | JSON `{"status":"ok","version":"0.1.0","time":"<UTC> Z"}` |

## 2. Регистрация, вход, согласия и ссылки (`pages_auth.py`)

| Метод | Путь | Доступ | Поля / параметры | Ответ / редирект |
| --- | --- | --- | --- | --- |
| GET | `/register` | Гость | — | Форма регистрации; при входе уже выполненном → 303 на кабинет по роли |
| POST | `/register` | Гость | `role` (`agent`/`customer`), `name`, `phone`, `email`, `password`, `password2`, `org_name`, `inn`, `agree_rules`, `agree_privacy`, `agree_rewards`, `csrf_token` | 422 при ошибках; иначе создаёт `AG-…`/`US-…` (+ `LC-…` и `owner` для заказчика), принимает текущие согласия, шлёт SMS-код (`purpose=register`), 303 `/verify`. Аудит `auth.register` |
| GET | `/verify` | Регистрация (`pending_uid`) | — | Форма ввода SMS-кода; без `pending_uid` → 303 `/login` |
| POST | `/verify` | Регистрация | `code`, `csrf_token` | Проверка HMAC-кода (`sms_codes`), лимит 5 попыток / блок 15 мин; при успехе `phone_verified_at`, вход в сессию, 303 на кабинет; иначе 303 `/verify` или `/register`. Аудит `auth.phone_verified` |
| POST | `/verify/resend` | Регистрация | `csrf_token` | Повторная отправка кода с кулдауном `BPL_SMS_RESEND_COOLDOWN` (60 с); 303 `/verify` или `/register` |
| GET | `/login` | Гость | `next` | Форма входа; если уже авторизован → 303 на `safe_next(next, home_for(user))` |
| POST | `/login` | Гость | `phone`, `password`, `next`, `csrf_token` | При неверных данных → 303 `/login`, аудит `auth.login_failed`; после 5 неверных попыток за 15 мин (`login_max_attempts`/`login_lock_minutes`) вход временно блокируется: «Слишком много неверных попыток входа. Повторите через N мин.», аудит `auth.login_locked`, верный пароль тоже отклоняется; успешный вход сбрасывает счётчик; при не подтверждённом телефоне → 303 `/verify`; иначе сессия, аудит `auth.login`, 303 на `safe_next` |
| POST | `/logout` | Вошедший | `csrf_token` | Очистка сессии, аудит `auth.logout`, 303 `/` |
| GET | `/forgot` | Гость | — | Форма запроса SMS на восстановление |
| POST | `/forgot` | Гость | `phone`, `csrf_token` | Отправка кода (`purpose=reset`), 303 `/reset` |
| GET | `/reset` | Гость | — | Форма нового пароля (телефон из сессии) |
| POST | `/reset` | Гость | `phone`, `code`, `password`, `password2`, `csrf_token` | Проверка кода и пароля (≥8), смена `password_hash`, аудит `auth.password_reset`, 303 `/login` |
| GET | `/consent` | Вошедший | — | Текущие версии `rules`, `privacy`, `reward_terms`, форма принятия недостающих; «История принятых согласий» с версией, заголовком и временем принятия (`Принято: …`) |
| POST | `/consent` | Вошедший | `agree_<version_id>` для каждой текущей версии, `csrf_token` | Запись `consent_acceptances` + аудит `consent.accept` (объект `consent`, `object_public_id=<kind>:<version>`, `after.kind/version/accepted_at`; повторно уже принятое согласие аудит не дублирует), 303 `/` |
| GET | `/docs/{kind}` | Гость | `kind` ∈ `rules`, `privacy`, `reward_terms` | Текст текущей версии документа; иначе 404 |
| GET | `/help` | Гость | — | Справка и контакты администрации из настройки `contact_admin` |
| GET | `/subscriptions/confirm/{token}` | Гость | `confirm_token` | Активация подписки (`is_confirmed=True`, `confirmed_at`), аудит `subscription.confirm`; 303 `/agent/subscriptions` для агента, иначе `/` |
| GET | `/unsubscribe/{token}` | Гость | `unsubscribe_token` | Отписка без входа (`unsubscribed_at`, `is_confirmed=False`), аудит `subscription.unsubscribe`; 303 `/` |

## 3. Кабинет агента (`pages_agent.py`)

| Метод | Путь | Доступ | Поля / параметры | Ответ / редирект |
| --- | --- | --- | --- | --- |
| GET | `/agent/findings` | Агент | — | Только свои находки: `FD-…`, объявление, статус, `server_time`, `discovered_at` («Обнаружено»), число файлов |
| GET | `/agent/findings/new` | Агент | `listing` (`PL-…`) | Форма находки (включая необязательную «Дату обнаружения», `type=date`) |
| POST | `/agent/findings/new` | Агент | `listing_public_id`, `description`, `location_text`, `discovered_at` (`YYYY-MM-DD`, необязательно, не в будущем), `lat`, `lng`, `reliability_confirmed=1`, `idempotency_key`, `files` (multipart), `csrf_token` | См. «Идемпотентность находки» ниже. Успех: `FD-…`, `server_time`, статус `received`, две ветки тикетов, первое сообщение и файлы, аудит `finding.create` (в т.ч. `discovered_at`) / `finding.file_added`, уведомление админам с правом `findings`, 303 `/agent/findings/{FD}` |
| GET | `/agent/findings/{fd}` | Агент (своя) | `fd` (`FD-…`) | Детали находки, загруженные оригиналы, ссылка на тикет, кнопка заявки при `confirmed`/`completed` |
| POST | `/agent/findings/{fd}/files` | Агент (своя) | `files` (multipart), `version_of` (id базового файла для новой версии), `csrf_token` | Лимит `max_files_per_finding` (20), версии `version_group`/`version`; аудит `finding.file_added`; 303 на находку |
| POST | `/agent/findings/{fd}/claim` | Агент (своя) | `confirm_terms=1`, `csrf_token` | Только `confirmed`/`completed` и без существующей заявки; без `confirm_terms` отказ; создаёт `RW-…` (`claimed`, `conditions_confirmed_at`, `amount_rub=NULL`), аудит `reward.claim`, уведомления админам (`rewards`) и owner/manager, 303 `/rewards` |
| GET | `/agent/tickets` | Агент | — | Тикеты `agent_admin` по своим находкам |
| GET | `/agent/tickets/{ticket_id}` | Агент (свой тикет) | `ticket_id` | Переписка и вложения своей ветки |
| POST | `/agent/tickets/{ticket_id}/messages` | Агент (свой тикет) | `body`, `files` (multipart), `csrf_token` | `Message(kind="user", is_copy=False)`, аудит `message.create`, уведомление админам с правом `tickets`, 303 `/agent/tickets/{id}` |
| GET | `/agent/subscriptions` | Агент | — | Подписка, последние 50 in-app уведомлений |
| POST | `/agent/subscriptions` | Агент | `email`, `regions` (multi, slug), `frequency` (`daily`/`weekly`), `consent_confirmed=1`, `csrf_token` | Создаёт/обновляет `Subscription`, сбрасывает `is_confirmed=False`, новые `confirm_token`/`unsubscribe_token`, письмо со ссылкой `{BPL_PUBLIC_URL}/subscriptions/confirm/{token}`, аудит `subscription.request`, 303 `/agent/subscriptions` |
| POST | `/agent/notifications/read-all` | Агент | `csrf_token` | Отметить все уведомления прочитанными, 303 `/agent/subscriptions` |
| POST | `/agent/notifications/{notif_id}/read` | Агент (своё) | `notif_id`, `csrf_token` | Отметить одно уведомление, 303 `/agent/subscriptions` |
| GET | `/agent/profile` | Агент | — | Профиль: `public_id` (`AG-…`), контакты только для БПЛ, домашний регион, **выбранные регионы** и статус подписки, статус подтверждения email (badge «подтверждён»/«не подтверждён» + время), **история** последних 15 событий по профилю/находкам (событие, код, время UTC/МСК) |
| POST | `/agent/profile` | Агент | `name`, `email`, `contact_info`, `home_region`, `csrf_token` | Обновление профиля, аудит `profile.update` (в `after` — `email_verified_at`); при смене email `email_verified_at` сбрасывается и отправляется письмо `profile_email_confirm` со ссылкой `/agent/email/confirm/{token}`, аудит `profile.email_confirm_sent`; 303 `/agent/profile` |
| POST | `/agent/profile/email/confirm` | Агент | `csrf_token` | Повторно отправляет письмо `profile_email_confirm` со ссылкой подтверждения на текущий email профиля (без email — flash-ошибка), аудит `profile.email_confirm_sent`, 303 `/agent/profile` |
| GET | `/agent/email/confirm/{token}` | Гость (ссылка из письма) | `token` (подписанный, срок 7 дней, значение `AG-…\|email`) | Подтверждает email: `email_verified_at=now_utc()`, аудит `profile.email_confirmed`; при несовпадении текущего email со ссылкой/истёкшем токене — flash-ошибка без изменения; 303 `/agent/profile` |

## 4. Кабинет заказчика (`pages_customer.py`)

| Метод | Путь | Доступ | Поля / параметры | Ответ / редирект |
| --- | --- | --- | --- | --- |
| GET | `/customer/listings` | Заказчик (все роли орг.) | `status` (статус объявления), `q` (поиск по названию/идентификаторам без учёта регистра/пробелов/дефисов), `page` (≥1; 20 на страницу) | Объявления активной организации и переключатель организаций (если членств несколько); фильтры сохраняются в формах и ссылках пагинации; неизвестный статус игнорируется |
| GET | `/customer/listings/new` | Заказчик (`owner`/`manager`) | — | Форма создания объявления |
| POST | `/customer/listings/new` | Заказчик (`owner`/`manager`) | `title`, `description`, `public_title`, `public_description`, `reward_terms`, `internal_notes`, `category`, `brand`, `model`, `year`, `color`, `vin`, `factory_no`, `plate`, `region`, `csrf_token` | Создаёт `Equipment` + `Listing` (`draft`), нормализует идентификаторы/регион, аудит `listing.create`, 303 `/customer/listings/{PL}` |
| GET | `/customer/listings/{pl_id}` | Заказчик (своей орг.) | `pl_id` (`PL-…`) | Карточка/редактор; 404 для чужой организации |
| POST | `/customer/listings/{pl_id}` | Заказчик (`owner`/`manager`, `draft`/`returned`) | те же поля формы, `csrf_token` | Правка, аудит `listing.update`, 303 на карточку |
| POST | `/customer/listings/{pl_id}/submit` | Заказчик (`owner`/`manager`) | `csrf_token` | Требует `verification_status == "verified"` и статус `draft`/`returned`; при неполных обязательных полях — flash со списком, черновик сохраняется; успех: `pending_moderation`, `submitted_at`, аудит `listing.submit`, уведомление админам с правом `listings`, 303 на карточку |
| POST | `/customer/listings/{pl_id}/photos` | Заказчик (`owner`/`manager`) | `photos` (multipart, несколько), `csrf_token` | Только изображения, ≤ `max_photos_per_listing` (30), ≤ `max_file_size` (20 МБ); аудит `listing.photo_added`, 303 на карточку |
| POST | `/customer/listings/{pl_id}/close-request` | Заказчик (`owner`/`manager`) | `csrf_token` | Для `published`/`paused`: `closure_requested_at`, аудит `listing.close_requested`, 303 на карточку |
| GET | `/customer/listings/{pl_id}/results` | Заказчик (все роли орг.) | `pl_id` | Переданные находки (`transferred`, `confirmed`, `disputed`, `completed`) в проекции `customer_result`: описание — ТОЛЬКО одобренный администратором текст (сырое `finding.description` не показывается, контакты маскируются), `location_text` маскируется, PII/координат агента нет; вложения — только копии `is_copy=True` из ветки `customer_admin`; суммы — только при `ctx.can_view_rewards()`; подтверждение/оспаривание — только `owner`/`manager` (наблюдателю 403) |
| POST | `/customer/listings/{pl_id}/results/{fd_id}/confirm` | Заказчик (`owner`/`manager`) | `fd_id`, `csrf_token` | Переход `transferred → confirmed` по матрице, `confirmed_at`, аудит `finding.status`, уведомления агенту и админам, 303 на.results |
| POST | `/customer/listings/{pl_id}/results/{fd_id}/dispute` | Заказчик (`owner`/`manager`) | `reason` (обязателен), `csrf_token` | Переход `transferred → disputed`, `disputed_at`, аудит `finding.status`, уведомления, 303 на results |
| GET | `/customer/tickets` | Заказчик | — | Только тикеты `customer_admin` своей организации |
| GET | `/customer/tickets/{ticket_id}` | Заказчик (свой тикет) | `ticket_id` | Переписка без данных агента |
| POST | `/customer/tickets/{ticket_id}/messages` | Заказчик (свой тикет) | `body`, `files` (multipart), `csrf_token` | `Message(kind="user", is_copy=False)`, аудит `message.create`, уведомление админам `tickets`, 303 `/customer/tickets/{id}` |
| GET | `/customer/profile` | Заказчик | — | Профиль и реквизиты организации (`LC-…`), статус верификации, список загруженных документов («Документы для проверки») |
| POST | `/customer/profile/documents` | Заказчик (`owner`) | `documents` (multipart, несколько), `csrf_token` | Документы организации для проверки: PDF/DOCX/JPG/JPEG/PNG, до лимита размера; создаёт `OrganizationDocument`, файлы в `uploads/orgs/{org.id}`; аудит `org.document_uploaded` на каждый файл; менеджер и наблюдатель → 403; недопустимый тип/пустая отправка → flash + 303 `/customer/profile` |
| POST | `/customer/profile` | Заказчик (`owner`/`manager`) | `name`, `inn`, `ogrn`, `requisites`, `contact_person`, `contact_phone`, `contact_email`, `csrf_token` | Обновление, аудит `org.update`, 303 `/customer/profile` |
| POST | `/customer/profile/submit-verification` | Заказчик (`owner`) | `authority_confirmed=1`, `csrf_token` | `verification_status = pending`, `verification_submitted_at`, аудит `org.submit_verification`, 303 `/customer/profile` |
| GET | `/customer/staff` | Заказчик (`owner`) | — | Сотрудники организации и их права |
| POST | `/customer/staff/add` | Заказчик (`owner`) | `phone`, `role` (`manager`/`observer`), `view_reward_amounts` (только для manager), `csrf_token` | Добавляет существующего `customer`, если он ещё не состоит в текущей организации (членство в других организациях сохраняется — мульти-организационный сотрудник); агент/владелец-роль/неизвестный телефон отклоняются; аудит `staff.add` (`organization`, `role`, `view_reward_amounts`), 303 `/customer/staff` |
| POST | `/customer/staff/{member_id}/update` | Заказчик (`owner`) | `role`, `view_reward_amounts`, `csrf_token` | Нельзя менять владельца; аудит `staff.update`, 303 `/customer/staff` |
| POST | `/customer/staff/{member_id}/remove` | Заказчик (`owner`) | `csrf_token` | Нельзя удалить владельца; снимается членство только в текущей организации (членства в других организациях остаются); аудит `staff.remove`, 303 `/customer/staff` |
| POST | `/customer/org/switch` | Заказчик (любое членство) | `org` (`LC-…`/id/`public_id`), `csrf_token` | Переключает активную организацию среди своих членств (`session.active_org`), аудит `org.switch`; возврат на безопасный локальный Referer (иначе `/`); чужая организация → flash + 303 `/` |

## 5. Вознаграждения — общий кабинет (`pages_rewards.py`)

| Метод | Путь | Доступ | Поля / параметры | Ответ / редирект |
| --- | --- | --- | --- | --- |
| GET | `/rewards` | Агент, заказчик; админ → 303 `/admin/rewards`; гость → `/login` | — | Агент — свои заявки; заказчик — заявки своей организации (сумма скрыта, если не `ctx.can_view_rewards()`) |
| GET | `/rewards/{rw_id}` | Агент (своя), заказчик (своей орг.) | `rw_id` (`RW-…`) | Деталь, история `RewardDecision`, ссылки на находку/объявление; без PII агента для заказчика; админ → 303 `/admin/rewards/{rw_id}` |

## 6. Админ A: дашборд, организации, модерация объявлений, пользователи (`pages_admin.py`)

| Метод | Путь | Доступ | Поля / параметры | Ответ / редирект |
| --- | --- | --- | --- | --- |
| GET | `/admin` | Админ / суперадмин | — | Очереди и счётчики по правам |
| GET | `/admin/orgs` | `orgs` | `status` (`pending`/`verified`/`rejected`/`unverified`/`all`) | Список организаций с фильтром статуса; колонка «Документы» со ссылками на скачивание (только с правом `orgs`) |
| GET | `/admin/orgs/{lc_id}/documents/{doc_id}` | `orgs` | `lc_id`, `doc_id` | Скачивание документа организации (`OrganizationDocument`), проверка принадлежности организации; аудит `file.download` (`object_type=org_doc`, `object_public_id=OD-{id}`); 404 для чужой организации/отсутствующего файла |
| POST | `/admin/orgs/{lc_id}/verify` | `orgs` | `lc_id`, `csrf_token` | `verification_status=verified`, `verified_at`, `verified_by_id`; аудит `org.verify`, уведомление owner, 303 `/admin/orgs` |
| POST | `/admin/orgs/{lc_id}/reject` | `orgs` | `reason` (обязателен), `csrf_token` | `rejected`, `verification_reason`; аудит `org.reject`, 303 `/admin/orgs` |
| GET | `/admin/moderation/listings` | `listings` | `status` | Очередь объявлений по статусам |
| GET | `/admin/moderation/listings/{pl_id}` | `listings` | `pl_id` | Исходная и публичная версии, отчёт `mask_report` о риске контактов, фото и `listing_revisions` |
| POST | `/admin/moderation/listings/{pl_id}/publish` | `listings` | `csrf_token` | Только `pending_moderation`, организация `verified`, заполнены `public_title` и `public_description`; `published_at`, аудит `listing.publish`, ревизия, уведомление owner/manager, 303 `/admin/moderation/listings` |
| POST | `/admin/moderation/listings/{pl_id}/return` | `listings` | `reason` (обязателен), `csrf_token` | `returned`, `moderation_comment`, аудит `listing.return`, ревизия, 303 на карточку модерации |
| POST | `/admin/moderation/listings/{pl_id}/reject` | `listings` | `reason` (обязателен), `csrf_token` | `rejected`, аудит `listing.reject`, 303 на карточку модерации |
| POST | `/admin/moderation/listings/{pl_id}/pause` | `listings` | `reason` (обязателен), `csrf_token` | `paused`, аудит `listing.pause`, 303 на карточку модерации |
| POST | `/admin/moderation/listings/{pl_id}/resume` | `listings` | `reason` (обязателен), `csrf_token` | `published`, аудит `listing.resume`, 303 на карточку модерации |
| POST | `/admin/moderation/listings/{pl_id}/close` | `listings` | `reason` (обязателен), `csrf_token` | `closed`, `closed_at`, `closed_reason`, аудит `listing.close`, 303 на карточку модерации |
| GET | `/admin/users` | `users` | `q` | Поиск пользователей |
| POST | `/admin/users/{public_id}/block` | `users` | `reason` (обязателен), `csrf_token` | `is_blocked=True`, `block_reason`, аудит `user.block`; нельзя блокировать себя или superadmin; 303 `/admin/users` |
| POST | `/admin/users/{public_id}/unblock` | `users` | `csrf_token` | `is_blocked=False`, аудит `user.unblock`, 303 `/admin/users` |

## 7. Админ B: дела, материалы и передача (`pages_admin_cases.py`)

| Метод | Путь | Доступ | Поля / параметры | Ответ / редирект |
| --- | --- | --- | --- | --- |
| GET | `/admin/cases` | любое из `findings`, `tickets`, `materials`, `rewards` | `status`, `q` | Список дел с фильтрами |
| GET | `/admin/cases/{fd_id}` | любое из `findings`, `tickets`, `materials`, `rewards` | `fd_id`, `?reveal=contacts\|coords\|identity` | Карточка дела: обе ветки, оригиналы и копии, файлы, статус, ответственный, кнопки переходов; `eq_public_id` (ID техники `EQ-…`), `discovered_at`, журнал передачи `transfer_history` (`MessageRedaction`: исходный и очищенный текст), история аудита. При `reveal` требует активный грант (`active_grant`) → показываются чувствительные данные и пишется аудит `sensitive.access` с `reason` гранта; без гранта — flash-ошибка и данные не показываются |
| POST | `/admin/cases/{fd_id}/assign` | то же | `admin_id`, `csrf_token` | Назначение `assigned_admin_id`, аудит `case.assign`, 303 на карточку |
| POST | `/admin/cases/{fd_id}/tickets/{ticket_id}/reply` | то же | `body`, `files` (multipart), `csrf_token` | Ответ админа в выбранную ветку, аудит `message.create`, уведомление стороне, 303 на карточку |
| POST | `/admin/cases/{fd_id}/transfer` | то же | `source_message_id` (из `agent_admin`), `masked_body`, `file_ids` (оригиналы агента), `reason`, `csrf_token` | Агент → заказчик: `mask_text(masked_body or source.body)`, `Message(kind="admin", is_copy=True, approved_for_transfer=True)`, `MessageRedaction`, копии файлов через `make_transmitted_copy` (EXIF для изображений, маскировка текста и метаданных PDF/DOCX), отметка источника `approved_for_transfer`; при `on_review` → `transferred` (`transferred_at`); аудит `message.transfer` с `before.body` (исходник) и `after.body`/`after.files` (очищенное) (+ `finding.status`), уведомление owner/manager, 303 на карточку |
| POST | `/admin/cases/{fd_id}/forward` | то же | `source_message_id` (из `customer_admin`), `masked_body`, `file_ids`, `reason`, `csrf_token` | Заказчик → агент по той же схеме (с `before.body`/`after.body`/`files` в аудите), аудит `message.forward`, уведомление агента, 303 на карточку |
| POST | `/admin/cases/{fd_id}/status` | то же | `to_status`, `reason`, `csrf_token` | Переход находки по матрице (`app/statuses.py`), `clarification_reason`/`transferred_at`/`completed_at` и т. д., аудит `finding.status`, уведомления, 303 на карточку |
| GET | `/admin/moderation/materials` | любое из `materials`, `tickets`, `findings` | `flow` (по умолчанию `pending`) | Сообщения, ещё не переданные другой стороне (`approved_for_transfer=False`), с кратким отчётом `mask_report`; у файлов-оригиналов — **метаданные файла** (EXIF фото: камера/модель/дата/GPS; PDF: автор/производитель/заголовок/даты; DOCX: автор/заголовок/даты), «не обнаружены» при отсутствии |

## 8. Админ C: вознаграждения, тикеты, аудит, настройки, доступ (`pages_admin_ops.py`)

| Метод | Путь | Доступ | Поля / параметры | Ответ / редирект |
| --- | --- | --- | --- | --- |
| GET | `/admin/rewards` | `rewards` или `findings` | `status` | Все заявки с фильтром |
| GET | `/admin/rewards/{rw_id}` | `rewards` или `findings` | `rw_id` | Деталь заявки, история решений, формы действий |
| POST | `/admin/rewards/{rw_id}/approve` | `rewards` или `findings` | `amount_rub` (целое > 0), `reason`, `csrf_token` | `claimed`/`under_review`/`disputed` → `under_review` (если `claimed`) → `approved`, запись `RewardDecision`, аудит `reward.approve`, 303 `/admin/rewards/{RW}` |
| POST | `/admin/rewards/{rw_id}/reject` | `rewards` или `findings` | `reason` (обязателен), `csrf_token` | → `rejected`, `RewardDecision`, аудит `reward.reject`, 303 на заявку |
| POST | `/admin/rewards/{rw_id}/dispute` | `rewards` или `findings` | `reason` (обязателен), `csrf_token` | → `disputed`, `RewardDecision`, аудит `reward.dispute`, 303 на заявку |
| POST | `/admin/rewards/{rw_id}/paid` | `rewards` или `findings` | `document` (обязателен), `reason`, `amount_rub` (опционально), `csrf_token` | Только из `approved`; без `document` отказ (матрица); `payment_document`, `paid_at`, `paid_recorded_by_id`, аудит `reward.paid`, 303 на заявку |
| POST | `/admin/rewards/{rw_id}/close` | `rewards` или `findings` | `reason` (для `approved`), `csrf_token` | Из `approved`/`rejected`/`paid` → `closed`, аудит `reward.close`, 303 на заявку |
| POST | `/admin/rewards/{rw_id}/transition` | `rewards` или `findings` | `to_status`, `reason`, `document`, `amount_rub`, `csrf_token` | Общий переход по матрице `status_transitions`; аудит `reward.decision`, `RewardDecision`, уведомление, 303 на заявку |
| GET | `/admin/tickets` | `tickets` или `findings` | `flow` (`agent_admin`/`customer_admin`), `status` | Обзор всех обращений |
| GET | `/admin/tickets/{ticket_id}` | то же | `ticket_id` | Деталь тикета и переписка |
| POST | `/admin/tickets/{ticket_id}/messages` | то же | `body`, `files` (multipart), `csrf_token` | Ответ админа в тикет, аудит `message.create`, 303 `/admin/tickets/{id}` |
| GET | `/admin/audit` | `audit` | `actor`, `object`, `action`, `date_from`, `date_to`, `page` | Журнал с UTC и МСК (`fmt_both`), пагинация |
| GET | `/admin/audit.csv` | **суперадмин** | — | CSV с BOM: `id, at_utc, at_msk, actor_public_id, actor_role, action, object_type, object_public_id, related_ids, before, after, ip, legal_basis, reason`; аудит `audit.export` |
| GET | `/admin/audit/export.csv` | **суперадмин** | — | Алиас того же экспорта |
| GET | `/admin/settings` | **суперадмин** | — | Текущие настройки (`EDITABLE_SETTINGS`) и шаблоны писем |
| POST | `/admin/settings` | **суперадмин** | ключи `sms_max_attempts`, `sms_lock_minutes`, `sms_code_ttl_minutes`, `sms_resend_cooldown_seconds`, `login_max_attempts`, `login_lock_minutes`, `max_file_size_mb`, `max_files_per_finding`, `max_photos_per_listing`, `legal_basis`, `contact_admin`; шаблоны `template_<key>` / `notification_templates.<key>` / `notification_templates`, `csrf_token` | Аудит `settings.update`, 303 `/admin/settings`; недопустимые ключи отклоняются |
| POST | `/admin/settings/docs` | **суперадмин** | `kind` (`rules`/`privacy`/`reward_terms`), `version`, `title`, `body`, `csrf_token` | Публикация новой текущей версии согласия (прошлые `is_current=False`), аудит `consent.publish`; затем у пользователей с устаревшим согласием middleware требует `/consent` |
| GET | `/admin/access` | `audit` или `users` (или суперадмин) | — | Администраторы, их права, выданные гранты |
| POST | `/admin/access` | **суперадмин** | `scope`, `admin_id`, `reason`, `legal_basis`, `expires_at` или `hours`, `csrf_token` | Выдача гранта `SensitiveAccessGrant`; аудит `sensitive.grant`; 303 `/admin/access` |
| POST | `/admin/access/grants` | **суперадмин** | те же поля | Алиас выдачи гранта |
| POST | `/admin/access/{grant_id}/revoke` | **суперадмин** | `grant_id`, `csrf_token` | Отзыв (`revoked_at`), аудит `sensitive.revoke`, 303 `/admin/access` |
| POST | `/admin/access/grants/{grant_id}/revoke` | **суперадмин** | `grant_id`, `csrf_token` | Алиас отзыва |
| POST | `/admin/access/admins` | **суперадмин** | `phone`, `name`, `password` (≥8), `email`, `permissions` (multi из `ADMIN_PERMS`), `csrf_token` | Создаёт `role=admin` (никогда не superadmin), аудит `admin.grant`, 303 `/admin/access` |
| POST | `/admin/access/admins/{target}/permissions` | **суперадмин** | `target` (`US-…` или id), `permissions` (multi), `csrf_token` | Замена набора прав (нельзя менять superadmin), действует сразу, аудит `admin.grant`, 303 `/admin/access` |

## 9. Файлы и медиа (`files.py`)

| Метод | Путь | Доступ | Поля / параметры | Ответ / редирект |
| --- | --- | --- | --- | --- |
| GET | `/files/{file_id}` | Админ с `materials`/`findings`/`tickets` (или суперадмин); агент — свои оригиналы и копии по своей находке; заказчик — вложения своей ветки `customer_admin` своей организации | `file_id`, `download=1` (по умолчанию `inline`) | `FileResponse`; аудит `file.download` (`FL-{id}`); 404 нет файла / 403 недоступен. Прямых публичных путей к оригиналам нет. Передаваемые заказчику копии PDF/DOCX создаются как `masked_copy` с запиской текста и очисткой метаданных; оригиналы не меняются |
| GET | `/media/listing/{photo_id}` | Публично для `published`; иначе админ с `listings` или сотрудник организации-владельца | `photo_id` | `FileResponse` (`inline`); 403/404 |

## 10. JSON API каталога, карты и здоровья (`pages_public.py`, `api.py`, `app/main.py`)

Все JSON-маршруты публичны, отдают только `published`-объявления, не содержат контактов, скрытых полей и точных координат находок.

| Метод | Путь | Параметры | Ответ |
| --- | --- | --- | --- |
| GET | `/api/listings` | `q`, `region`, `category`, `page` (≥1), `per_page` (1..50, по умолчанию 12) | `{"items": [public_listing_card], "page": 1, "pages": N, "per_page": 12, "total": N}`; `q` нормализует регистр (в т.ч. кириллицу), пробелы и дефисы; в карточке есть `vin`, `factory_no`, `plate` |
| GET | `/api/map` | `q`, `region` (slug), `category` | `{"regions": [{"slug","name","lat","lon","count","items":[≤8 карточек]}], "total": N}`: без фильтров — все регионы `REGIONS` (в т.ч. с `count: 0`), при активных фильтрах — только регионы с совпадениями; точные координаты находок не отдаются |
| GET | `/api/health` | — | `{"status": "ok"}` |
| GET | `/healthz` | — | `{"status": "ok", "version": "0.1.0", "time": "<UTC ISO> Z"}` |

Пример `GET /api/listings?q=...&region=...&page=1&per_page=12`:

```json
{
  "items": [
    {
      "public_id": "PL-000001",
      "title": "Обезличенное название",
      "category": "Спецтехника",
      "brand": "Caterpillar",
      "model": "320D",
      "year": 2019,
      "region": "moscow",
      "region_name": "Москва",
      "reward_terms": "Условия вознаграждения",
      "published_at": "2026-12-28T04:30:00Z",
      "url": "/catalog/PL-000001",
      "vin": "X1234567890123456",
      "factory_no": "FN-001",
      "plate": "А123ВС77"
    }
  ],
  "page": 1,
  "pages": 1,
  "per_page": 12,
  "total": 1
}
```

Карточка `/catalog/{public_id}` (`public_listing_detail`) дополнительно содержит `description` (только публичное описание — внутреннее `listing.description` не подставляется), `color`, `vin`, `factory_no`, `plate`, `status`, `photos: [{"id": 1, "url": "/media/listing/1"}]`.

Пример `GET /api/map` (фрагмент):

```json
{
  "regions": [
    {"slug": "moscow", "name": "Москва", "lat": 55.7558, "lon": 37.6173, "count": 1, "items": [/* public_listing_card */]},
    {"slug": "spb", "name": "Санкт-Петербург", "lat": 59.9343, "lon": 30.3351, "count": 0, "items": []}
  ],
  "total": 1
}
```

## Идемпотентность находки

`POST /agent/findings/new` принимает `idempotency_key` (поле формы; при отсутствии может генерироваться формой). В БД действует `UniqueConstraint("agent_id", "idempotency_key", name="uq_finding_idem")`. Повторная отправка с тем же `(agent_id, idempotency_key)` находит существующую находку и возвращает **303** на `/agent/findings/{FD}` без создания дубля и без повторной записи файлов/аудита. Каждая находка получает монотонный `public_id` вида `FD-000001` (таблица `sequences`, префикс `FD`) и серверное время `server_time` (`now_utc()`); `reliability_confirmed=1` обязателен; объявление должно существовать и быть `published`. Необязательная `discovered_at` (`YYYY-MM-DD`, не в будущем) сохраняется в `Finding.discovered_at`, пишется в аудит `finding.create` и показывается в карточках агента/админа/результатов. Ошибка валидации файла до создания находки не оставляет записи.

## Лимиты файлов и проверки

- Разрешённые расширения: `.jpg`, `.jpeg`, `.png`, `.webp`, `.heic`, `.heif`, `.pdf`, `.docx`; MIME — `image/jpeg`, `image/png`, `image/webp`, `image/heic`, `image/heif`, `application/pdf`, `application/vnd.openxmlformats-officedocument.wordprocessingml.document`. Запрещены исполняемые файлы и архивы (`FORBIDDEN_EXT` в `app/constants.py`).
- Размер одного файла — `BPL_MAX_FILE_SIZE` / настройка `max_file_size_mb` (по умолчанию 20 МБ); до 20 оригиналов на находку (`BPL_MAX_FILES_PER_FINDING` / `max_files_per_finding`), до 30 фото на объявление (`BPL_MAX_PHOTOS_PER_LISTING` / `max_photos_per_listing`).
- `app/services/files.py`: проверка EICAR, сигнатур MZ/ELF/Mach-O, активного содержимого PDF, макросов/встроенных объектов DOCX, Pillow `verify()` для JPG/PNG/WEBP и опциональный внешний антивирус `BPL_AV_SCAN_CMD` (таймаут 60 с). Ошибка → `FileValidationError`, flash + 303/422.
- Файлы хранятся под случайными UUID-именами с правами `0o600` в `$BPL_DATA_DIR/uploads`; выдача только через `/files/{id}` и `/media/listing/{id}` с проверкой прав и аудитом `file.download`. Передаваемые копии (`is_copy=True`) создаются через `make_transmitted_copy`: для JPG/PNG/WEBP удаляется EXIF (`processing=exif_stripped`), для PDF/DOCX текст маскируется (телефоны, email, ссылки, @username → `[телефон скрыт]`/`[email скрыт]`/`[ссылка скрыта]`/`[контакт скрыт]`), а метаданные документа вычищаются (`processing=masked_copy`; PDF — через pypdf, при небезопасной пересборке — запасной текстовый PDF с Unicode-шрифтом; DOCX — через python-docx, включая header/footer и `docProps`); HEIC/битые файлы копируются как есть с `processing=manual_review`. Исходный файл и его `sha256` не меняются. Зависимости: `pypdf`, `python-docx`, `lxml`, `reportlab` (запасная пересборка PDF).

## Аудит-события

Все события пишутся в `audit_events` (append-only в SQLite через триггеры) с `actor_public_id`, `actor_role`, `at` (UTC), `action`, `object_type`, `object_public_id`, `related_ids`, `before`, `after`, `ip`, `legal_basis`, `reason`.

| Группа | Действия (`action`) |
| --- | --- |
| Аутентификация и согласия | `auth.register`, `auth.phone_verified`, `auth.login`, `auth.login_failed`, `auth.login_locked`, `auth.logout`, `auth.password_reset`, `consent.accept` (в т.ч. при регистрации по каждому документу), `consent.publish` |
| Профиль и организация | `profile.update`, `profile.email_confirm_sent`, `profile.email_confirmed`, `org.update`, `org.submit_verification`, `org.verify`, `org.reject`, `org.document_uploaded`, `org.switch`, `staff.add`, `staff.update`, `staff.remove`, `user.block`, `user.unblock` |
| Объявления | `listing.create`, `listing.update`, `listing.submit`, `listing.photo_added`, `listing.close_requested`, `listing.publish`, `listing.return`, `listing.reject`, `listing.pause`, `listing.resume`, `listing.close` |
| Находки, дела, сообщения | `finding.create`, `finding.file_added`, `finding.status`, `case.assign`, `message.create`, `message.transfer`, `message.forward`, `file.download` (в т.ч. `org_doc`) |
| Вознаграждения | `reward.claim`, `reward.approve`, `reward.reject`, `reward.dispute`, `reward.paid`, `reward.close`, `reward.decision` |
| Подписки и админ-доступ | `subscription.request`, `subscription.confirm`, `subscription.unsubscribe`, `settings.update`, `admin.grant`, `sensitive.grant`, `sensitive.revoke`, `sensitive.access`, `audit.export`, `seed.demo` |

Матрица допустимых переходов статусов (`listing`, `finding`, `reward`) хранится в `status_transitions` и задаётся в `app/statuses.py`; недопустимый переход блокируется сервером (`TransitionError` → flash + 303), обязательные поля (`reason`, `document`) проверяются до изменения объекта.
