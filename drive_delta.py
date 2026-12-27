"""Unprivileged minute producer. Only the external timer can access rclone."""

import hashlib
import json
import logging
import os
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path

from core import LOCAL, day_start, db, dec, now
from drive_status import STATUS

ROOT = STATUS.parent
SPOOL = ROOT / "outgoing"
PENDING = SPOOL / "pending.zip"
LOG = logging.getLogger(__name__)


def enabled():
    try:
        return (ROOT / "minute.enabled").is_file()
    except OSError:
        return False


def enqueue(bot, event, media):
    if not event or not enabled():
        return
    try:
        with bot.con.transaction():
            bot.q("insert into drive_delta(event,part) values(%s,'event')", event)
            if media:
                bot.q("insert into drive_delta(event,part) values(%s,'media')", event)
    except Exception:
        LOG.exception("Delta queue failed; keep original event for full backup")


def enqueue_media(bot, event):
    # A retry can complete after the event ZIP has already been acknowledged.
    if enabled():
        try:
            with bot.con.transaction():
                bot.q(
                    "insert into drive_delta(event,part) values(%s,'media') on conflict do nothing",
                    event,
                )
        except Exception:
            LOG.exception("Deferred attachment queue failed")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def receipt():
    try:
        value = json.loads((ROOT / "minute.json").read_text())
        if (
            isinstance(value, dict)
            and type(value.get("at")) is int
            and 0 < value["at"] < 253402290000
            and isinstance(value.get("sha"), str)
        ):
            return value
    except (ValueError, OSError):
        pass
    return {}


