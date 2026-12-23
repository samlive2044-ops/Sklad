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

// what one piece costs, counted while the person types: the same formula as on the server
function costPreview(read) {
  const box = h("div", { class: "costline", "aria-live": "polite" });
  const draw = () => {
    const { pieces, cny, rate, cargo, usd } = read(), parts = [];
    if (pieces && cny) parts.push(`${num(cny)} ¥ ÷ ${num(pieces)} = ${num(round2(cny / pieces))} ¥` + (rate ? ` × ${num(rate)} = ${num(Math.round((cny / pieces) * rate))} ${tr("сум")}` : ""));
    if (pieces && cargo) parts.push(`${tr("карго")} ${num(cargo)} $ ÷ ${num(pieces)} = ${num(round2(cargo / pieces))} $` + (usd ? ` × ${num(usd)} = ${num(Math.round((cargo / pieces) * usd))} ${tr("сум")}` : ""));
    const total = pieces && cny && rate ? Math.round((cny * rate + cargo * usd) / pieces) : 0;
    box.replaceChildren(...parts.map((p) => h("span", { class: "sub" }, p)),
      total ? h("b", null, `${tr("Себестоимость 1 шт")}: ${num(total)} ${tr("сум")}`) : h("span", { class: "sub" }, "Впишите юани и курс: программа посчитает цену 1 штуки."));
  };
  return { box, draw };
}

// ---------------------------------------------------------------- the page
async function transitPage() {
  const r = await api("/api/transit");
  const tab = state.transitTab || "way";
  const way = r.coming.filter(inIp), came = r.came.filter(inIp), list = tab === "way" ? way : came;
  const tabButton = (id, label, n) => h("button", { type: "button", class: "btn" + (tab === id ? " primary" : ""), "aria-pressed": String(tab === id),
    onclick: () => { state.transitTab = id; render(); } }, `${tr(label)} (${n})`);
  return [
    h("div", { class: "head" }, h("h1", null, "Товары в пути"),
      atLeast("senior") ? h("button", { class: "btn primary", type: "button", onclick: () => orderForm(null, r.rates) }, "➕ Добавить заказ") : null),
    ipPicker(render),
    r.drafts.length ? h("section", { class: "drafts" }, h("h2", null, `${tr("Ждёт проверки")} (${r.drafts.length})`),
      ...r.drafts.map((d) => draftRow(d, r.rates))) : null,
    boss() && !r.drafts.length ? h("p", { class: "sub" }, "Быстрее всего: в боте нажмите «📷 Заказ из Китая» и пришлите скриншот. Заказ появится здесь, вы его проверите.") : null,
    h("div", { class: "actions tabs" }, tabButton("way", "В пути", way.length), tabButton("came", "Приехали", came.length)),
    h("div", { class: "batches" }, list.map((d) => batchRow(d, r.rates))),
    list.length ? null : h("div", { class: "card empty" }, tab === "way" ? "Сейчас ничего не едет." : "Принятых партий пока нет."),
  ];
}

function draftRow(d, rates) {
  const known = d.lines.map((l) => state.rows.find((r) => r.id === l.product_id)).filter(Boolean);
  const pieces = d.items.reduce((s, i) => s + i.qty, 0);
  return h("div", { class: "card draft" },
    d.photo ? h("a", { href: d.photo, target: "_blank", rel: "noopener", title: "Открыть скриншот" }, thumb(d.photo, "?", "shot")) : null,
    h("div", { class: "what" },
      h("b", null, known.length ? pick(known[0].card, known[0].card_uz) || known[0].name : d.items.length ? "Товар не найден в ваших магазинах" : "Скриншот не прочитан"),
      known.length ? h("span", { class: "sub" }, (known[0].shops || []).join(", ")) : null,
      d.items.length ? h("span", { class: "sub" }, d.items.slice(0, 4).map((i) => `${i.title}${i.variant ? " " + i.variant : ""}: ${num(i.qty)}`).join("; ")) : null,
      d.note ? h("span", { class: "tag amber" }, d.note) : null,
      h("span", null, [pieces ? `${num(pieces)} ${tr("шт")}` : "", d.total_cny ? `${num(d.total_cny)} ¥` : "", when(d.created_at)].filter(Boolean).join(" · "))),
    h("div", { class: "actions" },
      h("button", { class: "btn primary", type: "button", onclick: () => orderForm(d, rates) }, "✓ Проверить"),
      h("button", { class: "btn danger", type: "button", "aria-label": "Удалить заявку", title: "Удалить заявку", onclick: async () => {
        if (!confirm("Удалить эту заявку? В «Товары в пути» она не попадёт.")) return;
        try { await api("/api/order/drop", { draft: d.id }); toast("Заявка удалена"); } catch (e) { toast(e.message); }
        render();
      } }, "✕")));
}

