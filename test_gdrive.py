"""Google Drive backup: enqueue, flush, panel and the service-account client."""

import json

import httpx
import pytest

from core import media_dir, now, seal, token
from gdrive import GDrive
from test_bot import click, event, msg, setup

pytest_plugins = ["test_bot"]


class FakeDrive:
    """Records uploads; constructed exactly like the real client."""

    uploads = []
    folder = "test-folder"

    def __init__(self, *args, **kwargs):
        pass

    @property
    def enabled(self):
        return True

    @staticmethod
    def configured():
        return True

    def upload(self, name, data, mime="application/octet-stream"):
        FakeDrive.uploads.append((name, data, mime))
        return "fid-text"

    def create(self, name, data, mime="application/octet-stream"):
        FakeDrive.uploads.append((name, data, mime))
        return "fid-media"

    def patch(self, file_id, data, mime="application/octet-stream"):
        FakeDrive.uploads.append((file_id, data, mime))
        return file_id


@pytest.fixture
def fake_drive(monkeypatch):
    FakeDrive.uploads = []
    monkeypatch.setattr("gdrive.GDrive", FakeDrive)
    return FakeDrive


def test_enqueue_line_is_plaintext(b):
    setup(b)
    event(b, text="Привет из архива")
    rows = b.q("select * from drive_outbox").fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "line"
    assert row["line"] == "Привет из архива"
    assert row["status"] == "pending"
    assert row["event"] is not None
    assert row["sender"] == "<a>"


def test_enqueue_media_without_caption(b):
    setup(b)
    event(b, m=5, text=None, photo=[{"file_id": "sample_photo"}])
    rows = b.q("select * from drive_outbox").fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "media"
    assert row["media_kind"] == "photo"
    assert row["ref"] == "sample_photo"
    assert not row["saved"]


def test_enqueue_never_duplicates_on_replay(b):
    setup(b)
    event(b, text="один раз")
    assert b.val("select count(*) from drive_outbox") == 1
    event(b, text="один раз")
    assert b.val("select count(*) from drive_outbox") == 1


def test_flush_writes_daily_text_file(b, fake_drive):
    setup(b)
    event(b, text="Первая строка")
    b.clock[0] += 60
    event(b, m=2, text="Вторая строка")
    stats = b.gdrive_flush(force=True)
    assert stats == {"line": 1, "media": 0, "lost": 0}
    assert b.val("select status from drive_outbox where kind='line'") == "done"
    name, data, mime = fake_drive.uploads[0]
    assert name.endswith(" — 2027-01-28.txt") or name.endswith(".txt")
    text = data.decode()
    assert "Первая строка" in text and "Вторая строка" in text
    assert "Owner" in text or "<a>" in text
    assert mime == "text/plain"
    # A second flush after new lines patches the cached file id instead of
    # creating a duplicate.
    fake_drive.uploads.clear()
    b.clock[0] += 60
    event(b, m=3, text="Третья строка")
    b.gdrive_flush(force=True)
    assert len(fake_drive.uploads) == 1
    assert fake_drive.uploads[0][0] == "fid-text"
    assert "Третья строка" in fake_drive.uploads[0][1].decode()


def test_flush_uploads_saved_media_bytes(b, fake_drive):
    setup(b)
    name = token()
    (media_dir() / (name + ".bin")).write_bytes(seal(b"raw-bytes"))
    b.q(
        "insert into media_cache(token,kind,size,name,created) values(%s,'photo',%s,'pic.jpg',%s)",
        name,
        len(b"raw-bytes"),
        now(),
    )
    b.q(
        "insert into drive_outbox(kind,u,p,day,ts,media_kind,ref,saved) "
        "values('media',1,2,'2027-02-02',%s,'photo',%s,true)",
        now(),
        name,
    )
    stats = b.gdrive_flush(force=True)
    assert stats["media"] == 1
    assert b.val("select status from drive_outbox") == "done"
    file_name, data, mime = fake_drive.uploads[0]
    assert data == b"raw-bytes"
    assert file_name.endswith(".jpg")
    assert mime == "image/jpeg"


