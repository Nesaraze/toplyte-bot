"""Offline PDF plugin: synthetic messages, no credentials or connected services."""

import runpy
from dataclasses import asdict
from pathlib import Path

import pytest
from PIL import Image
from pypdf import PdfReader

from deploy import archive_pdf as pdf
from deploy import install_pdf as install
from deploy.archive_view import Attachment, Chat, Message

pytestmark = pytest.mark.unit


def test_phone_pdf(tmp_path):
    media = tmp_path / "Media"
    media.mkdir()
    Image.new("RGB", (900, 500), "#14abb0").save(media / "test.jpg")
    (media / "broken.png").write_bytes(b"bad")
    chat = Chat("Алиса", str(tmp_path), 1, "", 2, "User 3 · peer 7")
    rows = [
        Message(
            75540,
            False,
            "Привет",
            ((75600, "Правка"), (75700, "Второй вариант")),
            75800,
            (
                Attachment("photo", "Media/test.jpg", "test.jpg"),
                Attachment("photo", "Media/broken.png", "broken.png"),
            ),
        ),
        Message(75660, True, "Старт\n" + "ж" * 7000 + "\nФиниш", missing_media=True),
    ]
    pdf.render(asdict(chat), list(map(asdict, rows)))
    path = tmp_path / "chat.pdf"
    reader = PdfReader(path)
    assert len(reader.pages) > 2
    assert reader.pages[0].mediabox.width == 360
    assert len(reader.pages[0].images) == 1
    text = "\n".join(page.extract_text() for page in reader.pages)
    for value in [
        "Алиса",
        "Привет",
        "Правка",
        "Второй вариант",
        "Удалено · 02.01.1970 00:03",
        "23:59",
        "00:01",
        "Старт",
        "продолжение",
        "Финиш",
        "broken.png",
        "Вложение недоступно",
    ]:
        assert value in text
    assert text.count("ж") >= 7000
    before = path.read_bytes()
    pdf.render(asdict(chat), list(map(asdict, rows)))
    assert path.read_bytes() == before


def test_photo_limits(tmp_path):
    (tmp_path / "Media").mkdir()
    Image.new("RGB", (10, 10)).save(tmp_path / "outside.jpg")
    (tmp_path / "Media/link.jpg").symlink_to(tmp_path / "outside.jpg")
    for ref in ["Media/link.jpg", "Media/../outside.jpg", "outside.jpg", "Media/not-found.jpg"]:
        assert pdf.photo(tmp_path, ref) is None
    assert all(
        pdf.FONT.stringWidth(line, 14) <= 256.01
        for line in pdf.lines("Очень длинно " * 500, 14, 256)
    )


def test_pdf_setup_and_worker(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(install.os, "geteuid", lambda: 0)
    monkeypatch.setattr(install, "trusted", Path.read_bytes)
    monkeypatch.setattr(install, "atomic", lambda path, data, *a: path.write_bytes(data))
    for key in ("VIEW", "BACKUP", "WORKER"):
        monkeypatch.setattr(install, key, tmp_path / key)
    for key in ("SCRIPT", "BACKUP"):
        monkeypatch.setitem(install.html, key, tmp_path / ("html-" + key))
        install.html[key].write_text("v29")
    monkeypatch.setitem(install.html, "patch", lambda s: s)
    original = (install.BASE / "archive_view.py").read_bytes()
    install.VIEW.write_bytes(original)
    install.setup("check")
    assert not install.WORKER.exists()
    install.setup("install")
    install.setup("install")
    view = runpy.run_path(str(install.VIEW))["ArchiveView"]()
    for i in [1, 2]:
        folder = Path(f"User {i}")
        folder.mkdir()
        view.begin(folder, "Друг", i, 7)
        view.add(1, {"t": 120, "author": 7}, {"k": "new", "body": f"Чат {i}"})
    view.finish()
    for i in [1, 2]:
        folder = Path(f"User {i}")
        assert f"Чат {i}" in PdfReader(folder / "chat.pdf").pages[0].extract_text()
        assert (folder / "chat.html").exists() and (folder / "preview.html").exists()
    install.setup("rollback")
    assert install.VIEW.read_bytes() == original
    install.VIEW.write_bytes(b"unknown")
    with pytest.raises(ValueError, match="refusing overwrite"):
        install.setup("install")
