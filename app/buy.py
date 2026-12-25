"""Orders from China: a screenshot becomes a draft, a confirmed draft becomes a batch «в пути», the batch arrives.

One order row = one card (its colours and sizes are the lines of one batch) with its own number, yuan, rates and cargo.
Every colour has its own yuan price with the Chinese delivery inside; their sum is checked against what was paid.
Cargo is typed for the whole row; the program divides it by the pieces that really arrived."""
from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta
from difflib import SequenceMatcher

from .vision import near
from .core import Sklad, SkladError, as_int, clean, is_boss, money_value, need, need_boss, now, picture, sku_code, today

CATALOG_MAX = 1500  # SKUs named to Gemini in one question
CARD_DAYS = 7  # a new product still has no Uzum card: the manager is reminded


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
    """u<shop>-<card> of Uzum, n… for a new product that has no card yet, p<product> for our own goods."""
    own = sklad.db.one("SELECT temp FROM products WHERE id=?", pid)
    if own and own["temp"]:
        return own["temp"]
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


# ---------------------------------------------------------------- yuan: the price of one piece against what was paid
def money_check(rows: list, total: float) -> dict | None:
    """rows: (pieces, yuan for one). None when no prices are typed: then the sum is simply divided by the pieces."""
    rows = [(q, y or 0) for q, y in rows if q]
    counted = round(sum(q * y for q, y in rows), 2)
    if not counted:
        return None
    total = total or counted
    blank = sum(1 for _, y in rows if not y)
    return {"sum": counted, "total": total, "diff": round(total - counted, 2), "blank": blank, "ok": near(counted, total) and not blank}


def batch_check(d: dict) -> dict | None:
    return money_check([(l["qty"], l["yuan"]) for l in d["lines"]], d["total_cny"] or 0)


def _agreed(d: dict, data: dict):
    """Red numbers are saved only when the person says so."""
    typed = data.get("total_cny") not in (None, "") or any(x.get("yuan") not in (None, "") for x in data.get("lines") or [])
    c = batch_check(d)
    if typed and c and not c["ok"] and not data.get("sure"):
        why = f"у {c['blank']} строк нет цены" if c["blank"] else (f"не хватает {c['diff']:g} ¥" if c["diff"] > 0 else f"лишние {-c['diff']:g} ¥")
        raise SkladError(f"Сумма не сошлась: по строкам {c['sum']:g} ¥, заплатили {c['total']:g} ¥, {why}. Исправьте или подтвердите ещё раз")


# ---------------------------------------------------------------- the batch itself
def _lines(raw) -> list[dict]:
    out = []
    for item in raw or []:
        qty = as_int(item.get("qty") or 0, "Количество")
        if qty:
            out.append({"product_id": as_int(item.get("product_id"), "Товар", 1), "qty": qty, "yuan": money_value(item.get("yuan"), "Цена в юанях")})
    return out


def _new_goods(sklad: Sklad, user: dict, new: dict) -> list[dict]:
    """A product that has no Uzum card yet: our own temporary goods, one for every colour. Joined to the real SKUs later."""
    need_boss(user)
    name, group, out = clean(new.get("name"), 90), "n" + secrets.token_hex(5), []
    if not name:
        raise SkladError("Введите название нового товара")
    for i in new.get("items") or []:
        qty = as_int(i.get("qty") or 0, "Количество")
        if not qty:
            continue
        variant = clean(i.get("variant"), 60)
        full = f"🆕 {name}" + (f" · {variant}" if variant else "")
        if any(x["name"] == full for x in out):
            raise SkladError(f"Цвет «{variant or name}» вписан дважды")
        pid = sklad.save_product(user, {"name": full, "category": "Новый товар"})
        sklad.db.run("UPDATE products SET temp=? WHERE id=?", group, pid)
        out.append({"product_id": pid, "qty": qty, "yuan": money_value(i.get("yuan"), "Цена в юанях"), "name": full})
    if not out:
        raise SkladError("Впишите хотя бы один цвет и количество")
    return out