function batchRow(d, rates) {
  const way = ["planned", "transit"].includes(d.status);
  const pieces = way ? ordered(d) : arrivedCount(d);
  const late = way && d.eta && d.eta < state.me.today;
  const cell = (label, value, cls) => h("div", { class: "cell" + (cls ? " " + cls : "") }, h("span", { class: "sub" }, label), h("b", null, value));
  const cost = (d.lines.find((l) => l.cost > 0) || {}).cost;
  const open = () => batchDialog(d, rates);
  return h("div", { class: "card batchrow" + (late ? " late" : "") },
    h("button", { type: "button", class: "open", onclick: open, "aria-label": `${tr("Открыть партию")}: ${cardOf(d)}` },
      thumb(d.image, cardOf(d), "shot"),
      h("span", { class: "what" }, h("b", null, cardOf(d)),
        h("span", { class: "sub" }, [d.shop, d.batch_no ? `${tr("партия")} №${d.batch_no}` : "", d.party].filter(Boolean).join(" · ")),
        d.lines.length > 1 ? h("span", { class: "sub" }, `${tr("цветов и размеров")}: ${d.lines.length}`) : null)),
    h("div", { class: "cells" },
      cell("Штук", num(pieces)),
      cell("Заказан", shortDate(d.ordered)),
      way ? cell("Ждём", shortDate(d.eta), late ? "red" : "") : cell("Приехал", shortDate(d.arrived_at)),
      boss() ? cell("Юани", d.total_cny ? `${num(d.total_cny)} ¥` : "—") : null,
      boss() ? (way ? cell("¥ за 1 шт", d.total_cny && pieces ? num(round2(d.total_cny / pieces)) : "—") : cell("Себестоимость", cost ? num(cost) : "—")) : null),
    way ? h("button", { class: "btn primary", type: "button", onclick: () => arriveForm(d, rates) }, "📦 Товар приехал")
      : h("button", { class: "btn", type: "button", onclick: () => factForm(d) }, "✏️ Изменить"));
}

