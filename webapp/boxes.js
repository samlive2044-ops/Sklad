// Boxes on the shelves: where the goods stand, which box to open first, stickers.
const boxView = { q: "", sel: new Set() };

const boxLine = (i) => h("li", null, `${i.name} — ${num(i.qty)} шт`);
const placeTag = (place) => h("span", { class: "tag " + (place ? "green" : "amber") }, place || "без полки");
const chosenWarehouse = () => String(state.warehouse || state.me.warehouses[0].id);
// the same letters typed on a Russian keyboard mean the same shelf, as on the server
const latin = (text) => String(text).toUpperCase().replace(/[АВЕКМНОРСТХ]/g, (c) => "ABEKMHOPCTX"["АВЕКМНОРСТХ".indexOf(c)]);
const shelfOf = (code) => latin(code.replace(/^S:/i, ""));

async function boxesPage() {
  const wid = chosenWarehouse();
  const data = await api("/api/boxes?warehouse=" + wid);
  const list = h("div"), host = h("div");
  const draw = () => {
    const q = boxView.q.trim().toLowerCase();
    const has = (values) => !q || values.some((v) => latin(v).includes(latin(q)));
    const boxes = data.boxes.filter((b) => has([b.id, b.place, ...b.items.map((i) => i.name)]));
    const loose = data.loose.filter((i) => has([i.name]));
    const places = [...new Set(boxes.map((b) => b.place))];
    for (const id of [...boxView.sel]) if (!data.boxes.some((b) => b.id === id)) boxView.sel.delete(id);
    const manyBar = atLeast("senior") && boxes.length ? h("div", { class: "card actions" },
      h("b", null, `${tr("Выбрано коробок")}: ${boxView.sel.size}`),
      h("button", { class: "btn", type: "button", onclick: () => { boxes.forEach((b) => boxView.sel.add(b.id)); draw(); } }, "Выбрать все на экране"),
      boxView.sel.size ? h("button", { class: "btn", type: "button", onclick: () => { boxView.sel.clear(); draw(); } }, "Снять выбор") : null,
      boxView.sel.size ? h("button", { class: "btn danger", type: "button", onclick: () => disbandDialog([...boxView.sel]) },
        "Расформировать выбранные") : null) : null;
    list.replaceChildren(...[
      manyBar,
      h("div", { class: "card" }, h("b", null, "Как работают коробки"),
        h("p", { class: "sub" }, "Коробка — это номер на настоящей коробке: по нему видно, где лежит товар и какую открыть первой. Остаток на складе от коробок не меняется."),
        h("p", { class: "sub" }, "Сделали по ошибке? Откройте коробку и нажмите «Расформировать»: товар вернётся в «Без коробки», остаток не изменится."),
        h("p", { class: "sub" }, "Чтобы убрать с коробкой и сам товар со склада, сделайте «Пересчёт» или «Списание».")),
      loose.length ? h("div", { class: "card" }, h("b", null, `Без коробки: ${loose.length}`),
        h("p", { class: "sub" }, "Этот товар есть на складе, но ещё не записано, в какой коробке он лежит."),
        ...loose.slice(0, 100).map((i) => h("div", { class: "line pair" },
          h("div", null, i.name, h("span", { class: "sub" }, `${num(i.qty)} шт`)),
          h("button", { class: "btn primary", type: "button", onclick: () => packForm(i, wid) }, "Разложить")))) : null,
      ...places.flatMap((place) => [h("h2", null, place || "Без полки"),
        h("div", { class: "boxgrid" }, ...boxes.filter((b) => b.place === place).slice(0, 200).map((b) =>
          h("div", { style: "position:relative" },
            atLeast("senior") ? h("input", { type: "checkbox", checked: boxView.sel.has(b.id), "aria-label": "Выбрать коробку " + b.id,
              style: "position:absolute;top:10px;right:10px;width:22px;height:22px;z-index:2",
              onchange: (e) => { if (e.target.checked) boxView.sel.add(b.id); else boxView.sel.delete(b.id); draw(); } }) : null,
            h("button", { class: "card boxcard", type: "button", onclick: () => boxDialog(b.id) },
              h("strong", null, "№ " + b.id), h("ul", null, b.items.map(boxLine))))))]),
      !loose.length && !boxes.length ? h("div", { class: "card empty" },
        q ? "Ничего не найдено." : "Коробок пока нет. Сначала внесите товар на склад, потом разложите его по коробкам.") : null,
    ].filter(Boolean));
  };
  const search = h("input", { type: "search", value: boxView.q, placeholder: "Номер коробки, полка или товар",
    "aria-label": "Найти коробку", oninput: (e) => { boxView.q = e.target.value; draw(); } });
  const warehouses = state.me.warehouses.map((w) => [String(w.id), w.name]);
  draw();
  return [h("div", { class: "head" }, h("h1", null, "Коробки"),
      atLeast("senior") ? h("button", { class: "btn", type: "button", onclick: shelfForm }, "🏷 Наклейки полок") : null),
    h("div", { class: "filters" },
      warehouses.length > 1 ? select(warehouses, wid, (e) => { state.warehouse = e.target.value; refresh(); }) : null, search,
      h("button", { class: "btn primary", type: "button",
        onclick: () => scan(host, scanned, { title: "Наведите на QR полки или штрихкод товара", square: true }) }, "📷 Сканировать")),
    host, list];
}

