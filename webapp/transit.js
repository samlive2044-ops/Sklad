"use strict";
// Goods on the way from China: orders read from a screenshot, batches in transit, their arrival and their cost.

const boss = () => ["owner", "manager"].includes(role()); // yuan, rates and cargo are for these two
const shortDate = (iso) => (iso ? iso.split("-").reverse().join(".") : "—");
const decimal = (value, placeholder = "0") => h("input", { type: "number", min: "0", step: "any", inputmode: "decimal", value: value || "", placeholder });
const whole = (value, label) => h("input", { type: "number", min: "0", inputmode: "numeric", value: value ?? "", placeholder: "0", "aria-label": label });
const cardOf = (d) => pick(d.title, d.title_uz) || (d.lines[0] || {}).name || "";
const ordered = (d) => d.lines.reduce((s, l) => s + l.qty, 0);
const arrivedCount = (d) => d.lines.reduce((s, l) => s + (l.done_qty || 0) + (l.defect_qty || 0), 0);
const round2 = (n) => Math.round(n * 100) / 100;
// the colours and sizes of the same card, also those that were not ordered
function siblings(d) {
  const first = state.rows.find((r) => d.lines.some((l) => l.product_id === r.id));
  const had = new Set(d.lines.map((l) => l.product_id));
  return first ? state.rows.filter((r) => r.group === first.group && !had.has(r.id)) : [];
}

// a small photo of exactly this colour; a tap opens it large above the window that is being filled in
function bigPhoto(src, name) {
  const box = h("dialog", { class: "bigphoto", "aria-label": name || "", onclick: () => box.close() }, h("button", { class: "close", type: "button", "aria-label": "Закрыть" }, "✕"),
    h("img", { src, alt: name || "" }), h("p", null, name || ""));
  box.addEventListener("close", () => box.remove());
  document.body.append(box); box.showModal();
}
const photo = (src, name) => (src ? h("button", { type: "button", class: "photobtn", title: "Открыть фото", "aria-label": `${tr("Открыть фото")}: ${name || ""}`,
  onclick: () => bigPhoto(src, name) }, thumb(src, name, "thumb")) : thumb("", name, "thumb"));
const rowOf = (id) => state.rows.find((r) => r.id === id) || {};
const linePhoto = (l) => l.image || rowOf(l.product_id).image;

// what one piece costs, counted while the person types: the same formula as on the server
function costPreview(read) {
  const box = h("div", { class: "costline", "aria-live": "polite" });
  const draw = () => {
    const { pieces, cny, rate, cargo, usd } = read(), parts = [];
    if (pieces && cny) parts.push(`${num(cny)} ¥ ÷ ${num(pieces)} = ${num(round2(cny / pieces))} ¥` + (rate ? ` × ${num(rate)} = ${num(Math.round((cny / pieces) * rate))} ${tr("сум")}` : ""));
    if (pieces && cargo) parts.push(`${tr("карго")} ${num(cargo)} $ ÷ ${num(pieces)} = ${num(round2(cargo / pieces))} $` + (usd ? ` × ${num(usd)} = ${num(Math.round((cargo / pieces) * usd))} ${tr("сум")}` : ""));
    const total = pieces && cny && rate ? Math.round((cny * rate + cargo * usd) / pieces) : 0;
    box.replaceChildren(...parts.map((p) => h("span", { class: "sub" }, p)),
      total ? h("b", null, `${tr("Себестоимость 1 шт в среднем")}: ${num(total)} ${tr("сум")}`) : h("span", { class: "sub" }, "Впишите юани и курс: программа посчитает цену 1 штуки."));
  };
  return { box, draw };
}

// «¥ за 1 шт» of every colour against «Итого заплатили»: green or red at once. rows(): [{qty, yuan (input), sum (element)}]
function yuanCheck(rows, total) {
  const box = h("div", { class: "yuancheck", "aria-live": "polite" });
  const state_ = { ok: true };
  const draw = () => {
    const list = rows().map((r) => ({ ...r, n: Number(r.qty) || 0, y: Number(r.yuan.value) || 0 }));
    for (const r of list) if (r.sum) r.sum.textContent = r.n && r.y ? `${num(round2(r.n * r.y))} ¥` : "—";
    const live = list.filter((r) => r.n), pieces = live.reduce((s, r) => s + r.n, 0), counted = round2(live.reduce((s, r) => s + r.n * r.y, 0));
    const paid = Number(total.value) || 0, blank = live.filter((r) => !r.y).length, diff = round2(paid - counted);
    for (const r of list) r.yuan.placeholder = paid && pieces && !counted ? String(round2(paid / pieces)) : "0";
    state_.ok = !counted || (!blank && (!paid || Math.abs(diff) <= Math.max(1, 0.005 * Math.max(paid, counted))));
    box.className = "yuancheck " + (!counted ? "" : state_.ok ? "good" : "bad");
    if (!counted) box.replaceChildren(h("span", null, paid && pieces ? `${tr("Цены по цветам не вписаны: на каждую штуку придётся")} ${num(round2(paid / pieces))} ¥` : tr("Впишите цену за 1 штуку вместе с доставкой по Китаю.")));
    else if (state_.ok) box.replaceChildren(h("b", null, `✅ ${tr("Сошлось")}: ${num(counted)} ¥`), paid ? "" : h("span", { class: "sub" }, "«Итого заплатили» пусто: возьмём сумму строк."));
    else box.replaceChildren(h("b", null, blank ? `✕ ${tr("Нет цены у строк")}: ${blank}` : `✕ ${tr(diff > 0 ? "Не хватает" : "Лишние")} ${num(Math.abs(diff))} ¥`),
      h("span", { class: "sub" }, `${tr("По строкам")} ${num(counted)} ¥, ${tr("заплатили")} ${num(paid || counted)} ¥`),
      paid && pieces && !blank ? h("button", { class: "btn", type: "button", onclick: () => {
        for (const r of live) { r.yuan.value = Math.max(round2((r.y + diff / pieces) * 100) / 100, 0); r.yuan.dataset.hand = "1"; }
        draw();
      } }, "Разложить разницу") : "");
  };
  return { box, draw, ok: () => state_.ok };
}
// red numbers are saved only after one more «да»
const agreeRed = (check) => {
  if (!check || check.ok()) return {};
  if (!confirm("Сумма не сошлась. Всё равно сохранить? В списке останется красная отметка.")) throw new Error("Исправьте цены или нажмите «Разложить разницу»");
  return { sure: true };
};
function skuLine(l, { qty, yuan, sum, sub, name }) {
  const label = name || l.name;
  return h("div", { class: "skuline" + (yuan ? " money" : "") }, photo(linePhoto(l), label), h("div", { class: "what" }, h("span", null, label), sub ? h("span", { class: "sub" }, sub) : null),
    h("label", null, h("span", { class: "sub" }, "Штук"), qty.nodeType ? qty : h("b", null, num(qty))),
    yuan ? h("label", null, h("span", { class: "sub" }, "¥ за 1 шт"), yuan) : null, yuan ? h("div", { class: "rowsum" }, h("span", { class: "sub" }, "Сумма"), sum) : null);
}

