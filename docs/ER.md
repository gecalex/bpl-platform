# ER-модель БПЛ

Схема сверена с `app/models.py` (SQLAlchemy 2, `Base.metadata`) и миграциями `migrations/versions/919d7bfc9816_initial_schema.py` → `2801efe5bc21_org_verification_documents_and_finding_.py`. Всего **27 таблиц**. Это **учебный прототип**: схема не является утверждённой производственной моделью, сроки хранения и политика удаления ПДн подлежат согласованию по ТЗ §10/§23/§26.

## Диаграмма (`erDiagram`)

```mermaid
erDiagram
    users ||--o{ organization_members : "участвует"
    organizations ||--o{ organization_members : "сотрудники"
    organizations ||--o{ organization_documents : "документы для проверки"
    organizations ||--o{ equipment : "техника"
    organizations ||--o{ listings : "размещает"
    equipment ||--o| listings : "1:1 через equipment_id"
    users ||--o{ listings : "created_by_id"
    listings ||--o{ listing_photos : "фото"
    users ||--o{ listing_photos : "uploaded_by_id"
    listings ||--o{ listing_revisions : "ревизии"
    users ||--o{ listing_revisions : "editor_id"
    listings ||--o{ findings : "находки"
    users ||--o{ findings : "agent_id / assigned_admin_id"
    findings ||--o{ finding_files : "вложения"
    messages ||--o{ finding_files : "message_id"
    users ||--o{ finding_files : "uploaded_by_id"
    finding_files ||--o{ finding_files : "source_file_id / версии"
    findings ||--o{ tickets : "ветки дела"
    listings ||--o{ tickets : "тикеты"
    tickets ||--o{ messages : "сообщения"
    messages ||--o{ messages : "source_message_id"
    users ||--o{ messages : "author_id"
    messages ||--o{ message_redactions : "source_message_id"
    messages ||--o{ message_redactions : "target_message_id"
    users ||--o{ message_redactions : "edited_by_id"
    findings ||--o| reward_claims : "finding_id UNIQUE"
    listings ||--o{ reward_claims : "заявки"
    organizations ||--o{ reward_claims : "заказчик"
    users ||--o{ reward_claims : "agent_id / created_by_id"
    reward_claims ||--o{ reward_decisions : "решения"
    users ||--o{ reward_decisions : "author_id"
    users ||--o| subscriptions : "user_id UNIQUE"
    users ||--o{ notifications : "in-app"
    consent_versions ||--o{ consent_acceptances : "принятые версии"
    users ||--o{ consent_acceptances : "согласия"
    users ||--o| admin_permissions : "права админа"
    users ||--o{ sensitive_access_grants : "гранты"

    users {
        int id PK
        string public_id UK "AG-/US-, unique index"
        string role "agent|customer|admin|superadmin"
        string phone UK "unique index"
        string email
        string password_hash "scrypt"
        string name
        text contact_info
        string home_region
        datetime phone_verified_at
        datetime email_verified_at
        bool is_blocked
        datetime blocked_at
        text block_reason
        datetime last_login_at
        datetime created_at
        datetime updated_at
    }
    organizations {
        int id PK
        string public_id UK "LC-"
        string name
        string inn
        string ogrn
        text requisites
        string contact_person
        string contact_phone
        string contact_email
        string verification_status "unverified|pending|verified|rejected"
        text verification_reason
        datetime verification_submitted_at
        datetime verified_at
        int verified_by_id FK "users.id"
        bool is_blocked
        datetime blocked_at
        text block_reason
        datetime created_at
        datetime updated_at
    }
    organization_members {
        int id PK
        string public_id "= user.public_id, index"
        int organization_id FK "organizations.id"
        int user_id FK "users.id"
        string role "owner|manager|observer"
        bool view_reward_amounts
        int created_by_id FK "users.id"
        datetime created_at
        datetime updated_at
    }
    organization_documents {
        int id PK
        int organization_id FK "organizations.id, index"
        string original_filename
        string stored_path
        string content_type
        int size_bytes
        int uploaded_by_id FK "users.id"
        datetime created_at
    }
    equipment {
        int id PK
        string public_id UK "EQ-"
        int organization_id FK "organizations.id"
        string category
        string brand
        string model
        int year
        string color
        string vin
        string factory_no
        string plate
        string region "slug"
        string vin_norm
        string factory_norm
        string plate_norm
        datetime created_at
    }
    listings {
        int id PK
        string public_id UK "PL-"
        int organization_id FK "organizations.id"
        int equipment_id FK "equipment.id, UNIQUE"
        int created_by_id FK "users.id"
        string status "draft|pending_moderation|published|returned|rejected|paused|closed"
        string title
        text description
        string public_title
        text public_description
        text reward_terms
        text internal_notes
        text moderation_comment
        datetime closure_requested_at
        text closed_reason
        datetime submitted_at
        datetime published_at
        datetime closed_at
        datetime created_at
        datetime updated_at
    }
    listing_photos {
        int id PK
        int listing_id FK "listings.id"
        string original_filename
        string stored_path
        string content_type
        int size_bytes
        int sort_order
        int uploaded_by_id FK "users.id"
        datetime created_at
    }
    listing_revisions {
        int id PK
        int listing_id FK "listings.id"
        int editor_id FK "users.id"
        text note
        json snapshot
        datetime created_at
    }
    findings {
        int id PK
        string public_id UK "FD-"
        int listing_id FK "listings.id"
        int agent_id FK "users.id"
        string status "received|on_review|clarification_requested|transferred|rejected|confirmed|disputed|completed"
        text description
        string location_text
        datetime discovered_at "дата обнаружения (необязательная)"
        float lat "чувствительные"
        float lng "чувствительные"
        bool reliability_confirmed
        datetime server_time
        string idempotency_key "UNIQUE с agent_id"
        int assigned_admin_id FK "users.id"
        text reason
        text clarification_reason
        datetime transferred_at
        datetime confirmed_at
        datetime disputed_at
        datetime conditions_confirmed_at
        datetime completed_at
        datetime closed_at
        datetime created_at
        datetime updated_at
    }
    finding_files {
        int id PK
        int finding_id FK "findings.id"
        int message_id FK "messages.id"
        int uploaded_by_id FK "users.id"
        string kind
        string original_filename
        string stored_path
        string content_type
        int size_bytes
        string sha256
        string version_group
        int version
        bool is_copy "False=оригинал, True=переданная копия"
        int source_file_id FK "finding_files.id"
        string processing "exif_stripped|manual_review|copy"
        datetime created_at
    }
    tickets {
        int id PK
        int finding_id FK "findings.id"
        int listing_id FK "listings.id"
        string flow "agent_admin|customer_admin"
        string subject
        string status
        int created_by_id FK "users.id"
        int assigned_admin_id FK "users.id"
        datetime created_at
        datetime closed_at
    }
    messages {
        int id PK
        int ticket_id FK "tickets.id"
        int author_id FK "users.id"
        text body
        string kind "user|admin"
        bool is_copy
        int source_message_id FK "messages.id"
        bool approved_for_transfer
        datetime created_at
    }
    message_redactions {
        int id PK
        int source_message_id FK "messages.id"
        int target_message_id FK "messages.id"
        text original_body
        text masked_body
        int edited_by_id FK "users.id"
        text reason
        datetime created_at
    }
    reward_claims {
        int id PK
        string public_id UK "RW-"
        int finding_id FK "findings.id, UNIQUE"
        int listing_id FK "listings.id"
        int organization_id FK "organizations.id"
        int agent_id FK "users.id"
        int created_by_id FK "users.id"
        string status "claimed|under_review|approved|rejected|disputed|paid|closed"
        int amount_rub
        datetime conditions_confirmed_at
        text payment_document
        datetime paid_at
        int paid_recorded_by_id FK "users.id"
        datetime created_at
        datetime updated_at
    }
    reward_decisions {
        int id PK
        int claim_id FK "reward_claims.id"
        int author_id FK "users.id"
        string decision
        text reason
        text document
        datetime created_at
    }
    subscriptions {
        int id PK
        int user_id FK "users.id, UNIQUE"
        string email
        json regions "список slug"
        string frequency "daily|weekly"
        bool consent_confirmed
        bool is_confirmed
        string confirm_token UK
        string unsubscribe_token UK
        datetime confirmed_at
        datetime unsubscribed_at
        datetime created_at
        datetime updated_at
    }
    notifications {
        int id PK
        int user_id FK "users.id"
        string kind
        string title
        text body
        string link
        bool is_read
        datetime created_at
    }
    audit_events {
        int id PK
        datetime at "UTC, append-only"
        int actor_id "не FK"
        string actor_public_id
        string actor_role
        string action
        string object_type
        string object_public_id
        json related_ids
        json before
        json after
        string ip
        string legal_basis
        text reason
    }
    consent_versions {
        int id PK
        string kind "rules|privacy|reward_terms"
        string version "UNIQUE с kind"
        string title
        text body
        bool is_current
        datetime published_at
        int published_by_id FK "users.id"
    }
    consent_acceptances {
        int id PK
        int user_id FK "users.id"
        int version_id FK "consent_versions.id"
        datetime accepted_at
        string ip
    }
    sms_codes {
        int id PK
        string phone
        string purpose
        string code_hash "HMAC-SHA256"
        int attempts
        int max_attempts
        datetime expires_at
        datetime sent_at
        datetime locked_until
        datetime consumed_at
    }
    settings {
        string key PK
        json value
        datetime updated_at
        int updated_by_id FK "users.id"
    }
    sequences {
        string prefix PK "AG/US/LC/EQ/PL/FD/RW"
        int last_value
    }
    admin_permissions {
        int id PK
        int user_id FK "users.id, UNIQUE"
        json permissions "список из ADMIN_PERMS"
        int updated_by_id FK "users.id"
        datetime updated_at
    }
    sensitive_access_grants {
        int id PK
        int admin_id FK "users.id"
        string scope "contacts|coords|identity"
        text reason
        int granted_by_id FK "users.id"
        datetime expires_at
        datetime revoked_at
        datetime created_at
    }
    status_transitions {
        int id PK
        string entity "listing|finding|reward"
        string from_status
        string to_status
        string role
        json required_fields
        bool notification
    }
    email_outbox {
        int id PK
        string to_email
        int user_id FK "users.id"
        string subject
        text body
        string template
        string status
        datetime created_at
        datetime sent_at
    }
```

