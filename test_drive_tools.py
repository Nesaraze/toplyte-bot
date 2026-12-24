import hashlib
import json
import os
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

import drive_delta
import drive_tools
from core import D, now
from deploy import ops
from test_bot import click, msg

pytest_plugins = ["test_bot"]


@pytest.fixture
def root(tmp_path, monkeypatch):
    for attr in ("STATE", "PRIVATE"):
        monkeypatch.setattr(ops, attr, tmp_path)
    monkeypatch.setattr(drive_delta, "ROOT", tmp_path)
    monkeypatch.setattr(drive_delta, "SPOOL", tmp_path / "outgoing")
    drive_delta.SPOOL.mkdir()
    for name in ("minute.enabled", "drive-tools.enabled", "hourly"):
        (tmp_path / name).touch()
    return tmp_path


def test_trends_and_controls(b, root, monkeypatch):
    monkeypatch.setattr("drive_status.service_state", lambda: "idle")
    for i in (2, 1, 0):
        t = now() - i * D
        ops.store(
            root / "inventory.json",
            dict(at=t, attempt=t, checked=t, total=1000, free=500 + 10 * i, size=512),
        )
        ops.store(root / "verified.json", dict(at=t, slot="A", total=45))
        ops.history()
        ops.history()
    samples, full, audits = drive_tools.history()
    assert len(full) == len(samples) == len(audits) == 3
    b.q("insert into health(k,t) values('delta_tracking',%s)", now() - 20 * D)
    for i in (0, 5, 10):
        b.q("insert into drive_batches values(%s,%s,2,3)", str(i), now() - i * D)
    msg(b, 3, "/gdrive")
    click(b, 3, "📊 Statistics")
    click(b, 3, "📈 7 / 30 days & forecast")
    text = b.out[-1][1]["text"]
    assert "50 days remaining" in text and "▁▄█" in text
    assert "2 / 3 / 1" in text and "4 / 6 / 2" in text and "6 / 9 / 3" in text
    click(b, 3, "‹ Back")
    click(b, 3, "‹ Back")
    click(b, 3, "📦 Archives")
    click(b, 3, "🕘 History & controls")
    assert "0:45" in str(b.out[-1])
    click(b, 3, "📦 Back up now")
    flag = drive_delta.SPOOL / "request-snapshot"
    assert not flag.exists()
    click(b, 3, "✅ Create")
    assert flag.exists()
    assert "Already queued" in drive_tools.request("snapshot", b.tr)
    os.utime(flag, (now(), now()))
    monkeypatch.setattr(ops, "system", lambda *args: "inactive")
    calls = []

    def start(*args, **kwargs):
        calls.append(args)
        ops.store(root / "verified.json", dict(at=now() + 1, slot="B", total=1))

    monkeypatch.setattr(ops, "cmd", start)
    ops.manual("snapshot")
    assert calls == [("/usr/bin/systemctl", "start", "spy-archive-drive.service")]
    assert ops.read(root / "snapshot.json")["state"] == "ok"
    assert "Retry" in drive_tools.request("snapshot", b.tr)
    click(b, 3, "🔍 Check integrity")
    flag = drive_delta.SPOOL / "request-integrity"
    os.utime(flag, (now(), now()))
    monkeypatch.setattr(ops, "audit_drive", lambda: dict(checked=now()))
    ops.manual("integrity")
    assert "SHA-256 ✓" in drive_tools.log(b.tr)
    b.context(1)
    b.gdrive("integrity")
    assert not flag.exists()


def test_closed_requests(root, monkeypatch):
    target = root / "target"
    target.touch()
    flag = drive_delta.SPOOL / "request-snapshot"
    flag.symlink_to(target)
    ops.manual("snapshot")
    assert flag.is_symlink() and target.exists()
    flag.unlink()
    flag.touch()
    monkeypatch.setattr(ops, "system", lambda *args: "activating")
    ops.manual("snapshot")
    assert ops.read(root / "snapshot.json")["state"] == "busy"
    flag.touch()
    monkeypatch.setattr(ops, "system", lambda *args: pytest.fail("cooldown"))
    ops.manual("snapshot")
    assert not flag.exists()


@pytest.mark.parametrize("fault", [None, "source_hash", "daily_hash", "drive_space"])
def test_daily_verified_roundtrip(root, monkeypatch, fault):
    t = int(datetime(2026, 12, 24, 1, 0, tzinfo=UTC).timestamp())
    monkeypatch.setattr(time, "time", lambda: t)
    content = b"minute-zip"
    sha = hashlib.sha256(content).hexdigest()
    name = f"20261223T205959Z-{sha}.zip"
    entries = [
        dict(Name=n, Size=len(content))
        for n in [name, name.replace("205959", "210000"), "ignore.txt"]
    ]
    remote = "drive:test/Archive-v29"
    monkeypatch.setattr(ops, "destination", lambda: remote)
    monkeypatch.setattr(
        ops,
        "rc",
        lambda action, *args: json.dumps(
            entries if action == "lsjson" else dict(free=0 if fault == "drive_space" else 2**32)
        ),
    )
    uploaded = root / "uploaded"

    def command(*args, **kwargs):
        action, src, dst = args[5:8]
        if action == "copy":
            assert Path(args[args.index("--files-from-raw") + 1]).read_text() == name + "\n"
            (Path(dst) / name).write_bytes(b"wrong" if fault == "source_hash" else content)
        elif dst.startswith(remote):
            assert "--immutable" in args and "/Daily/2026-12-23-" in dst
            shutil.copyfile(src, uploaded)
        else:
            Path(dst).write_bytes(b"wrong" if fault == "daily_hash" else uploaded.read_bytes())

    monkeypatch.setattr(ops, "cmd", command)
    if fault:
        with pytest.raises(ops.Failure, match=fault):
            ops.daily()
    else:
        report = ops.daily()
        assert report["count"] == 1 and report["size"] == uploaded.stat().st_size
    assert not list(root.glob("tmp*"))
