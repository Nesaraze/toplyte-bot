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
