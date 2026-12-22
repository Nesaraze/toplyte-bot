# Toplyte Spy Bot

Telegram-архив бота: чаты, события, медиа, статистика, продажи и поддержка.
Python 3.12, PostgreSQL. Ключи и рабочие данные исключены (см. `.gitignore`
и `.env.example`).

Этот репозиторий — единственный источник кода: обновления ставятся обычным
`git pull` и перезапуском сервиса (см. «Установка и обновления»).

## Архитектура

| Файл | Назначение |
| --- | --- |
| `core.py` | ENV/crypto (`enc`/`dec` через `DATA_KEY`), `db()`, `migrate()`, Telegram `api()`, `Store` (доступ, подключения, платежи, подарки, стирание), алерты, очередь бэкапа в Drive, keyword-скан. |
| `main.py` | `Bot(Admin)`: маршрутизация апдейтов, `poll()`, `worker()`, `work()`, `tick()` (бэкап в Drive, дайджест), платёжный сокет, `run()`. |
| `admin.py` | `Admin(UI)`: админ-панель, отчёты (PIL), рассылки, Google Drive-панель, `/keywords`, `/storage`, `/backup`. |
| `archive.py` | `Archive(Store)`: чаты, события/версии, выдача медиа, экспорт (`export_ui`, `send_export_parts`). |
| `ui.py` | `UI(Archive)`: весь пользовательский интерфейс, `show()`, `say()`, `ask()`, `input()`, платёжные сценарии. |
| `gdrive.py` | клиент Google Drive по REST (service account, httpx + cryptography, без Google SDK). |
| `media_data.py` | встроенные медиа (обложка GOLD, иконки, демо). |
| `bridge/prime_wallet.py` | адаптер внутри PRIME-бота: создание счетов и доставка платежей через Unix-сокеты. |
| `bridge/install.py`, `health.py` | только чтение: проверка состояния PRIME/БД. |
| `deploy/` | `update.sh` + systemd units авто-обновления. |
| `001.sql`–`021.sql` | схема и миграции. Порядок по имени; применяются при старте, изменять прошлые файлы нельзя. `021.sql` совместима со старой схемой Release 42. |

### Архив без согласия участников

Сообщения сохраняются по активному подключению владельца без проверки согласия
или отказа собеседника. Автоматические уведомления о правках и удалениях не
отправляются, включая уже поставленные в очередь перед обновлением. Настройки
dоступа и подписки владельца сохраняются.

### Медиа с таймером

Telegram не передаёт боту срок самоуничтожения, поэтому единственный признак —
`has_protected_content` (и любые из известных полей `ttl_seconds`, `is_view_once`,
`view_once`, `self_destruct_time`, `is_secret`; они проверяются и на сообщении, и на
каждом медиа-объекте, включая extra-поля). Такой файл **скачивается сразу при
получении**, потому что после срабатывания таймера `file_id` в Telegram отмирает.
Копия шифруется (`core.seal`) и лежит в `SPY_MEDIA` до конца срока архива
(35 суток, `core.MEDIA_KEEP`), выдаётся владельцу через `archive.send_saved`.

Настройки медиа владельца — `consent.protected`: `smart` (по умолчанию, только
защищённые/таймерные файлы), `all` (скачивать все медиа), `off` (прежнее поведение —
только зашифрованные ссылки на обычные медиа). Переключатель — `/settings` →
«Медиа с таймером». Файлы удаляются вместе с `/delete_data` и по истечении срока.

### Статистика

`/stats` — обзор (чаты, получено, отправлено, правки, удалено) плюс три режима:
«Активность», «Топ контактов» и «Время ответа». Период переключается кнопками
«Сегодня/Неделя/30 дней», фильтр по чату сохраняется.

## Бэкап в Google Drive

Каждое новое сообщение и каждое медиа (фото, видео, голосовые, кружки)
очередятся в `drive_outbox` **расшифрованными** и раз в 15 минут выгружаются
на Google Drive сервисным аккаунтом:

- один текстовый файл на чат за сутки (`Имя — ГГГГ-ММ-ДД.txt`, растёт через PATCH);
- медиафайлы — отдельными файлами с расширением; сохранённые таймерные копии
  берутся из локального `SPY_MEDIA`, живые — скачиваются по `getFile` (лимит 20 МБ);
- выгрузка намеренно **не шифруется** — доступ к папке даёт доступ к текстам;
- панель администратора: `/gdrive` — статус, тестовая загрузка, «Выгрузить
  сейчас», «Выгрузить историю» (backfill всего архива);
- ошибки Drive не ломают приём сообщений: очередь копится, битые ссылки после
  5 попыток помечаются `lost`.

Настройка (один раз):

1. В Google Cloud: проект → включить **Google Drive API** → **Сервисный
   аккаунт** → ключ **JSON** → скачать файл `gdrive.json`.
2. Поделиться папкой бэкапа с адресом сервисного аккаунта (редактор).
3. Положить JSON на сервер и записать в окружение сервиса:

```bash
# на сервере (например, из Termius)
cat > /opt/toplyte-spy/gdrive.json <<'EOF'
{содержимое JSON одним файлом}
EOF
chmod 600 /opt/toplyte-spy/gdrive.json
```

4. В `.env` сервиса:

```
GDRIVE_SA=/opt/toplyte-spy/gdrive.json
GDRIVE_FOLDER=<id папки из ссылки drive.google.com/drive/folders/<id>>
```

## Другие новые функции

- **Ключевые слова** — `/keywords` (панель администратора): добавить слово,
  админы получают уведомление при совпадении в любом чате; регистр не важен,
  повтор — не чаще раза в час.
