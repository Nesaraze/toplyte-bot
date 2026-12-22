import main
from core import APIError, D, enc, now
from test_bot import setup

pytest_plugins = ["test_bot"]


def test_poll_pre_checkout(b, monkeypatch):
    setup(b)
    b.q("insert into plans(ru,en,days,stars,active) values('T','T',7,20,true)")
    b.q(
        "insert into orders(id,u,days,stars,title,expires) values(%s,1,7,20,'T',%s)",
        "spy_" + "a" * 20,
        now() + D,
    )
    calls = []

    def fake_api(method, **kw):
        calls.append((method, kw))
        if len(calls) == 1:
            return [
                {
                    "update_id": 5,
                    "pre_checkout_query": {
                        "id": "q",
                        "from": {"id": 1},
                        "invoice_payload": "spy_" + "a" * 20,
                        "currency": "XTR",
                        "total_amount": 20,
                    },
                }
            ]
        raise APIError(409, 0)

    monkeypatch.setattr(main, "api", fake_api)
    main.poll(b.con, b)
    assert calls[0][1]["allowed_updates"] == main.TYPES
    assert "pre_checkout_query" in calls[0][1]["allowed_updates"]
    assert calls[1][1]["offset"] == 6
    assert b.out[-1][0] == "answerPreCheckoutQuery"
    assert b.out[-1][1]["ok"] is True


def test_work_retries_then_dead_letters_poison_job(b):
    b.q("insert into jobs(u,action,due) values(1,%s,%s)", b"not-json", now())
    assert b.work() is True
    assert b.val("select tries from jobs") == 1
    b.q("update jobs set tries=5,due=%s", now())
    assert b.work() is True
    assert not b.val("select 1 from jobs")


def test_work_mutes_on_403(b, monkeypatch):
    setup(b)
    b.q("insert into jobs(u,action,due) values(1,%s,%s)", enc(["home"]), now())

    def boom(method, **kw):
        raise APIError(403, 0)

    monkeypatch.setattr(b, "send", boom)
    assert b.work() is True
    assert b.val("select muted from users where u=1") is True
    assert not b.val("select 1 from jobs")


def test_tick_retires_old_reviews(b):
    b.q(
        "insert into prime_review values(%s,%s,%s,%s,1,null)",
        b"old",
        b"p",
        now() - 31 * D,
        now() - 31 * D,
    )
    b.q(
        "insert into prime_review values(%s,%s,%s,%s,1,null)",
        b"new",
        b"p",
        now(),
        now(),
    )
    b.tick()
    assert b.val("select count(*) from prime_review") == 1
