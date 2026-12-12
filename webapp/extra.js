"use strict";
// Money, reports, labels, photos, Uzum FBS and work without internet. Uses the helpers of app.js.

// ---------------------------------------------------------------- without internet
const CACHE = "sklad-get:";
const QUEUE = "sklad-queue";
const stored = (key, fallback) => { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; } };
const store = (key, value) => { try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* full or forbidden */ } };
const OFFLINE_KINDS = ["supply", "ship", "return", "transfer", "writeoff"]; // a count must be compared with live stock

function forgetCache() {
  try { Object.keys(localStorage).filter((k) => k.startsWith(CACHE)).forEach((k) => localStorage.removeItem(k)); } catch { /* ignore */ }
}
function setOffline(value) {
  if (state.offline === value) return;
  state.offline = value;
  drawBanner();
}
function drawBanner() {
  const waiting = stored(QUEUE, []).length;
  const failed = stored(QUEUE + "-failed", []);
  const parts = [];
  if (state.offline) parts.push(h("span", null, "Нет интернета: показаны последние загруженные данные."));
  if (waiting) parts.push(h("span", null, ` Ждут отправки: ${waiting}.`));
  if (failed.length) parts.push(h("span", null, " Не приняты сервером: " + failed.join("; ") + " "),
    h("button", { class: "btn", type: "button", onclick: () => { store(QUEUE + "-failed", []); drawBanner(); } }, "Понятно"));
  const bar = $("#offline");
  bar.replaceChildren(...parts);
  bar.hidden = !parts.length;
}
function enqueue(body) {
  if (!OFFLINE_KINDS.includes(body.type)) throw new Error("Для этой операции нужен интернет");
  const next = [...stored(QUEUE, []), { user: state.me.user.id, body }];
  store(QUEUE, next);
  if (stored(QUEUE, []).length !== next.length) throw new Error("Нет связи, и телефон не даёт сохранить операцию");
  drawBanner();
}
let flushing = false;
async function flushQueue() {
  if (flushing || !state.me) return;
  flushing = true;
  let sent = 0;
  try {
    for (const item of stored(QUEUE, [])) {
      if (item.user !== state.me.user.id) continue; // another person used this phone
      try { await request("/api/docs", item.body); sent += 1; }
      catch (e) {
        if (!e.status || e.status === 401 || e.status >= 500) break; // try again later
        store(QUEUE + "-failed", [...stored(QUEUE + "-failed", []), `${state.me.types[item.body.type]}: ${e.message}`]);
      }
      // the server ignores a repeated client_key, so sending twice cannot double the operation
      store(QUEUE, stored(QUEUE, []).filter((q) => q.body.client_key !== item.body.client_key));
    }
  } finally { flushing = false; drawBanner(); }
  if (sent) { toast("Отправлено операций: " + sent); refresh(); }
}
window.addEventListener("online", flushQueue);
setInterval(() => { if (stored(QUEUE, []).length) flushQueue(); }, 15000);
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});

// ---------------------------------------------------------------- small helpers
const PRICED = ["supply", "ship", "return"];
const dateInput = (value) => h("input", { type: "date", value: value || "" });
function table(head, rows, empty) {
  if (!rows.length) return h("div", { class: "card empty" }, empty);
  return h("div", { class: "table" }, h("table", null,
    h("thead", null, h("tr", null, head.map((t) => h("th", null, t)))),
    h("tbody", null, rows.map((r) => h("tr", null, r.map((v, i) => h("td", { "data-label": head[i] }, typeof v === "number" ? num(v) : v)))))));
}
const kpiBox = (label, value, warn) => h("div", { class: "kpi" + (warn && value ? " warn" : "") }, h("span", null, label), h("strong", null, num(value)));

