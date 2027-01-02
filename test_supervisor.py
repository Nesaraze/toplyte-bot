import ctypes
import hashlib
import io
import json
import os
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pgserver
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
    assert report["recent"] == [(1798052340, 3)]
    data = b"bad"
    with pytest.raises(ops.Failure, match="mismatch"):
        ops.audit_drive()
    files.append(file)
    with pytest.raises(ops.Failure, match="unique"):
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
    libpq = ctypes.CDLL(str(Path(pgserver.__file__).parent / "pginstall/lib/libpq.so.5"))
    monkeypatch.setattr(ctypes, "CDLL", lambda name: libpq)
    exec(ops.DUMP, {})
    monkeypatch.setenv(
        "DATABASE_URL",
        "dbname=test user=bot host=/run/postgresql password='secret!' sslmode=require",
    )
    exec(ops.DUMP, {})
    for bad in ("user=bot", "not a connection"):
        monkeypatch.setenv("DATABASE_URL", bad)
        with pytest.raises(SystemExit):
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
    dropin = state / "toplyte-spy.service.d/80-toplyte-health.conf"
    timer = state / "toplyte-ops.timer"
    timer.write_text(ops.OLD_TIMER)
    dropin.write_text(ops.OLD_DROPIN)
    ops.BIN.write_bytes(b"known")
    monkeypatch.setattr(ops, "PREVIOUS", hashlib.sha256(b"known").hexdigest())
    ops.install(repo)
    assert timer.read_text() == ops.TIMER
    assert dropin.read_text() == ops.DROPIN
    assert ("enable", "--now", "toplyte-ops.timer") in calls
    assert (state / "ops.enabled").is_file()
    assert ops.BIN.read_bytes() == Path(ops.__file__).read_bytes()
    # An installed earlier build of this helper (with MARKER) is replaceable.
    ops.BIN.write_bytes(ops.MARKER + b"\nold rotation build")
    ops.install(repo)
    assert ops.BIN.read_bytes() == Path(ops.__file__).read_bytes()
    ops.BIN.write_bytes(b"foreign")
    with pytest.raises(ValueError, match="differs"):
        ops.install(repo)


def test_missing_changes(state, monkeypatch):
    latest = hashlib.sha256(b"latest").hexdigest()
    (state / "target").write_text("secret:folder/Archive-v29\n" + latest + "  latest.json\n")

    def run(args, **kwargs):
        if args[5] == "cat":
            return SimpleNamespace(returncode=0, stdout=b"latest")
        assert args[5] == "lsjson"
        return SimpleNamespace(returncode=3, stderr=b"secret")

    monkeypatch.setattr(subprocess, "run", run)

    def verify(reason):
        ops.periodic("inventory", 0, ops.audit_drive)
        result = ops.read(state / "inventory.json")
        assert result["error"] and result["reason"] == reason
        assert "secret" not in str(result)

    verify("probe_not_prepared")
    (state / "outgoing").mkdir()
    (state / "outgoing/pending.zip").touch()
    verify("changes_missing_probe_pending")
    (state / "hourly").touch()
    verify("changes_missing_after_upload")


def test_preflight_failure(state, monkeypatch):
    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(64, "secret")

    monkeypatch.setattr(ops.shutil, "disk_usage", lambda path: SimpleNamespace(free=2**32))
    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(ops.Failure, match="invalid_dsn"):
        ops.backup(test=True)
    assert not list(state.glob("*.partial"))


def test_check_runs_both_probes_without_rotating_backups(state, monkeypatch, capsys):
    def backup(test):
        assert test

    monkeypatch.setattr(ops, "backup", backup)
    monkeypatch.setattr(ops, "audit_drive", lambda: dict(checked=1, count=1, probe=True))
    ops.check()
    out = capsys.readouterr().out
    assert "PostgreSQL OK" in out and "Drive SHA-256 OK" in out and "probe: True" in out

    def bad(test):
        raise ValueError("secret")

    monkeypatch.setattr(ops, "backup", bad)

    def missing():
        raise ops.Failure("probe_not_prepared")

    monkeypatch.setattr(ops, "audit_drive", missing)
    with pytest.raises(SystemExit):
        ops.check()
    out = capsys.readouterr().out
    assert "secret" not in out and "PostgreSQL FAILED" in out and "Drive not verified" in out
    assert "Probe not prepared" in monitoring.inventory(lambda x: x.split("|")[-1])


def incident_jobs(b):
    from core import dec

    return [dec(row["action"])[1] for row in b.q("select action from jobs where u=3 order by id")]


