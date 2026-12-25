"""Automatic invoices: what to bring to Uzum, how much and in how many boxes.

The table only suggests; a person takes. The program makes invoices by itself only for batches with the tick
«Взять автоматическую накладную». One invoice = one box = one card (its colours may share a box)."""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta

from . import plan, trips
from .buy import card_key
from .core import Sklad, SkladError, as_id, as_int, clean, day, money_value, need, need_boss, now, picture, sku_code, today
from .trips import apart, shift
from .uzum import inv_title, invoice_state

STOCK_DAYS = 30  # the speed is the average of this many days in stock
FULL_HISTORY = 14  # fewer days with a known stock: the speed is an estimate
SEARCH = 3  # how many days further a day with other invoices is looked for


# ---------------------------------------------------------------- how fast a SKU sells
def speeds(sklad: Sklad) -> dict[int, dict]:
    """sku -> {"daily", "est", "own"}. Days when Uzum had none of the goods do not make the speed smaller."""
    db = sklad.db
    start = datetime.strptime(today(), "%Y-%m-%d")
    past = [(start - timedelta(days=n)).strftime("%Y-%m-%d") for n in range(1, 121)]
    days: dict[int, dict] = {}
    for r in db.q("SELECT * FROM sku_days WHERE day>=? AND day<?", past[-1], today()):
        days.setdefault(r["sku_id"], {})[r["day"]] = (r["sold"] or 0, r["fbo"])
    own = {r["sku_id"]: r["daily"] for r in db.q("SELECT * FROM sku_own WHERE daily>0")}
    out = {}
    for u in db.q("SELECT sku_id, fbo, sold30, sold60 FROM uzum_skus"):
        rows = days.get(u["sku_id"], {})
        sales = [d for d, (n, _) in rows.items() if n > 0]
        known = sum(1 for _, f in rows.values() if f)
        if sales:
            first, last = min(sales), past[0] if (u["fbo"] or 0) > 0 else max(sales)
            took = []
            for d in past:
                n, f = rows.get(d, (0, None))
                if n > 0 or (f or 0) > 0 or (f is None and first <= d <= last):
                    took.append(n)
                if len(took) == STOCK_DAYS:
                    break
            daily = sum(took) / max(len(took), 7)
        elif known >= FULL_HISTORY:
            daily = 0.0
        else:
            daily = (u["sold30"] or 0) / 30 or (u["sold60"] or 0) / 60
        out[u["sku_id"]] = {"daily": own.get(u["sku_id"]) or daily, "est": known < FULL_HISTORY and u["sku_id"] not in own, "own": u["sku_id"] in own}
    return out


def set_daily(sklad: Sklad, user: dict, sku_id, value) -> dict:
    """Sales a day typed by hand; empty or 0: counted by the program again."""
    need_boss(user)
    sku_id, daily = as_int(sku_id, "SKU", 1), money_value(value or 0, "Продаж в день")
    sklad.db.run("INSERT INTO sku_own(sku_id,daily) VALUES(?,?) ON CONFLICT(sku_id) DO UPDATE SET daily=excluded.daily", sku_id, daily)
    return {"daily": daily}


