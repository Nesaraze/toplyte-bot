import json
from datetime import UTC, datetime
from html import escape

from cryptography.fernet import InvalidToken
from httpx import HTTPError

from core import MEDIA, APIError, D, Store, date, dec, media_dir, now, unseal

EXPORT_PART_BYTES = 8_000_000


def period(s):
    a, b, *p = s.split()

    def stamp(v):
        return int(datetime.strptime(v, "%Y-%m-%d").replace(tzinfo=UTC).timestamp())

    lo, hi = stamp(a), stamp(b) + D
    if hi <= lo or len(p) > 1:
        raise ValueError
    return [lo, hi, int(p[0]) if p else 0]


def human(seconds):
    """Compact Russian/English-neutral duration: 45 с, 12 мин, 3 ч, 2 д."""
    if seconds is None:
        return "—"
    total = int(seconds)
    minutes, sec = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days} д {hours} ч"
    if hours:
        return f"{hours} ч {minutes} мин"
    if minutes:
        return f"{minutes} мин"
    return f"{sec} с"


def highlight(before, after):
    """Bound comparison cost and keep Telegram HTML within one message."""
    import re
    from difflib import SequenceMatcher

    if not before or not after or before == after or len(before) + len(after) > 1200:
        return
    old, new = (re.findall(r"\w+|\s+|[^\w\s]", s) for s in (before, after))
    if max(len(old), len(new)) > 250:
        return
    left, right = [], []

    def wrap(words, tag):
        body = escape("".join(words), quote=False)
        return f"<{tag}>{body}</{tag}>" if tag and body.strip() else body

    for op, i, j, a, b in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        left.append(wrap(old[i:j], "s" if op != "equal" else ""))
        right.append(wrap(new[a:b], "b" if op != "equal" else ""))
    pair = ("".join(left), "".join(right))
    if sum(map(len, pair)) < 1250:
        return pair


