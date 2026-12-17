"""Counterparties, prices on documents, payments, debts and reports. Money is the owner's business only."""
from __future__ import annotations

import math
from datetime import datetime, timedelta

from .core import TZ, Sklad, SkladError, as_int, clean, need, now, today, picture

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
            "SUM(CASE WHEN fbo+fbs<=0 THEN 1 ELSE 0 END) empty FROM uzum_skus GROUP BY account, shop ORDER BY account, shop")
        top = self.db.q("SELECT title, account, shop, image, sold30 sold, fbo, fbs FROM uzum_skus WHERE sold30>0 "
                        "ORDER BY sold30 DESC, title LIMIT 100")
        for r in top:
            r["image"] = picture(r["image"])
            r["days"] = int(max(r["fbo"] + r["fbs"], 0) * 30 / r["sold"])
        return {"shops": shops, "top": top, "loaded": any(s["sold"] is not None for s in shops)}

    def purchase(self, user: dict, days=45) -> dict:
        """What to order: enough for `days` at the speed of the last 30 days, plus the minimum."""
        need(user, 2)
        days = as_int(days, "Дней запаса", 1)
        since = now() - 30 * 86400
        sold = {r["product_id"]: r["n"] for r in self.db.q(
            "SELECT m.product_id, -SUM(m.qty) n FROM moves m JOIN docs d ON d.id=m.doc_id "
            "WHERE d.type='ship' AND m.created_at>? GROUP BY m.product_id", since)}
        rows = []
        for r in self.sklad.stock(user):
            if r["sales_known"]:  # sales in Uzum and outside it
                month, own = r["sold"], max(r["available"], r["fbs"], 0)
            else:
                month, own = max(sold.get(r["id"], 0), 0), max(r["available"], 0)
            want = math.ceil(month * days / 30) + r["min_qty"]
            have = own + r["inbound"] + r["fbo"]
            if want > have:
                rows.append({"name": r["name"], "article": r["article"], "image": r["image"], "per_month": month,
                             "own": own, "fbo": r["fbo"], "inbound": r["inbound"], "uz": r["uz"],
                             "have": have, "order": want - have})
        return {"days": days, "rows": sorted(rows, key=lambda r: -r["order"])}
