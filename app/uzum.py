"""Read-only sync of Uzum Market stocks (official Seller OpenAPI). Nothing is ever changed in Uzum.

FBO = goods lying in Uzum warehouses (quantityActive of the product list).
FBS/DBS = one shared quantity of goods in the seller's own warehouse (/v3/fbs/sku/stocks); flags tell the schemes.
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
import json
import logging

import aiohttp

from .core import Sklad, SkladError, as_int, clean, day, need, now, picture

BASE = "https://api-seller.uzum.uz/api/seller-openapi"
log = logging.getLogger("uzum")


class UzumError(Exception):
    """A message that is safe to show (never contains the token)."""


def parse_accounts(text: str) -> list[tuple[str, str]]:
    """UZUM_ACCOUNTS = "Name one:TOKEN1;Name two:TOKEN2", the same format as in the Uzum bot."""
    accounts = []
    for chunk in (text or "").split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        name, token = chunk.split(":", 1) if ":" in chunk else ("", chunk)
        if token.strip():
            accounts.append((name.strip() or f"Кабинет {len(accounts) + 1}", token.strip()))
    return accounts


LANGUAGE: ContextVar[str] = ContextVar("uzum_language", default="")


async def get(session: aiohttp.ClientSession, token: str, path: str, params: dict | None = None):
    headers = {"Authorization": token}
    if LANGUAGE.get():
        headers["Accept-Language"] = LANGUAGE.get()
    for attempt in range(4):
        try:
            async with session.get(BASE + path, params=params, headers=headers) as r:
                if r.status == 429 or r.status >= 500:
                    await asyncio.sleep(3 * (attempt + 1))
                    continue
                if r.status in (401, 403):
                    raise UzumError(f"Uzum не принял ключ API (ошибка {r.status})")
                if r.status >= 400:
                    raise UzumError(f"Uzum ответил ошибкой {r.status}")
                return await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            await asyncio.sleep(2 * (attempt + 1))
    raise UzumError("Uzum API не отвечает")


async def post(session: aiohttp.ClientSession, token: str, path: str, body: dict):
    try:
        async with session.post(BASE + path, json=body, headers={"Authorization": token}) as r:
            if r.status in (401, 403):
                raise UzumError(f"Uzum не принял ключ API (ошибка {r.status})")
            if r.status >= 400:
                raise UzumError(f"Uzum не принял изменение (ошибка {r.status})")
            data = await r.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        raise UzumError("Нет ответа от Uzum. Проверьте остаток в кабинете и повторите") from None
    if isinstance(data, dict) and data.get("errors"):
        raise UzumError(clean(data["errors"][0].get("message"), 200) or "Uzum не принял изменение")
    return data


async def fetch_shops(session, token: str) -> list[str]:
    shops = await get(session, token, "/v1/shops")
    if isinstance(shops, dict):
        shops = shops.get("payload") or shops.get("shops") or []
    return [clean(s.get("name") or s.get("id"), 80) for s in shops or []]


def unwrap(data, key: str):
    if isinstance(data, dict) and key not in data and "payload" in data:
        data = data["payload"]
    return data


async def shop_products(session, token: str, shop_id, language: str) -> list[dict]:
    """All products of one shop, with names in the asked language if Uzum has them."""
    mark = LANGUAGE.set(language)
    try:
        out: list[dict] = []
        for page in range(200):
            data = unwrap(await get(session, token, f"/v1/product/shop/{shop_id}",
                                    {"size": 100, "page": page, "filter": "ALL", "sortBy": "DEFAULT", "order": "ASC"}),
                          "productList") or {}
            products = data.get("productList") or []
            out += products
            if not products or len(out) >= (data.get("totalProductsAmount") or 0):
                break
        return out
    finally:
        LANGUAGE.reset(mark)


async def fetch_account(session, token: str) -> list[dict]:
    """All SKUs of all shops of one account."""
    shops = await get(session, token, "/v1/shops")
    if isinstance(shops, dict):
        shops = shops.get("payload") or shops.get("shops") or []

    seller: dict[int, dict] = {}
    last = 0
    for _ in range(1000):
        data = unwrap(await get(session, token, "/v3/fbs/sku/stocks", {"size": 100, "skuIdFrom": last}), "skuAmountList")
        items = (data or {}).get("skuAmountList") or []
        for item in items:
            seller[item["skuId"]] = item
        newest = max((i["skuId"] for i in items), default=last)
        if len(items) < 100 or newest <= last:
            break
        last = newest

    rows = []
    for shop in shops or []:
        products = await shop_products(session, token, shop["id"], "ru-RU")
        uzbek = {}
        try:
            for product in await shop_products(session, token, shop["id"], "uz-UZ"):
                for sku in product.get("skuList") or []:
                    uzbek[sku.get("skuId")] = (clean(product.get("title"), 120), clean(sku.get("characteristics"), 80))
        except UzumError as e:  # the stocks matter more than the second language
            log.warning("names in Uzbek not loaded: %s", e)
        if products:
            for product in products:
                for sku in product.get("skuList") or []:
                    if sku.get("skuId") is None:
                        continue
                    stock = seller.get(sku["skuId"], {})
                    rows.append({
                        "sku_id": sku["skuId"], "shop_id": shop["id"], "shop": clean(shop.get("name"), 80),
                        "title": clean(sku.get("skuFullTitle") or sku.get("productTitle") or product.get("title")
                                       or sku["skuId"], 160),
                        "barcode": clean(sku.get("barcode") or stock.get("barcode") or "", 40),
                        "article": clean(sku.get("article") or sku.get("sellerItemCode")
                                         or stock.get("sellerSkuCode") or "", 80),
                        "fbo": int(sku.get("quantityActive") or 0),
                        "fbs": int((stock["amount"] if "amount" in stock else sku.get("quantityFbs")) or 0),
                        "fbs_on": bool(stock.get("fbsLinked")), "dbs_on": bool(stock.get("dbsLinked")),
                        "cost": int(sku.get("purchasePrice") or 0), "archived": bool(sku.get("archived")),
                        "image": picture(sku.get("previewImage") or product.get("image")),
                        "uz_product": product.get("productId"), "uz_sku": str(sku.get("skuTitle") or ""),
                        "uz_title": clean(product.get("title"), 120), "variant": clean(sku.get("characteristics"), 80),
                        "uz_title_uz": uzbek.get(sku["skuId"], ("", ""))[0],
                        "variant_uz": uzbek.get(sku["skuId"], ("", ""))[1],
                        "listed": int("amount" in stock), "sku_title": str(stock.get("skuTitle") or ""),
                        "product_title": str(stock.get("productTitle") or ""),
                    })
    return rows


def _status(value) -> str:
    if isinstance(value, dict):
        value = value.get("value") or value.get("title")
    return str(value or "").upper()


def _as_list(data) -> list:
    if isinstance(data, dict):
        for key in ("payload", "content", "returns"):
            if key in data:
                return _as_list(data[key])
        return [data] if data.get("id") else []
    return data or []


async def fetch_returns(session, token: str, known: dict) -> list[dict]:
    """Recent return invoices of all shops. Contents are asked only for new or changed ones."""
    shops = await get(session, token, "/v1/shops")
    if isinstance(shops, dict):
        shops = shops.get("payload") or shops.get("shops") or []
    out = []
    for shop in shops or []:
        for page in range(3):
            items = _as_list(await get(session, token, f"/v1/shop/{shop['id']}/return", {"page": page, "size": 50}))
            for r in items:
                status = _status(r.get("status"))
                row = {"id": r["id"], "shop": clean(shop.get("name"), 80), "status": status,
                       "number": clean(r.get("externalNumber") or r["id"], 40), "type": _status(r.get("type")),
                       "created": day(r.get("dateCreated")),
                       "paid_from": day((r.get("paidStorage") or {}).get("startDate")), "items": None}
                before = known.get(r["id"])
                if status != "CANCELED" and (not before or before["status"] != status or before["items"] == "[]") \
                        and not (before and (before["hidden"] or before["doc_id"])):
                    detail = await get(session, token, f"/v1/shop/{shop['id']}/return/{r['id']}")
                    detail = detail.get("payload", detail) or {}
                    row["items"] = [{"sku_id": i["skuId"], "qty": int(i.get("amount") or 0),
                                     "title": clean(i.get("skuTitle") or i.get("productTitle") or i["skuId"], 160)}
                                    for i in detail.get("returnItems") or []]
                out.append(row)
            if len(items) < 50:
                break
    return out


async def fetch_sales(session, token: str, shop_ids: list, days: int = 30) -> list[dict]:
    """Order items of the last days (the finance list of the official API), newest first."""
    until = now()
    since = until - days * 86400

    def seconds(item):
        date = item.get("date")
        if not isinstance(date, (int, float)):
            return None
        return date / 1000 if date > 10**11 else date

    items: list[dict] = []
    for page in range(300):
        data = unwrap(await get(session, token, "/v1/finance/orders", {
            "shopIds": ",".join(map(str, shop_ids)), "dateFrom": since * 1000, "dateTo": until * 1000,
            "page": page, "size": 100, "group": "false"}), "orderItems") or {}
        part = data.get("orderItems") or []
        items += part
        dates = [seconds(i) for i in part if seconds(i) is not None]
        if not part or len(items) >= (data.get("totalElements") or 0) or (dates and min(dates) < since):
            break
    # the date is checked again here: whatever is older than the period does not count
    return [i for i in items if seconds(i) is None or seconds(i) >= since]


def apply_sales(sklad: Sklad, account: str, items: list[dict]) -> int:
    """Pieces sold in 30 days per SKU. Returns how many pieces could not be matched to a SKU."""
    db = sklad.db
    rows = db.q("SELECT sku_id, title, sku_title, uz_product, uz_sku FROM uzum_skus WHERE account=?", account)
    ids = {r["sku_id"] for r in rows}
    by_pair, by_title, by_product = {}, {}, {}
    for r in rows:
        by_product.setdefault(r["uz_product"], []).append(r["sku_id"])
        for title in (r["uz_sku"], r["sku_title"], r["title"]):
            if title:
                by_pair.setdefault((r["uz_product"], title), r["sku_id"])
                by_title.setdefault(title, set()).add(r["sku_id"])
    sold: dict[int, int] = {}
    lost = 0
    for item in items:
        if str(item.get("status") or "").upper() == "CANCELED":
            continue
        units = max(int(item.get("amount") or 0) - int(item.get("cancelled") or 0), 0)
        if not units:
            continue
        product, title = item.get("productId"), str(item.get("skuTitle") or "")
        sku = item.get("skuId") if item.get("skuId") in ids else by_pair.get((product, title))
        if sku is None and len(by_title.get(title, ())) == 1:
            sku = next(iter(by_title[title]))
        if sku is None and len(by_product.get(product, ())) == 1:
            sku = by_product[product][0]
        if sku is None:
            lost += units
        else:
            sold[sku] = sold.get(sku, 0) + units
    with db.tx():
        for sku_id in ids:
            db.run("UPDATE uzum_skus SET sold30=? WHERE sku_id=?", sold.get(sku_id, 0), sku_id)
    return lost


def apply_returns(sklad: Sklad, account: str, rows: list[dict]) -> int:
    """Returns already handed out before the very first load are only remembered: that stock was counted by hand."""
    db = sklad.db
    fresh = 0
    with db.tx():
        first = not db.setting(f"returns_from:{account}")
        for r in rows:
            old = db.one("SELECT * FROM uzum_returns WHERE id=?", r["id"])
            items = json.dumps(r["items"], ensure_ascii=False) if r["items"] is not None else (old or {}).get("items", "[]")
            hidden = old["hidden"] if old else int(first and r["status"] == "COMPLETED")
            db.run("INSERT OR REPLACE INTO uzum_returns(id,account,shop,number,type,status,created,paid_from,items,doc_id,hidden,work)"
                   " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", r["id"], account, r["shop"], r["number"], r["type"], r["status"],
                   r["created"], r["paid_from"], items, (old or {}).get("doc_id"), hidden, (old or {}).get("work", ""))
            if not old and not hidden and r["status"] not in ("CANCELED", "UTILIZED"):
                fresh += 1
                if not first:
                    total = sum(i["qty"] for i in r["items"] or [])
                    paid = f"\nПлатное хранение с {r['paid_from']}" if r["paid_from"] else ""
                    sklad.notify(f"↩️ Uzum: новый возврат №{r['number']} ({r['shop']}), {total} шт{paid}")
        db.set_setting(f"returns_from:{account}", db.setting(f"returns_from:{account}") or now())
    return fresh


def _product_for(sklad: Sklad, row: dict) -> tuple[int | None, bool]:
    """Which warehouse product is this SKU. Returns (product id, newly created)."""
    db = sklad.db
    if row["barcode"]:
        found = db.one("SELECT id FROM products WHERE barcode=? AND archived=0", row["barcode"])
        if found:
            return found["id"], False
    if row["article"]:
        # one article often covers several colours: join only a product no other SKU of this shop is using
        found = db.one("SELECT p.id FROM products p WHERE p.article=? AND p.archived=0 AND NOT EXISTS "
                       "(SELECT 1 FROM uzum_skus u WHERE u.product_id=p.id AND u.shop_id=?)",
                       row["article"], row["shop_id"])
        if found:
            return found["id"], False
    if row["archived"] and not (row["fbo"] or row["fbs"]):
        return None, False
    article = row["article"]
    if article and db.one("SELECT 1 FROM products WHERE article=? AND archived=0", article):
        article = ""
    pid = db.run("INSERT INTO products(name,article,barcode,cost,created_at) VALUES(?,?,?,?,?)",
                 row["title"], article, row["barcode"], row["cost"], now())
    return pid, True


def apply(sklad: Sklad, account: str, rows: list[dict]) -> dict:
    """Store one account's stocks. Our own warehouse balances are not touched."""
    db = sklad.db
    created = 0
    gone = []
    with db.tx():
        old = {r["sku_id"]: r for r in db.q("SELECT * FROM uzum_skus WHERE account=?", account)}
        for row in rows:
            before = old.pop(row["sku_id"], None) or db.one("SELECT * FROM uzum_skus WHERE sku_id=?", row["sku_id"])
            pid = before["product_id"] if before else None
            if not pid:
                pid, new = _product_for(sklad, row)
                created += new
            if before and before["fbo"] > 0 and row["fbo"] == 0:
                gone.append(row["title"])
            if pid and before and before["title"] != row["title"]:
                db.run("UPDATE products SET name=? WHERE id=? AND name=?", row["title"], pid, before["title"])
            if pid and row["cost"]:
                db.run("UPDATE products SET cost=? WHERE id=? AND cost=0", row["cost"], pid)
            db.run("INSERT OR REPLACE INTO uzum_skus(sku_id,account,shop_id,shop,title,fbo,fbs,fbs_on,dbs_on,product_id,"
                   "updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   row["sku_id"], account, row["shop_id"], row["shop"], row["title"], row["fbo"], row["fbs"],
                   int(row["fbs_on"]), int(row["dbs_on"]), pid, now())
            image = row.get("image", "")
            db.run("UPDATE uzum_skus SET image=?, barcode=?, sku_title=?, product_title=?, listed=?, uz_product=?, "
                   "uz_sku=?, sold30=? WHERE sku_id=?", picture(image), row["barcode"], row.get("sku_title", ""),
                   row.get("product_title", ""), row.get("listed", 0), row.get("uz_product"), row.get("uz_sku", ""),
                   (before or {}).get("sold30"), row["sku_id"])
            db.run("UPDATE uzum_skus SET uz_title=?, variant=?, uz_title_uz=?, variant_uz=? WHERE sku_id=?",
                   row.get("uz_title", ""), row.get("variant", ""), row.get("uz_title_uz", ""),
                   row.get("variant_uz", ""), row["sku_id"])
        for sku_id in old:  # no longer listed in this account
            db.run("DELETE FROM uzum_skus WHERE sku_id=?", sku_id)
        if gone:
            text = "\n".join(f"• {name}" for name in gone[:20])
            more = f"\n…и ещё {len(gone) - 20}" if len(gone) > 20 else ""
            sklad.notify(f"🟣 Закончилось на складе Uzum (FBO): {len(gone)}\n{text}{more}")
    return {"skus": len(rows), "created": created}


