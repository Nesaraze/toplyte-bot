import json
import logging
import os
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import httpx
import psycopg
from cryptography.fernet import Fernet
from psycopg.rows import dict_row

D = 86400
REF_CONNECT, REF_WELCOME, REF_PAY = 2, 1, 7
REF_STEP, REF_MONTH = 10, 30
LOCAL = timezone(timedelta(hours=3), "UTC+3")
POL = "2"
logger = logging.getLogger("core")
# Bot API refuses downloads above this size; larger files are never fetched.
MAX_MEDIA_BYTES = 20 * 1024 * 1024

MEDIA = {
    "photo": ("sendPhoto", "Фото|Photo"),
    "sticker": ("sendSticker", "Стикер|Sticker"),
    "video": ("sendVideo", "Видео|Video"),
    "video_note": ("sendVideoNote", "Кружок|Video note"),
    "voice": ("sendVoice", "Голосовое сообщение|Voice message"),
}
# Telegram has no stable field for view-once media, so every known spelling is
# checked on the message and on each media object, including extra keys.
TIMER_FLAGS = (
    "ttl_seconds",
    "is_view_once",
    "view_once",
    "self_destruct_time",
    "is_secret",
    "has_protected_content",
    "has_media_spoiler",
)
# Media kinds the archive does not handle yet, plus forwarded and paid posts.
SKIP_FLAGS = (
    "forward_origin",
    "is_paid_post",
    "paid_media",
    "via_bot",
    "sender_business_bot",
    "is_from_offline",
    "message_auto_delete_timer_changed",
    "document",
    "audio",
    "animation",
    "story",
)


def objects(x):
    """The message itself plus every media object it carries."""
    out = [x]
    for kind in MEDIA:
        value = x.get(kind)
        out.extend(
            v for v in (value if isinstance(value, list) else [value]) if isinstance(v, dict)
        )
    return out


def timer(x):
    """Name of the first self-destruct marker found, or None."""
    for obj in objects(x):
        for flag in TIMER_FLAGS:
            if obj.get(flag):
                return flag
    return None


def media_dir():
    root = Path(os.environ.get("SPY_MEDIA", "/var/lib/toplyte-spy/media"))
    root.mkdir(parents=True, exist_ok=True)
    return root


def file_url(path):
    return "https://api.telegram.org/file/bot" + os.environ["BOT_TOKEN"] + "/" + path


def attachment(x):
    kinds = [key for key in MEDIA if key in x]
    if len(kinds) != 1 or x.get("text"):
        return
    kind = kinds[0]
    item = x[kind]
    if kind == "photo":
        if not isinstance(item, list) or not item or not all(isinstance(y, dict) for y in item):
            return
        item = max(item, key=lambda y: y.get("width", 0) * y.get("height", 0))
    if (
        not isinstance(item, dict)
        or not isinstance(item.get("file_id"), str)
        or not item["file_id"]
    ):
        return
    return kind, item["file_id"]


def now():
    return int(time.time())


def day_start(t):
    return int(
        datetime.fromtimestamp(t, LOCAL)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .timestamp()
    )


def date(t):
    return datetime.fromtimestamp(t, LOCAL).strftime("%Y-%m-%d %H:%M:%S %Z") if t else "—"


def token():
    return secrets.token_urlsafe(15)


@lru_cache(maxsize=1)
def _cipher(key):
    return Fernet(key)


def enc(x):
    return _cipher(os.environ["DATA_KEY"]).encrypt(json.dumps(x, ensure_ascii=False).encode())


def dec(x):
    return json.loads(_cipher(os.environ["DATA_KEY"]).decrypt(x))


def seal(raw):
    return _cipher(os.environ["DATA_KEY"]).encrypt(raw)


def unseal(blob):
    return _cipher(os.environ["DATA_KEY"]).decrypt(blob)


def db():
    return psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row, autocommit=True)


def refund_key(kind, p):
    import hashlib

    if kind == "refund":
        return hashlib.sha256(p["telegram_payment_charge_id"].encode()).digest()


def review_key(kind, u, p):
    import hashlib

    fields = [
        kind,
        u,
        p["invoice_payload"],
        p["telegram_payment_charge_id"],
        p["currency"],
        p["total_amount"],
    ]
    if kind == "paid":
        fields.extend([p.get("recurring", False), p.get("until_t")])
    return hashlib.sha256(
        json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
    ).digest()


def rekey_review(con):
    # v25 included transport-only metadata. Keep the original encrypted packet.
    with con.cursor(name="old_reviews") as rows:
        rows.execute("select * from prime_review")
        for r in rows:
            kind, u, p = dec(r["packet"])
            key = review_key(kind, u, p)
            ref = refund_key(kind, p)
            if key == r["digest"]:
                if ref:
                    con.execute("update prime_review set refund_key=%s where digest=%s", (ref, key))
                continue
            con.execute(
                """insert into prime_review values(%s,%s,%s,%s,%s,%s)
            on conflict(digest) do update set first_seen=least(prime_review.first_seen,excluded.first_seen),
            last_seen=greatest(prime_review.last_seen,excluded.last_seen),attempts=prime_review.attempts+excluded.attempts""",
                (key, r["packet"], r["first_seen"], r["last_seen"], r["attempts"], ref),
            )
            con.execute("delete from prime_review where digest=%s", (r["digest"],))


def migrate(con):
    with con.transaction():
        con.execute("create table if not exists migrations(name text primary key)")
        for f in sorted(Path(__file__).parent.glob("[0-9]*.sql")):
            if con.execute(
                "insert into migrations values(%s) on conflict do nothing returning name", (f.name,)
            ).fetchone():
                con.execute(f.read_text())
                if f.name == "014.sql":
                    rekey_review(con)


class RetryMedia(Exception):
    """Telegram temporarily unavailable; defer the download to the worker."""


class MediaTooLarge(Exception):
    pass


