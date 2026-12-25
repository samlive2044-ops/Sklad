"use strict";
// All text goes into the page through textContent, never as HTML.
const tg = window.Telegram && window.Telegram.WebApp;
const initData = tg ? tg.initData : "";
if (initData) { tg.ready(); tg.expand(); }

const $ = (s) => document.querySelector(s);
const state = { me: null, page: "stock", rows: [], docs: [], returns: { waiting: [], done: [], skipped: [], utilized: [] },
  rtab: "new", since: "", dash: {}, warehouse: "", q: "", status: "all", category: "", sort: "name", dir: 1,
  shops: [], accs: [], inv: "", invQ: "", view: localStorage.getItem("sklad-view") || "cards", limit: 60 };

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (key === "class") el.className = value;
    else if (key === "value") el.value = value;
    else el.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child.nodeType ? child : document.createTextNode(String(child)));
  }
  return el;
}
const num = (n) => Number(n || 0).toLocaleString("ru-RU");
const when = (ts) => new Date(ts * 1000).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
const role = () => state.me.user.role;
const atLeast = (r) => ({ worker: 1, senior: 2, manager: 2, owner: 3 })[role()] >= ({ worker: 1, senior: 2, manager: 2, owner: 3 })[r];
const uid = () => Date.now().toString(36) + Math.random().toString(36).slice(2, 10);

let toastTimer;
const toastBox = $("#toast");
function toast(text) {
  const t = toastBox;
  // an open dialog covers the whole page, so the message has to be inside it
  (document.querySelector("dialog[open]") || document.body).append(t);
  t.textContent = text; t.classList.add("on");
  clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.remove("on"), 3500);
}

// Reading works from the last saved copy without internet; new operations wait in a queue.
async function api(path, body) {
  try {
    const data = await request(path, body);
    setOffline(false);
    if (body === undefined) store(CACHE + path, data);
    return data;
  } catch (e) {
    if (e.status === 401) forgetCache();
    if (e.status && ![502, 503, 504].includes(e.status)) throw e;
    setOffline(true);
    if (body === undefined) {
      const saved = stored(CACHE + path, null);
      if (saved) return saved;
    } else if (path === "/api/docs") { enqueue(body); return { queued: true }; }
    throw e;
  }
}
async function request(path, body) {
  const headers = {};
  if (initData) headers["X-Init-Data"] = initData;
  const options = { headers, credentials: "same-origin" };
  if (body !== undefined) {
    options.method = "POST"; headers["X-Sklad"] = "1";
    if (body instanceof FormData) options.body = body;
    else { headers["Content-Type"] = "application/json"; options.body = JSON.stringify(body); }
  }
  let response;
  try { response = await fetch(path, options); } catch { throw new Error("Нет связи с сервером. Проверьте интернет."); }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) { const e = new Error(data.error || "Ошибка " + response.status); e.status = response.status; throw e; }
  return data;
}

// ---------------------------------------------------------------- dialog
const dialog = $("#dialog");
function openDialog(title, ...content) {
  // the cross stands outside the window: it does not scroll away and does not lie on the text
  dialog.replaceChildren(h("button", { class: "close", type: "button", onclick: closeDialog, "aria-label": "Закрыть", title: "Закрыть" }, "✕"),
    h("div", { class: "sheet" }, h("h1", null, title), ...content.filter(Boolean)));
  if (!dialog.open) { dialog.showModal(); FX.opened(dialog); }
}
function closeDialog() { stopScan(); dialog.close(); }
dialog.addEventListener("cancel", stopScan);

function field(label, control) {
  const id = "f" + uid();
  control.id = id;
  return h("div", null, h("label", { for: id }, label), control);
}
const select = (options, value, onchange) => {
  const el = h("select", { onchange }, options.map(([v, t]) => h("option", { value: v }, t)));
  el.value = value;
  return el;
};

// A save button that shows the server error next to itself and cannot be pressed twice.
function submit(text, work, cls = "btn primary") {
  const error = h("div", { class: "error", role: "alert", hidden: true });
  const button = h("button", { class: cls, type: "button" }, text);
  button.addEventListener("click", async () => {
    button.disabled = true; error.hidden = true;
    try { await work(); }
    catch (e) { error.textContent = e.message; error.hidden = false; }
    finally { button.disabled = false; }
  });
  return h("div", null, error, h("div", { class: "foot" }, button));
}

// ---------------------------------------------------------------- barcode: live camera or a photo of it
let scanner = null;
function loadScanner() {
  if (window.Html5Qrcode) return Promise.resolve();
  return new Promise((ok, fail) => {
    const s = h("script", { src: "https://unpkg.com/html5-qrcode@2.3.8/html5-qrcode.min.js" });
    s.onload = ok; s.onerror = () => fail(new Error("Не удалось загрузить сканер. Проверьте интернет."));
    document.head.append(s);
  });
}
function stopLive() {
  const active = scanner; scanner = null;
  if (active) active.stop().then(() => active.clear()).catch(() => {});
}
function stopScan() {
  stopLive();
  document.querySelectorAll(".scanbox").forEach((el) => el.remove());
}
async function scan(host, onCode, look = {}) {
  stopScan();
  const found = (code) => { stopScan(); onCode(code.trim()); };
  const live = h("div", { id: "reader" }), still = h("div", { id: "reader-file", hidden: true });
  const file = h("input", { type: "file", accept: "image/*", capture: "environment", hidden: true, onchange: async () => {
    if (!file.files[0]) return;
    stopLive(); live.replaceChildren();
    try {
      await loadScanner();
      found(await new window.Html5Qrcode("reader-file").scanFile(file.files[0], false));
    } catch { toast("Штрихкод на фото не распознан. Снимите ближе и ровнее."); }
    file.value = "";
  } });
  host.prepend(h("div", { class: "card scanbox" },
    h("b", null, look.title || "Поиск по штрихкоду"),
    look.title ? null : h("p", { class: "sub" }, "Штрихкод это чёрные полоски с цифрами на этикетке товара. Наведите на них камеру телефона, или нажмите «Сфотографировать»."),
    live, still,
    h("div", { class: "actions" }, h("button", { class: "btn primary", type: "button", onclick: () => file.click() }, "📷 Сфотографировать штрихкод"),
      h("button", { class: "btn", type: "button", onclick: stopScan }, "Закрыть камеру")),
    file));
  try {
    await loadScanner();
    scanner = new window.Html5Qrcode("reader");
    await scanner.start({ facingMode: "environment" }, { fps: 10, qrbox: { width: 250, height: look.square ? 250 : 140 } }, found, () => {});
  } catch {
    scanner = null;
    live.replaceChildren(h("p", { class: "sub" }, "Камера сама не включилась. Нажмите «Сфотографировать штрихкод»."));
  }
}

// ---------------------------------------------------------------- pictures
function noPicture(name, cls) {
  return h("div", { class: "noimg " + cls, "aria-hidden": "true" }, (String(name || "").match(/[\p{L}\p{N}]/u) || ["?"])[0].toUpperCase());
}
function thumb(src, name, cls = "") {
  if (!src) return noPicture(name, cls);
  return h("img", { class: cls, src, alt: "", loading: "lazy", onerror: (e) => e.target.replaceWith(noPicture(name, cls)) });
}
// Names that exist in two languages
const pick = (ru, uzbek) => LANG === "uz" ? uzbek || ru || "" : ru || uzbek || "";
const matches = (r, q) => [r.name, r.sku, r.article, r.barcode, r.card, r.card_uz, r.variant, r.variant_uz, ...(r.shops || []),
  ...(r.uz || []).map((u) => u[5])].some((v) => String(v || "").toLowerCase().includes(q));
async function switchLang() {
  const next = LANG === "uz" ? "ru" : "uz";
  try { localStorage.setItem("sklad-lang", next); } catch { return toast("Браузер не даёт сохранить выбор языка"); }
  try { await api("/api/lang", { lang: next }); } catch { /* the site still switches */ }
  location.reload();
}
const langButton = (cls) => h("button", { class: cls || null, type: "button", onclick: switchLang,
  "aria-label": LANG === "uz" ? "Русский язык" : "O‘zbek tili" }, LANG === "uz" ? "🌐 RU" : "🌐 UZ");
function helpForm() {
  openDialog("Как пользоваться складом", h("ol", null, [
    "Найти товар: раздел «Остатки» → напишите часть названия или SKU, или нажмите «Найти по штрихкоду».",
    "Что лежит у вас: нажмите плитку «На моих складах».",
    "Карточка товара: внутри все цвета и размеры (SKU) с количеством у вас и на Uzum.",
    "Привезли товар: нажмите «➕ Приход», выберите карточку, впишите количество, «Сохранить».",
    "Отдаёте товар: нажмите «📤 Отгрузка», выберите товар, «Сохранить». Он сразу спишется со склада.",
    "Везёте на склад Uzum: «Накладные» → «Создать поставку в Uzum». Накладная создаётся в Uzum, а товар сам списывается со склада.",
    "Отгрузка на Uzum горит оранжевым в «Заданиях», пока Uzum не примет накладную. Нажимать ничего не нужно.",
    "Возвраты появляются сами из Uzum. Когда товар приехал: «Возвраты» → «Принять на склад», посчитайте годные и брак.",
    "Посчитали полку: «Другие операции» → «Пересчёт».",
    "Ошиблись: скажите владельцу, он отменит операцию в «Истории».",
  ].map((text) => h("li", null, text))));
}

const shopNames = () => [...new Set(state.rows.flatMap((r) => r.shops || []))].sort();
// IP first, then its shops: the same order as in the Uzum cabinet
const accountNames = () => [...new Set(state.rows.flatMap((r) => (r.uz || []).map((u) => u[0])))].sort();
// a list you can type into: the shop is found by a few letters of its name
let pickNo = 0;
function searchPick(options, value, onPick, label) {
  const id = "pick" + (++pickNo);
  const textOf = (v) => (v === "" ? "" : (options.find((o) => o[0] === v) || ["", ""])[1]);
  const all = options.find((o) => o[0] === "");
  let current = value;
  const input = h("input", { type: "search", list: id, autocomplete: "off", value: textOf(current), "aria-label": label || "",
    placeholder: all ? all[1] + " · " + tr("начните вводить") : tr("Начните вводить название") });
  const choose = () => {
    const text = input.value.trim().toLowerCase();
    let v;
    if (!text) v = all ? "" : current;
    else {
      const exact = options.find((o) => o[1].toLowerCase() === text);
      const hits = options.filter((o) => o[0] !== "" && o[1].toLowerCase().includes(text));
      v = exact ? exact[0] : hits.length === 1 ? hits[0][0] : undefined;
    }
    if (v === undefined) return; // several shops fit: the list under the field shows them
    input.value = textOf(v);
    if (v === current) return;
    current = v;
    if (onPick) onPick({ target: { value: v } });
  };
  input.addEventListener("change", choose);
  const box = h("div", { class: "pick" }, input, h("datalist", { id }, ...options.filter((o) => o[0] !== "").map((o) => h("option", { value: o[1] }))));
  Object.defineProperty(box, "value", { get: () => current, set: (v) => { current = v; input.value = textOf(v); } });
  return box;
}