def _extras(sklad: Sklad, user: dict, doc_id: int, data: dict, pids: list[int]):
    """Places (one place = one box), «Новый товар» and the square «Взять автоматическую накладную»."""
    db = sklad.db
    if data.get("places") not in (None, ""):
        db.run("UPDATE docs SET places=? WHERE id=?", as_int(data["places"], "Мест"), doc_id)
    if data.get("per_box") not in (None, ""):
        for pid in pids:
            db.run("UPDATE products SET per_box=? WHERE id=?", as_int(data["per_box"], "Штук в коробке"), pid)
    if not is_boss(user):
        return
    if "full_box" in data:
        for pid in pids:
            db.run("UPDATE products SET full_box=? WHERE id=?", int(bool(data["full_box"])), pid)
    if "fresh" in data:
        db.run("UPDATE docs SET fresh=? WHERE id=?", int(bool(data["fresh"])), doc_id)
    if "auto_take" in data:
        plan = data.get("auto_plan") if isinstance(data.get("auto_plan"), dict) else {}
        plan = {str(as_int(k, "Товар", 1)): as_int(v, "Количество в накладную") for k, v in plan.items() if v not in (None, "")}
        db.run("UPDATE docs SET auto_take=?, auto_by=?, auto_plan=? WHERE id=?", int(bool(data["auto_take"])), user["id"],
               json.dumps(plan) if plan else "", doc_id)


def create_order(sklad: Sklad, user: dict, data: dict, key: str = "", shot: str = "", kit: list | None = None) -> dict:
    """A confirmed order: from here on the goods are «в пути»."""
    need(user, 2)
    db = sklad.db
    with db.tx():
        key = clean(key or data.get("client_key"), 60)
        twin = db.one("SELECT id FROM docs WHERE client_key=?", key) if key else None
        if twin:
            return sklad.doc(twin["id"])
        fresh = isinstance(data.get("new"), dict)
        lines = _new_goods(sklad, user, data["new"]) if fresh else _lines(data.get("lines"))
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
        number = next_number(sklad, min(cards), pids)
        d = sklad.create_doc(user, {"type": "supply", "warehouse_id": data.get("warehouse_id") or sklad.warehouses()[0]["id"],
                                    "party": data.get("party"), "eta": eta, "comment": data.get("comment"),
                                    "lines": [{"product_id": l["product_id"], "qty": l["qty"]} for l in lines], "client_key": key or None})
        db.run("UPDATE docs SET card=?, batch_no=?, ordered=?, shot=?, kit=? WHERE id=?", min(cards), number, ordered, shot,
               json.dumps(kit, ensure_ascii=False) if kit else "", d["id"])
        _extras(sklad, user, d["id"], {**data, "fresh": fresh or data.get("fresh")}, pids)
        if is_boss(user):
            for l in lines:
                db.run("UPDATE doc_lines SET yuan=? WHERE doc_id=? AND product_id=?", l["yuan"], d["id"], l["product_id"])
            _money(sklad, d["id"], data)
        d = sklad.doc(d["id"])
        _agreed(d, data)
        if fresh:
            sklad.notify(f"📋 Задание менеджеру: создать карточку товара\n{lines[0]['name'].split(' · ')[0]}\nЦвета: "
                         + ", ".join(f"{l['name'].split(' · ', 1)[-1]} {l['qty']} шт" for l in lines[:12]) +
                         (f"\nЖдём: {eta}" if eta else "") + f"\nПартия: поставка №{d['id']}\nСоздайте карточку в кабинете Uzum, потом сайт: "
                         "Задания → «Карточка готова».", "task", mention=True)
        return d


def _money(sklad: Sklad, doc_id: int, data: dict):
    """Only what was sent is changed. An empty total means: what the rows give."""
    names = {"rate_cny": "Курс юаня", "rate_usd": "Курс доллара", "cargo_usd": "Карго", "total_cny": "Сумма в юанях"}
    for key, what in names.items():
        if data.get(key) not in (None, ""):
            sklad.db.run(f"UPDATE docs SET {key}=? WHERE id=?", money_value(data[key], what), doc_id)
    if not sklad.db.one("SELECT total_cny FROM docs WHERE id=?", doc_id)["total_cny"] or data.get("total_cny") == "":
        worth = sklad.db.one("SELECT COALESCE(SUM(qty*yuan),0) n FROM doc_lines WHERE doc_id=?", doc_id)["n"]
        if worth:
            sklad.db.run("UPDATE docs SET total_cny=? WHERE id=?", round(worth, 2), doc_id)
    sklad.batch_prices(doc_id)


