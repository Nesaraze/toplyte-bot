"""Root-owned operations task. No application imports, tokens or bot commands."""

# toplyte-ops rotation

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
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

STATE = Path("/var/lib/spy-drive-status")
PRIVATE = Path("/var/lib/toplyte-maintenance")
MARKER = b"# toplyte-ops rotation"
RUNTIME = Path("/run/toplyte-spy")
UNITS = Path("/etc/systemd/system")
BOT = "toplyte-spy.service"
TASK = "toplyte-ops"
PRIOR_OPS = "04e60147017353c1cfe5909da9280023b260fd867bdc303d862b01e2042dbb9a"
PREVIOUS = "0be8e67640b92628422f505fb3a36d498668284fce3ef18dbd8661b83c9c8691"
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
OLD_TIMER = """[Unit]
Description=Supervise Toplyte every five minutes
[Timer]
OnBootSec=3min
OnUnitInactiveSec=5min
AccuracySec=10s
[Install]
WantedBy=timers.target
"""
TIMER = OLD_TIMER.replace("OnUnitInactiveSec=5min", "OnCalendar=*-*-* *:00/5:00 UTC")
OLD_DROPIN = """[Service]
RuntimeDirectory=toplyte-spy
RuntimeDirectoryMode=0750
Restart=always
RestartSec=10s
"""


# Allow the producer to write only its own spool under ProtectSystem=strict.
DROPIN = OLD_DROPIN + "ReadWritePaths=-/var/lib/spy-drive-status/outgoing\n"


class Failure(RuntimeError):
    """Only static labels and numeric codes may reach status files or logs."""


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
        stage = Path(args[0]).name
        if stage == "rclone":
            stage += "_" + args[5]
            if args[5] == "cat":
                stage += "_latest" if args[6].endswith("/LATEST.json") else "_zip"
        elif stage == "git":
            stage += "_" + args[1]
        raise Failure(f"{stage}_{result.returncode}")
    return result.stdout


def system(*args):
    return cmd("/usr/bin/systemctl", *args).decode().strip()


def rc(*args):
    return cmd("/usr/bin/rclone", "--config", CONFIG, "--retries", "2", *args, timeout=150)


def recent_archives(batches):
    # ZIP names encode creation time in UTC, not the time of a later retry.
    recent = []
    for item in sorted(batches, key=lambda f: f["Name"], reverse=True)[:6]:
        try:
            created = datetime.strptime(item["Name"][:16], "%Y%m%dT%H%M%S%z")
            recent.append((int(created.timestamp()), item["Size"]))
        except (ValueError, OverflowError):
            continue
    return recent


def destination():
    # Only trust the destination recorded by the existing root-owned full job.
    remote, expected = (STATE / "target").read_text().splitlines()
    if remote.startswith("-") or not re.fullmatch(r"[\w. -]+:[^\r\n]*/Archive-v29", remote):
        raise ValueError("Invalid archive destination")
    latest = rc("cat", remote + "/LATEST.json", "--count", "65536")
    if hashlib.sha256(latest).hexdigest() != expected.split()[0]:
        raise Failure("latest_mismatch")
    return remote


def is_batch(name):
    return re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[a-f0-9]{64}\.zip", name)