// ---------------------------------------------------------------- a new order, by hand or from a screenshot
function orderForm(draft, rates) {
  if (!state.rows.length) return toast("Сначала добавьте товары");
  const qty = new Map(((draft || {}).lines || []).map((l) => [l.product_id, l.qty]));
  const first = state.rows.find((r) => qty.has(r.id));
  let group = first ? first.group : "", shown = 12;
  const day = (ts) => new Date(ts * 1000 + 5 * 3600e3).toISOString().slice(0, 10);
  const warehouses = state.me.warehouses.map((w) => [String(w.id), w.name]);
  const wh = select(warehouses, state.warehouse || warehouses[0][0]);
  const party = select([["1688", "1688"], ["WeChat", "WeChat"], ["", "Другой поставщик"]], "1688");
  const orderedOn = dateInput(draft ? day(draft.created_at) : state.me.today), eta = dateInput("");
  const yuan = decimal(draft ? draft.total_cny : ""), rate = decimal(rates ? rates.cny : "");
  const shop = searchPick([["", "Все магазины"], ...shopNames().map((s) => [s, s])], first ? (first.shops || [])[0] || "" : state.shops.length === 1 ? state.shops[0] : "",
    () => { group = ""; shown = 12; draw(); }, "Магазин");
  const search = h("input", { type: "search", placeholder: "Название, SKU или штрихкод", "aria-label": "Найти товар", oninput: () => { group = ""; shown = 12; draw(); } });
  const goods = h("div"), key = uid();
  const pieces = () => [...qty.values()].reduce((s, n) => s + (Number(n) || 0), 0);
  const preview = costPreview(() => ({ pieces: pieces(), cny: Number(yuan.value) || 0, rate: Number(rate.value) || 0, cargo: 0, usd: 0 }));
  yuan.oninput = rate.oninput = preview.draw;
  function draw() {
    const items = group ? state.rows.filter((r) => r.group === group) : [];
    if (items.length) {
      const g = grouped(items)[0];
      goods.replaceChildren(
        h("div", { class: "chosen" }, thumb(g.image, g.name, "shot"), h("div", { class: "what" }, h("b", null, g.name), h("span", { class: "sub" }, (items[0].shops || []).join(", "))),
          h("button", { class: "btn", type: "button", onclick: () => { group = ""; qty.clear(); draw(); } }, "Другой товар")),
        ...items.map((r) => {
          const input = whole(qty.get(r.id), "Количество: " + r.name);
          input.oninput = () => { if (Number(input.value) > 0) qty.set(r.id, Number(input.value)); else qty.delete(r.id); preview.draw(); };
          return h("div", { class: "line pair" }, h("div", null, skuName(r, g), h("span", { class: "sub" }, `${tr("у вас")} ${num(r.good)} · Uzum ${num(r.fbo)}`)), input);
        }));
    } else {
      const q = search.value.trim().toLowerCase();
      const groups = grouped(state.rows.filter((r) => (!shop.value || (r.shops || []).includes(shop.value)) && (!q || matches(r, q))));
      goods.replaceChildren(h("div", { class: "cards chooser" }, groups.slice(0, shown).map((g) => groupCard(g, () => { group = g.id; qty.clear(); draw(); }))),
        groups.length > shown ? h("button", { class: "btn", type: "button", onclick: () => { shown += 24; draw(); } }, "Показать ещё") : h("span"),
        groups.length ? h("span") : h("p", { class: "sub" }, "Ничего не найдено."));
    }
    preview.draw();
  }
  openDialog(draft ? "Проверьте заказ" : "Новый заказ из Китая",
    draft && draft.photo ? h("a", { href: draft.photo, target: "_blank", rel: "noopener", class: "shotline" }, thumb(draft.photo, "?", "shot"),
      h("span", null, h("b", null, "Скриншот заказа"), h("span", { class: "sub" }, draft.items.length
        ? draft.items.map((i) => `${i.title}${i.variant ? " " + i.variant : ""}: ${num(i.qty)}${i.price_cny ? ` × ${num(i.price_cny)} ¥` : ""}`).join("; ") : draft.note))) : null,
    h("h2", null, "Товар"),
    h("div", { class: "grid2" }, field("Магазин", shop), field("Поиск товара", search)), goods,
    h("h2", null, "Заказ"),
    h("div", { class: "grid2" }, field("Дата заказа", orderedOn), field("Когда примерно приедет", eta), field("Поставщик", party),
      warehouses.length > 1 ? field("На какой склад", wh) : null),
    boss() ? h("div", null, h("div", { class: "grid2" }, field("Юани за всю партию, ¥", yuan), field("Курс юаня, сум", rate)), preview.box) : null,
    h("p", { class: "sub" }, "Дата прихода нужна для автоматических накладных: программа сама посчитает, когда везти товар на Uzum."),
    submit(draft ? "✓ Подтвердить: товар в пути" : "Добавить в «Товары в пути»", async () => {
      await api("/api/order", { ...(draft ? { draft: draft.id } : { client_key: key }), warehouse_id: wh.value, party: party.value, ordered: orderedOn.value, eta: eta.value,
        lines: [...qty].map(([product_id, n]) => ({ product_id, qty: n })), ...(boss() ? { total_cny: yuan.value, rate_cny: rate.value } : {}) });
      closeDialog(); toast("Товар в пути"); state.page = "transit"; state.transitTab = "way"; refresh();
    }));
  draw();
}

// ---------------------------------------------------------------- one batch
const photoLinks = (d) => (d.shot || d.arrive_photo ? h("div", { class: "actions" },
  d.shot ? h("a", { class: "btn", href: "/photo/" + d.shot, target: "_blank", rel: "noopener" }, "🧾 Скриншот заказа") : null,
  d.arrive_photo ? h("a", { class: "btn", href: "/photo/" + d.arrive_photo, target: "_blank", rel: "noopener" }, "📷 Фото приёмки") : null) : null);

