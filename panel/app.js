const $ = (s) => document.querySelector(s),
  main = $("main"),
  modal = $("#modal"),
  hist = $("#history");
const esc = (s) =>
  String(s ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
  );
const icon = (id, cls = "") =>
  `<svg class="i ${cls}" aria-hidden="true"><use href="/icons.svg#${id}"/></svg>`;
const btn = (id, title, action = id, cls = "") =>
  `<button data-action="${action}" class="icon ${cls}" title="${title}" aria-label="${title}">${icon(id)}</button>`;
const avatar = (a, size = 48) => {
  const style = `class="avatar" style="--s:${size}px"`;
  return `<span ${style}>${esc(
    a.name
      .replace(/^@/, "")
      .split(" ")
      .slice(0, 2)
      .map((s) => s[0])
      .join("")
      .toUpperCase(),
  )}</span>`;
};
const time = (t) =>
    new Date(t * 1000).toLocaleTimeString("ru", {
      timeZone: "Europe/Moscow",
      hour: "2-digit",
      minute: "2-digit",
    }),
  day = (t) => new Date((t + 10800) * 1000).toISOString().slice(0, 10);
const today = () => day(Date.now() / 1000),
  label = (t) =>
    day(t) === today()
      ? "Сегодня"
      : day(t) === day(Date.now() / 1000 - 86400)
        ? "Вчера"
        : new Date(t * 1000).toLocaleDateString("ru", {
            day: "numeric",
            month: "long",
            year: "numeric",
            timeZone: "Europe/Moscow",
          }),
  stamp = (t) =>
    t
      ? new Date(t * 1000).toLocaleDateString("ru", {
          timeZone: "Europe/Moscow",
          day: "2-digit",
          month: "2-digit",
          year: "numeric",
        })
      : "—",
  until = (t) =>
    t
      ? new Date(t * 1000).toLocaleString("ru", {
          timeZone: "Europe/Moscow",
          day: "2-digit",
          month: "2-digit",
          year: "numeric",
          hour: "2-digit",
          minute: "2-digit",
        })
      : "—",
  human = (s) => {
    if (s == null) return "—";
    const total = Math.max(0, Math.round(s)),
      hours = Math.floor(total / 3600),
      days = Math.floor(hours / 24);
    if (days) return `${days} д ${hours % 24} ч`;
    if (hours) return `${hours} ч ${Math.floor((total % 3600) / 60)} мин`;
    if (total >= 60) return `${Math.floor(total / 60)} мин`;
    return `${total} с`;
  };
const kinds = {
    photo: "Фото",
    video: "Видео",
    video_note: "Видеосообщение",
    voice: "Голосовое сообщение",
    sticker: "Стикер",
  },
  ico = {
    photo: "image",
    video: "video",
    voice: "mic",
    video_note: "video",
    sticker: "image",
  };
const filters = {
  all: "Все сообщения",
  photo: "Фото",
  video: "Видео",
  video_note: "Кружки",
  voice: "Голосовые",
  edited: "Изменённые",
  deleted: "Удалённые",
};
const weekNames = ["Вс", "Пн", "Вт", "Ср", "Чт", "Пт", "Сб"];
const launch = new URLSearchParams(location.hash.slice(1));
let accounts = [],
  account,
  chats = [],
  chatsTotal = 0,
  chatsMore = false,
  chatsLimit = 60,
  chat,
  items = [],
  more = false,
  newer = [],
  tab = "all",
  filter = "all",
  q = "",
  date = "",
  stars = [],
  seq = 0,
  req = 0,
  toastTimer,
  loading = false,
  highlight = 0,
  hits = [],
  hitAfter = null,
  hitMore = false,
  hitSeq = 0,
  statsDays = 30,
  statsSeq = 0,
  currentStatsPeer = 0,
  current = null,
  dash = null,
  dashNow = "1",
  restoring = false,
  token = launch.get("tgWebAppData");
if (location.hash) history.replaceState(null, "", location.pathname);
const urls = new Map(),
  missing = new Set(),
  pending = new Set();
let photosRunning = 0;
function notify(s) {
  $("#notice").hidden = false;
  $("#notice").textContent = s;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => ($("#notice").hidden = true), 3600);
}
function writeHash() {
  if (restoring) return;
  const hash = directory.hidden && account ? `#u=${account.u}${chat ? `&p=${chat.p}` : ""}` : "";
  const url = location.pathname + hash;
  if (location.pathname + location.hash !== url) history.replaceState(null, "", url);
}
function lock() {
  seq++;
  req++;
  hitSeq++;
  statsSeq++;
  account = null;
  chat = null;
  items = [];
  chats = [];
  accounts = [];
  token = null;
  clearMedia();
  clearFaces();
  modal.close();
  main.innerHTML =
    '<div class="empty">Откройте панель заново через команду /panel в Telegram.</div>';
  clearInterval(timer);
}
async function api(op, args = {}) {
  const body = { op, u: account?.u, p: chat?.p, ...args };
  const r = await fetch("/api", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...body, token }),
    cache: "no-store",
  });
  if (r.status === 403) {
    lock();
    throw Error("Нет доступа");
  }
  if (r.status === 429) throw Error("Слишком много запросов. Подождите минуту.");
  if (!r.ok) throw Error("Не удалось загрузить данные. Попробуйте ещё раз.");
  return op === "media" || op === "avatar" || op === "export" ? r.blob() : r.json();
}
const showError = (e) => notify(e.message);
function clearMedia() {
  for (const v of urls.values()) URL.revokeObjectURL(v);
  urls.clear();
  missing.clear();
  pending.clear();
}
function save(blob, name) {
  const url = URL.createObjectURL(blob),
    a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 15000);
}
function remember(id, url) {
  if (!urls.has(id) && urls.size >= 8) {
    const oldest = urls.keys().next().value;
    if (urls.get(oldest)) URL.revokeObjectURL(urls.get(oldest));
    urls.delete(oldest);
  }
  urls.set(id, url);
  missing.delete(id);
  pending.delete(id);
}
const star = (c) => stars.includes(c.p),
  title = (c) => c.name.split(" @")[0],
  handle = (c) => (c.name.includes(" @") ? "@" + c.name.split(" @").pop() : "ID " + c.p);
