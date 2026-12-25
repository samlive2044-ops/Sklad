"""Read-only sync of Uzum Market stocks (official Seller OpenAPI). Nothing is ever changed in Uzum.

FBO = goods lying in Uzum warehouses (quantityActive of the product list).
FBS/DBS = one shared quantity of goods in the seller's own warehouse (/v3/fbs/sku/stocks); flags tell the schemes.
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
import json
import logging
from datetime import datetime

import aiohttp

from .core import TZ, VERSION, Sklad, SkladError, as_id, as_int, clean, day, need, need_boss, now, picture, sku_code, today

BASE = "https://api-seller.uzum.uz/api/seller-openapi"
log = logging.getLogger("uzum")


class UzumError(Exception):
    """A message that is safe to show (never contains the token)."""


class Refused(UzumError):
    """403: the key is real, but Uzum does not let it see this one thing."""


class Stocks(list):
    """SKU rows of one account and what could not be read."""

    def __init__(self, rows=(), skipped=(), notes=()):
        super().__init__(rows)
        self.skipped, self.notes = set(skipped), list(notes)


def refused_what(path: str) -> str:
    for part, words in (("/fbs/", "остатки FBS"), ("/invoice", "накладные"), ("/return", "возвраты"),
                        ("/finance/", "продажи"), ("/product/", "товары"), ("/shops", "список магазинов")):
        if part in path:
            return words
    return "данные"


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
                if r.status == 401:
                    raise UzumError("Uzum не принял ключ API (ошибка 401)")
                if r.status == 403:
                    raise Refused(f"Uzum не даёт ключу доступ: {refused_what(path)} (ошибка 403)")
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
    no_fbs = False
    for _ in range(1000):
        try:
            data = unwrap(await get(session, token, "/v3/fbs/sku/stocks", {"size": 100, "skuIdFrom": last}),
                          "skuAmountList")
        except Refused:  # a cabinet that does not sell from its own shelf may be refused here
            no_fbs, seller = True, {}
            break
        items = (data or {}).get("skuAmountList") or []
        for item in items:
            seller[item["skuId"]] = item
        newest = max((i["skuId"] for i in items), default=last)
        if len(items) < 100 or newest <= last:
            break
        last = newest

    rows = []
    skipped, failed, problem = {}, {}, None
    for shop in shops or []:
        try:
            products = await shop_products(session, token, shop["id"], "ru-RU")
        except UzumError as e:  # one closed or failing shop must not hide the others
            skipped[shop["id"]] = clean(shop.get("name") or shop["id"], 80)
            failed[shop["id"]] = "" if isinstance(e, Refused) else str(e)
            problem = e
            continue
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
                        "card_price": int(sku.get("price") or 0), "category": clean(product.get("category"), 120),
                        "sold_all": int(sku.get("quantitySold") or 0), **card_commission(product),
                        # for lost goods and paid storage: what Uzum itself counts for this SKU
                        "returned": int(sku.get("quantityReturned") or 0), "missing": int(sku.get("quantityMissing") or 0),
                        "defected": int(sku.get("quantityDefected") or 0), "pending": int(sku.get("quantityPending") or 0),
                        "paid_amount": int(sku.get("paidStorageAmount") or 0), "paid_price": int(sku.get("paidStoragePriceItem") or 0),
                        "pstorage": int(bool(sku.get("pstorage"))),
                        "uz_title_uz": uzbek.get(sku["skuId"], ("", ""))[0],
                        "variant_uz": uzbek.get(sku["skuId"], ("", ""))[1],
                        "listed": int("amount" in stock), "sku_title": str(stock.get("skuTitle") or ""),
                        "product_title": str(stock.get("productTitle") or ""),
                    })
    if shops and len(skipped) == len(shops):
        raise problem
    notes = [f"магазин «{name}» не обновлён: {failed[i]}" if failed[i]
             else f"магазин «{name}» пропущен, Uzum не даёт к нему доступ (403)" for i, name in skipped.items()]
    if no_fbs and any(r["fbs"] for r in rows):
        notes.append("Uzum не даёт ключу список FBS (403), цифры FBS взяты из карточек товаров")
    return Stocks(rows, skipped, notes)


def _percent(value) -> float:
    try:
        value = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    if 0 < value < 1:  # a share, not percent
        value *= 100
    return round(value, 1) if 0 < value <= 100 else 0.0


def card_commission(product: dict) -> dict:
    """The commission range of the card (percent): Uzum asks the maximum for the price tiers it does not tell."""
    dto = product.get("commissionDto") or {}
    high, low = _percent(dto.get("maxCommission")), _percent(dto.get("minCommission"))
    high = high or _percent(product.get("commission"))
    return {"card_comm": high, "card_comm_min": min(low, high) if low else high}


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
    closed, problem = 0, None
    for shop in shops or []:
        for page in range(3):
            try:
                items = _as_list(await get(session, token, f"/v1/shop/{shop['id']}/return", {"page": page, "size": 50}))
            except Refused as e:
                closed, problem = closed + 1, e
                break
            for r in items:
                status = _status(r.get("status"))
                row = {"id": r["id"], "shop": clean(shop.get("name"), 80), "shop_id": shop["id"], "status": status,
                       "number": clean(r.get("externalNumber") or r["id"], 40), "type": _status(r.get("type")),
                       "created": day(r.get("dateCreated")),
                       "paid_from": day((r.get("paidStorage") or {}).get("startDate")), "items": None}
                before = known.get(r["id"])
                if status != "CANCELED" and (not before or before["status"] != status or before["items"] == "[]") \
                        and not (before and (before["hidden"] or before["doc_id"])):
                    try:
                        detail = await get(session, token, f"/v1/shop/{shop['id']}/return/{r['id']}")
                        detail = detail.get("payload", detail) or {}
                        row["items"] = [{"sku_id": i["skuId"], "qty": int(i.get("amount") or 0),
                                         "title": clean(i.get("skuTitle") or i.get("productTitle") or i["skuId"], 160)}
                                        for i in detail.get("returnItems") or []]
                    except UzumError as e:  # its goods come next time
                        log.warning("goods of return %s not loaded: %s", r["id"], e)
                out.append(row)
            if len(items) < 50:
                break
    if shops and closed == len(shops):
        raise problem
    return out


async def fetch_sales(session, token: str, shop_ids: list, days: int = 60) -> list[dict]:
    """Order items of the last days (the finance list of the official API), newest first."""
    until = now()
    since = until - days * 86400

    def seconds(item):
        date = item.get("date")
        if isinstance(date, str) and date.strip():
            try:
                return datetime.strptime(day(date), "%Y-%m-%d").replace(tzinfo=TZ).timestamp()
            except ValueError:
                return None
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
    kept = []
    for i in items:
        when = seconds(i)
        if when is None or when >= since:
            i["_ts"] = when
            kept.append(i)
    return kept


def apply_sales(sklad: Sklad, account: str, items: list[dict]) -> int:
    """Pieces sold in 30 and in 60 days per SKU; the price, commission and logistics are those of the last 30 days.
    Returns how many pieces could not be matched to a SKU."""
    recent_from = now() - 30 * 86400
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
    sold60: dict[int, int] = {}
    money: dict[int, list] = {}  # sku -> [price total, commission total, logistics total] of the pieces sold
    money60: dict[int, float] = {}  # sku -> what the pieces of 60 days were sold for
    daily: dict[tuple, int] = {}  # (sku, day) -> pieces: the speed is counted from the days the goods were in stock
    lost = 0
    for item in items:
        if str(item.get("status") or "").upper() == "CANCELED":
            continue
        whole = int(item.get("amount") or 0)
        units = max(whole - int(item.get("cancelled") or 0), 0)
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
            sold60[sku] = sold60.get(sku, 0) + units
            if item.get("_ts") is not None:
                key = (sku, datetime.fromtimestamp(item["_ts"], TZ).strftime("%Y-%m-%d"))
                daily[key] = daily.get(key, 0) + units
            money60[sku] = money60.get(sku, 0.0) + float(item.get("sellerPrice") or 0) * units
            if item.get("_ts") is not None and item["_ts"] < recent_from:
                continue  # older than 30 days: counts only for 60
            sold[sku] = sold.get(sku, 0) + units
            share = units / whole if whole else 1  # commission and logistics are totals of the whole line
            m = money.setdefault(sku, [0.0, 0.0, 0.0])
            m[0] += float(item.get("sellerPrice") or 0) * units
            m[1] += float(item.get("commission") or 0) * share
            m[2] += float(item.get("logisticDeliveryFee") or 0) * share
    with db.tx():
        db.run("DELETE FROM sku_days WHERE day<?", day(now() - 150 * 86400))
        db.run("UPDATE sku_days SET sold=0 WHERE day>=? AND sku_id IN (SELECT sku_id FROM uzum_skus WHERE account=?)", day(now() - 59 * 86400), account)
        for (sku_id, date), n in daily.items():
            db.run("INSERT INTO sku_days(sku_id,day,sold) VALUES(?,?,?) ON CONFLICT(sku_id,day) DO UPDATE SET sold=excluded.sold", sku_id, date, n)
        for sku_id in ids:
            n = sold.get(sku_id, 0)
            one = [round(x / n) for x in money.get(sku_id, [0, 0, 0])] if n else [0, 0, 0]
            db.run("UPDATE uzum_skus SET sold30=?, sold60=?, price30=?, comm30=?, log30=?, rev30=?, rev60=? WHERE sku_id=?",
                   n, sold60.get(sku_id, 0), *one, round(money.get(sku_id, [0])[0]), round(money60.get(sku_id, 0)), sku_id)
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
            keep = old or {}  # what only the warehouse knows must survive every load
            db.run("INSERT OR REPLACE INTO uzum_returns(id,account,shop,number,type,status,created,paid_from,items,doc_id,hidden,work,"
                   "shop_id,slot,sort_state,util_doc,act_photo,act_ok,warned) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   r["id"], account, r["shop"], r["number"], r["type"],
                   r["status"], r["created"], r["paid_from"], items, keep.get("doc_id"), hidden,
                   keep.get("work", ""), r.get("shop_id") or keep.get("shop_id") or 0,
                   keep.get("slot") or 0, keep.get("sort_state") or "", keep.get("util_doc"), keep.get("act_photo") or "",
                   keep.get("act_ok") or 0, keep.get("warned") or "")
            if not old and not hidden and r["status"] not in ("CANCELED", "UTILIZED"):
                fresh += 1
                if not first:
                    total = sum(i["qty"] for i in r["items"] or [])
                    paid = f"\nПлатное хранение с {r['paid_from']}" if r["paid_from"] else ""
                    sklad.notify(f"↩️ Uzum: новый возврат №{r['number']} ({r['shop']}), {total} шт{paid}", "return")
        _return_alarms(sklad, account)
        db.set_setting(f"returns_from:{account}", db.setting(f"returns_from:{account}") or now())
    return fresh


def _return_alarms(sklad: Sklad, account: str) -> None:
    """Two warnings, each once: a return is about to go into paid storage, and one we took in is still open at Uzum."""
    db = sklad.db
    if not db.setting("return_alarms_from"):  # the first run after the update: old returns are marked, not announced
        db.run("UPDATE uzum_returns SET warned=COALESCE(warned,'')||' paid open' WHERE COALESCE(warned,'')=''")
        db.set_setting("return_alarms_from", str(now()))
        return
    soon = day(now() + 2 * 86400)
    for r in db.q("SELECT * FROM uzum_returns WHERE account=? AND doc_id IS NULL AND hidden=0 "
                  "AND status NOT IN ('CANCELED','UTILIZED','COMPLETED')", account):
        paid = day(r["paid_from"]) if r["paid_from"] else ""
        if paid and paid <= soon and "paid" not in (r["warned"] or ""):
            sklad.notify(f"⚠️ Срочно забрать возврат №{r['number']} ({r['shop']})\nС {paid} Uzum начнёт брать за хранение.\n"
                         "Старший: выберите дату выдачи и заберите товар.", "return")
            db.run("UPDATE uzum_returns SET warned=? WHERE id=?", (r["warned"] or "") + " paid", r["id"])
    for r in db.q("SELECT r.*, d.created_at taken FROM uzum_returns r JOIN docs d ON d.id=r.doc_id WHERE r.account=? "
                  "AND r.status NOT IN ('COMPLETED','UTILIZED','CANCELED')", account):
        if r["taken"] < now() - 2 * 86400 and "open" not in (r["warned"] or ""):
            sklad.notify(f"❓ Возврат №{r['number']} ({r['shop']}) принят на склад {day(r['taken'])}, "
                         f"но в Uzum он всё ещё не закрыт. Проверьте выдачу в кабинете Uzum.", "return")
            db.run("UPDATE uzum_returns SET warned=? WHERE id=?", (r["warned"] or "") + " open", r["id"])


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


ACCEPTED = {"ACCEPTED", "COMPLETED"}
CANCELED = {"CANCELED", "CANCELLED", "REJECTED", "DELETED"}
STALE_DAYS = 45  # older than this and without a date: its contents are not asked for
INVOICE_PAGES = 60
LINK_DAYS = 14  # an invoice and our shipment of the same goods are this close in time


def shown_number(raw) -> str:
    """The number as the cabinet shows it: the API's 13 digits without the last (check) one."""
    text = str(raw or "")
    if len(text) < 13 or not text.isdigit():
        return text
    cut = len(text) - len(text[1:].lstrip("0")) if text.startswith("10") else 0
    return text[cut:-1]