class APIError(Exception):
    pass


client = httpx.Client(timeout=35)


def media_bytes(send, row, original):
    import mimetypes

    if row["saved"]:
        raw = unseal((media_dir() / (row["ref"] + ".bin")).read_bytes())
    else:
        info = send("getFile", file_id=row["ref"])
        if not isinstance(info, dict) or (info.get("file_size") or 0) > MAX_MEDIA_BYTES:
            raise ValueError("unavailable or too large")
        path = info["file_path"]
        response = client.get(file_url(path), timeout=120)
        response.raise_for_status()
        raw = response.content
        original = path.rsplit("/", 1)[-1]
    if not raw or len(raw) > MAX_MEDIA_BYTES:
        raise ValueError("empty or oversized download")
    mime = mimetypes.guess_type(original or "file")[0] or "application/octet-stream"
    ext = mimetypes.guess_extension(mime) or ".bin"
    return raw, mime, ext


def api(method, files=None, **args):
    url = "https://api.telegram.org/bot" + os.environ["BOT_TOKEN"] + "/" + method
    r = (
        client.post(url, files=files, data=args)
        if files
        else client.post(
            url,
            json=args,
            timeout=5
            if method in ("getChat", "getChatMember", "getFile", "answerPreCheckoutQuery")
            else 35,
        )
    )
    data = r.json()
    if not data.get("ok"):
        raise APIError(r.status_code, data.get("parameters", {}).get("retry_after", 5))
    return data["result"]


@lru_cache(maxsize=8)
def admin_ids(raw):
    ids = frozenset(int(x) for x in raw.split(","))
    if min(ids) <= 0:
        raise ValueError("ADMIN_IDS must contain positive IDs")
    return ids