// ---------------------------------------------------------------- money
async function moneyPage() {
  const m = await api("/api/money");
  state.money = m;
  const debt = (p) => [p.we_owe > 0 ? `мы должны ${num(p.we_owe)}` : p.we_owe < 0 ? `наша предоплата ${num(-p.we_owe)}` : "",
    p.owes_us > 0 ? `должен нам ${num(p.owes_us)}` : p.owes_us < 0 ? `его предоплата ${num(-p.owes_us)}` : ""].filter(Boolean).join(" · ") || "долгов нет";
  return [
    h("div", { class: "head" }, h("h1", null, "Деньги"), h("div", { class: "actions" },
      h("button", { class: "btn primary", type: "button", onclick: () => paymentForm("in") }, "Приход"),
      h("button", { class: "btn", type: "button", onclick: () => paymentForm("out") }, "Расход"))),
    h("div", { class: "kpis" }, kpiBox("Приход минус расход, сум", m.balance), kpiBox("Мы должны поставщикам", m.we_owe, true), kpiBox("Клиенты должны нам", m.owes_us, true)),
    h("p", { class: "sub" }, "Долг считается, когда в «Истории» у поставки или отгрузки нажаты «Цены» и выбран контрагент."),
    h("div", { class: "head" }, h("h2", null, "Контрагенты"), h("button", { class: "btn", type: "button", onclick: () => partnerForm() }, "Добавить")),
    m.partners.length ? m.partners.map((p) => h("div", { class: "card head" },
      h("div", null, h("b", null, p.name), h("span", { class: "sub" }, [m.kinds[p.kind], p.phone, debt(p)].filter(Boolean).join(" · "))),
      h("button", { class: "btn", type: "button", onclick: () => partnerForm(p) }, "Изменить"))) : h("div", { class: "card empty" }, "Контрагентов пока нет."),
    h("h2", null, "Платежи"),
    m.payments.length ? m.payments.map((y) => h("div", { class: "card head" },
      h("div", null, h("b", null, (y.direction === "in" ? "+" : "−") + num(y.amount) + " сум"),
        h("span", { class: "sub" }, [y.day, y.category, y.partner, y.note].filter(Boolean).join(" · "))),
      h("button", { class: "btn danger", type: "button", onclick: async () => {
        if (!confirm(`Удалить платёж ${y.amount} сум за ${y.day}?`)) return;
        try { await api("/api/payment/delete", { id: y.id }); } catch (e) { toast(e.message); }
        render();
      } }, "Удалить"))) : h("div", { class: "card empty" }, "Платежей пока нет."),
  ];
}
function paymentForm(direction) {
  const m = state.money, key = uid();
  const category = select(m[direction].map((c) => [c, c]), m[direction][0]);
  const partner = select([["", "—"], ...m.partners.map((p) => [String(p.id), p.name])], "");
  const amount = h("input", { type: "number", min: "1", inputmode: "numeric" });
  const day = dateInput(state.me.today), note = h("input");
  openDialog(direction === "in" ? "Приход денег" : "Расход денег", field("Статья", category), field("Контрагент", partner),
    field("Сумма, сум", amount), field("Дата", day), field("Комментарий", note),
    submit("Сохранить", async () => {
      await api("/api/payment", { direction, category: category.value, partner_id: partner.value, amount: amount.value, day: day.value, note: note.value, client_key: key });
      closeDialog(); toast("Записано"); render();
    }));
}
function partnerForm(p = {}) {
  const name = h("input", { value: p.name || "" }), phone = h("input", { value: p.phone || "", type: "tel" }), note = h("input", { value: p.note || "" });
  const kind = select(Object.entries(state.money.kinds), p.kind || "supplier");
  openDialog(p.id ? "Контрагент" : "Новый контрагент", field("Имя", name), field("Тип", kind), field("Телефон", phone), field("Комментарий", note),
    submit("Сохранить", async () => {
      await api("/api/partner", { id: p.id, name: name.value, kind: kind.value, phone: phone.value, note: note.value });
      closeDialog(); render();
    }));
}
async function priceForm(d) {
  let doc, money;
  try { [doc, money] = await Promise.all([api("/api/doc/money?id=" + d.id), api("/api/money")]); } catch (e) { return toast(e.message); }
  const partner = select([["", "—"], ...money.partners.map((p) => [String(p.id), p.name])], doc.partner_id ? String(doc.partner_id) : "");
  const inputs = doc.lines.map((l) => ({ line: l, price: h("input", { type: "number", min: "0", inputmode: "numeric",
    value: l.price || l.suggested || "", "aria-label": "Цена за штуку: " + l.name }) }));
  openDialog(`Цены: ${state.me.types[doc.type]} №${doc.id}`,
    field(doc.type === "supply" ? "Поставщик" : "Клиент", partner),
    money.partners.length ? null : h("p", { class: "sub" }, "Сначала добавьте контрагента в разделе «Деньги»."),
    h("p", { class: "sub" }, doc.type === "supply" ? "Себестоимость одной штуки, сум." : "Цена продажи одной штуки, сум."),
    ...inputs.map((i) => h("div", { class: "line pair" }, h("div", null, i.line.name, h("span", { class: "sub" }, num(i.line.qty) + " шт")), i.price)),
    submit("Сохранить цены", async () => {
      await api("/api/doc/money", { id: doc.id, partner_id: partner.value, prices: inputs.map((i) => ({ line_id: i.line.id, price: i.price.value || 0 })) });
      closeDialog(); toast("Цены сохранены"); refresh();
    }));
}

