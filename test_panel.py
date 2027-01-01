import hashlib
import hmac
import io
import json
from urllib.parse import urlencode

import pytest

import panel_server as panel
from core import enc, now
from test_bot import click, event, msg, setup

pytest_plugins = ["test_bot"]


@pytest.fixture
def config(monkeypatch):
    monkeypatch.setenv("PANEL_URL", "https://panel.example.org")
    monkeypatch.setenv("PANEL_OWNER_ID", "3")


def signed(uid=3, age=0):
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


def request(op="accounts", uid=3, status="200", **args):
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
    if status == "200":
        return result if op == "media" else json.loads(result)
    assert not result


def test_owner_login(b, config):
    msg(b, 3, "/panel")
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
    request("chats", u=1, status="403")
    request("history", u=3, p="2", status="400")
    request("history", u=3, p=2, before=-1, status="400")


def test_panel_scope_and_history(b, config, monkeypatch):
    setup(b)
    msg(b, 1, "/panel")
    click(b, 1, "Разрешить на 30 дней")
    event(b)
    event(b, "edited_business_message", text="edited", edit_date=now())
    event(b, "deleted_business_messages", message_ids=[1])
    event(b, m=2, text="last")
    assert request() == [dict(u=1, name="ID 1", chats=1, messages=2)]
    chats = request("chats", u=1)
    assert chats[0]["name"] == "<a>" and chats[0]["n"] == 2 and chats[0]["text"] == "last"
    monkeypatch.setattr(panel, "PAGE", 1)
    page = request("history", u=1, p=2)
    assert page["more"]
    last = request("history", u=1, p=2, before=page["items"][0]["id"])
    assert not last["more"]
    old = last["items"][0]
    assert old["deleted"] and old["edited"] and old["text"] == "edited"
    assert not request("history", u=1, p=9)["items"]
    b.q("update links set active=false")
    assert not request()
    b.q("update links set active=true")
    b.q("update msgs set expiry=%s", now())
    assert not request("chats", u=1)


def test_protected_media(b, config, monkeypatch):
    setup(b)
    msg(b, 1, "/panel")
    click(b, 1, "Разрешить на 30 дней")
    event(b)
    mid = b.val("select id from msgs")
    b.q("update events set media=%s", enc(["photo", "never expose", True]))
    assert request("history", u=1, p=2)["items"][0]["locked"]
    request("media", u=1, p=2, id=mid, status="404")
    b.q("update events set media=%s", enc(["photo", "ref", False]))
    request("media", u=1, p=4, id=mid, status="404")
    monkeypatch.setattr(panel, "media_bytes", lambda *args: (b"data", "image/jpeg", ".jpg"))
    assert request("media", u=1, p=2, id=mid) == b"data"
    b.q("update consent set media_since=null")
    request("media", u=1, p=2, id=mid, status="404")


def test_demo_separation():
    env = dict(REQUEST_METHOD="GET", PATH_INFO="/")
    assert b"data-demo" not in panel.serve(env, False)[1]
    assert b"data-demo" in panel.serve(env, True)[1]
    for path in ("/demo.js", "/demo/1.webp", "/../main.py", "/.env"):
        with pytest.raises(LookupError):
            panel.serve(dict(env, PATH_INFO=path), False)
    with pytest.raises(LookupError):
        panel.serve(dict(env, PATH_INFO="/api", REQUEST_METHOD="POST"), True)


def test_sharing_is_explicit_and_revocable(b, config):
    setup(b)
    event(b)
    msg(b, 1, "/panel")
    assert request() == []
    b.clock[0] += 301
    click(b, 1, "Разрешить на 30 дней")
    assert request() == []
    msg(b, 1, "/panel")
    click(b, 1, "Разрешить на 30 дней")
    assert request()
    msg(b, 1, "/panel_stop")
    request("chats", u=1, status="403")
    assert request() == []
