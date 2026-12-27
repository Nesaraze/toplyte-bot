"""Keyword alerts, storage/backup panels and the daily digest."""

from types import SimpleNamespace

from core import dec
from test_bot import click, event, msg, setup

pytest_plugins = ["test_bot"]


def test_keyword_panel_add_and_remove(b):
    setup(b)
    msg(b, 3, "/keywords")
    assert "List" in str(b.out[-1]) or "Список" in str(b.out[-1])
    click(b, 3, "Add a word")
    msg(b, 3, "Цена")
    assert b.val("select word from keywords") == "цена"
    msg(b, 3, "/keywords")
    click(b, 3, "✕ цена")
    assert b.val("select count(*) from keywords") == 0


def test_keyword_scan_every_message_and_edit(b, monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "1,3")
    setup(b, 3)
    b.q("insert into keywords(u,word) values(3,'цена'),(1,'цена')")
    # event() also replays each update: only one job per matching word/update.
    event(b, u=3, text="ЦЕНА | цена")
    event(b, u=3, m=2, text="цена опять")
    event(b, u=3, m=3, chat={"id": 1, "type": "private"}, text="цена", **{"from": {"id": 1}})
    event(b, "edited_business_message", u=3, m=2, text="новая цена")
    assert b.val("select count(*) from jobs where u=1") == 0
    assert b.val("select count(*) from jobs where u=3 and c='3'") == 5  # includes edit notice
    b.out.clear()
    while b.work():
        pass
    hits = [kw["text"] for _, kw in b.out if "🔔" in kw.get("text", "")]
    assert len(hits) == 4 and "ЦЕНА | цена" in hits[0]
    assert not b.val("select count(*) from alerts where k like 'kw:%%'")


def test_group_and_channel_keywords(b, monkeypatch):
    from core import APIError

    b.q("insert into keywords(u,word) values(3,'цена')")

    def post(key="message", kind="group", **extra):
        update = {
            "update_id": next(b.ids),
            key: {
                "chat": {"type": kind, "id": -42, "title": "<shop>"},
                "caption": "x" * 300 + "ЦЕНА",
                **extra,
            },
        }
        b.update(update)
        b.update(update)

    b.out.clear()
    send = b.send

    def member(method, **kw):
        if method == "getChatMember":
            assert kw == dict(chat_id=-42, user_id=3)
            if status == "denied":
                raise APIError(403, 5)
            return {"status": status}
        return send(method, **kw)

    monkeypatch.setattr(b, "send", member)
    status = "member"
    post()
    post("edited_message", "supergroup")
    post("channel_post", "channel")
    post("edited_channel_post", "channel")
    post(has_protected_content=True)
    while b.work():
        pass
    assert len(b.out) == 4
    for _, kw in b.out:
        assert kw["chat_id"] == 3 and "&lt;shop&gt;" in kw["text"] and "ЦЕНА" in kw["text"]
    assert not b.val("select count(*) from msgs")
    for denied_status in ("left", "denied", "restricted"):
        status = denied_status
        post()
        assert b.work()
        assert len(b.out) == 4 and not b.user(3)["muted"]
    status = "member"
    post()
    b.q("delete from keywords")
    assert b.work() and len(b.out) == 4


def test_keyword_scan_ignores_untracked_words(b):
    setup(b)
    event(b, text="обычное сообщение")
    assert b.val("select count(*) from jobs") == 0


def test_commands_hidden_from_non_admin(b):
    setup(b)
    msg(b, 1, "/storage")
    assert "Storage" not in str(b.out[-1]) and "Хранилище" not in str(b.out[-1])
    msg(b, 1, "/backup")
    assert b.out[-1][0] != "sendDocument"
    msg(b, 1, "/keywords")
    assert "List" not in str(b.out[-1])


def test_storage_panel_reports_sizes(b):
    setup(b)
    msg(b, 3, "/storage")
    text = str(b.out[-1])
    assert "Storage" in text or "Хранилище" in text
    assert "Database tables" in text or "Таблицы БД" in text
    assert "Messages" in text or "Сообщений" in text


def test_backup_sends_pg_dump(b, monkeypatch):
    setup(b)

    def fake_run(*args, **kwargs):
        assert args[0][0] == "pg_dump"
        return SimpleNamespace(returncode=0, stdout=b"SQLDUMP", stderr=b"")

    monkeypatch.setattr("subprocess.run", fake_run)
    msg(b, 3, "/backup")
    method, kw = b.out[-1]
    assert method == "sendDocument"
    name, data, mime = kw["files"]["document"]
    assert data == b"SQLDUMP"
    assert name.endswith(".sql")


def test_daily_digest_fires_once_a_day(b, monkeypatch):
    setup(b)
    monkeypatch.setenv("DIGEST", "yes")
    b.clock[0] = 2003000000  # 21:33 UTC — past the 09:00 cutoff
    b.tick()
    assert b.val("select count(*) from alerts where k='daily_digest'") == 1
    action = dec(b.val("select action from jobs order by id desc limit 1"))
    assert action[0] == "alert"
    assert "За сутки" in action[1] or "Last 24h" in action[1]
    # The same day, the second tick stays quiet.
    b.clock[0] += 600
    b.tick()
    assert b.val("select count(*) from alerts where k='daily_digest'") == 1


def test_daily_digest_waits_for_morning(b, monkeypatch):
    setup(b)
    monkeypatch.setenv("DIGEST", "yes")
    b.clock[0] = 1800000000 - (1800000000 % 86400) + 8 * 3600  # 08:00 UTC
    assert b.clock[0] % 86400 < 9 * 3600
    b.tick()
    assert b.val("select count(*) from alerts where k='daily_digest'") == 0


def test_daily_outgoing_report(b):
    from core import D, day_start, now

    b.clock[0] = day_start(now()) + D - 1
    for uid in (1, 3):
        setup(b, uid)
    event(b, **{"from": {"id": 1}})
    b.clock[0] += 1
    for uid in (1, 3):
        event(b, u=uid, m=2, **{"from": {"id": uid}})
    event(b, m=3)  # incoming
    event(b, "edited_business_message", m=2, **{"from": {"id": 1}})
    event(b, "edited_business_message", m=4, **{"from": {"id": 1}})
    event(b, "deleted_business_messages", message_ids=[2])
    msg(b, 3, "📊 Reports")
    text = b.out[-1][1]["text"]
    assert "Today · 2\nYesterday · 1" in text and "Senders today · 2" in text
    assert "Альфа" not in text and text.count(" · 0") == 5
    b.context(3)
    b.panel("person", 2)
    assert "Sent today (Moscow time) · 0" in b.out[-1][1]["text"]
    b.panel("person", 1)
    assert "Sent today (Moscow time) · 1" in b.out[-1][1]["text"]
    event(b, m=5, **{"from": {"id": 1}})
    click(b, 3, "🔄 Refresh")
    assert "Sent today (Moscow time) · 2" in b.out[-1][1]["text"]
    assert "Альфа" not in b.out[-1][1]["text"]
    msg(b, 3, "📊 Reports")
    click(b, 3, "🔄 Refresh")
    assert "Today · 3" in b.out[-1][1]["text"]
    b.q("insert into team values(1,'manager'),(2,'support')")
    b.context(1)
    b.panel("reports")
    assert "Сегодня · 3\nВчера · 1" in b.out[-1][1]["text"]
    b.context(2)
    b.panel("reports")
    assert "Senders today" not in str(b.out[-1])
