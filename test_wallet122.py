import os

import pytest

from core import db, now
from main import Bot, receive_payment

pytest_plugins = ["test_bot"]


def packet(b, i=1, u=1):
    oid = f"spy_{i:020}"
    b.q(
        "insert into orders(id,u,days,stars,status,expires) values(%s,%s,7,69,'checked',%s)",
        oid,
        u,
        now() + 86400,
    )
    return dict(
        currency="XTR",
        total_amount=69,
        invoice_payload=oid,
        telegram_payment_charge_id=f"charge{i}",
    )


def test_10000(b):
    def fds():
        return len(os.listdir("/proc/self/fd"))

    b.q("insert into users(u,lang) select i,'ru' from generate_series(10,109) i")
    counts = [fds()]
    for i in range(1, 10001):
        uid = i % 100 + 10
        assert receive_payment(b, ["paid", uid, packet(b, i, uid)])
        if i % 2500 == 0:
            counts.append(fds())
            print("operations", i, counts, flush=True)
    assert b.val("select count(*) from payments") == 10000
    assert b.val("select count(*) from grants") == 10000
    assert max(counts) <= counts[0] + 1


def test_refund_first(b):
    p = packet(b)
    for i in range(50):
        assert not receive_payment(b, ["refund", 1, dict(p, meta=i)])
    assert b.val("select count(*) from prime_review") == 1
    assert b.val("select attempts from prime_review") == 50
    for kind in ("paid", "refund", "paid", "refund"):
        assert receive_payment(b, [kind, 1, p])
    assert not b.val("select 1 from grants")
    assert not b.val("select 1 from prime_review")
    assert b.val("select refund from payments")
    assert b.val("select status from orders") == "refund"


def test_collisions(b):
    p = packet(b)
    assert receive_payment(b, ["paid", 1, p])
    for u, bad in [
        (2, p),
        (1, dict(p, total_amount=3)),
        (1, dict(p, currency="USD")),
        (1, dict(p, recurring=True, until_t=123)),
        (1, dict(packet(b, 2), telegram_payment_charge_id="charge1")),
    ]:
        assert not receive_payment(b, ["paid", u, bad])
    assert b.val("select count(*) from payments") == 1
    assert b.val("select count(*) from prime_review") >= 4


def test_concurrent_users(b):
    from concurrent.futures import ThreadPoolExecutor

    payments = [["paid", i, packet(b, i, i)] for i in [1, 2]]

    def deliver(data):
        with db() as c:
            return receive_payment(Bot(c, "test"), data)

    with ThreadPoolExecutor(6) as pool:
        assert all(pool.map(deliver, payments * 6))
    assert b.val("select count(*) from grants") == 2


def test_after_commit(b):
    import json
    import subprocess
    import sys

    p = packet(b)
    script = """from main import Bot,receive_payment
from core import db
import sys,json,os
with db() as c:
    assert c.execute("select current_database() name").fetchone()["name"]=="spy_test"
    assert receive_payment(Bot(c,"test"),json.load(sys.stdin))
    os._exit(79)
"""
    assert (
        subprocess.run(
            [sys.executable, "-c", script], input=json.dumps(["paid", 1, p]), text=True, timeout=10
        ).returncode
        == 79
    )
    assert receive_payment(b, ["paid", 1, p])
    assert b.val("select count(*) from grants") == 1


def test_commit_failure(b):
    import psycopg

    p = packet(b)
    b.q(
        """create function refuse() returns trigger language plpgsql as $$begin raise exception 'test'; end$$"""
    )
    b.q(
        """create constraint trigger fail after insert on payments deferrable initially deferred for each row execute function refuse()"""
    )
    with pytest.raises(psycopg.Error):
        receive_payment(b, ["paid", 1, p])
    assert not b.val("select 1 from payments")
    assert not b.val("select 1 from grants")
    b.q("drop trigger fail on payments")
    assert receive_payment(b, ["paid", 1, p])


def test_old_review(b):
    from core import enc, rekey_review

    p = packet(b)
    for i in range(2):
        b.q(
            "insert into prime_review values(%s,%s,1,1,1)",
            bytes([i]),
            enc(["refund", 1, dict(p, extra=i)]),
        )
    with b.con.transaction():
        rekey_review(b.con)
        rekey_review(b.con)
    assert b.val("select attempts from prime_review") == 2
    assert receive_payment(b, ["paid", 1, p])
    assert not b.val("select 1 from grants")