def acknowledge(bot):
    # A crash between COMMIT and unlink simply replays the same deletes.
    if not PENDING.exists():
        return True
    ack = receipt()
    sha = ack.get("sha")
    if not sha:
        return False
    # The minute worker polls every five seconds. Cache only a negative
    # comparison; an acknowledgement always requires a fresh SHA-256 match.
    info = PENDING.stat()
    mismatch = (sha, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if getattr(bot, "_pending_mismatch", None) == mismatch:
        return False
    if digest(PENDING) != sha:
        bot._pending_mismatch = mismatch
        return False
    bot._pending_mismatch = None
    with zipfile.ZipFile(PENDING) as z:
        items = json.loads(z.read("manifest.json"))["items"]
    with bot.con.transaction():
        for part in ("event", "media"):
            ids = [row["id"] for row in items if row["part"] == part]
            if ids:
                bot.q("delete from drive_delta where part=%s and event=any(%s)", part, ids)
        # Never open user ZIPs in the root uploader. Store only totals, bound
        # to the receipt, in the same transaction as queue acknowledgement.
        if items and ack.get("verified") is True and ack.get("probe") is False:
            previous = batch_stats(bot)
            today = 0
            if previous and day_start(previous["at"]) == day_start(ack["at"]):
                today = previous["today"]
            if not previous or previous["sha"] != sha:
                today += 1
            totals = dict(
                sha=sha,
                messages=len({r["msg"] for r in items if r["part"] == "event"}),
                files=sum(r["part"] == "media" for r in items),
                today=today,
            )
            bot.q(
                """insert into drive_batches values(%s,%s,%s,%s) on conflict do nothing""",
                sha,
                ack["at"],
                totals["messages"],
                totals["files"],
            )
            bot.q("delete from drive_batches where confirmed<%s", ack["at"] - 31 * 86400)
            bot.q(
                """insert into health(k,t,detail) values('delta_batch',%s,%s)
                   on conflict(k) do update set t=excluded.t,detail=excluded.detail""",
                ack["at"],
                json.dumps(totals),
            )
    PENDING.unlink()
    return True


def attachment(bot, row):
    from core import media_bytes

    kind, ref, saved = dec(row["media"])
    original = bot.val("select name from media_cache where token=%s", ref) if saved else None
    raw, mime, ext = media_bytes(bot.send, dict(saved=saved, ref=ref), original)
    return raw, mime, f"media/{row['id']}{ext}", kind


def prepare(bot):
    if not acknowledge(bot):
        return
    rows = bot.q(
        """select d.event id,d.part,d.attempts,e.k,e.ts,e.received,e.body,e.media,
        m.u,m.p,m.m,m.author,m.who,m.id msg from drive_delta d join events e on e.id=d.event
        join msgs m on m.id=e.msg where d.retry_at<=%s order by d.retry_at,d.event,d.part limit 250""",
        now(),
    ).fetchall()
    bot.q(
        "insert into health(k,t) values('delta_check',%s) on conflict(k) do update set t=excluded.t",
        now(),
    )
    bot.q("insert into health(k,t) values('delta_tracking',%s) on conflict do nothing", now())
    # Do not send user data until a data-free probe completes its round trip.
    if not (ROOT / "hourly").exists():
        rows = []
    elif not rows:
        return
    items = []
    deadline = time.monotonic() + 35
    with tempfile.NamedTemporaryFile(dir=SPOOL, delete=False) as tmp:
        path = Path(tmp.name)
    try:
        with zipfile.ZipFile(path, "w") as z:
            for row in rows:
                if time.monotonic() > deadline or path.stat().st_size >= 24 * 1024 * 1024:
                    break
                item = {
                    k: row[k]
                    for k in ("id", "part", "msg", "u", "p", "m", "author", "k", "ts", "received")
                }
                try:
                    if row["part"] == "event":
                        item["text"] = dec(row["body"]) if row["body"] else None
                        item["peer"] = dec(row["who"]) if row["who"] else None
                    else:
                        raw, mime, name, kind = attachment(bot, row)
                        item.update(file=name, mime=mime, kind=kind)
                except Exception as exc:
                    LOG.warning("Archive item deferred: %s", type(exc).__name__)
                    bot.q(
                        "update drive_delta set attempts=attempts+1,retry_at=%s where event=%s and part=%s",
                        now() + min(3600, 60 * 2 ** min(6, row["attempts"])),
                        row["id"],
                        row["part"],
                    )
                    continue
                if row["part"] == "media":
                    z.writestr(name, raw)
                items.append(item)
            if not items and rows:
                return
            z.writestr(
                "manifest.json",
                json.dumps(
                    dict(version=1, created=now(), items=items),
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                compress_type=zipfile.ZIP_DEFLATED,
            )
        with path.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(path, PENDING)
    finally:
        path.unlink(missing_ok=True)


def run(name, stop, bot_class):
    with db() as con:
        bot = bot_class(con, name)
        while enabled() and not stop.is_set():
            # Collect the minute's changes near the tick. Process acknowledgements
            # promptly even if no further events arrive.
            if not (ROOT / "hourly").exists() or now() % 60 >= 50:
                prepare(bot)
            elif PENDING.exists():
                acknowledge(bot)
            bot.q(
                "insert into health(k,t) values('delta',%s) on conflict(k) do update set t=excluded.t",
                now(),
            )
            stop.wait(5)


def clock(t):
    if type(t) is not int or not 0 < t < 253402290000:
        return "—"
    return datetime.fromtimestamp(t, LOCAL).strftime("%d.%m %H:%M:%S")


def batch_stats(bot):
    row = bot.one("select t,detail from health where k='delta_batch'")
    if row:
        stats = json.loads(row["detail"])
        return dict(stats, at=row["t"])


def queue_status(bot):
    tr = bot.tr
    t = now()
    data = receipt()
    batch = batch_stats(bot)
    count = bot.one("select count(*) n,count(*) filter(where attempts>0) retries from drive_delta")
    checked = bot.val("select t from health where k='delta_check'")
    heartbeat = bot.val("select t from health where k='delta'")
    try:
        age = t - PENDING.stat().st_mtime
    except FileNotFoundError:
        age = None
    except OSError:
        age = -1
    problem = True
    if (ROOT / "minute.error").exists():
        state = tr("Ошибка отправки · будет повтор|Upload failed · will retry")
    elif not (ROOT / "target").exists():
        state = tr("Ждём полную копию|Waiting for full snapshot")
    elif not heartbeat or not 0 <= t - heartbeat <= 180:
        state = tr("Нет сигнала обработчика|Producer heartbeat missing")
    elif age is not None and age < 0:
        state = tr("Проверьте очередь ZIP|Check ZIP spool")
    elif age is not None and age > 300:
        state = tr("ZIP не подтверждён > 5 мин|ZIP unconfirmed > 5 min")
    elif count["retries"]:
        state = tr("Повторная обработка|Retry pending")
    elif age is not None:
        state = tr("Ждём подтверждения ZIP|Awaiting ZIP receipt")
        problem = False
    elif not checked or not 0 <= t - checked <= 180:
        state = tr("Нет свежей проверки|Queue check overdue")
    elif data.get("verified") is not True:
        state = tr("Нет подтверждения Drive|No Drive confirmation")
    else:
        problem = False
        state = (
            tr("Ожидают отправки|Pending upload")
            if count["n"]
            else tr("Новых изменений нет|No changes pending")
        )
    lines = [
        tr("Изменения · каждую минуту|Changes · every minute"),
        tr("Проверка очереди|Queue check") + " · " + clock(checked),
        (tr("Проба|Probe") if data.get("probe") else tr("Отправка|Last upload"))
        + " · "
        + clock(data.get("at"))
        + (" ✓" if data.get("verified") is True else ""),
    ]
    if (
        batch
        and batch["sha"] == data.get("sha")
        and batch["at"] == data["at"]
        and data.get("verified") is True
        and data.get("probe") is False
    ):
        lines.append(
            tr("Сообщений|Messages")
            + f" {batch['messages']} · "
            + tr("Медиа|Media")
            + f" {batch['files']}"
        )
    today = (batch["today"] if batch["at"] >= day_start(t) else 0) if batch else "—"
    lines.extend(
        [
            tr("ZIP сегодня|ZIPs today")
            + f" {today}\n"
            + tr("Очередь|Pending")
            + f" {count['n']} · "
            + tr("Повторы|Retries")
            + f" {count['retries']}",
            ("⚠️ " if problem else "") + state,
        ]
    )
    return "\n".join(lines), problem


def summary(bot):
    return "☁️ Google Drive · UTC+3\n" + queue_status(bot)[0]
