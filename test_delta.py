import hashlib
import json
import os
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import drive_delta as delta
import drive_status
from core import now
from deploy import archive_status, minute
from test_bot import FILE, event, fetch, msg, setup
from test_drive_status import SCRIPT

pytest_plugins = ["test_bot"]


@pytest.fixture
def spool(tmp_path, monkeypatch):
    (tmp_path / "outgoing").mkdir()
    (tmp_path / "minute.enabled").touch()
    monkeypatch.setattr(delta, "ROOT", tmp_path)
    monkeypatch.setattr(delta, "SPOOL", tmp_path / "outgoing")
    monkeypatch.setattr(delta, "PENDING", delta.SPOOL / "pending.zip")
    monkeypatch.setattr(drive_status, "STATUS", tmp_path / "verified.json")
    monkeypatch.setattr(minute, "ROOT", tmp_path)
    monkeypatch.setattr(minute, "OVERRIDE", tmp_path / "timer.d" / "override.conf")
    monkeypatch.setattr(minute.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=os.getuid()))
    monkeypatch.setattr(minute, "checked", Path.read_bytes)
    monkeypatch.setattr(minute, "system", lambda *args: None)
    return tmp_path


def manifest():
    with zipfile.ZipFile(delta.PENDING) as archive:
        return json.loads(archive.read("manifest.json"))["items"]


def acknowledge(spool):
    (spool / "hourly").touch()
    (spool / "minute.json").write_text(json.dumps(dict(sha=delta.digest(delta.PENDING), at=now())))


def test_batch_replay_and_edit(b, spool):
    (spool / "hourly").touch()
    setup(b)
    event(b, text="original")
    delta.prepare(b)
    first = delta.PENDING.read_bytes()
    assert manifest()[0]["text"] == "original"
    event(b, "edited_business_message", text="edited", edit_date=now())
    event(b, "deleted_business_messages", message_ids=[1])
    delta.prepare(b)
    assert delta.PENDING.read_bytes() == first
    assert b.val("select count(*) from drive_delta") == 3
    assert not b.val("select 1 from drive_outbox")
    acknowledge(spool)
    delta.prepare(b)
    assert [e["k"] for e in manifest()] == ["edit", "del"]
    acknowledge(spool)
    delta.prepare(b)
    assert not delta.PENDING.exists()
    assert not b.val("select 1 from drive_delta")
    assert b.val("select count(*) from events") == 3


def test_media_retry_does_not_block_caption(b, spool):
    (spool / "hourly").touch()
    setup(b)
    event(b, text=None, caption="text", photo=[{"file_id": "file"}])
    delta.prepare(b)
    assert manifest()[0]["text"] == "text"
    assert b.val("select attempts from drive_delta where part='media'") == 1
    acknowledge(spool)
    delta.prepare(b)
    assert not delta.PENDING.exists()
    b.clock[0] += 60
    fetch(b, "photo.jpg")
    delta.prepare(b)
    (item,) = manifest()
    assert item["part"] == "media"
    with zipfile.ZipFile(delta.PENDING) as z:
        assert z.read(item["file"]) == FILE
    acknowledge(spool)
    delta.prepare(b)
    assert not delta.PENDING.exists()


def test_verified_handoff(b, spool, monkeypatch):
    setup(b)
    delta.prepare(b)
    assert not manifest()
    minute.upload()
    assert not minute.OVERRIDE.exists()
    (spool / "target").write_text(
        "test:folder/Archive-v29\n" + hashlib.sha256(b"latest").hexdigest() + "  latest.json\n"
    )
    calls = []

    def fake(command, source, *args):
        calls.append(command)
        if source.endswith("LATEST.json"):
            return b"latest"
        if command == "copyto":
            assert "/Archive-v29/Changes/" in args[0]
            assert Path(source).read_bytes() == delta.PENDING.read_bytes()
            assert "--immutable" in args
        else:
            return delta.PENDING.read_bytes()

    monkeypatch.setattr(minute, "rclone", lambda *a: b"incorrect")
    with pytest.raises(ValueError):
        minute.upload()
    assert not minute.OVERRIDE.exists()
    assert not delta.receipt()
    monkeypatch.setattr(minute, "rclone", fake)
    minute.upload()
    assert minute.OVERRIDE.read_bytes() == minute.HOURLY
    minute.upload()
    assert calls == ["cat", "mkdir", "copyto", "cat"]
    delta.prepare(b)
    assert not delta.PENDING.exists()
    event(b)
    delta.prepare(b)
    minute.upload()
    assert calls == ["cat", "mkdir", "copyto", "cat", "copyto", "cat"]
    assert delta.receipt()["verified"] and not delta.receipt()["probe"]
    delta.prepare(b)
    assert not delta.PENDING.exists()