class Archive(Store):
    def chats(self, term="", offset=0):
        if not self.allowed(self.u):
            self.show("premium")
            return
        keys = []
        with self.con.cursor(name="peer_names") as cur:
            cur.itersize = 100
            cur.execute(
                """select p,who,t from (select distinct on (p) p,who,t from msgs where u=%s and expiry>%s order by p,t desc,id desc) recent order by t desc,p""",
                (self.u, now()),
            )
            for row in cur:
                name = dec(row["who"])
                if term and term.casefold() not in name.casefold():
                    continue
                if offset > 0:
                    offset -= 1
                    continue
                keys.append(
                    (
                        self.person(name).replace("|", " ")[:22]
                        + " · "
                        + self.pretty(date(row["t"]), True),
                        ["peer", row["p"]],
                    )
                )
                if len(keys) == 7:
                    break
        return keys

    def event(self, i):
        return self.one(
            "select m.*,e.id eid,k from events e join msgs m on m.id=e.msg where e.id=%s and u=%s and expiry>%s",
            i,
            self.u,
            now(),
        )

    def deliver_media(self, i, manual=False):
        with self.con.transaction():
            self.lock(self.u)
            return self._deliver_media(i, manual)

    def _deliver_media(self, i, manual):
        m = self.event(i)
        if (
            not m
            or not self.allowed(self.u)
            or self.link(self.u) != m["c"]
            or not self.agreed(self.u)["media_since"]
        ):
            return
        row = self.one(
            "select id,media,media_sent from events where msg=%s and media is not null order by ts desc,id desc limit 1 for update",
            m["id"],
        )
        if not row or (row["media_sent"] and not manual):
            return
        value = dec(row["media"])
        kind, ref = value[0], value[1]
        saved = len(value) > 2 and value[2]
        try:
            if saved:
                if not self.send_saved(kind, ref):
                    return
            else:
                self.send(MEDIA[kind][0], chat_id=self.u, protect_content=True, **{kind: ref})
            self.q("update events set media_sent=true where id=%s", row["id"])
            if self.agreed(self.u)["media_days"] == 0:
                self.drop_media(self.u, msg_id=m["id"])
        except APIError as exc:
            if exc.args[0] != 400:
                raise
            self.say("Telegram больше не выдаёт файл.|File unavailable in Telegram.", root=True)

    def send_saved(self, kind, token_name):
        """Send a captured view-once file; the Telegram copy is already gone."""
        import mimetypes

        row = self.one("select * from media_cache where token=%s", token_name)
        try:
            raw = unseal((media_dir() / (token_name + ".bin")).read_bytes()) if row else None
        except (OSError, ValueError, InvalidToken):
            raw = None
        if not row or raw is None:
            self.say("Файл удалён на сервере.|File removed from the server.", root=True)
            return False
        name = row["name"] or "file"
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        self.send(
            MEDIA[kind][0],
            chat_id=self.u,
            protect_content=True,
            files={kind: (name, raw, mime)},
        )
        if (self.agreed(self.u) or {}).get("media_days") == 0:
            self.unlink_media(token_name)
        return True

    def versions(self, m):
        return [
            dict(
                kind=e["k"],
                telegram=date(e["ts"]),
                received=date(e["received"]),
                text=(
                    (self.tr(MEDIA[dec(e["media"])[0]][1]) + "\n" if e["media"] else "")
                    + dec(e["body"])
                ).strip()
                if e["body"]
                else None,
                event=e["id"],
            )
            for e in self.q("select * from events where msg=%s order by ts,id", m)
        ]

    def records(self, f, word="", kind="", after=None, window=None):
        lo, hi, p = f
        last_t, last_id = after or (hi, 0)
        with self.con.cursor(name="scan") as cur:
            summary = window is not None and not word
            cur.itersize = 6 if summary else 40
            # The history keyboard only needs the latest event, never its body or media.
            cur.execute(
                """select msgs.*,latest.eid,latest.kind from msgs
                join lateral (select id as eid,k as kind from events where msg=msgs.id
                    order by ts desc,id desc limit 1) latest on true
                where u=%s and expiry>%s and t>=%s and t<%s and (%s=0 or p=%s) and (t,id)<(%s,%s)
                and (%s='' or exists(select 1 from events where msg=msgs.id and k=%s))
                order by t desc,id desc"""
                if summary
                else """select * from msgs where u=%s and expiry>%s and t>=%s and t<%s and (%s=0 or p=%s) and (t,id)<(%s,%s)
                and (%s='' or exists(select 1 from events where msg=msgs.id and k=%s)) order by t desc,id desc""",
                (self.u, now(), lo, hi, p, p, last_t, last_id, kind, kind),
            )
            for index, m in enumerate(cur):
                if window is not None:
                    if index >= 400:
                        window["more"] = True
                        break
                    window["last"] = [m["t"], m["id"]]
                if m["expiry"] <= now():
                    continue
                v = [dict(event=m["eid"], kind=m["kind"])] if summary else self.versions(m["id"])
                if not v:
                    continue
                if word and not any(word.casefold() in (e["text"] or "").casefold() for e in v):
                    continue
                yield dict(
                    chat=m["p"],
                    message=m["m"],
                    author=m["author"],
                    name=dec(m["who"]),
                    date=date(m["t"]),
                    status=v[-1]["kind"],
                    versions=v,
                    expiry=m["expiry"],
                )

    def pretty(self, stamp, short=False):
        if not stamp or stamp == "—":
            return "—"
        dt = datetime.strptime(stamp[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
        months = self.tr(
            "янв фев мар апр май июн июл авг сен окт ноя дек|Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec"
        ).split()
        today = datetime.fromtimestamp(now(), UTC).date()
        if short and dt.date() == today:
            return dt.strftime("%H:%M")
        label = f"{dt.day} {months[dt.month - 1]}"
        if short:
            return label
        if dt.year != today.year:
            label += " " + str(dt.year)
        return label + dt.strftime(", %H:%M UTC")

    def person(self, name):
        if not name or name.isdecimal():
            return self.tr("Собеседник|Contact")
        return name.split(" @")[0].strip()[:40] or self.tr("Собеседник|Contact")

    def detail(self, i, meta=False):
        m = self.event(i)
        if not m:
            return self.say("Копия недоступна|Copy unavailable")
        if not self.allowed(self.u):
            return self.show("premium", i)
        v = self.versions(m["id"])
        if not v:
            return self.say("Копия недоступна|Copy unavailable")
        if meta:
            e = next((x for x in v if x["event"] == i), None)
            if not e:
                return self.show("stale")
            text = (
                self.tr("Сведения о сообщении|Message details")
                + "\n\n"
                + dec(m["who"])
                + self.tr("\nID чата · |\nChat ID · ")
                + str(m["p"])
                + self.tr("\nID сообщения · |\nMessage ID · ")
                + str(m["m"])
                + self.tr("\nВ Telegram · |\nTelegram · ")
                + e["telegram"]
                + self.tr("\nПолучено · |\nReceived · ")
                + e["received"]
            )
            self.back = ["detail", i]
            return self.say(text, raw=True, heading=True, expiry=m["expiry"], event_id=i)
        author = self.tr("Вы|You") if m["author"] == self.u else self.person(dec(m["who"]))
        title = "<b>" + escape(author) + "</b>  ·  " + self.pretty(date(m["t"]))
        if v[0]["kind"] != "new":
            title += "\n" + self.tr("Оригинал отсутствует|Original missing")
        parts = [title]
        for e in v:
            label = self.label(e["kind"])
            if e["text"]:
                for start in range(0, len(e["text"]), 260):
                    block = (
                        "<blockquote>" + escape(e["text"][start : start + 260]) + "</blockquote>"
                    )
                    piece = ("\n\n" + label if not start else "") + "\n" + block
                    if len(parts[-1]) + len(piece) > 1900:
                        parts.append("")
                    parts[-1] += piece
            else:
                parts[-1] += "\n\n" + label
        for n, text in enumerate(parts):
            last = n == len(parts) - 1
            self.say(
                text.strip(),
                [("Сведения|Details", ["meta", i])] if last and self.admin else [],
                raw=True,
                rich=True,
                root=not last,
                expiry=m["expiry"],
                event_id=i,
            )

        self.deliver_media(i, manual=True)

    def label(self, k):
        return self.tr(
            {"edit": "✏️ Правка|✏️ Edit", "del": "🗑 Удалено|🗑 Deleted", "new": "Текст|Text"}[k]
        )

    def notify(self, ids, missing, k, group=None):
        rows = [m for i in ids if (m := self.event(i))]
        if not rows:
            return self.say(
                self.label(k) + self.tr(" · копия недоступна| · copy unavailable"),
                raw=True,
                root=True,
            )
        visible = self.allowed(self.u)
        if (
            visible
            and k == "del"
            and 1 < len(rows) <= 12
            and len({(m["p"], m["c"]) for m in rows}) == 1
        ):
            who = dec(rows[0]["who"])
            name = escape(self.person(who))
            n = len(rows)
            body = f'🗑 <b><a href="tg://user?id={rows[0]["p"]}">{name}</a></b>' + self.tr(
                f" удалил(а) {n} "
                + ("сообщения" if n < 5 else "сообщений")
                + f"| deleted {n} messages"
            )
            for m in rows:
                versions = self.versions(m["id"])
                idx = next((i for i, v in enumerate(versions) if v["event"] == m["eid"]), 0)
                if not idx or not versions[idx - 1]["text"]:
                    break
                body += "\n\n<blockquote>" + escape(versions[idx - 1]["text"]) + "</blockquote>"
                if len(body) > 1800:
                    break
            else:
                if missing:
                    body += self.tr("\nЧасть копий недоступна.|\nSome copies unavailable.")
                if all(self.event(m["eid"]) for m in rows):
                    return self.say(
                        body + "\n\n@" + self.name,
                        raw=True,
                        rich=True,
                        root=True,
                        expiry=min(m["expiry"] for m in rows),
                    )
                return
        if visible and len(rows) > 1 and getattr(self, "delivery_link", None):
            # Retry a failed delivery independently of earlier notices.
            for offset, other in enumerate(rows):
                self.job(
                    self.u,
                    ["notify", [other["eid"]], missing if not offset else 0, k],
                    self.delivery_link,
                    delay=offset,
                )
            return
        for m in rows:
            who = dec(m["who"])
            name = escape(self.person(who))
            if " @" in who:
                name += " " + escape("@" + who.rsplit(" @", 1)[1][:32])
            author = f'<b><a href="tg://user?id={m["p"]}">{name}</a></b>'
            header = author + self.tr(
                " изменил(а) сообщение| edited a message"
                if k == "edit"
                else " удалил(а) сообщение| deleted a message"
            )
            header = ("✏️ " if k == "edit" else "🗑 ") + header
            if not visible:
                return self.say(
                    header + self.tr("\n\n🔒 Копия доступна с GOLD|\n\n🔒 Unlock with GOLD"),
                    [("👑 Открыть GOLD|👑 View GOLD", ["premium", m["eid"]])],
                    raw=True,
                    rich=True,
                    root=True,
                    event_id=m["eid"],
                )
            versions = self.versions(m["id"])
            index = next((i for i, v in enumerate(versions) if v["event"] == m["eid"]), None)
            if index is None:
                continue
            before = versions[index - 1]["text"] if index else None
            chunks = []
            if k == "edit":
                if before:
                    chunks.append((self.tr("Было|Before"), before))
                chunks.append(
                    (
                        self.tr("Стало|After"),
                        versions[index]["text"] or self.tr("Без текста|No text"),
                    )
                )
            elif before:
                chunks.append(("", before))
            else:
                chunks.append(("", self.tr("Копия недоступна|Copy unavailable")))
            pair = highlight(before, versions[index]["text"]) if k == "edit" else None
            if pair:
                body = (
                    header
                    + "".join(
                        "\n\n<b>" + label + "</b>\n<blockquote>" + value + "</blockquote>"
                        for (label, _), value in zip(chunks, pair, strict=True)
                    )
                    + "\n\n@"
                    + self.name
                )
                if len(body) < 1950:
                    self.say(
                        body, raw=True, rich=True, root=True, event_id=m["eid"], expiry=m["expiry"]
                    )
                    continue
            pages = [header]
            for label, content in chunks:
                while content:
                    size = min(len(content), 1100)
                    while len(escape(content[:size], quote=False)) > 1200:
                        size //= 2
                    piece = (
                        "\n\n"
                        + (f"<b>{label}</b>\n" if label else "")
                        + "<blockquote>"
                        + escape(content[:size], quote=False)
                        + "</blockquote>"
                    )
                    if len(pages[-1]) + len(piece) > 1850:
                        pages.append(header)
                    pages[-1] += piece
                    content = content[size:]
            pages[-1] += "\n\n@" + self.name
            for body in pages:
                self.say(
                    body, raw=True, rich=True, root=True, event_id=m["eid"], expiry=m["expiry"]
                )
        if missing:
            self.say("Часть сообщений недоступна.|Some messages are unavailable.", root=True)

    def export_ui(self, cmd, *a):
        # The account requesting the export must own the archive, not just
        # have a staff role. Do not accept an owner or recipient from callbacks.
        u = self.u
        if not self.permanent(u) or not self.allowed(u):
            return self.say("Экспорт недоступен|Export unavailable")
        c = self.link(u)
        if not c:
            return self.show("connect")
        if cmd == "export":
            offset = a[0] if a else 0
            if type(offset) is not int or not 0 <= offset <= 10000:
                return self.show("stale")
            rows = list(
                self.q(
                    """select p,who,t from (
                    select m.p,m.who,m.t,
                        row_number() over(partition by m.p order by m.t desc,m.id desc) as rn
                    from msgs m
                    where m.u=%s and m.c=%s and m.p>0 and m.p<>%s and m.expiry>%s
                    and not exists(select 1 from archive_preferences p where p.p=m.p and p.mode='deny')
                ) as recent where rn=1 order by t desc,p limit 7 offset %s""",
                    u,
                    c,
                    u,
                    now(),
                    offset,
                )
            )
            keys = [
                (
                    self.person(dec(r["who"])).replace("|", " ")[:32]
                    + " · "
                    + self.pretty(date(r["t"]), True),
                    ["export_chat", r["p"], c],
                )
                for r in rows[:6]
            ]
            if offset:
                keys.append(("←", ["export", max(0, offset - 6)]))
            if len(rows) == 7 and offset + 6 <= 10000:
                keys.append(("→", ["export", offset + 6]))
            self.back = ["admin"]
            return self.say(
                "Выбери свой диалог для экспорта|Choose your conversation to export"
                if rows
                else "Нет доступных диалогов|No conversations available",
                keys,
                heading=True,
            )

        if len(a) != (2 if cmd == "export_chat" else 3):
            return self.show("stale")
        peer, link = a[:2]
        if type(peer) is not int or not 0 < peer < 2**63 or peer == u or link != c:
            return self.show("stale")
        if cmd == "export_chat":
            self.back = ["export"]
            return self.say(
                "Выбери формат. Файл будет без шифрования: сохранённый текст без вложений, "
                "удалённых сообщений и истории правок. Экспортируй только с разрешения собеседника."
                "|Choose a format. The file is unencrypted: retained text without attachments, "
                "deleted messages or edit history. Export only with the other participant’s permission.",
                [(f.upper(), ["export_send", peer, c, f]) for f in ("txt", "json")],
                grid=[2],
            )

        fmt = a[2]
        if cmd != "export_send" or fmt not in ("txt", "json"):
            return self.show("stale")
        # Serialize export with the same peer opt-out lock used by Store.opt_out.
        self.q("select pg_advisory_xact_lock(%s)", peer)
        if self.link(u) != c or not self.allowed(u) or not self.permanent(u):
            return self.show("stale")
        # A server-side cursor streams the complete snapshot instead of
        # materializing the selected chat or paging with an overall row limit.
        with self.con.cursor(name="export_texts") as cursor:
            cursor.itersize = 128
            cursor.execute(
                """select m.t,m.author,m.expiry,e.body from msgs m
                join events e on e.id=(select candidate.id from events candidate where candidate.msg=m.id
                    order by candidate.ts desc nulls last,candidate.id desc limit 1)
                where m.u=%s and m.c=%s and m.p=%s and m.expiry>%s and m.author in (%s,%s)
                and e.k in ('new','edit') and e.body is not null and e.media is null
                and not exists(select 1 from events old where old.msg=m.id and (old.k='del' or old.media is not null))
                and not exists(select 1 from pending_deletes d where d.u=m.u and d.c=m.c and d.p=m.p and d.m=m.m)
                and not exists(select 1 from archive_preferences p where p.p=m.p and p.mode='deny')
                order by m.t,m.id""",
                (u, c, peer, now(), u, peer),
            )
            return self.send_export_parts(cursor, fmt, u, c)

    def send_export_parts(self, rows, fmt, u, c):
        limit = EXPORT_PART_BYTES
        part = 1
        data = bytearray()

        def framing(final):
            if fmt == "json":
                flag = b"true" if final else b"false"
                return (b'{"part":%d,"final":' % part) + flag + b',"messages":[', b"]}\n"
            return (
                (
                    self.tr("Переписка · время UTC · часть |Conversation · UTC · part ")
                    + str(part)
                    + "\n\n"
                ).encode("utf-8"),
                b"\n",
            )

        def upload(final, expiry):
            if self.link(u) != c or not self.permanent(u) or not self.allowed(u):
                return False
            if expiry <= now():
                return False
            prefix, suffix = framing(final)
            self.send(
                "sendDocument",
                chat_id=u,
                files={"document": (f"toplyte-chat-{part:03d}.{fmt}", prefix + data + suffix)},
            )
            return True

        def stopped():
            return self.say(
                "Экспорт остановлен. Уже отправленные части не образуют полный диалог."
                "|Export stopped. Parts already delivered are not the complete conversation."
                if part > 1
                else "Не удалось отправить экспорт|Could not send export"
            )

        expiry = None
        try:
            for row in rows:
                sender = "owner" if row["author"] == u else "contact"
                stamp, text = date(row["t"]), dec(row["body"])
                if fmt == "json":
                    record = json.dumps(
                        {"time": stamp, "sender": sender, "text": text},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8")
                    sep = b",\n"
                else:
                    label = self.tr("Ты|You" if sender == "owner" else "Собеседник|Contact")
                    record = f"{stamp} · {label}\n{text}".encode("utf-8")
                    sep = b"\n\n"
                prefix, suffix = framing(False)
                if data and len(prefix) + len(data) + len(sep) + len(record) + len(suffix) > limit:
                    if not upload(False, expiry):
                        return stopped()
                    part += 1
                    data.clear()
                    expiry = None
                    prefix, suffix = framing(False)
                if not data and len(prefix) + len(record) + len(suffix) > limit:
                    # Do not silently drop a malformed oversized stored record.
                    return stopped()
                if data:
                    data.extend(sep)
                data.extend(record)
                expiry = row["expiry"] if expiry is None else min(expiry, row["expiry"])
            if not data:
                return self.say("Нет доступных текстов|No text available")
            if not upload(True, expiry):
                return stopped()
        except (APIError, HTTPError):
            return stopped()
        if part > 1:
            return self.say(
                self.tr("Экспорт готов. Частей: |Export complete. Parts: ") + str(part),
                raw=True,
            )

    STATS_MODES = (
        ("stats", "Обзор|Overview"),
        ("heat", "Активность|Activity"),
        ("top", "Топ контактов|Top contacts"),
        ("reply", "Время ответа|Response time"),
    )

    def stats_range(self, f):
        return (
            self.pretty(date(f[0])).split(",")[0]
            + " — "
            + self.pretty(date(f[1] - 1)).split(",")[0]
        )

    def heat_stats(self, lo, hi, p):
        rows = self.q(
            """select extract(hour from to_timestamp(t)) h, extract(dow from to_timestamp(t)) d,
                      count(*) n from msgs
               where u=%s and expiry>%s and t>=%s and t<%s and (%s=0 or p=%s) group by 1,2""",
            self.u,
            now(),
            lo,
            hi,
            p,
            p,
        ).fetchall()
        hours = [0] * 24
        days = [0] * 7
        for row in rows:
            hours[int(row["h"])] += row["n"]
            days[int(row["d"])] += row["n"]
        top = max(hours) or 1
        lines = [
            f"{h:02d} " + "█" * max(1, round(8 * n / top)) + f" {n}"
            for h, n in enumerate(hours)
            if n
        ]
        names = self.tr("Вс Пн Вт Ср Чт Пт Сб|Sun Mon Tue Wed Thu Fri Sat").split()
        week = " · ".join(f"{names[i]} {n}" for i, n in enumerate(days) if n)
        return (
            self.tr("По часам · UTC|By hour · UTC")
            + "\n"
            + "\n".join(lines)
            + self.tr("\n\nПо дням недели|\n\nBy weekday")
            + "\n"
            + (week or "—")
        )

    def top_stats(self, lo, hi, p):
        rows = self.q(
            """select p, count(*) n from msgs
               where u=%s and expiry>%s and t>=%s and t<%s and (%s=0 or p=%s)
               group by p order by n desc,p limit 7""",
            self.u,
            now(),
            lo,
            hi,
            p,
            p,
        ).fetchall()
        if not rows:
            return self.tr("Нет сообщений за период.|No messages in this period.")
        total = sum(row["n"] for row in rows)
        lines = []
        for i, row in enumerate(rows, 1):
            who = self.one(
                "select who from msgs where u=%s and p=%s order by t desc,id desc limit 1",
                self.u,
                row["p"],
            )
            share = row["n"] * 100 // total
            lines.append(f"{i}. {self.person(dec(who['who']))} · {row['n']} · {share}%")
        return "\n".join(lines)

    def reply_stats(self, lo, hi, p):
        row = self.one(
            """with peer as (
                 select id,u,c,p,t from msgs where u=%s and expiry>%s and author<>%s
                   and t>=%s and t<%s and (%s=0 or p=%s)
               ), paired as (
                 select p.id, (select min(m.t) from msgs m
                               where m.u=p.u and m.c=p.c and m.author=m.u and m.t>p.t) - p.t d
                 from peer p
               )
               select count(*) total, count(*) filter (where d<=86400) answered,
                      avg(d) filter (where d<=86400) avg_d,
                      percentile_cont(0.5) within group (order by d) median
               from paired""",
            self.u,
            now(),
            self.u,
            lo,
            hi,
            p,
            p,
        )
        total = row["total"]
        if not total:
            return self.tr("Нет сообщений за период.|No messages in this period.")
        answered = row["answered"] or 0
        share = answered * 100 // total
        return "\n".join(
            self.tr(k) + "   " + v
            for k, v in [
                ("Сообщений собеседника|Peer messages", str(total)),
                ("С ответом|Answered", f"{answered} · {share}%"),
                ("Среднее время|Average", human(row["avg_d"])),
                ("Медиана|Median", human(row["median"])),
            ]
        )

    def stats_report(self, mode, f, offset=0):
        lo, hi, p = f
        self.back = ["view", "stats", f]
        if mode == "weeks":
            end = now() + 1
            counts = self.one(
                """select count(*) filter(where ts>=%s) recent,count(*) filter(where ts<%s) previous
               from msgs join events on msg=msgs.id where u=%s and expiry>%s and k='new'
               and ts>=%s and ts<%s and (%s=0 or p=%s)""",
                end - 7 * D,
                end - 7 * D,
                self.u,
                now(),
                end - 14 * D,
                end,
                p,
                p,
            )
            x, y = counts["recent"], counts["previous"]
            return self.say(
                self.tr("Сообщения за последние 7 дней|Messages in last 7 days")
                + f" · {x}"
                + self.tr("\nПредыдущие 7 дней|\nPrevious 7 days")
                + f" · {y} ({x - y:+d})",
                raw=True,
            )
        rows = self.q(
            """select p chat_id,count(*) filter(where k='new' and author=p) incoming,
             count(*) filter(where k='new' and author=u) outgoing,count(*) filter(where k='edit') edits,count(*) filter(where k='del') deleted
             from msgs join events on msg=msgs.id where u=%s and expiry>%s and coalesce(ts,received)>=%s and coalesce(ts,received)<%s and (%s=0 or p=%s) group by p order by p limit %s offset %s""",
            self.u,
            now(),
            lo,
            hi,
            p,
            p,
            9 if mode == "peers" else None,
            offset,
        ).fetchall()
        if mode == "peers":
            buttons = [
                (
                    f"{r['chat_id']} · ↓ {r['incoming']}  ↑ {r['outgoing']}",
                    ["view", "stats", [lo, hi, r["chat_id"]]],
                )
                for r in rows[:8]
            ]
            if offset:
                buttons.append(("←", ["view", "peers", f, offset - 8]))
            if len(rows) > 8:
                buttons.append(("→", ["view", "peers", f, offset + 8]))
            return self.say(
                "По чатам · ↓ получено ↑ отправлено|By chat · ↓ received ↑ sent"
                if rows
                else "Нет сообщений|No messages",
                buttons,
                heading=True,
            )
        if mode == "csv":
            import csv
            import io

            output = io.StringIO()
            writer = csv.DictWriter(
                output, fieldnames=["chat_id", "incoming", "outgoing", "edits", "deleted"]
            )
            writer.writeheader()
            writer.writerows(rows)
            data = output.getvalue()
        else:
            data = json.dumps(rows)
        return self.send(
            "sendDocument",
            chat_id=self.u,
            protect_content=True,
            files={"document": (f"stats-{lo}-{hi}.{mode}", data.encode())},
        )

    def stats_view(self, mode, f):
        if not self.allowed(self.u):
            return self.show("premium")
        lo, hi, p = f
        if mode == "heat":
            body = self.heat_stats(lo, hi, p)
        elif mode == "top":
            body = self.top_stats(lo, hi, p)
        elif mode == "reply":
            body = self.reply_stats(lo, hi, p)
        else:
            return self.browse("view", "stats", f)
        if p:
            self.back = ["peer", p]
        title = self.tr(
            "Статистика чата|Chat stats" if p else "Личная статистика|Personal statistics"
        )
        title += " · " + self.tr(dict(self.STATS_MODES)[mode]) + "\n" + self.stats_range(f)
        return self.say(
            title
            + "\n\n"
            + body
            + self.tr("\n\nПо сохранённым событиям · UTC|\n\nRetained events · UTC"),
            [(label, ["view", name, f]) for name, label in self.STATS_MODES if name != mode]
            + [
                (label, ["view", mode, [now() // D * D - (days - 1) * D, now() + 1, p]])
                for days, label in [
                    (1, "Сегодня|Today"),
                    (7, "Неделя|Week"),
                    (30, "30 дней|30 days"),
                ]
            ],
            grid=[3],
            raw=True,
            heading=True,
        )

    def browse(self, cmd, *a):
        if cmd == "meta":
            return self.detail(*a, meta=True)
        if cmd == "detail":
            return self.detail(*a)
        if not self.allowed(self.u):
            return self.show("premium")
        if cmd in ("export", "export_chat", "export_send"):
            return self.export_ui(cmd, *a)
        if cmd in ("file", "queue") or (cmd in ("view", "range") and a[:1] == ("export",)):
            # Old buttons and queued jobs must not bypass the new selection.
            return (
                self.say("Открой экспорт заново|Open export again")
                if self.permanent(self.u)
                else None
            )
        if cmd == "search":
            return self.ask("query", "Введите фразу|Enter phrase")
        if cmd == "range":
            return self.ask(
                "period",
                "С и по включительно, UTC. ID чата необязателен|Inclusive UTC dates, optional chat ID",
                *a,
                example="2026-01-01 2026-01-31",
            )
        if cmd == "history":
            return self.show("chats")
        if cmd == "stats":
            start = now() // D * D - 29 * D
            return self.browse("view", cmd, [start, now() + 1, 0])
        if cmd == "view":
            if a[0] == "peers":
                return self.stats_report(*a)
            mode, f = a
            if mode in ("csv", "json", "weeks"):
                return self.stats_report(mode, f)
            if mode == "history":
                return self.browse("list", f, "", "", 0)
            if mode in ("heat", "top", "reply"):
                return self.stats_view(mode, f)
            lo, hi, p = f
            r = self.one(
                """select count(distinct p) chats,count(*) filter(where k='new' and author=p) incoming,count(*) filter(where k='new' and author=u) outgoing,count(*) filter(where k='edit') edits,count(*) filter(where k='del') deleted from msgs join events on msg=msgs.id where u=%s and expiry>%s and coalesce(ts,received)>=%s and coalesce(ts,received)<%s and (%s=0 or p=%s)""",
                self.u,
                now(),
                lo,
                hi,
                p,
                p,
            )
            weekly = bool(self.val("select 1 from weekly where u=%s", self.u))
            if p:
                self.back = ["peer", p]
            return self.say(
                self.tr(
                    "Статистика чата|Chat stats" if p else "Личная статистика|Personal statistics"
                )
                + " · "
                + (
                    self.tr("Сегодня|Today")
                    if lo == now() // D * D and hi <= now() + 1
                    else self.pretty(date(lo)).split(",")[0]
                    + " — "
                    + self.pretty(date(hi - 1)).split(",")[0]
                )
                + "\n\n"
                + "\n".join(
                    self.tr(k) + "   " + str(v)
                    for k, v in zip(
                        [
                            "Чаты|Chats",
                            "Получено|Received",
                            "Отправлено|Sent",
                            "Правки|Edits",
                            "Удалено|Deleted",
                        ],
                        r.values(),
                        strict=True,
                    )
                )
                + self.tr("\n\nПо сохранённым событиям · UTC|\n\nRetained events · UTC"),
                [(label, ["view", name, [lo, hi, p]]) for name, label in self.STATS_MODES[1:]]
                + [
                    (label, ["view", key, f])
                    for key, label in (
                        ("weeks", "Сравнить недели|Compare weeks"),
                        ("csv", "CSV"),
                        ("json", "JSON"),
                    )
                ]
                + ([] if p else [("По чатам|By chat", ["view", "peers", f])])
                + [
                    (label, ["view", "stats", [now() // D * D - (days - 1) * D, now() + 1, p]])
                    for days, label in [
                        (1, "Сегодня|Today"),
                        (7, "Неделя|Week"),
                        (30, "30 дней|30 days"),
                    ]
                ]
                + (
                    []
                    if p
                    else [
                        (
                            "Отключить отчёт|Disable digest"
                            if weekly
                            else "Отчёт по воскресеньям|Sunday digest",
                            ["weekly", not weekly],
                        )
                    ]
                ),
                grid=[3],
                raw=True,
                heading=True,
            )
        f, word, k, page = a
        if f[2]:
            self.back = ["chats"]
        stack = page or []
        window = {}
        records = []
        for item in self.records(f, word, k, stack[-1] if stack else None, window):
            records.append(item)
            if len(records) == 5:
                boundary = window["last"]
            if len(records) == 6:
                break
        buttons = [
            (
                {"new": "💬", "edit": "✏️", "del": "🗑"}[r["status"]]
                + "  "
                + self.person(r["name"]).replace("|", " ")[:19]
                + "  ·  "
                + self.pretty(r["date"], True),
                ["detail", r["versions"][-1]["event"]],
            )
            for r in records[:5]
        ]
        if not self.allowed(self.u):
            return self.show("premium")
        if stack:
            buttons.append(("←", ["list", f, word, k, stack[:-1]]))
        if len(records) > 5 or window.get("more"):
            pos = boundary if len(records) > 5 else window["last"]
            buttons.append(("→", ["list", f, word, k, stack[-19:] + [pos]]))
        self.say(
            "История|History"
            if records
            else (
                "Продолжить поиск →|Continue search →"
                if window.get("more")
                else "История пока пуста\n\nЗдесь появятся сообщения из подключённых чатов.|No history yet\n\nMessages from connected chats will appear here."
            ),
            buttons
            + (
                [
                    (
                        "Статистика чата|Chat stats",
                        ["view", "stats", [now() - 30 * D, now() + 1, f[2]]],
                    )
                ]
                if f[2]
                else []
            )
            + (
                []
                if not self.admin
                else [
                    (s, ["list", f, word, v, 0])
                    for s, v in [
                        ("Правки|Edits", "edit"),
                        ("Удаления|Deletions", "del"),
                        ("Все|All", ""),
                    ]
                ]
            ),
            grid=[1] * min(len(records), 5)
            + ([len(buttons) - min(len(records), 5)] if len(buttons) > min(len(records), 5) else [])
            + ([1] if f[2] else [])
            + [3],
            heading=True,
        )
