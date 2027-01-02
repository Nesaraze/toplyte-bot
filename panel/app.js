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
          });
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
  voice: "Голосовые",
  edited: "Изменённые",
  deleted: "Удалённые",
};
let accounts = [],
  account,
  chats = [],
  chat,
  items = [],
  more = false,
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
  token = new URLSearchParams(location.hash.slice(1)).get("tgWebAppData");
if (location.hash) history.replaceState(null, "", location.pathname);
const urls = new Map();
function notify(s) {
  $("#notice").hidden = false;
  $("#notice").textContent = s;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => ($("#notice").hidden = true), 3600);
}
function lock() {
  seq++;
  req++;
  hitSeq++;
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
async function api(op, params = {}) {
  const body = { op, u: account?.u, p: chat?.p, ...params };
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
  if (!r.ok) throw Error("Не удалось загрузить данные. Попробуйте ещё раз.");
  return op === "media" || op === "avatar" ? r.blob() : r.json();
}
const showError = (e) => notify(e.message);
function clearMedia() {
  for (const v of urls.values()) URL.revokeObjectURL(v);
  urls.clear();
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
}
function top() {
  if (!chat) return;
  const opened = getComputedStyle($("#details")).display !== "none" && !main.classList.contains("closed");
  $("#top").innerHTML =
    btn("arrow-left", "К списку", "back", "back") +
    avatar(chat, 44) +
    `<button class="desc" data-action="info"><strong>${esc(title(chat))}</strong><small>${esc(handle(chat))}</small></button><div class="actions">${btn("search", "Поиск в переписке", "search")}${btn("calendar-days", "Выбрать дату", "calendar")}${btn("star", star(chat) ? "Убрать из избранного" : "В избранное", "star", star(chat) ? "marked" : "")}${btn("panel-right", "Информация о диалоге", "info", opened ? "on" : "")}</div>`;
}
function match(m, k) {
  return (
    k === "all" ||
    m.kind === k ||
    (k === "video" && m.kind === "video_note") ||
    ((k === "edited" || k === "deleted") && m[k])
  );
}
const src = (m) => urls.get(m.id);
function details() {
  if (!chat) return;
  const photos = items.filter((m) => m.kind === "photo" && !m.locked);
  const media = items.filter((m) => m.kind).length;
  $("#details").innerHTML =
    `<header>Информация ${btn("x", "Закрыть", "close")}</header><div class="profile">${avatar(chat, 92)}<h2>${esc(title(chat))}</h2><span>${esc(handle(chat))}</span></div><div class="metrics"><div><b>${chat.n.toLocaleString("ru")}</b>Сообщений</div><div><b>${media}${more ? "+" : ""}</b>Медиа</div></div><div class="block">${["photo", "video", "voice", "edited", "deleted"].map((k, i) => `<button class="line ${filter === k ? "on" : ""}" data-filter="${k}">${icon(["image", "video", "mic", "pencil", "trash-2"][i])}${filters[k]}<span class="spacer"></span><b>${items.filter((m) => match(m, k)).length}${more ? "+" : ""}</b>${icon("chevron-right")}</button>`).join("")}</div><div class="block"><div class="row" style="padding:0"><h3>Последние фото</h3><span class="spacer"></span><button class="link" data-filter="photo">Все</button></div><div class="gallery">${photos
      .slice(0, 6)
      .map(
        (m) =>
          `<button title="Открыть фото" data-id="${m.id}">${src(m) ? `<img alt="Фото" src="${src(m)}">` : `<span class="tile">${icon("image")}</span>`}</button>`,
      )
      .join(
        "",
      )}</div>${!photos.length ? '<p class="muted">Нет фото в загруженных сообщениях</p>' : ""}${more ? '<p class="muted">+ указано по загруженной части</p>' : ""}</div>`;
}
function renderMessage(m) {
  let content = esc(m.text);
  let media = "";
  const photo = m.kind === "photo" && !m.locked && src(m);
  if (m.kind) {
    if (m.locked) media = `${icon("lock-keyhole")} Защищённое вложение `;
    else if (photo)
      media = `<button data-id="${m.id}"><img alt="Открыть фото" src="${src(m)}"></button>`;
    else if (m.kind === "voice")
      media = `<button class="audio" data-id="${m.id}"><span class="play">${icon("play")}</span><span><span class="bars">${Array.from({ length: 34 }, (_, i) => `<i style="height:${5 + Math.floor(21 * Math.abs(Math.cos(i * 8) * Math.sin(0.41 * i)))}px"></i>`).join("")}</span><small>Голосовое сообщение</small></span></button>`;
    else
      media = `<button data-id="${m.id}">${icon(ico[m.kind])} ${kinds[m.kind]} ${icon("arrow-up-right")}</button> `;
  }
  return `<div class="bubble ${m.out ? "out" : ""} ${photo ? "photo" : ""} ${m.id === highlight ? "flash" : ""}" data-mid="${m.id}">${m.deleted ? '<div class="tag">' + icon("trash-2") + "Удалено</div>" : ""}${media}<div class="${photo ? "caption" : ""}" style="${media && !photo && !content ? "float:right;margin-top:-15px" : ""}">${content}<span class="meta">${m.edited ? "изменено · " : ""}${time(m.t)}</span></div></div>`;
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
  $("#filters").innerHTML =
    `<label class="search">${icon("search")}<input type="search" id="text" value="${esc(q)}" placeholder="Поиск в переписке"></label><input type="date" aria-label="Дата" value="${date}"><select aria-label="Тип">${Object.entries(
      filters,
    )
      .map(
        ([k, v]) => `<option value="${k}" ${filter === k ? "selected" : ""}>${v}</option>`,
      )
      .join("")}</select>${btn("x", "Сбросить", "reset")}`;
}
async function load(older = false, refresh = false) {
  const id = ++seq;
  loading = true;
  try {
    const data = await api("history", { before: older ? items.at(-1)?.id : null });
    if (id !== seq) return;
    if (refresh && items.length) {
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
    items = older ? [...items, ...data.items] : data.items;
    more = data.more;
    render(older || (refresh && hist.scrollHeight - hist.scrollTop - hist.clientHeight > 80));
    focusHit();
  } finally {
    if (id === seq) loading = false;
  }
}
async function openChat(c, enter = true) {
  seq++;
  scanVersion++;
  loading = false;
  chat = c;
  items = [];
  more = false;
  filter = "all";
  date = q = "";
  clearMedia();
  controls(false);
  list();
  if (enter) main.classList.add("opened");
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
  const data = await api("chats");
  if (n !== req) return;
  chats = data;
  const selected = chats.find((c) => c.p === chat?.p);
  if (!selected) await openChat(chats[0], false);
  else {
    chat = selected;
    list();
    top();
    if (!loading) await load(false, true);
  }
  status();
  if (manual) notify("Диалоги обновлены");
}
const storageKey = () => `toplyte:live:${account.u}`;
async function switchTo(a) {
  account = a;
  tab = "all";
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
  modal.showModal();
}
modal.onclose = () => {
  if (!modal.open) modal.replaceChildren();
};
modal.onclick = (e) => {
  if (e.target === modal) modal.close();
};
const directory = $("#directory");
const stamp = (t) =>
  t
    ? new Date(t * 1000).toLocaleDateString("ru", {
        timeZone: "Europe/Moscow",
        day: "2-digit",
        month: "2-digit",
        year: "numeric",
      })
    : "—";
const faces = new Map();
let group = "all",
  limit = 30,
  loadingFace = false,
  scrollPosition = 0;
function clearFaces() {
  for (const src of faces.values()) if (src) URL.revokeObjectURL(src);
  faces.clear();
}
// One thumbnail request at a time, only for visible rows. Never block opening a chat.
async function thumbnails() {
  if (loadingFace || directory.hidden || document.hidden || !token) return;
  const el = [...directory.querySelectorAll("[data-face]")].find((e) => {
    const r = e.getBoundingClientRect();
    return r.bottom > 0 && r.top < innerHeight && !faces.has(+e.dataset.face);
  });
  if (!el) return;
  const u = +el.dataset.face;
  loadingFace = true;
  try {
    const blob = await api("avatar", { u });
    if (!token) return;
    const url = blob.size ? URL.createObjectURL(blob) : null;
    faces.set(u, url);
    const target = document.querySelector(`[data-face="${u}"]`);
    if (target && url) target.innerHTML = `<img alt="" class="avatar" src="${url}">`;
  } catch {
    faces.set(u, null);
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
async function showUsers(manual = false) {
  const entering = directory.hidden;
  const n = ++req;
  if (entering) {
    account = null;
    seq++;
    await openChat(null, false);
    directory.hidden = false;
    main.classList.add("users");
    if (accounts.length) drawUsers();
    directory.scrollTop = scrollPosition;
  }
  $("#syncUsers").disabled = true;
  try {
    const data = await api("directory");
    if (n !== req) return;
    accounts = data;
    drawUsers();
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
  else await refresh();
  const c = chats.find((x) => x.p === hit.p);
  if (!c) return notify("Диалог не найден");
  highlight = hit.id;
  await openChat(c, true);
  if (!focusHit()) notify("Сообщение не в загруженной части — пролистайте историю");
}
function hitRow(h) {
  const snippet = (h.text || kinds[h.kind] || "Нет текста").slice(0, 160);
  return `<button class="hit" data-hit="${h.id}" data-hu="${h.u}" data-hp="${h.p}">
    <span class="hitmeta"><b>${esc(h.account)}</b> · ${esc(h.chat)} · ${label(h.t)} ${time(h.t)}${
      h.edited ? " · изменено" : ""
    }${h.deleted ? " · удалено" : ""}</span>
    <span class="hittex">${h.kind ? icon(ico[h.kind] || "image") : ""}${esc(snippet)}</span>
  </button>`;
}
function drawHits() {
  $("#hits").innerHTML =
    hits.map(hitRow).join("") ||
    '<div class="empty">Совпадений не найдено. Уточните фразу, тип или дату.</div>';
  $("#moreHits").hidden = !hitMore;
}
async function runSearch(append = false) {
  const word = $("#findText").value.trim();
  const kind = $("#findKind").value;
  if (!word) {
    hits = [];
    hitMore = false;
    hitAfter = null;
    $("#findRoster").hidden = true;
    return;
  }
  const n = ++hitSeq;
  const dateLo = $("#findDate") ? $("#findDate").value : "";
  const params = { q: word, kind };
  if (dateLo) {
    const from = Math.floor(new Date(dateLo + "T00:00:00+03:00").getTime() / 1000);
    params.lo = from;
    params.hi = from + 86400;
  }
  if (append && hitAfter) params.after = hitAfter;
  if (!append) {
    hits = [];
    hitAfter = null;
    $("#findRoster").hidden = false;
    $("#hits").innerHTML = '<div class="empty">Поиск…</div>';
  }
  try {
    const data = await api("search", params);
    if (n !== hitSeq) return;
    hits = append ? [...hits, ...data.items] : data.items;
    hitMore = data.more;
    hitAfter = data.after;
    drawHits();
  } catch (e) {
    if (n === hitSeq) $("#hits").innerHTML = `<div class="empty">${esc(e.message)}</div>`;
  }
}
async function preview(m) {
  if (!m || m.locked) return notify("Защищённое вложение недоступно");
  const name = kinds[m.kind];
  if (!src(m)) {
    dialog(name, "Загрузка…");
    try {
      const blob = await api("media", { id: m.id });
      if (!modal.open || !items.includes(m)) return;
      if (urls.size >= 8) {
        const oldest = urls.keys().next().value;
        URL.revokeObjectURL(urls.get(oldest));
        urls.delete(oldest);
      }
      urls.set(m.id, URL.createObjectURL(blob));
      render(true);
    } catch {
      if (modal.open)
        modal.innerHTML = '<button data-action="dismiss">Вложение недоступно · Закрыть</button>';
      return;
    }
  }
  const tag = m.kind === "voice" ? "audio" : m.kind.startsWith("video") ? "video" : "img";
  dialog(
    name,
    `<${tag} controls autoplay src="${src(m)}">${tag === "img" ? "" : `</${tag}>`}`,
    true,
  );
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
      break;
    case "dismiss":
      modal.close();
      break;
    case "close":
      closeDetails();
      break;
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
document.addEventListener("click", (e) => click(e).catch(showError));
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
$("#find").insertAdjacentHTML("afterbegin", icon("search"));
$("#refresh").innerHTML = icon("refresh-cw");
$("#readonly").innerHTML = icon("eye") + "Архив сообщений · Только чтение";
$("#logotype").append($(".brand").cloneNode(true));
$("#syncUsers").innerHTML = icon("refresh-cw");
$("#returnUsers").insertAdjacentHTML("afterbegin", icon("arrow-left"));
$("#lookupWrap").insertAdjacentHTML("afterbegin", icon("search"));
$(".sort").insertAdjacentHTML("afterbegin", icon("sliders-horizontal"));
$("#lookup").oninput = $("#order").onchange = () => {
  limit = 30;
  drawUsers();
};
directory.addEventListener("scroll", thumbnails, { passive: true });
const timer = setInterval(() => {
  if (!document.hidden && !modal.open && !directory.hidden && !$("#syncUsers").disabled)
    showUsers().catch(showError);
  if (!document.hidden && !modal.open && !loading && account) refresh().catch(showError);
}, 30000);
async function start() {
  const expires = Number(new URLSearchParams(token).get("auth_date")) * 1000 + 1800000 - Date.now();
  if (!token || !Number.isFinite(expires) || expires <= 0) return lock();
  setTimeout(lock, Math.min(1800000, expires));
  await showUsers();
}
start().catch(showError);
