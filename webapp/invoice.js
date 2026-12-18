"use strict";
// Supplies to the Uzum warehouse: the list, a new supply step by step, its date and the act.

const TASHKENT = "Asia/Tashkent";
const dayNumber = (seconds) => Math.floor((seconds + 5 * 3600) / 86400); // Tashkent has no summer time
const slotText = (seconds) => new Date(seconds * 1000).toLocaleString("ru-RU",
  { timeZone: TASHKENT, day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" });
const shortDay = (seconds) => new Date(seconds * 1000).toLocaleDateString("ru-RU", { timeZone: TASHKENT, day: "2-digit", month: "2-digit" });
const daysLeft = (seconds) => dayNumber(seconds) - dayNumber(Date.now() / 1000);
const leftText = (n) => (n === 0 ? "сегодня" : n === 1 ? "завтра" : n > 1 ? `через ${n} дн.` : "дата прошла");

const STATE_TAG = { waiting: ["Ждёт приёмки", "amber"], accepting: ["Uzum принимает", "amber"], done: ["Принята", "green"],
  short: ["Принята не полностью", "red"], canceled: ["Отменена", ""] };
const waiting = (i) => i.state === "waiting" || i.state === "accepting";
const isoDay = (text) => String(text || "").split("-").reverse().join(".");
const finishedDay = (i) => i.accepted_at || i.created || "";
function cardTitle(i) {
  if (waiting(i)) return i.slot ? slotText(i.slot) : "Дата ещё не выбрана";
  if (i.accepted_at) return `Принята ${isoDay(i.accepted_at)}`;
  return i.created ? `Создана ${isoDay(i.created)}` : STATE_TAG[i.state][0];
}

function supplyGoods(i) {
  if (!i.items.length) return h("p", { class: "sub" }, "Состав накладной ещё не загружен.");
  const box = h("details", { class: "goods" },
    h("summary", null, h("span", { class: "thumbs" }, i.items.slice(0, 4).map((x) => thumb(x.image, x.name, "thumb"))),
      h("span", null, "Товары в накладной: ", h("b", null, i.items.length))));
  box.addEventListener("toggle", () => {
    if (box.open && box.children.length < 2) {
      box.append(table(["Товар", "Штрихкод", "План", "Факт"], i.items.map((x) => [named(x.image, x.name), x.barcode, x.qty, x.accepted]), ""));
    }
  });
  return box;
}

function supplyCard(i, redraw) {
  const left = i.slot ? daysLeft(i.slot) : null;
  const soon = i.state === "waiting" && left !== null && left <= 2; // Uzum already counting: not an alarm
  const [label, color] = STATE_TAG[i.state];
  return h("div", { class: "card supply" + (soon ? " soon" : "") },
    h("div", { class: "head" }, h("b", { class: "when" }, cardTitle(i)),
      h("span", { class: "tag " + (soon ? "red" : color) }, i.state === "waiting" && left !== null ? leftText(left) : label)),
    h("p", null, atLeast("owner") ? ["🏢 ", h("b", null, i.account), " · "] : null, "🏬 ", i.shop),
    h("p", { class: "sub" }, [`Накладная №${i.number || "?"}`, label, i.stock && "📍 " + i.stock].filter(Boolean).join(" · ")),
    h("p", null, "📦 ", h("b", null, `${num(i.total)} шт`), i.accepted ? ` · принято ${num(i.accepted)}` : ""),
    supplyGoods(i),
    h("p", { class: "sub" }, i.doc_id ? `Со склада списано: отгрузка №${i.doc_id}` : i.state === "canceled" ? "" : "Со склада ещё не списано."),
    h("div", { class: "actions" },
      i.state === "waiting" ? h("button", { class: "btn", type: "button", onclick: () => dateForm(i, redraw) }, "🕒 Изменить дату") : null,
      i.state !== "canceled" ? h("button", { class: "btn", type: "button", onclick: () => download("act", i.id) }, "📄 Акт отправки") : null,
      !i.doc_id && i.state !== "canceled" ? h("button", { class: "btn primary", type: "button", onclick: () => writeOffForm(i) }, "📤 Списать со склада") : null,
      i.state === "waiting" && atLeast("senior") ? h("button", { class: "btn danger", type: "button", onclick: () => cancelForm(i, redraw) }, "✖ Отменить накладную") : null));
}

// an empty list must explain itself: one screenshot of this block is enough to find the reason
function supplyFacts(f) {
  if (!f || !f.total || !atLeast("owner")) return null;
  return h("div", { class: "card" },
    h("b", null, "Что прислал Uzum"),
    h("p", { class: "sub" }, `Версия склада: ${f.version}`),
    h("p", null, `С датой впереди: ${num(f.ahead)}. Дата прошла: ${num(f.passed)}. Без даты: ${num(f.nodate)}. Принятые и отменённые: ${num(f.other)}.`),
    ...f.newest.map((x) => h("p", { class: "sub raw" }, `№${x.number} · ${x.account} · ${x.shop} · ${x.created} · ${x.status} · ${x.raw}`)));
}

async function invoicesPage() {
  const r = await api("/api/invoices");
  const inIp = (i) => (!state.acc || i.account === state.acc) && (!state.shop || i.shop === state.shop);
  const owner = atLeast("owner");
  const group = (i) => (owner ? `${i.account} · ${i.shop}` : i.shop);
  const all = r.invoices.filter(inIp);
  const host = h("div");
  const words = () => state.invQ.trim().toLowerCase();
  const has = (v) => String(v || "").toLowerCase().includes(words());
  const goodsFound = (i) => i.items.filter((x) => has(x.name) || has(x.title) || has(x.barcode));
  const found = (i) => !words() || has(i.shop) || has(i.number) || (owner && has(i.account)) || goodsFound(i).length > 0;
  const tab = (id, label) => h("button", { type: "button", class: "btn" + (state.inv === id ? " primary" : ""),
    "aria-pressed": String(state.inv === id), onclick: () => { state.inv = id; state.invShown = 30; render(); } }, label);
  const draw = () => {
  const shown = state.invShown || 30;
  const finished = all.filter((i) => !waiting(i) && found(i)).sort((a, b) => finishedDay(b).localeCompare(finishedDay(a)));
  const queue = open.filter(found);
  const count = state.inv === "done" ? finished.length : queue.length;
  const card = (i) => {
    const el = supplyCard(i, render);
    const goods = words() ? goodsFound(i) : [];
    if (goods.length) el.querySelector(".actions").before(h("p", { class: "found" },
      "🔎 " + goods.slice(0, 5).map((x) => `${x.name} — ${num(x.qty)} шт`).join("; ")));
    return el;
  };
  let list;
  if (state.inv === "done") list = finished.slice(0, shown).map(card);
  else if (state.inv === "shops") {
    const groups = new Map();
    const ordered = [...queue].sort((a, b) => group(a).localeCompare(group(b), "ru"));
    for (const i of ordered.slice(0, shown)) {
      const key = group(i);
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(i);
    }
    list = [...groups]
      .flatMap(([name, items]) => [h("h2", null, name), ...items.map(card)]);
  } else list = queue.slice(0, shown).map(card);
  if (count > shown) {
    list.push(h("button", { class: "btn wide", type: "button", onclick: () => { state.invShown = shown + 30; draw(); } },
      `Показать ещё (${num(count - shown)})`));
  }
  if (words() && !list.length) host.replaceChildren(h("div", { class: "card empty" }, "Ничего не найдено."));
  else host.replaceChildren(...(list.length ? list : [h("div", { class: "card empty" },
      r.uzum?.busy ? h("p", null, "Накладные сейчас загружаются из Uzum. Первый раз это несколько минут, потом обновите страницу.") : null,
      h("p", null, !r.known ? "Накладных из Uzum ещё нет." : state.inv === "done" ? "Принятых накладных пока нет." : "Поставок с датой впереди пока нет."),
      r.known && state.inv !== "done" ? h("p", { class: "sub" }, `Всего накладных из Uzum: ${num(r.known)}. Без даты и с прошедшей датой не показываются.`) : null),
    state.inv === "done" ? null : supplyFacts(r.facts)].filter(Boolean)));
  };
  const open = all.filter(waiting).sort((a, b) => (a.slot || 9e12) - (b.slot || 9e12));
  const search = h("input", { type: "search", value: state.invQ, placeholder: "Поиск по товару или магазину",
    "aria-label": "Поиск по товару или магазину", oninput: (e) => { state.invQ = e.target.value; state.invShown = 30; draw(); } });
  const ahead = open.filter((i) => i.slot && daysLeft(i.slot) >= 0);
  const soon = ahead.filter((i) => daysLeft(i.slot) <= 4);
  draw();
  return [
    h("div", { class: "head" }, h("h1", null, "Поставки на склад")),
    ipPicker(render),
    h("div", { class: "filters" }, search),
    h("div", { class: "kpis" },
      h("div", { class: "kpi" }, h("span", null, "📅 Ближайшая"), h("strong", null, ahead.length ? shortDay(ahead[0].slot) : "—"),
        ahead.length ? h("span", null, `${leftText(daysLeft(ahead[0].slot))} · ${ahead[0].shop}`) : null),
      h("div", { class: "kpi" }, h("span", null, "🔥 В ближайшие 4 дн."), h("strong", null, num(soon.length)),
        h("span", null, `${num(soon.reduce((s, i) => s + i.total, 0))} шт`))),
    h("div", { class: "actions" }, tab("date", "По дате"), tab("shops", owner ? "По ИП и магазинам" : "По магазинам"), tab("done", "Принятые")),
    h("button", { class: "btn primary wide", type: "button", onclick: () => newSupply() }, "➕ Создать поставку в Uzum"),
    uzumLine(), // when it was loaded, what failed, and «Обновить из Uzum»
    host,
  ];
}

// ---------------------------------------------------------------- a new supply: goods, then warehouse and date
async function newSupply(wantShop) {
  let info;
  try { info = await request("/api/cabinet/shops"); } catch (e) { return toast(e.message); }
  if (!info.enabled) return openDialog("Создать поставку в Uzum", h("p", null, info.note), cabinetButton());
  if (!info.shops.length) return openDialog("Создать поставку в Uzum", h("p", null, "Магазинов пока нет. Нажмите «Обновить из Uzum»."));
  const chosen = new Map(), body = h("div"), list = h("div"), total = h("p");
  const start = info.shops.find((s) => s.shop_id === wantShop) ||
    info.shops.find((s) => (!state.acc || s.account === state.acc) && (!state.shop || s.shop === state.shop)) || info.shops[0];
  const shop = select(info.shops.map((s) => [String(s.shop_id), atLeast("owner") ? `${s.account} · ${s.shop}` : s.shop]), String(start.shop_id),
    () => { chosen.clear(); search.value = ""; openShop(); });
  const group = h("select", { onchange: () => { chosen.clear(); load(true); } });
  const groupBox = field("Габарит товаров", group);
  const search = h("input", { type: "search", placeholder: "Название, SKU, штрихкод" });
  let timer, page = 0, asked = 0;
  search.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(() => load(true), 400); });
  const count = () => {
    const pieces = [...chosen.values()].reduce((s, c) => s + c.qty, 0);
    total.textContent = `Выбрано SKU: ${chosen.size}, штук: ${num(pieces)}`;
  };
  const skuRow = (x) => {
    const had = chosen.get(x.id);
    const qty = h("input", { type: "number", min: "0", inputmode: "numeric", value: had ? had.qty : "", placeholder: "0" });
    const price = h("input", { type: "number", min: "1", inputmode: "numeric", value: had ? had.price : x.price || "" });
    const change = () => {
      const n = Math.floor(Number(qty.value));
      if (n > 0) chosen.set(x.id, { id: x.id, qty: n, price: Number(price.value), name: x.sku || x.title }); else chosen.delete(x.id);
      count();
    };
    qty.addEventListener("input", change); price.addEventListener("input", change);
    return h("div", { class: "card sku-pick" },
      h("div", { class: "what" }, thumb(x.image, x.title, "thumb"), h("div", null, h("b", null, x.sku || x.title),
        h("span", { class: "sub" }, [x.title, x.chars, x.barcode].filter(Boolean).join(" · ")),
        h("span", { class: "sub" }, [x.ours === null ? null : `у вас на складе ${num(x.ours)}`,
          x.stock === null || x.stock === undefined ? null : `на Uzum ${num(x.stock)}`,
          x.advice ? `Uzum советует ${num(x.advice)}` : null].filter(Boolean).join(" · ")))),
      h("div", { class: "line" }, field("Количество", qty), field("Цена закупки", price)));
  };
  async function load(fresh) {
    const mineAsk = ++asked;
    page = fresh ? 0 : page + 1;
    if (fresh) list.replaceChildren(h("p", { class: "sub" }, "Загружаю из кабинета Uzum…"));
    try {
      const q = new URLSearchParams({ shop: shop.value, group: group.value, q: search.value.trim(), page });
      const r = await request("/api/cabinet/skus?" + q);
      if (mineAsk !== asked) return;
      if (fresh) list.replaceChildren(); else list.lastChild?.remove();
      list.append(...r.rows.map(skuRow));
      if (fresh && !r.rows.length) list.append(h("p", { class: "sub" }, "Ничего не найдено."));
      list.append(r.more ? h("button", { class: "btn", type: "button",
        onclick: (e) => { e.target.disabled = true; load(false); } }, "Показать ещё") : h("span"));
    } catch (e) { if (mineAsk === asked) list.replaceChildren(h("div", { class: "error" }, e.message)); }
    count();
  }
  async function openShop() {
    list.replaceChildren(h("p", { class: "sub" }, "Загружаю из кабинета Uzum…"));
    group.replaceChildren(); groupBox.hidden = true;
    try {
      const { groups } = await request("/api/cabinet/groups?shop=" + shop.value);
      group.replaceChildren(...groups.map((g) => h("option", { value: g.value }, g.label)));
      groupBox.hidden = groups.length < 2;
      await load(true);
    } catch (e) {
      list.replaceChildren(h("div", { class: "error" }, e.message),
        atLeast("owner") ? submit("Проверить вход в кабинет", async () => {
          const r = await api("/api/cabinet/check", {});
          toast(r.results.map((x) => `${x.login}: ${x.message}`).join("\n"));
        }, "btn") : h("span"), cabinetButton() || h("span"));
    }
  }
  const stepGoods = () => body.replaceChildren(field(atLeast("owner") ? "ИП и магазин" : "Магазин", shop), groupBox, field("Поиск товара", search), list, total,
    submit("Дальше: склад и дата", async () => {
      if (!chosen.size) throw new Error("Впишите количество хотя бы у одного товара");
      await stepDate();
    }));
  async function stepDate() {
    const items = [...chosen.values()].map((c) => ({ id: c.id, qty: c.qty, price: c.price }));
    const shopId = Number(shop.value);
    const { stocks } = await api("/api/cabinet/stocks", { shop_id: shopId, items });
    if (!stocks.length) throw new Error("Uzum не предложил ни одного склада для этих товаров");
    const stock = select(stocks.map((s) => [String(s.id), [s.title, s.address].filter(Boolean).join(", ")]), String(stocks[0].id), () => dates());
    const slot = h("select"), token = uid();
    const wh = select(state.me.warehouses.map((w) => [String(w.id), w.name]), String(state.warehouse || state.me.warehouses[0].id));
    const off = h("input", { type: "checkbox" }), fill = h("input", { type: "checkbox" });
    off.checked = true;
    const comment = h("input", { maxlength: "200", placeholder: "например, 5 коробок" });
    let askedDates = 0;
    async function dates() {
      const mine = ++askedDates;
      slot.replaceChildren(h("option", { value: "" }, "Загружаю даты…"));
      try {
        const { slots } = await api("/api/cabinet/slots", { shop_id: shopId, items, stock_id: stock.value });
        if (mine !== askedDates) return;
        slot.replaceChildren(...(slots.length ? slots.map((s) => h("option", { value: s.from }, `${s.date} ${s.time}`))
          : [h("option", { value: "" }, "Свободных дат нет")]));
      } catch (e) {
        if (mine !== askedDates) return;
        slot.replaceChildren(h("option", { value: "" }, "Даты не загрузились")); toast(e.message);
      }
    }
    body.replaceChildren(
      table(["Товар", "Штук"], [...chosen.values()].map((c) => [c.name, c.qty]), ""),
      field("Склад Uzum", stock), field("Дата и время", slot),
      h("label", { class: "check" }, off, " Сразу списать со своего склада"),
      state.me.warehouses.length > 1 ? field("С какого склада", wh) : h("span"),
      atLeast("senior") ? h("label", { class: "check" }, fill, " Товар лежит, но не внесён: внести недостающее") : h("span"),
      field("Комментарий", comment),
      h("button", { class: "btn", type: "button", onclick: stepGoods }, "← Назад к товарам"),
      submit("Создать поставку", async () => {
        if (!slot.value) throw new Error("Выберите дату");
        if (!confirm("Создать поставку в Uzum?")) return;
        const r = await api("/api/cabinet/create", { shop_id: shopId, items, stock_id: stock.value, time_from: slot.value, token,
          warehouse_id: wh.value, write_off: off.checked, add_missing: fill.checked, comment: comment.value });
        closeDialog();
        toast(r.warning || `Поставка создана: накладная №${r.number || "?"}`);
        state.inv = "date"; state.page = "invoices";
        refresh();
      }));
    await dates();
  }
  openDialog("Создать поставку в Uzum", body);
  stepGoods();
  await openShop();
}