def seconds(moment) -> int | None:
    """A date of the official API: a date-time string by its description, a number of (milli)seconds in places."""
    text = str(moment if moment is not None else "").strip()
    if not text:
        return None
    try:
        stamp = float(text)
    except ValueError:
        try:
            found = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        return int((found if found.tzinfo else found.replace(tzinfo=TZ)).timestamp())
    return int(stamp / 1000 if stamp > 10**11 else stamp) if 0 < stamp < 10**14 else None


def parse_invoice(r: dict, shop: dict) -> dict:
    state = r.get("invoiceStatus") or {}
    value = str(state.get("value") or r.get("status") or "").upper()
    canceled = value in CANCELED
    reserved = r.get("timeSlotReservation") or {}
    moment = reserved.get("timeFrom") or ((reserved.get("timeSlots") or [{}])[0] or {}).get("timeFrom")
    slot = None  # Uzum said nothing: what we knew stays
    if str(reserved.get("status") or "").upper() == "CANCELED":
        slot = 0  # the booked date was given up
    else:
        slot = seconds(moment)
    raw = json.dumps(r.get("timeSlotReservation"), ensure_ascii=False)[:400]  # shown when nothing is found
    return {"raw": raw, "slot": slot, "stock": clean((r.get("stock") or {}).get("title"), 120), "id": r["id"], "shop_id": shop["id"], "shop": clean(shop.get("name"), 80),
            "number": clean(shown_number(r.get("invoiceNumber") or r["id"]), 40), "status": value,
            "status_text": clean(state.get("text") or value, 80), "created": day(r.get("dateCreated")),
            "accepted_at": day(r.get("dateAccepted")), "total": int(r.get("totalToStock") or 0),
            "accepted": int(r.get("totalAccepted") or 0),
            "done": int(canceled or value in ACCEPTED or bool(r.get("dateAccepted"))), "canceled": int(canceled),
            "items": None}