# ---------------------------------------------------------------- boxes
def box_round(want: int, box: int, full: bool, most: int, urgent: bool) -> int:
    """Up to half a box (or to full ones only). Too little for a box waits, and if it is urgent a whole box goes."""
    want = min(want, most)
    if box <= 1 or want <= 0:
        return max(want, 0)
    half = box if full else math.ceil(box / 2)
    if want < half:
        return min(box, most) if urgent else 0
    whole, rest = divmod(want, box)
    up = whole * box + (0 if not rest else half if rest <= half else box)
    if up <= most:
        return up
    return (most // box * box or (most if urgent else 0)) if full else most


def spread(items: list[dict], total: int) -> None:
    """Change the quantities of one card to this total: the colour that runs out first gets more, the best supplied one loses."""
    def lasts(i):
        return (i["there"] + i["qty"]) / i["daily"] if i["daily"] else 1e9
    have = sum(i["qty"] for i in items)
    while have < total:
        can = [i for i in items if i["qty"] < i["most"]]
        if not can:
            break
        min(can, key=lasts)["qty"] += 1
        have += 1
    while have > total:
        max((i for i in items if i["qty"]), key=lasts)["qty"] -= 1
        have -= 1


def split_boxes(items: list[tuple[int, int]], box: int) -> list[list[dict]]:
    """[(sku, pieces)] -> one list for every box; without «штук в коробке» everything is one invoice."""
    if box <= 0:
        return [[{"sku_id": s, "qty": q} for s, q in items if q]] if any(q for _, q in items) else []
    out, room = [], 0
    for sku, qty in items:
        while qty > 0:
            if not room:
                out.append([])
                room = box
            n = min(qty, room)
            out[-1].append({"sku_id": sku, "qty": n})
            qty, room = qty - n, room - n
    return out


# ---------------------------------------------------------------- days and cars
def loads(sklad: Sklad) -> list[dict]:
    """How full the days ahead are: all shops together, one car a day for one Uzum warehouse."""
    s, out = trips.settings(sklad), {}
    for r in sklad.db.q("SELECT * FROM uzum_invoices WHERE done=0 AND canceled=0 AND slot>0"):
        if invoice_state(r) == "waiting" and day(r["slot"]) >= today():
            key = (day(r["slot"]), r["stock"] or "")
            out[key] = out.get(key, 0) + r["total"]
    for r in sklad.db.q(f"SELECT day, items FROM auto_invoices WHERE {plan.WAITING}"):
        key = next((k for k in out if k[0] == r["day"]), (r["day"], s["stock"]))
        out[key] = out.get(key, 0) + sum(i["qty"] for i in json.loads(r["items"]))
    return [{"day": d, "stock": w, "total": n, "lack": max(s["car_min"] - n, 0)} for (d, w), n in sorted(out.items())]


def best_day(sklad: Sklad, first: str, last: str) -> str:
    """A day that already has invoices is better than a new empty one."""
    found = [x for x in loads(sklad) if first <= x["day"] <= last]
    return max(found, key=lambda x: (x["total"], x["day"]))["day"] if found else first


def _storage(sklad: Sklad, s: dict) -> dict[str, int | None]:
    """card -> how many more pieces fit under the limit of paid storage (None: nothing is paid now)."""
    out: dict[str, int | None] = {}
    for r in sklad.db.q("SELECT shop_id, uz_product, category, SUM(COALESCE(paid_amount,0)) paid, SUM(COALESCE(fbo,0)) fbo "
                        "FROM uzum_skus GROUP BY shop_id, uz_product"):
        limit = s["limits"].get(r["category"] or "", s["limit_day"])
        if limit and r["paid"] > 0 and r["fbo"] > 0:
            out[f"u{r['shop_id']}-{r['uz_product']}"] = max(int((limit - r["paid"]) / (r["paid"] / r["fbo"])), 0)
    return out


def _fresh(sklad: Sklad) -> set[int]:
    """New products: marked in the batch and never sold yet. The whole batch goes, storage is free for the first time."""
    return {r["product_id"] for r in sklad.db.q(
        "SELECT DISTINCT l.product_id FROM doc_lines l JOIN docs d ON d.id=l.doc_id WHERE d.type='supply' AND d.fresh=1 AND d.status<>'canceled' "
        "AND NOT EXISTS (SELECT 1 FROM uzum_skus u WHERE u.product_id=l.product_id AND (COALESCE(u.sold_all,0)>0 OR COALESCE(u.sold60,0)>0 OR COALESCE(u.fbo,0)>0))")}


# ---------------------------------------------------------------- the table «Автоматические»
LEVELS = ("red", "orange", "yellow")


def table(sklad: Sklad, user: dict | None = None) -> dict:
    if user is not None:
        need_boss(user)
    db, s = sklad.db, trips.settings(sklad)
    speed, coming, have = speeds(sklad), plan.expected(sklad), plan.free(sklad)
    storage, fresh, first_ours = _storage(sklad, s), _fresh(sklad), _shelf_first(sklad)
    rows, gone = [], 0
    for u in db.q("SELECT u.*, p.name pname, p.photo pphoto, p.per_box, p.full_box FROM uzum_skus u JOIN products p ON p.id=u.product_id "
                  "WHERE p.archived=0 AND u.uz_product IS NOT NULL ORDER BY u.sku_id"):
        sku, pid, fbo = u["sku_id"], u["product_id"], u["fbo"] or 0
        daily, there = speed[sku]["daily"], fbo + coming.get(sku, 0)
        new, card = pid in fresh, f"u{u['shop_id']}-{u['uz_product']}"
        left = there / daily if daily else None
        room = None if new else storage.get(card)
        paid = (u["paid_amount"] or 0) > 0 or (u["pstorage"] or 0) > 0
        if there <= 0:
            level = "red"
        elif left is not None and left <= s["soon"]:
            level = "orange"
        elif left is not None and left <= s["more"] and not paid:
            level = "yellow"
        elif sku in first_ours:
            level = "yellow"
        else:
            continue
        if not have.get(pid, 0):
            gone += there <= 0 and daily > 0
            continue
        rows.append({"sku_id": sku, "product_id": pid, "name": sku_code(u) or u["title"] or u["pname"], "level": level, "fbo": fbo,
                     "coming": coming.get(sku, 0), "there": there, "daily": round(daily, 2), "est": speed[sku]["est"], "own": speed[sku]["own"],
                     "left": None if left is None else round(left, 1), "ends": shift(today(), int(left)) if left is not None and left < 400 else "",
                     "image": f"/photo/{u['pphoto']}" if u["pphoto"] else picture(u["image"]), "new": new, "room": room, "card": card,
                     "shop_id": u["shop_id"], "shop": u["shop"] or "", "account": u["account"], "title": u["uz_title"] or u["pname"],
                     "title_uz": u["uz_title_uz"] or "", "box": u["per_box"] or 0, "full": u["full_box"] or 0, "batch": first_ours.get(sku)})
    rows.sort(key=lambda x: (LEVELS.index(x["level"]), x["left"] if x["left"] is not None else 0))
    cards: dict[str, dict] = {}
    for x in rows:  # the shop that runs out first gets our goods first
        mine = have[x["product_id"]]
        if x["new"]:
            want = mine
        else:
            want = math.ceil(x["daily"] * s["cover"] - max(x["fbo"] - x["daily"] * s["reserve_days"], 0) - x["coming"])
        if x["room"] is not None:
            want = min(want, x["room"])
        x["stock"], x["qty"], x["most"] = mine, max(min(want, mine), 0), mine
        have[x["product_id"]] = mine - x["qty"]
        c = cards.setdefault(x["card"], {k: x[k] for k in ("card", "shop_id", "shop", "account", "title", "title_uz", "image", "level", "left", "new")}
                             | {"items": [], "box": 0, "full": 0, "note": ""})
        c["items"].append(x)
        c["box"], c["full"] = max(c["box"], x["box"]), max(c["full"], x["full"])
    for c in cards.values():
        want = sum(i["qty"] for i in c["items"])
        total = want if c["new"] else box_round(want, c["box"], bool(c["full"]), sum(i["most"] for i in c["items"]), c["level"] != "yellow")
        spread(c["items"], total)
        c["total"] = sum(i["qty"] for i in c["items"])
        notes = []
        if want and not c["total"]:
            notes.append(f"Нужно {want} шт, для коробки мало ({c['box']} шт). Подождём")
        elif not want and any(not i["daily"] and not i["new"] for i in c["items"]):
            notes.append("Продаж не было, впишите количество сами")
        elif not want:
            notes.append("Платное хранение уже на лимите")
        if not c["box"]:
            notes.append("Впишите, сколько штук в коробке")
        if any(i["room"] is not None and i["room"] < c["total"] for i in c["items"]) and c["total"]:
            notes.append("Полная коробка может попасть в платное хранение")
        batch = next((i["batch"] for i in c["items"] if i["batch"]), None)
        if batch:
            notes.append(f"Сначала это со склада, остальное приедет с партией №{batch}")
        c["note"] = " · ".join(notes)
        for i in c["items"]:
            i.pop("there")
            i.pop("room")
    out = list(cards.values())
    counts = {lv: sum(1 for c in out for i in c["items"] if i["level"] == lv) for lv in LEVELS}
    return {"settings": s, "cards": out, "counts": counts, "gone": gone, "days": loads(sklad), "queue": trips.queue(sklad),
            "checked": db.setting("refill_checked") == today()}


def _shelf_first(sklad: Sklad) -> dict[int, int]:
    """sku -> batch number: a ticked batch counts on the goods that already lie here, so they are offered before it comes."""
    out = {}
    for d in sklad.db.q("SELECT id FROM docs WHERE type='supply' AND status IN ('planned','transit') AND auto_take=1 AND fresh=0 AND eta<>''"):
        doc = sklad.doc(d["id"])
        for r in batch_plan(sklad, doc)["rows"]:
            if r["from_shelf"] > 0:
                out[r["sku_id"]] = doc["batch_no"] or doc["id"]
    return out


def checked(sklad: Sklad, user: dict) -> dict:
    need_boss(user)
    if sklad.db.setting("refill_checked") != today():
        sklad.db.set_setting("refill_checked", today())
        sklad.event(user["id"], None, "Автоматические накладные на сегодня проверены")
    return {"ok": True}


def take(sklad: Sklad, user: dict, data: dict) -> dict:
    """«Взять накладную»: the ticked rows become approved invoices, one for every box. Checked again: nothing is promised twice."""
    need_boss(user)
    db, token, s = sklad.db, clean(data.get("token"), 60), trips.settings(sklad)
    if not token:
        raise SkladError("Обновите страницу и нажмите ещё раз")
    with db.tx():
        if db.one("SELECT 1 FROM auto_invoices WHERE token=?", token):
            raise SkladError("Эта кнопка уже сработала. Накладные в очереди")
        have, rows, red = plan.free(sklad), [], False
        cards: dict[tuple, list] = {}
        for i in data.get("items") or []:
            qty = as_int(i.get("qty") or 0, "Количество")
            if not qty:
                continue
            u = db.one("SELECT u.*, p.per_box FROM uzum_skus u JOIN products p ON p.id=u.product_id WHERE u.sku_id=?", as_int(i.get("sku_id"), "SKU", 1))
            if not u:
                raise SkladError("Товар не найден. Обновите страницу")
            if qty > have.get(u["product_id"], 0):
                raise SkladError(f"«{sku_code(u) or u['title']}»: свободно на складе {have.get(u['product_id'], 0)} шт, а вы берёте {qty}")
            have[u["product_id"]] -= qty
            red = red or not u["fbo"]
            cards.setdefault((u["shop_id"], u["uz_product"]), []).append((u["sku_id"], qty, u["per_box"] or 0))
        if not cards:
            raise SkladError("Отметьте товары и впишите количество")
        first = shift(today(), 1)
        date = clean(data.get("day"), 10) or best_day(sklad, first, shift(today(), SEARCH if red else s["soon"]))
        if apart(today(), date) < 1:
            raise SkladError("Дата накладной должна быть не раньше завтра")
        for (shop_id, _), items in cards.items():
            for box in split_boxes([(sku, qty) for sku, qty, _ in items], max(b for _, _, b in items)):
                rows.append((date, shop_id, json.dumps(box)))
        for date_, shop_id, items in rows:
            db.run("INSERT INTO auto_invoices(day,shop_id,items,created_at,created_by,token) VALUES(?,?,?,?,?,?)", date_, shop_id, items, now(), user["id"], token)
        db.set_setting("refill_checked", today())
        sklad.event(user["id"], None, f"Взяты автоматические накладные: {len(rows)} на {date}")
    return {"count": len(rows), "day": date}


# ---------------------------------------------------------------- a batch from China with the square tick
def batch_plan(sklad: Sklad, d: dict) -> dict:
    """What the tick will make. d: lines, card, eta, fresh, status, auto_plan (pieces typed by hand), id."""
    db, s = sklad.db, trips.settings(sklad)
    lines = [l for l in d["lines"] if (l.get("done_qty") if d.get("status") == "received" else l["qty"])]
    out = {"rows": [], "date": "", "total": 0, "boxes": [], "box": 0, "note": "", "wait": ""}
    if any(l.get("temp") for l in lines) or not lines:
        return {**out, "wait": "card", "note": "Карточки ещё нет: накладные появятся после того, как партию привяжут к карточке"}
    came = d.get("status") == "received"
    if not d.get("eta") and not came:
        out["wait"] = "eta"
        out["note"] = "Впишите дату прихода: без неё накладную взять нельзя"
    card = d.get("card") or card_key(sklad, lines[0]["product_id"])
    if not card.startswith("u"):
        return {**out, "wait": "uzum", "note": "Этого товара нет на Uzum, накладную взять нельзя"}
    first = shift(max(d.get("eta") or today(), today()), s["reserve_days"])
    if came:
        first = shift(today(), 1)
    date = best_day(sklad, first, shift(first, SEARCH))
    speed, coming, ours = speeds(sklad), plan.expected(sklad, d.get("id") or 0), plan.free(sklad)
    room = _storage(sklad, s).get(card)
    typed = d.get("auto_plan") or {}
    typed = json.loads(typed) if isinstance(typed, str) else typed
    fresh, gap, full = bool(d.get("fresh")), apart(today(), date), False
    for l in lines:
        pid = l["product_id"]
        u = db.one("SELECT u.*, p.per_box, p.full_box, p.name pname FROM uzum_skus u JOIN products p ON p.id=u.product_id "
                   "WHERE u.product_id=? AND 'u'||u.shop_id||'-'||u.uz_product=?", pid, card)
        if not u:
            continue
        most = min(l["done_qty"] or 0, ours.get(pid, 0)) if came else l["qty"]
        daily, fbo, soon = speed[u["sku_id"]]["daily"], u["fbo"] or 0, coming.get(u["sku_id"], 0)
        on_day = max(fbo - daily * gap, 0)
        lack = max(math.ceil(daily * s["cover"] - on_day - soon), 0)
        shelf = 0 if fresh or came else min(ours.get(pid, 0), lack)
        qty, hand = most if fresh else min(lack - shelf, most), str(pid) in typed
        if hand:
            qty = min(as_int(typed[str(pid)], "Количество"), most)
        out["box"], full = max(out["box"], as_int(d.get("per_box") or 0, "Штук в коробке") or u["per_box"] or 0), full or bool(u["full_box"])
        out["rows"].append({"product_id": pid, "sku_id": u["sku_id"], "shop_id": u["shop_id"], "name": sku_code(u) or u["title"] or u["pname"],
                            "daily": daily, "est": speed[u["sku_id"]]["est"], "fbo": fbo, "on_day": int(on_day), "coming": soon, "need": lack,
                            "from_shelf": shelf, "qty": max(qty, 0), "most": most, "hand": hand, "there": on_day + soon + shelf,
                            "ask": not daily and not fresh and not hand, "enough": int((fbo + soon) / daily) if daily and not lack else None})
    rows = out["rows"]
    held = room is not None and not fresh and not any(r["hand"] for r in rows) and room < sum(r["qty"] for r in rows)  # paid storage
    if held:
        spread(rows, min(sum(r["qty"] for r in rows), room))
    if not fresh and not any(r["hand"] for r in rows):  # a whole box is worth it when the goods are about to end on Uzum
        urgent = any(r["daily"] and (r["on_day"] + r["coming"]) / r["daily"] <= s["soon"] for r in rows)
        spread(rows, box_round(sum(r["qty"] for r in rows), out["box"], full, sum(r["most"] for r in rows if not r["ask"]), urgent))
    out.update(date=date, total=sum(r["qty"] for r in rows))
    out["boxes"] = [sum(i["qty"] for i in b) for b in split_boxes([(r["sku_id"], r["qty"]) for r in rows], out["box"])]
    for r in rows:
        r.pop("there")
        r["daily"] = round(r["daily"], 2)
    if not out["note"]:
        if rows and not out["total"]:
            enough = [r["enough"] for r in rows if r["enough"] is not None]
            out["note"] = ("Продаж не было: впишите количество сами" if all(r["ask"] for r in rows) else
                           "Платное хранение уже на лимите: программа накладную не берёт, количество можно вписать самому" if held else
                           f"Накладная не нужна, хватит на {min(enough)} дн" if enough else "Для коробки пока мало, накладная не нужна")
        elif any(r["ask"] for r in rows):
            out["note"] = "По цветам без продаж впишите количество сами"
    return out


def preview(sklad: Sklad, user: dict, data: dict) -> dict:
    """The numbers under the tick while the window is being filled in."""
    need_boss(user)
    lines = [{"product_id": as_int(x.get("product_id"), "Товар", 1), "qty": as_int(x.get("qty") or 0, "Количество")} for x in data.get("lines") or []]
    for l in lines:
        l["temp"] = sklad.product(l["product_id"])["temp"]
    d = {"id": as_int(data["id"], "Партия", 1) if data.get("id") else 0, "lines": lines, "eta": clean(data.get("eta"), 10), "fresh": bool(data.get("fresh")),
         "per_box": data.get("per_box"), "auto_plan": data.get("auto_plan") if isinstance(data.get("auto_plan"), dict) else {}}
    if d["eta"]:
        try:
            datetime.strptime(d["eta"], "%Y-%m-%d")
        except ValueError:
            d["eta"] = ""
    return batch_plan(sklad, d)


def make_batches(sklad: Sklad) -> int:
    """The tick is the consent: the invoices of ticked batches go to the queue without another button."""
    db, made = sklad.db, 0
    for r in db.q("SELECT id FROM docs WHERE type='supply' AND auto_take=1 AND auto_done=0 AND (status IN ('planned','transit') "
                  "OR status='received' AND updated_at>?) ORDER BY eta, id", now() - 30 * 86400):
        with db.tx():
            if db.one("SELECT 1 FROM uzum_invoices WHERE batch_id=? AND canceled=0", r["id"]):  # its invoices are in Uzum already
                db.run("UPDATE docs SET auto_done=1 WHERE id=?", r["id"])
                continue
            d = sklad.doc(r["id"])
            p = batch_plan(sklad, d)
            if p["wait"] or not p["total"]:
                continue
            boxes = split_boxes([(x["sku_id"], x["qty"]) for x in p["rows"]], p["box"])
            for box in boxes:
                db.run("INSERT INTO auto_invoices(day,shop_id,items,created_at,created_by,token,batch_id) VALUES(?,?,?,?,?,?,?)",
                       p["date"], p["rows"][0]["shop_id"], json.dumps(box), now(), d["auto_by"], f"batch-{d['id']}", d["id"])
            db.run("UPDATE docs SET auto_done=1 WHERE id=?", d["id"])
            sklad.event(d["auto_by"], d["id"], f"{sklad.title(d)}: автоматические накладные {len(boxes)} шт на {p['date']}, всего {p['total']} шт")
            made += len(boxes)
    return made


def after_edit(sklad: Sklad, before: dict | None, d: dict) -> dict:
    """The person changed the batch: the waiting invoices follow, the ones already in Uzum are named for a decision."""
    db = sklad.db
    out = {"off": [], "move": []}
    if not before:
        return out
    linked = [r for r in db.q("SELECT * FROM uzum_invoices WHERE batch_id=? AND canceled=0 AND done=0", d["id"]) if invoice_state(r) == "waiting"]
    first = shift(d["eta"], trips.settings(sklad)["reserve_days"]) if d["eta"] else ""
    if not d["auto_take"] and before["auto_take"]:
        db.run("UPDATE auto_invoices SET status='canceled', note='Галочка снята' WHERE batch_id=? AND status IN ('wait','error','late')", d["id"])
        db.run("UPDATE docs SET auto_done=0 WHERE id=?", d["id"])
        out["off"] = [{"id": r["id"], "title": inv_title(r)} for r in linked]
    elif first and before["eta"] != d["eta"]:
        db.run("UPDATE auto_invoices SET day=?, status='wait', next_at=0, note='' WHERE batch_id=? AND status IN ('wait','error','late')", first, d["id"])
        out["move"] = [{"id": r["id"], "title": inv_title(r)} for r in linked if day(r["slot"]) < first]
    return out


def links(sklad: Sklad) -> dict[int, list]:
    """batch -> its invoices: in Uzum and still waiting for a date."""
    out: dict[int, list] = {}
    for r in sklad.db.q("SELECT * FROM uzum_invoices WHERE batch_id IS NOT NULL AND canceled=0 ORDER BY slot, id"):
        out.setdefault(r["batch_id"], []).append({"id": r["id"], "number": r["number"], "day": day(r["slot"]) if r["slot"] else "", "total": r["total"],
                                                  "state": invoice_state(r)})
    for r in sklad.db.q("SELECT * FROM auto_invoices WHERE batch_id IS NOT NULL AND status NOT IN ('done','canceled') ORDER BY day, id"):
        out.setdefault(r["batch_id"], []).append({"id": 0, "number": "", "day": r["day"], "total": sum(i["qty"] for i in json.loads(r["items"])),
                                                  "state": "queue", "note": r["note"]})
    return out


# ---------------------------------------------------------------- goods that are late, goods to pack
def late(sklad: Sklad, user: dict | None = None) -> list[dict]:
    """Invoices in danger: the batch does not come in time, fewer pieces came, or the goods are nowhere."""
    if user is not None:
        need_boss(user)
    s, where, out = trips.settings(sklad), trips.stages(sklad), []
    for r in sklad.db.q("SELECT * FROM uzum_invoices WHERE done=0 AND canceled=0 AND doc_id IS NULL AND slot>? ORDER BY slot, id", now()):
        at = where.get(r["id"])
        if not at or at["stage"] == "here" or sum(at["lack"].values()) <= (r["less"] or 0) and at["batch"] and not at["away"]:
            continue
        date, near_ = day(r["slot"]), r["slot"] - now() <= s["burn_days"] * 86400
        if at["away"]:
            if at["eta"] and today() <= at["eta"] < date:
                continue
            why = f"Партия №{at['batch_no']} не успевает: ждём {trips._nice(at['eta'])}" if at["eta"] else "У партии нет даты прихода"
            if at["eta"] and at["eta"] < today():
                why = f"Партия №{at['batch_no']} опаздывает: ждали {trips._nice(at['eta'])}"
        elif at["batch"]:
            why = f"Приехало меньше, чем в накладной: не хватает {sum(at['lack'].values())} шт"
        elif near_ and (r["made_by"] or at["stage"] == "transit"):
            why = "Товар ещё не приехал" if at["stage"] == "transit" else "Товара нет на складе"
        else:
            continue
        out.append({"id": r["id"], "title": inv_title(r), "day": date, "total": r["total"], "why": why, "batch": at["batch"] if at["away"] else None,
                    "less": sum(at["lack"].values()) if at["batch"] and not at["away"] else 0, "decided": r["burn"] == "wait",
                    "fine": r["slot"] - now() < 48 * 3600, "items": [{"name": i["title"], "qty": i["qty"]} for i in json.loads(r["items"] or "[]")]})
    return out


def go_with_less(sklad: Sklad, user: dict, inv_id) -> dict:
    """Fewer pieces came than the invoice says and we take what there is: the difference is not a loss of Uzum."""
    need_boss(user)
    r = sklad.db.one("SELECT * FROM uzum_invoices WHERE id=?", as_id(inv_id, "Накладная"))
    lack = sum((trips.stages(sklad).get(r["id"]) or {"lack": {}})["lack"].values()) if r else 0
    if not lack:
        raise SkladError("По этой накладной всего хватает. Обновите страницу")
    sklad.db.run("UPDATE uzum_invoices SET less=? WHERE id=?", lack, r["id"])
    sklad.event(user["id"], None, f"Накладная №{r['number']}: везём сколько есть, меньше на {lack} шт")
    sklad.notify(f"ℹ️ {inv_title(r)}\nВезём сколько есть: меньше на {lack} шт\nРешил: {user['name']}", "invoice")
    return {"less": lack}


def to_pack(sklad: Sklad) -> list[dict]:
    """The batch came in time: its invoices are packed until their day."""
    where = trips.stages(sklad)
    out = []
    for r in sklad.db.q("SELECT * FROM uzum_invoices WHERE done=0 AND canceled=0 AND doc_id IS NULL AND batch_id IS NOT NULL AND slot>? ORDER BY slot, id", now()):
        at = where.get(r["id"])
        if at and not at["away"] and (at["stage"] == "here" or r["less"]):
            out.append({"id": r["id"], "title": inv_title(r), "day": day(r["slot"]), "total": r["total"],
                        "items": [{"name": i["title"], "qty": i["qty"]} for i in json.loads(r["items"] or "[]")]})
    return out


# ---------------------------------------------------------------- messages
def watch(sklad: Sklad) -> int:
    """New red rows are said at once, each SKU one time until it is back on Uzum."""
    db, cards = sklad.db, table(sklad)["cards"]
    red = {i["sku_id"]: (c, i) for c in cards for i in c["items"] if i["level"] == "red" and i["qty"]}
    known = db.setting("refill_red")
    was = set(json.loads(known or "[]"))
    db.set_setting("refill_red", json.dumps(sorted(red)))
    new = [x for k, x in red.items() if k not in was]
    if not known or not new:  # the first time everything is new: the morning message tells it
        return 0
    sklad.notify("🔴 На Uzum закончилось, а у нас есть\n" + "\n".join(f"• {c['shop']} · {i['name']}: на складе {i['stock']} шт, везти {i['qty']}" for c, i in new[:15]) +
                 "\nСайт: Накладные → 🤖 Автоматические", "task", mention=True)
    return len(new)


def morning(sklad: Sklad) -> bool:
    """Once a day: the manager checks the table; batches that come tomorrow are asked about; new goods near paid storage."""
    db = sklad.db
    if db.setting("refill_day") == today():
        return False
    db.set_setting("refill_day", today())
    n = table(sklad)["counts"]
    if sum(n.values()):
        sklad.notify(f"📋 Проверьте автоматические накладные: 🔴 {n['red']}, 🟠 {n['orange']}, 🟡 {n['yellow']}\n"
                     "Сайт: Накладные → 🤖 Автоматические. Возьмите накладные или нажмите «Проверил».", "task", mention=True)
    _free_storage_ends(sklad)
    return True


def _free_storage_ends(sklad: Sklad):
    """Ten days before the free storage of a new product ends: how much of it is still not sold."""
    s, db = trips.settings(sklad), sklad.db
    for r in db.q("SELECT d.id, MIN(i.accepted_at) first FROM docs d JOIN uzum_invoices i ON i.batch_id=d.id WHERE d.fresh=1 AND i.done=1 "
                  "AND i.accepted_at<>'' GROUP BY d.id"):
        left = s["free_days"] - apart(r["first"][:10], today())
        if not 0 <= left <= 10 or db.setting(f"fresh_said:{r['id']}"):
            continue
        skus = db.q("SELECT u.* FROM uzum_skus u JOIN doc_lines l ON l.product_id=u.product_id WHERE l.doc_id=? AND u.fbo>0", r["id"])
        db.set_setting(f"fresh_said:{r['id']}", today())
        if skus:
            sklad.notify(f"⏳ Новый товар: через {left} дн кончится бесплатное хранение\n" +
                         "\n".join(f"• {u['shop']} · {sku_code(u) or u['title']}: на Uzum ещё {u['fbo']} шт" for u in skus[:15]), "task", mention=True)


def ask_arrival(sklad: Sklad) -> int:
    """The day before the goods come: «Приедет вовремя?», while an invoice can still be canceled without a fine."""
    said = 0
    linked = links(sklad)
    for d in sklad.db.q("SELECT id, eta, eta_asked, batch_no FROM docs WHERE type='supply' AND status IN ('planned','transit') AND eta<>'' AND eta<=?",
                        shift(today(), 1)):
        rows = [x for x in linked.get(d["id"], []) if x["state"] in ("waiting", "queue")]
        if d["eta_asked"] == d["eta"] or not rows:
            continue
        sklad.db.run("UPDATE docs SET eta_asked=eta WHERE id=?", d["id"])
        doc = sklad.doc(d["id"])
        sklad.notify(f"🚚 Партия №{d['batch_no'] or d['id']} ждём {trips._nice(d['eta'])}. Приедет вовремя?\n{sklad._summary(doc, 6)}\n"
                     f"Накладных на неё: {len(rows)}, ближайшая {trips._nice(min(x['day'] for x in rows if x['day']) or today())}.\n"
                     "Не успеет: перенесите дату сейчас. Отменить накладную без штрафа можно не позже чем за 48 часов до приёмки.\n"
                     "Решает владелец или менеджер.", "burn", mention=True,
                     buttons=[[{"text": "✅ Приедет вовремя", "data": f"bt:ok:{d['id']}"}]] +
                             [[{"text": f"📅 {trips._nice(shift(max(d['eta'], today()), n))}", "data": f"bt:{n}:{d['id']}"} for n in (1, 2, 3, 5)]])
        said += 1
    return said


def packed_news(sklad: Sklad) -> int:
    """The goods of an invoice have come: tell the staff to pack them."""
    said = 0
    for d in sklad.db.q("SELECT id FROM docs WHERE type='supply' AND status='received' AND pack_said IN (0,2) AND id IN (SELECT batch_id FROM uzum_invoices WHERE canceled=0 AND done=0)"):
        rows = [x for x in links(sklad).get(d["id"], []) if x["state"] == "waiting"]
        sklad.db.run("UPDATE docs SET pack_said=1 WHERE id=?", d["id"])
        if rows:
            sklad.notify(f"✅ Товар на складе, упакуйте до {trips._nice(rows[0]['day'])}\n" + "\n".join(f"• Накладная №{x['number']}: {x['total']} шт" for x in rows[:20]),
                         "task", mention=True)
            said += 1
    return said


def recount(sklad: Sklad) -> None:
    """The batch has come while its invoices still wait for a date: they are counted again from what really arrived."""
    db = sklad.db
    for r in db.q("SELECT id FROM docs d WHERE type='supply' AND status='received' AND auto_done=1 AND pack_said=0 "
                  "AND NOT EXISTS (SELECT 1 FROM uzum_invoices u WHERE u.batch_id=d.id AND u.canceled=0) "
                  "AND EXISTS (SELECT 1 FROM auto_invoices a WHERE a.batch_id=d.id AND a.status IN ('wait','late','error')) "
                  "AND NOT EXISTS (SELECT 1 FROM auto_invoices a WHERE a.batch_id=d.id AND a.status IN ('making','check'))"):
        db.run("UPDATE auto_invoices SET status='canceled', note='Пересчитано после прихода' WHERE batch_id=? AND status IN ('wait','late','error')", r["id"])
        db.run("UPDATE docs SET auto_done=0, pack_said=2 WHERE id=?", r["id"])


def tasks(sklad: Sklad, user: dict) -> dict:
    """Everything that waits for a person, by role."""
    need(user, 1)
    from .buy import card_tasks
    from .core import is_boss
    from .uzum import unsettled
    out = {"pack": to_pack(sklad), "unsettled": unsettled(sklad, user), "cards": [], "late": [], "no_eta": [], "check": None}
    if is_boss(user):
        out["cards"], out["late"] = card_tasks(sklad), [x for x in late(sklad) if not x["decided"]]
        out["no_eta"] = [{"id": d["id"], "title": sklad.title(sklad.doc(d["id"]))} for d in sklad.db.q(
            "SELECT id FROM docs WHERE type='supply' AND status IN ('planned','transit') AND auto_take=1 AND eta=''")]
        if sklad.db.setting("refill_checked") != today():
            n = table(sklad)["counts"]
            out["check"] = n if sum(n.values()) else None
    out["count"] = sum(len(out[k]) for k in ("pack", "unsettled", "cards", "late", "no_eta")) + bool(out["check"])
    return out


def tick(sklad: Sklad) -> None:
    """Every few minutes, without Uzum."""
    recount(sklad)
    make_batches(sklad)
    packed_news(sklad)
    from .buy import remind_cards
    remind_cards(sklad)