async function dateForm(i, redraw) {
  const slot = h("select"), token = uid();
  openDialog("Изменить дату поставки", h("p", { class: "sub" }, `Накладная №${i.number}`), field("Дата и время", slot),
    submit("Изменить дату", async () => {
      if (!slot.value) throw new Error("Выберите дату");
      await api("/api/cabinet/date", { id: i.id, time_from: slot.value, token });
      closeDialog(); toast("Дата изменена"); redraw();
    }));
  slot.replaceChildren(h("option", { value: "" }, "Загружаю даты…"));
  try {
    const { slots } = await request("/api/cabinet/dates?id=" + i.id);
    slot.replaceChildren(...(slots.length ? slots.map((s) => h("option", { value: s.from }, `${s.date} ${s.time}`))
      : [h("option", { value: "" }, "Свободных дат нет")]));
  } catch (e) { slot.replaceChildren(h("option", { value: "" }, "Даты не загрузились")); toast(e.message); }
}

function cancelForm(i, redraw) {
  const fine = i.slot && i.slot - Date.now() / 1000 < 48 * 3600;
  const back = h("input", { type: "checkbox", checked: true });
  openDialog("Отменить накладную?",
    h("p", { class: "sub" }, [`Накладная №${i.number}`, atLeast("owner") && i.account, i.shop, `${num(i.total)} шт`].filter(Boolean).join(" · ")),
    h("p", { class: fine ? "error" : "sub" }, fine ? "До приёмки меньше 48 часов: Uzum назначит штраф." : "Отмена бесплатная: до приёмки больше 48 часов."),
    h("p", null, "Накладная отменится в кабинете Uzum. Вернуть её будет нельзя."),
    i.doc_id ? h("label", { class: "check" }, back, " Вернуть товар на склад") : null,
    submit("Да, отменить накладную", async () => {
      const r = await api("/api/cabinet/cancel", { id: i.id, return_goods: Boolean(i.doc_id) && back.checked, accept_fine: Boolean(fine) });
      closeDialog(); toast(r.warning || "Накладная отменена"); await refresh();
    }));
}

