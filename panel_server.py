"""Read-only Telegram Mini App. No bot polling, writes or Google Drive access."""

import hashlib
import hmac
import json
import mimetypes
import os
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qsl

from cryptography.fernet import InvalidToken

from core import MEDIA, POL, admin_ids, api, day_start, db, dec, media_bytes, now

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


# Only explicitly enabled accounts with a current agreement and an active link.
SCOPE = """ from msgs m join users u on u.u=m.u join consent a on a.u=m.u
 join links l on l.u=m.u and l.c=m.c and l.active
 where not u.blocked and a.policy=%s and m.t>=a.since and m.expiry>%s and m.u=any(%s) """


def summary(row):
    media = dec(row["media"]) if row["media"] else None
    return dict(
        id=row["id"],
        t=row["t"],
        out=row["author"] == row["u"],
        text=dec(row["body"]) if row["body"] else "",
        kind=media[0] if media else "",
        locked=bool(media and len(media) > 2 and media[2]),
    )


# Directory metadata is separate from SCOPE: membership never authorizes reading chats.
def directory(con, viewer):
    t = now()
    rows = con.execute(
        """
        with activity as (
            select m.u, max(m.t) latest, count(distinct m.p) chats,
                count(*) filter (where m.author=m.u and m.t between %s and %s
                    and exists(select 1 from events e where e.msg=m.id and e.k='new')) sent
            from msgs m where m.expiry>%s group by m.u
        )
        select u.u, u.joined, h.username, act.latest, coalesce(act.chats,0) chats,
               coalesce(act.sent,0) sent, l.c is not null connected,
               case when u.blocked then 'blocked'
                    when l.c is null then 'offline'
                    when a.u is null or (u.u<>%s and g.u is null) then 'locked'
                    when not exists(select 1 from msgs m where m.u=u.u and m.c=l.c
                        and m.t>=a.since and m.expiry>%s) then 'empty'
                    else 'open' end access
        from users u left join handles h on h.u=u.u
        left join activity act on act.u=u.u
        left join links l on l.u=u.u and l.active
        left join consent a on a.u=u.u and a.policy=%s
        left join panel_access g on g.u=u.u and g.c=l.c and g.stamp=l.stamp
            and g.viewer=%s and g.request is null and g.until_t>%s
        order by act.latest desc nulls last, u.joined desc, u.u
    """,
        (day_start(t), t, t, viewer, t, POL, viewer, t),
    )
    users = []
    for row in rows:
        username = row.pop("username")
        try:
            name = dec(username) if username else None
        except (ValueError, InvalidToken):
            name = None
        users.append(dict(row, name="@" + name if name else "ID " + str(row["u"])))
    return users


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


