"""Install optional Drive playback conversion on the known HTML v29 exporter."""

import argparse
import ast
import hashlib
import os
import pwd
import re
import runpy
import stat
import subprocess
import tempfile
import wave
from pathlib import Path

BASE = Path(__file__).resolve().parent
html = runpy.run_path(str(BASE / "archive_html.py"))
trusted = html["trusted"]
atomic = html["atomic"]
SCRIPT = html["SCRIPT"]
BACKUP = SCRIPT.with_name("spy-archive-drive.before-media")
WORKER = SCRIPT.with_name("toplyte-archive-media.py")
SOURCE = BASE / "archive_media.py"
PREVIOUS_WORKERS = {
    "e3b36f46a1c129f00c1803a3a284cdef0b344f184c17de31fcf5c554bcb1fb69",  # #37
    "6b6cec33e854911c2ab874b96045e0f99e24f354121d8496812c51e89e2b32f1",  # #27
    "251087cd8c28987ae415d87f570eb79565c694ef55a421041ff703de57eddaf4",  # #25
    "eb692ff20be7adcae5a9d7670f6e4a28702be387a1d39c470e1a52dba79082b9",  # #26
}


def patch(source):
    """Replace only specific statements in the already installed Python heredoc."""
    lines = source.split("\n")
    head = next(
        i
        for i, line in enumerate(lines)
        if line.startswith("_toplyte_view = _toplyte_runpy.run_path(")
    )
    start = max(i + 1 for i in range(head) if re.search(r"""<<\s*['"]?PY['"]?\s*$""", lines[i]))
    end = lines.index("PY", head)
    program = "\n".join(lines[start:end])
    tree = ast.parse(program)
    code = program.split("\n")
    loop = code.index("        for u,p,i,who,a,b in cur:") + 1
    row = code.index("                _toplyte_view.add(i,mo,eo)") + 1
    finish = code.index("_toplyte_view.finish()") + 1
    txt = []
    docs = []
    media = []
    appends = []
    for node in ast.walk(tree):
        if not loop < getattr(node, "lineno", 0) < finish:
            continue
        if (
            isinstance(node, ast.BinOp)
            and isinstance(node.op, ast.Div)
            and isinstance(node.left, ast.Name)
            and node.left.id == "path"
            and isinstance(node.right, ast.Constant)
            and node.right.value == "chat.txt"
        ):
            txt.append(node)
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name)
                and target.value.id == "eo"
                and isinstance(target.slice, ast.Constant)
                and target.slice.value == "media"
                and not isinstance(node.value, ast.Constant)
            ):
                media.append(node)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            call = node.value
            name = ast.unparse(call.func)
            if name == "docx_items.append":
                appends.append(node)
            elif (
                (
                    "docx" in name.lower()
                    or any(
                        isinstance(n, ast.Constant) and n.value == "chat.docx"
                        for n in ast.walk(call)
                    )
                )
                and any(isinstance(n, ast.Name) and n.id == "docx_items" for n in ast.walk(call))
            ) or (
                isinstance(call.func, ast.Attribute)
                and call.func.attr in ("write_bytes", "write_text", "save")
                and any(
                    isinstance(n, ast.Constant) and n.value == "chat.docx" for n in ast.walk(call)
                )
            ):
                docs.append(node)
    docs.sort(key=lambda node: node.lineno)
    if len(txt) != 1 or len(docs) != 2 or len(appends) != 1 or len(media) != 1:
        raise ValueError(
            f"Unknown writer: TXT={len(txt)}, DOCX={len(docs)}, rows={len(appends)}, media={len(media)}"
        )
    hook = media[0]
    if not docs[0].lineno < txt[0].lineno < hook.lineno < appends[0].lineno < row < docs[1].lineno:
        raise ValueError("Unexpected writer order")
    # Keep the existing text stream lifetime, but never put chat.txt in the tree.
    text = txt[0]
    if text.lineno != text.end_lineno or code[text.lineno - 1].count("chat.txt") != 1:
        raise ValueError("Unknown TXT path")
    code[text.lineno - 1] = code[text.lineno - 1].replace("chat.txt", "/dev/null")
    for node in [*docs, *appends]:
        # AST columns are UTF-8 byte offsets. Preserve inline try/if and comments.
        prefix = code[node.lineno - 1].encode()[: node.col_offset].decode()
        suffix = code[node.end_lineno - 1].encode()[node.end_col_offset :].decode()
        code[node.lineno - 1] = prefix + "pass" + suffix
        for i in range(node.lineno, node.end_lineno):
            code[i] = ""
    code[head - start] += (
        f"\n_toplyte_media = _toplyte_runpy.run_path({str(WORKER)!r})['Playback']()"
    )
    code[hook.end_lineno - 1] += "\n" + " " * hook.col_offset + "_toplyte_media.prepare(path,eo)"
    code[finish - 1] += "\n_toplyte_media.finish()"
    result = "\n".join(code)
    compile(result, "<archive-media>", "exec")
    return "\n".join([*lines[:start], result, *lines[end:]])


