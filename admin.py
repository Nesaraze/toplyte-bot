import io
import os
import re
import shutil
import time

import httpx
import psutil
from PIL import Image, ImageDraw, ImageFont

import monitoring
from core import LOCAL, REF_CONNECT, APIError, D, date, day_start, dec, enc, media_dir, now, token
from ui import MENU, UI

COMBINED = f"{REF_CONNECT}/0/combined"

# One row per outgoing message, regardless of repeated updates or later edits.
OUTGOING_SQL = """from msgs m where m.t between %s and %s and m.author=m.u and m.expiry>%s
    and exists(select from events e where e.msg=m.id and e.k='new')"""

FORMS = {
    "plan": ("Тариф|Plan", "RU / EN / days / Stars"),
    "toggle": ("Публикация тарифа|Publish plan", "ID / 1=ON 0=OFF"),
    "referral": ("Рефералы|Referrals", "days / limit / connect,pay"),
    "promo": ("Промокод|Promo", "code / days / remaining (0 disables) / YYYY-MM-DD"),
    "card": ("Пользователь|User", "ID"),
    "access": ("Доступ|Access", "ID / block,unblock,grant,revoke / days / reason"),
    "campaign": ("Кампания|Campaign", "code / RU / EN / YYYY-MM-DD / hours / 1=ON 0=OFF"),
    "broadcast": ("Рассылка|Broadcast", "ru,en,all / active,expired,all / text"),
    "reply": ("Ответ на тикет|Reply to ticket", "ID / text"),
    "batch": ("Статус рассылки|Broadcast control", "ID / pause,run,cancel"),
}


COPY_SLOTS = {
    "profile": "Личный кабинет|Profile",
    "support": "Поддержка|Support",
    "start": "Приветствие|Welcome",
    "guide": "Подключение|Connection",
    "demo": "Демонстрация|Demo",
    "prime": "Подписка|Subscription",
    "connected": "После подключения|Connected",
}


def formatted_copy(message):
    from html import escape

    text = message.get("text", "")
    raw = text.encode("utf-16-le")
    if len(raw) > 1400 or not text.strip():
        raise ValueError
    tags = dict(
        bold="b",
        italic="i",
        underline="u",
        strikethrough="s",
        code="code",
        pre="pre",
        blockquote="blockquote",
        expandable_blockquote="blockquote",
        spoiler="tg-spoiler",
    )
    spans = []
    for e in message.get("entities", []):
        if e["type"] == "custom_emoji" and re.fullmatch(
            r"[0-9]{1,20}", str(e.get("custom_emoji_id", ""))
        ):
            tag = f'tg-emoji emoji-id="{e["custom_emoji_id"]}"'
        elif e["type"] not in tags:
            continue
        else:
            tag = tags[e["type"]]
        start = 2 * e["offset"]
        end = start + 2 * e["length"]
        if not 0 <= start < end <= len(raw):
            raise ValueError
        spans.append((start, -end, tag))
    pos = 0
    stack = []
    body = ""
    for start, negative_end, tag in sorted(spans):
        while stack and stack[-1][0] <= start:
            end, close = stack.pop()
            body += escape(raw[pos:end].decode("utf-16-le")) + "</" + close + ">"
            pos = end
        if stack and -negative_end > stack[-1][0]:
            raise ValueError
        body += escape(raw[pos:start].decode("utf-16-le")) + "<" + tag + ">"
        stack.append((-negative_end, tag.split()[0]))
        pos = start
    while stack:
        end, close = stack.pop()
        body += escape(raw[pos:end].decode("utf-16-le")) + "</" + close + ">"
        pos = end
    body += escape(raw[pos:].decode("utf-16-le"))
    if len(body) > 1400:
        raise ValueError
    return body


STEPS = {
    "plan": [
        "Название по-русски|Russian name",
        "Название по-английски|English name",
        "Срок в днях|Duration in days",
        "Цена в Stars|Price in Stars",
    ],
    "access": ["Telegram ID", "Действие|Action", "Дней|Days", "Причина|Reason"],
    "promo": [
        "Код|Code",
        "Бонусных дней|Bonus days",
        "Лимит|Maximum uses",
        "Действует до · ГГГГ-ММ-ДД|Expires · YYYY-MM-DD",
    ],
    "campaign": [
        "Код кампании|Campaign code",
        "Русский текст|Russian text",
        "Английский текст|English text",
        "Начало · ГГГГ-ММ-ДД|Start · YYYY-MM-DD",
        "Интервал в часах|Interval in hours",
        "Статус|Status",
    ],
    "batch": ["ID рассылки|Broadcast ID", "Действие|Action"],
}
CHOICES = {
    ("access", 1): [
        ("Выдать|Grant", "grant"),
        ("Отозвать|Revoke", "revoke"),
        ("Блокировать|Block", "block"),
        ("Разблокировать|Unblock", "unblock"),
    ],
    ("plan", 2): [(str(n), str(n)) for n in (7, 30, 365)],
    ("campaign", 5): [("Включить|Enable", "1"), ("Выключить|Disable", "0")],
    ("batch", 1): [
        ("Пауза|Pause", "pause"),
        ("Продолжить|Resume", "run"),
        ("Отменить|Cancel", "cancel"),
    ],
}


