"""Optional isolated PDF worker. One JSON record per conversation, no network."""

import io
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image, ImageOps
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

W, H = 360, 720
TOP, END = 63, H - 31
LOCAL = timezone(timedelta(hours=3))
FONT = TTFont("Chat", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
pdfmetrics.registerFont(FONT)
INK = "#162c44"
MUTED = "#506781"
BLUE = "#1263b1"
RED = "#ad263c"


def stamp(seconds):
    return datetime.fromtimestamp(seconds, LOCAL)


def clean(value):
    # Older ReportLab releases cannot encode non-BMP characters reliably.
    value = value.translate(
        str.maketrans(
            {
                "✨": "✦",
                "✅": "✔",
                "❌": "✗",
                "😂": "[смех]",
                "👍": "[палец вверх]",
                "😊": "☺",
                "❤": "♥",
            }
        )
    )
    return "".join(
        c if ord(c) < 65536 and ord(c) in FONT.face.charWidths else f"[U+{ord(c):04X}]"
        for c in value
        if c not in "\ufe0f\u200d" and c.isprintable()
    )


def lines(value, size, width):
    for paragraph in value.expandtabs(4).split("\n"):
        current = ""
        length = 0
        for c in clean(paragraph):
            advance = FONT.stringWidth(c, size)
            if length + advance > width:
                split = current.rfind(" ")
                if split > 0:
                    yield current[:split]
                    current = current[split + 1 :]
                else:
                    yield current
                    current = ""
                length = FONT.stringWidth(current, size)
            current += c
            length += advance
        yield current


def photo(folder, ref):
    path = Path(ref)
    if path.parent != Path("Media") or (folder / "Media").is_symlink():
        return None
    file = folder / path
    try:
        if file.is_symlink() or not file.is_file() or file.stat().st_size > 16 * 1024**2:
            return None
        with Image.open(file, formats=("JPEG", "PNG", "WEBP")) as image:
            if image.width * image.height > 16_000_000:
                return None
            image.thumbnail((512, 384))
            thumb = ImageOps.exif_transpose(image).convert("RGB")
            data = io.BytesIO()
            thumb.save(data, "JPEG", quality=77)
            data.seek(0)
            return ImageReader(data), thumb.width / 2, thumb.height / 2
    except (
        OSError,
        ValueError,
        Image.DecompressionBombError,
        SyntaxError,
        OverflowError,
        IndexError,
    ):
        return None


def parts(folder, row):
    def text(value, size=14, color=INK):
        for line in lines(value.replace("\r\n", "\n").replace("\r", "\n"), size, 256):
            yield line, FONT.stringWidth(line, size), size + 5, color

    if row["deleted"] is not None:
        when = stamp(row["deleted"]).strftime(" · %d.%m.%Y %H:%M") if row["deleted"] else ""
        yield from text("Удалено" + when, 11, RED)
    for item in row["media"]:
        pic = photo(folder, item["path"]) if item["kind"] == "photo" else None
        if pic:
            image, w, h = pic
            yield image, w, h + 5, None
        else:
            size = item["size"]
            yield from text(
                item["name"] + (f" · {size / 1024:.1f} КБ" if size is not None else ""), 12, BLUE
            )
    if row["missing_media"]:
        yield from text("Вложение недоступно", 12, MUTED)
    if row["edits"]:
        yield from text("До изменения", 11, MUTED)
        yield from text(row["text"], 13, MUTED)
        for t, value in row["edits"]:
            yield from text(f"Изменено · {stamp(t):%d.%m %H:%M}", 11, BLUE)
            yield from text(value or "Без текста")
    elif row["text"]:
        yield from text(row["text"])


class Paper:
    def __init__(self, stream, chat):
        self.pdf = Canvas(stream, pagesize=(W, H), invariant=1, pageCompression=1)
        self.pdf.setTitle("Toplyte · Архив")
        self.chat = chat
        self.day = None
        self.y = TOP
        self.page()

    def box(self, x, y, w, h, color, r=0):
        self.pdf.setFillColor(color)
        self.pdf.roundRect(x, H - y - h, w, h, r, fill=1, stroke=0)

    def label(self, x, y, value, size, color):
        self.pdf.setFont("Chat", size)
        self.pdf.setFillColor(color)
        self.pdf.drawString(x, H - y, value)

    def page(self):
        if self.day is not None:
            self.pdf.showPage()
        self.box(0, 0, W, H, "#edf3f8")
        self.box(0, 0, W, 54, "#142c47")
        self.box(14, 12, 30, 30, "#367ace", 15)
        initial = clean(self.chat["name"].strip()[:1].upper()) or "T"
        if len(initial) != 1:
            initial = "T"
        self.label(29 - FONT.stringWidth(initial, 15) / 2, 32, initial, 15, "#ffffff")
        name = next(lines(self.chat["name"], 15, 285))
        self.label(55, 23, name, 15, "#ffffff")
        self.label(55, 40, self.chat["identity"], 10, "#c5d8ef")
        self.label(14, H - 11, "Toplyte   /   МСК · UTC+3", 10, MUTED)
        self.label(303, H - 11, f"стр. {self.pdf.getPageNumber()}", 10, MUTED)
        self.y = TOP

    def bubble(self, row, items, day, continued):
        height = sum(i[2] for i in items) + 28
        if self.y + height + (28 if day != self.day else 0) > END:
            self.page()
            self.day = None
        if day != self.day:
            self.day = day
            self.box(135, self.y, 90, 20, "#d9e6f2", 10)
            self.label(180 - FONT.stringWidth(day, 11) / 2, self.y + 14, day, 11, MUTED)
            self.y += 28
        outgoing = row["outgoing"]
        deleted = row["deleted"] is not None
        caption = ("Вы" if outgoing else "Входящее") + (" · продолжение" if continued else "")
        width = max([FONT.stringWidth(caption, 10) + 44, *(i[1] for i in items)]) + 24
        x = W - width - 13 if outgoing else 13
        color = "#ffe0e3" if deleted else "#cfe6ff" if outgoing else "#ffffff"
        self.box(x, self.y, width, height, color, 12)
        pos = self.y + 9
        for item, w, h, tint in items:
            if tint is None:
                self.pdf.drawImage(item, x + 12, H - pos - h + 5, w, h - 5)
            else:
                self.label(x + 12, pos + h - 5, item, h - 5, tint)
            pos += h
        self.label(x + 12, pos + 11, caption, 10, RED if deleted else MUTED)
        self.label(x + width - 41, pos + 11, stamp(row["time"]).strftime("%H:%M"), 10, MUTED)
        self.y += height + 7

    def write(self, folder, rows):
        for row in rows:
            day = stamp(row["time"]).strftime("%d.%m.%Y")
            chunk = []
            height = 0
            continued = False
            for part in parts(folder, row):
                if height + part[2] > END - TOP - 56:
                    self.bubble(row, chunk, day, continued)
                    chunk = []
                    height = 0
                    continued = True
                height += part[2]
                chunk.append(part)
            self.bubble(row, chunk, day, continued)
        self.pdf.save()


def render(chat, rows):
    folder = Path(chat["directory"])
    stream = io.BytesIO()
    Paper(stream, chat).write(folder, rows)
    (folder / "chat.pdf").write_bytes(stream.getbuffer())


if __name__ == "__main__":
    for record in sys.stdin.buffer:
        render(*json.loads(record))
        print("OK", flush=True)
