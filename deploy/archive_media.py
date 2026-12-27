"""Local playback derivatives for v29. Input is an already saved chat attachment."""

import hashlib
import json
import math
import os
import pwd
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

STATUS = Path("/var/lib/spy-drive-status")
CACHE = STATUS / "playback-cache"
FFMPEG = "/usr/bin/ffmpeg"
FFPROBE = "/usr/bin/ffprobe"
MIB = 1024**2
RESERVE = 2 * 1024 * MIB
MAX_CACHE = 1024 * MIB
MAX_OUTPUT = 40 * MIB
MAX_SECONDS = 480
INPUT = [
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    "ogg,mp3,mov,matroska,webm,wav,aac,flac,avi",
    "-max_alloc",
    "67108864",
]


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(MIB):
            h.update(block)
    return h.hexdigest()


def run(args, source, output, timeout):
    # The decoder never needs the archive tree, environment, or root privileges.
    # Anonymous seekable files also handle MOVs whose index is at the end.
    opts = {}
    if os.geteuid() == 0:
        account = pwd.getpwnam("nobody")
        opts = dict(user=account.pw_uid, group=account.pw_gid, extra_groups=[])
        for stream in (source, output):
            os.fchown(stream.fileno(), account.pw_uid, account.pw_gid)
    # FFmpeg can size independent lavfi pools from the CPU affinity mask,
    # even with -threads 1 on an encoder. Use one CPU allowed to this service.
    cpu = str(min(os.sched_getaffinity(0)))
    if args[0] == FFMPEG:
        args = [FFMPEG, "-filter_threads", "1", "-filter_complex_threads", "1", *args[1:]]
    source.seek(0)
    output.seek(0)
    output.truncate()
    subprocess.run(
        [
            "/usr/bin/nice",
            "-n",
            "15",
            "/usr/bin/taskset",
            "-c",
            cpu,
            "/usr/bin/prlimit",
            "--as=805306368",
            f"--fsize={MAX_OUTPUT}",
            "--",
            *args,
        ],
        stdin=source,
        stdout=output,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        check=True,
        cwd="/",
        env={
            "PATH": "/usr/bin:/bin",
            "OPENBLAS_NUM_THREADS": "1",
            "OMP_NUM_THREADS": "1",
            # Per-thread glibc arenas can exhaust RLIMIT_AS despite low RSS.
            "MALLOC_ARENA_MAX": "1",
        },
        **opts,
    )
    output.seek(0)


def probe(stream):
    with tempfile.TemporaryFile() as report:
        run(
            [
                FFPROBE,
                "-v",
                "error",
                *INPUT,
                "-threads",
                "1",
                "-show_entries",
                "format=duration:stream=codec_type,codec_name,pix_fmt,width,height,profile",
                "-of",
                "json",
                "/proc/self/fd/0",
            ],
            stream,
            report,
            10,
        )
        data = json.loads(report.read(65536))
    duration = float(data["format"]["duration"])
    if not math.isfinite(duration) or not 0 < duration <= 7200:
        raise ValueError("duration")
    streams = {}
    for item in data["streams"]:
        streams.setdefault(item["codec_type"], item)
    return duration, streams


