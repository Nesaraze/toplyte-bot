"""Read-only web panel for the message archive.

The owner (``PANEL_OWNER_ID`` from ``ADMIN_IDS``) reads every connected
account. Nothing is written: only SELECTs inside a read-only transaction.
Authentication is the signed Telegram Mini App launch data; the token lives
in the request body and expires after 30 minutes.
"""

import hashlib
import hmac
import json
import mimetypes
import os
import time
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qsl

from cryptography.fernet import InvalidToken

from core import MEDIA, admin_ids, api, day_start, db, dec, media_bytes, now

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
SEARCH_PAGE = 40
SEARCH_SCAN = 20000
SEARCH_SECONDS = 3.0
SEARCH_KINDS = ("all", "photo", "video", "voice", "edited", "deleted")
MAX_BEFORE = 2**63 - 1
VIEWABLE = (
    "image/jpeg",
    "image/png",
    "image/webp",
    "video/mp4",
    "audio/ogg",
    "audio/opus",
    "video/webm",
)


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
        if not hmac.compare_digest(
            signature, hmac.new(key, text.encode(), hashlib.sha256).hexdigest()
        ):
            return False
        uid = json.loads(fields["user"])["id"]
        return (
            type(uid) is int
            and str(uid) == os.environ["PANEL_OWNER_ID"]
            and uid in admin_ids(os.environ["ADMIN_IDS"])
            and 0 <= now() - int(fields["auth_date"]) < 1800
        )
    except (KeyError, TypeError, ValueError):
        return False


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


# The latest surviving version of a message: the newest event that is not a delete.
LATEST = """ left join lateral (select e.body,e.media from events e where e.msg=m.id and e.k!='del'
    order by e.ts desc nulls last,e.id desc limit 1) v on true """


def summary(row):
    media = read(row["media"]) if row["media"] else None
    text = read(row["body"])
    return dict(
        id=row["id"],
        t=row["t"],
        out=row["author"] == row["u"],
        text=text if isinstance(text, str) else "",
        kind=media[0] if isinstance(media, list) and media else "",
        locked=bool(isinstance(media, list) and len(media) > 2 and media[2]),
    )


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
    return [
        dict(
            row,
            username=None,
            name=label(row["u"], row.pop("username")),
        )
        for row in rows
    ]


def chats(con, u):
    rows = con.execute(
        """
        select r.*, v.body, v.media from (
            select distinct on (m.p) m.id, m.u, m.p, m.author, m.t, m.who,
                   count(*) over (partition by m.p) n
            from msgs m where m.expiry>%s and m.u=%s
            order by m.p, m.t desc, m.id desc
        ) r """
        + LATEST.replace("m.id", "r.id")
        + " order by r.t desc, r.id desc",
        (now(), u),
    )
    out = []
    for row in rows:
        item = summary(row)
        item["text"] = item["text"][:110]
        item["p"] = row["p"]
        item["n"] = row["n"]
        item["name"] = peer(row["who"], "ID " + str(row["p"]))
        out.append(item)
    return out


def history(con, u, p, before):
    rows = con.execute(
        """
        select r.id, r.u, r.author, r.t, v.body, v.media,
            exists(select 1 from events x where x.msg=r.id and x.k='edit') edited,
            exists(select 1 from events x where x.msg=r.id and x.k='del') deleted
        from (select * from msgs m where m.expiry>%s and m.u=%s and m.p=%s and m.id<%s
              order by m.id desc limit %s) r """
        + LATEST.replace("m.id", "r.id")
        + " order by r.id desc",
        (now(), u, p, before, PAGE + 1),
    ).fetchall()
    return dict(
        items=[dict(summary(r), edited=r["edited"], deleted=r["deleted"]) for r in rows[:PAGE]],
        more=len(rows) > PAGE,
    )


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


def matches(item, edited, deleted, kind, needle):
    if kind in ("edited", "deleted"):
        if not (edited if kind == "edited" else deleted):
            return False
    elif (
        kind != "all"
        and item["kind"] != kind
        and not (kind == "video" and item["kind"] == "video_note")
    ):
        return False
    return needle in item["text"].casefold()