class Store:
    """One instance per connection/worker; never share UI state across threads."""

    def __init__(self, con, name, send=api):
        self.reply_tests = {}
        self.test_peers = {}
        self.con = con
        self.name = name
        self.send = send
        self.pay_send = None

    def alert(self, key, message, *, cooldown=3600):
        if self.val(
            "insert into alerts values(%s,%s) on conflict(k) do update set at_time=excluded.at_time where alerts.at_time<=excluded.at_time-%s returning k",
            key,
            now(),
            cooldown,
        ):
            for uid in admin_ids(os.environ["ADMIN_IDS"]):
                if self.user(uid):
                    self.job(uid, ["alert", message])

    def drive_enqueue(self, msg, ts, body, media, event):
        """Queue a decrypted line (and its media) for the Google Drive backup.

        Backup bookkeeping must never break message ingestion: every error is
        logged and swallowed here, while the flush pipeline reports its own
        state in the admin panel.
        """
        from drive_delta import enabled
        from drive_status import archive_fresh
        from gdrive import GDrive

        try:
            if enabled() or (not GDrive.configured() and archive_fresh(now())):
                return False
            # A failed SQL statement must not abort the enclosing update.
            with self.con.transaction():
                return self._enqueue_parts(msg, ts, body, media, event)
        except Exception:
            logger.exception("drive enqueue failed")
            return False

    def _enqueue_parts(self, msg, ts, body, media, event):
        added = 0
        day = datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")
        sender = dec(msg["who"]) if msg["author"] == msg["p"] else "Owner"
        kind = ref = None
        saved = False
        if media:
            value = dec(media)
            kind, ref = value[0], value[1]
            saved = len(value) > 2 and bool(value[2])
        text = dec(body).strip() if body else ""
        if text:
            added += self.q(
                "insert into drive_outbox(kind,u,p,day,ts,sender,line,event) "
                "values('line',%s,%s,%s,%s,%s,%s,%s) on conflict do nothing",
                msg["u"],
                msg["p"],
                day,
                ts,
                sender,
                text,
                event,
            ).rowcount
        if kind:
            added += self.q(
                "insert into drive_outbox(kind,u,p,day,ts,sender,media_kind,ref,saved,event) "
                "values('media',%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict do nothing",
                msg["u"],
                msg["p"],
                day,
                ts,
                sender,
                kind,
                ref,
                saved,
                event,
            ).rowcount
        return bool(added)

    def keyword_scan(self, message, *, owner=None, connection=None):
        """Queue per-message matches, independent of the operational alert cooldown."""
        text = message.get("text") or message.get("caption")
        if not text or message.get("has_protected_content"):
            return
        chat = message["chat"]
        if owner is None:
            if chat["type"] not in ("group", "supergroup", "channel") or message.get(
                "business_connection_id"
            ):
                return
            recipients = list(admin_ids(os.environ["ADMIN_IDS"]))
        elif connection and self.permanent(owner):
            recipients = [owner]
        else:
            return
        label = chat.get("title") or " ".join(
            filter(None, [chat.get("first_name"), chat.get("last_name")])
        )
        if chat.get("username"):
            label += " @" + chat["username"]
        low = text.lower()
        for row in self.q("select u,id,word from keywords where u=any(%s)", recipients):
            index = low.find(row["word"])
            if index < 0:
                continue
            start = max(0, index - 80)
            snippet = (
                ("…" if start else "")
                + text[start : start + 200]
                + ("…" if len(text) > start + 200 else "")
            )
            self.job(
                row["u"],
                ["keyword_hit", row["id"], chat["id"], label.strip() or str(chat["id"]), snippet],
                connection,
            )

    def keyword_hit(self, keyword_id, chat_id, label, snippet):
        if not self.permanent(self.u):
            return
        word = self.val("select word from keywords where u=%s and id=%s", self.u, keyword_id)
        if not word:
            return
        if self.delivery_link:
            if self.link(self.u) != self.delivery_link or not self.allowed(self.u):
                return
        else:
            # Check membership on delivery, not in the update ingestion loop.
            try:
                member = self.send("getChatMember", chat_id=chat_id, user_id=self.u)
            except APIError as exc:
                # A group permission failure is not a block of the bot in DM.
                if exc.args[0] in (400, 403):
                    return
                raise
            if not member or not (
                member.get("status") in ("creator", "administrator", "member")
                or (member.get("status") == "restricted" and member.get("is_member"))
            ):
                return
        title = self.tr(f"🔔 Слово «{word}»|🔔 Keyword «{word}»")
        return self.say(f"{title}\n{label}\n\n{snippet}", raw=True, heading=True, root=True)

    def handle_key(self, name):
        import hmac

        return hmac.digest(os.environ["DATA_KEY"].encode(), name.lower().encode(), "sha256").hex()

    def refresh_wallet(self):
        if self.pay_send in (None, wallet_call):
            self.pay_send = wallet_call if wallet_ready() else None

    def q(self, sql, *a):
        return self.con.execute(sql, a)

    def one(self, sql, *a):
        return self.q(sql, *a).fetchone() or {}

    def val(self, sql, *a):
        return next(iter(self.one(sql, *a).values()), None)

    def subscription_summary(self):
        # Keep grant ordering identical to end(), including refunds and gifts.
        from itertools import groupby

        with self.con.transaction(), self.con.cursor(name="grant_summary") as cur:
            cur.itersize = 1000
            cur.execute("select u,t,d,revoked from grants order by u,t,id")
            return {u: self.grant_end(rows) for u, rows in groupby(cur, key=lambda row: row["u"])}

    def user(self, u):
        return self.one("select * from users where u=%s", u)

    def lock(self, u):
        self.q("select u from users where u=%s for update", u)

    def link(self, u):
        return self.val("select c from links where u=%s and active", u)

    def agreed(self, u):
        return self.one("select * from consent where u=%s and policy=%s", u, POL)

    @staticmethod
    def grant_end(rows):
        at = 0
        for r in rows:
            start = max(at, r["t"])
            at = max(at, min(start + r["d"], r["revoked"] if r["revoked"] is not None else 10**12))
        return at

    def end(self, u):
        return self.grant_end(self.q("select t,d,revoked from grants where u=%s order by t,id", u))

    @staticmethod
    def permanent(u):
        return u in admin_ids(os.environ["ADMIN_IDS"])

    def access_label(self, u):
        return (
            self.tr("Бесплатно · бессрочно|Free · lifetime")
            if self.permanent(u)
            else date(self.end(u))
        )

    def allowed(self, u):
        return (
            self.agreed(u)
            and not self.user(u)["blocked"]
            and (self.permanent(u) or now() < self.end(u))
        )

    def job(self, u, a, c=None, b=None, delay=0):
        self.q(
            "insert into jobs(u,action,c,batch,due) values(%s,%s,%s,%s,%s)",
            u,
            enc(a),
            c,
            b,
            now() + delay,
        )

    def grant(self, u, key, days):
        self.lock(u)
        return self.val(
            "insert into grants values(%s,%s,%s,%s,null) on conflict do nothing returning id",
            key,
            u,
            now(),
            days * D,
        )

    def referral_totals(self, uid):
        # Count people, not invoices. Only first payments awarded under the
        # combined rules advance milestones, even when the mode is changed.
        return self.one(
            """select count(*) n, count(trial) linked,
                count(*) filter(where exists(select from payments p where p.u=i.u and p.refund is null)) paid,
                (select coalesce(sum(d),0) from grants where u=%s and id like 'ref%%' and revoked is null) bonus,
                (select count(*) from grants where u=%s and id like 'ref:pay:%%' and revoked is null) qualified
                from users i where i.sponsor=%s""",
            uid,
            uid,
            uid,
        )

    def _ref_grant(self, uid, key, kind, days):
        if self.grant(uid, key, days):
            self.job(uid, ["ref_notice", kind, days])
            return True
        return False

    def _ref_milestone(self, sponsor, refund=False):
        # Called with the sponsor row locked. Only the boundary crossed by
        # this payment/refund can change. Reuse the original grant when a
        # threshold is regained: never mint another month for the same tier.
        count = self.val(
            "select count(*) from grants where u=%s and id like 'ref:pay:%%' and revoked is null",
            sponsor,
        )
        boundary = count + int(refund)
        if not boundary or boundary % REF_STEP:
            return
        key = f"ref:tier:{sponsor}:{boundary}"
        if refund:
            if self.val(
                "update grants set revoked=%s where id=%s and revoked is null returning id",
                now(),
                key,
            ):
                self.job(sponsor, ["ref_notice", "tier", -REF_MONTH])
        elif not self._ref_grant(sponsor, key, "tier", REF_MONTH):
            if self.val(
                "update grants set revoked=null where id=%s and revoked is not null returning id",
                key,
            ):
                self.job(sponsor, ["ref_notice", "restored", REF_MONTH])

    def _refund_referral(self, charge):
        # The program may have changed since the purchase. Reverse the grant
        # associated with this charge only, independently of current settings.
        key = "ref:pay:" + charge
        sponsor = self.val("select u from grants where id=%s and revoked is null", key)
        if sponsor:
            self.lock(sponsor)
            if self.val(
                "update grants set revoked=%s where id=%s and revoked is null returning id",
                now(),
                key,
            ):
                self.job(sponsor, ["ref_notice", "pay", -REF_PAY])
                self._ref_milestone(sponsor, refund=True)

    def reward(self, u, trigger, charge=None):
        sponsor = self.user(u)["sponsor"]
        if not sponsor or sponsor == u:
            return
        cfg = self.one("select * from referral where id=1")
        if not cfg["days"] or cfg["trigger_name"] not in (trigger, "combined"):
            return
        # The invitee is already locked by connect/payment. Serialize rewards
        # per inviter rather than locking all inviters behind one config row.
        self.lock(sponsor)
        if cfg["trigger_name"] == "combined":
            if trigger == "connect":
                self._ref_grant(sponsor, f"ref:connect:{u}", "connect", REF_CONNECT)
                self._ref_grant(u, f"welcome:{u}", "welcome", REF_WELCOME)
            elif (
                trigger == "pay"
                and charge
                and not self.val(
                    "select 1 from payments where u=%s and charge<>%s limit 1", u, charge
                )
            ):
                if self._ref_grant(sponsor, "ref:pay:" + charge, "pay", REF_PAY):
                    self._ref_milestone(sponsor)
            return
        # A refund followed by switching to the legacy payment mode must
        # not award the same buyer a second first-payment bonus.
        if trigger == "pay" and self.val(
            "select 1 from payments p join grants g on g.id='ref:pay:'||p.charge where p.u=%s limit 1",
            u,
        ):
            return
        if self.val("select count(*) from rewards where u=%s", sponsor) >= cfg["cap"]:
            return
        if self.val(
            "insert into rewards values(%s,%s,%s) on conflict do nothing returning u",
            u,
            sponsor,
            charge,
        ):
            self._ref_grant(sponsor, "ref" + str(u), trigger, cfg["days"])

    def trial_grant(self, u):
        # The connection ID may change; even expired grants belong to the account.
        return self.one("select t,d from grants where id=%s and u=%s", f"trial{u}", u)

    def connect(self, x):
        u = x["user"]["id"]
        c = x["id"]
        if x["user_chat_id"] != u or not self.user(u):
            return
        self.lock(u)
        old = self.one("select * from links where c=%s", c)
        if old and (old["u"] != u or x["date"] < old["stamp"]):
            return
        live = self.link(u)
        if (
            live
            and live != c
            and x["is_enabled"]
            and self.val("select stamp from links where c=%s", live) > x["date"]
        ):
            return
        if (
            not live
            and x["is_enabled"]
            and self.val("select 1 from links where u=%s and stamp>%s limit 1", u, x["date"])
        ):
            return
        if live and (live == c or x["is_enabled"]) and (live != c or not x["is_enabled"]):
            self.q("update links set active=false where c=%s", live)
            self.q("delete from jobs where u=%s and c=%s", u, live)
            if not x["is_enabled"]:
                self.job(u, ["offline"])
        self.q(
            "insert into links values(%s,%s,%s,%s) on conflict(c) do update set active=excluded.active,stamp=excluded.stamp",
            c,
            u,
            x["is_enabled"],
            x["date"],
        )
        if x["is_enabled"] and not self.user(u)["blocked"] and not self.agreed(u) and live != c:
            self.q(
                "insert into consent(u,since,extra,policy,media_since) values(%s,%s,false,%s,%s) on conflict(u) do update set since=excluded.since,extra=false,policy=excluded.policy,media_since=excluded.media_since",
                u,
                now(),
                POL,
                now(),
            )
        account = self.user(u)
        if x["is_enabled"] and self.agreed(u) and not account["blocked"]:
            # A legacy account can have a grant but no first-connection marker.
            # Restore its original timestamp, never restart the clock or reward a sponsor.
            previous = self.trial_grant(u) if account["trial"] is None else None
            first = self.val(
                "update users set trial=%s where u=%s and trial is null returning u",
                previous["t"] if previous else now(),
                u,
            )
            if first and not previous:
                if not self.permanent(u):
                    duration = self.val("select trial_days from bot_preferences")
                    if duration:
                        self.grant(u, "trial" + str(u), duration)
                self.reward(u, "connect")
            elif live != c and not self.permanent(u):
                count = self.val(
                    """insert into reconnects values(%s,%s,1)
                    on conflict(u) do update set
                    attempts=case when reconnects.since_t<=excluded.since_t-3600 then 1 else reconnects.attempts+1 end,
                    since_t=case when reconnects.since_t<=excluded.since_t-3600 then excluded.since_t else reconnects.since_t end
                    returning attempts""",
                    u,
                    now(),
                )
                if count == 3:
                    self.alert(
                        "trial_reconnect",
                        f"Три переподключения за час · {u}. Повторный пробный доступ не выдан.|Three reconnects within an hour · {u}. No extra trial issued.",
                    )

    def capture(self, x, media, owner, *, timeout=120):
        """Fetch self-destruct media now: its Telegram reference dies with the timer."""
        kind, fid = media
        try:
            info = self.send("getFile", file_id=fid)
        except APIError as exc:
            if exc.args[0] == 429 or exc.args[0] >= 500:
                raise RetryMedia(exc.args[1] if exc.args[0] == 429 else 1) from None
            return None
        except httpx.TransportError:
            raise RetryMedia(1) from None
        except (httpx.HTTPError, ValueError):
            return None
        if not isinstance(info, dict):
            return None
        path = info.get("file_path")
        size = info.get("file_size") or 0
        if size > MAX_MEDIA_BYTES:
            raise MediaTooLarge
        if not path:
            return None
        try:
            response = client.get(file_url(path), timeout=timeout)
            response.raise_for_status()
            raw = response.content
        except httpx.TransportError:
            raise RetryMedia(1) from None
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code >= 500:
                raise RetryMedia(1) from None
            return None
        except (httpx.HTTPError, ValueError, KeyError, AttributeError):
            return None
        if len(raw) > MAX_MEDIA_BYTES:
            raise MediaTooLarge
        if not raw:
            return None
        name = token()
        try:
            dest = media_dir() / (name + ".bin")
            stream = dest.open("xb")
        except OSError:
            return None
        registered = False
        try:
            try:
                with stream:
                    stream.write(seal(raw))
            except OSError:
                return None
            self.q(
                "insert into media_cache(token,kind,size,name,created,owner_id) "
                "values(%s,%s,%s,%s,%s,%s)",
                name,
                kind,
                len(raw),
                Path(path).name,
                now(),
                owner,
            )
            registered = True
        finally:
            # SQL may have aborted the transaction. Cleanup must not run SQL.
            if not registered:
                dest.unlink(missing_ok=True)
        return [kind, name, True]

    def prune_media(self, u=None):
        self.drop_media(u, expired=True)

    def unlink_media(self, token_name):
        try:
            (media_dir() / (token_name + ".bin")).unlink(missing_ok=True)
        except OSError:
            self.q("update media_cache set created=0 where token=%s", token_name)
            return
        self.q("delete from media_cache where token=%s", token_name)

    def drop_media(self, u, expired=False, msg_id=None):
        rows = self.q(
            """with targets as (
          select e.id,e.media from events e join msgs m on m.id=e.msg
          where e.media is not null and (%s::bigint is null or m.u=%s)
          and (%s::bigint is null or m.id=%s)
          and (not %s or m.expiry<=%s or m.t+30*86400<=%s) for update of e)
          update events e set media=null,saved=false from targets t where e.id=t.id returning t.media""",
            u,
            u,
            msg_id,
            msg_id,
            expired,
            now(),
            now(),
        ).fetchall()
        for row in rows:
            try:
                value = dec(row["media"])
            except Exception:  # Unreadable token. The cache sweep handles orphan files.
                continue
            if len(value) > 2 and value[2]:
                self.unlink_media(value[1])

        if msg_id is None:
            for row in self.q(
                """select token from media_cache
                where (%s::bigint is null or owner_id=%s)
                and (not %s or created+30*86400<=%s)""",
                u,
                u,
                expired,
                now(),
            ).fetchall():
                self.unlink_media(row["token"])

    def retry_media(self, event, media, until):
        """One bounded retry. Deleted, expired or disconnected records stay unavailable."""
        from drive_delta import enqueue_media

        u, c = self.u, self.delivery_link
        if not c or now() > until or self.link(u) != c or not self.allowed(u):
            return
        since = self.agreed(u).get("media_since")
        if not since:
            return
        msg = self.one(
            """select m.*,e.ts,e.k from events e join msgs m on e.msg=m.id
               where e.id=%s and m.u=%s and m.c=%s and m.expiry>%s and m.t>=%s
               and e.media is null and not e.delivered for update of e""",
            event,
            u,
            c,
            now(),
            since,
        )
        if not msg:
            return
        try:
            saved = self.capture({}, media, u, timeout=6)
        except RetryMedia:
            return
        except MediaTooLarge:
            return self.job(u, ["too_large"], c)
        if not saved:
            return
        blob = enc(saved)
        self.q("update events set media=%s,saved=true,delivered=true where id=%s", blob, event)
        enqueue_media(self, event)
        if msg["k"] == "new":
            self.drive_enqueue(msg, msg["ts"], None, blob, event)
        self.job(u, ["deliver_media", event], c)

    def pending_media(self, u, c, p, stamp, limit=3):
        """Queue captured view-once files the owner has not seen yet."""
        rows = self.q(
            """select e.id from events e join msgs m on m.id=e.msg
               where m.u=%s and m.c=%s and m.p=%s and e.saved and not e.delivered
                 and e.ts<=%s order by e.ts desc,e.id desc limit %s""",
            u,
            c,
            p,
            stamp,
            limit,
        ).fetchall()
        for row in rows:
            self.q("update events set delivered=true where id=%s", row["id"])
            self.job(u, ["deliver_media", row["id"]], c, delay=1)

    def rescue(self, u, c, p, reply):
        """Keep media the owner replied to before Telegram destroys it.

        Some files appear only in the reply. Do not duplicate a successful
        automatic capture when the owner subsequently replies.
        """
        if not isinstance(reply, dict):
            return
        media = attachment(reply)
        if not media or not self.allowed(u):
            return
        known = self.one(
            """select m.id,exists(select 1 from events e where e.msg=m.id and e.saved) saved
            from msgs m where u=%s and c=%s and p=%s and m=%s""",
            u,
            c,
            p,
            reply.get("message_id"),
        )
        if known and (known["saved"] or not timer(reply)):
            return
        try:
            saved = self.capture(reply, media, u)
        except RetryMedia:
            return
        except MediaTooLarge:
            self.job(u, ["too_large"], c)
            return
        if saved:
            self.job(u, ["send_media", saved[0], saved[1]], c, delay=1)

    def check_metadata(self, original):
        if (
            original.get("forward_origin")
            or original.get("paid_media")
            or original.get("has_media_spoiler")
        ):
            return "Проверка пропущена."
        flags = {
            "has_protected_content": "защита содержимого",
            "ttl_seconds": "таймер",
            "is_view_once": "один просмотр",
            "view_once": "один просмотр",
            "self_destruct_time": "самоуничтожение",
            "is_secret": "секретное вложение",
        }
        objects_ = objects(original)
        reasons = list(
            dict.fromkeys(
                label for key, label in flags.items() if any(obj.get(key) for obj in objects_)
            )
        )
        if reasons:
            return (
                "Признаки в ответе Telegram — "
                + ", ".join(reasons)
                + ". Это признаки в ответе, не подтверждение получения оригинала."
            )
        media = attachment(original)
        if not media:
            return "Бот не распознал формат вложения. Запрос не отправлен."
        try:
            info = self.send("getFile", file_id=media[1])
        except APIError as exc:
            if exc.args[0] == 429:
                return "Лимит Telegram. Повторите позже."
            if exc.args[0] in (400, 403):
                return "Telegram отклонил запрос метаданных."
            return "Ошибка Telegram. Повторите позже."
        except (httpx.HTTPError, ValueError):
            return "Не удалось получить ответ Telegram."
        if not isinstance(info, dict):
            return "Не удалось проверить метаданные."
        if info.get("file_path"):
            return "Telegram вернул путь к файлу. Скачивание не проверялось."
        return "Telegram вернул метаданные без пути к файлу."

    def reply_probe(self, u, c, x):
        until, left = self.reply_tests.get((u, c), (0, 0))
        if not left or until < now() or not self.permanent(u) or x.get("sender_business_bot"):
            return False
        p = x.get("chat", {}).get("id")
        author = x.get("from", {}).get("id")
        text = (x.get("text") or "").strip().casefold()
        peer = self.test_peers.get((u, c))
        if (
            p
            and author == p
            and text == "тест медиа"
            and not x.get("forward_origin")
            and not peer
            and x.get("date", 0) >= until - 300
        ):
            self.test_peers[(u, c)] = (p, x["date"], x["message_id"], 0)
            self.job(
                u,
                [
                    "reply_result",
                    "Тестовый чат подключён. Пришлите новые фото со второго аккаунта.",
                ],
                c,
            )
            return True
        if (
            peer
            and peer[0] == p
            and author == p
            and any(k in x for k in ("photo", "video", "video_note", "voice"))
        ):
            if x.get("date", 0) >= peer[1] and x.get("message_id", 0) > peer[2] and peer[3] < 5:
                self.test_peers[(u, c)] = (*peer[:3], peer[3] + 1)
                if not attachment(x):
                    result = "Нет доступного идентификатора файла."
                elif timer(x):
                    result = "Есть ID файла и признак таймера или защиты."
                else:
                    result = "Есть ID файла, признаков таймера нет."
                self.job(u, ["reply_result", f"Без ответа · №{peer[3] + 1} · " + result], c)
            return True
        if author != u or text != "тест":
            return False
        original = x.get("reply_to_message") or {}
        labels = {
            "photo": "Фото",
            "video": "Видео",
            "voice": "Голосовое",
            "video_note": "Кружок",
            "document": "Документ",
            "animation": "Анимация",
        }
        kind = next((key for key in labels if original.get(key)), None)
        item = original.get(kind)
        parts = item if isinstance(item, list) else [item]
        has_id = any(isinstance(part, dict) and bool(part.get("file_id")) for part in parts)
        if not original:
            result = "Telegram не передал исходное сообщение (reply_to_message)."
        elif not kind:
            result = "Исходное сообщение есть. Полей медиа нет."
        elif not has_id:
            result = labels[kind] + " · поле file_id отсутствует."
        elif not peer or peer[0] != p:
            result = (
                labels[kind]
                + " · поле file_id есть. Сначала отправьте «тест медиа» со второго аккаунта."
            )
        elif (
            original.get("from", {}).get("id") != p
            or original.get("chat", {}).get("id") != p
            or original.get("date", 0) < peer[1]
            or original.get("message_id", 0) <= peer[2]
        ):
            result = "Нужно новое вложение из тестового чата."
        else:
            result = labels[kind] + " · file_id есть.\n" + self.check_metadata(original)
        self.reply_tests[(u, c)] = (until, left - 1)
        if left == 1:
            self.test_peers.pop((u, c), None)
        self.job(u, ["reply_result", result], c)
        return True

    def business(self, k, x, upd):
        if "message_auto_delete_timer_changed" in x:
            return
        c = x["business_connection_id"]
        chat = x["chat"]
        p = chat["id"]
        u = self.val("select u from links where c=%s and active", c)
        if not u or chat["type"] != "private" or p == u:
            return
        self.lock(u)
        a = self.agreed(u)
        user = self.user(u)
        if not a or not user["trial"] or user["blocked"] or c != self.link(u):
            return
        self.q("select pg_advisory_xact_lock(%s)", p)
        # The owner's active connection is sufficient. A peer's opt-out or
        # legacy consent row must not prevent the archive from being written.
        since = self.val("select stamp from links where c=%s and u=%s and active", c, u)
        if since is None:
            return
        if k in ("new", "edit") and self.reply_probe(u, c, x):
            return
        active = self.permanent(u) or now() < self.end(u)
        notices = []
        delete = k == "del"
        for m in x["message_ids"] if delete else [x["message_id"]]:
            msg = self.one("select * from msgs where u=%s and c=%s and p=%s and m=%s", u, c, p, m)
            media = None
            retry = None
            if delete:
                if not msg or msg["expiry"] <= now():
                    self.val(
                        "insert into pending_deletes values(%s,%s,%s,%s,%s,%s) on conflict do nothing returning m",
                        u,
                        c,
                        p,
                        m,
                        now(),
                        upd,
                    )
                    continue
                body = None
                ts = None
            else:
                if k == "new" and x.get("from", {}).get("id") == u:
                    self.rescue(u, c, p, x.get("reply_to_message"))
                has_media = any(key in x for key in MEDIA)
                mark = timer(x)
                # Timer media is always captured before Telegram destroys it.
                # Protected text without media is still skipped.
                if any(x.get(i) for i in SKIP_FLAGS) or (
                    x.get("has_protected_content") and not has_media
                ):
                    return
                if has_media:
                    media = attachment(x)
                    if (
                        not media
                        or not a["media_since"]
                        or x["date"] < a["media_since"]
                        or not active
                    ):
                        return
                    if mark:
                        try:
                            if any(
                                (obj.get("file_size") or 0) > MAX_MEDIA_BYTES for obj in objects(x)
                            ):
                                raise MediaTooLarge
                            media = self.capture(x, media, u)
                        except RetryMedia as exc:
                            retry = (media, max(1, exc.args[0]))
                            media = None
                        except MediaTooLarge:
                            self.job(u, ["too_large"], c)
                            return
                elif not x.get("text") or x.get("caption") or x.get("media_group_id"):
                    return
                author = x.get("from", {}).get("id")
                if author not in (u, p) or x["date"] < max(since, a["since"]):
                    return
                if not active and not a["extra"]:
                    continue
                expiry = x["date"] + (30 if active else 7) * D
                if (msg.get("expiry") or expiry) <= now():
                    return
                if not msg:
                    who = " ".join(
                        filter(
                            None,
                            [
                                chat.get("first_name"),
                                chat.get("last_name"),
                                "@" + chat["username"] if chat.get("username") else None,
                            ],
                        )
                    ) or str(p)
                    msg = self.one(
                        "insert into msgs(u,c,p,m,t,expiry,author,who) values(%s,%s,%s,%s,%s,%s,%s,%s) returning *",
                        u,
                        c,
                        p,
                        m,
                        x["date"],
                        expiry,
                        author,
                        enc(who),
                    )
                body = enc(x.get("caption") or "") if has_media else enc(x["text"])
                ts = x.get("edit_date", x["date"])
            saved = bool(media) and len(media) > 2 and bool(media[2])
            blob = enc([media[0], media[1], saved]) if media else None
            e = self.val(
                "insert into events(msg,k,ts,received,body,upd,media,saved) "
                "values(%s,%s,%s,%s,%s,%s,%s,%s) on conflict do nothing returning id",
                msg["id"],
                k,
                ts,
                now(),
                body,
                upd,
                blob,
                saved,
            )
            from drive_delta import enqueue

            enqueue(self, e, blob)
            if e and retry and retry[1] <= 60 and author == p:
                self.job(u, ["retry_media", e, retry[0], now() + 90], c, delay=retry[1])
            if e and k in ("edit", "del") and msg["author"] == p:
                notices.append(e)
            if e and k == "new":
                self.drive_enqueue(msg, ts, body, blob, e)
            if e and k in ("new", "edit") and self.permanent(u):
                # A failed optional alert must not roll back the archived event.
                try:
                    with self.con.transaction():
                        self.keyword_scan(x, owner=u, connection=c)
                except Exception:
                    logger.exception("keyword scan failed")
            if e and saved:
                # A caption edit may repeat the same media. Auto-send only
                # the first captured attachment for this message.
                self.q("update events set delivered=true where id=%s", e)
                if k == "new" or (
                    author == p
                    and not self.val(
                        "select 1 from events where msg=%s and saved and delivered and id<>%s limit 1",
                        msg["id"],
                        e,
                    )
                ):
                    self.job(u, ["deliver_media", e], c, delay=1)
            if not delete:
                late = self.one(
                    "delete from pending_deletes where u=%s and c=%s and p=%s and m=%s returning *",
                    u,
                    c,
                    p,
                    m,
                )
                if late:
                    late_id = self.val(
                        "insert into events(msg,k,received,upd) values(%s,'del',%s,%s) on conflict do nothing returning id",
                        msg["id"],
                        late["received"],
                        late["upd"],
                    )
                    enqueue(self, late_id, None)
                    if late_id and msg["author"] == p:
                        self.job(u, ["notify", [late_id], 0, "del"], c, delay=2)
                        if media and active:
                            self.job(u, ["deliver_media", late_id], c, delay=3)
            if (
                e
                and k == "del"
                and msg["author"] == p
                and active
                and self.val("select 1 from events where msg=%s and media is not null", msg["id"])
            ):
                self.job(u, ["deliver_media", e], c, delay=3)
            if e and k == "new" and author == u:
                # The owner answered without opening the view-once copy: bring it in.
                self.pending_media(u, c, p, x["date"])

        # Bind every notice to the original connection. Keep deletion batches
        # within the card renderer limit and queue only newly inserted events.
        for start in range(0, len(notices), 12):
            self.job(u, ["notify", notices[start : start + 12], 0, k], c, delay=1)

    def has_subscription(self, u):
        return bool(
            self.val(
                """select 1 from orders o join checkout_links l on l.oid=o.id
            where o.u=%s and l.recurring and ((o.status='checked' and o.expires>%s)
            or exists(select from renewals r join payments pay on pay.charge=r.charge where pay.refund is null and r.original=o.id and r.until_t>%s)) limit 1""",
                u,
                now(),
                now(),
            )
        )

    def payment(self, u, x, refund=False):
        self.lock(u)
        o = self.one(
            "select * from orders where id=%s and u=%s for update", x["invoice_payload"], u
        )
        if not o or x["currency"] != "XTR" or x["total_amount"] != o["stars"]:
            return False
        info = self.one("select * from checkout_links where oid=%s for update", o["id"])
        charge = x.get("telegram_payment_charge_id")
        if refund and not charge:
            return False
        if charge and not refund:
            self.q("select pg_advisory_xact_lock(25,hashtext(%s))", charge)
            if self.val("select 1 from payments where charge=%s", charge):
                return False
        if info.get("recurring"):
            if refund:
                receipt = self.val(
                    "select receipt from renewals where original=%s and charge=%s", o["id"], charge
                )
                if not receipt:
                    return False
                o = dict(o, id=receipt)
            elif charge:
                until = x.get("until_t")
                if (
                    x.get("recurring") is not True
                    or type(until) is not int
                    or until <= 0
                    or o["status"] not in ("paid", "checked")
                ):
                    return False
                if self.val(
                    "select 1 from renewals where charge=%s or (original=%s and until_t=%s)",
                    charge,
                    o["id"],
                    until,
                ):
                    return False
                receipt = "cycle_" + token()
                self.q(
                    "insert into orders(id,u,days,stars,title,expires,status) values(%s,%s,30,%s,%s,%s,'checked')",
                    receipt,
                    u,
                    o["stars"],
                    o["title"],
                    until,
                )
                self.q("insert into renewals values(%s,%s,%s,%s)", charge, o["id"], receipt, until)
                self.q("update orders set status='paid' where id=%s", o["id"])
                o = dict(o, id=receipt, status="checked", days=30, target=None)
            elif self.has_subscription(u):
                return False
        elif x.get("recurring", False) is not False or x.get("until_t") is not None:
            return False
        if refund:
            if not self.val(
                "update payments set refund=%s where charge=%s and oid=%s and refund is null returning u",
                now(),
                charge,
                o["id"],
            ):
                return False
            self.q(
                "update grants set revoked=%s where id=%s or id in(select 'ref'||invitee from rewards where charge=%s)",
                now(),
                "pay" + charge,
                charge,
            )
            self._refund_referral(charge)
            self.q("update orders set status='refund' where id=%s", o["id"])
            self.job(u, ["premium"])
            return True
        if not charge:
            if o["target"] and not self.val(
                "select 1 from msgs join events on events.msg=msgs.id where u=%s and events.id=%s and expiry>%s",
                u,
                int(o["target"]),
                now(),
            ):
                return False
            if o["status"] != "open" or o["expires"] <= now() or self.user(u)["blocked"]:
                return False
            if info:
                plan = self.one(
                    "select days,stars from plans where id=%s and active for share", info["plan"]
                )
                if not plan or plan["days"] != o["days"]:
                    return False
                pct = (
                    self.val("select percent from discounts where code=%s", info["coupon"])
                    if info["coupon"]
                    else 0
                )
                if pct is None or max(1, (plan["stars"] * (100 - pct) + 50) // 100) != o["stars"]:
                    return False
            if info.get("coupon"):
                if not self.val(
                    "update discounts set remaining=remaining-1 where code=%s and remaining>0 and expires>%s returning code",
                    info["coupon"],
                    now(),
                ):
                    return False
                if not self.val(
                    "update checkout_links set recipient=%s where oid=%s and not exists(select 1 from checkout_links where recipient=%s and coupon=%s) returning oid",
                    u,
                    o["id"],
                    u,
                    info["coupon"],
                ):
                    self.q(
                        "update discounts set remaining=remaining+1 where code=%s", info["coupon"]
                    )
                    return False
            self.q("update orders set status='checked' where id=%s", o["id"])
            return True
        if o["status"] != "checked":
            return False
        if not self.val(
            "insert into payments values(%s,%s,%s,%s,%s,null) on conflict do nothing returning charge",
            charge,
            o["id"],
            u,
            o["stars"],
            now(),
        ):
            return False
        self.q("update orders set status='paid' where id=%s", o["id"])
        early = review_key("refund", u, x)
        if self.val("select 1 from prime_review where digest=%s for update", early):
            self.q("update payments set refund=%s where charge=%s", now(), charge)
            self.q("update orders set status='refund' where id=%s", o["id"])
            self.q("delete from prime_review where digest=%s", early)
            return True
        if self.val(
            "select 1 from prime_review where refund_key=%s limit 1", refund_key("refund", x)
        ):
            raise ValueError("unresolved refund conflict")
        if not info.get("gift") and not self.grant(u, "pay" + charge, o["days"]):
            raise ValueError("grant collision")
        if self.val("select count(*) from payments where u=%s and refund is null", u) == 1:
            self.reward(u, "pay", charge)
        self.job(u, ["claim", info["claim"]] if info.get("gift") else ["paid", o["target"]])
        return True


# Local Stars bridge. Kernel credentials authenticate both ends.
class PeerError(RuntimeError):
    """The peer account is missing or the service identity cannot be read."""


@lru_cache(maxsize=8)
def _uid(name):
    import pwd

    try:
        return pwd.getpwnam(name).pw_uid
    except KeyError as exc:
        raise PeerError(f"system user {name!r} not found") from exc


def peer_user(sock, name):
    import socket
    import struct

    uid = _uid(name)
    return struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1] == uid


