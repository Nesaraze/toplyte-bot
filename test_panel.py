import hashlib
import hmac
import io
import json
from urllib.parse import urlencode

import pytest

import panel_server as panel
from core import D, enc, now
from test_bot import event, msg, setup

pytest_plugins = ["test_bot"]

OWNER = 3


@pytest.fixture
def config(b, monkeypatch):
    monkeypatch.setenv("PANEL_URL", "https://panel.example.org")
    monkeypatch.setenv("PANEL_OWNER_ID", str(OWNER))


def signed(uid=OWNER, age=0, query_id="123"):
    fields = dict(
        auth_date=str(now() - age),
        user=json.dumps({"id": uid, "first_name": "Мария"}),
        query_id=query_id,
    )
    secret = hmac.digest(b"WebAppData", b"test-token", "sha256")
    fields["hash"] = hmac.new(
        secret, "\n".join(k + "=" + v for k, v in sorted(fields.items())).encode(), hashlib.sha256
    ).hexdigest()
    return urlencode(fields)


def call(op="directory", uid=OWNER, status="200", ip="10.0.0.1", token=None, **args):
    body = json.dumps(dict(op=op, token=token or signed(uid), **args)).encode()
    env = dict(
        REQUEST_METHOD="POST",
        PATH_INFO="/api",
        CONTENT_LENGTH=str(len(body)),
        CONTENT_TYPE="application/json",
        HTTP_ORIGIN="https://panel.example.org",
        REMOTE_ADDR=ip,
        **{"wsgi.input": io.BytesIO(body)},
    )
    headers = []
    result = panel.application(env, lambda s, h: headers.extend([s, dict(h)]))[0]
    return headers[0], dict(headers[1]), result


def request(op="directory", status="200", **args):
    line, headers, result = call(op, status=status, **args)
    assert line.startswith(status), line
    assert headers["Cache-Control"] == "no-store"
    if status != "200" or op in ("media", "avatar", "export"):
        return result
    return json.loads(result)


def seed(b, u=1, p=2, m=1, text="Альфа", t=None, expiry=None, author=None, who="Собеседник"):
    """Write one archived message straight into the schema under test."""
    t = now() if t is None else t
    c = f"conn{u}"
    b.q(
        "insert into users(u,lang,joined,code) values(%s,'ru',%s,%s) on conflict do nothing",
        u,
        t,
        f"code{u}",
    )
    if not b.val("select 1 from links where u=%s and active", u):
        b.q("delete from links where u=%s", u)
        b.q("insert into links values(%s,%s,true,%s)", c, u, t)
    mid = b.one(
        "insert into msgs(u,c,p,m,t,expiry,author,who) values(%s,%s,%s,%s,%s,%s,%s,%s) returning id",
        u,
        c,
        p,
        m,
        t,
        expiry if expiry is not None else t + 30 * D,
        p if author is None else author,
        enc(who),
    )["id"]
    b.q(
        "insert into events(msg,k,ts,received,body) values(%s,'new',%s,%s,%s)",
        mid,
        t,
        t,
        enc(text),
    )
    return mid


def edit(b, mid, text, ts=None, kind="edit"):
    t = now() if ts is None else ts
    b.q(
        "insert into events(msg,k,ts,received,body) values(%s,%s,%s,%s,%s)",
        mid,
        kind,
        t,
        t,
        enc(text) if text is not None else None,
    )


def test_owner_login(b, config):
    b.context(OWNER)
    msg(b, OWNER, "/panel")
    assert (
        b.out[-1][1]["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"]
        == "https://panel.example.org"
    )
    assert panel.authorized(signed())
    for raw in (
        None,
        "",
        signed(1),
        signed(age=1800),
        signed(age=-2),
        signed() + "0",
        signed() + "&user=3",
    ):
        assert not panel.authorized(raw)
    request(uid=1, status="403")
    request("chats", u=2, uid=1, status="403")
    request("history", u=2, p="2", status="400")
    request("history", u=2, p=2, before=-1, status="400")