function list() {
  const query = $("#query").value.trim().toLowerCase();
  const matches = chats.filter(
    (c) => (tab === "all" || star(c)) && (c.name + " " + c.p).toLowerCase().includes(query),
  );
  $("#count").textContent = matches.length;
  $("#chats").innerHTML =
    matches
      .map(
        (c) =>
          `<button class="row chat ${c.p === chat?.p ? "selected" : ""}" data-p="${c.p}">${avatar(c)}<span class="desc"><time>${day(c.t) === today() ? time(c.t) : label(c.t)}</time><strong>${esc(title(c))}${star(c) ? icon("star", "fav") : ""}</strong><small>${c.out ? '<span class="purple">Вы: </span>' : ""}${c.kind ? icon(ico[c.kind]) : ""}${esc(c.text || kinds[c.kind] || "Нет текста")}</small></span></button>`,
      )
      .join("") ||
    '<div class="empty">' +
      (tab === "star" && !query
        ? "Нажмите ☆ в диалоге, чтобы добавить его в избранное."
        : "Диалогов не найдено") +
      "</div>";
  const rest = Math.max(0, chatsTotal - chats.length);
  const moreChats = $("#moreChats");
  moreChats.hidden = !rest && !chatsMore;
  moreChats.disabled = chats.length >= 500;
  moreChats.textContent = rest ? `Показать ещё · ${rest}` : "Показать ещё диалоги";
}
function top() {
  if (!chat) return;
  const opened =
    getComputedStyle($("#details")).display !== "none" && !main.classList.contains("closed");
  $("#top").innerHTML =
    btn("arrow-left", "К списку", "back", "back") +
    avatar(chat, 44) +
    `<button class="desc" data-action="info"><strong>${esc(title(chat))}</strong><small>${esc(handle(chat))}</small></button><div class="actions">${btn("search", "Поиск в переписке", "search")}${btn("calendar-days", "Выбрать дату", "calendar")}${btn("bar-chart", "Статистика", "stats")}${btn("star", star(chat) ? "Убрать из избранного" : "В избранное", "star", star(chat) ? "marked" : "")}${btn("panel-right", "Информация о диалоге", "info", opened ? "on" : "")}</div>`;
}
function match(m, k) {
  if (k === "edited" || k === "deleted") return !!m[k];
  if (k === "media") return !!m.kind;
  if (k === "text") return !m.kind;
  return k === "all" || m.kind === k || (k === "video" && m.kind === "video_note");
}
const src = (m) => urls.get(m.id);
const mediaItems = () => items.filter((m) => m.kind && !m.locked);
function details() {
  if (!chat) return;
  const photos = items.filter((m) => m.kind === "photo" && !m.locked);
  const media = items.filter((m) => m.kind).length;
  const rows = [
    ["photo", "image"],
    ["video", "video"],
    ["video_note", "video"],
    ["voice", "mic"],
    ["edited", "pencil"],
    ["deleted", "trash-2"],
  ];
  $("#details").innerHTML =
    `<header>Информация ${btn("x", "Закрыть", "close")}</header><div class="profile">${avatar(chat, 92)}<h2>${esc(title(chat))}</h2><span>${esc(handle(chat))}</span></div><div class="metrics"><div><b>${chat.n.toLocaleString("ru")}</b>Сообщений</div><div><b>${media}${more ? "+" : ""}</b>Медиа</div></div><div class="block">${rows
      .map(
        ([k, id]) =>
          `<button class="line ${filter === k ? "on" : ""}" data-filter="${k}">${icon(id)}${filters[k]}<span class="spacer"></span><b>${items.filter((m) => match(m, k)).length}${more ? "+" : ""}</b>${icon("chevron-right")}</button>`,
      )
      .join(
        "",
      )}</div><div class="block"><div class="row" style="padding:0"><h3>Последние фото</h3><span class="spacer"></span><button class="link" data-filter="photo">Все</button></div><div class="gallery">${photos
      .slice(0, 6)
      .map(
        (m) =>
          `<button title="Открыть фото" data-id="${m.id}" data-photo="${m.id}">${src(m) ? `<img alt="Фото" src="${src(m)}">` : `<span class="tile">${icon("image")}</span>`}</button>`,
      )
      .join(
        "",
      )}</div>${!photos.length ? '<p class="muted">Нет фото в загруженных сообщениях</p>' : ""}${more ? '<p class="muted">+ указано по загруженной части</p>' : ""}</div><div class="block"><button class="line" data-action="stats">${icon("bar-chart")}Статистика диалога<span class="spacer"></span>${icon("chevron-right")}</button><button class="line" data-action="exportChat">${icon("download")}Скачать диалог<span class="spacer"></span>${icon("chevron-right")}</button></div>`;
}
function markText(text) {
  const needle = q.trim().toLowerCase();
  if (!needle) return esc(text);
  const lower = text.toLowerCase();
  let out = "",
    at = 0,
    i;
  while ((i = lower.indexOf(needle, at)) !== -1) {
    out += esc(text.slice(at, i)) + "<mark>" + esc(text.slice(i, i + needle.length)) + "</mark>";
    at = i + needle.length;
  }
  return out + esc(text.slice(at));
}
function renderMessage(m) {
  const content = markText(m.text);
  let media = "";
  const photo = m.kind === "photo" && !m.locked;
  if (m.kind) {
    if (m.locked) media = `${icon("lock-keyhole")} Защищённое вложение `;
    else if (photo) {
      const body = src(m)
        ? `<img alt="Открыть фото" src="${src(m)}">`
        : missing.has(m.id)
          ? `<span class="tile">${icon("image")}</span>Недоступно`
          : `<span class="tile">${icon("image")}</span>`;
      media = `<button data-id="${m.id}" data-photo="${m.id}">${body}</button>`;
    } else if (m.kind === "video_note")
      media = `<button class="note" data-id="${m.id}" title="Смотреть кружок"><span class="play">${icon("play")}</span></button>`;
    else if (m.kind === "voice")
      media = `<button class="audio" data-id="${m.id}"><span class="play">${icon("play")}</span><span><span class="bars">${Array.from({ length: 34 }, (_, i) => `<i style="height:${5 + Math.floor(21 * Math.abs(Math.cos(i * 8) * Math.sin(0.41 * i)))}px"></i>`).join("")}</span><small>Голосовое сообщение</small></span></button>`;
    else
      media = `<button data-id="${m.id}">${icon(ico[m.kind])} ${kinds[m.kind]} ${icon("arrow-up-right")}</button> `;
  }
  const expiry = m.expiry ? ` title="Хранится до ${until(m.expiry)}"` : "";
  return `<div class="bubble ${m.out ? "out" : ""} ${photo ? "photo" : ""} ${m.kind === "video_note" ? "note" : ""} ${m.id === highlight ? "flash" : ""}" data-mid="${m.id}"${expiry}>${m.deleted ? '<div class="tag">' + icon("trash-2") + "Удалено</div>" : ""}${media}<div class="${photo ? "caption" : ""}" style="${media && !photo && !content ? "float:right;margin-top:-15px" : ""}">${content}<span class="meta">${m.edited ? "изменено · " : ""}${time(m.t)}</span></div></div>`;
}
function matches(m) {
  return (
    match(m, filter) && (!date || date === day(m.t)) && m.text.toLowerCase().includes(q.toLowerCase())
  );
}
let scanTimer,
  scanVersion = 0;
