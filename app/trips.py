"""Approved invoices: they wait here until Uzum opens a date, are made one by one and never twice.
Also the reminders: goods that are late for their invoice, and the invoices of the next days."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta

from . import plan
from .buy import a_day, coming_goods
from .cabinet import Unsure
from .core import TZ, Sklad, SkladError, as_id, as_int, clean, day, is_boss, need, need_boss, now, sku_code, today
from .uzum import inv_title, invoice_state

log = logging.getLogger("trips")
# cover: days of sales to bring; soon / more: the bounds of the levels; car_min pieces and car_price of one car a day
DEFAULTS = {"reserve_days": 2, "limit_day": 4000, "limits": {}, "burn_days": 3, "stock": "",
            "cover": 30, "soon": 5, "more": 10, "car_min": 500, "car_price": 250_000, "free_days": 60}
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
    names = {"reserve_days": ("Дней на упаковку", 0, 30), "limit_day": ("Лимит хранения", 0, 10_000_000), "burn_days": ("Дней до напоминания", 0, 14),
             "cover": ("Запас на дней", 1, 180), "soon": ("«Скоро», дней", 1, 60), "more": ("«Можно пополнить», дней", 1, 120),
             "car_min": ("Минимум штук на машину", 0, 100_000), "car_price": ("Цена машины", 0, 100_000_000),
             "free_days": ("Дней бесплатного хранения", 1, 365)}
    old = settings(sklad)
    out = {"stock": clean(data.get("stock", old["stock"]), 120)}
    for key, (what, low, high) in names.items():
        out[key] = as_int(data.get(key, old[key]) or 0, what)
        if not low <= out[key] <= high:
            raise SkladError(f"{what}: от {low} до {high}")
    if out["more"] <= out["soon"]:
        raise SkladError("«Можно пополнить» должно быть больше, чем «Скоро»")
    limits = data.get("limits", old["limits"])
    out["limits"] = {clean(k, 120): as_int(v, "Лимит хранения") for k, v in (limits if isinstance(limits, dict) else {}).items()
                     if clean(k, 120) and v not in (None, "")}
    sklad.db.set_setting("trips", json.dumps(out, ensure_ascii=False))
    sklad.event(user["id"], None, "Изменены настройки автоматических накладных")
    return out


def set_per_box(sklad: Sklad, user: dict, ids: list, qty, full=None) -> int:
    need_boss(user)
    qty = as_int(qty or 0, "Штук в коробке")
    with sklad.db.tx():
        for pid in ids:
            sklad.db.run("UPDATE products SET per_box=? WHERE id=?", qty, sklad.product(pid)["id"])
            if full is not None:
                sklad.db.run("UPDATE products SET full_box=? WHERE id=?", int(bool(full)), pid)
    return qty


def shift(date: str, days: int) -> str:
    return (datetime.strptime(date, "%Y-%m-%d") + timedelta(days=days)).strftime("%Y-%m-%d")


def apart(first: str, second: str) -> int:
    return (datetime.strptime(second, "%Y-%m-%d") - datetime.strptime(first, "%Y-%m-%d")).days


def queue(sklad: Sklad) -> list[dict]:
    """Approved invoices that are not in Uzum yet."""
    names = {r["shop_id"]: r["shop"] for r in sklad.db.q("SELECT DISTINCT shop_id, shop FROM uzum_skus")}
    skus = {r["sku_id"]: sku_code(r) or r["title"] for r in sklad.db.q("SELECT sku_id, title, sku_title, uz_sku FROM uzum_skus")}
    out = []
    for r in sklad.db.q("SELECT * FROM auto_invoices WHERE status NOT IN ('done','canceled') ORDER BY day, id"):
        items = json.loads(r["items"])
        out.append({"id": r["id"], "day": r["day"], "shop": names.get(r["shop_id"], ""), "status": r["status"], "note": r["note"],
                    "batch_id": r["batch_id"], "total": sum(i["qty"] for i in items), "items": [{"name": skus.get(i["sku_id"], ""), "qty": i["qty"]} for i in items]})
    return out


def queue_act(sklad: Sklad, user: dict, row_id, again: bool) -> dict:
    """Take an approved invoice out of the queue, or try the stopped one again."""
    need_boss(user)
    r = sklad.db.one("SELECT * FROM auto_invoices WHERE id=?", as_int(row_id, "Накладная", 1))
    if not r or r["status"] in ("done", "canceled", "making"):
        raise SkladError("Эта накладная уже создаётся, создана или убрана. Обновите страницу")
    if again and r["day"] <= today():
        raise SkladError("Дата накладной прошла: уберите эту строку и возьмите накладную заново")
    sklad.db.run("UPDATE auto_invoices SET status=?, tries=0, next_at=0, note='' WHERE id=?", "wait" if again else "canceled", r["id"])
    sklad.event(user["id"], None, f"Накладная из очереди №{r['id']}: " + ("ещё одна попытка" if again else "убрана"))
    return {"ok": True}


async def work(sklad: Sklad, cabinet, most: int = 20) -> int:
    """Make the approved invoices whose turn has come. Returns how many were made."""
    db = sklad.db
    # the program was restarted in the middle of a request: Uzum may have it, so it is never repeated by itself
    for r in db.q("SELECT id FROM auto_invoices WHERE status='making' AND next_at<?", now() - 600):
        _stop(sklad, r["id"], "check", "Программа перезапустилась во время создания. Проверьте кабинет Uzum: накладная могла создаться")
    db.run("UPDATE auto_invoices SET status='canceled', note='Партия отменена или галочка снята' WHERE status IN ('wait','error','late') "
           "AND batch_id IN (SELECT id FROM docs WHERE status='canceled' OR auto_take=0)")
    made, prices = 0, {}
    for r in db.q("SELECT * FROM auto_invoices WHERE status='wait' AND next_at<=? ORDER BY day, id LIMIT ?", now(), most):
        if r["day"] <= today():
            _stop(sklad, r["id"], "late", "Дата прошла, а накладная не создана")
            continue
        # taken by one worker only: the button and the background job may meet here
        if not db.one("UPDATE auto_invoices SET status='making', next_at=? WHERE id=? AND status='wait' RETURNING id", now(), r["id"]):
            continue
        try:
            made += await _make(sklad, cabinet, r, prices)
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
    sklad.notify(f"⚠️ Автоматическая накладная на {r['day']} не создана\nМагазин: {shop}\n{note}\nСайт: Накладные → Автоматические → Очередь", "invoice")


async def _make(sklad: Sklad, cabinet, r: dict, prices: dict) -> int:
    db, s = sklad.db, settings(sklad)
    user = sklad.user(r["created_by"])
    if not user or not user["active"] or not is_boss(user):
        raise SkladError("Кто подтвердил эту накладную, больше не работает. Подтвердите её заново")
    wanted = {i["sku_id"]: i["qty"] for i in json.loads(r["items"])}
    if not all((r["shop_id"], x) in prices for x in wanted):  # ten boxes of one card ask Uzum once
        prices.update({(r["shop_id"], x): v for x, v in (await _prices(sklad, cabinet, user, r["shop_id"], wanted)).items()})
    found = {x: prices[r["shop_id"], x] for x in wanted}
    groups: dict = {}
    for sku_id, (group, price) in found.items():
        groups.setdefault(group, []).append({"id": sku_id, "qty": wanted[sku_id], "price": price})
    first, *others = groups.values()
    if others:  # Uzum does not mix large goods with the others: they become an invoice of their own
        with db.tx():
            for items in others:
                db.run("INSERT INTO auto_invoices(day,shop_id,items,created_at,created_by,token,batch_id) VALUES(?,?,?,?,?,?,?)", r["day"], r["shop_id"],
                       json.dumps([{"sku_id": i["id"], "qty": i["qty"]} for i in items]), now(), r["created_by"], r["token"], r["batch_id"])
            db.run("UPDATE auto_invoices SET items=? WHERE id=?", json.dumps([{"sku_id": i["id"], "qty": i["qty"]} for i in first]), r["id"])
    stock = _pick_stock(sklad, s, r["day"], await cabinet.stocks(user, r["shop_id"], first))
    slots = [(datetime.fromtimestamp(x["from"] / 1000, TZ).strftime("%Y-%m-%d"), x["from"])
             for x in await cabinet.slots(user, r["shop_id"], first, stock["id"])]
    fit = [x for x in sorted(slots) if x[0] >= r["day"]]  # no place on the day: the nearest next one
    if not fit:  # not a mistake: Uzum opens dates little by little
        last = max((x[0] for x in slots), default="")
        note = f"Uzum ещё не открыл дату {r['day']}" + (f" (сейчас открыто до {last})" if last else "") + ". Программа ждёт и создаст сама"
        db.run("UPDATE auto_invoices SET status='wait', next_at=?, note=? WHERE id=?", now() + PAUSE, note, r["id"])
        return 0
    made = await cabinet.create(user, {"shop_id": r["shop_id"], "items": first, "stock_id": stock["id"], "time_from": fit[0][1],
                                       "token": f"auto-{r['id']}", "write_off": False, "auto": True, "batch_id": r["batch_id"]})
    db.run("UPDATE auto_invoices SET status='done', number=?, note='' WHERE id=?", made["number"], r["id"])
    if fit[0][0] != r["day"]:
        sklad.notify(f"📅 Накладная №{made['number']}: на {_nice(r['day'])} у Uzum нет места, взята ближайшая дата {_nice(fit[0][0])}", "invoice")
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


def _nice(date: str) -> str:
    return ".".join(reversed(date.split("-")[1:]))


# ---------------------------------------------------------------- where the goods of an invoice are
def stages(sklad: Sklad) -> dict[int, dict]:
    """Every invoice Uzum has not begun to accept -> {"stage", "batch", "eta"}. The shelf is shared out by date, one piece once.
    here: on our shelf · transit: on its way from China · none: neither"""
    db, shelf = sklad.db, plan.on_shelf(sklad)
    skus = {r["sku_id"]: r["product_id"] for r in db.q("SELECT sku_id, product_id FROM uzum_skus")}
    coming = {r["product_id"]: r["n"] for r in db.q(
        "SELECT l.product_id, SUM(l.qty) AS n FROM doc_lines l JOIN docs d ON d.id=l.doc_id "
        "WHERE d.type='supply' AND d.status IN ('planned','transit') GROUP BY l.product_id")}
    batches = {r["id"]: r for r in db.q("SELECT id, status, eta, batch_no FROM docs WHERE id IN (SELECT batch_id FROM uzum_invoices)")}
    out = {}
    for r in db.q("SELECT * FROM uzum_invoices WHERE done=0 AND canceled=0 AND doc_id IS NULL ORDER BY slot, id"):
        if invoice_state(r) != "waiting" or not r["slot"]:
            continue
        asked: dict = {}
        for i in json.loads(r["items"] or "[]"):
            pid = skus.get(i["sku_id"])
            asked[pid] = asked.get(pid, 0) + i["qty"]
        batch = batches.get(r["batch_id"]) or {}
        away = batch.get("status") in ("planned", "transit")
        lack = {pid: max(n - (0 if away else shelf.get(pid, 0)), 0) for pid, n in asked.items()}
        if asked and None not in asked and not any(lack.values()):
            stage = "here"
        elif asked and None not in asked and all(coming.get(pid, 0) >= n for pid, n in lack.items()):
            stage = "transit"
        else:
            stage = "none"
        for pid, n in asked.items():
            used = 0 if away else min(shelf.get(pid, 0), n)
            shelf[pid] = shelf.get(pid, 0) - used
            coming[pid] = max(coming.get(pid, 0) - (n - used), 0)
        out[r["id"]] = {"stage": stage, "batch": r["batch_id"] if batch else None, "eta": batch.get("eta") or "", "batch_no": batch.get("batch_no") or 0,
                        "away": away, "lack": {pid: n for pid, n in lack.items() if n and pid}}
    return out


# ---------------------------------------------------------------- reminders
def burning(sklad: Sklad) -> int:
    """The date of an invoice is near and its goods are not here: wait or cancel? Asked once a day, in its own topic."""
    db, s, where = sklad.db, settings(sklad), stages(sklad)
    skus = {r["sku_id"]: r["product_id"] for r in db.q("SELECT sku_id, product_id FROM uzum_skus")}
    coming = set(coming_goods(sklad, 0))
    asked = 0
    for r in db.q("SELECT * FROM uzum_invoices WHERE done=0 AND canceled=0 AND doc_id IS NULL AND slot>? AND slot<=? AND burn_day<>?",
                  now(), now() + s["burn_days"] * 86400, today()):
        items = [{**i, "product_id": skus.get(i["sku_id"])} for i in json.loads(r["items"] or "[]")]
        # an invoice made elsewhere is asked about only if its goods really are on the way to us
        if invoice_state(r) != "waiting" or not (r["made_by"] or any(i["product_id"] in coming for i in items)):
            continue
        at = where.get(r["id"]) or {"stage": "none", "lack": {}, "batch": None}
        if at["stage"] == "here" or items and sum(at["lack"].values()) <= r["less"] and not at.get("away"):
            continue
        hours = (r["slot"] - now()) // 3600
        lines = [f"• {i['title'] or i['sku_id']}: нужно {i['qty']}" + (f", не хватает {at['lack'][i['product_id']]}" if at["lack"].get(i["product_id"]) else "") for i in items[:10]]
        keys = [[{"text": "⏳ Успеем", "data": f"bn:w:{r['id']}"}, {"text": "✕ Отменить", "data": f"bn:c:{r['id']}"}]]
        if at.get("away"):
            keys.insert(0, [{"text": "📅 Перенести дату", "data": f"bn:d:{r['id']}"}])
        sklad.notify(f"🔥 {inv_title(r)}\nДо приёмки {hours // 24} дн {hours % 24} ч, а товар ещё не приехал\n" + "\n".join(lines) +
                     ("\n⚠️ Осталось меньше 48 часов: Uzum возьмёт штраф за отмену" if hours < 48 else "") +
                     "\nРешает владелец или менеджер.", "burn", mention=True,
                     buttons=keys)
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
    return f"⏳ Успеем. Решил: {user['name']}"


async def reschedule(sklad: Sklad, cabinet, user: dict, doc_id, eta) -> list[str]:
    """The goods come on another day: every invoice of this batch goes to the nearest date after it."""
    need_boss(user)
    db, eta = sklad.db, a_day(eta, "Новая дата прихода")
    if not eta or eta < today():
        raise SkladError("Впишите новую дату прихода, не раньше сегодня")
    d = sklad.doc(doc_id)
    if d["type"] != "supply" or d["status"] not in ("planned", "transit"):
        raise SkladError("Эта партия уже приехала или отменена")
    first = shift(eta, settings(sklad)["reserve_days"])
    db.run("UPDATE docs SET eta=?, eta_asked='' WHERE id=?", eta, d["id"])
    db.run("UPDATE auto_invoices SET day=?, status='wait', next_at=0, note='' WHERE batch_id=? AND status IN ('wait','late','error')", first, d["id"])
    out = [f"Ждём товар {_nice(eta)}"]
    for r in db.q("SELECT * FROM uzum_invoices WHERE batch_id=? AND canceled=0 AND done=0 ORDER BY id", d["id"]):
        if invoice_state(r) != "waiting" or day(r["slot"]) >= first:
            continue
        if not cabinet:
            raise SkladError("Uzum не подключён")
        slots = sorted((datetime.fromtimestamp(x["from"] / 1000, TZ).strftime("%Y-%m-%d"), x["from"]) for x in await cabinet.dates(user, r["id"]))
        fit = [x for x in slots if x[0] >= first]
        if not fit:
            out.append(f"№{r['number']}: Uzum не даёт дату после {_nice(first)}, отмените её или решите позже")
            continue
        await cabinet.set_date(user, r["id"], fit[0][1], f"mv-{r['id']}-{fit[0][0]}-{now()}")
        db.run("UPDATE uzum_invoices SET burn='', burn_day='' WHERE id=?", r["id"])
        out.append(f"№{r['number']}: новая дата {_nice(fit[0][0])}")
    sklad.event(user["id"], d["id"], f"{sklad.title(d)}: новая дата прихода {eta}. " + "; ".join(out[1:]))
    if len(out) > 1:
        sklad.notify(f"📅 Дата накладных изменена\n{sklad.title(d)}\n" + "\n".join(out) + f"\nРешил: {user['name']}", "invoice")
    return out


def ahead(sklad: Sklad, days: int) -> dict[str, list]:
    """day -> invoices Uzum waits for on it, with their goods and where the goods are."""
    names = {r["sku_id"]: sku_code(r) or r["title"] for r in sklad.db.q("SELECT sku_id, title, sku_title, uz_sku FROM uzum_skus")}
    where, out = stages(sklad), {}
    for r in sklad.db.q("SELECT * FROM uzum_invoices WHERE done=0 AND canceled=0 AND slot>0 ORDER BY slot, shop, id"):
        date = day(r["slot"])
        if invoice_state(r) != "waiting" or not today() <= date < shift(today(), days):
            continue
        items = [f"{names.get(i['sku_id']) or i['title']} {i['qty']}" for i in json.loads(r["items"] or "[]")]
        stage = "gone" if r["doc_id"] else (where.get(r["id"]) or {}).get("stage", "none")
        out.setdefault(date, []).append({"shop": r["shop"], "number": r["number"], "total": r["total"], "stock": r["stock"], "stage": stage, "items": items})
    return out


def summary(sklad: Sklad) -> bool:
    """Every morning in the common chat: which invoices go in the next four days. Pinned, the staff is tagged."""
    if sklad.db.setting("trips_day") == today():
        return False
    sklad.db.set_setting("trips_day", today())
    found = ahead(sklad, 4)
    if not found:
        return False
    names = {today(): "сегодня", shift(today(), 1): "завтра"}
    lines = ["📌 Накладные на Uzum на 4 дня, не забудьте"]
    for date, rows in sorted(found.items()):
        lines.append(f"\n📅 {'.'.join(reversed(date.split('-')))}" + (f" ({names[date]})" if date in names else "") +
                     f": накладных {len(rows)}, всего {sum(i['total'] for i in rows)} шт")
        for i in rows:
            mark = {"transit": " · ⚠️ товар ещё не приехал", "none": " · ⚠️ товара нет на складе"}.get(i["stage"], "")
            lines.append(f"• {i['shop']} · №{i['number']} · {i['total']} шт{mark}")
            lines.append("   " + ", ".join(i["items"][:6]) + (f" и ещё {len(i['items']) - 6}" if len(i["items"]) > 6 else ""))
    sklad.notify("\n".join(lines), pin=True, mention=True)
    return True
