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