function batchDialog(d, rates) {
  const way = ["planned", "transit"].includes(d.status), edit = boss();
  const orderedOn = dateInput(d.ordered), eta = dateInput(d.eta), party = h("input", { value: d.party || "", maxlength: "100" });
  const yuan = decimal(d.total_cny), rate = decimal(d.rate_cny || (rates || {}).cny), cargo = decimal(d.cargo_usd), usd = decimal(d.rate_usd || (rates || {}).usd);
  const inputs = d.lines.map((l) => ({ l, input: way && edit ? whole(l.qty, "Количество: " + l.name) : null }));
  const extra = way && edit ? siblings(d).map((r) => ({ l: { product_id: r.id, name: r.name }, input: whole("", "Количество: " + r.name) })) : [];
  const preview = costPreview(() => ({ pieces: way ? [...inputs, ...extra].reduce((s, i) => s + (Number(i.input ? i.input.value : i.l.qty) || 0), 0) : arrivedCount(d),
    cny: Number(yuan.value) || 0, rate: Number(rate.value) || 0, cargo: Number(cargo.value) || 0, usd: Number(usd.value) || 0 }));
  for (const el of [yuan, rate, cargo, usd, ...inputs.map((i) => i.input), ...extra.map((i) => i.input)]) if (el) el.oninput = preview.draw;
  preview.draw();
  openDialog(d.batch_no ? `${tr("Партия")} №${d.batch_no}` : `${tr("Поставка")} №${d.id}`,
    h("div", { class: "chosen" }, thumb(d.image, cardOf(d), "shot"), h("div", { class: "what" }, h("b", null, cardOf(d)),
      h("span", { class: "sub" }, [d.shop, d.warehouse, d.author].filter(Boolean).join(" · ")))),
    photoLinks(d),
    way ? h("div", null, ...inputs.map((i) => h("div", { class: "line pair" }, h("div", null, i.l.name), i.input || h("b", null, num(i.l.qty)))),
      extra.length ? h("details", null, h("summary", null, "Другие цвета и размеры этого товара"),
        ...extra.map((i) => h("div", { class: "line pair" }, h("div", null, i.l.name), i.input))) : null)
      : table(["Товар", "Заказано", "Приехало", "Брак"], d.lines.map((l) => [l.name, l.qty, l.done_qty || 0, l.defect_qty || 0]), ""),
    edit ? h("div", null,
      h("div", { class: "grid2" }, field("Дата заказа", orderedOn), way ? field("Когда примерно приедет", eta) : null, field("Поставщик", party)),
      h("h2", null, "Деньги партии"),
      h("div", { class: "grid2 two" }, field("Юани за всю партию, ¥", yuan), field("Курс юаня, сум", rate), field("Карго за эту партию, $", cargo), field("Курс доллара, сум", usd)),
      preview.box,
      submit("Сохранить", async () => {
        await api("/api/order", { id: d.id, ordered: orderedOn.value, ...(way ? { eta: eta.value } : {}), party: party.value, total_cny: yuan.value || 0,
          rate_cny: rate.value || 0, cargo_usd: cargo.value || 0, rate_usd: usd.value || 0,
          ...(way ? { lines: [...inputs, ...extra].map((i) => ({ product_id: i.l.product_id, qty: i.input.value || 0 })) } : {}) });
        closeDialog(); toast("Сохранено"); refresh();
      }))
      : h("p", { class: "sub" }, `${tr("Заказан")}: ${shortDate(d.ordered)} · ${way ? tr("Ждём") : tr("Приехал")}: ${shortDate(way ? d.eta : d.arrived_at)}`),
    h("div", { class: "actions" },
      way ? h("button", { class: "btn primary", type: "button", onclick: () => arriveForm(d, rates) }, "📦 Товар приехал")
        : h("button", { class: "btn", type: "button", onclick: () => factForm(d) }, "✏️ Изменить по факту"),
      (d.actions || []).includes("cancel") ? h("button", { class: "btn danger", type: "button", onclick: async () => {
        if (!confirm("Отменить этот заказ? Он уйдёт из «Товары в пути».")) return;
        try { await api("/api/doc/act", { id: d.id, action: "cancel" }); closeDialog(); toast("Заказ отменён"); refresh(); } catch (e) { toast(e.message); }
      } }, "Отменить заказ") : null));
}

