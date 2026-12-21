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
const REPORTS = { uzum: "Продажи Uzum", purchase: "Что заказать", movement: "Мой склад: приход и расход" };
// «сезонный»: the product is hidden in the reports until «Показать сезонные» is ticked
let showSeasonal = false;
function seasonBox(x, redraw) {
  return h("label", { class: "check", title: "Сезонный товар: не показывать в отчётах" },
    h("input", { type: "checkbox", checked: x.seasonal || null, onchange: async (e) => {
      try { await api("/api/seasonal", { id: x.id, on: e.target.checked }); x.seasonal = e.target.checked; toast(e.target.checked ? "Скрыт как сезонный" : "Снова показывается"); redraw(); }
      catch (err) { toast(err.message); }
    } }), " сезонный");
}
const ABOUT = {
  uzum: "Что лежит на Uzum и сколько продалось за 30 дней, за 60 дней и за всё время, по вашим магазинам. «За всё время» Uzum считает сам.",
  purchase: "Какие товары кончатся раньше, чем через указанное число дней, и сколько штук заказать. Считается по продажам за 30 дней. «Всего есть» = у вас + на складе Uzum + едет к вам. Числа Uzum берутся из кабинета сами, поэтому они есть, даже если вы ничего не вносили.",
  movement: "Сколько товара пришло на ваш склад и ушло с него. Появится после первых операций «Приход / расход».",
  profit: "Только ваши отгрузки не на Uzum (OLX, клиенты), у которых внесены цены. Прибыль на Uzum смотрите в Uzum-боте.",
};
const named = (image, name, note) => h("div", null, thumb(image, name, "thumb"), name, note ? h("span", { class: "sub" }, note) : null);
// one shop: every position, what ran out first, and how many to order for the chosen number of days
async function shopDialog(s) {
  const days = h("input", { type: "number", min: "1", value: state.coverDays || 45, "aria-label": "На сколько дней нужен запас" });
  const only = h("input", { type: "checkbox", checked: s.empty > 0 });
  const body = h("div");
  const draw = async () => {
    try {
      const q = new URLSearchParams({ kind: "shop", account: s.account, shop: s.shop, days: days.value || 45 });
      const r = await api("/api/report?" + q);
      const rows = r.rows.filter((x) => (!only.checked || x.ended || x.order > 0) && (showSeasonal || !x.seasonal));
      const order = rows.reduce((sum, x) => sum + x.order, 0);
      body.replaceChildren(h("p", { class: "sub" }, `${tr("Закончилось")}: ${r.rows.filter((x) => x.ended).length} · ${tr("Заказать всего, шт")}: ${num(order)}`),
        table(["Товар", "За 30 дней", "За 60 дней", "За всё время", "Есть", "Хватит, дней", "Заказать", ""],
          rows.map((x) => [named(x.image, x.title, x.card), x.sold, x.sold60, x.sold_all, x.have, x.ended ? tr("закончился") : x.left, x.order, seasonBox(x, draw)]),
          "Заказывать нечего: запаса хватает."));
    } catch (e) { body.replaceChildren(h("div", { class: "error" }, e.message)); }
  };
  const seasonal = h("input", { type: "checkbox", checked: showSeasonal || null, onchange: (e) => { showSeasonal = e.target.checked; draw(); } });
  days.addEventListener("change", draw); only.addEventListener("change", draw);
  openDialog(s.shop, field("На сколько дней нужен запас", days),
    h("label", { class: "check" }, only, " Только закончившиеся и те, что нужно заказать"),
    h("label", { class: "check" }, seasonal, " Показать сезонные"), body);
  await draw();
}

function viewSwitch(redraw) {
  return h("div", { class: "actions" }, ...[["cards", "Карточками"], ["table", "Таблицей"]].map(([id, label]) =>
    h("button", { type: "button", class: "btn" + ((state.reportView || "cards") === id ? " primary" : ""), onclick: () => { state.reportView = id; redraw(); } }, label)));
}

