"use strict";
// Automatic invoices: the program shows what runs out on Uzum, a person ticks and takes. Batches with the tick go by themselves.

const WEEK = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];
const weekday = (iso) => WEEK[(new Date(iso + "T00:00:00Z").getUTCDay() + 6) % 7];
const tripDate = (iso) => `${shortDate(iso)}, ${tr(weekday(iso))}`;
const STAGES = { transit: ["🚢 Товар ещё в пути", "amber"], here: ["🏠 На моём складе", "green"], none: ["⚠️ Нет на моём складе", "red"], uzum: ["🏬 Уже на складе Uzum", "blue"] };
const QUEUE_TAG = { wait: ["Ждёт Uzum", "amber"], making: ["Создаётся", "blue"], check: ["Проверьте в кабинете", "red"], error: ["Не получилось", "red"], late: ["Дата прошла", "red"] };
const LEVELS = { red: ["🔴 Закончилось на Uzum", "red"], orange: ["🟠 Скоро закончится", "amber"], yellow: ["🟡 Можно пополнить", ""] };
const LEVEL_ORDER = ["red", "orange", "yellow"];
// where the goods of an invoice are now; the program finds it itself, nobody marks it by hand
function stageChip(i) {
  if (i.state === "accepting") return chip(...STAGES.uzum);
  const w = i.where;
  if (!w) return null;
  if (w.away) return chip(`🚢 ${tr("Едет, партия")} №${w.batch_no}${w.eta ? `, ${tr("ждём")} ${shortDate(w.eta)}` : ""}`, "amber");
  return chip(...STAGES[w.stage]);
}
const madeBy = (i) => (i.auto ? chip(`🤖 ${tr("Система")}${i.made_by ? ` · ${tr("подтвердил")} ${i.made_by}` : ""}`, "blue") : i.made_by ? chip(`✍️ ${tr("Вручную")}, ${i.made_by}`) : chip("✍️ Создана в кабинете Uzum"));