def invoice_items(products) -> list[dict]:
    out = []
    for p in _as_list(products):
        for sku in p.get("skuForInvoiceDtoList") or [p]:
            out.append({"sku_id": sku.get("id") if p.get("skuForInvoiceDtoList") else sku.get("skuId"),
                        "title": clean(sku.get("skuTitle") or p.get("productTitle") or "", 160),
                        "qty": int(sku.get("quantityToStock") or 0), "accepted": int(sku.get("quantityAccepted") or 0)})
    return out


async def shop_invoices(session, token: str, shop_id) -> list:
    """All invoices of a shop. One page is not enough: the upcoming ones may be far from the first page."""
    out, seen = [], set()
    old = day(now() - 120 * 86400)
    for page in range(INVOICE_PAGES):
        items = _as_list(await get(session, token, f"/v1/shop/{shop_id}/invoice", {"page": page, "size": 50}))
        fresh = [r for r in items if r.get("id") not in seen]
        seen.update(r.get("id") for r in fresh)
        out += fresh
        if len(items) < 50 or not fresh:
            break
        dates = [day(r.get("dateCreated")) for r in items]
        if all(dates) and dates[0] >= dates[-1] and dates[0] < old:
            break  # newest first, and this whole page is history already
    return out


async def fetch_invoices(session, token: str, known: dict) -> list[dict]:
    """Supply invoices of all shops. Contents are asked only for new or changed ones that will be shown."""
    shops = await get(session, token, "/v1/shops")
    if isinstance(shops, dict):
        shops = shops.get("payload") or shops.get("shops") or []
    out = []
    old_date = day(now() - 60 * 86400)
    stale = day(now() - STALE_DAYS * 86400)
    closed, problem, notes = 0, None, []
    unread = no_goods = 0
    for shop in shops or []:
        try:
            data = await shop_invoices(session, token, shop["id"])
        except UzumError as e:
            closed, problem = closed + 1, e
            if not isinstance(e, Refused):
                notes.append(f"накладные магазина «{clean(shop.get('name'), 80)}»: {e}")
            continue
        for r in data:
            try:
                row = parse_invoice(r, shop)
            except (KeyError, TypeError, ValueError, AttributeError):
                log.exception("an invoice could not be read")
                unread += 1
                continue
            before = known.get(row["id"])
            if not before and row["done"] and (row["accepted_at"] or row["created"]) < old_date:
                continue  # old history is not needed
            changed = not before or before["items"] == "[]" or any(before[k] != row[k]
                                                                   for k in ("status", "total", "accepted", "done"))
            # an old invoice nobody is going to see: its contents are not worth a request
            hidden = not row["done"] and row["created"] and row["created"] < stale and date_passed(row)
            hidden = hidden or (row["done"] and not before and row["created"] < stale)
            if changed and not row["canceled"] and not hidden:
                try:
                    row["items"] = invoice_items(await get(session, token, f"/v1/shop/{shop['id']}/invoice/products",
                                                           {"invoiceId": row["id"]}))
                except UzumError as e:  # the invoice and its date are still shown, its goods come next time
                    no_goods += 1
                    log.warning("goods of invoice %s not loaded: %s", row["id"], e)
            out.append(row)
    if shops and closed == len(shops):
        raise problem
    if unread:
        notes.append(f"не удалось прочитать накладных: {unread}")
    if no_goods:
        notes.append(f"не загружен состав накладных: {no_goods}, повторим при следующем обновлении")
    return Stocks(out, notes=notes)


def accepting(row: dict) -> bool:
    """The warehouse has started to count the goods."""
    text = f"{row['status_text']} {row['status']}".lower().replace("ё", "е")
    if not row["accepted"] and any(w in text for w in ("ожида", "wait", "kutil")):
        return False
    return not row["done"] and (row["accepted"] > 0 or any(w in text for w in ("приемк", "accept", "receiv"))
                                or ("qabul" in text and "jarayon" in text)
                                or ("прием" in text and any(w in text for w in ("процесс", "идет", "на при"))))


def invoice_state(row: dict) -> str:
    if row["canceled"]:
        return "canceled"
    if row["done"]:
        return "short" if row["accepted"] < row["total"] else "done"
    return "accepting" if accepting(row) else "waiting"


def date_passed(row) -> bool:
    """Uzum has not started on the goods and there is no date ahead: the supply is not shown."""
    if invoice_state(row) != "waiting":
        return False
    return not row["slot"] or day(row["slot"]) < today()


def invoice_facts(sklad: Sklad) -> dict:
    """Why the list is what it is: how many invoices have a date, and what Uzum sent for the newest ones."""
    rows = sklad.db.q("SELECT * FROM uzum_invoices ORDER BY created DESC, id DESC")
    facts = {"version": VERSION, "total": len(rows), "ahead": 0, "passed": 0, "nodate": 0, "other": 0}
    newest = []
    for r in rows:
        if invoice_state(r) != "waiting":
            facts["other"] += 1
            continue
        facts["nodate" if not r["slot"] else "passed" if day(r["slot"]) < today() else "ahead"] += 1
        if len(newest) < 5:
            newest.append({"number": r["number"], "account": r["account"], "shop": r["shop"],
                           "created": r["created"], "status": r["status_text"], "raw": r["raw"] or ""})
    return facts | {"newest": newest}