// one list with checkboxes; it is applied when it closes, so several can be ticked in peace
function multiPick(all, options, chosen, apply) {
  const ticked = new Set(chosen), boxes = [];
  const title = h("span", null, !chosen.length ? all : chosen.length === 1 ? chosen[0] : `${tr("Выбрано")}: ${chosen.length}`);
  const rows = options.map((name) => {
    const box = h("input", { type: "checkbox", checked: ticked.has(name), onchange: () => { if (box.checked) ticked.add(name); else ticked.delete(name); } });
    boxes.push(box);
    return h("label", { class: "check" }, box, h("span", null, name));
  });
  const find = options.length > 7 ? h("input", { type: "search", placeholder: "Начните вводить название", "aria-label": all, oninput: () => {
    const q = find.value.trim().toLowerCase();
    rows.forEach((r, i) => { r.hidden = !options[i].toLowerCase().includes(q); });
  } }) : null;
  const el = h("details", { class: "multi" + (chosen.length ? " on" : "") }, h("summary", null, title),
    h("div", { class: "multibox" }, find, h("div", { class: "multilist" }, rows),
      h("div", { class: "foot" }, h("button", { class: "btn", type: "button", onclick: () => { ticked.clear(); boxes.forEach((b) => { b.checked = false; }); el.open = false; } }, "Сбросить"),
        h("button", { class: "btn primary", type: "button", onclick: () => { el.open = false; } }, "Готово"))));
  el.addEventListener("toggle", () => {
    if (el.open || !el.isConnected) return;
    const next = options.filter((name) => ticked.has(name));
    if (next.join("|") !== chosen.join("|")) apply(next);
  });
  el.addEventListener("keydown", (e) => { if (e.key === "Escape") { el.open = false; el.querySelector("summary").focus(); } });
  return el;
}
document.addEventListener("pointerdown", (e) => {
  document.querySelectorAll("details.multi[open]").forEach((el) => { if (!el.contains(e.target)) el.open = false; });
});

// rows: take the names from these rows instead of the stock (returns also have shops without goods)
function ipPicker(redraw, rows) {
  const pairs = rows ? rows.map((r) => [r.account, r.shop]) : state.rows.flatMap((r) => r.uz || []);
  const owner = atLeast("owner"), names = (list) => [...new Set(list.filter(Boolean))].sort();
  const accounts = names([...accountNames(), ...pairs.map((u) => u[0])]);
  if (!owner) state.accs = [];
  if (!accounts.length && !pairs.length) return null;
  const shops = names(pairs.filter((u) => chosenBy(state.accs, u[0])).map((u) => u[1]));
  const all = names([...shops, ...state.shops]);
  return h("div", { class: "picker" },
    owner ? multiPick("Все ИП", accounts, state.accs, (next) => {
      state.accs = next; state.limit = 60;
      const own = new Set(state.rows.flatMap((r) => r.uz || []).filter((u) => chosenBy(next, u[0])).map((u) => u[1]));
      state.shops = state.shops.filter((s) => own.has(s)); // a shop of another IP would hide everything
      redraw();
    }) : null,
    multiPick("Все магазины", all, state.shops, (next) => { state.shops = next; state.limit = 60; redraw(); }));
}
const chosenBy = (list, value) => !list.length || list.includes(value);
const picked = () => state.accs.length + state.shops.length > 0; // some IPs, or for the staff just shops
const mine = (u) => chosenBy(state.accs, u[0]) && chosenBy(state.shops, u[1]);
const inIp = (x) => chosenBy(state.accs, x.account) && chosenBy(state.shops, x.shop); // the same for any row with an IP and a shop
// products of the chosen IP or shop, with the Uzum numbers of that IP or shop only
function scoped() {
  if (!picked()) return state.rows;
  return state.rows.filter((r) => (r.uz || []).some(mine)).map((r) => {
    const own = r.uz.filter(mine), sum = (i) => own.reduce((s, u) => s + (u[i] || 0), 0);
    return { ...r, fbo: sum(2), fbs: sum(3), sold: sum(4), paid: sum(6) };
  });
}
function stockTag(r) {
  if (r.good > 0) return r.low ? h("span", { class: "tag amber" }, "мало") : null;
  return r.fbo > 0 || r.fbs > 0 ? h("span", { class: "tag blue" }, "есть на Uzum") : null;
}

// ---------------------------------------------------------------- stock
const FILTERS = [["all", "Все товары"], ["have", "Есть на моём складе"], ["low", "Заканчиваются"], ["inbound", "Есть в пути"],
  ["fbo", "Есть на Uzum FBO"]];
const SORTS = [["fbo", "Больше на Uzum"], ["sold", "Лучше продаются"], ["good", "Больше на моём складе"], ["paid", "Платное хранение: больше"]];
const test = { all: () => true, have: (r) => r.good > 0, low: (r) => r.low, inbound: (r) => r.inbound > 0,
  fbo: (r) => r.fbo > 0, nofbo: (r) => r.on_uzum && r.fbo <= 0 && r.good > 0, oversold: (r) => r.oversold };

function filtered() {
  if (!FILTERS.some((f) => f[0] === state.status)) state.status = "all";
  const q = state.q.toLowerCase();
  return scoped()
    .filter((r) => test[state.status](r) && (!q || matches(r, q)))
    .sort((a, b) => {
      const x = a[state.sort], y = b[state.sort];
      if (x === y) return a.name.localeCompare(b.name, "ru");
      if (x === null) return 1;
      if (y === null) return -1;
      return (typeof x === "string" ? x.localeCompare(y, "ru") : x - y) * state.dir;
    });
}

