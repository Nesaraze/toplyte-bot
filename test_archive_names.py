from pathlib import Path

import pytest

from core import enc
from deploy import archive_html, install_media
from deploy import install_names as names
from test_archive_html import SOURCE
from test_archive_media import RAW

pytest_plugins = ["test_bot"]


def test_names_in_export(b, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(archive_html, "HELPER", archive_html.SOURCE.resolve())
    b.q("insert into handles values(1,%s,%s)", b.handle_key("Test_User"), enc("Test_User"))
    script = names.patch(archive_html.patch(SOURCE))
    program = script.split("<<'PY'\n")[1].split("\nPY\n")[0]

    # Supply the real test connection alongside the synthetic chat rows.
    class Rows(list):
        connection = b.con

    exec(program.replace("with ExitStack()", "cur=Rows(cur)\nwith ExitStack()"), {"Rows": Rows})
    assert Path("@Test_User/A [2]/Media/img.jpg").read_bytes() == b"image"
    assert Path("User 2/B [3]/chat.html").exists()
    assert not Path("User 1").exists()
    for index, chat in [("index", "chat"), ("preview", "preview")]:
        assert f"%40Test_User/A%20%5B2%5D/{chat}.html" in Path(index + ".html").read_text()


def test_names_snapshot(b):
    folders = names._ToplyteFolders()
    with b.con.transaction(), b.con.cursor(name="stream") as cur:
        cur.execute("select generate_series(1,3) as i")
        assert cur.fetchone()["i"] == 1
        for i, value in enumerate(
            [enc("One"), enc("ONE"), enc("../bad"), b"broken", None, enc("Another")], 1
        ):
            b.q("insert into handles values(%s,%s,%s)", i, str(i), value)
            assert folders(cur, i) == {1: "@One", 6: "@Another"}.get(i, f"User {i}")
        b.q("update handles set username=%s where u=1", enc("New"))
        assert folders(cur, 1) == "@One"
        assert names._ToplyteFolders()(cur, 1) == "@New"
        assert cur.fetchone()["i"] == 2


@pytest.mark.unit
def test_setup_with_media(tmp_path, monkeypatch):
    original = install_media.patch(archive_html.patch(RAW))
    for key in ["SCRIPT", "BACKUP"]:
        monkeypatch.setattr(names, key, tmp_path / key)
    monkeypatch.setattr(names.os, "geteuid", lambda: 0)
    monkeypatch.setattr(names, "trusted", Path.read_bytes)
    monkeypatch.setattr(names, "atomic", lambda path, data, *args: path.write_bytes(data))
    names.SCRIPT.write_text(original)
    names.setup("check")
    assert not names.BACKUP.exists()
    names.setup("install")
    names.setup("install")
    assert names.BACKUP.read_text() == original
    assert "_toplyte_media.prepare(path,eo)" in names.SCRIPT.read_text()
    assert "_toplyte_folders(cur,int(u))" in names.SCRIPT.read_text()
    names.setup("rollback")
    assert names.SCRIPT.read_text() == original
    names.SCRIPT.write_text("unknown")
    with pytest.raises(ValueError, match="refusing overwrite"):
        names.setup("install")
    for invalid in [
        SOURCE,
        original.replace("User {int(u)}", "Other {int(u)}"),
        original.replace('path=Path(f"User', 'other=Path(f"User'),
    ]:
        with pytest.raises(ValueError):
            names.patch(invalid)