def box_places(db, pids=None) -> dict:
    """Where the goods lie: «№12 (A-3) 30 шт» per product, the fullest box first."""
    wanted = {p for p in (pids or []) if p}
    out: dict = {}
    for r in db.q("SELECT i.product_id, b.id, b.place, i.qty FROM box_items i JOIN boxes b ON b.id=i.box_id "
                  "WHERE i.qty>0 ORDER BY i.product_id, i.qty DESC"):
        if pids is None or r["product_id"] in wanted:
            out.setdefault(r["product_id"], []).append(f"№{r['id']}" + (f" ({r['place']})" if r["place"] else "") + f" {r['qty']} шт")
    return {k: ", ".join(v[:6]) + (f" и ещё {len(v) - 6}" if len(v) > 6 else "") for k, v in out.items()}


def inv_title(inv) -> str:
    """«Магазин · №накладной · дата»: the first line of every message about an invoice."""
    if inv.get("slot"):
        when = datetime.fromtimestamp(inv["slot"], TZ).strftime("%d.%m.%Y")
    else:
        when = ".".join(reversed(str(inv.get("created") or "").split("-")))
    return " · ".join(x for x in (inv.get("shop") or "", f"№{inv.get('number') or '?'}", when) if x)


def shortages(sklad: Sklad, user: dict) -> list[dict]:
    """Invoices Uzum accepted short: a task until the reason is written and somebody responsible closes it."""
    need(user, 1)
    db = sklad.db
    names = {r["sku_id"]: sku_code(r) or r["title"] for r in db.q("SELECT sku_id, title, sku_title, uz_sku FROM uzum_skus")}
    out = []
    for r in db.q("SELECT * FROM uzum_invoices WHERE short_state=1 ORDER BY accepted_at DESC, id DESC"):
        items = [{"name": names.get(i["sku_id"]) or i["title"], "qty": i["qty"], "accepted": i["accepted"]}
                 for i in json.loads(r["items"] or "[]") if i["accepted"] < i["qty"]]
        out.append({"id": r["id"], "title": inv_title(r), "account": r["account"], "shop": r["shop"], "number": r["number"],
                    "total": r["total"], "accepted": r["accepted"], "doc_id": r["doc_id"], "off": bool(r["doc_id"]), "note": r["short_note"] or "", "items": items})
    return out


def explain_shortage(sklad: Sklad, user: dict, inv_id, note) -> dict:
    """Any employee writes why pieces are missing. The task stays open until it is closed."""
    need(user, 1)
    db, note = sklad.db, clean(note, 300)
    if len(note) < 3:
        raise SkladError("Напишите причину недосдачи")
    with db.tx():
        r = db.one("SELECT * FROM uzum_invoices WHERE id=? AND short_state=1", as_id(inv_id, "Накладная"))
        if not r:
            raise SkladError("Это задание уже закрыто")
        db.run("UPDATE uzum_invoices SET short_note=? WHERE id=?", f"{user['name']}: {note}", r["id"])
        sklad.event(user["id"], r["doc_id"], f"Причина недосдачи по накладной №{r['number']}: {note}")
        sklad.notify(f"💬 Причина недосдачи\n{inv_title(r)}\n{user['name']}: {note}\nЗадание закроет менеджер, старший или владелец.", "task")
    return {"ok": True}


def close_shortage(sklad: Sklad, user: dict, inv_id, note, how: str = "") -> dict:
    """how: «found» — the pieces never left us and go back to the shelf; «lost» — Uzum lost them, they go to «Потеряшки»."""
    need(user, 2)
    db = sklad.db
    with db.tx():
        r = db.one("SELECT * FROM uzum_invoices WHERE id=? AND short_state=1", as_id(inv_id, "Накладная"))
        if not r:
            raise SkladError("Это задание уже закрыто")
        note = clean(note, 300) or r["short_note"] or ""
        if len(note) < 3:
            raise SkladError("Сначала напишите причину: без неё задание не закрывается")
        if how not in ("found", "lost"):
            raise SkladError("Выберите: «Нашли у себя» или «Потерялось у Uzum»")
        db.run("UPDATE uzum_invoices SET short_state=2, short_note=?, short_how=? WHERE id=?", note, how, r["id"])
        back = ""
        if how == "found":
            products = {x["sku_id"]: x["product_id"] for x in db.q("SELECT sku_id, product_id FROM uzum_skus")}
            lines: dict[int, int] = {}
            for i in json.loads(r["items"] or "[]"):
                if i["accepted"] < i["qty"] and products.get(i["sku_id"]):
                    lines[products[i["sku_id"]]] = lines.get(products[i["sku_id"]], 0) + i["qty"] - i["accepted"]
            home = db.one("SELECT warehouse_id FROM docs WHERE id=?", r["doc_id"]) if r["doc_id"] else None
            if home and lines:  # only what was written off can come back
                sklad.create_doc(user, {"type": "return", "warehouse_id": home["warehouse_id"], "client_key": f"found-{r['id']}",
                                        "comment": f"Нашли у себя: недосдача по накладной №{r['number']}",
                                        "lines": [{"product_id": pid, "qty": n} for pid, n in lines.items()]})
                back = f"\nВернулось на наш склад: {sum(lines.values())} шт"
            else:
                back = "\nСо склада этот товар не списывался, остатки не изменены"
        sklad.event(user["id"], r["doc_id"], f"Недосдача по накладной №{r['number']} разобрана ({'нашли у себя' if how == 'found' else 'потерялось у Uzum'}): {note}")
        sklad.notify(f"✅ Недосдача разобрана\n{inv_title(r)}\n{'🏠 Нашли у себя' if how == 'found' else '🕳 Потерялось у Uzum'}\nПричина: {note}{back}\n"
                     f"Закрыл: {user['name']}", "task")
    return {"ok": True}


