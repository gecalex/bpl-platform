#!/usr/bin/env bash
# Ежедневное резервное копирование БПЛ (cron/systemd timer): scripts/backup.sh [--keep-days 30]
set -euo pipefail
cd "$(dirname "$0")/.."
exec .venv/bin/python scripts/backup.py "$@"