def _set_yuan(sklad: Sklad, d: dict, lines: list):
    for x in lines:
        if x.get("yuan") not in (None, ""):
            sklad.db.run("UPDATE doc_lines SET yuan=? WHERE doc_id=? AND product_id=?", money_value(x["yuan"], "Цена в юанях"),
                         d["id"], as_int(x.get("product_id"), "Товар", 1))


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
        _set_yuan(sklad, d, data.get("lines") or [])
        _money(sklad, d["id"], data)
        _extras(sklad, user, d["id"], data, [l["product_id"] for l in sklad.doc(d["id"])["lines"]])
        _agreed(sklad.doc(d["id"]), data)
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


def _prices(lines: list) -> dict[int, float]:
    return {as_int(x.get("product_id"), "Товар", 1): money_value(x["yuan"], "Цена в юанях") for x in lines if x.get("yuan") not in (None, "")}


def _add_lines(sklad: Sklad, d: dict, got: dict, prices: dict | None = None):
    """A colour that was not ordered but came: it gets its own line with «заказано 0» and the average price if none is typed."""
    pieces = sum(l["qty"] for l in d["lines"])
    average = round(sum(l["qty"] * (l["yuan"] or 0) for l in d["lines"]) / pieces, 6) if pieces else 0
    have = {l["product_id"] for l in d["lines"]}
    home = d["card"] or card_key(sklad, d["lines"][0]["product_id"])
    for pid, x in got.items():
        if pid in have or not x["qty"] + x["defect"]:
            continue
        if card_key(sklad, pid) != home:
            raise SkladError("Можно добавить только цвет или размер этого же товара")
        sklad.db.run("INSERT INTO doc_lines(doc_id,product_id,qty,done_qty,yuan) VALUES(?,?,0,0,?)", d["id"], sklad.product(pid)["id"],
                     (prices or {}).get(pid) or average)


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
        boss = is_boss(user)
        _add_lines(sklad, d, got, _prices(data.get("lines") or []) if boss else None)
        d = sklad.doc(d["id"])
        arrived = a_day(data.get("arrived"), "Дата прихода", today())
        if arrived > today():
            raise SkladError("Дата прихода ещё не наступила")
        db.run("UPDATE docs SET arrived_at=? WHERE id=?", arrived, d["id"])
        _extras(sklad, user, d["id"], {k: data[k] for k in ("places", "per_box") if k in data}, [l["product_id"] for l in d["lines"]])
        if boss:
            _set_yuan(sklad, d, data.get("lines") or [])
            _money(sklad, d["id"], data)
            _agreed(sklad.doc(d["id"]), data)
        _kit_came(sklad, user, d, data.get("kit"), sum(x["qty"] + x["defect"] for x in got.values()))
        none = {"qty": 0, "defect": 0}
        lines = [{"line_id": l["id"], "done_qty": got.get(l["product_id"], none)["qty"],
                  "defect_qty": got.get(l["product_id"], none)["defect"]} for l in d["lines"]]
        return sklad.act(user, d["id"], "receive", {"lines": lines, "keep_rest": bool(data.get("keep_rest"))})


def _kit_came(sklad: Sklad, user: dict, d: dict, came, goods: int):
    """Cases and boxes that belong to the goods: no stock of their own, but fewer of them than goods is worth a warning."""
    kit = json.loads(d["kit"] or "[]")
    if not kit or not isinstance(came, list):
        return
    for part, n in zip(kit, came):
        part["got"] = as_int(n or 0, part["title"])
        if part["got"] < goods:
            sklad.notify(f"⚠️ {sklad.title(d)}: «{part['title']}» приехало {part['got']}, а товара {goods} шт. Комплектов не хватает: "
                         f"{goods - part['got']}", "stock")
    sklad.db.run("UPDATE docs SET kit=? WHERE id=?", json.dumps(kit, ensure_ascii=False), d["id"])


