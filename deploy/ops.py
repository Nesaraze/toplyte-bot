"""Root-owned operations task. No application imports, tokens or bot commands."""

import hashlib
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

STATE = Path("/var/lib/spy-drive-status")
PRIVATE = Path("/var/lib/toplyte-maintenance")
RUNTIME = Path("/run/toplyte-spy")
UNITS = Path("/etc/systemd/system")
BOT = "toplyte-spy.service"
TASK = "toplyte-ops"
BIN = Path("/usr/local/sbin/toplyte-ops.py")
CONFIG = Path("/etc/shop-bot-rclone.conf")
ENV = Path("/etc/toplyte-spy/bot.env")
REPO = "Nesaraze/toplyte-bot"
SERVICE = """[Unit]
Description=Toplyte backup audit, recovery and checked releases
After=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I /usr/local/sbin/toplyte-ops.py run
TimeoutStartSec=20min
UMask=0022
PrivateTmp=yes
NoNewPrivileges=yes
"""
TIMER = """[Unit]
Description=Supervise Toplyte every five minutes
[Timer]
OnBootSec=3min
OnUnitInactiveSec=5min
AccuracySec=10s
[Install]
WantedBy=timers.target
"""
DROPIN = """[Service]
RuntimeDirectory=toplyte-spy
RuntimeDirectoryMode=0750
Restart=always
RestartSec=10s
"""


def atomic(path, content, mode=0o640):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        file = Path(tmp.name)
        try:
            tmp.write(content)
            tmp.flush()
            os.fchmod(tmp.fileno(), mode)
            os.fsync(tmp.fileno())
            os.replace(file, path)
        finally:
            file.unlink(missing_ok=True)


def store(path, data):
    atomic(path, json.dumps(data).encode())


def read(path):
    try:
        data = json.loads(path.read_bytes())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def cmd(*args, timeout=60, cwd=None):
    result = subprocess.run(
        args, cwd=cwd, timeout=timeout, capture_output=True, stdin=subprocess.DEVNULL
    )
    if result.returncode:
        raise RuntimeError(f"{Path(args[0]).name}: exit {result.returncode}")
    return result.stdout


def system(*args):
    return cmd("/usr/bin/systemctl", *args).decode().strip()


def rc(*args):
    return cmd("/usr/bin/rclone", "--config", CONFIG, "--retries", "2", *args, timeout=150)


def audit_drive():
    # Only trust the destination recorded by the existing root-owned full job.
    remote, expected = (STATE / "target").read_text().splitlines()
    if remote.startswith("-") or not re.fullmatch(r"[\w. -]+:[^\r\n]*/Archive-v29", remote):
        raise ValueError("Invalid archive destination")
    latest = rc("cat", remote + "/LATEST.json", "--count", "65536")
    if hashlib.sha256(latest).hexdigest() != expected.split()[0]:
        raise ValueError("Snapshot changed or unavailable")
    folder = remote + "/Changes"
    receipt = read(STATE / "minute.json")
    files = json.loads(rc("lsjson", folder, "--files-only", "--max-depth", "1"))
    batches = [f for f in files if re.fullmatch(r"\d{8}T\d{6}Z-[a-f0-9]{64}\.zip", f["Name"])]
    sha = receipt.get("sha")
    if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{64}", sha):
        raise ValueError("No receipt")
    matches = [f for f in batches if f["Name"].endswith("-" + sha + ".zip")]
    if len(matches) != 1 or not 0 < matches[0]["Size"] <= 64 * 1024**2:
        raise ValueError("No unique matching package")
    data = rc("cat", folder + "/" + matches[0]["Name"], "--count", str(matches[0]["Size"] + 1))
    if hashlib.sha256(data).hexdigest() != sha:
        raise ValueError("Read-back mismatch")
    result = dict(
        at=int(time.time()),
        checked=receipt["at"],
        count=len(batches),
        size=sum(f["Size"] for f in batches),
    )
    try:
        quota = json.loads(rc("about", remote.split(":", 1)[0] + ":", "--json"))
        for key in ("free", "total"):
            if type(quota.get(key)) is int and quota[key] >= 0:
                result[key] = quota[key]
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        pass  # Some shared drives report no account quota.
    return result


def ci_passed(sha):
    if not re.fullmatch("[0-9a-f]{40}", sha):
        return False
    url = f"https://api.github.com/repos/{REPO}/actions/workflows/ci.yml/runs?branch=main&event=push&head_sha={sha}&per_page=1"
    with urllib.request.urlopen(url, timeout=15) as response:
        runs = json.load(response)["workflow_runs"]
    return bool(
        runs
        and runs[0]["head_sha"] == sha
        and runs[0]["head_branch"] == "main"
        and runs[0]["event"] == "push"
        and runs[0]["conclusion"] == "success"
    )


