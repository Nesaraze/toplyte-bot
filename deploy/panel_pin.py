# Toplyte managed Drive reader
"""Pin the v29 manifest before starting an unprivileged reader. No socket or network I/O."""

import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

STATUS = Path("/var/lib/spy-drive-status")
LOCATION = Path("/etc/toplyte-spy/panel-drive-state")
PIN = Path("/run/toplyte-drive-pin")


def trusted(path, directory=False):
    info = path.lstat()
    valid = stat.S_ISDIR if directory else stat.S_ISREG
    if info.st_uid or info.st_mode & 0o022 or not valid(info.st_mode):
        raise ValueError("unsafe archive state")


def small(path):
    trusted(path)
    with path.open("rb") as stream:
        data = stream.read(65537)
    if not data or len(data) > 65536:
        raise ValueError("invalid metadata")
    return data


def anchor(state):
    if not state.is_absolute() or ".." in state.parts:
        raise ValueError("invalid state directory")
    for parent in [*reversed(state.parents), state]:
        trusted(parent, True)
    report = json.loads(small(STATUS / "verified.json"))
    slot = report["slot"]
    if slot not in ("A", "B"):
        raise ValueError("slot")
    latest = hashlib.sha256(small(state / "latest.json")).hexdigest()
    if latest != small(STATUS / "target").decode().splitlines()[1].split()[0]:
        raise ValueError("publication in progress")
    pair = small(state / "pair").decode().strip()
    if not re.fullmatch("[A-Za-z0-9_.-]+", pair):
        raise ValueError("pair")
    marker = state / (slot + ".sha")
    trusted(marker)
    with marker.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return dict(
        latest=latest, slot=slot, manifest=digest, pair=hashlib.sha256(pair.encode()).hexdigest()
    )


def discover():
    # Search for the exporter's local state, never execute/source the shell job.
    candidates = set()
    for base in ("/var/lib", "/var/backups", "/opt", "/root", "/srv", "/etc"):
        for path, dirs, files in os.walk(base):
            root = Path(path)
            if len(root.parts) - len(Path(base).parts) >= 3:
                dirs.clear()
            if {"pair", "latest.json"} <= set(files):
                try:
                    anchor(root)
                except (OSError, ValueError, KeyError, IndexError):
                    continue
                candidates.add(root)
    if len(candidates) != 1:
        raise SystemExit("Cannot identify a unique verified v29 state directory")
    return candidates.pop()


def publish(path, value, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(value.encode())
    os.chmod(tmp.name, mode)
    os.replace(tmp.name, path)


if __name__ == "__main__":
    if sys.argv[1:] == ["install"]:
        publish(LOCATION, str(discover()), 0o600)
    else:
        publish(PIN, json.dumps(anchor(Path(small(LOCATION).decode()))), 0o644)
