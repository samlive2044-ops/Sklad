"""Orders from China: a screenshot becomes a draft, a confirmed draft becomes a batch «в пути», the batch arrives.

One order row = one card (its colours and sizes are the lines of one batch) with its own number, yuan, rates and cargo.
Yuan and cargo are typed for the whole row; the program divides them by the pieces that really arrived."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from .core import Sklad, SkladError, as_int, clean, is_boss, money_value, need, need_boss, now, picture, sku_code, today

CATALOG_MAX = 1500  # SKUs named to Gemini in one question


def a_day(value, what: str, default: str = "") -> str:
    text = clean(value, 10)
    if not text:
        return default
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        raise SkladError(f"{what}: дата должна быть в виде ГГГГ-ММ-ДД") from None
    return text


# ---------------------------------------------------------------- which card a product belongs to
def card_key(sklad: Sklad, pid: int) -> str:
    r = sklad.db.one("SELECT shop_id, uz_product FROM uzum_skus WHERE product_id=? ORDER BY sku_id LIMIT 1", pid)
    return f"u{r['shop_id']}-{r['uz_product']}" if r and r["uz_product"] else f"p{pid}"


def next_number(sklad: Sklad, card: str, pids: list[int]) -> int:
    """Batches are numbered inside a card: colours and sizes of one order are one batch. Old batches count too."""
    db = sklad.db
    used = db.one("SELECT COALESCE(MAX(batch_no),0) n FROM docs WHERE card=?", card)["n"]
    marks = ",".join("?" * len(pids))
    before = db.one(f"SELECT COUNT(DISTINCT d.id) n FROM docs d JOIN doc_lines l ON l.doc_id=d.id WHERE d.type='supply' "
                    f"AND d.status<>'canceled' AND COALESCE(d.card,'')='' AND l.price_cny>0 AND l.product_id IN ({marks})", *pids)["n"]
    return max(used, before) + 1


def last_rates(sklad: Sklad, user: dict) -> dict:
    """The rates typed last: a new order starts with them, so they are typed again only when they change."""
    need_boss(user)
    out = sklad.rates()
    for key in ("cny", "usd"):
        r = sklad.db.one(f"SELECT rate_{key} v FROM docs WHERE type='supply' AND rate_{key}>0 ORDER BY id DESC LIMIT 1")
        out[key] = (r or {}).get("v") or out[key]
    return out


# ---------------------------------------------------------------- the batch itself
def create_order(sklad: Sklad, user: dict, data: dict, key: str = "", shot: str = "") -> dict:
    """A confirmed order: from here on the goods are «в пути»."""
    need(user, 2)
    db = sklad.db
    lines = []
    for item in data.get("lines") or []:
        qty = as_int(item.get("qty") or 0, "Количество")
        if qty:
            lines.append({"product_id": as_int(item.get("product_id"), "Товар", 1), "qty": qty})
    if not lines:
        raise SkladError("Выберите товар и впишите количество")
    pids = [l["product_id"] for l in lines]
    cards = {card_key(sklad, pid) for pid in pids}
    if len(cards) > 1:
        raise SkladError("В одной партии один товар (его цвета и размеры). Другой товар добавьте отдельной строкой")
    ordered = a_day(data.get("ordered"), "Дата заказа", today())
    eta = a_day(data.get("eta"), "Когда ждём")
    if eta and eta < ordered:
        raise SkladError("Дата прихода раньше даты заказа")
    with db.tx():
        key = clean(key or data.get("client_key"), 60)
        twin = db.one("SELECT id FROM docs WHERE client_key=?", key) if key else None
        if twin:
            return sklad.doc(twin["id"])
        number = next_number(sklad, min(cards), pids)
        d = sklad.create_doc(user, {"type": "supply", "warehouse_id": data.get("warehouse_id") or sklad.warehouses()[0]["id"],
                                    "party": data.get("party"), "eta": eta, "comment": data.get("comment"), "lines": lines,
                                    "client_key": key or None})
        db.run("UPDATE docs SET card=?, batch_no=?, ordered=?, shot=? WHERE id=?", min(cards), number, ordered, shot, d["id"])
        if is_boss(user):
            _money(sklad, d["id"], data)
        return sklad.doc(d["id"])


def _money(sklad: Sklad, doc_id: int, data: dict):
    """Only what was sent is changed. The yuan of the whole row give the price of one piece."""
    names = {"rate_cny": "Курс юаня", "rate_usd": "Курс доллара", "cargo_usd": "Карго", "total_cny": "Сумма в юанях"}
    for key, what in names.items():
        if data.get(key) not in (None, ""):
            sklad.db.run(f"UPDATE docs SET {key}=? WHERE id=?", money_value(data[key], what), doc_id)
    sklad.batch_prices(doc_id)


def edit_order(sklad: Sklad, user: dict, data: dict) -> dict:
    """The window of one batch: dates, supplier, quantities before arrival; yuan, rates and cargo also after it."""
    need_boss(user)
    db = sklad.db
    with db.tx():
        d = sklad.doc(data.get("id"))
        if d["type"] != "supply" or d["status"] == "canceled":
            raise SkladError("Это не партия товара")
        ordered = a_day(data.get("ordered"), "Дата заказа", d["ordered"] or "")
        eta = a_day(data.get("eta"), "Когда ждём") if "eta" in data else d["eta"]
        if eta and ordered and eta < ordered:
            raise SkladError("Дата прихода раньше даты заказа")
        party = clean(data["party"], 100) if "party" in data else d["party"]
        db.run("UPDATE docs SET ordered=?, eta=?, party=?, updated_at=?, updated_by=? WHERE id=?",
               ordered, eta, party, now(), user["id"], d["id"])
        if d["status"] in ("planned", "transit") and data.get("lines"):
            _set_lines(sklad, d, data["lines"])
        _money(sklad, d["id"], data)
        if d["status"] == "received":
            sklad.batch_cost(d["id"])
        sklad.event(user["id"], d["id"], f"{sklad.title(d)}: изменены данные партии")
        return sklad.doc(d["id"])


def _set_lines(sklad: Sklad, d: dict, lines: list):
    db = sklad.db
    wanted = {as_int(x.get("product_id"), "Товар", 1): as_int(x.get("qty") or 0, "Количество") for x in lines}
    wanted = {pid: qty for pid, qty in wanted.items() if qty}
    if not wanted:
        raise SkladError("Впишите количество")
    home = d["card"] or card_key(sklad, d["lines"][0]["product_id"])
    have = {l["product_id"] for l in d["lines"]}
    if any(pid not in have and card_key(sklad, pid) != home for pid in wanted):
        raise SkladError("В одной партии один товар (его цвета и размеры)")
    for l in d["lines"]:
        if l["product_id"] in wanted:
            db.run("UPDATE doc_lines SET qty=? WHERE id=?", wanted.pop(l["product_id"]), l["id"])
        else:
            db.run("DELETE FROM doc_lines WHERE id=?", l["id"])
    for pid, qty in wanted.items():
        db.run("INSERT INTO doc_lines(doc_id,product_id,qty) VALUES(?,?,?)", d["id"], sklad.product(pid)["id"], qty)


def _counted(lines: list) -> dict[int, dict]:
    return {as_int(x.get("product_id"), "Товар", 1): {"qty": as_int(x.get("qty") or 0, "Количество"),
                                                    "defect": as_int(x.get("defect") or 0, "Брак")} for x in lines}


def _add_lines(sklad: Sklad, d: dict, got: dict):
    """A colour that was not ordered but came: it gets its own line with «заказано 0»."""
    have = {l["product_id"] for l in d["lines"]}
    home = d["card"] or card_key(sklad, d["lines"][0]["product_id"])
    for pid, x in got.items():
        if pid in have or not x["qty"] + x["defect"]:
            continue
        if card_key(sklad, pid) != home:
            raise SkladError("Можно добавить только цвет или размер этого же товара")
        sklad.db.run("INSERT INTO doc_lines(doc_id,product_id,qty,done_qty) VALUES(?,?,0,0)", d["id"], sklad.product(pid)["id"])


def arrive(sklad: Sklad, user: dict, data: dict) -> dict:
    """«Товар приехал»: counted pieces go from «в пути» to our shelf. The money is typed by the owner or the manager."""
    need(user, 1)
    db = sklad.db
    with db.tx():
        d = sklad.doc(data.get("id"))
        if d["type"] != "supply" or d["status"] not in ("planned", "transit"):
            raise SkladError("Эта партия уже принята или отменена. Обновите страницу")
        got = _counted(data.get("lines") or [])
        if not sum(x["qty"] + x["defect"] for x in got.values()):
            raise SkladError("Впишите, сколько штук приехало")
        _add_lines(sklad, d, got)
        d = sklad.doc(d["id"])
        arrived = a_day(data.get("arrived"), "Дата прихода", today())
        if arrived > today():
            raise SkladError("Дата прихода ещё не наступила")
        db.run("UPDATE docs SET arrived_at=? WHERE id=?", arrived, d["id"])
        if is_boss(user):
            _money(sklad, d["id"], data)
        none = {"qty": 0, "defect": 0}
        lines = [{"line_id": l["id"], "done_qty": got.get(l["product_id"], none)["qty"],
                  "defect_qty": got.get(l["product_id"], none)["defect"]} for l in d["lines"]]
        return sklad.act(user, d["id"], "receive", {"lines": lines, "keep_rest": bool(data.get("keep_rest"))})


def set_fact(sklad: Sklad, user: dict, data: dict) -> dict:
    """The batch is already taken in, but the count was wrong: the real pieces by colour. What was ordered stays."""
    need(user, 1)
    db = sklad.db
    with db.tx():
        d = sklad.doc(data.get("id"))
        if d["type"] != "supply" or d["status"] != "received":
            raise SkladError("Исправить можно только принятую партию")
        got = _counted(data.get("lines") or [])
        _add_lines(sklad, d, got)
        d, wid = sklad.doc(d["id"]), d["warehouse_id"]
        was, became = [], []
        for l in d["lines"]:
            x = got.get(l["product_id"])
            old = {"qty": l["done_qty"] or 0, "defect": l["defect_qty"] or 0}
            if x is None or x == old:
                continue
            for bucket, key in (("good", "qty"), ("defect", "defect")):
                delta = x[key] - old[key]
                have = sklad.balance(l["product_id"], wid, bucket) - (sklad.reserved(l["product_id"], wid) if bucket == "good" else 0)
                if delta < 0 and have + delta < 0:
                    raise SkladError(f"«{l['name']}»: нельзя меньше {old[key] - max(have, 0)} шт, столько уже отправлено или в резерве")
                sklad.move(d["id"], l["product_id"], wid, delta, user, bucket)
            db.run("UPDATE doc_lines SET done_qty=?, defect_qty=? WHERE id=?", x["qty"], x["defect"], l["id"])
            for out, v in ((was, old), (became, x)):
                out.append(f"{l['name']}: {v['qty']}" + (f", брак {v['defect']}" if v["defect"] else ""))
        if not was:
            raise SkladError("Вы ничего не изменили")
        if not db.one("SELECT COALESCE(SUM(done_qty+defect_qty),0) n FROM doc_lines WHERE doc_id=?", d["id"])["n"]:
            raise SkladError("Если товар не приехал совсем, отмените операцию в «Истории»")
        sklad.batch_cost(d["id"])
        db.run("UPDATE docs SET updated_at=?, updated_by=? WHERE id=?", now(), user["id"], d["id"])
        sklad.event(user["id"], d["id"], f"{sklad.title(d)}: исправлено по факту, было: {'; '.join(was)}, стало: {'; '.join(became)}")
        sklad.notify(f"✏️ {sklad.title(d)}: количество исправлено по факту\nБыло:\n" + "\n".join("• " + x for x in was[:15]) +
                     "\nСтало:\n" + "\n".join("• " + x for x in became[:15]) + f"\nИзменил: {user['name']}", "stock")
        return sklad.doc(d["id"])


def set_arrive_photo(sklad: Sklad, user: dict, doc_id, name: str) -> dict:
    need(user, 1)
    d = sklad.doc(doc_id)
    if d["type"] != "supply" or d["status"] == "canceled":
        raise SkladError("Это не партия товара")
    sklad.db.run("UPDATE docs SET arrive_photo=? WHERE id=?", name, d["id"])
    sklad.event(user["id"], d["id"], f"{sklad.title(d)}: добавлено фото приёмки")
    return {"ok": True}


# ---------------------------------------------------------------- drafts: orders read from a screenshot
def catalog(sklad: Sklad) -> tuple[str, set]:
    """Our own goods for Gemini: it may choose only from these numbers."""
    rows = sklad.db.q("SELECT p.id, p.name, u.shop, u.uz_title, u.variant, u.title, u.sku_title, u.uz_sku FROM products p "
                      "LEFT JOIN uzum_skus u ON u.product_id=p.id WHERE p.archived=0 GROUP BY p.id "
                      "ORDER BY COALESCE(u.sold30,0) DESC, p.id LIMIT ?", CATALOG_MAX)
    lines = [f"{r['id']}|{clean(r['uz_title'] or r['name'], 70)}|{clean(r['variant'] or sku_code(r), 40)}|{clean(r['shop'], 30)}"
             for r in rows]
    return "\n".join(lines), {r["id"] for r in rows}


def add_drafts(sklad: Sklad, user: dict, photo: str, items: list[dict], note: str = "") -> list[int]:
    """One draft for every card on the screenshot; what was not recognised stays a draft without a product."""
    need_boss(user)
    groups: dict = {}
    for i in items:
        pid = i.get("product_id")
        groups.setdefault(card_key(sklad, pid) if pid else "?" + i["title"], []).append(i)
    ids = []
    with sklad.db.tx():
        for rows in list(groups.values()) or [[]]:
            data = {"items": rows, "total_cny": round(sum(i["qty"] * i["price_cny"] for i in rows), 2)}
            ids.append(sklad.db.run("INSERT INTO order_drafts(created_at,created_by,photo,status,note,data) VALUES(?,?,?,'new',?,?)",
                                    now(), user["id"], photo, clean(note, 300), json.dumps(data, ensure_ascii=False)))
        sklad.event(user["id"], None, f"Скриншот заказа из Китая ждёт проверки, строк: {len(ids)}")
    return ids


def drafts(sklad: Sklad, user: dict) -> list[dict]:
    need_boss(user)
    alive = {r["id"] for r in sklad.db.q("SELECT id FROM products WHERE archived=0")}
    out = []
    for r in sklad.db.q("SELECT d.*, u.name author FROM order_drafts d LEFT JOIN users u ON u.id=d.created_by "
                        "WHERE d.status='new' ORDER BY d.id DESC LIMIT 100"):
        data = json.loads(r["data"] or "{}")
        lines: dict[int, int] = {}
        for i in data.get("items") or []:
            if i.get("product_id") in alive:
                lines[i["product_id"]] = lines.get(i["product_id"], 0) + i["qty"]
        out.append({"id": r["id"], "author": r["author"] or "", "created_at": r["created_at"], "note": r["note"] or "",
                    "photo": f"/photo/{r['photo']}" if r["photo"] else "", "items": data.get("items") or [],
                    "total_cny": data.get("total_cny") or 0, "lines": [{"product_id": p, "qty": q} for p, q in lines.items()]})
    return out


def _draft(sklad: Sklad, draft_id) -> dict:
    r = sklad.db.one("SELECT * FROM order_drafts WHERE id=? AND status='new'", as_int(draft_id, "Заявка", 1))
    if not r:
        raise SkladError("Эта заявка уже подтверждена или удалена. Обновите страницу")
    return r


def confirm_draft(sklad: Sklad, user: dict, data: dict) -> dict:
    need_boss(user)
    with sklad.db.tx():
        r = _draft(sklad, data.get("draft"))
        d = create_order(sklad, user, data, key=f"draft-{r['id']}", shot=r["photo"] or "")
        sklad.db.run("UPDATE order_drafts SET status='done', doc_id=? WHERE id=?", d["id"], r["id"])
        return d


def delete_draft(sklad: Sklad, user: dict, draft_id) -> None:
    need_boss(user)
    r = _draft(sklad, draft_id)
    sklad.db.run("UPDATE order_drafts SET status='canceled' WHERE id=?", r["id"])
    sklad.event(user["id"], None, f"Заявка по скриншоту №{r['id']} удалена")


# ---------------------------------------------------------------- what is on the way, for the plan of trips
def coming_goods(sklad: Sklad, reserve_days: int) -> dict[int, list]:
    """product -> [(day it may leave for Uzum, pieces)]. Without an arrival date the goods are promised to nobody."""
    out: dict[int, list] = {}
    for r in sklad.db.q("SELECT d.eta, l.product_id, l.qty FROM docs d JOIN doc_lines l ON l.doc_id=d.id "
                        "WHERE d.type='supply' AND d.status IN ('planned','transit') AND d.eta<>'' ORDER BY d.eta"):
        first = datetime.strptime(max(r["eta"], today()), "%Y-%m-%d")
        out.setdefault(r["product_id"], []).append(((first + timedelta(days=reserve_days)).strftime("%Y-%m-%d"), r["qty"]))
    return out


def card_view(sklad: Sklad, d: dict) -> dict:
    """What the transit page needs besides the document: the picture, the name and the shop of the card."""
    pid = d["lines"][0]["product_id"] if d["lines"] else 0
    r = sklad.db.one("SELECT shop, account, uz_title, uz_title_uz, image FROM uzum_skus WHERE product_id=? ORDER BY sku_id LIMIT 1", pid) or {}
    p = sklad.db.one("SELECT name, photo FROM products WHERE id=?", pid) or {}
    return {"title": r.get("uz_title") or p.get("name") or "", "title_uz": r.get("uz_title_uz") or "", "shop": r.get("shop") or "",
            "account": r.get("account") or "", "image": f"/photo/{p['photo']}" if p.get("photo") else picture(r.get("image"))}