- **Дайджест за сутки** — при `DIGEST=yes` раз в сутки после 09:00 UTC:
  сообщения, чаты, новые участники.
- **`/storage`** — размер таблиц БД, медиафайлов, число сообщений и очередь
  бэкапа. **`/backup`** — `pg_dump` текущей базы документом в чат.
- **Аварии и обновления** — после падения и перезапуска владелец получает
  сообщение с причиной; после обновления кода (`git pull`) — сообщение
  `старый sha → новый sha`.
- **`ALERTS=yes`** — прежние proactive-алерты health-панели в чат админов.

## Окружение

Обязательные переменные (пример — `.env.example`):

- `BOT_TOKEN` — токен Telegram-бота.
- `DATA_KEY` — ключ Fernet для шифрования персональных данных.
- `DATABASE_URL` — PostgreSQL рабочей базы.
- `ADMIN_IDS` — ID владельцев через запятую (постоянный GOLD).
- `EXCLUSIVE_TOKEN=yes` — только на единственном production-хосте.
- `SPY_MEDIA` — каталог сохранённых медиа с таймером.
- `TEST_DATABASE_URL` — только для тестов.

Необязательные: `ALERTS=yes`, `DIGEST=yes`, `GDRIVE_SA`, `GDRIVE_FOLDER`.

Приложение не читает `.env` автоматически: переменные передаются процессу
(например, `EnvironmentFile=/opt/toplyte-spy/.env` в юните).

## Тесты

Тесты **пересоздают схему `public`**, поэтому запускайте их только на одноразовой
базе `spy_test`. Если `TEST_DATABASE_URL` не задан, `conftest.py` сам поднимет
временный кластер `pgserver` и создаст `spy_test`.

```bash
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q
.venv/bin/ruff check .
```

`make lint`, `make test`, `make coverage` — см. `Makefile`.
В `.pre-commit-config.yaml` настроен `ruff`.

## Установка и обновления

Код обновляется автоматически: systemd-таймер каждые 15 минут делает
`git fetch` и, если появился новый коммит, — `git reset --hard` и перезапуск
сервиса. Владелец получает в Telegram сообщение `Код обновлён: abc1234 → def5678`.

### Первичная установка (один раз)

Понадобятся: сервер с PostgreSQL, Termius (или любой SSH), приватный доступ
к этому репозиторию.

1. **Токен доступа к репозиторию** (один раз): GitHub → Settings → Developer
   settings → Fine-grained tokens → Only select repositories → этот репозиторий
   → Repository permissions → Contents: Read → Generate. Скопируйте токен.

2. **Клонирование** (в Termius, токен подставляется в URL):

```bash
mkdir -p /opt/toplyte-spy
git clone https://<TOKEN>@github.com/Nesaraze/toplyte-bot.git /opt/toplyte-spy/app
cd /opt/toplyte-spy/app
python3 -m venv /opt/toplyte-spy/venv
/opt/toplyte-spy/venv/bin/pip install -r requirements.txt
```

3. **Окружение**: создайте `/opt/toplyte-spy/.env` по `.env.example`
   (переменные выше; для авто-алертов `ALERTS=yes`, для дайджеста `DIGEST=yes`).

4. **systemd-юнит** `/etc/systemd/system/toplyte-spy.service`:

```ini
[Unit]
Description=Toplyte spy bot
After=network.target postgresql.service

[Service]
WorkingDirectory=/opt/toplyte-spy/app
EnvironmentFile=/opt/toplyte-spy/.env
ExecStart=/opt/toplyte-spy/venv/bin/python main.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

5. **Авто-обновление**:

```bash
chmod +x /opt/toplyte-spy/app/deploy/update.sh
cp /opt/toplyte-spy/app/deploy/toplyte-spy-update.* /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now toplyte-spy-update.timer
```

6. **Запуск**: `systemctl enable --now toplyte-spy.service`.
   Миграции применяются при старте автоматически.

### Обновление

`git commit` в этот репозиторий — и через 15 минут сервер сам подхватит код и
перезапустится. Ничего на сервере делать не нужно; миграции применяются сами.

## Кошелёк PRIME

- `WALLET_MARKER` — `/etc/toplyte-wallet.enabled`. Пока маркера нет, `wallet_peer`
  доверяет процессу с uid `shopbot`. После появления — процессу, чьи `(pid, uid)`
  совпадают с `MainPid`/`Uid` юнита `toplyte-wallet.service`.
- `bridge/prime_wallet.py` доверяет только uid `toplytespy` (и root — только
  публичный запрос `capability`).
- Сокеты: `WALLET_SOCKET = "\0toplyte.prime.wallet.11"`,
  `SPY_SOCKET = "\0toplyte.prime.spy.11"`.
- Платежи принимаются через `receive_payment` и сверяются в `prime_review`;
  несовпавшие записи хранятся 30 суток, затем удаляются в `tick()`.

## Хранение и ключи

- Тексты, ссылки на медиа, `who` и производные шифруются `DATA_KEY` (Fernet).
- **Файлы в Google Drive и дамп `/backup` не шифруются** — защита папки Drive
  и файла дампа лежит на вас.
- Сроки: сообщения — до 30 суток, после окончания доступа — до 7 суток при
  настройке владельца; `seen` — 3 суток; `tickets` — 30 суток;
  `prime_review` — 30 суток.
- Ротация `DATA_KEY` требует перешифрования всех записей; перед ротацией
  сделайте бэкап (`/backup`) и опишите процедуру отдельно.

## CI

`.github/workflows/ci.yml` поднимает PostgreSQL-сервис, ставит
`requirements-dev.txt` и запускает `ruff check .`, `pytest -q` и замер покрытия.
