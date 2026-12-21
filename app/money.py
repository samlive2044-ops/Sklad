"""Counterparties, prices on documents, payments, debts and reports. Money is the owner's business only."""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta

from .core import TZ, Sklad, SkladError, as_int, clean, need, now, today, picture, sku_code

PARTNER_KINDS = {"supplier": "Поставщик", "client": "Клиент", "both": "Поставщик и клиент"}
IN_CATEGORIES = ["Оплата от клиента", "Выплата Uzum", "Прочий приход"]
SUPPLIER_PAY = "Оплата поставщику"
EXPENSES = ["Карго", "Аренда", "Зарплата", "Реклама", "Прочий расход"]
OUT_CATEGORIES = [SUPPLIER_PAY, *EXPENSES, "Вывод владельцу"]
MONEY_TYPES = ("supply", "ship", "return")


def period(start: str, end: str) -> tuple[str, str, int, int]:
    """Dates of a report, by default the last 30 days; returns also the matching timestamps."""
    try:
        last = datetime.strptime(end or today(), "%Y-%m-%d").replace(tzinfo=TZ)
        first = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=TZ) if start else last - timedelta(days=29)
    except ValueError:
        raise SkladError("Дата должна быть в виде ГГГГ-ММ-ДД") from None
    if first > last:
        raise SkladError("Начало периода позже конца")
    return (first.strftime("%Y-%m-%d"), last.strftime("%Y-%m-%d"),
            int(first.timestamp()), int((last + timedelta(days=1)).timestamp()))