def lost_goods(sklad: Sklad, user: dict) -> list[dict]:
    """Goods that should be at Uzum but are not: accepted by invoices − sold + returned by buyers − handed back to us,
    against what Uzum shows now (on sale + waiting + defect). With the invoices as proof for a claim to Uzum."""
    need(user, 2)
    db = sklad.db
    accepted: dict = {}
    proof: dict = {}
    for inv in db.q("SELECT number, shop, created, accepted_at, items FROM uzum_invoices WHERE done=1 AND canceled=0 ORDER BY id"):
        for i in json.loads(inv["items"] or "[]"):
            accepted[i["sku_id"]] = accepted.get(i["sku_id"], 0) + i["accepted"]
            proof.setdefault(i["sku_id"], []).append(
                f"№{inv['number']} · {inv['accepted_at'] or inv['created']} · план {i['qty']}, принято {i['accepted']}")
    short: dict = {}  # Uzum took fewer than we sent, and we are sure they are not here
    for inv in db.q("SELECT number, items FROM uzum_invoices WHERE short_how='lost'"):
        for i in json.loads(inv["items"] or "[]"):
            if i["accepted"] < i["qty"]:
                short[i["sku_id"]] = short.get(i["sku_id"], 0) + i["qty"] - i["accepted"]
    back: dict = {}
    for r in db.q("SELECT items FROM uzum_returns WHERE status='COMPLETED' OR doc_id IS NOT NULL"):
        for i in json.loads(r["items"] or "[]"):
            back[i["sku_id"]] = back.get(i["sku_id"], 0) + i["qty"]
    out = []
    for s in db.q("SELECT * FROM uzum_skus"):
        got = accepted.get(s["sku_id"], 0)
        if not got and not s["missing"] and not short.get(s["sku_id"]):
            continue
        expected = got - (s["sold_all"] or 0) + (s["returned"] or 0) - back.get(s["sku_id"], 0)
        there = (s["fbo"] or 0) + (s["pending"] or 0) + (s["defected"] or 0)
        gap = max(expected - there, 0, s["missing"] or 0) + short.get(s["sku_id"], 0)
        if gap <= 0:
            continue
        out.append({"sku_id": s["sku_id"], "account": s["account"], "shop": s["shop"] or "", "card": s["uz_title"] or "",
                    "name": sku_code(s) or s["title"], "accepted": got, "sold": s["sold_all"] or 0, "returned": s["returned"] or 0,
                    "back": back.get(s["sku_id"], 0), "fbo": s["fbo"] or 0, "pending": s["pending"] or 0,
                    "defected": s["defected"] or 0, "missing": s["missing"] or 0, "short": short.get(s["sku_id"], 0), "gap": gap,
                    "price": s["card_price"] or 0, "proof": proof.get(s["sku_id"], [])[-12:]})
    out.sort(key=lambda x: (x["shop"], -x["gap"]))
    return out


def paid_storage(sklad: Sklad, user: dict) -> list[dict]:
    """SKUs Uzum keeps in paid storage, the dearest first."""
    need(user, 2)
    out = []
    for s in sklad.db.q("SELECT * FROM uzum_skus WHERE pstorage=1 OR paid_amount>0 ORDER BY paid_amount DESC, fbo DESC"):
        day_cost = s["paid_amount"] or 0  # Uzum gives the sum of one day for all pieces of the SKU
        out.append({"sku_id": s["sku_id"], "account": s["account"], "shop": s["shop"] or "", "card": s["uz_title"] or "",
                    "name": sku_code(s) or s["title"], "fbo": s["fbo"] or 0, "sold30": s["sold30"] or 0,
                    "amount": s["paid_amount"] or 0, "price": s["paid_price"] or 0, "day": day_cost, "month": day_cost * 30})
    return out


def invoice_list(sklad: Sklad, user: dict, limit: int = 300) -> list[dict]:
    """Supply invoices with the goods inside, newest first. Those without a date ahead are left out."""
    need(user, 1)
    db = sklad.db
    skus = {r["sku_id"]: r for r in db.q("SELECT sku_id, title, sku_title, uz_sku, barcode, image, product_id FROM uzum_skus")}
    from .trips import stages
    places, where = box_places(db), stages(sklad)
    per_box = {r["id"]: r["per_box"] for r in db.q("SELECT id, per_box FROM products WHERE per_box>0")}
    out, finished = [], 0
    for r in db.q("SELECT * FROM uzum_invoices ORDER BY created DESC, id DESC"):
        if date_passed(r):
            continue
        if invoice_state(r) not in ("waiting", "accepting"):  # the limit is for history, never for what is ahead
            if finished >= limit:
                continue
            finished += 1
        items = []
        for i in json.loads(r["items"] or "[]"):
            sku = skus.get(i["sku_id"], {})
            items.append({"name": (sku_code(sku) if sku else "") or sku.get("title") or i["title"],
                          "title": sku.get("title") or i["title"],
                          "barcode": sku.get("barcode") or "", "image": picture(sku.get("image")),
                          "qty": i["qty"], "accepted": i["accepted"], "sku_id": i["sku_id"],
                          "boxes": places.get(sku.get("product_id")) or "",
                          "product_id": sku.get("product_id"), "per_box": per_box.get(sku.get("product_id")) or 0})
        note = db.one("SELECT comment FROM docs WHERE id=?", r["doc_id"]) if r["doc_id"] else None
        out.append({k: r[k] for k in ("id", "account", "shop", "number", "status_text", "created", "accepted_at",
                                      "total", "accepted", "doc_id", "shop_id", "slot", "stock")}
                   | {"state": invoice_state(r), "items": items, "doc_note": (note or {}).get("comment") or "",
                      "title": inv_title(r), "made_by": r["made_by"] or "", "auto": r["auto"] or 0, "off": r["off"], "less": r["less"],
                      "batch_id": r["batch_id"], "short_open": r["short_state"] == 1, "decided": r["burn"] == "wait", "where": where.get(r["id"])})
    return out


def _days_apart(first: str, second: str) -> int:
    try:
        return abs((datetime.strptime(first, "%Y-%m-%d") - datetime.strptime(second, "%Y-%m-%d")).days)
    except ValueError:
        return 0  # Uzum gave no date: do not refuse because of it


def _link_invoice(sklad: Sklad, inv: dict, products: dict) -> int | None:
    """Our shipment this invoice belongs to: the oldest waiting one with the same goods that still lacks them."""
    db = sklad.db
    sent = {}
    for item in json.loads(inv["items"] or "[]"):
        pid = products.get(item["sku_id"])
        if pid:
            sent[pid] = sent.get(pid, 0) + item["qty"]
    if not sent:
        return None
    for d in db.q("SELECT id, created_at FROM docs WHERE type='ship' AND channel='uzum' AND status='sent' ORDER BY id"):
        created = day(d["created_at"])
        if inv["created"] and _days_apart(created, inv["created"]) > LINK_DAYS:
            continue
        if inv["done"] and inv["accepted_at"] and inv["accepted_at"] < created:
            continue  # accepted before these goods left us: another delivery
        ours = {r["product_id"]: r["qty"] for r in db.q("SELECT product_id, qty FROM doc_lines WHERE doc_id=?", d["id"])}
        common = set(ours) & set(sent)
        # most of the invoice is ours, or all of our shipment is in it (a shipment may be a part of a big invoice)
        if not common or (len(common) * 2 < len(sent) and common != set(ours)):
            continue
        covered: dict = {}
        for other in db.q("SELECT items FROM uzum_invoices WHERE doc_id=?", d["id"]):
            for item in json.loads(other["items"] or "[]"):
                pid = products.get(item["sku_id"])
                covered[pid] = covered.get(pid, 0) + item["qty"]
        if any(covered.get(pid, 0) < ours[pid] for pid in common):
            return d["id"]
    return None


