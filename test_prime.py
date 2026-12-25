import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from bridge import prime_wallet as pw
from bridge.install import main as autopay
from core import wallet_call, wallet_ready
from main import receive_payment
from test_bot import msg, setup

pytest_plugins = ["test_bot"]


def test_bridge_credit(b, tmp_path, monkeypatch):
    setup(b)
    msg(b, 1, "/premium")
    assert b.invoice_url(b.one("select * from plans where id=1"))  # outstanding v21 invoice
    oid = b.val("select oid from checkout_links where plan=1 and not recurring")
    data = dict(invoice_payload=oid, currency="XTR", total_amount=169)
    end = b.end(1)
    assert not receive_payment(b, ["check", 2, data])
    assert not receive_payment(b, ["check", 1, data | dict(total_amount=1)])
    assert receive_payment(b, ["check", 1, data])
    assert not receive_payment(b, ["check", 1, data])
    data["telegram_payment_charge_id"] = "test_ch"
    monkeypatch.setattr(pw, "DB", tmp_path / "test.sqlite")
    monkeypatch.setattr(pw, "deliver", lambda packet: receive_payment(b, json.loads(packet)))
    for _ in range(2):
        pw.spool(pw.packet("paid", 1, SimpleNamespace(**data)))
        pw.flush()
        assert not pw.spool()
        assert b.end(1) == end + 30 * 86400
    assert receive_payment(b, ["refund", 1, data])
    assert b.end(1) == end


def test_aiogram_wallet(tmp_path, monkeypatch):
    pytest.importorskip("aiogram")
    from aiogram import Bot, Dispatcher, Router
    from aiogram.types import User

    import core

    core._uid.cache_clear()
    pw._spy_uid.cache_clear()
    monkeypatch.setattr(pw, "DB", tmp_path / "q.sqlite")
    monkeypatch.setattr(pw, "_active", None)

    async def simulate():
        bot = Bot("123456:fake")
        dp = Dispatcher()
        router = Router()
        dp.include_router(router)
        router.startup.register(pw.startup)

        async def invoice(**kwargs):
            assert kwargs["title"] == "Toplyte GOLD · Month"
            assert kwargs["prices"][0].amount == 169
            assert kwargs["subscription_period"] == 2592000
            return "https://t.me/$test"

        async def me():
            return User(id=123456, is_bot=True, first_name="test", username="maxiroabot")

        with (
            patch.object(bot, "me", me),
            patch.object(bot, "create_invoice_link", invoice),
            patch("pwd.getpwnam", return_value=SimpleNamespace(pw_uid=os.getuid())),
        ):
            await dp.emit_startup(bot=bot, bots=[bot])
            for _ in range(30):
                await asyncio.sleep(0.025)
                if wallet_ready():
                    break
            assert wallet_ready()
            assert (
                await asyncio.to_thread(wallet_call, "createInvoiceLink", capability="gold22")
                is True
            )
            result = await asyncio.to_thread(
                wallet_call,
                "createInvoiceLink",
                payload="spy_" + "a" * 20,
                title="Toplyte PRIME · Month",
                description="test",
                subscription_period=2592000,
                currency="XTR",
                provider_token="",
                prices=[dict(label="test", amount=169)],
            )
            assert result == "https://t.me/$test"
            for t in list(pw._tasks):
                t.cancel()
            await asyncio.gather(*pw._tasks, return_exceptions=True)

    asyncio.run(simulate())


def test_invalid_receipts(b):
    p = dict(currency="XTR", invoice_payload="spy_" + "x" * 20, total_amount=169)
    with patch.object(b, "payment", side_effect=AssertionError):
        for packet in [
            None,
            [],
            ["paid", 1, p],
            ["check", True, p],
            ["check", 1, p | {"total_amount": True}],
            ["refund", 1, p | {"telegram_payment_charge_id": " "}],
            ["check", 1, p | {"currency": "USD"}],
        ]:
            assert receive_payment(b, packet) is False