def test_flush_downloads_live_media(b, fake_drive):
    from test_bot import fetch

    setup(b)
    fetch(b, path="photos/sample.jpg")
    event(b, m=9, text=None, photo=[{"file_id": "live_photo"}])
    stats = b.gdrive_flush(force=True)
    assert stats["media"] == 1
    file_name, data, mime = fake_drive.uploads[0]
    assert data == b"sample-media"
    assert file_name.endswith(".jpg")
    assert mime == "image/jpeg"


def test_flush_marks_dead_media_lost_after_five_attempts(b, fake_drive):
    setup(b)
    b.q(
        "insert into drive_outbox(kind,u,p,day,ts,media_kind,ref,saved) "
        "values('media',1,2,'2027-02-02',%s,'voice','dead_ref',false)",
        now(),
    )
    for _ in range(5):
        b.gdrive_flush(force=True)
    assert b.val("select status from drive_outbox") == "lost"
    assert b.val("select attempts from drive_outbox") >= 5


def test_backfill_queues_history_once(b):
    setup(b)
    event(b, text="историческая строка")
    event(b, m=6, text=None, photo=[{"file_id": "old_photo"}])
    assert b.val("select count(*) from drive_outbox") == 2
    assert b.gdrive_backfill() == 0
    b.q("delete from drive_outbox")
    added = b.gdrive_backfill()
    assert added == 2
    line = b.one("select * from drive_outbox where kind='line'")
    assert line["line"] == "историческая строка"
    assert line["status"] == "pending"
    media = b.one("select * from drive_outbox where kind='media'")
    assert media["ref"] == "old_photo"


def test_panel_is_admin_only(b):
    setup(b)
    msg(b, 1, "/gdrive")
    assert "Google" not in str(b.out[-1])
    msg(b, 3, "/gdrive")
    assert "Google" in str(b.out[-1])


def test_panel_reports_unconfigured(b):
    setup(b)
    msg(b, 3, "/gdrive")
    assert "Не настроен" in str(b.out[-1]) or "Not configured" in str(b.out[-1])


def test_panel_flush_reports_stats(b, fake_drive):
    setup(b)
    event(b, text="для панели")
    msg(b, 3, "/gdrive")
    click(b, 3, "Flush now")
    assert "Flushed" in str(b.out[-1]) or "Выгружено" in str(b.out[-1])
    assert fake_drive.uploads


def _service_account(tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    path = tmp_path / "sa.json"
    path.write_text(
        json.dumps(
            {"client_email": "sa@test.iam.gserviceaccount.com", "private_key": pem}
        )
    )
    return path


def test_client_token_cached_create_then_patch(tmp_path):
    calls = []
    state = {"created": False}

    def handler(request):
        calls.append(request.method + " " + request.url.path)
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(
                200, json={"access_token": "tok", "expires_in": 3600}
            )
        if request.method == "GET":
            files = [{"id": "fid1"}] if state["created"] else []
            return httpx.Response(200, json={"files": files})
        if request.method == "POST":
            state["created"] = True
            return httpx.Response(200, json={"id": "fid1"})
        if request.method == "PATCH":
            return httpx.Response(200, json={"id": "fid1"})
        return httpx.Response(404, text="nope")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    gd = GDrive(sa_path=_service_account(tmp_path), folder="folder123", client=client)
    assert gd.enabled
    first = gd.upload("Диалог — 2027-01-01.txt", b"hello", "text/plain")
    assert first == "fid1"
    second = gd.upload("Диалог — 2027-01-01.txt", b"hello again", "text/plain")
    assert second == "fid1"
    assert calls.count("POST /token") == 1
    assert calls.count("POST /upload/drive/v3/files") == 1
    assert calls.count("PATCH /upload/drive/v3/files/fid1") == 1


def test_client_raises_on_token_error(tmp_path):
    def handler(request):
        return httpx.Response(401, text="bad grant")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    gd = GDrive(sa_path=_service_account(tmp_path), folder="f", client=client)
    from gdrive import GDriveError

    with pytest.raises(GDriveError, match="token 401"):
        gd.token()