function writeOffForm(i) {
  const wh = select(state.me.warehouses.map((w) => [String(w.id), w.name]), String(state.warehouse || state.me.warehouses[0].id));
  const fill = h("input", { type: "checkbox" });
  openDialog("Списать со склада",
    h("p", { class: "sub" }, [`Накладная №${i.number}`, atLeast("owner") && i.account, i.shop, `${num(i.total)} шт`].filter(Boolean).join(" · ")),
    state.me.warehouses.length > 1 ? field("С какого склада", wh) : null,
    atLeast("senior") ? h("label", { class: "check" }, fill, " Товар лежит, но не внесён: внести недостающее") : null,
    submit("Списать со склада", async () => {
      await api("/api/invoices/write-off", { id: i.id, warehouse_id: wh.value, add_missing: fill.checked });
      closeDialog(); toast("Списано"); refresh();
    }));
}

// ---------------------------------------------------------------- the owner types the cabinet sign-in here
const cabinetButton = () => (atLeast("owner")
  ? h("button", { class: "btn primary", type: "button", onclick: () => cabinetLoginForm() }, "🔑 Ввести логин кабинета") : null);

async function cabinetLoginForm() {
  let saved;
  try { saved = (await request("/api/cabinet/logins")).logins; } catch (e) { return toast(e.message); }
  const login = h("input", { type: "text", autocomplete: "off", placeholder: "901234567", maxlength: "100" });
  const password = h("input", { type: "password", autocomplete: "new-password", maxlength: "200" });
  openDialog("Вход в кабинет Uzum",
    h("p", { class: "sub" }, "Нужен, чтобы создавать поставки и менять дату. Тот же логин и пароль, с которыми вы входите в seller.uzum.uz."),
    ...saved.map((x) => h("div", { class: "card actions" }, h("b", null, x.login),
      h("button", { class: "btn danger", type: "button", onclick: async () => {
        if (!confirm("Убрать этот кабинет?")) return;
        try { await api("/api/cabinet/login/remove", { id: x.id }); cabinetLoginForm(); } catch (e) { toast(e.message); }
      } }, "Убрать"))),
    field("Телефон или email", login), field("Пароль кабинета", password),
    submit("Проверить и сохранить", async () => {
      await api("/api/cabinet/login", { login: login.value, password: password.value });
      password.value = ""; toast("Вход работает, кабинет сохранён"); cabinetLoginForm();
    }));
}