function applyFilter() {
  render();
  clearTimeout(scanTimer);
  const version = ++scanVersion;
  // Search the encrypted history in bounded batches. The phrase stays on the server.
  async function scan() {
    for (let n = 0; n < 10 && more && version === scanVersion && !items.some(matches); n++) {
      if (loading) return;
      await load(true);
    }
  }
  scanTimer = setTimeout(() => scan().catch(showError), 350);
}
function render(keep = false) {
  const bottom = hist.scrollHeight - hist.scrollTop;
  let prev = "";
  const visible = items.filter(matches).reverse();
  hist.innerHTML = `<div id="stream">${more ? '<button class="more" data-action="more">Загрузить предыдущие сообщения</button>' : ""}${
    visible
      .map((m) => {
        const d = day(m.t),
          header =
            prev !== d ? `<div class="daybreak"><span class="date">${label(m.t)}</span></div>` : "";
        prev = d;
        return header + renderMessage(m);
      })
      .join("") ||
    '<div class="empty">Сообщений не найдено' + (more ? " в загруженной части" : "") + "</div>"
  }</div>`;
  hist.scrollTop = hist.scrollHeight - (keep ? bottom : 0);
  details();
  paintPhotos();
}
function near(id) {
  const el = hist.querySelector(`[data-photo="${id}"]`);
  if (!el) return false;
  const box = el.getBoundingClientRect();
  return box.bottom > -400 && box.top < innerHeight + 400;
}
// Load photo thumbnails two at a time, only for messages near the viewport.
function paintPhotos() {
  if (!token || document.hidden || photosRunning >= 2) return;
  const want = items.filter(
    (m) =>
      m.kind === "photo" &&
      !m.locked &&
      !urls.has(m.id) &&
      !missing.has(m.id) &&
      !pending.has(m.id) &&
      near(m.id),
  );
  for (const m of want.slice(0, 2 - photosRunning)) {
    pending.add(m.id);
    photosRunning++;
    api("media", { id: m.id })
      .then((blob) => {
        if (!token) return;
        remember(m.id, URL.createObjectURL(blob));
        for (const el of document.querySelectorAll(`[data-photo="${m.id}"]`))
          el.innerHTML = `<img alt="Фото" src="${urls.get(m.id)}">`;
      })
      .catch(() => {
        missing.add(m.id);
        for (const el of document.querySelectorAll(`[data-photo="${m.id}"]`))
          el.innerHTML = `<span class="tile">${icon("image")}</span>Недоступно`;
      })
      .finally(() => {
        pending.delete(m.id);
        photosRunning--;
        paintPhotos();
      });
  }
}
function focusHit() {
  const target = highlight && hist.querySelector(`[data-mid="${highlight}"]`);
  if (!target) return false;
  target.scrollIntoView({ block: "center" });
  highlight = 0;
  return true;
}
function controls(open) {
  $("#filters").hidden = !open;
  $("#filters").innerHTML = `<label class="search">${icon("search")}<input type="search" id="text" value="${esc(q)}" placeholder="Поиск в переписке"></label><input type="date" aria-label="Дата" value="${date}"><select aria-label="Тип">${Object.entries(
    filters,
  )
    .map(([k, v]) => `<option value="${k}" ${filter === k ? "selected" : ""}>${v}</option>`)
    .join("")}</select>${btn("x", "Сбросить", "reset")}`;
}
async function load(older = false, refresh = false) {
  const id = ++seq;
  loading = true;
  try {
    const data = await api("history", { before: older ? items.at(-1)?.id : null });
    if (id !== seq) return;
    if (refresh && items.length && !older) {
      const overlap = items.findIndex((m) => m.id === data.items.at(-1)?.id);
      if (overlap !== -1 && data.more) {
        data.items.push(...items.slice(overlap + 1));
        data.more = more;
      }
      if (JSON.stringify(data.items) === JSON.stringify(items)) {
        details();
        return;
      }
    }
    if (older) items = [...items, ...data.items];
    else items = [...newer.splice(0), ...data.items];
    more = data.more;
    render(older || (refresh && hist.scrollHeight - hist.scrollTop - hist.clientHeight > 80));
    focusHit();
  } finally {
    if (id === seq) loading = false;
  }
}
function freshBanner() {
  const el = $("#fresh");
  el.hidden = !newer.length;
  el.textContent = `Новых сообщений: ${newer.length} · Показать`;
}
async function checkNewer() {
  if (!chat || !items.length || loading || document.hidden || modal.open) return;
  const id = seq;
  const data = await api("history", { after: items[0].id });
  if (id !== seq || !chat) return;
  newer = data.items;
  freshBanner();
}
function showNewer() {
  items = [...newer.splice(0), ...items];
  freshBanner();
  render();
  hist.scrollTop = hist.scrollHeight;
}
async function openChat(c, enter = true) {
  seq++;
  scanVersion++;
  loading = false;
  chat = c;
  items = [];
  newer = [];
  more = false;
  filter = "all";
  date = q = "";
  clearMedia();
  freshBanner();
  controls(false);
  list();
  if (enter) main.classList.add("opened");
  writeHash();
  if (!chat) {
    main.classList.remove("opened", "inspect");
    $("#top").innerHTML = $("#details").innerHTML = "";
    hist.innerHTML = '<div class="empty">Нет активных диалогов</div>';
    return;
  }
  top();
  details();
  hist.innerHTML = '<div class="empty">Загрузка…</div>';
  await load();
}
function status() {
  $("#status").innerHTML = `<span class="dot"></span>Обновлено · ${time(Date.now() / 1000)} МСК`;
}
async function refresh(manual = false) {
  if (!account) return;
  const n = ++req;
  const data = await api("chats", { limit: chatsLimit });
  if (n !== req) return;
  chats = data.items;
  chatsTotal = data.total;
  chatsMore = data.more;
  const selected = chats.find((c) => c.p === chat?.p);
  if (!selected) await openChat(chats[0], false);
  else {
    chat = selected;
    list();
    top();
    if (manual) {
      newer = [];
      freshBanner();
      if (!loading) await load(false, true);
    } else await checkNewer();
  }
  status();
  if (manual) notify("Диалоги обновлены");
}
const storageKey = () => `toplyte:live:${account.u}`;
async function switchTo(a) {
  account = a;
  tab = "all";
  chatsLimit = 60;
  $("#query").value = "";
  chats = [];
  main.classList.remove("opened", "inspect");
  document
    .querySelectorAll("[data-tab]")
    .forEach((el) => el.classList.toggle("active", el.dataset.tab === tab));
  try {
    stars = JSON.parse(localStorage.getItem(storageKey()) || "[]");
  } catch {
    stars = [];
  }
  $("#account").innerHTML =
    userAvatar(a) +
    `<span class="desc"><small>Аккаунт</small><strong>${esc(a.name)}</strong></span>${icon("chevrons-up-down")}`;
  await openChat(null, false);
  await refresh();
}
function dialog(name, body, wide = false) {
  modal.classList.toggle("wide", wide);
  modal.innerHTML =
    `<header><h2>${esc(name)}</h2><div class="spacer"></div>${btn("x", "Закрыть", "dismiss")}</header>` +
    body;
  if (!modal.open) modal.showModal();
}
modal.onclose = () => {
  if (!modal.open) {
    modal.replaceChildren();
    current = null;
  }
};
modal.onclick = (e) => {
  if (e.target === modal) modal.close();
};
const directory = $("#directory");
const faces = new Map();
let group = "all",
  limit = 30,
  loadingFace = false,
  scrollPosition = 0;
