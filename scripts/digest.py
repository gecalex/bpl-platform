#!/usr/bin/env python
"""CLI дайджеста БПЛ: рассылка новых объявлений подписчикам и сводка админам.

Примеры:
    .venv/bin/python scripts/digest.py --period daily
    .venv/bin/python scripts/digest.py --period weekly --with-admin
    .venv/bin/python scripts/digest.py --period daily --db-url sqlite:///var/bpl.sqlite3

БД по умолчанию — ``get_settings().db_url`` (``BPL_DATA_DIR``/``DATABASE_URL`` из env).
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Дайджест БПЛ: новые объявления и просроченные находки.")
    parser.add_argument("--period", choices=("daily", "weekly"), default="daily",
                        help="Период дайджеста: daily (24 ч) или weekly (7 дней). По умолчанию daily.")
    parser.add_argument("--with-admin", action="store_true",
                        help="Дополнительно разослать админам сводку по находкам старше 24 часов.")
    parser.add_argument("--db-url", default=None,
                        help="URL БД (иначе get_settings().db_url из окружения).")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    # URL БД должен попасть в окружение до импорта app.config/app.db.
    if args.db_url:
        os.environ["DATABASE_URL"] = args.db_url

    from app.db import SessionLocal
    from app.main import init_db
    from app.services.digest import run_admin_overdue_digest, run_digest

    init_db()
    with SessionLocal() as db:
        digest = run_digest(db, args.period)
        db.commit()
        print(
            "Дайджест {period}: писем {emails}, подписок {subscribers}, "
            "новых объявлений {listings}".format(**digest)
        )
        if args.with_admin:
            overdue = run_admin_overdue_digest(db)
            db.commit()
            print(
                "Просроченные находки: писем {emails}, находок {findings}".format(**overdue)
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