function stockTable() {
  const cols = [["name", "Товар"], ["good", "Мой склад"], ["reserve", "Резерв"], ["available", "Свободно"],
    ["inbound", "В пути к нам"], ["outbound", "Отправлено"], ["defect", "Брак"],
    ...(state.uzum?.enabled || state.rows.some((r) => r.on_uzum) ? [["fbo", "Uzum FBO"], ["fbs", "FBS/DBS"]] : []),
    ["total", "Всего"], ["days", "Хватит, дней"]];
  const rows = filtered();
  if (!state.rows.length) return h("div", { class: "card empty" }, "Товаров пока нет. ",
    atLeast("owner") ? "Нажмите «Добавить товар» или загрузите Excel в разделе «Ещё»." : "Попросите старшего склада добавить товары.");
  if (!rows.length) return h("div", { class: "card empty" }, state.status === "nofbo"
    ? "Таких нет: всё, что лежит у вас, есть и на Uzum FBO. Всё своё смотрите в «Есть на моём складе»."
    : "Ничего не найдено. Измените поиск или фильтр.");
  const head = cols.map(([key, label]) => h("th", { "aria-sort": state.sort === key ? (state.dir > 0 ? "ascending" : "descending") : null },
    h("button", { type: "button", onclick: () => { state.dir = state.sort === key ? -state.dir : 1; state.sort = key; drawTable(); } },
      label + (state.sort === key ? (state.dir > 0 ? " ↑" : " ↓") : ""))));
  const body = rows.map((r) => h("tr", null, cols.map(([key, label]) => {
    if (key === "name") return h("td", null,
      thumb(r.image, r.name, "thumb"),
      h("button", { class: "btn link", type: "button", onclick: () => productDialog(r.id) }, r.name), " ",
      stockTag(r),
      h("span", { class: "sub" }, [r.article, r.category, r.cell && "ячейка " + r.cell, r.places && "полка " + r.places].filter(Boolean).join(" · ")));
    const value = r[key] === null ? "—" : num(r[key]);
    return h("td", { "data-label": label, class: ["reserve", "inbound", "outbound", "defect"].includes(key) && !r[key] ? "zero" : null }, value,
      key === "fbs" && r.schemes ? h("span", { class: "sub" }, r.schemes) : null,
      key === "fbs" && r.oversold ? h("span", { class: "tag red" }, "больше склада") : null);
  })));
  return h("div", { class: "table" }, h("table", null, h("thead", null, h("tr", null, head)), h("tbody", null, body)));
}
function commonName(names) {
  if (names.length === 1) return names[0];
  const parts = names.map((n) => n.split("-"));
  let i = 0;
  while (i < parts[0].length - 1 && parts.every((p) => p[i] === parts[0][i])) i++;
  return i ? parts[0].slice(0, i).join("-") : names[0];
}
function grouped(rows) {
  const map = new Map();
  for (const r of rows) (map.get(r.group) || map.set(r.group, []).get(r.group)).push(r);
  return [...map.entries()].map(([id, items]) => {
    const sum = (k) => items.reduce((s, r) => s + (r[k] || 0), 0);
    const titled = items.find((r) => r.card || r.card_uz);
    return { id, items, name: (titled && pick(titled.card, titled.card_uz)) || commonName(items.map((r) => r.name)),
      image: items.find((r) => r.image)?.image, good: sum("good"), fbo: sum("fbo"), fbs: sum("fbs"), sold: sum("sold"),
      inbound: sum("inbound"), paid: sum("paid"), uzum: items.some((r) => r.on_uzum) };
  });
}
function skuName(r, group) {
  if (r.sku) return r.sku;
  const variant = pick(r.variant, r.variant_uz);
  if (variant) return LANG === "ru" ? ruVariant(variant) : variant;
  const prefix = commonName(group.items.map((x) => x.name)) + "-";
  return group.items.length > 1 && r.name.startsWith(prefix) ? r.name.slice(prefix.length) : r.name;
}
const chip = (text, cls = "") => h("span", { class: "tag " + cls }, text);
// Uzum gives the price of one day; the seller thinks in months
const paidText = (day) => `💰 ${num(day)} ${tr("в день")} / ${num(day * 30)} ${tr("за 30 дней")}`;
function groupCard(g, onclick, extra) {
  return h("button", { type: "button", class: "item", onclick },
    thumb(g.image, g.name), h("b", null, g.name),
    g.items.length > 1 ? h("span", { class: "sub" }, `SKU внутри: ${g.items.length}`) : null,
    h("div", { class: "chips" }, chip("Мой склад " + num(g.good), g.good > 0 ? "green" : ""),
      g.uzum ? chip("Uzum " + num(g.fbo), g.fbo > 0 ? "blue" : "") : null,
      g.fbs > 0 ? chip("FBS " + num(g.fbs)) : null,
      g.inbound > 0 ? chip("в пути " + num(g.inbound), "amber") : null,
      g.paid > 0 ? chip(paidText(g.paid), "red") : null),
    g.sold > 0 ? h("span", { class: "sub" }, `продано за 30 дней: ${num(g.sold)}`) : null, extra || null);
}
function stockCards() {
  const rows = filtered();
  if (!state.rows.length || !rows.length) return stockTable(); // the same empty messages
  const by = SORTS.some((s) => s[0] === state.sort) ? state.sort : "fbo";
  const groups = grouped(rows).sort((a, b) => b[by] - a[by] || a.name.localeCompare(b.name, "ru"));
  return h("div", null, h("div", { class: "cards" }, groups.slice(0, state.limit).map((g) => groupCard(g, () => cardDialog(g.id)))),
    groups.length > state.limit ? h("p", null, h("button", { class: "btn", type: "button",
      onclick: () => { state.limit += 60; drawTable(); } }, `Показать ещё (${groups.length - state.limit})`)) : null);
}
// All SKUs of one card on one screen; the owner can correct the numbers of our own warehouse here.
async function cardDialog(id) {
  const group = grouped(scoped().filter((r) => r.group === id))[0];
  if (!group) return closeDialog();
  const edit = atLeast("owner");
  const warehouses = state.me.warehouses.map((w) => [String(w.id), w.name]);
  const body = h("div");
  const labelBox = h("div");
  cardLabels(group).then((el) => labelBox.replaceChildren(el));
  const wh = select(warehouses, state.warehouse || warehouses[0][0], () => draw());
  let inputs = [];
  async function draw() {
    let here;
    try { here = new Map((await api("/api/stock?warehouse=" + wh.value)).rows.map((r) => [r.id, r.good])); }
    catch (e) { return toast(e.message); }
    inputs = group.items.map((r) => ({ row: r, was: here.get(r.id) || 0,
      input: h("input", { type: "number", min: "0", inputmode: "numeric", value: here.get(r.id) || 0, "aria-label": "Мой склад: " + r.name }) }));
    body.replaceChildren(h("div", { class: "sku head-row" }, h("span"), h("span", null, "SKU"), h("span", null, "Мой склад"),
      h("span", null, "Uzum"), h("span", null, "FBS"), h("span", null, "30 дн.")),
    ...inputs.map((i) => h("div", { class: "sku" }, thumb(i.row.image, i.row.name, "thumb"),
      h("button", { class: "btn link", type: "button", onclick: () => productDialog(i.row.id) }, skuName(i.row, group)),
      edit ? i.input : h("span", null, num(i.was)), h("span", null, num(i.row.fbo)), h("span", null, num(i.row.fbs)), h("span", null, num(i.row.sold)))));
  }
  openDialog(group.name,
    h("p", { class: "sub" }, `SKU: ${group.items.length}. Нажмите на название SKU, чтобы открыть его подробно.` +
      (edit ? " Чтобы исправить или убрать количество на вашем складе, впишите новое число (0 убирает всё) и сохраните." : "")),
    warehouses.length > 1 ? field("Склад", wh) : null, body, labelBox,
    edit ? submit("Сохранить мои остатки", async () => {
      const changed = inputs.filter((i) => i.input.value !== "" && Number(i.input.value) !== i.was);
      if (!changed.length) throw new Error("Вы ничего не изменили");
      await api("/api/docs", { type: "count", apply: true, client_key: uid(), warehouse_id: wh.value,
        comment: "Исправлено в карточке", lines: changed.map((i) => ({ product_id: i.row.id, qty: i.input.value })) });
      closeDialog(); toast("Остатки изменены"); refresh();
    }) : null);
  await draw();
}
// Labels of this card right here: write how many of each SKU and print, without going to «Этикетки»
let labelItems = null;
async function cardLabels(group) {
  try { labelItems = labelItems || (await api("/api/labels")).items; } catch (e) { return h("p", { class: "sub" }, e.message); }
  const ids = new Set(group.items.map((r) => r.id));
  const items = labelItems.filter((i) => ids.has(i.product_id) && i.qr);
  if (!items.length) return h("p", { class: "sub" }, "Для этикеток у этих SKU нет штрихкода Uzum.");
  const rows = items.map((i) => ({ item: i, input: h("input", { type: "number", min: "0", max: "3000", inputmode: "numeric", placeholder: "0",
    "aria-label": "Сколько этикеток: " + i.code }) }));
  const size = h("select", { "aria-label": "Размер этикетки", onchange: () => { sticker.size = size.value; store("sklad-label-size", size.value); } },
    ...Object.entries(LABEL_SIZES).map(([key, s]) => h("option", { value: key }, sizeName(s) + (s.cols ? " · A4" : ""))));
  size.value = sticker.size;
  return h("details", { class: "card" }, h("summary", null, h("b", null, "🏷 Печать этикеток")),
    ...rows.map((r) => h("div", { class: "line pair" }, h("div", null, r.item.code, h("span", { class: "sub" }, [r.item.barcode, r.item.shop].filter(Boolean).join(" · "))), r.input)),
    h("div", { class: "actions" }, size, h("button", { class: "btn primary", type: "button", onclick: () => {
      const chosen = rows.map((r) => [r.item, Math.min(Math.max(Math.floor(Number(r.input.value) || 0), 0), 3000)]).filter(([, n]) => n);
      if (!chosen.length) return toast("Впишите, сколько этикеток напечатать");
      $("#print").replaceChildren(...labelPages(chosen, sticker.size));
      window.print();
    } }, "Печатать")));
}
function renameForm(group) {
  const first = group.items.find((r) => r.card || r.card_uz) || {};
  const ru = h("input", { value: first.card || "", maxlength: "120" }), uzbek = h("input", { value: first.card_uz || "", maxlength: "120" });
  openDialog("Название карточки", field("По-русски", ru), field("По-узбекски", uzbek),
    h("p", { class: "sub" }, "Пустое поле вернёт название из Uzum."),
    submit("Сохранить", async () => {
      await api("/api/card-name", { group: group.id, ru: ru.value, uz: uzbek.value });
      toast("Название сохранено"); await refresh(); cardDialog(group.id);
    }));
}
function drawTable() { const box = $("#list"); if (box) box.replaceChildren(state.view === "cards" ? stockCards() : stockTable()); }

function uzumLine() {
  const u = state.uzum;
  if (!u?.enabled) return null;
  return h("div", { class: "head" }, h("span", { class: "sub" },
    u.at ? "Uzum обновлён " + when(u.at) : "Uzum ещё не загружен", u.error ? h("span", { class: "tag red" }, u.error) : null),
    atLeast("senior") ? h("button", { class: "btn", type: "button", onclick: async (e) => {
      e.target.disabled = true; toast("Загружаю остатки из Uzum…");
      try {
        const r = await api("/api/uzum", {});
        toast(r.errors.length ? r.errors.join("; ") : `Uzum: ${r.skus} SKU, новых товаров ${r.created}`);
      } catch (err) { toast(err.message); }
      refresh();
    } }, "Обновить из Uzum") : null);
}

function stockPage() {
  let d = state.dash;
  if (picked()) { // the tiles count the chosen IP or shop
    const rows = scoped(), sum = (f) => rows.reduce((s, r) => s + f(r), 0);
    d = { ...d, products: rows.length, good: sum((r) => r.good), inbound: sum((r) => r.inbound), low: sum((r) => (r.low ? 1 : 0)),
      fbo: sum((r) => r.fbo), oversold: sum((r) => (r.oversold ? 1 : 0)) };
    if (d.value !== undefined) d.value = sum((r) => r.good * (r.cost || 0));
  }
  const kpi = (label, value, filter, warn) => h("button", { type: "button", class: "kpi" + (warn && value ? " warn" : ""),
    onclick: () => {
      if (filter === "tasks") return go("tasks");
      Object.assign(state, { status: filter, q: "", limit: 60 });
      render().then(() => $("#list")?.scrollIntoView({ behavior: "smooth" }));
    } },
    h("span", null, label), h("strong", null, num(value)));
  const search = h("input", { type: "search", placeholder: "Поиск по товару или магазину", value: state.q,
    "aria-label": "Поиск по товару или магазину", oninput: (e) => { state.q = e.target.value.trim(); state.limit = 60; drawTable(); } });
  const sorting = select(SORTS, SORTS.some((s) => s[0] === state.sort) ? state.sort : "fbo",
    (e) => { state.sort = e.target.value; state.dir = -1; drawTable(); });
  const viewButton = (id, label) => h("button", { type: "button", class: "btn" + (state.view === id ? " primary" : ""),
    onclick: () => { state.view = id; localStorage.setItem("sklad-view", id); render(); } }, label);
  const wh = select([["", "Все склады"], ...state.me.warehouses.map((w) => [String(w.id), w.name])], state.warehouse,
    (e) => { state.warehouse = e.target.value; refresh(); });
  const status = select(FILTERS, state.status, (e) => { state.status = e.target.value; state.limit = 60; drawTable(); });
  const host = h("div");
  return [
    h("div", { class: "head" }, h("h1", null, "Остатки"), h("div", { class: "actions" },
      h("button", { class: "btn", type: "button", onclick: helpForm }, "❓ Как пользоваться"))),
    h("div", { class: "quick" },
      atLeast("senior") ? h("button", { class: "btn primary", type: "button", onclick: () => newDoc("arrive") }, "➕ Приход") : null,
      h("button", { class: "btn primary", type: "button", onclick: () => newDoc("ship") }, "📤 Отгрузка"),
      h("button", { class: "btn", type: "button", onclick: () => newDoc() }, "Другие операции")),
    ipPicker(render),
    h("div", { class: "kpis" },
      kpi("SKU", d.products, "all"), kpi("На моих складах", d.good, "have"), kpi("В пути к нам", d.inbound, "inbound"),
      state.uzum?.enabled ? kpi("На Uzum FBO", d.fbo, "fbo") : null,
      d.value !== undefined ? kpi("Товара на сумму", d.value, "have") : null,
      d.value !== undefined && state.uzum?.enabled ? kpi("На Uzum на сумму", scoped().reduce((s, r) => s + (r.fbo || 0) * (r.cost || 0), 0), "fbo") : null),
    uzumLine(),
    state.rows.length && !d.good ? h("div", { class: "card" }, h("b", null, "Ваш склад пока пустой"),
      h("p", { class: "sub" }, "Поэтому «Мой склад» везде 0. То, что лежит на складе Uzum, показано отдельно. Чтобы внести товар, который лежит у вас: «Другие операции» → «Пересчёт: внести, что лежит сейчас».")) : null,
    h("div", { class: "filters" }, search, state.me.warehouses.length > 1 ? wh : null, status, state.view === "cards" ? sorting : null,
      h("button", { class: "btn", type: "button", title: "Наведите камеру на штрихкод товара, и он найдётся сам",
        onclick: () => scan(host, (code) => { state.q = code; search.value = code; drawTable(); }) }, "📷 Найти по штрихкоду")),
    h("div", { class: "actions view" }, viewButton("cards", "Карточки"), viewButton("table", "Таблица")),
    host,
    h("div", { id: "list" }, state.view === "cards" ? stockCards() : stockTable()),
  ];
}

