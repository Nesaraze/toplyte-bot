"""Run the v29 publisher against a local tree, never a Drive or host config."""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import drive_delta
import monitoring
from deploy import archive_trace as trace
from deploy import archive_transfer as transfer
from test_archive_trace import SOURCE

pytestmark = pytest.mark.unit


def test_progress(tmp_path, monkeypatch, capsys):
    def tr(value):
        return value.split("|")[0]

    monkeypatch.setattr(drive_delta, "ROOT", tmp_path)
    monkeypatch.setattr(monitoring, "now", lambda: 1234)
    data = dict(limits=0, phase="sync", at=1230)
    assert not transfer.progress(data, b"bad")
    assert not transfer.progress(data, b'{"msg":"@private rateLimitExceeded"}')
    assert transfer.progress(
        data,
        b'{"stats":{"transfers":3,"totalTransfers":7,"bytes":100,"totalBytes":200,"speed":1024.5,"transferring":["private"],"errors":-1}}',
    )
    path = tmp_path / "transfer.json"
    transfer.record(path, data)
    assert "private" not in path.read_text() + capsys.readouterr().err and "errors" not in data
    assert path.stat().st_mode & 0o777 == 0o640
    text = monitoring.transfer_status(tr, True)
    assert (
        "3/7" in text
        and "осталось 4" in text
        and "50%" in text
        and "1.0 KiB/с" in text
        and "Ограничение" in text
    )
    transfer.record(path, dict(data, at=20))
    assert not monitoring.transfer_status(tr, True)
    transfer.record(path, dict(data, phase="failed"))
    assert not monitoring.transfer_status(tr, True)
    assert "Передача не завершена" in monitoring.transfer_status(tr)


def test_upgrade(tmp_path, monkeypatch):
    for key in ("SCRIPT", "BACKUP"):
        monkeypatch.setattr(trace, key, tmp_path / key)
    monkeypatch.setattr(trace.os, "geteuid", lambda: 0)
    monkeypatch.setattr(trace, "trusted", Path.read_bytes)
    monkeypatch.setattr(trace, "atomic", lambda path, data, *args: path.write_bytes(data))
    monkeypatch.setattr(trace, "check_pacing_flags", lambda: None)
    trace.BACKUP.write_text(SOURCE)
    prior = trace.pace(trace.patch(SOURCE))
    trace.SCRIPT.write_text(prior)

    def fail(worker):
        raise ValueError("unsupported")

    monkeypatch.setattr(trace, "smoke", fail)
    with pytest.raises(ValueError, match="unsupported"):
        trace.setup("optimize")
    assert trace.SCRIPT.read_text() == prior
    monkeypatch.setattr(trace, "smoke", lambda worker: None)
    trace.setup("optimize")
    trace.setup("optimize")
    assert trace.SCRIPT.read_text().count("--track-renames-strategy hash,leaf") == 1
    trace.setup("pace")
    assert trace.SCRIPT.read_text() == prior and trace.BACKUP.read_text() == SOURCE


@pytest.mark.parametrize("metadata", ["match", "absent", "mismatch", "failure"])
def test_publisher(tmp_path, metadata):
    fake = tmp_path / "stub"
    fake.write_text("""#!/bin/bash
[[ $3 == sync ]] || exit 9
echo '{"stats":{"totalBytes":123,"transfers":2,"bytes":123}}' >&2
exit "$CODE"
""")
    fake.chmod(0o700)
    worker = (
        trace.TRANSFER.read_text()
        .replace("/usr/bin/rclone", str(fake))
        .replace("/var/lib/spy-drive-status/transfer.json", "progress.json")
    )
    sha = hashlib.sha256(b"marker\n").hexdigest()
    info = dict(Size=7, IsDir=False, Hashes=dict(sha256=sha if metadata == "match" else "wrong"))
    output = "echo " + "'" + json.dumps(info) + "'"
    if metadata == "absent":
        output = "return 1"
    raw = SOURCE.replace(
        "rclone(){", "rclone(){\n    if [[ $7 == lsjson ]]; then " + output + "; fi"
    )
    script = trace.optimized(trace.patch(raw), worker)
    proc = subprocess.run(
        ["/bin/bash", "-c", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "CODE": "5" if metadata == "failure" else "0"},
    )
    assert ("rclone=cat" in proc.stderr) == (metadata != "match")
    assert (tmp_path / "previous").read_bytes() == b"marker\n"
    if metadata == "failure":
        assert (
            proc.returncode != 0
            and "stage=verify" not in proc.stderr
            and "stage=publish" not in proc.stderr
        )
    else:
        assert (
            proc.returncode == 0
            and "stage=verify" in proc.stderr
            and "stage=publish" in proc.stderr
        )


def test_real_rclone(tmp_path):
    binary = shutil.which("rclone")
    if not binary:
        pytest.skip("requires local rclone")
    trace.smoke(trace.TRANSFER.read_text().replace("/usr/bin/rclone", binary))
    src, dst = tmp_path / "tree", tmp_path / "dst"
    for root, label in [(src, "@test"), (dst, "User 1")]:
        for i in range(30):
            base = root / label / f"Диалог [{i}]"
            base.mkdir(parents=True)
            (base / "item").write_bytes(
                os.urandom(1024)
                if root == src
                else (src / "@test" / base.name / "item").read_bytes()
            )
    progress = tmp_path / "transfer.json"
    for attempt in range(3):
        if attempt == 2:
            (src / "@test/Диалог [1]/item").write_bytes(b"x" * 1024)
        assert (
            transfer.sync("/dev/null", str(dst), source=str(src), binary=binary, status=progress)
            == 0
        )
        assert trace.files(src) == trace.files(dst)
        stats = json.loads(progress.read_bytes())
        assert stats["bytes"] == (1024 if attempt == 2 else 0)
        if attempt == 0:
            assert stats["renames"] == 30


@pytest.mark.parametrize("stats", [None, 0, 3, 12])
def test_install_smoke_uses_files_not_accounting(stats):
    trace.smoke(f"""
from pathlib import Path
import shutil
report=Path('/var/lib/spy-drive-status/transfer.json')
if {stats!r} is not None:
    report.write_text('{{"bytes": {stats}}}')
if Path('dst/obsolete').exists():
    shutil.rmtree('dst')
    shutil.copytree('tree','dst')
""")


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("raise SystemExit(5)", "pass 1: worker exit 5"),
        ("pass", "pass 1: missing=1, extra=2"),
        ("Path('tree/index.html').unlink()", "pass 1: source changed"),
        (
            "shutil.rmtree('dst'); shutil.copytree('tree','dst'); Path('dst/index.html').write_bytes(b'bad')",
            "pass 1: file contents differ",
        ),
        (
            "if Path('dst/obsolete').exists(): shutil.rmtree('dst'); shutil.copytree('tree','dst')\nelse: os.utime('dst/index.html',(1,1))",
            "pass 2: unchanged files rewritten",
        ),
    ],
)
def test_install_smoke_rejects_bad_sync(fault, message):
    with pytest.raises(ValueError, match=message):
        trace.smoke(
            """import os,shutil
from pathlib import Path
report=Path('/var/lib/spy-drive-status/transfer.json')
report.write_text('{"bytes":3}')
"""
            + fault
        )