// ---------------------------------------------------------------- the table
async function autoView(q = "") {
  const r = await api("/api/refill"), s = r.settings, token = uid();
  const rows = [], cards = r.cards.filter((c) => inIp(c) && (!q || [c.title, c.title_uz, c.shop, c.account, ...c.items.map((i) => i.name)].some((v) => String(v || "").toLowerCase().includes(q))));
  const foot = h("div", { class: "takebar" }), on = dateInput("");
  const box = (c) => Math.max(c.box, 0);
  const split = (n, b) => (b ? [...Array(Math.floor(n / b)).fill(b), ...(n % b ? [n % b] : [])] : n ? [n] : []);
  const draw = () => {
    let pieces = 0, invoices = 0;
    for (const c of cards) {
      const n = c.items.reduce((sum, i) => sum + (i.ui.on.checked ? Number(i.ui.qty.value) || 0 : 0), 0), parts = split(n, box(c));
      pieces += n; invoices += parts.length;
      c.sum.textContent = n ? `${tr("Накладных")}: ${parts.length} (${parts.slice(0, 8).join(" + ")}${parts.length > 8 ? " …" : ""})` : "";
    }
    // the car is shared by all shops: a day that already has invoices makes a piece cheaper
    const best = r.days.filter((d) => (on.value ? d.day === on.value : true)).reduce((m, d) => Math.max(m, d.total), 0), inCar = pieces + best;
    foot.replaceChildren(h("div", null, h("b", null, `${tr("Выбрано")}: ${num(pieces)} ${tr("шт")}, ${tr("накладных")} ${invoices}`),
      pieces && s.car_price ? h("span", { class: "sub" + (inCar < s.car_min ? " red" : "") }, `${tr("В машине")} ${num(inCar)} ${tr("шт")}: ${tr("доставка 1 шт")} ${num(Math.round(s.car_price / inCar))} ${tr("сум")}` +
        (inCar < s.car_min ? ` (${tr("при")} ${num(s.car_min)} ${tr("шт было бы")} ${num(Math.round(s.car_price / s.car_min))})` : "")) : ""),
      field("Дата (не обязательно)", on), take);
  };
  on.onchange = draw;
  const take = submit("Взять накладную", async () => {
    const items = rows.filter((x) => x.ui.on.checked && Number(x.ui.qty.value) > 0).map((x) => ({ sku_id: x.sku_id, qty: Number(x.ui.qty.value) }));
    if (!items.length) throw new Error("Отметьте товары и впишите количество");
    if (!r.connected) throw new Error("Сначала войдите в кабинет Uzum: Ещё → Вход в кабинет");
    if (!confirm(`${tr("Создать накладные в Uzum")}?\n${foot.firstChild.textContent}`)) return;
    const done = await api("/api/refill/take", { token, items, day: on.value });
    toast(`${tr("Принято. Накладных")}: ${done.count}, ${shortDate(done.day)}`); refresh();
  });
  const row = (c, i) => {
    const cell = (label, value, cls) => h("div", { class: "cell" + (cls ? " " + cls : "") }, h("span", { class: "sub" }, label), value.nodeType ? value : h("b", null, value));
    i.ui = { on: h("input", { type: "checkbox", checked: false, "aria-label": "Взять: " + i.name }), qty: whole(i.qty || "", "Сколько везти: " + i.name) };
    i.ui.on.onchange = draw;
    i.ui.qty.oninput = () => { i.ui.on.checked = Number(i.ui.qty.value) > 0; draw(); };
    const daily = decimal(i.daily || "");
    daily.setAttribute("aria-label", "Продаж в день: " + i.name);
    daily.onchange = async () => { try { await api("/api/refill/daily", { sku_id: i.sku_id, daily: daily.value || 0 }); toast("Сохранено"); render(); } catch (e) { toast(e.message); } };
    rows.push(i);
    return h("div", { class: "refrow " + i.level }, h("label", { class: "tick" }, i.ui.on), photo(i.image, i.name),
      h("div", { class: "what" }, h("span", null, i.name), h("span", { class: "chips" }, i.new ? chip("🆕 Новый товар", "blue") : null, i.est && i.daily ? chip("оценка") : null, i.own ? chip("вписано вручную") : null)),
      h("div", { class: "cells" }, cell("На Uzum", num(i.fbo) + (i.coming ? ` + ${num(i.coming)}` : ""), i.fbo ? "" : "red"), cell("В день", daily),
        cell("Хватит, дней", i.left === null ? "—" : `${num(Math.floor(i.left))}${i.ends ? ` (${i.ends.slice(8)}.${i.ends.slice(5, 7)})` : ""}`, i.level === "red" ? "red" : ""), cell("Наш склад", num(i.stock)), cell("Везти", i.ui.qty)));
  };
  const card = (c) => {
    c.sum = h("b", { class: "boxes" });
    const all = h("button", { class: "btn", type: "button", onclick: () => { const next = !c.items.every((i) => i.ui.on.checked); for (const i of c.items) i.ui.on.checked = next && Number(i.ui.qty.value) > 0; draw(); } }, "Выбрать всё");
    return h("div", { class: "card refcard " + c.level }, h("div", { class: "head" }, h("div", null, h("b", null, pick(c.title, c.title_uz)), h("span", { class: "sub" }, (c.account ? c.account + " · " : "") + c.shop + (c.box ? ` · ${tr("в коробке")} ${num(c.box)}` : ""))), all),
      c.note ? h("p", { class: "sub" }, c.note) : null, ...c.items.map((i) => row(c, i)), c.sum);
  };
  const days = r.days.filter((d) => d.lack && r.settings.car_min).slice(0, 6);
  const blocks = LEVEL_ORDER.flatMap((lv) => {
    const mine = cards.filter((c) => c.level === lv);
    return mine.length ? [h("h2", null, `${tr(LEVELS[lv][0])} (${mine.length})`), ...mine.map(card)] : [];
  });
  draw();
  const lateOnes = r.late;
  return [
    lateOnes.length ? h("section", null, h("h2", null, `${tr("Накладные под угрозой")} (${lateOnes.length})`), ...lateOnes.map(lateCard)) : null,
    h("div", { class: "head" }, h("p", { class: "sub" }, "Программа только советует. Отметьте товары, поправьте количество и нажмите «Взять накладную». Одна коробка — одна накладная."),
      h("div", { class: "actions" },
        r.checked ? chip("✅ Сегодня проверено", "green") : h("button", { class: "btn primary", type: "button", onclick: async () => {
          try { await api("/api/refill/checked", {}); toast("Отмечено: проверено"); refresh(); } catch (e) { toast(e.message); } } }, "✅ Проверил"),
        h("button", { class: "btn", type: "button", onclick: boxSizeForm }, "📦 Штук в коробке"),
        atLeast("owner") ? h("button", { class: "btn", type: "button", onclick: () => refillSettings(s) }, "⚙️ Настройки") : null)),
    days.length ? h("div", { class: "card daysload" }, h("b", null, "Машины по дням"), ...days.map((d) => h("span", { class: "sub" }, `${tripDate(d.day)}: ${num(d.total)} ${tr("из")} ${num(s.car_min)} ${tr("шт")}, ${tr("не хватает")} ${num(d.lack)}`))) : null,
    ...(blocks.length ? [...blocks, foot] : [h("div", { class: "card empty" }, "Везти нечего: на Uzum товара хватает или на вашем складе его нет.")]),
    r.gone ? h("p", null, `${tr("Закончились, но у нас их нет")}: ${num(r.gone)} `, h("button", { class: "btn", type: "button", onclick: () => { state.report = "purchase"; go("reports"); } }, "Что заказать")) : null,
    r.queue.length ? h("div", null, h("h2", null, "Очередь на создание"), ...r.queue.map(queueCard)) : null,
  ];
}

