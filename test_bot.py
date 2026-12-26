import itertools
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from cryptography.fernet import Fernet

import core
from core import APIError, D, db, dec, migrate, now
from main import Bot

FILE = b"sample-media"


class _Response:
    content = FILE

    def raise_for_status(self):
        return None


class _Client:
    def get(self, url, timeout=None):
        return _Response()


def fetch(b, path="file.bin", size=None):
    """Make getFile report a file the fake client can download."""
    send = b.send
    size = len(FILE) if size is None else size

    def fake(method, **kw):
        if method == "getFile":
            return {"file_path": path, "file_size": size}
        return send(method, **kw)

    b.send = fake


@pytest.fixture
def b(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    monkeypatch.setenv("DATA_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("ADMIN_IDS", "3")
    monkeypatch.setenv("BOT_TOKEN", "test-token")
    monkeypatch.setenv("SPY_MEDIA", str(tmp_path / "media"))
    monkeypatch.setattr(core, "client", _Client())
    clock = [1800000000]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    out = []
    with db() as con:
        assert con.execute("select current_database() name").fetchone()["name"] == "spy_test"
        con.execute("drop schema public cascade")
        con.execute("create schema public")
        migrate(con)
        migrate(con)
        bot = Bot(con, "sample_test_bot", lambda method, **kw: out.append((method, kw)))

        def pay(method, **kw):
            bot.send(method, **kw)
            if method == "createInvoiceLink":
                return "https://t.me/$test_invoice"
            return True

        bot.pay_send = pay
        bot.clock = clock
        bot.out = out
        bot.rates.clear()
        bot.ids = itertools.count(1)
        for u in (1, 2, 3):
            msg(bot, u, "/start")
        bot.context(1)
        yield bot


def msg(b, u, s):
    b.update(
        {
            "update_id": next(b.ids),
            "message": {
                "chat": {"id": u, "type": "private"},
                "from": {"id": u, "language_code": "ru" if u == 1 else "en"},
                "text": s,
            },
        }
    )


def link(b, u=1, on=True):
    b.update(
        {
            "update_id": next(b.ids),
            "business_connection": {
                "id": str(u),
                "user": {"id": u},
                "user_chat_id": u,
                "date": now(),
                "is_enabled": on,
            },
        }
    )


def setup(b, u=1, extra=True):
    b.context(u)
    link(b, u)
    b.q("update consent set extra=%s where u=%s", extra, u)


def event(b, k="business_message", u=1, m=1, text="Альфа", **kw):
    x = {
        "update_id": next(b.ids),
        k: {
            "chat": {"id": 2, "type": "private", "first_name": "<a>"},
            "business_connection_id": str(u),
            "from": {"id": 2},
            "date": now(),
            "message_id": m,
            "text": text,
            **kw,
        },
    }
    b.update(x)
    b.update(x)


def test_migrate_old_release_creates_missing_tables(b):
    # Simulate the server: 019.sql is already marked as applied, but its
    # Drive schema is older and the new outbox/keyword tables are absent.
    b.q("drop table drive_outbox")
    b.q("drop table keywords")
    b.q("delete from migrations where name in ('020.sql','021.sql')")
    migrate(b.con)
    assert b.val(
        "select count(*) from information_schema.tables "
        "where table_schema=current_schema() and table_name in ('drive_outbox','keywords')"
    ) == 2
    setup(b)
    event(b, text="old schema")
    assert b.val("select count(*) from msgs") == 1
    assert b.val("select count(*) from drive_outbox") == 1


def test_timer_migration_repairs_legacy_schema(b):
    setup(b)
    # Simulate a Release 42 database where the old migration names were
    # recorded, but the timer-media columns were never created.
    b.q("alter table events drop column media_sent")
    b.q("alter table events drop column delivered")
    b.q("alter table events drop column saved")
    b.q("alter table media_cache drop column owner_id")
    b.q("delete from migrations where name='022.sql'")
    migrate(b.con)

    b.out.clear()
    fetch(b, "photos/once.jpg")
    event(b, m=1, text=None, photo=[{"file_id": "once"}], has_protected_content=True)
    assert b.val("select saved from events limit 1")
    b.clock[0] += 2
    assert b.work()
    assert b.out[-1][0] == "sendPhoto"
    assert b.out[-1][1]["files"]["photo"][0] == "once.jpg"
    assert b.val("select media_sent from events limit 1")


def test_trial(b):
    b.show("demo")
    assert not b.end(1)
    setup(b)
    end = b.end(1)
    assert end == now() + 3 * D
    b.clock[0] += D
    link(b, on=False)
    link(b)
    msg(b, 1, "/start")
    assert b.end(1) == end
    b.clock[0] = end - 1
    assert b.allowed(1)
    b.clock[0] += 1
    assert not b.allowed(1)
    b.tick()
    b.tick()
    assert b.val("select count(*) from warnings") == 1


def test_archive(b):
    setup(b)
    event(b)
    for v in ["Beta", "<b>🙂" * 700]:
        event(b, "edited_business_message", text=v, edit_date=now())
    event(b, "deleted_business_messages", message_ids=[1, 4])
    assert b.val("select count(*) from events") == 4
    assert b.val("select count(*) from msgs") == 1
    with b.con.transaction():
        for word in ("АЛЬФА", "beta"):
            assert len(list(b.records([0, 10**11, 0], word))) == 1
        b.show("view", "stats", [0, 10**11, 0])
        b.show("list", [0, 10**11, 0], "", "", 0)
    b.show("detail", 2)
    assert all(len(x[1].get("text", "")) < 4096 for x in b.out)
    b.context(3)
    assert not b.event(1)
    setup(b, 3)
    event(b, u=3)
    assert b.val("select count(*) from msgs") == 2
    b.clock[0] += 3
    while b.work():
        pass


def test_archive_without_peer_consent(b):
    link(b, on=False)
    event(b)
    assert not b.val("select count(*) from msgs")
    send = b.send
    b.send = lambda method, **kw: (
        {"user": {"id": 1}, "user_chat_id": 1, "id": "1", "is_enabled": True, "date": now()}
        if method == "getBusinessConnection"
        else send(method, **kw)
    )
    setup(b, extra=False)
    for kw in [
        {"forward_origin": {"type": "user"}},
        {"has_protected_content": True},
        {"photo": [1]},
    ]:
        event(b, **kw)
    assert not b.val("select count(*) from msgs")
    event(b)
    b.show("queue", [0, 10**11, 0], "txt")
    link(b, on=False)
    link(b, on=False)
    assert b.val("select count(*) from jobs") == 1
    b.work()
    link(b)
    b.clock[0] += 7 * D
    event(b, m=2)
    assert b.val("select count(*) from msgs") == 1
    b.out.clear()
    b.show("detail", 1)
    b.show("file", [0, 10**11, 0], "json")
    assert "Альфа" not in str(b.out) and "sendDocument" not in str(b.out)


def test_expiry(b):
    setup(b)
    b.clock[0] += 7 * D
    event(b)
    b.clock[0] += 7 * D
    assert not b.event(1)
    b.tick()
    assert not b.val("select count(*) from events")


def open_invoice(b):
    keys = b.out[-1][1]["reply_markup"]["inline_keyboard"]
    assert keys[0][0]["url"] == "https://t.me/$test_invoice"
    assert keys[1][0]["text"] == "‹ Назад"
    assert b.out[-2][0] == "createInvoiceLink"
    return b.out[-2][1]


def order(b):
    b.context(1)
    b.show("buy", 4, 7, 20, "Тест", 1)
    invoice = open_invoice(b)
    return {"invoice_payload": invoice["payload"], "total_amount": 20, "currency": "XTR"}


def test_pay(b):
    setup(b)
    event(b)
    b.clock[0] += 7 * D
    b.show("premium")
    assert "sendInvoice" not in str(b.out)
    b.context(3)
    b.manage("commit", "plan", "0/Тест/Test/7/20")
    b.manage("commit", "toggle", "4/1")
    x = order(b)
    assert not b.payment(2, x)
    assert not b.payment(1, x | {"total_amount": 21})
    assert b.payment(1, x)
    x["telegram_payment_charge_id"] = "one"
    assert b.payment(1, x)
    assert not b.payment(1, x)
    b.show("detail", 1)
    assert "Альфа" in str(b.out[-1])
    y = order(b)
    assert b.payment(1, y)
    assert b.payment(1, y | {"telegram_payment_charge_id": "two"})
    assert b.end(1) == now() + 14 * D
    assert b.payment(1, x, True)
    assert b.end(1) == now() + 7 * D
    assert not b.payment(1, x, True)


def test_concurrency(b):
    setup(b)

    def grant(i):
        with db() as c, c.transaction():
            Bot(c, "test").grant(1, "g" + str(i), 1)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(grant, range(8)))
    assert b.end(1) == now() + 11 * D


def test_admin(b):
    b.context(3)
    b.manage("commit", "referral", "3/5/connect")
    b.manage("commit", "promo", "abc/2/1/2030-10-10")
    msg(b, 4, "/start ref_" + b.user(1)["code"])
    setup(b, 4)
    link(b, 4)
    assert b.end(1) == now() + 3 * D
    b.input("abc", now() + 5, "promo")
    b.input("abc", now() + 5, "promo")
    assert b.end(4) == now() + 5 * D
    b.context(3)
    b.manage("report", 7)
    b.manage("health")
    assert any(k == "sendPhoto" for k, v in b.out)


def test_mismatched_archive_notification_is_discarded(b):
    setup(b)
    event(b)
    event_id = b.val("select id from events limit 1")
    b.job(1, ["notify", [event_id], 0, "edit"], "1")
    b.out.clear()
    while b.work():
        pass
    assert not b.out
    assert not b.val("select count(*) from jobs")


def test_retry(b):
    setup(b)
    b.job(1, ["answer", "test"])
    b.send = lambda *a, **kw: (_ for _ in ()).throw(APIError(429, 10))
    b.work()
    assert b.val("select tries from jobs") == 1
    b.clock[0] += 11
    restarted = Bot(b.con, b.name, lambda *a, **kw: None)
    restarted.work()
    assert not b.val("select count(*) from jobs")


def test_out_of_order(b):
    setup(b)
    event(b, "deleted_business_messages", message_ids=[1])
    event(b)
    assert b.val("select count(*) from events where k='del'") == 1
    b.out.clear()
    b.clock[0] += 3
    assert b.work() and not b.work()
    assert "Альфа" in b.out[-1][1]["text"]


def test_old_button(b):
    setup(b)
    event(b, text="Альфа" * 40)
    msg(b, 1, "/history")
    key = b.out[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

    def press(u):
        b.update(
            {
                "update_id": next(b.ids),
                "callback_query": {
                    "id": "synthetic",
                    "from": {"id": u},
                    "message": {"chat": {"id": u, "type": "private"}},
                    "data": key,
                },
            }
        )

    b.out.clear()
    press(3)
    assert "Альфа" not in str(b.out)
    b.clock[0] += 7 * D
    press(1)
    assert "Альфа" not in str(b.out)


def test_expired_order(b):
    setup(b)
    event(b)
    b.context(3)
    b.manage("commit", "plan", "0/Тест/Test/7/20")
    b.manage("commit", "toggle", "4/1")
    x = order(b)
    b.clock[0] += D
    assert not b.payment(1, x)
    b.clock[0] += 30 * D
    b.out.clear()
    b.show("buy", 4, 7, 20, "Тест", 1)
    assert "sendInvoice" not in str(b.out)


def test_archive_and_ads(b):
    setup(b)
    event(b)
    event(b, m=2)
    assert b.val("select count(*) from msgs") == 2
    b.context(1)
    b.show("ads", True)
    b.context(3)
    b.manage("commit", "broadcast", "ru/all/Synthetic")
    assert b.val("select count(*) from jobs where batch is not null") == 1
    b.context(1)
    b.show("ads", False)
    b.out.clear()
    while b.work():
        pass
    assert "Synthetic" not in str(b.out)


def test_start_attribution(b):
    msg(b, 5, "/start src_toplyte")
    msg(b, 5, "/start src_toplyte")
    msg(b, 5, "/start ref_" + b.user(1)["code"])
    assert not b.user(5)["sponsor"]
    assert b.user(5)["src"] == "toplyte"
    assert b.val("select count(*) from starts") == 2


def test_update_payment(b):
    setup(b)
    event(b)
    b.context(3)
    b.manage("commit", "plan", "0/Тест/Test/7/20")
    b.manage("commit", "toggle", "4/1")
    x = order(b)
    b.checkout(
        {
            "update_id": next(b.ids),
            "pre_checkout_query": {**x, "from": {"id": 1}, "id": "synthetic"},
        }
    )
    assert b.out[-1][1]["ok"]
    assert b.end(1) == now() + 3 * D
    paid = {
        "update_id": next(b.ids),
        "message": {
            "chat": {"id": 1, "type": "private"},
            "from": {"id": 1},
            "successful_payment": {**x, "telegram_payment_charge_id": "sample"},
        },
    }
    # A payment message is routed through the same checkout path as a direct
    # pre-checkout query, so it confirms the order exactly once.
    b.update(paid)
    assert b.end(1) == now() + 10 * D
    b.update(paid)
    b.checkout(paid)
    assert b.end(1) == now() + 10 * D


def test_block_and_unblock(b):
    setup(b)
    event(b)
    b.context(3)
    b.manage("commit", "access", "1/block/1/test")
    assert not b.allowed(1)
    b.clock[0] += D
    b.tick()
    assert b.allowed(1)


def test_owner_export_format_and_scope(b):
    setup(b)
    event(b, text="Different account")
    setup(b, 3)
    event(b, u=3, text="Initial")
    event(b, "edited_business_message", u=3, text="Latest", edit_date=now())
    event(b, u=3, m=2, text="Deleted")
    event(b, "deleted_business_messages", u=3, message_ids=[2])
    for fmt in ("TXT", "JSON"):
        msg(b, 3, "/admin")
        click(b, 3, "More ›")
        click(b, 3, "📤 Export")
        raw = b.out[-1][1]["reply_markup"]
        markup = json.loads(raw) if isinstance(raw, str) else raw
        click(b, 3, markup["inline_keyboard"][0][0]["text"])
        click(b, 3, fmt)
        method, kw = b.out[-1]
        assert method == "sendDocument" and kw["chat_id"] == 3
        name, buf = kw["files"]["document"]
        assert name == "toplyte-chat-001." + fmt.lower()
        assert b"Latest" in buf
        assert all(word not in buf for word in (b"Initial", b"Deleted", b"Different account"))
        if fmt == "JSON":
            assert json.loads(buf)["messages"][0]["text"] == "Latest"

    b.context(1)
    b.out.clear()
    with b.con.transaction():
        b.show("export_send", 2, "1", "json")
        b.show("file", [0, 10**11, 0], "json")
    assert not any(method == "sendDocument" for method, _ in b.out)


def click(b, u, label, message_id=None):
    markup = b.out[-1][1]["reply_markup"]
    if isinstance(markup, dict) and "keyboard" in markup:
        assert label in [key["text"] for row in markup["keyboard"] for key in row]
        return msg(b, u, label)
    keys = (json.loads(markup) if isinstance(markup, str) else markup)["inline_keyboard"]
    key = next(b["callback_data"] for row in keys for b in row if b["text"] == label)
    b.update(
        {
            "update_id": next(b.ids),
            "callback_query": {
                "id": "synthetic",
                "from": {"id": u},
                "message": {"chat": {"id": u, "type": "private"}, "message_id": message_id},
                "data": key,
            },
        }
    )


def test_promo_ui(b):
    msg(b, 3, "/admin")
    click(b, 3, "👥 Users")
    click(b, 3, "Promo")
    msg(b, 3, "first / 4 / 1 / 2030-01-01")
    click(b, 3, "Confirm")
    assert b.val("select remaining from promos where code='first'") == 1
    msg(b, 1, "/premium")
    assert "Промокод" not in str(b.out[-1][1]["reply_markup"])
    b.show("promo")
    b.input("first", now() + 900, "promo")
    assert b.end(1) == now() + 4 * D


def test_compact_history_ui(b):
    setup(b)
    for i in range(8):
        event(b, m=i + 1)
    msg(b, 1, "/search")
    assert not b.user(1)["state"]
    msg(b, 1, "/history")
    click(b, 1, "Все сообщения")
    click(b, 1, "→")
    click(b, 1, "←")
    assert len(b.out[-1][1]["reply_markup"]["inline_keyboard"]) == 7


def test_plan_ui(b):
    msg(b, 3, "/admin")
    click(b, 3, "⭐ Plans")
    click(b, 3, "Add plan")
    msg(b, 3, "Тест / Test / 7 / 1")
    click(b, 3, "Confirm")
    click(b, 3, "⭐ Plans")
    click(b, 3, "Hidden · Test · 1 ⭐")
    click(b, 3, "Publish")
    click(b, 3, "Confirm")
    msg(b, 1, "/premium")
    keys = json.loads(b.out[-1][1]["reply_markup"])["inline_keyboard"]
    assert any(
        row[0]["text"] == "Тест · 1 ⭐" and row[0]["url"] == "https://t.me/$test_invoice"
        for row in keys
    )
    assert any(
        m == "createInvoiceLink" and opts["currency"] == "XTR" and opts["prices"][0]["amount"] == 1
        for m, opts in b.out
    )


def test_payment_bot_only(b):
    setup(b)
    event(b)
    b.context(3)
    b.manage("commit", "plan", "0/Тест/Test/7/20")
    b.manage("commit", "toggle", "4/1")
    b.context(1)
    pay = []

    def gateway(method, **kw):
        pay.append((method, kw))
        return "https://t.me/$test_invoice"

    b.pay_send = gateway
    b.show("buy", 4, 7, 20, "Тест", 1)
    assert pay[0][0] == "createInvoiceLink"
    assert all(m not in ("sendInvoice", "createInvoiceLink") for m, _ in b.out)
    oid = pay[0][1]["payload"]
    assert oid.startswith("spy_")
    assert b.val("select expires from orders where id=%s", oid) == now() + D

    def check(user, payload):
        b.checkout(
            {
                "update_id": next(b.ids),
                "pre_checkout_query": {
                    "id": "q",
                    "from": {"id": user},
                    "invoice_payload": payload,
                    "currency": "XTR",
                    "total_amount": 20,
                },
            }
        )

    check(1, "shop_123")
    assert len(pay) == 1
    check(2, oid)
    assert b.out[-1][1]["ok"] is False
    check(1, oid)
    assert b.out[-1][1]["ok"] is True


def test_reject_foreign_link(b):
    b.pay_send = lambda *a, **kw: "https://example.org/$untrusted"
    b.show("buy", 1, 30, 169, "Месяц", None)
    assert not b.val("select count(*) from orders")
    assert "example.org" not in str(b.out[-1])


def test_existing_payment_bot_is_offline_by_default(b):
    setup(b)
    event(b)
    b.context(3)
    b.manage("commit", "plan", "0/Тест/Test/7/20")
    b.manage("commit", "toggle", "4/1")
    live = Bot(b.con, "ToplyteSpyBot")
    assert live.pay_send is None
    live.send = b.send
    live.context(1)
    b.out.clear()
    live.show("buy", 4, 7, 20, "Тест", 1)
    assert not live.val("select count(*) from orders")
    assert "maxiroabot?start" not in str(b.out)


def test_lifetime_admin(b):
    setup(b, 3)
    b.clock[0] += 3650 * D
    assert b.allowed(3)
    b.tick()
    assert not b.val("select count(*) from warnings where u=3")
    msg(b, 3, "/premium")
    assert "Free forever" in b.out[-1][1]["caption"]
    msg(b, 3, "/admin")
    assert len(b.out[-1][1]["reply_markup"]["keyboard"]) == 4


def test_mobile_cards(b):
    msg(b, 1, "/start")
    assert b.out[-1][0] == "sendPhoto"
    caption = b.out[-1][1]["caption"]
    assert caption.startswith("<b>Toplyte Spy Bot</b>")
    assert "<code>@sample_test_bot</code>" in caption and "с таймером" not in caption
    assert "<blockquote>" in caption and len(caption) < 1024
    setup(b)
    event(b, text="<a>")
    event(b, "edited_business_message", text="A & B", edit_date=now())
    b.show("notify", [2], 0, "edit")
    card = b.out[-1][1]
    assert "<blockquote><s>&lt;a&gt;</s></blockquote>" in card["text"]
    assert "A &amp; B" in card["text"]
    assert not card["reply_markup"]["inline_keyboard"]


def test_short_setup(b):
    msg(b, 1, "/start")
    click(b, 1, "🔗 Подключить")
    text = b.out[-1][1]["text"]
    assert "Как подключить бота" in text
    for old_text in (
        "30 суток",
        "согласия участников",
        "Уведомления об изменениях",
        "/privacy",
    ):
        assert old_text not in text
    assert "Включить архив" not in str(b.out[-1])
    assert not b.agreed(1)
    assert not b.end(1)
    link(b)
    event(b)
    assert b.val("select count(*) from msgs") == 1
    assert b.end(1) == now() + 3 * D


def test_legacy_preferences_do_not_block_archive(b):
    setup(b)
    b.q("insert into archive_preferences values(2,'legacy')")
    event(b)
    assert b.val("select count(*) from msgs") == 1
    b.q("insert into dialogs values(1,2,%s,'1')", now())
    event(b, m=2)
    assert b.val("select count(*) from msgs") == 2


def test_settings_fallback(b):
    send = b.send
    rejected = []

    def fake(method, **kw):
        for row in kw["reply_markup"]["inline_keyboard"]:
            if any(btn.get("url") == "tg://settings/edit" for btn in row):
                rejected.append(method)
                raise APIError(400, 0)
        send(method, **kw)

    b.send = fake
    b.show("connect")
    assert rejected
    card = b.out[-1][1]
    assert "Автоматизация чатов" in card["text"]
    assert "@sample_test_bot" in card["text"]
    assert "Проверить подключение" in str(card["reply_markup"])


def test_hide_identifiers(b):
    setup(b)
    event(b, m=987654321)
    event(b, "edited_business_message", m=987654321, text="Бета", edit_date=now())
    b.show("notify", [2], 0, "edit")
    assert "987654321" not in b.out[-1][1]["text"]
    msg(b, 1, "/history")
    assert "987654321" not in str(b.out[-1][1])


def test_media_album(b):
    setup(b)
    msg(b, 1, "/settings")
    assert "Медиа с таймером" not in str(b.out[-1])
    b.out.clear()
    event(
        b,
        m=1,
        text=None,
        photo=[{"file_id": "small"}, {"file_id": "large", "width": 800, "height": 600}],
        caption="Фото дня",
        media_group_id="album",
    )
    event(b, m=2, text=None, video={"file_id": "movie"}, media_group_id="album")
    event(b, m=3, text=None, video_note={"file_id": "circle"})
    event(b, m=4, text=None, sticker={"file_id": "sticky"})
    event(b, "deleted_business_messages", message_ids=[1, 2, 3, 4])
    b.clock[0] += 5
    for _ in range(10):
        if not b.work():
            break
    methods = {method for method, _ in core.MEDIA.values()}
    sent = [(method, kw) for method, kw in b.out if method in methods]
    assert all(not kw.get("protect_content") for _, kw in sent)
    assert [(method, kw["chat_id"]) for method, kw in sent] == [
        (k, 1) for k in ("sendPhoto", "sendVideo", "sendVideoNote", "sendSticker")
    ]
    assert sent[0][1]["photo"] == "large"
    assert b"large" not in b.val("select media from events where id=1")
    b.context(1)
    b.deliver_media(1, manual=True)
    assert b.out[-1] == ("sendPhoto", {"chat_id": 1, "photo": "large"})


def test_timer_media_is_saved_without_a_setting(b):
    setup(b)
    event(b, text="Секрет", has_protected_content=True)
    assert not b.val("select count(*) from events")
    fetch(b, "photos/view_once.jpg")
    event(b, m=1, text=None, photo=[{"file_id": "protected"}], has_protected_content=True)
    assert b.val("select count(*) from events") == 1
    assert b.val("select count(*) from media_cache") == 1
    row = b.one("select * from media_cache")
    assert row["kind"] == "photo" and row["size"] == len(FILE)
    assert dec(b.val("select media from events where id=1")) == ["photo", row["token"], True]
    # The captured copy is forwarded automatically, without a manual resend.
    assert b.val("select delivered from events where id=1")
    b.context(1)
    b.clock[0] += 2
    assert b.work()
    assert b.out[-1][0] == "sendPhoto"
    assert b.out[-1][1]["files"]["photo"][0] == "view_once.jpg"
    assert b.out[-1][1]["protect_content"] is True
    # Manual resend from history still works.
    b.out.clear()
    b.deliver_media(1, manual=True)
    assert b.out[-1][1]["protect_content"] is True
    assert b.out[-1][0] == "sendPhoto"
    assert b.out[-1][1]["files"]["photo"][0] == "view_once.jpg"
    # Legacy values cannot disable timer capture or shorten media retention.
    b.q("update consent set protected='off', media_days=0 where u=1")
    event(b, m=2, text=None, video={"file_id": "temp", "ttl_seconds": 1})
    event(b, m=3, text=None, video_note={"file_id": "temp"}, is_view_once=True)
    assert b.val("select count(*) from events") == 3
    assert b.val("select count(*) from media_cache") == 3
    # Ordinary media remains a Telegram reference, not a local download.
    event(b, m=4, text=None, sticker={"file_id": "ok"})
    assert b.val("select count(*) from events") == 4
    assert b.val("select count(*) from media_cache") == 3
    assert not dec(b.val("select media from events where id=4"))[2]


def test_voice_delivery(b):
    setup(b)
    voice = {"file_id": "voice_sample", "duration": 5, "mime_type": "audio/ogg"}
    fetch(b, "voice.ogg")
    event(b, m=2, text=None, voice=voice, has_protected_content=True)
    event(b, m=3, text=None, voice=voice, is_view_once=True)
    assert b.val("select count(*) from media_cache") == 2
    event(b, m=4, text=None, voice=voice)
    assert b"voice_sample" not in b.val("select media from events")
    event(b, "deleted_business_messages", message_ids=[4])
    b.clock[0] += 5
    for _ in range(8):
        if not b.work():
            break
    voices = [kw for method, kw in b.out if method == "sendVoice"]
    # Timer voices are forwarded automatically from the captured copy;
    # the ordinary voice follows on deletion via its Telegram reference.
    assert len(voices) == 3
    assert sum("files" in kw for kw in voices) == 2
    assert dict(chat_id=1, voice="voice_sample") in voices
    assert "Голосовое сообщение" in str(b.out)
    saved = [kw for kw in voices if "files" in kw]
    assert all(kw["protect_content"] for kw in saved)
    assert all(kw["files"]["voice"][2] == "audio/ogg" for kw in saved)
    # Manual resend from history still works after the automatic delivery.
    b.context(1)
    b.deliver_media(1, manual=True)
    assert b.out[-1][1]["protect_content"] is True
    assert b.out[-1][1]["files"]["voice"][2] == "audio/ogg"


def owner_msg(b, m, text="Ответ"):
    b.update(
        {
            "update_id": next(b.ids),
            "business_message": {
                "chat": {"id": 2, "type": "private", "first_name": "<a>"},
                "business_connection_id": "1",
                "from": {"id": 1},
                "date": now(),
                "message_id": m,
                "text": text,
            },
        }
    )


def test_media_on_reply(b):
    setup(b)
    fetch(b, "photos/once.jpg")
    event(b, m=1, text=None, photo=[{"file_id": "once"}], has_protected_content=True)
    assert b.val("select saved from events where id=1")
    # Timer media is forwarded automatically, without waiting for a reply.
    assert b.val("select delivered from events where id=1")
    b.clock[0] += 2
    assert b.work()
    assert b.out[-1][0] == "sendPhoto"
    assert "files" in b.out[-1][1]
    # The copy is delivered once; a later reply must not resend it.
    b.clock[0] += 60
    owner_msg(b, 2)
    assert not b.val("select count(*) from jobs")
    b.clock[0] += 60
    owner_msg(b, 3)
    assert not b.val("select count(*) from jobs")


def reply_to(b, m, reply):
    b.update(
        {
            "update_id": next(b.ids),
            "business_message": {
                "chat": {"id": 2, "type": "private", "first_name": "<a>"},
                "business_connection_id": "1",
                "from": {"id": 1},
                "date": now(),
                "message_id": m,
                "text": "ответ",
                "reply_to_message": reply,
            },
        }
    )


def test_media_rescue(b):
    setup(b)
    fetch(b, "photos/once.jpg")
    # View-once content never arrives as its own update: it is only readable
    # inside the message the owner replies to.
    reply_to(
        b,
        9,
        {
            "message_id": 7,
            "date": now() - 10,
            "photo": [{"file_id": "once", "width": 1, "height": 1}],
        },
    )
    assert b.val("select count(*) from media_cache") == 1
    b.clock[0] += 2
    assert b.work()
    assert b.out[-1][0] == "sendPhoto"
    assert "files" in b.out[-1][1]


def test_media_rescue_skips_known(b):
    setup(b)
    fetch(b, "photos/once.jpg")
    event(b, m=1, text=None, photo=[{"file_id": "plain", "width": 1, "height": 1}])
    assert b.val("select count(*) from media_cache") == 0
    reply_to(
        b,
        9,
        {
            "message_id": 1,
            "date": now() - 10,
            "photo": [{"file_id": "plain", "width": 1, "height": 1}],
        },
    )
    assert b.val("select count(*) from media_cache") == 0
    assert not b.val("select count(*) from jobs")


def test_stats_views(b):
    setup(b)
    base = now()
    for i in range(6):
        b.clock[0] = base + i * 7200
        event(b, m=i + 1, text=f"Сообщение {i}")
    for m, offset in ((7, 60), (8, 7260)):
        b.clock[0] = base + offset
        owner_msg(b, m)
    b.context(1)
    window = [base, base + 6 * 7200, 0]
    b.show("view", "stats", window)
    assert "Чаты" in str(b.out[-1]) and "Правки" in str(b.out[-1])
    b.show("view", "heat", window)
    heat = str(b.out[-1])
    assert "По часам" in heat and "По дням недели" in heat and "█" in heat
    b.show("view", "top", window)
    assert "1. " in str(b.out[-1])
    b.show("view", "reply", window)
    reply = str(b.out[-1])
    assert "Сообщений собеседника   6" in reply
    assert "С ответом   2 · 33%" in reply
    assert "Медиана   1 мин" in reply
    # Per-chat statistics keep the same filters.
    b.show("view", "reply", [base, base + 6 * 7200, 2])
    assert "Сообщений собеседника   6" in str(b.out[-1])


def test_removed_settings_are_unavailable(b):
    setup(b)
    msg(b, 1, "/settings")
    settings = str(b.out[-1])
    for label in (
        "Конфиденциальность",
        "Медиа с таймером",
        "Хранение медиа",
        "Удалить мои копии",
        "Удалить архив",
    ):
        assert label not in settings
    for screen in (
        "privacy",
        "policy",
        "media_policy",
        "media_mode",
        "media_days",
        "delete_media",
        "delete_data",
        "erase",
        "revoke",
    ):
        b.show(screen)
        assert "Недоступно" in str(b.out[-1]) or "Unavailable" in str(b.out[-1])


def test_minimal_prime(b):
    from ui import PUBLIC

    assert PUBLIC == (
        "start",
        "profile",
        "premium",
        "history",
        "stats",
        "support",
        "languages",
    )
    msg(b, 1, "/start")

    def buttons():
        return [r[0]["text"] for r in json.loads(b.out[-1][1]["reply_markup"])["inline_keyboard"]]

    assert buttons() == ["🔗 Подключить", "▶️ Демонстрация работы бота"]
    msg(b, 1, "/premium")
    assert buttons() == ["🔥 Месяц · 169 ⭐", "Неделя · 69 ⭐", "Год · 999 ⭐"]
    invoices = [opts for m, opts in b.out if m == "createInvoiceLink"]
    assert [x["prices"][0]["amount"] for x in invoices] == [169, 69, 999]
    assert [x.get("subscription_period") for x in invoices] == [2592000, None, None]
    key = json.loads(b.out[-1][1]["reply_markup"])["inline_keyboard"][0][0]
    assert key["style"] == "success" and key["url"] == "https://t.me/$test_invoice"
    assert "callback_data" not in key and "автопродление" not in b.out[-1][1]["caption"]
    b.pay_send = None
    msg(b, 1, "/premium")
    assert not buttons() and "Оплата пока недоступна" in b.out[-1][1]["caption"]


def upload_intro(b, u=3):
    b.update(
        {
            "update_id": next(b.ids),
            "message": {
                "from": {"id": u},
                "chat": {"id": u, "type": "private"},
                "video": {"file_id": "intro"},
            },
        }
    )


def test_intro_video(b):
    upload_intro(b, 1)
    assert not b.val("select 1 from start_video")
    msg(b, 3, "/admin")
    click(b, 3, "More ›")
    click(b, 3, "✏️ Design")
    click(b, 3, "🎬 Start video")
    upload_intro(b)
    assert b.out[-1][0] == "sendVideo"
    assert not b.val("select 1 from start_video")
    click(b, 3, "Publish")
    msg(b, 1, "/start")
    method, kw = b.out[-1]
    assert method == "sendVideo" and kw["video"] == "intro"
    assert len(kw["reply_markup"]["inline_keyboard"]) == 2
    msg(b, 1, "/premium")
    assert b.out[-1][0] == "sendPhoto"
    msg(b, 3, "/admin")
    click(b, 3, "More ›")
    click(b, 3, "✏️ Design")
    click(b, 3, "🎬 Start video")
    click(b, 3, "Restore photo")
    msg(b, 1, "/start")
    assert b.out[-1][0] == "sendPhoto"


def test_intro_cancel(b):
    msg(b, 3, "/admin")
    click(b, 3, "More ›")
    click(b, 3, "✏️ Design")
    click(b, 3, "🎬 Start video")
    upload_intro(b)
    preview = b.out[-1]
    msg(b, 3, "/cancel")
    b.out.append(preview)
    click(b, 3, "Publish")
    assert not b.val("select 1 from start_video")


def test_reply_probe(b):
    setup(b, 3)
    msg(b, 3, "/replytest")
    assert "5 минут" in b.out[-1][1]["text"]
    for i, original in enumerate(
        [
            {},
            {"text": "private body"},
            {"photo": [{"file_id": "secret_value"}]},
            {"video_note": {"duration": 2}},
        ]
    ):
        event(b, u=3, m=10 + i, text="тест", reply_to_message=original, **{"from": {"id": 3}})
    assert not b.val("select count(*) from msgs")
    while b.work():
        pass
    results = [o["text"] for _, o in b.out if "Проверка ответа" in o.get("text", "")]
    assert len(results) == 4
    assert "reply_to_message" in results[0] and "Полей медиа нет" in results[1]
    assert "file_id есть" in results[2] and "file_id отсутствует" in results[3]
    assert "secret_value" not in str(b.out) and "private body" not in str(b.out)
    b.clock[0] += 301
    assert not b.reply_probe(3, "3", {"from": {"id": 3}, "text": "тест"})


def test_reply_private(b):
    setup(b)
    msg(b, 1, "/replytest")
    assert not b.reply_tests
    setup(b, 3)
    msg(b, 3, "/replytest")
    assert not b.reply_probe(3, "3", {"from": {"id": 2}, "text": "тест"})


def test_metadata_probe(b):
    setup(b, 3)
    msg(b, 3, "/replytest")
    event(b, u=3, m=1, text="тест медиа")
    event(b, u=3, m=2, text=None, photo=[{"file_id": "fixture"}])
    original = {
        "photo": [{"file_id": "fixture"}],
        "chat": {"id": 2},
        "from": {"id": 2},
        "date": now(),
        "message_id": 2,
    }
    calls = []
    send = b.send

    def fake(method, **kw):
        if method == "getFile":
            calls.append(kw)
            return {"file_path": "private/path"}
        return send(method, **kw)

    b.send = fake
    for m, change in enumerate(
        [{"message_id": 1}, {"has_protected_content": True}, {"from": {"id": 5}}, {}], 3
    ):
        event(b, u=3, m=m, text="тест", reply_to_message=original | change, **{"from": {"id": 3}})
    assert calls == [{"file_id": "fixture"}]
    assert not b.val("select count(*) from msgs")
    while b.work():
        pass
    assert (
        "вернул путь" in str(b.out)
        and "private/path" not in str(b.out)
        and "fixture" not in str(b.out)
    )
    msg(b, 3, "/cancel")
    assert not b.test_peers and not b.reply_tests


def test_metadata_errors(b):
    def fail(*args, **kw):
        raise APIError(400, 0)

    b.send = fail
    assert "отклонил" in b.check_metadata({"voice": {"file_id": "a"}})
    b.send = lambda *args, **kw: {"file_id": "a"}
    assert "без пути" in b.check_metadata({"video": {"file_id": "a"}})


def test_public_copy(b):
    msg(b, 3, "/admin")
    click(b, 3, "More ›")
    click(b, 3, "✏️ Design")
    click(b, 3, "✏️ Texts")
    click(b, 3, "Русский")
    click(b, 3, "Welcome")
    b.update(
        {
            "update_id": next(b.ids),
            "message": {
                "from": {"id": 3},
                "chat": {"id": 3, "type": "private"},
                "text": "🌿 Привет & <test>",
                "entities": [{"type": "bold", "offset": 3, "length": 6}],
            },
        }
    )
    assert "<b>Привет</b>" in b.out[-1][1]["text"]
    assert not b.val("select count(*) from public_copy")
    click(b, 3, "Publish")
    msg(b, 1, "/start")
    assert b.out[-1][1]["caption"] == "🌿 <b>Привет</b> &amp; &lt;test&gt;"
    msg(b, 2, "/start")
    assert "Привет" not in b.out[-1][1]["caption"]
    b.context(1)
    b.manage("reset_copy", "ru", "start")
    assert b.val("select count(*) from public_copy") == 1
    b.context(3)
    b.manage("reset_copy", "ru", "start")
    assert not b.val("select count(*) from public_copy")


def test_direct_connection(b):
    msg(b, 1, "/start")
    assert "/settings" not in b.out[-1][1]["caption"]
    link(b)
    assert b.agreed(1)["media_since"] and not b.agreed(1)["extra"]
    event(b, text=None, photo=[{"file_id": "first"}])
    assert b.val("select count(*) from events") == 1
    b.context(1)
    b.show("media", False)
    assert b.agreed(1)["media_since"]
    assert b.val("select count(*) from events") == 1


def test_prime_custom(b):
    msg(b, 3, "/premium")
    click(b, 3, "✏️ Text")
    msg(b, 3, "Toplyte VIP")
    click(b, 3, "Publish")
    msg(b, 3, "/premium")
    click(b, 3, "🖼 Cover")
    b.update(
        {
            "update_id": next(b.ids),
            "message": {
                "from": {"id": 3},
                "chat": {"id": 3, "type": "private"},
                "photo": [{"file_id": "new_cover"}],
            },
        }
    )
    assert not b.val("select count(*) from prime_image")
    assert b.out[-1][1]["photo"] == "new_cover"
    click(b, 3, "Publish")
    msg(b, 2, "/premium")
    card = b.out[-1][1]
    assert card["photo"] == "new_cover" and "Toplyte VIP" in card["caption"]
    assert len(card["reply_markup"]["inline_keyboard"]) == 3
    msg(b, 1, "/premium")
    assert "files" in b.out[-1][1] and "Toplyte VIP" not in b.out[-1][1]["caption"]
    b.clock[0] += 11
    msg(b, 3, "/premium")
    click(b, 3, "🖼 Cover")
    click(b, 3, "Restore default")
    click(b, 3, "Restore")
    assert not b.val("select count(*) from prime_image")


def test_wallet_status(b):
    msg(b, 3, "/admin")
    assert "wallet connected" in b.out[-1][1]["text"]
    b.q("update plans set active=false")
    msg(b, 3, "/admin")
    assert "no active plans" in b.out[-1][1]["text"]
    b.pay_send = None
    msg(b, 3, "/admin")
    assert "wallet offline" in b.out[-1][1]["text"]


def test_gift_once(b):
    setup(b)
    end = b.end(1)
    msg(b, 3, "/admin")
    click(b, 3, "🎁 Gift GOLD")
    msg(b, 3, "1")
    click(b, 3, "Month")
    original = b.out[-1]
    assert b.end(1) == end
    click(b, 3, "🎁 Grant for free")
    assert b.end(1) == end + 30 * D
    b.out.append(original)
    click(b, 3, "🎁 Grant for free")
    assert b.end(1) == end + 30 * D
    b.context(1)
    b.manage("gift_apply", 1, 365, "fake")
    assert b.end(1) == end + 30 * D
    assert not b.val("select count(*) from orders")
    while b.work():
        pass
    assert any("подарили GOLD" in item.get("text", "") for _, item in b.out)


def test_support_direct(b):
    msg(b, 1, "/support")
    msg(b, 1, "Привет")
    msg(b, 3, "/admin")
    click(b, 3, "💬 Support")
    click(b, 3, "Привет")
    click(b, 3, "Reply")
    msg(b, 3, "Добрый день")
    assert b.val("select closed from tickets")
    while b.work():
        pass
    assert any("Добрый день" in item.get("text", "") for _, item in b.out)


def test_gold_icons(b):
    from admin import formatted_copy

    assert (
        formatted_copy(
            dict(
                text="👑",
                entities=[dict(type="custom_emoji", offset=0, length=2, custom_emoji_id="56")],
            )
        )
        == '<tg-emoji emoji-id="56">👑</tg-emoji>'
    )
    base = b.send

    def send(method, **kw):
        if method == "createNewStickerSet":
            assert len(kw["files"]) == 8 and kw["sticker_type"] == "custom_emoji"
            return True
        if method == "getStickerSet":
            return {"stickers": [{"custom_emoji_id": str(i + 10)} for i in range(8)]}
        return base(method, **kw)

    b.send = send
    b.context(3)
    b.manage("enable_icons")
    msg(b, 1, "/start")
    assert "icon_custom_emoji_id" in b.out[-1][1]["reply_markup"]

    def fallback(method, **kw):
        if "icon_custom_emoji_id" in str(kw.get("reply_markup")):
            raise APIError(400, 0)
        return base(method, **kw)

    b.send = fallback
    msg(b, 1, "/start")
    assert "icon_custom_emoji_id" not in b.out[-1][1]["reply_markup"]
    assert len(json.loads(b.out[-1][1]["reply_markup"])["inline_keyboard"]) == 2


def test_long_edits(b):
    setup(b)
    event(b, text="&" * 2100)
    event(b, "edited_business_message", text="последняя версия", edit_date=now())
    b.out.clear()
    b.show("notify", [2], 0, "edit")
    pages = [args["text"] for _, args in b.out]
    assert sum(page.count("&amp;") for page in pages) == 2100
    assert all(
        len(page) < 1950 and page.count("<blockquote>") == page.count("</blockquote>")
        for page in pages
    )
    assert "последняя версия" in pages[-1]


def test_gold_price(b):
    msg(b, 3, "/admin")
    click(b, 3, "⭐ Plans")
    click(b, 3, "Month · 169 ⭐")
    click(b, 3, "Change price")
    msg(b, 3, "150")
    assert b.val("select stars from plans where days=30") == 169
    click(b, 3, "Confirm")
    assert b.val("select stars from plans where days=30 and active") == 150


def test_group_deletion_delivers_both_copies_once(b):
    setup(b)
    event(b, text="Первый", m=1)
    event(b, text="Второй", m=2)
    event(b, "deleted_business_messages", message_ids=[1, 2])
    b.out.clear()
    for _ in range(3):
        b.clock[0] += 3
        while b.work():
            pass
    text = " ".join(kw.get("text", "") for _, kw in b.out)
    assert text.count("Первый") == text.count("Второй") == 1
    assert b.val("select count(*) from events") == 4


def test_revoke_gifts_preserves_trial(b):
    setup(b)
    end = b.end(1)
    b.context(3)
    b.manage("gift_apply", 1, 7, "demo")
    b.manage("commit", "access", "1/revoke/0/test")
    assert b.end(1) == end
    with pytest.raises(ValueError):
        b.manage("commit", "access", "3/block/1/test")
    assert not b.user(3)["blocked"]


def test_lazy_bridge(b, monkeypatch):
    from unittest.mock import Mock

    check = Mock(return_value=False)
    monkeypatch.setattr("core.wallet_ready", check)
    b.pay_send = None
    msg(b, 1, "/start")
    msg(b, 1, "/languages")
    check.assert_not_called()
    msg(b, 1, "/premium")
    check.assert_called_once()


def test_bulk_warnings(b):
    b.q("insert into users(u,trial) select i,%s from generate_series(100,1100) i", now())
    b.q("insert into consent(u,policy) select u,'2' from users where u>=100")
    b.q("insert into grants select 'g'||u,u,trial,600,null from users where u>=100")
    b.tick()
    b.tick()
    assert b.val("select count(*) from warnings") == 1001
    assert b.val("select count(*) from jobs") == 1001
    b.clock[0] += 601
    b.tick()
    assert b.val("select count(*) from jobs") == 2002


def test_report_and_summary(b):
    setup(b)
    b.grant(1, "g_extra", 2)
    b.context(3)
    assert b.subscription_summary()[1] == b.end(1)
    b.report(30)
    assert b.out[-2][0] == "sendPhoto"
    assert "1 / 0" in b.out[-1][1]["text"]


def test_old_link_after_disconnect(b):
    setup(b)
    b.clock[0] += 120
    link(b, on=False)
    b.connect(dict(user={"id": 1}, user_chat_id=1, id="old", date=now() - 60, is_enabled=True))
    assert not b.link(1)


def test_limited_input_preserves_state(b):
    msg(b, 1, "/support")
    state = b.user(1)["state"]
    b.rates[1] = 12
    msg(b, 1, "ignored")
    assert b.user(1)["state"] == state
    b.clock[0] += 11
    msg(b, 1, "hello")
    assert b.val("select count(*) from tickets") == 1


def test_history_does_not_read_message_bodies(b, monkeypatch):
    setup(b)
    event(b, text="private")
    event(b, "edited_business_message", text="revised", edit_date=now())
    event(b, "deleted_business_messages", message_ids=[1])
    with monkeypatch.context() as scoped:
        scoped.setattr(b, "versions", lambda *a: pytest.fail("Unexpected body decryption"))
        msg(b, 1, "/history")
    key = b.out[-1][1]["reply_markup"]["inline_keyboard"][0][0]["text"]
    click(b, 1, key)
    key = b.out[-1][1]["reply_markup"]["inline_keyboard"][0][0]["text"]
    assert key.startswith("🗑")
    click(b, 1, key)
    assert "revised" in b.out[-1][1]["text"]


def test_removed_revoke_does_not_block_archive(b):
    setup(b)
    event(b)
    msg(b, 2, "/revoke")
    assert "Недоступно" in str(b.out[-1]) or "Unavailable" in str(b.out[-1])
    b.context(1)
    event(b, m=2)
    assert b.val("select count(*) from msgs where p=2") == 2


def test_gift_claim_and_refund(b):
    msg(b, 1, "/profile")
    click(b, 1, "🎁 Подарки")
    click(b, 1, "Подарить GOLD")
    g = b.one("select * from checkout_links join orders on oid=id where gift and days=30")
    pay = dict(invoice_payload=g["oid"], currency="XTR", total_amount=169)
    assert b.payment(1, pay)
    pay["telegram_payment_charge_id"] = "gift_paid"
    assert b.payment(1, pay)
    assert b.end(1) == 0
    msg(b, 2, "/start gold_" + g["claim"])
    assert not b.end(2)
    click(b, 2, "Claim GOLD")
    assert b.end(2) == now() + 30 * D
    msg(b, 4, "/start gold_" + g["claim"])
    assert "unavailable" in b.out[-1][1]["text"]
    assert not b.end(4)
    assert b.payment(1, pay, True)
    assert b.end(2) <= now()


def test_discount_wizard(b):
    msg(b, 3, "/admin")
    click(b, 3, "👥 Users")
    click(b, 3, "Discounts")
    for s in ["SUMMER", "10", "2", "30"]:
        msg(b, 3, s)
    click(b, 3, "Create")
    msg(b, 1, "/profile")
    click(b, 1, "Промокод")
    msg(b, 1, "summer")
    orders = list(b.q("select * from orders order by stars"))
    assert [r["stars"] for r in orders] == [62, 152, 899]
    with b.con.transaction():
        for i, row in enumerate(orders):
            assert b.payment(
                1, dict(invoice_payload=row["id"], currency="XTR", total_amount=row["stars"])
            ) == (i == 0)
    assert b.val("select remaining from discounts") == 1


def test_v20_navigation(b):
    msg(b, 1, "/start")
    click(b, 1, "▶️ Демонстрация работы бота")
    assert b.out[-1][0] == "sendVideo"
    assert b.val("select days from referral") == 0
    msg(b, 1, "/premium")
    msg(b, 1, "/premium")
    assert b.val("select count(*) from orders") == 3
    msg(b, 3, "/admin")
    click(b, 3, "⚙ System")
    click(b, 3, "Versions")
    click(b, 3, "Restore v19 interface")
    msg(b, 1, "/premium")
    assert (
        json.loads(b.out[-1][1]["reply_markup"])["inline_keyboard"][0][0]["url"]
        == "https://t.me/$test_invoice"
    )
    assert b.val("select count(*) from orders") == 3
    b.context(3)
    b.manage("switch", 20)
    assert not b.classic


def test_handle_and_alert(b):
    b.update(
        {
            "update_id": next(b.ids),
            "message": {
                "from": {"id": 1, "username": "Example"},
                "chat": {"type": "private", "id": 1},
                "text": "/profile",
            },
        }
    )
    b.context(3)
    b.wizard("search", "@EXAMPLE")
    assert "User · 1" in b.out[-1][1]["text"]
    b.alert("wallet", "offline")
    b.alert("wallet", "offline")
    assert b.val("select count(*) from jobs where u=3") == 1


def test_fields20(b):
    msg(b, 3, "/admin")
    click(b, 3, "⭐ Plans")
    click(b, 3, "Add plan")
    msg(b, 3, "Плюс")
    msg(b, 3, "Plus")
    click(b, 3, "7")
    msg(b, 3, "10")
    click(b, 3, "Confirm")
    assert b.val("select stars from plans where en='Plus'") == 10


def test_v20_media_edit(b):
    b.context(1)
    b.edit_id = 90
    b.photo = True
    b.show("demo")
    assert b.out[-1][0] == "editMessageMedia"
    assert b.out[-1][1]["message_id"] == 90
    b.show("home")
    assert b.out[-1][0] == "editMessageMedia"
    b.show("premium")
    assert b.out[-1][0] == "editMessageMedia"


def test_v20_labels(b):
    b.context(3)
    b.manage("label_save", "ru", "🔗 Подключить|🔗 Connect", "Подключить Toplyte")
    msg(b, 1, "/start")
    assert (
        json.loads(b.out[-1][1]["reply_markup"])["inline_keyboard"][0][0]["text"]
        == "Подключить Toplyte"
    )


def test_invoice_reuse_scoped_and_stale_price(b):
    def make(method, **kw):
        return "https://t.me/$" + kw["payload"]

    b.pay_send = make
    plan = b.one("select * from plans where days=30")
    first = b.invoice_url(plan)
    assert first == b.invoice_url(plan)
    assert first != b.invoice_url(plan, gift=True)
    b.context(2)
    assert first != b.invoice_url(plan)
    pay = dict(invoice_payload=first.split("$")[1], currency="XTR", total_amount=169)
    assert not b.payment(2, pay)
    b.q("update plans set stars=170 where days=30")
    assert not b.payment(1, pay)


@pytest.mark.parametrize("version", [19, 20])
def test_silent_connection(b, version):
    b.q("update interface_version set version=%s", version)
    b.out.clear()
    link(b)
    assert not b.work()
    b.job(1, ["home"], "1")
    assert b.work()
    assert not b.out
    for cmd in ("/profile", "/start"):
        msg(b, 1, cmd)
        method, opts = b.out[-1]
        assert method == "sendMessage"
        assert "Личный кабинет" in opts["text"]
        assert "Подключить" not in str(opts)
    link(b, on=False)
    b.work()
    msg(b, 1, "/start")
    assert "Подключить" in b.out[-1][1]["caption"]


def test_subscription_cycles(b):
    from main import receive_payment

    msg(b, 1, "/premium")
    p = dict(
        currency="XTR",
        total_amount=169,
        invoice_payload=next(x["payload"] for m, x in b.out if x.get("subscription_period")),
    )
    assert receive_payment(b, ["check", 1, p])
    for n in (1, 2):
        data = dict(
            p, recurring=True, telegram_payment_charge_id="tx" + str(n), until_t=now() + 30 * D * n
        )
        assert receive_payment(b, ["paid", 1, data])
        assert receive_payment(b, ["paid", 1, data])
        assert b.end(1) == now() + 30 * D * n
    assert b.has_subscription(1)
    assert receive_payment(b, ["refund", 1, dict(p, telegram_payment_charge_id="tx2")])
    assert b.end(1) == now() + 30 * D


def test_team22(b):
    msg(b, 3, "/admin")
    click(b, 3, "More ›")
    click(b, 3, "👤 Team")
    click(b, 3, "Add administrator")
    msg(b, 3, "2")
    click(b, 3, "Support")
    msg(b, 2, "/admin")
    assert "Support" in str(b.out[-1])
    b.panel("trial_save", 99)
    assert b.val("select trial_days from bot_preferences") == 3
    b.panel("role", 1, "manager")
    assert not b.val("select 1 from team where u=1")
    b.context(3)
    b.panel("trial_save", 5)
    setup(b)
    assert b.end(1) == now() + 5 * D
    b.context(3)
    b.panel("trial_save", 0)
    setup(b, 2)
    assert not b.end(2)
    assert b.end(1) == now() + 5 * D


def test_schedule22(b):
    msg(b, 3, "/admin")
    click(b, 3, "More ›")
    click(b, 3, "📣 Campaigns")
    click(b, 3, "Create template")
    msg(b, 3, "Welcome")
    msg(b, 3, "Hello all")
    click(b, 3, "Welcome")
    click(b, 3, "Send to everyone")
    click(b, 3, "Confirm")
    b.tick()
    b.tick()
    assert b.val("select count(*) from jobs") == 3
    b.out.clear()
    while b.work():
        pass
    assert {kw["chat_id"] for _, kw in b.out if "Hello all" in kw.get("text", "")} == {1, 2, 3}
    b.context(3)
    b.panel("schedule_save", "repeated", now() + 60, D)
    b.clock[0] += 61
    b.tick()
    assert b.val("select count(*) from jobs") == 3
    assert b.val("select max(due) from planned") == now() + D - 1


def test_group_deletion_uses_one_card(b):
    from archive import highlight

    assert highlight("В семь?", "В восемь?") == ("В <s>семь</s>?", "В <b>восемь</b>?")
    setup(b)
    event(b, text="one")
    event(b, m=2, text="two")
    event(b, "deleted_business_messages", message_ids=[1, 2])
    b.clock[0] += 5
    b.out.clear()
    while b.work():
        pass
    assert len(b.out) == 1 and b.out[0][1]["text"].count("<blockquote>") == 2
    assert b.val("select count(*) from events") == 4


def test_peer22(b):
    setup(b)
    event(b, text="secret")
    event(b, m=2, chat={"id": 5, "type": "private", "first_name": "Ivan"}, **{"from": {"id": 5}})
    msg(b, 1, "/history")
    click(b, 1, "Найти собеседника")
    msg(b, 1, "ivan")
    title = b.out[-1][1]["reply_markup"]["inline_keyboard"][0][0]["text"]
    assert title.startswith("Ivan")
    click(b, 1, title)
    assert "secret" not in str(b.out[-1])
    msg(b, 1, "/stats")
    click(b, 1, "Отчёт по воскресеньям")
    assert b.val("select u from weekly") == 1


def test_reconnect_alert(b):
    setup(b)
    end = b.end(1)
    for _ in range(4):
        link(b, on=False)
        link(b)
    assert b.end(1) == end
    assert b.val("select count(*) from alerts where k='trial_reconnect'") == 1


def test_single_schedule(b):
    b.context(3)
    b.panel("repeat", "Hello", "01.01.2030 11:00", now() + 600)
    click(b, 3, "Daily")
    b.panel("schedule_save", "Hello", now() + 600, 7 * D, b.val("select confirmation from planned"))
    assert b.val("select count(*) from planned") == 1
    assert b.val("select period from planned") == D


def test_gold_invoice_cache(b):
    plan = b.one("select * from plans where days=30")
    b.gold_title = False
    assert b.invoice_url(plan, recurring=True)
    b.gold_title = True
    assert b.invoice_url(plan, recurring=True)
    assert b.invoice_url(plan, recurring=True)
    assert [kw["title"] for k, kw in b.out if k == "createInvoiceLink"] == [
        "Toplyte PRIME · Месяц",
        "Toplyte GOLD · Месяц",
    ]


def test_compact_admin_panel(b):
    b.q("update users set lang='ru' where u=3")
    b.out.clear()
    msg(b, 3, "/admin")
    assert len(b.out) == 1
    kb = b.out[-1][1]["reply_markup"]
    assert kb["resize_keyboard"]
    assert kb["one_time_keyboard"] is False
    assert kb["is_persistent"] is False
    assert [len(row) for row in kb["keyboard"]] == [2, 2, 2, 1]
    click(b, 3, "Ещё ›")
    assert "Оформление" in str(b.out[-1])
    assert "inline_keyboard" in b.out[-1][1]["reply_markup"]
    click(b, 3, "‹ Назад", 45)
    assert b.out[-1][1]["reply_markup"] == kb
    click(b, 3, "Ещё ›")
    click(b, 3, "▴ Свернуть", 46)
    assert b.out[-1][0] == "editMessageText" and b.out[-1][1]["message_id"] == 46
    click(b, 3, "▾ Открыть панель", 46)
    assert b.out[-1][1]["reply_markup"] == kb
    b.alert("release_manual", "Обновления: нужна ручная установка.")
    b.work()
    assert "ручная установка" in b.out[-1][1]["text"]
    assert set(b.out[-1][1]["reply_markup"]) == {"inline_keyboard"}
    assert not any(kw.get("reply_markup", {}).get("remove_keyboard") for _, kw in b.out)
    msg(b, 3, "⌨ Скрыть панель")
    assert b.out[-1][1]["reply_markup"] == {"remove_keyboard": True}
    msg(b, 1, "/admin")
    assert "Подарить GOLD" not in str(b.out[-1])
    msg(b, 1, "↻ Обновить бота")
    assert not b.val("select 1 from release_request")
    b.q("insert into team values(2,'manager')")
    msg(b, 2, "/admin")
    assert "Campaigns" in str(b.out[-1]) and "Update bot" not in str(b.out[-1])
    b.q("delete from team where u=2")
    click(b, 2, "📣 Campaigns")
    assert "New message" not in str(b.out[-1])


def test_directory(b):
    b.update(
        {
            "update_id": next(b.ids),
            "message": {
                "chat": {"id": 1, "type": "private"},
                "from": {"id": 1, "username": "Sample_User"},
                "text": "/profile",
            },
        }
    )
    assert b"Sample_User" not in b.val("select username from handles where u=1")
    b.q("insert into handles(u,digest) values(2,%s)", b.handle_key("older"))
    send = b.send
    b.send = lambda m, **kw: {"username": "older"} if m == "getChat" else send(m, **kw)
    msg(b, 3, "/admin")
    click(b, 3, "👥 Users")
    text = b.out[-1][1]["text"]
    assert "1 · @Sample_User" in text and "2 · @older" in text and "3 · no username" in text
    msg(b, 1, "👥 Users")
    assert "@older" not in str(b.out[-1])
    msg(b, 3, "👥 Audience")
    assert "1 · no username" in b.out[-1][1]["text"]
    b.q(
        "insert into users(u,lang,joined,code) select i,'en',0,i::text from generate_series(4,28) i"
    )
    msg(b, 3, "👥 Users")
    assert "1 / 2" in b.out[-1][1]["text"]
    click(b, 3, "→")
    assert "2 / 2" in b.out[-1][1]["text"]
    click(b, 3, "←")
    click(b, 3, "🔎 Search")
    msg(b, 3, "@older")
    assert "User · 2" in str(b.out[-1])


def test_removed_commands_are_unavailable(b):
    from ui import MENU, PUBLIC

    setup(b)
    removed = (
        "privacy",
        "policy",
        "media_policy",
        "media_mode",
        "media_days",
        "delete_media",
        "delete_data",
        "erase",
        "revoke",
    )
    assert not set(removed) & set(PUBLIC)
    assert not set(removed) & set(MENU)
    for cmd in removed:
        msg(b, 1, "/" + cmd)
        assert "Недоступно" in str(b.out[-1]) or "Unavailable" in str(b.out[-1])


def test_change_notices_ignore_own_messages_and_disconnected_links(b):
    setup(b)
    owner_msg(b, 1)
    event(b, "edited_business_message", text="Мой текст", edit_date=now(), **{"from": {"id": 1}})
    event(b, "deleted_business_messages", message_ids=[1])
    assert not b.val("select count(*) from jobs where c='1'")
    event(b, m=2)
    event(b, "deleted_business_messages", message_ids=[2])
    assert b.val("select count(*) from jobs where c='1'") == 1
    link(b, on=False)
    b.out.clear()
    b.clock[0] += 5
    while b.work():
        pass
    assert "Альфа" not in str(b.out)


def test_change_notice_rechecks_access_at_delivery(b):
    setup(b)
    event(b, text="private original")
    event(b, "edited_business_message", text="private revision", edit_date=now())
    b.clock[0] += 4 * D
    b.out.clear()
    assert b.work()
    assert "GOLD" in str(b.out) and "private" not in str(b.out)
