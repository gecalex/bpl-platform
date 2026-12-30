# Резервное копирование и восстановление БПЛ

Основано на `scripts/backup.py`, `scripts/backup.sh`, `scripts/restore_check.py`, `scripts/restore_check.sh`. Поддерживается **только SQLite**; для PostgreSQL требуется отдельное решение (см. «Ограничения»).

## Как работает `scripts/backup.py`

Запуск: `bash scripts/backup.sh [--keep-days 30] [--out <каталог>]` (обёртка над `.venv/bin/python scripts/backup.py "$@"`) либо напрямую `.venv/bin/python scripts/backup.py`.

Переменные и аргументы:
- `BPL_DATA_DIR` (по умолчанию `<корень проекта>/var`) — каталог данных; флаг `--data-dir` переопределяет его;
- `BPL_BACKUP_KEEP_DAYS` (по умолчанию `30`) — срок хранения копий; флаг `--keep-days` переопределяет;
- Путь к БД берётся из `app.config.get_settings().db_url`: `sqlite:///$BPL_DATA_DIR/bpl.sqlite3` (или `DATABASE_URL`, только если он начинается с `sqlite:///`);
- `--out` — явно задать каталог новой копии; по умолчанию `$BPL_DATA_DIR/backups/<UTC-метка YYYYMMDD-HHMMSS>`.

Шаги:
1. **Online-снимок SQLite**: `sqlite3.Connection.backup()` (WAL-safe, консистентный снимок без остановки сервиса) → `<копия>/db.sqlite3`. К снимку применяется `PRAGMA integrity_check` (должен вернуть `ok`; иначе скрипт завершается с ошибкой), подсчитывается число строк по всем пользовательским таблицам (`sqlite_master`).
2. **Архив файлов**: `$BPL_DATA_DIR/uploads` архивируется в `<копия>/uploads.tar.gz` (пути внутри архива — относительно `uploads`, оригиналы на диске не изменяются), считается число файлов.
3. **Манифест** `<копия>/manifest.json` (`format: 1`): `created_at` (UTC ISO), `db` (`file`, `sha256`, `size`, `integrity`, `tables` — словарь «таблица → число строк»), `uploads` (`file`, `sha256`, `size`, `files`), `retention_days`.
4. **Указатель** `$BPL_DATA_DIR/backups/LATEST` — текстовый файл с абсолютным путём к последней копии.
5. **Ротация**: удаляются каталоги под `$BPL_DATA_DIR/backups`, содержащие `manifest.json` и имеющие `created_at` старше `keep_days` (по умолчанию 30 дней).

Пример вывода: `Бэкап создан: …`, `БД: N байт, таблиц: 26, integrity: ok`, `Файлов в архиве: M; удалено старых копий: K`.

## Автоматизация: cron и systemd timer

Пример cron (ежедневно в 03:00 от имени системного пользователя `bpl`; окружение задаётся явно, т. к. cron не загружает профиль):

```cron
0 3 * * * BPL_DATA_DIR=/var/lib/bpl BPL_BACKUP_KEEP_DAYS=30 /opt/bpl-platform/scripts/backup.sh >> /var/log/bpl-backup.log 2>&1
```

Пример systemd-юнитов (`/etc/systemd/system/bpl-backup.service` и `bpl-backup.timer`):

```ini
# bpl-backup.service
[Unit]
Description=BPL daily backup

[Service]
Type=oneshot
User=bpl
Environment=BPL_DATA_DIR=/var/lib/bpl
Environment=BPL_BACKUP_KEEP_DAYS=30
WorkingDirectory=/opt/bpl-platform
ExecStart=/opt/bpl-platform/scripts/backup.sh
```

```ini
# bpl-backup.timer
[Unit]
Description=BPL daily backup at 03:00

[Timer]
OnCalendar=*-*-* 03:00:00
Persistent=true
Unit=bpl-backup.service

[Install]
WantedBy=timers.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now bpl-backup.timer
```

Дополнительно можно поставить ежедневную проверку восстановимости (`scripts/restore_check.sh`) отдельным сервисом/таймером или сразу после бэкапа: `backup.sh && restore_check.sh`.

## Проверка без изменения рабочей БД: `scripts/restore_check.sh`

`bash scripts/restore_check.sh [каталог_бэкапа]` (обёртка над `scripts/restore_check.py`; без аргумента читает путь из `$BPL_DATA_DIR/backups/LATEST`, `BPL_DATA_DIR` по умолчанию `<корень>/var`).

Что проверяет:
1. совпадение SHA-256 `db.sqlite3` и `uploads.tar.gz` с `manifest.json`;
2. копирование БД во временный каталог (`tempfile.TemporaryDirectory(prefix="bpl-restore-check-")`), `PRAGMA integrity_check == ok`, подсчёт строк по таблицам; наличие обязательных таблиц `users`, `listings`, `findings`, `audit_events`, `consent_versions`;
3. распаковку `uploads.tar.gz` во временный каталог (`filter="data"`) и совпадение числа файлов с `manifest["uploads"]["files"]`.

Рабочая БД и `uploads` **не затрагиваются**. Успешный вывод: `Восстановление проверено: …`, `integrity: ok; таблиц: …; пользователей: …; объявлений: …; находок: …; файлов uploads: …`.

Быстрая проверка всей цепочки:

```bash
bash scripts/backup.sh && bash scripts/restore_check.sh
```

## Полная процедура восстановления

Выполнять на хосте с остановленным приложением; заранее убедиться, что есть резервная копия «до восстановления».

1. **Остановить сервис**:
   ```bash
   # если запущено вручную —interrupt/остановить uvicorn; для systemd:
   sudo systemctl stop bpl.service
   ```
   Убедиться, что процесс `uvicorn app.main:app` завершён (иначе SQLite-файл может быть изменён).