// places, a new product and the square «Взять автоматическую накладную» with its numbers
function autoBlock(d, read) {
  const places = whole(d.places || "", "Мест (коробок)"), box = whole(d.per_box || "", "Штук в одной коробке"), boxNote = h("p", { class: "sub" });
  const take = h("input", { type: "checkbox", checked: Boolean(d.auto_take) }), fresh = h("input", { type: "checkbox", checked: Boolean(d.fresh) });
  const out = h("div", { class: "autoplan", hidden: true }), typed = { ...(d.auto_plan || {}) };
  let timer, asked = 0, boxHand = Boolean(d.per_box);
  const pieces = () => read().lines.reduce((s, l) => s + (Number(l.qty) || 0), 0);
  function boxes() {
    const n = pieces(), p = Number(places.value) || 0;
    boxNote.textContent = "";
    if (!n || !p) return;
    if (n % p === 0) { if (!boxHand) box.value = n / p; if (Number(box.value) !== n / p) boxNote.textContent = `${num(n)} ÷ ${num(p)} = ${num(n / p)} ${tr("шт в коробке")}`; }
    else boxNote.textContent = `${num(n)} ÷ ${num(p)} = ${num(round2(n / p))}. ${tr("Ровно не делится: впишите, сколько штук в полной коробке")}`;
  }
  async function load() {
    const mine = ++asked, now = read();
    out.hidden = !take.checked;
    if (!take.checked) return;
    if (now.temp) return out.replaceChildren(h("p", { class: "sub" }, "Карточки ещё нет. Накладные появятся, когда товар привяжут к карточке. Новый товар поедет весь."));
    const lines = now.lines.filter((l) => Number(l.qty) > 0);
    if (!lines.length) return out.replaceChildren(h("p", { class: "sub" }, "Впишите количество."));
    try {
      const p = await api("/api/order/plan", { id: d.id || 0, lines, eta: now.eta, fresh: fresh.checked, per_box: box.value || 0, auto_plan: typed });
      if (mine !== asked) return;
      out.replaceChildren(
        p.note ? h("p", { class: p.wait ? "error" : "" }, p.note) : h("span"),
        ...p.rows.map((r) => {
          const input = whole(r.ask ? "" : r.qty, "В накладную: " + r.name);
          input.onchange = () => { if (input.value === "") delete typed[r.product_id]; else typed[r.product_id] = Number(input.value); load(); };
          return h("div", { class: "skuline" }, photo(rowOf(r.product_id).image, r.name), h("div", { class: "what" }, h("span", null, r.name),
            h("span", { class: "sub" }, `${tr("в день")} ${num(r.daily)}${r.est ? " (" + tr("оценка") + ")" : ""} · Uzum ${num(r.fbo)}, ${tr("в день накладной")} ${num(r.on_day)}` +
              (r.coming ? ` · ${tr("в других накладных")} ${num(r.coming)}` : "") + (r.from_shelf ? ` · ${tr("сначала со склада")} ${num(r.from_shelf)}` : ""))),
            h("label", null, h("span", { class: "sub" }, "В накладную"), input));
        }),
        p.total ? h("p", null, h("b", null, `${tr("Накладных")}: ${p.boxes.length} · ${num(p.total)} ${tr("шт")}${p.date ? ` · ${shortDate(p.date)}` : ""}`), h("span", { class: "sub" }, p.boxes.slice(0, 12).join(" + "))) : h("span"),
        p.rows.some((r) => r.from_shelf) ? h("p", { class: "sub" }, "Товар, который уже лежит на складе, предложим отдельно: Накладные → 🤖 Автоматические.") : h("span"),
        p.total && !p.wait && !(d.invoices || []).length ? h("p", { class: "sub" }, "После сохранения программа сама создаст эти накладные в Uzum.") : h("span"));
    } catch (e) { if (mine === asked) out.replaceChildren(h("div", { class: "error" }, e.message)); }
  }
  const later = () => { clearTimeout(timer); timer = setTimeout(load, 500); };
  const update = () => { boxes(); later(); };
  places.oninput = () => { boxHand = false; update(); };
  box.oninput = () => { boxHand = true; update(); };
  take.onchange = fresh.onchange = load;
  boxes(); if (take.checked) later();
  return { update, el: h("div", null, h("h2", null, "Коробки и накладная"),
    h("div", { class: "grid2 two" }, field("Мест (коробок)", places), field("Штук в одной коробке", box)), boxNote,
    boss() ? h("label", { class: "check square" }, take, h("b", null, "Взять автоматическую накладную")) : null,
    boss() ? h("label", { class: "check" }, fresh, " Новый товар: везти на Uzum всю партию") : null, boss() ? out : null),
    values: () => ({ places: places.value, per_box: box.value, ...(boss() ? { auto_take: take.checked, fresh: fresh.checked, auto_plan: typed } : {}) }) };
}

// ---------------------------------------------------------------- the page
async function transitPage() {
  const r = await api("/api/transit");
  const tab = state.transitTab || "way";
  const way = r.coming.filter(inIp), came = r.came.filter(inIp), list = tab === "way" ? way : came;
  const tabButton = (id, label, n) => h("button", { type: "button", class: "btn" + (tab === id ? " primary" : ""), "aria-pressed": String(tab === id),
    onclick: () => { state.transitTab = id; render(); } }, `${tr(label)} (${n})`);
  return [
    h("div", { class: "head" }, h("h1", null, "Товары в пути"), h("div", { class: "actions" },
      boss() ? h("button", { class: "btn", type: "button", onclick: memoryForm }, "🧠 Память товаров") : null,
      atLeast("senior") ? h("button", { class: "btn primary", type: "button", onclick: () => orderForm(null, r.rates) }, "➕ Добавить заказ") : null)),
    ipPicker(render),
    r.drafts.length ? h("section", { class: "drafts" }, h("h2", null, `${tr("Ждёт проверки")} (${r.drafts.length})`),
      ...r.drafts.map((d) => draftRow(d, r.rates, r.drafts))) : null,
    boss() && !r.drafts.length ? h("p", { class: "sub" }, "Быстрее всего: в боте нажмите «📷 Заказ из Китая» и пришлите скриншот. Заказ появится здесь, вы его проверите.") : null,
    h("div", { class: "actions tabs" }, tabButton("way", "В пути", way.length), tabButton("came", "Приехали", came.length)),
    h("div", { class: "batches" }, list.map((d) => batchRow(d, r.rates))),
    list.length ? null : h("div", { class: "card empty" }, tab === "way" ? "Сейчас ничего не едет." : "Принятых партий пока нет."),
  ];
}