def playback_test(worker, sample):
    # Exercise the writer, not just the codecs. No reads/writes in the live cache.
    root = sample.parent
    cache = root / "cache"
    cache.mkdir(mode=0o700)
    private = root / "private"
    tree = private / "tree"
    (tree / "Media").mkdir(parents=True)
    playback = worker["Playback"]
    namespace = playback.__init__.__globals__
    previous = namespace["CACHE"]
    namespace["CACHE"] = cache
    cwd = Path.cwd()
    try:
        raw = sample.read_bytes()
        os.chdir(tree)
        private.chmod(0o600)
        for expected in ("converted", "reused"):
            source = Path("Media") / (expected + ".wav")
            source.write_bytes(raw)
            event = {"media": {"kind": "voice", "file": str(source)}}
            writer = playback()
            writer.prepare(Path("."), event)
            if (
                writer.stats[expected] != 1
                or writer.stats["failed"]
                or Path(event["media"]["original"]).read_bytes() != raw
                or not Path(event["media"]["file"]).stat().st_size
            ):
                raise ValueError("Playback self-test failed: " + expected)
    finally:
        private.chmod(0o700)
        os.chdir(cwd)
        namespace["CACHE"] = previous


def smoke():
    worker = runpy.run_path(str(SOURCE))
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder) / "test.wav"
        with wave.open(str(file), "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", ""))
            wav.writeframes(bytes(16000))
        playback_test(worker, file)
        with tempfile.TemporaryFile() as src, tempfile.TemporaryFile() as dst:
            worker["run"](
                [
                    worker["FFMPEG"],
                    "-v",
                    "error",
                    "-nostdin",
                    "-f",
                    "lavfi",
                    "-threads",
                    "1",
                    "-i",
                    "color=size=64x64:duration=0.4",
                    "-f",
                    "lavfi",
                    "-threads",
                    "1",
                    "-i",
                    "anullsrc",
                    "-t",
                    "0.4",
                    "-c:v",
                    "mpeg4",
                    "-threads",
                    "1",
                    "-c:a",
                    "aac",
                    "-f",
                    "mp4",
                    "-y",
                    "/proc/self/fd/1",
                ],
                src,
                dst,
                10,
            )
            video = file.with_suffix(".mp4")
            video.write_bytes(dst.read())
        worker["convert"](video, False, file.with_suffix(".ready"), force=True)
    return worker["CACHE"]


def require_root():
    if os.geteuid() != 0:
        raise ValueError("Run as root")


def archive_account():
    account = pwd.getpwnam("toplytespy")
    if not account.pw_uid:
        raise ValueError("Expected unprivileged toplytespy account")
    return account.pw_uid, account.pw_gid


