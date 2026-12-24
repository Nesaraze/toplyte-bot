"""Installer and isolated systemd uploader for an existing Archive-v29 deployment.

Only this root-owned, stdlib-only program invokes rclone. It neither imports the
bot checkout at runtime nor interprets the contents of user-provided archives.
"""

import argparse
import hashlib
import json
import os
import pwd
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path

ROOT = Path("/var/lib/spy-drive-status")
SCRIPT = Path("/usr/local/sbin/spy-archive-drive")
BACKUP = SCRIPT.with_name("spy-archive-drive.before-minute")
HELPER = Path("/usr/local/sbin/spy-drive-minute.py")
CONFIG = Path("/etc/shop-bot-rclone.conf")
UNITS = Path("/etc/systemd/system")
OVERRIDE = UNITS / "spy-archive-drive.timer.d/zz-minute-hourly.conf"
FULL_TIMER = "spy-archive-drive.timer"
TIMER = "spy-drive-minute.timer"
SERVICE = "spy-drive-minute.service"
HOURLY = b"[Timer]\nOnCalendar=\nOnCalendar=*-*-* *:00:00 UTC\nAccuracySec=1s\nPersistent=true\n"
SCHEDULE = b"""[Unit]
Description=Upload incremental archive once per minute
[Timer]
OnCalendar=*-*-* *:*:00 UTC
AccuracySec=1s
Persistent=true
[Install]
WantedBy=timers.target
"""
WORKER = b"""[Unit]
Description=Publish an immutable archive delta with rclone
After=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I /usr/local/sbin/spy-drive-minute.py upload
TimeoutStartSec=6min
UMask=0077
PrivateTmp=yes
NoNewPrivileges=yes
ProtectHome=yes
"""
# Capture the destination from the known working uploader. Never evaluate shell
# variables in Python or pass credentials from the bot. Bind to its exact LATEST.
ANCHOR = 'rc copyto latest.json "$base/Archive-v29/LATEST.json" --checksum'
BIND = r"""(
    umask 077
    _minute_dir=/var/lib/spy-drive-status
    _minute_tmp=$(mktemp "$_minute_dir/.target.XXXXXXXX") || exit 1
    printf '%s\n' "$base/Archive-v29" > "$_minute_tmp" &&
    sha256sum latest.json >> "$_minute_tmp" &&
    mv -fT "$_minute_tmp" "$_minute_dir/target"
) || echo 'Minute archive destination unavailable' >&2"""


def patch(source):
    lines = source.split("\n")
    if (
        lines.count(ANCHOR) != 1
        or "_spy_publish=" not in source
        or "_minute_dir=" in source
        or "drive_outbox" in source.lower()
    ):
        raise ValueError("Unexpected archive script; install the v29 status integration first")
    lines.insert(lines.index(ANCHOR) + 1, BIND)
    return "\n".join(lines).encode()


def write(path, data, mode=0o640):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def checked(path):
    info = path.lstat()
    if info.st_uid or info.st_mode & 0o022 or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Unsafe owner or permissions: {path}")
    return path.read_bytes()


def system(*args):
    subprocess.run(["/usr/bin/systemctl", *args], check=True, timeout=30)


def rclone(*args):
    result = subprocess.run(
        ["/usr/bin/rclone", "--config", str(CONFIG), "--retries", "2", *args],
        capture_output=True,
        timeout=150,
    )
    if result.returncode:
        raise RuntimeError(f"rclone {args[0]} failed ({result.returncode})")
    return result.stdout


def destination():
    remote, checksum = checked(ROOT / "target").decode().splitlines()
    if not re.fullmatch(r"[\w. -]+:[^\r\n]*/Archive-v29", remote) or remote.startswith("-"):
        raise ValueError("Unknown Drive destination")
    marker = ROOT / "bound"
    # Re-check the binding when the published snapshot changes.
    identity = hashlib.sha256((remote + "\n" + checksum).encode()).hexdigest().encode()
    if not marker.exists() or checked(marker) != identity:
        latest = rclone("cat", remote + "/LATEST.json", "--count", "65536")
        if hashlib.sha256(latest).hexdigest() != checksum.split()[0]:
            raise ValueError("Remote LATEST mismatch; leaving full timer unchanged")
        write(marker, identity, 0o600)
    return remote + "/Changes"


def hourly():
    if (ROOT / "hourly").exists():
        return
    OVERRIDE.parent.mkdir(exist_ok=True)
    if OVERRIDE.exists() and checked(OVERRIDE) != HOURLY:
        raise ValueError("Foreign timer override")
    write(OVERRIDE, HOURLY, 0o644)
    try:
        system("daemon-reload")
        system("restart", FULL_TIMER)
        system("is-active", "--quiet", FULL_TIMER)
        write(ROOT / "hourly", b"1")
    except Exception:
        OVERRIDE.unlink(missing_ok=True)
        system("daemon-reload")
        system("restart", FULL_TIMER)
        raise


