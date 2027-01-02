"""Read-only web panel for the message archive.

The owner (``PANEL_OWNER_ID`` from ``ADMIN_IDS``) reads every connected
account. Nothing is written: only SELECTs inside a read-only transaction.
Authentication is the signed Telegram Mini App launch data; the token lives
in the request body and expires after 30 minutes.
"""

import hashlib
import hmac
import html
import json
import logging
import mimetypes
import os
import time
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qsl

from cryptography.fernet import InvalidToken

from core import LOCAL, MEDIA, D, admin_ids, api, day_start, db, dec, media_bytes, now

logger = logging.getLogger("panel")
ROOT = Path(__file__).with_name("panel")
STATIC = {
    "index.html",
    "app.js",
    "style.css",
    "pattern.svg",
    "icons.svg",
    "inter-cyrillic-wght-normal.woff2",
    "inter-latin-wght-normal.woff2",
}
PAGE = 60
CHATS_PAGE = 60
SEARCH_PAGE = 40
SEARCH_SCAN = 20000
SEARCH_SECONDS = 3.0
EXPORT_LIMIT = 5000
EXPORT_MSGS = 2000
SEARCH_KINDS = (
    "all",
    "media",
    "text",
    "photo",
    "video",
    "video_note",
    "voice",
    "edited",
    "deleted",
)
MAX_BEFORE = 2**63 - 1
RATE_WINDOW = 60
RATE_REQUESTS = 240
VIEWABLE = (
    "image/jpeg",
    "image/png",
    "image/webp",
    "video/mp4",
    "audio/ogg",
    "audio/opus",
    "video/webm",
)
KINDS_RU = {
    "photo": "Фото",
    "video": "Видео",
    "video_note": "Кружок",
    "voice": "Голосовое",
    "sticker": "Стикер",
}


class TooMany(Exception):
    """The caller exceeded the request budget for this minute."""


def authorized(raw):
    if not isinstance(raw, str) or not raw or len(raw) > 8192:
        return False
    try:
        pairs = parse_qsl(raw, strict_parsing=True, keep_blank_values=True, max_num_fields=32)
        fields = dict(pairs)
        if len(pairs) != len(fields):
            return False
        signature = fields.pop("hash")
        text = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
        key = hmac.digest(b"WebAppData", os.environ["BOT_TOKEN"].encode(), "sha256")
        return hmac.compare_digest(
            signature, hmac.new(key, text.encode(), hashlib.sha256).hexdigest()
        ) and _owner(fields)
    except (KeyError, TypeError, ValueError):
        return False


def _owner(fields):
    uid = json.loads(fields["user"])["id"]
    return (
        type(uid) is int
        and str(uid) == os.environ["PANEL_OWNER_ID"]
        and uid in admin_ids(os.environ["ADMIN_IDS"])
        and 0 <= now() - int(fields["auth_date"]) < 1800
    )


def read(blob):
    """Decrypt a stored value; a damaged row must not break the whole page."""
    if not blob:
        return None
    try:
        return dec(blob)
    except (InvalidToken, TypeError, ValueError):
        return None


def peer(blob, fallback):
    name = read(blob)
    return name.strip() if isinstance(name, str) and name.strip() else fallback


def label(uid, username):
    username = read(username)
    return "@" + username if isinstance(username, str) and username else "ID " + str(uid)


def summary(row):
    media = read(row["media"]) if row["media"] else None
    text = read(row["body"])
    item = dict(
        id=row["id"],
        t=row["t"],
        out=row["author"] == row["u"],
        text=text if isinstance(text, str) else "",
        kind=media[0] if isinstance(media, list) and media else "",
        locked=bool(isinstance(media, list) and len(media) > 2 and media[2]),
    )
    if row.get("expiry") is not None:
        item["expiry"] = row["expiry"]
    return item


def integer(data, key, *, lo=0, hi=MAX_BEFORE, default=None, required=False):
    value = data.get(key)
    if value is None:
        if required:
            raise ValueError
        return default
    if type(value) is not int or not lo <= value <= hi:
        raise ValueError
    return value


def account(con, data):
    uid = integer(data, "u", lo=1, hi=MAX_BEFORE - 1, required=True)
    if not con.execute("select 1 from users where u=%s", (uid,)).fetchone():
        raise LookupError
    return uid