def configure_cache(cache, install):
    # v29 runs the Python writer via runuser, unlike the root-owned publisher.
    uid, gid = archive_account()
    parent = cache.parent.lstat()
    if (
        not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid != os.geteuid()
        or parent.st_gid != gid
        or parent.st_mode & 0o022
        or not parent.st_mode & stat.S_IXGRP
    ):
        raise ValueError("Expected protected status directory accessible to toplytespy")
    if not cache.exists() and not cache.is_symlink():
        if not install:
            return
        cache.mkdir(mode=0o700)
    info = cache.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid not in (uid, os.geteuid())
        or stat.S_IMODE(info.st_mode) not in (0o700, 0o2700)
    ):
        raise ValueError("Unsafe playback cache")
    # Never transfer existing private data or recursively change ownership.
    if info.st_uid != uid and any(cache.iterdir()):
        raise ValueError("Nonempty root playback cache; refusing ownership transfer")
    if not install:
        return
    fd = os.open(cache, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not os.path.samestat(info, os.fstat(fd)):
            raise ValueError("Playback cache changed during installation")
        if (info.st_uid, info.st_gid) != (uid, gid):
            os.fchown(fd, uid, gid)
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    # Check actual traversal/write permissions before switching the worker.
    credentials = dict(user=uid, group=gid, extra_groups=[]) if os.geteuid() != uid else {}
    try:
        subprocess.run(
            [
                "/usr/bin/python3",
                "-I",
                "-c",
                "import sys,tempfile; f=tempfile.NamedTemporaryFile(dir=sys.argv[1]); f.close()",
                str(cache),
            ],
            **credentials,
            cwd="/",
            env={"PATH": "/usr/bin:/bin"},
            timeout=10,
            check=True,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.SubprocessError as exc:
        raise ValueError("Playback cache write test failed for toplytespy") from exc


def setup(action):
    require_root()
    current = trusted(SCRIPT)
    info = SCRIPT.stat()
    saved = BACKUP.exists() or BACKUP.is_symlink()
    original = trusted(BACKUP) if saved else current
    if original != html["patch"](trusted(html["BACKUP"]).decode()).encode():
        raise ValueError("Expected installed v29 HTML script")
    modified = patch(original.decode()).encode()
    if action == "upgrade-worker":
        # Names and trace may be installed on top of media. Never rewrite
        # the exporter or its backups in this mode.
        hook = f"_toplyte_media = _toplyte_runpy.run_path({str(WORKER)!r})['Playback']()"
        if not saved or not WORKER.exists() or current.decode().splitlines().count(hook) != 1:
            raise ValueError("Expected installed playback worker")
        target = current
    else:
        if current not in (original, modified):
            raise ValueError("Archive changed since backup; refusing overwrite")
        target = original if action == "rollback" else modified
    subprocess.run(
        ["/bin/bash", "-n"],
        input=target,
        check=True,
        stderr=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin"},
    )
    if action == "rollback":
        if not saved:
            raise ValueError("No media backup")
    else:
        worker = trusted(SOURCE)
        installed = trusted(WORKER) if WORKER.exists() or WORKER.is_symlink() else None
        if (
            installed not in (None, worker)
            and hashlib.sha256(installed).hexdigest() not in PREVIOUS_WORKERS
        ):
            raise ValueError("Unknown playback helper")
        try:
            cache = smoke()
        except subprocess.CalledProcessError as exc:
            stage = (
                "test MP4"
                if "lavfi" in exc.cmd
                else "media probe"
                if "-show_entries" in exc.cmd
                else "media conversion/decoding"
            )
            raise ValueError(
                f"FFmpeg/FFprobe self-test failed: {stage}, exit {exc.returncode}"
            ) from None
        except (subprocess.SubprocessError, KeyError, ValueError) as exc:
            raise ValueError("FFmpeg/FFprobe self-test failed: " + type(exc).__name__) from None
        configure_cache(cache, install=action in ("install", "upgrade-worker"))
        if action == "check":
            return
        if not saved:
            atomic(BACKUP, original, 0o600, info.st_gid)
        if installed != worker:
            latest = trusted(WORKER) if WORKER.exists() or WORKER.is_symlink() else None
            if latest != installed:
                raise ValueError("Concurrent change to playback helper")
            atomic(WORKER, worker, 0o644, info.st_gid)
    if current != target:
        if trusted(SCRIPT) != current:
            raise ValueError("Concurrent change to archive script")
        atomic(SCRIPT, target, stat.S_IMODE(info.st_mode), info.st_gid)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action", choices=["check", "install", "rollback", "upgrade-worker", "selftest"]
    )
    args = parser.parse_args()
    try:
        if args.action == "selftest":
            smoke()
        else:
            setup(args.action)
    except SyntaxError as exc:
        raise SystemExit(f"Unknown Python writer near line {exc.lineno}") from None
    except (StopIteration, IndexError, KeyError, subprocess.SubprocessError):
        raise SystemExit(
            "Archive structure or FFmpeg/FFprobe self-test failed; not installed"
        ) from None
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
    print("Archive media:", args.action, "OK")
