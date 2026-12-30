#!/usr/bin/env python3
"""Проверка восстановимости резервной копии БПЛ без изменения рабочей БД."""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description="Проверка восстановления из бэкапа")
    ap.add_argument("backup_dir", nargs="?", default="")
    args = ap.parse_args()
    data_dir = Path(__import__("os").getenv("BPL_DATA_DIR", str(ROOT / "var"))).resolve()
    bdir = Path(args.backup_dir) if args.backup_dir else Path(
        (data_dir / "backups" / "LATEST").read_text(encoding="utf-8").strip()
    )
    bdir = bdir.resolve()
    if not bdir.is_dir():
        raise SystemExit(f"Каталог бэкапа не найден: {bdir}")
    manifest = json.loads((bdir / "manifest.json").read_text(encoding="utf-8"))
    db_file = bdir / manifest["db"]["file"]
    tar_file = bdir / manifest["uploads"]["file"]
    if _sha256(db_file) != manifest["db"]["sha256"]:
        raise SystemExit("sha256 БД не совпадает с манифестом")
    if _sha256(tar_file) != manifest["uploads"]["sha256"]:
        raise SystemExit("sha256 архива uploads не совпадает с манифестом")

    with tempfile.TemporaryDirectory(prefix="bpl-restore-check-") as td:
        tmp_db = Path(td) / "db.sqlite3"
        tmp_db.write_bytes(db_file.read_bytes())
        conn = sqlite3.connect(str(tmp_db))
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise SystemExit(f"integrity_check: {integrity}")
            tables = {
                row[0]: conn.execute(f'SELECT COUNT(*) FROM "{row[0]}"').fetchone()[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            }
        finally:
            conn.close()
        # Проверка, что ключевые таблицы читаются и аудит на месте.
        for required in ("users", "listings", "findings", "audit_events", "consent_versions"):
            if required not in tables:
                raise SystemExit(f"в восстановленной БД нет таблицы {required}")
        # Распаковка uploads и сверка количества файлов.
        tmp_uploads = Path(td) / "uploads"
        tmp_uploads.mkdir()
        with tarfile.open(tar_file, "r:gz") as tf:
            tf.extractall(tmp_uploads, filter="data")
        unpacked = sum(1 for p in tmp_uploads.rglob("*") if p.is_file())
        if unpacked != manifest["uploads"]["files"]:
            raise SystemExit(f"файлов в архиве {unpacked}, в манифесте {manifest['uploads']['files']}")
    print(f"Восстановление проверено: {bdir}")
    print(f"integrity: {integrity}; таблиц: {len(tables)}; пользователей: {tables['users']}; "
          f"объявлений: {tables['listings']}; находок: {tables['findings']}; файлов uploads: {unpacked}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
