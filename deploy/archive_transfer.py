"""Bulk phase of v29 only. Embedded in the trusted Bash publisher at install time."""

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

STATUS = Path("/var/lib/spy-drive-status/transfer.json")
RCLONE = "/usr/bin/rclone"
# Keep the same checksum, removal policy and request budget as the paced job.
# Match only by size, hash AND basename, never by timestamp or size alone.
OPTIONS = """--checksum --fast-list --no-update-modtime --delete-after
--transfers 2 --checkers 3 --drive-use-trash=false --drive-chunk-size 16M
--tpslimit 3 --tpslimit-burst 1 --track-renames --track-renames-strategy hash,leaf
--check-first --order-by size,descending --drive-upload-cutoff 16M
--use-json-log --log-level NOTICE --stats-log-level NOTICE --stats-one-line --stats 15s""".split()


def record(path, data):
    # The directory is root-owned, setgid toplytespy. Never copy path names,
    # error text or rclone's active transfer list to the bot-readable status.
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as out:
            try:
                json.dump(data, out)
                out.flush()
                os.fchmod(out.fileno(), 0o640)
                os.replace(out.name, path)
            finally:
                Path(out.name).unlink(missing_ok=True)
    except OSError:
        pass  # Telemetry must not invalidate a good backup.


def progress(data, line):
    try:
        entry = json.loads(line)
    except (ValueError, RecursionError):
        return False
    if not isinstance(entry, dict):
        return False
    msg = entry.get("msg")
    if isinstance(msg, str):
        text = msg.lower()
        for reason, markers in (
            ("drive_full", ("storagequotaexceeded", "storage quota", "insufficient storage")),
            ("local_full", ("no space left on device",)),
            (
                "rate_limit",
                ("ratelimitexceeded", "error 429", "too many requests", "dailylimitexceeded"),
            ),
            ("auth", ("invalid_grant", "error 401", "invalid credentials")),
            ("access", ("error 403", "permission denied")),
            ("missing", ("not found", "error 404")),
            ("timeout", ("timeout", "timed out", "deadline exceeded")),
            ("network", ("connection reset", "no such host", "network is unreachable")),
            ("duplicate", ("duplicate object", "duplicate directory")),
            ("checksum", ("corrupted on transfer", "checksum mismatch")),
        ):
            if any(marker in text for marker in markers):
                if reason == "rate_limit":
                    data["limits"] += 1
                if data.get("reason") != reason:
                    data["reason"] = reason
                    print("Archive trace: sync reason=" + reason, file=sys.stderr, flush=True)
                break
    stats = entry.get("stats")
    if not isinstance(stats, dict):
        return False
    for key in (
        "bytes",
        "totalBytes",
        "transfers",
        "totalTransfers",
        "checks",
        "renames",
        "deletes",
        "speed",
        "errors",
    ):
        v = stats.get(key)
        if type(v) in (float, int) and 0 <= v < 2**63:
            data[key] = int(v)
    return True


def sync(config, destination, *, binary=RCLONE, source="tree", status=STATUS):
    data = dict(at=int(time.time()), limits=0, phase="sync")
    record(status, data)
    # No shell expansion of remote names. stdout/stderr are never forwarded
    # verbatim. The service's timeout covers the child in the same cgroup.
    args = [binary, "--config", config, "sync", source, destination, *OPTIONS]
    with subprocess.Popen(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    ) as proc:
        for line in proc.stderr:
            if progress(data, line):
                data["at"] = int(time.time())
                record(status, data)
    code = proc.returncode
    data.update(at=int(time.time()), phase="failed" if code else "transferred")
    record(status, data)
    print(
        "Archive trace: sync_exit=" + str(code),
        *(f"{key}={value}" for key, value in data.items()),
        file=sys.stderr,
        flush=True,
    )
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    raise SystemExit(sync(sys.argv[1], sys.argv[2]))
