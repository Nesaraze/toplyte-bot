"""Isolated v29 writer integration with synthetic rows and a local temporary tree."""

import os
import subprocess
from pathlib import Path

import pytest

from deploy import archive_html as installer

pytestmark = pytest.mark.unit

# The relevant shape of the host's writer; no database, credentials or remote.
SOURCE = """#!/bin/bash
set -eu
python3 -I - <<'PY'
from pathlib import Path
import io,urllib.parse
from contextlib import ExitStack
CHAT_CSS = "body{}"
last=None
index_rows=[]
peer_name='A & B'
cur=[(1,2,4,'A',dict(t=100,author=2),dict(id=1,k='new',body='Before')),
     (1,2,4,'A',dict(t=100,author=2),dict(id=2,k='edit',ts=104,body='After')),
     (1,2,4,'A',dict(t=100,author=2),dict(id=3,k='del',received=250)),
     (1,2,8,'A',dict(t=105,author=1),dict(id=4,k='new',media={'kind':'photo','file':'Media/img.jpg'})),
     (2,3,4,'B',dict(t=160,author=3),dict(id=5,k='edit',ts=165,body='<img onerror=bad>',media={'kind':'voice','file':None}))]
with ExitStack() as stack:
    if True:
        for u,p,i,who,a,b in cur:
            if last!=(u,p):
                if last is not None:
                    page.write('</main></body></html>')
                    (path/'chat.docx').write_text('word')
                stack.close()
                path=Path(f"User {int(u)}")/f"{who} [{int(p)}]"
                path.mkdir(parents=True)
                page=stack.enter_context(io.TextIOWrapper((path/"chat.html").open("wb"),encoding="utf8"))
                index_rows.append((u,p,peer_name,str(path)))
                docx_items=[]
                page.write('<!DOCTYPE html><style>'+CHAT_CSS+'</style>')
                last=(u,p)
            if b:
                mo=a
                eo=b
                when='12:00'
                side='me'
                if eo.get('media',{}).get('file'):
                    (path/'Media').mkdir()
                    (path/'Media'/'img.jpg').write_bytes(b'image')
                body_html='text'
                docx_items.append(dict(when=when,side=side))
                page.write(f'<div class="msg {side}">{body_html}</div>')
                (path/'chat.txt').write_text('text')
try:
    (path/'chat.docx').write_text('word')
except Exception:
    pass
try:
    page.write('</main></body></html>')
except Exception:
    pass
rows=''
for uu,pp,pname,rel in index_rows:
    href=urllib.parse.quote(rel+'/chat.html')
    rows+='<li><a href="'+href+'">name</a></li>'
Path('index.html').write_text('<!DOCTYPE html>'+rows,encoding='utf8')
Path("counts.json").write_text(str(len(cur)))
PY
"""


def test_patch_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setattr(installer, "HELPER", installer.SOURCE.resolve())
    script = installer.patch(SOURCE)
    subprocess.run(["/bin/bash", "-c", script], cwd=tmp_path, check=True)
    index = (tmp_path / "index.html").read_text()
    assert index.index("User 1 · peer 2") < index.index("User 2 · peer 3")
    assert "User%201/A%20%5B2%5D/chat.html" in index
    assert "User%202/B%20%5B3%5D/preview.html" in (tmp_path / "preview.html").read_text()
    first = tmp_path / "User 1/A [2]"
    second = tmp_path / "User 2/B [3]"
    for filename in ("chat.html", "preview.html"):
        a = (first / filename).read_text()
        b = (second / filename).read_text()
        assert "Before" in a and "After" in a and "Удалено · 01.01 03:04" in a
        assert "Media/img.jpg" in a and "Before" not in b
        assert "Исходное сообщение недоступно" in b and "Вложение недоступно" in b
        assert "&lt;img onerror=bad&gt;" in b and "onerror=bad" not in a
    assert (first / "chat.html").read_text().count("<article ") == 2
    assert (second / "chat.docx").read_text() == "word"
    assert (first / "chat.txt").read_text() == "text"
    assert (tmp_path / "counts.json").read_text() == "5"


def test_empty_archive(tmp_path, monkeypatch):
    monkeypatch.setattr(installer, "HELPER", installer.SOURCE.resolve())
    script = installer.patch(SOURCE.replace("with ExitStack()", "cur=[]\nwith ExitStack()"))
    subprocess.run(["/bin/bash", "-c", script], cwd=tmp_path, check=True)
    assert "Нет диалогов" in (tmp_path / "index.html").read_text()


def test_unknown_archive_refused():
    for bad in (
        SOURCE + SOURCE,
        SOURCE.replace("body_html", "unknown"),
        SOURCE.replace("page.write", "other.write"),
        SOURCE.replace("except Exception:", "except ValueError:"),
        installer.patch(SOURCE),
    ):
        with pytest.raises(ValueError):
            installer.patch(bad)


def test_install_and_rollback(tmp_path, monkeypatch):
    for key in ("SCRIPT", "HELPER", "BACKUP"):
        monkeypatch.setattr(installer, key, tmp_path / key)
    installer.SCRIPT.write_text(SOURCE)
    installer.SCRIPT.chmod(0o750)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "fchown", lambda *a: None)
    orig = Path.lstat

    def root(path):
        info = orig(path)
        return os.stat_result((*info[:4], 0, *info[5:]))

    monkeypatch.setattr(Path, "lstat", root)
    installer.setup("check")
    assert not installer.HELPER.exists() and not installer.BACKUP.exists()
    installer.setup("install")
    installer.setup("install")
    assert installer.SCRIPT.stat().st_mode & 0o777 == 0o750
    assert installer.HELPER.read_bytes() == installer.SOURCE.read_bytes()
    assert installer.BACKUP.read_text() == SOURCE
    installer.setup("rollback")
    assert installer.SCRIPT.read_text() == SOURCE
    installer.SCRIPT.write_text("foreign")
    with pytest.raises(ValueError, match="refusing overwrite"):
        installer.setup("install")
    installer.SCRIPT.write_text(SOURCE)
    installer.HELPER.write_text("other")
    with pytest.raises(ValueError, match="Different renderer"):
        installer.setup("install")


def test_multiline_css_and_invalid_python():
    assert "CHAT_CSS" not in installer.patch(
        SOURCE.replace('CHAT_CSS = "body{}"', 'CHAT_CSS="""\nbody{}\n"""')
    )
    with pytest.raises(SyntaxError):
        installer.patch(SOURCE.replace("last=None", "last=)"))


def test_unknown_deletion_time(tmp_path):
    from deploy.archive_view import ArchiveView

    view = ArchiveView()
    view.begin(tmp_path, "name", 1, 2)
    view.add(4, {"t": 120, "author": 2}, {"k": "del"})
    view.close_chat()
    for name in ("chat.html", "preview.html"):
        html = (tmp_path / name).read_text()
        assert "<b>Удалено</b>" in html and "Удалено ·" not in html
