"""Unprivileged minute producer. Only the external timer can access rclone."""

import hashlib
import json
import logging
import os
import tempfile
import time
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from core import db, dec, now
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
            and 0 < value["at"] < 253402300800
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
    sha = receipt().get("sha")
    if not sha or digest(PENDING) != sha:
        return False
    with zipfile.ZipFile(PENDING) as z:
        items = json.loads(z.read("manifest.json"))["items"]
    with bot.con.transaction():
        for part in ("event", "media"):
            ids = [row["id"] for row in items if row["part"] == part]
            if ids:
                bot.q("delete from drive_delta where part=%s and event=any(%s)", part, ids)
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
                    dict(version=1, created=now(), items=items), ensure_ascii=False, indent=2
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


def summary(bot):
    tr = bot.tr
    data = receipt()
    count = bot.one("select count(*) n,count(*) filter(where attempts>0) retries from drive_delta")
    lines = [tr("Изменения · каждую минуту|Changes · every minute")]
    if data:
        at = datetime.fromtimestamp(data["at"], UTC)
        lines.append(tr("Последняя отправка|Last upload") + f" · {at:%d.%m %H:%M:%S} UTC")
        if data.get("verified") is True:
            label = tr("Проба|Probe") if data.get("probe") else tr("Пакет|Batch")
            lines.append(label + tr(" · прочитан с Диска ✓| · Drive read-back ✓"))
    else:
        lines.append(tr("Ожидается первая отправка|Waiting for first upload"))
    lines.append(
        tr("В очереди|Pending")
        + f" · {count['n']} / "
        + tr("повторы|retries")
        + f" · {count['retries']}"
    )
    if not (ROOT / "target").exists():
        lines.append(tr("Ожидаем завершения полной копии|Waiting for full snapshot"))
    try:
        age = now() - PENDING.stat().st_mtime
    except OSError:
        age = 0
    if age > 300:
        lines.append(
            tr("⚠️ Пакет не подтверждён более 5 минут|⚠️ Batch unconfirmed for over 5 minutes")
        )
    if (ROOT / "minute.error").exists():
        lines.append(tr("⚠️ Ошибка выгрузки, будет повтор|⚠️ Upload failed, will retry"))
    if not bot.val("select 1 from health where k='delta' and t>%s", now() - 180):
        lines.append(tr("Подготовка пакетов не подтверждена|Producer heartbeat missing"))
    return "\n".join(lines)