### Дополнительные FK, не показанные линиями диаграммы (во избежание лишних пересечений)

`organizations.verified_by_id → users.id`; `organization_members.created_by_id → users.id`; `settings.updated_by_id → users.id`; `admin_permissions.updated_by_id → users.id`; `sensitive_access_grants.granted_by_id → users.id`; `email_outbox.user_id → users.id`; `reward_claims.created_by_id`, `reward_claims.paid_recorded_by_id → users.id`; `tickets.created_by_id`, `tickets.assigned_admin_id → users.id`; `findings.assigned_admin_id → users.id`; `consent_versions.published_by_id → users.id`. `audit_events.actor_id` — обычное `Integer` без внешнего ключа (сохраняет автора даже при удалении пользователя).

## Индексы и уникальные ограничения

Перечень сверен с миграцией `919d7bfc9816_initial_schema.py` (уникальные индексы помечены `UNIQUE`):

| Таблица | Индексы / ограничения |
| --- | --- |
| `users` | `ix_users_public_id` UNIQUE, `ix_users_phone` UNIQUE, `ix_users_role` |
| `organizations` | `ix_organizations_public_id` UNIQUE |
| `organization_members` | `uq_org_member` (`organization_id`, `user_id`), `ix_organization_members_organization_id`, `ix_organization_members_user_id`, `ix_organization_members_public_id` |
| `equipment` | `ix_equipment_public_id` UNIQUE, `ix_equipment_organization_id`, `ix_equipment_region`, `ix_equipment_vin_norm`, `ix_equipment_factory_norm`, `ix_equipment_plate_norm` |
| `listings` | `ix_listings_public_id` UNIQUE, `ix_listings_status`, `ix_listings_organization_id`, `ix_listings_status_created` (`status`, `created_at`), `ix_listings_org_status` (`organization_id`, `status`), `UniqueConstraint(equipment_id)` |
| `listing_photos` | `ix_listing_photos_listing_id` |
| `listing_revisions` | `ix_listing_revisions_listing_id` |
| `findings` | `ix_findings_public_id` UNIQUE, `ix_findings_status`, `ix_findings_listing_id`, `ix_findings_agent_id`, `uq_finding_idem` (`agent_id`, `idempotency_key`), `ix_findings_status_created` (`status`, `created_at`), `ix_findings_listing_status` (`listing_id`, `status`) |
| `finding_files` | `ix_finding_files_finding_id`, `ix_finding_files_message_id` |
| `tickets` | `ix_tickets_finding_id`, `ix_tickets_listing_id`, `ix_tickets_finding_flow` (`finding_id`, `flow`) |
| `messages` | `ix_messages_ticket_id` |
| `message_redactions` | `ix_message_redactions_source_message_id`, `ix_message_redactions_target_message_id` |
| `reward_claims` | `ix_reward_claims_public_id` UNIQUE, `ix_reward_claims_status`, `ix_reward_claims_finding_id` UNIQUE (одна заявка на находку), `ix_reward_claims_listing_id`, `ix_reward_claims_organization_id`, `ix_reward_claims_agent_id` |
| `reward_decisions` | `ix_reward_decisions_claim_id` |
| `subscriptions` | `ix_subscriptions_user_id` UNIQUE, `ix_subscriptions_confirm_token` UNIQUE, `ix_subscriptions_unsubscribe_token` UNIQUE |
| `notifications` | `ix_notifications_user_id`, `ix_notifications_user_created` (`user_id`, `created_at`) |
| `audit_events` | `ix_audit_events_action`, `ix_audit_object` (`object_type`, `object_public_id`), `ix_audit_actor_time` (`actor_id`, `at`), `ix_audit_time` (`at`) |
| `consent_versions` | `ix_consent_versions_kind`, `uq_consent_kind_version` (`kind`, `version`) |
| `consent_acceptances` | `ix_consent_acceptances_user_id`, `ix_consent_acceptances_version_id`, `uq_consent_accept` (`user_id`, `version_id`) |
| `sms_codes` | `ix_sms_codes_phone`, `ix_sms_phone_purpose` (`phone`, `purpose`) |
| `settings` | PK `key` |
| `sequences` | PK `prefix` |
| `admin_permissions` | `ix_admin_permissions_user_id` UNIQUE |
| `sensitive_access_grants` | `ix_sensitive_access_grants_admin_id`, `ix_grant_admin_scope` (`admin_id`, `scope`) |
| `status_transitions` | `uq_transition` (`entity`, `from_status`, `to_status`, `role`) |
| `email_outbox` | нет вторичных индексов |