// ---------------------------------------------------------------- product
async function productDialog(id) {
  let card;
  try { card = await api("/api/product?id=" + id); } catch (e) { return toast(e.message); }
  const p = card.product;
  const places = card.places.map((place) => {
    const input = h("input", { value: place.cell, placeholder: "например A-3", "aria-label": "Ячейка на складе " + place.name,
      onchange: async (e) => {
        try { await api("/api/cell", { product_id: p.id, warehouse_id: place.id, cell: e.target.value }); toast("Ячейка сохранена"); refresh(); }
        catch (err) { toast(err.message); }
      } });
    return h("div", { class: "line three" }, h("div", null, h("b", null, place.name),
      h("span", { class: "sub" }, `на складе ${num(place.good)} · резерв ${num(place.reserve)} · брак ${num(place.defect)}`)),
      h("span", { class: "sub" }, "ячейка"), input);
  });
  openDialog(p.name,
    photoBlock(p, card.uzum.find((u) => u.image)?.image),
    h("p", { class: "sub" }, [p.article && "артикул " + p.article, p.barcode && "штрихкод " + p.barcode, p.category,
      "минимум " + num(p.min_qty), p.cost !== undefined && "себестоимость " + num(p.cost), p.price ? "цена продажи " + num(p.price) : ""].filter(Boolean).join(" · ")),
    ...places,
    card.boxes.length ? h("h2", null, "Коробки (сверху брать первой)") : null,
    card.boxes.length ? h("ul", null, card.boxes.map((b) => h("li", null,
      h("button", { class: "btn", type: "button", onclick: () => boxDialog(b.id) }, "№ " + b.id),
      ` ${b.place || "без полки"} · ${num(b.qty)} шт · ${b.warehouse}`))) : null,
    card.uzum.length ? h("h2", null, "На Uzum") : null,
    card.uzum.length ? h("ul", null, card.uzum.map((u) => h("li", null,
      `${u.shop} · SKU ${u.sku_id} · FBO ${num(u.fbo)} · ${[u.fbs_on && "FBS", u.dbs_on && "DBS"].filter(Boolean).join("+") || "FBS/DBS"} ${num(u.fbs)}`,
      u.listed && atLeast("senior") && state.me.uzum ? h("button", { class: "btn", type: "button", onclick: () => fbsForm(p, u) }, "Изменить FBS") : null))) : null,
    atLeast("owner") ? batchList(p.id) : null,
    h("h2", null, "История"),
    card.history.length ? h("ul", null, card.history.map((m) => h("li", null,
      `${when(m.at)} · ${state.me.types[m.type]} №${m.doc_id} · ${m.qty > 0 ? "+" : ""}${m.qty}${m.bucket === "defect" ? " брак" : ""} · ${m.warehouse} · ${m.user || ""}`)))
      : h("p", { class: "sub" }, "Движений ещё не было."),
    atLeast("senior") ? h("div", { class: "foot" },
      atLeast("owner") ? h("button", { class: "btn danger", type: "button", onclick: async () => {
        if (!confirm("Убрать товар из списка?")) return;
        try { await api("/api/product/archive", { id: p.id }); closeDialog(); refresh(); } catch (e) { toast(e.message); }
      } }, "Убрать товар") : null,
      h("button", { class: "btn", type: "button", onclick: () => productForm(p) }, "Изменить")) : null);
}

function productForm(p = {}) {
  const input = (value, extra) => h("input", { value: value ?? "", ...extra });
  const name = input(p.name), article = input(p.article), barcode = input(p.barcode), category = input(p.category);
  const min = input(p.min_qty || "", { type: "number", min: "0", inputmode: "numeric" });
  const cost = atLeast("owner") ? input(p.cost || "", { type: "number", min: "0", inputmode: "numeric" }) : null;
  const price = atLeast("owner") ? input(p.price || "", { type: "number", min: "0", inputmode: "numeric" }) : null;
  const host = h("div");
  openDialog(p.id ? "Изменить товар" : "Новый товар", host,
    p.id ? null : h("p", { class: "sub" }, "Нужно только для товара, которого нет на Uzum. Товары из Uzum появляются сами после «Обновить из Uzum»."),
    field("Название", name), field("Артикул", article), field("Штрихкод", barcode),
    h("button", { class: "btn", type: "button", onclick: () => scan(host, (c) => { barcode.value = c; }) }, "Сканировать штрихкод"),
    field("Категория", category), field("Минимальный остаток (предупредить, когда меньше)", min),
    cost ? field("Себестоимость, сум (видите только вы)", cost) : null,
    price ? field("Цена продажи, сум", price) : null,
    submit("Сохранить", async () => {
      const body = { id: p.id, name: name.value, article: article.value, barcode: barcode.value, category: category.value, min_qty: min.value || 0 };
      if (cost) body.cost = cost.value || 0;
      if (price) body.price = price.value || 0;
      await api("/api/product", body);
      closeDialog(); toast("Товар сохранён"); refresh();
    }));
}

// ---------------------------------------------------------------- new operation
const KINDS = [
  ["supply", "Заказал, товар ещё едет", "Например, из Китая. Когда приедет: «Задания» → «Принять товар».", "senior"],
  ["ship", "Отгрузка: отдаю товар", "На Uzum, OLX или клиенту. Остаток уменьшится сразу.", "worker"],
  ["transfer", "Переместить между моими складами", "Из одного вашего склада в другой.", "worker"],
  ["count", "Пересчёт: внести, что лежит сейчас", "Для первого заполнения склада и проверки. Подтверждается в «Заданиях».", "worker"]];

