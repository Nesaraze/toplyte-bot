# Toplyte Spy Bot

Telegram-архив бота: чаты, события, медиа, статистика, продажи и поддержка.
Python 3.12, PostgreSQL. Ключи и рабочие данные исключены (см. `.gitignore`
и `.env.example`).

Этот репозиторий — единственный источник кода: обновления ставятся обычным
`git pull` и перезапуском сервиса (см. «Установка и обновления»).

## Архитектура

| Файл | Назначение |
| --- | --- |
| `core.py` | ENV/crypto (`enc`/`dec` через `DATA_KEY`), `db()`, `migrate()`, Telegram `api()`, `Store` (доступ, подключения, платежи, подарки), алерты, очередь бэкапа в Drive, keyword-скан. |
| `main.py` | `Bot(Admin)`: маршрутизация апдейтов, `poll()`, `worker()`, `work()`, `tick()` (дайджест), `drive_worker()` (бэкап в Drive), платёжный сокет, `run()`. |
| `admin.py` | `Admin(UI)`: админ-панель, отчёты (PIL), рассылки, Google Drive-панель, `/keywords`, `/storage`, `/backup`. |
| `archive.py` | `Archive(Store)`: чаты, события/версии, выдача медиа, экспорт (`export_ui`, `send_export_parts`). |
| `ui.py` | `UI(Archive)`: весь пользовательский интерфейс, `show()`, `say()`, `ask()`, `input()`, платёжные сценарии. |
| `gdrive.py` | клиент Google Drive по REST (service account, httpx + cryptography, без Google SDK). |
| `media_data.py` | встроенные медиа (обложка GOLD, иконки, демо). |
| `bridge/prime_wallet.py` | адаптер внутри PRIME-бота: создание счетов и доставка платежей через Unix-сокеты. |
| `bridge/install.py`, `health.py` | только чтение: проверка состояния PRIME/БД. |
| `deploy/` | `update.sh` + systemd units авто-обновления. |
| `001.sql`–`023.sql` | схема и миграции. Порядок по имени; применяются при старте, изменять прошлые файлы нельзя. `021.sql`–`022.sql` совместимы со старой схемой Release 42. |



### Статистика

`/stats` — обзор (чаты, получено, отправлено, правки, удалено) плюс три режима:
«Активность», «Топ контактов» и «Время ответа». Период переключается кнопками
«Сегодня/Неделя/30 дней», фильтр по чату сохраняется.

## Бэкап в Google Drive

Новые сообщения попадают в `drive_outbox` **в открытом виде** (медиа —
ссылкой), даже если Drive ещё не настроен. Подпись и вложение — две отдельные
записи. Файлы в Drive **не шифруются**: их видят все, кому доступна папка.

- Отдельный поток с собственным соединением PostgreSQL начинает выгрузку
  примерно раз в минуту. При накоплении очереди следующие партии идут без
  минутной паузы. HTTP-запросы не удерживают транзакцию приёма сообщений.
- Текст группируется по владельцу, чату и дню UTC. Файл `Имя [u-p] — ГГГГ-ММ-ДД.txt`
  обновляется целиком через PATCH до 500 записей, затем создаётся следующая часть.
  Ранее созданные большие файлы остаются на месте.
- Медиа выгружаются по два одновременно, из локального `SPY_MEDIA` или через
  `getFile` (до 20 МБ). После пяти неудач отдельной записи присваивается `lost`.
  При ограничении частоты запросов Drive клиент делает паузу и повторяет запрос;
  исчерпание таких повторов не переводит записи в `lost`.
- `/gdrive` показывает состояние очереди. Тест загрузки, внеочередная выгрузка
  партии и добавление истории выполняются в фоне, результат приходит сообщением.
  После обновления запустите «Выгрузить историю» один раз: бот пройдёт оставшийся
  архив страницами по 1000 событий, включая пропущенные вложения с подписями.
  Это не восстанавливает уже удалённые из источника файлы.

Настройка (один раз):

1. В Google Cloud: проект → включить **Google Drive API** → **Сервисный
   аккаунт** → ключ **JSON** → скачать файл `gdrive.json`.
2. Дать сервисному аккаунту право создавать файлы в папке бэкапа. Используйте
   общий диск (Shared Drive): доступ редактора к личной папке сам по себе
   не предоставляет сервисному аккаунту квоту для создания файлов.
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

Альтернатива: `make install-dev`, затем `make lint`, `make test` или `make coverage`.
Не задавайте `TEST_DATABASE_URL`, если хотите использовать временную БД.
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
`requirements-dev.txt`, запускает `ruff check .` и один прогон pytest с порогом покрытия 75%.
