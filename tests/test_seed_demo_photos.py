"""Демо-фото — настоящие снимки техники из scripts/seed_media, а не однотонные заглушки.

Замечание 30.12.2026: карточка техники показывала «какой-то рандомный
цвет» (PIL-прямоугольник). Тест фиксирует: у демо-объявлений и находок реальные JPEG
(имена файлов, размер, разброс яркости), EXIF у объявлений отсутствует, а у фото находки
FD-1 демо-EXIF очищается в переданной копии.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageStat

ROOT = Path(__file__).resolve().parent.parent
SEED = ROOT / "scripts" / "seed_demo.py"


def _run_seed(data_dir: Path) -> None:
    env = os.environ.copy()
    env.update({"BPL_ENV": "test", "BPL_DATA_DIR": str(data_dir),
                "BPL_SECRET_KEY": "seed-photos-test", "BPL_PUBLIC_URL": "http://testserver"})
    proc = subprocess.run([sys.executable, str(SEED)], cwd=str(ROOT), env=env,
                          capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stderr[-2000:]


@pytest.fixture(scope="module")
def seeded(tmp_path_factory) -> Path:
    data_dir = tmp_path_factory.mktemp("seed-demo")
    _run_seed(data_dir)
    return data_dir


def _check_photo(path: Path, label: str) -> Image.Image:
    assert path.is_file(), f"{label}: нет файла {path}"
    assert path.stat().st_size >= 100_000, f"{label}: подозрительно маленький файл {path.stat().st_size}"
    with Image.open(path) as im:
        exif = im.getexif()
        img = im.convert("RGB")
    assert img.width >= 1000 and img.height >= 700, (label, img.size)
    # однотонный прямоугольник даёт stddev ≈ 0; у реального снимка он десятки
    assert max(ImageStat.Stat(img).stddev) >= 30, (label, ImageStat.Stat(img).stddev)
    return exif


def test_demo_listing_photos_are_real_not_color_placeholders(seeded):
    con = sqlite3.connect(seeded / "bpl.sqlite3")
    photos = con.execute(
        "select l.public_id, p.original_filename, p.stored_path from listing_photos p "
        "join listings l on l.id = p.listing_id order by l.id").fetchall()
    con.close()
    assert len(photos) == 4, photos
    for public_id, name, stored in photos:
        assert name != "demo-tehnika.jpg", public_id
        assert name.endswith(".jpg"), (public_id, name)
        exif = _check_photo(seeded / "uploads" / stored, public_id)
        assert not exif, (public_id, "фото объявления не должно содержать EXIF/геометок")


def test_finding_photo_exif_cleaned_in_transmitted_copy(seeded):
    con = sqlite3.connect(seeded / "bpl.sqlite3")
    files = con.execute(
        "select f.public_id, ff.original_filename, ff.stored_path, ff.is_copy from finding_files ff "
        "join findings f on f.id = ff.finding_id order by ff.id").fetchall()
    con.close()
    originals = [r for r in files if not r[3]]
    copies = [r for r in files if r[3]]
    assert len(originals) == 4 and len(copies) == 2, files
    for public_id, name, stored, _ in originals:
        assert name != "nahodka.jpg", public_id
        assert name.endswith(".jpg"), (public_id, name)
        exif = _check_photo(seeded / "uploads" / stored, public_id)
        if public_id == "FD-000001":
            assert exif.get(0x010F) == "DemoCamera"
        else:
            assert not exif, (public_id, exif)
    for public_id, _, stored, _ in copies:
        with Image.open(seeded / "uploads" / stored) as im:
            assert not im.getexif(), (public_id, "переданная копия должна быть без EXIF")
