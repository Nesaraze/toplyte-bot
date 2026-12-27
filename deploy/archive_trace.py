"""Install privacy-safe stage diagnostics for the external v29 snapshot service."""

import argparse
import os
import runpy
import stat
import subprocess
from pathlib import Path

status = runpy.run_path(str(Path(__file__).with_name("archive_status.py")))
SCRIPT = status["SCRIPT"]
BACKUP = SCRIPT.with_name("spy-archive-drive.before-trace")
trusted = status["trusted"]
atomic = status["atomic"]

RC = """rc(){ rclone --config "$d/drive.conf" --log-level ERROR --log-file "$d/log" "$@" || { echo "Drive error: $1"; return 1; }; }"""
# Never send paths, log lines, argv or secrets to journald. Only classify the
# last 32 KiB written by this command. Keep stdout pristine for rc cat/lsjson.
TRACE = r"""rc(){
    local _op=other _before _after _bytes _err _rc _reason=unknown
    case "$1" in
        cat|mkdir|delete|sync|lsjson|copyto) _op=$1 ;;
    esac
    echo "Archive trace: rclone=$_op" >&2
    _before=$(stat -c %s -- "$d/log" 2>/dev/null) || _before=0
    rclone --config "$d/drive.conf" --log-level ERROR --log-file "$d/log" "$@" || {
        _rc=$?
        _after=$(stat -c %s -- "$d/log" 2>/dev/null) || _after=0
        _bytes=$((_after - _before))
        if (( _bytes > 0 )) && [[ -f $d/log && ! -L $d/log ]]; then
            if (( _bytes > 32768 )); then _bytes=32768; fi
            _err=$(tail -c "$_bytes" -- "$d/log" 2>/dev/null) || _err=''
            case "${_err,,}" in
                *storagequotaexceeded*|*'storage quota'*|*'insufficient storage'*) _reason=drive_full ;;
                *'no space left on device'*) _reason=local_full ;;
                *ratelimitexceeded*|*'error 429'*|*'too many requests'*|*dailylimitexceeded*) _reason=rate_limit ;;
                *invalid_grant*|*'error 401'*|*'invalid credentials'*) _reason=auth ;;
                *'error 403'*|*'permission denied'*) _reason=access ;;
                *'not found'*|*'error 404'*) _reason=missing ;;
                *'timeout'*|*'timed out'*|*'deadline exceeded'*) _reason=timeout ;;
                *'connection reset'*|*'no such host'*|*'network is unreachable'*) _reason=network ;;
                *'duplicate object'*|*'duplicate directory'*) _reason=duplicate ;;
                *'corrupted on transfer'*|*'checksum mismatch'*) _reason=checksum ;;
            esac
        fi
        echo "Archive trace: failed=$_op exit=$_rc reason=$_reason" >&2
        echo "Drive error: $1"; return 1
    }
}"""


def patch(source):
    if "Archive trace:" in source:
        raise ValueError("Trace already installed")
    lines = source.split("\n")
    previous = -1

    def replace(anchor, text):
        nonlocal previous
        if lines.count(anchor) != 1 or lines.index(anchor) <= previous:
            raise ValueError("Unexpected archive layout; no changes made")
        previous = lines.index(anchor)
        lines[previous] = text

    def stage(anchor, name):
        replace(anchor, f'echo "Archive trace: stage={name}" >&2\n' + anchor)

    replace(RC, TRACE)
    stage("chown root tree", "tree_check")
    stage(
        "(cd tree && find . -type f -print0 | sort -z | xargs -0 sha256sum) > SHA256SUMS",
        "manifest",
    )
    stage("if [[ ! -s $state/pair ]]; then", "pair")
    check = '    print("CHECK missing",len(expected),"different_or_extra",bad)'
    replace(
        check,
        check
        + '\n    print("Archive trace: missing",len(expected),"different_or_extra",bad,file=sys.stderr)',
    )
    stage("slot=A", "select_slot")
    stage(
        '    cmp -s previous "$state/$last.sha" || { echo "Marker mismatch"; exit 1; }',
        "previous_marker",
    )
    stage('    echo "Updating $slot"', "update_slot")
    stage(status["SYNC"] + " --drive-chunk-size 16M", "sync")
    stage(status["VERIFY"], "verify")
    stage('    rc copyto SHA256SUMS "$dst/COMPLETE.sha256" --immutable', "complete_marker")
    stage(status["LATEST"], "publish")
    return "\n".join(lines)