def healthy(since):
    # The bot writes these only after a successful database heartbeat.
    try:
        return system("is-active", BOT) == "active" and all(
            stat.S_ISREG((RUNTIME / k).lstat().st_mode) and (RUNTIME / k).lstat().st_mtime >= since
            for k in ("poll", "worker")
        )
    except (OSError, RuntimeError):
        return False


def restart():
    start = time.time()
    system("restart", BOT)
    for _ in range(30):
        time.sleep(3)
        if healthy(start):
            return True
    return False


# Isolated interpreter in the transient unprivileged unit. No shell expansion,
# no secrets on the command line. Reject unsupported URI options, never ignore them.
DUMP = """
import os
from urllib.parse import urlsplit, unquote, parse_qsl
url = urlsplit(os.environ['DATABASE_URL'])
if url.scheme not in ('postgres', 'postgresql') or not url.path[1:] or url.fragment:
    raise ValueError('Expected PostgreSQL URI')
env = {'PATH':'/usr/bin:/bin', 'PGDATABASE':unquote(url.path[1:])}
for k,v in dict(host=url.hostname, port=url.port, user=url.username, password=url.password).items():
    if v is not None:
        env['PG'+k.upper()] = unquote(str(v))
for k,v in parse_qsl(url.query, strict_parsing=True):
    if k not in ('sslmode','host','port','sslrootcert','sslcert','sslkey','connect_timeout'):
        raise ValueError('Unsupported option')
    env['PG'+k.upper()] = v
os.execve('/usr/bin/pg_dump', ['pg_dump','-w','-Fc','--no-owner'], env)
"""


def backup():
    # Run PostgreSQL client as the same unprivileged user, not as root. systemd
    # reads the existing EnvironmentFile; no database URI appears in argv.
    if shutil.disk_usage(PRIVATE).free < 2**30:
        raise RuntimeError("Insufficient backup space")
    target = PRIVATE / f"database-{int(time.time())}.dump"
    temp = target.with_suffix(".partial")
    try:
        with temp.open("xb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            subprocess.run(
                [
                    "/usr/bin/systemd-run",
                    "--quiet",
                    "--pipe",
                    "--wait",
                    "--collect",
                    "--uid=toplytespy",
                    f"--property=EnvironmentFile={ENV}",
                    "--property=RuntimeMaxSec=450",
                    "/usr/bin/python3",
                    "-I",
                    "-c",
                    DUMP,
                ],
                stdout=stream,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=480,
            )
            stream.flush()
            os.fsync(stream.fileno())
        cmd("/usr/bin/pg_restore", "--list", temp)
        temp.replace(target)
        for old in sorted(PRIVATE.glob("database-*.dump"))[:-3]:
            old.unlink()
    finally:
        temp.unlink(missing_ok=True)


def release(repo):
    def git(*args):
        return cmd("/usr/bin/git", *args, cwd=repo, timeout=90).decode().strip()

    journal = PRIVATE / "pending.json"
    pending = read(journal)

    def rollback(old, new):
        store(PRIVATE / "blocked.json", {"sha": new})
        if (
            git("rev-parse", "HEAD") != new
            or git("status", "--porcelain")
            or git("branch", "--show-current") != "main"
        ):
            return dict(result, state="rollback_failed")
        git("reset", "--keep", old)
        journal.unlink()
        return dict(result, rev=old[:8], state="rollback" if restart() else "rollback_failed")

    old = git("rev-parse", "HEAD")
    result = {"rev": old[:8], "at": int(time.time())}
    if pending:
        if old != pending["old"]:
            return rollback(pending["old"], pending["new"])
        journal.unlink()
        if not restart():
            return dict(result, state="rollback_failed")
    if git("branch", "--show-current") != "main" or git(
        "status", "--porcelain", "--untracked-files=normal"
    ):
        return dict(result, state="dirty")
    git("fetch", "--quiet", "--no-tags", f"https://github.com/{REPO}.git", "refs/heads/main")
    new = git("rev-parse", "FETCH_HEAD")
    if old == new:
        return dict(result, state="current")
    result["candidate"] = new[:8]
    if read(PRIVATE / "blocked.json").get("sha") == new:
        return dict(result, state="blocked")
    git("merge-base", "--is-ancestor", old, new)
    changed = git("diff", "--no-renames", "--name-only", old, new).splitlines()
    # Never guess migration compatibility or install root helpers unattended.
    if any(not re.fullmatch(r"[a-zA-Z0-9_]+\.py|README\.md|VERSION", p) for p in changed):
        return dict(result, state="manual")
    if not ci_passed(new):
        return dict(result, state="waiting")
    if not healthy(time.time() - 180):
        return dict(result, state="unhealthy")
    backup()
    if git("rev-parse", "HEAD") != old or git("status", "--porcelain"):
        return dict(result, state="dirty")
    if git("branch", "--show-current") != "main" or not healthy(time.time() - 180):
        return dict(result, state="unhealthy")
    store(journal, dict(old=old, new=new))
    git("merge", "--ff-only", "--no-overwrite-ignore", new)
    try:
        if restart():
            journal.unlink()
            return dict(result, state="updated", rev=new[:8])
    except (RuntimeError, OSError, subprocess.TimeoutExpired):
        pass
    return rollback(old, new)