// taking boxes apart: by default only the labels go, the stock stays; the goods can also be written off (the owner confirms)
function disbandDialog(ids) {
  const off = h("input", { type: "checkbox" });
  const reason = h("input", { maxlength: "200", placeholder: "например, товара нет в наличии" });
  const why = h("div", { hidden: true }, field("Причина списания", reason));
  off.addEventListener("change", () => { why.hidden = !off.checked; });
  openDialog(ids.length > 1 ? `${tr("Расформировать коробок")}: ${ids.length}` : tr("Расформировать коробку"),
    h("p", null, "Товар вернётся в «Без коробки». Остаток на складе не изменится."),
    h("label", { class: "check" }, off, " Ещё и списать этот товар со склада"),
    h("p", { class: "sub" }, "Для этого создаётся «Списание». Остаток уменьшится, только когда владелец подтвердит его в «Заданиях»."),
    why,
    submit("Расформировать", async () => {
      const r = await api("/api/box/disband", { ids, writeoff: off.checked, reason: reason.value });
      boxView.sel.clear(); closeDialog();
      toast(r.writeoffs.length ? `${tr("Расформировано коробок")}: ${r.boxes}. ${tr("Списание ждёт подтверждения в «Заданиях»")}` : `${tr("Расформировано коробок")}: ${r.boxes}`);
      refresh();
    }));
}

function scanned(code) {
  const product = state.rows.find((r) => r.barcode && r.barcode === code);
  boxView.q = /^S:/i.test(code) ? shelfOf(code) : product ? product.name : code;
  render();
}

function scanShelf(host, input) {
  return h("button", { class: "btn", type: "button",
    onclick: () => scan(host, (code) => { input.value = shelfOf(code); }, { title: "Наведите на QR полки", square: true }) },
    "📷 Сканировать полку");
}

// pieces that are on the books go into one box or into several equal ones
function packForm(item, wid) {
  const qty = h("input", { type: "number", min: "1", inputmode: "numeric", value: item.qty });
  const copies = h("input", { type: "number", min: "1", max: "200", inputmode: "numeric", value: 1 });
  const place = h("input", { placeholder: "например A-1-2", autocapitalize: "characters" });
  const host = h("div");
  const key = uid();
  openDialog("Разложить по коробкам",
    h("p", null, h("b", null, item.name), h("span", { class: "sub" }, `без коробки ${num(item.qty)} шт`)),
    field("Сколько штук в одной коробке", qty),
    field("Сколько таких коробок", copies),
    field("Полка", place),
    scanShelf(host, place),
    host,
    submit("Записать", async () => {
      const r = await api("/api/boxes", { warehouse_id: wid, product_id: item.product_id, qty: qty.value,
        copies: copies.value, place: place.value, client_key: key });
      const today = Date.now() / 1000;
      const labels = r.ids.map((id) => boxLabel(id, item.name, qty.value, today));
      await refresh();
      openDialog("Напишите номер на коробке",
        h("p", { class: "boxnumbers" }, r.ids.map((id) => "№ " + id).join(", ")),
        h("p", { class: "sub" }, "Напечатайте наклейки и клейте на ту сторону, которую видно. Без принтера напишите номер маркером."),
        printRow(labels),
        h("button", { class: "btn primary", type: "button", onclick: closeDialog }, "Готово"));
    }));
}

async function boxDialog(id) {
  let box;
  try { box = await api("/api/box?id=" + id); } catch (e) { return toast(e.message); }
  const place = h("input", { value: box.place, placeholder: "например A-1-2", autocapitalize: "characters" });
  const host = h("div");
  const correct = (i) => {
    const input = h("input", { type: "number", min: "0", inputmode: "numeric", value: i.qty, "aria-label": "Сколько в коробке: " + i.name,
      onchange: async () => {
        try { await api("/api/box/item", { id: box.id, product_id: i.product_id, qty: input.value || 0 }); toast("Сохранено"); refresh(); }
        catch (e) { toast(e.message); input.value = i.qty; }
      } });
    return h("div", { class: "line pair" }, h("div", null, i.name), input);
  };
  openDialog(`Коробка № ${box.id}`,
    h("p", null, placeTag(box.place), " ", h("span", { class: "sub" }, box.warehouse)),
    box.items.length ? null : h("p", { class: "sub" }, "Коробка пустая."),
    atLeast("senior") ? h("div", null, ...box.items.map(correct)) : h("ul", null, box.items.map(boxLine)),
    field("Переставить на полку", place),
    scanShelf(host, place),
    host,
    submit("Сохранить полку", async () => {
      await api("/api/box/place", { id: box.id, place: place.value });
      closeDialog(); toast("Коробка переставлена"); refresh();
    }),
    atLeast("senior") ? h("button", { class: "btn danger", type: "button", onclick: () => disbandDialog([box.id]) },
      "Расформировать коробку") : null,
    printRow([boxLabel(box.id, box.items.map((i) => i.name).join(", "),
      box.items.reduce((sum, i) => sum + i.qty, 0), box.received)]));
}

