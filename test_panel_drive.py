import gzip
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import panel_server as panel
from core import enc, now
from deploy import panel_drive as reader
from deploy import panel_pin as pin
from deploy.archive_view import Chat, directory
from test_bot import click, event, msg, setup
from test_panel import config as config
from test_panel import request

pytest_plugins = ["test_bot"]
FOLDER = "@First/Чат [2]"


def pack(rows):
    return gzip.compress(b"".join(json.dumps(r).encode() + b"\n" for r in rows))


def fixture():
    chat = Chat("A & B", FOLDER, 1800000000, "end", 2, "User 1 · peer 2")
    return {
        "preview.html": directory([chat], True).encode(),
        FOLDER + "/msgs.jsonl.gz": pack(
            [dict(id=i, t=1800000000, u=1, p=2, author=i) for i in (1, 2)]
        ),
        FOLDER + "/events.jsonl.gz": pack(
            [
                dict(id=1, msg=1, k="new", body="old", ts=1),
                dict(id=2, msg=1, k="edit", body="new", ts=2),
                dict(id=3, msg=1, k="del"),
                dict(
                    id=4,
                    msg=2,
                    k="new",
                    ts=1,
                    media=dict(kind="voice", saved=False, file="Media/4_voice.mp3", ref="private"),
                ),
            ]
        ),
        FOLDER + "/Media/4_voice.mp3": b"audio",
    }


def test_join_and_scope(monkeypatch):
    files = fixture()
    index = files["preview.html"]
    assert reader.chat_path(index, 1, 2) == FOLDER
    with pytest.raises(LookupError):
        reader.chat_path(index, 2, 2)
    with pytest.raises(ValueError):
        reader.chat_path(index.replace(b"%40First", b".."), 1, 2)
    read = files.__getitem__
    rows, _ = reader.messages(read, FOLDER, 1, 2, 99, 0)
    assert "private" not in str(rows) and rows["items"][0]["kind"] == "voice"
    item = rows["items"][1]
    assert item["deleted"] and item["edited"] and item["text"] == "new"
    assert reader.messages(read, FOLDER, 1, 2, 99, 2)[1] == b"audio"
    with pytest.raises(ValueError):
        reader.messages(read, FOLDER, 8, 2, 99, 0)
    monkeypatch.setattr(reader, "PAGE", 1)
    first, _ = reader.messages(read, FOLDER, 1, 2, 99, 0)
    assert first["more"] and first["cursor"] == 2
    assert reader.messages(read, FOLDER, 1, 2, 2, 0)[0]["items"] == [item]
    for path, saved in [
        ("Media/4_voice.mp3", True),
        ("Media/../foo", False),
        ("Media/9_voice.mp3", False),
    ]:
        files[FOLDER + "/events.jsonl.gz"] = pack(
            [dict(id=4, msg=2, k="new", ts=1, media=dict(kind="voice", saved=saved, file=path))]
        )
        with pytest.raises(LookupError):
            reader.messages(read, FOLDER, 1, 2, 99, 2)


def test_snapshot_with_real_rclone(tmp_path, monkeypatch):
    binary = shutil.which("rclone")
    if not binary:
        pytest.skip("local rclone required")
    (tmp_path / "drive").write_text("[mock]\ntype = local\n")
    base = tmp_path / "Archive-v29"
    folder = base / "Sync-test-A"
    folder.mkdir(parents=True)
    (tmp_path / "verified").write_text('{"slot":"A","at":1800000000}')
    (tmp_path / "verified.json").write_bytes((tmp_path / "verified").read_bytes())
    (base / "LATEST.json").write_bytes(b"{}")
    (tmp_path / "target").write_text(
        f"mock:{base}\n" + hashlib.sha256(b"{}").hexdigest() + "  latest.json\n"
    )
    manifest = ""
    for name, raw in fixture().items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(raw)
        manifest += f"{hashlib.sha256(raw).hexdigest()}  ./{name}\n"
    (folder / "COMPLETE.sha256").write_text(manifest)
    (tmp_path / "pair").write_text("test\n")
    (tmp_path / "A.sha").write_text(manifest)
    (tmp_path / "latest.json").write_bytes(b"{}")
    monkeypatch.setattr(pin, "STATUS", tmp_path)
    monkeypatch.setattr(pin, "trusted", lambda *args: None)
    pin.publish(tmp_path / "pin", json.dumps(pin.anchor(tmp_path)), 0o644)
    code = (
        Path(reader.__file__)
        .read_text()
        .replace("/usr/bin/rclone", binary)
        .replace("/run/toplyte-drive-pin", str(tmp_path / "pin"))
    )

    def read(**kw):
        res = subprocess.run(
            [sys.executable, "-I", "-c", code],
            input=json.dumps(kw if "check" in kw else dict(u=1, p=2, before=10, **kw)).encode()
            + b"\n",
            env=dict(os.environ, CREDENTIALS_DIRECTORY=str(tmp_path)),
            capture_output=True,
            check=True,
            timeout=15,
        )
        header, _, body = res.stdout.partition(b"\n")
        return json.loads(header), body

    assert read(check=True)[0] == {"ready": True, "size": 0}
    (folder / "COMPLETE.sha256").write_text(manifest + "\n")
    assert read(check=True)[0]["error"]
    (folder / "COMPLETE.sha256").write_text(manifest)
    page, _ = read(mid=0)
    assert page["items"][1]["text"] == "new"
    assert read(mid=2, version=page["version"])[1] == b"audio"
    assert read(mid=2, version="bad")[0]["error"]
    (folder / FOLDER / "msgs.jsonl.gz").write_bytes(b"bad")
    assert read(mid=0)[0]["error"]
    (base / "LATEST.json").write_bytes(b"changed")
    assert read(mid=0)[0]["error"]