def wallet_call(method, **params):
    import socket

    if method != "createInvoiceLink":
        raise APIError(400, 0)
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(7)
            s.connect(WALLET_SOCKET)
            if not wallet_peer(s):
                raise ValueError
            s.sendall(json.dumps(params).encode() + b"\n")
            with s.makefile("rb") as f:
                return json.loads(f.readline(4096))
    except (OSError, ValueError, KeyError) as e:
        raise APIError(503, 5) from e


WALLET_MARKER = Path("/etc/toplyte-wallet.enabled")
WALLET_SOCKET = "\0toplyte.prime.wallet.11"


_IDENTITY_TTL = 5.0
_identity_cache = {"at": float("-inf"), "value": None}
_identity_lock = threading.Lock()


def wallet_identity():
    # Every invoice and every health tick resolves the service identity.
    # systemctl can take up to the 0.8 s timeout, so cache the result briefly.
    with _identity_lock:
        if time.monotonic() - _identity_cache["at"] >= _IDENTITY_TTL:
            _identity_cache["value"] = _read_wallet_identity()
            _identity_cache["at"] = time.monotonic()
        return _identity_cache["value"]


def _read_wallet_identity():
    import subprocess

    try:
        raw = subprocess.check_output(
            [
                "/usr/bin/systemctl",
                "show",
                "toplyte-wallet.service",
                "-p",
                "MainPID",
                "-p",
                "ActiveState",
            ],
            stderr=subprocess.DEVNULL,
            timeout=0.8,
            text=True,
        )
        props = dict(line.split("=", 1) for line in raw.splitlines())
        pid = int(props["MainPID"])
        if props["ActiveState"] != "active" or pid <= 1:
            return None
        status = Path(f"/proc/{pid}/status").read_text()
        # Linux SO_PEERCRED reports the effective UID (real, effective, saved, fs).
        _, _, effective, *_ = next(
            line for line in status.splitlines() if line.startswith("Uid:")
        ).split()
        uid = int(effective)
        return pid, uid
    except (OSError, ValueError, KeyError, StopIteration, IndexError, subprocess.SubprocessError):
        return None


def wallet_peer(sock):
    import socket
    import struct

    if not WALLET_MARKER.exists():
        return peer_user(sock, "shopbot")
    pid, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    return (pid, uid) == wallet_identity()


def wallet_status():
    import socket

    external = WALLET_MARKER.exists()
    if external and not wallet_identity():
        return "service"
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(0.3)
            s.connect(WALLET_SOCKET)
            return "ok" if wallet_peer(s) else "conflict"
    except PeerError:
        return "peer"
    except (OSError, KeyError):
        return "socket"


def wallet_ready():
    return wallet_status() == "ok"
