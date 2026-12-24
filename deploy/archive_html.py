"""Root installer for the Archive-v29 HTML renderer. No Drive or database I/O."""

import argparse
import ast
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

SCRIPT = Path("/usr/local/sbin/spy-archive-drive")
BACKUP = SCRIPT.with_name("spy-archive-drive.before-html")
HELPER = SCRIPT.with_name("toplyte-archive-view.py")
SOURCE = Path(__file__).with_name("archive_view.py")


def patch(source):
    """Patch only the known HTML sinks in the embedded Python program."""
    lines = source.split("\n")

    def anchor(prefix):
        matches = [i for i, line in enumerate(lines) if line.startswith(prefix)]
        if len(matches) != 1:
            raise ValueError("Unknown archive layout at " + prefix[:36])
        return matches[0]

    if "_toplyte_view" in source:
        raise ValueError("Archive is already patched")
    css = anchor("CHAT_CSS")
    loop = anchor("        for u,p,i,who,a,b in cur:")
    close = anchor("                    page.write('</main></body></html>')")
    page = anchor(
        '                page=stack.enter_context(io.TextIOWrapper((path/"chat.html").open("wb"),encoding="utf8"))'
    )
    header = anchor("                page.write('<!DOCTYPE html>")
    item = anchor("                docx_items.append(dict(when=when,")
    row = anchor('                page.write(f\'<div class="msg {side}">')
    final = anchor("    page.write('</main></body></html>')")
    index = anchor("Path('index.html').write_text('<!DOCTYPE html>")
    counts = anchor('Path("counts.json").write_text(')
    if not (
        css < loop < close < page < header < item < row < final < index < counts
        and "CHAT_CSS" in lines[header]
        and "body_html" in lines[row]
        and lines[final - 1 : final + 4]
        == ["try:", lines[final], "except Exception:", "    pass", "rows=''"]
        and lines[final + 4] == "for uu,pp,pname,rel in index_rows:"
        and lines[final + 5] == "    href=urllib.parse.quote(rel+'/chat.html')"
        and lines[final + 6].startswith("    rows+='<li>")
        and index == final + 7
        and lines[counts + 1 : counts + 2] == ["PY"]
    ):
        raise ValueError("Unexpected v29 archive layout")
    # Check the entire Python heredoc without running the exporter or reading secrets.
    start = max(
        (i + 1 for i in range(css) if re.search(r"""<<\s*['"]?PY['"]?\s*$""", lines[i])), default=0
    )
    if not start or "PY" in lines[start:css]:
        raise ValueError("Python heredoc not found")
    tree = ast.parse("\n".join(lines[start : counts + 1]))
    assignments = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and node.lineno == css - start + 1
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "CHAT_CSS"
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    ]
    if len(assignments) != 1 or start + assignments[0].end_lineno > loop:
        raise ValueError("Unexpected CHAT_CSS assignment")
    for i in range(css + 1, start + assignments[0].end_lineno):
        lines[i] = ""
    lines[css] = (
        f"import runpy as _toplyte_runpy\n_toplyte_view = _toplyte_runpy.run_path({str(HELPER)!r})['ArchiveView']()"
    )
    # close_chat handles the previous dialog on begin; finish handles the last,
    # including archives with no messages. Do not swallow rendering failures.
    lines[close] = ""
    lines[page] = ""
    lines[header] = "                _toplyte_view.begin(path,peer_name,u,p)"
    lines[row] = "                _toplyte_view.add(i,mo,eo)"
    lines[final - 1] = "_toplyte_view.finish()"
    for i in range(final, index + 1):
        lines[i] = ""
    program = "\n".join(lines[start : counts + 1])
    if re.search(r"\bpage\s*\.|\bCHAT_CSS\b", program):
        raise ValueError("Other HTML writers present")
    compile(program, "<archive-v29>", "exec", dont_inherit=True)
    return "\n".join(lines)


def trusted(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_mode & 0o022:
        raise ValueError(f"Unsafe file: {path}")
    return path.read_bytes()


def atomic(path, data, mode, gid):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fchown(f.fileno(), 0, gid)
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def setup(action):
    if os.geteuid() != 0:
        raise ValueError("Run as root")
    current = trusted(SCRIPT)
    info = SCRIPT.stat()
    saved = BACKUP.exists() or BACKUP.is_symlink()
    if not saved and action == "rollback":
        raise ValueError("No HTML backup")
    original = trusted(BACKUP) if saved else current
    modified = patch(original.decode()).encode()
    if current not in (original, modified):
        raise ValueError("Script changed since backup; refusing overwrite")
    target = original if action == "rollback" else modified
    subprocess.run(
        ["/bin/bash", "-n"],
        input=target,
        env={"PATH": "/usr/bin:/bin"},
        check=True,
        stderr=subprocess.DEVNULL,
    )
    if action != "rollback":
        renderer = trusted(SOURCE)
        compile(renderer, "<archive-view>", "exec")
        if (HELPER.exists() or HELPER.is_symlink()) and trusted(HELPER) != renderer:
            raise ValueError("Different renderer installed; refusing overwrite")
        if action == "check":
            return
        if not saved:
            atomic(BACKUP, original, 0o600, info.st_gid)
        if not HELPER.exists():
            atomic(HELPER, renderer, 0o644, info.st_gid)
    if current != target:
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
        raise SystemExit(
            f"Python syntax check failed at line {exc.lineno}; not installed"
        ) from None
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc)) from None
    print("Archive HTML:", args.action, "OK")
