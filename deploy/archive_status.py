"""Install or revert the optional instrumentation for spy-archive-drive v29.

Run as root on the archive host, never from the bot. Preserve the existing Bash
script, remote configuration, verification, lock and scheduling policy.
"""

import argparse
import os
import pwd
import stat
import subprocess
import tempfile
from pathlib import Path

SCRIPT = Path("/usr/local/sbin/spy-archive-drive")
BACKUP = SCRIPT.with_name("spy-archive-drive.before-status")
STATUS = Path("/var/lib/spy-drive-status")
SYNC = (
    '    rc sync tree "$dst" --checksum --fast-list --no-update-modtime '
    "--delete-after --transfers 4 --checkers 6 --drive-use-trash=false"
)
VERIFY = '    verify "$dst" data || { sleep 5; verify "$dst" data; }'
LATEST = 'rc copyto latest.json "$base/Archive-v29/LATEST.json" --checksum'
# Use Bash SECONDS just like the existing latest.json. Never expose filenames,
# tokens, remote IDs, or user counts. Failure to write telemetry is non-fatal.
PUBLISH = r"""(
    umask 027
    _spy_status=/var/lib/spy-drive-status
    _spy_tmp=$(mktemp "$_spy_status/.verified.XXXXXXXX") || exit 1
    printf '{"at":%d,"slot":"%s","prepare":%d,"metadata":%d,"sync":%d,"verify":%d,"publish":%d,"total":%d}\n' \
        "$(date +%s)" "$slot" "$_spy_pre" "$((_spy_sync-_spy_pre))" \
        "$((_spy_check-_spy_sync))" "$((_spy_publish-_spy_check))" \
        "$((SECONDS-_spy_publish))" "$SECONDS" > "$_spy_tmp" &&
    chmod 640 "$_spy_tmp" && mv -fT "$_spy_tmp" "$_spy_status/verified.json"
) || echo 'Archive status unavailable' >&2"""


def patch(source):
    if "drive_outbox" in source.lower():
        raise ValueError("Archive references the native outbox; refusing to pause it")
    edits = [
        ("slot=A", "_spy_pre=$SECONDS\nslot=A"),
        (
            'dst="$base/Archive-v29/Sync-$pair-$slot"',
            'dst="$base/Archive-v29/Sync-$pair-$slot"\n_spy_sync=$_spy_pre\n_spy_check=$_spy_pre\n_spy_publish=$SECONDS',
        ),
        ('    echo "Updating $slot"', '    _spy_pre=$SECONDS\n    echo "Updating $slot"'),
        (SYNC, "    _spy_sync=$SECONDS\n" + SYNC + " --drive-chunk-size 16M"),
        (VERIFY, "    _spy_check=$SECONDS\n" + VERIFY + "\n    _spy_publish=$SECONDS"),
        (LATEST, LATEST + "\n" + PUBLISH),
    ]
    lines = source.split("\n")
    previous = -1
    for old, new in edits:
        if lines.count(old) != 1 or lines.index(old) <= previous:
            raise ValueError("Unknown archive version: no changes made")
        previous = lines.index(old)
        lines[previous] = new
    return "\n".join(lines)


def atomic(path, data, mode, gid):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fchown(stream.fileno(), 0, gid)
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def trusted(path):
    info = path.lstat()
    if info.st_uid or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
        raise ValueError("Expected a root-owned regular file without group/other write access")
    return path.read_bytes()


def install(undo=False):
    if os.geteuid() != 0:
        raise ValueError("Run as root")
    current = trusted(SCRIPT)
    info = SCRIPT.stat()
    if BACKUP.exists() or BACKUP.is_symlink():
        original = trusted(BACKUP)
    else:
        if undo or b"_spy_pre=" in current:
            raise ValueError("Original backup not found")
        original = current
    modified = patch(original.decode()).encode()
    if current not in (original, modified):
        raise ValueError("Script changed since backup; refusing to overwrite it")
    target = original if undo else modified
    subprocess.run(
        ["/bin/bash", "-n"],
        input=target,
        env={"PATH": "/usr/bin:/bin"},
        stderr=subprocess.DEVNULL,
        check=True,
    )
    if not undo:
        # Do not install flags unsupported by this host's rclone.
        flags = subprocess.check_output(["/usr/bin/rclone", "help", "flags"], timeout=10)
        if b"--drive-chunk-size" not in flags:
            raise ValueError("This rclone does not support --drive-chunk-size")
        gid = pwd.getpwnam("toplytespy").pw_gid
        if not STATUS.exists():
            STATUS.mkdir(mode=0o700)
            os.chown(STATUS, 0, gid)
            STATUS.chmod(0o2750)
        if (
            STATUS.is_symlink()
            or not STATUS.is_dir()
            or STATUS.stat().st_uid
            or STATUS.stat().st_gid != gid
            or stat.S_IMODE(STATUS.stat().st_mode) != 0o2750
        ):
            raise ValueError("Unexpected status directory permissions")
        if not BACKUP.exists():
            atomic(BACKUP, original, 0o600, 0)
    if target != current:
        atomic(SCRIPT, target, stat.S_IMODE(info.st_mode), info.st_gid)
    if undo and STATUS.exists():
        # An already running copy must not republish stale status after rollback.
        if STATUS.is_symlink() or STATUS.stat().st_uid:
            raise ValueError("Unexpected status directory")
        (STATUS / "verified.json").unlink(missing_ok=True)
        STATUS.rmdir()
    print(
        "Restored original archive script"
        if undo
        else "Installed. Wait for the next verified backup."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rollback", action="store_true")
    try:
        install(parser.parse_args().rollback)
    except (OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Archive setup stopped: {error}") from None