const itemText = (i) => `${i.title}${i.variant ? " " + i.variant : ""}`;
function draftName(d) {
  const known = d.lines.map((l) => rowOf(l.product_id)).filter((r) => r.id);
  return known.length ? pick(known[0].card, known[0].card_uz) || known[0].name : d.items.length ? itemText(d.items[0]) : "Скриншот не прочитан";
}
function draftRow(d, rates, all) {
  const known = d.lines.map((l) => rowOf(l.product_id)).filter((r) => r.id);
  const pieces = d.items.reduce((s, i) => s + i.qty, 0), problems = (d.whole || {}).problems || [];
  return h("div", { class: "card draft" },
    d.photo ? h("a", { href: d.photo, target: "_blank", rel: "noopener", title: "Открыть скриншот" }, thumb(d.photo, "?", "shot")) : null,
    h("div", { class: "what" },
      h("b", null, draftName(d)),
      known.length ? h("span", { class: "sub" }, (known[0].shops || []).join(", ")) : d.items.length ? chip("Товар не найден: выберите сами", "amber") : null,
      d.items.some((i) => i.memory) ? chip("🧠 как в прошлый раз", "green") : null,
      d.items.length ? h("span", { class: "sub" }, d.items.slice(0, 4).map((i) => `${itemText(i)}: ${num(i.qty)}`).join("; ")) : null,
      d.kit.length ? h("span", { class: "sub" }, `${tr("В комплекте")}: ${d.kit.map((k) => `${itemText(k)} ${num(k.qty)}`).join("; ")}`) : null,
      problems.length ? chip("✕ Цифры не сошлись, проверьте", "red") : null,
      d.note ? h("span", { class: "tag amber" }, d.note) : null,
      h("span", null, [pieces ? `${num(pieces)} ${tr("шт")}` : "", d.total_cny ? `${num(d.total_cny)} ¥` : "", when(d.created_at)].filter(Boolean).join(" · "))),
    h("div", { class: "actions" },
      h("button", { class: "btn primary", type: "button", onclick: () => orderForm(d, rates, all) }, "✓ Проверить"),
      h("button", { class: "btn danger", type: "button", "aria-label": "Удалить заявку", title: "Удалить заявку", onclick: async () => {
        if (!confirm("Удалить эту заявку? В «Товары в пути» она не попадёт.")) return;
        try { await api("/api/order/drop", { draft: d.id }); toast("Заявка удалена"); } catch (e) { toast(e.message); }
        render();
      } }, "✕")));
}

const invoiceLine = (x) => (x.number ? `№${x.number} · ${shortDate(x.day)} · ${num(x.total)} ${tr("шт")}` : `${tr("В очереди")} · ${shortDate(x.day)} · ${num(x.total)} ${tr("шт")}`);
function batchRow(d, rates) {
  const way = ["planned", "transit"].includes(d.status);
  const pieces = way ? ordered(d) : arrivedCount(d);
  const late = way && d.eta && d.eta < state.me.today;
  const cell = (label, value, cls) => h("div", { class: "cell" + (cls ? " " + cls : "") }, h("span", { class: "sub" }, label), h("b", null, value));
  const costs = [...new Set(d.lines.filter((l) => l.cost > 0).map((l) => l.cost))].sort((a, b) => a - b);
  const inv = (d.invoices || []).filter((x) => x.state !== "done"), red = way && d.eta && inv.some((x) => x.number && x.day <= d.eta);
  const open = () => batchDialog(d, rates);
  return h("div", { class: "card batchrow" + (late || red ? " late" : "") },
    h("button", { type: "button", class: "open", onclick: open, "aria-label": `${tr("Открыть партию")}: ${cardOf(d)}` },
      thumb(d.image, cardOf(d), "shot"),
      h("span", { class: "what" }, h("b", null, cardOf(d)),
        h("span", { class: "sub" }, [d.shop, d.batch_no ? `${tr("партия")} №${d.batch_no}` : "", d.party, d.places ? `${tr("мест")}: ${d.places}` : ""].filter(Boolean).join(" · ")),
        d.lines.length > 1 ? h("span", { class: "sub" }, `${tr("цветов и размеров")}: ${d.lines.length}`) : null,
        h("span", { class: "chips" }, d.no_card ? chip("🆕 Карточки ещё нет", "amber") : d.fresh ? chip("🆕 Новый товар", "blue") : null,
          d.check && !d.check.ok ? chip(`✕ ${tr("Юани не сошлись")}: ${num(d.check.diff)} ¥`, "red") : null,
          d.auto_take ? chip(inv.length ? `🤖 ${tr("Накладных")}: ${inv.length}${inv[0].day ? ` · ${shortDate(inv[0].day)}` : ""}` : "🤖 Автоматическая накладная", red ? "red" : "blue") : null,
          way && d.auto_take && !d.eta ? chip("Впишите дату прихода", "red") : null))),
    h("div", { class: "cells" },
      cell("Штук", num(pieces)),
      cell("Заказан", shortDate(d.ordered)),
      way ? cell("Ждём", shortDate(d.eta), late ? "red" : "") : cell("Приехал", shortDate(d.arrived_at)),
      boss() ? cell("Юани", d.total_cny ? `${num(d.total_cny)} ¥` : "—") : null,
      boss() ? (way ? cell("¥ за 1 шт", d.total_cny && pieces ? num(round2(d.total_cny / pieces)) : "—")
        : cell("Себестоимость", costs.length ? num(costs[0]) + (costs.length > 1 ? "–" + num(costs[costs.length - 1]) : "") : "—")) : null),
    way ? h("button", { class: "btn primary", type: "button", onclick: () => arriveForm(d, rates) }, "📦 Товар приехал")
      : h("button", { class: "btn", type: "button", onclick: () => factForm(d) }, "✏️ Изменить"));
}