def upload():
    pending = ROOT / "outgoing/pending.zip"
    if (
        not (ROOT / "minute.enabled").exists()
        or not (ROOT / "target").exists()
        or not pending.exists()
    ):
        return
    # No links, device files, shell arguments or pathnames controlled by the bot.
    fd = os.open(pending, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != pwd.getpwnam("toplytespy").pw_uid
            or not 0 < info.st_size <= 64 * 1024**2
        ):
            raise ValueError("Invalid spool file")
        data = stream.read(info.st_size)
        if len(data) != info.st_size:
            raise ValueError("Incomplete spool file")
    sha = hashlib.sha256(data).hexdigest()
    ack = ROOT / "minute.json"
    if (ROOT / "hourly").exists() and ack.exists() and json.loads(checked(ack))["sha"] == sha:
        return
    folder = destination()
    probe = not (ROOT / "hourly").exists()
    if probe and not ack.exists():
        # Bootstrap only after verifying LATEST. Never manufacture a receipt.
        rclone("mkdir", folder)
    # Keep new files sortable without deriving filenames from chat contents.
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(info.st_mtime))
    remote = f"{folder}/{stamp}-{sha}.zip"
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / "batch.zip"
        local.write_bytes(data)
        rclone(
            "copyto", str(local), remote, "--immutable", "--checksum", "--drive-chunk-size", "16M"
        )
    # Never acknowledge a transfer until Drive returns the original bytes.
    if rclone("cat", remote, "--count", str(len(data) + 1)) != data:
        raise ValueError("ZIP read-back failed")
    if probe:
        hourly()
    write(
        ack,
        json.dumps(
            dict(sha=sha, at=int(time.time()), verified=True, probe=probe, size=len(data))
        ).encode(),
    )
    (ROOT / "minute.error").unlink(missing_ok=True)


PREVIOUS = {
    "f213edb2e27279499250be6a4e61f7188ebffee36d232410aba243093b78ea43",
    "e2a0a67475f20d51d63a79b110e07c0be882e39d32ab6f00e9ddfc9449470ca4",
}


def setup(rollback=False):
    account = pwd.getpwnam("toplytespy")
    info = ROOT.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid
        or info.st_gid != account.pw_gid
        or stat.S_IMODE(info.st_mode) != 0o2750
    ):
        raise ValueError("Expected existing root-owned archive status directory")
    current = checked(SCRIPT)
    original = checked(BACKUP) if BACKUP.exists() else current
    modified = patch(original.decode())
    if current not in (original, modified):
        raise ValueError("Archive has changed since backup; refusing overwrite")
    mode = stat.S_IMODE(SCRIPT.stat().st_mode)
    if rollback:
        if not BACKUP.exists():
            raise ValueError("No backup")
        system("disable", "--now", TIMER)
        system("stop", SERVICE)
        if OVERRIDE.exists() and checked(OVERRIDE) == HOURLY:
            OVERRIDE.unlink()
        system("daemon-reload")
        system("restart", FULL_TIMER)
        write(SCRIPT, original, mode)
        for name in ("minute.enabled", "hourly", "target", "bound", "minute.error"):
            (ROOT / name).unlink(missing_ok=True)
        print("Previous timer and archive restored. Pending data retained.")
        return
    system("is-active", "--quiet", FULL_TIMER)
    if not CONFIG.is_file() or not os.access("/usr/bin/rclone", os.X_OK):
        raise ValueError("Missing rclone configuration")
    subprocess.run(
        ["/bin/bash", "-n"],
        input=modified,
        stderr=subprocess.DEVNULL,
        check=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    files = {UNITS / TIMER: SCHEDULE, UNITS / SERVICE: WORKER, HELPER: Path(__file__).read_bytes()}
    for path, data in files.items():
        if not path.exists():
            continue
        existing = checked(path)
        if existing != data and not (
            path == HELPER and hashlib.sha256(existing).hexdigest() in PREVIOUS
        ):
            raise ValueError(f"Refusing to overwrite {path}")
    spool = ROOT / "outgoing"
    if not spool.exists():
        spool.mkdir(mode=0o700)
        os.chown(spool, account.pw_uid, account.pw_gid)
        spool.chmod(0o700)
    if (
        spool.is_symlink()
        or not spool.is_dir()
        or spool.stat().st_uid != account.pw_uid
        or stat.S_IMODE(spool.stat().st_mode) != 0o700
    ):
        raise ValueError("Unsafe spool directory")
    if not BACKUP.exists():
        write(BACKUP, original, 0o600)
    for path, data in files.items():
        write(path, data, 0o600 if path == HELPER else 0o644)
    if current != modified:
        write(SCRIPT, modified, mode)
    system("daemon-reload")
    system("enable", "--now", TIMER)
    system("is-active", "--quiet", TIMER)
    write(ROOT / "minute.enabled", b"1")
    print("Minute timer active. Full timer switches to hourly after verified upload.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("install", "rollback", "upload"))
    action = parser.parse_args().action
    try:
        if os.geteuid() != 0:
            raise ValueError("Run as root")
        if action == "upload":
            upload()
        else:
            setup(action == "rollback")
    except Exception as exc:
        if action == "upload":
            write(ROOT / "minute.error", b"1")
            reason = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
            raise SystemExit(f"Minute upload failed: {reason}") from None
        raise SystemExit(f"Installation stopped: {exc}") from None
