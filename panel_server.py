"""Read-only Telegram Mini App. No bot polling or writes. Optional isolated Drive reader."""

import hashlib
import hmac
import json
import mimetypes
import os
import re
import socket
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
ACCESS = """ from msgs m join users u on u.u=m.u join consent a on a.u=m.u
 join links l on l.u=m.u and l.c=m.c and l.active"""
CONDITIONS = (
    """ where not u.blocked and a.policy=%s and m.t>=a.since and m.expiry>%s and m.u=any(%s) """
)


SCOPE = ACCESS + CONDITIONS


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
    if op == "drive":
        if not con.execute("select 1 " + SCOPE + " and m.p=%s limit 1", (*params, p)).fetchone():
            raise PermissionError
        return None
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
    if op in ("media", "drive_media"):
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


READER = Path("/run/toplyte-drive-reader.sock")


def drive_request(data):
    # The browser cannot specify a Drive path, file name, remote or slot.
    before = data.get("before")
    version = data.get("version")
    if before is not None and (type(before) is not int or not 0 < before < 2**63):
        raise ValueError
    if (before is not None or data["op"] == "drive_media") and not version:
        raise ValueError
    if version and (not isinstance(version, str) or not re.fullmatch("[a-f0-9]{64}", version)):
        raise ValueError
    mid = data["id"] if data["op"] == "drive_media" else 0
    payload = dict(u=data["u"], p=data["p"], mid=mid, before=before or 2**63 - 1, version=version)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(110)
        sock.connect(str(READER))
        sock.sendall(json.dumps(payload).encode() + b"\n")
        with sock.makefile("rb") as stream:
            line = stream.readline(4 * 1024**2)
            if not line.endswith(b"\n"):
                raise RuntimeError
            result = json.loads(line)
            if result.get("error"):
                raise RuntimeError
            body = stream.read(32 * 1024**2 + 1) if mid else b""
            if result.pop("size", None) != len(body) or (mid and not 0 < len(body) <= 32 * 1024**2):
                raise RuntimeError
            return result, body


def drive_response(data):
    # Avoid holding a database transaction across Drive I/O. Recheck the
    # viewer, grant, connection and each message after the read, including
    # revocations and expirations which happened while waiting for Google.
    result, raw = drive_request(data)
    if not authorized(data.get("token")):
        raise PermissionError
    with db() as con, con.transaction():
        con.execute("set transaction read only")
        con.execute("set local statement_timeout='5s'")
        query(con, data)
        media = data["op"] == "drive_media"
        ids = [data["id"]] if media else [m["id"] for m in result["items"]]
        rows = con.execute(
            """select m.id,m.author,m.t,e.id event,e.media,e.saved,a.media_since """
            + ACCESS
            + " join events e on e.msg=m.id "
            + CONDITIONS
            + """ and m.p=%s and m.id=any(%s) and e.id=any(%s)""",
            (
                POL,
                now(),
                [data["u"]],
                data["p"],
                ids,
                [result["event"]] if media else [m["event"] for m in result["items"]],
            ),
        )
        valid = {(r["id"], r["event"]): r for r in rows}
        if media:
            row = valid.get((data["id"], result["event"]))
            if not row or not row["media"] or row["saved"]:
                raise PermissionError
            value = dec(row["media"])
            if value[0] != result["kind"] or (len(value) > 2 and value[2]):
                raise PermissionError
            return result["mime"], raw
        items = []
        for item in result["items"]:
            row = valid.get((item["id"], item.pop("event")))
            if not row or row["t"] != item["t"] or (row["author"] == data["u"]) != item["out"]:
                continue
            if item["kind"]:
                value = dec(row["media"]) if row["media"] else None
                if (
                    not value
                    or value[0] != item["kind"]
                    or row["saved"]
                    or (len(value) > 2 and value[2])
                    or not row["media_since"]
                    or row["media_since"] > row["t"]
                ):
                    item["locked"] = True
            items.append(item)
        return "application/json", json.dumps(
            dict(result, items=items), ensure_ascii=False
        ).encode()


def serve(env, demo):
    path = env["PATH_INFO"].removeprefix("/") or "index.html"
    if env["REQUEST_METHOD"] == "GET" and (
        path in STATIC or (demo and re.fullmatch(r"demo\.js|demo/(?:\d+\.webp|lake\.wav)", path))
    ):
        body = (ROOT / path).read_bytes()
        if path == "index.html" and not demo and READER.is_socket():
            body = body.replace(b"<body>", b'<body data-drive="1">')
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
    if data["op"] in ("drive", "drive_media"):
        return drive_response(data)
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