2. **Сохранить текущее состояние** (на случай отката):
   ```bash
   BPL_DATA_DIR=/var/lib/bpl
   cp -a "$BPL_DATA_DIR/bpl.sqlite3" "$BPL_DATA_DIR/bpl.sqlite3.pre-restore"
   # при наличии WAL/SHM-файлов сохранить и их:
   cp -a "$BPL_DATA_DIR"/bpl.sqlite3-wal "$BPL_DATA_DIR"/bpl.sqlite3-wal.pre-restore 2>/dev/null || true
   cp -a "$BPL_DATA_DIR"/bpl.sqlite3-shm "$BPL_DATA_DIR"/bpl.sqlite3-shm.pre-restore 2>/dev/null || true
   tar -czf "$BPL_DATA_DIR/uploads.pre-restore.tar.gz" -C "$BPL_DATA_DIR" uploads
   ```
3. **Выбрать копию и проверить её**:
   ```bash
   cat "$BPL_DATA_DIR/backups/LATEST"
   BPL_DATA_DIR=/var/lib/bpl bash scripts/restore_check.sh   # или передать конкретный каталог
   ```
4. **Распаковать снимок БД и файлы**:
   ```bash
   BKP="$(cat "$BPL_DATA_DIR/backups/LATEST")"
   rm -f "$BPL_DATA_DIR/bpl.sqlite3" "$BPL_DATA_DIR/bpl.sqlite3-wal" "$BPL_DATA_DIR/bpl.sqlite3-shm"
   install -m 600 "$BKP/db.sqlite3" "$BPL_DATA_DIR/bpl.sqlite3"
   rm -rf "$BPL_DATA_DIR/uploads"
   mkdir -p "$BPL_DATA_DIR/uploads"
   tar -xzf "$BKP/uploads.tar.gz" -C "$BPL_DATA_DIR/uploads"
   ```
   Удаление старых `bpl.sqlite3-wal`/`-shm` обязательно: снимок создан online backup API и уже содержит все зафиксированные данные, а старые WAL-файлы от другой эпохи несовместимы.
5. **Проверить права** (сервисный пользователь должен читать/писать БД и каталоги, но не раскрывать файлы):
   ```bash
   chown -R bpl:bpl "$BPL_DATA_DIR"
   chmod 700 "$BPL_DATA_DIR" "$BPL_DATA_DIR/uploads" "$BPL_DATA_DIR/backups"
   chmod 600 "$BPL_DATA_DIR/bpl.sqlite3" "$BPL_DATA_DIR/secret.key"
   find "$BPL_DATA_DIR/uploads" -type f -exec chmod 600 {} +
   ```
   Если `BPL_SECRET_KEY` не задан в окружении и `secret.key` утерян, сессии пользователей станут недействительными (приложение сгенерирует новый ключ); для сохранения сессий восстановите прежний `secret.key` или задайте `BPL_SECRET_KEY`.
6. **Миграции при необходимости**:
   ```bash
   .venv/bin/alembic upgrade head
   ```
   Если восстанавливается снимок той же ревизии (`919d7bfc9816_initial_schema.py`), команда ничего не изменит. При старте приложение также вызывает `init_db()` (`create_all()`, установка триггеров аудита, настройки/согласия/переходы).
7. **Запустить сервис** и выполнить smoke-проверки (см. ниже).

## Проверка после восстановления

```bash
curl -fsS http://127.0.0.1:8090/healthz           # {"status":"ok", ...}
curl -fsS http://127.0.0.1:8090/api/listings      # опубликованные объявления
curl -fsS http://127.0.0.1:8090/api/map           # регионы
bash scripts/web_smoke.sh                         # Playwright-смоук на отдельном стенде (если требуется проверка экранов)
```

Дополнительно вручную сверить счётчики из `manifest.json` (`db.tables`, `uploads.files`) с фактическими после восстановления, открыть карточку объявления и скачать вложение (`/files/{id}`) под демо-аккаунтом, проверить запись новых событий в `/admin/audit`.

## Ограничения

- `scripts/backup.py` работает **только с SQLite**: при `DATABASE_URL != sqlite:///...` завершается сообщением «backup.py поддерживает только SQLite».
- Для **PostgreSQL** резервное копирование выполняется отдельно штатными средствами, например:
  ```bash
  pg_dump -Fc -U <user> -h <host> <dbname> > /backup/bpl-$(date +%F).dump
  # восстановление: pg_restore -Fc -U <user> -h <host> -d <dbname> /backup/bpl-YYYY-MM-DD.dump
  ```
  `uploads` при этом архивируется отдельно (`tar -czf uploads.tar.gz -C "$BPL_DATA_DIR" uploads`), файл `manifest.json` с sha256 и ротацией для Postgres скрипт не формирует.
- В бэкап входят только `db.sqlite3` и `uploads/`. Не включены `$BPL_DATA_DIR/secret.key`, dev-outbox (`outbox/sms.log`, `outbox/email.log`), `var/screens/` и сами каталоги `backups/`. Секретный ключ и outbox нужно резервировать отдельно, если они важны для эксплуатации.
- Ротация удаляет только каталоги с `manifest.json` внутри `$BPL_DATA_DIR/backups`; пользовательские каталоги и `--out` вне этого дерева не затрагиваются.
- Храните копии **вне хоста** (отдельный сервер / S3-совместимый бакет с версионированием и шифрованием): локальные копии в `$BPL_DATA_DIR/backups` погибнут вместе с диском. Рекомендуется минимум 30 daily-копий и периодическая проверка восстановления на отдельной машине; доступ к архивам ограничен (в них находятся персональные данные и вложения).