def convert(file, voice, target, force=False):
    with (
        tempfile.TemporaryFile() as src,
        tempfile.TemporaryFile() as dst,
        tempfile.TemporaryFile() as check,
    ):
        with file.open("rb") as stream:
            shutil.copyfileobj(stream, src)
        duration, streams = probe(src)
        base = [
            FFMPEG,
            "-v",
            "error",
            "-nostdin",
            "-xerror",
            "-threads",
            "1",
            *INPUT,
            "-i",
            "/proc/self/fd/0",
        ]
        if voice:
            if "audio" not in streams:
                raise ValueError("missing audio")
            args = [
                "-map",
                "0:a:0",
                "-c:a",
                "libmp3lame",
                "-ac",
                "1",
                "-ar",
                "44100",
                "-b:a",
                "96k",
                "-f",
                "mp3",
            ]
        else:
            v = streams["video"]
            w, h = v["width"], v["height"]
            if not 0 < w * h <= 9_000_000 or max(w, h) > 4096:
                raise ValueError("dimensions")
            args = ["-map", "0:v:0", "-map", "0:a:0?"]
            if (
                not force
                and v["codec_name"] == "h264"
                and v.get("pix_fmt") == "yuv420p"
                and max(w, h) <= 1920
            ):
                args += ["-c:v", "copy"]
            else:
                args += [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "23",
                    "-vf",
                    "scale='min(1280,iw)':'min(1280,ih)':force_original_aspect_ratio=decrease,pad=ceil(iw/2)*2:ceil(ih/2)*2,format=yuv420p",
                ]
            audio = streams.get("audio", {})
            if not force and audio.get("codec_name") == "aac" and audio.get("profile") == "LC":
                args += ["-c:a", "copy"]
            else:
                args += ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]
            args += ["-movflags", "+faststart", "-f", "mp4"]
        run(
            [
                *base,
                "-map_metadata",
                "-1",
                "-map_chapters",
                "-1",
                *args,
                "-threads",
                "1",
                "-y",
                "/proc/self/fd/1",
            ],
            src,
            dst,
            90,
        )
        seconds, actual = probe(dst)
        if abs(duration - seconds) > max(1, duration * 0.01):
            raise ValueError("incomplete")
        if "audio" in streams and actual["audio"]["codec_name"] != ("mp3" if voice else "aac"):
            raise ValueError("audio")
        if not voice and (
            actual["video"]["codec_name"] != "h264" or actual["video"]["pix_fmt"] != "yuv420p"
        ):
            raise ValueError("video")
        # Decode the entire result, not just its container header.
        run([*base, "-map", "0", "-threads", "1", "-f", "null", "-"], dst, check, 45)
        dst.seek(0)
        with target.open("xb") as result:
            shutil.copyfileobj(dst, result)


@contextmanager
def staging_file(parent):
    # v29 can enter tree/ before dropping privileges. Python 3.12+ mkdtemp
    # resolves a relative dir to an absolute path, which then needs traversal
    # rights through root's private workspace. Keep both writes and cleanup
    # relative to the supplied media directory, on the destination filesystem.
    folder = parent / (".play-" + secrets.token_hex(16))
    folder.mkdir(mode=0o700)
    ready = folder / "validated"
    try:
        yield ready
    finally:
        ready.unlink(missing_ok=True)
        folder.rmdir()


def copy_digest(source, dest):
    h = hashlib.sha256()
    while block := source.read(MIB):
        h.update(block)
        dest.write(block)
    return h.hexdigest()


