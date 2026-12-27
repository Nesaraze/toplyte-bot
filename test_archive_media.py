"""Archive playback tests: synthetic AV, no network, DB records or system services."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

import drive_delta
import monitoring
from deploy import archive_media as media
from deploy import install_media as installer
from test_archive_html import SOURCE

pytestmark = pytest.mark.unit


@pytest.fixture
def playback(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "STATUS", tmp_path)
    monkeypatch.setattr(drive_delta, "ROOT", tmp_path)
    monkeypatch.setattr(media, "CACHE", tmp_path / "playback-cache")
    media.CACHE.mkdir(mode=0o700)
    (tmp_path / "Media").mkdir()
    monkeypatch.setattr(media, "RESERVE", 0)
    return media.Playback()


@pytest.fixture
def tools(monkeypatch):
    for tool in ["ffmpeg", "ffprobe"]:
        path = shutil.which(tool)
        if not path:
            pytest.skip("Requires system ffmpeg and ffprobe")
        monkeypatch.setattr(media, tool.upper(), path)


def synth(file, kind):
    args = ["-f", "lavfi", "-i", "sine=duration=0.6"]
    if kind != "voice":
        args += [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=128x96:duration=0.6",
            "-c:v",
            "mpeg4",
            "-c:a",
            "aac",
        ]
    else:
        args += ["-c:a", "libopus"]
    subprocess.run(
        [media.FFMPEG, "-v", "error", *args, "-threads", "1", str(file)], check=True, timeout=15
    )


@pytest.mark.parametrize("kind", ["voice", "video", "video_note"])
def test_real_playback(tmp_path, playback, kind, tools):
    voice = kind == "voice"
    file = tmp_path / "Media" / ("1.ogg" if voice else "1.mp4")
    synth(file, kind)
    raw = file.read_bytes()
    event = {"media": dict(kind=kind, file="Media/" + file.name)}
    playback.prepare(tmp_path, event)
    item = event["media"]
    assert playback.stats["converted"] == 1 and playback.stats["failed"] == 0
    assert (tmp_path / item["original"]).read_bytes() == raw
    target = tmp_path / item["file"]
    with target.open("rb") as stream:
        _, streams = media.probe(stream)
    assert streams["audio"]["codec_name"] == ("mp3" if voice else "aac")
    if not voice:
        assert streams["video"]["codec_name"] == "h264"
        blob = target.read_bytes()
        assert 0 < blob.index(b"moov") < blob.index(b"mdat")
    second = media.Playback()
    (tmp_path / "Media/2.bin").write_bytes(raw)
    dup = {"media": dict(kind=kind, file="Media/2.bin")}
    second.prepare(tmp_path, dup)
    assert second.stats["reused"] == 1
    assert (tmp_path / dup["media"]["file"]).read_bytes() == target.read_bytes()


def test_errors_and_stats(tmp_path, playback, tools):
    file = tmp_path / "Media/3.bin"
    file.write_bytes(b"not audio")
    event = {"media": dict(kind="voice", file="Media/3.bin")}
    playback.prepare(tmp_path, event)
    assert file.read_bytes() == b"not audio"
    assert not file.with_suffix(".mp3").exists()
    playback.prepare(tmp_path, {"media": dict(kind="video", file=None)})
    playback.prepare(tmp_path, {"media": dict(kind="photo", file="Media/3.bin")})
    playback.spent = media.MAX_SECONDS
    playback.prepare(tmp_path, event)
    playback.finish()
    stats = json.loads((media.CACHE / "media.json").read_text())
    assert not (tmp_path / "media.json").exists()
    assert stats["failed"] == stats["retries"] == stats["missing"] == stats["deferred"] == 1
    assert "3.bin" not in str(stats)
    assert "Ошибок · 1" in monitoring.playback_status(lambda s: s.split("|")[0])
    assert "Retries · 1" in monitoring.playback_status(lambda s: s.split("|")[-1])


def test_cache_integrity_limits_and_paths(tmp_path, playback, monkeypatch):
    def fake(src, voice, target, force=False):
        target.write_bytes(b"converted")

    monkeypatch.setattr(media, "convert", fake)
    event = {"media": dict(kind="voice", file="../other")}
    with pytest.raises(ValueError):
        playback.prepare(tmp_path, event)
    for i in range(2):
        name = f"Media/{i}.bin"
        (tmp_path / name).write_bytes(b"original")
        event = {"media": dict(kind="voice", file=name)}
        playback.prepare(tmp_path, event)
        assert (tmp_path / event["media"]["file"]).read_bytes() == b"converted"
        hit = next(media.CACHE.iterdir())
        if i == 0:
            hit.write_bytes(b"corrupt")
    assert playback.stats["converted"] == 2 and not playback.stats["reused"]
    expired = time.time() - 8 * 86400
    os.utime(hit, (expired, expired))
    assert not media.Playback().cache
    assert not hit.exists()
    monkeypatch.setattr(media, "RESERVE", 2**63)
    playback.prepare(tmp_path, {"media": dict(kind="video", file="Media/1.mp3")})
    assert playback.stats["deferred"] == 1


# Match the actual v29 stream lifecycle and decoded media assignment.
RAW = (
    SOURCE.replace(
        "                docx_items=[]",
        """                txt=stack.enter_context((path/'chat.txt').open('w'))
                docx_items=[]""",
    )
    .replace("(path/'chat.txt').write_text('text')", "txt.write('text')")
    .replace(
        "                body_html='text'",
        """                if eo.get('media'):
                    eo['media']=dict(eo['media'])
                    (path/'metadata').write_text(str(eo['media']))
                body_html='text'""",
    )
    .replace("'photo','file':'Media/img.jpg'", "'voice','file':'Media/test.ogg'")
    .replace(
        "(path/'Media'/'img.jpg').write_bytes(b'image')",
        "(path/'Media'/'test.ogg').write_bytes(Path('source.ogg').read_bytes())",
    )
)


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    tmp_path.chmod(0o750)
    monkeypatch.setattr(
        installer, "archive_account", lambda: (os.geteuid(), tmp_path.stat().st_gid)
    )
    monkeypatch.setattr(installer, "trusted", Path.read_bytes)
    monkeypatch.setattr(installer, "atomic", lambda path, data, *args: path.write_bytes(data))
    for key in ["SCRIPT", "WORKER", "BACKUP", "SOURCE"]:
        monkeypatch.setattr(installer, key, tmp_path / key)
    monkeypatch.setitem(installer.html, "BACKUP", tmp_path / "original")
    monkeypatch.setitem(installer.html["patch"].__globals__, "HELPER", installer.html["SOURCE"])
    installer.html["BACKUP"].write_text(RAW)
    initial = installer.html["patch"](RAW)
    installer.SCRIPT.write_text(initial)
    monkeypatch.setattr(installer, "require_root", lambda: None)
    return initial


def test_patched_export_and_rollback(tmp_path, host, tools):
    initial = host
    installer.SOURCE.write_text(
        Path(media.__file__)
        .read_text()
        .replace("/var/lib/spy-drive-status", str(tmp_path))
        .replace("/usr/bin/ffprobe", media.FFPROBE)
        .replace("/usr/bin/ffmpeg", media.FFMPEG)
    )
    installer.setup("check")
    assert not installer.WORKER.exists()
    installer.setup("install")
    installer.setup("install")
    synth(tmp_path / "source.ogg", "voice")
    subprocess.run(["/bin/bash", str(installer.SCRIPT)], check=True, timeout=25)
    path = tmp_path / "User 1/A [2]"
    for file in ("chat.html", "preview.html", "metadata"):
        assert "Media/test.mp3" in (path / file).read_text()
    assert (path / "Media/Originals/test.ogg").read_bytes() == (
        tmp_path / "source.ogg"
    ).read_bytes()
    assert not list(tmp_path.rglob("chat.docx")) and not list(tmp_path.rglob("chat.txt"))
    assert (tmp_path / "counts.json").read_text() == "5"
    installer.setup("rollback")
    assert installer.SCRIPT.read_text() == initial
    installer.SCRIPT.write_text("changed")
    with pytest.raises(ValueError, match="refusing overwrite"):
        installer.setup("install")


def test_patch_guards():
    source = installer.html["patch"](RAW)
    for changed in [
        source.replace("chat.txt", "other.txt"),
        source.replace("chat.docx", "other.docx"),
        source.replace("eo['media']=", "unknown="),
    ]:
        with pytest.raises(ValueError, match="Unknown writer"):
            installer.patch(changed)


def test_retry_then_publish(tmp_path, playback, monkeypatch):
    source = tmp_path / "Media/4.mp4"
    source.write_bytes(b"raw")

    def retry(file, voice, target, force=False):
        if not force:
            raise subprocess.TimeoutExpired("ffmpeg", 1)
        target.write_bytes(b"play")

    monkeypatch.setattr(media, "convert", retry)
    playback.prepare(tmp_path, {"media": dict(kind="video_note", file="Media/4.mp4")})
    assert source.read_bytes() == b"play"
    assert (tmp_path / "Media/Originals/4.mp4").read_bytes() == b"raw"
    assert playback.stats["retries"] == playback.stats["converted"] == 1
    assert not playback.stats["failed"]


def test_smoke_and_runtime_resource_limits(monkeypatch):
    calls = []
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {7, 9})
    monkeypatch.setattr(subprocess, "run", lambda args, **opts: calls.append((args, opts)))
    for args in (
        [media.FFMPEG, "-f", "lavfi"],
        [media.FFMPEG, "-i", "/proc/self/fd/0"],
        [media.FFPROBE],
    ):
        media.run(args, io.BytesIO(), io.BytesIO(), 10)
    for command, opts in calls:
        start = command.index("/usr/bin/taskset")
        assert command[start + 1 : start + 3] == ["-c", "7"]
        assert "--as=805306368" in command and opts["env"]["MALLOC_ARENA_MAX"] == "1"
        if media.FFMPEG in command:
            for flag in ["-filter_threads", "-filter_complex_threads"]:
                assert command[command.index(flag) + 1] == "1"
        else:
            assert "-filter_threads" not in command


def test_safe_worker_upgrade(host, tmp_path, monkeypatch):
    installer.SOURCE.write_bytes(b"new")
    installer.WORKER.write_bytes(b"foreign")
    with pytest.raises(ValueError, match="Unknown playback helper"):
        installer.setup("install")
    installer.WORKER.write_bytes(b"prior")
    monkeypatch.setattr(installer, "PREVIOUS_WORKERS", {hashlib.sha256(b"prior").hexdigest()})

    def fail():
        raise subprocess.CalledProcessError(245, ["ffmpeg", "-f", "lavfi"])

    monkeypatch.setattr(installer, "smoke", fail)
    with pytest.raises(ValueError, match="test MP4, exit 245"):
        installer.setup("install")
    assert installer.WORKER.read_bytes() == b"prior" and installer.SCRIPT.read_text() == host
    assert not installer.BACKUP.exists()
    monkeypatch.setattr(installer, "smoke", lambda: tmp_path / "playback-cache")
    installer.setup("check")
    assert installer.WORKER.read_bytes() == b"prior"
    installer.setup("install")
    assert installer.WORKER.read_bytes() == b"new"


def test_cache_migrates_only_empty_private_directory(tmp_path, monkeypatch):
    # Simulate a setgid root:toplytespy parent and the empty v26 cache.
    tmp_path.chmod(0o2750)
    cache = tmp_path / "playback-cache"
    cache.mkdir()
    cache.chmod(0o2700)
    gid = tmp_path.stat().st_gid
    uid = os.geteuid() + 1000
    monkeypatch.setattr(installer, "archive_account", lambda: (uid, gid))
    transfers = []
    probes = []

    def transfer(fd, user, group):
        assert os.path.samestat(os.fstat(fd), cache.stat())
        transfers.append((user, group))

    monkeypatch.setattr(os, "fchown", transfer)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: probes.append(kw))
    installer.configure_cache(cache, install=False)
    assert not transfers and not probes
    (cache / "private").write_text("do not transfer")
    with pytest.raises(ValueError, match="Nonempty"):
        installer.configure_cache(cache, install=True)
    assert not transfers
    (cache / "private").unlink()
    installer.configure_cache(cache, install=True)
    assert transfers == [(uid, gid)]
    assert (
        probes[0]["user"] == uid and probes[0]["group"] == gid and probes[0]["extra_groups"] == []
    )
    assert cache.stat().st_mode & 0o7777 == 0o700
    assert tmp_path.stat().st_mode & 0o7777 == 0o2750


def test_cache_rejects_unsafe_directories(tmp_path, host):
    cache = tmp_path / "playback-cache"
    cache.symlink_to(tmp_path)
    with pytest.raises(ValueError, match="Unsafe"):
        installer.configure_cache(cache, install=True)
    cache.unlink()
    cache.mkdir()
    cache.chmod(0o755)
    with pytest.raises(ValueError, match="Unsafe"):
        installer.configure_cache(cache, install=True)
    tmp_path.chmod(0o770)
    with pytest.raises(ValueError, match="protected status"):
        installer.configure_cache(cache, install=True)


def test_private_processing_status(playback):
    playback.finish()
    playback.stats["failed"] = 3
    playback.finish()
    assert monitoring.read("media")["failed"] == 3
    assert (media.CACHE / "media.json").stat().st_mode & 0o077 == 0
    assert not (media.STATUS / "media.json").exists()


def test_relative_staging_failure_cleanup(tmp_path, playback, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    file = Path("Media/private.ogg")
    file.write_bytes(b"original")

    def fail(src, voice, target, force=False):
        assert not target.is_absolute()
        target.write_bytes(b"partial")
        raise PermissionError(13, "private", str(file))

    monkeypatch.setattr(media, "convert", fail)
    for _ in range(2):
        playback.prepare(Path("."), {"media": dict(kind="voice", file=str(file))})
    assert playback.stats["failed"] == 2
    assert file.read_bytes() == b"original" and list(file.parent.iterdir()) == [file]
    assert capsys.readouterr().err.splitlines() == [
        "Archive media: stage=prepare error=PermissionError errno=13"
    ]


def test_worker_only_upgrade(host, tmp_path, monkeypatch):
    installer.SOURCE.write_bytes(b"old")
    monkeypatch.setattr(installer, "smoke", lambda: tmp_path / "playback-cache")
    with pytest.raises(ValueError, match="Expected installed playback worker"):
        installer.setup("upgrade-worker")
    installer.setup("install")
    script = installer.SCRIPT.read_bytes() + b"# names and trace installed\n"
    installer.SCRIPT.write_bytes(script)
    installer.SOURCE.write_bytes(b"new")
    with pytest.raises(ValueError, match="Unknown playback helper"):
        installer.setup("upgrade-worker")
    monkeypatch.setattr(installer, "PREVIOUS_WORKERS", {hashlib.sha256(b"old").hexdigest()})
    installer.setup("upgrade-worker")
    installer.setup("upgrade-worker")
    assert installer.SCRIPT.read_bytes() == script
    assert installer.BACKUP.read_text() == host
    assert installer.WORKER.read_bytes() == b"new"


def test_sequential_scan_does_not_evict_next_hit(tmp_path, playback, monkeypatch):
    monkeypatch.setattr(media, "MAX_CACHE", 2)

    def fake(src, voice, target, force=False):
        target.write_bytes(src.read_bytes())

    monkeypatch.setattr(media, "convert", fake)

    def scan(items):
        worker = media.Playback()
        for name in items:
            src = tmp_path / name
            src.write_bytes(name.encode())
            result = worker.get(src, True, tmp_path / "out")
            worker.stats[result] += 1
            assert (tmp_path / "out").read_text() == name
            (tmp_path / "out").unlink()
        worker.finish()
        return worker

    assert scan("ab").cache_size == 2
    assert scan("cab").stats["reused"] == 2
    assert scan("abc").stats["reused"] == 2
    assert scan("ac").cache_size == 1
    assert scan("ac").cache_size == 2
    assert scan("ac").stats["reused"] == 2