function newDoc(choice, preset) {
  if (!state.rows.length) return toast("Сначала добавьте товары");
  if (!choice) {
    return openDialog("Что случилось с товаром?", ...KINDS.filter((k) => atLeast(k[3]) && (k[0] !== "transfer" || state.me.warehouses.length > 1)).map(([v, title, about]) =>
      h("button", { class: "btn choice", type: "button", onclick: () => newDoc(v) }, h("b", null, title), h("span", { class: "sub" }, about))));
  }
  if (choice === "supply") return orderForm(null, null);
  const kind = choice === "arrive" ? "supply" : choice;
  const lines = new Map();
  for (const p of preset || []) if (p.row) lines.set(p.row.id, { row: p.row, qty: p.qty, cny: p.cny || "" });
  const priced = kind === "supply" && atLeast("owner"); // the owner writes the yuan price of the batch
  const rateCny = h("input", { type: "number", min: "0", step: "any", inputmode: "decimal" });
  const rateUsd = h("input", { type: "number", min: "0", step: "any", inputmode: "decimal" });
  const yuanTotal = h("p", { class: "sub" });
  if (priced) api("/api/rates").then((r) => { rateCny.value = r.cny || ""; rateUsd.value = r.usd || ""; countYuan(); }).catch(() => {});
  rateCny.oninput = () => countYuan();
  const key = uid();
  let shown = 30;
  const warehouses = state.me.warehouses.map((w) => [String(w.id), w.name]);
  const wh = select(warehouses, state.warehouse || warehouses[0][0], () => drawLines());
  const to = select(warehouses, (warehouses[1] || warehouses[0])[0]);
  const channel = select(Object.entries(state.me.channels), "uzum");
  const party = h("input", { placeholder: "поставщик, клиент или номер накладной" });
  const eta = h("input", { type: "date" });
  const planned = h("input", { type: "checkbox", style: "width:auto;min-height:0" });
  const fill = h("input", { type: "checkbox", style: "width:auto;min-height:0" });
  const fillBox = h("label", { hidden: true }, fill, " Товар лежит на складе, но не внесён в программу: внести недостающее и отгрузить");
  // the server counts the real shortage in the chosen warehouse; here we only decide whether to offer it
  const offerFill = () => {
    fillBox.hidden = !(kind === "ship" && atLeast("senior") &&
      (warehouses.length > 1 || [...lines.values()].some((l) => Number(l.qty) > l.row.available)));
  };
  const comment = h("textarea");
  const list = h("div");
  const grid = h("div", { class: "cards chooser" });
  const shop = select([["", "Все магазины"], ...shopNames().map((s) => [s, s])], state.shops.length === 1 ? state.shops[0] : "", () => { shown = 30; opened = null; drawGrid(); });
  const search = h("input", { type: "search", placeholder: "Название, артикул, штрихкод или магазин", "aria-label": "Найти товар" });
  const host = h("div");
  const taking = ["ship", "transfer", "writeoff"].includes(kind); // only what we have can be taken

  function add(r) {
    const line = lines.get(r.id);
    if (line) line.qty = Number(line.qty || 0) + 1;
    else lines.set(r.id, { row: r, qty: kind === "count" ? "" : 1 });
    drawLines(); drawGrid();
  }
  let opened = null; // the card whose SKUs are shown
  function drawGrid() {
    const q = search.value.trim().toLowerCase();
    const found = state.rows.filter((r) => (!shop.value || (r.shops || []).includes(shop.value)) &&
      (!q || matches(r, q)));
    const groups = grouped(found);
    if (taking) groups.sort((a, b) => b.items.some((r) => r.available > 0) - a.items.some((r) => r.available > 0));
    const current = opened && grouped(state.rows.filter((r) => r.group === opened))[0];
    grid.classList.toggle("cards", !current);
    if (current) {
      grid.replaceChildren(h("button", { type: "button", class: "btn", onclick: () => { opened = null; drawGrid(); } }, "← Все товары"),
        h("p", null, h("b", null, current.name), h("span", { class: "sub" }, "Впишите количество у нужных SKU")),
        ...current.items.map((r) => {
          const input = h("input", { type: "number", min: "0", inputmode: "numeric", value: lines.get(r.id)?.qty ?? "", placeholder: "0",
            "aria-label": "Количество: " + r.name, oninput: (e) => {
              if (e.target.value === "") lines.delete(r.id);
              else if (lines.has(r.id)) lines.get(r.id).qty = e.target.value;
              else lines.set(r.id, { row: r, qty: e.target.value });
              drawLines();
            } });
          return h("div", { class: "sku pick-row" }, thumb(r.image, r.name, "thumb"),
            h("div", null, skuName(r, current), h("span", { class: "sub" }, `у меня ${num(r.available)}` + (r.on_uzum ? ` · Uzum ${num(r.fbo)}` : ""))), input);
        }));
      return;
    }
    const chosen = (g) => g.items.reduce((s, r) => s + (lines.has(r.id) ? Number(lines.get(r.id).qty || 0) : 0), 0);
    grid.replaceChildren(...groups.slice(0, shown).map((g) => {
      const picked = g.items.some((r) => lines.has(r.id));
      return groupCard(g, () => {
        const all = state.rows.filter((r) => r.group === g.id);
        if (all.length === 1) return add(all[0]);
        opened = g.id; drawGrid();
      }, picked ? h("span", { class: "badge" }, "✓ " + (chosen(g) || "")) : null);
    }),
      ...(groups.length > shown ? [h("button", { type: "button", class: "btn", onclick: () => { shown += 30; drawGrid(); } }, "Показать ещё")] : []),
      ...(groups.length ? [] : [h("p", { class: "sub" }, "Ничего не найдено.")]));
  }
  search.addEventListener("input", () => { shown = 30; opened = null; drawGrid(); });
  search.addEventListener("keydown", (e) => {   // a USB barcode reader types the code and presses Enter
    if (e.key !== "Enter") return;
    e.preventDefault();
    const code = search.value.trim();
    const exact = state.rows.find((r) => r.barcode === code || r.article === code);
    if (exact) { search.value = ""; add(exact); }
  });
  function drawLines() {
    list.replaceChildren(...(lines.size ? [...lines.values()].map((l) => {
      const qty = h("input", { type: "number", min: "0", inputmode: "numeric", value: l.qty, "aria-label": "Количество: " + l.row.name,
        placeholder: kind === "count" ? "факт" : "шт", oninput: (e) => { l.qty = e.target.value; offerFill(); countYuan(); }, onchange: () => drawGrid() });
      const cny = priced ? h("input", { type: "number", min: "0", step: "any", inputmode: "decimal", value: l.cny ?? "", placeholder: "¥ за 1 шт",
        "aria-label": "Цена в юанях за 1 шт: " + l.row.name, style: "margin-top:4px", oninput: (e) => { l.cny = e.target.value; countYuan(); } }) : null;
      const remove = h("button", { class: "btn danger", type: "button", "aria-label": "Убрать " + l.row.name,
        onclick: () => { lines.delete(l.row.id); drawLines(); drawGrid(); } }, "✕");
      return h("div", { class: "line" }, h("div", null, l.row.name,
        h("span", { class: "sub" }, kind === "count" ? "сколько лежит на самом деле" : kind === "supply"
          ? (l.row.shops || []).join(", ") : "у меня свободно " + num(l.row.available)), cny), qty, remove);
    }) : [h("p", { class: "sub" }, "Пока ничего не выбрано: нажмите на карточку товара ниже.")]));
    offerFill(); countYuan();
  }
  function countYuan() {
    if (!priced) return;
    const all = [...lines.values()].reduce((s, l) => s + (Number(l.qty) || 0) * (Number(l.cny) || 0), 0);
    yuanTotal.textContent = all ? tr("Партия в юанях") + `: ¥${num(Math.round(all * 100) / 100)}` + (Number(rateCny.value) ? ` ≈ ${num(Math.round(all * Number(rateCny.value)))} ` + tr("сум") : "") : "";
  }

  openDialog(choice === "arrive" ? "Приход на склад" : state.me.types[kind], host,
    field(kind === "supply" ? "На какой склад" : "Со склада", wh),
    kind === "transfer" ? field("На склад", to) : null,
    kind === "ship" ? field("Куда", channel) : null,
    ["supply", "ship"].includes(kind) ? field("Кому / от кого (необязательно)", party) : null,
    choice === "supply" ? field("Когда ждём", eta) : null,
    choice === "supply" ? h("label", null, planned, " Ещё не выехала (только план)") : null,
    priced ? h("div", { class: "row dates" }, field("Курс юаня этой партии, сум", rateCny), field("Курс доллара этой партии, сум", rateUsd)) : null,
    h("h2", null, "Выбрано"), list, priced ? yuanTotal : null,
    h("h2", null, "Товары"),
    shopNames().length ? field("Магазин", shop) : null,
    h("div", { class: "row" }, search, h("button", { class: "btn", type: "button", onclick: () => scan(host, (code) => {
      const found = state.rows.find((r) => r.barcode === code);
      if (found) add(found); else toast("Товара со штрихкодом " + code + " нет");
    }) }, "📷 Штрихкод")),
    grid,
    field(kind === "writeoff" ? "Причина списания (обязательно)" : "Комментарий", comment),
    kind === "ship" ? h("p", { class: "sub" }, "Товар спишется со склада сразу. Отгрузка на Uzum закроется сама, когда Uzum примет накладную.") : null,
    fillBox,
    submit("Сохранить", async () => {
      const items = [...lines.values()].map((l) => {
        if (kind === "count" && l.qty === "") throw new Error("Укажите, сколько насчитали: " + l.row.name);
        return { product_id: l.row.id, qty: l.qty === "" ? 0 : l.qty, ...(priced && Number(l.cny) ? { price_cny: l.cny } : {}) };
      });
      const saved = await api("/api/docs", { type: kind, arrived: choice === "arrive", client_key: key, warehouse_id: wh.value,
        to_warehouse_id: to.value, channel: channel.value, party: party.value, eta: eta.value, planned: planned.checked,
        comment: comment.value, lines: items, sent: kind === "ship", ...(priced ? { rate_cny: rateCny.value, rate_usd: rateUsd.value } : {}),
        add_missing: !fillBox.hidden && fill.checked });
      closeDialog(); toast(saved.queued ? "Нет интернета: операция отправится позже" : "Сохранено"); refresh();
    }));
  drawLines();
  drawGrid();
}

// ---------------------------------------------------------------- tasks and history
const ACTIONS = { send: { supply: "Выехала", ship: "Отправить", transfer: "Отправить" }, deliver: { ship: "Закрыть вручную" },
  receive: { supply: "Принять товар", transfer: "Принять" }, approve: { writeoff: "Подтвердить", count: "Подтвердить" }, cancel: {} };
const COLORS = { planned: "amber", transit: "blue", sent: "blue", pending: "amber", done: "green", received: "green", canceled: "" };

// one plain sentence: what the person who got this task has to do now
function taskHint(d) {
  const uzum = d.channel === "uzum";
  if (d.type === "ship" && d.status === "planned")
    return "Что делать: соберите товар по списку, в «Коробки» отметьте, из каких коробок взяли, и нажмите «Отправить». Со склада спишется.";
  if (d.type === "ship" && d.status === "sent")
    return uzum ? "Что делать: товар уже списан с вашего склада. Отвезите его на склад Uzum. Больше ничего нажимать не нужно: когда Uzum примет, задание закроется само. «Закрыть вручную» нажимайте, только если Uzum уже принял, а задание осталось."
      : "Что делать: товар уже списан. Передайте его получателю и нажмите «Закрыть вручную».";
  if (d.type === "supply" && d.status === "planned") return "Что делать: ждите товар. Когда машина выехала, нажмите «Выехала». Когда привезли, нажмите «Принять товар».";
  if (d.type === "supply" && d.status === "transit") return "Что делать: когда товар привезли, нажмите «Принять товар» и впишите, сколько пришло и сколько брака.";
  if (d.type === "transfer" && d.status === "planned") return "Что делать: соберите товар и нажмите «Отправить». На другом складе его примут кнопкой «Принять».";
  if (d.type === "transfer" && d.status === "sent") return "Что делать: ждите, пока на другом складе нажмут «Принять».";
  if (["writeoff", "count"].includes(d.type) && d.status === "pending") return "Что делать: ничего. Владелец проверит и подтвердит, после этого остаток изменится.";
  return "";
}

function docCard(d) {
  // a shipment to Uzum waits for the warehouse there: orange until the invoice is accepted
  const uzumWait = d.type === "ship" && d.channel === "uzum" && d.status === "sent";
  const invoices = d.invoices || [];
  const status = !uzumWait ? state.me.statuses[d.status]
    : invoices.some((i) => i.accepted > 0) ? "Uzum принимает" : "Отправлено в Uzum";
  const late = d.type === "supply" && d.eta && d.eta < state.me.today && ["planned", "transit"].includes(d.status);
  return h("div", { class: "card" },
    h("div", { class: "head" }, h("b", null, `${state.me.types[d.type]} №${d.id}`),
      h("div", null, late ? h("span", { class: "tag red" }, "опаздывает") : null, " ",
        h("span", { class: "tag " + (uzumWait ? "amber" : COLORS[d.status]) }, status))),
    taskHint(d) && d.status !== "done" && d.status !== "received" && d.status !== "canceled"
      ? h("p", { class: "sub", style: "background:#f1f5f9;border-radius:10px;padding:8px 10px;margin:8px 0" }, taskHint(d)) : null,
    h("span", { class: "sub" }, [d.warehouse + (d.to_warehouse ? " → " + d.to_warehouse : ""), state.me.channels[d.channel], d.party,
      d.eta && "ждём " + d.eta, `${d.author || ""} ${when(d.created_at)}`, d.comment].filter(Boolean).join(" · ")),
    h("ul", null, d.lines.map((l) => h("li", null, l.name + " — " + num(l.qty) + " шт" +
      (d.type === "count" ? ` (по учёту было ${num(l.done_qty)})` : d.status === "received" ? `, принято ${num(l.done_qty)}, брак ${num(l.defect_qty)}` : d.type === "return" && l.defect_qty ? `, брак ${num(l.defect_qty)} шт` : "")))),
    ...invoices.map((i) => h("p", { class: "sub" }, `Накладная №${i.number} · ${i.shop}: принято ${num(i.accepted)} из ${num(i.total)}`)),
    h("div", { class: "actions" },
      ["ship", "transfer"].includes(d.type) && d.status !== "canceled"
        ? h("button", { class: "btn", type: "button", onclick: () => pickDialog(d) }, "📦 Коробки") : null,
      d.actions.map((a) => h("button", { type: "button",
      class: "btn " + (a === "cancel" ? "danger" : a === "deliver" ? "" : "primary"), onclick: (e) => act(d, a, e.target) },
      a === "cancel" ? "Отменить" : ACTIONS[a][d.type])),
      state.page === "history" && atLeast("owner") && ["done", "received"].includes(d.status)
        ? h("button", { class: "btn danger", type: "button", onclick: async () => {
          if (!confirm(`Отменить ${state.me.types[d.type]} №${d.id}? Остатки вернутся, как были до неё.`)) return;
          try { await api("/api/doc/act", { id: d.id, action: "undo" }); toast("Операция отменена"); } catch (e) { toast(e.message); }
          refresh();
        } }, "Отменить операцию") : null,
      atLeast("owner") && PRICED.includes(d.type) && d.status !== "canceled"
        ? h("button", { class: "btn", type: "button", onclick: () => priceForm(d) }, "Цены") : null));
}

