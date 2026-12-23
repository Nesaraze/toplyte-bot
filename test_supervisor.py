import hashlib
import io
import json
import os
import subprocess
import time
from types import SimpleNamespace

import pytest

import drive_delta
import main
import monitoring
from deploy import ops
from test_bot import msg, setup

pytest_plugins = ["test_bot"]


@pytest.fixture
def state(tmp_path, monkeypatch):
    for key in ("STATE", "PRIVATE", "RUNTIME"):
        monkeypatch.setattr(ops, key, tmp_path)
    monkeypatch.setattr(drive_delta, "ROOT", tmp_path)
    monkeypatch.setattr(main, "RUNTIME", tmp_path)
    return tmp_path


def test_inventory(state, monkeypatch):
    latest = hashlib.sha256(b"latest").hexdigest()
    (state / "target").write_text("remote:folder/Archive-v29\n" + latest + "  latest.json\n")
    sha = hashlib.sha256(b"zip").hexdigest()
    ops.store(state / "minute.json", dict(sha=sha, at=13))
    file = {"Name": f"20261223T185900Z-{sha}.zip", "Size": 3}
    files = [file, {"Name": "ignore"}]
    data = b"zip"

    def rc(action, path, *args):
        if action == "lsjson":
            return json.dumps(files)
        if action == "about":
            return '{"free":100,"total":200}'
        return b"latest" if path.endswith("LATEST.json") else data

    monkeypatch.setattr(ops, "rc", rc)
    report = ops.audit_drive()
    assert (
        report["count"] == 1
        and report["size"] == 3
        and report["checked"] == 13
        and report["free"] == 100
    )
    data = b"bad"
    with pytest.raises(ValueError, match="mismatch"):
        ops.audit_drive()
    files.append(file)
    with pytest.raises(ValueError, match="unique"):
        ops.audit_drive()
    ops.periodic("inventory", 100, ops.audit_drive)
    assert ops.read(state / "inventory.json")["error"]
    ops.periodic("inventory", 100, lambda: pytest.fail("too soon"))


def test_ci(monkeypatch):
    run = dict(head_sha="a" * 40, head_branch="main", event="push", conclusion="success")
    monkeypatch.setattr(
        ops.urllib.request,
        "urlopen",
        lambda *a, **k: io.StringIO(json.dumps(dict(workflow_runs=[run]))),
    )
    assert ops.ci_passed("a" * 40)
    assert not ops.ci_passed("b" * 40)
    run["event"] = "pull_request"
    assert not ops.ci_passed("a" * 40)


def test_release_guards_and_rollback(state, monkeypatch):
    old, new = "a" * 40, "b" * 40
    head = old
    dirty = "local"
    changed = "025.sql"
    backups = []
    restarts = iter([False, True, True])

    def fake(cmd, op, *args, **kwargs):
        nonlocal head
        if op == "branch":
            return b"main"
        if op == "rev-parse":
            return (head if args[0] == "HEAD" else new).encode()
        if op == "status":
            return dirty.encode()
        if op == "diff":
            return changed.encode()
        if op == "merge":
            assert backups and "--ff-only" in args
            head = args[-1]
        if op == "reset":
            assert args == ("--keep", old)
            head = old
        return b""

    monkeypatch.setattr(ops, "cmd", fake)
    monkeypatch.setattr(ops, "healthy", lambda t: True)
    monkeypatch.setattr(ops, "backup", lambda: backups.append(1))
    monkeypatch.setattr(ops, "restart", lambda: next(restarts))
    monkeypatch.setattr(ops, "ci_passed", lambda sha: False)
    assert ops.release(state)["state"] == "dirty"
    dirty = ""
    assert ops.release(state)["state"] == "manual"
    changed = "main.py"
    assert ops.release(state)["state"] == "waiting"
    assert not backups
    monkeypatch.setattr(ops, "ci_passed", lambda sha: True)
    assert ops.release(state)["state"] == "rollback" and head == old
    assert ops.release(state)["state"] == "blocked"
    new = "c" * 40
    assert ops.release(state)["state"] == "updated" and head == new
    assert ops.release(state)["state"] == "current"