def test_panel_command_requires_owner_and_config(b, config, monkeypatch):
    msg(b, 1, "/panel")
    assert "web_app" not in str(b.out)
    b.out.clear()
    msg(b, OWNER, "/panel")
    assert b.out[-1][1]["reply_markup"]["inline_keyboard"][0][0]["web_app"]
    assert "Read only" in b.out[-1][1]["text"]
    setup(b, 2)
    monkeypatch.delenv("PANEL_URL")
    b.out.clear()
    msg(b, OWNER, "/panel")
    assert "not configured" in b.out[-1][1]["text"]
    monkeypatch.setenv("PANEL_URL", "https://panel.example.org")
    monkeypatch.setenv("PANEL_OWNER_ID", "999")
    b.out.clear()
    msg(b, OWNER, "/panel")
    assert "not configured" in b.out[-1][1]["text"]


def test_panel_entry_is_denied_to_other_admins(b, config, monkeypatch):
    import panel_access

    stub = type("Stub", (), {})()
    stub.u = 7
    stub.permanent = lambda uid: True
    stub.tr = lambda s: s
    sent = []
    stub.say = lambda text, **kw: sent.append(("say", text))
    stub.send = lambda method, **kw: sent.append((method, kw))
    panel_access.panel(stub, [])
    assert sent[0] == ("say", "Нет доступа|Not allowed")


def test_forwarded_panel_command_is_ignored(b, config):
    msg(b, OWNER, "/panel")
    assert b.out[-1][1]["reply_markup"]["inline_keyboard"][0][0]["web_app"]
    b.out.clear()
    event(b, u=OWNER, text="/panel")
    assert not any(m == "sendMessage" for m, _ in b.out)


def test_every_account_is_visible(b, config):
    seed(b, u=1, text="Альфа")
    seed(b, u=2, p=7, m=5, text="Бета")
    accounts = {a["u"]: a for a in request()}
    assert set(accounts) >= {1, 2, OWNER}
    assert accounts[1]["name"] == "ID 1" and accounts[1]["chats"] == 1
    assert accounts[1]["sent"] == 0 and accounts[1]["connected"] is True
    assert accounts[2]["chats"] == 1
    chats = request("chats", u=1)
    assert chats["total"] == 1 and not chats["more"]
    assert chats["items"][0]["name"] == "Собеседник"
    assert chats["items"][0]["n"] == 1 and chats["items"][0]["text"] == "Альфа"
    assert request("chats", u=2)["items"][0]["p"] == 7
    assert request("chats", u=2)["items"][0]["text"] == "Бета"
    request("chats", u=999, status="404")
    request("chats", u="1", status="400")
    request("chats", u=0, status="400")


def test_outgoing_today_is_counted(b, config):
    seed(b, u=1, m=1, text="исходящее", author=1)
    seed(b, u=1, m=2, text="входящее", author=2)
    seed(b, u=1, m=3, text="вчера", author=1, t=now() - D)
    row = next(a for a in request() if a["u"] == 1)
    assert row["sent"] == 1 and row["chats"] == 1


def test_history_and_versions(b, config, monkeypatch):
    first = seed(b, text="Первое")
    edit(b, first, "edited", ts=now())
    edit(b, first, None, ts=now(), kind="del")
    second = seed(b, m=2, text="Второе")
    monkeypatch.setattr(panel, "PAGE", 1)
    page = request("history", u=1, p=2)
    assert page["more"] and page["items"][0]["id"] == second
    last = request("history", u=1, p=2, before=second)
    assert not last["more"]
    old = last["items"][0]
    assert old["id"] == first and old["text"] == "edited" and old["edited"] and old["deleted"]
    assert not request("history", u=1, p=9)["items"]
    assert not request("chats", u=1)["items"][0]["text"].startswith("Первое")
    b.q("update msgs set expiry=%s", now())
    assert not request("chats", u=1)["items"]
    assert not request("history", u=1, p=2)["items"]


