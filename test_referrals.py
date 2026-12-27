"""Owner-only account cards and direct referral attribution."""

from core import D, enc, now
from test_bot import click, link, msg

pytest_plugins = ["test_bot"]


def test_referral_cards(b):
    b.q("update referral set days=4,cap=10,trigger_name='connect'")
    msg(b, 4, "/start ref_" + b.user(1)["code"])
    link(b, 4)
    b.q("insert into handles values(4,%s,%s)", b.handle_key("Invitee"), enc("Invitee"))
    msg(b, 5, "/start ref_" + b.user(1)["code"])
    msg(b, 5, "/start ref_" + b.user(2)["code"])
    link(b, 5)
    link(b, 5, False)
    b.q("update grants set revoked=%s where id='ref5'", now())
    msg(b, 6, "/start ref_" + b.user(4)["code"])
    b.q(
        "insert into payments values ('private1',null,4,50,%s,null),('private2',null,4,30,%s,null),('private3',null,5,10,%s,%s)",
        now(),
        now(),
        now(),
        now(),
    )
    b.q("insert into tickets(u,body,t) values(4,%s,%s)", enc("private ticket"), now())
    b.q("update referral set days=0")
    msg(b, 3, "👥 Users")
    assert "1 · no username · 👥 2" in b.out[-1][1]["text"]
    click(b, 3, "6")
    text = b.out[-1][1]["text"]
    assert "User · 1" in text and "Invited · 2" in text
    assert "Ever connected · 2 · Paid · 1" in text
    assert "Referral bonus · 4 days" in text
    click(b, 3, "👥 Invitees")
    text = b.out[-1][1]["text"]
    assert "1. 5 · no username" in text and "disconnected · no payment · bonus revoked" in text
    assert "2. 4 · @Invitee" in text and "connected · paid · +4 days" in text
    assert "6 · no username" not in text
    click(b, 3, "2")
    text = b.out[-1][1]["text"]
    assert "User · 4 · @Invitee" in text and "Invited by · 1" in text
    assert "Open tickets · 1" in text and "private" not in text
    assert "Non-refunded payments · 2 · 80 ⭐" in text and "Invited · 1" in text
    click(b, 3, "👤 Invited by")
    assert "User · 1" in b.out[-1][1]["text"]


def test_invitee_pages_and_search(b):
    b.q("update users set lang='ru' where u=3")
    b.q("insert into users(u,sponsor,joined) select i,1,%s from generate_series(11,20) i", now())
    b.q("update users set blocked=true, muted=true where u=11")
    b.q("insert into restrictions values(11,%s)", now() + D)
    msg(b, 3, "/admin")
    click(b, 3, "👥 Пользователи")
    click(b, 3, "🔎 Найти")
    msg(b, 3, "1")
    click(b, 3, "👥 Кого пригласил")
    assert "1 / 2" in b.out[-1][1]["text"] and "1. 20 ·" in b.out[-1][1]["text"]
    click(b, 3, "→")
    assert "2 / 2" in b.out[-1][1]["text"]
    click(b, 3, "2")
    text = b.out[-1][1]["text"]
    assert "Пользователь · 11" in text and "Заблокирован до" in text
    assert "Уведомления приостановлены" in text
    assert "Отправлено сегодня (МСК) · 0" in text
    b.clock[0] += 60
    click(b, 3, "🔄 Обновить")
    click(b, 3, "‹ Назад")
    assert "2 / 2" in b.out[-1][1]["text"]
    click(b, 3, "←")
    assert "1 / 2" in b.out[-1][1]["text"]
    click(b, 3, "1")
    click(b, 3, "👥 Кого пригласил")
    assert "никто не зарегистрировался" in b.out[-1][1]["text"]


def test_referral_access(b):
    b.q("insert into team values(2,'manager')")
    b.q(
        "insert into handles values(3,%s,%s)", b.handle_key("PrivateProfile"), enc("PrivateProfile")
    )
    for uid in [1, 2]:
        b.context(uid)
        b.out.clear()
        b.panel("person", 3)
        b.panel("invitees", 3, 0, 0)
        b.wizard("search", "3")
        assert "PrivateProfile" not in str(b.out) and "Invitees" not in str(b.out)
        assert "Sent today" not in str(b.out) and "Отправлено сегодня" not in str(b.out)


def combined(b):
    b.context(3)
    b.manage("commit", "referral", "2/0/combined")


def purchase(b, uid, charge):
    payload = dict(
        invoice_payload="order-" + charge,
        telegram_payment_charge_id=charge,
        total_amount=30,
        currency="XTR",
    )
    with b.con.transaction():
        b.q(
            "insert into orders(id,u,days,stars,status) values(%s,%s,7,30,'checked')",
            payload["invoice_payload"],
            uid,
        )
        assert b.payment(uid, payload)
        assert not b.payment(uid, payload)
    return payload


