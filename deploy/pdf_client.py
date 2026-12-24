"""Appended to the installed HTML helper only when PDF export is enabled."""

import json
import subprocess
from dataclasses import asdict


class PDFClient:
    def __init__(self, python, worker):
        self.command = [python, "-I", worker]
        self.process = None

    def send(self, chat, rows):
        # Reuse the system interpreter across chats even if v29 runs in a venv.
        if self.process is None:
            self.process = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        try:
            record = json.dumps([asdict(chat), [asdict(row) for row in rows]], ensure_ascii=False)
            self.process.stdin.write(record.encode() + b"\n")
            self.process.stdin.flush()
            if self.process.stdout.readline() != b"OK\n":
                raise RuntimeError("PDF export failed; check PDF dependencies and disk space")
        except Exception:
            self.process.kill()
            self.process.wait()
            raise

    def finish(self):
        if self.process is not None:
            with self.process as proc:
                proc.stdin.close()
                if proc.wait():
                    raise RuntimeError("PDF worker failed")
            self.process = None