// ---------------------------------------------------------------- a new order, by hand or from a screenshot
function orderForm(draft, rates, drafts = []) {
  const items = draft ? draft.items : [], assign = items.map((i) => (rowOf(i.product_id).id ? i.product_id : null));
  const lines = new Map(); // product -> {qty, yuan, sum}: the fields of one colour
  const first = rowOf(assign.find(Boolean));
  let group = first.id ? first.group : "", shown = 12, fresh = !state.rows.length, list = [];
  const day = (ts) => new Date(ts * 1000 + 5 * 3600e3).toISOString().slice(0, 10);
  const warehouses = state.me.warehouses.map((w) => [String(w.id), w.name]);
  const wh = select(warehouses, state.warehouse || warehouses[0][0]);
  const party = select([["1688", "1688"], ["WeChat", "WeChat"], ["", "Другой поставщик"]], "1688");
  const orderedOn = dateInput(draft ? day(draft.created_at) : state.me.today), eta = dateInput("");
  const total = decimal(draft ? draft.total_cny : ""), rate = decimal(rates ? rates.cny : "");
  const shop = searchPick([["", "Все магазины"], ...shopNames().map((s) => [s, s])], first.id ? (first.shops || [])[0] || "" : state.shops.length === 1 ? state.shops[0] : "",
    () => { group = ""; shown = 12; draw(); }, "Магазин");
  const search = h("input", { type: "search", placeholder: "Название, SKU или штрихкод", "aria-label": "Найти товар", oninput: () => { group = ""; shown = 12; draw(); } });
  const goods = h("div"), key = uid(), warn = h("p", { class: "error", hidden: true });
  const name = h("input", { maxlength: "90", value: draft ? draft.goods_name || (items[0] || {}).title || "" : "", placeholder: "Например: Умные очки" });
  const file = h("input", { type: "file", accept: "image/*" });
  const freshShop = searchPick([["", "Магазин выберу потом"], ...shopNames().map((s) => [s, s])], "", () => {}, "Магазин");
  const colours = []; // rows of a product without a card
  const addColour = (variant, n, y) => {
    const c = { variant: h("input", { maxlength: "60", value: variant || "", placeholder: "Цвет или размер" }), qty: whole(n || "", "Количество"), yuan: decimal(y || ""), sum: h("b", null, "—") };
    c.qty.oninput = c.yuan.oninput = changed;
    colours.push(c);
  };
  const live = () => (fresh ? colours : list).map((c) => ({ qty: c.qty.value, yuan: c.yuan, sum: c.sum }));
  const pieces = () => live().reduce((s, r) => s + (Number(r.qty) || 0), 0);
  const check = yuanCheck(live, total);
  const preview = costPreview(() => ({ pieces: pieces(), cny: Number(total.value) || live().reduce((s, r) => s + (Number(r.qty) || 0) * (Number(r.yuan.value) || 0), 0), rate: Number(rate.value) || 0, cargo: 0, usd: 0 }));
  const auto = autoBlock({ per_box: first.per_box }, () => ({ temp: fresh, eta: eta.value, lines: fresh ? colours.map((c) => ({ qty: c.qty.value })) : list.map((l) => ({ product_id: l.id, qty: l.qty.value })) }));
  const onShot = items.reduce((s, i) => s + i.qty, 0);
  function changed() {
    check.draw(); preview.draw(); auto.update();
    warn.hidden = !onShot || !pieces() || pieces() === onShot;
    warn.textContent = `${tr("На скриншоте")} ${num(onShot)} ${tr("шт")}, ${tr("вы вписали")} ${num(pieces())}`;
  }
  total.oninput = rate.oninput = changed; eta.onchange = auto.update;
  // the lines of the screenshot -> pieces and price of our colours; what a person typed stays
  function fill() {
    for (const l of list) {
      const mine = items.filter((i, n) => assign[n] === l.id), n = mine.reduce((s, i) => s + i.qty, 0);
      if (!l.qty.dataset.hand) l.qty.value = n || "";
      if (!l.yuan.dataset.hand) l.yuan.value = n ? Math.round((mine.reduce((s, i) => s + i.qty * i.yuan, 0) / n) * 10000) / 10000 || "" : "";
    }
    changed();
  }
  const words = (s) => String(s || "").toLowerCase().split(/[^a-zа-яё0-9]+/i).filter((w) => w.length > 1);
  function choose(id) {
    group = id; fresh = false;
    const rows = state.rows.filter((r) => r.group === id);
    items.forEach((i, n) => {
      if (rows.some((r) => r.id === assign[n])) return;
      const ask = words(i.variant);
      const hit = rows.filter((r) => ask.some((w) => `${r.name} ${r.sku} ${r.variant || ""}`.toLowerCase().includes(w)));
      assign[n] = rows.length === 1 ? rows[0].id : hit.length === 1 ? hit[0].id : null;
    });
    draw();
  }
  function screenTable() {
    if (!draft) return null;
    const w = draft.whole || {}, rows = group && !fresh ? state.rows.filter((r) => r.group === group) : [], g = rows.length ? grouped(rows)[0] : null;
    const others = drafts.filter((x) => x.id !== draft.id && x.photo === draft.photo && x.items.length);
    const move = async (body) => {
      try { await api("/api/order/item", { draft: draft.id, ...body }); } catch (e) { return toast(e.message); }
      const r = await api("/api/transit"), next = r.drafts.find((x) => x.id === draft.id) || r.drafts.find((x) => x.id === Number(body.to));
      render();
      if (next) orderForm(next, r.rates, r.drafts); else closeDialog();
    };
    const line = (i, n, inKit) => h("div", { class: "shotitem" },
      h("div", { class: "what" }, h("b", null, itemText(i)), h("span", { class: "sub" }, `${num(i.qty)} ${tr("шт")} × ${num(i.price_cny)} ¥ = ${num(round2(i.sum_cny || i.qty * i.price_cny))} ¥` +
        (i.offer && Math.abs(i.offer - i.price_cny) > 0.004 ? ` · ${tr("с доставкой")} ${num(round2(i.offer))} ¥` : "")), i.memory ? chip("🧠 как в прошлый раз", "green") : null),
      g && !inKit ? h("label", null, h("span", { class: "sub" }, "Это наш SKU"), select([["", "не выбран"], ...rows.map((r) => [String(r.id), skuName(r, g)])], String(assign[n] || ""),
        (e) => { assign[n] = Number(e.target.value) || null; fill(); })) : null,
      inKit ? h("button", { class: "btn", type: "button", onclick: () => move({ item: n, from_kit: true, to: "" }) }, "Сделать отдельным товаром")
        : items.length > 1 || others.length ? h("label", null, h("span", { class: "sub" }, "Что это"), select([["", "Отдельный товар"],
          ...(items.length > 1 ? [["split", "Вынести в другой заказ"], [String(draft.id), "Комплект к остальным строкам"]] : []), ...others.map((x) => [String(x.id), `${tr("Комплект к")}: ${draftName(x).slice(0, 40)}`])], "",
        (e) => { if (e.target.value) move({ item: n, to: e.target.value === "split" ? "" : e.target.value }); })) : null);
    return h("div", null,
      draft.photo ? h("a", { href: draft.photo, target: "_blank", rel: "noopener", class: "shotline" }, thumb(draft.photo, "?", "shot"),
        h("span", null, h("b", null, "Скриншот заказа"), draft.supplier ? h("span", { class: "sub" }, draft.supplier) : null, draft.note ? h("span", { class: "sub" }, draft.note) : null)) : null,
      ...items.map((i, n) => line(i, n, false)),
      draft.kit.length ? h("p", { class: "sub" }, "В комплекте (своего остатка нет, цена прибавлена к товару):") : null, ...draft.kit.map((k, n) => line(k, n, true)),
      w.pieces ? h("div", { class: "yuancheck " + ((w.problems || []).length ? "bad" : w.total ? "good" : "") },
        h("b", null, (w.problems || []).length ? "✕ Программа не уверена в цифрах" : w.total ? `✅ ${tr("Скриншот сошёлся")}: ${num(w.total)} ¥` : "Итога на скриншоте не видно: впишите сами"),
        h("span", { class: "sub" }, `${num(w.pieces)} ${tr("шт")} · ${tr("товары")} ${num(w.goods)} ¥` + (w.delivery ? ` + ${tr("доставка")} ${num(w.delivery)} ¥` : "") + (w.discount ? ` − ${tr("скидка")} ${num(w.discount)} ¥` : "")),
        ...(w.problems || []).map((x) => h("span", null, "• " + x)),
        others.length ? h("span", { class: "sub" }, `${tr("Доля этого товара")}: ${num(draft.total_cny)} ¥`) : null) : null);
  }
  const shot = h("div");
  function draw() {
    shot.replaceChildren(...[screenTable()].filter(Boolean));
    if (fresh) {
      if (!colours.length) (items.length ? items : [{}]).forEach((i) => addColour(i.variant, i.qty, i.yuan));
      goods.replaceChildren(h("div", { class: "head" }, h("b", null, "🆕 Новый товар, карточки ещё нет"),
          state.rows.length ? h("button", { class: "btn", type: "button", onclick: () => { fresh = false; draw(); } }, "Выбрать из наших") : ""),
        h("p", { class: "sub" }, "Менеджер получит задание создать карточку. Когда она будет готова, партия перейдёт на её SKU."),
        field("Название", name), h("div", { class: "grid2" }, field("Магазин (не обязательно)", freshShop), field("Фото товара", file)),
        ...colours.map((c) => h("div", { class: "skuline money fresh" }, h("label", { class: "what" }, h("span", { class: "sub" }, "Цвет, размер"), c.variant),
          h("label", null, h("span", { class: "sub" }, "Штук"), c.qty), boss() ? h("label", null, h("span", { class: "sub" }, "¥ за 1 шт"), c.yuan) : null, boss() ? h("div", { class: "rowsum" }, h("span", { class: "sub" }, "Сумма"), c.sum) : null)),
        h("button", { class: "btn", type: "button", onclick: () => { addColour(); draw(); } }, "➕ Ещё цвет или размер"));
      return changed();
    }
    const rows = group ? state.rows.filter((r) => r.group === group) : [];
    if (rows.length) {
      const g = grouped(rows)[0];
      list = rows.map((r) => {
        if (!lines.has(r.id)) {
          const l = { id: r.id, row: r, qty: whole("", "Количество: " + r.name), yuan: decimal(""), sum: h("b", null, "—") };
          l.yuan.setAttribute("aria-label", "¥ за 1 шт: " + r.name);
          l.qty.oninput = l.yuan.oninput = (e) => { e.target.dataset.hand = "1"; changed(); };
          lines.set(r.id, l);
        }
        return lines.get(r.id);
      });
      goods.replaceChildren(
        h("div", { class: "chosen" }, thumb(g.image, g.name, "shot"), h("div", { class: "what" }, h("b", null, g.name), h("span", { class: "sub" }, (rows[0].shops || []).join(", "))),
          h("button", { class: "btn", type: "button", onclick: () => { group = ""; list = []; lines.clear(); draw(); } }, "Другой товар")),
        ...list.map((l) => skuLine({ product_id: l.id, name: l.row.name, image: l.row.image }, { name: skuName(l.row, g), qty: l.qty, yuan: boss() ? l.yuan : null, sum: l.sum,
          sub: `${tr("у вас")} ${num(l.row.good)} · Uzum ${num(l.row.fbo)}` })));
      return fill();
    }
    list = [];
    const q = search.value.trim().toLowerCase();
    const groups = grouped(state.rows.filter((r) => (!shop.value || (r.shops || []).includes(shop.value)) && (!q || matches(r, q))));
    const similar = draft && !q ? draft.similar : [];
    goods.replaceChildren(
      similar.length ? h("div", null, h("b", null, "Похожие ваши товары"), h("div", { class: "similar" }, similar.map((x) => h("button", { type: "button", class: "item", onclick: () => {
        if (items.length === 1) assign[0] = x.product_id;
        choose(rowOf(x.product_id).group);
      } }, thumb(x.image, x.name), h("b", null, x.name), h("span", { class: "sub" }, [x.variant, x.shop].filter(Boolean).join(" · ")))))) : "",
      boss() ? h("button", { class: "btn wide", type: "button", onclick: () => { fresh = true; draw(); } }, "🆕 Новый товар, карточки ещё нет") : "",
      h("div", { class: "cards chooser" }, groups.slice(0, shown).map((g) => groupCard(g, () => choose(g.id)))),
      groups.length > shown ? h("button", { class: "btn", type: "button", onclick: () => { shown += 24; draw(); } }, "Показать ещё") : h("span"),
      groups.length ? h("span") : h("p", { class: "sub" }, "Ничего не найдено."));
    changed();
  }
  openDialog(draft ? "Проверьте заказ" : "Новый заказ из Китая", shot,
    h("h2", null, "Товар"),
    h("div", { class: "grid2" }, field("Магазин", shop), field("Поиск товара", search)), goods, warn,
    h("h2", null, "Заказ"),
    h("div", { class: "grid2" }, field("Дата заказа", orderedOn), field("Когда примерно приедет", eta), field("Поставщик", party),
      warehouses.length > 1 ? field("На какой склад", wh) : null),
    boss() ? h("div", null, h("div", { class: "grid2" }, field("Итого заплатили, ¥", total), field("Курс юаня, сум", rate)), check.box, preview.box) : null,
    auto.el,
    submit(draft ? "✓ Подтвердить: товар в пути" : "Добавить в «Товары в пути»", async () => {
      const money = boss(), map = {};
      if (!fresh) assign.forEach((pid, n) => { if (pid) map[n] = pid; });
      const d = await api("/api/order", { ...(draft ? { draft: draft.id, map } : { client_key: key }), warehouse_id: wh.value, party: party.value, ordered: orderedOn.value, eta: eta.value,
        ...(fresh ? { new: { name: name.value, items: colours.map((c) => ({ variant: c.variant.value, qty: c.qty.value || 0, yuan: c.yuan.value })) }, comment: freshShop.value ? `Магазин: ${freshShop.value}` : "" }
          : { lines: list.map((l) => ({ product_id: l.id, qty: l.qty.value || 0, ...(money ? { yuan: l.yuan.value } : {}) })) }),
        ...(money ? { total_cny: total.value, rate_cny: rate.value, ...agreeRed(check) } : {}), ...auto.values() });
      let note = "Товар в пути";
      if (fresh && file.files[0]) {
        try {
          const small = await shrink(file.files[0]);
          for (const l of d.lines) { const form = new FormData(); form.append("product_id", l.product_id); form.append("file", small); await api("/api/photo", form); }
        } catch (e) { note = tr("Заказ сохранён, но фото не загрузилось") + ": " + tr(e.message); }
      }
      closeDialog(); toast(note); state.page = "transit"; state.transitTab = "way"; refresh();
    }));
  if (group) choose(group); else draw();
}

