"""Trips to Uzum: the program gathers invoices of all shops into full trips, a person presses one button.

What goes: goods on our shelf and goods on the way (from the arrival day + a reserve). How much: not to run out on Uzum
and not to go over the daily limit of paid storage. When: on the owner's trip days, a trip not smaller than the minimum.
Nothing is created in Uzum until «Создать всё» is pressed; approved invoices wait here if Uzum has no dates yet."""
from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timedelta

from . import plan
from .buy import a_day, coming_goods
from .cabinet import Unsure
from .core import TZ, Sklad, SkladError, as_id, as_int, clean, day, is_boss, need, need_boss, now, sku_code, today
from .uzum import inv_title, invoice_list, invoice_state

log = logging.getLogger("trips")
DEFAULTS = {"days": [], "min_boxes": 0, "price": 300_000, "reserve_days": 2, "limit_day": 4000, "limits": {},
            "burn_days": 3, "first_qty": 10, "stock": ""}
HORIZON = 45  # days ahead the program looks
LATE_DAYS = 3  # a date this much later than the planned one is still taken
PAUSE = 1800
TRIES = 10


def settings(sklad: Sklad) -> dict:
    try:
        saved = json.loads(sklad.db.setting("trips") or "{}")
    except ValueError:
        saved = {}
    return {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS}}


def save_settings(sklad: Sklad, user: dict, data: dict) -> dict:
    need(user, 3)
    names = {"min_boxes": ("Минимум коробок", 10_000), "price": ("Цена рейса", 100_000_000), "reserve_days": ("Запас дней", 30),
             "limit_day": ("Лимит хранения", 10_000_000), "burn_days": ("Дней до напоминания", 14), "first_qty": ("Первая партия", 10_000)}
    old = settings(sklad)
    out = {"days": sorted({as_int(d, "День") for d in data.get("days", old["days"])}), "stock": clean(data.get("stock", old["stock"]), 120)}
    if any(d > 6 for d in out["days"]):
        raise SkladError("День недели: от 0 до 6")
    for key, (what, most) in names.items():
        out[key] = as_int(data.get(key, old[key]) or 0, what)
        if out[key] > most:
            raise SkladError(f"{what}: не больше {most}")
    limits = data.get("limits", old["limits"])
    out["limits"] = {clean(k, 120): as_int(v, "Лимит хранения") for k, v in (limits if isinstance(limits, dict) else {}).items()
                     if clean(k, 120) and v not in (None, "")}
    sklad.db.set_setting("trips", json.dumps(out, ensure_ascii=False))
    sklad.event(user["id"], None, "Изменены настройки рейсов")
    return out


def set_per_box(sklad: Sklad, user: dict, ids: list, qty) -> int:
    need_boss(user)
    qty = as_int(qty or 0, "Штук в коробке")
    with sklad.db.tx():
        for pid in ids:
            sklad.db.run("UPDATE products SET per_box=? WHERE id=?", qty, sklad.product(pid)["id"])
    return qty


def shift(date: str, days: int) -> str:
    return (datetime.strptime(date, "%Y-%m-%d") + timedelta(days=days)).strftime("%Y-%m-%d")


def apart(first: str, second: str) -> int:
    return (datetime.strptime(second, "%Y-%m-%d") - datetime.strptime(first, "%Y-%m-%d")).days


def trip_day(date: str, weekdays: list) -> str:
    """The first trip day not earlier than this date."""
    for n in range(7):
        found = shift(date, n)
        if not weekdays or datetime.strptime(found, "%Y-%m-%d").weekday() in weekdays:
            return found
    return date


def lots(sklad: Sklad, reserve_days: int) -> dict[int, list]:
    """product -> [[day it may leave, pieces]], without what already belongs to an invoice."""
    out = {pid: [[today(), n]] for pid, n in plan.on_shelf(sklad).items() if n > 0}
    for pid, rows in coming_goods(sklad, reserve_days).items():
        out.setdefault(pid, []).extend([d, n] for d, n in rows)
    for pid, taken in plan.promised(sklad).items():
        for lot in out.get(pid, []):
            used = min(lot[1], taken)
            lot[1] -= used
            taken -= used
    return out