def test_history_ignores_broken_ciphertext(b, config):
    mid = seed(b, text="Текст")
    b.q("update msgs set who=%s where id=%s", b"not-a-token", mid)
    b.q("update events set body=%s where msg=%s", b"broken", mid)
    assert request("history", u=1, p=2)["items"][0]["text"] == ""
    assert request("chats", u=1)["items"][0]["name"] == "ID 2"


def test_search_scans_everything_and_paginates(b, config, monkeypatch):
    base = now()
    a = seed(b, u=1, m=1, text="секретная встреча", t=base)
    seed(b, u=1, m=2, text="обычное", t=base + 1)
    c = seed(b, u=1, m=3, text="правка секретная", t=base + 2)
    edit(b, c, "правка секретная", ts=base + 2)
    d = seed(b, u=2, p=7, m=7, text="СЕКРЕТНАЯ у другого", t=base + 3)
    edit(b, d, None, ts=base + 3, kind="del")
    hits = request("search", q="  секрет  ")
    assert {h["text"] for h in hits["items"]} == {
        "секретная встреча",
        "правка секретная",
        "СЕКРЕТНАЯ у другого",
    }
    assert {h["u"] for h in hits["items"]} == {1, 2}
    assert {h["account"] for h in hits["items"]} == {"ID 1", "ID 2"}
    monkeypatch.setattr(panel, "SEARCH_PAGE", 1)
    pages, cursor = [], None
    while True:
        page = request("search", q="секрет", **({"after": cursor} if cursor else {}))
        pages.append(page)
        assert len(page["items"]) <= 1
        if not page["more"]:
            break
        cursor = page["after"]
        assert cursor
    assert len(pages) == 4 and [len(p["items"]) for p in pages[:3]] == [1, 1, 1]
    assert pages[-1]["items"] == [] and pages[-1]["after"] is None
    assert {h["text"] for p in pages for h in p["items"]} == {
        "секретная встреча",
        "правка секретная",
        "СЕКРЕТНАЯ у другого",
    }
    assert {h["u"] for h in request("search", q="секрет", u=1)["items"]} == {1}
    assert {h["p"] for h in request("search", q="секрет", p=7)["items"]} == {7}
    assert not request("search", q="секрет", kind="photo")["items"]
    deleted = request("search", q="СЕКРЕТНАЯ", kind="deleted")
    assert [h["deleted"] for h in deleted["items"]] == [True]
    assert [h["edited"] for h in request("search", q="правка", kind="edited")["items"]] == [True]
    assert request("search", q="секрет", lo=base, hi=base + 1)["items"]
    window = request("search", q="секрет", lo=base + 1, hi=base + 100)["items"]
    assert {h["t"] for h in window} == {base + 3}
    # Each message is matched once: the edit replaced the original text.
    assert [h["text"] for h in request("search", q="секрет", u=1, p=2)["items"]] == [
        "правка секретная"
    ]
    assert not request("search", q="секрет", lo=base + 5, hi=base + 100)["items"]
    for bad in ({"q": ""}, {"q": "x" * 201}, {"q": "секрет", "kind": "bad"}):
        request("search", **bad, status="400")
    request("search", q="секрет", after=[1], status="400")
    request("search", q="секрет", after=[0, 0], status="400")
    assert request("search", q="секрет", kind="video")["items"] == []
    assert a and c and d


def test_search_is_bounded_by_scan_size(b, config, monkeypatch):
    base = now()
    for m in range(1, 6):
        seed(b, m=m, text="слово" if m == 1 else f"текст {m}", t=base + m)
    monkeypatch.setattr(panel, "SEARCH_SCAN", 2)
    page = request("search", q="слово")
    assert page["more"] and not page["items"] and page["after"]
    nxt = request("search", q="слово", after=page["after"])
    assert nxt["more"] and not nxt["items"] and nxt["after"]
    seen = request("search", q="слово", after=nxt["after"])
    assert [h["text"] for h in seen["items"]] == ["слово"] and not seen["more"]