// ---------------------------------------------------------------- Uzum cabinets
async function cabinetsBlock() {
  const { cabinets } = await api("/api/uzum/accounts");
  return h("div", { class: "card" }, h("b", null, "Кабинеты Uzum"),
    cabinets.length ? cabinets.map((c) => h("div", { class: "head" },
      h("div", null, h("b", null, c.name), h("span", { class: "sub" },
        `магазинов: ${c.shops.length}` + (c.shops.length ? " — " + c.shops.join(", ") : "") + (c.fixed ? " · из настроек сервера" : ""))),
      c.fixed ? null : h("button", { class: "btn danger", type: "button", onclick: async () => {
        if (!confirm(`Убрать кабинет «${c.name}»? Его остатки Uzum пропадут из списка, товары склада останутся.`)) return;
        try { await api("/api/uzum/accounts/delete", { name: c.name }); await loadMe(); } catch (e) { toast(e.message); }
        refresh();
      } }, "Убрать"))) : h("p", { class: "sub" }, "Пока ничего не подключено."),
    h("button", { class: "btn primary", type: "button", onclick: cabinetForm }, "Добавить кабинет"));
}
function cabinetForm() {
  const name = h("input", { placeholder: "например, ИП Алиев" });
  const key = h("input", { type: "password", autocomplete: "off" });
  openDialog("Новый кабинет Uzum", field("Название", name), field("API-ключ", key),
    h("p", { class: "sub" }, "Где взять: seller.uzum.uz → Настройки → «Ключи API». Ключ хранится на вашем сервере и обратно не показывается."),
    submit("Добавить", async () => {
      const r = await api("/api/uzum/accounts", { name: name.value, key: key.value });
      key.value = "";
      await loadMe(); closeDialog(); toast(`Магазинов: ${r.shops.length}. Остатки загружаются, это несколько минут.`); refresh();
    }));
}