# ---------------------------------------------------------------- directory


def directory(con):
    """Every registered account with directory metadata only, never message text."""
    t = now()
    rows = con.execute(
        """
        with activity as (
            select m.u, max(m.t) latest, count(distinct m.p) chats,
                count(*) filter (where m.author=m.u and m.t between %s and %s
                    and exists(select 1 from events e where e.msg=m.id and e.k='new')) sent
            from msgs m where m.expiry>%s group by m.u
        )
        select u.u, u.joined, u.blocked, h.username, act.latest,
               coalesce(act.chats,0) chats, coalesce(act.sent,0) sent,
               l.c is not null connected
        from users u
        left join handles h on h.u=u.u
        left join activity act on act.u=u.u
        left join links l on l.u=u.u and l.active
        order by act.latest desc nulls last, u.joined desc, u.u
    """,
        (day_start(t), t, t),
    )
    return [dict(row, username=None, name=label(row["u"], row.pop("username"))) for row in rows]


# ------------------------------------------------------------------- chats


CHAT_COLUMNS = "m.id, m.u, m.p, m.author, m.t, m.who, m.expiry"


def chat_item(row):
    item = summary(row)
    item["text"] = item["text"][:110]
    item["p"] = row["p"]
    item["n"] = row["n"]
    item["name"] = peer(row["who"], "ID " + str(row["p"]))
    return item


def chats(con, u, limit=CHATS_PAGE):
    rows = con.execute(
        f"""
        select r.*, v.body, v.media from (
            select distinct on (m.p) {CHAT_COLUMNS},
                   count(*) over (partition by m.p) n
            from msgs m where m.expiry>%s and m.u=%s
            order by m.p, m.t desc, m.id desc
        ) r left join lateral (select e.body, e.media from events e where e.msg=r.id
            and e.k!='del' order by e.ts desc nulls last, e.id desc limit 1) v on true
        order by r.t desc, r.id desc limit %s""",
        (now(), u, limit + 1),
    ).fetchall()
    total = con.execute(
        "select count(distinct p) n from msgs where u=%s and expiry>%s", (u, now())
    ).fetchone()["n"]
    return dict(
        items=[chat_item(row) for row in rows[:limit]],
        total=total,
        more=len(rows) > limit,
    )


def chat_one(con, u, p):
    """One dialogue by its peer id: a search hit may point outside the first page."""
    row = con.execute(
        f"""
        select r.*, v.body, v.media from (
            select distinct on (m.p) {CHAT_COLUMNS},
                   count(*) over (partition by m.p) n
            from msgs m where m.expiry>%s and m.u=%s and m.p=%s
            order by m.p, m.t desc, m.id desc
        ) r left join lateral (select e.body, e.media from events e where e.msg=r.id
            and e.k!='del' order by e.ts desc nulls last, e.id desc limit 1) v on true""",
        (now(), u, p),
    ).fetchone()
    if not row:
        raise LookupError
    return chat_item(row)


# ----------------------------------------------------------------- history


def page(con, u, p, *, before=None, after=None, limit=PAGE):
    """Newest-first page of live messages with their latest surviving version."""
    clause, extra = "", ()
    if before is not None:
        clause, extra = "and id<%s", (before,)
    elif after is not None:
        clause, extra = "and id>%s", (after,)
    return con.execute(
        f"""
        select m.id, m.u, m.p, m.author, m.t, m.who, m.expiry, v.body, v.media,
            exists(select 1 from events x where x.msg=m.id and x.k='edit') edited,
            exists(select 1 from events x where x.msg=m.id and x.k='del') deleted
        from (select * from msgs where expiry>%s and u=%s and p=%s {clause}
              order by id desc limit %s) m
        left join lateral (select e.body, e.media from events e where e.msg=m.id
            and e.k!='del' order by e.ts desc nulls last, e.id desc limit 1) v on true
        order by m.id desc""",
        (now(), u, p, *extra, limit),
    ).fetchall()


def page_item(row):
    return dict(summary(row), edited=row["edited"], deleted=row["deleted"])


