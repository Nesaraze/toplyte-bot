"""Local v29 diagnostics tests. All remote operations are shell stubs."""

import subprocess
from pathlib import Path

import pytest

from deploy import archive_trace as trace

pytestmark = pytest.mark.unit

SOURCE = (
    """#!/bin/bash
set -euo pipefail
d=$PWD
state=$PWD
base=private
pair=private
dst=private
chown(){ :; }
rclone(){
    if [[ $7 == sync && $1 == --config && ${FAIL:-} == yes ]]; then
        echo 'private/@account/file: userRateLimitExceeded' >> "$d/log"
        return 5
    fi
    if [[ $7 == cat ]]; then echo marker; fi
    return 0
}
"""
    + trace.RC
    + """
mkdir -p tree
echo content >tree/test
chown root tree
(cd tree && find . -type f -print0 | sort -z | xargs -0 sha256sum) > SHA256SUMS
if [[ ! -s $state/pair ]]; then
    :
fi
verify(){
    python3 - <<'PY'
import sys
expected=[]
bad=0
if expected or bad:
    print("CHECK missing",len(expected),"different_or_extra",bad)
    sys.exit(1)
PY
}
slot=A
last=B
prev=private
echo marker > B.sha
    rc cat "$prev/COMPLETE.sha256" >previous
    cmp -s previous "$state/$last.sha" || { echo "Marker mismatch"; exit 1; }
    echo "Updating $slot"
    rc mkdir "$dst"
    rc sync tree "$dst" --checksum --fast-list --no-update-modtime --delete-after --transfers 4 --checkers 6 --drive-use-trash=false --drive-chunk-size 16M
    verify "$dst" data || { sleep 5; verify "$dst" data; }
    rc copyto SHA256SUMS "$dst/COMPLETE.sha256" --immutable
rc copyto latest.json "$base/Archive-v29/LATEST.json" --checksum
"""
)


def test_trace(tmp_path, monkeypatch):
    for key in ["SCRIPT", "BACKUP"]:
        monkeypatch.setattr(trace, key, tmp_path / key)
    monkeypatch.setattr(trace.os, "geteuid", lambda: 0)
    monkeypatch.setattr(trace, "trusted", Path.read_bytes)
    monkeypatch.setattr(trace, "atomic", lambda path, data, *args: path.write_bytes(data))
    trace.SCRIPT.write_text(SOURCE)
    trace.setup("check")
    assert not trace.BACKUP.exists()
    trace.setup("install")
    trace.setup("install")
    assert trace.BACKUP.read_text() == SOURCE
    for fail in ("no", "yes"):
        (tmp_path / "log").write_text("storageQuotaExceeded\n")
        proc = subprocess.run(
            ["/bin/bash", trace.SCRIPT],
            cwd=tmp_path,
            env={"PATH": "/usr/bin:/bin", "FAIL": fail},
            text=True,
            capture_output=True,
        )
        assert (tmp_path / "previous").read_text() == "marker\n"
        assert "private" not in proc.stderr and "@account" not in proc.stderr
        if fail == "yes":
            assert proc.returncode == 1 and "failed=sync exit=5 reason=rate_limit" in proc.stderr
            assert "stage=verify" not in proc.stderr
        else:
            assert proc.returncode == 0 and "stage=publish" in proc.stderr
    trace.setup("rollback")
    assert trace.SCRIPT.read_text() == SOURCE
    trace.SCRIPT.write_text(SOURCE + "# changed")
    with pytest.raises(ValueError, match="refusing overwrite"):
        trace.setup("install")


def test_trace_rejects_unknown_layout():
    for bad in (SOURCE.replace("slot=A", "slot=B"), SOURCE + trace.RC + "\n", trace.patch(SOURCE)):
        with pytest.raises(ValueError):
            trace.patch(bad)


def test_pacing_upgrade(tmp_path, monkeypatch):
    for key in ["SCRIPT", "BACKUP"]:
        monkeypatch.setattr(trace, key, tmp_path / key)
    monkeypatch.setattr(trace.os, "geteuid", lambda: 0)
    monkeypatch.setattr(trace, "trusted", Path.read_bytes)
    monkeypatch.setattr(trace, "atomic", lambda path, data, *args: path.write_bytes(data))
    trace.SCRIPT.write_text(SOURCE)
    with pytest.raises(ValueError, match="No trace backup"):
        trace.setup("pace")
    trace.setup("install")
    traced = trace.SCRIPT.read_text()
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: b"--tpslimit-burst int")
    with pytest.raises(ValueError, match="lacks"):
        trace.setup("pace")
    assert trace.SCRIPT.read_text() == traced
    monkeypatch.setattr(
        subprocess, "check_output", lambda *a, **kw: b"--tpslimit float\n --tpslimit-burst int"
    )
    trace.setup("pace")
    limited = trace.SCRIPT.read_text()
    assert limited.count("--tpslimit 3 --tpslimit-burst 1") == 1
    assert "--transfers 2 --checkers 3" in limited
    assert [
        s for s in limited.splitlines() if "stage=sync" not in s and "rc sync tree" not in s
    ] == [s for s in traced.splitlines() if "stage=sync" not in s and "rc sync tree" not in s]
    trace.setup("pace")
    trace.setup("install")
    assert trace.SCRIPT.read_text() == limited and trace.BACKUP.read_text() == SOURCE
    for fail in ("yes", "no"):
        proc = subprocess.run(
            ["/bin/bash", trace.SCRIPT],
            cwd=tmp_path,
            env={"PATH": "/usr/bin:/bin", "FAIL": fail},
            text=True,
            capture_output=True,
        )
        assert "stage=sync tps=3 burst=1 transfers=2 checkers=3" in proc.stderr
        if fail == "yes":
            assert (
                proc.returncode == 1
                and "reason=rate_limit" in proc.stderr
                and "stage=publish" not in proc.stderr
            )
        else:
            assert proc.returncode == 0 and "stage=publish" in proc.stderr
    trace.setup("unpace")
    assert trace.SCRIPT.read_text() == traced
    trace.setup("pace")
    trace.setup("rollback")
    assert trace.SCRIPT.read_text() == SOURCE