def _settle(sklad: Sklad, inv: dict, products: dict) -> int | None:
    """Uzum has begun to accept this invoice (made here or in the cabinet): the goods left our shelf, the whole number once.
    Not done if the shelf was counted after the trip (the count already knows); never below zero: then it becomes a task."""
    db = sklad.db
    lines: dict[int, int] = {}
    for i in json.loads(inv["items"] or "[]"):
        lines[products.get(i["sku_id"])] = lines.get(products.get(i["sku_id"]), 0) + i["qty"]
    lines = {pid: qty for pid, qty in lines.items() if qty}
    if not lines or None in lines:
        return None  # the goods inside are not loaded yet: tried again with the next update
    marks = ",".join("?" * len(lines))
    if inv["slot"] and db.one(f"SELECT 1 FROM docs d JOIN doc_lines l ON l.doc_id=d.id WHERE d.type='count' AND d.status='done' "
                              f"AND d.updated_at>=? AND l.product_id IN ({marks})", inv["slot"], *lines):
        db.run("UPDATE uzum_invoices SET off=2 WHERE id=?", inv["id"])
        return None
    for w in sklad.warehouses():
        have = {pid: max(sklad.balance(pid, w["id"]) - sklad.reserved(pid, w["id"]), 0) for pid in lines}
        lack = sum(max(qty - have[pid], 0) for pid, qty in lines.items())
        if lack > (inv["less"] or 0):  # «везём сколько есть» was agreed for that many pieces
            continue
        sent = {pid: min(qty, have[pid]) for pid, qty in lines.items() if min(qty, have[pid])}
        if not sent:
            continue
        robot = {"id": None, "name": "Система", "role": "owner", "active": 1}
        doc = sklad.create_doc(robot, {"type": "ship", "warehouse_id": w["id"], "channel": "uzum", "sent": True,
                                       "comment": f"Накладная №{inv['number']}", "client_key": f"inv-{inv['id']}",
                                       "lines": [{"product_id": pid, "qty": qty} for pid, qty in sent.items()]})["id"]
        db.run("UPDATE uzum_invoices SET doc_id=?, off=1 WHERE id=?", doc, inv["id"])
        return doc
    if inv["off"] != 3:
        db.run("UPDATE uzum_invoices SET off=3 WHERE id=?", inv["id"])
        names = {pid: sklad.product(pid)["name"] for pid in lines}
        sklad.notify(f"📋 Не списано со склада\n{inv_title(inv)}\nUzum уже принимает товар, а у нас его меньше:\n" +
                     "\n".join(f"• {names[pid]}: в накладной {qty}, на складе {sklad.total_good(pid)}" for pid, qty in list(lines.items())[:10]) +
                     "\nВнесите приход или пересчитайте товар, программа спишет сама.", "task", mention=True)
    return None


def unsettled(sklad: Sklad, user: dict) -> list[dict]:
    """Invoices Uzum is taking or took, but our shelf did not hold the goods: a task until the numbers are put right."""
    need(user, 1)
    out = []
    for r in sklad.db.q("SELECT * FROM uzum_invoices WHERE off=3 AND doc_id IS NULL AND canceled=0 ORDER BY slot DESC, id DESC LIMIT 100"):
        items = [{"name": i["title"], "qty": i["qty"]} for i in json.loads(r["items"] or "[]")]
        out.append({"id": r["id"], "title": inv_title(r), "shop": r["shop"], "total": r["total"], "items": items})
    return out


def settle_drop(sklad: Sklad, user: dict, inv_id) -> dict:
    """The owner or the manager knows the shelf is right as it is: nothing will be written off for this invoice."""
    need_boss(user)
    r = sklad.db.one("SELECT * FROM uzum_invoices WHERE id=? AND off=3 AND doc_id IS NULL", as_id(inv_id, "Накладная"))
    if not r:
        raise SkladError("Это задание уже закрыто")
    sklad.db.run("UPDATE uzum_invoices SET off=2 WHERE id=?", r["id"])
    sklad.event(user["id"], None, f"Накладная №{r['number']}: решили не списывать, остаток верный")
    return {"ok": True}


def _close_shipment(sklad: Sklad, doc_id: int, products: dict) -> bool:
    """Everything we sent is in invoices and all of them are accepted: the task closes by itself."""
    db = sklad.db
    if not db.one("SELECT 1 FROM docs WHERE id=? AND status='sent'", doc_id):
        return False
    linked = db.q("SELECT items, done FROM uzum_invoices WHERE doc_id=?", doc_id)
    seen = {products.get(i["sku_id"]) for r in linked for i in json.loads(r["items"] or "[]")}
    ours = {r["product_id"] for r in db.q("SELECT product_id FROM doc_lines WHERE doc_id=?", doc_id)}
    if not linked or not all(r["done"] for r in linked) or not ours <= seen:
        return False
    db.run("UPDATE docs SET status='done', updated_at=? WHERE id=?", now(), doc_id)
    sklad.event(None, doc_id, f"Отгрузка №{doc_id}: принята Uzum")
    return True


def _plan_fact(sklad: Sklad, inv: dict, closed: bool) -> str:
    db = sklad.db
    short = inv["total"] - inv["accepted"]
    head = (f"⚠️ Uzum принял не всё: не хватает {short} шт" if short > 0 else "✅ Uzum принял накладную")
    lines = [inv_title(inv), head, f"Накладная №{inv['number']}", f"ИП: {inv['account']}", f"Магазин: {inv['shop']}"]
    if inv["doc_id"]:
        d = db.one("SELECT comment FROM docs WHERE id=?", inv["doc_id"])
        lines.append(f"Отгрузка со склада №{inv['doc_id']}" + (f" · {d['comment']}" if d and d["comment"] else ""))
    else:
        lines.append("⚠️ Этой отгрузки нет в программе: товар со склада не списан")
    lines += [f"План: {inv['total']} шт", f"Факт: {inv['accepted']} шт", f"Разница: {inv['accepted'] - inv['total']:+d} шт"]
    names = {r["sku_id"]: r["title"] for r in db.q("SELECT sku_id, title FROM uzum_skus")}
    items = json.loads(inv["items"] or "[]")
    for i in items[:30]:
        mark = "✅" if i["accepted"] >= i["qty"] else "⚠️"
        lines.append(f"{mark} {names.get(i['sku_id']) or i['title']}: {i['qty']} → {i['accepted']}")
    if len(items) > 30:
        lines.append(f"…и ещё {len(items) - 30}")
    if closed:
        ours = db.one("SELECT COALESCE(SUM(qty),0) n FROM doc_lines WHERE doc_id=?", inv["doc_id"])["n"]
        theirs = db.one("SELECT COALESCE(SUM(total),0) n FROM uzum_invoices WHERE doc_id=?", inv["doc_id"])["n"]
        if ours != theirs:
            lines.append(f"Со склада списано {ours} шт, в накладных Uzum {theirs} шт")
        lines.append(f"Отгрузка №{inv['doc_id']} закрыта")
    return "\n".join(lines)


