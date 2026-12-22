"""Offline behavior checks: real export method, SQLite and synthetic data only."""

import ast
import json
import sqlite3
import unittest
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

tree = ast.parse(Path(__file__).with_name("archive.py").read_text())
cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Archive")
nodes = [
    n
    for n in cls.body
    if isinstance(n, ast.FunctionDef) and n.name in ("export_ui", "send_export_parts")
]


class TransportError(Exception):
    pass


ns = {
    "json": json,
    "now": lambda: 10,
    "date": str,
    "dec": lambda x: x,
    "EXPORT_PART_BYTES": 8_000_000,
    "APIError": TransportError,
    "HTTPError": TransportError,
}
exec(compile(ast.Module(body=nodes, type_ignores=[]), "archive.py", "exec"), ns)


class Cursor:
    def __init__(self, db):
        self.cursor = db.cursor()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.cursor.close()

    def __iter__(self):
        return iter(self.cursor)

    def execute(self, query, args):
        self.cursor.execute(query.replace("%s", "?"), args)


class Bot:
    export_ui = ns["export_ui"]
    send_export_parts = ns["send_export_parts"]
    u = 3
    c = "owner-link"
    enabled = True

    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            create table msgs(id,u,c,p,m,t,expiry,author,who);
            create table events(id,msg,k,ts,body,media);
            create table pending_deletes(u,c,p,m);
            create table archive_preferences(p,mode);
        """)
        self.sent = []
        self.replies = []
        self.con = self
        self.calls = 0

    def message(self, i, body, u=3, c="owner-link", p=8, expiry=99, ts=1, media=None):
        self.db.execute(
            "insert into msgs values(?,?,?,?,?,?,?,?,?)",
            (i, u, c, p, i, ts, expiry, p, "Test contact"),
        )
        self.db.execute("insert into events values(?,?,?,?,?,?)", (i, i, "new", ts, body, media))

    def q(self, sql, *args):
        self.calls += 1
        if sql.startswith("select pg_advisory_xact_lock"):
            return []
        return self.db.execute(sql.replace("%s", "?"), args)

    def cursor(self, name):
        return Cursor(self.db)

    def send(self, method, **kw):
        self.sent.append((method, kw))

    def permanent(self, u):
        return u == 3

    def allowed(self, u):
        return self.enabled

    def link(self, u):
        return self.c

    def person(self, x):
        return x

    def pretty(self, stamp, short):
        return stamp

    def tr(self, s):
        return s.split("|")[0]

    def say(self, s, buttons=(), **kw):
        self.replies.append(s)
        return buttons

    def show(self, s):
        return s


class ExportTests(unittest.TestCase):
    def setUp(self):
        ns["EXPORT_PART_BYTES"] = 8_000_000
        self.bot = Bot()
        self.bot.message(1, "original")
        self.bot.db.execute("insert into events values(20,1,'edit',2,'Последний текст',null)")
        self.bot.message(2, "deleted")
        self.bot.db.execute("insert into events values(21,2,'del',null,null,null)")
        self.bot.message(3, "expired", expiry=10)
        self.bot.message(4, "foreign owner", u=4)
        self.bot.message(5, "old link", c="replaced")
        self.bot.message(6, "other contact", p=9)
        self.bot.message(7, "attachment", media="ref")
        self.bot.message(8, "pending delete")
        self.bot.db.execute("insert into pending_deletes values(3,'owner-link',8,8)")
        self.bot.message(9, "opted out", p=10)
        self.bot.db.execute("insert into archive_preferences values(10,'deny')")

    def test_select_contact_and_both_formats(self):
        menu = self.bot.export_ui("export")
        self.assertEqual({action[1] for _, action in menu}, {8, 9, 10})
        formats = self.bot.export_ui("export_chat", 8, self.bot.c)
        self.assertEqual([label for label, _ in formats], ["TXT", "JSON"])
        for _, act in formats:
            self.bot.export_ui(*act)
        for method, kw in self.bot.sent:
            name, body = kw["files"]["document"]
            self.assertEqual((method, kw["chat_id"]), ("sendDocument", 3))
            value = body.decode()
            self.assertIn("Последний текст", value)
            for excluded in (
                "original",
                "deleted",
                "expired",
                "foreign owner",
                "old link",
                "other contact",
                "attachment",
                "pending delete",
            ):
                self.assertNotIn(excluded, value)
            if name.endswith(".json"):
                self.assertEqual(json.loads(body)["messages"][0]["sender"], "contact")

    def test_rejects_non_owner_and_bad_callback(self):
        for peer, link, fmt in (
            (0, self.bot.c, "txt"),
            (8, "replaced", "txt"),
            (8, self.bot.c, "html"),
        ):
            self.bot.export_ui("export_send", peer, link, fmt)
        self.bot.u = 4
        self.bot.export_ui("export_send", 8, self.bot.c, "json")
        self.assertEqual((self.bot.calls, self.bot.sent), (0, []))

    def test_deny_row_does_not_block_export_but_disconnect_does(self):
        self.bot.export_ui("export_chat", 10, self.bot.c)
        self.bot.export_ui("export_send", 10, self.bot.c, "json")
        self.assertEqual(len(self.bot.sent), 1)
        body = self.bot.sent[0][1]["files"]["document"][1].decode()
        self.assertIn("opted out", body)
        self.bot.c = None
        self.bot.export_ui("export_send", 10, "owner-link", "txt")
        self.assertEqual(len(self.bot.sent), 1)

    def test_all_messages_in_one_file_when_they_fit(self):
        for i in range(100, 650):
            self.bot.message(i, f"text {i}", ts=i)
        self.bot.export_ui("export_send", 8, self.bot.c, "json")
        self.assertEqual(len(self.bot.sent), 1)
        body = self.bot.sent[0][1]["files"]["document"][1]
        d = json.loads(body)
        self.assertTrue(d["final"])
        self.assertEqual(d["part"], 1)
        self.assertEqual(
            [r["text"] for r in d["messages"]],
            ["Последний текст"] + [f"text {i}" for i in range(100, 650)],
        )

    def test_multi_part_preserves_order_and_utf8_in_both_formats(self):
        ns["EXPORT_PART_BYTES"] = 290
        expected = ["Последний текст"] + [f"строка 🦷 {i}" for i in range(100, 123)]
        for i in range(100, 123):
            self.bot.message(i, f"строка 🦷 {i}", ts=i)
        for fmt in ("txt", "json"):
            self.bot.sent.clear()
            self.bot.export_ui("export_send", 8, self.bot.c, fmt)
            self.assertGreater(len(self.bot.sent), 1)
            out = []
            for part, (_method, kw) in enumerate(self.bot.sent, 1):
                name, body = kw["files"]["document"]
                self.assertEqual(name, f"toplyte-chat-{part:03d}.{fmt}")
                self.assertLessEqual(len(body), ns["EXPORT_PART_BYTES"])
                if fmt == "json":
                    value = json.loads(body)
                    self.assertEqual(value["part"], part)
                    self.assertEqual(value["final"], part == len(self.bot.sent))
                    out.extend(r["text"] for r in value["messages"])
                else:
                    for block in body.decode().strip().split("\n\n")[1:]:
                        out.append(block.split("\n", 1)[1])
            self.assertEqual(out, expected)

    def test_partial_delivery_not_reported_as_success(self):
        ns["EXPORT_PART_BYTES"] = 200
        for i in range(100, 108):
            self.bot.message(i, "Ж" * 50, ts=i)
        send = self.bot.send

        def fail_second(method, **kw):
            if self.bot.sent:
                raise TransportError
            send(method, **kw)

        self.bot.send = fail_second
        self.bot.export_ui("export_send", 8, self.bot.c, "json")
        self.assertEqual(len(self.bot.sent), 1)
        self.assertFalse(json.loads(self.bot.sent[0][1]["files"]["document"][1])["final"])
        self.assertIn("не образуют полный диалог", self.bot.replies[-1])


if __name__ == "__main__":
    unittest.main()
