"""Auto-plan of supplies to Uzum: what to take to which shop, and how much.

Three rules: the goods must not run out on Uzum, must not lie so long that Uzum starts charging for storage,
and a trip is worth it only with a full enough load. A sudden jump in sales makes an urgent invoice for a few days.
Nothing is created by itself: the plan is a suggestion, the invoice is made only by a person's button."""
from __future__ import annotations

import json
import math

from .core import Sklad, SkladError, as_int, need, now, sku_code, today
from .uzum import date_passed

DEFAULTS = {"cover_days": 20, "max_days": 45, "lead_days": 3, "min_truck": 0, "round_to": 1, "urgent_days": 5}
LIMITS = {"cover_days": (1, 120), "max_days": (5, 365), "lead_days": (0, 30), "min_truck": (0, 100000),
          "round_to": (1, 1000), "urgent_days": (1, 30)}


def settings(sklad: Sklad) -> dict:
    try:
        saved = json.loads(sklad.db.setting("autoplan") or "{}")
    except ValueError:
        saved = {}
    return {k: int(saved.get(k, v)) for k, v in DEFAULTS.items()}


def save_settings(sklad: Sklad, user: dict, data: dict) -> dict:
    need(user, 3)
    out = {}
    for key, (low, high) in LIMITS.items():
        value = as_int(data.get(key, DEFAULTS[key]), key)
        if not low <= value <= high:
            raise SkladError(f"Число вне пределов: от {low} до {high}")
        out[key] = value
    if out["max_days"] <= out["cover_days"]:
        raise SkladError("«Не больше дней» должно быть больше, чем «Запас на дней»")
    sklad.db.set_setting("autoplan", json.dumps(out))
    sklad.event(user["id"], None, "Изменены настройки автоплана накладных")
    return out