def test_protected_media_is_hidden(b, config, monkeypatch):
    mid = seed(b, text="")
    b.q(
        "update events set media=%s where msg=%s",
        enc(["photo", "ref", False]),
        mid,
    )
    assert request("history", u=1, p=2)["items"][0]["kind"] == "photo"
    assert not request("history", u=1, p=2)["items"][0]["locked"]
    b.q("update events set media=%s where msg=%s", enc(["photo", "never", True]), mid)
    assert request("history", u=1, p=2)["items"][0]["locked"]
    request("media", u=1, p=2, id=mid, status="404")
    request("media", u=1, p=4, id=mid, status="404")
    b.q("update events set media=%s where msg=%s", enc(["photo", "ref", False]), mid)
    monkeypatch.setattr(panel, "media_bytes", lambda *args: (b"data", "image/jpeg", ".jpg"))
    assert request("media", u=1, p=2, id=mid) == b"data"
    monkeypatch.setattr(panel, "media_bytes", lambda *args: (b"<svg>", "image/svg+xml", ".svg"))
    request("media", u=1, p=2, id=mid, status="404")
    b.q("update events set media=%s where msg=%s", enc(["document", "ref", False]), mid)
    request("media", u=1, p=2, id=mid, status="404")
    request("media", u=1, p=2, id="1", status="400")


def test_saved_capture_never_leaves_the_server(b, config, monkeypatch):
    mid = seed(b, text="")
    b.q(
        "update events set media=%s,saved=true where msg=%s",
        enc(["photo", "capture", True]),
        mid,
    )
    assert request("history", u=1, p=2)["items"][0]["locked"]
    monkeypatch.setattr(panel, "media_bytes", lambda *args: (b"secret", "image/jpeg", ".jpg"))
    request("media", u=1, p=2, id=mid, status="404")


def test_avatar_only_for_registered_users(b, config, monkeypatch):
    calls = []

    def photo(method, **args):
        calls.append((method, args))
        return {"photos": [[dict(file_id="x", width=64, height=64)]]}

    panel.thumbnail.cache_clear()
    monkeypatch.setattr(panel, "api", photo)
    monkeypatch.setattr(panel, "media_bytes", lambda *args: (b"avatar", "image/jpeg", ".jpg"))
    request("avatar", u=9, status="404")
    for _ in range(2):
        assert request("avatar", u=1) == b"avatar"
    assert calls == [("getUserProfilePhotos", dict(user_id=1, limit=1))]
    panel.thumbnail.cache_clear()


def test_static_files_and_requests_are_guarded(config):
    env = dict(REQUEST_METHOD="GET", PATH_INFO="/")
    mime, html, _ = panel.serve(env)
    assert mime.startswith("text/html") and b'<script type="module" src="/app.js"' in html
    assert b"data-demo" not in html and b"data-drive" not in html
    for marker in (
        b'id="theme"',
        b'id="dash"',
        b'id="dashRange"',
        b'id="findFrom"',
        b'id="findTo"',
        b'id="findPresets"',
        b'id="exportSearch"',
        b'id="moreChats"',
        b'id="fresh"',
    ):
        assert marker in html, marker
    js = panel.serve(dict(env, PATH_INFO="/app.js"))[1].decode()
    for marker in (
        "video_note",
        "around: hit.id",
        'api("stats"',
        'api("dashboard")',
        'api("export"',
        "download: true",
        "prefers-color-scheme",
        "writeHash",
        'api("history", { after: items[0].id })',
        "paintPhotos",
    ):
        assert marker in js, marker
    css = panel.serve(dict(env, PATH_INFO="/style.css"))[1].decode()
    assert 'html[data-theme="dark"]' in css and "video.circle" in css
    for path in ("/app.js", "/style.css", "/icons.svg", "/pattern.svg"):
        assert panel.serve(dict(env, PATH_INFO=path))[1]
    for path in ("/demo.js", "/main.py", "/.env", "/panel/../core.py", "/api"):
        with pytest.raises(LookupError):
            panel.serve(dict(env, PATH_INFO=path))
    for bad in (
        dict(REQUEST_METHOD="POST", PATH_INFO="/api"),
        dict(
            REQUEST_METHOD="POST",
            PATH_INFO="/api",
            CONTENT_TYPE="application/json",
            HTTP_ORIGIN="https://evil.example",
        ),
        dict(
            REQUEST_METHOD="POST",
            PATH_INFO="/api",
            CONTENT_TYPE="text/plain",
            HTTP_ORIGIN="https://panel.example.org",
        ),
    ):
        with pytest.raises(PermissionError):
            panel.serve(bad)
    body = json.dumps(dict(op="directory")).encode()
    with pytest.raises(PermissionError):
        panel.serve(
            dict(
                REQUEST_METHOD="POST",
                PATH_INFO="/api",
                CONTENT_TYPE="application/json",
                HTTP_ORIGIN="https://panel.example.org",
                CONTENT_LENGTH=str(len(body)),
                **{"wsgi.input": io.BytesIO(body)},
            )
        )