def history(con, u, p, *, before=None, after=None, around=None):
    """A page of messages. ``around`` returns the hit plus its older neighbours."""
    if around is not None:
        half = PAGE // 2
        older = page(con, u, p, before=around + 1, limit=half + 1)
        newer = page(con, u, p, after=around, limit=half + 1)
        rows = sorted(older[:half] + newer[:half], key=lambda row: row["id"], reverse=True)
        return dict(items=[page_item(row) for row in rows], more=len(older) > half)
    if after is not None:
        rows = page(con, u, p, after=after, limit=PAGE)
        return dict(items=[page_item(row) for row in rows], more=False)
    rows = page(con, u, p, before=before, limit=PAGE + 1)
    return dict(items=[page_item(row) for row in rows[:PAGE]], more=len(rows) > PAGE)


# ------------------------------------------------------------------- media


def media_ref(con, u, p, mid):
    """An ordinary Telegram reference. Protected captures stay on the bot."""
    row = con.execute(
        """
        select v.media from (select m.id from msgs m
            where m.expiry>%s and m.u=%s and m.p=%s and m.id=%s) m
        left join lateral (select e.media from events e where e.msg=m.id
            and e.k!='del' and e.media is not null
            order by e.ts desc nulls last,e.id desc limit 1) v on true
    """,
        (now(), u, p, mid),
    ).fetchone()
    media = read(row["media"]) if row and row["media"] else None
    if not isinstance(media, list) or len(media) < 2 or media[0] not in MEDIA:
        raise LookupError
    if not isinstance(media[1], str) or not media[1]:
        raise LookupError
    if len(media) > 2 and media[2]:
        # Captured view-once files stay in the encrypted local cache.
        raise LookupError
    return media[0], media[1]


# ------------------------------------------------------------------ search


def matches(item, edited, deleted, kind, needle):
    if kind in ("edited", "deleted"):
        if not (edited if kind == "edited" else deleted):
            return False
    elif kind == "media":
        if not item["kind"]:
            return False
    elif kind == "text":
        if item["kind"]:
            return False
    elif kind != "all" and item["kind"] != kind:
        return False
    return needle in item["text"].casefold()


def snippet(text, needle):
    """A short window around the first match plus its position inside it."""
    if not needle:
        return text[:200], None
    at = text.casefold().find(needle)
    if at < 0:
        return text[:200], None
    start, end = max(0, at - 90), min(len(text), at + len(needle) + 130)
    body = ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
    # Case folding can change lengths, so locate the match in the snippet itself.
    hit = body.casefold().find(needle)
    return body, [hit, len(needle)] if hit >= 0 else None


def windows(data):
    u, p = integer(data, "u", default=0), integer(data, "p", default=0)
    lo, hi = integer(data, "lo", default=0), integer(data, "hi", default=MAX_BEFORE)
    if lo > hi:
        raise ValueError
    return u, p, lo, hi


def scan(data):
    """Validate the search request and return the scan parameters."""
    word = data.get("q")
    if word is None:
        word = ""
    if not isinstance(word, str) or len(word.strip()) > 200:
        raise ValueError
    needle = word.strip().casefold()
    kind = data.get("kind") or "all"
    if kind not in SEARCH_KINDS or (not needle and kind == "all"):
        raise ValueError
    after = data.get("after") or [MAX_BEFORE, MAX_BEFORE]
    if (
        not isinstance(after, (list, tuple))
        or len(after) != 2
        or any(type(v) is not int or not 0 < v <= MAX_BEFORE for v in after)
    ):
        raise ValueError
    return needle, kind, windows(data), after


