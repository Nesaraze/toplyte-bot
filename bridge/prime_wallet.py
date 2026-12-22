"""Local aiogram adapter for Toplyte PRIME. No polling and no shop DB access."""

import asyncio
import functools
import json
import logging
import pwd
import re
import socket
import sqlite3
import struct
import time
from contextlib import closing
from pathlib import Path

DB = Path("/var/lib/toplyte-prime-queue/payments.sqlite")
WALLET = "\0toplyte.prime.wallet.11"
SPY = "\0toplyte.prime.spy.11"
_tasks = set()
_active = None
logger = logging.getLogger("prime")


def owns(payload):
    return bool(re.fullmatch(r"spy_[a-zA-Z0-9_-]{20}", payload or ""))


def peer_uid(sock):
    return struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]


@functools.lru_cache(maxsize=1)
def _spy_uid():
    return pwd.getpwnam("toplytespy").pw_uid


def trusted(sock, uid=None):
    if uid is None:
        uid = peer_uid(sock)
    try:
        return uid == _spy_uid()
    except KeyError:
        logger.error("PRIME peer account 'toplytespy' is missing")
        return False


def deliver(packet):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(4)
        s.connect(SPY)
        if not trusted(s):
            return False
        s.sendall(packet.encode() + b"\n")
        return s.recv(1) == b"1"


def packet(kind, u, item):
    p = dict(
        currency=item.currency, total_amount=item.total_amount, invoice_payload=item.invoice_payload
    )
    if kind != "check":
        p["telegram_payment_charge_id"] = item.telegram_payment_charge_id
    if kind == "paid" and getattr(item, "is_recurring", False):
        expiry = item.subscription_expiration_date
        p.update(
            recurring=True,
            until_t=int(expiry.timestamp() if hasattr(expiry, "timestamp") else expiry),
        )
    return json.dumps([kind, u, p])


async def check(query):
    ok = False
    try:
        if _active and query.bot.id == _active.id:
            ok = await asyncio.wait_for(
                asyncio.to_thread(deliver, packet("check", query.from_user.id, query)), 5
            )
    except Exception:
        logger.warning("PRIME check unavailable")
    await query.answer(
        ok=ok,
        **({} if ok else {"error_message": "Счёт недоступен. Откройте /premium в @ToplyteSpyBot."}),
    )


_ready_dbs = set()


def _ensure(con):
    if DB in _ready_dbs:
        return
    con.execute(
        "create table if not exists pending("
        "data text primary key,attempts int not null default 0,"
        "next_try int not null default 0)"
    )
    columns = {row[1] for row in con.execute("pragma table_info(pending)")}
    if "attempts" not in columns:
        con.execute("alter table pending add column attempts int not null default 0")
    if "next_try" not in columns:
        con.execute("alter table pending add column next_try int not null default 0")
    _ready_dbs.add(DB)


def spool(data=None):
    with closing(sqlite3.connect(DB, timeout=2)) as con, con:
        _ensure(con)
        if data:
            con.execute("insert or ignore into pending(data) values(?)", (data,))
            return
        return con.execute("select data from pending order by rowid limit 20").fetchall()


def _due(now):
    with closing(sqlite3.connect(DB, timeout=2)) as con, con:
        _ensure(con)
        return con.execute(
            "select data,attempts from pending where next_try<=? order by next_try,rowid limit 20",
            (now,),
        ).fetchall()


def flush():
    # Keep the row in place so FIFO order survives a failure and the retry
    # backoff is honoured instead of retrying every loop.
    now = int(time.time())
    for item, attempts in _due(now):
        if deliver(item):
            with closing(sqlite3.connect(DB)) as con, con:
                con.execute("delete from pending where data=?", (item,))
        else:
            with closing(sqlite3.connect(DB)) as con, con:
                con.execute(
                    "update pending set attempts=?,next_try=? where data=?",
                    (attempts + 1, now + min(300, 2**attempts), item),
                )


async def paid(message, kind="paid"):
    pay = message.successful_payment if kind == "paid" else message.refunded_payment
    if not _active or message.bot.id != _active.id:
        if (await message.bot.me()).username.lower() != "maxiroabot":
            return
    data = packet(kind, message.chat.id, pay)
    try:
        await asyncio.to_thread(spool, data)
    except Exception:
        logger.error("PRIME queue unavailable")
        if not await asyncio.to_thread(deliver, data):
            raise RuntimeError("PRIME delivery failed") from None


async def invoice(reader, writer):
    try:
        sock = writer.get_extra_info("socket")
        uid = peer_uid(sock)
        allowed = trusted(sock, uid)
        # Root may only run the public capability probe; issuing invoices
        # requires the toplytespy service account.
        if not allowed and uid != 0:
            return
        line = await asyncio.wait_for(reader.readline(), 2)
        if not line:
            return
        req = json.loads(line)
        if req in ({"capability": "gold22"}, {"capability": "gold25"}):
            writer.write(b"true\n")
            await writer.drain()
            return
        if not allowed:
            return
        period = req.pop("subscription_period", None)
        if period is not None and period != 2592000:
            return
        if (
            set(req) != {"payload", "title", "description", "currency", "provider_token", "prices"}
            or not owns(req["payload"])
            or req["currency"] != "XTR"
            or req["provider_token"]
            or not req["title"].startswith(("Toplyte PRIME · ", "Toplyte GOLD · "))
        ):
            return
        req["title"] = req["title"].replace("Toplyte PRIME · ", "Toplyte GOLD · ", 1)
        (price,) = req["prices"]
        if set(price) != {"label", "amount"} or not 1 <= price["amount"] <= 10000:
            return
        from aiogram.types import LabeledPrice

        req["prices"] = [LabeledPrice(**price)]
        if period:
            req["subscription_period"] = period
        url = await asyncio.wait_for(_active.create_invoice_link(**req), 6)
        writer.write(json.dumps(url).encode() + b"\n")
        await writer.drain()
    except Exception:
        logger.warning("PRIME invoice unavailable")
    finally:
        writer.close()
        await writer.wait_closed()


async def serve(candidates):
    global _active
    try:
        for bot in candidates:
            if (await bot.me()).username.lower() == "maxiroabot":
                _active = bot
                break
        if not _active:
            return
        await asyncio.to_thread(spool)
        server = await asyncio.start_unix_server(invoice, WALLET, limit=4096)
        async with server:
            while True:
                try:
                    await asyncio.to_thread(flush)
                except Exception:
                    logger.warning("PRIME queued for retry")
                await asyncio.sleep(3)
    except Exception:
        logger.exception("PRIME adapter offline")


async def startup(bot=None, bots=(), **kwargs):
    if not _tasks:
        candidates = list(bots or [])
        if bot is not None:
            candidates.append(bot)
        task = asyncio.create_task(serve(candidates))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
