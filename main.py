import collections
import logging
import os
import threading
import time
from itertools import groupby
from pathlib import Path

import psycopg

from admin import Admin
from core import LOCAL, APIError, D, admin_ids, api, db, dec, enc, migrate, now, token
from gdrive import DriveBusy, DriveMissing
from panel_access import panel
from ui import HIDDEN, MENU, PUBLIC

logger = logging.getLogger("spy")

TYPES = [
    "message",
    "callback_query",
    "business_connection",
    "business_message",
    "edited_business_message",
    "deleted_business_messages",
    "pre_checkout_query",
    "edited_message",
    "channel_post",
    "edited_channel_post",
]


_gdrive_flush_lock = threading.Lock()


def _safe_drive_name(name):
    """Keep peer labels safe for local sync without truncating the suffix."""
    cleaned = "".join(ch if ch not in "/\\\n\r\t" and ord(ch) >= 32 else "-" for ch in name)
    return " ".join(cleaned.split()).strip()[:100] or "chat"


class Bot(Admin):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.rates = collections.Counter()
        self.rate_window = None
        self.drive_worker_enabled = False
        self.drive_client = None

    def checkout(self, x):
        # Only the existing payment bot may route Spy invoices here.
        m = x.get("message", {})
        payment = (
            x.get("pre_checkout_query")
            or m.get("successful_payment")
            or m.get("refunded_payment")
            or {}
        )
        if self.pay_send is None or not payment.get("invoice_payload", "").startswith("spy_"):
            return
        with self.con.transaction():
            # Telegram assigns independent update IDs to each bot.
            if not self.val(
                "insert into seen values(%s,%s) on conflict do nothing returning id",
                -1 - x["update_id"],
                now(),
            ):
                return
            y = x.get("pre_checkout_query")
            if y:
                u = y["from"]["id"]
                self.context(u)
                ok = self.payment(u, y)
                # Answering a pre-checkout query is a Bot API call to Telegram
                # itself; the wallet only creates invoices.
                return self.send(
                    "answerPreCheckoutQuery",
                    pre_checkout_query_id=y["id"],
                    ok=ok,
                    **(
                        {}
                        if ok
                        else {"error_message": self.tr("Заказ недоступен|Order unavailable")}
                    ),
                )
            m = x.get("message", {})
            u = m.get("from", {}).get("id")
            if (
                not u
                or m.get("chat", {}).get("type") != "private"
                or m["chat"]["id"] != u
                or "business_connection_id" in m
            ):
                return
            for key in ("successful_payment", "refunded_payment"):
                if key in m:
                    return self.payment(u, m[key], key == "refunded_payment")

    def update(self, x):
        with self.con.transaction():
            i = x["update_id"]
            if not self.val(
                "insert into seen values(%s,%s) on conflict do nothing returning id", i, now()
            ):
                return
            if "business_connection" in x:
                return self.connect(x["business_connection"])
            for key, k in zip(TYPES[3:6], ["new", "edit", "del"], strict=True):
                if key in x:
                    return self.business(k, x[key], i)
            if "pre_checkout_query" in x:
                return self.checkout(x)
            for key in ("message", "edited_message", "channel_post", "edited_channel_post"):
                if key in x and x[key].get("chat", {}).get("type") in (
                    "group",
                    "supergroup",
                    "channel",
                ):
                    return self.keyword_scan(x[key])
            cb = x.get("callback_query")
            m = (cb or x).get("message", {})
            u = (cb or m).get("from", {}).get("id")
            if (
                not u
                or m.get("chat", {}).get("type") != "private"
                or m["chat"]["id"] != u
                or "business_connection_id" in m
            ):
                return
            text = m.get("text", "").strip()
            cmd, _, arg = text.partition(" ")
            cmd = cmd.split("@")[0].removeprefix("/") if cmd.startswith("/") else ""
            if "successful_payment" in m or "refunded_payment" in m:
                return self.checkout(x)
            if not self.user(u):
                if cmd not in MENU and cmd != "admin":
                    return
                src = (
                    self.val("select code from campaigns where code=%s", arg[4:])
                    if arg.startswith("src_")
                    else None
                )
                ref = (
                    self.val("select u from users where code=%s and u!=%s", arg[4:], u)
                    if arg.startswith("ref_")
                    else None
                )
                self.q(
                    "insert into users(u,lang,joined,code,src,sponsor) values(%s,%s,%s,%s,%s,%s)",
                    u,
                    "ru" if m["from"].get("language_code", "").startswith("ru") else "en",
                    now(),
                    token(),
                    src,
                    ref,
                )
            actor = (cb or m)["from"]
            if actor.get("username"):
                digest = self.handle_key(actor["username"])
                self.q("delete from handles where digest=%s and u<>%s", digest, u)
                self.q(
                    "insert into handles(u,digest,username) values(%s,%s,%s) on conflict(u) do update set digest=excluded.digest,username=excluded.username",
                    u,
                    digest,
                    enc(actor["username"]),
                )
            else:
                self.q("delete from handles where u=%s", u)
            if cmd == "start" and arg.startswith("src_"):
                self.q(
                    "insert into starts select %s,code,%s,%s from campaigns where code=%s",
                    u,
                    now(),
                    i,
                    arg[4:],
                )
            self.lock(u)
            self.context(u)
            r = self.user(u)

            if cb:
                try:
                    self.send("answerCallbackQuery", callback_query_id=cb["id"])
                except APIError:
                    pass
            window = now() // 10
            if window != self.rate_window:
                self.rate_window = window
                self.rates.clear()
            self.rates[u] += 1
            if self.rates[u] > 12:
                if self.rates[u] == 13:
                    count = self.val(
                        """insert into throttle values(%s,%s,1) on conflict(u) do update set until_t=excluded.until_t,
                    strikes=case when throttle.until_t<excluded.until_t-3600 then 1 else throttle.strikes+1 end returning strikes""",
                        u,
                        now() + 10,
                    )
                    if count >= 3:
                        self.q("update throttle set until_t=%s where u=%s", now() + 300, u)
                        self.alert(
                            "spam",
                            "Повторный спам. Лимит включён на 5 минут.|Repeated spam. Five-minute cooldown applied.",
                        )
                return
            if (
                self.val("select 1 from throttle where u=%s and until_t>%s", u, now())
                and cmd != "paysupport"
            ):
                return
            if r["state"] or r["muted"]:
                self.q("update users set state=null,muted=false where u=%s", u)
            if not cb and cmd == "panel_stop":
                return panel(self, [cmd])
            if cb:
                blob = self.val(
                    "delete from buttons where u=%s and id=%s and expires>%s returning action",
                    u,
                    cb.get("data", ""),
                    now(),
                )
                act = dec(blob) if blob else ["stale"]
                if act[:2] in (["admin", "prime_save"], ["admin", "save_copy"]):
                    state = dec(r["state"]) if r["state"] else []
                    if not state or state[0] < now() or state[1:] != ["pending_publish", act[-1]]:
                        act = ["stale"]
                if act[:2] == ["admin", "video_save"] and (
                    not r["state"] or dec(r["state"]) != [act[2], "video_preview", act[3]]
                ):
                    act = ["stale"]
            elif (
                not r["blocked"]
                and text
                and not m.get("forward_origin")
                and (key := self.admin_key(text))
                and (self.role or key == ["hide_panel"])
            ):
                if key == ["hide_panel"]:
                    return self.send(
                        "sendMessage",
                        chat_id=u,
                        text=self.tr("Панель скрыта|Panel hidden"),
                        reply_markup={"remove_keyboard": True},
                    )
                act = key
            elif (
                self.admin
                and r["state"]
                and text
                and cmd not in ("admin", "cancel")
                and dec(r["state"])[1] == "edit_copy"
            ):
                until, _, lang, slot = dec(r["state"])
                act = ["admin", "preview_copy", lang, slot, m] if until >= now() else ["stale"]
            elif (
                self.admin
                and r["state"]
                and dec(r["state"])[1] == "gold_user"
                and (not cmd or m.get("forward_origin"))
            ):
                origin = m.get("forward_origin") or {}
                sender = origin.get("sender_user") or m.get("forward_from") or {}
                target = sender.get("id") or (
                    int(text) if not origin and text.isdecimal() and len(text) <= 16 else 0
                )
                if not origin and text.startswith("@"):
                    target = (
                        self.val("select u from handles where digest=%s", self.handle_key(text[1:]))
                        or 0
                    )
                act = ["admin", "gift_choose", target] if dec(r["state"])[0] >= now() else ["stale"]
            elif cmd == "panel" and not m.get("forward_origin"):
                act = [cmd]
            elif cmd == "start" and arg.startswith("gold_"):
                act = ["claim", arg[5:]]
            elif cmd == "replytest" and self.admin:
                act = ["replytest"]
            elif cmd == "start" and arg.startswith("chat_"):
                act = ["stale"]
            elif cmd:
                act = [cmd] if cmd in MENU or cmd == "admin" else ["stale"]
            elif self.admin and r["state"] and dec(r["state"])[1] == "prime_image":
                until, _, lang = dec(r["state"])
                act = ["admin", "prime_upload", lang, m] if until >= now() else ["stale"]
            elif self.admin and r["state"] and dec(r["state"])[1] == "start_video":
                act = ["admin", "video_receive", dec(r["state"])[0], m]
            elif text and r["state"]:
                act = ["input", text, *dec(r["state"])]
            else:
                act = ["home"]
            if not self.admin and (
                act[0] in HIDDEN
                or act[:2] == ["view", "export"]
                or (act[0] == "input" and len(act) > 3 and act[3] in ("query", "period", "promo"))
            ):
                act = ["home"]
            if r["blocked"] and act[0] not in (
                "support",
                "paysupport",
                "input",
            ):
                return self.say("Аккаунт ограничен|Account restricted")
            if r["blocked"] and act[0] == "input" and act[3] != "ticket":
                return
            try:
                with self.con.transaction():
                    if act[0] in ("panel", "panel_stop", "panel_confirm"):
                        return panel(self, act)
                    if act[0] == "input":
                        return self.input(*act[1:])
                    if act[0] == "ads":
                        self.back = ["settings"]
                    if act[0] == "accept":
                        self.back = ["connect"]
                    if act[0] == "detail":
                        self.back = ["history"]
                    if act[0] == "range" or (act[0] == "view" and act[1] != "stats"):
                        self.back = [act[1]]
                    if act[0] in ("purchases", "promo", "buy"):
                        self.back = ["premium"]
                    if cb and self.admin and act[0] in ("gdrive", "storage", "keywords"):
                        self.back = ["admin"] if act[0] == "gdrive" else ["admin", "more"]
                    if cb and act[0] in (
                        "gdrive",
                        "storage",
                        "keywords",
                        "home",
                        "profile",
                        "gifts",
                        "claim",
                        "discount",
                        "giftshop",
                        "ref",
                        "support",
                        "admin",
                        "settings",
                        "help",
                        "languages",
                        "premium",
                        "renew",
                        "buy",
                        "history",
                        "peer",
                        "chats",
                        "peer_search",
                        "weekly",
                        "news",
                        "stats",
                        "export",
                        "export_chat",
                        "connect",
                        "guide",
                        "trouble",
                        "media",
                        "ref",
                        "demo",
                        "retention",
                        "accept",
                        "terms",
                        "view",
                        "list",
                        "languages",
                        "check",
                        "purchases",
                    ):
                        self.edit_id = m.get("message_id")
                        self.photo = bool(m.get("photo") or m.get("video") or m.get("animation"))
                    return self.show(*act)
            except (ValueError, OverflowError, psycopg.IntegrityError, psycopg.DataError):
                return self.say("Проверьте формат и повторите|Check format and retry")

    def queue_warnings(self, batch):
        created = self.q(
            """insert into warnings(u,until_t,phase)
            select * from unnest(%s::bigint[],%s::bigint[],%s::text[])
            on conflict do nothing returning u,until_t""",
            *[list(col) for col in zip(*batch, strict=True)],
        )
        jobs = [(r["u"], enc(["warn", r["until_t"]])) for r in created]
        if jobs:
            owners, actions = zip(*jobs, strict=True)
            self.q(
                """insert into jobs(u,action,due) select u,action,%s
                from unnest(%s::bigint[],%s::bytea[]) as b(u,action)""",
                now(),
                list(owners),
                list(actions),
            )

    def tick(self):
        with self.con.transaction():
            self.q(
                "update users set blocked=false where u in (select u from restrictions where until_t<=%s)",
                now(),
            )
            self.q("delete from restrictions where until_t<=%s", now())
            self.prune_media()
            self.q("delete from msgs where expiry<=%s", now())
            self.q("delete from pending_deletes where received<%s", now() - D)
            self.q("delete from seen where t<%s", now() - 3 * D)
            self.q("delete from buttons where expires<=%s", now())
            self.q("delete from tickets where t<%s", now() - 30 * D)
            # Unmatched payments stay for manual reconciliation, not forever.
            self.q("delete from prime_review where last_seen<%s", now() - 30 * D)
            from core import WALLET_MARKER

            if WALLET_MARKER.exists():
                monitor_wallet(self)
            import monitoring

            if monitoring.installed() or os.getenv("ALERTS") == "yes":
                try:
                    with self.con.transaction():
                        monitoring.notify(self)
                except Exception:
                    logger.exception("Operations checks failed")
            if os.getenv("ALERTS") == "yes":
                if self.val("select 1 from health where k='backup' and t<%s", now() - 36 * 3600):
                    self.alert(
                        "backup",
                        "Нет свежей отметки о резервном копировании.|Backup heartbeat overdue.",
                    )
                if self.val(
                    "select 1 from health where k in ('delivery','job_error','update_error') and t>%s",
                    now() - 60,
                ):
                    self.alert(
                        "processing",
                        "Ошибки при обработке событий. Проверьте раздел «Система».|Processing errors. Check system health.",
                    )
                import shutil

                import psutil

                if (
                    psutil.virtual_memory().percent >= 90
                    or shutil.disk_usage("/").free < 2**30
                    or psutil.getloadavg()[0] > 2 * (os.cpu_count() or 1)
                ):
                    self.alert(
                        "resources",
                        "Высокая нагрузка или мало места. Откройте «Система».|Check system load and disk space.",
                    )
                if self.val("select count(*) from jobs where due<%s", now() - 120) > 20:
                    self.alert("queue", "Задержка доставки сообщений.|Delivery queue delayed.")
            self.q(
                "update checkout_links set url=null where url is not null and oid in(select id from orders where expires<=%s)",
                now(),
            )
            stamp = now()
            sunday = (
                ((stamp + 10800 - 3 * D - 18 * 3600) // (7 * D)) * 7 * D + 3 * D + 18 * 3600 - 10800
            )
            for row in self.q(
                "update weekly set last_sent=%s where last_sent<%s returning u", sunday, sunday
            ):
                if link := self.link(row["u"]):
                    self.job(row["u"], ["digest", sunday], link)
            for record in self.q(
                "select * from planned where active and due>0 and due<=%s for update skip locked",
                stamp,
            ):
                if not self.permanent(record["creator"]) and not self.val(
                    "select 1 from team where u=%s and role='manager'", record["creator"]
                ):
                    self.q("update planned set active=false where id=%s", record["id"])
                    continue
                period = record["period"]
                due = (
                    record["due"] + ((stamp - record["due"]) // period + 1) * period
                    if period
                    else 0
                )
                self.q("update planned set due=%s where id=%s", due, record["id"])
                batch = token()
                self.q("insert into batches(id,status) values(%s,'run')", batch)
                self.q(
                    "insert into jobs(u,action,due,batch) select u,%s,%s,%s from users where not blocked and not muted",
                    enc(["news_delivery", record["id"]]),
                    stamp,
                    batch,
                )
            # Stream one ordered snapshot instead of reading grants once per account.
            stamp = now()
            with self.con.cursor(name="expiry_scan") as cur:
                cur.itersize = 1000
                cur.execute("""select g.u,g.t,g.d,g.revoked from grants g
                    join users using(u) join consent using(u)
                    where trial is not null and not muted and not blocked
                    order by g.u,g.t,g.id""")
                batch = []
                for u, rows in groupby(cur, key=lambda row: row["u"]):
                    if self.permanent(u):
                        continue
                    end = self.grant_end(rows)
                    if not end - D <= stamp < end + D:
                        continue
                    phase = "before" if stamp < end else "after"
                    batch.append((u, end, phase))
                    if len(batch) == 500:
                        self.queue_warnings(batch)
                        batch = []
                if batch:
                    self.queue_warnings(batch)
            for c in self.q(
                "update campaigns set due=%s+freq where active and due<=%s returning *",
                now(),
                now(),
            ):
                for r in self.q("select u,lang from users where ads and not blocked"):
                    self.job(r["u"], ["ad", c[r["lang"]], c["code"]])
            # One message a day with activity stats, after 09:00 UTC.
            try:
                if os.getenv("DIGEST") == "yes":
                    # Send once the clock passes 09:00 UTC and the stored
                    # heartbeat is older than today's 09:00.
                    today09 = stamp - (stamp % 86400) + 9 * 3600
                    last = int(
                        self.val("select coalesce(max(t),0) from health where k='digest'") or 0
                    )
                    if stamp % 86400 >= 9 * 3600 and last < today09:
                        self.q(
                            "insert into health values('digest',%s) "
                            "on conflict(k) do update set t=excluded.t",
                            stamp,
                        )
                        since = stamp - 86400
                        lines = int(self.val("select count(*) from msgs where t>=%s", since) or 0)
                        people = int(
                            self.val(
                                "select count(distinct p) from msgs where t>=%s",
                                since,
                            )
                            or 0
                        )
                        joined = int(
                            self.val("select count(*) from users where joined>=%s", since) or 0
                        )
                        self.alert(
                            "daily_digest",
                            f"📊 За сутки: {lines} сообщений из {people} чатов, +{joined} участников."
                            f"|📊 Last 24h: {lines} messages from {people} chats, +{joined} new users.",
                        )
            except Exception:
                logger.exception("daily digest failed")
            self.q(
                "insert into health values('worker',%s) on conflict(k) do update set t=excluded.t",
                now(),
            )

        heartbeat("worker")

    def gdrive_flush(self, force=False):
        """Synchronous bounded pass. Only the dedicated worker schedules passes."""
        from gdrive import GDrive

        if not GDrive.configured() or not _gdrive_flush_lock.acquire(blocking=False):
            return None
        try:
            if not force and (
                self.val("select 1 from health where k='gdrive' and t>%s", now() - 60)
                or not self.val("select 1 from drive_outbox where status='pending' limit 1")
            ):
                return None
            gd = self.drive_client or GDrive()
            try:
                stats = self._drive_batch(gd)
                mark(self.con, "gdrive")
                return stats
            finally:
                if not self.drive_client:
                    gd.close()
        finally:
            _gdrive_flush_lock.release()

    def _drive_lines(self, gd, group, label, stats, cutoff):
        from datetime import datetime

        key = group["u"], group["p"], group["day"]
        # Never re-read closed parts. Legacy files larger than the cap stay intact.
        previous = self.q(
            "select ts,id,sender,line,part,file_id from drive_outbox where kind='line' "
            "and status='done' and (u,p,day)=(%s,%s,%s) order by part desc limit 500",
            *key,
        ).fetchall()
        part = previous[0]["part"] if previous else 1
        previous = [r for r in previous if r["part"] == part]
        if len(previous) == 500:
            part += 1
            previous = []
        pending = self.q(
            "select id,ts,sender,line from drive_outbox where kind='line' and status='pending' "
            "and (u,p,day)=(%s,%s,%s) and updated<=%s order by id limit %s",
            *key,
            cutoff,
            500 - len(previous),
        ).fetchall()
        if not pending:
            return
        ids = [r["id"] for r in pending]
        rows = sorted(previous + pending, key=lambda r: (r["ts"], r["id"]))
        body = "".join(
            f"[{datetime.fromtimestamp(r['ts'], LOCAL):%Y-%m-%d %H:%M %Z}] {r['sender']}: {r['line']}\n"
            for r in rows
        ).encode()
        try:
            cached = previous[0]["file_id"] if previous else None
            file_id = cached
            if cached:
                try:
                    gd.patch(cached, body, "text/plain")
                except DriveMissing:
                    file_id = None
            if not file_id:
                suffix = f" · {part}" if part > 1 else ""
                name = f"{label(group)}{suffix} — {group['day']}.txt"
                file_id = gd.upload(name, body, "text/plain")
        except Exception as exc:
            self._drive_failure(ids, exc, stats)
            return
        if previous and cached != file_id:
            ids.extend(r["id"] for r in previous)
        # Only acknowledge this snapshot, never rows committed during the HTTP call.
        self.q(
            "update drive_outbox set status='done',part=%s,file_id=%s,updated=%s,error=null "
            "where id=any(%s)",
            part,
            file_id,
            now(),
            ids,
        )
        stats["line"] += 1

    def _drive_failure(self, ids, exc, stats):
        # Don't persist Telegram file URLs (they include the bot token).
        logger.warning("Drive upload failed: %s", type(exc).__name__)
        if isinstance(exc, DriveBusy):
            raise exc
        rows = self.q(
            "update drive_outbox set attempts=attempts+1,error=%s,updated=%s,"
            "status=case when attempts>=4 then 'lost' else 'pending' end "
            "where id=any(%s) and status='pending' returning status",
            type(exc).__name__,
            now(),
            ids,
        )
        stats["lost"] += sum(r["status"] == "lost" for r in rows)

    def _drive_batch(self, gd):
        from concurrent.futures import ThreadPoolExecutor

        stats = {"line": 0, "media": 0, "lost": 0}
        names = {}

        def label(row):
            key = row["u"], row["p"]
            if key not in names:
                who = self.val(
                    "select who from msgs where u=%s and p=%s order by id desc limit 1", *key
                )
                peer = _safe_drive_name(dec(who) if who else str(key[1]))
                names[key] = f"{peer} [{key[0]}-{key[1]}]"
            return names[key]

        # Avoid exhausting failed items on consecutive backlog passes.
        cutoff = now() - 60 if self.drive_client else now()
        for group in self.q(
            "select u,p,day from drive_outbox where kind='line' and status='pending' "
            "and updated<=%s group by u,p,day order by min(updated),min(id) limit 60",
            cutoff,
        ):
            self._drive_lines(gd, group, label, stats, cutoff)

        media = self.q(
            "select * from drive_outbox where kind='media' and status='pending' "
            "and updated<=%s order by updated,id limit 40",
            cutoff,
        ).fetchall()
        # Only HTTP/file work runs in parallel. Keep SQL and UI state on this thread.
        with ThreadPoolExecutor(max_workers=2) as pool:
            for start in range(0, len(media), 2):
                jobs = []
                for row in media[start : start + 2]:
                    original = None
                    if row["saved"]:
                        original = self.val(
                            "select name from media_cache where token=%s", row["ref"]
                        )
                    job = pool.submit(upload_media, gd, self.send, row, label(row), original)
                    jobs.append((row["id"], job))
                busy = None
                for item_id, job in jobs:
                    try:
                        job.result()
                    except DriveBusy as exc:
                        busy = exc
                        self.q("update drive_outbox set error='DriveBusy' where id=%s", item_id)
                    except Exception as exc:
                        self._drive_failure([item_id], exc, stats)
                    else:
                        self.q(
                            "update drive_outbox set status='done',updated=%s,error=null where id=%s",
                            now(),
                            item_id,
                        )
                        stats["media"] += 1
                if busy:
                    raise busy
        return stats

    def work(self):
        with self.con.transaction():
            j = self.one(
                """select * from jobs where due<=%s and (batch is null or exists(select from batches where id=batch and status='run')) order by batch nulls first,due,id limit 1 for update skip locked""",
                now(),
            )
            if not j:
                return False
            u = j["u"]
            ok = False
            try:
                # A corrupt action blob or a deleted user must not pin the
                # queue: the retry/dead-letter path below covers them too.
                self.context(u)
                a = dec(j["action"])
                if j["c"] and a == ["home"]:
                    self.q("delete from jobs where id=%s", j["id"])
                    return True
                r = self.user(u)
                self.delivery_link = j["c"]
                if (
                    not r["muted"]
                    and (not r["blocked"] or a[0] == "answer")
                    and (a[0] != "notify" or j["c"])
                    and (not j["c"] or self.link(u) == j["c"])
                ):
                    if a[0] == "keyword_hit":
                        self.keyword_hit(*a[1:])
                        ok = True
                    elif a[0] == "retry_media":
                        self.retry_media(*a[1:])
                        ok = True
                    elif a[0] == "news_delivery":
                        item = self.one(
                            "select body,creator from planned where id=%s and active", a[1]
                        )
                        if item and (
                            self.permanent(item["creator"])
                            or self.val(
                                "select 1 from team where u=%s and role='manager'",
                                item["creator"],
                            )
                        ):
                            self.say(
                                dec(item["body"]),
                                raw=True,
                                root=True,
                            )
                            ok = True
                    elif a[0] == "ad":
                        if (
                            r["ads"]
                            and not self.allowed(u)
                            and (
                                len(a) == 2
                                or self.val("select active from campaigns where code=%s", a[2])
                            )
                        ):
                            self.say(a[1], raw=True)
                            ok = True
                    else:
                        self.show(*a)
                        ok = True
            except Exception as e:
                code, delay = e.args if isinstance(e, APIError) else (0, 10)
                if code == 403:
                    self.q("update users set muted=true where u=%s", u)
                elif j["tries"] < 5 and code != 400:
                    self.q(
                        "update jobs set tries=tries+1,due=%s where id=%s",
                        now() + delay * 2 ** j["tries"],
                        j["id"],
                    )
                    return True
                mark(self.con, "delivery")
            self.q("delete from jobs where id=%s", j["id"])
            if j["batch"]:
                self.q(
                    "update batches set sent=sent+%s,failed=failed+%s where id=%s",
                    int(ok),
                    int(not ok),
                    j["batch"],
                )
            return True


def upload_media(gd, send, row, label, original):
    from datetime import UTC, datetime

    from core import media_bytes

    raw, mime, ext = media_bytes(send, row, original)
    stamp = datetime.fromtimestamp(row["ts"], UTC)
    name = f"{label} — {row['day']} — {stamp:%H%M%S} — {row['media_kind']} · {row['id']}{ext}"
    # On retry a timed-out create may already have succeeded.
    if row["error"]:
        gd.upload(name, raw, mime)
    else:
        gd.create(name, raw, mime)


def drive_worker(name, stop):
    """Isolate Drive from polling, delivery and their database transactions."""
    import drive_delta
    from gdrive import GDrive

    while not stop.is_set():
        if drive_delta.enabled():
            try:
                drive_delta.run(name, stop, Bot)
            except Exception as exc:
                logger.warning("Delta worker retry: %s", type(exc).__name__)
                stop.wait(15)
            continue
        if not GDrive.configured():
            stop.wait(30)
            continue
        gd = GDrive()
        try:
            with db() as con:
                bot = Bot(con, name)
                bot.drive_client = gd
                draining = False
                while not stop.is_set() and not drive_delta.enabled():
                    request = bot.one("select * from drive_requests order by cursor_id limit 1")
                    if request:
                        bot.drive_request(request)
                    stats = bot.gdrive_flush(force=draining)
                    draining = bool(
                        stats
                        and (stats["line"] or stats["media"])
                        and bot.val(
                            "select 1 from drive_outbox where status='pending' and updated=0 limit 1"
                        )
                    )
                    stop.wait(1 if request or draining else 5)
        except Exception as exc:
            logger.warning("Drive worker retry: %s", type(exc).__name__)
            stop.wait(60)
        finally:
            gd.close()


RUNTIME = Path("/run/toplyte-spy")


def heartbeat(key):
    try:
        if RUNTIME.is_dir():
            (RUNTIME / key).touch()
    except OSError:
        logger.warning("Heartbeat unavailable: %s", key)


def mark(con, k):
    con.execute(
        "insert into health values(%s,%s) on conflict(k) do update set t=excluded.t", (k, now())
    )


def worker(name, stop):
    with db() as con:
        b = Bot(con, name)
        last = 0
        while not stop.is_set():
            try:
                if now() - last >= 60:
                    b.tick()
                    last = now()
                stop.wait(0.25 if b.work() else 0.6)
            except Exception:
                mark(con, "job_error")
                stop.wait(2)


def receive_payment(b, data):
    import re

    if b.con.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
        return False
    if not isinstance(data, (list, tuple)) or len(data) != 3:
        return False
    kind, u, p = data
    if type(u) is not int or not 0 < u < 2**63 or not isinstance(p, dict):
        return False
    oid = p.get("invoice_payload")
    if (
        not isinstance(oid, str)
        or not isinstance(p.get("currency"), str)
        or not re.fullmatch("[A-Z]{3}", p["currency"])
        or type(p.get("total_amount")) is not int
        or not 1 <= p["total_amount"] <= 10000
    ):
        return False
    if kind != "check":
        charge = p.get("telegram_payment_charge_id")
        if not isinstance(charge, str) or not charge.strip() or len(charge) > 512:
            return False
    elif "telegram_payment_charge_id" in p:
        return False
    if not re.fullmatch(r"spy_[a-zA-Z0-9_-]{20}", oid) or kind not in ("check", "paid", "refund"):
        return False
    if kind == "check":
        if p["currency"] != "XTR":
            return False
        with b.con.transaction():
            b.q("set local synchronous_commit=on")
            b.q("set local lock_timeout='1500ms'")
            b.q("set local statement_timeout='2000ms'")
            return b.payment(u, p)
    from core import refund_key, review_key

    digest = review_key(kind, u, p)
    with b.con.transaction():
        b.q("set local synchronous_commit=on")
        b.q("set local lock_timeout='1500ms'")
        b.q("set local statement_timeout='2000ms'")
        b.lock(u)
        b.q("select pg_advisory_xact_lock(25,hashtext(%s))", charge)
        prior = b.one(
            """select p.u,p.stars,p.refund,coalesce(r.original,p.oid) as original,r.until_t
                 from payments p left join renewals r on r.charge=p.charge where p.charge=%s""",
            charge,
        )
        ok = False
        matches = (
            prior
            and p["currency"] == "XTR"
            and (prior["u"], prior["stars"], prior["original"]) == (u, p["total_amount"], oid)
        )
        if matches:
            if kind == "paid":
                until = prior["until_t"]
                ok = (
                    p.get("recurring", False) is (until is not None)
                    and p.get("until_t") == until
                    and (until is None or type(p["until_t"]) is int)
                )
            else:
                ok = prior["refund"] is not None
        if p["currency"] == "XTR" and (not prior or (matches and kind == "refund" and not ok)):
            try:
                with b.con.transaction():
                    ok = b.payment(u, p, kind == "refund")
                    if not ok:
                        raise ValueError("unmatched")
            except (psycopg.Error, ValueError, TypeError, KeyError, OverflowError):
                ok = False
        if ok:
            b.q("delete from prime_review where digest=%s", digest)
        else:
            b.q(
                """insert into prime_review values(%s,%s,%s,%s,1,%s)
            on conflict(digest) do update set last_seen=excluded.last_seen, attempts=prime_review.attempts+1""",
                digest,
                enc(data),
                now(),
                now(),
                refund_key(kind, p),
            )
            mark(b.con, "prime_error")
    return ok


def monitor_wallet(b):
    import monitoring
    from core import wallet_status

    state = wallet_status()
    if state != "ok":
        mark(b.con, "wallet_error")
    monitoring.incident(b, "wallet", None if state == "ok" else state)
    if b.val("select 1 from health where k='prime_peer_error' and t>%s", now() - 3600):
        b.alert(
            "prime_peer",
            "GOLD · отклонён неизвестный отправитель PRIME.|GOLD · untrusted PRIME peer rejected.",
        )
    if b.val("select 1 from prime_review limit 1"):
        b.alert(
            "prime_review", "GOLD · есть платежи для сверки.|GOLD · payments need reconciliation."
        )
    return state


def payment_server(name, stop):
    while not stop.is_set():
        try:
            serve_prime(name, stop)
        except Exception:
            try:
                with db() as con:
                    mark(con, "prime_listener_error")
            except Exception:
                pass
            stop.wait(5)


SPY_SOCKET = "\0toplyte.prime.spy.11"


def serve_prime(name, stop):
    import json
    import socket

    from core import wallet_peer

    with socket.socket(socket.AF_UNIX) as server:
        server.bind(SPY_SOCKET)
        server.listen(16)
        with db() as con:
            mark(con, "prime_listener")
        server.settimeout(0.5)
        while not stop.is_set():
            try:
                conn, _ = server.accept()
            except TimeoutError:
                continue
            with conn:
                try:
                    conn.settimeout(3)
                    if not wallet_peer(conn):
                        raise PermissionError
                    with conn.makefile("rb") as f:
                        line = f.readline(8192)
                        if not line.endswith(b"\n"):
                            continue
                        data = json.loads(line)
                    with db() as con:
                        ok = receive_payment(Bot(con, name), data)
                    conn.sendall(b"1" if ok else b"0")
                except Exception as exc:
                    try:
                        with db() as con:
                            mark(
                                con,
                                "prime_peer_error"
                                if isinstance(exc, PermissionError)
                                else "prime_error",
                            )
                    except Exception:
                        pass
                    continue


def startup_notices(b, rev):
    crash = b.val("select detail from audit where kind='crashed' order by t desc limit 1")
    if crash:
        why = dec(crash) or "unknown"
        b.alert(
            "restart_crash",
            f"⚠️ Перезапуск после сбоя: {why}|⚠️ Restarted after a crash: {why}",
        )
        b.q("delete from audit where kind='crashed'")
    stored = b.val("select detail from audit where kind='git_rev' order by t desc limit 1")
    prev = dec(stored) if stored else None
    if rev and prev and prev != rev:
        b.alert(
            "update_applied",
            f"⬆️ Код обновлён: {prev} → {rev}|⬆️ Code updated: {prev} → {rev}",
        )
    if rev and prev != rev:
        b.q("insert into audit values(%s,%s,'git_rev',%s)", 0, now(), enc(rev))


def run():
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logger.info("starting Toplyte Spy Bot")
    enc("check")
    admin_ids(os.environ["ADMIN_IDS"])
    with db() as con:
        if not con.execute("select pg_try_advisory_lock(743102)").fetchone()[
            "pg_try_advisory_lock"
        ]:
            return
        migrate(con)
        me = api("getMe")
        if (
            me["username"].lower() != "toplytespybot"
            or api("getWebhookInfo")["url"]
            or os.getenv("EXCLUSIVE_TOKEN") != "yes"
        ):
            raise RuntimeError
        if not me.get("can_connect_to_business"):
            api("setMySettings", can_connect_to_business=True)
            me = api("getMe")
            if not me.get("can_connect_to_business"):
                raise RuntimeError
        for lang in ("", "ru", "en"):
            api(
                "setMyCommands",
                scope={"type": "all_private_chats"},
                language_code=lang,
                commands=[
                    dict(command=k, description=MENU[k].split("|")[0 if lang == "ru" else -1])
                    for k in PUBLIC
                ],
            )
        b = Bot(con, me["username"])
        b.drive_worker_enabled = True
        # What happened while the process was away: a crash, a restart
        # after an update, or the very first boot.
        try:
            import subprocess as _sp

            rev_run = _sp.run(
                ["git", "rev-parse", "--short", "HEAD"],
                capture_output=True,
                text=True,
                timeout=10,
                cwd=os.path.dirname(os.path.abspath(__file__)),
            )
            rev = rev_run.stdout.strip() or None
            with con.transaction():
                startup_notices(b, rev)
        except Exception:
            logger.exception("startup notice failed")
        import signal

        from core import client

        stop = threading.Event()
        threads = [
            threading.Thread(target=fn, args=(b.name, stop), daemon=True)
            for fn in (payment_server, worker, drive_worker)
        ]

        def terminate(*_):
            raise SystemExit(0)

        previous = signal.signal(signal.SIGTERM, terminate)
        try:
            for thread in threads:
                thread.start()
            poll(con, b)
        finally:
            signal.signal(signal.SIGTERM, previous)
            stop.set()
            deadline = time.monotonic() + 6
            for thread in threads:
                if thread.ident:
                    thread.join(max(0, deadline - time.monotonic()))
            client.close()


def poll(con, b):
    offset = None
    while True:
        try:
            updates = api("getUpdates", offset=offset, allowed_updates=TYPES, timeout=12, limit=20)
            mark(con, "poll")
            heartbeat("poll")
            for x in sorted(updates, key=lambda e: "pre_checkout_query" not in e):
                try:
                    b.update(x)
                except APIError as e:
                    if e.args[0] not in (400, 403):
                        raise
                    mark(con, "telegram_error")
                offset = (
                    max(offset or 0, x["update_id"] + 1)
                    if "pre_checkout_query" not in x
                    else offset
                )
            if updates:
                offset = updates[-1]["update_id"] + 1
        except APIError as e:
            if e.args[0] == 409:
                return
            time.sleep(e.args[1])
        except psycopg.OperationalError:
            raise
        except Exception:
            mark(con, "update_error")
            time.sleep(3)


if __name__ == "__main__":
    try:
        run()
    except Exception as e:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        logger.exception("startup failed: %s", type(e).__name__)
        try:
            # Record the crash so the next successful start can tell the owner.
            import psycopg as _psycopg

            from core import enc as _enc

            with _psycopg.connect(os.environ["DATABASE_URL"]) as _c:
                with _c.cursor() as cur:
                    cur.execute(
                        "insert into audit values(%s,%s,'crashed',%s)",
                        (0, int(time.time()), _enc(f"{type(e).__name__}: {e}"[:500])),
                    )
        except Exception:
            pass
        raise SystemExit(1) from None
