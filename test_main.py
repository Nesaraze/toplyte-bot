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


def test_startup_reads_encrypted_audit_details(b):
    b.q(
        "insert into audit values(0,%s,'crashed',%s),(0,%s,'git_rev',%s)",
        now(),
        enc("boom"),
        now() - 1,
        enc("old"),
    )
    main.startup_notices(b, "new")
    assert not b.val("select 1 from audit where kind='crashed'")
    assert b.val("select count(*) from alerts where k in ('restart_crash','update_applied')") == 2
    main.startup_notices(b, "new")
    assert b.val("select count(*) from audit where kind='git_rev'") == 2


def test_expired_trial_not_reissued_for_new_connection_id(b):
    from test_bot import link

    setup(b)
    trial, end = b.user(1)["trial"], b.end(1)
    b.clock[0] = end + D
    link(b, on=False)
    b.update(
        {
            "update_id": next(b.ids),
            "business_connection": {
                "id": "new-connection",
                "user": {"id": 1},
                "user_chat_id": 1,
                "date": now(),
                "is_enabled": True,
            },
        }
    )
    assert b.link(1) == "new-connection"
    assert b.user(1)["trial"] == trial and b.end(1) == end < now()
    assert not b.allowed(1)
    assert b.val("select count(*) from grants where u=1") == 1
    for page in ("profile", "guide"):
        b.show(page)
        assert "пробный период использован" in b.out[-1][1]["text"]


def test_trial_missing_marker_preserves_original_grant(b):
    from core import date
    from test_bot import link, msg

    setup(b)
    started = now()
    link(b, on=False)
    b.clock[0] += 10 * D
    b.q("update users set trial=null,sponsor=2 where u=1")
    b.q("update referral set days=3,cap=5,trigger_name='connect'")
    b.q("update bot_preferences set trial_days=30")
    msg(b, 1, "/start")
    assert "GOLD бесплатно" not in str(b.out[-1])
    link(b)
    assert b.user(1)["trial"] == started
    assert b.end(1) == started + 3 * D and not b.allowed(1)
    assert not b.end(2)
    b.grant(1, "gift:private", 7)
    link(b, on=False)
    link(b)
    assert b.end(1) == now() + 7 * D
    b.context(3)
    b.wizard("search", "1")
    card = b.out[-1][1]["text"]
    assert "Trial granted · " + date(started) + " · 3 days" in card
    assert "Gift · " + date(now()) in card and "private" not in card


def test_reconnect_when_trial_was_disabled(b):
    from test_bot import link

    b.q("update bot_preferences set trial_days=0")
    setup(b)
    link(b, on=False)
    b.q("update bot_preferences set trial_days=7")
    b.clock[0] += D
    link(b)
    assert not b.end(1) and not b.allowed(1)
    assert not b.trial_grant(1)


def test_wallet_reads_effective_uid(monkeypatch):
    import core

    monkeypatch.setattr(
        "subprocess.check_output", lambda *a, **kw: "MainPID=42\nActiveState=active"
    )
    monkeypatch.setattr(core.Path, "read_text", lambda path: "Uid:\t10\t11\t12\t13")
    assert core._read_wallet_identity() == (42, 11)


def test_legacy_admin_buttons_never_call_wallet(b, monkeypatch):
    b.context(3)
    calls = []
    monkeypatch.setattr(b, "pay_send", lambda *a, **kw: calls.append(a))
    b.manage("ledger")
    b.manage("form", "refund")
    assert not calls
    assert "wallet" in str(b.out[-1])


def test_capture_removes_unregistered_file(b, monkeypatch):
    import pytest

    from core import media_dir
    from test_bot import fetch

    fetch(b)

    def fail_insert(*args):
        raise RuntimeError("insert failed")

    monkeypatch.setattr(b, "q", fail_insert)
    with pytest.raises(RuntimeError, match="insert failed"):
        b.capture({}, ["photo", "id"], 1)
    assert not list(media_dir().glob("*.bin"))