def test_unknown_operations(b, config):
    request("nope", u=1, status="400")
    request("history", u=1, status="400")
    request("chats", u=1, p=2)
    request("chat", u=1, p=99, status="404")
    request("nope", u=999, status="404")
    request("nope", u="1", status="400")


def test_panel_is_not_public(b):
    import ui

    assert "panel" not in ui.PUBLIC
    assert "panel" in ui.HIDDEN
    b.context(1)
    assert b.permanent(1) is False


def test_history_window_around_a_hit(b, config, monkeypatch):
    base = now() - 100
    ids = sorted(seed(b, m=i, text=f"сообщение {i}", t=base + i) for i in range(1, 11))
    monkeypatch.setattr(panel, "PAGE", 4)
    page = request("history", u=1, p=2)
    assert [m["id"] for m in page["items"]] == ids[-4:][::-1]
    assert page["more"]
    assert page["items"][0]["expiry"] == base + 10 + 30 * D
    window = request("history", u=1, p=2, around=ids[5])
    assert [m["id"] for m in window["items"]] == [ids[9], ids[8], ids[5], ids[4]]
    assert window["more"]
    newest = request("history", u=1, p=2, around=ids[9])
    assert [m["id"] for m in newest["items"]] == [ids[9], ids[8]]
    oldest = request("history", u=1, p=2, around=ids[0])
    assert ids[0] in [m["id"] for m in oldest["items"]] and not oldest["more"]
    # A window past the newest message still returns the newest page.
    beyond = request("history", u=1, p=2, around=ids[9] + 100)
    assert [m["id"] for m in beyond["items"]] == [ids[9], ids[8]]
    assert not request("history", u=1, p=99, around=ids[9])["items"]
    newer = request("history", u=1, p=2, after=ids[5])
    assert [m["id"] for m in newer["items"]] == ids[9:5:-1] and not newer["more"]
    request("history", u=1, p=2, around=ids[1], before=ids[2], status="400")
    request("history", u=1, p=2, after=ids[1], before=ids[2], status="400")


def test_dates_only_media_search_and_highlight(b, config):
    base = now()
    media = seed(b, m=1, text="", t=base)
    b.q("update events set media=%s where msg=%s", enc(["photo", "ref", False]), media)
    voice = seed(b, m=2, text="голос", t=base + 1)
    b.q("update events set media=%s where msg=%s", enc(["voice", "ref", False]), voice)
    note = seed(b, m=3, text="", t=base + 2)
    b.q("update events set media=%s where msg=%s", enc(["video_note", "ref", False]), note)
    seed(b, m=4, text="Секретная строка", t=base + 3)
    assert {h["id"] for h in request("search", kind="media")["items"]} == {media, voice, note}
    assert {h["id"] for h in request("search", kind="text")["items"]} == {media + 3}
    assert [h["id"] for h in request("search", kind="video_note")["items"]] == [note]
    assert [h["id"] for h in request("search", kind="video")["items"]] == []
    assert [h["id"] for h in request("search", kind="voice")["items"]] == [voice]
    request("search", status="400")
    request("search", kind="all", status="400")
    request("search", q=" ", status="400")
    hit = request("search", q="секретная")["items"][0]
    assert hit["text"] == "Секретная строка" and hit["hl"] == [0, 9]
    assert hit["u"] == 1 and hit["p"] == 2
    long = seed(b, m=9, text=("а" * 150) + "Нужное" + ("б" * 200), t=base + 4)
    found = request("search", q="нужное")["items"][0]
    assert found["id"] == long
    start, length = found["hl"]
    assert length == 6 and found["text"][start : start + length] == "Нужное"
    assert found["text"].startswith("…") and found["text"].endswith("…")
    before = request("search", q="секретная", hi=base + 3)["items"]
    assert before == []
    after = request("search", q="секретная", lo=base + 3, hi=base + 4)["items"]
    assert len(after) == 1


