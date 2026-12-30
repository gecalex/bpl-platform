#!/usr/bin/env bash
# Проверка восстановления из последней (или указанной) резервной копии.
set -euo pipefail
cd "$(dirname "$0")/.."
exec .venv/bin/python scripts/restore_check.py "$@"
