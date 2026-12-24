"""Offline Archive v29 presentation. No network, database or credential access.

Render each conversation and its lightweight preview from the same event stream.
Only generated relative paths are used for links. Never insert raw message HTML.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path, PurePosixPath
from urllib.parse import quote

LOCAL = timezone(timedelta(hours=3))
MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
ICONS = {
    "search": "M17 17l5 5 M19 11a8 8 0 1 1-16 0 8 8 0 1 1 16 0",
    "back": "M20 12H4m7-7-7 7 7 7",
    "down": "M12 4v16m-7-7 7 7 7-7",
    "up": "M12 20V4m-7 7 7-7 7 7",
    "date": "M4 5h16v16H4zM4 10h16M8 3v4m8-4v4",
    "trash": "M4 6h16M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7m4-7v7",
    "edit": "M4 20l1-5L17 3l4 4L9 19zM14 6l4 4",
    "media": "M3 4h18v16H3zM3 17l5-5 4 4 4-6 5 7M9 9a1 1 0 1 1-2 0 1 1 0 1 1 2 0",
    "theme": "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 3v18M15 5v14M18 7v10",
    "paper": "M6 3h8l5 5v13H6zM14 3v6h5M9 13h7M9 17h5",
    "logo": "M2 10L22 3l-6 18-5-7-9-4zM11 14L22 3",
    "all": "M4 4h16v13H9l-5 4zM8 9h8m-8 4h5",
    "file": "M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5",
}


def icon(key):
    return f'<svg aria-hidden="true" viewBox="0 0 24 24"><path d="{ICONS[key]}"/></svg>'


def url(path):
    if (
        not path
        or path.startswith("/")
        or "\\" in path
        or ".." in PurePosixPath(path).parts
        or ":" in path.split("/", 1)[0]
    ):
        raise ValueError("Expected a relative archive path")
    return quote(path, safe="/")


def avatar(name):
    words = name.lstrip("@").split()
    initial = "".join(w[0] for w in words[:2]).upper() or "?"
    return f'<span class="avatar c{sum(map(ord, name)) % 6}">{escape(initial)}</span>'


def stamp(t):
    return datetime.fromtimestamp(t, LOCAL)


@dataclass(frozen=True)
class Attachment:
    kind: str
    path: str
    name: str
    size: int | None = None

    def html(self, preview):
        href = url(self.path)
        ext = PurePosixPath(self.path).suffix.lower()
        name = escape(self.name)
        size = (
            ""
            if self.size is None
            else f" · {self.size / 1024:.1f} КБ"
            if self.size < 1048576
            else f" · {self.size / 1048576:.1f} МБ"
        )
        link = f'<a download class="file" href="{href}">{icon("file") if not preview else ""}{name}{size}</a>'
        if preview:
            return "<p>" + link + "</p>"
        if self.kind in ("photo", "sticker") and ext in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
            return f'<a href="{href}" target="_blank" rel="noopener"><img loading="lazy" src="{href}" alt="{name}"></a>'
        if self.kind in ("video", "video_note", "animation") and ext in (
            ".mp4",
            ".mov",
            ".webm",
            ".m4v",
        ):
            return (
                f'<video class="{self.kind}" controls playsinline preload="none" src="{href}"></video>'
                + link
            )
        if self.kind in ("voice", "audio") and ext in (
            ".ogg",
            ".oga",
            ".opus",
            ".mp3",
            ".wav",
            ".m4a",
            ".aac",
        ):
            return f'<audio controls preload="none" src="{href}"></audio>' + link
        return link


@dataclass(frozen=True)
class Message:
    time: int
    outgoing: bool
    text: str
    # Ordered revisions after the original, each with its own timestamp.
    edits: tuple[tuple[int, str], ...] = ()
    deleted: int | None = None  # 0: deletion observed, time unknown
    media: tuple[Attachment, ...] = ()
    missing_media: bool = False

    @property
    def latest(self):
        return self.edits[-1][1] if self.edits else self.text

    def bubble(self, preview=False):
        dt = stamp(self.time)
        side = "out" if self.outgoing else "in"
        flags = " ".join(key for key in ("deleted", "edits", "media") if getattr(self, key))
        if self.deleted == 0:
            flags += " deleted"
        if self.missing_media and not self.media:
            flags += " media"
        if preview:
            align = "right" if self.outgoing else "left"
            bg = (
                "#ffe7e9" if self.deleted is not None else "#dcecff" if self.outgoing else "#f0f3f7"
            )
            result = f'<div align="{align}" style="margin:9px 0;break-inside:avoid"><div style="display:inline-block;max-width:85%;text-align:left;background:{bg};color:#192536;border-radius:14px;padding:10px 14px;overflow-wrap:anywhere"><b>{"Вы" if self.outgoing else "Собеседник"}</b><br>'
        else:
            result = (
                f'<article class="{side} {flags}" data-day="{dt:%Y-%m-%d}"><div class="bubble">'
            )
        if self.deleted is not None:
            when = f" · {stamp(self.deleted):%d.%m %H:%M}" if self.deleted else ""
            result += f'<div class="removed">{icon("trash") if not preview else ""}<b>Удалено{when}</b></div>'
        result += "".join(m.html(preview) for m in self.media)
        if self.missing_media:
            result += "<div><small>Вложение недоступно</small></div>"
        if self.edits:
            history = [(self.time, self.text), *self.edits[:-1]]
            old = "".join(
                f'<div><small>{stamp(t):%d.%m %H:%M}</small> <s class="content">{escape(value)}</s></div>'
                for t, value in history
            )
            if preview:
                result += "<div>Было: " + old + "</div>"
            elif len(history) == 1:
                result += '<div class="old"><b>Было</b>' + old + "</div>"
            else:
                result += f'<details class="old"><summary>История правок · {len(history)}</summary>{old}</details>'
            result += '<b class="now">Стало</b> '
        result += (
            '<span class="content" style="white-space:pre-wrap">' + escape(self.latest) + "</span>"
        )
        edited = f" · изм. {stamp(self.edits[-1][0]):%H:%M}" if self.edits else ""
        result += f' <small class="time">{dt:%H:%M}{edited}</small>'
        return result + ("</div></div>" if preview else "</div></article>")


@dataclass(frozen=True)
class Chat:
    name: str
    directory: str
    latest: int
    snippet: str
    count: int
    identity: str = ""


CSS = """
:root{color-scheme:dark;--bg:#0d131f;--panel:#161f30;--border:#293448;--muted:#a1aec3;--text:#f3f6ff;--in:#202c40;--out:#354d87;--blue:#94bcff;--selected:#293e66;--red:#ffadaf;--danger:#462834;--field:#222e43;--shine:#1a2944}

:root[data-theme=light]{color-scheme:light;--bg:#edf2fb;--panel:#fff;--border:#dce4f1;--muted:#52647c;--text:#152239;--in:white;--out:#d7e8ff;--blue:#2156af;--selected:#dbeaff;--red:#a2253b;--danger:#ffe7ea;--field:#f0f4fa;--shine:#dae8fc}

*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.42 -apple-system,BlinkMacSystemFont,"Segoe UI",Arial,sans-serif}
input,button{font:inherit;color:inherit;background:none;border:0;min-width:0}
input{width:100%;outline:none}
button,a,summary{cursor:pointer}
a{color:var(--blue);text-decoration:none}
button:hover,.action:hover,.item:hover{background:var(--field)}
button:focus-visible,a:focus-visible,label:focus-within{outline:2px solid var(--blue)}
[hidden]{display:none!important}
svg{width:20px;height:20px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round;flex:none;vertical-align:middle}
h1,h2,p{margin:0}
h1{font-size:18px;letter-spacing:-.4px}
small,.sub{color:var(--muted);font-size:12px}
b{font-weight:600}
header{background:var(--panel);padding:16px 22px;border-bottom:1px solid var(--border);position:sticky;top:0;z-index:5}
.row,.action,.item,.search,.tools,.logo,.avatar,.file,.removed{display:flex;align-items:center;gap:10px}
.action,.avatar,.logo{border-radius:50%;width:38px;height:38px;flex:none;justify-content:center}
.action{color:var(--muted);position:relative}
.action input{position:absolute;inset:0;opacity:0;cursor:pointer;height:100%}
.action input::-webkit-calendar-picker-indicator{width:100%;height:100%;cursor:pointer}
.action.on{color:var(--blue);background:var(--selected)}
.grow{flex:1;min-width:0}
.cut{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.avatar{color:white;font-size:15px;font-weight:600}
.c0{background:#567ad1}
.c1{background:#ad608a}
.c2{background:#267e85}
.c3{background:#8962be}
.c4{background:#af6946}
.c5{background:#457b67}
.logo{background:linear-gradient(135deg,#79b0ff,#4b61db);color:white;border-radius:13px}
.logo svg{width:23px;height:23px}
.search{background:var(--field);border-radius:13px;padding:0 13px;height:41px;color:var(--muted);min-width:0}
.search input{color:var(--text);font-size:16px}
.search input::placeholder{color:var(--muted)}
.tools{margin-top:15px}
.tools .search{flex:1}
.chips{display:flex;gap:6px;flex-wrap:wrap}
.chips button{color:var(--muted);font-size:13px;border-radius:18px;padding:8px 12px;white-space:nowrap}
.chips button[aria-pressed=true]{background:var(--selected);color:var(--blue)}
.chips svg{width:15px;height:15px;margin-right:5px}
.directory{display:grid;grid-template-columns:340px 1fr;height:100vh;height:100dvh}
.directory aside{background:var(--panel);border-right:1px solid var(--border);overflow:auto}
.directory header .search{margin-top:19px}
.directory h2{font-size:13px;color:var(--muted);margin:19px 12px 9px}
.directory nav{padding:0 10px 10px}
.item{gap:12px;padding:13px 10px;color:inherit;border-radius:15px;margin:3px 0}
.item.active{background:var(--selected)}
.item .avatar{width:45px;height:45px}
.item p{color:var(--muted);font-size:14px;margin-top:3px}
iframe{border:none;width:100%;height:100%}
.back{margin-left:-9px}
html.framed .back{display:none}
.chat{background:radial-gradient(ellipse at 95% 20%,var(--shine),transparent 62%),var(--bg);background-attachment:fixed;min-height:100vh}
.chat header>div{max-width:1000px;margin:auto}
.thread{max-width:920px;margin:auto;padding:1px 62px 105px}
.day{margin:22px auto 15px;text-align:center}
.day span{font-size:12px;font-weight:600;background:var(--panel);border:1px solid var(--border);border-radius:18px;color:var(--muted);padding:5px 13px}
article{display:flex;margin:6px 0;scroll-margin-top:200px}
.out{justify-content:flex-end}
.bubble{background:var(--in);padding:10px 14px 8px;max-width:76%;font-size:16px;overflow-wrap:anywhere;border-radius:18px 18px 18px 5px;box-shadow:0 2px 4px #0509140c}
.out .bubble{background:var(--out);border-radius:18px 18px 5px 18px}
.media .bubble{width:min(353px,87%)}
.time{float:right;font-size:11px;margin:7px 0 0 15px;color:inherit;opacity:.75}
.old{color:var(--muted);border-left:3px solid currentColor;padding-left:10px;margin:4px 0 8px;font-size:14px}
.old small{color:inherit}
.old b,.now,summary,.removed{font-size:13px}
.now{color:var(--blue);display:block}
.out .old,.out .now{color:inherit}
.deleted .bubble{background:var(--danger)}
.removed{gap:5px;color:var(--red);margin-bottom:5px}
.removed svg{width:16px;height:16px}
.bubble img,.bubble video,.bubble audio{display:block;width:100%;max-width:325px;max-height:390px;object-fit:contain;border-radius:12px;margin:3px 0 6px}
.bubble .video_note{border-radius:50%;aspect-ratio:1}
.file{font-size:14px;gap:6px;color:inherit;text-decoration:underline;margin:5px 0}
.jump{position:fixed;right:15px;bottom:18px;display:grid;gap:8px}
.jump button{background:var(--panel);border:1px solid var(--border);box-shadow:0 3px 10px #0002}
mark{background:#ffdb79;color:#201905;border-radius:3px}
.empty{padding:35px;text-align:center;color:var(--muted)}

@media(max-width:1060px){.tools{display:grid}
.chips{margin-top:7px}
}

@media(max-width:760px){.directory{display:block}
.directory aside{height:100%}
iframe{display:none}
.item.active{background:transparent}
header{padding:12px}
.row{gap:6px}
.chat .action{width:33px}
.thread{padding:1px 12px 100px}
.bubble{max-width:87%}
.tools{margin-top:11px}
.chips{gap:2px;justify-content:space-between}
.chips button{font-size:12px;padding:7px 8px}
.chips svg{display:none}
h1{font-size:16px}
.jump{right:5px;bottom:10px}
.search{height:38px}
.chat .avatar{width:34px;height:34px}
.time{font-size:11px}
}

@media print{header,.jump{display:none}
article{break-inside:avoid}
*{color:black!important;background:white!important;box-shadow:none!important}
.bubble{border:1px solid #ccc}
}

"""

SCRIPT = r"""
const root = document.documentElement,
  $ = (id) => document.getElementById(id),
  search = $("search");
if (window.name === "toplyte-chat") root.classList.add("framed");
const media = matchMedia("(prefers-color-scheme:light)"),
  options = ["dark", "light", "auto"];
let mode = "dark";
try {
  mode = localStorage.getItem("toplyte-theme") || mode;
} catch {}
function theme(value) {
  mode = options.includes(value) ? value : "dark";
  root.dataset.theme = mode === "auto" ? (media.matches ? "light" : "dark") : mode;
  const title = "Тема: " + { dark: "тёмная", light: "светлая", auto: "системная" }[mode];
  $("theme").title = title;
  $("theme").setAttribute("aria-label", title);
  try {
    localStorage.setItem("toplyte-theme", mode);
  } catch {}
}
theme(mode);
media.addEventListener("change", () => theme(mode));
$("theme").onclick = () => {
  theme(options[(options.indexOf(mode) + 1) % 3]);
  if ($("reader")) $("reader").contentWindow.postMessage({ mode }, "*");
  if (window !== top) parent.postMessage({ mode }, "*");
};
window.addEventListener("message", (e) => {
  if (e.source === parent || e.source === $("reader")?.contentWindow) theme(e.data?.mode);
});
if ($("reader")) {
  const frame = $("reader"),
    links = Array.from(document.querySelectorAll(".item"));
  function sync() {
    frame.contentWindow.postMessage({ mode }, "*");
  }
  frame.onload = sync;
  sync();
  links.forEach(
    (a) =>
      (a.onclick = (e) => {
        if (!matchMedia("(min-width:761px)").matches || e.ctrlKey || e.metaKey) return;
        e.preventDefault();
        links.forEach((b) => b.classList.toggle("active", b === a));
        frame.src = a.href;
      }),
  );
  search.oninput = () => {
    let n = 0;
    const q = search.value.trim().toLowerCase();
    for (const a of links) {
      a.hidden = !a.textContent.toLowerCase().includes(q);
      if (!a.hidden) n++;
    }
    $("total").textContent = n;
    $("empty").hidden = n !== 0;
  };
} else {
  const rows = Array.from(document.querySelectorAll("article")),
    day = $("day");
  let filter = "all",
    timer;
  const buttons = document.querySelectorAll("[data-filter]");
  function apply() {
    const q = search.value.trim(),
      days = new Set();
    let count = 0;
    const pattern = q ? new RegExp(q.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "giu") : null;
    for (const r of rows) {
      let show =
        (filter === "all" || r.classList.contains(filter)) &&
        (!day.value || day.value === r.dataset.day);
      let hit = false;
      for (const el of r.querySelectorAll(".content,.file")) {
        if (el.classList.contains("file")) {
          if (q && el.textContent.toLowerCase().includes(q.toLowerCase())) hit = true;
          continue;
        }
        const text = el.textContent;
        if (el.firstElementChild) el.textContent = text;
        if (!pattern || !show) continue;
        let i = 0;
        const part = document.createDocumentFragment();
        for (const m of text.matchAll(pattern)) {
          hit = true;
          const mark = document.createElement("mark");
          mark.textContent = m[0];
          part.append(text.slice(i, m.index), mark);
          i = m.index + m[0].length;
        }
        if (i) {
          part.append(text.slice(i));
          el.replaceChildren(part);
          const old = el.closest("details");
          if (old) old.open = true;
        }
      }
      show = show && (!q || hit);
      r.hidden = !show;
      if (show) {
        count++;
        days.add(r.dataset.day);
      }
    }
    document.querySelectorAll(".day").forEach((el) => (el.hidden = !days.has(el.dataset.day)));
    buttons.forEach((b) => b.setAttribute("aria-pressed", b.dataset.filter === filter));
    $("counter").textContent = "Найдено: " + count + " / " + rows.length + " · МСК";
    $("empty").hidden = count !== 0;
    $("clear").hidden = !day.value;
    $("calendar").classList.toggle("on", !!day.value);
    if (day.value) $("clear").textContent = day.value.split("-").reverse().join(".") + " ×";
    window.scrollTo(0, 0);
  }
  search.oninput = () => {
    clearTimeout(timer);
    timer = setTimeout(apply, 130);
  };
  day.onchange = apply;
  $("clear").onclick = () => {
    day.value = "";
    apply();
  };
  buttons.forEach(
    (b) =>
      (b.onclick = () => {
        filter = b.dataset.filter;
        apply();
      }),
  );
  const jumps = document.querySelector(".jump");
  function position() {
    jumps.hidden = document.body.scrollHeight <= innerHeight;
    $("up").hidden = scrollY < 40;
    $("down").hidden = scrollY + innerHeight >= document.body.scrollHeight - 10;
  }
  new ResizeObserver(position).observe(document.body);
  window.addEventListener("scroll", position);
  window.addEventListener("resize", position);
  position();
  $("up").onclick = () => window.scrollTo(0, 0);
  $("down").onclick = () => window.scrollTo(0, document.body.scrollHeight);
  $("reset").onclick = () => {
    filter = "all";
    search.value = "";
    day.value = "";
    apply();
  };
}
"""


def head(title, preview):
    policy = "default-src 'none'; img-src 'self' file:; media-src 'self' file:; frame-src 'self' file:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
    if not preview:
        policy += "; script-src 'unsafe-inline'"
    return (
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<meta http-equiv="Content-Security-Policy" content="{policy}"><title>{escape(title)} · Toplyte</title>'
        + ("" if preview else f"<style>{CSS}</style>")
        + "</head>"
    )


def action(key, label):
    return f'<button class="action" id="{key}" title="{label}" aria-label="{label}">{icon(key)}</button>'


def search(label):
    return f'<label class="search">{icon("search")}<input id="search" type="search" placeholder="{label}" aria-label="{label}"></label>'


def simple():
    return '<body style="font:16px/1.45 Arial,sans-serif;background:#fff;color:#192536;max-width:760px;margin:auto;padding:14px">'


def finish():
    return "<script>" + SCRIPT + "</script></body></html>"


def directory(chats, preview=False):
    chats = sorted(chats, key=lambda c: c.latest, reverse=True)
    result = [head("Архив чатов", preview)]
    if preview:
        result.append(simple() + "<h1>Toplyte · Все чаты</h1>")
    else:
        result.append(f"""<body class="directory"><aside><header><div class="row"><span class="logo">{icon("logo")}</span><div class="grow"><h1>Toplyte</h1><div class="sub">Архив переписок</div></div>
<a class="action" href="preview.html" title="Простой вид" aria-label="Простой вид">{icon("paper")}</a>{action("theme", "Тема")}</div>
{search("Найти чат")}</header><nav><h2>Все чаты · <span id="total">{len(chats)}</span></h2>""")
    for i, c in enumerate(chats):
        path = url(c.directory) + "/"
        name = escape(c.name)
        dt = stamp(c.latest)
        desc = escape(c.snippet[:84])
        identity = escape(c.identity)
        if preview:
            result.append(
                f'<p><a href="{path}preview.html"><b>{name}</b></a> · {dt:%d.%m.%Y %H:%M}<br>{identity} · Сообщений: {c.count}<br>{desc}</p><hr>'
            )
        else:
            result.append(
                f'''<a class="item {"active" if i == 0 else ""}" href="{path}chat.html">{avatar(c.name)}<div class="grow"><div class="row"><b class="cut grow">{name}</b><small>{dt:%d.%m %H:%M}</small></div><p class="cut">{desc}</p><small>Сообщений: {c.count}</small><div class="cut sub">{identity}</div></div></a>'''
            )
    if preview:
        return "".join(result) + "</body></html>"
    first = url(chats[0].directory) + "/chat.html" if chats else "about:blank"
    result.append(
        f'<div id="empty" class="empty" {"hidden" if chats else ""}>Нет диалогов</div></nav></aside><iframe name="toplyte-chat" id="reader" title="Переписка" src="{first}"></iframe>'
    )
    return "".join(result) + finish()


def conversation(chat, messages, preview=False):
    """Yield a browser page or a script-free Drive/print page, without buffering all rows."""
    name = escape(chat.name)
    back = "../" * len(PurePosixPath(chat.directory).parts)
    yield head(chat.name, preview)
    if preview:
        yield (
            simple()
            + f'<a href="{back}preview.html">← Все чаты</a><h2>{name}</h2><p>Время МСК · Сообщений: {chat.count}<br>{escape(chat.identity)}</p>'
        )
    else:
        chips = "".join(
            f'<button data-filter="{key}" aria-pressed="{str(key == "all").lower()}">{icon(symbol)}{label}</button>'
            for key, symbol, label in [
                ("all", "all", "Все"),
                ("deleted", "trash", "Удалённые"),
                ("edits", "edit", "Изменённые"),
                ("media", "media", "Медиа"),
            ]
        )
        yield f'''<body class="chat"><header><div><div class="row"><a class="action back" href="{back}index.html" aria-label="Все чаты">{icon("back")}</a>{avatar(chat.name)}<div class="grow"><h1 class="cut" title="{escape(chat.identity)}">{name}</h1><div class="sub cut" id="counter" aria-live="polite">Сообщений: {chat.count} · МСК</div></div>
<label id="calendar" title="Выбрать дату" class="action">{icon("date")}<input type="date" id="day" aria-label="Дата"></label>
<a href="preview.html" target="_blank" rel="noopener" class="action" title="Простой вид" aria-label="Простой вид">{icon("paper")}</a>{action("theme", "Тема")}</div>
<div class="tools">{search("Поиск по сообщениям")}<div class="chips">{chips}</div></div><button id="clear" hidden></button></div></header><main class="thread">'''
    day = None
    for message in messages:
        dt = stamp(message.time)
        if dt.date() != day:
            day = dt.date()
            yield f'<div class="day" data-day="{day}" align="center"><span>{dt.day} {MONTHS[dt.month - 1]} {dt.year}</span></div>'
        yield message.bubble(preview)
    if preview:
        yield "</body></html>"
    else:
        yield (
            f'<div id="empty" class="empty" hidden>Нет сообщений · <button id="reset">Сбросить фильтры</button></div></main><div class="jump">{action("up", "К началу")}{action("down", "В конец")}</div>'
            + finish()
        )


class ArchiveView:
    """Adapter for the decoded, chat-ordered v29 cursor. Buffer one chat only."""

    def __init__(self):
        self.chats = []
        self.path = None
        self.messages = {}

    def begin(self, path, name, owner, peer):
        self.close_chat()
        self.path = path
        self.name = str(name or peer)
        self.peer = peer
        self.identity = f"User {int(owner)} · peer {int(peer)}"
        self.latest = 0
        self.last_id = None

    def add(self, key, mo, eo):
        # A delete has no Telegram ts; received is when the bot observed it.
        ts = int(eo.get("ts") or eo.get("received") or 0)
        activity = ts or int(mo.get("t") or 0)
        if activity >= self.latest:
            self.latest = activity
            self.last_id = key
        if key not in self.messages:
            self.messages[key] = (int(mo.get("t") or ts), mo.get("author") != self.peer, [])
        media = eo.get("media") or {}
        item = None
        if media.get("file"):
            ref = media["file"]
            url(ref)
            if PurePosixPath(ref).parent != PurePosixPath("Media"):
                raise ValueError("Expected a chat media file")
            file = self.path / ref
            item = Attachment(media["kind"], ref, file.name, file.stat().st_size)
        self.messages[key][2].append(
            (
                eo.get("k"),
                ts if eo.get("k") == "del" else activity,
                int(eo.get("id") or 0),
                str(eo.get("body") or ""),
                item,
                bool(media and not item),
            )
        )

    @staticmethod
    def message(t, outgoing, events):
        versions = []
        files = {}
        missing = False
        deleted = None
        for kind, ts, _, text, item, unavailable in sorted(
            events, key=lambda e: (e[0] != "new", e[1], e[2])
        ):
            if kind == "del":
                deleted = ts
            else:
                versions.append((ts, text))
            if item:
                files[item.path] = item
            missing |= unavailable
        if all(e[0] != "new" for e in events):
            versions.insert(0, (t, "Исходное сообщение недоступно"))
        return Message(
            t,
            outgoing,
            versions[0][1],
            tuple(versions[1:]),
            deleted,
            tuple(files.values()),
            missing,
        )

    def close_chat(self):
        if self.path is None:
            return
        rows = []
        snippet = ""
        for key, values in self.messages.items():
            row = self.message(*values)
            rows.append(row)
            if key == self.last_id:
                snippet = (
                    "Сообщение удалено" if row.deleted is not None else row.latest or "Вложение"
                )
        chat = Chat(self.name, str(self.path), self.latest, snippet[:84], len(rows), self.identity)
        self.chats.append(chat)
        self.messages.clear()
        rows.sort(key=lambda m: m.time)
        for preview, name in ((False, "chat.html"), (True, "preview.html")):
            with (self.path / name).open("w", encoding="utf8") as stream:
                stream.writelines(conversation(chat, rows, preview))
        self.path = None

    def finish(self):
        self.close_chat()
        for preview, name in ((False, "index.html"), (True, "preview.html")):
            Path(name).write_text(directory(self.chats, preview), encoding="utf8")