def search(con, data):
    """Scan the encrypted archive in bounded steps; the phrase never leaves the server."""
    needle, kind, (u, p, lo, hi), after = scan(data)
    items, cursor = [], None
    scanned, more = 0, False
    deadline = clock() + SEARCH_SECONDS
    with con.cursor(name="find") as cur:
        cur.itersize = 500
        cur.execute(
            """select m.id, m.u, m.p, m.t, m.author, m.who, m.expiry, v.body, v.media,
                h.username,
                exists(select 1 from events x where x.msg=m.id and x.k='edit') edited,
                exists(select 1 from events x where x.msg=m.id and x.k='del') deleted
            from msgs m
            left join handles h on h.u=m.u
            left join lateral (select e.body, e.media from events e where e.msg=m.id
                and e.k!='del' order by e.ts nulls last, e.id desc limit 1) v on true
            where m.expiry>%s and (m.t,m.id)<(%s,%s)
                and m.t>=%s and m.t<%s and (%s=0 or m.u=%s) and (%s=0 or m.p=%s)
            order by m.t desc,m.id desc""",
            (now(), after[0], after[1], lo, hi, u, u, p, p),
        )
        for row in cur:
            scanned += 1
            cursor = [row["t"], row["id"]]
            item = summary(row)
            if matches(item, row["edited"], row["deleted"], kind, needle):
                body, hl = snippet(item["text"], needle)
                items.append(
                    dict(
                        item,
                        text=body,
                        hl=hl,
                        u=row["u"],
                        p=row["p"],
                        chat=peer(row["who"], "ID " + str(row["p"])),
                        account=label(row["u"], row["username"]),
                        edited=row["edited"],
                        deleted=row["deleted"],
                    )
                )
                if len(items) >= SEARCH_PAGE:
                    more = True
                    break
            if scanned >= SEARCH_SCAN or clock() > deadline:
                more = True
                break
    return dict(items=items, more=more, after=cursor if more else None)


# ------------------------------------------------------------------- stats


def scope(u, p):
    return "m.u=%s and m.expiry>%s and (%s=0 or m.p=%s)", (u, now(), p, p)


