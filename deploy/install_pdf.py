"""Opt-in PDF upgrade for the known v29 HTML helper. Run with python3 -I."""

import argparse
import os
import runpy
import stat
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
html = runpy.run_path(str(BASE / "archive_html.py"))
trusted = html["trusted"]
atomic = html["atomic"]
VIEW = html["HELPER"]
BACKUP = VIEW.with_name("toplyte-archive-view.before-pdf")
WORKER = VIEW.with_name("toplyte-archive-pdf.py")


def upgrade(original):
    source = original.decode()
    for before, after in [
        (
            "        self.chats = []",
            f"        self.chats = []\n        self.pdf = PDFClient({sys.executable!r}, {str(WORKER)!r})",
        ),
        (
            "        rows.sort(key=lambda m: m.time)",
            "        rows.sort(key=lambda m: m.time)\n        self.pdf.send(chat, rows)",
        ),
        (
            "    def finish(self):\n        self.close_chat()",
            "    def finish(self):\n        self.close_chat()\n        self.pdf.finish()",
        ),
    ]:
        if source.count(before) != 1:
            raise ValueError("Unknown HTML renderer")
        source = source.replace(before, after)
    merged = source.encode() + b"\n" + trusted(BASE / "pdf_client.py")
    compile(merged, "<archive-view-pdf>", "exec")
    return merged


def smoke(worker):
    client = runpy.run_path(str(BASE / "pdf_client.py"))["PDFClient"](sys.executable, str(worker))
    view = runpy.run_path(str(BASE / "archive_view.py"))
    with tempfile.TemporaryDirectory() as folder:
        chat = view["Chat"]("Проверка", folder, 1, "", 1, "User 1 · peer 2")
        client.send(chat, [view["Message"](1, False, "Привет")])
        client.finish()
        if not (Path(folder) / "chat.pdf").read_bytes().startswith(b"%PDF-"):
            raise ValueError("PDF check failed")


def setup(action):
    if os.geteuid() != 0:
        raise ValueError("Run as root")
    original = trusted(BASE / "archive_view.py")
    modified = upgrade(original)
    current = trusted(VIEW)
    info = VIEW.stat()
    saved = BACKUP.exists() or BACKUP.is_symlink()
    if saved and trusted(BACKUP) != original:
        raise ValueError("Unknown backup; refusing overwrite")
    if current not in (original, modified) or (current != original and not saved):
        raise ValueError("Unexpected HTML renderer; refusing overwrite")
    if action == "rollback":
        if not saved:
            raise ValueError("No PDF backup")
        target = original
    else:
        if trusted(html["SCRIPT"]) != html["patch"](trusted(html["BACKUP"]).decode()).encode():
            raise ValueError("Expected active Archive HTML v29")
        source = BASE / "archive_pdf.py"
        worker = trusted(source)
        installed = WORKER.exists() or WORKER.is_symlink()
        if installed and trusted(WORKER) != worker:
            raise ValueError("Unexpected PDF worker; refusing overwrite")
        smoke(source)
        if action == "check":
            return
        if not saved:
            atomic(BACKUP, original, 0o600, info.st_gid)
        if not installed:
            atomic(WORKER, worker, 0o644, info.st_gid)
        target = modified
    if current != target:
        if trusted(VIEW) != current:
            raise ValueError("Concurrent change to HTML helper")
        atomic(VIEW, target, stat.S_IMODE(info.st_mode), info.st_gid)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["check", "install", "rollback"])
    args = parser.parse_args()
    try:
        setup(args.action)
    except (OSError, RuntimeError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
    print("Archive PDF:", args.action, "OK")
