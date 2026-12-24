"""Simulate a reply followed by a deletion; never call the live Bot API."""

import pytest

from core import now
from test_bot import event, setup

pytest_plugins = ["test_bot"]


@pytest.mark.parametrize(
    "flags", [{}, {"ttl_seconds": 5}, {"is_view_once": True}, {"has_protected_content": True}]
)
def test_reply_then_delete(b, flags):
    setup(b)
    b.out.clear()
    media = dict(photo=[{"file_id": "sample_photo"}], **flags)
    event(b, m=1, text=None, **media)
    original = dict(media, chat={"id": 2}, date=now(), message_id=1)
    original["from"] = {"id": 2}
    event(b, m=2, text="тест", reply_to_message=original, **{"from": {"id": 1}})
    b.clock[0] += 6
    event(b, "deleted_business_messages", message_ids=[1])
    b.clock[0] += 5
    while b.work():
        pass
    photos = [kw["photo"] for method, kw in b.out if method == "sendPhoto"]
    assert photos == ([] if flags else ["sample_photo"])
    if flags:
        assert not b.val("select 1 from events where media is not null")


@pytest.mark.parametrize(
    "flag,label",
    [
        ("ttl_seconds", "таймер"),
        ("is_view_once", "один просмотр"),
        ("has_protected_content", "защита содержимого"),
    ],
)
def test_probe_reason(b, flag, label):
    from test_bot import msg

    setup(b, 3)
    msg(b, 3, "/replytest")
    event(b, u=3, m=1, text="тест медиа")
    original = {
        "from": {"id": 2},
        "chat": {"id": 2},
        "message_id": 2,
        "date": now(),
        "photo": [
            {"file_id": "private_sample", flag: 1},
            {"file_id": "large_private", "width": 900, "height": 600},
        ],
    }
    event(b, u=3, m=3, text="тест", reply_to_message=original, **{"from": {"id": 3}})
    while b.work():
        pass
    assert label in str(b.out) and "file_id есть" in str(b.out)
    assert not any(m == "getFile" for m, _ in b.out)
    assert not any(v in str(b.out) for v in ["private_sample", "large_private"])
    assert not b.val("select 1 from msgs")


def test_direct_probe_without_reply(b):
    from test_bot import msg

    setup(b, 3)
    msg(b, 3, "/replytest")
    event(b, u=3, text="тест медиа")
    for m, flags in enumerate(({}, {"is_view_once": True}), 2):
        event(b, u=3, m=m, text=None, photo=[{"file_id": "private_sample"}], **flags)
    while b.work():
        pass
    reports = [kw["text"] for _, kw in b.out if "Без ответа ·" in kw.get("text", "")]
    assert (
        len(reports) == 2
        and "таймера нет" in reports[0]
        and "признак таймера или защиты" in reports[1]
    )
    assert not b.val("select 1 from msgs") and not b.val("select 1 from media_cache")
    assert "private_sample" not in str(b.out) and not any(m == "getFile" for m, _ in b.out)


def test_first_timer_file_in_edit_does_not_wait_for_reply(b):
    from test_bot import fetch, reply_to

    setup(b)
    b.out.clear()
    fetch(b, "test.jpg")
    event(b)
    media = dict(photo=[{"file_id": "sample", "ttl_seconds": 3}])
    event(b, "edited_business_message", text=None, edit_date=now(), **media)
    b.clock[0] += 2
    while b.work():
        pass
    assert b.val("select media_sent from events where k='edit'")
    reply_to(b, 2, dict(media, message_id=1))
    b.clock[0] += 3
    while b.work():
        pass
    assert sum(m == "sendPhoto" for m, _ in b.out) == 1
    assert b.val("select count(*) from media_cache") == 1


@pytest.mark.parametrize("code,expected", [(429, 1), (503, 1), (400, 0), (403, 0)])
def test_retry_timer_media(b, code, expected):
    from core import APIError

    setup(b)
    b.out.clear()
    original = b.send
    attempts = []

    def send(method, **kw):
        if method == "getFile":
            attempts.append(1)
            if len(attempts) == 1:
                raise APIError(code, 4)
            return {"file_path": "test.jpg"}
        return original(method, **kw)

    b.send = send
    event(b, text=None, photo=[{"file_id": "sample"}], is_view_once=True)
    if code == 429:
        b.clock[0] += 3
        assert not b.work()
    b.clock[0] += 5
    while b.work():
        pass
    assert len(attempts) == 1 + expected
    assert sum(m == "sendPhoto" for m, _ in b.out) == expected
    assert b.val("select count(*) from events where media_sent") == expected


def test_retry_respects_media_permission(b):
    from core import APIError

    setup(b)
    original = b.send
    attempts = []

    def fail_once(method, **kw):
        if method == "getFile":
            attempts.append(method)
            raise APIError(503, 0)
        return original(method, **kw)

    b.send = fail_once
    event(b, text=None, video={"file_id": "test", "ttl_seconds": 30})
    b.q("update consent set media_since=null where u=1")
    b.clock[0] += 2
    assert b.work()
    assert len(attempts) == 1 and not b.val("select count(*) from media_cache")