def stats(con, u, p, days):
    days = integer({"d": days}, "d", lo=1, hi=365, default=30)
    lo = day_start(now()) - (days - 1) * D
    hi = now() + 1
    where, par = scope(u, p)
    overview = con.execute(
        f"""select count(distinct m.p) chats,
            count(*) filter (where e.k='new' and m.author=m.p) incoming,
            count(*) filter (where e.k='new' and m.author=m.u) outgoing,
            count(*) filter (where e.k='edit') edits,
            count(*) filter (where e.k='del') deleted
        from msgs m join events e on e.msg=m.id
        where {where} and coalesce(e.ts,e.received)>=%s and coalesce(e.ts,e.received)<%s""",
        (*par, lo, hi),
    ).fetchone()
    heat = con.execute(
        f"""select extract(hour from to_timestamp(m.t) at time zone interval '+03:00') h,
                   extract(dow from to_timestamp(m.t) at time zone interval '+03:00') d,
                   count(*) n
            from msgs m where {where} and m.t>=%s and m.t<%s group by 1,2""",
        (*par, lo, hi),
    ).fetchall()
    hours, weekdays = [0] * 24, [0] * 7
    for row in heat:
        hours[int(row["h"])] += row["n"]
        weekdays[int(row["d"])] += row["n"]
    top = con.execute(
        f"""select m.p, count(*) n from msgs m where {where} and m.t>=%s and m.t<%s
            group by m.p order by n desc, m.p limit 7""",
        (*par, lo, hi),
    ).fetchall()
    total = sum(row["n"] for row in top)
    people = []
    for row in top:
        who = con.execute(
            "select who from msgs where u=%s and p=%s order by t desc,id desc limit 1",
            (u, row["p"]),
        ).fetchone()
        people.append(
            dict(
                p=row["p"],
                name=peer(who["who"], "ID " + str(row["p"])) if who else "ID " + str(row["p"]),
                n=row["n"],
                share=row["n"] * 100 // total if total else 0,
            )
        )
    reply = con.execute(
        """with peer as (
                select m.id, m.u, m.p, m.t from msgs m
                where m.expiry>%s and m.u=%s and m.author<>m.u and (%s=0 or m.p=%s)
                  and m.t>=%s and m.t<%s
              ), paired as (
                select p.id, (select min(m.t) from msgs m
                              where m.u=p.u and m.p=p.p and m.author=m.u and m.t>p.t) - p.t d
                from peer p
              )
              select count(*) total, count(*) filter (where d<=86400) answered,
                     avg(d) filter (where d<=86400) avg_d,
                     percentile_cont(0.5) within group (order by d) median
              from paired""",
        (now(), u, p, p, lo, hi),
    ).fetchone()
    asked = reply["total"] or 0
    return dict(
        days=days,
        lo=lo,
        hi=hi,
        overview=dict(overview),
        hours=hours,
        weekdays=weekdays,
        top=people,
        reply=dict(
            total=asked,
            answered=reply["answered"] or 0,
            share=(reply["answered"] * 100 // asked) if asked else 0,
            avg=int(reply["avg_d"]) if reply["avg_d"] is not None else None,
            median=int(reply["median"]) if reply["median"] is not None else None,
        ),
    )


def dashboard(con):
    """Message totals for the last day, week and month of every account."""
    t = now()
    today = day_start(t)
    week, month = today - 6 * D, today - 29 * D
    rows = con.execute(
        """select m.u, h.username,
            count(*) filter (where m.t>=%s) day_today,
            count(*) filter (where m.t>=%s) day_week,
            count(*) filter (where m.t>=%s) day_month,
            count(*) filter (where m.t>=%s and m.author=m.u) sent_today,
            count(distinct m.p) filter (where m.t>=%s) chats,
            max(m.t) latest
        from msgs m left join handles h on h.u=m.u
        where m.expiry>%s group by m.u, h.username order by day_month desc, m.u""",
        (today, week, month, today, month, t),
    ).fetchall()
    items = [
        dict(
            today=row["day_today"],
            week=row["day_week"],
            month=row["day_month"],
            sent_today=row["sent_today"],
            chats=row["chats"],
            latest=row["latest"],
            u=row["u"],
            username=None,
            name=label(row["u"], row.pop("username")),
        )
        for row in rows
    ]
    keys = ("today", "week", "month", "sent_today", "chats")
    return dict(items=items, totals={key: sum(item[key] for item in items) for key in keys})


# ------------------------------------------------------------------ export


def human(seconds):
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


def stamp(t):
    return datetime.fromtimestamp(t, LOCAL).strftime("%d.%m.%Y %H:%M") if t else "—"


def export_chat(con, u, p):
    """A self-contained HTML copy of one dialogue, newest last."""
    rows = con.execute(
        """select m.id, m.u, m.p, m.author, m.t, m.who, m.expiry, v.body, v.media,
            exists(select 1 from events x where x.msg=m.id and x.k='edit') edited,
            exists(select 1 from events x where x.msg=m.id and x.k='del') deleted
        from (select * from msgs where expiry>%s and u=%s and p=%s
              order by id desc limit %s) m
        left join lateral (select e.body, e.media from events e where e.msg=m.id
            and e.k!='del' order by e.ts nulls last, e.id desc limit 1) v on true
        order by m.id""",
        (now(), u, p, EXPORT_MSGS),
    ).fetchall()
    if not rows:
        raise LookupError
    name = peer(rows[-1]["who"], "ID " + str(p))
    row = con.execute("select username from handles where u=%s", (u,)).fetchone()
    owner = label(u, row["username"] if row else None)
    lines = []
    previous = ""
    for row in rows:
        item = page_item(row)
        current = day_mark(item["t"])
        if current != previous:
            lines.append(f"<h2>{html.escape(current)}</h2>")
            previous = current
        marks = []
        if item["kind"]:
            marks.append(KINDS_RU.get(item["kind"], item["kind"]))
        if item["edited"]:
            marks.append("изменено")
        if item["deleted"]:
            marks.append("удалено")
        note = f" <i>[{html.escape(', '.join(marks))}]</i>" if marks else ""
        body = html.escape(item["text"]).replace("\n", "<br>")
        lines.append(
            f'<p class="{"out" if item["out"] else "in"}">'
            f"<b>{html.escape('Вы' if item['out'] else name)}</b> "
            f"<time>{stamp(item['t'])}</time>{note}<br>{body}</p>"
        )
    document = (
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        f"<title>{html.escape(name)}</title><style>"
        "body{font:14px/1.5 system-ui,sans-serif;max-width:760px;margin:24px auto;padding:0 16px;"
        "color:#202333;background:#f6f7fc}h2{font-size:13px;color:#82869a;text-align:center}"
        "p{padding:10px 14px;border-radius:14px;background:#fff;margin:8px 0;white-space:normal}"
        "p.out{background:#efedff;margin-left:12%}p.in{margin-right:12%}"
        "time,i{font-size:12px;color:#82869a;font-style:normal}i{margin-left:6px}"
        "</style></head><body>"
        f"<h1>{html.escape(name)}</h1>"
        f"<p><b>Аккаунт:</b> {html.escape(owner)} · <b>ID диалога:</b> {p} · "
        f"<b>Сообщений:</b> {len(rows)}</p>" + "".join(lines) + "</body></html>"
    )
    return "text/html; charset=utf-8", document.encode()


def day_mark(t):
    return datetime.fromtimestamp(t, LOCAL).strftime("%d.%m.%Y")


def export_search(con, data):
    """Search results as CSV, scanned with the same rules as the live search."""
    needle, kind, (u, p, lo, hi), _ = scan(dict(data, after=[MAX_BEFORE, MAX_BEFORE]))
    lines = ["Аккаунт;Диалог;Дата;Тип;Изменено;Удалено;Сообщение"]
    with con.cursor(name="export") as cur:
        cur.itersize = 500
        cur.execute(
            """select m.id, m.u, m.p, m.t, m.author, m.who, m.expiry, v.body, v.media,
                h.username,
                exists(select 1 from events x where x.msg=m.id and x.k='edit') edited,
                exists(select 1 from events x where x.msg=m.id and x.k='del') deleted
            from msgs m
            left join handles h on h.u=m.u
            left join lateral (select e.body, e.media from events e where e.msg=m.id
                and e.k!='del' order by e.ts nulls last, e.id desc limit 1) v on true
            where m.expiry>%s and m.t>=%s and m.t<%s and (%s=0 or m.u=%s) and (%s=0 or m.p=%s)
            order by m.t desc,m.id desc""",
            (now(), lo, hi, u, u, p, p),
        )
        for row in cur:
            item = summary(row)
            if not matches(item, row["edited"], row["deleted"], kind, needle):
                continue
            cells = [
                label(row["u"], row["username"]),
                peer(row["who"], "ID " + str(row["p"])),
                stamp(item["t"]),
                KINDS_RU.get(item["kind"], "—"),
                "да" if row["edited"] else "",
                "да" if row["deleted"] else "",
                item["text"],
            ]
            lines.append(";".join('"' + cell.replace('"', '""') + '"' for cell in cells))
            if len(lines) > EXPORT_LIMIT:
                break
    body = "\ufeff" + "\r\n".join(lines) + "\r\n"
    return "text/csv; charset=utf-8", body.encode()


# ------------------------------------------------------------------- query


def query(con, data):
    op = data.get("op")
    if op == "directory":
        return directory(con)
    if op == "dashboard":
        return dashboard(con)
    if op == "search":
        return search(con, data)
    if op == "avatar":
        uid = integer(data, "u", lo=1, hi=MAX_BEFORE - 1, required=True)
        if not con.execute("select 1 from users where u=%s", (uid,)).fetchone():
            raise LookupError
        return uid
    u = account(con, data)
    if op == "chats":
        return chats(con, u, integer(data, "limit", lo=1, hi=500, default=CHATS_PAGE))
    if op == "stats":
        return stats(con, u, integer(data, "p", default=0), data.get("days", 30))
    p = integer(data, "p", lo=1, hi=MAX_BEFORE - 1, required=True)
    if op == "chat":
        return chat_one(con, u, p)
    if op == "history":
        before = integer(data, "before", lo=1)
        after = integer(data, "after", lo=0)
        around = integer(data, "around", lo=1)
        if sum(value is not None for value in (before, after, around)) > 1:
            raise ValueError
        return history(con, u, p, before=before, after=after, around=around)
    if op == "media":
        return media_ref(con, u, p, integer(data, "id", lo=1, required=True))
    raise ValueError


# Keep only small public Telegram profile thumbnails in worker memory, never on disk.
@lru_cache(maxsize=128)
def thumbnail(uid, hour):
    photos = api("getUserProfilePhotos", user_id=uid, limit=1)["photos"]
    if not photos or not photos[0]:
        return b""
    photo = min(photos[0], key=lambda f: f["width"] * f["height"])
    if photo.get("file_size", 0) > 256 * 1024:
        return b""
    raw, mime, _ = media_bytes(api, dict(ref=photo["file_id"], saved=False), None)
    return raw if mime == "image/jpeg" and len(raw) <= 256 * 1024 else b""


_budget: dict[str, list[int]] = {}
_seen: dict[str, int] = {}


def clock():
    return time.monotonic()


def allow(key):
    """A small budget per minute: a leaked token or a noisy client cannot hammer the DB."""
    minute = int(clock() // RATE_WINDOW)
    used = _budget.get(key)
    if used is None or used[0] != minute:
        if len(_budget) > 1024:
            _budget.clear()
        used = _budget[key] = [minute, 0]
    used[1] += 1
    return used[1] <= RATE_REQUESTS


def note_login(session, client):
    """Record the owner's session in the service log once per minute."""
    minute = int(clock() // 60)
    if _seen.get(session) != minute:
        if len(_seen) > 512:
            _seen.clear()
        _seen[session] = minute
        logger.info("panel login session=%s client=%s", session[:12], client)


def client_ip(env):
    raw = env.get("HTTP_X_REAL_IP") or env.get("REMOTE_ADDR") or "?"
    return str(raw).split(",")[0].strip()[:64]


def serve(env):
    path = env["PATH_INFO"].removeprefix("/") or "index.html"
    if env["REQUEST_METHOD"] == "GET" and path in STATIC:
        body = (ROOT / path).read_bytes()
        return mimetypes.guess_type(path)[0] or "application/octet-stream", body, {}
    if path != "api" or env["REQUEST_METHOD"] != "POST":
        raise LookupError
    if (
        not env.get("HTTP_ORIGIN")
        or env["HTTP_ORIGIN"] != os.environ["PANEL_URL"]
        or env.get("CONTENT_TYPE") != "application/json"
    ):
        raise PermissionError
    ip = client_ip(env)
    if not allow("ip:" + ip):
        raise TooMany
    size = int(env.get("CONTENT_LENGTH") or 0)
    if not 0 < size <= 16384:
        raise ValueError
    data = json.loads(env["wsgi.input"].read(size))
    token = data.get("token") if isinstance(data, dict) else None
    if not authorized(token):
        raise PermissionError
    session = hashlib.sha256(token.encode()).hexdigest()[:32]
    if not allow("session:" + session):
        raise TooMany
    note_login(session, ip)
    with db() as con, con.transaction():
        con.execute("set transaction read only")
        con.execute("set local statement_timeout='5s'")
        op = data.get("op")
        if op == "export":
            return export_file(con, data)
        result = query(con, data)
    if op == "media":
        kind, ref = result
        raw, mime, _ = media_bytes(api, dict(ref=ref, saved=False), None)
        if mime not in VIEWABLE:
            raise LookupError
        headers = {}
        if data.get("download"):
            name = f"{kind}-{data['id']}" + (mimetypes.guess_extension(mime) or ".bin")
            headers["Content-Disposition"] = f'attachment; filename="{name}"'
        return mime, raw, headers
    if op == "avatar":
        return "image/jpeg", thumbnail(result, now() // 3600), {}
    return "application/json", json.dumps(result, ensure_ascii=False).encode(), {}


def export_file(con, data):
    what = data.get("what")
    if what == "chat":
        u = account(con, data)
        p = integer(data, "p", lo=1, hi=MAX_BEFORE - 1, required=True)
        mime, raw = export_chat(con, u, p)
        name = f"chat-{p}.html"
    elif what == "search":
        mime, raw = export_search(con, data)
        name = "search.csv"
    else:
        raise ValueError
    return mime, raw, {"Content-Disposition": f'attachment; filename="{name}"'}


def respond(env, start_response):
    status, mime, body, extra = "200 OK", "text/plain", b"", {}
    try:
        mime, body, extra = serve(env)
    except PermissionError:
        status = "403 Forbidden"
    except TooMany:
        status = "429 Too Many Requests"
    except (LookupError, FileNotFoundError):
        status = "404 Not Found"
    except (TypeError, ValueError, RecursionError):
        status = "400 Bad Request"
    except Exception:
        logger.exception("panel request failed")
        status = "503 Service Unavailable"
    frames = "https://web.telegram.org https://*.telegram.org"
    headers = [
        ("Content-Type", mime),
        ("Cache-Control", "no-store"),
        ("Content-Length", str(len(body))),
        ("Referrer-Policy", "no-referrer"),
        ("X-Content-Type-Options", "nosniff"),
        (
            "Content-Security-Policy",
            f"default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' blob:; "
            f"media-src 'self' blob:; object-src 'none'; frame-ancestors {frames}; "
            "base-uri 'none'; form-action 'none'",
        ),
    ]
    headers.extend(extra.items())
    start_response(status, headers)
    return [body]


def application(env, start_response):
    return respond(env, start_response)