async function act(d, action, button) {
  if (d.type === "supply" && action === "receive") return arriveForm(d, null);
  if (action === "deliver" && !confirm(`Закрыть отгрузку №${d.id} без приёмки Uzum?`)) return;
  if (action === "cancel" && !confirm("Отменить операцию №" + d.id + "?")) return;
  button.disabled = true;
  try { await api("/api/doc/act", { id: d.id, action }); toast("Готово"); }
  catch (e) { toast(e.message); }
  refresh();
}

function docsPage(title, items, emptyText, canAdd) {
  return [h("div", { class: "head" }, h("h1", null, title),
    canAdd ? h("button", { class: "btn primary", type: "button", onclick: () => newDoc() }, "Приход / расход") : null),
    items.length ? items.map(docCard) : h("div", { class: "card empty" }, emptyText)];
}

// everything that waits for a person: checks of the day, late invoices, cards to make, goods to pack, shortages, open operations
async function tasksPage() {
  const t = await api("/api/tasks");
  const open = state.docs.filter((d) => ["planned", "transit", "sent", "pending"].includes(d.status));
  const [head, list] = docsPage("Задания", open, "Открытых заданий нет.", true);
  const part = (title, items) => (items.length ? [h("h2", null, `${tr(title)} (${items.length})`), ...items] : []);
  const goodsText = (x) => x.items.slice(0, 8).map((i) => `${i.name}: ${num(i.qty)}`).join("; ");
  const blocks = [
    ...(t.check ? [h("div", { class: "card supply soon" }, h("div", { class: "head" }, h("b", null, "📋 Проверьте автоматические накладные"),
      h("span", null, `🔴 ${t.check.red} · 🟠 ${t.check.orange} · 🟡 ${t.check.yellow}`)),
      h("button", { class: "btn primary", type: "button", onclick: () => { state.inv = "auto"; go("invoices"); } }, "Открыть"))] : []),
    ...part("Накладные под угрозой", t.late.map(lateCard)),
    ...part("Впишите дату прихода", t.no_eta.map((x) => h("div", { class: "card head" }, h("b", null, x.title), h("button", { class: "btn", type: "button", onclick: () => go("transit") }, "Открыть")))),
    ...part("Создать карточку товара", t.cards.map((x) => h("div", { class: "card supply" + (x.days >= 7 ? " soon" : "") },
      h("div", { class: "chosen" }, thumb(x.image, x.name, "shot"), h("div", { class: "what" }, h("b", null, x.name),
        h("span", { class: "sub" }, x.items.map((i) => `${i.variant || tr("без цвета")}: ${num(i.qty)}`).join("; ")),
        h("span", { class: "sub" }, [x.came ? tr("Товар уже на складе") : x.eta ? `${tr("Ждём")} ${shortDate(x.eta)}` : "", `${tr("дней прошло")}: ${x.days}`].filter(Boolean).join(" · ")))),
      h("p", { class: "sub" }, "Создайте карточку в кабинете Uzum, потом нажмите «Карточка готова» и выберите её SKU."),
      h("button", { class: "btn primary", type: "button", onclick: () => linkForm(x) }, "✅ Карточка готова")))),
    ...part("Упаковать товар", t.pack.map((x) => h("div", { class: "card supply" }, h("div", { class: "head" }, h("b", null, `${tr("Упакуйте до")} ${shortDate(x.day)}`), chip(`${num(x.total)} ${tr("шт")}`, "green")),
      h("p", null, x.title), h("p", { class: "sub" }, goodsText(x))))),
    ...part("Не списано со склада", t.unsettled.map((x) => h("div", { class: "card supply soon" }, h("b", null, x.title), h("p", { class: "sub" }, goodsText(x)),
      h("p", null, "Uzum уже принимает товар, а у нас по программе его меньше. Внесите приход или пересчитайте товар: программа спишет сама."),
      boss() ? h("button", { class: "btn", type: "button", onclick: async () => {
        if (!confirm("Остаток на складе верный, списывать не нужно?")) return;
        try { await api("/api/unsettled/drop", { id: x.id }); toast("Задание закрыто"); refresh(); } catch (e) { toast(e.message); }
      } }, "Остаток верный, не списывать") : null))),
    ...part("Недосдача", t.short.map(shortCard)),
  ];
  return [head, ...blocks, blocks.length && !open.length ? null : list];
}

// ---------------------------------------------------------------- returns
const RETURN_STATUS = { PENDING: "Ждёт получения", COMPLETED: "Выдан Uzum", UTILIZED: "Утилизирован Uzum" };
const RETURN_TYPE = { DEFECTED: "брак", RETURN: "возврат", FBS: "FBS" };

function acceptForm(r) {
  const wh = select(state.me.warehouses.map((w) => [String(w.id), w.name]), String(state.me.warehouses[0].id));
  const defect = r.type === "DEFECTED";
  const inputs = r.lines.map((l) => ({ line: l,
    good: h("input", { type: "number", min: "0", inputmode: "numeric", value: defect ? 0 : l.qty, "aria-label": "Годные: " + l.name }),
    bad: h("input", { type: "number", min: "0", inputmode: "numeric", value: defect ? l.qty : "", placeholder: "0", "aria-label": "Брак: " + l.name }) }));
  openDialog("Приёмка возврата №" + r.number, field("На какой склад", wh),
    h("p", { class: "sub" }, "Посчитайте, что реально приехало."),
    h("div", { class: "line three sub" }, h("span", null, "Товар (по Uzum)"), h("span", null, "Годные"), h("span", null, "Брак")),
    ...inputs.map((i) => h("div", { class: "line three" }, h("div", null, i.line.name, h("span", { class: "sub" }, "по накладной " + num(i.line.qty))), i.good, i.bad)),
    submit("Принять на склад", async () => {
      await api("/api/returns/accept", { id: r.id, warehouse_id: wh.value,
        lines: inputs.map((i) => ({ product_id: i.line.product_id, qty: i.good.value || 0, defect_qty: i.bad.value || 0 })) });
      closeDialog(); toast("Возврат принят"); refresh();
    }));
}

async function setReturn(r, next, question) {
  if (question && !confirm(question)) return;
  try { await api("/api/returns/state", { id: r.id, state: next }); } catch (e) { toast(e.message); }
  refresh();
}
async function returnDateForm(r) {
  const slot = h("select"), token = uid();
  openDialog("Выбрать дату выдачи", h("p", { class: "sub" }, `Возврат №${r.number}`),
    h("p", { class: "sub" }, "Uzum выдаст товар в выбранное время. То же самое делается в кабинете Uzum."), field("Дата и время", slot),
    submit("Сохранить дату", async () => {
      if (!slot.value) throw new Error("Выберите дату");
      await api("/api/cabinet/return-date", { id: r.id, time_from: slot.value, token });
      closeDialog(); toast("Дата выбрана"); refresh();
    }));
  slot.replaceChildren(h("option", { value: "" }, "Загружаю даты…"));
  try {
    const { slots } = await request("/api/cabinet/return-dates?id=" + r.id);
    slot.replaceChildren(...(slots.length ? slots.map((s) => h("option", { value: s.from }, `${s.date} ${s.time}`))
      : [h("option", { value: "" }, "Свободных дат нет")]));
  } catch (e) {
    slot.replaceChildren(h("option", { value: "" }, "Даты не загрузились")); toast(e.message);
    slot.parentElement?.append(h("p", { class: "error" }, e.message));
  }
}

async function utilize(r, keep, question) {
  if (question && !confirm(question)) return;
  try { await api("/api/returns/utilize", { id: r.id, keep }); toast(keep ? "Брак оставлен на складе" : "Брак списан"); } catch (e) { toast(e.message); }
  refresh();
}
// a photo of the return act: the staff attach it, the owner approves
function actBlock(id, photo, ok, canAttach) {
  if (!id) return null;
  const file = h("input", { type: "file", accept: "image/*", hidden: true, onchange: async () => {
    if (!file.files[0]) return;
    const form = new FormData();
    form.append("id", id); form.append("file", file.files[0]);
    try { await api("/api/returns/act", form); toast("Фото акта сохранено"); } catch (e) { toast(e.message); }
    refresh();
  } });
  return h("div", { class: "actions" },
    photo ? h("a", { class: "btn", href: "/photo/" + photo, target: "_blank", rel: "noopener" }, "📄 Акт") : null,
    photo ? h("span", { class: "tag " + (ok ? "green" : "amber") }, ok ? "акт одобрен" : "акт ждёт одобрения владельца") : null,
    photo && !ok && atLeast("owner") ? h("button", { class: "btn primary", type: "button", onclick: async () => {
      try { await api("/api/returns/act-ok", { id }); toast("Акт одобрен"); } catch (e) { toast(e.message); }
      refresh();
    } }, "✅ Одобрить акт") : null,
    canAttach || (photo && !ok) ? h("button", { class: "btn", type: "button", onclick: () => file.click() }, photo ? "📷 Заменить фото акта" : "📷 Фото акта") : null,
    file);
}