def test_wallet_transitions(b, monkeypatch):
    def check(state, delay=60, bot=b):
        b.clock[0] += delay
        monkeypatch.setattr("core.wallet_status", lambda: state)
        main.monitor_wallet(bot)

    check("socket")
    assert b.val("select t from health where k='wallet_error'") == b.clock[0]
    check("service")
    check("ok")
    assert not incident_jobs(b)
    for cycle in range(2):
        check("service")
        check("service", 0)
        check("socket")
        assert len(incident_jobs(b)) == 2 * cycle
        check("conflict", bot=main.Bot(b.con, b.name, b.send))
        check("conflict", 360)
        check("ok")
        check("ok")
    jobs = incident_jobs(b)
    assert len(jobs) == 4
    assert "🔴" in jobs[0] and "Unexpected process" in jobs[0]
    assert "🟢" in jobs[1] and "00:09:00" in jobs[1]
    assert "🔴" in jobs[2] and "🟢" in jobs[3]
    assert not b.val("select 1 from health where k='incident_wallet'")
    b.alert("other", "other")
    b.alert("other", "other")
    assert incident_jobs(b).count("other") == 1


def test_audit_counts_distinct_attempts(b, state):
    for name in ("minute.enabled", "ops.enabled"):
        (state / name).touch()

    def audit(**values):
        ops.store(state / "inventory.json", dict(attempt=b.clock[0], **values))
        monitoring.notify(b)

    for i in range(3):
        audit(error=True, reason="zip_hash_mismatch", at=b.clock[0] - 600, checked=b.clock[0] - 610)
        for _ in range(10):
            b.clock[0] += 60
            monitoring.notify(b)
        assert bool(b.val("select 1 from alerts where k='inventory'")) == (i == 2)
    assert any("SHA-256 mismatch" in s for s in incident_jobs(b))
    b.context(3)
    b.manage("health")
    assert "Drive ZIP · 3 ×" in str(b.out[-1])
    monitoring.monitor_inventory(b, dict(at=b.clock[0] - 1200, checked=b.clock[0] - 1201))
    audit(at=b.clock[0] - 600, checked=b.clock[0] - 620)
    assert not b.val("select 1 from alerts where k='inventory_recovered'")
    b.clock[0] += 60
    audit(at=b.clock[0], checked=b.clock[0] - 620, count=168)
    monitoring.notify(b)
    recovered = [s for s in incident_jobs(b) if "Drive audit restored" in s]
    assert len(recovered) == 1 and "168" in recovered[0] and "00:31:00" in recovered[0]


def test_overdue_audit_and_recovery(b):
    old = b.clock[0] - 1801
    for _ in range(3):
        monitoring.monitor_inventory(b, dict(at=old, attempt=old, checked=old))
        b.clock[0] += 60
    assert "over 30 minutes" in incident_jobs(b)[0]
    monitoring.monitor_inventory(b, {})
    assert len(incident_jobs(b)) == 1
    monitoring.monitor_inventory(b, dict(at=b.clock[0], checked=old))
    assert "00:03:00" in incident_jobs(b)[1]


def test_retention_drops_only_verified_old_batches(state, monkeypatch):
    local = ops.LOCAL
    now = datetime.now(local)
    latest = hashlib.sha256(b"latest").hexdigest()
    (state / "target").write_text("remote:folder/Archive-v29\n" + latest + "  latest.json\n")

    def name(day, hour=12):
        stamp = datetime(day.year, day.month, day.day, hour, tzinfo=local)
        return stamp.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + "a" * 64 + ".zip"

    def bundle(day):
        # Same shape as daily(): the covered UTC+3 date plus the outer SHA-256.
        return {"Name": f"{day}-" + "b" * 64 + ".zip", "Size": 10}

    today = now.date()
    days = {n: today - timedelta(days=n) for n in (1, 3, 20, 40)}
    files = [{"Name": name(days[n]), "Size": 100 + n} for n in days] + [
        {"Name": "ignore"},
        {"Name": "0" * 64 + ".zip"},
        {"Name": name(today)},
    ]
    daily = [
        bundle(days[3]),
        bundle(days[20]),
        {"Name": "20200101-" + "c" * 64 + ".zip"},
    ]  # old style
    listing = {"Changes": files, "Daily": daily}
    deleted = []

    def rc(action, path, *args):
        if action == "lsjson":
            return json.dumps(listing[path.rsplit("/", 1)[1]])
        if action == "about":
            return '{"free":100,"total":200}'
        return b"latest" if path.endswith("LATEST.json") else b""

    def cmd(*args, timeout=60, cwd=None):
        deleted.append(args)
        return b""

    monkeypatch.setattr(ops, "rc", rc)
    monkeypatch.setattr(ops, "cmd", cmd)
    # The batch in the current receipt is never deleted, even when it is old.
    ops.store(state / "minute.json", dict(sha="a" * 64, at=1))
    report = ops.retention()
    assert report["removed"] == 0 and not deleted
    (state / "minute.json").unlink()
    # Days 1 and 3 are recent, day 40 has no daily bundle, only day 20 rotates.
    report = ops.retention()
    assert report["removed"] == 1 and report["freed"] == 120
    assert report["days"] == 14 and report["deferred"] == 0 and report["unverified"] == 1
    (call,) = deleted
    assert "delete" in call and "--drive-use-trash=false" in call
    tmp = call[call.index("--files-from-raw") + 1]
    assert Path(tmp).name == "names"
    names = state / "retention-days"
    names.write_text("30\n")
    deleted.clear()
    assert ops.retention_days() == 30
    assert ops.retention()["removed"] == 0 and not deleted
    names.write_text("3\n")
    assert ops.retention_days() == 14
    names.write_text("off\n")
    deleted.clear()
    report = ops.retention()
    assert report == dict(at=report["at"], days=0) and not deleted
    names.write_text("21\n")
    assert ops.retention_days() == 21
    names.unlink()
    assert ops.retention_days() == 14

    # Without Daily the newest old day is kept and nothing is deleted.
    def missing(action, path, *args):
        if path.endswith("/Daily"):
            raise ops.Failure("rclone_lsjson_3")
        return rc(action, path, *args)

    monkeypatch.setattr(ops, "rc", missing)
    report = ops.retention()
    assert report["removed"] == 0 and report["unverified"] == 2 and not deleted

    # Only an explicit allowlist reaches rclone and one run is bounded.
    monkeypatch.setattr(ops, "rc", rc)
    monkeypatch.setattr(ops, "RETENTION_LIMIT", 1)
    daily.append(bundle(days[40]))
    (state / "retention-days").write_text("\n")
    deleted.clear()
    report = ops.retention()
    assert report["removed"] == 1 and report["deferred"] == 1 and report["unverified"] == 0
    (call,) = deleted
    assert call[5] == "delete" and call[6].endswith("Archive-v29/Changes")