def search(con, data):
    """Scan the encrypted archive in bounded steps; the phrase never leaves the server."""
    word = data.get("q")
    if not isinstance(word, str) or not 1 <= len(word.strip()) <= 200:
        raise ValueError
    needle = word.strip().casefold()
    kind = data.get("kind") or "all"
    if kind not in SEARCH_KINDS:
        raise ValueError
    u, p = data.get("u") or 0, data.get("p") or 0
    lo, hi = data.get("lo") or 0, data.get("hi") or MAX_BEFORE
    after = data.get("after") or [MAX_BEFORE, MAX_BEFORE]
    if any(type(v) is not int or not 0 <= v <= MAX_BEFORE for v in (u, p, lo, hi)):
        raise ValueError
    if (
        not isinstance(after, (list, tuple))
        or len(after) != 2
        or any(type(v) is not int or not 0 < v <= MAX_BEFORE for v in after)
    ):
        raise ValueError
    items, cursor, scanned = [], [after[0], after[1]], 0
    more, deadline = False, time.monotonic() + SEARCH_SECONDS
    with con.cursor(name="find") as cur:
        cur.itersize = 500
        cur.execute(
            """select m.id, m.u, m.p, m.t, m.author, m.who, v.body, v.media, h.username,
                exists(select 1 from events x where x.msg=m.id and x.k='edit') edited,
                exists(select 1 from events x where x.msg=m.id and x.k='del') deleted
            from msgs m
            left join handles h on h.u=m.u """
            + LATEST
            + """ where m.expiry>%s and (m.t,m.id)<(%s,%s)
                and m.t>=%s and m.t<%s and (%s=0 or m.u=%s) and (%s=0 or m.p=%s)
            order by m.t desc,m.id desc""",
            (now(), after[0], after[1], lo, hi, u, u, p, p),
        )
        for row in cur:
            scanned += 1
            cursor = [row["t"], row["id"]]
            item = summary(row)
            if matches(item, row["edited"], row["deleted"], kind, needle):
                items.append(
                    dict(
                        item,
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
            if scanned >= SEARCH_SCAN or time.monotonic() > deadline:
                more = True
                break
    return dict(items=items, more=more, after=cursor if more else None)


def query(con, data):
    op = data.get("op")
    if op == "directory":
        return directory(con)
    if op == "avatar":
        uid = data.get("u")
        if (
            type(uid) is not int
            or not 0 < uid < MAX_BEFORE
            or not con.execute("select 1 from users where u=%s", (uid,)).fetchone()
        ):
            raise LookupError
        return uid
    if op == "search":
        return search(con, data)
    u = data.get("u")
    if type(u) is not int or not 0 < u < MAX_BEFORE:
        raise ValueError
    if not con.execute("select 1 from users where u=%s", (u,)).fetchone():
        raise LookupError
    if op == "chats":
        return chats(con, u)
    p = data.get("p")
    if type(p) is not int or not 0 < p < MAX_BEFORE:
        raise ValueError
    if op == "history":
        before = data.get("before")
        if before is None:
            before = MAX_BEFORE
        if type(before) is not int or not 0 < before <= MAX_BEFORE:
            raise ValueError
        return history(con, u, p, before)
    if op == "media":
        mid = data.get("id")
        if type(mid) is not int or not 0 < mid < MAX_BEFORE:
            raise ValueError
        return media_ref(con, u, p, mid)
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


def serve(env):
    path = env["PATH_INFO"].removeprefix("/") or "index.html"
    if env["REQUEST_METHOD"] == "GET" and path in STATIC:
        body = (ROOT / path).read_bytes()
        return mimetypes.guess_type(path)[0] or "application/octet-stream", body
    if path != "api" or env["REQUEST_METHOD"] != "POST":
        raise LookupError
    if (
        not env.get("HTTP_ORIGIN")
        or env["HTTP_ORIGIN"] != os.environ["PANEL_URL"]
        or env.get("CONTENT_TYPE") != "application/json"
    ):
        raise PermissionError
    size = int(env.get("CONTENT_LENGTH") or 0)
    if not 0 < size <= 16384:
        raise ValueError
    data = json.loads(env["wsgi.input"].read(size))
    if not isinstance(data, dict) or not authorized(data.get("token")):
        raise PermissionError
    with db() as con, con.transaction():
        con.execute("set transaction read only")
        con.execute("set local statement_timeout='5s'")
        result = query(con, data)
    if data.get("op") == "media":
        kind, ref = result
        raw, mime, _ = media_bytes(api, dict(ref=ref, saved=False), None)
        if mime not in VIEWABLE:
            raise LookupError
        return mime, raw
    if data.get("op") == "avatar":
        return "image/jpeg", thumbnail(result, now() // 3600)
    return "application/json", json.dumps(result, ensure_ascii=False).encode()


def respond(env, start_response):
    status, mime, body = "200 OK", "text/plain", b""
    try:
        mime, body = serve(env)
    except PermissionError:
        status = "403 Forbidden"
    except (LookupError, FileNotFoundError):
        status = "404 Not Found"
    except (TypeError, ValueError, RecursionError):
        status = "400 Bad Request"
    except Exception:
        status = "503 Service Unavailable"
    frames = "https://web.telegram.org https://*.telegram.org"
    start_response(
        status,
        [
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
        ],
    )
    return [body]


def application(env, start_response):
    return respond(env, start_response)