def _where_text(db, items: list, products: dict) -> str:
    """For the group: which boxes hold the goods of a new invoice."""
    if not items:
        return ""
    names = {r["sku_id"]: sku_code(r) or r["title"] for r in db.q("SELECT sku_id, title, sku_title, uz_sku FROM uzum_skus")}
    places = box_places(db, [products.get(i["sku_id"]) for i in items])
    lines = [f"• {names.get(i['sku_id']) or i['title']}: {i['qty']} шт — {places.get(products.get(i['sku_id'])) or 'в коробках нет'}"
             for i in items[:20]]
    if len(items) > 20:
        lines.append(f"…и ещё {len(items) - 20}")
    return "\nГде лежит:\n" + "\n".join(lines)


def apply_invoices(sklad: Sklad, account: str, rows: list[dict]) -> None:
    """Remember invoices, tie them to our shipments and tell the team when Uzum starts and finishes accepting."""
    db = sklad.db
    with db.tx():
        first = not db.setting(f"invoices_from:{account}")
        products = {r["sku_id"]: r["product_id"] for r in db.q("SELECT sku_id, product_id FROM uzum_skus")}
        for r in rows:
            old = db.one("SELECT * FROM uzum_invoices WHERE id=?", r["id"])
            # the same supply remembered at the moment it was created here, under another id
            twin = db.one("SELECT * FROM uzum_invoices WHERE shop_id=? AND number=? AND number<>'' AND id<>?",
                          r["shop_id"], r["number"], r["id"])
            if twin and not old:
                db.run("DELETE FROM uzum_invoices WHERE id=?", twin["id"])
                old = twin
            items = json.dumps(r["items"], ensure_ascii=False) if r["items"] is not None else (old or {}).get("items", "[]")
            # finished before the program ever looked: only remembered
            recent = not r["created"] or r["created"] >= day(now() - 3 * 86400)
            announced = old["announced"] if old else ("old" if r["done"] and (first or not recent) else "")
            act = (old or {}).get("act_state") or 0
            if not old and not first and recent and not r["done"] and not r["canceled"] and not accepting(r):
                sklad.notify(f"🧾 {inv_title(r)}\nНовая накладная в Uzum\nНакладная №{r['number']}\nИП: {account}\n"
                             f"Магазин: {r['shop']}\nВ накладной: {r['total']} шт" + _where_text(db, r["items"] or [], products), "invoice")
                announced, act = "new", 1  # its act goes to the group
            db.run("INSERT OR REPLACE INTO uzum_invoices(id,account,shop_id,shop,number,status,status_text,created,"
                   "accepted_at,total,accepted,items,done,canceled,doc_id,announced,slot,stock,raw,act_state,act_tries,act_at,"
                   "short_state,short_note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   r["id"], account, r["shop_id"], r["shop"], r["number"], r["status"], r["status_text"], r["created"],
                   r["accepted_at"], r["total"], r["accepted"], items, r["done"], r["canceled"],
                   (old or {}).get("doc_id"), announced, r["slot"] if r.get("slot") is not None else (old or {}).get("slot") or 0,
                   r.get("stock") or (old or {}).get("stock") or "", r.get("raw") or (old or {}).get("raw") or "",
                   act, (old or {}).get("act_tries") or 0, (old or {}).get("act_at") or 0,
                   (old or {}).get("short_state") or 0, (old or {}).get("short_note") or "")
            if old:
                db.run("UPDATE uzum_invoices SET made_by=?, auto=?, burn=?, burn_day=?, off=?, batch_id=?, less=?, short_how=? WHERE id=?",
                       old["made_by"] or "", old["auto"] or 0, old["burn"] or "", old["burn_day"] or "", old["off"] or 0, old["batch_id"],
                       old["less"] or 0, old["short_how"] or "", r["id"])
            elif first and (accepting(r) or r["done"]):  # its goods left before the program knew this cabinet
                db.run("UPDATE uzum_invoices SET off=1 WHERE id=?", r["id"])

        products = {r["sku_id"]: r["product_id"] for r in db.q("SELECT sku_id, product_id FROM uzum_skus")}  # new SKU may be in
        for inv in db.q("SELECT * FROM uzum_invoices WHERE account=? AND doc_id IS NULL AND canceled=0 "
                        "AND announced<>'old' ORDER BY id", account):
            doc_id = _link_invoice(sklad, inv, products)
            if doc_id:
                db.run("UPDATE uzum_invoices SET doc_id=? WHERE id=?", doc_id, inv["id"])

        for inv in db.q("SELECT * FROM uzum_invoices WHERE account=? AND announced<>'old' ORDER BY id", account):
            if (inv["done"] or accepting(inv)) and not inv["doc_id"] and not inv["canceled"] and inv["off"] in (0, 3):
                inv["doc_id"] = _settle(sklad, inv, products)
            closed = bool(inv["doc_id"] and inv["done"]) and _close_shipment(sklad, inv["doc_id"], products)
            if inv["announced"] == "done":
                continue
            if inv["canceled"]:
                if inv["doc_id"]:
                    sklad.notify(f"❌ Uzum: накладная №{inv['number']} отменена ({inv['shop']})\n"
                                 f"Отгрузка №{inv['doc_id']} снова без накладной", "invoice")
                    db.run("UPDATE uzum_invoices SET doc_id=NULL WHERE id=?", inv["id"])
                mark = "done"
            elif inv["done"]:
                sklad.notify(_plan_fact(sklad, inv, closed), "accept")
                if inv["accepted"] < inv["total"] - (inv["less"] or 0) and not inv["short_state"]:  # a task for the manager
                    db.run("UPDATE uzum_invoices SET short_state=1 WHERE id=?", inv["id"])
                    sklad.notify(f"📋 Задание «Недосдача»\n{inv_title(inv)}\nUzum принял {inv['accepted']} из {inv['total']} шт.\n"
                                 "Напишите причину. Задание висит, пока его не закроют: Накладные → Недосдача.", "task", mention=True,
                                 buttons=[[{"text": "💬 Написать причину", "start": f"short_{inv['id']}"}]])
                mark = "done"
            elif accepting(inv) and inv["announced"] != "accepting":
                sklad.notify(f"📥 {inv_title(inv)}\nUzum начал приёмку\nНакладная №{inv['number']}\nИП: {account}\nМагазин: {inv['shop']}\n"
                             f"В накладной: {inv['total']} шт", "accept")
                mark = "accepting"
            else:
                continue
            db.run("UPDATE uzum_invoices SET announced=? WHERE id=?", mark, inv["id"])
        db.set_setting(f"invoices_from:{account}", db.setting(f"invoices_from:{account}") or now())