def test_retention_status_page_and_supervise(state, b, monkeypatch):
    setup(b)
    for name in ("minute.enabled", "ops.enabled"):
        (state / name).touch()

    def tr(text):
        return text.split("|")[0]

    assert "нет данных" in monitoring.retention(tr) or "no data" in monitoring.retention(tr)
    now = b.clock[0]
    ops.store(
        state / "retention.json",
        dict(
            at=now,
            attempt=now,
            days=14,
            cutoff=now - 14 * 86400,
            removed=42,
            freed=5 * 2**20,
            deferred=3,
            unverified=2,
        ),
    )
    text = monitoring.retention(tr)
    assert "14" in text and "42" in text and "5.0 MiB" in text
    assert "3" in text and "2" in text
    ops.store(state / "retention.json", dict(attempt=now, error=True, reason="daily_missing"))
    text = monitoring.retention(tr)
    assert "daily" in text.lower() or "Daily" in text
    ops.store(state / "retention.json", dict(attempt=now - 10000, days=14, removed=1, freed=0))
    assert "⚠️" in monitoring.retention(tr)

    # A failed rotation raises one alert per hour, not on every tick.
    ops.store(
        state / "retention.json", dict(attempt=b.clock[0], error=True, reason="daily_missing")
    )
    b.tick()
    b.tick()
    assert b.val("select count(*) from alerts where k='retention_failed'") == 1

    # Old ZIPs that stay because Daily is missing trigger a reminder, not silence.
    ops.store(
        state / "retention.json",
        dict(attempt=b.clock[0], days=14, removed=0, freed=0, deferred=0, unverified=2),
    )
    b.clock[0] += 60
    monitoring.notify(b)
    assert b.val("select count(*) from alerts where k='retention_blocked'") == 1
    b.clock[0] += 10000
    ops.store(state / "retention.json", {})
    b.q("delete from alerts where k='retention_blocked'")
    monitoring.notify(b)
    assert not b.val("select 1 from alerts where k='retention_blocked'")


def test_supervise_rotates_only_after_successful_audit(state, monkeypatch):
    now = 1800000000
    (state / "minute.enabled").touch()
    runs = []
    audit = [dict(at=now, checked=now, count=1, size=1)]

    def failing():
        raise ops.Failure("no_receipt")

    monkeypatch.setattr(ops, "release", lambda repo: dict(state="current"))
    monkeypatch.setattr(ops, "system", lambda *a: "active")
    monkeypatch.setattr(ops, "retention", lambda: runs.append(1) or dict(at=now, days=14))
    monkeypatch.setattr(ops, "history", lambda: None)
    monkeypatch.setattr(ops, "audit_drive", lambda: audit[0])
    monkeypatch.setattr(ops.time, "time", lambda: now)
    ops.supervise(state)
    assert len(runs) == 1 and ops.read(state / "retention.json")["days"] == 14
    monkeypatch.setattr(ops.time, "time", lambda: now + 600)
    ops.supervise(state)
    assert len(runs) == 1  # At most hourly, and the audit slot changed.
    monkeypatch.setattr(ops, "audit_drive", failing)
    monkeypatch.setattr(ops.time, "time", lambda: now + 7200)
    ops.supervise(state)
    assert len(runs) == 1
    assert ops.read(state / "inventory.json")["error"]