def set_fact(sklad: Sklad, user: dict, data: dict) -> dict:
    """The batch is already taken in, but the count was wrong: the real pieces by colour. What was ordered stays."""
    need(user, 1)
    db = sklad.db
    with db.tx():
        d = sklad.doc(data.get("id"))
        if d["type"] != "supply" or d["status"] != "received":
            raise SkladError("Исправить можно только принятую партию")
        got = _counted(data.get("lines") or [])
        _add_lines(sklad, d, got, _prices(data.get("lines") or []) if is_boss(user) else None)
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
                      "LEFT JOIN uzum_skus u ON u.product_id=p.id WHERE p.archived=0 AND p.temp='' GROUP BY p.id "
                      "ORDER BY COALESCE(u.sold30,0) DESC, p.id LIMIT ?", CATALOG_MAX)
    lines = [f"{r['id']}|{clean(r['uz_title'] or r['name'], 70)}|{clean(r['variant'] or sku_code(r), 40)}|{clean(r['shop'], 30)}"
             for r in rows]
    return "\n".join(lines), {r["id"] for r in rows}


def _same(a: str, b: str, most: float) -> bool:
    a, b = " ".join(str(a or "").lower().split()), " ".join(str(b or "").lower().split())
    return a == b or bool(a and b) and SequenceMatcher(None, a, b).ratio() >= most


def recall(rows: list[dict], supplier: str, item: dict) -> dict | None:
    """What a person chose the last time for the same line of the same supplier."""
    for m in rows:
        if (not supplier or not m["supplier"] or _same(supplier, m["supplier"], 0.9)) and _same(item["title"], m["title"], 0.9) \
                and _same(item["variant"], m["variant"], 0.95):
            return m
    return None


def offers(read: dict) -> None:
    """The price of one piece with the Chinese delivery inside: equal per piece; a discount goes in proportion to the sums.
    When the numbers of the screenshot do not add up, only what is written there is used."""
    items = read["items"]
    sums = [i.get("sum_cny") or i["qty"] * i["price_cny"] for i in items]
    pieces, goods, total = sum(i["qty"] for i in items), sum(sums), read.get("total_cny") or 0
    extra = read.get("delivery_cny", 0) - read.get("discount_cny", 0)
    if total and not read.get("problems"):
        extra = total - goods
    for i, one in zip(items, sums):
        i["base"] = round(one / i["qty"], 4)
        if not goods:
            i["offer"] = round(total / pieces, 6) if total else 0
        elif extra >= 0:
            i["offer"] = round(one / i["qty"] + extra / pieces, 6)
        else:
            i["offer"] = round(one / i["qty"] * (1 + extra / goods), 6)


def add_drafts(sklad: Sklad, user: dict, photo: str, read, note: str = "") -> list[int]:
    """One draft for every card on the screenshot; what was not recognised stays a draft without a product."""
    need_boss(user)
    if isinstance(read, list):
        read = {"items": read}
    items = [{"sum_cny": 0, **i} for i in read["items"]]
    read = {"supplier": "", "goods_name": "", "delivery_cny": 0, "discount_cny": 0, "total_cny": 0, "problems": [], **read, "items": items}
    known = sklad.db.q("SELECT m.* FROM goods_memory m LEFT JOIN products p ON p.id=m.product_id "
                       "WHERE m.kit_to<>'' OR p.archived=0 ORDER BY m.updated_at DESC, m.id DESC")
    offers(read)
    for i in items:
        m = recall(known, read["supplier"], i)
        if m and m["product_id"]:
            i["product_id"], i["memory"] = m["product_id"], True
        elif m and m["kit_to"]:
            i["kit_to"] = m["kit_to"]
    parts = [i for i in items if i.get("kit_to") and any(x is not i and not x.get("kit_to") and _same(_label(x), i["kit_to"], 0.9) for x in items)]
    groups: dict = {}
    for i in items:
        if not any(i is x for x in parts):
            pid = i.get("product_id")
            groups.setdefault(card_key(sklad, pid) if pid else "?" + i["title"], []).append(i)
    whole = {"goods": round(sum(i.get("sum_cny") or i["qty"] * i["price_cny"] for i in items), 2), "total": read["total_cny"],
             "delivery": read["delivery_cny"], "discount": read["discount_cny"], "problems": read["problems"], "pieces": sum(i["qty"] for i in items)}
    ids = []
    with sklad.db.tx():
        for rows in list(groups.values()) or [[]]:
            kit = [x for x in parts if any(_same(_label(i), x["kit_to"], 0.9) for i in rows)]
            data = {"items": rows, "kit": kit, "supplier": read["supplier"], "goods_name": read["goods_name"], "whole": whole}
            data["total_cny"] = _worth(data)
            if len(groups) == 1 and read["total_cny"]:
                data["total_cny"] = read["total_cny"]
            ids.append(sklad.db.run("INSERT INTO order_drafts(created_at,created_by,photo,status,note,data) VALUES(?,?,?,'new',?,?)",
                                    now(), user["id"], photo, clean(note, 300), json.dumps(data, ensure_ascii=False)))
        sklad.event(user["id"], None, f"Скриншот заказа из Китая ждёт проверки, строк: {len(ids)}")
    return ids