def pace(traced):
    # Only the bulk transfer: neither the incremental uploader nor the marker
    # reads/writes should inherit a global rclone configuration change.
    sync = status["SYNC"] + " --drive-chunk-size 16M"
    anchor = 'echo "Archive trace: stage=sync" >&2\n' + sync + "\n"
    if traced.count(anchor) != 1:
        raise ValueError("Unexpected traced sync command")
    limited = sync.replace("--transfers 4 --checkers 6", "--transfers 2 --checkers 3")
    return traced.replace(
        anchor,
        'echo "Archive trace: stage=sync tps=3 burst=1 transfers=2 checkers=3" >&2\n'
        + limited
        + " --tpslimit 3 --tpslimit-burst 1\n",
    )


def check_pacing_flags():
    flags = subprocess.check_output(
        ["/usr/bin/rclone", "help", "flags"],
        timeout=10,
        stderr=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "HOME": "/root"},
    ).split()
    if not {b"--tpslimit", b"--tpslimit-burst"}.issubset(flags):
        raise ValueError("Installed rclone lacks request pacing flags")


TRANSFER = Path(__file__).with_name("archive_transfer.py")
PREVIOUS = '    rc cat "$prev/COMPLETE.sha256" >previous'
# Reading the small marker itself can be slow on Drive. Only substitute the
# local byte-identical copy when Drive supplies a matching SHA-256 and size.
# Old remotes/versions without SHA-256 retain the full readback.
MARKER = r"""    if rc lsjson "$prev/COMPLETE.sha256" --stat --hash-type SHA256 >previous-meta.json &&
        /usr/bin/python3 -I - "$state/$last.sha" <<'TOPLYTE_MARKER'
import hashlib, json, sys
from pathlib import Path
try:
    info = json.loads(Path('previous-meta.json').read_bytes())
    local = Path(sys.argv[1])
    with local.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    ok = (info.get('IsDir') is False and info['Size'] == local.stat().st_size
          and info['Hashes']['sha256'] == digest)
except (OSError, ValueError, KeyError, TypeError, AttributeError):
    ok = False
sys.exit(0 if ok else 1)
TOPLYTE_MARKER
    then
        cp -- "$state/$last.sha" previous
    else
        rc cat "$prev/COMPLETE.sha256" >previous
    fi"""


def optimized(traced, worker):
    compile(worker, "<archive-transfer>", "exec", dont_inherit=True)
    sync = status["SYNC"] + " --drive-chunk-size 16M"
    old = 'echo "Archive trace: stage=sync" >&2\n' + sync + "\n"
    if traced.count(old) != 1 or traced.count(PREVIOUS + "\n") != 1 or "TOPLYTE_TRANSFER" in worker:
        raise ValueError("Unexpected bulk sync or marker layout")
    new = (
        """echo "Archive trace: stage=sync optimized tps=3" >&2
    /usr/bin/python3 -I - "$d/drive.conf" "$dst" <<'TOPLYTE_TRANSFER' || exit 1
"""
        + worker
        + "\nTOPLYTE_TRANSFER\n"
    )
    return traced.replace(PREVIOUS + "\n", MARKER + "\n").replace(old, new)