def test_panel_rechecks_after_drive(b, config, monkeypatch):
    setup(b)
    event(b)
    calls = []
    mid = b.val("select id from msgs")
    eid = b.val("select id from events")

    def read(data):
        calls.append(1)
        return dict(
            items=[
                dict(id=mid, event=eid, t=now(), out=False, kind="", text="archive"),
                dict(id=99, event=eid, t=now(), out=False, kind="", text="other"),
            ]
        ), b""

    monkeypatch.setattr(panel, "drive_request", read)
    request("drive", u=1, p=2, status="403")
    assert not calls
    msg(b, 1, "/panel")
    click(b, 1, "Разрешить на 30 дней")
    request("drive", u=1, p=7, status="403")
    assert not calls
    result = request("drive", u=1, p=2)
    assert len(result["items"]) == 1 and result["items"][0]["text"] == "archive"
    b.q("update events set media=%s", enc(["voice", "opaque", True]))
    request("drive_media", u=1, p=2, id=mid, status="404")
    assert len(calls) == 1
    b.q("update events set media=%s", enc(["voice", "opaque", False]))
    monkeypatch.setattr(
        panel,
        "drive_request",
        lambda data: (dict(mime="audio/mpeg", event=eid, kind="voice"), b"voice"),
    )
    assert request("drive_media", u=1, p=2, id=mid) == b"voice"

    def revoke(data):
        msg(b, 1, "/panel_stop")
        return read(data)

    monkeypatch.setattr(panel, "drive_request", revoke)
    request("drive", u=1, p=2, status="403")


def test_local_pin(tmp_path, monkeypatch):
    monkeypatch.setattr(pin, "STATUS", tmp_path)
    with pytest.raises(ValueError):
        pin.trusted(tmp_path, False)
    monkeypatch.setattr(pin, "trusted", lambda *args: None)
    (tmp_path / "verified.json").write_text('{"slot":"B"}')
    (tmp_path / "target").write_text(
        "mock:archive\n" + hashlib.sha256(b"{}").hexdigest() + "  latest.json\n"
    )
    (tmp_path / "latest.json").write_text("{}")
    (tmp_path / "B.sha").write_text("marker")
    (tmp_path / "pair").write_text("test")
    monkeypatch.setattr(pin.os, "walk", lambda base: [(str(tmp_path), [], ["pair", "latest.json"])])
    assert pin.discover() == tmp_path
    assert pin.anchor(tmp_path)["manifest"] == hashlib.sha256(b"marker").hexdigest()
    (tmp_path / "latest.json").write_text('{"other":1}')
    with pytest.raises(ValueError):
        pin.anchor(tmp_path)
    with pytest.raises(SystemExit):
        pin.discover()


def test_reader_protocol(tmp_path, monkeypatch):
    import socket
    from concurrent.futures import ThreadPoolExecutor

    address = str(tmp_path / "reader.sock")
    monkeypatch.setattr(panel, "READER", Path(address))
    with socket.socket(socket.AF_UNIX) as listener, ThreadPoolExecutor(1) as pool:
        listener.bind(address)
        listener.listen()
        listener.settimeout(3)

        def reply(size):
            conn, _ = listener.accept()
            with conn:
                data = json.loads(conn.recv(1024))
                conn.sendall(json.dumps({"size": size}).encode() + b"\nvoice")
            return data

        data = dict(
            op="drive_media", id=3, u=1, p=2, version="a" * 64, token="private", path="/other"
        )
        job = pool.submit(reply, 5)
        assert panel.drive_request(data) == ({}, b"voice")
        assert job.result() == dict(u=1, p=2, mid=3, before=2**63 - 1, version="a" * 64)
        job = pool.submit(reply, 6)
        with pytest.raises(RuntimeError):
            panel.drive_request(data)
        job.result()
        with pytest.raises(ValueError):
            panel.drive_request(dict(data, version=None))
