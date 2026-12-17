"""Excel import of the product list (with starting quantities) and export of the stock table."""
from __future__ import annotations

import io

from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image as Picture
from openpyxl.styles import Alignment, Font, PatternFill
from PIL import Image

from .core import Sklad, SkladError, as_int, clean, need

IMPORT_COLUMNS = ["Название", "Артикул", "Штрихкод", "Категория", "Мин. остаток", "Себестоимость", "Количество", "Ячейка"]
KEYS = ["name", "article", "barcode", "category", "min_qty", "cost", "qty", "cell"]
MAX_ROWS = 5000


def _sheet(headers: list[str], rows: list[list], widths: list[int]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.append(headers)
    for row in rows:
        ws.append(row)
    for line in ws.iter_rows(min_row=2):
        for cell in line:
            if isinstance(cell.value, str):
                cell.data_type = "s"  # never let a product name become a formula
    for c in ws[1]:
        c.font = Font(bold=True)
        c.fill = PatternFill("solid", fgColor="E2E8F0")
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = ws.dimensions
    for i, width in enumerate(widths):
        ws.column_dimensions[chr(ord("A") + i)].width = width
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def template() -> bytes:
    return _sheet(IMPORT_COLUMNS, [], [40, 16, 18, 18, 14, 16, 12, 10])


COST_COLUMNS = ["Номер", "Фото", "SKU", "Магазин", "Исходное название",
                "Цена в Китае, ¥", "Карго за 1 шт, $", "Цена в сумах", "Карго в сумах", "Или сразу в сумах",
                "Себестоимость 1 шт, сум", "Себестоимость, $", "Себестоимость, ¥",
                "Мой склад, шт", "Uzum FBO, шт", "Всего, шт", "Сумма мой склад", "Сумма Uzum", "Общая стоимость"]
COST_WIDTHS = [8, 13, 28, 20, 44, 13, 13, 14, 14, 14, 17, 14, 14, 11, 11, 10, 17, 16, 18]
HEAD = 4  # the header row of the cost table: the two rates stand above it


def cost_rows(sklad: Sklad, user: dict) -> list[dict]:
    need(user, 3)
    return sorted(sklad.stock(user), key=lambda r: (-r["good"], r["name"]))


def thumbnail(content: bytes) -> bytes | None:
    """A small JPEG for a table cell, or nothing when the file is not a picture."""
    try:
        with Image.open(io.BytesIO(content)) as picture:
            if picture.width * picture.height > 30_000_000:
                return None
            picture = picture.convert("RGB")
            picture.thumbnail((84, 84))
            out = io.BytesIO()
            picture.save(out, "JPEG", quality=80)
            return out.getvalue()
    except Exception:
        return None


def cost_template(sklad: Sklad, user: dict, public_url: str = "", pictures: dict | None = None) -> bytes:
    """Every product with its photo; the owner fills the yellow columns and uploads the same file."""
    rows, rate, pictures = cost_rows(sklad, user), sklad.rates(), pictures or {}
    wb = Workbook()
    ws = wb.active
    ws.title = "Себестоимость"
    for line, (title, key) in enumerate((("Курс юаня, сум", "cny"), ("Курс доллара, сум", "usd")), start=1):
        ws.cell(line, 3, title).font = Font(bold=True)
        ws.cell(line, 4, rate[key] or None)
    head = Font(bold=True)
    for col, title in enumerate(COST_COLUMNS, start=1):
        c = ws.cell(HEAD, col, title)
        c.font, c.fill = head, PatternFill("solid", fgColor="E2E8F0")
        c.alignment = Alignment(wrap_text=True, vertical="center")
        ws.column_dimensions[c.column_letter].width = COST_WIDTHS[col - 1]
    yellow = PatternFill("solid", fgColor="FFF7C2")
    for n, r in enumerate(rows, start=HEAD + 1):
        image = r["image"] or ""
        typed = r["cost_cny"] or r["cost_usd"]
        link = public_url + image if image.startswith("/") else image
        values = [r["id"], None if r["id"] in pictures else link, r["sku"] or r["name"], ", ".join(r["shops"]),
                  r["card"] or r["name"], r["cost_cny"] or None, r["cost_usd"] or None,
                  f"=F{n}*$D$1", f"=G{n}*$D$2", None if typed else r["cost"] or None,
                  f"=IF(F{n}+G{n}>0,ROUND(H{n}+I{n},0),N(J{n}))", f"=IFERROR(ROUND(K{n}/$D$2,2),0)",
                  f"=IFERROR(ROUND(K{n}/$D$1,2),0)", r["good"], r["fbo"] or 0, f"=N{n}+O{n}",
                  f"=K{n}*N{n}", f"=K{n}*O{n}", f"=Q{n}+R{n}"]
        for col, value in enumerate(values, start=1):
            c = ws.cell(n, col, value)
            c.alignment = Alignment(wrap_text=col in (3, 4, 5), vertical="center")
            if isinstance(value, str) and col in (2, 3, 4, 5):
                c.data_type = "s"  # never let a product name become a formula
            if col in (6, 7, 10):
                c.fill = yellow
            if col in (8, 9, 11, 17, 18, 19):
                c.number_format = "#,##0"
        if r["id"] in pictures:
            ws.add_image(Picture(io.BytesIO(pictures[r["id"]])), f"B{n}")
            ws.row_dimensions[n].height = 66
    last = HEAD + len(rows)
    if rows:
        ws.cell(last + 1, 5, "ИТОГО").font = head
        for letter in "NOPQRS":
            c = ws[f"{letter}{last + 1}"]
            c.value, c.font, c.number_format = f"=SUM({letter}{HEAD + 1}:{letter}{last})", head, "#,##0"
    ws.freeze_panes = f"F{HEAD + 1}"
    ws.auto_filter.ref = f"A{HEAD}:S{max(last, HEAD)}"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _import_costs(sklad: Sklad, user: dict, top: list, header: list[str], rows) -> dict:
    index = {title: header.index(title.casefold()) for title in COST_COLUMNS if title.casefold() in header}
    updated = 0
    with sklad.db.tx():
        rate = sklad.rates()
        if not (rate["cny"] and rate["usd"]):  # the first upload may bring the rates with it
            filed = {key: line[3] for key, line in zip(("cny", "usd"), top) if len(line) > 3}
            sklad.set_rates(user, rate["cny"] or filed.get("cny") or 0, rate["usd"] or filed.get("usd") or 0)
        for number, values in rows:
            row = {k: values[i] for k, i in index.items() if i < len(values) and values[i] not in (None, "")}
            prices = [row.get(k) for k in ("Цена в Китае, ¥", "Карго за 1 шт, $", "Или сразу в сумах")]
            if "Номер" not in row or all(p is None for p in prices):
                continue
            try:
                sklad.set_cost(user, [as_int(row["Номер"], "Номер", 1)], *prices)
            except SkladError as e:
                raise SkladError(f"Строка {number}: {e}. Ничего не загружено") from None
            updated += 1
    return {"added": 0, "updated": updated, "counted": 0}


def export_stock(sklad: Sklad, user: dict, warehouse_id=None) -> bytes:
    rows = sklad.stock(user, warehouse_id)
    owner = user["role"] == "owner"
    headers = ["Название", "Артикул", "Штрихкод", "Категория", "Ячейка", "На складе", "Резерв", "Свободно",
               "В пути к нам", "Отправлено", "Брак", "Uzum FBO", "Uzum FBS/DBS", "Всего", "Мин. остаток"] + (["Себестоимость", "Сумма"] if owner else [])
    data = []
    for r in rows:
        line = [r["name"], r["article"], r["barcode"], r["category"], r["cell"], r["good"], r["reserve"],
                r["available"], r["inbound"], r["outbound"], r["defect"], r["fbo"], r["fbs"], r["total"], r["min_qty"]]
        if owner:
            line += [r["cost"], r["cost"] * r["good"]]
        data.append(line)
    return _sheet(headers, data, [40, 16, 18, 18, 12, 12, 10, 12, 14, 13, 8, 11, 14, 9, 13, 15, 15])


def import_products(sklad: Sklad, user: dict, content: bytes, warehouse_id) -> dict:
    """All rows or nothing. Quantities become one inventory count, so they stay visible in the history."""
    need(user, 3)
    try:
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        it = wb.worksheets[0].iter_rows(values_only=True)
        header, top = [clean(v).casefold() for v in next(it)], []
        number = 1
        while "номер" not in header and "название" not in header and number <= HEAD:
            top.append([clean(v) for v in ([None] * 4 if not header else header)])
            header, number = [clean(v).casefold() for v in next(it)], number + 1
    except Exception:
        raise SkladError("Не получилось открыть файл. Нужен Excel (.xlsx) по шаблону") from None
    if "номер" in header:  # the file of cost prices
        return _import_costs(sklad, user, top, header, enumerate(it, start=number + 1))
    index = {key: header.index(title.casefold()) for title, key in zip(IMPORT_COLUMNS, KEYS) if title.casefold() in header}
    if "name" not in index:
        raise SkladError("В первой строке должна быть колонка «Название»")

    added = updated = 0
    counts: dict[int, int] = {}
    with sklad.db.tx():
        wid = sklad.warehouse(warehouse_id)["id"]
        for number, values in enumerate(it, start=2):
            if number > MAX_ROWS + 1:
                raise SkladError(f"Не больше {MAX_ROWS} строк за раз")
            row = {k: values[i] for k, i in index.items() if i < len(values) and values[i] not in (None, "")}
            if not row:
                continue
            for key in ("article", "barcode"):  # Excel turns codes into numbers
                if isinstance(row.get(key), float) and row[key].is_integer():
                    row[key] = int(row[key])
            for key in ("min_qty", "cost"):
                if isinstance(row.get(key), float):
                    row[key] = round(row[key])
            try:
                name = clean(row.get("name"), 160)
                found = None
                for key, value in (("barcode", row.get("barcode")), ("article", row.get("article")), ("name", name)):
                    if value and not found:
                        found = sklad.db.one(f"SELECT id FROM products WHERE {key}=? AND archived=0", clean(value, 160))
                pid = sklad.save_product(user, row, found["id"] if found else None)
                if row.get("cell"):
                    sklad.set_cell(user, pid, wid, row["cell"])
                if "qty" in row:
                    counts[pid] = as_int(row["qty"], "Количество")
            except SkladError as e:
                raise SkladError(f"Строка {number}: {e}. Ничего не загружено") from None
            updated += bool(found)
            added += not found
        if counts:
            sklad.create_doc(user, {"type": "count", "warehouse_id": wid, "comment": "Загрузка из Excel",
                                    "lines": [{"product_id": p, "qty": q} for p, q in counts.items()]})
    return {"added": added, "updated": updated, "counted": len(counts)}