// an invoice whose goods do not come in time: a new date, a cancel, or «we make it»
function lateCard(x) {
  const done = async (work) => { try { toast((await work()) || "Готово"); } catch (e) { return toast(e.message); } refresh(); };
  return h("div", { class: "card supply soon" }, h("div", { class: "head" }, h("b", null, x.title), chip(shortDate(x.day), "red")),
    h("p", null, chip(x.why, "red"), x.decided ? chip("⏳ Решили ждать", "amber") : null),
    h("p", { class: "sub" }, x.items.slice(0, 6).map((i) => `${i.name}: ${num(i.qty)}`).join("; ")),
    h("p", { class: x.fine ? "error" : "sub" }, x.fine ? "До приёмки меньше 48 часов: за отмену Uzum возьмёт штраф." : "Отмена бесплатная: до приёмки больше 48 часов."),
    h("div", { class: "actions" },
      x.batch ? h("button", { class: "btn primary", type: "button", onclick: () => moveForm(x) }, "📅 Перенести дату") : null,
      x.less ? h("button", { class: "btn primary", type: "button", onclick: () => done(async () => { await api("/api/refill/less", { id: x.id }); return "Записано: везём сколько есть"; }) }, "Везём сколько есть") : null,
      x.less ? h("button", { class: "btn", type: "button", onclick: () => { state.inv = "auto"; go("invoices"); } }, "Взять новую накладную") : null,
      x.decided ? null : h("button", { class: "btn", type: "button", onclick: () => done(async () => (await api("/api/refill/wait", { id: x.id })).text) }, "⏳ Успеем"),
      h("button", { class: "btn danger", type: "button", onclick: () => askCancel([{ id: x.id, title: x.title }], "Отменить эту накладную в Uzum?") }, "✕ Отменить")));
}
function moveForm(x) {
  const on = dateInput("");
  openDialog("Когда теперь приедет товар?", h("p", null, x.title), field("Новая дата прихода", on),
    h("p", { class: "sub" }, "Все накладные этой партии перейдут на ближайшую свободную дату после прихода."),
    submit("📅 Перенести", async () => { const r = await api("/api/order/move", { id: x.batch, eta: on.value }); closeDialog(); toast(r.lines.join("\n")); refresh(); }));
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

// ---------------------------------------------------------------- settings
function refillSettings(s) {
  const n = (key) => h("input", { type: "number", min: "0", inputmode: "numeric", value: s[key] });
  const f = Object.fromEntries(["cover", "soon", "more", "reserve_days", "car_min", "car_price", "limit_day", "burn_days", "free_days"].map((k) => [k, n(k)]));
  const stock = h("input", { value: s.stock, maxlength: "120", placeholder: "пусто: как в прошлый раз" });
  const kinds = [...new Set(state.rows.map((r) => r.category).filter(Boolean))].sort();
  const limits = kinds.map((name) => ({ name, input: h("input", { type: "number", min: "0", inputmode: "numeric", value: s.limits[name] ?? "", placeholder: String(s.limit_day) }) }));
  openDialog("Настройки автоматических накладных",
    h("div", { class: "grid2" },
      field("Запас на Uzum, на сколько дней продаж везём", f.cover), field("Дней на упаковку после прихода товара", f.reserve_days),
      field("🟠 Скоро закончится: осталось дней до", f.soon), field("🟡 Можно пополнить: осталось дней до", f.more),
      field("Минимум штук в машине", f.car_min), field("Цена одной машины, сум", f.car_price),
      field("За сколько дней спрашивать, если товара ещё нет", f.burn_days), field("Бесплатное хранение нового товара, дней", f.free_days),
      field("Склад Uzum (часть названия)", stock)),
    h("h2", null, "Лимит платного хранения"),
    field("Не больше, сум в день на одну карточку (0 — без лимита)", f.limit_day),
    limits.length ? h("details", null, h("summary", null, "Свой лимит для категорий (одежда, электроника…)"),
      ...limits.map((l) => h("div", { class: "line pair" }, h("div", null, l.name), l.input))) : null,
    submit("Сохранить", async () => {
      await api("/api/trips/settings", { ...Object.fromEntries(Object.entries(f).map(([k, el]) => [k, el.value])), stock: stock.value,
        limits: Object.fromEntries(limits.map((l) => [l.name, l.input.value])) });
      closeDialog(); toast("Сохранено"); render();
    }));
}
function boxSizeForm() {
  const list = h("div"), search = h("input", { type: "search", placeholder: "Название, SKU или магазин", "aria-label": "Найти товар", oninput: () => draw() });
  const draw = () => {
    const q = search.value.trim().toLowerCase();
    const groups = grouped(scoped().filter((r) => r.on_uzum && (!q || matches(r, q)))).sort((a, b) => b.sold - a.sold).slice(0, 40);
    list.replaceChildren(...groups.map((g) => {
      const now = g.items.find((r) => r.per_box);
      const input = whole(now ? now.per_box : "", "Штук в коробке: " + g.name);
      const full = h("input", { type: "checkbox", checked: g.items.some((r) => r.full_box) });
      input.onchange = full.onchange = async () => {
        try {
          await api("/api/per-box", { ids: g.items.map((r) => r.id), qty: input.value || 0, full: full.checked });
          for (const r of state.rows) if (r.group === g.id) { r.per_box = Number(input.value) || 0; r.full_box = full.checked ? 1 : 0; }
          toast("Сохранено");
        } catch (e) { toast(e.message); }
      };
      return h("div", { class: "line pair" }, h("div", null, thumb(g.image, g.name, "thumb"), g.name, h("span", { class: "sub" }, (g.items[0].shops || []).join(", ")),
        h("label", { class: "check" }, full, " Только полные коробки")), input);
    }), groups.length ? h("span") : h("p", { class: "sub" }, "Ничего не найдено."));
  };
  openDialog("Штук в коробке", h("p", { class: "sub" }, "Впишите один раз на товар. Одна коробка — одна накладная. Обычно можно везти и половину коробки, галочка это запрещает. Сохраняется сразу."), search, list);
  draw();
}
