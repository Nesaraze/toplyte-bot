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


def test_keyword_scan_alerts_once_per_hour(b):
    setup(b)
    # Dialogs belong to user 1, so the tracked word is stored for u=1.
    b.q("insert into keywords(u,word) values(1,'цена')")
    event(b, text="Сколько стоит? ЦЕНА важна")
    jobs = b.val("select count(*) from jobs")
    assert jobs == 1
    action = dec(b.val("select action from jobs"))
    assert action[0] == "alert"
    assert "цена" in action[1]
    # A second match inside the dedup window must not spam admins.
    b.clock[0] += 60
    event(b, m=2, text="цена again")
    assert b.val("select count(*) from jobs") == 1
    # An hour later the alert fires again.
    b.clock[0] += 3700
    event(b, m=3, text="цена第三次")
    assert b.val("select count(*) from jobs") == 2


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