def _label(i: dict) -> str:
    return clean(f"{i['title']} {i.get('variant') or ''}", 200)


def _worth(data: dict) -> float:
    return round(sum(i["qty"] * (i.get("offer") or i["price_cny"]) for i in data["items"] + (data.get("kit") or [])), 2)


def drafts(sklad: Sklad, user: dict) -> list[dict]:
    need_boss(user)
    alive = {r["id"]: r for r in sklad.db.q("SELECT p.id, p.name, p.photo, u.uz_title, u.shop, u.image, u.variant FROM products p "
                                            "LEFT JOIN uzum_skus u ON u.product_id=p.id WHERE p.archived=0 GROUP BY p.id")}
    out = []
    for r in sklad.db.q("SELECT d.*, u.name author FROM order_drafts d LEFT JOIN users u ON u.id=d.created_by "
                        "WHERE d.status='new' ORDER BY d.id DESC LIMIT 100"):
        data = json.loads(r["data"] or "{}")
        items, kit = data.get("items") or [], data.get("kit") or []
        pieces = sum(i["qty"] for i in items)
        extra = sum(k["qty"] * (k.get("offer") or k["price_cny"]) for k in kit) / pieces if pieces else 0
        lines: dict[int, dict] = {}
        near_: list[int] = []
        for i in items:
            i["yuan"] = round((i.get("offer") or i["price_cny"]) + extra, 4)  # with the delivery and the parts of the set
            if i.get("product_id") in alive:
                line = lines.setdefault(i["product_id"], {"product_id": i["product_id"], "qty": 0, "worth": 0.0})
                line["qty"] += i["qty"]
                line["worth"] += i["qty"] * i["yuan"]
            near_ += [x for x in i.get("similar") or [] if x in alive and x not in near_]
        out.append({"id": r["id"], "author": r["author"] or "", "created_at": r["created_at"], "note": r["note"] or "",
                    "photo": f"/photo/{r['photo']}" if r["photo"] else "", "items": items, "kit": kit,
                    "supplier": data.get("supplier") or "", "goods_name": data.get("goods_name") or "", "whole": data.get("whole"),
                    "similar": [{"product_id": x, "name": alive[x]["uz_title"] or alive[x]["name"], "shop": alive[x]["shop"] or "",
                                 "variant": alive[x]["variant"] or "",
                                 "image": f"/photo/{alive[x]['photo']}" if alive[x]["photo"] else picture(alive[x]["image"])} for x in near_[:5]],
                    "total_cny": data.get("total_cny") or 0,
                    "lines": [{"product_id": p, "qty": x["qty"], "yuan": round(x["worth"] / x["qty"], 4)} for p, x in lines.items()]})
    return out


def _draft(sklad: Sklad, draft_id) -> dict:
    r = sklad.db.one("SELECT * FROM order_drafts WHERE id=? AND status='new'", as_int(draft_id, "Заявка", 1))
    if not r:
        raise SkladError("Эта заявка уже подтверждена или удалена. Обновите страницу")
    return r