class Playback:
    def __init__(self):
        self.stats = dict(converted=0, reused=0, failed=0, retries=0, deferred=0, missing=0)
        self.spent = 0
        self.warned = set()
        self.cache = {}
        self.cache_size = 0
        if (
            CACHE.is_symlink()
            or not CACHE.is_dir()
            or CACHE.stat().st_mode & 0o077
            or CACHE.stat().st_uid != os.geteuid()
        ):
            raise ValueError("Unsafe playback cache")
        for path in CACHE.iterdir():
            if (
                not re.fullmatch(r"[0-9a-f]{64}-[0-9a-f]{64}", path.name)
                or path.is_symlink()
                or not path.is_file()
            ):
                continue
            info = path.stat()
            self.cache[path.name[:64]] = (info.st_mtime, info.st_size, path)
            self.cache_size += info.st_size
        self.trim(0)
        self.unseen = set(self.cache)
        self.pressure = False

    def warn(self, stage, exc):
        if stage not in self.warned:
            self.warned.add(stage)
            print(
                f"Archive media: stage={stage} error={type(exc).__name__} errno={getattr(exc, 'errno', None)}",
                file=sys.stderr,
            )

    def trim(self, extra):
        expired = time.time() - 7 * 86400
        for key, (mtime, size, path) in sorted(self.cache.items(), key=lambda pair: pair[1][0]):
            if mtime >= expired and self.cache_size + extra <= MAX_CACHE:
                break
            self.cache_size -= size
            del self.cache[key]
            path.unlink(missing_ok=True)

    def get(self, file, voice, target):
        key = hashlib.sha256(("v1:" + str(voice) + digest(file)).encode()).hexdigest()
        if key in self.cache:
            _, size, hit = self.cache[key]
            self.unseen.discard(key)
            if 0 < size <= MAX_OUTPUT:
                with target.open("xb") as dest, hit.open("rb") as source:
                    actual = copy_digest(source, dest)
                if actual == hit.name[65:]:
                    return "reused"
                target.unlink()
            hit.unlink()
            del self.cache[key]
            self.cache_size -= size
        if self.spent >= MAX_SECONDS:
            self.stats["deferred"] += 1
            return False
        start = time.monotonic()
        try:
            for retry in range(2):
                try:
                    convert(file, voice, target, force=bool(retry))
                    break
                except (subprocess.SubprocessError, KeyError, ValueError, TypeError):
                    if retry or self.spent + time.monotonic() - start >= MAX_SECONDS:
                        raise
                    self.stats["retries"] += 1
        finally:
            self.spent += time.monotonic() - start
        try:
            size = target.stat().st_size
            if self.cache_size + size > MAX_CACHE:
                # A full sequential scan must not evict the next input just
                # before it is needed. Reclaim obsolete entries after the scan.
                self.pressure = True
            elif shutil.disk_usage(CACHE).free > RESERVE + size:
                with tempfile.NamedTemporaryFile(dir=CACHE) as tmp:
                    with target.open("rb") as src:
                        hit = CACHE / (key + "-" + copy_digest(src, tmp))
                    tmp.flush()
                    os.link(tmp.name, hit)
                self.cache[key] = (hit.stat().st_mtime, size, hit)
                self.cache_size += size
        except OSError as exc:
            self.warn("cache", exc)  # Keep the verified output even if caching failed.
        return "converted"

    def prepare(self, folder, event):
        item = event.get("media") or {}
        kind = item.get("kind")
        if kind not in ("voice", "video", "video_note"):
            return
        if not item.get("file"):
            self.stats["missing"] += 1
            return
        ref = Path(item["file"])
        if ref.parent != Path("Media") or (folder / "Media").is_symlink():
            raise ValueError("Invalid archive media path")
        file = folder / ref
        voice = kind == "voice"
        target = file.with_suffix(".mp3" if voice else ".mp4")
        originals = file.parent / "Originals"
        original = originals / file.name
        if (
            file.is_symlink()
            or originals.is_symlink()
            or original.exists()
            or original.is_symlink()
            or (file != target and (target.exists() or target.is_symlink()))
        ):
            raise ValueError("Unsafe or duplicate media destination")
        stage = "input"
        try:
            if not 0 < file.stat().st_size <= 20 * MIB:
                self.stats["failed"] += 1
                return
            if shutil.disk_usage(folder).free < RESERVE + MAX_OUTPUT:
                self.stats["deferred"] += 1
                return
            stage = "staging"
            with staging_file(file.parent) as ready:
                stage = "prepare"
                result = self.get(file, voice, ready)
                if not result:
                    return
                stage = "original"
                originals.mkdir(exist_ok=True)
                # Keep an exact original, including when playback has the same suffix.
                os.link(file, original)
                stage = "publish"
                try:
                    os.replace(ready, target)
                except OSError:
                    original.unlink()
                    raise
                if target != file:
                    file.unlink()
                self.stats[result] += 1
                item.update(
                    file=target.relative_to(folder).as_posix(),
                    original=original.relative_to(folder).as_posix(),
                )
        except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError) as exc:
            self.warn(stage, exc)
            self.stats["failed"] += 1

    def finish(self):
        if self.pressure:
            for key in self.unseen:
                _, size, hit = self.cache[key]
                try:
                    hit.unlink(missing_ok=True)
                except OSError as exc:
                    self.warn("cache", exc)
                else:
                    del self.cache[key]
                    self.cache_size -= size
            self.unseen.clear()
        report = dict(self.stats, at=int(time.time()), seconds=int(self.spent))
        try:
            with tempfile.NamedTemporaryFile(dir=CACHE, mode="w") as tmp:
                json.dump(report, tmp)
                tmp.flush()
                link = CACHE / ".media-ready"
                link.unlink(missing_ok=True)
                os.link(tmp.name, link)
                os.replace(link, CACHE / "media.json")
        except OSError:
            print("Archive media statistics unavailable")
