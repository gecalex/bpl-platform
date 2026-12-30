#!/usr/bin/env python3
"""Резервное копирование БПЛ: снимок SQLite (online backup API), архив uploads, манифест, ротация."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import get_settings  # noqa: E402


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _sqlite_path(data_dir: Path) -> Path:
    url = get_settings().db_url
    if url.startswith("sqlite:///"):
        return Path(url[len("sqlite:///"):])
    raise SystemExit("backup.py поддерживает только SQLite (DATABASE_URL=sqlite:///...)")


def main() -> int:
    ap = argparse.ArgumentParser(description="Бэкап БПЛ")
    ap.add_argument("--data-dir", default=os.getenv("BPL_DATA_DIR", str(ROOT / "var")))
    ap.add_argument("--keep-days", type=int, default=int(os.getenv("BPL_BACKUP_KEEP_DAYS", "30")))
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    data_dir = Path(args.data_dir).resolve()
    db_path = _sqlite_path(data_dir)
    if not db_path.exists():
        raise SystemExit(f"БД не найдена: {db_path}")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out_dir = Path(args.out).resolve() if args.out else data_dir / "backups" / stamp
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1) Консистентный снимок SQLite через online backup API (WAL-safe).
    db_copy = out_dir / "db.sqlite3"
    src = sqlite3.connect(str(db_path))
    dst = sqlite3.connect(str(db_copy))
    try:
        with dst:
            src.backup(dst)
        integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
        tables = {
            row[0]: dst.execute(f'SELECT COUNT(*) FROM "{row[0]}"').fetchone()[0]
            for row in dst.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
        }
    finally:
        dst.close()
        src.close()
    if integrity != "ok":
        raise SystemExit(f"integrity_check снимка: {integrity}")

    # 2) Архив загруженных файлов (оригиналы не изменяются).
    uploads = data_dir / "uploads"
    uploads_tar = out_dir / "uploads.tar.gz"
    files_count = 0
    with tarfile.open(uploads_tar, "w:gz") as tf:
        if uploads.exists():
            for p in sorted(uploads.rglob("*")):
                if p.is_file():
                    tf.add(p, arcname=str(p.relative_to(uploads)))
                    files_count += 1

    manifest = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "format": 1,
        "db": {"file": "db.sqlite3", "sha256": _sha256(db_copy), "size": db_copy.stat().st_size,
               "integrity": integrity, "tables": tables},
        "uploads": {"file": "uploads.tar.gz", "sha256": _sha256(uploads_tar),
                    "size": uploads_tar.stat().st_size, "files": files_count},
        "retention_days": args.keep_days,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (data_dir / "backups" / "LATEST").write_text(str(out_dir), encoding="utf-8")

    # 3) Ротация: удаляем копии старше keep_days (только свои каталоги с manifest.json).
    removed = 0
    backups_root = data_dir / "backups"
    cutoff = datetime.now(timezone.utc) - timedelta(days=args.keep_days)
    if backups_root.exists():
        for d in sorted(backups_root.iterdir()):
            if not d.is_dir() or not (d / "manifest.json").exists():
                continue
            try:
                created = datetime.fromisoformat(json.loads((d / "manifest.json").read_text(encoding="utf-8"))["created_at"])
            except Exception:
                continue
            if created < cutoff:
                for p in d.rglob("*"):
                    if p.is_file():
                        p.unlink()
                for p in sorted(d.rglob("*"), reverse=True):
                    if p.is_dir():
                        p.rmdir()
                d.rmdir()
                removed += 1

    print(f"Бэкап создан: {out_dir}")
    print(f"БД: {db_copy.stat().st_size} байт, таблиц: {len(tables)}, integrity: {integrity}")
    print(f"Файлов в архиве: {files_count}; удалено старых копий: {removed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