def move_item(sklad: Sklad, user: dict, data: dict) -> dict:
    """A line of the screenshot becomes a part of a set («Комплект к …»: to = draft) or an order of its own (to = "")."""
    need_boss(user)
    db = sklad.db
    with db.tx():
        source = _draft(sklad, data.get("draft"))
        old = json.loads(source["data"] or "{}")
        kind = "kit" if data.get("from_kit") else "items"
        rows, n = old.get(kind) or [], as_int(data.get("item"), "Строка")
        if n >= len(rows):
            raise SkladError("Обновите страницу")
        item, to = rows.pop(n), data.get("to")
        worth = item["qty"] * (item.get("offer") or item["price_cny"])
        if to:
            target = source if as_int(to, "Заявка", 1) == source["id"] else _draft(sklad, to)
            new = old if target is source else json.loads(target["data"] or "{}")
            if not new.get("items") or target["photo"] != source["photo"]:
                raise SkladError("Комплект можно собрать только из товаров одного скриншота")
            item.pop("product_id", None)
            new.setdefault("kit", []).append(item)
            if target is not source:
                new["total_cny"] = round((new.get("total_cny") or 0) + worth, 2)
                old["total_cny"] = round((old.get("total_cny") or 0) - worth, 2)
                db.run("UPDATE order_drafts SET data=? WHERE id=?", json.dumps(new, ensure_ascii=False), target["id"])
        else:
            if kind == "items" and not rows:
                raise SkladError("В этой заявке одна строка, она и так отдельная")
            old["total_cny"] = round((old.get("total_cny") or 0) - worth, 2)
            fresh = {**old, "items": [item], "kit": [], "total_cny": round(worth, 2)}
            db.run("INSERT INTO order_drafts(created_at,created_by,photo,status,note,data) VALUES(?,?,?,'new',?,?)", now(), user["id"],
                   source["photo"], source["note"], json.dumps(fresh, ensure_ascii=False))
        old[kind] = rows
        if old.get("items"):
            db.run("UPDATE order_drafts SET data=? WHERE id=?", json.dumps(old, ensure_ascii=False), source["id"])
        else:
            db.run("UPDATE order_drafts SET status='canceled' WHERE id=?", source["id"])
    return {"ok": True}


def confirm_draft(sklad: Sklad, user: dict, data: dict) -> dict:
    need_boss(user)
    with sklad.db.tx():
        r = _draft(sklad, data.get("draft"))
        read = json.loads(r["data"] or "{}")
        kit = [{"title": _label(k), "qty": k["qty"], "yuan": k.get("offer") or k["price_cny"]} for k in read.get("kit") or []]
        d = create_order(sklad, user, data, key=f"draft-{r['id']}", shot=r["photo"] or "", kit=kit)
        sklad.db.run("UPDATE order_drafts SET status='done', doc_id=? WHERE id=?", d["id"], r["id"])
        _remember(sklad, r, read, d, data.get("map"))
        return d


def delete_draft(sklad: Sklad, user: dict, draft_id) -> None:
    need_boss(user)
    r = _draft(sklad, draft_id)
    sklad.db.run("UPDATE order_drafts SET status='canceled' WHERE id=?", r["id"])
    sklad.event(user["id"], None, f"Заявка по скриншоту №{r['id']} удалена")


# ---------------------------------------------------------------- memory: what this supplier calls our goods
def _remember(sklad: Sklad, draft: dict, read: dict, d: dict, chosen):
    """chosen: number of the line on the screenshot -> our product, as the person left it in the window."""
    have = [l["product_id"] for l in d["lines"]]
    chosen = {str(k): int(v) for k, v in chosen.items() if str(v).isdigit()} if isinstance(chosen, dict) else {}
    items = read.get("items") or []
    for n, i in enumerate(items):
        pid = chosen.get(str(n)) or (i.get("product_id") if i.get("product_id") in have else None)
        if pid not in have:
            pid = have[n] if d["lines"][0]["temp"] and len(have) == len(items) else have[0] if len(items) == len(have) == 1 else None
        if pid:
            _keep(sklad, draft, read, i, pid, "")
    for k in read.get("kit") or []:
        if items:
            _keep(sklad, draft, read, k, None, _label(items[0]))


def _keep(sklad: Sklad, draft: dict, read: dict, i: dict, pid, kit_to: str):
    who = (i["title"], i.get("variant") or "", read.get("supplier") or "")
    sklad.db.run("DELETE FROM goods_memory WHERE title=? AND variant=? AND supplier=?", *who)
    sklad.db.run("INSERT INTO goods_memory(title,variant,supplier,photo,product_id,kit_to,updated_at) VALUES(?,?,?,?,?,?,?)",
                 *who, draft["photo"] or "", pid, kit_to, now())