def test_account_and_chat_statistics(b, config):
    base = now() - 100
    for i in range(1, 6):
        seed(
            b,
            p=2 if i % 2 else 7,
            m=i,
            text=f"вопрос {i}" if i % 2 else f"ответ {i}",
            t=base + i,
        )
    seed(b, p=2, m=6, text="мой ответ", t=base + 60, author=1)
    data = request("stats", u=1, days=7)
    assert data["days"] == 7 and data["lo"] < base and data["hi"] > base
    overview = data["overview"]
    assert overview["chats"] == 2 and overview["incoming"] == 5 and overview["outgoing"] == 1
    assert overview["edits"] == 0 and overview["deleted"] == 0
    assert sum(data["hours"]) == 6 and sum(data["weekdays"]) == 6
    assert len(data["hours"]) == 24 and len(data["weekdays"]) == 7
    assert {p["p"] for p in data["top"]} == {2, 7}
    assert sorted(p["n"] for p in data["top"]) == [2, 4]
    assert all(p["share"] == p["n"] * 100 // 6 for p in data["top"])
    reply = data["reply"]
    assert reply["total"] == 5 and reply["answered"] == 3 and reply["share"] == 60
    assert reply["avg"] == 57 and reply["median"] == 57
    chat = request("stats", u=1, p=2, days=30)
    assert chat["overview"]["chats"] == 1
    assert chat["top"] == [dict(p=2, name="Собеседник", n=4, share=100)]
    assert chat["reply"]["total"] == 3
    quiet = request("stats", u=1, p=7, days=1)
    assert request("stats", u=1, p=9, days=7)["top"] == []
    assert request("stats", u=1, p=9, days=7)["reply"]["total"] == 0
    assert request("stats", u=1, days=1)["days"] == 1
    assert quiet["days"] == 1
    request("stats", u=1, days=0, status="400")
    request("stats", u=1, days=366, status="400")
    request("stats", u=999, status="404")
    request("stats", u=1, days="30", status="400")
    request("stats", u=1, p=0)


def test_dashboard_totals_across_accounts(b, config):
    base = now()
    seed(b, u=1, m=1, text="сегодня", t=base)
    seed(b, u=1, m=2, text="неделя", t=base - 3 * D)
    seed(b, u=2, p=7, m=1, text="месяц", t=base - 20 * D)
    seed(b, u=2, p=7, m=2, text="старое", t=base - 90 * D)
    board = request("dashboard")
    rows = {row["u"]: row for row in board["items"]}
    assert rows[1]["today"] == 1 and rows[1]["week"] == 2 and rows[1]["month"] == 2
    assert rows[2]["today"] == 0 and rows[2]["week"] == 0 and rows[2]["month"] == 1
    assert rows[1]["chats"] == 1 and rows[2]["chats"] == 1
    assert board["totals"]["today"] == 1 and board["totals"]["week"] == 2
    assert board["totals"]["month"] == 3 and board["totals"]["sent_today"] == 0
    request("dashboard", u=1, p=2)


def test_media_download_and_video_note(b, config, monkeypatch):
    mid = seed(b, text="подпись")
    b.q("update events set media=%s where msg=%s", enc(["video_note", "note-ref", False]), mid)
    monkeypatch.setattr(panel, "media_bytes", lambda *args: (b"mp4", "video/mp4", ".mp4"))
    line, head, body = call("media", u=1, p=2, id=mid)
    assert line.startswith("200") and body == b"mp4"
    assert head["Content-Type"] == "video/mp4" and "Content-Disposition" not in head
    _, head, _ = call("media", u=1, p=2, id=mid, download=True)
    assert head["Content-Disposition"] == 'attachment; filename="video_note-1.mp4"'
    monkeypatch.setattr(panel, "media_bytes", lambda *args: (b"svg", "image/svg+xml", ".svg"))
    request("media", u=1, p=2, id=mid, download=True, status="404")


def test_export_chat_html_and_search_csv(b, config):
    first = seed(b, text="<b>привет</b>\nвторая строка")
    edit(b, first, "<b>привет</b>\nвторая строка", ts=now(), kind="edit")
    seed(b, m=2, text='секрет; с кавычкой "тут"')
    b.q(
        "insert into handles(u,digest,username) values(1,'d',%s) on conflict(u) do update set username=excluded.username",
        enc("owner"),
    )
    line, head, body = call("export", what="chat", u=1, p=2)
    assert line.startswith("200")
    assert head["Content-Type"].startswith("text/html")
    assert head["Content-Disposition"] == 'attachment; filename="chat-2.html"'
    page = body.decode()
    assert "<!doctype html>" in page and "&lt;b&gt;привет&lt;/b&gt;" in page
    assert "вторая строка" in page and "изменено" in page
    assert "Собеседник" in page and "ID диалога:</b> 2" in page and "Сообщений:</b> 2" in page
    request("export", what="chat", u=1, p=999, status="404")
    request("export", what="chat", u=1, status="400")
    request("export", what="nope", status="400")
    line, head, body = call("export", what="search", q="секрет")
    assert head["Content-Type"].startswith("text/csv")
    assert head["Content-Disposition"] == 'attachment; filename="search.csv"'
    rows = body.decode("utf-8-sig").strip().splitlines()
    assert rows[0].startswith("Аккаунт;Диалог;Дата;Тип;Изменено;Удалено;Сообщение")
    assert len(rows) == 2 and '"секрет; с кавычкой ""тут"""' in rows[1]
    assert "@owner" in rows[1]
    line, head, body = call("export", what="search", kind="deleted")
    assert len(body.decode("utf-8-sig").strip().splitlines()) == 1
    request("export", what="search", kind="all", status="400")


def test_request_budget_and_login_log(b, config, monkeypatch, caplog):
    panel._budget.clear()
    panel._seen.clear()
    monkeypatch.setattr(panel, "clock", lambda: 600.0)
    monkeypatch.setattr(panel, "RATE_REQUESTS", 3)
    token = signed(query_id="burst")
    for _ in range(3):
        assert call("directory", ip="10.0.0.7", token=token)[0].startswith("200")
    assert call("directory", ip="10.0.0.7", token=token)[0].startswith("429")
    assert call("directory", ip="10.0.0.8", token=token)[0].startswith("429")
    other = signed(query_id="calm")
    assert call("directory", ip="10.0.0.9", token=other)[0].startswith("200")
    monkeypatch.setattr(panel, "RATE_REQUESTS", 240)
    monkeypatch.setattr(panel, "clock", lambda: 590.0)
    panel._budget.clear()
    with caplog.at_level("INFO", logger="panel"):
        for _ in range(3):
            call("directory", ip="10.0.0.7", token=token)
    notes = [r.message for r in caplog.records if "panel login" in r.message]
    assert len(notes) == 1 and "client=10.0.0.7" in notes[0]
    assert "session=" in notes[0] and token not in notes[0]
    caplog.clear()
    monkeypatch.setattr(panel, "clock", lambda: 660.0)
    with caplog.at_level("INFO", logger="panel"):
        call("directory", ip="10.0.0.8", token=token)
    notes = [r.message for r in caplog.records if "panel login" in r.message]
    assert len(notes) == 1 and "client=10.0.0.8" in notes[0]
    caplog.clear()
    with caplog.at_level("INFO", logger="panel"):
        call("directory", ip="10.0.0.8", token=token)
    assert not [r for r in caplog.records if "panel login" in r.message]
