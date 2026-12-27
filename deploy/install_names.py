"""Optional account folder names for the external v29 HTML archive."""

import argparse
import ast
import hashlib
import inspect
import os
import re
import runpy
import stat
import subprocess
from pathlib import Path

html = runpy.run_path(str(Path(__file__).with_name("archive_html.py")))
SCRIPT = html["SCRIPT"]
BACKUP = SCRIPT.with_name("spy-archive-drive.before-names")
trusted = html["trusted"]
atomic = html["atomic"]


class _ToplyteFolders:
    """Embedded in the unprivileged exporter; reuse its PostgreSQL connection."""

    def __init__(self):
        self.names = {}
        self.used = set()

    @staticmethod
    def _decode(blob):
        import json
        import os

        from cryptography.fernet import Fernet, InvalidToken, MultiFernet

        # The v29 writer may load its configuration directly, without exporting
        # DATA_KEY. Reuse its initialized cipher, never copy or log the key.
        ciphers = {
            id(obj): obj for obj in globals().values() if isinstance(obj, (Fernet, MultiFernet))
        }
        try:
            if len(ciphers) == 1:
                cipher = next(iter(ciphers.values()))
            elif key := os.environ.get("DATA_KEY"):
                cipher = Fernet(key.encode())
            else:
                return None
            return json.loads(cipher.decrypt(bytes(blob)))
        except (InvalidToken, ValueError, TypeError):
            return None

    def __call__(self, cur, uid):
        import re
        import sys

        if uid in self.names:
            return self.names[uid]
        folder = f"User {uid}"
        # A second cursor leaves the streaming chat cursor in place.
        with cur.connection.cursor() as lookup:
            lookup.execute("select username from handles where u=%s", (uid,))
            row = lookup.fetchone()
        blob = row.get("username") if isinstance(row, dict) else row[0] if row else None
        if blob:
            name = self._decode(blob)
            if name is None and not getattr(self, "warned", False):
                print("Archive names: username unavailable, using ID", file=sys.stderr)
                self.warned = True
            if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_]{1,32}", name):
                # A handle can be reassigned during a long export.
                if name.lower() not in self.used:
                    if not self.used:
                        print("Archive names: username resolved", file=sys.stderr)
                    self.used.add(name.lower())
                    folder = "@" + name
        self.names[uid] = folder
        return folder


def patch(source):
    lines = source.split("\n")
    head = next(
        (
            i
            for i, line in enumerate(lines)
            if line.startswith("_toplyte_view = _toplyte_runpy.run_path(")
        ),
        None,
    )
    if head is None or "_ToplyteFolders" in source:
        raise ValueError("Expected installed v29 HTML writer without names")
    start = max(
        (i + 1 for i in range(head) if re.search(r"""<<\s*['"]?PY['"]?\s*$""", lines[i])), default=0
    )
    end = lines.index("PY", head)
    if not start or "PY" in lines[start:head]:
        raise ValueError("Unknown Python heredoc")
    code = lines[start:end]
    loop = code.index("        for u,p,i,who,a,b in cur:")
    begin = code.index("                _toplyte_view.begin(path,peer_name,u,p)")
    program = "\n".join(code)
    expected = ast.dump(ast.parse("f'User {int(u)}'", mode="eval").body)
    matches = [
        node
        for node in ast.walk(ast.parse(program))
        if isinstance(node, ast.JoinedStr) and ast.dump(node) == expected
    ]
    matches.sort(key=lambda node: node.lineno)
    if len(matches) not in (1, 2) or not loop < matches[0].lineno - 1 < begin:
        raise ValueError("Unknown owner path layout")
    node = matches[0]
    line = code[node.lineno - 1].encode()
    if node.lineno != node.end_lineno or not re.match(
        rb"\s*path\s*=\s*Path\(\s*$", line[: node.col_offset]
    ):
        raise ValueError("Unexpected owner path expression")
    code[node.lineno - 1] = (
        line[: node.col_offset] + b"_toplyte_folders(cur,int(u))" + line[node.end_col_offset :]
    ).decode()
    if len(matches) == 2:
        # v29 also writes account-level files after the chat stream closes.
        # Reuse the snapshot name without touching the (possibly closed) cursor.
        folder = matches[1]
        pos = folder.lineno - 1
        if (
            pos <= begin
            or folder.end_lineno != folder.lineno
            or not re.fullmatch(r"    folder\s*=\s*Path\(.*\)\s*", code[pos])
            or ast.dump(ast.parse(code[pos].strip()))
            != ast.dump(ast.parse('folder=Path(f"User {int(u)}")'))
        ):
            raise ValueError("Unexpected account folder expression")
        code[pos] = '    folder=Path(_toplyte_folders.names.get(int(u), f"User {int(u)}"))'
    code[head - start] += (
        "\n" + inspect.getsource(_ToplyteFolders) + "\n_toplyte_folders = _ToplyteFolders()"
    )
    compile("\n".join(code), "<archive-names>", "exec", dont_inherit=True)
    return "\n".join([*lines[:start], *code, *lines[end:]])


# Versions 31 and 32 embedded the same helper. Accept only that exact helper
# and require the rest of the installed script to match the backup-derived patch.
PREVIOUS_HELPER = "3e98e523820ddd2b732bd27db104affb66d258147fb2e8c3c0f139b5f5a06fa5"


def previous_install(current, modified):
    prefix, marker, suffix = modified.partition(inspect.getsource(_ToplyteFolders).encode())
    if not marker or not current.startswith(prefix) or not current.endswith(suffix):
        return False
    previous = current[len(prefix) : -len(suffix)]
    return hashlib.sha256(previous).hexdigest() == PREVIOUS_HELPER


def setup(action):
    if os.geteuid() != 0:
        raise ValueError("Run as root")
    current = trusted(SCRIPT)
    info = SCRIPT.stat()
    saved = BACKUP.exists() or BACKUP.is_symlink()
    if not saved and action == "rollback":
        raise ValueError("No names backup")
    original = trusted(BACKUP) if saved else current
    modified = patch(original.decode()).encode()
    if current not in (original, modified) and not previous_install(current, modified):
        raise ValueError("Archive changed since backup; refusing overwrite")
    target = original if action == "rollback" else modified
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
        raise ValueError("Concurrent change to archive script")
    atomic(SCRIPT, target, stat.S_IMODE(info.st_mode), info.st_gid)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["check", "install", "rollback"])
    args = parser.parse_args()
    try:
        setup(args.action)
    except SyntaxError as exc:
        raise SystemExit(f"Python syntax check failed at line {exc.lineno}") from None
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc)) from None
    print("Archive names:", args.action, "OK")