// ---------------------------------------------------------------- memory: what the supplier calls our goods
async function memoryForm() {
  let items;
  try { ({ items } = await api("/api/memory")); } catch (e) { return toast(e.message); }
  const list = h("div"), search = h("input", { type: "search", placeholder: "Название, SKU или поставщик", "aria-label": "Найти товар", oninput: () => draw() });
  const save = async (body) => { try { await api("/api/memory", body); toast("Сохранено"); memoryForm(); } catch (e) { toast(e.message); } };
  const draw = () => {
    const q = search.value.trim().toLowerCase();
    const found = items.filter((m) => !q || [m.title, m.variant, m.supplier, m.name, m.card, m.shop].some((v) => String(v || "").toLowerCase().includes(q)));
    list.replaceChildren(...found.slice(0, 60).map((m) => h("div", { class: "memory" }, photo(m.photo, m.title),
      h("div", { class: "what" }, h("b", null, `${m.title} ${m.variant}`), m.supplier ? h("span", { class: "sub" }, m.supplier) : null,
        h("span", null, "→ ", m.kit_to ? `${tr("Комплект к")}: ${m.kit_to}` : m.gone ? tr("товар в архиве") : `${m.name}${m.shop ? " · " + m.shop : ""}`)), m.kit_to ? null : photo(m.image, m.name),
      h("div", { class: "actions" }, h("button", { class: "btn", type: "button", onclick: () => pickSku((r) => save({ id: m.id, product_id: r.id })) }, "Изменить"),
        h("button", { class: "btn danger", type: "button", "aria-label": "Удалить", onclick: () => { if (confirm("Забыть это соответствие?")) save({ id: m.id, drop: true }); } }, "✕")))),
      found.length ? h("span") : h("p", { class: "sub" }, "Пока пусто. Программа запоминает товар, когда вы подтверждаете заказ со скриншота."));
  };
  openDialog("Память товаров", h("p", { class: "sub" }, "Слева название у поставщика, справа ваш товар. При следующем скриншоте программа подставит его сама."), search, list);
  draw();
}
function pickSku(onPick) {
  const list = h("div"), search = h("input", { type: "search", placeholder: "Название, SKU или штрихкод", "aria-label": "Найти товар", oninput: () => draw() });
  const draw = () => {
    const q = search.value.trim().toLowerCase();
    list.replaceChildren(...state.rows.filter((r) => !q || matches(r, q)).slice(0, 40).map((r) => h("button", { type: "button", class: "pickrow", onclick: () => onPick(r) },
      thumb(r.image, r.name, "thumb"), h("span", null, r.name, h("span", { class: "sub" }, (r.shops || []).join(", "))))));
  };
  openDialog("Выберите товар", search, list);
  draw();
}