def test_external_mode(b, tmp_path, monkeypatch):
    import socket

    import core
    from main import monitor_wallet

    marker = tmp_path / "enabled"
    marker.touch()
    monkeypatch.setattr(core, "WALLET_MARKER", marker)
    monkeypatch.setattr(core, "WALLET_SOCKET", str(tmp_path / "wallet"))
    monkeypatch.setattr(core, "wallet_identity", lambda: (os.getpid(), os.getuid()))
    b.pay_send = None
    with (
        patch("subprocess.run", side_effect=AssertionError),
        patch("core.peer_user", side_effect=AssertionError),
    ):
        assert monitor_wallet(b) == "socket"
        assert not b.val("select 1 from alerts where k='wallet'")
        msg(b, 1, "/premium")
        assert not b.val("select 1 from orders")
        with socket.socket(socket.AF_UNIX) as s:
            s.bind(core.WALLET_SOCKET)
            s.listen(10)
            for _ in range(2):
                autopay("autopay")
            for action in ("install", "repair", "rollback", "undo-repair"):
                with pytest.raises(SystemExit):
                    autopay(action)
            b.refresh_wallet()
            assert b.pay_send is wallet_call
            assert monitor_wallet(b) == "ok"
            monkeypatch.setattr(core, "wallet_identity", lambda: (os.getpid() + 1, os.getuid()))
            assert monitor_wallet(b) == "conflict"
            assert not wallet_ready()
            b.context(3)
            b.manage("diagnostic")
            assert "Конфликт" in str(b.out[-1])
        monkeypatch.setattr(core, "wallet_identity", lambda: None)
        assert not wallet_ready()


def test_restart_review(b):
    from core import db
    from main import Bot

    msg(b, 1, "/premium")
    oid = b.val("select id from orders where days=7")
    p = dict(currency="XTR", invoice_payload=oid, total_amount=69)
    for payload in ("sp:123", "sub:123"):
        for kind in ("paid", "refund", "check"):
            assert not receive_payment(
                b,
                [
                    kind,
                    1,
                    dict(p, invoice_payload=payload, telegram_payment_charge_id="shop")
                    if kind != "check"
                    else dict(p, invoice_payload=payload),
                ],
            )
    assert receive_payment(b, ["check", 1, p])
    p["telegram_payment_charge_id"] = "test-restart"
    with patch.object(b, "grant", side_effect=ValueError):
        assert not receive_payment(b, ["paid", 1, p])
    assert not b.val("select count(*) from payments")
    assert b.val("select count(*) from prime_review") == 1
    for kind in ("paid", "paid", "refund", "refund"):
        with db() as c:
            assert receive_payment(Bot(c, "test"), [kind, 1, p])
    assert not b.val("select count(*) from prime_review")
    assert b.val("select count(*) from payments where refund is not null") == 1
    assert b.val("select count(*) from grants where revoked is not null") == 1


def test_descriptors(tmp_path, monkeypatch):
    import socket
    from pathlib import Path

    monkeypatch.setattr(pw, "DB", tmp_path / "payments.sqlite")

    def count():
        return len(os.listdir("/proc/self/fd"))

    baseline = peak = count()
    for i in range(10000):
        with socket.socket(socket.AF_UNIX) as a:
            assert a.fileno() >= 0
        assert not pw.spool()
        if i % 100 == 0:
            peak = max(peak, count())
    print(baseline, peak, count())
    assert count() <= baseline + 1 and peak <= baseline + 1
    assert not any("payments.sqlite" in str(f.resolve()) for f in Path("/proc/self/fd").iterdir())


def test_crash_and_parallel_delivery(b):
    import subprocess
    import sys
    from concurrent.futures import ThreadPoolExecutor

    from core import db
    from main import Bot

    msg(b, 1, "/premium")
    p = dict(
        currency="XTR", invoice_payload=b.val("select id from orders where days=7"), total_amount=69
    )
    assert receive_payment(b, ["check", 1, p])
    packet = ["paid", 1, dict(p, telegram_payment_charge_id="simulated-crash")]
    script = """import sys,os,json
from main import Bot,receive_payment
from core import db
with db() as c:
    assert c.execute("select current_database() name").fetchone()["name"]=="spy_test"
    bot=Bot(c,'test')
    bot.grant=lambda *a:os._exit(73)
    receive_payment(bot,json.load(sys.stdin))
"""
    assert (
        subprocess.run(
            [sys.executable, "-c", script], input=json.dumps(packet), text=True, timeout=10
        ).returncode
        == 73
    )
    assert b.val("select count(*) from payments") == 0

    def deliver(payload):
        with db() as c:
            return receive_payment(
                Bot(c, "test"), ["paid", 1, dict(packet[2], invoice_payload=payload)]
            )

    with ThreadPoolExecutor(6) as pool:
        assert list(
            pool.map(deliver, [p["invoice_payload"], "sp:1", "sub:1", p["invoice_payload"]])
        ) == [True, False, False, True]
    assert b.val("select count(*) from payments") == 1
    assert b.val("select count(*) from grants where id='paysimulated-crash'") == 1


def test_readonly_package():
    from pathlib import Path

    from bridge.build import bundle

    code = bundle(Path.cwd())
    assert code == Path("health.py").read_bytes()
    for bad in (b"shop-bot", b"systemctl", b"/opt/", b"restart", b"write_bytes", b"ADAPTER"):
        assert bad not in code
    with (
        patch("core.wallet_status", return_value="ok"),
        patch("sys.argv", ["health.py", "prime", "autopay"]),
    ):
        for _ in range(2):
            with pytest.raises(SystemExit) as result:
                exec(compile(code, "health.py", "exec"), {"__name__": "__main__"})
            assert result.value.code == 0