def test_hourly_restart_failure_restores_schedule(spool, monkeypatch):
    calls = []

    def system(*args):
        calls.append(args)
        if len(calls) == 2:
            raise OSError()

    monkeypatch.setattr(minute, "system", system)
    with pytest.raises(OSError):
        minute.hourly()
    assert not minute.OVERRIDE.exists() and not (spool / "hourly").exists()
    assert calls[-1] == ("restart", minute.FULL_TIMER)


def test_target_from_existing_script(spool):
    script = (
        minute.patch(archive_status.patch(SCRIPT))
        .decode()
        .replace("/var/lib/spy-drive-status", str(spool))
    )
    (spool / "latest.json").write_text("test")
    subprocess.run(
        ["bash", "-c", script],
        env=dict(os.environ, changed="yes", fail="no"),
        cwd=spool,
        check=True,
    )
    assert (spool / "target").read_text().splitlines() == [
        "test/Archive-v29",
        hashlib.sha256(b"test").hexdigest() + "  latest.json",
    ]
    assert (spool / "target").stat().st_mode & 0o077 == 0
    with pytest.raises(ValueError):
        minute.patch(script)


def test_two_statuses(b, spool, monkeypatch):
    monkeypatch.setattr(drive_status, "service_state", lambda: "idle")
    (spool / "hourly").touch()
    drive_status.STATUS.write_text(
        json.dumps(
            dict(
                slot="A",
                at=now() - 3700,
                prepare=1,
                metadata=1,
                sync=1,
                verify=1,
                publish=1,
                total=5,
            )
        )
    )
    msg(b, 3, "/gdrive")
    status = str(b.out[-1])
    assert "every minute" in status and "hourly" in status
    assert "over 30 minutes" not in status
    msg(b, 3, "/storage")
    assert "every minute" in str(b.out[-1]) and "Drive queue" not in str(b.out[-1])


def test_install_restart_and_rollback(spool, monkeypatch):
    # Simulate root ownership on CI, never touch real units or a live timer.
    for key in ("SCRIPT", "BACKUP", "HELPER", "CONFIG"):
        monkeypatch.setattr(minute, key, spool / key)
    monkeypatch.setattr(minute, "UNITS", spool)
    original = archive_status.patch(SCRIPT).encode()
    minute.SCRIPT.write_bytes(original)
    minute.CONFIG.touch()
    spool.chmod(0o2750)
    (spool / "outgoing").chmod(0o700)
    monkeypatch.setattr(minute.os, "access", lambda *args: True)
    monkeypatch.setattr(
        minute.pwd, "getpwnam", lambda name: SimpleNamespace(pw_gid=os.getgid(), pw_uid=os.getuid())
    )
    lstat = Path.lstat

    def root_status(path):
        info = lstat(path)
        if path == spool:
            return os.stat_result((*info[:4], 0, *info[5:]))
        return info

    monkeypatch.setattr(Path, "lstat", root_status)
    calls = []
    monkeypatch.setattr(minute, "system", lambda *args: calls.append(args))
    minute.setup()
    minute.setup()
    assert ("restart", minute.FULL_TIMER) not in calls
    assert minute.BACKUP.read_bytes() == original
    assert delta.enabled()
    assert minute.BIND in minute.SCRIPT.read_text()
    minute.hourly()
    assert minute.OVERRIDE.exists()
    minute.setup(rollback=True)
    assert not minute.OVERRIDE.exists()
    assert not delta.enabled()
    assert minute.SCRIPT.read_bytes() == original


def test_rejected_upload_does_not_ack(b, spool, monkeypatch):
    setup(b)
    event(b)
    delta.prepare(b)
    assert not manifest()
    (spool / "target").touch()
    monkeypatch.setattr(minute, "destination", lambda: "test:folder/Archive-v29/Changes")
    monkeypatch.setattr(minute, "rclone", lambda *args: b"bad")
    with pytest.raises(ValueError, match="read-back"):
        minute.upload()
    assert not delta.receipt() and not minute.OVERRIDE.exists()
    assert not delta.acknowledge(b)
    assert b.val("select count(*) from drive_delta") == 1


def test_drive_pending_does_not_delay_notifications(b, spool):
    setup(b)
    event(b, text="Первое")
    event(b, "edited_business_message", text="Второе", edit_date=now())
    event(b, "deleted_business_messages", message_ids=[1])
    b.clock[0] += 3
    b.out.clear()
    while b.work():
        pass
    assert b.val("select count(*) from drive_delta") == 3
    assert len(b.out) == 2
    edit, deleted = [
        kw["text"] for method, kw in b.out if method == "sendMessage" and kw["chat_id"] == 1
    ]
    assert all(part in edit for part in ("Было", "Первое", "Стало", "Второе"))
    assert "удалил" in deleted and "Второе" in deleted and "Первое" not in deleted