def memory_list(sklad: Sklad, user: dict) -> list[dict]:
    need_boss(user)
    out = []
    for r in sklad.db.q("SELECT m.*, p.name, p.photo own, p.archived FROM goods_memory m LEFT JOIN products p ON p.id=m.product_id "
                        "ORDER BY m.updated_at DESC, m.id DESC LIMIT 500"):
        u = sklad.db.one("SELECT shop, uz_title, image FROM uzum_skus WHERE product_id=? LIMIT 1", r["product_id"]) or {}
        out.append({"id": r["id"], "title": r["title"], "variant": r["variant"], "supplier": r["supplier"], "kit_to": r["kit_to"],
                    "photo": f"/photo/{r['photo']}" if r["photo"] else "", "product_id": r["product_id"], "name": r["name"] or "",
                    "card": u.get("uz_title") or "", "shop": u.get("shop") or "", "gone": bool(r["archived"]),
                    "image": f"/photo/{r['own']}" if r["own"] else picture(u.get("image"))})
    return out


def memory_save(sklad: Sklad, user: dict, data: dict) -> dict:
    need_boss(user)
    r = sklad.db.one("SELECT * FROM goods_memory WHERE id=?", as_int(data.get("id"), "Запись", 1))
    if not r:
        raise SkladError("Этой записи уже нет. Обновите страницу")
    if data.get("drop"):
        sklad.db.run("DELETE FROM goods_memory WHERE id=?", r["id"])
    else:
        sklad.db.run("UPDATE goods_memory SET product_id=?, kit_to='', updated_at=? WHERE id=?", sklad.product(data.get("product_id"))["id"],
                     now(), r["id"])
    return {"ok": True}


