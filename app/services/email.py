"""Email-адаптер (dev: outbox-файл + таблица email_outbox)."""
from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import EmailOutbox
from app.timeutil import now_utc


def send_email(
    db: Session,
    to_email: str | None,
    subject: str,
    body: str,
    *,
    template: str = "generic",
    user_id: int | None = None,
) -> EmailOutbox | None:
    if not to_email:
        return None
    settings = get_settings()
    row = EmailOutbox(
        to_email=to_email,
        user_id=user_id,
        subject=subject,
        body=body,
        template=template,
        status="sent",
        sent_at=now_utc(),
    )
    db.add(row)
    db.flush()
    settings.outbox_dir.mkdir(parents=True, exist_ok=True)
    with (settings.outbox_dir / "email.log").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "at": now_utc().isoformat() + "Z",
            "to": to_email,
            "subject": subject,
            "body": body,
            "template": template,
        }, ensure_ascii=False) + "\n")
    return row


def outbox_path():
    return get_settings().outbox_dir / "email.log"


def last_emails(limit: int = 20) -> list[dict]:
    path = outbox_path()
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()[-limit:]
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out