def test_packet_and_owns():
    assert pw.owns("spy_" + "a" * 20)
    assert not pw.owns("sp:123")
    assert not pw.owns("")
    item = SimpleNamespace(currency="XTR", total_amount=20, invoice_payload="spy_" + "a" * 20)
    check = json.loads(pw.packet("check", 1, item))
    assert check[0] == "check" and check[1] == 1
    assert "telegram_payment_charge_id" not in check[2]
    paid_item = SimpleNamespace(**item.__dict__, telegram_payment_charge_id="ch")
    paid = json.loads(pw.packet("paid", 1, paid_item))
    assert paid[2]["telegram_payment_charge_id"] == "ch"
    recurring = SimpleNamespace(
        **paid_item.__dict__, is_recurring=True, subscription_expiration_date=1800003000
    )
    body = json.loads(pw.packet("paid", 1, recurring))[2]
    assert body["recurring"] is True and body["until_t"] == 1800003000


def test_trusted_missing_user(monkeypatch):
    import struct

    class Sock:
        def getsockopt(self, *args):
            return struct.pack("3i", 1, 2, 0)

    monkeypatch.setattr(pw, "_spy_uid", lambda: (_ for _ in ()).throw(KeyError("x")))
    assert pw.peer_uid(Sock()) == 2
    assert pw.trusted(Sock()) is False


def test_flush_keeps_order_and_applies_backoff(tmp_path, monkeypatch):
    import sqlite3

    db = tmp_path / "q.sqlite"
    monkeypatch.setattr(pw, "DB", db)
    clock = [1000]
    monkeypatch.setattr(pw, "time", SimpleNamespace(time=lambda: clock[0]))
    calls = []

    def deliver(packet):
        calls.append(packet)
        return len(calls) > 2

    monkeypatch.setattr(pw, "deliver", deliver)
    pw.spool("first")
    pw.spool("second")
    pw.flush()
    assert [row[0] for row in pw.spool()] == ["first", "second"]
    with sqlite3.connect(db) as con:
        assert con.execute("select attempts from pending where data='first'").fetchone()[0] == 1
    clock[0] += 1
    pw.flush()
    assert pw.spool() == []
    assert calls == ["first", "second", "first", "second"]


def test_spool_migrates_legacy_schema(tmp_path, monkeypatch):
    import sqlite3

    db = tmp_path / "old.sqlite"
    with sqlite3.connect(db) as con:
        con.execute("create table pending(data text primary key)")
        con.execute("insert into pending values('x')")
    monkeypatch.setattr(pw, "DB", db)
    assert pw.spool() == [("x",)]
    pw.spool("y")
    assert [row[0] for row in pw.spool()] == ["x", "y"]


def test_invoice_allowlist(monkeypatch):
    import asyncio
    import struct

    class Sock:
        def __init__(self, uid):
            self.uid = uid

        def getsockopt(self, *args):
            return struct.pack("3i", 1, self.uid, 0)

    class Writer:
        def __init__(self, uid):
            self.sock = Sock(uid)
            self.data = b""
            self.closed = False

        def get_extra_info(self, name):
            return self.sock

        def write(self, data):
            self.data += data

        async def drain(self):
            return None

        def close(self):
            self.closed = True

        async def wait_closed(self):
            return None

    async def run(req, uid=2, trusted=False):
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps(req).encode() + b"\n")
        reader.feed_eof()
        writer = Writer(uid)
        monkeypatch.setattr(pw, "trusted", lambda sock, uid=None: trusted)

        async def create_invoice_link(**kwargs):
            return "https://t.me/$x"

        monkeypatch.setattr(pw, "_active", SimpleNamespace(create_invoice_link=create_invoice_link))
        await pw.invoice(reader, writer)
        return writer

    good = {
        "payload": "spy_" + "a" * 20,
        "title": "Toplyte PRIME · Month",
        "description": "d",
        "currency": "XTR",
        "provider_token": "",
        "prices": [{"label": "M", "amount": 169}],
    }
    assert asyncio.run(run({"capability": "gold22"}, uid=0)).data == b"true\n"
    assert asyncio.run(run({"capability": "gold25"}, trusted=True)).data == b"true\n"
    assert asyncio.run(run({"capability": "gold22"})).data == b""
    assert asyncio.run(run({"payload": "bad"})).data == b""
    writer = asyncio.run(run(good, trusted=True))
    assert json.loads(writer.data) == "https://t.me/$x"
    assert writer.closed
    assert asyncio.run(run(good, uid=999)).data == b""