// real pieces by colour: used when the goods arrive and when the count turns out to be wrong later
function countLines(d, start) {
  const row = (l, qty, defect) => {
    const good = whole(qty, "Годные: " + l.name), bad = whole(defect || "", "Брак: " + l.name);
    return { product_id: l.product_id, good, bad, el: h("div", { class: "line three" }, h("div", null, l.name, h("span", { class: "sub" }, `${tr("заказано")} ${num(l.qty || 0)}`)), good, bad) };
  };
  const rows = d.lines.map((l) => row(l, start(l), l.defect_qty));
  const more = siblings(d).map((r) => row({ product_id: r.id, name: r.name }, "", ""));
  const all = [...rows, ...more];
  return { all, pieces: () => all.reduce((s, r) => s + (Number(r.good.value) || 0) + (Number(r.bad.value) || 0), 0),
    lines: () => all.map((r) => ({ product_id: r.product_id, qty: r.good.value || 0, defect: r.bad.value || 0 })),
    box: h("div", null, h("div", { class: "line three sub" }, h("span", null, "Цвет, размер"), h("span", null, "Годные"), h("span", null, "Брак")), ...rows.map((r) => r.el),
      more.length ? h("details", null, h("summary", null, "Приехал другой цвет или размер?"), ...more.map((r) => r.el)) : null) };
}
async function sendArrivePhoto(id, file) {
  if (!file.files[0]) return;
  const form = new FormData();
  form.append("id", id); form.append("file", await shrink(file.files[0]));
  await api("/api/order/photo", form);
}

function arriveForm(d, rates) {
  const counted = countLines(d, (l) => l.qty);
  const on = dateInput(state.me.today), rest = h("input", { type: "checkbox" }), file = h("input", { type: "file", accept: "image/*" });
  const money = boss();
  const yuan = decimal(d.total_cny), rate = decimal(d.rate_cny || (rates || {}).cny), cargo = decimal(d.cargo_usd), usd = decimal(d.rate_usd || (rates || {}).usd);
  const total = h("p", null);
  const preview = costPreview(() => ({ pieces: counted.pieces(), cny: Number(yuan.value) || 0, rate: Number(rate.value) || 0, cargo: Number(cargo.value) || 0, usd: Number(usd.value) || 0 }));
  const restBox = h("label", { class: "check" }, rest, " Остаток ещё едет, оставить его «в пути»");
  const draw = () => {
    const got = counted.pieces(), want = ordered(d);
    total.replaceChildren(h("b", null, `${tr("Приехало")} ${num(got)} ${tr("из")} ${num(want)}`),
      got < want ? h("span", { class: "sub" }, "Если остаток не приедет, юани и карго разделятся на то, что приехало.") : "");
    restBox.hidden = got >= want;
    preview.draw();
  };
  for (const el of [yuan, rate, cargo, usd, ...counted.all.flatMap((r) => [r.good, r.bad])]) el.oninput = draw;
  draw();
  openDialog("Товар приехал",
    h("div", { class: "chosen" }, thumb(d.image, cardOf(d), "shot"), h("div", { class: "what" }, h("b", null, cardOf(d) || (d.lines[0] || {}).name),
      h("span", { class: "sub" }, [d.shop, d.batch_no ? `${tr("партия")} №${d.batch_no}` : ""].filter(Boolean).join(" · ")))),
    h("p", { class: "sub" }, "Посчитайте по цветам, что приехало на самом деле. Товар сразу появится в «Мой склад»."),
    counted.box, total, restBox,
    field("Дата прихода", on),
    money ? h("div", null, h("h2", null, "Деньги партии"),
      h("div", { class: "grid2 two" }, field("Карго за эту партию, $", cargo), field("Курс доллара, сум", usd), field("Юани за всю партию, ¥", yuan), field("Курс юаня, сум", rate)), preview.box) : null,
    field("Фото приёмки (если есть брак или недостача)", file),
    submit("Принять на «Мой склад»", async () => {
      await api("/api/order/arrive", { id: d.id, lines: counted.lines(), arrived: on.value, keep_rest: !restBox.hidden && rest.checked,
        ...(money ? { cargo_usd: cargo.value, rate_usd: usd.value, total_cny: yuan.value, rate_cny: rate.value } : {}) });
      let note = "Товар в «Мой склад»";
      try { await sendArrivePhoto(d.id, file); } catch (e) { note = tr("Товар принят, но фото не загрузилось") + ": " + tr(e.message); }
      closeDialog(); toast(note); refresh();
    }));
}

function factForm(d) {
  const counted = countLines(d, (l) => l.done_qty), file = h("input", { type: "file", accept: "image/*" });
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