// ---------------------------------------------------------------- the card of a new product is ready: its colours become real SKUs
function linkForm(t) {
  const host = h("div"), search = h("input", { type: "search", placeholder: "Название карточки, SKU или штрихкод", "aria-label": "Найти товар", oninput: () => draw() });
  const shop = searchPick([["", "Все магазины"], ...shopNames().map((s) => [s, s])], "", () => draw(), "Магазин");
  const real = () => state.rows.filter((r) => r.on_uzum && !r.temp);
  const draw = () => {
    const q = search.value.trim().toLowerCase();
    const groups = grouped(real().filter((r) => (!shop.value || (r.shops || []).includes(shop.value)) && (!q || matches(r, q))));
    host.replaceChildren(h("div", { class: "cards chooser" }, groups.slice(0, 16).map((g) => groupCard(g, () => colours(g)))), groups.length ? h("span") : h("p", { class: "sub" }, "Ничего не найдено."));
  };
  const colours = (g) => {
    const rows = t.items.map((i) => {
      const hit = g.items.filter((r) => i.variant && `${r.name} ${r.sku} ${r.variant || ""}`.toLowerCase().includes(i.variant.toLowerCase()));
      return { i, pick: select([["", "выберите SKU"], ...g.items.map((r) => [String(r.id), skuName(r, g)])], g.items.length === 1 && t.items.length === 1 ? String(g.items[0].id) : hit.length === 1 ? String(hit[0].id) : "") };
    });
    host.replaceChildren(h("div", { class: "chosen" }, thumb(g.image, g.name, "shot"), h("div", { class: "what" }, h("b", null, g.name), h("span", { class: "sub" }, (g.items[0].shops || []).join(", "))),
        h("button", { class: "btn", type: "button", onclick: draw }, "Другая карточка")),
      ...rows.map((r) => h("div", { class: "line pair" }, h("div", null, r.i.variant || t.name, h("span", { class: "sub" }, `${num(r.i.qty)} ${tr("шт")}`)), r.pick)),
      submit("Привязать партию к карточке", async () => {
        await api("/api/order/link", { id: t.id, map: Object.fromEntries(rows.map((r) => [r.i.product_id, r.pick.value])) });
        closeDialog(); toast("Партия привязана к карточке"); refresh();
      }));
  };
  openDialog(`${tr("Карточка готова")}: ${t.name}`,
    h("p", { class: "sub" }, "Выберите карточку из кабинета Uzum. Если её нет в списке, обновите остатки из Uzum."),
    h("button", { class: "btn", type: "button", onclick: async (e) => {
      e.target.disabled = true; e.target.textContent = tr("Обновляю…");
      try { await api("/api/uzum", {}); state.rows = (await api("/api/stock")).rows; toast("Обновлено"); } catch (err) { toast(err.message); }
      e.target.disabled = false; e.target.textContent = tr("🔄 Обновить из Uzum"); draw();
    } }, "🔄 Обновить из Uzum"),
    h("div", { class: "grid2" }, field("Магазин", shop), field("Поиск товара", search)), host);
  draw();
}

// ---------------------------------------------------------------- one batch
const photoLinks = (d) => (d.shot || d.arrive_photo ? h("div", { class: "actions" },
  d.shot ? h("a", { class: "btn", href: "/photo/" + d.shot, target: "_blank", rel: "noopener" }, "🧾 Скриншот заказа") : null,
  d.arrive_photo ? h("a", { class: "btn", href: "/photo/" + d.arrive_photo, target: "_blank", rel: "noopener" }, "📷 Фото приёмки") : null) : null);
const kitLines = (d) => ((d.kit || []).length ? h("p", { class: "sub" }, `${tr("В комплекте")}: ${d.kit.map((k) => `${k.title} ${num(k.qty)}${k.got === undefined ? "" : ` (${tr("приехало")} ${num(k.got)})`}`).join("; ")}`) : null);
const yuanField = (l) => { const el = decimal(l.yuan ? Math.round(l.yuan * 10000) / 10000 : ""); el.setAttribute("aria-label", "¥ за 1 шт: " + l.name); return el; };
// an emptied price is a zero, an untouched empty one is not sent
const yuanValue = (l, el) => (el.value === "" ? (l.yuan ? 0 : "") : Number(el.value) === Math.round((l.yuan || 0) * 10000) / 10000 ? l.yuan : el.value);