class Admin(UI):
    def report(self, n):
        start = day_start(now()) - (n - 1) * D
        daily = list(
            self.con.execute(
                """with days as (select generate_series(%(lo)s::bigint,%(hi)s::bigint,86400) i),
                reg as (select (joined+10800)/86400*86400-10800 i,count(*) reg from users where joined>=%(lo)s group by 1),
                conn as (select (trial+10800)/86400*86400-10800 i,count(*) conn from users where trial>=%(lo)s group by 1),
                paid as (select (t+10800)/86400*86400-10800 i,sum(stars) paid from payments where t>=%(lo)s group by 1),
                refunded as (select (refund+10800)/86400*86400-10800 i,sum(stars) refunded from payments where refund>=%(lo)s group by 1)
                select i,coalesce(reg.reg,0) reg,coalesce(conn.conn,0) conn,coalesce(paid.paid,0) paid,
                coalesce(refunded.refunded,0) refunded from days left join reg using(i) left join conn using(i)
                left join paid using(i) left join refunded using(i) order by i""",
                dict(lo=start, hi=now()),
            )
        )
        conversion = {
            r["day"]: r["pct"]
            for r in self.q(
                "select (joined+10800)/86400*86400-10800 as day,round(100.0*count(*) filter(where exists(select from payments p where p.u=users.u and refund is null))/count(*))::int pct from users where joined>=%s group by 1",
                start,
            )
        }
        for row in daily:
            row["conversion"] = conversion.get(row["i"], 0)
        try:
            font = ImageFont.truetype("DejaVuSans.ttf", 18)
        except OSError:
            font = ImageFont.load_default(size=16)
        im = Image.new("RGB", (800, 590), "#121116")
        draw = ImageDraw.Draw(im)
        colors = ["#f5cb77", "#f6e2bf", "#ffd16a", "#e49779", "#d8a954"]
        for j, key in enumerate(["reg", "conn", "paid", "refunded", "conversion"]):
            vals = [d[key] for d in daily]
            y = 111 + j * 108
            draw.text(
                (15, y - 92),
                self.tr(
                    [
                        "Регистрации|Registrations",
                        "Связи|Connections",
                        "Выручка XTR|Revenue XTR",
                        "Возвраты XTR|Refunds XTR",
                        "Конверсия в оплату, %|Paid conversion, %",
                    ][j]
                )
                + (f" {sum(vals)}" if key != "conversion" else ""),
                fill=colors[j],
                font=font,
            )
            draw.line((15, y, 785, y), fill="#524436")
            for i, v in enumerate(vals):
                x = 15 + 770 * i / n
                if v:
                    draw.rounded_rectangle(
                        (
                            x,
                            y - 58 * v / (100 if key == "conversion" else max(1, max(vals))),
                            x + 600 / n,
                            y,
                        ),
                        radius=2,
                        fill=colors[j],
                    )
        for offset in (0, n // 2, n - 1):
            draw.text(
                (15 + offset * 700 / (n - 1), 555),
                date(daily[offset]["i"])[5:10].replace("-", "."),
                font=font,
                fill="#ffecc3",
            )
        buf = io.BytesIO()
        im.save(buf, "PNG")
        self.send("sendPhoto", chat_id=self.u, files={"photo": ("stats.png", buf.getvalue())})
        src = self.q(
            """select coalesce(src,case when sponsor is null then '-' else 'ref' end) source,count(*) n,count(trial) connected,
  count(*) filter(where exists(select from payments p where p.u=users.u)) paid from users where joined>=%s group by 1""",
            start,
        )
        trial = paid = 0
        ends = self.subscription_summary()
        for r in self.q(
            "select u,(select t+d from grants where id='trial'||users.u) trial_end,exists(select from payments p where p.u=users.u and refund is null) as paying from users where not blocked"
        ):
            if not self.permanent(r["u"]) and ends.get(r["u"], 0) > now():
                if (r["trial_end"] or 0) > now():
                    trial += 1
                elif r["paying"]:
                    paid += 1
        visits = " ".join(
            r["src"] + " ×" + str(r["n"])
            for r in self.q("select src,count(*) n from starts where t>=%s group by src", start)
        )
        self.say(
            "/start "
            + visits
            + "\n"
            + self.tr("Пробный / с оплатой |Trial / paying ")
            + f"{trial} / {paid}"
            + self.tr(
                "\nИсточник · старты / связи / первые оплаты / конверсия. Выручка до расходов, прибыль неизвестна.|\nSource · starts / links / first payments / conversion. Gross sales, profit unknown."
            )
            + "\n"
            + "\n".join(
                f"{r['source']} · {r['n']} / {r['connected']} / {r['paid']} / {100 * r['paid'] / r['n']:.1f}%"
                for r in src
            ),
            raw=True,
        )

    def wizard(self, mode, s, *a):
        if not self.admin:
            return
        if mode == "fields":
            kind, values = a
            if not values and len(s.split("/")) == len(STEPS[kind]):
                return self.manage("preview", kind, s)
            if "/" in s or len(s) > 500:
                raise ValueError
            return self.manage("step", kind, values + [s])
        if mode == "search":
            uid = (
                int(s)
                if s.isdecimal() and len(s) < 17
                else self.val(
                    "select u from handles where digest=%s", self.handle_key(s.lstrip("@"))
                )
            )
            return self._user_card(uid)
        if mode == "code" and re.fullmatch("[a-zA-Z0-9_-]{2,32}", s):
            return self.ask(
                "wizard_percent",
                "Скидка в процентах от 1 до 90|Discount percentage from 1 to 90",
                s.upper(),
            )
        if mode == "percent" and s.isdecimal() and 1 <= int(s) <= 90:
            return self.ask(
                "wizard_limit", "Сколько раз можно использовать код?|Redemption limit", a[0], int(s)
            )
        if mode == "limit" and s.isdecimal() and 1 <= int(s) <= 100000:
            return self.ask("wizard_valid", "Срок действия в днях|Validity in days", *a, int(s))
        if mode == "valid" and s.isdecimal() and 1 <= int(s) <= 365:
            return self.say(
                f"{a[0]} · −{a[1]}%\n"
                + self.tr("Лимит · |Limit · ")
                + str(a[2])
                + self.tr("\nДней · |\nDays · ")
                + s,
                [("Создать|Create", ["admin", "activate_discount", *a, int(s)])],
                heading=True,
                raw=True,
            )
        if mode == "label" and len(s) <= 40 and "\n" not in s and "|" not in s:
            return self.say(
                s, [("Сохранить|Save", ["admin", "label_save", *a, s])], raw=True, heading=True
            )
        if mode == "broadcast" and len(s) <= 1800:
            return self.say(
                s,
                [
                    ("Тест себе|Test on me", ["admin", "test", "broadcast", "all/all/" + s]),
                    ("Далее →|Next →", ["admin", "preview", "broadcast", "all/all/" + s]),
                ],
                raw=True,
                heading=True,
            )
        if mode == "days" and s.isdecimal() and 1 <= int(s) <= 365:
            return self.ask(
                "wizard_cap", "Лимит друзей на человека|Maximum friends per person", a[0], int(s)
            )
        if mode == "cap" and s.isdecimal() and 1 <= int(s) <= 10000:
            return self.manage("preview", "referral", f"{a[1]}/{s}/{a[0]}")
        return self.say("Проверьте значение и начните заново.|Check the value and try again.")

    def admin_rows(self, role, more=False):
        support = ("💬 Поддержка|💬 Support", ["admin", "tickets"])
        campaigns = ("📣 Рассылки|📣 Campaigns", ["admin", "scheduled"])
        reports = ("📊 Отчёты|📊 Reports", ["admin", "reports"])
        if role != "owner":
            rows = [[support]]
            if role == "manager":
                rows.append([reports, campaigns])
            return rows
        if more:
            return [
                [campaigns, reports],
                [
                    ("✏️ Оформление|✏️ Design", ["admin", "design"]),
                    ("🔔 Слова|🔔 Keywords", ["keywords"]),
                ],
                [("👤 Команда|👤 Team", ["admin", "team"]), ("📤 Экспорт|📤 Export", ["export"])],
                [("🗄 Хранилище|🗄 Storage", ["storage"]), ("💾 Бэкап|💾 Backup", ["backup"])],
                [("‹ Назад|‹ Back", ["admin"]), ("▴ Свернуть|▴ Collapse", ["admin", "collapse"])],
            ]
        return [
            [
                ("👥 Пользователи|👥 Users", ["admin", "section", "people"]),
                ("⭐ Тарифы|⭐ Plans", ["admin", "section", "sales"]),
            ],
            [support, ("🎁 Подарить GOLD|🎁 Gift GOLD", ["admin", "gift"])],
            [
                ("🌐 Google Диск|🌐 Google Drive", ["gdrive"]),
                ("⚙ Система|⚙ System", ["admin", "health"]),
            ],
            [("Ещё ›|More ›", ["admin", "more"])],
        ]

    def gdrive_backfill(self, limit=1000):
        added, _ = self._drive_page(0, limit)
        return added

    def _drive_page(self, cursor, limit):
        rows = self.q(
            "select e.id,e.ts,e.body,e.media,m.u,m.p,m.author,m.who "
            "from events e join msgs m on m.id=e.msg "
            "where e.k='new' and e.id>%s and ("
            "not exists(select 1 from drive_outbox o where o.event=e.id) or "
            "(e.media is not null and not exists(select 1 from drive_outbox o "
            "where o.event=e.id and o.kind='media'))) order by e.id limit %s",
            cursor,
            limit,
        ).fetchall()
        added = sum(self.drive_enqueue(r, r["ts"], r["body"], r["media"], r["id"]) for r in rows)
        return added, rows[-1]["id"] if len(rows) == limit else None

    def drive_request(self, request):
        """Run committed admin requests on the backup worker, one page at a time."""
        u, action = request["u"], request["action"]
        if not self.permanent(u):
            self.q("delete from drive_requests where u=%s", u)
            return
        if action == "backfill":
            with self.con.transaction():
                added, cursor = self._drive_page(request["cursor_id"], 1000)
                total = request["added"] + added
                if cursor:
                    self.q(
                        "update drive_requests set cursor_id=%s,added=%s where u=%s and action=%s",
                        cursor,
                        total,
                        u,
                        action,
                    )
                    return
                text = f"В очередь добавлено событий: {total}|Queued events: {total}"
        elif action == "test":
            try:
                self.drive_client.upload(
                    "Toplyte — test.txt", f"ok {date(now())}\n".encode(), "text/plain"
                )
                text = "Загрузка работает ✓|Upload works ✓"
            except Exception as exc:
                text = f"Ошибка загрузки: {type(exc).__name__}|Upload failed: {type(exc).__name__}"
        else:
            text = self.drive_result(self.gdrive_flush(force=True))
        with self.con.transaction():
            self.job(u, ["alert", text])
            self.q("delete from drive_requests where u=%s and action=%s", u, action)

    @staticmethod
    def drive_result(stats):
        if stats is None:
            return "Выгрузка недоступна|Flush unavailable"
        return (
            "Выгружено: файлов переписки — {line}, медиа — {media}, потеряно — {lost}"
            "|Flushed: {line} chat files, {media} media, {lost} lost"
        ).format(**stats)

    def keywords(self):
        """Panel listing the words tracked in the owner's chats."""
        if not self.admin:
            return self.show("home")
        rows = self.q("select id, word from keywords where u=%s order by word", self.u).fetchall()
        keys = [("✕ " + r["word"], ["kw_del", r["id"]]) for r in rows]
        keys.append(("➕ Добавить слово|Add a word", ["kw_add"]))
        listing = ", ".join(r["word"] for r in rows) if rows else "—"
        return self.say(
            self.tr(
                "Каждое совпадение в ваших подключённых личных чатах и доступных боту группах и каналах.\n"
                "Новые сообщения, подписи и правки · без учёта регистра и без пауз.\n\nСписок: "
                "|Every match in your connected chats and accessible groups and channels.\n"
                "New messages, captions and edits · case-insensitive, no cooldown.\n\nList: "
            )
            + listing,
            keys,
            root=True,
        )

    def storage(self):
        """Report database, media and queue sizes."""
        if not self.admin:
            return self.show("home")
        from datetime import datetime

        def mb(n):
            n = int(n or 0)
            return f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{n // 1024} KB"

        tables = int(
            self.val(
                "select coalesce(sum(pg_total_relation_size(c.oid)),0) from pg_class c "
                "join pg_namespace n on n.oid=c.relnamespace where n.nspname='public'"
            )
        )
        media = 0
        for _root, _dirs, files in os.walk(media_dir()):
            for f in files:
                try:
                    media += os.path.getsize(os.path.join(_root, f))
                except OSError:
                    pass
        msgs = int(self.val("select count(*) from msgs") or 0)
        oldest = self.val("select min(t) from msgs")
        import drive_delta
        from drive_status import installed
        from gdrive import GDrive

        if drive_delta.enabled():
            drive = drive_delta.summary(self)
        elif installed() and not GDrive.configured():
            drive = "Google Drive · rclone · /gdrive"
        else:
            pending = self.val("select count(*) from drive_outbox where status='pending'")
            done = self.val("select count(*) from drive_outbox where status='done'")
            drive = f"{self.tr('Очередь Drive|Drive queue')}: {pending} · {self.tr('выгружено|uploaded')} {done}"
        oldest_txt = (
            datetime.fromtimestamp(int(oldest), LOCAL).strftime("%Y-%m-%d %H:%M %Z")
            if oldest
            else "—"
        )
        return self.say(
            self.tr("🗄 Хранилище|🗄 Storage")
            + f"\n\n{self.tr('Таблицы БД|Database tables')}: {mb(tables)}"
            f"\n{self.tr('Медиафайлы|Media files')}: {mb(media)}"
            f"\n{self.tr('Сообщений|Messages')}: {msgs} · {self.tr('самое старое|oldest')} {oldest_txt}"
            f"\n{drive}",
            [("←", ["admin"])],
            root=True,
        )

    def backup(self):
        """pg_dump the database and send the dump to this chat."""
        if not self.admin:
            return self.show("home")
        import subprocess
        from datetime import datetime

        name = f"toplyte-backup-{datetime.now(LOCAL).strftime('%Y-%m-%d-%H%M')}.sql"
        try:
            out = subprocess.run(
                ["pg_dump", os.environ["DATABASE_URL"], "--no-owner"],
                capture_output=True,
                timeout=600,
            )
        except FileNotFoundError:
            return self.say(
                "❌ pg_dump не найден на сервере.|❌ pg_dump is not installed on the server.",
                [(("⚙ Система|⚙ System"), ["admin", "health"])],
                root=True,
            )
        if out.returncode != 0:
            return self.say(
                "❌ pg_dump: " + (out.stderr or b"").decode(errors="replace")[:400],
                [(("⚙ Система|⚙ System"), ["admin", "health"])],
                root=True,
            )
        return self.send(
            "sendDocument",
            chat_id=self.u,
            files={"document": (name, out.stdout, "application/octet-stream")},
        )

    def gdrive(self, action=None):
        """Google Drive backup panel: status, test upload, flush, backfill."""
        import drive_delta
        from drive_status import installed, report
        from gdrive import GDrive

        if not self.admin:
            return self.show("home")

        gd = GDrive()
        if drive_delta.enabled():
            from drive_tools import panel

            return panel(self, action)
        if not gd.enabled and installed():
            return self.say(
                report(self.tr, now()),
                [("Обновить статус|Refresh status", ["gdrive"])],
                heading=True,
            )
        if action and not gd.enabled:
            return self.say("Google Диск не настроен|Google Drive is not configured")
        if action == "flush" and not self.drive_worker_enabled:
            # Standalone callers without a running worker use the synchronous API.
            return self.say(
                self.tr(self.drive_result(self.gdrive_flush(force=True))),
                [("← Google Диск", ["gdrive"])],
                heading=True,
            )
        if action in ("test", "backfill", "flush"):
            self.q(
                "insert into drive_requests(u,action) values(%s,%s) on conflict do nothing",
                self.u,
                action,
            )
            return self.say(
                "Запрос в очереди. Результат придёт сообщением.|Queued. Results will arrive by message.",
                [("← Google Диск", ["gdrive"])],
                heading=True,
            )
        counts = self.one(
            "select count(*) filter(where status='pending' and kind='line') lines, "
            "count(*) filter(where status='pending' and kind='media') media, "
            "count(*) filter(where status='done') done, "
            "count(*) filter(where status='lost') lost from drive_outbox"
        )
        pending_lines, pending_media = counts["lines"], counts["media"]
        done, lost = counts["done"], counts["lost"]
        if gd.enabled:
            status = self.tr(
                f"Папка: {gd.folder}\nОчередь: {pending_lines} строк, {pending_media} медиа"
                f"\nГотово: {done} · потеряно: {lost}"
                f"|Folder: {gd.folder}\nQueue: {pending_lines} lines, {pending_media} media"
                f"\nDone: {done} · lost: {lost}"
            )
        else:
            status = self.tr(
                "Не настроен. Нужны GDRIVE_SA и GDRIVE_FOLDER в окружении сервиса,"
                " и папка должна быть расшарена на почту сервисного аккаунта."
                "|Not configured. Set GDRIVE_SA and GDRIVE_FOLDER in the service"
                " environment and share the folder with the service-account email."
            )
        return self.say(
            self.tr(
                "Google Диск — резервная копия переписки без шифрования: тексты,"
                " медиа, голосовые и кружки. Файлы видят все, у кого есть доступ к папке.\n\n"
                "|Google Drive — unencrypted backup. Anyone with folder access can read it.\n\n"
            )
            + status,
            [
                ("Выгрузить сейчас|Flush now", ["gdrive", "flush"]),
                ("Выгрузить историю|Backfill history", ["gdrive", "backfill"]),
                ("Тест загрузки|Test upload", ["gdrive", "test"]),
            ],
            heading=True,
        )

    def admin_keyboard(self, title, role):
        # Let Telegram handle manual collapse and reopening. Do not request
        # auto-hide after a selection or force the panel to stay visible.
        rows = self.admin_rows(role)
        return self.send(
            "sendMessage",
            chat_id=self.u,
            text=title,
            reply_markup={
                "keyboard": [[{"text": self.tr(label)} for label, _ in row] for row in rows],
                "resize_keyboard": True,
                "is_persistent": False,
                "one_time_keyboard": False,
            },
        )

    def admin_key(self, text):
        # Keep the old removal command available, but never use it to collapse.
        if text in ("⌨ Скрыть панель", "⌨ Hide panel"):
            return ["hide_panel"]
        if not self.role:
            return
        if self.role == "owner":
            if text in ("👥 Аудитория", "👥 Audience"):
                return ["admin", "section", "people"]
            if text in ("Команда и пробный период", "Team and trial"):
                return ["admin", "team"]
            if text in ("📤 Экспорт переписки", "📤 Export conversation"):
                return ["export"]
        rows = self.admin_rows(self.role)
        if self.role == "owner":
            # Legacy reply buttons, excluding the inline-only Back/Collapse row.
            rows.extend(self.admin_rows(self.role, more=True)[:-1])
        for row in rows:
            for label, action in row:
                if text in label.split("|"):
                    return action

    def panel(self, mode="", *a):
        owner = self.permanent(self.u)
        role = "owner" if owner else self.val("select role from team where u=%s", self.u)
        if not role:
            return self.show("stale")
        self.back = ["admin"]
        if mode == "collapse":
            return self.say(
                "Toplyte · Управление|Toplyte · Dashboard",
                [("▾ Открыть панель|▾ Open panel", ["admin"])],
                root=True,
                heading=True,
            )
        if mode == "more" and owner:
            # Keep secondary tools inline so the keyboard toggle always opens
            # the same short set of primary actions.
            rows = self.admin_rows(role, more=True)
            return self.say(
                "Toplyte · Инструменты|Toplyte · Tools",
                [button for row in rows for button in row],
                grid=[len(row) for row in rows],
                root=True,
                heading=True,
            )
        if mode == "trial" and owner:
            return self.ask(
                "trial_days",
                "Бесплатных дней для новых пользователей · 0–365. Ноль отключает пробный период.|Free days for new users · 0–365. Zero disables the trial.",
            )
        if mode == "trial_save" and owner:
            if not 0 <= a[0] <= 365:
                raise ValueError
            self.q("update bot_preferences set trial_days=%s", a[0])
            self.q("insert into audit values(%s,%s,'trial',%s)", self.u, now(), enc(a))
            return self.panel("team")
        if mode == "team" and owner:
            days = self.val("select trial_days from bot_preferences")
            keys = [
                ("Добавить администратора|Add administrator", ["admin", "add_staff"]),
                ("Пробный период|Trial", ["admin", "trial"]),
            ]
            for row in self.q("select * from team order by u limit 50"):
                keys.append(
                    (
                        str(row["u"])
                        + " · "
                        + self.tr(
                            "Поддержка|Support" if row["role"] == "support" else "Менеджер|Manager"
                        ),
                        ["admin", "member", row["u"]],
                    )
                )
            return self.say(
                self.tr("Команда\n\nПробный период · |Team\n\nTrial · ")
                + str(days)
                + self.tr(" дн.| days"),
                keys,
                heading=True,
                raw=True,
            )
        if mode == "add_staff" and owner:
            return self.ask(
                "member",
                "Введите Telegram ID сотрудника. Он должен запустить бота.|Enter the Telegram ID of a user who has started the bot.",
            )
        if mode == "member" and owner:
            if not self.user(a[0]) or self.permanent(a[0]) or self.user(a[0])["blocked"]:
                return self.show("stale")
            return self.say(
                self.tr("Сотрудник · |Staff · ")
                + str(a[0])
                + self.tr(
                    "\n\nПоддержка отвечает на обращения. Менеджер также видит отчёты и управляет расписанием рассылок.|\n\nSupport handles tickets. Managers also manage scheduled messages and view reports."
                ),
                [
                    ("Поддержка|Support", ["admin", "role", a[0], "support"]),
                    ("Менеджер|Manager", ["admin", "role", a[0], "manager"]),
                    ("Убрать доступ|Remove access", ["admin", "role", a[0], None]),
                ],
                heading=True,
                raw=True,
            )
        if mode == "role" and owner:
            uid, level = a
            if self.permanent(uid) or not self.user(uid):
                return self.show("stale")
            if level:
                self.q(
                    "insert into team values(%s,%s) on conflict(u) do update set role=excluded.role",
                    uid,
                    level,
                )
            else:
                self.q("delete from team where u=%s", uid)
            self.q("insert into audit values(%s,%s,'role',%s)", self.u, now(), enc(a))
            return self.panel("team")
        if mode in (
            "scheduled",
            "templates",
            "new_template",
            "use_template",
            "draft",
            "when",
            "remove_template",
            "immediate",
            "schedule",
            "repeat",
            "schedule_save",
            "schedule_stop",
        ) and role in ("owner", "manager"):
            return self.schedule(mode, *a)
        if owner:
            return self.manage(mode, *a)
        if not mode:
            return self.admin_keyboard(self.tr("Toplyte · Управление|Toplyte · Dashboard"), role)
        if mode in ("tickets", "ticket", "answer_ticket") or (
            role == "manager" and mode in ("report", "reports")
        ):
            return self.staff_view(mode, *a)
        return self.show("stale")

    def schedule(self, mode, *a):
        from datetime import datetime

        self.back = ["admin", "scheduled"] if mode != "scheduled" else ["admin"]
        if mode == "templates":
            offset = a[0] if a else 0
            rows = list(
                self.q("select id,title from templates order by id desc limit 9 offset %s", offset)
            )
            keys = [(r["title"], ["admin", "use_template", r["id"]]) for r in rows[:8]]
            if offset:
                keys.append(("←", ["admin", "templates", offset - 8]))
            if len(rows) > 8:
                keys.append(("→", ["admin", "templates", offset + 8]))
            return self.say(
                "Шаблоны|Templates",
                keys + [("Создать шаблон|Create template", ["admin", "new_template"])],
                heading=True,
            )
        if mode == "new_template":
            return self.ask("template_name", "Название шаблона|Template name")
        if mode == "remove_template":
            self.q("delete from templates where id=%s", a[0])
            return self.panel("templates")
        if mode == "use_template":
            body = self.val("select body from templates where id=%s", a[0])
            if not body:
                return self.show("stale")
            return self.panel("draft", dec(body), a[0])
        if mode == "draft":
            keys = [
                ("Отправить всем|Send to everyone", ["admin", "immediate", a[0]]),
                ("Запланировать|Schedule", ["admin", "when", a[0]]),
            ]
            if len(a) > 1:
                keys.append(("Удалить шаблон|Delete template", ["admin", "remove_template", a[1]]))
            return self.say(a[0], keys, raw=True)
        if mode == "immediate":
            n = self.val("select count(*) from users where not blocked and not muted")
            return self.say(
                self.tr("Подтвердите отправку · |Confirm delivery · ") + str(n) + "\n\n" + a[0],
                [("Подтвердить|Confirm", ["admin", "schedule_save", a[0], 0, 0])],
                raw=True,
                heading=True,
            )
        if mode == "when":
            return self.ask(
                "schedule_date", "ДД.ММ.ГГГГ ЧЧ:ММ · Москва|DD.MM.YYYY HH:MM · Moscow", a[0]
            )
        if mode == "schedule":
            return self.ask(
                "schedule_text",
                "Введите текст рассылки до 1500 символов.|Enter up to 1500 characters.",
            )
        if mode == "repeat":
            confirmation = token()
            return self.say(
                a[0] + "\n\n" + a[1] + " · МСК",
                [
                    (label, ["admin", "schedule_save", a[0], a[2], sec, confirmation])
                    for label, sec in [
                        ("Один раз|Once", 0),
                        ("Ежедневно|Daily", D),
                        ("Еженедельно|Weekly", 7 * D),
                    ]
                ],
                raw=True,
                heading=True,
            )
        if mode == "schedule_save":
            if a[1] and a[1] <= now():
                raise ValueError
            self.q(
                "insert into planned(creator,body,due,period,confirmation) values(%s,%s,%s,%s,%s) on conflict(confirmation) do nothing",
                self.u,
                enc(a[0]),
                a[1] or now(),
                a[2],
                a[3] if len(a) > 3 else token(),
            )
        if mode == "schedule_stop":
            self.q("update planned set active=false where id=%s", a[0])
        keys = [
            ("Новое сообщение|New message", ["admin", "schedule"]),
            ("Шаблоны|Templates", ["admin", "templates"]),
            ("Создать шаблон|Create template", ["admin", "new_template"]),
        ]
        for row in self.q(
            "select * from planned where active and (period>0 or due>0) order by due limit 30"
        ):
            when = datetime.fromtimestamp(row["due"], LOCAL).strftime("%d.%m %H:%M")
            keys.append(
                (
                    "× " + when + " · " + dec(row["body"]).replace("|", " ")[:19],
                    ["admin", "schedule_stop", row["id"]],
                )
            )
        return self.say(
            "Рассылки · МСК\n\nНажмите ×, чтобы остановить рассылку.|Schedule · Moscow time\n\nTap × to stop a message.",
            keys,
            heading=True,
        )

    def message_activity(self):
        from datetime import datetime

        current = now()
        today = day_start(current)
        start = today - 6 * D
        daily = {
            r["day"]: r
            for r in self.q(
                f"""select (m.t - %s) / 86400 as day, count(*) sent,
                    count(distinct m.u) filter(where m.t >= %s) senders
                    {OUTGOING_SQL} group by 1""",
                start,
                today,
                start,
                current,
                current,
            )
        }
        lines = [
            self.tr("📊 Отчёты|📊 Reports"),
            "",
            self.tr(
                "💬 Отправлено с подключённых аккаунтов · МСК|💬 Sent from connected accounts · Moscow time"
            ),
        ]
        for day in range(6, -1, -1):
            row = daily.get(day, {})
            if day == 6:
                label = self.tr("Сегодня|Today")
            elif day == 5:
                label = self.tr("Вчера|Yesterday")
            else:
                label = datetime.fromtimestamp(start + day * D, LOCAL).strftime(
                    "%d.%m" if self.ru else "%b %d"
                )
            lines.append(f"{label} · {row.get('sent', 0):,}".replace(",", " "))
        lines.extend(
            [
                "",
                self.tr("Отправителей сегодня · |Senders today · ")
                + str(daily.get(6, {}).get("senders", 0)),
                self.tr(
                    "По данным архива, без входящих и правок.|Archived messages only, excluding incoming messages and edits."
                ),
            ]
        )
        return "\n".join(lines)

    def staff_view(self, mode, *a):
        if mode == "reports":
            return self.say(
                self.message_activity(),
                [
                    (
                        "За неделю|Last 7 days" if self.admin else "7 дней|7 days",
                        ["admin", "report", 7],
                    ),
                    (
                        "За месяц|Last 30 days" if self.admin else "30 дней|30 days",
                        ["admin", "report", 30],
                    ),
                    ("🔄 Обновить|🔄 Refresh", ["admin", "reports"]),
                ],
                raw=True,
                grid=[2],
                heading=True,
            )
        if mode == "report":
            return self.report(*a)
        if mode == "tickets":
            page = a[0] if a else 0
            rows = list(
                self.q(
                    "select id,body from tickets where not closed order by id limit 6 offset %s",
                    page * 5,
                )
            )
            keys = [
                (
                    " ".join(dec(t["body"]).replace("|", " ").split())[:36] or "…",
                    ["admin", "ticket", t["id"]],
                )
                for t in rows[:5]
            ]
            if page:
                keys.append(("←", ["admin", "tickets", page - 1]))
            if len(rows) > 5:
                keys.append(("→", ["admin", "tickets", page + 1]))
            return self.say(
                "💬 Поддержка|💬 Support" if rows else "💬 Новых обращений нет|💬 No open tickets",
                keys,
                heading=True,
            )
        if mode in ("ticket", "answer_ticket"):
            t = self.one("select * from tickets where id=%s and not closed", *a)
            if not t:
                return self.show("stale")
            self.back = ["admin", "tickets"]
            if mode == "answer_ticket":
                return self.ask(
                    "ticket_answer", "Введите ответ пользователю|Write your reply", t["id"]
                )
            return self.say(
                self.tr("💬 Обращение\n\n|💬 Support request\n\n") + dec(t["body"]),
                [
                    ("Ответить|Reply", ["admin", "answer_ticket", t["id"]]),
                    ("🎁 Подарить GOLD|🎁 Gift GOLD", ["admin", "gift_choose", t["u"]]),
                ][: 2 if self.admin else 1],
                raw=True,
                heading=True,
            )

    def _account_label(self, uid, username):
        return f"{uid} · " + (
            "@" + dec(username) if username else self.tr("нет @username|no username")
        )

    def _user_card(self, uid, directory_page=0, parent=None, referral_page=0, from_leaders=False):
        account = self.one(
            """select u.*, h.username, s.username sponsor_name, r.until_t,
                   exists(select from links l where l.u=u.u and l.active) connected,
                   (select count(*) from tickets t where t.u=u.u and not t.closed) tickets
               from users u left join handles h using(u)
               left join handles s on s.u=u.sponsor left join restrictions r on r.u=u.u
               where u.u=%s""",
            uid,
        )
        if not account:
            return self.say(
                "Не найден. Попросите пользователя открыть /start.|Not found. Ask them to open /start."
            )
        self.back = (
            ["admin", "invitees", parent, referral_page, directory_page]
            if parent
            else ["admin", "section", "people", directory_page]
        )
        if from_leaders:
            self.back = ["admin", "ref_leaders"]
        paid = self.one(
            """select count(*) filter(where refund is null) n,
                coalesce(sum(stars) filter(where refund is null),0) stars,
                max(t) filter(where refund is null) latest, count(refund) refunds
                from payments where u=%s""",
            uid,
        )
        current = now()
        sent = self.val(
            f"select count(*) {OUTGOING_SQL} and m.u=%s", day_start(current), current, current, uid
        )
        refs = self.referral_totals(uid)
        sponsor = account["sponsor"]
        source = (
            self.tr("Кампания · |Campaign · ") + account["src"]
            if account["src"]
            else self.tr("Без метки|Unattributed")
        )
        if sponsor:
            source = self.tr("Пригласил · |Invited by · ") + self._account_label(
                sponsor, account["sponsor_name"]
            )
        details = [
            self.tr("👤 Пользователь · |👤 User · ")
            + self._account_label(uid, account["username"]),
            self.tr("Регистрация · |Joined · ") + date(account["joined"]),
            self.tr("Язык бота · |Bot language · ") + (account["lang"] or "—").upper(),
            source,
            self.tr(
                "Подключение · активно|Connection · active"
                if account["connected"]
                else "Подключение · нет|Connection · offline"
            ),
            self.tr("Первое подключение · |First connection · ") + date(account["trial"]),
            self.tr("💬 Отправлено сегодня (МСК) · |💬 Sent today (Moscow time) · ")
            + f"{sent:,}".replace(",", " "),
        ]
        if account["blocked"]:
            details.append(
                self.tr("⛔ Заблокирован|⛔ Blocked")
                + (self.tr(" до | until ") + date(account["until_t"]) if account["until_t"] else "")
            )
        if account["muted"]:
            details.append(self.tr("Уведомления приостановлены|Notifications paused"))
        details += [
            self.tr("Открытые обращения · |Open tickets · ") + str(account["tickets"]),
            "",
            "⭐ GOLD · " + self.gold_status(uid),
        ]
        trial = self.trial_grant(uid)
        if trial:
            details.append(
                self.tr("Пробный выдан · |Trial granted · ")
                + date(trial["t"])
                + f" · {trial['d'] // D}"
                + self.tr(" дн.| days")
            )
        else:
            details.append(self.tr("Пробный не выдавался|No trial grant"))
        other = self.one(
            "select id,t,d from grants where u=%s and id<>%s and revoked is null order by t desc,id desc limit 1",
            uid,
            f"trial{uid}",
        )
        if other:
            kinds = {
                "gift:": "Подарок|Gift",
                "manual": "Вручную|Manual",
                "promo:": "Промокод|Promo",
                "ref": "Реферал|Referral",
                "welcome:": "За подключение по приглашению|Welcome bonus",
                "pay": "Оплата или подарок|Payment or gift",
            }
            kind = next(
                (label for prefix, label in kinds.items() if other["id"].startswith(prefix)),
                "Начисление|Grant",
            )
            details.append(
                self.tr("Последний бонус или покупка|Last bonus or purchase")
                + "\n"
                + self.tr(kind)
                + " · "
                + date(other["t"])
                + f" · {other['d'] // D}"
                + self.tr(" дн.| days")
            )
        details.append(
            self.tr("Оплаты без возвратов · |Non-refunded payments · ")
            + f"{paid['n']} · {paid['stars']} ⭐"
        )
        if paid["latest"]:
            details.append(self.tr("Последняя оплата · |Last payment · ") + date(paid["latest"]))
        if paid["refunds"]:
            details.append(self.tr("Возвраты · |Refunds · ") + str(paid["refunds"]))
        details += [
            "",
            self.tr("👥 Приглашено · |👥 Invited · ") + str(refs["n"]),
            self.tr("Подключались · |Ever connected · ")
            + str(refs["linked"])
            + self.tr(" · Оплатили · | · Paid · ")
            + str(refs["paid"]),
            self.tr("Бонус за приглашения · |Referral bonus · ")
            + str(refs["bonus"] // D)
            + self.tr(" дн.| days"),
        ]
        if self.val("select trigger_name from referral where id=1") == "combined":
            details.append(self.referral_progress(refs))
        keys = [("👥 Кого пригласил|👥 Invitees", ["admin", "invitees", uid, 0, directory_page])]
        if sponsor:
            keys.append(
                ("👤 Кто пригласил|👤 Invited by", ["admin", "person", sponsor, directory_page])
            )
        keys.extend(
            [
                ("🎁 Подарить GOLD|🎁 Gift GOLD", ["admin", "gift_choose", uid]),
                (
                    "Снять блокировку|Unblock",
                    ["admin", "preview", "access", f"{uid}/unblock/0/admin"],
                )
                if account["blocked"]
                else (
                    "Заблокировать на неделю|Block for a week",
                    ["admin", "preview", "access", f"{uid}/block/7/admin"],
                ),
            ]
        )
        keys.append(
            (
                "🔄 Обновить|🔄 Refresh",
                ["admin", "person", uid, directory_page, parent, referral_page, from_leaders],
            )
        )
        return self.say("\n".join(details), keys, raw=True, heading=True)

    def _ref_leaders(self):
        self.back = ["admin", "form", "referral"]
        rows = self.q("""with ranking as (
                select sponsor as u, count(*) invited, count(trial) linked,
                       count(*) filter(where exists(select from payments p where p.u=i.u and p.refund is null)) paid
                from users i where sponsor is not null group by sponsor
                order by paid desc,linked desc,invited desc,sponsor limit 10
            ) select r.*, h.username,
                (select coalesce(sum(d),0) from grants g where g.u=r.u and id like 'ref%%' and revoked is null) bonus
              from ranking r join users using(u) left join handles h using(u)
              order by paid desc,linked desc,invited desc,r.u""")
        lines = [
            self.tr("🏆 Топ-10 пригласивших|🏆 Top 10 inviters"),
            self.tr("За всё время · по числу оплативших|All time · ranked by paying friends"),
            self.tr(
                "Оплатили / подключались / приглашено · бонус GOLD|Paid / connected / invited · GOLD bonus"
            ),
        ]
        keys = []
        for i, row in enumerate(rows, 1):
            lines += [
                "",
                f"{i}. {self._account_label(row['u'], row['username'])}",
                f"{row['paid']} / {row['linked']} / {row['invited']} · +{row['bonus'] // D}"
                + self.tr(" дн.| days"),
            ]
            keys.append((str(i), ["admin", "person", row["u"], 0, None, 0, True]))
        if not keys:
            lines.append(self.tr("Пока нет приглашённых.|No referrals yet."))
        else:
            lines.append(self.tr("\nНажмите номер для карточки.|\nTap a number for details."))
        return self.say("\n".join(lines), keys, raw=True, heading=True, grid=[5, 5])

    def _invitees(self, uid, page, directory_page):
        if not self.user(uid):
            return self.show("stale")
        self.back = ["admin", "person", uid, directory_page]
        size = 8
        total = self.val("select count(*) from users where sponsor=%s", uid)
        page = min(max(0, page), max(0, (total - 1) // size))
        rows = self.q(
            """select i.u,i.joined,i.trial,h.username,g.d,g.revoked,
                    exists(select from links l where l.u=i.u and l.active) connected,
                    exists(select from payments p where p.u=i.u and p.refund is null) paid
                from users i left join handles h using(u)
                left join lateral (
                    select sum(d) filter(where revoked is null) d,max(revoked) revoked
                    from grants where u=i.sponsor and (id in ('ref'||i.u,'ref:connect:'||i.u)
                    or id in (select 'ref:pay:'||charge from payments where u=i.u))
                ) g on true
                where i.sponsor=%s order by i.joined desc nulls last,i.u desc limit %s offset %s""",
            uid,
            size,
            page * size,
        )
        lines = [self.tr("👥 Приглашённые · |👥 Invitees · ") + f"{uid} · {total}"]
        if total:
            lines.append(
                self.tr(
                    "Нажмите номер для карточки. Бонусы указаны для пригласившего.|Tap a number for details. Bonuses go to the inviter."
                )
            )
        else:
            lines.append(
                self.tr(
                    "По этой ссылке ещё никто не зарегистрировался.|No sign-ups via this link yet."
                )
            )
        keys = []
        for index, row in enumerate(rows, 1):
            label = self._account_label(row["u"], row["username"])
            if row["connected"]:
                link = self.tr("подключён|connected")
            elif row["trial"]:
                link = self.tr("отключён|disconnected")
            else:
                link = self.tr("не подключался|never connected")
            payment = self.tr("оплатил|paid" if row["paid"] else "нет оплат|no payment")
            if row["d"]:
                bonus = f"+{row['d'] // D}" + self.tr(" дн.| days")
            elif row["revoked"] is not None:
                bonus = self.tr("бонус отозван|bonus revoked")
            else:
                bonus = self.tr("без бонуса|no bonus")
            lines += ["", f"{index}. {label}", date(row["joined"]), f"{link} · {payment} · {bonus}"]
            keys.append((str(index), ["admin", "person", row["u"], directory_page, uid, page]))
        grid = [min(4, len(keys) - n) for n in range(0, len(keys), 4)]
        if total > size:
            lines.append(f"\n{page + 1} / {(total + size - 1) // size}")
            if page:
                keys.append(("←", ["admin", "invitees", uid, page - 1, directory_page]))
            if (page + 1) * size < total:
                keys.append(("→", ["admin", "invitees", uid, page + 1, directory_page]))
            grid.append(2)
        return self.say("\n".join(lines), keys, raw=True, heading=True, grid=grid)

    def user_directory(self, page, keys):
        size = 25
        total = self.val("select count(*) from users")
        page = min(max(0, page), max(0, (total - 1) // size))
        rows = list(
            self.q(
                """select u, digest, username, invited from users left join handles using(u)
                   left join (select sponsor as u, count(*) invited from users
                              where sponsor is not null group by sponsor) refs using(u)
                   order by joined desc, u desc limit %s offset %s""",
                size,
                page * size,
            )
        )
        lines = [self.tr("👥 Пользователи|👥 Users") + f" · {total}", ""]
        deadline = time.monotonic() + 3
        cards = []
        for index, row in enumerate(rows, 1):
            uid = row["u"]
            handle = dec(row["username"]) if row["username"] else None
            if row["digest"] and not handle and time.monotonic() < deadline:
                try:
                    profile = self.send("getChat", chat_id=uid)
                    name = profile.get("username") if isinstance(profile, dict) else None
                    if name and self.handle_key(name) == row["digest"]:
                        handle = name
                        self.q(
                            "update handles set username=%s where u=%s and digest=%s",
                            enc(name),
                            uid,
                            row["digest"],
                        )
                except (APIError, httpx.HTTPError, ValueError):
                    deadline = 0
            label = (
                "@" + handle
                if handle
                else self.tr("нет данных|unknown" if row["digest"] else "без username|no username")
            )
            invited = f" · 👥 {row['invited']}" if row["invited"] else ""
            lines.append(f"{index}. {uid} · {label}{invited}")
            cards.append((str(index), ["admin", "person", uid, page]))
        lines.extend(
            [
                "",
                self.tr(
                    "Нажмите номер для карточки. 👥 — приглашено.|Tap a number for details. 👥 = invitees."
                ),
            ]
        )
        nav = []
        if page:
            nav.append(("←", ["admin", "section", "people", page - 1]))
        if (page + 1) * size < total:
            nav.append(("→", ["admin", "section", "people", page + 1]))
        if nav:
            lines.append(f"\n{page + 1} / {(total + size - 1) // size}")
        return self.say(
            "\n".join(lines),
            cards + nav + keys,
            raw=True,
            heading=True,
            grid=[min(5, len(cards) - n) for n in range(0, len(cards), 5)]
            + ([len(nav)] if nav else [])
            + [2, 2],
        )

    def manage(self, mode="", *a):
        if not self.admin:
            return
        if mode == "ledger" or (a and a[0] == "refund"):
            return self.say("Управление платежами в кошельке|Manage payments in wallet")

        if (
            not mode
            or mode in ("plan_show", "plan_apply", "plan_preview")
            or (a and a[0] in ("sales", "toggle"))
        ):
            self.refresh_wallet()

        if self.pay_send is None and a and a[0] == "toggle":
            return self.say(
                "Продажи отключены до интеграции с @maxiroabot|Sales disabled pending @maxiroabot integration"
            )
        self.back = ["admin"]
        sections = {
            "people": ("👥 Пользователи|👥 Users", "card access referral promo"),
            "sales": (
                "⭐ Тарифы|⭐ Plans",
                "plan toggle",
            ),
            "ads": ("📣 Рассылки|📣 Campaigns", "campaign broadcast batch"),
            "support": ("💬 Поддержка|💬 Support", "reply"),
        }
        if mode == "ref_leaders":
            return self._ref_leaders()
        if mode == "person":
            return self._user_card(*a)
        if mode == "invitees":
            return self._invitees(*a)
        if mode == "versions":
            return self.say(
                "Версия интерфейса\n\nМожно вернуть меню и тарифы v19. Платежи, подарки и данные останутся в новой системе.|Interface version\n\nRestore v19 navigation and pricing screens while keeping payments and gifts safe.",
                [
                    ("Вернуть v20|Restore v20", ["admin", "switch", 20])
                    if self.classic
                    else (
                        "Откатить интерфейс до v19|Restore v19 interface",
                        ["admin", "switch", 19],
                    )
                ],
                heading=True,
            )
        if mode == "switch" and a[0] in (19, 20):
            self.q("update interface_version set version=%s", a[0])
            self.q("insert into audit values(%s,%s,'interface',%s)", self.u, now(), enc(a[0]))
            self.classic = a[0] == 19
            return self.manage()
        if mode == "labels":
            labels = [
                "🔗 Подключить|🔗 Connect",
                "▶️ Демонстрация работы бота|▶️ See how it works",
                "🎁 Подарки|🎁 Gifts",
                "Промокод|Discount code",
                "Пригласить друга|Invite friend",
                "Подарить GOLD|Buy a gift",
                "Открыть настройки ↗|Open settings ↗",
                "Проверить подключение|Check connection",
                "Не вижу этот пункт|Can't find it",
                "Получить GOLD|Claim GOLD",
                "Поделиться|Share",
                "Поделиться →|Share →",
                "Проверить связь|Check connection",
                "Настройки Telegram ↗|Telegram settings ↗",
                "Попробовать снова|Try again",
                "✏️ Пример правки|✏️ Example edit",
                "🗑 Пример удаления|🗑 Example deletion",
                "Сегодня|Today",
                "Неделя|Week",
                "30 дней|30 days",
                "👑 Открыть GOLD|👑 View GOLD",
                "Показать →|Show →",
                *(MENU[k] for k in ("premium", "stats", "history", "support")),
            ]
            lang = "ru" if self.ru else "en"
            self.back = ["admin", "design"]
            page = a[0] if a else 0
            keys = [(k, ["admin", "label", lang, k]) for k in labels[page : page + 6]]
            if page:
                keys.append(("←", ["admin", "labels", page - 6]))
            if page + 6 < len(labels):
                keys.append(("→", ["admin", "labels", page + 6]))
            return self.say("Кнопки · Русский|Buttons · English", keys, heading=True)
        if mode == "label":
            return self.ask(
                "wizard_label",
                "Новое название или дефис для сброса|New label or a dash to reset",
                *a,
            )
        if mode == "label_save":
            if a[2] == "-":
                self.q("delete from custom_labels where lang=%s and original=%s", *a[:2])
            else:
                self.q(
                    "insert into custom_labels values(%s,%s,%s) on conflict(lang,original) do update set replacement=excluded.replacement",
                    *a,
                )
            return self.manage("labels")
        if mode == "activate_discount":
            if not self.val(
                "insert into discounts values(%s,%s,%s,%s) on conflict do nothing returning code",
                *a[:3],
                now() + a[3] * D,
            ):
                return self.say("Код уже существует|Code already exists")
            return self.say("Промокод создан ✓|Discount created ✓")
        if mode == "discount":
            return self.ask(
                "wizard_code", "Название промокода латиницей|Discount code in Latin characters"
            )
        if mode == "bonus":
            return self.ask("wizard_days", "Сколько дней начислять?|How many bonus days?", *a)
        if mode == "form" and a[0] == "referral":
            self.back = ["admin", "section", "people"]
            current = self.one("select * from referral where id=1")
            return self.say(
                self.tr("👥 Реферальная программа\n\nСейчас: |👥 Referral program\n\nCurrent: ")
                + self.referral_terms(current),
                [
                    ("🏆 Рейтинг|🏆 Leaderboard", ["admin", "ref_leaders"]),
                    (
                        "🎁 Комбинированный режим|🎁 Combined mode",
                        ["admin", "preview", "referral", COMBINED],
                    ),
                    ("Первая оплата|First payment", ["admin", "bonus", "pay"]),
                    ("Подключение|Connection", ["admin", "bonus", "connect"]),
                    ("Выключить|Disable", ["admin", "preview", "referral", "0/0/pay"]),
                ],
                raw=True,
                heading=True,
            )
        if mode == "form" and a[0] == "card":
            return self.ask(
                "wizard_search", "Введите @username или Telegram ID|Enter @username or Telegram ID"
            )
        if mode == "form" and a[0] == "broadcast":
            return self.ask(
                "wizard_broadcast",
                "Текст рассылки для подписавшихся на рекламу|Enter a message for users who opted in to ads",
            )
        if mode == "form" and a[0] in STEPS:
            return self.manage("step", a[0], [])
        if mode == "step":
            kind, values = a
            if kind == "access" and len(values) == 2 and values[1] in ("revoke", "unblock"):
                values = values + ["0"]
            if len(values) == len(STEPS[kind]):
                return self.manage("preview", kind, "/".join(values))
            question = STEPS[kind][len(values)]
            choices = CHOICES.get((kind, len(values)))
            if choices:
                return self.say(
                    question,
                    [(label, ["admin", "step", kind, values + [v]]) for label, v in choices],
                    heading=True,
                )
            return self.ask("wizard_fields", question, kind, values)
        if mode == "diagnostic":
            self.refresh_wallet()
            from core import WALLET_MARKER, wallet_status

            state = wallet_status()
            last = self.val("select max(t) from payments")
            review = self.val("select count(*) from prime_review")
            error = self.val(
                "select max(t) from health where k in ('prime_error','wallet_error','prime_listener_error','invoice_error')"
            )
            listener = self.val(
                "select coalesce(max(t) filter(where k='prime_listener_error'),0)>coalesce(max(t) filter(where k='prime_listener'),0) from health"
            )
            status = {
                "ok": "PRIME · OK",
                "service": "Служба недоступна или не удалось проверить PID",
                "socket": "PRIME · нет связи",
                "conflict": "Конфликт · чужой процесс на сокете PRIME",
                "peer": "PRIME · не найден системный пользователь",
            }[state]
            mode_label = (
                ("Внешний кошелёк · " + ("не подтверждён" if state == "service" else "активен"))
                if WALLET_MARKER.exists()
                else "Нет маркера внешнего кошелька"
            )
            summary = f"{mode_label}\n{status}\nПоследняя оплата · {date(last)}\nНа сверке в Spy · {review}\nПоследняя ошибка · {date(error)}"
            if self.val("select 1 from health where k='prime_peer_error' and t>%s", now() - 3600):
                summary += "\nКонфликт · отправитель PRIME отклонён"
            if listener:
                summary += "\nКонфликт или ошибка сокета Spy"
            paid = self.val(
                "select count(*) from payments where t>%s and refund is null", now() - D
            )
            waiting = self.val(
                "select count(*) from orders where status='checked' and expires>%s", now()
            )
            return self.say(
                summary
                + self.tr("\nОплат за сутки · |\nPayments today · ")
                + str(paid)
                + self.tr("\nОжидают подтверждения · |\nAwaiting confirmation · ")
                + str(waiting),
                heading=True,
                raw=True,
            )
        if mode == "design":
            return self.say(
                "Оформление\n\nВыберите, что хотите изменить.|Design\n\nChoose what to change.",
                [
                    ("🎬 Видео /start|🎬 Start video", ["admin", "video"]),
                    ("✏️ Тексты|✏️ Texts", ["admin", "texts"]),
                    ("👑 Подписка GOLD|👑 GOLD page", ["premium"]),
                    ("Эмодзи GOLD|GOLD emoji", ["admin", "icons"]),
                    ("Кнопки|Buttons", ["admin", "labels"]),
                ],
                grid=[2, 2],
                heading=True,
            )
        if mode in ("video", "texts", "icons", "enable_icons", "disable_icons"):
            self.back = ["admin", "design"]
        if mode == "reports":
            return self.staff_view(mode)
        if mode == "icons":
            active = self.val("select enabled and animated from gold_icons")
            return self.say(
                "Эмодзи GOLD\n\nНа кнопках используются золотые иконки.|GOLD emoji\n\nGold icons are enabled."
                if active
                else "Эмодзи GOLD\n\nБот создаст набор из восьми иконок в вашем аккаунте. Если Telegram не разрешит их на кнопках, останутся обычные эмодзи.|GOLD emoji\n\nCreate eight icons in your account. Standard emoji remain if Telegram restricts custom icons.",
                [
                    ("Отключить|Disable", ["admin", "disable_icons"])
                    if active
                    else ("Включить|Enable", ["admin", "enable_icons"])
                ],
                heading=True,
            )
        if mode == "disable_icons":
            self.q("update gold_icons set enabled=false")
            return self.manage("icons")
        if mode == "enable_icons":
            import json
            import secrets

            import httpx

            from core import APIError
            from media_data import MARKS

            self.q("select pg_advisory_xact_lock(181818)")
            pack = self.val("select pack from gold_icons where animated")
            try:
                if not pack:
                    pack = "Gold_" + secrets.token_hex(4) + "_by_" + self.name
                    self.send(
                        "createNewStickerSet",
                        user_id=self.u,
                        name=pack,
                        title="Toplyte GOLD",
                        sticker_type="custom_emoji",
                        stickers=json.dumps(
                            [
                                dict(sticker=f"attach://s{i}", format="video", emoji_list=[emoji])
                                for i, emoji in enumerate(MARKS)
                            ]
                        ),
                        files={
                            f"s{i}": (f"icon{i}.webm", png, "video/webm")
                            for i, png in enumerate(MARKS.values())
                        },
                    )
                    self.q(
                        "insert into gold_icons(pack,animated) values (%s,true) on conflict(singleton) do update set pack=excluded.pack,animated=true,enabled=false,ids=null",
                        pack,
                    )
                stickers = self.send("getStickerSet", name=pack)["stickers"]
                if len(stickers) != len(MARKS) or not all(
                    str(x.get("custom_emoji_id", "")).isdigit() for x in stickers
                ):
                    raise ValueError
                ids = dict(zip(MARKS, [x["custom_emoji_id"] for x in stickers], strict=True))
                self.q("update gold_icons set ids=%s::jsonb,enabled=true", json.dumps(ids))
            except (APIError, httpx.HTTPError, ValueError):
                return self.say(
                    "Telegram не подключил набор. Проверьте Premium у владельца бота.|Could not enable the pack. Check the bot owner's Premium status."
                )
            return self.say(
                "Эмодзи GOLD включены|GOLD emoji enabled",
                [("👑 Посмотреть набор|👑 View pack", "https://t.me/addemoji/" + pack)],
                heading=True,
            )
        if mode == "gift":
            return self.ask(
                "gold_user",
                "🎁 Подарить GOLD\n\nПерешлите сообщение пользователя или пришлите @username либо Telegram ID. Узнать ID можно командой /id в этом боте.|🎁 Gift GOLD\n\nForward a message or send their @username or Telegram ID. They can get it with /id.",
            )
        if mode in ("gift_choose", "gift_confirm", "gift_apply"):
            u = a[0]
            if mode == "gift_apply":
                self.lock(u)
            target = self.user(u)
            if not target or target["blocked"] or self.permanent(u):
                return self.say(
                    "Нужен обычный пользователь, запустивший бота. Если пересылка скрыта, попросите ID через /id.|Choose an active non-admin user. For hidden forwards, ask for their /id.",
                    [("Повторить|Try again", ["admin", "gift"])],
                )
            durations = {
                7: "Неделя|Week",
                30: "Месяц|Month",
                90: "90 дней|90 days",
                365: "Год|Year",
            }
            if mode == "gift_choose":
                return self.say(
                    self.tr("🎁 Подарить GOLD\n\nПолучатель · |🎁 Gift GOLD\n\nRecipient · ")
                    + str(u),
                    [(label, ["admin", "gift_confirm", u, d]) for d, label in durations.items()],
                    raw=True,
                    heading=True,
                    grid=[2, 2],
                )
            d = a[1]
            if d not in durations:
                raise ValueError
            if mode == "gift_confirm":
                self.back = ["admin", "gift_choose", u]
                return self.say(
                    self.tr("Подтвердите подарок\n\nПолучатель · |Confirm gift\n\nRecipient · ")
                    + str(u)
                    + "\nGOLD · "
                    + self.tr(durations[d])
                    + self.tr("\nДоступ до |\nAccess until ")
                    + self.pretty(date(max(now(), self.end(u)) + d * D)),
                    [
                        (
                            "🎁 Выдать бесплатно|🎁 Grant for free",
                            ["admin", "gift_apply", u, d, token()],
                        )
                    ],
                    heading=True,
                    raw=True,
                )
            if self.grant(u, "gift:" + a[2], d):
                self.q("insert into audit values(%s,%s,'grant',%s)", self.u, now(), enc([u, d]))
                self.job(u, ["gifted", d])
            return self.say(
                self.tr("GOLD выдан ✓\n\nДоступ до |GOLD granted ✓\n\nAccess until ")
                + self.pretty(date(self.end(u))),
                heading=True,
                raw=True,
            )
        if mode == "texts":
            if not a:
                return self.say(
                    "Какой язык редактируем?|Choose language",
                    [("Русский", ["admin", "texts", "ru"]), ("English", ["admin", "texts", "en"])],
                    grid=[2],
                    heading=True,
                )
            lang = a[0]
            self.back = ["admin", "texts"]
            return self.say(
                self.tr("Тексты · |Texts · ") + lang.upper(),
                [(v, ["admin", "edit_copy", lang, k]) for k, v in COPY_SLOTS.items()]
                + [("🖼 Обложка GOLD|🖼 GOLD cover", ["admin", "prime_image", lang])],
                grid=[2, 2, 2],
                raw=True,
                heading=True,
            )
        if mode in ("edit_copy", "preview_copy", "save_copy", "reset_copy", "confirm_reset"):
            lang, slot, *rest = a
            if lang not in ("ru", "en") or slot not in COPY_SLOTS:
                return self.show("stale")
            self.back = ["admin", "texts", lang]
            label = self.tr(COPY_SLOTS[slot]) + " · " + lang.upper()
            if mode == "confirm_reset":
                return self.say(
                    self.tr("Вернуть исходный текст? |Restore original? ") + label,
                    [("Вернуть|Restore", ["admin", "reset_copy", lang, slot])],
                    raw=True,
                    heading=True,
                )
            if mode == "reset_copy":
                self.q("delete from public_copy where lang=%s and slot=%s", lang, slot)
                return self.say("Исходный текст восстановлен ✓|Original restored ✓")
            if mode == "save_copy":
                self.q(
                    "insert into public_copy values(%s,%s,%s) on conflict(lang,slot) do update set body=excluded.body",
                    lang,
                    slot,
                    rest[0],
                )
                return self.say("Текст опубликован ✓|Text published ✓")
            if mode == "preview_copy":
                from core import APIError

                try:
                    draft = formatted_copy(rest[0])
                    token_id = token()
                    self.q(
                        "update users set state=%s where u=%s",
                        enc([now() + 900, "pending_publish", token_id]),
                        self.u,
                    )
                    return self.say(
                        draft,
                        [
                            (
                                "Опубликовать|Publish",
                                ["admin", "save_copy", lang, slot, draft, token_id],
                            ),
                            ("Изменить|Edit", ["admin", "edit_copy", lang, slot]),
                        ],
                        rich=True,
                        raw=True,
                    )
                except (ValueError, APIError) as err:
                    if isinstance(err, APIError) and err.args[0] != 400:
                        raise
                    label += self.tr(
                        "\nСократите текст или упростите оформление.|\nShorten the text or simplify formatting."
                    )
            self.q(
                "update users set state=%s where u=%s",
                enc([now() + 900, "edit_copy", lang, slot]),
                self.u,
            )
            current = self.val("select body from public_copy where lang=%s and slot=%s", lang, slot)
            prompt = label + self.tr(
                "\n\nПришлите новый текст одним сообщением до 700 символов. Можно использовать оформление Telegram. Далее — предпросмотр.\n\n/cancel|\n\nSend up to 700 characters with Telegram formatting to preview.\n\n/cancel"
            )
            return self.say(
                prompt + ("\n\n" + current if current else ""),
                [("Вернуть исходный|Restore original", ["admin", "confirm_reset", lang, slot])]
                if current
                else [],
                rich=True,
                raw=True,
            )

        if mode in ("prime_image", "prime_upload", "prime_save", "prime_restore", "prime_clear"):
            from core import APIError, attachment, timer

            lang = a[0]
            if lang not in ("ru", "en"):
                return self.show("stale")
            self.back = ["admin", "texts", lang]
            if mode == "prime_restore":
                return self.say(
                    "Вернуть стандартную обложку?|Restore default cover?",
                    [("Вернуть|Restore", ["admin", "prime_clear", lang])],
                )
            if mode == "prime_clear":
                self.q("delete from prime_image where lang=%s", lang)
                return self.say("Обложка восстановлена ✓ /premium|Cover restored ✓ /premium")
            if mode == "prime_save":
                self.q(
                    "insert into prime_image values(%s,%s) on conflict(lang) do update set fid=excluded.fid",
                    lang,
                    enc(a[1]),
                )
                return self.say("Обложка обновлена ✓ /premium|Cover updated ✓ /premium")
            if mode == "prime_upload":
                media = None if timer(a[1]) else attachment(a[1])
                if media and media[0] == "photo" and not a[1].get("media_group_id"):
                    try:
                        self.q(
                            "update users set state=%s where u=%s",
                            enc([now() + 900, "pending_publish", token_id := token()]),
                            self.u,
                        )
                        return self.say(
                            self.tr("Обложка GOLD · |GOLD cover · ") + lang.upper(),
                            [
                                (
                                    "Опубликовать|Publish",
                                    ["admin", "prime_save", lang, media[1], token_id],
                                ),
                                ("Заменить|Replace", ["admin", "prime_image", lang]),
                            ],
                            cover=(enc(media[1]),),
                            heading=True,
                            raw=True,
                        )
                    except APIError as err:
                        if err.args[0] != 400:
                            raise
            self.q(
                "update users set state=%s where u=%s",
                enc([now() + 900, "prime_image", lang]),
                self.u,
            )
            return self.say(
                "Отправьте одно фото для /premium без подписи. Затем проверьте обложку и нажмите «Опубликовать». /cancel|Send one photo for /premium without a caption. Preview it and tap Publish. /cancel",
                [("Вернуть стандартную|Restore default", ["admin", "prime_restore", lang])]
                if self.val("select 1 from prime_image where lang=%s", lang)
                else [],
                heading=True,
            )
        if mode == "video":
            self.q(
                "update users set state=%s where u=%s", enc([now() + 900, "start_video"]), self.u
            )
            keys = []
            if self.val("select 1 from start_video"):
                keys.append(("Вернуть фото|Restore photo", ["admin", "video_restore"]))
            return self.say(
                "Видео для /start\n\nОтправьте сюда ролик как видео. Перед публикацией я покажу его вам.|Start video\n\nSend a video here to preview it before publishing.",
                keys,
                heading=True,
            )
        if mode == "video_restore":
            self.q("delete from start_video")
            return self.say("Фото возвращено ✓|Photo restored ✓")
        if mode == "video_receive":
            from core import APIError, attachment, timer

            until, m = a
            if until < now():
                return self.show("stale")
            media = None if timer(m) else attachment(m)
            anim = m.get("animation")
            if (
                anim
                and anim.get("file_id")
                and not any(
                    m.get(x)
                    for x in ("has_protected_content", "is_view_once", "ttl_seconds", "paid_media")
                )
            ):
                media = ("animation", anim["file_id"])
            if media and media[0] in ("video", "animation"):
                key = token()
                self.q(
                    "update users set state=%s where u=%s",
                    enc([until, "video_preview", key]),
                    self.u,
                )
                self.q(
                    "insert into buttons values(%s,%s,%s,%s)",
                    key,
                    self.u,
                    enc(["admin", "video_save", until, key, *media]),
                    until,
                )
                try:
                    return self.send_intro(
                        *media,
                        self.tr(
                            "Показать это видео всем при /start?\nОтмена — /cancel|Show this video to everyone on /start?\nCancel with /cancel"
                        ),
                        {
                            "inline_keyboard": [
                                [
                                    {
                                        "text": self.tr("Опубликовать|Publish"),
                                        "style": "success",
                                        "callback_data": key,
                                    }
                                ]
                            ]
                        },
                    )
                except APIError as e:
                    if e.args[0] != 400:
                        raise
            self.q("update users set state=%s where u=%s", enc([until, "start_video"]), self.u)
            return self.say(
                "Отправьте обычное видео из галереи. Отмена — /cancel|Send a regular video from your gallery. Cancel with /cancel"
            )
        if mode == "video_save":
            until, key, kind, fid = a
            if until < now():
                return self.show("stale")
            self.q(
                "insert into start_video(media) values(%s) on conflict(singleton) do update set media=excluded.media",
                enc([kind, fid]),
            )
            return self.say(
                "Видео опубликовано ✓\nПроверить — /start|Video published ✓\nPreview with /start",
                heading=True,
            )
        if not mode:
            n = self.val("select count(*) from users")
            connected = self.val("select count(*) from links where active")
            tickets = self.val("select count(*) from tickets where not closed")
            title = self.tr("Toplyte · Управление|Toplyte · Dashboard")
            title += self.tr(
                f"\n\nПодключено: {connected} из {n} · Обращений: {tickets}"
                f"|\n\nConnected: {connected} of {n} · Tickets: {tickets}"
            )
            if self.pay_send is None:
                title += self.tr("\n🔴 GOLD · нет связи с кошельком|\n🔴 GOLD · wallet offline")
            elif not self.val("select 1 from plans where active and days in (7,30,365) limit 1"):
                title += self.tr("\n🟠 GOLD · нет активных тарифов|\n🟠 GOLD · no active plans")
            else:
                title += self.tr("\n🟢 GOLD · кошелёк подключён|\n🟢 GOLD · wallet connected")
            title += "\n\n" + monitoring.dashboard(self)
            return self.admin_keyboard(title, "owner")
        if mode in ("plan_show", "plan_price", "plan_preview", "plan_apply"):
            self.back = ["admin", "section", "sales"]
            plan = self.one("select * from plans where id=%s for update", a[0])
            if not plan:
                return self.show("stale")
            title = plan["ru" if self.ru else "en"] + f" · {plan['stars']} ⭐"
            snapshot = [plan[k] for k in ("id", "stars", "active", "days", "ru", "en")]
            if mode == "plan_show":
                keys = [("Изменить цену|Change price", ["admin", "plan_price", a[0]])]
                if plan["active"] or self.pay_send:
                    keys.append(
                        (
                            "Скрыть|Hide" if plan["active"] else "Опубликовать|Publish",
                            ["admin", "plan_preview", *snapshot, None],
                        )
                    )
                return self.say(title, keys, raw=True, heading=True)
            self.back = ["admin", "plan_show", a[0]]
            if mode == "plan_price":
                return self.ask(
                    "gold_price",
                    "Введите новую цену в Stars|Enter the new price in Stars",
                    *snapshot,
                )
            if snapshot != list(a[:-1]):
                return self.show("stale")
            price = a[-1]
            if price is None:
                active = not plan["active"]
                if active and not self.pay_send:
                    return self.show("stale")
                prompt = self.tr(
                    "Опубликовать тариф?|Publish plan?" if active else "Скрыть тариф?|Hide plan?"
                )
            else:
                if not str(price).isdecimal() or not 1 <= int(price) <= 10000:
                    raise ValueError
                active = plan["active"]
                prompt = self.tr("Новая цена · |New price · ") + str(int(price)) + " ⭐"
            if mode == "plan_preview":
                return self.say(
                    title + "\n\n" + prompt,
                    [("Подтвердить|Confirm", ["admin", "plan_apply", *snapshot, price])],
                    raw=True,
                    heading=True,
                )
            self.q(
                "update plans set stars=%s,active=%s where id=%s",
                int(price or plan["stars"]),
                active,
                a[0],
            )
            self.q("insert into audit values(%s,%s,'gold_plan',%s)", self.u, now(), enc(list(a)))
            return self.manage("section", "sales")
        if mode == "section":
            key = a[0]
            label, forms = sections[key]
            title = self.tr(label) + "\n"
            keys = [(FORMS[k][0], ["admin", "form", k]) for k in forms.split()]
            if key == "sales":
                plans = list(self.q("select * from plans order by days,id"))
                title += self.tr(
                    "Выберите тариф GOLD|Choose a GOLD plan"
                    if self.pay_send
                    else "Кошелёк недоступен|Wallet offline"
                )
                keys = [
                    (
                        (self.tr("Скрыт · |Hidden · ") if not plan["active"] else "")
                        + plan["ru" if self.ru else "en"]
                        + f" · {plan['stars']} ⭐",
                        ["admin", "plan_show", plan["id"]],
                    )
                    for plan in plans
                ]
                keys.append(("Добавить тариф|Add plan", ["admin", "form", "plan"]))
                return self.say(title, keys, raw=True, heading=True)
            if key == "people":
                keys[0] = ("🔎 Найти|🔎 Search", ["admin", "form", "card"])
                if not self.classic:
                    keys.insert(0, ("Скидки GOLD|Discounts", ["admin", "discount"]))
                return self.user_directory(a[1] if len(a) > 1 else 0, keys)
            if key == "ads":
                keys.insert(0, ("📣 Рассылки|📣 Campaigns", ["admin", "scheduled"]))
                title += "https://t.me/" + self.name + "?start=src_toplyte"
            if key == "support":
                keys.insert(0, ("Обращения|Tickets", ["admin", "tickets"]))
            return self.say(title, keys, raw=True, heading=True, grid=[2, 2])
        if mode == "form":
            self.back = [
                "admin",
                "section",
                next(k for k, v in sections.items() if a[0] in v[1].split()),
            ]
        if mode == "report":
            return self.report(*a)
        if mode == "health":
            lines = [
                self.tr("Система|System"),
                self.tr("База данных доступна ✓|Database connected ✓"),
                monitoring.dashboard(self, detailed=True),
                self.tr("Процессор · |CPU · ") + f"{psutil.cpu_percent()}%",
                self.tr("Память · |Memory · ") + f"{psutil.virtual_memory().percent}%",
                self.tr("Свободно на диске · |Free space · ")
                + f"{shutil.disk_usage('/').free / 2**30:.1f}"
                + self.tr(" ГиБ| GiB"),
                self.tr("В очереди · |Queued · ") + str(self.val("select count(*) from jobs")),
            ]
            for r in self.q("select * from health order by (k='update_error') desc"):
                if r["k"] in ("incident_wallet", "incident_inventory"):
                    lines.append(monitoring.incident_label(r, self.tr))
                    continue
                if r["k"] == "update_error" and r.get("detail"):
                    lines.append(
                        self.tr("Последняя ошибка обновления · |Last update error · ") + r["detail"]
                    )
                lines.append(r["k"] + " · " + self.pretty(date(r["t"])))
            for r in self.q("select * from batches order by id desc limit 25"):
                lines.append(
                    self.tr("Рассылка №|Campaign #")
                    + f"{r['id']} · {r['status']} · ✓ {r['sent']}  × {r['failed']}"
                )
            return self.say(
                "\n".join(lines),
                [
                    ("Архив Google Drive|Drive archive", ["gdrive"]),
                    ("Обновить статус|Refresh status", ["admin", "health"]),
                    ("Проверить оплату|Check payments", ["admin", "diagnostic"]),
                    ("Версии|Versions", ["admin", "versions"]),
                ],
                raw=True,
                heading=True,
            )
        if mode in ("tickets", "ticket", "answer_ticket"):
            return self.staff_view(mode, *a)
        k = a[0]
        if mode == "form":
            hints = {
                "plan": "Название / English / дни / Stars\nНапример, Месяц / Month / 30 / 169",
                "referral": "дни / лимит / connect или pay",
                "toggle": "ID / 1 вкл. или 0 выкл.",
                "promo": "код / дни / остаток (0 выключает) / ГГГГ-ММ-ДД",
                "access": "ID / block, unblock, grant или revoke / дни / причина",
                "campaign": "код / RU / EN / ГГГГ-ММ-ДД / часы / 1 или 0",
                "broadcast": "ru, en или all / active, expired или all / текст",
                "reply": "ID / ответ",
            }
            return self.ask(
                "admin:" + k,
                FORMS[k][0],
                example=hints.get(k, FORMS[k][1]) if self.ru else FORMS[k][1],
            )
        s = a[1]
        fields = [
            v.strip() for v in s.split("/", 2 if k == "broadcast" else 1 if k == "reply" else -1)
        ]
        if mode == "preview":
            if k == "plan" and len(fields) == 4:
                s = "0/" + s
            if k == "card":
                return self._user_card(int(s))
            view = s
            if k == "referral":
                self.back = ["admin", "form", "referral"]
                d, cap, event = fields
                view = self.referral_terms(dict(days=int(d), cap=int(cap), trigger_name=event))
                if event == "combined":
                    view += self.tr(
                        "\n\nТолько будущие первые подключения и первые оплаты. Старые бонусы сохранятся.|\n\nOnly future first connections and first payments qualify. Existing rewards are kept."
                    )
            if k in STEPS and len(fields) == len(STEPS[k]):
                view = "\n".join(
                    self.tr(label) + " · " + val
                    for label, val in zip(STEPS[k], fields, strict=True)
                )
            if k == "broadcast":
                view = fields[-1]
            return self.say(
                self.tr(FORMS[k][0]) + "\n\n" + view,
                [("Подтвердить|Confirm", ["admin", "commit", k, s])]
                + ([("Тест себе|Test on me", ["admin", "test", k, s])] if k == "broadcast" else []),
                raw=True,
            )
        if mode == "test":
            return self.say(fields[-1], raw=True)
        if mode != "commit":
            return
        self.q(
            "insert into audit values(%s,%s,%s,%s)",
            self.u,
            now(),
            k,
            enc(fields if k in ("access", "referral") else fields[0]),
        )

        def positive(x):
            if not 0 < int(x) <= 1000000:
                raise ValueError
            return int(x)

        def stamp(x):
            from archive import period

            return period(x + " " + x)[0]

        def code(x):
            if not re.fullmatch("[a-zA-Z0-9_-]{1,40}", x):
                raise ValueError
            return x

        if k == "plan":
            i, ru, en, d, x = fields
            if int(d) not in (7, 30, 365) or int(x) > 10000:
                raise ValueError
            if not all(0 < len(v) <= 32 and "|" not in v for v in (ru, en)):
                raise ValueError
            if int(i):
                n = self.q(
                    "update plans set ru=%s,en=%s,days=%s,stars=%s,active=false where id=%s",
                    ru,
                    en,
                    positive(d),
                    positive(x),
                    int(i),
                ).rowcount
            else:
                n = self.q(
                    "insert into plans(ru,en,days,stars) values(%s,%s,%s,%s)",
                    ru,
                    en,
                    positive(d),
                    positive(x),
                ).rowcount
            if not n:
                raise ValueError
        elif k == "toggle":
            i, v = fields
            if (
                v not in ("1", "0")
                or not self.q("update plans set active=%s where id=%s", v == "1", int(i)).rowcount
            ):
                raise ValueError
        elif k == "referral":
            d, cap, event = fields
            if s != COMBINED and (event not in ("connect", "pay") or min(int(d), int(cap)) < 0):
                raise ValueError
            self.q(
                "update referral set days=%s,cap=%s,trigger_name=%s where id=1",
                int(d),
                int(cap),
                event,
            )
            return self.manage("form", "referral")
        elif k == "access":
            u, op, d, reason = fields
            u = int(u)
            if not reason or not self.user(u) or self.permanent(u):
                raise ValueError
            self.lock(u)
            if op in ("block", "unblock"):
                self.q("update users set blocked=%s where u=%s", op == "block", u)
                self.q("delete from restrictions where u=%s", u)
                if op == "block":
                    self.q("insert into restrictions values(%s,%s)", u, now() + positive(d) * D)
            elif op == "grant":
                self.grant(u, "manual" + token(), positive(d))
            elif op == "revoke":
                self.q(
                    "update grants set revoked=%s where u=%s and (id like 'manual%%' or id like 'gift:%%') and revoked is null",
                    now(),
                    u,
                )
            else:
                raise ValueError
        elif k == "promo":
            c, d, limit, t = fields
            self.q(
                "insert into promos values(%s,%s,%s,%s) on conflict(code) do update set days=excluded.days,remaining=excluded.remaining,expires=excluded.expires",
                code(c),
                positive(d),
                0 if limit == "0" else positive(limit),
                stamp(t),
            )
        elif k == "reply":
            i, body = fields
            u = self.val(
                "update tickets set closed=true where id=%s and not closed returning u", int(i)
            )
            if not u:
                raise ValueError
            self.job(u, ["answer", body])
        elif k == "campaign":
            c, ru, en, t, h, v = fields
            self.q(
                "insert into campaigns values(%s,%s,%s,%s,%s,%s) on conflict(code) do update set ru=excluded.ru,en=excluded.en,due=excluded.due,freq=excluded.freq,active=excluded.active",
                code(c),
                ru,
                en,
                stamp(t),
                positive(h) * 3600,
                v == "1",
            )
            return self.say("https://t.me/" + self.name + "?start=src_" + c)
        elif k == "broadcast":
            lang, status, body = fields
            if lang not in ("ru", "en", "all") or status not in ("active", "expired", "all"):
                raise ValueError
            b = token()
            self.q("insert into batches(id,status) values(%s,'run')", b)
            ends = self.subscription_summary() if status != "all" else {}
            for r in self.q("select u,lang from users where ads and not blocked and not muted"):
                if lang in ("all", r["lang"]) and status in (
                    "all",
                    "active" if ends.get(r["u"], 0) > now() else "expired",
                ):
                    self.job(r["u"], ["ad", body], b=b)
            return self.say("✓ " + b)
        elif k == "batch":
            b, v = fields
            if (
                v not in ("pause", "run", "cancel")
                or not self.q(
                    "update batches set status=%s where id=%s and status!='cancel'", v, b
                ).rowcount
            ):
                raise ValueError
            if v == "cancel":
                self.q("delete from jobs where batch=%s", b)
        return self.manage()