// ---------------------------------------------------------------- reports
const REPORTS = { uzum: "Продажи Uzum", purchase: "Что заказать", movement: "Мой склад: приход и расход", profit: "Прибыль не с Uzum" };
const ABOUT = {
  uzum: "Что лежит на Uzum и что продалось за последние 30 дней, по вашим магазинам.",
  purchase: "Какие товары кончатся раньше, чем через указанное число дней, и сколько штук заказать. Считается по продажам за 30 дней.",
  movement: "Сколько товара пришло на ваш склад и ушло с него. Появится после первых операций «Приход / расход».",
  profit: "Только ваши отгрузки не на Uzum (OLX, клиенты), у которых внесены цены. Прибыль на Uzum смотрите в Uzum-боте.",
};
const named = (image, name, note) => h("div", null, thumb(image, name, "thumb"), name, note ? h("span", { class: "sub" }, note) : null);
async function reportsPage() {
  if (!state.report || (state.report === "profit" && !atLeast("owner"))) state.report = "uzum";
  const kind = state.report, out = h("div");
  const from = dateInput(state.from), to = dateInput(state.to), days = h("input", { type: "number", min: "1", value: state.coverDays || 45 });
  const load = async () => {
    state.from = from.value; state.to = to.value; state.coverDays = days.value;
    try {
      const q = new URLSearchParams({ kind, from: from.value, to: to.value, days: days.value || 45 });
      const r = await api("/api/report?" + q);
      if (kind === "uzum") out.replaceChildren(...[
        !r.shops.length ? h("div", { class: "card empty" }, "Сначала добавьте кабинет Uzum: «Ещё» → «Кабинеты Uzum».") : null,
        r.shops.length && !r.loaded ? h("div", { class: "card empty" }, "Продажи ещё не загружены. Откройте «Остатки» и нажмите «Обновить из Uzum».") : null,
        ...r.shops.map((s) => h("div", { class: "card" }, h("b", null, s.shop), h("div", { class: "kpis" },
          kpiBox("Продано за 30 дней, шт", s.sold), kpiBox("На складе Uzum, шт", s.fbo), kpiBox("FBS/DBS, шт", s.fbs),
          kpiBox("Позиций всего", s.skus), kpiBox("Из них закончились", s.empty, true)))),
        r.top.length ? h("h2", null, "Что лучше всего продаётся") : null,
        r.top.length ? table(["Товар", "Продано за 30 дней", "Есть на Uzum", "Хватит, дней"],
          r.top.map((x) => [named(x.image, x.title, x.shop), x.sold, x.fbo + x.fbs, x.days]), "") : null].filter(Boolean));
      else if (kind === "movement") out.replaceChildren(table(["Товар", "Было", "Пришло", "Ушло", "Стало"],
        r.rows.map((x) => [x.name, x.start_qty, x.came, x.left_qty, x.end_qty]), "За этот период на вашем складе ничего не приходило и не уходило."));
      else if (kind === "purchase") out.replaceChildren(table(["Товар", "Продано за 30 дней", "Есть и едет", "Заказать"],
        r.rows.map((x) => [named(x.image, x.name), x.per_month, x.have, x.order]),
        "Заказывать нечего: по продажам за 30 дней запаса хватает."));
      else out.replaceChildren(...[
        h("div", { class: "kpis" }, kpiBox("Выручка", r.revenue), kpiBox("Себестоимость", r.cost),
          kpiBox("Расходы", r.expenses.reduce((s, e) => s + e.amount, 0)), kpiBox("Прибыль", r.profit)),
        table(["Товар", "Штук", "Выручка", "Себестоимость", "Прибыль"], r.rows.map((x) => [x.name, x.qty, x.revenue, x.cost, x.profit]), "Продаж с ценами за период нет."),
        r.expenses.length ? table(["Расход", "Сумма"], r.expenses.map((e) => [e.category, e.amount]), "") : null].filter(Boolean));
    } catch (e) { out.replaceChildren(h("div", { class: "error" }, e.message)); }
  };
  [from, to, days].forEach((el) => el.addEventListener("change", load));
  const tabs = Object.entries(REPORTS).filter(([id]) => id !== "profit" || atLeast("owner"))
    .map(([id, label]) => h("button", { type: "button", class: "btn" + (id === kind ? " primary" : ""), onclick: () => { state.report = id; render(); } }, label));
  await load();
  return [h("div", { class: "head" }, h("h1", null, "Отчёты")), h("div", { class: "actions" }, tabs),
    h("p", { class: "sub" }, ABOUT[kind]),
    kind === "purchase" ? field("На сколько дней нужен запас", days)
      : kind === "uzum" ? null : h("div", { class: "row dates" }, field("С даты", from), field("По дату", to)),
    out].filter(Boolean);
}

// ---------------------------------------------------------------- barcode labels (Code 128, set B)
const BARS = ("212222 222122 222221 121223 121322 131222 122213 122312 132212 221213 221312 231212 112232 122132 122231 113222 123122 123221 " +
  "223211 221132 221231 213212 223112 312131 311222 321122 321221 312212 322112 322211 212123 212321 232121 111323 131123 131321 112313 " +
  "132113 132311 211313 231113 231311 112133 112331 132131 113123 113321 133121 313121 211331 231131 213113 213311 213131 311123 311321 " +
  "331121 312113 312311 332111 314111 221411 431111 111224 111422 121124 121421 141122 141221 112214 112412 122114 122411 142112 142211 " +
  "241211 221114 413111 241112 134111 111242 121142 121241 114212 124112 124211 411212 421112 421211 212141 214121 412121 111143 111341 " +
  "131141 114113 114311 411113 411311 113141 114131 311141 411131 211412 211214 211232 2331112").split(" ");