function batchDialog(d, rates) {
  const way = ["planned", "transit"].includes(d.status), edit = boss();
  const orderedOn = dateInput(d.ordered), eta = dateInput(d.eta), party = h("input", { value: d.party || "", maxlength: "100" });
  const total = decimal(d.total_cny), rate = decimal(d.rate_cny || (rates || {}).cny), cargo = decimal(d.cargo_usd), usd = decimal(d.rate_usd || (rates || {}).usd);
  const make = (l) => ({ l, input: way && edit ? whole(l.qty || "", "Количество: " + l.name) : null, yuan: yuanField(l), sum: h("b", null, "—") });
  const rows = d.lines.map(make), extra = way && edit && !d.no_card ? siblings(d).map((r) => make({ product_id: r.id, name: r.name, image: r.image, qty: 0, yuan: 0 })) : [];
  const all = [...rows, ...extra], count = (i) => Number(i.input ? i.input.value : i.l.qty) || 0;
  const check = yuanCheck(() => all.map((i) => ({ qty: count(i), yuan: i.yuan, sum: i.sum })), total);
  const preview = costPreview(() => ({ pieces: way ? all.reduce((s, i) => s + count(i), 0) : arrivedCount(d),
    cny: Number(total.value) || 0, rate: Number(rate.value) || 0, cargo: Number(cargo.value) || 0, usd: Number(usd.value) || 0 }));
  const auto = autoBlock({ ...d, per_box: rowOf((d.lines[0] || {}).product_id).per_box }, () => ({ temp: d.no_card, eta: way ? eta.value : state.me.today, lines: all.map((i) => ({ product_id: i.l.product_id, qty: way ? count(i) : i.l.done_qty || 0 })) }));
  const redraw = () => { check.draw(); preview.draw(); auto.update(); };
  for (const el of [total, rate, cargo, usd, ...all.flatMap((i) => [i.input, i.yuan])]) if (el) el.oninput = redraw;
  eta.onchange = auto.update;
  check.draw(); preview.draw();
  const line = (i) => skuLine(i.l, { qty: i.input || (way ? i.l.qty : i.l.done_qty || 0), yuan: edit ? i.yuan : null, sum: i.sum,
    sub: way ? "" : `${tr("заказано")} ${num(i.l.qty)}${i.l.defect_qty ? ` · ${tr("брак")} ${num(i.l.defect_qty)}` : ""}${i.l.cost > 0 ? ` · ${tr("себестоимость")} ${num(i.l.cost)}` : ""}` });
  const task = { id: d.id, name: cardOf(d), items: d.lines.map((l) => ({ product_id: l.product_id, qty: l.qty, variant: l.name.split(" · ").slice(1).join(" · ") })) };
  openDialog(d.batch_no ? `${tr("Партия")} №${d.batch_no}` : `${tr("Поставка")} №${d.id}`,
    h("div", { class: "chosen" }, thumb(d.image, cardOf(d), "shot"), h("div", { class: "what" }, h("b", null, cardOf(d)),
      h("span", { class: "sub" }, [d.shop, d.warehouse, d.author, d.comment].filter(Boolean).join(" · ")))),
    d.no_card ? h("div", { class: "actions" }, chip("🆕 Карточки ещё нет", "amber"), edit ? h("button", { class: "btn primary", type: "button", onclick: () => linkForm(task) }, "✅ Карточка готова") : null) : null,
    photoLinks(d), kitLines(d),
    (d.invoices || []).length ? h("div", { class: "linked" }, h("b", null, "Накладные этой партии"), ...d.invoices.map((x) => h("span", { class: "sub" }, invoiceLine(x)))) : null,
    ...rows.map(line),
    extra.length ? h("details", null, h("summary", null, "Другие цвета и размеры этого товара"), ...extra.map(line)) : null,
    edit ? h("div", null,
      h("div", { class: "grid2" }, field("Дата заказа", orderedOn), way ? field("Когда примерно приедет", eta) : null, field("Поставщик", party)),
      h("h2", null, "Деньги партии"),
      h("div", { class: "grid2 two" }, field("Итого заплатили, ¥", total), field("Курс юаня, сум", rate), field("Карго за эту партию, $", cargo), field("Курс доллара, сум", usd)),
      check.box, preview.box, auto.el,
      submit("Сохранить", async () => {
        const r = await api("/api/order", { id: d.id, ordered: orderedOn.value, ...(way ? { eta: eta.value } : {}), party: party.value, total_cny: total.value,
          rate_cny: rate.value || 0, cargo_usd: cargo.value || 0, rate_usd: usd.value || 0, ...agreeRed(check), ...auto.values(),
          lines: all.map((i) => ({ product_id: i.l.product_id, ...(way ? { qty: i.input.value || 0 } : {}), yuan: yuanValue(i.l, i.yuan) })).filter((l) => way || l.yuan !== "") });
        closeDialog(); toast("Сохранено"); await refresh(); afterEdit(d, eta.value, r.asks);
      }))
      : h("p", { class: "sub" }, `${tr("Заказан")}: ${shortDate(d.ordered)} · ${way ? tr("Ждём") : tr("Приехал")}: ${shortDate(way ? d.eta : d.arrived_at)}`),
    h("div", { class: "actions" },
      way ? h("button", { class: "btn primary", type: "button", onclick: () => arriveForm(d, rates) }, "📦 Товар приехал")
        : h("button", { class: "btn", type: "button", onclick: () => factForm(d) }, "✏️ Изменить по факту"),
      (d.actions || []).includes("cancel") ? h("button", { class: "btn danger", type: "button", onclick: async () => {
        if (!confirm("Отменить этот заказ? Он уйдёт из «Товары в пути».")) return;
        try { await api("/api/doc/act", { id: d.id, action: "cancel" }); closeDialog(); toast("Заказ отменён"); await refresh(); } catch (e) { return toast(e.message); }
        askCancel((d.invoices || []).filter((x) => x.id && x.state === "waiting").map((x) => ({ id: x.id, title: invoiceLine(x) })), "Заказ отменён, а его накладные остались в Uzum. Отменить их?");
      } }, "Отменить заказ") : null));
}

// invoices already in Uzum are never touched without a person
function afterEdit(d, eta, asks) {
  if (!asks) return;
  askCancel(asks.off, "Галочка снята, а накладные уже созданы в Uzum. Отменить их?");
  if (asks.move.length) openDialog("Перенести накладные?", h("p", null, `${tr("Товар приедет")} ${shortDate(eta)}. ${tr("Эти накладные раньше. Программа выберет ближайшую дату после прихода.")}`),
    ...asks.move.map((x) => h("p", null, "• " + x.title)),
    submit("📅 Перенести", async () => { const r = await api("/api/order/move", { id: d.id, eta }); closeDialog(); toast(r.lines.join("\n")); refresh(); }));
}
function askCancel(items, text) {
  if (!items || !items.length) return;
  openDialog("Накладные в Uzum", h("p", null, text), h("p", { class: "sub" }, "Если до приёмки меньше 48 часов, Uzum возьмёт штраф."),
    ...items.map((x) => h("div", { class: "line pair" }, h("div", null, x.title), h("button", { class: "btn danger", type: "button", onclick: async (e) => {
      const button = e.target;
      if (!confirm("Накладная отменится в Uzum, вернуть её нельзя. Отменить?")) return;
      button.disabled = true;
      const send = (fine) => api("/api/cabinet/cancel", { id: x.id, return_goods: true, accept_fine: fine });
      try { await send(false); button.replaceWith(chip("Отменена")); }
      catch (err) {
        if (/штраф/i.test(err.message) && confirm(`${tr(err.message)}\n${tr("Отменить со штрафом?")}`)) {
          try { await send(true); return button.replaceWith(chip("Отменена")); } catch (again) { toast(again.message); }
        } else toast(err.message);
        button.disabled = false;
      }
    } }, "✕ Отменить"))),
    h("button", { class: "btn", type: "button", onclick: () => { closeDialog(); refresh(); } }, "Готово"));
}