def test_backup(state, monkeypatch):
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda path: SimpleNamespace(free=3 * 2**30))

    def dump(argv, stdout, **kw):
        assert "--uid=toplytespy" in argv and "secret" not in str(argv)
        stdout.write(b"dump")

    monkeypatch.setattr(subprocess, "run", dump)
    monkeypatch.setattr(ops, "cmd", lambda *args: None)
    ops.backup()
    assert next(state.glob("*.dump")).read_bytes() == b"dump"
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://bot:secret%21@localhost:5432/test?sslmode=require"
    )

    def execute(exe, argv, env):
        assert (
            env["PGPASSWORD"] == "secret!"
            and env["PGDATABASE"] == "test"
            and env["PGSSLMODE"] == "require"
        )
        assert "secret" not in str(argv)

    monkeypatch.setattr(os, "execve", execute)
    exec(ops.DUMP, {})


def test_heartbeats_and_recovery(state, monkeypatch):
    calls = []

    def system(*args):
        calls.append(args)
        return "active"

    monkeypatch.setattr(ops, "system", system)
    monkeypatch.setattr(ops, "release", lambda repo: dict(state="current"))
    t = time.time() - 1
    main.heartbeat("poll")
    assert not ops.healthy(t)
    main.heartbeat("worker")
    assert ops.healthy(t) and not ops.healthy(t + 5)
    (state / "worker").unlink()
    monkeypatch.setattr(ops.time, "sleep", lambda n: None)
    monkeypatch.setattr(ops, "uptime", lambda: 1000)
    ops.supervise(state)
    ops.supervise(state)
    assert calls.count(("restart", ops.BOT)) == 1
    assert not ops.read(state / "recovery.json")["ok"]


def test_owner_dashboard_and_alerts(b, state):
    setup(b)
    for name in ("minute.enabled", "ops.enabled", "minute.error"):
        (state / name).touch()
    ops.store(state / "release.json", dict(state="manual", attempt=b.clock[0], rev="ff123456"))
    ops.store(
        state / "inventory.json",
        dict(
            count=12000, free=2**30, total=20 * 2**30, size=300, at=b.clock[0], checked=b.clock[0]
        ),
    )
    msg(b, 3, "/admin")
    assert "ff123456" in str(b.out[-1])
    assert "12000" in monitoring.dashboard(b, True)
    msg(b, 1, "/admin")
    assert "ff123456" not in str(b.out[-1])
    b.tick()
    n = b.val("select count(*) from jobs")
    b.tick()
    assert n == b.val("select count(*) from jobs")
    assert {"zip_count", "capacity_Drive_95", "release_manual", "delta_stalled"} <= {
        r["k"] for r in b.q("select k from alerts")
    }


def test_install_checks_user_and_writes_isolated_units(state, monkeypatch):
    from pathlib import Path

    repo = state / "repo-dir"
    repo.mkdir()
    (repo / ".git").mkdir()
    (state / "minute.enabled").touch()
    monkeypatch.setattr(ops, "ENV", state / "env")
    ops.ENV.touch()
    monkeypatch.setattr(ops, "BIN", state / "helper")
    monkeypatch.setattr(ops, "UNITS", state)
    state.chmod(0o2750)
    monkeypatch.setattr(ops.pwd, "getpwnam", lambda name: SimpleNamespace(pw_gid=os.getgid()))
    orig = Path.lstat

    def root(path):
        info = orig(path)
        return os.stat_result((*info[:4], 0, *info[5:]))

    monkeypatch.setattr(Path, "lstat", root)
    calls = []
    user = "root"

    def system(*args):
        calls.append(args)
        if "User" in args:
            return user
        if "WorkingDirectory" in args:
            return str(repo)
        return "loaded"

    monkeypatch.setattr(ops, "system", system)
    monkeypatch.setattr(ops, "restart", lambda: True)
    with pytest.raises(ValueError, match="user"):
        ops.install(repo)
    user = "toplytespy"
    ops.install(repo)
    ops.install(repo)
    assert ("enable", "--now", "toplyte-ops.timer") in calls
    assert (state / "ops.enabled").is_file()
    assert ops.BIN.read_bytes() == Path(ops.__file__).read_bytes()
    ops.BIN.write_bytes(b"foreign")
    with pytest.raises(ValueError, match="differs"):
        ops.install(repo)