def smoke(worker):
    # Real local rclone, isolated from the production remote/configuration.
    import tempfile

    with tempfile.TemporaryDirectory() as folder:
        base = Path(folder)
        src = base / "tree"
        dst = base / "dst"
        (src / "@Test").mkdir(parents=True)
        (dst / "User 1").mkdir(parents=True)
        (src / "@Test/a.bin").write_bytes(b"unchanged")
        (dst / "User 1/a.bin").write_bytes(b"unchanged")
        (src / "index.html").write_bytes(b"new")
        (dst / "index.html").write_bytes(b"old")
        (dst / "obsolete").touch()
        program = worker.replace("/var/lib/spy-drive-status/transfer.json", "progress.json")
        if program == worker:
            raise ValueError("Unexpected progress layout")
        expected = files(src)
        previous = None
        for attempt in (1, 2):
            result = subprocess.run(
                ["/usr/bin/python3", "-I", "-", "/dev/null", "dst"],
                input=program.encode(),
                cwd=base,
                env={"PATH": "/usr/bin:/bin", "HOME": folder},
                timeout=30,
                stderr=subprocess.DEVNULL,
            )
            label = f"Local rclone test, pass {attempt}"
            if result.returncode:
                raise ValueError(f"{label}: worker exit {result.returncode}")
            if files(src) != expected:
                raise ValueError(f"{label}: source changed")
            actual = files(dst)
            if actual.keys() != expected.keys():
                missing = len(expected.keys() - actual.keys())
                extra = len(actual.keys() - expected.keys())
                raise ValueError(f"{label}: missing={missing}, extra={extra}")
            if actual != expected:
                raise ValueError(f"{label}: file contents differ")
            # rclone versions/backends account differently for local copies and
            # moves. Verify idempotence on disk, even without a final stats log.
            snapshot = {}
            for rel in expected:
                info = (dst / rel).stat()
                snapshot[rel] = (info.st_ino, info.st_ctime_ns, info.st_mtime_ns)
            if previous is not None and previous != snapshot:
                raise ValueError(f"{label}: unchanged files rewritten")
            previous = snapshot


def files(root):
    return {f.relative_to(root): f.read_bytes() for f in root.rglob("*") if f.is_file()}


def setup(action):
    if os.geteuid() != 0:
        raise ValueError("Run as root")
    current = trusted(SCRIPT)
    info = SCRIPT.stat()
    saved = BACKUP.exists() or BACKUP.is_symlink()
    if not saved and action in ("rollback", "pace", "unpace", "optimize"):
        raise ValueError("No trace backup")
    original = trusted(BACKUP) if saved else current
    traced = patch(original.decode())
    modified = traced.encode()
    limited = pace(traced).encode()
    fast = None
    if action == "optimize" or b"TOPLYTE_TRANSFER" in current:
        worker = trusted(TRANSFER).decode()
        fast = optimized(traced, worker).encode()
    if current not in (original, modified, limited, fast):
        raise ValueError("Script changed since backup; refusing overwrite")
    if action in ("pace", "unpace", "optimize") and current == original:
        raise ValueError("Install trace before changing request pacing")
    if action == "rollback":
        target = original
    elif action == "optimize":
        smoke(worker)
        target = fast
    elif action == "pace":
        check_pacing_flags()
        target = limited
    elif action == "unpace":
        target = modified
    else:
        # Reinstalling diagnostics must not silently remove an active limit.
        target = current if current in (limited, fast) else modified
    subprocess.run(
        ["/bin/bash", "-n"],
        input=target,
        env={"PATH": "/usr/bin:/bin"},
        check=True,
        stderr=subprocess.DEVNULL,
    )
    if action == "check" or current == target:
        return
    if not saved:
        atomic(BACKUP, original, 0o600, info.st_gid)
    if trusted(SCRIPT) != current:
        raise ValueError("Concurrent archive change")
    atomic(SCRIPT, target, stat.S_IMODE(info.st_mode), info.st_gid)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action", choices=["check", "install", "rollback", "pace", "unpace", "optimize"]
    )
    args = parser.parse_args()
    try:
        setup(args.action)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc)) from None
    print("Archive trace:", args.action, "OK")