function code128(text) {
  if (!/^[ -~]{1,40}$/.test(text)) return null;
  const values = [104, ...[...text].map((c) => c.charCodeAt(0) - 32)];
  values.push(values.reduce((sum, v, i) => sum + v * (i || 1), 0) % 103, 106);
  return values.map((v) => BARS[v]).join("");
}
function barcodeSvg(text) {
  const widths = code128(text);
  if (!widths) return null;
  const NS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(NS, "svg");
  let x = 10;
  [...widths].forEach((w, i) => {
    if (i % 2 === 0) {
      const bar = document.createElementNS(NS, "rect");
      for (const [k, v] of [["x", x], ["y", 0], ["width", w], ["height", 40]]) bar.setAttribute(k, v);
      svg.append(bar);
    }
    x += Number(w);
  });
  svg.setAttribute("viewBox", `0 0 ${x + 10} 40`);
  svg.setAttribute("preserveAspectRatio", "none");
  return svg;
}
function labelsForm() {
  const rows = state.rows.map((r) => ({ row: r, n: h("input", { type: "number", min: "0", max: "500", inputmode: "numeric", placeholder: "0", "aria-label": "Сколько этикеток: " + r.name }) }));
  openDialog("Печать этикеток",
    h("p", { class: "sub" }, "Укажите, сколько этикеток напечатать. Печатать удобнее с компьютера."),
    atLeast("senior") ? h("button", { class: "btn", type: "button", onclick: async () => {
      try { const r = await api("/api/barcodes", {}); toast("Присвоено штрихкодов: " + r.made); await refresh(); labelsForm(); }
      catch (e) { toast(e.message); }
    } }, "Дать штрихкод товарам без него") : null,
    ...rows.map((i) => h("div", { class: "line pair" }, h("div", null, i.row.name, h("span", { class: "sub" }, i.row.barcode || "без штрихкода")), i.n)),
    submit("Печатать", async () => {
      const labels = [];
      for (const { row, n } of rows) {
        const count = Math.min(Number(n.value) || 0, 500);
        if (count && !code128(row.barcode)) throw new Error("Нет подходящего штрихкода: " + row.name);
        for (let i = 0; i < count; i++) labels.push(h("div", { class: "label" }, h("div", null, row.name), barcodeSvg(row.barcode),
          h("div", null, [row.barcode, row.article].filter(Boolean).join(" · "))));
      }
      if (!labels.length) throw new Error("Укажите количество хотя бы у одного товара");
      $("#print").replaceChildren(...labels);
      closeDialog();
      window.print();
    }));
}

// ---------------------------------------------------------------- product photo and Uzum FBS
async function shrink(file) {
  const image = await createImageBitmap(file);
  const scale = Math.min(1, 900 / Math.max(image.width, image.height));
  const canvas = h("canvas", { width: Math.round(image.width * scale), height: Math.round(image.height * scale) });
  canvas.getContext("2d").drawImage(image, 0, 0, canvas.width, canvas.height);
  return new Promise((ok) => canvas.toBlob(ok, "image/jpeg", 0.85));
}
function photoBlock(p, image) {
  const src = p.photo ? "/photo/" + p.photo : image;
  const file = h("input", { type: "file", accept: "image/*", hidden: true, onchange: async () => {
    if (!file.files[0]) return;
    try {
      const form = new FormData();
      form.append("product_id", p.id);
      form.append("file", await shrink(file.files[0]), "photo.jpg");
      await api("/api/photo", form);
      toast("Фото сохранено"); await refresh(); productDialog(p.id);
    } catch (e) { toast(e.message || "Не удалось прочитать фото"); }
  } });
  return h("div", null, src ? h("img", { class: "photo", src, alt: p.name }) : null,
    atLeast("senior") ? h("button", { class: "btn", type: "button", onclick: () => file.click() }, src ? "Заменить фото" : "Добавить фото") : null, file);
}
function fbsForm(p, u) {
  const amount = h("input", { type: "number", min: "0", inputmode: "numeric", value: u.fbs });
  openDialog("Остаток FBS/DBS в Uzum", h("p", null, `${p.name} · ${u.shop} · SKU ${u.sku_id}`),
    h("p", { class: "sub" }, `Сейчас в Uzum: ${num(u.fbs)}. Изменение сразу попадёт в кабинет продавца.`),
    field("Новое количество", amount),
    submit("Изменить в Uzum", async () => {
      if (amount.value === "") throw new Error("Укажите количество");
      if (!confirm(`Изменить в кабинете Uzum: было ${u.fbs}, станет ${amount.value}?`)) return;
      await api("/api/uzum/fbs", { sku_id: u.sku_id, amount: amount.value });
      toast("Изменено в Uzum"); await refresh(); productDialog(p.id);
    }));
}