// real pieces by colour: used when the goods arrive and when the count turns out to be wrong later
function countLines(d, start, money) {
  const row = (l, qty, defect) => {
    const good = whole(qty, "Годные: " + l.name), bad = whole(defect || "", "Брак: " + l.name), yuan = yuanField(l), sum = h("b", null, "—");
    return { product_id: l.product_id, l, good, bad, yuan, sum, el: h("div", { class: "skuline count" + (money ? " money" : "") }, photo(linePhoto(l), l.name),
      h("div", { class: "what" }, h("span", null, l.name), h("span", { class: "sub" }, `${tr("заказано")} ${num(l.qty || 0)}`)),
      h("label", null, h("span", { class: "sub" }, "Годные"), good), h("label", null, h("span", { class: "sub" }, "Брак"), bad),
      money ? h("label", null, h("span", { class: "sub" }, "¥ за 1 шт"), yuan) : null) };
  };
  const rows = d.lines.map((l) => row(l, start(l), l.defect_qty));
  const more = d.no_card ? [] : siblings(d).map((r) => row({ product_id: r.id, name: r.name, image: r.image }, "", ""));
  const all = [...rows, ...more];
  return { all, pieces: () => all.reduce((s, r) => s + (Number(r.good.value) || 0) + (Number(r.bad.value) || 0), 0),
    lines: () => all.map((r) => ({ product_id: r.product_id, qty: r.good.value || 0, defect: r.bad.value || 0, ...(money ? { yuan: yuanValue(r.l, r.yuan) } : {}) })),
    box: h("div", null, ...rows.map((r) => r.el), more.length ? h("details", null, h("summary", null, "Приехал другой цвет или размер?"), ...more.map((r) => r.el)) : null) };
}
async function sendArrivePhoto(id, file) {
  if (!file.files[0]) return;
  const form = new FormData();
  form.append("id", id); form.append("file", await shrink(file.files[0]));
  await api("/api/order/photo", form);
}

function arriveForm(d, rates) {
  const money = boss(), counted = countLines(d, (l) => l.qty, money);
  const on = dateInput(state.me.today), rest = h("input", { type: "checkbox" }), file = h("input", { type: "file", accept: "image/*" });
  const yuan = decimal(d.total_cny), rate = decimal(d.rate_cny || (rates || {}).cny), cargo = decimal(d.cargo_usd), usd = decimal(d.rate_usd || (rates || {}).usd);
  const places = whole(d.places || "", "Мест (коробок)"), box = whole(rowOf((d.lines[0] || {}).product_id).per_box || "", "Штук в одной коробке");
  const kit = (d.kit || []).map((k) => ({ k, input: whole(k.qty, k.title) }));
  const total = h("p", null), check = yuanCheck(() => counted.all.map((r) => ({ qty: r.l.qty || 0, yuan: r.yuan, sum: r.sum })), yuan);
  const preview = costPreview(() => ({ pieces: counted.pieces(), cny: Number(yuan.value) || 0, rate: Number(rate.value) || 0, cargo: Number(cargo.value) || 0, usd: Number(usd.value) || 0 }));
  const restBox = h("label", { class: "check" }, rest, " Остаток ещё едет, оставить его «в пути»");
  const draw = () => {
    const got = counted.pieces(), want = ordered(d), few = kit.filter((x) => (Number(x.input.value) || 0) < got);
    total.replaceChildren(h("b", null, `${tr("Приехало")} ${num(got)} ${tr("из")} ${num(want)}`),
      got < want ? h("span", { class: "sub" }, "Если остаток не приедет, юани и карго разделятся на то, что приехало.") : "",
      few.length ? h("span", { class: "error" }, `${tr("Комплектов не хватает")}: ${few.map((x) => x.k.title).join(", ")}`) : "");
    restBox.hidden = got >= want;
    check.draw(); preview.draw();
  };
  for (const el of [yuan, rate, cargo, usd, ...kit.map((x) => x.input), ...counted.all.flatMap((r) => [r.good, r.bad, r.yuan])]) el.oninput = draw;
  draw();
  openDialog("Товар приехал",
    h("div", { class: "chosen" }, thumb(d.image, cardOf(d), "shot"), h("div", { class: "what" }, h("b", null, cardOf(d) || (d.lines[0] || {}).name),
      h("span", { class: "sub" }, [d.shop, d.batch_no ? `${tr("партия")} №${d.batch_no}` : ""].filter(Boolean).join(" · ")))),
    h("p", { class: "sub" }, "Посчитайте по цветам, что приехало на самом деле. Товар сразу появится в «Мой склад»."),
    counted.box, ...kit.map((x) => h("div", { class: "line pair" }, h("div", null, "🎁 ", x.k.title, h("span", { class: "sub" }, "часть комплекта")), x.input)), total, restBox,
    h("div", { class: "grid2" }, field("Дата прихода", on), field("Мест (коробок)", places), field("Штук в одной коробке", box)),
    money ? h("div", null, h("h2", null, "Деньги партии"),
      h("div", { class: "grid2 two" }, field("Карго за эту партию, $", cargo), field("Курс доллара, сум", usd), field("Итого заплатили, ¥", yuan), field("Курс юаня, сум", rate)), check.box, preview.box) : null,
    field("Фото приёмки (если есть брак или недостача)", file),
    submit("Принять на «Мой склад»", async () => {
      await api("/api/order/arrive", { id: d.id, lines: counted.lines(), arrived: on.value, keep_rest: !restBox.hidden && rest.checked, places: places.value, per_box: box.value,
        ...(kit.length ? { kit: kit.map((x) => x.input.value || 0) } : {}),
        ...(money ? { cargo_usd: cargo.value, rate_usd: usd.value, total_cny: yuan.value, rate_cny: rate.value, ...agreeRed(check) } : {}) });
      let note = "Товар в «Мой склад»";
      try { await sendArrivePhoto(d.id, file); } catch (e) { note = tr("Товар принят, но фото не загрузилось") + ": " + tr(e.message); }
      closeDialog(); toast(note); refresh();
    }));
}

function factForm(d) {
  const counted = countLines(d, (l) => l.done_qty, false), file = h("input", { type: "file", accept: "image/*" });
  openDialog("Изменить по факту",
    h("p", null, h("b", null, cardOf(d) || (d.lines[0] || {}).name)),
    h("p", { class: "sub" }, "Впишите, сколько каждого цвета приехало на самом деле. Остаток на складе пересчитается сам. Меньше, чем уже отправлено, поставить нельзя."),
    photoLinks(d), counted.box, field("Фото приёмки", file),
    submit("Сохранить", async () => {
      if (file.files[0]) await sendArrivePhoto(d.id, file);
      const same = counted.all.every((r) => { const l = d.lines.find((x) => x.product_id === r.product_id) || {}; return Number(r.good.value || 0) === (l.done_qty || 0) && Number(r.bad.value || 0) === (l.defect_qty || 0); });
      if (same && !file.files[0]) throw new Error("Вы ничего не изменили");
      if (!same) await api("/api/order/fact", { id: d.id, lines: counted.lines() });
      closeDialog(); toast("Исправлено"); refresh();
    }));
}