def query(con, data):
    viewer = int(os.environ["PANEL_OWNER_ID"])
    if not con.execute("select 1 from users where u=%s and not blocked", (viewer,)).fetchone():
        raise PermissionError
    op = data["op"]
    if op == "directory":
        return directory(con, viewer)
    if op == "avatar":
        uid = data["u"]
        if (
            type(uid) is not int
            or not 0 < uid < 2**63
            or not con.execute("select 1 from users where u=%s", (uid,)).fetchone()
        ):
            raise LookupError
        return uid
    allowed = {viewer}
    allowed.update(
        row["u"]
        for row in con.execute(
            """select g.u from panel_access g join links l on g.u=l.u and g.c=l.c and g.stamp=l.stamp where l.active and g.viewer=%s and g.request is null and g.until_t>%s""",
            (viewer, now()),
        )
    )
    if op == "accounts":
        rows = con.execute(
            """select recent.*,h.username from (select m.u,count(*) messages,count(distinct m.p) chats,max(m.t) latest """
            + SCOPE
            + """group by m.u) recent left join handles h using(u) order by latest desc,recent.u""",
            (POL, now(), list(allowed)),
        )
        return [
            dict(
                u=r["u"],
                chats=r["chats"],
                messages=r["messages"],
                name="@" + dec(r["username"]) if r["username"] else "ID " + str(r["u"]),
            )
            for r in rows
        ]
    u = data["u"]
    if type(u) is not int or u not in allowed:
        raise PermissionError
    params = (POL, now(), [u])
    latest = """ left join lateral (select e.body,e.media from events e where e.msg=r.id and e.k!='del' order by e.ts desc,e.id desc limit 1) v on true """
    if op == "chats":
        rows = con.execute(
            """select r.*,v.* from (select distinct on (m.p) m.id,m.u,m.p,m.author,m.t,m.who,count(*) over(partition by m.p) n """
            + SCOPE
            + """order by m.p,m.t desc,m.id desc) r """
            + latest
            + """order by r.t desc,r.id desc""",
            params,
        )
        result = []
        for r in rows:
            item = summary(r)
            item["text"] = item["text"][:110]
            result.append(dict(item, p=r["p"], name=dec(r["who"]), n=r["n"]))
        return result
    p = data["p"]
    if type(p) is not int or not 0 < p < 2**63:
        raise ValueError
    if op == "history":
        before = data.get("before")
        if before is None:
            before = 2**63 - 1
        if type(before) is not int or not 0 < before < 2**63:
            raise ValueError
        rows = con.execute(
            """select r.*,v.*,exists(select 1 from events where msg=r.id and k='edit') edited,
            exists(select 1 from events where msg=r.id and k='del') deleted
            from (select m.id,m.u,m.author,m.t """
            + SCOPE
            + """ and m.p=%s and m.id<%s order by m.id desc limit %s) r """
            + latest
            + " order by r.id desc",
            (*params, p, before, PAGE + 1),
        ).fetchall()
        return dict(
            items=[dict(summary(r), edited=r["edited"], deleted=r["deleted"]) for r in rows[:PAGE]],
            more=len(rows) > PAGE,
        )
    if op == "media":
        mid = data["id"]
        if type(mid) is not int or not 0 < mid < 2**63:
            raise ValueError
        row = con.execute(
            """select v.media from (select m.id """
            + SCOPE
            + """ and m.p=%s and m.id=%s and m.t>=a.media_since) r """
            + latest,
            (*params, p, mid),
        ).fetchone()
        if not row or not row["media"]:
            raise LookupError
        media = dec(row["media"])
        kind, ref = media[:2]
        if kind not in MEDIA or (len(media) > 2 and media[2]):
            raise LookupError
        return kind, ref
    raise ValueError


def serve(env, demo):
    path = env["PATH_INFO"].removeprefix("/") or "index.html"
    if env["REQUEST_METHOD"] == "GET" and (
        path in STATIC or (demo and re.fullmatch(r"demo\.js|demo/(?:\d+\.webp|lake\.wav)", path))
    ):
        body = (ROOT / path).read_bytes()
        if demo and path == "index.html":
            body = body.replace(b"<body>", b'<body data-demo="1">')
        return mimetypes.guess_type(path)[0] or "application/octet-stream", body
    if demo or path != "api" or env["REQUEST_METHOD"] != "POST":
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
    if data["op"] == "avatar":
        return "image/jpeg", thumbnail(result, now() // 3600)
    if data["op"] == "media":
        kind, ref = result
        raw, mime, _ = media_bytes(api, dict(ref=ref, saved=False), None)
        if mime not in (
            "image/jpeg",
            "image/png",
            "image/webp",
            "video/mp4",
            "audio/ogg",
            "audio/opus",
            "video/webm",
        ):
            raise LookupError
        return mime, raw
    return "application/json", json.dumps(result, ensure_ascii=False).encode()


def respond(env, start_response, demo=False):
    status = "200 OK"
    mime = "text/plain"
    body = b""
    try:
        mime, body = serve(env, demo)
    except PermissionError:
        status = "403 Forbidden"
    except (LookupError, FileNotFoundError):
        status = "404 Not Found"
    except (TypeError, ValueError, RecursionError):
        status = "400 Bad Request"
    except Exception:
        status = "503 Service Unavailable"
    frames = "*" if demo else "https://web.telegram.org https://*.telegram.org"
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
                f"default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' blob:; media-src 'self' blob:; object-src 'none'; frame-ancestors {frames}; base-uri 'none'; form-action 'none'",
            ),
        ],
    )
    return [body]


def application(env, start_response):
    return respond(env, start_response)


if __name__ == "__main__":
    import argparse
    from wsgiref.simple_server import make_server

    parser = argparse.ArgumentParser()
    parser.add_argument("--demo", action="store_true", required=True)
    parser.parse_args()
    with make_server("0.0.0.0", 8080, lambda env, start: respond(env, start, True)) as server:
        server.serve_forever()