// which boxes to open for a shipment, or which ones were opened
async function pickDialog(doc) {
  let data;
  try { data = await api("/api/pick?doc=" + doc.id); } catch (e) { return toast(e.message); }
  openDialog(data.planned ? "Откуда брать" : "Откуда взяли",
    ...data.lines.map((l) => h("div", { class: "card" }, h("b", null, `${l.name} — ${num(l.need)} шт`),
      h("ul", null, l.take.map((t) => h("li", null, h("b", null, "№ " + t.id), " · ", t.place || "без полки", ` · ${num(t.qty)} шт`)),
        l.loose ? h("li", null, `без коробки — ${num(l.loose)} шт`) : null))));
}

// ---------------------------------------------------------------- stickers
// A box travels on to Uzum, so it carries no code anybody could scan by mistake: only our number, big.
// A shelf never leaves the warehouse, its sticker has a QR.
const BOX_SIZES = { "58x40": LABEL_SIZES["58x40"], "a4-70x37": LABEL_SIZES["a4-70x37"],
  "a4-105x148": { w: 105, h: 148.5, cols: 2, rows: 2 } };
let boxSize = BOX_SIZES[stored("sklad-box-size", "")] ? stored("sklad-box-size", "") : "58x40";
const sizeTitle = (s) => (s.cols ? "Лист A4 " : "Термопринтер ") + sizeName(s);

const dims = (size) => `width:${size.w}mm;height:${size.cols ? size.h : size.h - 0.4}mm`;
function numberSticker(item, size) {
  const unit = Math.min(size.w, size.h * 1.5); // the text is measured by the sticker
  return h("div", { class: "sticker numbersticker", style: `--u:${unit};${dims(size)}` },
    h("small", null, "коробка · quti"), h("b", null, item.big), h("span", null, item.name), h("i", null, item.info));
}
function shelfSticker(item, size) {
  const k = Math.min(size.w / 43, size.h / 25);
  return h("div", { class: "sticker boxsticker", style: `--k:${k.toFixed(3)};${dims(size)}` }, qrSvg(item.qr),
    h("div", { class: "boxtext" }, h("b", null, item.big), h("span", null, item.small)));
}

const boxLabel = (id, name, qty, received) =>
  ({ big: "№ " + id, name, info: `${num(qty)} шт · ${new Date(received * 1000).toLocaleDateString("ru-RU")}` });

function printSheet(items, key, make, sizes) {
  $("#print").replaceChildren(...labelPages(items.map((i) => [i, 1]), key, make, sizes));
  window.print();
}

async function printShelves(shelves) {
  const all = [];
  for (let n = 0; n < shelves.length; n += 100) {
    const part = shelves.slice(n, n + 100);
    const qr = await api("/api/qr?codes=" + encodeURIComponent(part.map((s) => s.code).join(",")));
    all.push(...part.map((s) => ({ ...s, qr: qr[s.code] })));
  }
  printSheet(all, sticker.size, shelfSticker, LABEL_SIZES);
}

function sizeSelect(sizes, value, onchange) {
  const size = select(Object.entries(sizes).map(([key, s]) => [key, sizeTitle(s)]), value, () => onchange(size.value));
  size.setAttribute("aria-label", "Размер этикетки");
  return size;
}

function printRow(labels) {
  return h("div", { class: "filters" },
    sizeSelect(BOX_SIZES, boxSize, (v) => { boxSize = v; store("sklad-box-size", v); }),
    h("button", { class: "btn primary", type: "button", onclick: () => printSheet(labels, boxSize, numberSticker, BOX_SIZES) },
      "🖨 Напечатать наклейку"));
}

function shelfForm() {
  const wall = h("input", { value: "A", autocapitalize: "characters", maxlength: "3" });
  const sections = h("input", { type: "number", min: "1", max: "30", inputmode: "numeric", value: 4 });
  const levels = h("input", { type: "number", min: "1", max: "10", inputmode: "numeric", value: 4 });
  openDialog("Наклейки на полки",
    h("p", { class: "sub" }, "Адрес: стена, секция слева направо, полка снизу вверх. Например A-1-2."),
    field("Буква стены", wall),
    field("Сколько секций", sections),
    field("Сколько полок в секции", levels),
    field("Размер этикетки", sizeSelect(LABEL_SIZES, sticker.size, (v) => { sticker.size = v; store("sklad-label-size", v); })),
    submit("Напечатать", async () => {
      const letter = latin(wall.value.trim()) || "A";
      const all = [];
      for (let s = 1; s <= Math.min(Number(sections.value) || 1, 30); s++)
        for (let l = 1; l <= Math.min(Number(levels.value) || 1, 10); l++)
          all.push({ code: `S:${letter}-${s}-${l}`, big: `${letter}-${s}-${l}`, small: "полка · tokcha" });
      await printShelves(all);
    }));
}
