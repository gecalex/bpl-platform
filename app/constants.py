"""Доменные константы: роли, статусы, лимиты, типы."""
from __future__ import annotations

# Роли пользователей
ROLE_AGENT = "agent"
ROLE_CUSTOMER = "customer"
ROLE_ADMIN = "admin"
ROLE_SUPERADMIN = "superadmin"
USER_ROLES = (ROLE_AGENT, ROLE_CUSTOMER, ROLE_ADMIN, ROLE_SUPERADMIN)

# Роли сотрудников организации
ORG_OWNER = "owner"
ORG_MANAGER = "manager"
ORG_OBSERVER = "observer"
ORG_ROLES = (ORG_OWNER, ORG_MANAGER, ORG_OBSERVER)

# Права администратора (набор в admin_permissions)
ADMIN_PERMS = (
    "orgs",        # проверка организаций и аккаунтов
    "listings",    # модерация объявлений
    "findings",    # ведение находок/дел
    "tickets",     # переписка и передача сообщений
    "materials",   # модерация материалов и файлов
    "rewards",     # вознаграждения и споры
    "audit",       # просмотр журнала аудита
    "users",       # блокировка пользователей
)
ADMIN_PERM_LABELS = {
    "orgs": "Проверка организаций",
    "listings": "Модерация объявлений",
    "findings": "Ведение находок и дел",
    "tickets": "Переписка и передача сообщений",
    "materials": "Модерация материалов",
    "rewards": "Вознаграждения и споры",
    "audit": "Журнал аудита",
    "users": "Блокировка пользователей",
}

# Скоупы временного доступа к чувствительным данным
GRANT_SCOPES = ("contacts", "coords", "identity")
GRANT_SCOPE_LABELS = {
    "contacts": "Контакты сторон",
    "coords": "Точные координаты находок",
    "identity": "Раскрытие личности агента/заказчика",
}

# Статусы
LISTING_DRAFT = "draft"
LISTING_PENDING = "pending_moderation"
LISTING_PUBLISHED = "published"
LISTING_RETURNED = "returned"
LISTING_REJECTED = "rejected"
LISTING_PAUSED = "paused"
LISTING_CLOSED = "closed"
LISTING_STATUSES = (
    LISTING_DRAFT, LISTING_PENDING, LISTING_PUBLISHED, LISTING_RETURNED,
    LISTING_REJECTED, LISTING_PAUSED, LISTING_CLOSED,
)
LISTING_STATUS_LABELS = {
    LISTING_DRAFT: "Черновик",
    LISTING_PENDING: "На модерации",
    LISTING_PUBLISHED: "Опубликовано",
    LISTING_RETURNED: "Возвращено на исправление",
    LISTING_REJECTED: "Отклонено",
    LISTING_PAUSED: "Приостановлено",
    LISTING_CLOSED: "Закрыто",
}

FINDING_RECEIVED = "received"
FINDING_ON_REVIEW = "on_review"
FINDING_CLARIFICATION = "clarification_requested"
FINDING_TRANSFERRED = "transferred"
FINDING_REJECTED = "rejected"
FINDING_CONFIRMED = "confirmed"
FINDING_DISPUTED = "disputed"
FINDING_COMPLETED = "completed"
FINDING_STATUSES = (
    FINDING_RECEIVED, FINDING_ON_REVIEW, FINDING_CLARIFICATION, FINDING_TRANSFERRED,
    FINDING_REJECTED, FINDING_CONFIRMED, FINDING_DISPUTED, FINDING_COMPLETED,
)
FINDING_STATUS_LABELS = {
    FINDING_RECEIVED: "Получена",
    FINDING_ON_REVIEW: "На проверке",
    FINDING_CLARIFICATION: "Запрошено уточнение",
    FINDING_TRANSFERRED: "Передано заказчику",
    FINDING_REJECTED: "Отклонено",
    FINDING_CONFIRMED: "Подтверждено",
    FINDING_DISPUTED: "Оспорено",
    FINDING_COMPLETED: "Завершено",
}

REWARD_CLAIMED = "claimed"
REWARD_UNDER_REVIEW = "under_review"
REWARD_APPROVED = "approved"
REWARD_REJECTED = "rejected"
REWARD_DISPUTED = "disputed"
REWARD_PAID = "paid"
REWARD_CLOSED = "closed"
REWARD_STATUSES = (
    REWARD_CLAIMED, REWARD_UNDER_REVIEW, REWARD_APPROVED, REWARD_REJECTED,
    REWARD_DISPUTED, REWARD_PAID, REWARD_CLOSED,
)
REWARD_STATUS_LABELS = {
    REWARD_CLAIMED: "Заявлено",
    REWARD_UNDER_REVIEW: "Проверяется",
    REWARD_APPROVED: "Согласовано",
    REWARD_REJECTED: "Отклонено",
    REWARD_DISPUTED: "Оспаривается",
    REWARD_PAID: "Выплачено",
    REWARD_CLOSED: "Закрыто",
}

ORG_VERIFY_NONE = "unverified"
ORG_VERIFY_PENDING = "pending"
ORG_VERIFY_VERIFIED = "verified"
ORG_VERIFY_REJECTED = "rejected"
ORG_VERIFY_LABELS = {
    ORG_VERIFY_NONE: "Не проверена",
    ORG_VERIFY_PENDING: "На проверке",
    ORG_VERIFY_VERIFIED: "Проверена",
    ORG_VERIFY_REJECTED: "Отклонена",
}

TICKET_AGENT_ADMIN = "agent_admin"
TICKET_CUSTOMER_ADMIN = "customer_admin"
TICKET_FLOW_LABELS = {
    TICKET_AGENT_ADMIN: "Агент ↔ администратор",
    TICKET_CUSTOMER_ADMIN: "Заказчик ↔ администратор",
}

# Допустимые типы файлов
ALLOWED_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}
ALLOWED_DOC_EXT = {".pdf", ".docx"}
ALLOWED_FILE_EXT = ALLOWED_IMAGE_EXT | ALLOWED_DOC_EXT
ALLOWED_FILE_MIME = {
    "image/jpeg", "image/png", "image/webp", "image/heic", "image/heif",
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
FORBIDDEN_EXT = {".exe", ".dll", ".so", ".bat", ".cmd", ".sh", ".js", ".vbs",
                 ".zip", ".rar", ".7z", ".tar", ".gz", ".msi", ".com", ".ps1"}

# Направления согласий
CONSENT_KINDS = ("rules", "privacy", "reward_terms")
CONSENT_LABELS = {
    "rules": "Правила платформы БПЛ",
    "privacy": "Политика обработки персональных данных",
    "reward_terms": "Условия вознаграждений",
}

# Публичные префиксы
ID_PREFIXES = {
    "agent": "AG",
    "staff": "US",
    "organization": "LC",
    "equipment": "EQ",
    "listing": "PL",
    "finding": "FD",
    "reward": "RW",
}
