"use strict";
// Trips to Uzum: the program gathers invoices of all shops into one car, a person presses one button.

const WEEK = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];
const weekday = (iso) => WEEK[(new Date(iso + "T00:00:00Z").getUTCDay() + 6) % 7];
const tripDate = (iso) => `${shortDate(iso)}, ${tr(weekday(iso))}`;
const STAGES = { transit: ["🚢 Товар ещё в пути", "amber"], here: ["🏠 На моём складе", "green"], none: ["⚠️ Нет на моём складе", "red"], road: ["🚚 Едет на Uzum", "blue"] };
const QUEUE_TAG = { wait: ["Ждёт Uzum", "amber"], making: ["Создаётся", "blue"], check: ["Проверьте в кабинете", "red"], error: ["Не получилось", "red"], late: ["Дата прошла", "red"] };
// where the goods of an invoice are now; the program finds it itself, nobody marks it by hand
function stageOf(i) {
  if (i.doc_id) return "road";
  const asked = new Map();
  for (const x of i.items) asked.set(x.product_id, (asked.get(x.product_id) || 0) + x.qty);
  const enough = (count) => asked.size && [...asked].every(([id, n]) => { const r = state.rows.find((x) => x.id === id); return r && count(r) >= n; });
  return enough((r) => r.good) ? "here" : enough((r) => r.good + r.inbound) ? "transit" : "none";
}
const stageChip = (stage) => chip(...STAGES[stage]);
const madeBy = (i) => (i.auto ? chip(`🤖 ${tr("Система")}${i.made_by ? ` · ${tr("подтвердил")} ${i.made_by}` : ""}`, "blue") : i.made_by ? chip(`👤 ${tr("Вручную")}, ${i.made_by}`) : chip("👤 Создана в кабинете Uzum"));

// found: numbers of the invoices that fit the search and the chosen IPs
async function tripsView(found) {
  const r = await api("/api/trips");
  const ready = r.ready.map((t) => ({ ...t, invoices: t.invoices.filter((i) => found.has(i.id)) })).filter((t) => t.invoices.length);
  return [
    r.plan ? plannedBlock(r.plan) : null,
    h("h2", null, "Рейсы с готовыми накладными"),
    ...(ready.length ? ready.map(readyTrip) : [h("div", { class: "card empty" }, "Накладных с датой впереди пока нет.")]),
  ];
}

