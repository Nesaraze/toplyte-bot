import json
import os
import re
from pathlib import Path
from urllib.parse import quote

from archive import Archive, period
from core import POL, D, date, dec, enc, now, token

PUBLIC = (
    "start",
    "profile",
    "premium",
    "history",
    "stats",
    "support",
    "languages",
    "revoke",
    "delete_data",
    "privacy",
)
HIDDEN = {
    "gdrive",
    "keywords",
    "storage",
    "backup",
    "kw_add",
    "kw_del",
    "search",
    "export",
    "export_chat",
    "export_send",
    "range",
    "queue",
    "file",
    "promo",
    "purchases",
    "ads",
    "help",
    "meta",
}
MENU = dict(
    start="Главная|Home",
    profile="Личный кабинет|Profile",
    id="Мой ID|My ID",
    premium="Подписка GOLD|GOLD membership",
    languages="Сменить язык|Change language",
    stats="Статистика|Statistics",
    history="История|History",
    search="Найти|Search",
    export="Экспорт|Export",
    ref="Пригласить|Invite",
    delete_media="Удалить все медиа|Delete all media",
    settings="Настройки|Settings",
    help="Помощь|Help",
    support="Поддержка|Support",
    paysupport="Помощь по оплате|Payment support",
    terms="Условия|Terms",
    privacy="Конфиденциальность|Privacy",
    revoke="Удалить мои копии|Remove my copies",
    retention="После окончания доступа|After expiry",
    delete_data="Удалить данные|Delete data",
    gdrive="Google Диск|Google Drive",
    keywords="Слова|Keywords",
    storage="Хранилище|Storage",
    backup="Бэкап|Backup",
    cancel="Отмена|Cancel",
)
NOTICE = """Текст личных диалогов сохраняется автоматически без согласия участников. Подписи и зашифрованные ссылки на обычные медиа сохраняются автоматически. Архив для владельца связи включает обе стороны, имена, ID, даты, все полученные версии, в том числе после удаления в Telegram. Уведомления об изменениях архивируемых сообщений не отправляются. До 30 суток от оригинала. После окончания доступа новые тексты хранятся до 7 суток при настройке владельца. Админ-панель не видит переписку. Сервер расшифровывает её для выдачи владельцу. Абсолютной защиты нет. Удаление — /delete_data. Медиа с таймером самоуничтожения скачивается сразу и хранится зашифрованной копией до конца срока архива, отключить — /settings. Резервные копии до 7 дней. Отправленные файлы остаются отдельно. Для платежей и защиты от повторного пробного периода остаются ID и учёт операций.|Private chat text is archived automatically without participant consent. Captions and encrypted references to regular media are saved automatically. The connection owner can see both sides, names, IDs, dates, and all received versions, including after Telegram deletion. Edit and deletion notifications for archived messages are not sent. Up to 30 days from the original. After access ends, new text is kept for up to 7 days according to the owner's setting. Admin UI cannot read chats. The server decrypts them for the owner. Security cannot be absolute. Erase via /delete_data. View-once media is downloaded at once and kept as an encrypted copy until the archive retention ends; disable in /settings. Backups up to 7 days. Sent files remain separate. IDs and transaction records remain for accounting and trial abuse prevention."""
TERMS = "Архив сохраняется без согласия участников. Уведомления об изменениях архивируемых сообщений не отправляются. Пробный доступ предоставляется один раз при первом подключении, если он включён. Месячный GOLD продлевается каждые 30 дней при подтверждении в Telegram. Отмена в разделе «Мои звёзды». Пропущенные события восстановить нельзя. Споры и возвраты через /paysupport.|Archives are saved without participant consent. Edit and deletion notifications for archived messages are not sent. If enabled, a trial is granted once at first connection. Monthly GOLD renews every 30 days when confirmed. Cancel in My Stars. Missed events cannot be recovered. Disputes and refunds via /paysupport."


def gold_image():
    from media_data import GOLD

    return GOLD