def periodic(name, seconds, action):
    path = STATE / (name + ".json")
    last = read(path)
    now = int(time.time())
    if now - last.get("attempt", 0) < seconds:
        return
    try:
        data = action()
    except Exception as exc:
        print(name, type(exc).__name__, flush=True)
        data = dict(last, error=True)
    store(path, dict(data, attempt=now))


def uptime():
    return float(Path("/proc/uptime").read_text().split()[0])


def supervise(repo):
    now = int(time.time())
    prior = read(STATE / "recovery.json")
    if (
        not (PRIVATE / "pending.json").exists()
        and not healthy(now - 300)
        and now - prior.get("at", 0) > 1800
    ):
        # Respect an intentional stop; only rescue a failed or stalled bot.
        state = system("show", BOT, "-p", "ActiveState", "--value")
        if state in ("active", "failed") and uptime() > 300:
            store(STATE / "recovery.json", dict(at=now, ok=False))
            store(STATE / "recovery.json", dict(at=now, ok=restart()))
    periodic("release", 0 if (PRIVATE / "pending.json").exists() else 840, lambda: release(repo))
    if (STATE / "minute.enabled").exists():
        for timer in ("spy-drive-minute.timer", "spy-archive-drive.timer"):
            if system("show", timer, "-p", "ActiveState", "--value") == "failed":
                system("restart", timer)
        periodic(
            "inventory",
            3300 if not read(STATE / "inventory.json").get("error") else 600,
            audit_drive,
        )


def install(repo):
    if not (STATE / "minute.enabled").exists():
        raise ValueError("Minute integration not installed")
    if system("show", BOT, "-p", "User", "--value") != "toplytespy":
        raise ValueError("Unexpected bot user")
    account = pwd.getpwnam("toplytespy")
    for path in (STATE, repo, repo / ".git", PRIVATE):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid or info.st_mode & 0o022:
            raise ValueError(f"Expected root-owned directory: {path}")
    if STATE.stat().st_gid != account.pw_gid or not STATE.stat().st_mode & stat.S_ISGID:
        raise ValueError("Invalid status group")
    if Path(system("show", BOT, "-p", "WorkingDirectory", "--value")).resolve() != repo:
        raise ValueError("Bot working directory mismatch")
    if not ENV.is_file():
        raise ValueError("Missing bot EnvironmentFile")
    if not all(Path("/usr/bin", name).is_file() for name in ["pg_dump", "pg_restore"]):
        print("PostgreSQL tools missing: automatic updates will fail closed until installed.")
    service = UNITS / "toplyte-spy.service.d"
    files = {
        service / "80-toplyte-health.conf": DROPIN.encode(),
        BIN: Path(__file__).read_bytes(),
        UNITS / (TASK + ".service"): SERVICE.encode(),
        UNITS / (TASK + ".timer"): TIMER.encode(),
    }
    for path, data in files.items():
        if path.is_symlink() or (path.exists() and path.read_bytes() != data):
            raise ValueError(f"Existing configuration differs: {path}")
    service.mkdir(exist_ok=True)
    atomic(PRIVATE / "repo", str(repo).encode(), 0o600)
    for path, data in files.items():
        atomic(path, data, 0o700 if path == BIN else 0o644)
    system("daemon-reload")
    if not restart():
        raise RuntimeError("No fresh bot heartbeats; check toplyte-spy.service")
    if system("show", "toplyte-spy-update.timer", "-p", "LoadState", "--value") == "loaded":
        system("disable", "--now", "toplyte-spy-update.timer")
    system("enable", "--now", TASK + ".timer")
    atomic(STATE / "ops.enabled", b"1")
    system("start", "--no-block", TASK + ".service")
    print("Monitoring active. Check /admin and /gdrive.")


if __name__ == "__main__":
    try:
        if os.geteuid() != 0:
            raise ValueError("Run as root")
        PRIVATE.mkdir(exist_ok=True, mode=0o700)
        if sys.argv[1:] == ["install"]:
            install(Path(__file__).resolve().parents[1])
        elif sys.argv[1:] == ["run"]:
            supervise(Path((PRIVATE / "repo").read_text()))
        else:
            raise ValueError("Expected install or run")
    except Exception as exc:
        raise SystemExit(f"Supervisor: {exc}") from None