def _rounded(qty: int, step: int, most: int) -> int:
    if step <= 1 or qty <= 0:
        return max(min(qty, most), 0)
    up = math.ceil(qty / step) * step
    return up if up <= most else (most // step) * step


def expected(sklad: Sklad) -> dict[int, int]:
    """sku -> pieces already in invoices Uzum has not accepted yet, or approved and waiting for a date."""
    out: dict[int, int] = {}
    for r in sklad.db.q("SELECT * FROM uzum_invoices WHERE done=0 AND canceled=0"):
        if date_passed(r):
            continue  # its day went by and nothing came: it will not refill the stock
        for i in json.loads(r["items"] or "[]"):
            out[i["sku_id"]] = out.get(i["sku_id"], 0) + max(i["qty"] - i["accepted"], 0)
    for r in sklad.db.q("SELECT items FROM auto_invoices WHERE status IN ('wait','making')"):
        for i in json.loads(r["items"]):
            out[i["sku_id"]] = out.get(i["sku_id"], 0) + i["qty"]
    return out


def promised(sklad: Sklad) -> dict[int, int]:
    """product -> pieces that lie here (or are on the way) but already belong to an invoice of the program."""
    skus = {r["sku_id"]: r["product_id"] for r in sklad.db.q("SELECT sku_id, product_id FROM uzum_skus")}
    out: dict[int, int] = {}
    rows = [r for r in sklad.db.q("SELECT * FROM uzum_invoices WHERE done=0 AND canceled=0 AND doc_id IS NULL AND made_by<>''")
            if not date_passed(r)]
    rows += sklad.db.q("SELECT items FROM auto_invoices WHERE status IN ('wait','making')")
    for r in rows:
        for i in json.loads(r["items"] or "[]"):
            pid = skus.get(i["sku_id"])
            out[pid] = out.get(pid, 0) + i["qty"]
    return out


def on_shelf(sklad: Sklad) -> dict[int, int]:
    """product -> good pieces here that no planned shipment holds."""
    ours = {r["product_id"]: r["n"] for r in sklad.db.q(
        "SELECT product_id, COALESCE(SUM(qty),0) n FROM moves WHERE bucket='good' GROUP BY product_id")}
    held = {r["product_id"]: r["n"] for r in sklad.db.q(
        "SELECT l.product_id, SUM(l.qty) n FROM doc_lines l JOIN docs d ON d.id=l.doc_id "
        "WHERE d.type IN ('ship','transfer') AND d.status='planned' GROUP BY l.product_id")}
    return {pid: max(n - held.get(pid, 0), 0) for pid, n in ours.items()}


def needs(sklad: Sklad, owner: bool = False) -> list[dict]:
    """What every selling SKU lacks on Uzum, the one that runs out first at the top."""
    db, s, coming = sklad.db, settings(sklad), expected(sklad)
    rows = []
    for r in db.q("SELECT u.*, p.name pname, p.cost FROM uzum_skus u JOIN products p ON p.id=u.product_id "
                  "WHERE p.archived=0 AND COALESCE(u.sold30,0)>0"):
        daily = (r["sold30"] or 0) / 30
        before = max((r["sold60"] or 0) - (r["sold30"] or 0), 0) / 30
        surge = (r["sold30"] or 0) >= 10 and before > 0 and daily >= before * 1.5
        there = (r["fbo"] or 0) + coming.get(r["sku_id"], 0)
        left = there / daily
        room = int(daily * s["max_days"]) - there  # more than this would lie into paid storage
        want = math.ceil(daily * (s["lead_days"] + s["cover_days"])) - there
        urgent = left < s["lead_days"] + s["urgent_days"] or surge
        if surge and want <= 0:  # sales jumped: a short invoice for a few days at the new speed
            want = math.ceil(daily * (s["lead_days"] + s["urgent_days"])) - there
        if want <= 0 or room <= 0:
            continue
        rows.append({"sku_id": r["sku_id"], "product_id": r["product_id"], "account": r["account"], "shop_id": r["shop_id"],
                     "shop": r["shop"] or "", "name": sku_code(r) or r["title"] or r["pname"], "fbo": r["fbo"] or 0,
                     "coming": coming.get(r["sku_id"], 0), "daily": round(daily, 1), "left": round(left, 1),
                     "want": min(want, room), "room": room, "card": f"u{r['shop_id']}-{r['uz_product']}", "urgent": urgent,
                     "surge": surge, "price": (r["cost"] or 0) if owner else 0})
    return sorted(rows, key=lambda x: x["left"])  # the shop that runs out first gets our goods first


def build(sklad: Sklad, user: dict | None = None) -> dict:
    """The plan for every shop, the most urgent first. Our own stock is shared out between shops by urgency."""
    if user is not None:
        need(user, 2)
    s, rows = settings(sklad), needs(sklad, bool(user) and user.get("role") == "owner")  # cost price is the owner's
    taken = promised(sklad)
    free = {pid: max(n - taken.get(pid, 0), 0) for pid, n in on_shelf(sklad).items()}
    shops: dict = {}
    for x in rows:
        have = free.get(x["product_id"], 0)
        qty = _rounded(x["want"], s["round_to"], min(have, x["room"]))
        x["qty"], x["short"] = qty, max(x["want"] - qty, 0)
        free[x["product_id"]] = have - qty
        shop = shops.setdefault(x["shop_id"], {"shop_id": x["shop_id"], "account": x["account"], "shop": x["shop"],
                                              "items": [], "total": 0, "urgent": False})
        shop["items"].append(x)
        shop["total"] += qty
        shop["urgent"] = shop["urgent"] or (x["urgent"] and qty > 0)
    out = []
    for shop in shops.values():
        if not shop["total"]:
            shop["reason"] = "Нужно везти, но у вас на складе нет этих товаров"
            shop["due"] = False
        elif shop["total"] < s["min_truck"] and not shop["urgent"]:
            shop["reason"] = f"Пока мало для машины: {shop['total']} из {s['min_truck']} шт. Подождём, если товар не кончается"
            shop["due"] = False
        else:
            shop["reason"] = "Срочно: товар скоро кончится на Uzum или продажи резко выросли" if shop["urgent"] else "Пора везти"
            shop["due"] = True
        out.append(shop)
    out.sort(key=lambda x: (not x["urgent"], not x["due"], -x["total"]))
    return {"settings": s, "shops": out}


def daily_notice(sklad: Sklad) -> bool:
    """Once a day: tell the group what is worth taking to Uzum. Only a suggestion: nothing is created."""
    if sklad.db.setting("autoplan_day") == today():
        return False
    plan = [x for x in build(sklad)["shops"] if x["due"]]
    sklad.db.set_setting("autoplan_day", today())
    if not plan:
        return False
    lines = [f"🤖 Автоплан накладных · {today()}"]
    for shop in plan[:15]:
        lines.append(f"{'🔴' if shop['urgent'] else '🟢'} {shop['shop']}: {shop['total']} шт, SKU {len([i for i in shop['items'] if i['qty']])}")
        for i in [i for i in shop["items"] if i["qty"]][:5]:
            lines.append(f"   • {i['name']}: {i['qty']} шт (на Uzum {i['fbo']}, хватит на {i['left']} дн)")
    lines.append("Откройте сайт: Накладные → «Рейсы». Накладные создаются только вашей кнопкой «✅ Создать всё».")
    sklad.notify("\n".join(lines), "invoice")
    sklad.db.set_setting("autoplan_at", now())
    return True
