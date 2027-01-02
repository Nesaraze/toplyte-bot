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


def signed(uid=OWNER, age=0):
    fields = dict(
        auth_date=str(now() - age),
        user=json.dumps({"id": uid, "first_name": "Мария"}),
        query_id="123",
    )
    secret = hmac.digest(b"WebAppData", b"test-token", "sha256")
    fields["hash"] = hmac.new(
        secret, "\n".join(k + "=" + v for k, v in sorted(fields.items())).encode(), hashlib.sha256
    ).hexdigest()
    return urlencode(fields)


def request(op="directory", uid=OWNER, status="200", **args):
    body = json.dumps(dict(op=op, token=signed(uid), **args)).encode()
    env = dict(
        REQUEST_METHOD="POST",
        PATH_INFO="/api",
        CONTENT_LENGTH=str(len(body)),
        CONTENT_TYPE="application/json",
        HTTP_ORIGIN="https://panel.example.org",
        **{"wsgi.input": io.BytesIO(body)},
    )
    headers = []
    result = panel.application(env, lambda s, h: headers.extend([s, dict(h)]))[0]
    assert headers[0].startswith(status), headers[0]
    assert headers[1]["Cache-Control"] == "no-store"
    return (
        result if op in ("media", "avatar") else json.loads(result) if status == "200" else result
    )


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
    assert chats[0]["name"] == "Собеседник" and chats[0]["n"] == 1 and chats[0]["text"] == "Альфа"
    assert request("chats", u=2)[0]["p"] == 7 and request("chats", u=2)[0]["text"] == "Бета"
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
    assert not request("chats", u=1)[0]["text"].startswith("Первое")
    b.q("update msgs set expiry=%s", now())
    assert not request("chats", u=1)
    assert not request("history", u=1, p=2)["items"]


def test_history_ignores_broken_ciphertext(b, config):
    mid = seed(b, text="Текст")
    b.q("update msgs set who=%s where id=%s", b"not-a-token", mid)
    b.q("update events set body=%s where msg=%s", b"broken", mid)
    assert request("history", u=1, p=2)["items"][0]["text"] == ""
    assert request("chats", u=1)[0]["name"] == "ID 2"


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
    mime, html = panel.serve(env)
    assert mime.startswith("text/html") and b'<script type="module" src="/app.js"' in html
    assert b"data-demo" not in html and b"data-drive" not in html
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


def test_panel_is_not_public(b):
    import ui

    assert "panel" not in ui.PUBLIC
    assert "panel" in ui.HIDDEN
    b.context(1)
    assert b.permanent(1) is False