def _new_goods(sklad: Sklad, first: int) -> list[dict]:
    """Goods ordered from China that Uzum has never had: no sales to count from, so a small first lot."""
    if not first:
        return []
    known = plan.expected(sklad)
    rows = []
    for r in sklad.db.q("SELECT DISTINCT u.* FROM uzum_skus u JOIN doc_lines l ON l.product_id=u.product_id "
                        "JOIN docs d ON d.id=l.doc_id JOIN products p ON p.id=u.product_id WHERE d.type='supply' AND d.card<>'' "
                        "AND d.status IN ('planned','transit','received') AND p.archived=0 AND COALESCE(u.sold30,0)=0 "
                        "AND COALESCE(u.sold_all,0)=0 AND COALESCE(u.fbo,0)=0 ORDER BY u.sku_id"):
        if not known.get(r["sku_id"]):
            rows.append({"sku_id": r["sku_id"], "product_id": r["product_id"], "account": r["account"], "shop_id": r["shop_id"],
                         "shop": r["shop"] or "", "name": sku_code(r) or r["title"], "fbo": 0, "coming": 0, "daily": 0, "left": None,
                         "want": first, "room": first, "card": f"u{r['shop_id']}-{r['uz_product']}", "urgent": False,
                         "surge": False, "new": True})
    return rows


def _storage(sklad: Sklad, s: dict) -> dict[str, dict]:
    """card -> how much it pays for storage a day and how many more pieces fit under the limit (None: no limit known).
    An estimate: Uzum does not say what a bigger stock will cost, so today's price of one piece is used."""
    out: dict[str, dict] = {}
    for r in sklad.db.q("SELECT shop_id, uz_product, category, SUM(COALESCE(paid_amount,0)) paid, SUM(COALESCE(fbo,0)) fbo "
                        "FROM uzum_skus GROUP BY shop_id, uz_product"):
        limit = s["limits"].get(r["category"] or "", s["limit_day"])
        room = None
        if limit and r["paid"] > 0 and r["fbo"] > 0:
            room = max(int((limit - r["paid"]) / (r["paid"] / r["fbo"])), 0)
        out[f"u{r['shop_id']}-{r['uz_product']}"] = {"paid": r["paid"], "limit": limit, "room": room}
    return out