Публичные идентификаторы (`AG-`, `US-`, `LC-`, `EQ-`, `PL-`, `FD-`, `RW-`) выдаются через таблицу `sequences` (`app/services/ids.py`, `next_public_id`), монотонно, без переиспользования.

## Хранение и удаление

- **Аудит append-only**: `app/services/audit.py:install_audit_triggers()` при старте приложения создаёт в SQLite триггеры `audit_events_no_update` и `audit_events_no_delete` (`RAISE(ABORT, ...)`). Ни через интерфейс, ни через API записи нельзя изменить или удалить. Для PostgreSQL триггеры в миграции не создаются — при переходе на Postgres защита append-only требует отдельной настройки.
- **Ретеншн настраиваемый (принцип ТЗ §23)**: в прототипе через `/admin/settings` настраиваются лимиты файлов и SMS (`max_file_size_mb`, `max_files_per_finding`, `max_photos_per_listing`, `sms_*`), а срок хранения резервных копий — `BPL_BACKUP_KEEP_DAYS` (по умолчанию 30 дней, `scripts/backup.py`). Отдельные настраиваемые сроки хранения ПДн, фото, сообщений и журналов в схеме/коде пока не реализованы.
- **ПДн и файлы — по политике**: контакты, точные координаты находок (`findings.lat`, `findings.lng`), личность агента и оригиналы вложений доступны только по роли/владельцу/гранту; между сторонами передаются маскированные сообщения и копии файлов с очисткой EXIF (`is_copy=True`, `message_redactions`, `finding_files.processing`). Файлы на диске хранятся под UUID с режимом `0o600`, публичной раздачи оригиналов нет.
- **Анонимизация при удалении, где законно допустимо**: не реализована как отдельная процедура; при блокировке пользователя (`users.is_blocked`) сессия сбрасывается, но данные сохраняются, а `audit_events.actor_id` не имеет FK именно для сохранения истории. Регламент удаления/анонимизации требует утверждения правовой модели (ТЗ §10, §23, §26).
- **Резервные копии**: 30 дней по умолчанию (`BPL_BACKUP_KEEP_DAYS`), снимок SQLite + архив `uploads` + манифест sha256; процедура — в `docs/BACKUP.md`.

> Оговорка: модель отражает текущий код учебного прототипа, а не окончательно утверждённую спецификацию. Открытые вопросы ТЗ §10/§26 (финансовая модель, юридический комплект, сроки хранения, нагрузки, макеты, спорные случаи) не домысливались.
