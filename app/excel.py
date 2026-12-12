"""Excel import of the product list (with starting quantities) and export of the stock table."""
from __future__ import annotations

import io

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill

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
        header = [clean(v).casefold() for v in next(it)]
    except Exception:
        raise SkladError("Не получилось открыть файл. Нужен Excel (.xlsx) по шаблону") from None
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