def apply(sklad: Sklad, account: str, rows: list[dict]) -> dict:
    """Store one account's stocks. Our own warehouse balances are not touched."""
    db = sklad.db
    created = 0
    gone = []
    with db.tx():
        old = {r["sku_id"]: r for r in db.q("SELECT * FROM uzum_skus WHERE account=?", account)}
        if not rows and any(r["shop_id"] not in getattr(rows, "skipped", ()) for r in old.values()):
            raise UzumError("Uzum прислал пустой список товаров, прежние остатки оставлены")
        for row in rows:
            before = old.pop(row["sku_id"], None) or db.one("SELECT * FROM uzum_skus WHERE sku_id=?", row["sku_id"])
            pid = before["product_id"] if before else None
            if not pid:
                pid, new = _product_for(sklad, row)
                created += new
            if before and before["fbo"] > 0 and row["fbo"] == 0:
                gone.append(_gone_line(row["title"], before, row.get("sold_all")))
            if pid and before and before["title"] != row["title"]:
                db.run("UPDATE products SET name=? WHERE id=? AND name=?", row["title"], pid, before["title"])
            if pid and row["cost"]:
                db.run("UPDATE products SET cost=? WHERE id=? AND cost=0", row["cost"], pid)
            db.run("INSERT OR REPLACE INTO uzum_skus(sku_id,account,shop_id,shop,title,fbo,fbs,fbs_on,dbs_on,product_id,"
                   "updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   row["sku_id"], account, row["shop_id"], row["shop"], row["title"], row["fbo"], row["fbs"],
                   int(row["fbs_on"]), int(row["dbs_on"]), pid, now())
            db.run("INSERT INTO sku_days(sku_id,day,fbo) VALUES(?,?,?) ON CONFLICT(sku_id,day) DO UPDATE SET fbo=MAX(COALESCE(fbo,0),excluded.fbo)",
                   row["sku_id"], today(), row["fbo"] or 0)
            image = row.get("image", "")
            db.run("UPDATE uzum_skus SET image=?, barcode=?, sku_title=?, product_title=?, listed=?, uz_product=?, "
                   "uz_sku=?, sold30=?, sold60=?, price30=?, comm30=?, log30=?, rev30=?, rev60=? WHERE sku_id=?", picture(image),
                   row["barcode"], row.get("sku_title", ""), row.get("product_title", ""), row.get("listed", 0),
                   row.get("uz_product"), row.get("uz_sku", ""), (before or {}).get("sold30"),
                   (before or {}).get("sold60") or 0, (before or {}).get("price30") or 0,
                   (before or {}).get("comm30") or 0, (before or {}).get("log30") or 0,
                   (before or {}).get("rev30") or 0, (before or {}).get("rev60") or 0, row["sku_id"])
            db.run("UPDATE uzum_skus SET returned=?, missing=?, defected=?, pending=?, paid_amount=?, paid_price=?, pstorage=? "
                   "WHERE sku_id=?", row.get("returned", 0), row.get("missing", 0), row.get("defected", 0), row.get("pending", 0),
                   row.get("paid_amount", 0), row.get("paid_price", 0), row.get("pstorage", 0), row["sku_id"])
            db.run("UPDATE uzum_skus SET card_price=?, card_comm=?, card_comm_min=?, category=?, sold_all=? WHERE sku_id=?",
                   row.get("card_price", 0), row.get("card_comm", 0), row.get("card_comm_min", 0),
                   row.get("category", ""), row.get("sold_all", 0), row["sku_id"])
            db.run("UPDATE uzum_skus SET uz_title=?, variant=?, uz_title_uz=?, variant_uz=? WHERE sku_id=?",
                   row.get("uz_title", ""), row.get("variant", ""), row.get("uz_title_uz", ""),
                   row.get("variant_uz", ""), row["sku_id"])
        closed = getattr(rows, "skipped", ())
        for sku_id in [k for k, r in old.items() if r["shop_id"] not in closed]:  # no longer listed in this account
            db.run("DELETE FROM uzum_skus WHERE sku_id=?", sku_id)
        if gone:
            text = "\n".join(gone[:20])
            more = f"\n…и ещё {len(gone) - 20}" if len(gone) > 20 else ""
            sklad.notify(f"🟣 Закончилось на складе Uzum (FBO): {len(gone)}\n{text}{more}", "stock")
    return {"skus": len(rows), "created": created}


def _gone_line(title: str, before: dict, sold_all=None) -> str:
    """The name of the SKU that ran out and how fast it sold: 30 days, 60 days and all time."""
    parts = []
    for label, value in (("30 дн", before.get("sold30")), ("60 дн", before.get("sold60")),
                         ("всего", sold_all if sold_all else before.get("sold_all"))):
        if value:
            parts.append(f"{label}: {value}")
    return f"• {title}" + (" — продано " + " · ".join(parts) if parts else "")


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
            db.run("DELETE FROM uzum_invoices WHERE account=?", name)
            db.run("DELETE FROM settings WHERE key=?", f"invoices_from:{name}")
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
        return {"enabled": self.enabled, "at": int(db.setting("uzum_at", "0")), "error": db.setting("uzum_error"),
                "busy": self.lock.locked()}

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
                self.sklad.notify(f"🟣 {text}\nИзменил: {user['name']}", "stock")
        return amount

    async def run(self) -> dict:
        """One account failing does not lose the others; its previous numbers stay."""
        async with self.lock:
            total = {"skus": 0, "created": 0}
            errors = []
            loaded = 0
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
                supplies = {}  # account -> what went wrong with its invoices
                for name, token in self.accounts:
                    try:
                        known = {r["id"]: r for r in self.sklad.db.q("SELECT * FROM uzum_invoices WHERE account=?", name)}
                        found = await fetch_invoices(session, token, known)
                        if (name, token) not in self.accounts:  # removed while it was loading
                            continue
                        apply_invoices(self.sklad, name, found)
                        supplies[name] = [f"{name}, {note}" for note in getattr(found, "notes", [])]
                    except UzumError as e:
                        supplies[name] = [f"{name}, накладные: {e}"]
                    except Exception:
                        log.exception("invoices of %s failed", name)
                        supplies[name] = [f"{name}: не удалось загрузить накладные"]
                for name, token in self.accounts:
                    errors += supplies.pop(name, [])
                    try:
                        rows = await self.fetch(session, token)
                        if (name, token) not in self.accounts:  # removed while it was loading
                            continue
                        result = apply(self.sklad, name, rows)
                        errors += [f"{name}: {note}" for note in getattr(rows, "notes", [])]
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
                    if self.sklad.db.setting(f"invoices_from:{name}"):
                        try:  # the goods are known now: tie the invoices to our shipments
                            apply_invoices(self.sklad, name, [])
                        except Exception:
                            log.exception("invoices of %s not tied", name)
                    try:  # sales for the reports; stocks stay even if this fails
                        apply_sales(self.sklad, name, await fetch_sales(session, token, sorted({r["shop_id"] for r in rows}), 60))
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
                try:  # tell about the goods that will run out soon, not only about those that already did
                    from .money import Money
                    Money(self.sklad).early_warning()
                except Exception:
                    log.exception("early warning failed")
                try:  # goods that have just run out on Uzum while we have them: said at once
                    from .refill import watch
                    watch(self.sklad)
                except Exception:
                    log.exception("refill watch failed")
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