// ---------------------------------------------------------------- what the program offers
function plannedBlock(plan) {
  const token = uid(), trips = plan.trips.map((t) => ({ ...t, shops: t.shops.filter(inIp) })).filter((t) => t.shops.length);
  const inputs = [];
  const cards = trips.map((t) => {
    const on = h("input", { type: "checkbox", checked: t.good });
    const facts = h("p", { class: "tripfacts" }), mine = [];
    const draw = () => {
      const pieces = mine.reduce((s, x) => s + (Number(x.input.value) || 0), 0);
      const boxes = mine.reduce((s, x) => s + (x.item.per_box ? Math.ceil((Number(x.input.value) || 0) / x.item.per_box) : 0), 0);
      facts.replaceChildren(h("b", null, `${num(pieces)} ${tr("шт")}`), boxes ? ` · ${num(boxes)} ${tr("кор.")}` : "",
        pieces && t.price ? ` · ${tr("доставка 1 шт")} ${num(Math.round(t.price / pieces))} ${tr("сум")}` : "");
    };
    const shops = t.shops.map((s) => h("details", { class: "goods" },
      h("summary", null, h("b", null, (s.account ? s.account + " · " : "") + s.shop), " ", chip(`${num(s.total)} ${tr("шт")}`, "green"),
        s.items.some((i) => i.urgent) ? chip("скоро кончится", "red") : null),
      h("div", { class: "tripitems" }, s.items.map((item) => {
        const input = whole(item.qty, "Количество: " + item.name);
        const row = { input, item, shop: s };
        input.oninput = draw; mine.push(row);
        const facts1 = item.new ? tr("новый товар, пробная партия") : `Uzum ${num(item.fbo)} · ${tr("в день")} ${num(item.daily)} · ${tr("хватит, дней")} ${item.left === null ? "—" : num(item.left)}`;
        return h("div", { class: "line pair" }, h("div", null, item.name, item.surge ? " 📈" : "", h("span", { class: "sub" }, facts1 + (item.per_box ? ` · ${tr("в коробке")} ${num(item.per_box)}` : "")),
          item.from_transit ? chip(...STAGES.transit) : null), input);
      }))));
    draw();
    inputs.push({ trip: t, on, mine });
    return h("div", { class: "card trip" + (t.urgent ? " soon" : "") },
      h("label", { class: "check triphead" }, on, h("b", null, `🚚 ${tr("Рейс")} ${tripDate(t.day)}`), h("span", { class: "sub" }, `${tr("накладных")}: ${t.shops.length}`)),
      facts, t.note ? h("p", { class: t.good ? "sub" : "error" }, t.note) : null,
      t.no_box ? h("p", { class: "sub" }, `${tr("Не вписано, сколько штук в коробке")}: ${t.no_box} SKU`) : null, ...shops);
  });
  const held = plan.held.filter(inIp);
  const asked = () => inputs.filter((x) => x.on.checked).map((x) => {
    const shops = new Map();
    for (const { input, item, shop } of x.mine) {
      if (!(Number(input.value) > 0)) continue;
      if (!shops.has(shop.shop_id)) shops.set(shop.shop_id, { shop_id: shop.shop_id, items: [] });
      shops.get(shop.shop_id).items.push({ sku_id: item.sku_id, qty: Number(input.value) });
    }
    return { day: x.trip.day, shops: [...shops.values()] };
  }).filter((t) => t.shops.length);
  const create = submit("✅ Создать всё", async () => {
    const chosen = asked(), count = chosen.reduce((s, t) => s + t.shops.length, 0);
    if (!count) throw new Error("Отметьте хотя бы один рейс");
    if (!confirm(`${tr("Создать накладные в Uzum")}: ${count}?`)) return;
    await api("/api/trips/approve", { token, trips: chosen });
    toast("Принято. Программа создаёт накладные, о каждой напишет в группу"); refresh();
  });
  return h("section", { class: "planned" },
    h("div", { class: "head" }, h("h2", null, "🤖 Программа предлагает"), h("div", { class: "actions" },
      h("button", { class: "btn", type: "button", onclick: boxSizeForm }, "📦 Штук в коробке"),
      atLeast("owner") ? h("button", { class: "btn", type: "button", onclick: () => tripSettings(plan.settings) }, "⚙️ Настройки") : null)),
    ...(cards.length ? [h("p", { class: "sub" }, "Количество можно поменять. Без кнопки «Создать всё» в Uzum ничего не создаётся."), ...cards, create]
      : [h("div", { class: "card empty" }, "Сейчас везти нечего: на Uzum товара хватает или на вашем складе и в пути его нет.")]),
    held.length ? h("details", { class: "card" }, h("summary", null, `${tr("Нужно на Uzum, но пока не едет")}: ${held.length}`),
      table(["SKU", "Магазин", "Нужно", "Почему"], held.map((x) => [x.name, x.shop, x.qty, x.why]), "")) : null,
    plan.queue.length ? h("div", null, h("h2", null, "Очередь на создание"), ...plan.queue.map(queueCard)) : null);
}
function queueCard(q) {
  const send = async (again) => {
    if (!again && !confirm("Убрать эту накладную из очереди?")) return;
    if (again && q.status === "check" && !confirm("Вы проверили кабинет Uzum и этой накладной там нет? Иначе создастся вторая.")) return;
    try { await api("/api/trips/queue", { id: q.id, again }); toast("Готово"); } catch (e) { toast(e.message); }
    render();
  };
  return h("div", { class: "card" }, h("div", { class: "head" }, h("b", null, `${q.shop} · ${tripDate(q.day)}`), chip(...(QUEUE_TAG[q.status] || QUEUE_TAG.wait))),
    h("p", null, `${num(q.total)} ${tr("шт")} · ${q.items.slice(0, 5).map((i) => `${i.name}: ${num(i.qty)}`).join("; ")}`),
    q.note ? h("p", { class: "sub" }, q.note) : null,
    q.status === "making" ? null : h("div", { class: "actions" },
      q.status === "wait" ? null : h("button", { class: "btn", type: "button", onclick: () => send(true) }, "Попробовать ещё раз"),
      h("button", { class: "btn danger", type: "button", onclick: () => send(false) }, "Убрать")));
}