function clearFaces() {
  for (const value of faces.values()) if (value) URL.revokeObjectURL(value);
  faces.clear();
}
// Two thumbnails at a time, only for visible rows. Never block opening a chat.
async function thumbnails() {
  if (loadingFace || directory.hidden || document.hidden || !token) return;
  const visible = [...directory.querySelectorAll("[data-face]")].filter((e) => {
    const box = e.getBoundingClientRect();
    return box.bottom > 0 && box.top < innerHeight && !faces.has(+e.dataset.face);
  });
  if (!visible.length) return;
  loadingFace = true;
  try {
    await Promise.all(
      visible.slice(0, 2).map(async (el) => {
        const u = +el.dataset.face;
        try {
          const blob = await api("avatar", { u });
          if (!token) return;
          const url = blob.size ? URL.createObjectURL(blob) : null;
          faces.set(u, url);
          const target = document.querySelector(`[data-face="${u}"]`);
          if (target && url) target.innerHTML = `<img alt="" class="avatar" src="${url}">`;
        } catch {
          faces.set(u, null);
        }
      }),
    );
  } finally {
    loadingFace = false;
    setTimeout(thumbnails, 350);
  }
}
function userAvatar(a) {
  const face = faces.get(a.u);
  return `<span data-face="${a.u}" class="portrait hue${a.u % 5}">${face ? `<img class="avatar" src="${face}" alt="">` : avatar(a, 44)}</span>`;
}
function userRow(a) {
  const recent = a.latest
    ? day(a.latest) === today()
      ? "Сегодня"
      : label(a.latest) === "Вчера"
        ? "Вчера"
        : stamp(a.latest)
    : "";
  return `<button class="person available" data-u="${a.u}">
 <span class="identity">${userAvatar(a)}<span class="desc"><strong>${esc(a.name.startsWith("@") ? a.name : "Без никнейма")}</strong><small>ID ${a.u}</small></span></span>
 <span class="registered">${stamp(a.joined)}</span>
 <span class="recent">${recent ? `${recent}<small>${time(a.latest)}</small>` : "—"}</span>
 <span class="number sent">${a.sent.toLocaleString("ru")}</span><span class="number dialogs">${a.chats.toLocaleString("ru")}</span>
 <span class="connection ${a.connected ? "connected" : ""}"><i></i>${a.connected ? "Подключён" : "Отключён"}</span>
 <span class="enter">Диалоги ${icon("chevron-right")}</span></button>`;
}
function drawUsers() {
  const text = $("#lookup").value.trim().toLowerCase();
  const order = $("#order").value;
  const groups = {
    all: ["Все", () => true],
    connected: ["Подключены", (a) => a.connected],
    offline: ["Отключены", (a) => !a.connected],
  };
  const result = accounts.filter(
    (a) => groups[group][1](a) && (a.name + " " + a.u).toLowerCase().includes(text),
  );
  result.sort((a, b) =>
    order === "name"
      ? a.name.localeCompare(b.name, "ru")
      : (b[order] || 0) - (a[order] || 0) || b.joined - a.joined || a.u - b.u,
  );
  $("#total").textContent = accounts.length;
  $("#groups").innerHTML = Object.entries(groups)
    .map(
      ([k, [name, accept]]) =>
        `<button data-group="${k}" aria-pressed="${group === k}">${name}<b>${accounts.filter(accept).length}</b></button>`,
    )
    .join("");
  $("#people").innerHTML =
    result.slice(0, limit).map(userRow).join("") ||
    '<div class="empty">Пользователей не найдено<br><button class="link" data-action="clearUsers">Сбросить фильтры</button></div>';
  $("#moreUsers").hidden = limit >= result.length;
  $("#moreUsers").textContent = `Показать ещё · ${result.length - limit}`;
  thumbnails();
}
const dashFields = { 1: "today", 7: "week", 30: "month" };
function drawDash() {
  $("#dashRange").innerHTML = [
    [1, "Сегодня"],
    [7, "Неделя"],
    [30, "Месяц"],
  ]
    .map(([k, name]) => `<button data-dash="${k}" aria-pressed="${dashNow === k}">${name}</button>`)
    .join("");
  if (!dash) return;
  if (!dash.items.length) {
    $("#dash").innerHTML = '<div class="empty">В архиве пока нет сообщений для сводки.</div>';
    return;
  }
  const field = dashFields[dashNow];
  const max = Math.max(...dash.items.map((a) => a[field]), 1);
  const rows = dash.items
    .slice(0, 8)
    .map(
      (a) =>
        `<button class="dashrow" data-u="${a.u}"><span class="desc"><strong>${esc(a.name)}</strong><small>${a.chats.toLocaleString("ru")} диалогов · сегодня ${a.sent_today.toLocaleString("ru")}</small></span><span class="bar"><i style="width:${Math.round((a[field] * 100) / max)}%"></i></span><b>${a[field].toLocaleString("ru")}</b></button>`,
    )
    .join("");
  $("#dash").innerHTML =
    `<div class="metrics dashmetrics"><div><b>${dash.totals[field].toLocaleString("ru")}</b>Сообщений</div><div><b>${dash.totals.chats.toLocaleString("ru")}</b>Диалогов</div><div><b>${dash.totals.sent_today.toLocaleString("ru")}</b>Отправлено сегодня</div></div>` +
    rows;
}
async function showUsers(manual = false) {
  const entering = directory.hidden;
  const n = ++req;
  if (entering) {
    account = null;
    seq++;
    await openChat(null, false);
    directory.hidden = false;
    main.classList.add("users");
    writeHash();
    if (accounts.length) drawUsers();
    directory.scrollTop = scrollPosition;
  }
  $("#syncUsers").disabled = true;
  try {
    const [data, board] = await Promise.all([
      api("directory"),
      api("dashboard").catch(() => null),
    ]);
    if (n !== req) return;
    accounts = data;
    dash = board;
    drawUsers();
    drawDash();
    $("#updated").classList.remove("failed");
    $("#updated").textContent = "Обновлено · " + time(Date.now() / 1000) + " МСК";
    if (manual) notify("Пользователи обновлены");
  } catch (e) {
    if (n === req) {
      $("#updated").classList.add("failed");
      $("#updated").textContent = "Ошибка обновления";
      if (!accounts.length)
        $("#people").innerHTML =
          '<div class="empty">Не удалось загрузить список. <button class="link" data-action="syncUsers">Повторить</button></div>';
    }
    throw e;
  } finally {
    if (directory.isConnected && n === req) $("#syncUsers").disabled = false;
  }
}
function selectUser(a) {
  if (!a) return;
  scrollPosition = directory.scrollTop;
  directory.hidden = true;
  main.classList.remove("users");
  return switchTo(a);
}
async function openHit(hit) {
  modal.close();
  const target = accounts.find((a) => a.u === hit.u);
  if (!target) {
    await showUsers();
    return notify("Аккаунт не найден в списке");
  }
  directory.hidden = true;
  main.classList.remove("users");
  if (account?.u !== hit.u) await switchTo(target);
  else await refresh(true);
  let c = chats.find((x) => x.p === hit.p);
  if (!c) c = await api("chat", { u: hit.u, p: hit.p }).catch(() => null);
  if (!c) return notify("Диалог не найден");
  highlight = hit.id;
  await openChat(c, true);
  if (focusHit()) return;
  // The message may sit deeper than the first page: ask for a window around it.
  const data = await api("history", { around: hit.id });
  if (!data.items.length) return notify("Сообщение не найдено в архиве");
  items = data.items;
  more = data.more;
  highlight = hit.id;
  render();
  focusHit();
}
function hitText(h) {
  const text = h.text || kinds[h.kind] || "Нет текста";
  if (!h.hl || !h.hl[1]) return esc(text.slice(0, 160));
  const [at, len] = h.hl;
  return (
    esc(text.slice(0, at)) +
    "<mark>" +
    esc(text.slice(at, at + len)) +
    "</mark>" +
    esc(text.slice(at + len, at + len + 160))
  );
}
function hitRow(h) {
  return `<button class="hit" data-hit="${h.id}" data-hu="${h.u}" data-hp="${h.p}">
    <span class="hitmeta"><b>${esc(h.account)}</b> · ${esc(h.chat)} · ${label(h.t)} ${time(h.t)}${
      h.edited ? " · изменено" : ""
    }${h.deleted ? " · удалено" : ""}</span>
    <span class="hittex">${h.kind ? icon(ico[h.kind] || "image") : ""}${hitText(h)}</span>
  </button>`;
}
function drawHits() {
  $("#hits").innerHTML =
    hits.map(hitRow).join("") ||
    '<div class="empty">Совпадений не найдено. Уточните фразу, тип или дату.</div>';
  $("#moreHits").hidden = !hitMore;
}
function searchArgs() {
  const word = $("#findText").value.trim();
  const kind = $("#findKind").value;
  const from = $("#findFrom").value,
    to = $("#findTo").value,
    args = { q: word, kind };
  if (from) {
    args.lo = Math.floor(new Date(from + "T00:00:00+03:00").getTime() / 1000);
    args.hi = Math.floor(new Date((to || from) + "T00:00:00+03:00").getTime() / 1000) + 86400;
  } else if (to) args.hi = Math.floor(new Date(to + "T00:00:00+03:00").getTime() / 1000) + 86400;
  if (args.lo && args.hi && args.lo > args.hi) [args.lo, args.hi] = [args.hi, args.lo];
  return args;
}
async function runSearch(append = false) {
  const args = searchArgs();
  if (!args.q && args.kind === "all") {
    hits = [];
    hitMore = false;
    hitAfter = null;
    $("#findRoster").hidden = true;
    return;
  }
  const n = ++hitSeq;
  if (append && hitAfter) args.after = hitAfter;
  if (!append) {
    hits = [];
    hitAfter = null;
    $("#findRoster").hidden = false;
    $("#hits").innerHTML = '<div class="empty">Поиск…</div>';
  }
  try {
    const data = await api("search", args);
    if (n !== hitSeq) return;
    hits = append ? [...hits, ...data.items] : data.items;
    hitMore = data.more;
    hitAfter = data.after;
    drawHits();
  } catch (e) {
    if (n === hitSeq) $("#hits").innerHTML = `<div class="empty">${esc(e.message)}</div>`;
  }
}
function statsHtml(data) {
  const peak = Math.max(...data.hours, 1);
  const dayPeak = Math.max(...data.weekdays, 1);
  const o = data.overview;
  const ranges = [
    [1, "Сегодня"],
    [7, "7 дней"],
    [30, "30 дней"],
    [365, "Год"],
  ];
  return `<div class="pills statsdays">${ranges
    .map(
      ([d, name]) =>
        `<button data-days="${d}" aria-pressed="${data.days === d}">${name}</button>`,
    )
    .join(
      "",
    )}</div><div class="metrics statmetrics"><div><b>${o.chats.toLocaleString("ru")}</b>Чаты</div><div><b>${o.incoming.toLocaleString("ru")}</b>Получено</div><div><b>${o.outgoing.toLocaleString("ru")}</b>Отправлено</div><div><b>${o.edits.toLocaleString("ru")}</b>Правки</div><div><b>${o.deleted.toLocaleString("ru")}</b>Удалено</div></div>
  <h3>По часам · UTC+3</h3><div class="hist">${data.hours
    .map(
      (n, i) =>
        `<i style="height:${Math.round((n * 100) / peak)}%" title="${String(i).padStart(2, "0")}:00 · ${n}"></i>`,
    )
    .join("")}</div><div class="axis">${[0, 6, 12, 18, 23]
    .map((h) => `<span>${String(h).padStart(2, "0")}</span>`)
    .join("")}</div>
  <h3>По дням недели</h3><div class="week">${data.weekdays
    .map(
      (n, i) =>
        `<div><i style="height:${Math.round((n * 100) / dayPeak)}%"></i><b>${n}</b><span>${weekNames[i]}</span></div>`,
    )
    .join("")}</div>
  <h3>Топ контактов</h3>${
    data.top.length
      ? `<ol class="toppeople">${data.top
          .map(
            (p) =>
              `<li><button class="link" data-chat="${p.p}">${esc(p.name)}</button><span class="spacer"></span><b>${p.n.toLocaleString("ru")}</b><small>${p.share}%</small></li>`,
          )
          .join("")}</ol>`
      : '<p class="muted">Нет сообщений за период.</p>'
  }
  <h3>Время ответа</h3>${
    data.reply.total
      ? `<div class="metrics replymetrics"><div><b>${data.reply.total.toLocaleString("ru")}</b>Сообщений собеседника</div><div><b>${data.reply.answered.toLocaleString("ru")} · ${data.reply.share}%</b>С ответом</div><div><b>${human(data.reply.avg)}</b>Среднее</div><div><b>${human(data.reply.median)}</b>Медиана</div></div>`
      : '<p class="muted">Нет сообщений за период.</p>'
  }
  <p class="muted legend">По сохранённым событиям · UTC+3</p>`;
}
async function openStats(days = statsDays, peer = chat ? chat.p : 0) {
  if (!account) return;
  statsDays = days;
  currentStatsPeer = peer;
  const n = ++statsSeq;
  const name = peer ? "Статистика диалога" : "Статистика аккаунта";
  dialog(name, '<div class="empty">Загрузка…</div>', true);
  try {
    const data = await api("stats", { u: account.u, p: peer, days });
    if (n !== statsSeq || !modal.open) return;
    dialog(name, statsHtml(data), true);
  } catch (e) {
    if (n === statsSeq && modal.open)
      dialog(name, `<div class="empty">${esc(e.message)}</div>`, true);
  }
}
async function download() {
  const m = current;
  if (!m) return;
  try {
    const blob = await api("media", { id: m.id, download: true });
    save(blob, `${m.kind || "file"}-${m.id}`);
  } catch {
    notify("Не удалось скачать вложение");
  }
}
async function exportChat() {
  if (!chat) return;
  try {
    const blob = await api("export", { what: "chat", u: account?.u, p: chat.p });
    save(blob, `chat-${chat.p}.html`);
    notify("Диалог скачан");
  } catch {
    notify("Не удалось скачать диалог");
  }
}
async function exportSearch() {
  const args = searchArgs();
  if (!args.q && args.kind === "all") return notify("Сначала задайте поиск");
  try {
    const blob = await api("export", { what: "search", ...args });
    save(blob, "search.csv");
    notify("Результаты поиска скачаны");
  } catch {
    notify("Не удалось скачать результаты");
  }
}
function step(delta) {
  const media = mediaItems();
  if (!media.length) return;
  const at = media.findIndex((m) => m.id === current?.id);
  const next = media[Math.min(media.length - 1, Math.max(0, (at === -1 ? 0 : at) + delta))];
  if (next && next.id !== current?.id) preview(next).catch(showError);
}
async function preview(m) {
  if (!m || m.locked) return notify("Защищённое вложение недоступно");
  current = m;
  const name = kinds[m.kind] || "Вложение";
  if (!src(m)) {
    dialog(name, '<div class="empty">Загрузка…</div>');
    try {
      const blob = await api("media", { id: m.id });
      if (current !== m) return;
      remember(m.id, URL.createObjectURL(blob));
    } catch {
      if (current === m) dialog(name, '<div class="empty">Вложение недоступно</div>', true);
      return;
    }
  }
  if (current !== m) return;
  const tag = m.kind === "voice" ? "audio" : m.kind.startsWith("video") ? "video" : "img";
  const circular = m.kind === "video_note";
  const media =
    tag === "img"
      ? `<img alt="${esc(name)}" src="${src(m)}">`
      : `<${tag}${circular ? ' class="circle"' : ""} controls autoplay playsinline src="${src(m)}"></${tag}>`;
  const caption = m.text ? `<p class="caption">${esc(m.text)}</p>` : "";
  const meta = [
    time(m.t),
    stamp(m.t),
    m.expiry ? `хранится до ${until(m.expiry)}` : "",
    m.edited ? "изменено" : "",
    m.deleted ? "удалено" : "",
  ]
    .filter(Boolean)
    .join(" · ");
  const paging = circular || m.kind === "photo" ? '<span class="muted">← → листать</span>' : "";
  dialog(
    name,
    media +
      caption +
      `<p class="muted">${esc(meta)}</p><div class="modalfoot"><button class="line" data-action="download">${icon("download")}Скачать</button>${paging}</div>`,
    true,
  );
  render(true);
}
function closeDetails() {
  if (innerWidth > 1080) main.classList.add("closed");
  main.classList.remove("inspect");
  top();
}
async function click(e) {
  const el = e.target.closest("button");
  if (!el) return;
  const d = el.dataset;
  if (d.hit != null) {
    const h = hits.find((x) => x.id === +d.hit && x.u === +d.hu && x.p === +d.hp);
    return h && openHit(h);
  }
  if (d.days) return openStats(+d.days, currentStatsPeer);
  if (d.dash) {
    dashNow = d.dash;
    return drawDash();
  }
  if (d.preset != null) {
    const days = +d.preset,
      active = el.getAttribute("aria-pressed") === "true";
    const base = new Date(Date.now() + 10800 * 1000);
    const iso = (offset) => new Date(base.getTime() - offset * 86400000).toISOString().slice(0, 10);
    $("#findFrom").value = active ? "" : iso(days);
    $("#findTo").value = active ? "" : iso(0);
    document
      .querySelectorAll("#findPresets button")
      .forEach((b) => b.setAttribute("aria-pressed", String(!active && b === el)));
    return runSearch();
  }
  if (d.chat) {
    modal.close();
    const c =
      chats.find((x) => x.p === +d.chat) ||
      (await api("chat", { u: account?.u, p: +d.chat }).catch(() => null));
    return c && openChat(c, true);
  }
  if (d.p)
    return openChat(
      chats.find((c) => c.p === +d.p),
      true,
    );
  if (d.id) return preview(items.find((m) => m.id === +d.id));
  if (d.u) {
    modal.close();
    return selectUser(accounts.find((a) => a.u === +d.u));
  }
  if (d.group) {
    group = d.group;
    limit = 30;
    drawUsers();
    return;
  }
  if (d.tab) {
    tab = d.tab;
    document
      .querySelectorAll("[data-tab]")
      .forEach((x) => x.classList.toggle("active", x === el));
    return list();
  }
  if (d.filter) {
    filter = d.filter;
    controls(true);
    if (innerWidth <= 1080) closeDetails();
    applyFilter();
    return;
  }
  switch (d.action || el.id) {
    case "account":
      return showUsers();
    case "syncUsers":
      return showUsers(true);
    case "moreUsers":
      limit += 30;
      drawUsers();
      return;
    case "moreChats":
      chatsLimit = Math.min(500, chatsLimit + 60);
      return refresh();
    case "moreHits":
      return runSearch(true);
    case "clearUsers":
      group = "all";
      $("#lookup").value = "";
      limit = 30;
      drawUsers();
      return;
    case "refresh":
      return refresh(true);
    case "back":
      main.classList.remove("opened");
      writeHash();
      break;
    case "dismiss":
      modal.close();
      break;
    case "close":
      closeDetails();
      break;
    case "download":
      return download();
    case "exportChat":
      return exportChat();
    case "exportSearch":
      return exportSearch();
    case "stats":
      return openStats(statsDays, chat ? chat.p : 0);
    case "accountStats":
      return openStats(statsDays, 0);
    case "theme":
      return cycleTheme();
    case "fresh":
      return showNewer();
    case "info":
      if (innerWidth <= 1080) {
        main.classList.remove("closed");
        main.classList.toggle("inspect");
      } else main.classList.toggle("closed");
      top();
      break;
    case "star":
      stars = star(chat) ? stars.filter((p) => p !== chat.p) : stars.concat(chat.p);
      try {
        localStorage.setItem(storageKey(), JSON.stringify(stars));
      } catch {
        notify("Избранное доступно только в этом сеансе");
      }
      top();
      list();
      break;
    case "calendar":
      controls(true);
      try {
        $("#filters input[type=date]").showPicker?.();
      } catch {
        $("#filters input[type=date]").focus();
      }
      break;
    case "search":
      controls(true);
      $("#text").focus();
      break;
    case "reset":
      date = q = "";
      filter = "all";
      controls(false);
      applyFilter();
      break;
    case "more":
      if (!loading) return load(true);
      break;
  }
}
const themeButton = $("#theme");
function applyTheme() {
  let stored = null;
  try {
    stored = localStorage.getItem("toplyte:theme");
  } catch {
    stored = null;
  }
  const dark =
    stored === "dark" || (stored !== "light" && matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  themeButton.title = dark ? "Светлая тема" : "Тёмная тема";
  themeButton.innerHTML = icon(dark ? "sun" : "moon-star");
}
function cycleTheme() {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  try {
    localStorage.setItem("toplyte:theme", next);
  } catch {
    /* private mode: the choice lives for this session only */
  }
  applyTheme();
}
document.addEventListener("click", (e) => click(e).catch(showError));
document.addEventListener("keydown", (e) => {
  if (!modal.open || (e.key !== "ArrowLeft" && e.key !== "ArrowRight")) return;
  if (["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement?.tagName)) return;
  step(e.key === "ArrowRight" ? 1 : -1);
});
$("#query").oninput = list;
$("#filters").oninput = (e) => {
  const t = e.target;
  if (t.type === "date") date = t.value;
  else if (t.id === "text") q = t.value;
  else filter = t.value;
  applyFilter();
};
let searchTimer;
const scheduleSearch = () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => runSearch().catch(showError), 350);
};
$("#findText").oninput = scheduleSearch;
$("#findKind").onchange = () => runSearch().catch(showError);
$("#findFrom").onchange = $("#findTo").onchange = () => {
  document
    .querySelectorAll("#findPresets button")
    .forEach((b) => b.setAttribute("aria-pressed", "false"));
  runSearch().catch(showError);
};
$("#find").insertAdjacentHTML("afterbegin", icon("search"));
$("#refresh").innerHTML = icon("refresh-cw");
$("#readonly").innerHTML = icon("eye") + "Архив сообщений · Только чтение";
$("#logotype").append($(".brand").cloneNode(true));
$("#syncUsers").innerHTML = icon("refresh-cw");
$("#returnUsers").insertAdjacentHTML("afterbegin", icon("arrow-left"));
$("#accountStats").innerHTML = icon("bar-chart");
$("#lookupWrap").insertAdjacentHTML("afterbegin", icon("search"));
$(".sort").insertAdjacentHTML("afterbegin", icon("sliders-horizontal"));
$("#exportSearch").innerHTML = icon("download");
$("#lookup").oninput = $("#order").onchange = () => {
  limit = 30;
  drawUsers();
};
directory.addEventListener("scroll", thumbnails, { passive: true });
hist.addEventListener("scroll", paintPhotos, { passive: true });
const timer = setInterval(() => {
  if (!document.hidden && !modal.open && !directory.hidden && !$("#syncUsers").disabled)
    showUsers().catch(showError);
  if (!document.hidden && !modal.open && !loading && account) refresh().catch(showError);
}, 30000);
if (matchMedia("(prefers-color-scheme: dark)").addEventListener)
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", applyTheme);
applyTheme();
drawDash();
async function start() {
  const expires = Number(new URLSearchParams(token).get("auth_date")) * 1000 + 1800000 - Date.now();
  if (!token || !Number.isFinite(expires) || expires <= 0) return lock();
  setTimeout(lock, Math.min(1800000, expires));
  const wanted = launch.get("u") ? +launch.get("u") : 0,
    wantedChat = launch.get("p") ? +launch.get("p") : 0;
  await showUsers();
  const target = wanted && accounts.find((a) => a.u === wanted);
  if (!target) return;
  restoring = true;
  try {
    await selectUser(target);
    if (!wantedChat) return;
    const c =
      chats.find((x) => x.p === wantedChat) ||
      (await api("chat", { u: target.u, p: wantedChat }).catch(() => null));
    if (c) await openChat(c, true);
  } finally {
    restoring = false;
    writeHash();
  }
}
start().catch(showError);