def _fit(want: int, box: int, most: int) -> int:
    """Full boxes if they fit; a part of a box only when there is not enough for a full one."""
    want = min(want, most)
    if want <= 0 or box <= 1:
        return max(want, 0)
    up = math.ceil(want / box) * box
    return up if up <= most else (most // box) * box or want


def _boxes(items: list[dict], box: dict) -> tuple[int, int]:
    """(boxes, SKUs without «pieces in a box»)"""
    known = [i for i in items if box.get(i["product_id"])]
    return sum(math.ceil(i["qty"] / box[i["product_id"]]) for i in known), len(items) - len(known)


def propose(sklad: Sklad, user: dict | None = None) -> dict:
    """The trips worth making, and the goods that wait with the reason."""
    if user is not None:
        need_boss(user)
    db, s = sklad.db, settings(sklad)
    lead = plan.settings(sklad)["lead_days"]
    box = {r["id"]: r["per_box"] for r in db.q("SELECT id, per_box FROM products WHERE per_box>0")}
    have, storage = lots(sklad, s["reserve_days"]), _storage(sklad, s)
    trips: dict[str, dict] = {}
    held = []
    for x in plan.needs(sklad) + _new_goods(sklad, s["first_qty"]):
        x.pop("price", None)
        x["per_box"] = box.get(x["product_id"], 0)
        card, need_qty = storage.get(x["card"], {}), x["want"]
        most = x["room"] if card.get("room") is None else min(x["room"], card["room"])
        if most <= 0:
            held.append({**x, "qty": need_qty, "why": f"Платное хранение уже {card['paid']} сум в день при лимите {card['limit']}"})
            continue
        taken = 0
        for lot in have.get(x["product_id"], []):
            when = trip_day(max(lot[0], shift(today(), 1)), s["days"])
            qty = _fit(need_qty - taken, x["per_box"], min(lot[1], most - taken))
            if qty <= 0 or apart(today(), when) > HORIZON:
                continue
            lot[1] -= qty
            taken += qty
            trips.setdefault(when, {})[x["sku_id"]] = {**x, "qty": qty, "from_transit": lot[0] > today()}
        if card.get("room") is not None:
            card["room"] -= taken
        if not taken:
            held.append({**x, "qty": need_qty, "why": "Нет на вашем складе и нет в пути"})

    when = min(trips, default="")
    while s["min_boxes"] and when:  # a small trip waits for the next one if the goods last until it
        items = list(trips[when].values())
        boxes, unknown = _boxes(items, box)
        later = trip_day(shift(when, 1), s["days"])
        if boxes < s["min_boxes"] and not unknown and apart(today(), later) <= HORIZON:
            for i in items:
                if i["left"] is None or i["left"] >= apart(today(), later) + lead:
                    bigger = trips.setdefault(later, {}).setdefault(i["sku_id"], {**i, "qty": 0})
                    bigger["qty"] += trips[when].pop(i["sku_id"])["qty"]
        when = min((d for d in trips if d > when), default="")

    out = [_trip(sklad, s, date, list(items.values()), box, lead) for date, items in sorted(trips.items()) if items]
    return {"settings": s, "trips": out, "held": held[:200], "queue": queue(sklad)}


def _trip(sklad: Sklad, s: dict, date: str, items: list[dict], box: dict, lead: int) -> dict:
    boxes, unknown = _boxes(items, box)
    total = sum(i["qty"] for i in items)
    shops: dict = {}
    for i in items:
        shop = shops.setdefault(i["shop_id"], {"shop_id": i["shop_id"], "shop": i["shop"], "account": i["account"], "items": [], "total": 0})
        shop["items"].append(i)
        shop["total"] += i["qty"]
    out = {"day": date, "shops": list(shops.values()), "boxes": boxes, "no_box": unknown, "total": total, "price": s["price"],
           "per_piece": round(s["price"] / total) if total else 0, "good": True, "note": "",
           "urgent": any(i["urgent"] for i in items)}
    if s["min_boxes"] and not unknown and boxes < s["min_boxes"]:
        lost = _lost(sklad, items, date, trip_day(shift(date, 1), s["days"]), lead)
        out["note"] = f"Мало коробок: {boxes} из {s['min_boxes']}, а товар скоро кончится. "
        if lost is None:
            out["good"] = False
            out["note"] += "Впишите себестоимость и цену: программа посчитает, окупится ли отдельный рейс"
        else:
            out["good"] = lost > s["price"]
            out["note"] += f"Без него потеряете около {lost} сум прибыли, рейс стоит {s['price']} сум"
    return out


def _lost(sklad: Sklad, items: list[dict], date: str, later: str, lead: int) -> int | None:
    """Profit missed if these goods leave with the next trip instead; None if the profit of a piece is not known."""
    lost = 0.0
    for i in items:
        r = sklad.db.one("SELECT u.card_price, u.card_comm, p.cost FROM uzum_skus u JOIN products p ON p.id=u.product_id "
                         "WHERE u.sku_id=?", i["sku_id"])
        if not r or not r["card_price"] or not r["cost"]:
            return None
        arrives, next_one = apart(today(), date) + lead, apart(today(), later) + lead
        empty = max(next_one - max(i["left"] or 0, arrives), 0)
        lost += max(r["card_price"] * (1 - (r["card_comm"] or 0) / 100) - r["cost"], 0) * i["daily"] * empty
    return round(lost)


# ---------------------------------------------------------------- «Создать всё»: approved invoices, made one by one
def approve(sklad: Sklad, user: dict, data: dict) -> dict:
    """A person agreed to these trips. Checked again: nothing is promised twice and nothing goes below zero."""
    need_boss(user)
    token = clean(data.get("token"), 60)
    if not token:
        raise SkladError("Обновите страницу и нажмите ещё раз")
    db, rows = sklad.db, []
    with db.tx():
        if db.one("SELECT 1 FROM auto_invoices WHERE token=?", token):
            raise SkladError("Эта кнопка уже сработала. Накладные в очереди")
        have = lots(sklad, settings(sklad)["reserve_days"])
        skus = {r["sku_id"]: r for r in db.q("SELECT * FROM uzum_skus")}
        for trip in sorted(data.get("trips") or [], key=lambda t: str(t.get("day"))):
            date = a_day(trip.get("day"), "Дата рейса")
            if date <= today():
                raise SkladError("Дата рейса уже прошла. Обновите страницу")
            for shop in trip.get("shops") or []:
                shop_id, items = as_int(shop.get("shop_id"), "Магазин", 1), []
                for i in shop.get("items") or []:
                    sku, qty = skus.get(as_int(i.get("sku_id"), "SKU", 1)), as_int(i.get("qty") or 0, "Количество")
                    if not qty:
                        continue
                    if not sku or sku["shop_id"] != shop_id:
                        raise SkladError("Товар не из этого магазина. Обновите страницу")
                    left = qty
                    for lot in have.get(sku["product_id"], []):
                        if lot[0] <= date and left:
                            used = min(lot[1], left)
                            lot[1] -= used
                            left -= used
                    if left:
                        raise SkladError(f"«{sku_code(sku) or sku['title']}»: к {date} не хватает {left} шт. Уменьшите количество")
                    items.append({"sku_id": sku["sku_id"], "qty": qty})
                if items:
                    rows.append((date, shop_id, json.dumps(items)))
        if not rows:
            raise SkladError("Нечего создавать: количество везде 0")
        for date, shop_id, items in rows:
            db.run("INSERT INTO auto_invoices(day,shop_id,items,created_at,created_by,token) VALUES(?,?,?,?,?,?)",
                   date, shop_id, items, now(), user["id"], token)
        sklad.event(user["id"], None, f"Подтверждены накладные рейсов: {len(rows)}")
    return {"count": len(rows)}


def queue(sklad: Sklad) -> list[dict]:
    """Approved invoices that are not in Uzum yet."""
    names = {r["shop_id"]: r["shop"] for r in sklad.db.q("SELECT DISTINCT shop_id, shop FROM uzum_skus")}
    skus = {r["sku_id"]: sku_code(r) or r["title"] for r in sklad.db.q("SELECT sku_id, title, sku_title, uz_sku FROM uzum_skus")}
    out = []
    for r in sklad.db.q("SELECT * FROM auto_invoices WHERE status NOT IN ('done','canceled') ORDER BY day, id"):
        items = json.loads(r["items"])
        out.append({"id": r["id"], "day": r["day"], "shop": names.get(r["shop_id"], ""), "status": r["status"], "note": r["note"],
                    "total": sum(i["qty"] for i in items), "items": [{"name": skus.get(i["sku_id"], ""), "qty": i["qty"]} for i in items]})
    return out


def queue_act(sklad: Sklad, user: dict, row_id, again: bool) -> dict:
    """Take an approved invoice out of the queue, or try the stopped one again."""
    need_boss(user)
    r = sklad.db.one("SELECT * FROM auto_invoices WHERE id=?", as_int(row_id, "Накладная", 1))
    if not r or r["status"] in ("done", "canceled", "making"):
        raise SkladError("Эта накладная уже создаётся, создана или убрана. Обновите страницу")
    if again and r["day"] <= today():
        raise SkladError("Дата рейса прошла: уберите эту строку, программа предложит новый рейс")
    sklad.db.run("UPDATE auto_invoices SET status=?, tries=0, next_at=0, note='' WHERE id=?", "wait" if again else "canceled", r["id"])
    sklad.event(user["id"], None, f"Накладная из очереди №{r['id']}: " + ("ещё одна попытка" if again else "убрана"))
    return {"ok": True}


async def work(sklad: Sklad, cabinet, most: int = 20) -> int:
    """Make the approved invoices whose turn has come. Returns how many were made."""
    db = sklad.db
    # the program was restarted in the middle of a request: Uzum may have it, so it is never repeated by itself
    for r in db.q("SELECT id FROM auto_invoices WHERE status='making' AND next_at<?", now() - 600):
        _stop(sklad, r["id"], "check", "Программа перезапустилась во время создания. Проверьте кабинет Uzum: накладная могла создаться")
    made = 0
    for r in db.q("SELECT * FROM auto_invoices WHERE status='wait' AND next_at<=? ORDER BY day, id LIMIT ?", now(), most):
        if r["day"] <= today():
            _stop(sklad, r["id"], "late", "Дата рейса прошла, а накладная не создана")
            continue
        # taken by one worker only: the button and the background job may meet here
        if not db.one("UPDATE auto_invoices SET status='making', next_at=? WHERE id=? AND status='wait' RETURNING id", now(), r["id"]):
            continue
        try:
            made += await _make(sklad, cabinet, r)
        except Unsure as e:
            _stop(sklad, r["id"], "check", str(e))
        except SkladError as e:
            if r["tries"] + 1 >= TRIES:
                _stop(sklad, r["id"], "error", str(e))
            else:
                db.run("UPDATE auto_invoices SET status='wait', tries=tries+1, next_at=?, note=? WHERE id=?", now() + PAUSE, str(e)[:300], r["id"])
        except Exception:
            log.exception("approved invoice %s failed", r["id"])
            _stop(sklad, r["id"], "check", "Непонятная ошибка. Проверьте кабинет Uzum: накладная могла создаться")
    return made


def _stop(sklad: Sklad, row_id: int, status: str, note: str):
    r = sklad.db.one("SELECT * FROM auto_invoices WHERE id=?", row_id)
    sklad.db.run("UPDATE auto_invoices SET status=?, note=? WHERE id=?", status, note[:300], row_id)
    shop = (sklad.db.one("SELECT shop FROM uzum_skus WHERE shop_id=? LIMIT 1", r["shop_id"]) or {}).get("shop", "")
    sklad.notify(f"⚠️ Накладная рейса {r['day']} не создана\nМагазин: {shop}\n{note}\nСайт: Накладные → Рейсы → Очередь", "invoice")


async def _make(sklad: Sklad, cabinet, r: dict) -> int:
    db, s = sklad.db, settings(sklad)
    user = sklad.user(r["created_by"])
    if not user or not user["active"] or not is_boss(user):
        raise SkladError("Кто подтвердил эту накладную, больше не работает. Подтвердите её заново")
    wanted = {i["sku_id"]: i["qty"] for i in json.loads(r["items"])}
    found = await _prices(sklad, cabinet, user, r["shop_id"], wanted)
    groups: dict = {}
    for sku_id, (group, price) in found.items():
        groups.setdefault(group, []).append({"id": sku_id, "qty": wanted[sku_id], "price": price})
    first, *others = groups.values()
    if others:  # Uzum does not mix large goods with the others: they become an invoice of their own
        with db.tx():
            for items in others:
                db.run("INSERT INTO auto_invoices(day,shop_id,items,created_at,created_by,token) VALUES(?,?,?,?,?,?)", r["day"], r["shop_id"],
                       json.dumps([{"sku_id": i["id"], "qty": i["qty"]} for i in items]), now(), r["created_by"], r["token"])
            db.run("UPDATE auto_invoices SET items=? WHERE id=?", json.dumps([{"sku_id": i["id"], "qty": i["qty"]} for i in first]), r["id"])
    stock = _pick_stock(sklad, s, r["day"], await cabinet.stocks(user, r["shop_id"], first))
    slots = [(datetime.fromtimestamp(x["from"] / 1000, TZ).strftime("%Y-%m-%d"), x["from"])
             for x in await cabinet.slots(user, r["shop_id"], first, stock["id"])]
    fit = [x for x in sorted(slots) if r["day"] <= x[0] <= shift(r["day"], LATE_DAYS)]
    if not fit:  # not a mistake: Uzum opens dates little by little
        last = max((x[0] for x in slots), default="")
        note = f"Uzum ещё не открыл дату {r['day']}" + (f" (сейчас открыто до {last})" if last else "") + ". Программа ждёт и создаст сама"
        db.run("UPDATE auto_invoices SET status='wait', next_at=?, note=? WHERE id=?", now() + PAUSE, note, r["id"])
        return 0
    made = await cabinet.create(user, {"shop_id": r["shop_id"], "items": first, "stock_id": stock["id"], "time_from": fit[0][1],
                                       "token": f"auto-{r['id']}", "write_off": False, "auto": True})
    db.run("UPDATE auto_invoices SET status='done', number=?, note='' WHERE id=?", made["number"], r["id"])
    return 1


async def _prices(sklad: Sklad, cabinet, user: dict, shop_id: int, wanted: dict) -> dict:
    """sku -> (size group, purchase price), as the «new supply» screen of the cabinet gives them."""
    found: dict = {}
    for group in await cabinet.groups(user, shop_id):
        for page in range(40):
            answer = await cabinet.skus(user, shop_id, group["value"], "", page)
            for row in answer["rows"]:
                if row["id"] in wanted and row["id"] not in found:
                    cost = sklad.db.one("SELECT p.cost FROM uzum_skus u JOIN products p ON p.id=u.product_id WHERE u.sku_id=?", row["id"])
                    found[row["id"]] = (group["value"], row["price"] or (cost or {}).get("cost") or 0)
            if len(found) == len(wanted) or not answer["more"]:
                break
    names = {r["sku_id"]: sku_code(r) or r["title"] for r in sklad.db.q("SELECT sku_id, title, sku_title, uz_sku FROM uzum_skus")}
    missing = [names.get(x, str(x)) for x in wanted if x not in found]
    if missing:
        raise SkladError(f"Uzum не даёт добавить в поставку: {', '.join(missing[:5])}")
    free = [names.get(x, str(x)) for x, (_, price) in found.items() if not price]
    if free:
        raise SkladError(f"Нет закупочной цены: {', '.join(free[:5])}. Впишите её в «Себестоимости»")
    return found


def _pick_stock(sklad: Sklad, s: dict, date: str, stocks: list[dict]) -> dict:
    """One Uzum warehouse for the whole trip: the chosen one, else the one of this day, else the one used last."""
    if not stocks:
        raise SkladError("Ни один склад Uzum сейчас не принимает эти товары")
    used = sklad.db.q("SELECT slot, stock FROM uzum_invoices WHERE stock<>'' AND canceled=0 ORDER BY id DESC LIMIT 300")
    names = [s["stock"]] + [u["stock"] for u in used if u["slot"] and day(u["slot"]) == date] + [u["stock"] for u in used]
    for name in names:
        for stock in stocks:
            if name and name.lower() in stock["title"].lower():
                return stock
    return stocks[0]


# ---------------------------------------------------------------- trips that already have invoices
def _stage(sklad: Sklad, inv: dict, shelf: dict) -> str:
    """transit: the rest is on its way from China · none: neither here nor on its way · here: on our shelf · road: left for Uzum"""
    if inv["doc_id"]:
        return "road"
    asked: dict = {}
    for i in inv["items"]:
        asked[i["product_id"]] = asked.get(i["product_id"], 0) + i["qty"]
    if asked and all(pid and shelf.get(pid, 0) >= qty for pid, qty in asked.items()):
        return "here"
    coming = {r["product_id"]: r["n"] for r in sklad.db.q(
        "SELECT l.product_id, SUM(l.qty) AS n FROM doc_lines l JOIN docs d ON d.id=l.doc_id "
        "WHERE d.type='supply' AND d.status IN ('planned','transit') GROUP BY l.product_id")}
    return "transit" if asked and all(pid and shelf.get(pid, 0) + coming.get(pid, 0) >= qty for pid, qty in asked.items()) else "none"


def ready(sklad: Sklad, user: dict) -> list[dict]:
    """Invoices with a date ahead, gathered by day and Uzum warehouse: one car takes them."""
    need(user, 1)
    s, shelf = settings(sklad), plan.on_shelf(sklad)
    out: dict = {}
    for inv in invoice_list(sklad, user):
        if inv["state"] not in ("waiting", "accepting") or not inv["slot"]:
            continue
        date = day(inv["slot"])
        t = out.setdefault((date, inv["stock"]), {"day": date, "stock": inv["stock"], "invoices": [], "boxes": 0, "no_box": 0, "total": 0})
        for i in inv["items"]:
            if i["per_box"]:
                t["boxes"] += math.ceil(i["qty"] / i["per_box"])
            else:
                t["no_box"] += 1
        t["total"] += inv["total"]
        t["invoices"].append({k: inv[k] for k in ("id", "number", "shop", "account", "total", "slot", "state", "made_by", "auto")}
                             | {"stage": _stage(sklad, inv, shelf)})
    trips = sorted(out.values(), key=lambda t: (t["day"], t["stock"]))
    for t in trips:
        price = s["price"] if user["role"] in ("owner", "manager") else 0  # what the car costs is not for workers
        t["price"], t["per_piece"] = price, round(price / t["total"]) if t["total"] else 0
        t["gone"] = all(i["stage"] == "road" for i in t["invoices"])
    return trips


def depart(sklad: Sklad, cabinet, user: dict, ids: list, warehouse_id) -> dict:
    """«Машина уехала»: the goods of these invoices leave our shelf, all of them or none."""
    need(user, 1)
    ids = list(dict.fromkeys(as_id(i, "Накладная") for i in ids or []))
    if not ids:
        raise SkladError("Отметьте накладные, которые уехали")
    total, lines = 0, []
    with sklad.db.tx():
        for inv_id in ids:
            inv = sklad.db.one("SELECT * FROM uzum_invoices WHERE id=?", inv_id)
            if not inv:
                raise SkladError("Накладная не найдена. Обновите страницу")
            try:
                cabinet.write_off(user, inv_id, warehouse_id)
            except SkladError as e:
                raise SkladError(f"Накладная №{inv['number']} ({inv['shop']}): {e}") from None
            total += inv["total"]
            lines.append(f"• {inv_title(inv)}: {inv['total']} шт")
        sklad.notify(f"🚚 Машина уехала на Uzum\nНакладных: {len(ids)}, всего {total} шт\n" + "\n".join(lines[:30]) +
                     f"\nОтметил: {user['name']}", "invoice")
    return {"count": len(ids), "total": total}


# ---------------------------------------------------------------- reminders
def burning(sklad: Sklad) -> int:
    """The date of an invoice is near and its goods are not here: wait or cancel? Asked once a day, in its own topic."""
    db, s, shelf = sklad.db, settings(sklad), plan.on_shelf(sklad)
    skus = {r["sku_id"]: r["product_id"] for r in db.q("SELECT sku_id, product_id FROM uzum_skus")}
    coming = set(coming_goods(sklad, 0))
    asked = 0
    for r in db.q("SELECT * FROM uzum_invoices WHERE done=0 AND canceled=0 AND doc_id IS NULL AND slot>? AND slot<=? AND burn_day<>?",
                  now(), now() + s["burn_days"] * 86400, today()):
        items = [{**i, "product_id": skus.get(i["sku_id"])} for i in json.loads(r["items"] or "[]")]
        # an invoice made elsewhere is asked about only if its goods really are on the way to us
        if invoice_state(r) != "waiting" or not (r["made_by"] or any(i["product_id"] in coming for i in items)):
            continue
        if _stage(sklad, {"doc_id": None, "items": items}, shelf) == "here":
            continue
        hours = (r["slot"] - now()) // 3600
        lines = [f"• {i['title'] or i['sku_id']}: нужно {i['qty']}, на складе {max(shelf.get(i['product_id'], 0), 0)}" for i in items[:10]]
        sklad.notify(f"🔥 {inv_title(r)}\nДо приёмки {hours // 24} дн {hours % 24} ч, а товар ещё не приехал\n" + "\n".join(lines) +
                     ("\n⚠️ Осталось меньше 48 часов: Uzum возьмёт штраф за отмену" if hours < 48 else "") +
                     "\nРешает владелец или менеджер.", "burn", mention=True,
                     buttons=[[{"text": "⏳ Ждём", "data": f"bn:w:{r['id']}"}, {"text": "✕ Отменить", "data": f"bn:c:{r['id']}"}]])
        db.run("UPDATE uzum_invoices SET burn='asked', burn_day=? WHERE id=?", today(), r["id"])
        asked += 1
    return asked


def burn_wait(sklad: Sklad, user: dict, inv_id) -> str:
    need_boss(user)
    r = sklad.db.one("SELECT * FROM uzum_invoices WHERE id=?", as_id(inv_id, "Накладная"))
    if not r or r["canceled"] or invoice_state(r) != "waiting":
        raise SkladError("Эта накладная уже отменена или принята")
    sklad.db.run("UPDATE uzum_invoices SET burn='wait' WHERE id=?", r["id"])
    sklad.event(user["id"], None, f"Накладная №{r['number']}: решили ждать товар")
    return f"⏳ Ждём товар. Решил: {user['name']}"


def summary(sklad: Sklad) -> bool:
    """Every morning: which invoices go on which day. Pinned, the staff is tagged."""
    if sklad.db.setting("trips_day") == today():
        return False
    sklad.db.set_setting("trips_day", today())
    robot = {"id": 0, "role": "worker", "active": 1}
    trips = [t for t in ready(sklad, robot) if not t["gone"] and t["day"] <= shift(today(), 7)]
    if not trips:
        return False
    names = {today(): "сегодня", shift(today(), 1): "завтра"}
    lines = ["📌 Накладные на Uzum, не забудьте"]
    for t in trips:
        when = ".".join(reversed(t["day"].split("-")))
        waiting = [i for i in t["invoices"] if i["stage"] != "road"]
        lines.append(f"\n📅 {when}" + (f" ({names[t['day']]})" if t["day"] in names else "") +
                     f": накладных {len(waiting)}, всего {sum(i['total'] for i in waiting)} шт" + (f" · {t['stock']}" if t["stock"] else ""))
        lines += [f"• {i['shop']} · №{i['number']} · {i['total']} шт" + {"transit": " · ⚠️ товар ещё не приехал", "none": " · ⚠️ товара нет на складе"}.get(i["stage"], "")
                  for i in waiting[:15]]
    sklad.notify("\n".join(lines), "invoice", pin=True, mention=True)
    return True