class UI(Archive):
    def context(self, u):
        self.classic = self.val("select version from interface_version") == 19
        self.u = u
        self.ru = self.user(u).get("lang") == "ru"
        self.admin = self.permanent(u)
        self.role = "owner" if self.admin else self.val("select role from team where u=%s", u)
        self.edit_id = None
        self.photo = False
        self.back = ["home"]

    def tr(self, s):
        return s.split("|")[0 if self.ru else -1]

    def styled_send(self, method, **opts):
        import copy

        from core import APIError

        markup = opts.get("reply_markup")
        original = opts.copy()
        if markup:
            kb = json.loads(markup) if isinstance(markup, str) else copy.deepcopy(markup)
            rows = kb.get("inline_keyboard", [])
            ids = self.val("select ids from gold_icons where enabled") if rows else {}
            if ids:
                for row in rows:
                    for b in row:
                        icon, _, label = b["text"].partition(" ")
                        if icon in ids and label:
                            b.update(text=label, icon_custom_emoji_id=ids[icon])
                opts["reply_markup"] = json.dumps(kb) if isinstance(markup, str) else kb
        try:
            return self.send(method, **opts)
        except APIError as err:
            if err.args[0] != 400:
                raise
            for key in ("caption", "text"):
                if original.get("parse_mode") == "HTML" and key in original:
                    original[key] = re.sub(
                        r'<tg-emoji emoji-id="[0-9]+">|</tg-emoji>|<a href="tg://user\?id=[0-9]+">|</a>',
                        "",
                        original[key],
                    )
            if original == opts:
                raise
            return self.send(method, **original)

    def send_intro(self, kind, fid, caption, markup):
        method = {"video": "sendVideo", "animation": "sendAnimation"}[kind]
        return self.styled_send(
            method,
            chat_id=self.u,
            caption=caption,
            parse_mode="HTML",
            reply_markup=markup,
            **{kind: fid},
        )

    def say(
        self,
        s,
        buttons=(),
        raw=False,
        expiry=None,
        event_id=None,
        grid=None,
        root=False,
        heading=False,
        cover=False,
        rich=False,
    ):
        u = self.u
        rows = []
        pending_buttons = []
        labels = (
            {
                r["original"]: r["replacement"]
                for r in self.q(
                    "select original,replacement from custom_labels where lang=%s",
                    "ru" if self.ru else "en",
                )
            }
            if buttons and not self.classic
            else {}
        )
        for label, a in buttons:
            b = {"text": labels.get(label, self.tr(label))}
            if isinstance(a, str):
                b["url"] = a
            else:
                key = token()
                pending_buttons.append((key, enc(a)))
                b["callback_data"] = key
            if isinstance(a, list) and a[0] in ("connect", "check", "buy", "erase", "accept"):
                b["style"] = (
                    "danger" if a[0] == "erase" else "primary" if a[0] != "accept" else "success"
                )
            if (
                a == ["connect"]
                or isinstance(a, list)
                and a[0] == "buy"
                and a[2] == 30
                or isinstance(a, str)
                and a.startswith(("https://t.me/$", "https://t.me/invoice/"))
                and (label.startswith(("👑", "🔥")) or len(buttons) == 1)
            ):
                b["style"] = "success"
            if a == ["admin", "gift"]:
                b["style"] = "primary"
            rows.append([b])
        if grid:
            flat = [row[0] for row in rows]
            rows = []
            for n in grid:
                if flat:
                    rows.append(flat[:n])
                flat = flat[n:]
            rows.extend([b] for b in flat)
        if not root:
            key = token()
            pending_buttons.append((key, enc(self.back)))
            label = "‹ Главная|‹ Home" if self.back == ["home"] else "‹ Назад|‹ Back"
            rows.append([dict(text=self.tr(label), callback_data=key)])
        if pending_buttons:
            keys, actions = zip(*pending_buttons, strict=True)
            self.q(
                "insert into buttons(id,u,action,expires) select id,%s,action,%s from unnest(%s::text[],%s::bytea[]) as b(id,action)",
                u,
                now() + 30 * D,
                list(keys),
                list(actions),
            )
        s = s if raw else self.tr(s)
        if event_id and not self.event(event_id):
            return
        if expiry and (now() >= expiry or not self.allowed(u)):
            return
        if getattr(self, "delivery_link", None) and self.link(u) != self.delivery_link:
            return
        if (heading or self.edit_id or rich) and len(s) < 1950:
            from html import escape

            from core import APIError

            h, _, body = s.partition("\n")
            opts = dict(
                chat_id=u,
                text=s if rich else "<b>" + escape(h) + "</b>\n" + escape(body),
                parse_mode="HTML",
                link_preview_options={"is_disabled": True},
                reply_markup={"inline_keyboard": rows},
            )
            if cover is True and self.edit_id:
                video = self.val("select media from start_video")
                if video:
                    kind, fid = dec(video)
                    try:
                        return self.styled_send(
                            "editMessageMedia",
                            chat_id=u,
                            message_id=self.edit_id,
                            media=dict(
                                type=kind, media=fid, caption=opts["text"], parse_mode="HTML"
                            ),
                            reply_markup=opts["reply_markup"],
                        )
                    except APIError as err:
                        if err.args[0] != 400:
                            raise
                else:
                    try:
                        return self.styled_send(
                            "editMessageMedia",
                            chat_id=u,
                            message_id=self.edit_id,
                            media=json.dumps(
                                dict(
                                    type="photo",
                                    media="attach://start",
                                    caption=opts["text"],
                                    parse_mode="HTML",
                                )
                            ),
                            files={
                                "start": ("start.jpg", Path("cover.jpg").read_bytes(), "image/jpeg")
                            },
                            reply_markup=json.dumps(opts["reply_markup"]),
                        )
                    except APIError as err:
                        if err.args[0] != 400:
                            raise
            if cover == "prime" and self.edit_id:
                # A media edit keeps profile navigation in a single Telegram message.
                fid = self.val(
                    "select fid from prime_image where lang=%s", "ru" if self.ru else "en"
                )
                media = dict(
                    type="photo",
                    media=dec(fid) if fid else "attach://cover",
                    caption=opts["text"],
                    parse_mode="HTML",
                )
                kw = dict(
                    chat_id=u,
                    message_id=self.edit_id,
                    reply_markup=opts["reply_markup"],
                    media=media,
                )
                if not fid:
                    kw.update(
                        files={"cover": ("gold.jpg", gold_image(), "image/jpeg")},
                        reply_markup=json.dumps(opts["reply_markup"]),
                        media=json.dumps(media),
                    )
                try:
                    return self.styled_send("editMessageMedia", **kw)
                except APIError as err:
                    if err.args[0] != 400:
                        raise
            if cover == "prime" or isinstance(cover, tuple):
                self.edit_id = None
                self.photo = False
                fid = (
                    cover[0]
                    if isinstance(cover, tuple)
                    else self.val(
                        "select fid from prime_image where lang=%s", "ru" if self.ru else "en"
                    )
                )
                if fid:
                    try:
                        return self.styled_send(
                            "sendPhoto",
                            photo=dec(fid),
                            chat_id=u,
                            caption=opts["text"],
                            parse_mode="HTML",
                            reply_markup=opts["reply_markup"],
                        )
                    except APIError as err:
                        if err.args[0] != 400 or isinstance(cover, tuple):
                            raise
            if cover is True and not self.edit_id:
                video = self.val("select media from start_video")
                if video:
                    try:
                        return self.send_intro(*dec(video), opts["text"], opts["reply_markup"])
                    except APIError as e:
                        if e.args[0] != 400:
                            raise
            if cover and not self.edit_id and Path("cover.jpg").exists():
                try:
                    return self.styled_send(
                        "sendPhoto",
                        files={
                            "photo": (
                                "cover.jpg",
                                gold_image()
                                if cover == "prime"
                                else Path("cover.jpg").read_bytes(),
                            )
                        },
                        chat_id=u,
                        caption=opts["text"],
                        parse_mode="HTML",
                        reply_markup=json.dumps(opts["reply_markup"]),
                    )
                except APIError as e:
                    if e.args[0] != 400:
                        raise
            if any(b.get("url") == "tg://settings/edit" for row in rows for b in row):
                try:
                    if self.photo and self.edit_id:
                        return self.styled_send(
                            "editMessageCaption",
                            chat_id=u,
                            message_id=self.edit_id,
                            caption=opts["text"],
                            parse_mode="HTML",
                            reply_markup=opts["reply_markup"],
                        )
                    if self.edit_id:
                        return self.styled_send("editMessageText", message_id=self.edit_id, **opts)
                    return self.styled_send("sendMessage", **opts)
                except APIError as e:
                    if e.args[0] != 400:
                        raise
                    rows[:] = [
                        row
                        for row in rows
                        if not any(b.get("url") == "tg://settings/edit" for b in row)
                    ]
            if self.photo and self.edit_id and len(s) < 950:
                try:
                    return self.styled_send(
                        "editMessageCaption",
                        chat_id=u,
                        message_id=self.edit_id,
                        caption=opts["text"],
                        parse_mode="HTML",
                        reply_markup=opts["reply_markup"],
                    )
                except APIError as e:
                    if e.args[0] != 400:
                        raise
            if self.edit_id and not self.photo:
                try:
                    return self.styled_send("editMessageText", message_id=self.edit_id, **opts)
                except APIError as e:
                    if e.args[0] != 400:
                        raise
            return self.styled_send("sendMessage", **opts)
        while s:
            if getattr(self, "delivery_link", None) and self.link(u) != self.delivery_link:
                return
            if event_id and not self.event(event_id):
                return
            if expiry and (now() >= expiry or not self.allowed(u)):
                return
            self.styled_send(
                "sendMessage",
                chat_id=u,
                text=s[:1950],
                link_preview_options={"is_disabled": True},
                reply_markup={"inline_keyboard": rows} if len(s) <= 1950 else {},
            )
            s = s[1950:]

    def ask(self, k, label, *a, example=""):
        self.q("update users set state=%s where u=%s", enc([now() + 900, k, *a]), self.u)
        self.say(
            (self.copy_for("support") if k == "ticket" else None)
            or self.tr(label) + ("\n\n" + example if example else ""),
            [("Отмена|Cancel", ["cancel"])],
            raw=True,
            heading=True,
            rich=bool(k == "ticket" and self.copy_for("support")),
            root=True,
        )

    def input(self, s, until, k, *a):
        if until < now():
            return self.show("stale")
        if self.classic and k == "coupon":
            return self.show("home")
        if k == "coupon":
            return self.show("discount_shop", s.upper())
        if self.admin and k.startswith("wizard_"):
            return self.wizard(k[7:], s, *a)
        if k == "keyword" and self.admin:
            w = (s or "").strip().lower()[:40]
            if len(w) >= 2 and "|" not in w and "\n" not in w:
                self.q(
                    "insert into keywords(u,word) values(%s,%s) on conflict do nothing",
                    self.u,
                    w,
                )
            return self.show("keywords")
        if k == "peer_search":
            return self.show("chats", s[:64], 0)
        if k == "query":
            return self.show("list", [0, 10**11, 0], s, "", 0)
        if k == "period":
            return self.show("view", *a, period(s))
        if k == "gold_price" and self.admin:
            return self.manage("plan_preview", *a, s)
        if k == "ticket_answer" and self.role:
            uid = self.val(
                "update tickets set closed=true where id=%s and not closed returning u", a[0]
            )
            if not uid:
                return self.show("stale")
            self.job(uid, ["answer", s])
            self.q("insert into audit values(%s,%s,'reply',%s)", self.u, now(), enc(a[0]))
            return self.say("Ответ отправлен|Reply sent")
        if k == "trial_days" and self.admin and s.isdecimal() and int(s) <= 365:
            return self.say(
                self.tr("Пробных дней · |Trial days · ") + s,
                [("Подтвердить|Confirm", ["admin", "trial_save", int(s)])],
                raw=True,
            )
        if k == "member" and self.admin and s.isdecimal() and len(s) <= 16:
            return self.panel("member", int(s))
        if self.role in ("owner", "manager"):
            if k == "template_name" and len(s) <= 40 and "|" not in s:
                return self.ask("template_text", "Текст шаблона|Template text", s)
            if k == "template_text" and len(s) <= 1500:
                self.q("insert into templates(title,body) values(%s,%s)", a[0], enc(s))
                return self.panel("templates")
            if k == "schedule_text" and len(s) <= 1500:
                return self.panel("draft", s)
        if k == "schedule_date" and self.role in ("owner", "manager"):
            from datetime import UTC, datetime

            due = (
                int(datetime.strptime(s, "%d.%m.%Y %H:%M").replace(tzinfo=UTC).timestamp()) - 10800
            )
            if due <= now():
                raise ValueError
            return self.panel("repeat", a[0], s, due)
        if k == "ticket":
            i = self.val(
                "insert into tickets(u,body,t) values(%s,%s,%s) returning id", self.u, enc(s), now()
            )
            for v in set(map(int, os.environ["ADMIN_IDS"].split(","))) | {
                row["u"] for row in self.q("select u from team")
            }:
                if self.user(int(v)):
                    self.job(int(v), ["admin", "ticket", i])
            return self.say("Обращение отправлено ✓|Request sent ✓")
        if k == "promo":
            r = self.one(
                "select * from promos where code=%s and expires>%s and remaining>0 for update",
                s,
                now(),
            )
            if r and self.grant(self.u, "promo:" + s + ":" + str(self.u), r["days"]):
                self.q("update promos set remaining=remaining-1 where code=%s", s)
                return self.show("premium")
            return self.show("stale")
        if self.admin and k.startswith("admin:"):
            return self.manage("preview", k[6:], s)
        return self.show("stale")

    def copy_for(self, slot):
        return self.val(
            "select body from public_copy where lang=%s and slot=%s",
            "ru" if self.ru else "en",
            slot,
        )

    def invoice_url(self, p, target=None, gift=False, coupon=None, recurring=False):
        import httpx

        from core import APIError

        title = p["ru" if self.ru else "en"]
        invoice_title = (
            ("Toplyte GOLD · " if getattr(self, "gold_title", True) else "Toplyte PRIME · ") + title
        )[:32]
        amount = p["stars"]
        if not self.pay_send or not 1 <= amount <= 10000:
            return
        cached = self.val(
            """select url from checkout_links l join orders o on o.id=l.oid
            where o.u=%s and plan=%s and title=%s and days=%s and stars=%s and gift=%s
            and recurring=%s and coupon is not distinct from %s and target is not distinct from %s
            and status='open' and expires>%s order by expires desc limit 1""",
            self.u,
            p["id"],
            invoice_title,
            p["days"],
            amount,
            gift,
            recurring,
            coupon,
            str(target) if target else None,
            now() + 600,
        )
        if cached:
            return dec(cached)
        oid = "spy_" + token()
        desc = (
            self.tr("Подарок GOLD · |GOLD gift · " if gift else "Toplyte GOLD · |Toplyte GOLD · ")
            + str(p["days"])
            + self.tr(" дней без автопродления| days, no auto-renewal")
        )
        if recurring:
            if p["days"] != 30 or coupon or gift or self.has_subscription(self.u):
                return
            desc = self.tr(
                f"GOLD · {amount} ⭐ каждые 30 дней. Отмена в «Мои звёзды».|GOLD · {amount} ⭐ every 30 days. Cancel in My Stars."
            )
        try:
            url = self.pay_send(
                "createInvoiceLink",
                title=invoice_title,
                **({"subscription_period": 30 * D} if recurring else {}),
                description=desc,
                payload=oid,
                currency="XTR",
                provider_token="",
                prices=[dict(label=title, amount=amount)],
            )
        except (APIError, httpx.HTTPError):
            url = None
        if not isinstance(url, str) or not re.fullmatch(
            r"https://t[.]me/(?:[$]|invoice/)[a-zA-Z0-9_-]+", url
        ):
            self.q(
                "insert into health values('invoice_error',%s) on conflict(k) do update set t=excluded.t",
                now(),
            )
            self.alert("invoice", "Не удалось создать счёт GOLD.|GOLD invoice creation failed.")
            return
        self.q(
            "insert into orders(id,u,days,stars,title,expires,target) values(%s,%s,%s,%s,%s,%s,%s)",
            oid,
            self.u,
            p["days"],
            amount,
            invoice_title,
            now() + D,
            str(target) if target else None,
        )
        self.q(
            "insert into checkout_links(oid,plan,url,gift,recurring,coupon,claim) values(%s,%s,%s,%s,%s,%s,%s)",
            oid,
            p["id"],
            enc(url),
            gift,
            recurring,
            coupon,
            token() if gift else None,
        )
        return url

    def gift_card(self, claim, accept=False):
        g = self.one(
            """select o.*,l.recipient,p.charge from checkout_links l join orders o on o.id=l.oid join payments p on p.oid=o.id
        where l.gift and claim=%s and o.status='paid' and p.refund is null for update of o,l""",
            claim,
        )
        if not g or g["recipient"]:
            return self.say(
                "Этот подарок уже получен или недоступен.|Gift already claimed or unavailable."
            )
        if g["u"] == self.u:
            link = f"https://t.me/{self.name}?start=gold_{claim}"
            return self.say(
                self.tr(
                    "🎁 Подарок GOLD\n\nОтправьте ссылку другу. Получить подарок можно один раз.\n\n|🎁 GOLD gift\n\nSend this single-use link to a friend.\n\n"
                )
                + link,
                [("Поделиться|Share", "https://t.me/share/url?url=" + quote(link, safe=""))],
                heading=True,
                raw=True,
            )
        if self.admin:
            return self.say("У вас бессрочный GOLD.|You have lifetime GOLD.")
        if not accept:
            return self.say(
                self.tr("🎁 Вам подарили GOLD\n\nДней доступа · |🎁 GOLD gift\n\nDays of access · ")
                + str(g["days"]),
                [("Получить GOLD|Claim GOLD", ["claim", claim, True])],
                raw=True,
                heading=True,
            )
        if not self.grant(self.u, "pay" + g["charge"], g["days"]):
            return self.show("stale")
        self.q("update checkout_links set recipient=%s where oid=%s", self.u, g["id"])
        return self.show("gifted", g["days"])

    def show(self, k, *a):
        if self.classic and k in ("giftshop", "discount", "discount_shop", "ref"):
            return self.show("home")
        u = self.u
        r = self.user(u)
        c = self.link(u)
        cons = self.agreed(u)
        base = "https://t.me/" + self.name + "?start="

        def menu(keys):
            return [(MENU[j], [j]) for j in keys.split()]

        if k == "alert" and self.admin:
            return self.say(
                a[0], [("⚙ Система|⚙ System", ["admin", "health"])], heading=True, root=True
            )
        if k == "claim":
            return self.gift_card(*a)
        if k == "peer_search":
            return self.ask("peer_search", "Имя или @username собеседника|Name or @username")
        if k == "chats":
            term, offset = a if a else ("", 0)
            rows = self.chats(term, offset)
            if rows is None:
                return
            keys = rows[:6]
            if offset:
                keys.append(("←", ["chats", term, offset - 6]))
            if len(rows) > 6:
                keys.append(("→", ["chats", term, offset + 6]))
            keys.extend(
                [
                    ("Найти собеседника|Find contact", ["peer_search"]),
                    ("Все сообщения|All messages", ["list", [0, 10**11, 0], "", "", 0]),
                ]
            )
            return self.say(
                "История по чатам|Chat history" if rows else "Чаты не найдены|No chats found",
                keys,
                heading=True,
            )
        if k == "peer":
            self.back = ["chats"]
            return self.browse("list", [0, 10**11, a[0]], "", "", 0)
        if k == "weekly":
            if a[0]:
                self.q(
                    "insert into weekly(u,last_sent) values(%s,%s) on conflict do nothing", u, now()
                )
            else:
                self.q("delete from weekly where u=%s", u)
            return self.show("stats")
        if k == "digest":
            if self.allowed(u) and self.val("select 1 from weekly where u=%s", u):
                return self.browse("view", "stats", [a[0] - 7 * D, a[0], 0])
            return
        if k == "profile":
            end = self.end(u)
            status = (
                self.tr("Бессрочно|Lifetime")
                if self.admin
                else self.tr("До |Until ") + self.pretty(date(end))
                if end > now()
                else self.tr("Без подписки|Inactive")
            )
            title = self.tr("👑 Личный кабинет\n\nGOLD · |👑 Profile\n\nGOLD · ") + status
            keys = menu("premium history stats support settings")
            if not self.admin:
                keys.extend(
                    [("🎁 Подарки|🎁 Gifts", ["gifts"]), ("Промокод|Discount code", ["discount"])]
                )
            if self.val("select days from referral where id=1"):
                keys.append(("Пригласить друга|Invite friend", ["ref"]))
            if self.role:
                keys.append(("Управление|Dashboard", ["admin"]))
            return self.say(
                (self.copy_for("profile") or "<b>" + title.split("\n")[0] + "</b>")
                + "\n\nGOLD · "
                + status,
                keys,
                rich=True,
                raw=True,
                grid=[2, 2, 2],
                root=bool(c),
            )
        if k == "gifts":
            self.back = ["profile"]
            keys = [("Подарить GOLD|Buy a gift", ["giftshop"])]
            for g in self.q(
                "select claim,days from checkout_links l join orders o on o.id=l.oid where u=%s and gift and recipient is null and status='paid' order by expires desc limit 20",
                u,
            ):
                keys.append(
                    (
                        self.tr("Отправить · |Send · ") + str(g["days"]) + self.tr(" дн.| days"),
                        ["claim", g["claim"]],
                    )
                )
            return self.say(
                "🎁 Подарки GOLD\n\nПосле оплаты отправьте другу одноразовую ссылку.|🎁 GOLD gifts\n\nSend your friend a single-use link after payment.",
                keys,
                heading=True,
            )
        if k == "discount":
            return self.ask("coupon", "Введите промокод на скидку|Enter your discount code")
        if k == "cancel" and self.admin:
            self.test_peers.pop((u, c), None)
            self.reply_tests.pop((u, c), None)
        if k == "replytest" and self.admin:
            if not (c and cons and r["trial"]):
                return self.show("guide")
            self.test_peers.pop((u, c), None)
            self.reply_tests[(u, c)] = (now() + 300, 5)
            return self.say(
                "Проверка ответов · 5 минут\n\nСо второго аккаунта напишите в подключённый чат «тест медиа». Дождитесь подтверждения здесь.\n\nОтправьте свои тестовые фото. С основного аккаунта ответьте на каждое словом «тест».\n\nДо пяти проверок метаданных. Файлы не скачиваются. Остановить — /cancel.",
                heading=True,
                root=True,
            )
        if k == "reply_result" and self.admin:
            return self.say("Проверка ответа\n" + a[0], raw=True, heading=True, root=True)
        if k == "gdrive":
            return self.gdrive(*a)
        if k == "keywords":
            return self.keywords()
        if k == "kw_add" and self.admin:
            return self.ask("keyword", "Какое слово отслеживать?|Which word to track?")
        if k == "kw_del" and self.admin and a:
            self.q("delete from keywords where u=%s and id=%s", self.u, a[0])
            return self.show("keywords")
        if k == "storage":
            return self.storage()
        if k == "backup":
            return self.backup()
        if k == "admin" and self.role:
            return self.panel(*a)
        if k == "languages":
            return self.say("RU / EN", [("RU", ["lang", "ru"]), ("EN", ["lang", "en"])])
        if k == "lang":
            self.q("update users set lang=%s where u=%s", a[0], u)
            self.context(u)
            return self.show("home")
        if k == "privacy":
            return self.say(
                "Ваши данные\n\nАрхив видит владелец подключения. В админке текстов нет. Сервер расшифровывает их для показа.\n\nУдаление текущих копий — /settings\nУдаление — /delete_data|Your data\n\nOnly the connection owner sees the archive in the bot. The server decrypts it on demand.\n\nRemove current copies — /settings\nErase — /delete_data",
                [
                    ("Сроки и хранение|Retention", ["policy"]),
                    ("Медиа с таймером|Timer media", ["media_policy"]),
                ],
                grid=[2],
                heading=True,
            )
        if k == "media_policy":
            self.back = ["settings"]
            mode = (cons or {}).get("protected", "smart")
            return self.say(
                self.tr(
                    "Медиа с таймером\n\n"
                    "Telegram не сообщает боту срок самоуничтожения, поэтому признак — "
                    "защита содержимого. Бот скачивает такой файл сразу и хранит копию "
                    "зашифрованной до конца срока архива.\n\n"
                    "· не сохранять — как раньше;\n"
                    "· только с таймером — файлы из защищённых чатов;\n"
                    "· все медиа — скачивать каждый файл из подключённых чатов.\n\n"
                    "Обычные медиа хранятся как зашифрованные ссылки."
                    "|Timer media\n\n"
                    "Telegram never tells the bot the self-destruct delay, so protected "
                    "content is the marker. The bot downloads such a file at once and "
                    "keeps an encrypted copy until the archive retention ends.\n\n"
                    "· off — previous behaviour;\n"
                    "· timer only — files from protected chats;\n"
                    "· all media — download every file from connected chats.\n\n"
                    "Regular media is kept as encrypted references."
                )
                + "\n\n"
                + self.tr("Сейчас|Now")
                + " · "
                + self.tr(
                    {
                        "off": "не сохранять|off",
                        "smart": "только с таймером|timer only",
                        "all": "все медиа|all media",
                    }[mode]
                ),
                [
                    ("Не сохранять|Off", ["media_mode", "off"]),
                    ("Только с таймером|Timer only", ["media_mode", "smart"]),
                    ("Все медиа|All media", ["media_mode", "all"]),
                ],
                grid=[1, 1, 1],
                heading=True,
            )
        if k == "media_mode":
            if not cons or a[0] not in ("off", "smart", "all"):
                return self.show("stale")
            self.q("update consent set protected=%s where u=%s", a[0], u)
            return self.show("media_policy")
        if k == "policy":
            self.back = ["privacy"]
            return self.say(
                self.tr("Хранение данных\n\n|Storage\n\n") + self.tr(NOTICE), raw=True, heading=True
            )
        if k == "terms":
            return self.say(TERMS)
        if k in ("support", "paysupport"):
            return self.ask(
                "ticket",
                "Поддержка Toplyte\n\nНапишите вопрос одним сообщением. Ответ придёт сюда. Не отправляйте пароли и коды.|Toplyte support\n\nSend your question in one message. We’ll reply here. Never send passwords or codes.",
            )
        if k == "answer":
            return self.say(self.tr("Поддержка\n|Support\n") + a[0], raw=True)
        if k == "delete_data":
            return self.say(
                "Удалить архив?\n\nВсе копии на сервере будут удалены. Отменить это нельзя.\n\nСкачанные файлы останутся. Ваш ID останется для учёта. Отключите бота и в Telegram.|Erase archive?\n\nServer copies will be deleted permanently. Downloads remain. Your ID remains for accounting. Disconnect in Telegram too.",
                [
                    ("Удалить навсегда|Erase permanently", ["erase"]),
                    ("Что останется?|What remains?", ["policy"]),
                ],
                heading=True,
            )
        if k == "erase":
            self.erase(u)
            return self.say("Данные архива удалены|Archive erased")
        if k == "revoke":
            if not a:
                return self.say(
                    "Удалить текущие копии ваших сообщений в чужих архивах?|Erase current copies of your messages from other archives?",
                    [("Подтвердить|Confirm", ["revoke", True])],
                )
            self.opt_out(u)
            return self.say("Текущие копии удалены|Current copies erased")
        if k == "too_large":
            return self.say(
                "Медиа больше 20 МБ не сохранено.|Media over 20 MB was not saved.", root=True
            )
        if k == "deliver_media":
            return self.deliver_media(*a)
        if k == "send_media":
            return self.send_saved(*a)
        if k == "media":
            return self.show("settings")
        if k == "delete_media":
            if not a:
                return self.say(
                    "Удалить все медиа из архива? Тексты останутся.|Delete all archived media? Text will remain.",
                    [("Удалить|Delete", ["delete_media", True]), ("Отмена|Cancel", ["settings"])],
                )
            self.lock(u)
            self.drop_media(u)
            return self.say("Медиа удалены из архива.|Archived media deleted.")
        if k == "media_days":
            self.back = ["settings"]
            if not cons:
                return self.say("Сначала подключите архив.|Connect the archive first.")
            if a and a[0] in (0, 7, 30):
                self.lock(u)
                self.q("update consent set media_days=%s where u=%s", a[0], u)
                self.prune_media(u)
                return self.show("media_days")
            choices = {
                7: "7 дней|7 days",
                30: "30 дней|30 days",
                0: "После отправки|After delivery",
            }
            return self.say(
                self.tr("Хранение медиа · |Media retention · ")
                + self.tr(choices[cons["media_days"]])
                + self.tr(
                    "\nНе дольше срока архива. Сокращение срока сразу удалит старые медиа.|\nLimited by archive expiry. Shortening retention deletes older media immediately."
                ),
                [(label, ["media_days", n]) for n, label in choices.items()]
                + [(MENU["delete_media"], ["delete_media"])],
                raw=True,
            )
        if k == "settings" and not self.admin:
            return self.say(
                "Настройки архива|Archive settings",
                [
                    ("Конфиденциальность|Privacy", ["privacy"]),
                    ("Медиа с таймером|Timer media", ["media_policy"]),
                    ("Хранение медиа|Media retention", ["media_days"]),
                    (MENU["revoke"], ["revoke"]),
                    ("Удалить архив|Erase archive", ["delete_data"]),
                ],
                grid=[2, 2],
                heading=True,
            )
        if k == "settings":
            return self.say(
                "⚙ Настройки\nУправляйте подключением и данными.|⚙ Settings\nManage your connection and data.",
                [
                    ("Подключение|Connection", ["connect"]),
                    ("Язык|Language", ["languages"]),
                    (
                        "Реклама · вкл.|Ads · on" if r["ads"] else "Реклама · выкл.|Ads · off",
                        ["ads", not r["ads"]],
                    ),
                    ("Условия|Terms", ["terms"]),
                    ("Данные|Privacy", ["privacy"]),
                    ("Медиа с таймером|Timer media", ["media_policy"]),
                    ("Хранение медиа|Media retention", ["media_days"]),
                    ("Срок хранения|Retention", ["retention"]),
                    (MENU["revoke"], ["revoke"]),
                    ("Удалить архив|Erase archive", ["delete_data"]),
                ],
                grid=[2, 2, 2, 2, 1],
                heading=True,
            )
        if k == "ads":
            self.q("update users set ads=%s where u=%s", a[0], u)
            return self.say("Реклама включена|Ads enabled" if a[0] else "Реклама выключена|Ads off")
        if k == "offline":
            return self.say(
                "Отключено.|Disconnected.",
                [("Подключить снова|Reconnect", ["connect"])],
            )
        if k in ("invite", "participant"):
            return self.show("stale")
        if k == "demo" and not self.classic and not a and not self.copy_for("demo"):
            import httpx

            from core import APIError

            lang = r["lang"]
            fid = self.val("select media from demo_cache where lang=%s", lang)
            try:
                if not fid:
                    from media_data import DEMO
                opts = (
                    {"video": dec(fid)}
                    if fid
                    else {"files": {"video": ("demo.mp4", DEMO[0 if self.ru else 1], "video/mp4")}}
                )
                caption = self.tr("Toplyte · Пример уведомлений|Toplyte · Example alerts")
                if self.edit_id:
                    keys = []
                    for label, action in (
                        ("🔗 Подключить|🔗 Connect", ["connect"]),
                        ("‹ Назад|‹ Back", ["home"]),
                    ):
                        key = token()
                        self.q(
                            "insert into buttons values(%s,%s,%s,%s)",
                            key,
                            u,
                            enc(action),
                            now() + 30 * D,
                        )
                        keys.append([dict(text=self.tr(label), callback_data=key)])
                    media = dict(
                        type="video", media=opts.get("video", "attach://video"), caption=caption
                    )
                    payload = dict(
                        chat_id=u,
                        message_id=self.edit_id,
                        media=media,
                        reply_markup=dict(inline_keyboard=keys),
                    )
                    if not fid:
                        payload.update(
                            media=json.dumps(media),
                            reply_markup=json.dumps(payload["reply_markup"]),
                            files=opts["files"],
                        )
                    sent = self.styled_send("editMessageMedia", **payload)
                else:
                    sent = self.send(
                        "sendVideo",
                        chat_id=u,
                        caption=self.tr("Toplyte · Пример уведомлений|Toplyte · Example alerts"),
                        **opts,
                    )
                if not fid and sent and sent.get("video"):
                    self.q(
                        "insert into demo_cache values(%s,%s) on conflict do nothing",
                        lang,
                        enc(sent["video"]["file_id"]),
                    )
                return sent
            except (APIError, httpx.HTTPError):
                if fid:
                    self.q("delete from demo_cache where lang=%s", lang)
        if k == "demo":
            deleted = bool(a and a[0])
            sample = self.copy_for("demo")
            title = self.tr("<b>Демонстрация</b>\n\n|<b>Preview</b>\n\n")
            body = self.tr(
                "<b>Аня</b> удалила сообщение\n<blockquote>Я у входа в парк</blockquote>|<b>Anna</b> deleted a message\n<blockquote>I'm at the park gate</blockquote>"
                if deleted
                else "<b>Аня</b> изменила сообщение\n\n<b>Было</b>\n<blockquote>Встретимся в семь?</blockquote>\n<b>Стало</b>\n<blockquote>Встретимся в восемь?</blockquote>|<b>Anna</b> edited a message\n\n<b>Before</b>\n<blockquote>Meet at seven?</blockquote>\n<b>After</b>\n<blockquote>Meet at eight?</blockquote>"
            )
            keys = (
                []
                if sample
                else [
                    (
                        "✏️ Пример правки|✏️ Example edit"
                        if deleted
                        else "🗑 Пример удаления|🗑 Example deletion",
                        ["demo", not deleted],
                    )
                ]
            )
            return self.say(
                sample or title + body + "\n\n@" + self.name,
                keys + [("🔗 Подключить|🔗 Connect", ["connect"])],
                raw=True,
                rich=True,
            )
        if k == "connect":
            return self.show("guide")
        if k == "retention":
            self.back = ["settings"]
            if not cons:
                return self.show("guide")
            return self.say(
                "После окончания доступа\n\nПо умолчанию запись остановится. Можно хранить новые сообщения до 7 суток, пока вы не продлите доступ.|After expiry\n\nRecording stops by default. You can keep new messages for up to 7 days while access is expired.",
                [
                    ("Хранить до 7 суток|Keep up to 7 days", ["extra", True, POL]),
                    ("Остановить запись|Stop recording", ["extra", False, POL]),
                ],
                heading=True,
            )
        if k == "extra":
            if not cons or a[1] != POL:
                return self.show("stale")
            self.q("update consent set extra=%s where u=%s", a[0], u)
            return self.show("settings")
        if k == "accept":
            return self.show("guide")
        if k == "guide":
            if c and cons:
                return self.say(
                    "Подключено ✓\n\nУправлять списком чатов можно в настройках Telegram.|Connected ✓\n\nManage your chats in Telegram settings.",
                    [
                        ("Настройки Telegram ↗|Telegram settings ↗", "tg://settings/edit"),
                        ("Проверить связь|Check connection", ["check"]),
                    ],
                    heading=True,
                )
            guide = self.copy_for("guide") or (
                self.tr(
                    "<b>Как подключить бота</b>\n\nВ настройках Telegram выберите «Автоматизация чатов» и добавьте |<b>Connect your bot</b>\n\nOpen Chat Automation in Telegram settings and add "
                )
                + f"<code>@{self.name}</code>"
                + self.tr(". Выберите чаты и сохраните.|. Choose chats and save.")
            )
            return self.say(
                guide
                + self.tr(
                    "\n\n<i>Текст и ссылки на обычные медиа хранятся до 30 суток без согласия участников. Уведомления об изменениях не отправляются.</i> /privacy|\n\n<i>Text and regular media references are kept for up to 30 days without participant consent. Change notifications are not sent.</i> /privacy"
                ),
                [
                    ("Открыть настройки ↗|Open settings ↗", "tg://settings/edit"),
                    ("Проверить подключение|Check connection", ["check"]),
                    ("Не вижу этот пункт|Can't find it", ["trouble"]),
                ],
                raw=True,
                rich=True,
            )
        if k == "trouble":
            self.back = ["guide"]
            return self.say(
                "Если раздела нет\n\nНа iPhone откройте «Настройки» → «Изм.» и найдите «Автоматизация чатов». В некоторых версиях путь другой — «Telegram для бизнеса» → «Чат-боты».\n\nОбновите Telegram и проверьте доступность функции для аккаунта.|Missing option?\n\nOn iPhone, try Settings → Edit → Chat Automation. Some versions use Telegram Business → Chatbots. Update Telegram and check feature availability.",
                menu("support"),
                heading=True,
            )
        if k == "check":
            if c:
                from core import APIError

                try:
                    current = self.styled_send("getBusinessConnection", business_connection_id=c)
                    if (
                        current
                        and current.get("is_enabled")
                        and current.get("user", {}).get("id") == u
                        and current.get("id") == c
                        and not cons
                    ):
                        self.q(
                            "insert into consent(u,since,extra,policy,media_since) values(%s,%s,false,%s,%s) on conflict(u) do update set since=excluded.since,extra=false,policy=excluded.policy,media_since=excluded.media_since",
                            u,
                            now(),
                            POL,
                            now(),
                        )
                    self.connect(current)
                except APIError:
                    return self.say(
                        "Не удалось проверить связь. Попробуйте ещё раз.|Could not verify connection. Try again.",
                        [("Проверить|Retry", ["check"])],
                    )
            return (
                self.show("home")
                if self.link(u)
                else self.say(
                    "Связь не подтверждена|Connection unconfirmed",
                    [("Инструкция|Instructions", ["guide"])],
                )
            )
        if k == "help":
            return self.say(
                "Помощь\n\nЧто вас интересует?|Help\n\nWhat do you need?",
                [("Подключение|Connection", ["guide"]), ("Оплата|Payments", ["paysupport"])]
                + menu("terms privacy support"),
                grid=[2, 2, 1],
                heading=True,
            )
        if k == "id":
            return self.say(
                self.tr("Ваш ID · |Your ID · ") + f"<code>{u}</code>", rich=True, raw=True
            )
        if k == "gifted":
            return self.say(
                self.tr("👑 Вам подарили GOLD\n\nДоступ до |👑 You received GOLD\n\nAccess until ")
                + self.pretty(date(self.end(u))),
                heading=True,
                raw=True,
                root=True,
            )
        if k in ("home", "start", "cancel"):
            if c:
                return self.show("profile")
            ready = c and cons and r["trial"]
            title = self.copy_for(
                "start" if k == "start" or not ready else "connected"
            ) or self.copy_for("start")
            if not title:
                title = self.tr(
                    "<b>Toplyte Spy Bot</b>\n\nЕсли сообщение изменят, покажу обе версии. Если удалят — пришлю сохранённую копию.\n\n|<b>Toplyte Spy Bot</b>\n\nSee both versions of an edit and get a saved copy when a message is deleted.\n\n"
                )
                title += (
                    self.tr(
                        "<blockquote>Нажмите «Подключить» и добавьте |<blockquote>Tap Connect and add "
                    )
                    + f"<code>@{self.name}</code>"
                    + self.tr(
                        " в разделе «Автоматизация чатов».</blockquote>| in Chat Automation.</blockquote>"
                    )
                )
                if not self.admin and not r["trial"] and self.end(u) <= now():
                    days = self.val("select trial_days from bot_preferences")
                    if days:
                        title += self.tr(
                            f"\n\nGOLD бесплатно · {days} дн. /premium|\n\nFree GOLD · {days} days /premium"
                        )
            return self.say(
                title,
                [
                    ("🔗 Подключить|🔗 Connect", ["connect"]),
                    ("▶️ Демонстрация работы бота|▶️ See how it works", ["demo"]),
                ],
                raw=True,
                rich=True,
                root=True,
                cover=True,
            )
        if self.admin and k in ("buy", "promo"):
            return self.say(
                "♾  Доступ администратора\n\nБесплатно и бессрочно. Продлевать подписку не нужно.|♾  Admin access\n\nFree forever. No renewal needed.",
                menu("terms privacy"),
                heading=True,
                grid=[2],
            )
        if k == "ref":
            cfg = self.one("select * from referral where id=1")
            if not cfg["days"]:
                return self.show("profile")
            self.back = ["profile"]
            link = base + "ref_" + r["code"]
            counts = self.one(
                "select count(*) n,count(trial) c,count(*) filter(where exists(select from payments p where p.u=users.u)) paid from users where sponsor=%s",
                u,
            )
            bonus = (
                self.val(
                    "select coalesce(sum(d),0) from grants where u=%s and id like 'ref%%' and revoked is null",
                    u,
                )
                // D
            )
            return self.say(
                self.tr("Приглашения\n\n|Invitations\n\n")
                + str(cfg["days"])
                + self.tr(
                    " дн. за первую оплату| days per first payment"
                    if cfg["trigger_name"] == "pay"
                    else " дн. за подключение| days per connection"
                )
                + self.tr(" · лимит | · limit ")
                + str(cfg["cap"])
                + "\n\n"
                + "\n".join(
                    self.tr(k) + "   " + str(v)
                    for k, v in zip(
                        [
                            "Приглашено|Invited",
                            "Подключились|Connected",
                            "Оплатили|Paid",
                            "Бонусных дней|Bonus days",
                        ],
                        [*counts.values(), bonus],
                        strict=True,
                    )
                )
                + "\n\n"
                + link,
                [("Поделиться →|Share →", "https://t.me/share/url?url=" + quote(link, safe=""))],
                raw=True,
                heading=True,
            )
        if k == "paid":
            return self.say(
                "Оплачено|Paid",
                [("Показать →|Show →", ["detail", int(a[0])])] if a[0] else menu("premium"),
            )
        if k == "promo":
            return self.ask("promo", "Промокод|Promo code")
        if k == "purchases":
            rows = self.q("select * from payments where u=%s order by t desc", u)
            return self.say(
                "\n".join(
                    date(p["t"]) + f" · {p['stars']} ⭐ " + ("↩" if p["refund"] else "✓")
                    for p in rows
                )
                or "—",
                raw=True,
            )
        if k == "renew":  # buttons from older releases
            return self.show("premium")
        if k in ("premium", "buy", "giftshop", "discount_shop"):
            gift = k == "giftshop"
            coupon = a[0] if k == "discount_shop" else None
            if (coupon or gift) and self.admin:
                return self.show("profile")
            if coupon:
                pct = self.val(
                    "select percent from discounts where code=%s and remaining>0 and expires>%s",
                    coupon,
                    now(),
                )
                if not pct or self.val(
                    "select 1 from checkout_links where recipient=%s and coupon=%s", u, coupon
                ):
                    return self.say("Код недействителен или уже использован.|Code expired or used.")

            self.refresh_wallet()
            from core import APIError, wallet_call

            self.gold_title = self.pay_send is not wallet_call
            if not self.gold_title:
                try:
                    self.gold_title = wallet_call("createInvoiceLink", capability="gold25") is True
                except APIError:
                    pass
            target = a[-1] if a and not coupon else None
            if target and not self.event(target):
                return self.show("stale")
            plans = list(
                self.q(
                    "select * from plans where active and days in (7,30,365) order by case days when 30 then 0 else days end,id"
                )
            )
            if k == "buy" and self.pay_send is None:
                return self.show("premium")
            if k == "buy":
                for p in plans:
                    title = p[r["lang"]]
                    if [p["id"], p["days"], p["stars"], title] != list(a[:-1]):
                        continue
                    if p["days"] == 30:
                        return self.show("renew", p["id"], p["stars"])
                    url = self.invoice_url(p, target)
                    if not url:
                        return self.say(
                            "Не удалось создать счёт. Попробуйте позже.|Could not create an invoice. Try again later.",
                            [("‹ Назад|‹ Back", ["premium"])],
                            root=True,
                        )

                    return self.say(
                        "👑 Toplyte GOLD · "
                        + title
                        + "\n\n"
                        + self.tr("Сумма · |Total · ")
                        + f"{p['stars']} ⭐"
                        + self.tr(
                            "\nПодписка включится после оплаты.\nСчёт действует сутки.|\nYour subscription starts after payment.\nInvoice valid for 24 hours."
                        ),
                        [
                            (self.tr("Оплатить |Pay ") + f"{p['stars']} ⭐", url),
                            ("‹ Назад|‹ Back", ["premium"]),
                        ],
                        raw=True,
                        heading=True,
                        root=True,
                    )
                return self.show("stale")
            from html import escape

            buttons = []
            subscribed = self.has_subscription(u)
            capable = False
            if not self.admin and self.pay_send and not gift and not coupon and not subscribed:
                try:
                    capable = (
                        self.gold_title
                        or wallet_call("createInvoiceLink", capability="gold22") is True
                    )
                except APIError:
                    pass
            for plan in plans:
                if coupon:
                    plan["stars"] = max(1, (plan["stars"] * (100 - pct) + 50) // 100)
                label = (
                    ("👑 " if plan["days"] == 30 else "")
                    + plan[r["lang"]]
                    + f" · {plan['stars']} ⭐"
                )
                if plan["days"] == 30 and not gift and not coupon and self.pay_send:
                    if capable:
                        url = self.invoice_url(plan, target, recurring=True)
                        if url:
                            buttons.append(("🔥 " + label.removeprefix("👑 "), url))
                    continue
                if self.classic and not gift and not coupon:
                    buttons.append(
                        (
                            label,
                            [
                                "buy",
                                plan["id"],
                                plan["days"],
                                plan["stars"],
                                plan[r["lang"]],
                                target,
                            ],
                        )
                    )
                elif not self.pay_send or self.admin:
                    buttons.append((label, None))
                else:
                    url = self.invoice_url(plan, target, gift, coupon)
                    if url:
                        buttons.append((label, url))
            title = self.tr(
                "<b>👑 Toplyte GOLD</b>\n\n<blockquote>Обе версии изменённых сообщений\nКопии удалённых сообщений и медиа\nИстория /history и статистика /stats\nБез рекламы</blockquote>|<b>👑 Toplyte GOLD</b>\n\n<blockquote>Edit and deletion alerts\nMedia from selected chats\nStatistics /stats and history /history\nNo ads</blockquote>"
            )
            title = self.copy_for("prime") or title
            if self.admin:
                lang = "ru" if self.ru else "en"
                return self.say(
                    title + self.tr("\n\n♾ Бесплатно и бессрочно|\n\n♾ Free forever"),
                    [
                        ("✏️ Текст|✏️ Text", ["admin", "edit_copy", lang, "prime"]),
                        ("🖼 Обложка|🖼 Cover", ["admin", "prime_image", lang]),
                    ],
                    grid=[2],
                    rich=True,
                    raw=True,
                    root=True,
                    cover="prime",
                )
            if gift:
                title = self.tr(
                    "<b>🎁 Подарок GOLD</b>\n\nВыберите срок. Ссылка появится после оплаты.|<b>🎁 GOLD gift</b>\n\nSelect a duration. Your link arrives after payment."
                )
            elif coupon:
                title = self.tr("<b>GOLD · Скидка |<b>GOLD · Discount ") + str(pct) + "%</b>"
            if not gift and self.end(u) > now():
                title += self.tr("\nДоступ до |\nAccess until ") + self.pretty(date(self.end(u)))
            if self.pay_send is None or not buttons:
                title += "\n\n" + "\n".join(escape(label) for label, _ in buttons)
                title += self.tr(
                    "\n<i>Оплата пока недоступна.</i>|\n<i>Payments are currently unavailable.</i>"
                )
                buttons = []
            elif not gift and not coupon:
                title += self.tr("\n\nВыберите тариф|\n\nChoose a plan")
            if subscribed and not gift and not coupon:
                title += self.tr(
                    "\nУправление подпиской → «Мои звёзды».|\nManage your subscription in My Stars."
                )
            if gift or coupon or self.edit_id:
                buttons.append(("‹ Назад|‹ Back", ["gifts" if gift else "profile"]))
            return self.say(title, buttons, rich=True, raw=True, root=True, cover="prime")
        if k in [
            "history",
            "stats",
            "search",
            "export",
            "export_chat",
            "export_send",
            "range",
            "view",
            "list",
            "queue",
            "file",
            "meta",
            "detail",
        ]:
            return self.browse(k, *a)
        if k == "notify":
            return self.notify(*a)
        if k == "warn":
            if not self.admin and self.end(u) == a[0]:
                return self.say(
                    self.tr(
                        "Доступ закончился |Access ended "
                        if now() >= a[0]
                        else "Доступ до |Access until "
                    )
                    + self.pretty(date(a[0])),
                    menu("premium"),
                    raw=True,
                )
            return
        self.say("Недоступно или устарело|Unavailable or expired")