def test_gold22(b, monkeypatch):
    import core
    from test_bot import msg

    requests = []

    def old(method, **kw):
        if kw.get("capability") == "gold25":
            raise core.APIError(503, 5)
        if kw.get("capability") == "gold22":
            return True
        requests.append(kw)
        return "https://t.me/$test"

    monkeypatch.setattr(core, "wallet_call", old)
    monkeypatch.setattr(core, "wallet_ready", lambda: True)
    b.pay_send = old
    msg(b, 1, "/premium")
    assert requests[0]["title"] == "Toplyte PRIME · Месяц"
    assert requests[0]["subscription_period"] == 2592000
    p = dict(currency="XTR", invoice_payload=requests[0]["payload"], total_amount=169)
    assert receive_payment(b, ["check", 1, p])
    p.update(telegram_payment_charge_id="repeat", recurring=True, until_t=now() + 2592000)
    assert receive_payment(b, ["paid", 1, p])
    assert not receive_payment(b, ["paid", 1, dict(p, until_t=p["until_t"] + 1)])
    assert not receive_payment(b, ["paid", 1, dict(p, telegram_payment_charge_id="collision")])
    assert b.val("select count(*) from renewals") == 1
    assert b.val("select count(*) from prime_review") == 2


def test_real_peer_restart(b, tmp_path, monkeypatch):
    import json
    import socket
    import subprocess
    import sys
    import threading
    import time
    from unittest.mock import patch

    import core
    import main

    marker = tmp_path / "external"
    marker.touch()
    monkeypatch.setattr(core, "WALLET_MARKER", marker)
    addr = str(tmp_path / "spy")
    monkeypatch.setattr(main, "SPY_SOCKET", addr)
    stop = threading.Event()
    thread = threading.Thread(target=main.payment_server, args=("test", stop), daemon=True)
    thread.start()
    p = packet(b)
    data = json.dumps(["paid", 1, p]) + "\n"
    child = """import sys,socket
with socket.socket(socket.AF_UNIX) as s:
    data=sys.stdin.readline()
    s.connect(sys.argv[1])
    s.sendall(data.encode())
    print(s.recv(1).decode())
"""
    try:
        for _ in range(100):
            if os.path.exists(addr):
                break
            time.sleep(0.02)
        pids = []
        for _ in range(2):
            # The service identity is cached briefly; each child is a new PID.
            monkeypatch.setattr(core, "_identity_cache", {"at": 0.0, "value": None})
            with subprocess.Popen(
                [sys.executable, "-c", child, addr],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            ) as proc:
                pids.append(proc.pid)
                with patch(
                    "subprocess.check_output",
                    return_value=f"ActiveState=active\nMainPID={proc.pid}\n",
                ):
                    with socket.socket(socket.AF_UNIX) as other:
                        other.settimeout(3)
                        other.connect(addr)
                        try:
                            other.sendall(data.encode())
                            assert other.recv(1) != b"1"
                        except (ConnectionResetError, BrokenPipeError):
                            pass
                    assert proc.communicate(data, timeout=5)[0].strip() == "1"
        assert pids[0] != pids[1]
        assert b.val("select count(*) from payments") == 1
        assert b.val("select 1 from health where k='prime_peer_error'")
    finally:
        stop.set()
        thread.join(4)
        assert not thread.is_alive()


def test_conflicting_early_refund(b):
    p = packet(b)
    assert not receive_payment(b, ["refund", 1, dict(p, total_amount=68)])
    assert not receive_payment(b, ["paid", 1, p])
    assert not b.val("select 1 from payments")
    assert not b.val("select 1 from grants")
    assert b.val("select count(*) from prime_review") == 2


def test_recurring_refund_first(b):
    from test_bot import msg

    msg(b, 1, "/premium")
    p = dict(
        currency="XTR",
        total_amount=169,
        invoice_payload=b.val("select id from orders where days=30"),
    )
    assert receive_payment(b, ["check", 1, p])
    p["telegram_payment_charge_id"] = "early"
    assert not receive_payment(b, ["refund", 1, p])
    assert receive_payment(b, ["paid", 1, dict(p, recurring=True, until_t=now() + 2592000)])
    assert receive_payment(b, ["refund", 1, p])
    assert not b.has_subscription(1)
    assert not b.val("select 1 from grants")
    assert not b.val("select 1 from prime_review")


def test_renewal_and_refund_leave_original_order_intact(b):
    from test_bot import msg

    msg(b, 1, "/premium")
    oid = b.val("select oid from checkout_links where recurring limit 1")
    p = dict(currency="XTR", total_amount=169, invoice_payload=oid)
    assert receive_payment(b, ["check", 1, p])
    p["telegram_payment_charge_id"] = "cycle-test"
    assert receive_payment(b, ["paid", 1, dict(p, recurring=True, until_t=now() + 2592000)])
    receipt = b.val("select receipt from renewals where original=%s", oid)
    assert receipt and receipt != oid
    assert receive_payment(b, ["refund", 1, p])
    assert b.val("select status from orders where id=%s", oid) == "paid"
    assert b.val("select status from orders where id=%s", receipt) == "refund"
    assert b.val("select count(*) from payments where refund is not null") == 1