class Money:
    def __init__(self, sklad: Sklad):
        self.sklad, self.db = sklad, sklad.db

    # ---------------------------------------------------------------- counterparties
    def partner(self, pid) -> dict:
        p = self.db.one("SELECT * FROM partners WHERE id=?", as_int(pid, "Контрагент", 1))
        if not p:
            raise SkladError("Контрагент не найден")
        return p

    def save_partner(self, user: dict, data: dict) -> int:
        need(user, 3)
        name = clean(data.get("name"), 100)
        kind = data.get("kind")
        if not name or kind not in PARTNER_KINDS:
            raise SkladError("Укажите имя и тип контрагента")
        row = (name, kind, clean(data.get("phone"), 40), clean(data.get("note"), 300))
        with self.db.tx():
            if data.get("id"):
                pid = self.partner(data["id"])["id"]
                self.db.run("UPDATE partners SET name=?, kind=?, phone=?, note=? WHERE id=?", *row, pid)
                return pid
            return self.db.run("INSERT INTO partners(name,kind,phone,note) VALUES(?,?,?,?)", *row)

    def partners(self, user: dict) -> list[dict]:
        """With debt: positive means we owe a supplier or a client owes us."""
        need(user, 3)
        supplied = self._sums("SELECT d.partner_id k, SUM((COALESCE(l.done_qty,0)+l.defect_qty)*l.price) n FROM docs d "
                              "JOIN doc_lines l ON l.doc_id=d.id WHERE d.type='supply' AND d.status='received' GROUP BY 1")
        sold = self._sums("SELECT d.partner_id k, SUM(l.qty*l.price) n FROM docs d JOIN doc_lines l ON l.doc_id=d.id "
                          "WHERE d.type='ship' AND d.channel<>'uzum' AND d.status IN ('sent','done') GROUP BY 1")
        returned = self._sums("SELECT d.partner_id k, SUM((l.qty+l.defect_qty)*l.price) n FROM docs d "
                              "JOIN doc_lines l ON l.doc_id=d.id WHERE d.type='return' AND d.status='done' GROUP BY 1")
        paid = self._sums("SELECT partner_id k, SUM(amount) n FROM payments WHERE deleted=0 AND category=? GROUP BY 1",
                          SUPPLIER_PAY)
        got = self._sums("SELECT partner_id k, SUM(amount) n FROM payments WHERE deleted=0 AND category=? GROUP BY 1",
                         IN_CATEGORIES[0])
        out = self.db.q("SELECT * FROM partners ORDER BY name")
        for p in out:
            k = p["id"]
            p["we_owe"] = supplied.get(k, 0) - paid.get(k, 0)
            p["owes_us"] = sold.get(k, 0) - returned.get(k, 0) - got.get(k, 0)
        return out

    def _sums(self, sql: str, *args) -> dict:
        return {r["k"]: r["n"] or 0 for r in self.db.q(sql, *args) if r["k"]}

    # ---------------------------------------------------------------- prices of a document
    def doc_money(self, user: dict, doc_id) -> dict:
        need(user, 3)
        d = self.sklad.doc(doc_id)
        if d["type"] not in MONEY_TYPES:
            raise SkladError("У этой операции нет цен")
        saved_partner = self.db.one("SELECT partner_id FROM docs WHERE id=?", d["id"])["partner_id"]
        d["partner_id"] = saved_partner
        prices = {r["id"]: r for r in self.db.q(
            "SELECT l.id, l.price, p.price sale, p.cost FROM doc_lines l JOIN products p ON p.id=l.product_id "
            "WHERE l.doc_id=?", d["id"])}
        for line in d["lines"]:
            saved = prices[line["id"]]
            line["price"] = saved["price"]
            line["suggested"] = saved["cost"] if d["type"] == "supply" else saved["sale"]
        return d

    def set_doc_money(self, user: dict, data: dict) -> dict:
        need(user, 3)
        with self.db.tx():
            d = self.doc_money(user, data.get("id"))
            if d["status"] == "canceled":
                raise SkladError("Операция отменена")
            partner = self.partner(data["partner_id"])["id"] if data.get("partner_id") else None
            self.db.run("UPDATE docs SET partner_id=? WHERE id=?", partner, d["id"])
            lines = {l["id"]: l for l in d["lines"]}
            for item in data.get("prices") or []:
                line = lines.get(as_int(item.get("line_id"), "Строка", 1))
                if not line:
                    raise SkladError("Строка не из этой операции")
                price = as_int(item.get("price") or 0, "Цена")
                self.db.run("UPDATE doc_lines SET price=? WHERE id=?", price, line["id"])
                if price and d["type"] == "supply" and d["status"] == "received":
                    self.db.run("UPDATE products SET cost=?, cost_cny=0, cost_usd=0 WHERE id=?", price, line["product_id"])
                elif price and d["type"] == "ship" and d["channel"] != "uzum":
                    self.db.run("UPDATE products SET price=? WHERE id=?", price, line["product_id"])
            self.sklad.event(user["id"], d["id"], f"{self.sklad.title(d)}: внесены цены")
            return self.doc_money(user, d["id"])

    # ---------------------------------------------------------------- payments
    def add_payment(self, user: dict, data: dict) -> int:
        need(user, 3)
        direction = data.get("direction")
        category = data.get("category")
        if category not in {"in": IN_CATEGORIES, "out": OUT_CATEGORIES}.get(direction, []):
            raise SkladError("Выберите приход или расход и статью")
        amount = as_int(data.get("amount"), "Сумма", 1)
        day = period("", clean(data.get("day"), 10))[1]
        partner = self.partner(data["partner_id"])["id"] if data.get("partner_id") else None
        if category in (SUPPLIER_PAY, IN_CATEGORIES[0]) and not partner:
            raise SkladError("Выберите контрагента")
        key = clean(data.get("client_key"), 60) or None
        with self.db.tx():
            if key:
                twin = self.db.one("SELECT id FROM payments WHERE client_key=?", key)
                if twin:
                    return twin["id"]
            return self.db.run(
                "INSERT INTO payments(partner_id,direction,amount,day,category,note,created_by,created_at,client_key) "
                "VALUES(?,?,?,?,?,?,?,?,?)", partner, direction, amount, day, category,
                clean(data.get("note"), 300), user["id"], now(), key)

    def delete_payment(self, user: dict, payment_id):
        need(user, 3)
        with self.db.tx():
            r = self.db.one("SELECT * FROM payments WHERE id=? AND deleted=0", as_int(payment_id, "Платёж", 1))
            if not r:
                raise SkladError("Платёж не найден")
            self.db.run("UPDATE payments SET deleted=1 WHERE id=?", r["id"])
            self.sklad.event(user["id"], None, f"Удалён платёж: {r['category']} {r['amount']} за {r['day']}")

    def overview(self, user: dict) -> dict:
        need(user, 3)
        total = self.db.one("SELECT COALESCE(SUM(CASE direction WHEN 'in' THEN amount ELSE -amount END),0) n "
                            "FROM payments WHERE deleted=0")["n"]
        partners = self.partners(user)
        return {
            "balance": total,
            "we_owe": sum(max(p["we_owe"], 0) for p in partners),
            "owes_us": sum(max(p["owes_us"], 0) for p in partners),
            "payments": self.db.q("SELECT y.*, p.name partner FROM payments y LEFT JOIN partners p ON p.id=y.partner_id "
                                  "WHERE y.deleted=0 ORDER BY y.day DESC, y.id DESC LIMIT 300"),
            "partners": partners, "in": IN_CATEGORIES, "out": OUT_CATEGORIES, "kinds": PARTNER_KINDS,
        }

    # ---------------------------------------------------------------- reports
    def profit(self, user: dict, start: str = "", end: str = "") -> dict:
        """Priced sales outside Uzum. Goods sent to Uzum warehouses are not sales yet."""
        need(user, 3)
        start, end, t0, t1 = period(start, end)
        sales = self.db.q(
            "SELECT p.name, SUM(l.qty) qty, SUM(l.qty*l.price) revenue, SUM(l.qty*l.cost) cost FROM docs d "
            "JOIN doc_lines l ON l.doc_id=d.id JOIN products p ON p.id=l.product_id "
            "WHERE d.type='ship' AND d.channel<>'uzum' AND d.status IN ('sent','done') AND l.price>0 AND "
            "(SELECT MIN(created_at) FROM moves m WHERE m.doc_id=d.id) BETWEEN ? AND ? GROUP BY p.id", t0, t1 - 1)
        back = self.db.one(
            "SELECT COALESCE(SUM((l.qty+l.defect_qty)*l.price),0) revenue, COALESCE(SUM(l.qty*l.cost),0) cost "
            "FROM docs d JOIN doc_lines l ON l.doc_id=d.id "
            "WHERE d.type='return' AND d.status='done' AND l.price>0 AND d.created_at BETWEEN ? AND ?", t0, t1 - 1)
        for r in sales:
            r["profit"] = r["revenue"] - r["cost"]
        marks = ",".join("?" * len(EXPENSES))
        expenses = self.db.q(f"SELECT category, SUM(amount) amount FROM payments WHERE deleted=0 AND category IN ({marks}) "
                             "AND day BETWEEN ? AND ? GROUP BY category", *EXPENSES, start, end)
        revenue = sum(r["revenue"] for r in sales) - back["revenue"]
        cost = sum(r["cost"] for r in sales) - back["cost"]
        spent = sum(e["amount"] for e in expenses)
        return {"from": start, "to": end, "revenue": revenue, "cost": cost, "expenses": expenses,
                "returned": back["revenue"], "profit": revenue - cost - spent,
                "rows": sorted(sales, key=lambda r: -r["profit"])}

    def movement(self, user: dict, start: str = "", end: str = "") -> dict:
        """Turnover by product: what there was, what came, what left, what remained. No money."""
        need(user, 2)
        start, end, t0, t1 = period(start, end)
        rows = self.db.q(
            "SELECT p.name, p.article, COALESCE(SUM(CASE WHEN m.created_at<? THEN m.qty END),0) start_qty, "
            "COALESCE(SUM(CASE WHEN m.created_at>=? AND m.created_at<? AND m.qty>0 THEN m.qty END),0) came, "
            "COALESCE(-SUM(CASE WHEN m.created_at>=? AND m.created_at<? AND m.qty<0 THEN m.qty END),0) left_qty "
            "FROM products p JOIN moves m ON m.product_id=p.id WHERE m.bucket='good' AND m.created_at<? "
            "GROUP BY p.id ORDER BY p.name", t0, t0, t1, t0, t1, t1)
        for r in rows:
            r["end_qty"] = r["start_qty"] + r["came"] - r["left_qty"]
        return {"from": start, "to": end, "rows": rows}

    def uzum_summary(self, user: dict) -> dict:
        """What lies in Uzum and what was sold in 30 days, by shop and by SKU."""
        need(user, 2)
        shops = self.db.q(
            "SELECT account, shop, COUNT(*) skus, COALESCE(SUM(fbo),0) fbo, COALESCE(SUM(fbs),0) fbs, SUM(sold30) sold, "
            "COALESCE(SUM(MAX(COALESCE(sold60,0), COALESCE(sold30,0))),0) sold60, COALESCE(SUM(MAX(COALESCE(sold_all,0), COALESCE(sold60,0), COALESCE(sold30,0))),0) sold_all, "
            "SUM(CASE WHEN fbo+fbs<=0 THEN 1 ELSE 0 END) empty, COALESCE(SUM(rev30),0) rev30, COALESCE(SUM(rev60),0) rev60 "
            "FROM uzum_skus GROUP BY account, shop ORDER BY account, shop")
        top = self.db.q("SELECT title, account, shop, shop_id, uz_product, uz_title card, variant, uz_sku, sku_title, image, sold30 sold, "
                        "MAX(COALESCE(sold60,0), COALESCE(sold30,0)) sold60, MAX(COALESCE(sold_all,0), COALESCE(sold60,0), COALESCE(sold30,0)) sold_all, "
                        "fbo, fbs, COALESCE(rev30,0) rev30, COALESCE(rev60,0) rev60 FROM uzum_skus "
                        "WHERE sold30>0 OR sold_all>0 ORDER BY sold30 DESC, sold_all DESC, title LIMIT 300")
        for r in top:
            r["image"] = picture(r["image"])
            r["days"] = int(max(r["fbo"] + r["fbs"], 0) * 30 / r["sold"]) if r["sold"] else None
            r["group"] = f"u{r['shop_id']}-{r['uz_product']}" if r["uz_product"] else r["title"]
            r["sku"] = sku_code(r) or r["title"]
        if user["role"] != "owner":  # money of the sales is the owner's
            for r in shops + top:
                r.pop("rev30", None), r.pop("rev60", None)
        return {"shops": shops, "top": top, "loaded": any(s["sold"] is not None for s in shops)}

    def seasonal(self) -> set:
        """Products marked «сезонный»: the reports hide them until they are wanted again."""
        try:
            return set(json.loads(self.db.setting("seasonal", "[]")))
        except ValueError:
            return set()

    def set_seasonal(self, user: dict, pid, on) -> bool:
        need(user, 2)
        pid = as_int(pid, "Товар", 1)
        with self.db.tx():
            marked = self.seasonal()
            (marked.add if on else marked.discard)(pid)
            self.db.set_setting("seasonal", json.dumps(sorted(marked)))
        return bool(on)

    def shop_list(self, user: dict, account: str, shop: str, days=45) -> dict:
        """Every SKU of one shop: what ran out, how it sold and how many to order for `days` of stock."""
        need(user, 2)
        days = as_int(days, "Дней запаса", 1)
        stock = {r["id"]: r for r in self.sklad.stock(user)}
        marked = self.seasonal()
        rows = []
        for u in self.db.q("SELECT * FROM uzum_skus WHERE account=? AND shop=? ORDER BY title", clean(account, 80), clean(shop, 80)):
            r = stock.get(u["product_id"]) or {}
            month = u["sold30"] or 0
            have = max(r.get("available", 0), r.get("fbs", 0), 0) + r.get("fbo", u["fbo"]) + r.get("inbound", 0) \
                if r else max(u["fbo"] + u["fbs"], 0)
            want = math.ceil(month * days / 30) + (r.get("min_qty", 0) if r else 0)
            rows.append({"id": u["product_id"], "seasonal": u["product_id"] in marked,
                         "title": u["title"], "card": u["uz_title"] or "", "image": picture(u["image"]), "fbo": u["fbo"],
                         "fbs": u["fbs"], "sold": month, "sold60": max(u["sold60"] or 0, month),
                         "sold_all": max(u["sold_all"] or 0, u["sold60"] or 0, month),
                         "inbound": r.get("inbound", 0) if r else 0, "have": have,
                         "ended": u["fbo"] + u["fbs"] <= 0, "left": int(have * 30 / month) if month else None,
                         "order": max(want - have, 0)})
        rows.sort(key=lambda x: (not x["ended"], -x["order"], x["title"]))
        return {"days": days, "rows": rows}

    def purchase(self, user: dict, days=45) -> dict:
        """What to order: enough for `days` at the speed of the last 30 days, plus the minimum."""
        need(user, 2)
        days = as_int(days, "Дней запаса", 1)
        since = now() - 30 * 86400
        sold = {r["product_id"]: r["n"] for r in self.db.q(
            "SELECT m.product_id, -SUM(m.qty) n FROM moves m JOIN docs d ON d.id=m.doc_id "
            "WHERE d.type='ship' AND m.created_at>? GROUP BY m.product_id", since)}
        rows = []
        marked = self.seasonal()
        for r in self.sklad.stock(user):
            if r["sales_known"]:  # sales in Uzum and outside it
                month, own = r["sold"], max(r["available"], r["fbs"], 0)
            else:
                month, own = max(sold.get(r["id"], 0), 0), max(r["available"], 0)
            want = math.ceil(month * days / 30) + r["min_qty"]
            have = own + r["inbound"] + r["fbo"]
            if want > have:
                rows.append({"id": r["id"], "seasonal": r["id"] in marked, "cny": r.get("cost_cny") or 0,
                             "name": r["name"], "article": r["article"], "image": r["image"], "per_month": month,
                             "own": own, "fbo": r["fbo"], "inbound": r["inbound"], "uz": r["uz"],
                             "have": have, "order": want - have, "card": r.get("card") or "",
                             "sold60": r.get("sold60", 0), "sold_all": r.get("sold_all", 0),
                             "left": int(have * 30 / month) if month else None})
        return {"days": days, "rows": sorted(rows, key=lambda r: -r["order"])}

    def early_warning(self, days=None) -> int:
        """Tells the group BEFORE the goods run out: the stock lasts less than `days` and the next lot is not on its way.
        The same card is told again after a week, or at once when it becomes urgent (14 days or less)."""
        days = as_int(days or self.db.setting("warn_days") or 45, "Дней запаса", 1)
        boss = {"id": None, "role": "owner", "active": 1, "name": "система", "warehouses": []}
        lines, marks = [], {}
        for r in self.purchase(boss, days)["rows"]:
            if not r["per_month"] or r["left"] is None or r["left"] > days:
                continue
            level = "urgent" if r["left"] <= 14 else "soon"
            key = f"early:{r['name']}"
            last = (self.db.setting(key) or "|0").split("|")
            if last[0] == level and now() - int(last[1] or 0) < 7 * 86400:
                continue
            marks[key] = f"{level}|{now()}"
            lines.append((r["left"], f"{'🔴' if level == 'urgent' else '🟡'} {r['name']}"
                          + (f" · {r['card']}" if r["card"] else "") + "\n"
                          f"   продано: 30 дн {r['per_month']}" + (f" · 60 дн {r['sold60']}" if r["sold60"] else "")
                          + (f" · всего {r['sold_all']}" if r["sold_all"] else "") + "\n"
                          f"   есть {r['have']} (у вас {r['own']}, Uzum {r['fbo']}, едет {r['inbound']})"
                          f" · хватит на {r['left']} дн · заказать {r['order']} шт"))
        if not lines:
            return 0
        lines.sort(key=lambda x: x[0])
        more = f"\n…и ещё {len(lines) - 20}" if len(lines) > 20 else ""
        self.sklad.notify(f"⏳ Пора заказывать: {len(lines)}\nЗапас считается на {days} дн по продажам за 30 дней\n\n"
                          + "\n".join(text for _, text in lines[:20]) + more, "stock")
        for key, value in marks.items():
            self.db.set_setting(key, value)
        return len(lines)