def audit_drive():
    remote = destination()
    folder = remote + "/Changes"
    receipt = read(STATE / "minute.json")
    scanned = int(time.time())
    try:
        files = json.loads(rc("lsjson", folder, "--files-only", "--max-depth", "1"))
    except Failure as exc:
        if str(exc) != "rclone_lsjson_3":
            raise
        if receipt or (STATE / "hourly").exists():
            raise Failure("changes_missing_after_upload") from None
        if not (STATE / "outgoing/pending.zip").exists():
            raise Failure("probe_not_prepared") from None
        raise Failure("changes_missing_probe_pending") from None
    batches = [f for f in files if is_batch(f["Name"])]
    sha = receipt.get("sha")
    if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{64}", sha):
        raise Failure("no_receipt")
    matches = [f for f in batches if f["Name"].endswith("-" + sha + ".zip")]
    if len(matches) != 1 or not 0 < matches[0]["Size"] <= 64 * 1024**2:
        raise Failure("zip_not_unique_or_missing")
    data = rc("cat", folder + "/" + matches[0]["Name"], "--count", str(matches[0]["Size"] + 1))
    if len(data) != matches[0]["Size"] or hashlib.sha256(data).hexdigest() != sha:
        raise Failure("zip_hash_mismatch")
    result = dict(
        probe=receipt.get("probe", "unknown"),
        at=scanned,
        checked=receipt["at"],
        recent=recent_archives(batches),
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


# Run in the unprivileged transient unit. Let the system PostgreSQL client
# parse both URI and keyword DSNs, including escaped values and Unix sockets.
# libpq-fe.h: PQconninfoOption exposes the actual PG* variable for each option.
DUMP = """
import ctypes as ct
import os
class Option(ct.Structure):
    _fields_ = [(k, ct.c_char_p) for k in ('keyword','envvar','compiled','val','label','dispchar')] + [('dispsize', ct.c_int)]
pq = ct.CDLL('libpq.so.5')
pq.PQconninfoParse.argtypes = [ct.c_char_p, ct.POINTER(ct.c_char_p)]
pq.PQconninfoParse.restype = ct.POINTER(Option)
pq.PQconninfoFree.argtypes = [ct.POINTER(Option)]
pq.PQconninfoFree.restype = None
options = pq.PQconninfoParse(os.environb.get(b'DATABASE_URL', b''), None)
if not options:
    raise SystemExit(64)
env = {'PATH':'/usr/bin:/bin'}
try:
    for item in options:
        if not item.keyword:
            break
        if item.val is None:
            continue
        if not item.envvar or not item.envvar.startswith(b'PG'):
            raise SystemExit(65)
        env[item.envvar.decode('ascii')] = os.fsdecode(item.val)
finally:
    pq.PQconninfoFree(options)
if not env.get('PGDATABASE'):
    raise SystemExit(66)
os.execve('/usr/bin/pg_dump', ['/usr/bin/pg_dump','-w','-Fc','--no-owner'], env)
"""


def backup(test=False):
    # Run PostgreSQL client as the same unprivileged user, not as root. systemd
    # reads the existing EnvironmentFile; no database URI appears in argv.
    if shutil.disk_usage(PRIVATE).free < 2**30:
        raise Failure("backup_space")
    target = PRIVATE / f"database-{int(time.time())}.dump"
    temp = target.with_suffix(f".{os.getpid()}.partial")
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
        if test:
            return
        temp.replace(target)
        for old in sorted(PRIVATE.glob("database-*.dump"))[:-3]:
            old.unlink()
    except subprocess.CalledProcessError as exc:
        reason = {64: "invalid_dsn", 65: "unsupported_dsn_option", 66: "missing_dbname"}.get(
            exc.returncode, f"pg_dump_unit_{exc.returncode}"
        )
        raise Failure(reason) from None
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
    if name == "inventory" and seconds:
        # Wall-clock slots tolerate systemd scheduling jitter.
        if last.get("attempt", 0) // seconds == now // seconds:
            return
    elif now - last.get("attempt", 0) < seconds:
        return
    try:
        data = action()
    except Exception as exc:
        reason = str(exc) if isinstance(exc, Failure) else type(exc).__name__
        print(name, reason, flush=True)
        data = dict(last, error=True, reason=reason)
    store(path, dict(data, attempt=now))


def inv_ok(path):
    data = read(path)
    return bool(data.get("at")) and not data.get("error")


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
        periodic("inventory", 600, audit_drive)
        # Rotate old minute ZIPs only after the audit confirmed what is on Drive.
        if inv_ok(STATE / "inventory.json"):
            periodic("retention", 3600, retention)
        history()


# Fixed actions only. The bot never supplies commands, filenames or destinations.
ACTIONS = "toplyte-drive-actions"
DAILY = "toplyte-drive-daily"
UPGRADE = "6c35b4ec1e33a60b31f5b06db225ff3b9bce0d0fb42ecdf9a77940d998ee6c75"
LOCAL = timezone(timedelta(hours=3))


def task_units():
    files = {}
    for name, mode, timer in (
        (ACTIONS, "actions", "OnBootSec=30s\nOnUnitInactiveSec=30s"),
        (DAILY, "daily", "OnCalendar=*-*-* 00:30:00 UTC\nPersistent=true"),
    ):
        files[UNITS / (name + ".service")] = f"""[Unit]
Description=Drive {mode}
After=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I /usr/local/sbin/toplyte-ops.py {mode}
TimeoutStartSec=2h
PrivateTmp=yes
NoNewPrivileges=yes
UMask=0077
""".encode()
        files[UNITS / (name + ".timer")] = f"""[Unit]
Description=Drive {mode} scheduler
[Timer]
{timer}
AccuracySec=3s
[Install]
WantedBy=timers.target
""".encode()
    return files


def history():
    path = STATE / "drive-history.json"
    data = read(path)
    inv = read(STATE / "inventory.json")
    samples = data.get("samples", [])
    if inv.get("at") and not inv.get("error"):
        sample = [inv["at"], inv["size"], inv.get("free"), inv.get("total")]
        if samples and local_day(samples[-1][0]) == local_day(sample[0]):
            samples.pop()
        samples.append(sample)
    snapshots = data.get("snapshots", [])
    full = read(STATE / "verified.json")
    if (
        full.get("slot") in ("A", "B")
        and full.get("at")
        and (not snapshots or snapshots[-1][0] != full["at"])
    ):
        snapshots.append([full["at"], full["slot"], full["total"]])
    audits = data.get("audits", [])
    if inv.get("attempt") and (not audits or audits[-1][0] != inv["attempt"]):
        audits.append([inv["attempt"], not inv.get("error", False), inv.get("checked")])
    store(path, dict(samples=samples[-31:], snapshots=snapshots[-30:], audits=audits[-10:]))


def manual(kind):
    flag = STATE / "outgoing" / ("request-" + kind)
    try:
        info = flag.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size:
        return
    path = STATE / (kind + ".json")
    previous = read(path)
    t = int(time.time())
    flag.unlink()
    if not 0 <= t - int(info.st_mtime) <= 600:
        store(path, dict(attempt=previous.get("attempt", 0), at=t, state="failed"))
        return
    if t - previous.get("attempt", 0) < (1800 if kind == "snapshot" else 300):
        return
    result = dict(attempt=t, state="running")
    store(path, result)
    try:
        if kind == "snapshot":
            unit = "spy-archive-drive.service"
            if system("show", unit, "-p", "ActiveState", "--value") not in ("inactive", "failed"):
                result.update(state="busy")
            else:
                previous_at = read(STATE / "verified.json").get("at", 0)
                cmd("/usr/bin/systemctl", "start", unit, timeout=5400)
                if read(STATE / "verified.json").get("at", 0) < max(t, previous_at + 1):
                    raise Failure("no_verification")
                result.update(state="ok")
        elif kind == "integrity":
            inv = audit_drive()
            result.update(state="ok", checked=inv["checked"])
    except Exception:
        result.update(state="failed")
    store(path, dict(result, at=int(time.time())))


def local_day(t):
    return datetime.fromtimestamp(t, LOCAL).date()


def file_hash(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def pack_day(remote, day, items, folder):
    # Stage exact allowlisted names only. Never extract or parse incoming ZIPs.
    names = sorted(item["Name"] for item in items)
    if len(names) > 2000 or not all(is_batch(name) for name in names):
        raise Failure("invalid_listing")
    total = sum(item["Size"] for item in items)
    if len(names) != len(set(names)) or any(not 0 < i["Size"] <= 64 * 1024**2 for i in items):
        raise Failure("invalid_listing")
    if total > 4 * 1024**3 or shutil.disk_usage(folder).free < 3 * total + 2**30:
        raise Failure("local_space")
    listing = folder / "names"
    listing.write_text("\n".join(names) + "\n")
    src = folder / "source"
    src.mkdir()

    def transfer(*args):
        cmd(
            "/usr/bin/rclone",
            "--config",
            CONFIG,
            "--retries",
            "2",
            *args,
            "--max-transfer",
            str(total + 16 * 1024**2) + "B",
            "--cutoff-mode",
            "hard",
            timeout=2100,
        )

    transfer(
        "copy",
        remote + "/Changes",
        str(src),
        "--files-from-raw",
        str(listing),
    )
    out = folder / "day.zip"
    with zipfile.ZipFile(out, "w") as z:
        for name in names:
            p = src / name
            if not p.is_file() or file_hash(p) != name[17:-4]:
                raise Failure("source_hash")
            with p.open("rb") as f, z.open(zipfile.ZipInfo(name), "w") as dest:
                shutil.copyfileobj(f, dest)
    if names != sorted(i["Name"] for i in day_items(remote, day)):
        raise Failure("listing_changed")
    sha = file_hash(out)
    dest = f"{remote}/Daily/{day}-{sha}.zip"
    transfer("copyto", str(out), dest, "--immutable", "--checksum")
    back = folder / "readback.zip"
    transfer("copyto", dest, str(back))
    if file_hash(back) != sha:
        raise Failure("daily_hash")
    # Only open our own byte-identical outer ZIP. Check each recovered member.
    with zipfile.ZipFile(back) as z:
        if z.namelist() != names:
            raise Failure("daily_members")
        for name in names:
            with z.open(name) as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != name[17:-4]:
                    raise Failure("daily_member_hash")
    return out.stat().st_size


def day_items(remote, day):
    files = json.loads(rc("lsjson", remote + "/Changes", "--files-only", "--max-depth", "1"))
    return [
        i
        for i in files
        if is_batch(i["Name"])
        and local_day(datetime.strptime(i["Name"][:16], "%Y%m%dT%H%M%S%z").timestamp()) == day
    ]


# Minute ZIPs pile up in Changes and consume the Drive quota. Days whose
# verified Daily bundle already exists are dropped after this many days.
RETENTION_DAYS = 14
RETENTION_LIMIT = 500


def retention_days():
    # An owner may tune the window without reinstalling; only 7..30 days count.
    try:
        text = (STATE / "retention-days").read_text().strip()
    except OSError:
        return RETENTION_DAYS
    if text in ("off", "0"):
        return 0
    if text.isdigit() and 7 <= int(text) <= 30:
        return int(text)
    return RETENTION_DAYS


def daily_day(name):
    # daily() names a bundle "<UTC+3 date>-<sha>.zip", the date it covers.
    if not isinstance(name, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}-[a-f0-9]{64}\.zip", name
    ):
        return None
    try:
        return datetime.strptime(name[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def daily_days(remote):
    # Only days with a completed, non-empty Daily bundle are safe to rotate.
    try:
        files = json.loads(rc("lsjson", remote + "/Daily", "--files-only", "--max-depth", "1"))
    except Failure as exc:
        if str(exc) == "rclone_lsjson_3":
            return set()  # No bundle yet: nothing in Changes is safe to drop.
        raise
    days = set()
    for item in files:
        day = daily_day(item["Name"])
        if day and type(item.get("Size")) is int and item["Size"] > 0:
            days.add(day)
    return days


def drop_batches(remote, names):
    # Explicit allowlisted names only, bypassing the Drive trash: otherwise the
    # quota stays consumed for another 30 days.
    if len(names) != len(set(names)) or not all(is_batch(name) for name in names):
        raise Failure("invalid_listing")
    with tempfile.TemporaryDirectory(dir=PRIVATE) as tmp:
        listing = Path(tmp) / "names"
        listing.write_text("\n".join(names) + "\n")
        command = (
            "/usr/bin/rclone",
            "--config",
            CONFIG,
            "--retries",
            "2",
            "delete",
            remote + "/Changes",
            "--files-from-raw",
            str(listing),
            "--drive-use-trash=false",
        )
        try:
            cmd(*command, timeout=900)
        except subprocess.TimeoutExpired:
            raise Failure("retention_timeout") from None


def retention():
    remote = destination()
    days = retention_days()
    if not days:
        return dict(at=int(time.time()), days=0)
    cutoff = local_day(time.time()) - timedelta(days=days)
    bundles = daily_days(remote)
    # The receipt is what audit_drive verifies: its ZIP must stay in Changes.
    receipt = read(STATE / "minute.json").get("sha")
    files = json.loads(rc("lsjson", remote + "/Changes", "--files-only", "--max-depth", "1"))
    old, unverified = [], set()
    for item in files:
        name = item.get("Name")
        if not isinstance(name, str) or not is_batch(name):
            continue
        if isinstance(receipt, str) and name.endswith("-" + receipt + ".zip"):
            continue
        try:
            created = datetime.strptime(name[:16], "%Y%m%dT%H%M%S%z")
        except (ValueError, OverflowError):
            continue  # A name that is not a date is never deleted.
        day = local_day(created.timestamp())
        if day >= cutoff:
            continue
        if day not in bundles:
            unverified.add(day)
            continue
        old.append(item)
    old.sort(key=lambda f: f["Name"])
    batch = old[:RETENTION_LIMIT]
    if batch:
        drop_batches(remote, [f["Name"] for f in batch])
    return dict(
        at=int(time.time()),
        days=days,
        cutoff=int(datetime.combine(cutoff, datetime.min.time(), LOCAL).timestamp()),
        removed=len(batch),
        freed=sum(f["Size"] for f in batch if type(f.get("Size")) is int),
        deferred=len(old) - len(batch),
        unverified=len(unverified),
    )


def daily():
    day = local_day(time.time()) - timedelta(days=1)
    remote = destination()
    items = day_items(remote, day)
    size = 0
    if items:
        quota = json.loads(rc("about", remote.split(":", 1)[0] + ":", "--json"))
        if quota.get("free", 0) < sum(i["Size"] for i in items) + 2**30:
            raise Failure("drive_space")
        with tempfile.TemporaryDirectory(dir=PRIVATE) as tmp:
            size = pack_day(remote, day, items, Path(tmp))
    return dict(at=int(time.time()), count=len(items), size=size)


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
    source = Path(__file__).read_bytes()
    files = {
        service / "80-toplyte-health.conf": DROPIN.encode(),
        **task_units(),
        BIN: source,
        UNITS / (TASK + ".service"): SERVICE.encode(),
        UNITS / (TASK + ".timer"): TIMER.encode(),
    }
    for path, data in files.items():
        if path.is_symlink():
            raise ValueError(f"Existing configuration differs: {path}")
        if not path.exists():
            continue
        current = path.read_bytes()
        if path == UNITS / (TASK + ".timer") and current == OLD_TIMER.encode():
            continue
        # Replace a known prior helper, or an installed copy of an earlier build
        # of this file (it carries MARKER) that has since been edited. A foreign
        # program without the marker is still refused.
        if path == BIN and (
            hashlib.sha256(current).hexdigest() in (PREVIOUS, PRIOR_OPS, UPGRADE)
            or (
                MARKER in current
                and hashlib.sha256(current).hexdigest() != hashlib.sha256(data).hexdigest()
            )
        ):
            continue
        if path == service / "80-toplyte-health.conf" and current == OLD_DROPIN.encode():
            continue
        if current != data:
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
    system("restart", TASK + ".timer")
    for name in (ACTIONS, DAILY):
        system("enable", "--now", name + ".timer")
    atomic(STATE / "drive-tools.enabled", b"1")
    atomic(STATE / "ops.enabled", b"1")
    system("start", "--no-block", TASK + ".service")
    print("Monitoring active. Check /admin and /gdrive.")


def check():
    print("Checking PostgreSQL dump and catalog...", flush=True)
    try:
        backup(test=True)
    except Exception as exc:
        print(
            "PostgreSQL FAILED:",
            str(exc) if isinstance(exc, Failure) else type(exc).__name__,
        )
        failed = True
    else:
        print("PostgreSQL OK", flush=True)
        failed = False
    print("Checking Drive...", flush=True)
    periodic("inventory", 0, audit_drive)
    result = read(STATE / "inventory.json")
    if result.get("error") or not result.get("checked"):
        print(
            "Drive not verified; pending:",
            (STATE / "outgoing/pending.zip").exists(),
            "upload error:",
            (STATE / "minute.error").exists(),
            "hourly:",
            (STATE / "hourly").exists(),
        )
        failed = True
    else:
        print(
            "Drive SHA-256 OK; ZIP:",
            result["count"],
            "probe:",
            result["probe"],
        )
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        if os.geteuid() != 0:
            raise ValueError("Run as root")
        PRIVATE.mkdir(exist_ok=True, mode=0o700)
        if sys.argv[1:] == ["check"]:
            check()
        elif sys.argv[1:] == ["install"]:
            install(Path(__file__).resolve().parents[1])
        elif sys.argv[1:] in (["actions"], ["daily"]):
            if (STATE / "minute.enabled").exists() and (STATE / "hourly").exists():
                if sys.argv[1] == "daily":
                    periodic("daily", 0, daily)
                else:
                    manual("integrity")
                    manual("snapshot")
        elif sys.argv[1:] == ["run"]:
            supervise(Path((PRIVATE / "repo").read_text()))
        else:
            raise ValueError("Expected install, check or run")
    except Exception as exc:
        raise SystemExit(f"Supervisor: {exc}") from None