function returnCard(r, tab) {
  const open = tab === "new" || tab === "processing";
  return h("div", { class: "card" },
    h("div", { class: "head" }, h("b", null, "Возврат №" + r.number),
      h("span", { class: "tag " + (r.status === "COMPLETED" ? "blue" : "amber") }, RETURN_STATUS[r.status] || r.status)),
    h("span", { class: "sub" }, [atLeast("owner") && r.account && "ИП: " + r.account, r.shop && "магазин: " + r.shop, RETURN_TYPE[r.type], r.created && "создан " + r.created].filter(Boolean).join(" · ")),
    r.paid_from && open ? h("div", null, h("span", { class: "tag red" }, "платное хранение с " + r.paid_from)) : null,
    r.slot && open ? h("div", null, h("span", { class: "tag blue" }, "выдача: " + new Date(r.slot * 1000).toLocaleString("ru-RU",
      { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" }))) : null,
    tab === "sorting" || tab === "here" ? h("ul", null, (r.defects || []).map((l) => h("li", null, `${l.name} — ${tr("брак")} ${num(l.qty)} шт`)))
      : h("ul", null, r.lines.length ? r.lines.map((l) => h("li", null, `${l.name} — ${num(l.qty)} шт`)) : h("li", null, "состав пока не получен")),
    tab === "here" && r.util_doc ? h("p", { class: "sub" }, `${tr("Списано документом")} №${r.util_doc}`) : null,
    actBlock(r.id, r.act_photo, r.act_ok, open || tab === "sorting"),
    h("div", { class: "actions" },
      tab === "sorting" && atLeast("senior") ? h("button", { class: "btn danger", type: "button", onclick: () => utilize(r, false,
        "Списать весь брак этого возврата со склада? Товар будет считаться утилизированным.") }, "🗑 Утилизировать брак") : null,
      tab === "sorting" && atLeast("senior") ? h("button", { class: "btn", type: "button", onclick: () => utilize(r, true) }, "Оставить в браке") : null,
      open && r.lines.length ? h("button", { class: "btn primary", type: "button", onclick: () => acceptForm(r) }, "Принять на склад") : null,
      open && state.uzum?.enabled ? h("button", { class: "btn", type: "button", onclick: () => returnDateForm(r) }, "📅 Выбрать дату выдачи") : null,
      tab === "new" ? h("button", { class: "btn", type: "button", onclick: () => setReturn(r, "processing") }, "В обработку") : null,
      tab === "processing" ? h("button", { class: "btn", type: "button", onclick: () => setReturn(r, "new") }, "Вернуть в новые") : null,
      null));
}

function returnsPage() {
  const R = state.returns;
  const tabs = [["new", "Новые", R.waiting.filter((r) => r.work !== "processing")],
    ["processing", "В обработке", R.waiting.filter((r) => r.work === "processing")],
    ["sorting", "Сортировка", R.sorting || []], ["done", "Принятые", R.done], ["utilized", "Утилизированы Uzum", R.utilized || []],
    ["here", "Утилизированы у нас", R.here || []]];
  const all = tabs.flatMap((t) => t[2]);
  const match = inIp;
  const current = tabs.find((t) => t[0] === state.rtab) || tabs[0];
  const items = current[2].filter(match);
  const about = { new: "Uzum вернул эти товары, они ещё не разобраны.", processing: "Их сейчас разбирают. После подсчёта нажмите «Принять на склад».",
    done: "Уже приняты: товар добавлен в «Мой склад».", skip: "Эти возвраты решили не принимать. Остатки по ним не менялись.",
    utilized: "Uzum уничтожил эти товары, принять их нельзя. Список только для сведения.",
    sorting: "Возврат принят, в нём есть брак. Решите: утилизировать брак (списать со склада) или оставить в браке.",
    here: "Брак из этих возвратов утилизирован у нас и списан со склада." };
  return [
    h("div", { class: "head" }, h("h1", null, "Возвраты")),
    uzumLine(),
    ipPicker(render, all),
    h("div", { class: "actions view" }, tabs.map(([id, label, list]) => h("button", { type: "button", class: "btn" + (id === current[0] ? " primary" : ""),
      onclick: () => { state.rtab = id; render(); } }, `${label} (${list.filter(match).length})`))),
    h("p", { class: "sub" }, about[current[0]]),
    items.length ? items.map((r) => {
      if (current[0] !== "done") return returnCard(r, current[0]);
      const card = docCard(r);
      const act = actBlock(r.return_id, r.act_photo, r.act_ok, true);
      if (act) card.append(act);
      return card;
    })
      : h("div", { class: "card empty" }, state.uzum?.enabled ? "Здесь пусто." : "Возвраты из Uzum появятся, когда добавите кабинет: Ещё → Кабинеты Uzum."),
  ];
}

// ---------------------------------------------------------------- more: staff, warehouses, excel, journal
async function download(kind, id) {
  try {
    const { url } = await api("/api/file", { kind, id });
    const full = location.origin + url;
    if (initData && tg.openLink) tg.openLink(full); else location.href = url;
  } catch (e) { toast(e.message); }
}

async function morePage() {
  const blocks = [h("div", { class: "head" }, h("h1", null, "Ещё"))];
  blocks.push(h("div", { class: "card" }, h("b", null, "Разделы и печать"), h("div", { class: "actions" },
    atLeast("owner") ? h("button", { class: "btn", type: "button", onclick: () => cabinetLoginForm() }, "🔑 Вход в кабинет") : null,
    atLeast("owner") ? h("button", { class: "btn", type: "button", onclick: () => groupForm() }, "👥 Группа уведомлений") : null,
    atLeast("owner") ? h("button", { class: "btn", type: "button", onclick: () => go("money") }, "Деньги") : null,
    atLeast("senior") ? h("button", { class: "btn", type: "button", onclick: () => go("reports") }, "Отчёты") : null,
    h("button", { class: "btn", type: "button", onclick: () => go("history") }, "История"),
    h("button", { class: "btn", type: "button", onclick: () => go("labels") }, "Этикетки"),
    atLeast("owner") ? h("button", { class: "btn", type: "button", onclick: () => download("backup") }, "Скачать копию базы") : null)));
  if (atLeast("owner")) blocks.push(await cabinetsBlock());
  if (state.me.admin) blocks.push(await clientsBlock());
  blocks.push(h("div", { class: "card" }, h("b", null, "Excel"), h("div", { class: "actions" },
    h("button", { class: "btn", type: "button", onclick: () => download("stock") }, "Скачать остатки"),
    atLeast("owner") ? h("button", { class: "btn", type: "button", onclick: () => download("template") }, "Шаблон для загрузки") : null,
    atLeast("owner") ? h("button", { class: "btn", type: "button", onclick: () => importForm() }, "Загрузить из Excel") : null)));
  if (atLeast("owner")) {
    const { staff } = await api("/api/staff");
    blocks.push(h("div", { class: "card" }, h("b", null, "Сотрудники"),
      ...staff.map((s) => h("div", { class: "head" }, h("span", null, s.name, " ", h("span", { class: "tag" + (s.active ? " green" : "") },
        s.active ? ({ owner: "Владелец", senior: "Старший", manager: "Менеджер", worker: "Кладовщик" })[s.role] : "отключён")),
        s.role === "owner" ? null : h("button", { class: "btn" + (s.active ? " danger" : ""), type: "button", onclick: async () => {
          if (s.active && !confirm("Отключить " + s.name + "?")) return;
          try { await api("/api/staff", { id: s.id, active: !s.active }); render(); } catch (e) { toast(e.message); }
        } }, s.active ? "Отключить" : "Включить"))),
      h("button", { class: "btn", type: "button", onclick: inviteForm }, "Пригласить сотрудника")));
    blocks.push(h("div", { class: "card" }, h("b", null, "Склады"),
      ...state.me.warehouses.map((w) => h("div", { class: "head" }, h("span", null, w.name),
        h("button", { class: "btn", type: "button", onclick: () => warehouseForm(w) }, "Переименовать"))),
      h("button", { class: "btn", type: "button", onclick: () => warehouseForm({}) }, "Добавить склад")));
  }
  if (atLeast("senior")) {
    const { events } = await api("/api/journal");
    blocks.push(h("div", { class: "card" }, h("b", null, "Журнал действий"),
      events.length ? h("ul", null, events.slice(0, 60).map((e) => h("li", null, `${when(e.at)} · ${e.user || ""} · ${e.text}`)))
        : h("p", { class: "sub" }, "Пока пусто.")));
  }
  blocks.push(h("p", null, h("span", { class: "sub" }, `${state.me.user.name} · ${state.me.user.role_name}`),
    initData ? null : h("button", { class: "btn", type: "button", onclick: async () => { await api("/api/logout", {}); forgetCache(); location.reload(); } }, "Выйти")));
  return blocks;
}

function inviteForm() {
  const name = h("input");
  const kind = select([["worker", "Кладовщик"], ["senior", "Старший склада"], ["manager", "Менеджер"]], "worker");
  const out = h("div");
  openDialog("Пригласить сотрудника", field("Имя", name), field("Роль", kind),
    submit("Создать ссылку", async () => {
      const r = await api("/api/invite", { name: name.value, role: kind.value });
      if (!r.link) throw new Error("Бот ещё не подключён: добавьте BOT_TOKEN в настройки и перезапустите.");
      const link = h("input", { value: r.link, readonly: true, "aria-label": "Ссылка-приглашение" });
      out.replaceChildren(h("p", null, "Отправьте эту ссылку сотруднику. Она одноразовая, действует 2 дня."), link,
        h("button", { class: "btn", type: "button", onclick: () => { link.select(); navigator.clipboard?.writeText(r.link); toast("Скопировано"); } }, "Копировать"));
    }), out);
}

function warehouseForm(w) {
  const name = h("input", { value: w.name || "" });
  openDialog(w.id ? "Склад" : "Новый склад", field("Название", name), submit("Сохранить", async () => {
    await api("/api/warehouse", { id: w.id, name: name.value });
    closeDialog(); await loadMe(); refresh();
  }));
}

function importForm(costs) {
  const wh = select(state.me.warehouses.map((w) => [String(w.id), w.name]), String(state.me.warehouses[0].id));
  const file = h("input", { type: "file", accept: ".xlsx" });
  openDialog(costs === true ? "Загрузить себестоимость" : "Загрузить товары из Excel",
    h("p", { class: "sub" }, costs === true ? "Тот же файл, что скачали: заполните жёлтые колонки. Курс берётся с сайта. Остатки не меняются."
      : "Используйте шаблон. Колонка «Количество» запишется как пересчёт выбранного склада."),
    field("Склад", wh), field("Файл", file), submit("Загрузить", async () => {
      if (!file.files[0]) throw new Error("Выберите файл");
      const form = new FormData();
      form.append("warehouse_id", wh.value); form.append("file", file.files[0]);
      const r = await api("/api/import", form);
      closeDialog(); toast(`Добавлено ${r.added}, обновлено ${r.updated}`); refresh();
    }));
}

// ---------------------------------------------------------------- pages
const PAGES = [["stock", "Остатки"], ["transit", "Товары в пути"], ["invoices", "Накладные"], ["lost", "Потеряшки", "senior"], ["boxes", "Коробки"], ["returns", "Возвраты"], ["labels", "Этикетки", null, true],
  ["history", "История", null, true],
  ["cost", "Себестоимость", "owner", true], ["tasks", "Задания"], ["reports", "Отчёты", "owner"], ["more", "Ещё", "owner"]];
const MANAGER_PAGES = ["stock", "transit", "invoices", "lost", "returns", "tasks", "reports", "more"];
const canSee = (p) => role() === "manager" ? MANAGER_PAGES.includes(p[0]) : !p[2] || atLeast(p[2]);
// a narrow menu and a dark theme, remembered on this device
const prefer = (key) => { try { return localStorage.getItem(key) === "1"; } catch { return false; } };
const keep = (key, on) => { try { localStorage.setItem(key, on ? "1" : "0"); } catch { /* storage is forbidden */ } };
document.body.classList.toggle("navmini", prefer("sklad-navmini"));
document.body.classList.toggle("dark", prefer("sklad-dark"));
function drawNav() {
  const mini = document.body.classList.contains("navmini"), dark = document.body.classList.contains("dark");
  $("#nav").replaceChildren(h("div", { class: "navtop" }, h("b", null, "Склад"),
      h("button", { type: "button", class: "fold", "aria-label": mini ? "Развернуть меню" : "Свернуть меню", title: mini ? "Развернуть меню" : "Свернуть меню",
        onclick: () => { document.body.classList.toggle("navmini"); keep("sklad-navmini", !mini); drawNav(); } }, mini ? "»" : "«")),
    h("small", null, state.me.user.name),
    ...PAGES.filter(canSee).map(([id, label, only, wide]) => h("button", { type: "button",
      class: (only && id !== "more") || (wide && (id !== "history" || atLeast("owner"))) ? "desktop" : null,
      "aria-current": state.page === id ? "page" : null, onclick: () => go(id) },
      FX.icon(id), h("span", { class: "label" }, label), id === "tasks" && state.dash.tasks ? h("span", { class: "count" }, state.dash.tasks) : null,
      id === "returns" && state.returns.waiting.length ? h("span", { class: "count" }, state.returns.waiting.length) : null)),
    h("div", { class: "navfoot" }, langButton("lang"),
      h("button", { type: "button", class: "theme", "aria-label": dark ? "Светлая тема" : "Тёмная тема", title: dark ? "Светлая тема" : "Тёмная тема",
        onclick: () => { document.body.classList.toggle("dark"); keep("sklad-dark", !dark); drawNav(); } }, dark ? "☀️" : "🌙")));
}
let drawing = 0, shownView = "";
async function render() {
  const mine = ++drawing;
  if (state.me && !PAGES.some((p) => p[0] === state.page && canSee(p))) state.page = "stock";
  drawNav();
  // the appearing is for a new screen only, not for every quiet update
  const view = [state.page, state.inv, ...state.accs, ...state.shops].join("|");
  const fresh = view !== shownView;
  const waiting = fresh ? setTimeout(() => { if (mine === drawing) $("#main").replaceChildren(FX.skeleton()); }, 200) : 0;
  let content;
  try {
    if (state.page === "stock") content = stockPage();
    else if (state.page === "tasks") content = await tasksPage();
    else if (state.page === "returns") content = returnsPage();
    else if (state.page === "transit") content = await transitPage();
    else if (state.page === "lost") content = await lostPage();
    else if (state.page === "invoices") content = await invoicesPage();
    else if (state.page === "labels") content = await labelsPage();
    else if (state.page === "boxes") content = await boxesPage();
    else if (state.page === "cost") content = await costPage();
    else if (state.page === "money") content = await moneyPage();
    else if (state.page === "reports") content = await reportsPage();
    else if (state.page === "history") content = docsPage("История", state.docs, "Операций ещё не было. Приход и расход записываются в разделе «Остатки».", false);
    else content = await morePage();
  } catch (e) { content = [h("div", { class: "error" }, e.message)]; }
  clearTimeout(waiting);
  if (mine !== drawing) return;
  $("#main").replaceChildren(...content.flat().filter(Boolean));
  if (fresh) { shownView = view; FX.enter($("#main")); }
}
async function refresh() {
  try {
    const [stock, dash, docs, returns] = await Promise.all([api("/api/stock" + (state.warehouse ? "?warehouse=" + state.warehouse : "")),
      api("/api/dashboard"), api("/api/docs"), api("/api/returns")]);
    state.returns = returns;
    state.rows = stock.rows;
    state.uzum = stock.uzum; state.dash = dash; state.docs = docs.docs;
  } catch (e) {
    if (e.status === 401) return gate(e.message);
    return toast(e.message);
  }
  await render();
}
function go(page) { state.page = page; FX.top(); render(); }
// the helper: the person marks what is unclear on the page and asks; the answer names the section to open
let lastSelection = "";
document.addEventListener("selectionchange", () => {
  const text = String(window.getSelection() || "").trim();
  if (text && !text.includes("Спросить помощника")) lastSelection = text.slice(0, 1500);
});
function helperButton() {
  if ($("#helper")) return;
  document.body.append(h("button", { id: "helper", type: "button", "aria-label": tr("Спросить помощника"), title: tr("Спросить помощника"),
    onclick: () => helperDialog() }, "💬"));
}
function helperDialog() {
  const selected = lastSelection;
  lastSelection = "";
  const question = h("textarea", { rows: 3, maxlength: 500, placeholder: tr("Например: что делать с этой накладной?"), "aria-label": "Ваш вопрос" });
  const out = h("div", { class: "answer", "aria-live": "polite" });
  const pages = Object.fromEntries(PAGES.filter(canSee).map(([id, label]) => [id, tr(label)]));
  const send = h("button", { class: "btn primary", type: "button", onclick: async () => {
    send.disabled = true;
    out.replaceChildren(h("p", { class: "sub" }, tr("Помощник думает…")));
    try {
      const r = await api("/api/help", { question: question.value, selected, page: state.page, lang: LANG, pages });
      out.replaceChildren(h("p", { class: "card" }, r.answer), h("div", { class: "actions" },
        r.page ? h("button", { class: "btn", type: "button", onclick: () => { closeDialog(); go(r.page); } }, `${tr("Открыть раздел")} «${pages[r.page]}»`) : null,
        h("button", { class: "btn", type: "button", onclick: helpForm }, "📖 " + tr("Инструкция"))));
    } catch (e) { out.replaceChildren(h("div", { class: "error" }, e.message)); }
    send.disabled = false;
  } }, "Спросить");
  if (!state.me.vision) {
    return openDialog("Помощник", h("p", null, "Помощник пока не подключён: владелец должен добавить ключ GEMINI_API_KEY в Railway. Пока можно открыть инструкцию."),
      h("button", { class: "btn primary", type: "button", onclick: helpForm }, "📖 " + tr("Инструкция")));
  }
  openDialog("Спросить помощника",
    selected ? h("blockquote", { class: "sub" }, `${tr("Вы выделили")}: «${selected.slice(0, 300)}${selected.length > 300 ? "…" : ""}»`)
      : h("p", { class: "sub" }, "Совет: выделите непонятный текст на странице, потом нажмите 💬 — помощник объяснит именно его."),
    field("Ваш вопрос", question), send, out,
    h("p", { class: "sub" }, "Вопрос и выделенный текст уходят в Google Gemini. Не пишите пароли и коды."));
  question.focus();
}

async function loadMe() {
  state.me = await api("/api/me");
  helperButton();
  // the language chosen in the bot is used when this device has not chosen one yet
  try {
    if (state.me.lang && !localStorage.getItem("sklad-lang")) {
      localStorage.setItem("sklad-lang", state.me.lang);
      if (state.me.lang !== LANG) location.reload();
    }
  } catch { /* storage is forbidden */ }
}
function gate(message) {
  $("#nav").hidden = true;
  $("#main").style.margin = "0 auto";
  $("#main").replaceChildren(h("div", { class: "gate" }, h("h1", null, "Склад"), h("p", null, message),
    h("p", { class: "sub" }, "С телефона: кнопка «Открыть склад» в боте. С компьютера: нажмите в боте «Ссылка на сайт», он пришлёт вашу постоянную ссылку."),
    h("p", null, h("a", { href: "/signin" }, "Войти по логину и паролю"))));
}

// Other people work at the same time: update quietly, but never under someone's fingers.
let signature = "";
setInterval(async () => {
  if (!state.me || document.hidden || dialog.open || document.querySelector("details.multi[open], main details[open]") || ["INPUT", "SELECT"].includes(document.activeElement?.tagName) || ["more", "money", "reports"].includes(state.page)) return;
  try {
    const [docs, returns] = await Promise.all([api("/api/docs"), api("/api/returns")]);
    const next = JSON.stringify([docs.docs.map((d) => [d.id, d.status]), returns.waiting.map((r) => [r.id, r.status])]);
    if (!signature) signature = next; // the first look: the page already shows this
    else if (next !== signature) { signature = next; await refresh(); }
  } catch { /* the next tick tries again */ }
}, 10000);

(async () => {
  try { await loadMe(); } catch (e) { return gate(e.message); }
  await refresh();
  // the bot's button «Создать поставку» opens the site on that screen
  const want = Number(new URLSearchParams(location.search).get("invoice"));
  if (want) { go("invoices"); newSupply(want); }
  // the bot's button «Проверить» under a recognised screenshot
  const order = Number(new URLSearchParams(location.search).get("order"));
  if (order && boss()) {
    go("transit");
    try {
      const { drafts, rates } = await api("/api/transit"), draft = drafts.find((d) => d.id === order);
      if (draft) orderForm(draft, rates, drafts); else toast("Эта заявка уже подтверждена или удалена");
    } catch (e) { toast(e.message); }
  }
  drawBanner();
  flushQueue();
})();
