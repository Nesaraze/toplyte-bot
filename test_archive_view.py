"""HTML renderer fixtures contain synthetic data only."""

from datetime import UTC, datetime

import pytest

from deploy.archive_view import Attachment, Chat, Message, conversation, directory

pytestmark = pytest.mark.unit
T = int(datetime(2026, 12, 24, 20, 59, tzinfo=UTC).timestamp())
CHAT = Chat("A & B", "friends/chat 1", T, "one", 3)


@pytest.mark.parametrize("preview", [True, False])
def test_conversation(preview):
    rows = [
        Message(T, False, "<script>secret()</script>"),
        Message(T + 61, True, "old", ((T + 70, "next"), (T + 75, "last")), T + 80),
        Message(T + 90, False, "photo", media=(Attachment("photo", "media/a b.jpg", "name"),)),
    ]
    html = "".join(conversation(CHAT, iter(rows), preview))
    assert "<script>secret" not in html and "&lt;script&gt;secret" in html
    assert html.count("25 декабря 2026") == 1 and "24 декабря 2026" in html
    assert "23:59" in html and "00:00" in html and "Удалено" in html
    assert "old" in html and "next" in html and "last" in html
    assert "media/a%20b.jpg" in html and "A &amp; B" in html
    if preview:
        assert "<script" not in html and "<style" not in html and "../../preview.html" in html
    else:
        assert "<details" in html and "../../index.html" in html and "<img loading=" in html


def test_media_and_paths():
    for kind, path, tag in [
        ("video_note", "a.mp4", "video"),
        ("voice", "b.ogg", "audio"),
        ("document", "c.pdf", "a download"),
    ]:
        html = Attachment(kind, path, "<name>", 1500).html(False)
        assert f"<{tag}" in html and "&lt;name&gt;" in html and "1.5 КБ" in html
    for bad in ["javascript:alert(1)", "//bad", "../token", "a/../key", "a\\bad"]:
        with pytest.raises(ValueError):
            Attachment("photo", bad, "name").html(False)


def test_index_orders_and_escapes():
    newer = Chat("New", "latest", T + 120, "<img onerror=bad>", 1)
    for preview in (True, False):
        html = directory([CHAT, newer], preview)
        assert html.index("New") < html.index("A &amp; B")
        assert "friends/chat%201/" in html and "<img onerror" not in html
        assert ("<script" not in html) == preview