def test_combined_setup_and_notices(b):
    msg(b, 3, "👥 Users")
    click(b, 3, "Referrals")
    click(b, 3, "🎁 Combined mode")
    assert "First payment: +7" in b.out[-1][1]["text"]
    assert b.val("select days from referral") == 0
    click(b, 3, "Confirm")
    assert b.val("select trigger_name from referral") == "combined"
    msg(b, 4, "/start ref_" + b.user(1)["code"])
    assert not b.end(1) and not b.end(4)
    link(b, 4)
    link(b, 4, False)
    link(b, 4)
    assert b.end(4) == now() + 4 * D and b.end(1) == now() + 2 * D
    purchase(b, 4, "first")
    purchase(b, 4, "repeat")
    assert b.end(1) == now() + 9 * D
    b.out.clear()
    while b.work():
        pass
    notices = [
        kw
        for method, kw in b.out
        if method == "sendMessage"
        and ("🎁 Бонус GOLD" in kw.get("text", "") or "🎁 GOLD bonus" in kw.get("text", ""))
    ]
    assert [r["chat_id"] for r in notices] == [1, 4, 1]
    assert (
        "+2 дн." in notices[0]["text"]
        and "+1 day" in notices[1]["text"]
        and "+7 дн." in notices[2]["text"]
    )
    msg(b, 1, "/ref")
    assert "1/10" in b.out[-1][1]["text"] and "Бонусных дней   9" in b.out[-1][1]["text"]
    b.context(3)
    b.panel("invitees", 1, 0, 0)
    assert "connected · paid · +9 days" in b.out[-1][1]["text"]


def test_milestones_refunds_and_mode_changes(b):
    combined(b)
    bills = {}
    for uid in range(10, 30):
        msg(b, uid, "/start ref_" + b.user(1)["code"])
        bills[uid] = purchase(b, uid, f"charge{uid}")
        count = uid - 9
        assert b.end(1) == now() + (count * 7 + count // 10 * 30) * D
    b.context(3)
    b.manage("commit", "referral", "0/0/pay")
    with b.con.transaction():
        assert b.payment(15, bills[15], True)
        assert not b.payment(15, bills[15], True)
    assert b.end(1) == now() + (19 * 7 + 30) * D
    assert b.referral_totals(1)["qualified"] == 19
    combined(b)
    purchase(b, 15, "repaid")
    assert b.referral_totals(1)["qualified"] == 19
    msg(b, 30, "/start ref_" + b.user(1)["code"])
    purchase(b, 30, "new")
    assert b.end(1) == now() + (20 * 7 + 60) * D
    assert b.val("select count(*) from grants where id like 'ref:tier:%%'") == 2


def test_leaderboard_and_legacy_rewards(b):
    b.context(3)
    b.manage("commit", "referral", "4/10/connect")
    msg(b, 4, "/start ref_" + b.user(1)["code"])
    link(b, 4)
    combined(b)
    bill = purchase(b, 4, "one")
    assert b.end(1) == now() + 11 * D
    msg(b, 5, "/start ref_" + b.user(2)["code"])
    msg(b, 6, "/start ref_" + b.user(2)["code"])
    purchase(b, 5, "two")
    purchase(b, 5, "three")
    b.context(3)
    b.panel("ref_leaders")
    text = b.out[-1][1]["text"]
    assert "1. 1 ·" in text and "1 / 1 / 1 · +11 days" in text and "1 / 0 / 2" in text
    click(b, 3, "1")
    assert "User · 1" in b.out[-1][1]["text"]
    click(b, 3, "‹ Back")
    assert "Top 10 inviters" in b.out[-1][1]["text"]
    with b.con.transaction():
        assert b.payment(4, bill, True)
    assert b.end(1) == now() + 4 * D
    b.panel("ref_leaders")
    assert "1. 2 ·" in b.out[-1][1]["text"]
    b.q("insert into team values(2,'manager')")
    b.context(2)
    b.panel("ref_leaders")
    assert "Top 10 inviters" not in str(b.out[-1])


def test_simultaneous_first_payments_cross_one_threshold(b):
    from concurrent.futures import ThreadPoolExecutor

    from core import db
    from main import Bot, receive_payment
    from test_wallet122 import packet

    combined(b)
    for uid in range(10, 21):
        msg(b, uid, "/start ref_" + b.user(1)["code"])
    for uid in range(10, 19):
        purchase(b, uid, f"first{uid}")
    payments = [["paid", uid, packet(b, uid, uid)] for uid in (19, 20)]

    def deliver(data):
        with db() as con:
            return receive_payment(Bot(con, "test"), data)

    with ThreadPoolExecutor(2) as pool:
        assert all(pool.map(deliver, payments))
    assert b.end(1) == now() + (11 * 7 + 30) * D
    assert b.referral_totals(1)["qualified"] == 11
    with b.con.transaction():
        assert b.payment(19, payments[0][2], True)
    assert b.end(1) == now() + (10 * 7 + 30) * D


def test_switch_does_not_repay_after_refund(b):
    combined(b)
    msg(b, 4, "/start ref_" + b.user(1)["code"])
    link(b, 4)
    bill = purchase(b, 4, "one")
    with b.con.transaction():
        assert b.payment(4, bill, True)
    b.context(3)
    b.manage("commit", "referral", "5/10/pay")
    purchase(b, 4, "two")
    assert b.end(1) == now() + 2 * D