async function reportsPage() {
  if (!REPORTS[state.report]) state.report = "uzum";
  const kind = state.report, out = h("div");
  const from = dateInput(state.from), to = dateInput(state.to), days = h("input", { type: "number", min: "1", value: state.coverDays || 45 });
  const load = async () => {
    state.from = from.value; state.to = to.value; state.coverDays = days.value;
    try {
      const q = new URLSearchParams({ kind, from: from.value, to: to.value, days: days.value || 45 });
      const r = await api("/api/report?" + q);
      const inIp = (uz) => !picked() || (uz || []).some(mine);
      if (kind === "uzum" && picked()) {
        const keep = (x) => (!state.acc || x.account === state.acc) && (!state.shop || x.shop === state.shop);
        r.shops = r.shops.filter(keep); r.top = r.top.filter(keep);
      }
      if (kind === "uzum") out.replaceChildren(...[
        !r.shops.length ? h("div", { class: "card empty" }, "Сначала добавьте кабинет Uzum: «Ещё» → «Кабинеты Uzum».") : null,
        r.shops.length && !r.loaded ? h("div", { class: "card empty" }, "Продажи ещё не загружены. Откройте «Остатки» и нажмите «Обновить из Uzum».") : null,
        ...r.shops.map((s) => h("div", { class: "card", style: "cursor:pointer", onclick: () => shopDialog(s) }, h("div", { class: "head" }, h("b", null, s.shop),
          h("button", { class: "btn", type: "button", onclick: (e) => { e.stopPropagation(); shopDialog(s); } }, "Что закончилось и что заказать")), h("div", { class: "kpis" },
          kpiBox("Продано за 30 дней, шт", s.sold), kpiBox("Продано за 60 дней, шт", s.sold60), kpiBox("Продано за всё время, шт", s.sold_all),
          kpiBox("На складе Uzum, шт", s.fbo), kpiBox("FBS/DBS, шт", s.fbs),
          kpiBox("Позиций всего", s.skus), kpiBox("Из них закончились", s.empty, true),
          s.rev30 !== undefined ? kpiBox("Выручка за 30 дней, сум", s.rev30) : null,
          s.rev60 !== undefined ? kpiBox("Выручка за 60 дней, сум", s.rev60) : null))),
        r.top.length ? h("div", { class: "head" }, h("h2", null, "Что лучше всего продаётся"), viewSwitch(load)) : null,
        r.top.length && state.reportView === "table" ? table(["Товар", "За 30 дней", "За 60 дней", "За всё время", "Есть на Uzum", "Хватит, дней"],
          r.top.map((x) => [named(x.image, x.title, x.shop), x.sold, x.sold60, x.sold_all, x.fbo + x.fbs, x.days]), "") : null,
        ...(r.top.length && state.reportView !== "table" ? salesCards(r.top, (x) => `${x.sku}: ${tr("30 дн")} ${num(x.sold)} · ${tr("60 дн")} ${num(x.sold60)} · ` +
          `${tr("всего")} ${num(x.sold_all)} · ${tr("на Uzum")} ${num(x.fbo + x.fbs)}` + (x.days !== null ? ` · ${tr("хватит на")} ${num(x.days)} ${tr("дн.")}` : "") +
          (x.rev30 ? ` · ${num(x.rev30)} ${tr("сум")}` : "")) : [])].filter(Boolean));
      else if (kind === "movement") out.replaceChildren(table(["Товар", "Было", "Пришло", "Ушло", "Стало"],
        r.rows.map((x) => [x.name, x.start_qty, x.came, x.left_qty, x.end_qty]), "За этот период на вашем складе ничего не приходило и не уходило."));
      else if (kind === "purchase") {
        const rows = r.rows.filter((x) => inIp(x.uz) && (showSeasonal || !x.seasonal));
        const yuan = rows.reduce((s, x) => s + x.order * (x.cny || 0), 0);
        const seasonal = h("input", { type: "checkbox", checked: showSeasonal || null, onchange: (e) => { showSeasonal = e.target.checked; load(); } });
        out.replaceChildren(h("label", { class: "check" }, seasonal, " Показать сезонные"),
          atLeast("owner") ? h("p", null, h("b", null, tr("Заказ на сумму") + `: ¥${num(Math.round(yuan))}`),
            h("span", { class: "sub" }, " " + tr("по цене в Китае из «Себестоимости»; товары без цены не входят"))) : null,
          viewSwitch(load),
          state.reportView === "table" || !rows.length ? table(["Товар", "Продано за 30 дней", "У вас", "На Uzum", "Едет к вам", "Всего есть", "Хватит, дней", "Заказать", ...(atLeast("owner") ? ["Сумма, ¥"] : []), ""],
            rows.map((x) => [named(x.image, x.name, x.card), x.per_month, x.own, x.fbo, x.inbound, x.have, x.left, x.order,
              ...(atLeast("owner") ? [x.cny ? Math.round(x.order * x.cny) : "—"] : []), seasonBox(x, load)]),
            "Заказывать нечего: по продажам за 30 дней запаса хватает.")
            : h("div", null, ...salesCards(rows.map((x) => ({ ...x, shop: (x.uz && x.uz[0] && x.uz[0][1]) || tr("Без магазина"),
              group: x.card || x.name, title: x.name, sold: x.order })),
              (x) => h("span", null, h("b", null, `${tr("заказать")} ${num(x.order)} шт`), ` · ${x.name} · ${tr("продано за 30 дней")} ${num(x.per_month)} · ` +
                `${tr("есть")} ${num(x.have)} · ${tr("хватит на")} ${num(x.left)} ${tr("дн.")}` + (atLeast("owner") && x.cny ? ` · ¥${num(Math.round(x.order * x.cny))}` : ""), " ", seasonBox(x, load)), "заказать")));
      }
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
    ["uzum", "purchase"].includes(kind) ? ipPicker(render) : null,
    kind === "purchase" ? field("На сколько дней нужен запас", days)
      : kind === "uzum" ? null : h("div", { class: "row dates" }, field("С даты", from), field("По дату", to)),
    out].filter(Boolean);
}

// ---------------------------------------------------------------- cost price: owner only
const costView = { q: "", shop: "", empty: false, shown: 60 };

// profit of one piece = selling price - Uzum commission - logistics - cost price; the rest follows from it
function econ(r) {
  const stock = (r.good || 0) + (r.fbo || 0), price = r.price || 0, logi = r.logi || 0;
  const pct = r.comm_manual || r.comm_auto || 0, comm = Math.round((price * pct) / 100); // the commission follows the price
  const profit = price > 0 && r.cost > 0 ? price - comm - logi - r.cost : null;
  const perDay = (r.sold || 0) / 30;
  return { stock, price, pct, comm, src: r.comm_manual ? "manual" : pct ? r.comm_src : "", logi, profit, margin: profit === null ? null : Math.round((profit / price) * 1000) / 10,
    days: perDay > 0 && stock > 0 ? Math.round(stock / perDay) : null };
}

async function costPage() {
  const rate = await api("/api/rates");
  const list = h("div"), totals = h("div", { class: "kpis" }), byShop = h("div");
  let found = [];
  const shops = [...new Set(state.rows.flatMap((r) => r.shops || []))].sort();
  if (costView.shop && !shops.includes(costView.shop)) costView.shop = "";
  const count = () => {
    const sum = (f) => state.rows.reduce((s, r) => s + f(r), 0);
    const tile = (label, value) => h("div", { class: "kpi" }, h("span", null, label), h("strong", null, num(value)));
    const mine = sum((r) => r.good * r.cost), uzum = sum((r) => (r.fbo || 0) * r.cost);
    const gain = state.rows.map(econ).filter((e) => e.profit !== null);
    const profit = gain.reduce((s, e) => s + e.profit * e.stock, 0), income = gain.reduce((s, e) => s + e.price * e.stock, 0);
    totals.replaceChildren(tile("Мой склад, шт", sum((r) => r.good)), tile("Мой склад, сум", mine),
      tile("Uzum FBO, шт", sum((r) => r.fbo || 0)), tile("Uzum FBO, сум", uzum), tile("Всего, сум", mine + uzum),
      tile("SKU без себестоимости", state.rows.filter((r) => !r.cost).length),
      tile("Выручка со всего остатка, сум", income), tile("Прибыль со всего остатка, сум", profit),
      tile("Средняя маржа, %", income ? Math.round((profit / income) * 1000) / 10 : 0),
      tile("SKU без цены продажи", state.rows.filter((r) => r.cost && !r.price).length));
    const sums = new Map();
    const at = (name) => sums.get(name) || sums.set(name, { name, mine: 0, mineSum: 0, fbo: 0, fboSum: 0 }).get(name);
    for (const r of state.rows) {
      const names = r.shops || [];
      const own = at(names.length === 1 ? names[0] : names.length ? "Несколько магазинов" : "Без магазина");
      own.mine += r.good; own.mineSum += r.good * r.cost;
      for (const u of r.uz || []) { const s = at(u[1]); s.fbo += u[2] || 0; s.fboSum += (u[2] || 0) * r.cost; }
    }
    const rows = [...sums.values()].filter((s) => s.mine || s.fbo)
      .sort((a, b) => b.mineSum + b.fboSum - a.mineSum - a.fboSum);
    byShop.replaceChildren(h("details", { class: "card" }, h("summary", null, h("b", null, "Итоги по магазинам")),
      table(["Магазин", "Мой склад, шт", "Мой склад, сум", "Uzum FBO, шт", "Uzum FBO, сум", "Всего, сум"],
        rows.map((s) => [s.name, num(s.mine), num(s.mineSum), num(s.fbo), num(s.fboSum), num(s.mineSum + s.fboSum)]), "Пока пусто.")));
  };
  const priceRow = (r) => {
    const input = (value, label) => h("input", { type: "number", min: "0", step: "any", inputmode: "decimal", value: value || "",
      placeholder: "0", "aria-label": label + ": " + r.name });
    const cny = input(r.cost_cny, "Цена в Китае, ¥"), usd = input(r.cost_usd, "Карго за 1 шт, $"), cost = input(r.cost, "Сум");
    const stock = () => r.good + (r.fbo || 0);
    const total = h("b", null, num(stock() * r.cost));
    const parts = h("span", { class: "sub" }), gainLine = h("div", { class: "sub gain" });
    const price = input(r.price_own, "Цена продажи, сум");
    price.placeholder = r.price_uzum ? String(r.price_uzum) : "0";
    const showGain = () => {
      const e = econ(r);
      if (!e.price) return gainLine.replaceChildren(tr("Нет цены продажи: впишите её или дождитесь продаж на Uzum"));
      const note = { card: "по этой карточке", category: "по категории", manual: "ваша", uzum: "по продажам", cardapi: "из карточки Uzum" }[e.src];
      const bits = [tr(`Цена продажи ${num(e.price)}`), tr(`Комиссия ${e.pct}% = ${num(e.comm)}`) + (note ? " (" + tr(note) + ")" : ""),
        tr(`Логистика ${num(e.logi)}`)];
      if (e.profit === null) bits.push(tr("Нет себестоимости: прибыль не посчитать"));
      else bits.push(tr(`Прибыль с 1 шт ${num(e.profit)}`), tr(`Маржа ${e.margin}%`), tr(`Прибыль со всего остатка ${num(e.profit * e.stock)}`),
        e.days === null ? tr("Продаж за 30 дней нет") : tr(`Хватит на ${num(e.days)} дн.`));
      if (!e.pct) bits.push(tr("Комиссия неизвестна: впишите процент в поле «Комиссия, %»"));
      gainLine.textContent = bits.join(" · ");
    };
    const pctInput = input(r.comm_manual, "Комиссия, %");
    pctInput.placeholder = r.comm_auto ? String(r.comm_auto) : "0";
    pctInput.addEventListener("change", async () => {
      try {
        const answer = await api("/api/comm", { ids: [r.id], pct: pctInput.value });
        r.comm_manual = answer.pct; showGain(); count(); toast("Сохранено");
      } catch (e) { toast(e.message); }
    });
    showGain();
    price.addEventListener("change", async () => {
      try {
        const answer = await api("/api/price", { ids: [r.id], price: price.value });
        r.price_own = answer.price; r.price = answer.price || r.price_uzum; showGain(); count(); toast("Сохранено");
      } catch (e) { toast(e.message); }
    });
    const split = () => { parts.textContent = r.cost_cny || r.cost_usd
      ? tr(`Цена ${num(Math.round((r.cost_cny || 0) * rate.cny))} + карго ${num(Math.round((r.cost_usd || 0) * rate.usd))} сум`) : ""; };
    split();
    const save = async (rows) => {
      const typed = { cny: cny.value, usd: usd.value, cost: cost.value };
      try {
        const answer = await api("/api/cost", { ids: rows.map((x) => x.id), ...typed });
        rows.forEach((x) => Object.assign(x, { cost: answer.cost, cost_cny: Number(typed.cny) || 0, cost_usd: Number(typed.usd) || 0 }));
        if (rows.length > 1) return draw(), count(), toast("Сохранено");
        cost.value = answer.cost || ""; total.textContent = num(stock() * answer.cost); split(); showGain(); count(); toast("Сохранено");
      } catch (e) { toast(e.message); }
    };
    [cny, usd, cost].forEach((el) => el.addEventListener("change", () => {
      if (el === cost) cny.value = usd.value = ""; // typed in sum: no currency price
      save([r]);
    }));
    const same = state.rows.filter((x) => x.group === r.group);
    const cell = (label, control) => h("label", null, h("span", { class: "sub" }, label), control);
    return h("div", { class: "card costrow" }, thumb(r.image, r.name, "thumb"),
      h("div", { class: "costname" }, h("b", null, r.sku || r.name), h("span", { class: "sub" }, (r.shops || []).join(", ")),
        h("span", null, pick(r.card, r.card_uz) || r.name)),
      h("div", { class: "costcells" }, cell("Цена в Китае, ¥", cny), cell("Карго за 1 шт, $", usd), cell("1 шт, сум", cost), cell("Цена продажи, сум", price), cell("Комиссия, %", pctInput),
        h("div", null, h("span", { class: "sub" }, `склад ${num(r.good)} · Uzum ${num(r.fbo || 0)}`), total)),
      parts, gainLine,
      same.length > 1 ? h("button", { class: "btn", type: "button", onclick: () => {
        if (confirm(`Поставить эту цену всем ${same.length} SKU карточки?`)) save(same);
      } }, `Всем ${same.length} SKU карточки`) : null);
  };
  const many = [["Цена в Китае, ¥", "cny"], ["Карго за 1 шт, $", "usd"], ["1 шт, сум", "cost"]].map(([label, key]) =>
    [key, label, h("input", { type: "number", min: "0", step: "any", inputmode: "decimal", placeholder: "0" })]);
  const batchCargo = h("input", { type: "number", min: "0", step: "any", inputmode: "decimal", placeholder: "0" });
  const batchQty = h("input", { type: "number", min: "1", step: "1", inputmode: "numeric", placeholder: "0" });
  const batchNote = h("p", { class: "sub" });
  const perPiece = () => {
    const cargo = Number(batchCargo.value), pieces = Number(batchQty.value);
    if (!(cargo > 0 && pieces > 0)) { batchNote.textContent = ""; return; }
    const one = Math.round((cargo / pieces) * 10000) / 10000;
    many[1][2].value = one;
    batchNote.textContent = tr(`Карго за 1 шт: $${one}`) + (rate.usd ? " = " + tr(`${num(Math.round(one * rate.usd))} сум`) : "");
  };
  batchCargo.addEventListener("input", perPiece); batchQty.addEventListener("input", perPiece);
  const manyButton = h("button", { class: "btn primary", type: "button", onclick: async () => {
    const typed = Object.fromEntries(many.map(([key, , el]) => [key, el.value]));
    if (!Object.values(typed).some(Number)) return toast("Впишите цену");
    if (!confirm(`Поставить эту цену всем найденным: ${found.length} SKU?`)) return;
    try {
      await api("/api/cost", { ids: found.map((r) => r.id), keep: true, ...typed });
      await refresh(); toast("Сохранено");
    } catch (e) { toast(e.message); }
  } });
  const draw = () => {
    const q = costView.q.trim().toLowerCase();
    const rows = state.rows.filter((r) => (!costView.shop || (r.shops || []).includes(costView.shop)) &&
      (!costView.empty || !r.cost) && (!q || matches(r, q))).sort((a, b) => b.good - a.good);
    found = rows;
    manyButton.textContent = tr(`Поставить всем найденным (${rows.length})`);
    manyButton.disabled = !rows.length;
    const groups = new Map();
    for (const r of rows) (groups.get(r.group) || groups.set(r.group, []).get(r.group)).push(r);
    const cards = [...groups.values()];
    const costCard = (items) => {
      const first = items[0], e = items.map(econ);
      const stock = items.reduce((s, r) => s + r.good + (r.fbo || 0), 0);
      const sum = items.reduce((s, r) => s + (r.good + (r.fbo || 0)) * (r.cost || 0), 0);
      const profits = e.filter((x) => x.profit !== null);
      const box = h("details", { class: "card costcard" }, h("summary", null, thumb(first.image, first.name, "thumb"),
        h("span", { class: "costname" }, h("b", null, pick(first.card, first.card_uz) || first.name),
          h("span", { class: "sub" }, `${(first.shops || []).join(", ")} · SKU: ${items.length} · ${tr("остаток")} ${num(stock)} шт · ${num(sum)} ${tr("сум")}`),
          h("span", { class: "chips" },
            items.some((r) => !r.cost) ? chip(tr("нет себестоимости"), "amber") : null,
            profits.length ? chip(`${tr("прибыль с 1 шт")} ${num(Math.min(...profits.map((x) => x.profit)))}…${num(Math.max(...profits.map((x) => x.profit)))}`,
              profits.some((x) => x.profit < 0) ? "red" : "green") : null,
            first.rev30 ? chip(`${tr("выручка 30 дн")} ${num(items.reduce((s, r) => s + (r.rev30 || 0), 0))}`, "blue") : null,
            first.rev60 ? chip(`${tr("60 дн")} ${num(items.reduce((s, r) => s + (r.rev60 || 0), 0))}`) : null))));
      let filled = false;
      box.addEventListener("toggle", () => { if (box.open && !filled) { filled = true; box.append(...items.map(priceRow)); } });
      if (cards.length === 1) { box.open = true; filled = true; box.append(...items.map(priceRow)); }
      return box;
    };
    list.replaceChildren(...[...cards.slice(0, costView.shown).map(costCard),
      cards.length > costView.shown ? h("button", { class: "btn wide", type: "button",
        onclick: () => { costView.shown += 60; draw(); } }, `Показать ещё (${num(cards.length - costView.shown)})`) : null,
      rows.length ? null : h("div", { class: "card empty" }, "Ничего не найдено.")].filter(Boolean));
  };
  const reset = () => { costView.shown = 60; draw(); };
  const search = h("input", { type: "search", value: costView.q, placeholder: "Поиск по товару или магазину",
    "aria-label": "Поиск по товару или магазину", oninput: (e) => { costView.q = e.target.value; reset(); } });
  const shop = select([["", "Все магазины"], ...shops.map((s) => [s, s])], costView.shop, () => { costView.shop = shop.value; reset(); });
  const empty = h("input", { type: "checkbox", checked: costView.empty || null, onchange: (e) => { costView.empty = e.target.checked; reset(); } });
  const cnyRate = h("input", { type: "number", min: "0", step: "any", inputmode: "decimal", value: rate.cny || "" });
  const usdRate = h("input", { type: "number", min: "0", step: "any", inputmode: "decimal", value: rate.usd || "" });
  count(); draw();
  const tabs = h("div", { class: "actions" }, ...[["cost", "Себестоимость"], ["unit", "Юнит-экономика"]].map(([id, label]) =>
    h("button", { type: "button", class: "btn" + ((costView.tab || "cost") === id ? " primary" : ""), onclick: () => { costView.tab = id; render(); } }, label)));
  if (costView.tab === "unit") return [h("div", { class: "head" }, h("h1", null, "Себестоимость")), tabs, unitEconomics(rate)];
  return [h("div", { class: "head" }, h("h1", null, "Себестоимость"), h("div", { class: "actions" },
      h("button", { class: "btn", type: "button", onclick: () => { toast("Готовлю таблицу, подождите до 30 секунд"); download("cost"); } }, "⬇ Скачать таблицу Excel"),
      h("button", { class: "btn", type: "button", onclick: () => importForm(true) }, "⬆ Загрузить таблицу"))),
    h("div", { class: "card" }, h("b", null, "Курс в сумах"), h("div", { class: "row dates" }, field("1 юань ¥", cnyRate), field("1 доллар $", usdRate)),
      h("p", { class: "sub" }, "Себестоимость 1 штуки = цена в Китае (юани по курсу) плюс карго за штуку (доллары по курсу). Изменили курс и сохранили: все себестоимости пересчитаются."),
      submit("Сохранить курс", async () => {
        await api("/api/rates", { cny: cnyRate.value, usd: usdRate.value });
        toast("Курс сохранён"); await refresh();
      })),
    tabs,
    totals,
    byShop,
    h("div", { class: "filters" }, search, shop, h("label", { class: "check" }, empty, " Только без себестоимости")),
    list];
}

// ---------------------------------------------------------------- unit economics: general formulas, for own and for new goods
// profit = price - purchase - cargo - commission - logistics - fulfilment - storage - ads - tax - payout fee
function unitEconomics(rate) {
  const saved = stored("sklad-unit", {});
  const fields = [
    ["price", "Цена продажи, сум"], ["cny", "Закупка в Китае, ¥ за 1 шт"], ["cost", "или закупка в сумах за 1 шт"],
    ["cargo", "Карго за 1 шт, $"], ["comm", "Комиссия Uzum, %"], ["liters", "Объём 1 шт, литров"],
    ["per_liter", "Логистика за 1 литр, сум"], ["logi", "или логистика за 1 шт, сум"], ["ff", "Фулфилмент / упаковка за 1 шт, сум"],
    ["storage", "Хранение за 1 шт, сум"], ["ads", "Реклама, % от цены"], ["tax", "Налог, % от цены"], ["payout", "Вывод денег, % от цены"]];
  const keep = ["comm", "per_liter", "ff", "ads", "tax", "payout"]; // the same for most goods: remembered on this device
  const inputs = Object.fromEntries(fields.map(([key, label]) => [key, h("input", { type: "number", min: "0", step: "any", inputmode: "decimal",
    placeholder: "0", value: keep.includes(key) && saved[key] ? saved[key] : "", "aria-label": label })]));
  const out = h("div", { class: "kpis" }), lines = h("div", { class: "sub" });
  const val = (key) => Number(inputs[key].value) || 0;
  const calc = () => {
    store("sklad-unit", Object.fromEntries(keep.map((k) => [k, inputs[k].value])));
    const price = val("price");
    const buy = val("cost") || Math.round(val("cny") * (rate.cny || 0));
    const cargo = Math.round(val("cargo") * (rate.usd || 0));
    const logi = val("logi") || Math.round(val("liters") * val("per_liter"));
    const pct = val("comm") + val("ads") + val("tax") + val("payout");
    const fixed = buy + cargo + logi + val("ff") + val("storage");
    const byPct = Math.round((price * pct) / 100);
    const profit = price - fixed - byPct;
    const tile = (label, value, bad) => h("div", { class: "kpi" + (bad ? " bad" : "") }, h("span", null, tr(label)), h("strong", null, value));
    const even = pct < 100 ? Math.ceil(fixed / (1 - pct / 100)) : null;
    out.replaceChildren(
      tile("Прибыль с 1 шт, сум", num(profit), profit < 0),
      tile("Маржа, %", price ? (Math.round((profit / price) * 1000) / 10) : "—", profit < 0),
      tile("ROI, %", buy + cargo ? Math.round((profit / (buy + cargo)) * 1000) / 10 : "—", profit < 0),
      tile("Точка безубыточности, сум", even === null ? "—" : num(even)),
      tile("Цена для маржи 30%, сум", pct < 70 ? num(Math.ceil(fixed / (1 - (pct + 30) / 100))) : "—"));
    lines.textContent = [`${tr("Закупка")} ${num(buy)}`, `${tr("карго")} ${num(cargo)}`, `${tr("логистика")} ${num(logi)}`,
      `${tr("фулфилмент")} ${num(val("ff"))}`, `${tr("хранение")} ${num(val("storage"))}`,
      `${tr("комиссия")} ${num(Math.round((price * val("comm")) / 100))}`, `${tr("реклама")} ${num(Math.round((price * val("ads")) / 100))}`,
      `${tr("налог")} ${num(Math.round((price * val("tax")) / 100))}`, `${tr("вывод")} ${num(Math.round((price * val("payout")) / 100))}`].join(" · ");
  };
  Object.values(inputs).forEach((el) => el.addEventListener("input", calc));
  // fill from one of our goods: its price, cost and the commission of its Uzum card
  const own = state.rows.filter((r) => r.price || r.cost);
  const from = searchPick(own.map((r) => [String(r.id), `${r.sku || r.name} · ${(r.shops || []).join(", ")}`]), "", (id) => {
    const r = own.find((x) => String(x.id) === id);
    if (!r) return;
    const e = econ(r);
    inputs.price.value = e.price || ""; inputs.cost.value = r.cost || ""; inputs.cny.value = ""; inputs.cargo.value = "";
    inputs.comm.value = e.pct || ""; inputs.logi.value = e.logi || "";
    calc();
  }, "Взять данные товара");
  calc();
  return h("div", null,
    h("p", { class: "sub" }, "Посчитайте товар до закупки или проверьте свой. Формулы общие: прибыль = цена − закупка − карго − логистика − фулфилмент − хранение − комиссия − реклама − налог − вывод. Курс берётся из «Себестоимости». Проценты комиссии, налога, рекламы и вывода запоминаются на этом устройстве."),
    own.length ? h("div", { class: "card" }, h("b", null, tr("Свой товар")), from) : null,
    h("div", { class: "card" }, h("div", { class: "grid2" }, fields.map(([key, label]) => field(label, inputs[key])))),
    out, lines);
}

// reports as cards: shop → Uzum card → its SKUs
function salesCards(items, line, label = "за 30 дней") {
  const shops = new Map();
  for (const x of items) {
    const shop = shops.get(x.shop) || shops.set(x.shop, new Map()).get(x.shop);
    (shop.get(x.group) || shop.set(x.group, []).get(x.group)).push(x);
  }
  return [...shops].flatMap(([shop, groups]) => [h("h2", null, shop), h("div", { class: "cards" }, [...groups.values()].map((skus) => {
    const first = skus[0], sold = skus.reduce((s, x) => s + (x.sold || 0), 0);
    const rev = skus.reduce((s, x) => s + (x.rev30 || 0), 0);
    return h("details", { class: "card costcard" }, h("summary", null, thumb(first.image, first.card || first.title, "thumb"),
      h("span", { class: "costname" }, h("b", null, first.card || first.title),
        h("span", { class: "chips" }, chip(`${tr(label)} ${num(sold)} шт`, sold ? "green" : ""),
          rev ? chip(`${num(rev)} ${tr("сум")}`, "blue") : null, skus.length > 1 ? chip(`SKU: ${skus.length}`) : null))),
      h("ul", null, skus.map((x) => h("li", null, line(x)))));
  }))]);
}

// ---------------------------------------------------------------- labels, like in the Uzum cabinet
// thermal rolls print one label per page; sheet sizes are laid out on A4 in cols x rows
const LABEL_SIZES = {
  "43x25": { w: 43, h: 25 }, "30x20": { w: 30, h: 20 }, "58x40": { w: 58, h: 40 },
  "a4-70x37": { w: 70, h: 37, cols: 3, rows: 8 }, "a4-48x25": { w: 48.5, h: 25.4, cols: 4, rows: 11 },
  "a4-38x21": { w: 38, h: 21.2, cols: 5, rows: 13 } };
const sizeName = (s) => `${s.w} × ${s.h} мм`;
const sticker = { shop: "", q: "", size: LABEL_SIZES[stored("sklad-label-size", "")] ? stored("sklad-label-size", "") : "43x25", qty: new Map(), batch: stored("sklad-labels", null) };

function keepBatch(batch) { sticker.batch = batch; store("sklad-labels", batch); }
function qrSvg(rows) {
  const ns = "http://www.w3.org/2000/svg", svg = document.createElementNS(ns, "svg"), path = document.createElementNS(ns, "path");
  svg.setAttribute("viewBox", `0 0 ${rows.length} ${rows.length}`);
  svg.setAttribute("shape-rendering", "crispEdges");
  path.setAttribute("d", rows.map((row, y) => [...row].map((dot, x) => dot === "1" ? `M${x} ${y}h1v1h-1z` : "").join("")).join(""));
  svg.append(path);
  return svg;
}
// SKU name on the left, QR in the middle, the number on the right with its last five digits large
function uzumLabel(item, size) {
  const k = Math.min(size.w / 43, size.h / 25); // everything is drawn for 43 x 25 and scaled from it
  const style = `--k:${k.toFixed(3)};width:${size.w}mm;height:${size.cols ? size.h : size.h - 0.4}mm`;
  return h("div", { class: "sticker", style }, h("div", { class: "side" + (item.code.length > 34 ? " long" : "") }, item.code), qrSvg(item.qr),
    h("div", { class: "side" }, item.barcode.slice(0, -5), h("b", null, item.barcode.slice(-5))));
}
function labelPages(chosen, key, make = uzumLabel, sizes = LABEL_SIZES) {
  const size = sizes[key];
  const labels = chosen.flatMap(([item, count]) => Array.from({ length: count }, () => make(item, size)));
  if (!size.cols) return [h("style", null, `@page{size:${size.w}mm ${size.h}mm;margin:0}`), ...labels];
  const top = Math.max((297 - size.rows * size.h) / 2, 0), left = Math.max((210 - size.cols * size.w) / 2, 0);
  const sheet = `padding:${top}mm 0 0 ${left}mm;grid-template-columns:repeat(${size.cols},${size.w}mm);grid-auto-rows:${size.h}mm`;
  const each = size.cols * size.rows;
  return [h("style", null, "@page{size:A4;margin:0}"), ...Array.from({ length: Math.ceil(labels.length / each) },
    (_, n) => h("div", { class: "sheet", style: sheet }, ...labels.slice(n * each, (n + 1) * each)))];
}

function printLabels(chosen) {
  const batch = sticker.batch || { key: uid(), lines: {} };
  for (const [item, count] of chosen) {
    const before = batch.lines[item.product_id];
    const name = [pick(item.name, item.name_uz), pick(item.variant, item.variant_uz)].filter(Boolean).join(" · ");
    batch.lines[item.product_id] = { name: before?.name || name, qty: (before?.qty || 0) + count };
  }
  keepBatch(batch);
  sticker.qty.clear();
  $("#print").replaceChildren(...labelPages(chosen, sticker.size));
  window.print();
  render();
}

function stickDialog() {
  const batch = sticker.batch;
  const warehouses = state.me.warehouses.map((w) => [String(w.id), w.name]);
  const wh = select(warehouses, state.warehouse || warehouses[0][0]);
  const inputs = Object.entries(batch.lines).map(([id, line]) => ({ id: Number(id), line,
    input: h("input", { type: "number", min: "0", inputmode: "numeric", value: line.qty, "aria-label": "Наклеено: " + line.name }) }));
  openDialog("Сколько наклеили?",
    h("p", { class: "sub" }, "Напишите, сколько наклеили на самом деле. Эти штуки добавятся в «Мой склад»."),
    h("p", { class: "sub" }, "Если эта партия уже есть в «Заданиях» как товар в пути, примите её там, иначе она посчитается дважды."),
    warehouses.length > 1 ? field("На какой склад", wh) : null,
    ...inputs.map((i) => h("div", { class: "line pair" }, h("div", null, i.line.name, h("span", { class: "sub" }, `напечатано ${i.line.qty}`)), i.input)),
    submit("Принять на склад", async () => {
      await api("/api/labels/receive", { warehouse_id: wh.value, client_key: batch.key,
        lines: inputs.map((i) => ({ product_id: i.id, qty: i.input.value || 0 })) });
      keepBatch(null); closeDialog(); toast("Товар принят на склад"); refresh();
    }));
}

async function labelsPage() {
  const { items } = await api("/api/labels");
  const shops = [...new Set(items.map((i) => i.shop).filter(Boolean))].sort();
  if (sticker.shop && !shops.includes(sticker.shop)) sticker.shop = "";
  const list = h("div", { class: "card labels" }), summary = h("b");
  const chosen = () => items.filter((i) => i.qr)
    .map((i) => [i, Math.min(Math.max(Math.floor(Number(sticker.qty.get(i.key)) || 0), 0), 3000)]).filter(([, n]) => n);
  const count = () => {
    const now = chosen();
    summary.textContent = `Выбрано: ${now.length}, этикеток: ${now.reduce((sum, [, n]) => sum + n, 0)}`;
  };
  const draw = () => {
    const q = sticker.q.trim().toLowerCase();
    const rows = items.filter((i) => (!sticker.shop || i.shop === sticker.shop) &&
      (!q || [i.name, i.name_uz, i.variant, i.variant_uz, i.code, i.barcode, i.shop || ""].some((v) => v.toLowerCase().includes(q))));
    list.replaceChildren(...rows.slice(0, 300).map((i) => h("div", { class: "lrow" }, thumb(i.image, i.name, "thumb"),
      h("div", null, pick(i.name, i.name_uz), h("span", { class: "sub" }, [pick(i.variant, i.variant_uz), sticker.shop ? "" : i.shop].filter(Boolean).join(" · "))),
      h("div", { class: "lcode" }, i.barcode || "без штрихкода", h("span", { class: "sub" }, i.code)),
      h("input", { type: "number", min: "0", max: "3000", inputmode: "numeric", placeholder: "0", value: sticker.qty.get(i.key) || "",
        disabled: i.qr ? null : "", "aria-label": "Сколько этикеток: " + i.name,
        oninput: (e) => { sticker.qty.set(i.key, e.target.value); count(); } }))),
      ...(rows.length ? [] : [h("div", { class: "empty" }, "Ничего не найдено.")]),
      ...(rows.length > 300 ? [h("div", { class: "empty" }, "Показаны первые 300: уточните поиск.")] : []));
  };
  const shop = select([["", "Все магазины"], ...shops.map((s) => [s, s])], sticker.shop, () => { sticker.shop = shop.value; draw(); });
  const search = h("input", { type: "search", value: sticker.q, placeholder: "Название, SKU, штрихкод или магазин", "aria-label": "Найти товар",
    oninput: (e) => { sticker.q = e.target.value; draw(); } });
  const sizes = (sheet) => Object.entries(LABEL_SIZES).filter(([, s]) => Boolean(s.cols) === sheet)
    .map(([key, s]) => h("option", { value: key }, sizeName(s)));
  const size = h("select", { "aria-label": "Размер этикетки", onchange: () => { sticker.size = size.value; store("sklad-label-size", size.value); } },
    h("optgroup", { label: tr("Термопринтер") }, ...sizes(false)),
    h("optgroup", { label: tr("Обычный принтер, лист A4") }, ...sizes(true)));
  size.value = sticker.size;
  const waiting = sticker.batch ? Object.values(sticker.batch.lines).reduce((sum, l) => sum + l.qty, 0) : 0;
  draw(); count();
  return [h("div", { class: "head" }, h("h1", null, "Этикетки"),
      atLeast("senior") && items.some((i) => !i.barcode) ? h("button", { class: "btn", type: "button", onclick: async () => {
        try { const r = await api("/api/barcodes", {}); toast("Присвоено штрихкодов: " + r.made); await refresh(); }
        catch (e) { toast(e.message); }
      } }, "Дать штрихкод товарам без него") : null),
    waiting ? h("div", { class: "card" }, h("b", null, `Напечатано и ещё не записано на склад: ${waiting} шт`), h("div", { class: "actions" },
      h("button", { class: "btn primary", type: "button", onclick: stickDialog }, "Записать наклеенное"),
      h("button", { class: "btn", type: "button", onclick: () => { if (confirm("Убрать напечатанное из списка без записи на склад?")) { keepBatch(null); render(); } } }, "Убрать"))) : null,
    h("div", { class: "filters" }, search, shop),
    list,
    h("div", { class: "card printbar" }, summary, size, h("button", { class: "btn primary", type: "button", onclick: () => {
      const now = chosen();
      if (!now.length) return toast("Укажите количество хотя бы у одного товара");
      if (now.reduce((sum, [, n]) => sum + n, 0) > 3000) return toast("Не больше 3000 этикеток за один раз");
      printLabels(now);
    } }, "Печатать"))];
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

// ---------------------------------------------------------------- clients of the service (owner of the main warehouse)
async function clientsBlock() {
  const { clients } = await api("/api/clients");
  const again = () => { closeDialog(); render(); };
  return h("div", { class: "card" }, h("b", null, "Клиенты сервиса"),
    h("p", { class: "sub" }, "У каждого клиента своя отдельная база: он не видит ваши данные, а вы не смешиваете их с его данными. Он сам подключает свой кабинет Uzum и сотрудников."),
    ...clients.map((c) => h("div", { class: "head" },
      h("span", null, c.name, " ", h("span", { class: "tag" + (c.active && c.linked ? " green" : "") },
        !c.active ? "отключён" : c.linked ? "Telegram привязан" : "ждёт привязки Telegram"), h("span", { class: "sub" }, ` · ${c.login || tr("ещё не зарегистрировался")}`)),
      h("span", { class: "actions" },
        h("button", { class: "btn", type: "button", onclick: async () => {
          if (!confirm(tr("Дать ссылку для нового пароля? Клиент сам придумает пароль, вы его не увидите."))) return;
          try { const r = await api("/api/clients/reset", { slug: c.slug }); clientAccess({ link: r.link }); } catch (e) { toast(e.message); }
        } }, "Сменить пароль"),
        h("button", { class: "btn", type: "button", onclick: async () => {
          try { const r = await api("/api/clients/code", { slug: c.slug }); clientAccess({ tg: r.link }); } catch (e) { toast(e.message); }
        } }, "Код для Telegram"),
        h("button", { class: "btn" + (c.active ? " danger" : ""), type: "button", onclick: async () => {
          if (c.active && !confirm(`${tr("Отключить клиента")} ${c.name}?`)) return;
          try { await api("/api/clients/active", { slug: c.slug, active: !c.active }); render(); } catch (e) { toast(e.message); }
        } }, c.active ? "Отключить" : "Включить")))),
    h("button", { class: "btn", type: "button", onclick: () => clientForm(again) }, "Добавить клиента"));
}

function clientForm(done) {
  const name = h("input", { maxlength: "60", placeholder: "например, Ахмад" });
  openDialog("Новый клиент", field("Имя клиента", name),
    h("p", { class: "sub" }, "Система даст ссылку для регистрации. Клиент сам укажет свою почту и придумает пароль: вы его не увидите. Данные клиента будут в отдельной базе."),
    submit("Создать", async () => clientAccess(await api("/api/clients", { name: name.value }))));
}

function clientAccess(r) {
  const row = (label, value) => value ? h("p", null, h("span", { class: "sub" }, tr(label) + ": "), h("code", { style: "user-select:all;word-break:break-all" }, value)) : null;
  openDialog("Данные для клиента",
    row("Ссылка для регистрации", r.link), row("Ссылка для привязки Telegram", r.tg),
    r.link ? h("p", { class: "sub" }, "Передайте ссылку клиенту. Она одноразовая и живёт 3 дня: он откроет её, укажет почту и придумает пароль. После этого он входит на сайт по почте и паролю.") : null,
    r.tg ? h("p", { class: "sub" }, "Клиент открывает ссылку в Telegram и нажимает «Запустить»: бот привязывает его к его складу.") : null,
    h("div", { class: "foot" }, h("button", { class: "btn primary", type: "button", onclick: () => { closeDialog(); render(); } }, "Готово")));
}

// ---------------------------------------------------------------- goods on the way: batches from China
function batchMoney(d) {
  if (!atLeast("owner") || !d.lines.some((l) => l.price_cny > 0)) return null;
  const yuan = d.lines.reduce((s, l) => s + l.qty * (l.price_cny || 0), 0);
  const got = d.status === "received";
  return h("div", { class: "batch" },
    table(["Товар", "Штук", "¥ за 1 шт", "¥ всего", got ? "Себестоимость 1 шт, сум" : "Без карго, сум"],
      d.lines.map((l) => [l.name, got ? (l.done_qty || 0) + (l.defect_qty || 0) : l.qty, l.price_cny || "—",
        Math.round(l.qty * (l.price_cny || 0) * 100) / 100,
        got ? l.cost || "—" : Math.round((l.price_cny || 0) * (d.rate_cny || 0))]), ""),
    h("p", { class: "sub" }, `${tr("Партия")}: ¥${num(Math.round(yuan * 100) / 100)} · ${tr("курс")} ¥ ${num(d.rate_cny || 0)}, $ ${num(d.rate_usd || 0)} · ` +
      `${tr("карго")} $${num(d.cargo_usd || 0)}`),
    h("button", { class: "btn", type: "button", onclick: () => batchForm(d) }, "Карго и курс"));
}
function batchForm(d) {
  const input = (v) => h("input", { type: "number", min: "0", step: "any", inputmode: "decimal", value: v || "" });
  const cargo = input(d.cargo_usd), cny = input(d.rate_cny), usd = input(d.rate_usd);
  openDialog(`${tr("Партия")} №${d.id}`, field("Карго за всю партию, $", cargo),
    h("div", { class: "row dates" }, field("Курс юаня, сум", cny), field("Курс доллара, сум", usd)),
    h("p", { class: "sub" }, "Себестоимость 1 шт = цена в юанях × курс + карго партии ÷ все штуки × курс доллара. Если партия уже принята, себестоимость пересчитается."),
    submit("Сохранить", async () => {
      await api("/api/batch", { id: d.id, cargo_usd: cargo.value, rate_cny: cny.value, rate_usd: usd.value });
      closeDialog(); toast("Сохранено"); refresh();
    }));
}
function batchList(pid) {
  const box = h("div");
  api("/api/batches?product=" + pid).then(({ batches }) => {
    if (!batches.length) return;
    box.replaceChildren(h("h2", null, "Партии"), table(["Партия", "Дата", "Штук", "¥ за 1 шт", "Карго 1 шт, $", "Себестоимость 1 шт, сум"],
      batches.map((b) => [`№${b.number} (${tr("поставка")} ${b.doc})`, when(b.created_at), b.status === "received" ? (b.done_qty || 0) + (b.defect_qty || 0) : b.qty,
        b.price_cny || "—", b.cargo_usd ? Math.round(b.cargo_usd * 100) / 100 : "—", b.status === "received" ? b.cost || "—" : tr("ещё в пути")]), ""));
  }).catch(() => {});
  return box;
}
function transitPage() {
  const tab = state.transitTab || "way";
  const supplies = state.docs.filter((d) => d.type === "supply");
  const way = supplies.filter((d) => ["planned", "transit"].includes(d.status)), got = supplies.filter((d) => d.status === "received");
  const list = tab === "way" ? way : got;
  const tabButton = (id, label, n) => h("button", { type: "button", class: "btn" + (tab === id ? " primary" : ""),
    onclick: () => { state.transitTab = id; render(); } }, `${tr(label)} (${n})`);
  return [h("div", { class: "head" }, h("h1", null, "Товары в пути"), h("div", { class: "actions" },
      atLeast("senior") && state.me.vision ? h("button", { class: "btn", type: "button", onclick: visionForm }, "📷 Скриншот 1688") : null,
      atLeast("senior") ? h("button", { class: "btn primary", type: "button", onclick: () => newDoc("supply") }, "➕ Новая партия") : null)),
    h("p", { class: "sub" }, "Каждая поставка из Китая = своя партия со своей ценой в юанях, курсом и карго. Когда товар приехал, нажмите «Принять товар» и впишите карго: себестоимость этой партии посчитается сама."),
    h("div", { class: "actions" }, tabButton("way", "В пути", way.length), tabButton("got", "Принятые партии", got.length)),
    list.length ? list.map((d) => { const card = docCard(d); const money = batchMoney(d); if (money) card.append(money); return card; })
      : h("div", { class: "card empty" }, tab === "way" ? "Сейчас ничего не едет." : "Принятых партий пока нет.")];
}
// a screenshot of a 1688 order: Gemini reads it, the person checks which of our SKU each line is
function visionForm() {
  const file = h("input", { type: "file", accept: "image/*" });
  openDialog("Партия по скриншоту 1688",
    h("p", { class: "sub" }, "ИИ прочитает товары, количество и цену в юанях. Потом вы проверите, какому SKU соответствует каждая строка."),
    field("Скриншот заказа", file),
    submit("Прочитать", async () => {
      if (!file.files[0]) throw new Error("Выберите скриншот");
      const form = new FormData();
      form.append("file", file.files[0]);
      const { items } = await api("/api/supply/read", form);
      visionCheck(items);
    }));
}
function guessRows(text) {
  const words = text.toLowerCase().split(/[^\p{L}\p{N}]+/u).filter((w) => w.length > 1);
  return state.rows.map((r) => {
    const hay = [r.name, r.sku, r.card, r.card_uz, r.variant, r.variant_uz, r.article].join(" ").toLowerCase();
    return [r, words.reduce((s, w) => s + (hay.includes(w) ? w.length : 0), 0)];
  }).filter(([, n]) => n > 0).sort((a, b) => b[1] - a[1]).slice(0, 12).map(([r]) => r);
}
function visionCheck(items) {
  const rows = items.map((it) => {
    const options = guessRows(it.title + " " + it.variant);
    const choose = select([["", tr("— не добавлять —")], ...options.map((r) => [String(r.id), `${r.sku || r.name}${(r.shops || []).length ? " · " + r.shops.join(", ") : ""}`])],
      options[0] ? String(options[0].id) : "");
    const qty = h("input", { type: "number", min: "1", inputmode: "numeric", value: it.qty });
    const cny = h("input", { type: "number", min: "0", step: "any", inputmode: "decimal", value: it.price_cny || "" });
    return { it, choose, qty, cny };
  });
  openDialog("Проверьте товары",
    h("p", { class: "sub" }, "Для каждой строки выберите SKU. Если нужного нет в списке, выберите «не добавлять» и добавьте его в следующем окне вручную."),
    ...rows.map((r) => h("div", { class: "card" }, h("b", null, r.it.title), r.it.variant ? h("span", { class: "sub" }, " · " + r.it.variant) : null,
      field("Наш SKU", r.choose), h("div", { class: "row dates" }, field("Штук", r.qty), field("¥ за 1 шт", r.cny)))),
    submit("Дальше", async () => {
      const preset = rows.filter((r) => r.choose.value).map((r) => ({ row: state.rows.find((x) => String(x.id) === r.choose.value), qty: r.qty.value, cny: r.cny.value }));
      if (!preset.length) throw new Error("Не выбрано ни одного SKU");
      newDoc("supply", preset);
    }));
}

// ---------------------------------------------------------------- lost goods and paid storage
async function lostPage() {
  const r = await api("/api/lost");
  const tab = state.lostTab || "lost";
  const mineRow = (x) => (!state.acc || x.account === state.acc) && (!state.shop || x.shop === state.shop);
  const lost = r.lost.filter(mineRow), paid = r.paid.filter(mineRow);
  const tabButton = (id, label, n) => h("button", { type: "button", class: "btn" + (tab === id ? " primary" : ""),
    onclick: () => { state.lostTab = id; render(); } }, `${tr(label)} (${n})`);
  const byShop = (rows, card) => {
    const groups = new Map();
    for (const x of rows) (groups.get(x.shop) || groups.set(x.shop, []).get(x.shop)).push(x);
    return [...groups].flatMap(([shop, items]) => [h("h2", null, (atLeast("owner") ? items[0].account + " · " : "") + shop), ...items.map(card)]);
  };
  const lostCard = (x) => h("div", { class: "card supply soon" },
    h("div", { class: "head" }, h("b", null, x.name), h("span", { class: "tag red" }, `${tr("не хватает")} ${num(x.gap)} шт`)),
    x.card ? h("p", { class: "sub" }, x.card) : null,
    h("p", { class: "sub" }, `${tr("Принято Uzum по накладным")} ${num(x.accepted)} − ${tr("продано")} ${num(x.sold)} + ${tr("вернули покупатели")} ${num(x.returned)} − ` +
      `${tr("вернули нам")} ${num(x.back)} ≠ ${tr("сейчас на Uzum")} ${num(x.fbo)} + ${tr("в обработке")} ${num(x.pending)} + ${tr("брак")} ${num(x.defected)}`),
    x.missing ? h("p", null, h("span", { class: "tag red" }, `${tr("Uzum сам пишет: недостача")} ${num(x.missing)}`)) : null,
    x.price ? h("p", { class: "sub" }, `${tr("На сумму примерно")} ${num(x.gap * x.price)} ${tr("сум")}`) : null,
    x.proof.length ? h("details", null, h("summary", null, tr("Доказательства: накладные")), h("ul", null, x.proof.map((p) => h("li", null, p)))) : null);
  const paidCard = (x) => h("div", { class: "card" },
    h("div", { class: "head" }, h("b", null, x.name), h("span", { class: "tag red" }, `💰 ${num(x.amount)} ${tr("сум")}`)),
    x.card ? h("p", { class: "sub" }, x.card) : null,
    h("p", { class: "sub" }, `${tr("На Uzum")} ${num(x.fbo)} шт · ${tr("продано за 30 дней")} ${num(x.sold30)} · ${tr("цена хранения 1 шт")} ${num(x.price)} ${tr("сум")}`),
    x.day ? h("p", null, `≈ ${num(x.day)} ${tr("сум в день")} · ≈ ${num(x.month)} ${tr("сум в месяц")}`) : null);
  return [h("div", { class: "head" }, h("h1", null, "Потеряшки")), ipPicker(render),
    h("div", { class: "actions" }, tabButton("lost", "Потеряшки", lost.length), tabButton("paid", "Платное хранение", paid.length)),
    h("p", { class: "sub" }, tab === "lost"
      ? "Товар, который должен быть у Uzum, но его нет. Счёт: принято по накладным − продано + вернули покупатели − вернули нам, против того, что Uzum показывает сейчас. Верно, если все накладные этого товара загружены в программу. Номера накладных — доказательство для запроса в поддержку Uzum."
      : "SKU на платном хранении Uzum, сначала самые дорогие. Сумма — как её даёт Uzum; «в день» и «в месяц» — оценка: цена хранения 1 шт × штук на Uzum."),
    ...(tab === "lost" ? (lost.length ? byShop(lost, lostCard) : [h("div", { class: "card empty" }, "Расхождений не найдено.")])
      : (paid.length ? byShop(paid, paidCard) : [h("div", { class: "card empty" }, "Платного хранения сейчас нет.")]))];
}