// ---------------------------------------------------------------- the group with topics
async function groupForm() {
  let g;
  try { g = await request("/api/group"); } catch (e) { return toast(e.message); }
  const act = (path, done) => async () => {
    try { await api(path, {}); toast(done); groupForm(); } catch (e) { toast(e.message); }
  };
  openDialog("Группа уведомлений",
    h("p", null, g.connected ? "Группа подключена." : "Группа не подключена."),
    g.title ? h("p", null, h("b", null, g.title)) : null,
    g.error ? h("div", { class: "error" }, `Последняя ошибка Telegram: ${g.error}`) : null,
    g.topics.length ? h("ul", null, g.topics.map((name) => h("li", null, name))) : null,
    h("h2", null, "Как подключить"),
    h("ol", null, [
      "Создайте группу в Telegram и включите в ней «Темы».",
      "Добавьте бота склада в группу и сделайте администратором с правом «Управление темами».",
      "Напишите в группе /group. Бот сам создаст темы.",
    ].map((text) => h("li", null, text))),
    g.bot ? h("p", { class: "sub" }, `Бот: @${g.bot}`) : null,
    h("p", { class: "sub" }, g.acts ? "Акт новой накладной будет приходить в тему «Накладные» сам."
      : "Чтобы акт накладной приходил сам, добавьте «Вход в кабинет»."),
    g.connected ? h("div", { class: "actions" },
      h("button", { class: "btn", type: "button", onclick: act("/api/group/test", "Проверка отправлена в группу") }, "Отправить проверку"),
      h("button", { class: "btn danger", type: "button", onclick: () => {
        if (confirm("Отключить группу?")) act("/api/group/off", "Группа отключена")();
      } }, "Отключить")) : null);
}