class UzumSync:
    def __init__(self, sklad: Sklad, accounts: list[tuple[str, str]], fetch=fetch_account):
        self.sklad, self.env, self.fetch = sklad, accounts, fetch
        self.lock = asyncio.Lock()
        self.tasks: set = set()

    @property
    def accounts(self) -> list[tuple[str, str]]:
        """Those from the server settings and those added inside the program."""
        taken = {name for name, _ in self.env}
        rows = self.sklad.db.q("SELECT name, token FROM uzum_accounts ORDER BY added_at, name")
        return [*self.env, *[(r["name"], r["token"]) for r in rows if r["name"] not in taken]]

    def cabinets(self, user: dict) -> list[dict]:
        """For the screen: names and shops, never the keys."""
        need(user, 3)
        fixed = {name for name, _ in self.env}
        return [{"name": name, "fixed": name in fixed,
                 "shops": json.loads(self.sklad.db.setting(f"shops:{name}", "[]"))} for name, _ in self.accounts]

    async def add_account(self, user: dict, name: str, token: str) -> list[str]:
        """The key is saved only if Uzum accepts it. Returns the names of its shops."""
        need(user, 3)
        name, token = clean(name, 40), (token or "").strip()
        if not name:
            raise SkladError("Напишите название кабинета")
        if len(token) < 20 or len(token) > 300 or not (token.isascii() and token.isprintable()) or " " in token:
            raise SkladError("Это не похоже на ключ API Uzum")
        for other, existing in self.accounts:
            if other == name:
                raise SkladError("Кабинет с таким названием уже есть")
            if existing == token:
                raise SkladError(f"Этот ключ уже добавлен: «{other}»")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
            try:
                shops = await fetch_shops(session, token)
            except UzumError as e:
                raise SkladError(str(e)) from None
        with self.sklad.db.tx():
            self.sklad.db.run("INSERT INTO uzum_accounts(name,token,added_at) VALUES(?,?,?)", name, token, now())
            self.sklad.db.set_setting(f"shops:{name}", json.dumps(shops, ensure_ascii=False))
            self.sklad.event(user["id"], None, f"Добавлен кабинет Uzum «{name}», магазинов: {len(shops)}")
        return shops

    def remove_account(self, user: dict, name: str):
        need(user, 3)
        db = self.sklad.db
        with db.tx():
            if not db.one("SELECT 1 FROM uzum_accounts WHERE name=?", name):
                raise SkladError("Этот кабинет нельзя убрать здесь: он задан в настройках сервера или уже убран")
            db.run("DELETE FROM uzum_accounts WHERE name=?", name)
            db.run("DELETE FROM uzum_skus WHERE account=?", name)
            db.run("DELETE FROM uzum_returns WHERE account=? AND doc_id IS NULL", name)
            db.run("DELETE FROM settings WHERE key IN (?,?)", f"shops:{name}", f"returns_from:{name}")
            db.set_setting("uzum_error", "")
            self.sklad.event(user["id"], None, f"Убран кабинет Uzum «{name}»")

    def kick(self):
        """Load soon, without making the person wait."""
        task = asyncio.create_task(self.run())
        self.tasks.add(task)  # otherwise the task may be thrown away before it finishes
        task.add_done_callback(self.tasks.discard)

    @property
    def enabled(self) -> bool:
        return bool(self.accounts)

    def status(self) -> dict:
        db = self.sklad.db
        return {"enabled": self.enabled, "at": int(db.setting("uzum_at", "0")), "error": db.setting("uzum_error")}

    async def set_fbs(self, user: dict, sku_id, amount) -> int:
        """Change the FBS/DBS quantity of one SKU in the Uzum cabinet. Only on an explicit button press."""
        need(user, 2)
        sku_id, amount = as_int(sku_id, "SKU", 1), as_int(amount, "Количество")
        db = self.sklad.db
        async with self.lock:
            row = db.one("SELECT * FROM uzum_skus WHERE sku_id=?", sku_id)
            token = dict(self.accounts).get(row["account"]) if row else None
            if not row or not token or not row["listed"] or not row["barcode"]:
                raise SkladError("Этот SKU нельзя изменить: он не выставлен по FBS/DBS. Обновите остатки из Uzum")
            item = {"skuId": sku_id, "skuTitle": row["sku_title"], "productTitle": row["product_title"],
                    "barcode": row["barcode"], "amount": amount,
                    "fbsLinked": bool(row["fbs_on"]), "dbsLinked": bool(row["dbs_on"])}
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
                try:
                    await post(session, token, "/v2/fbs/sku/stocks", {"skuAmountList": [item]})
                except UzumError as e:
                    raise SkladError(str(e)) from None
            with db.tx():
                db.run("UPDATE uzum_skus SET fbs=? WHERE sku_id=?", amount, sku_id)
                text = f"Uzum FBS: {row['title']} — было {row['fbs']}, стало {amount}"
                self.sklad.event(user["id"], None, text)
                self.sklad.notify(f"🟣 {text}\nИзменил: {user['name']}")
        return amount

    async def run(self) -> dict:
        """One account failing does not lose the others; its previous numbers stay."""
        async with self.lock:
            total = {"skus": 0, "created": 0}
            errors = []
            loaded = 0
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
                for name, token in self.accounts:
                    try:
                        rows = await self.fetch(session, token)
                        if (name, token) not in self.accounts:  # removed while it was loading
                            continue
                        result = apply(self.sklad, name, rows)
                    except UzumError as e:
                        where = " (из настроек Railway, переменная UZUM_ACCOUNTS)" if (name, token) in self.env else ""
                        errors.append(f"{name}{where}: {e}")
                        continue
                    except Exception:
                        log.exception("sync of %s failed", name)
                        errors.append(f"{name}: не удалось разобрать ответ Uzum")
                        continue
                    total = {k: total[k] + result[k] for k in total}
                    loaded += 1
                    try:
                        shops = await fetch_shops(session, token)
                        self.sklad.db.set_setting(f"shops:{name}", json.dumps(shops, ensure_ascii=False))
                    except Exception:
                        log.warning("shop names of %s not loaded", name)
                    try:  # sales for the reports; stocks stay even if this fails
                        apply_sales(self.sklad, name, await fetch_sales(session, token, sorted({r["shop_id"] for r in rows})))
                    except UzumError as e:
                        errors.append(f"{name}, продажи: {e}")
                    except Exception:
                        log.exception("sales of %s failed", name)
                        errors.append(f"{name}: не удалось загрузить продажи")
                    try:  # separately: a failure here must not spoil the stock numbers
                        known = {r["id"]: r for r in self.sklad.db.q("SELECT * FROM uzum_returns WHERE account=?", name)}
                        apply_returns(self.sklad, name, await fetch_returns(session, token, known))
                    except UzumError as e:
                        errors.append(f"{name}, возвраты: {e}")
                    except Exception:
                        log.exception("returns of %s failed", name)
                        errors.append(f"{name}: не удалось загрузить возвраты")
            if loaded:
                self.sklad.db.set_setting("uzum_at", now())
            self.sklad.db.set_setting("uzum_error", "; ".join(errors))
            return {**total, "errors": errors}

    async def forever(self, minutes: int):
        while True:  # a cabinet may be added at any moment
            try:
                if self.enabled:
                    await self.run()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("uzum sync failed")
            await asyncio.sleep(max(minutes, 10) * 60)