// ---------------------------------------------------------------- a trip whose invoices exist: one button when the car leaves
function readyTrip(t) {
  const waitingOnes = t.invoices.filter((i) => i.stage !== "road");
  const boxes = t.boxes ? ` · ${num(t.boxes)} ${tr("кор.")}` : "", pieces = t.invoices.reduce((s, i) => s + i.total, 0);
  return h("div", { class: "card trip" + (waitingOnes.some((i) => i.stage !== "here") ? " soon" : "") },
    h("div", { class: "head" }, h("b", { class: "when" }, `🚚 ${tripDate(t.day)}`), waitingOnes.length ? null : chip(...STAGES.road)),
    h("p", { class: "sub" }, [`${num(pieces)} ${tr("шт")}${boxes}`, t.price && pieces ? `${tr("доставка 1 шт")} ${num(Math.round(t.price / pieces))} ${tr("сум")}` : "", t.stock && "📍 " + t.stock].filter(Boolean).join(" · ")),
    h("div", { class: "tripitems" }, t.invoices.map((i) => h("div", { class: "tripinvoice" },
      h("div", null, h("b", null, i.shop), h("span", { class: "sub" }, `№${i.number || "?"} · ${num(i.total)} ${tr("шт")} · ${slotText(i.slot)}`)),
      h("div", { class: "chips" }, stageChip(i.stage), madeBy(i))))),
    waitingOnes.length ? h("div", { class: "actions" }, h("button", { class: "btn primary", type: "button", onclick: () => departForm(t, waitingOnes) }, "🚚 Машина уехала")) : null);
}
function departForm(t, invoices) {
  const wh = select(state.me.warehouses.map((w) => [String(w.id), w.name]), String(state.warehouse || state.me.warehouses[0].id));
  const rows = invoices.map((i) => ({ i, on: h("input", { type: "checkbox", checked: i.stage === "here" }) }));
  openDialog(`${tr("Машина уехала")} · ${shortDate(t.day)}`,
    h("p", { class: "sub" }, "Отметьте накладные, которые уехали. Их товар спишется с «Мой склад», статус станет «Едет на Uzum»."),
    ...rows.map((r) => h("label", { class: "check" }, r.on, h("span", null, h("b", null, r.i.shop), ` №${r.i.number || "?"} · ${num(r.i.total)} ${tr("шт")} `, r.i.stage !== "here" ? chip("товара не хватает на складе", "red") : null))),
    state.me.warehouses.length > 1 ? field("С какого склада", wh) : null,
    submit("🚚 Да, уехала", async () => {
      const ids = rows.filter((r) => r.on.checked).map((r) => r.i.id);
      if (!ids.length) throw new Error("Отметьте накладные, которые уехали");
      const r = await api("/api/trips/depart", { ids, warehouse_id: wh.value });
      closeDialog(); toast(`${tr("Едет на Uzum")}: ${num(r.total)} ${tr("шт")}`); refresh();
    }));
}

