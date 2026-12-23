"""Local integration: no real rclone, user data or remote writes."""

import json
import os
import subprocess
from types import SimpleNamespace

import pytest

import drive_status
from core import now
from deploy import archive_status as installer
from test_bot import event, msg, setup

pytest_plugins = ["test_bot"]

SCRIPT = """#!/bin/bash
set -eu
rc(){ echo "$1" >>log; if [[ $1 = sync && $fail = yes ]]; then return 1; fi; }
verify(){ echo verify >>log; }
base=test
pair=test
slot=A
dst="$base/Archive-v29/Sync-$pair-$slot"
if [[ $changed == yes ]]; then
    echo "Updating $slot"
    rc mkdir "$dst"
    rc sync tree "$dst" --checksum --fast-list --no-update-modtime --delete-after --transfers 4 --checkers 6 --drive-use-trash=false
    verify "$dst" data || { sleep 5; verify "$dst" data; }
    rc copyto SHA256SUMS "$dst/COMPLETE.sha256" --immutable
fi
rc copyto latest.json "$base/Archive-v29/LATEST.json" --checksum
"""


@pytest.mark.parametrize("changed", ["yes", "no"])
def test_archive_script(tmp_path, monkeypatch, changed):
    monkeypatch.setattr(drive_status, "STATUS", tmp_path / "verified.json")
    script = installer.patch(SCRIPT).replace("/var/lib/spy-drive-status", str(tmp_path))
    assert "--drive-chunk-size 16M" in script
    env = dict(os.environ, changed=changed, fail="no")
    subprocess.run(["bash", "-c", script], cwd=tmp_path, env=env, check=True)
    assert drive_status.snapshot()["slot"] == "A"
    commands = (tmp_path / "log").read_text().splitlines()
    assert commands == (
        ["mkdir", "sync", "verify", "copyto", "copyto"] if changed == "yes" else ["copyto"]
    )
    old = drive_status.STATUS.read_bytes()
    result = subprocess.run(
        ["bash", "-c", script], cwd=tmp_path, env=dict(env, changed="yes", fail="yes")
    )
    assert result.returncode and drive_status.STATUS.read_bytes() == old


def test_patch_unknown_version():
    for altered in (
        SCRIPT.replace("--checksum", ""),
        SCRIPT + SCRIPT,
        SCRIPT + "# drive_outbox",
        installer.patch(SCRIPT),
    ):
        with pytest.raises(ValueError):
            installer.patch(altered)


def test_install_and_rollback(tmp_path, monkeypatch):
    script = tmp_path / "source"
    script.write_text(SCRIPT)
    script.chmod(0o700)
    monkeypatch.setattr(installer, "SCRIPT", script)
    monkeypatch.setattr(installer, "BACKUP", tmp_path / "original")
    monkeypatch.setattr(installer, "STATUS", tmp_path / "status")
    monkeypatch.setattr(installer.os, "geteuid", lambda: 0)
    monkeypatch.setattr(installer.os, "fchown", lambda *args: None)
    monkeypatch.setattr(installer.os, "chown", lambda *args: None)
    monkeypatch.setattr(installer.pwd, "getpwnam", lambda name: SimpleNamespace(pw_gid=os.getgid()))
    monkeypatch.setattr(
        installer.subprocess, "check_output", lambda *a, **kw: b"--drive-chunk-size"
    )
    original_stat = os.stat

    def root_stat(path, *args, **kw):
        info = original_stat(path, *args, **kw)
        return os.stat_result((*info[:4], 0, *info[5:]))

    monkeypatch.setattr(installer.os, "stat", root_stat)
    installer.install()
    installer.install()
    assert script.read_text() == installer.patch(SCRIPT)
    assert installer.BACKUP.read_text() == SCRIPT
    installer.install(undo=True)
    assert script.read_text() == SCRIPT and not installer.STATUS.exists()


def test_external_status_and_fallback(b, tmp_path, monkeypatch):
    monkeypatch.setattr(drive_status, "STATUS", tmp_path / "verified.json")
    monkeypatch.setattr(drive_status, "service_state", lambda: "running")
    setup(b)
    event(b)
    assert b.val("select count(*) from drive_outbox") == 1
    data = dict(at=now(), slot="B", prepare=2, metadata=3, sync=45, verify=5, publish=5, total=60)
    drive_status.STATUS.write_text(json.dumps(data))
    msg(b, 3, "/gdrive")
    assert "Sync · 45 s" in str(b.out[-1]) and "Backup in progress" in str(b.out[-1])
    assert "Flush now" not in str(b.out[-1])
    event(b, m=2)
    assert b.val("select count(*) from drive_outbox") == 1
    assert b.val("select count(*) from events") == 2
    b.clock[0] += 1801
    msg(b, 3, "/gdrive")
    assert "over 30 minutes" in str(b.out[-1])
    event(b, m=3)
    assert b.val("select count(*) from drive_outbox") == 2
    drive_status.STATUS.write_text('{"slot":"B"}')
    assert not drive_status.archive_fresh(now())


def test_native_mode_has_priority(b, tmp_path, monkeypatch):
    from test_gdrive import FakeDrive

    monkeypatch.setattr("gdrive.GDrive", FakeDrive)
    monkeypatch.setattr(drive_status, "STATUS", tmp_path / "verified.json")
    monkeypatch.setattr(drive_status, "archive_fresh", lambda stamp: True)
    setup(b)
    event(b)
    assert b.val("select count(*) from drive_outbox") == 1
    msg(b, 3, "/gdrive")
    assert "Flush now" in str(b.out[-1])