# ---------------------------------------------------------------- a new product gets its Uzum card
def card_tasks(sklad: Sklad) -> list[dict]:
    """Batches whose goods have no card in the cabinet yet: a task of the manager until they are joined."""
    out: dict[str, dict] = {}
    for r in sklad.db.q("SELECT d.id, d.eta, d.ordered, d.created_at, d.status, d.card, l.product_id, l.qty, p.name, p.photo FROM docs d "
                        "JOIN doc_lines l ON l.doc_id=d.id JOIN products p ON p.id=l.product_id "
                        "WHERE d.type='supply' AND d.status<>'canceled' AND p.temp<>'' AND p.archived=0 ORDER BY d.id, l.id"):
        head, _, variant = r["name"].partition(" · ")
        t = out.setdefault(r["card"], {"id": r["id"], "name": head.removeprefix("🆕 "), "eta": r["eta"], "ordered": r["ordered"], "came": False,
                                       "days": (now() - r["created_at"]) // 86400, "image": "", "items": {}})
        t["came"] = t["came"] or r["status"] == "received"
        t["image"] = t["image"] or (f"/photo/{r['photo']}" if r["photo"] else "")
        item = t["items"].setdefault(r["product_id"], {"product_id": r["product_id"], "variant": variant, "qty": 0,
                                                       "image": f"/photo/{r['photo']}" if r["photo"] else ""})
        item["qty"] += r["qty"]
    return [{**t, "items": list(t["items"].values())} for t in out.values()]


def link_card(sklad: Sklad, user: dict, data: dict) -> dict:
    """«Карточка готова»: the temporary goods become the real SKUs with all their pieces, money and history."""
    need_boss(user)
    db = sklad.db
    with db.tx():
        d = sklad.doc(data.get("id"))
        temp = {r["id"]: r for r in db.q("SELECT * FROM products WHERE temp=? AND temp<>'' AND archived=0", d["card"] or "")}
        if not temp:
            raise SkladError("Эта партия уже привязана к карточке. Обновите страницу")
        pairs = {as_int(k, "Товар", 1): as_int(v, "SKU", 1) for k, v in (data.get("map") or {}).items() if v}
        if set(pairs) != set(temp):
            raise SkladError("Выберите SKU для каждого цвета")
        if len(set(pairs.values())) != len(pairs):
            raise SkladError("Один и тот же SKU выбран для двух цветов")
        cards = {card_key(sklad, sklad.product(pid)["id"]) for pid in pairs.values()}
        if len(cards) > 1 or not min(cards).startswith("u"):
            raise SkladError("Все цвета должны быть SKU одной карточки Uzum")
        docs = [r["id"] for r in db.q("SELECT id FROM docs WHERE card=? AND type='supply' ORDER BY id", d["card"])]
        for old, new in pairs.items():
            clash = db.one("SELECT 1 FROM box_items a JOIN box_items b ON b.box_id=a.box_id WHERE a.product_id=? AND b.product_id=?", old, new)
            if clash:
                raise SkladError("В одной коробке лежат оба товара. Сначала расформируйте эту коробку")
            real, was = sklad.product(new), temp[old]
            for table in ("doc_lines", "moves", "box_items", "box_moves", "goods_memory"):
                db.run(f"UPDATE {table} SET product_id=? WHERE product_id=?", new, old)
            db.run("DELETE FROM cells WHERE product_id=? AND warehouse_id IN (SELECT warehouse_id FROM cells WHERE product_id=?)", old, new)
            db.run("UPDATE cells SET product_id=? WHERE product_id=?", new, old)
            db.run("UPDATE products SET per_box=CASE WHEN per_box>0 THEN per_box ELSE ? END, full_box=MAX(full_box,?), "
                   "cost=CASE WHEN cost>0 THEN cost ELSE ? END WHERE id=?", was["per_box"] or 0, was["full_box"] or 0, was["cost"] or 0, real["id"])
            db.run("UPDATE products SET archived=1, temp='' WHERE id=?", old)
        for doc_id in docs:
            plan = {str(pairs.get(int(k), int(k))): v for k, v in
                    json.loads(db.one("SELECT auto_plan FROM docs WHERE id=?", doc_id)["auto_plan"] or "{}").items()}
            db.run("UPDATE docs SET auto_plan=? WHERE id=?", json.dumps(plan) if plan else "", doc_id)  # keeps its old card until it is numbered
            db.run("UPDATE docs SET batch_no=?, card=? WHERE id=?", next_number(sklad, min(cards), list(pairs.values())), min(cards), doc_id)
            if db.one("SELECT 1 FROM docs WHERE id=? AND status='received'", doc_id):
                sklad.batch_cost(doc_id)
        name = next(iter(temp.values()))["name"].split(" · ")[0].removeprefix("🆕 ")
        sklad.event(user["id"], d["id"], f"{sklad.title(d)}: новый товар «{name}» привязан к карточке Uzum")
        sklad.notify(f"✅ Карточка готова: «{name}»\nПартия привязана, товар и себестоимость перешли на SKU карточки.\nСделал: {user['name']}", "task")
        return sklad.doc(d["id"])


def remind_cards(sklad: Sklad) -> int:
    """The card is still not there a week after the order: said once a week."""
    said = 0
    for t in card_tasks(sklad):
        last = sklad.db.one("SELECT card_said FROM docs WHERE id=?", t["id"])["card_said"] or 0
        if t["days"] < CARD_DAYS or last > now() - CARD_DAYS * 86400:
            continue
        sklad.db.run("UPDATE docs SET card_said=? WHERE id=?", now(), t["id"])
        sklad.notify(f"⏰ Уже {t['days']} дн нет карточки Uzum: «{t['name']}»\nСайт: Задания → «Карточка готова».", "task", mention=True)
        said += 1
    return said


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
    for l in d["lines"]:  # the picture of exactly this colour
        u = sklad.db.one("SELECT MAX(u.image) image, MAX(p.photo) photo FROM products p LEFT JOIN uzum_skus u ON u.product_id=p.id WHERE p.id=?",
                         l["product_id"])
        l["image"] = f"/photo/{u['photo']}" if u["photo"] else picture(u["image"])
    pid = d["lines"][0]["product_id"] if d["lines"] else 0
    r = sklad.db.one("SELECT shop, account, uz_title, uz_title_uz, image FROM uzum_skus WHERE product_id=? ORDER BY sku_id LIMIT 1", pid) or {}
    p = sklad.db.one("SELECT name, photo FROM products WHERE id=?", pid) or {}
    no_card = any(l["temp"] for l in d["lines"])
    return {"no_card": no_card, "check": batch_check(d), "kit": json.loads(d["kit"] or "[]"), "auto_plan": json.loads(d["auto_plan"] or "{}"),
            "title": r.get("uz_title") or (p["name"].split(" · ")[0] if no_card else p.get("name")) or "", "title_uz": r.get("uz_title_uz") or "", "shop": r.get("shop") or "",
            "account": r.get("account") or "", "image": f"/photo/{p['photo']}" if p.get("photo") else picture(r.get("image"))}