// ---------------------------------------------------------------- settings
function tripSettings(s) {
  const n = (key) => h("input", { type: "number", min: "0", inputmode: "numeric", value: s[key] });
  const f = Object.fromEntries(["min_boxes", "price", "reserve_days", "limit_day", "burn_days", "first_qty"].map((k) => [k, n(k)]));
  const days = WEEK.map((name, i) => ({ i, on: h("input", { type: "checkbox", checked: s.days.includes(i) }), name }));
  const stock = h("input", { value: s.stock, maxlength: "120", placeholder: "пусто: как в прошлый раз" });
  const kinds = [...new Set(state.rows.map((r) => r.category).filter(Boolean))].sort();
  const limits = kinds.map((name) => ({ name, input: h("input", { type: "number", min: "0", inputmode: "numeric", value: s.limits[name] ?? "", placeholder: String(s.limit_day) }) }));
  openDialog("Настройки рейсов",
    h("p", null, "В какие дни вы возите товар на Uzum (ничего не отмечено — в любой день):"),
    h("div", { class: "days" }, days.map((d) => h("label", { class: "check" }, d.on, d.name))),
    h("div", { class: "grid2" },
      field("Минимум коробок в рейсе (0 — не важно)", f.min_boxes), field("Цена одного рейса, сум", f.price),
      field("Запас после прихода товара, дней", f.reserve_days), field("За сколько дней спрашивать, если товара ещё нет", f.burn_days),
      field("Новый товар без продаж: сколько штук везти", f.first_qty), field("Склад Uzum (часть названия)", stock)),
    h("h2", null, "Лимит платного хранения"),
    field("Не больше, сум в день на одну карточку (0 — без лимита)", f.limit_day),
    limits.length ? h("details", null, h("summary", null, "Свой лимит для категорий (одежда, электроника…)"),
      ...limits.map((l) => h("div", { class: "line pair" }, h("div", null, l.name), l.input))) : null,
    submit("Сохранить", async () => {
      await api("/api/trips/settings", { ...Object.fromEntries(Object.entries(f).map(([k, el]) => [k, el.value])), stock: stock.value,
        days: days.filter((d) => d.on.checked).map((d) => d.i), limits: Object.fromEntries(limits.map((l) => [l.name, l.input.value])) });
      closeDialog(); toast("Сохранено"); render();
    }),
    h("button", { class: "btn", type: "button", onclick: async () => {
      try { autoplanSettings((await api("/api/autoplan")).settings); } catch (e) { toast(e.message); }
    } }, "На сколько дней продаж везти товар"));
}
function boxSizeForm() {
  const list = h("div"), search = h("input", { type: "search", placeholder: "Название, SKU или магазин", "aria-label": "Найти товар", oninput: () => draw() });
  const draw = () => {
    const q = search.value.trim().toLowerCase();
    const groups = grouped(scoped().filter((r) => r.on_uzum && (!q || matches(r, q)))).sort((a, b) => b.sold - a.sold).slice(0, 40);
    list.replaceChildren(...groups.map((g) => {
      const now = g.items.find((r) => r.per_box);
      const input = whole(now ? now.per_box : "", "Штук в коробке: " + g.name);
      input.onchange = async () => {
        try {
          await api("/api/per-box", { ids: g.items.map((r) => r.id), qty: input.value || 0 });
          for (const r of state.rows) if (r.group === g.id) r.per_box = Number(input.value) || 0;
          toast("Сохранено");
        } catch (e) { toast(e.message); }
      };
      return h("div", { class: "line pair" }, h("div", null, thumb(g.image, g.name, "thumb"), g.name, h("span", { class: "sub" }, (g.items[0].shops || []).join(", "))), input);
    }), groups.length ? h("span") : h("p", { class: "sub" }, "Ничего не найдено."));
  };
  openDialog("Штук в коробке", h("p", { class: "sub" }, "Впишите один раз на товар. По этому числу программа считает коробки в рейсе. Сохраняется сразу."), search, list);
  draw();
}
