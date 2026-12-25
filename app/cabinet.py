"""Supplies in the seller cabinet: choose goods, the Uzum warehouse and a date, create, change the date, print the act.

The official Seller OpenAPI cannot do this, so these are the requests seller.uzum.uz itself makes, sent under the
owner's own login. Unofficial: Uzum may change them. The program calls itself by its own name, does not imitate a
browser and uses no proxy: if Uzum's site protection refuses it, it says so and stops there.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import re
import time
from datetime import datetime
from urllib.parse import urlencode

import aiohttp

from .core import TZ, Sklad, SkladError, as_int, clean, need, need_boss, now, picture, today
from .uzum import invoice_state, shown_number

log = logging.getLogger("cabinet")

API = "https://api-seller.uzum.uz/api"
WEB_CLIENT = "YjJiLWZyb250OmNsaWVudFNlY3JldA=="  # public client id of the seller.uzum.uz web app, not a secret
AGENT = "sklad-warehouse"
PAGE = 20
MAX_SKUS = 200
MAX_QTY = 100_000
LEAD_MS = 3600 * 1000  # the cabinet offers dates starting one hour from now
YEAR_MS = 365 * 86400 * 1000
FINE_WINDOW = 48 * 3600  # closer to the date than this, Uzum fines a cancellation
PAUSE = 600  # a cabinet that refused the sign-in is left alone, so Uzum does not lock it

NOT_SET = "Кабинет не подключён. Владелец вводит логин и пароль: «Ещё» → «Вход в кабинет»."
BLOCKED = ("Uzum не пускает склад на этот сервер (защита сайта). Обходить защиту программа не будет. "
           "Создайте поставку в кабинете Uzum: она сама появится здесь.")
NO_RIGHTS = ("Подключённые кабинеты не имеют доступа к этому магазину. Добавьте логин кабинета этого ИП: "
             "«Ещё» → «Вход в кабинет».")
BAD_LOGIN = "Вместо логина кабинета записан не телефон и не email. Впишите логин и пароль: «Ещё» → «Вход в кабинет»."
NO_ANSWER = "Кабинет Uzum не отвечает. Попробуйте ещё раз через минуту"


class CabinetError(SkladError):
    """A message that is safe to show: never contains a password or a token."""


class Unsure(CabinetError):
    """The connection broke in the middle: Uzum may have done it, so it must not be repeated by itself."""


class NoAccess(CabinetError):
    """This cabinet has no rights to what was asked."""


def looks_like_login(login: str) -> bool:
    """A phone number or an email."""
    return "@" in login or len(re.sub(r"\D", "", login)) >= 9


def parse_cabinets(text: str) -> list[tuple[str, str]]:
    """UZUM_CABINETS = "login:password;login2:password2", the same format as in the Uzum bot."""
    out = []
    for chunk in re.split(r"[;\n]", (text or "").strip().strip("\"'")):
        login, sep, password = chunk.strip().partition(":")
        if sep and not looks_like_login(login):  # «Name:login:password», as the API keys are written
            second, sep2, rest = password.partition(":")
            if sep2 and looks_like_login(second):
                login, password = second, rest
        if sep and login.strip() and password:
            out.append((login.strip(), password))
    return out


def norm_login(login: str) -> str:
    if "@" in login:
        return login
    digits = re.sub(r"\D", "", login)
    return "998" + digits if len(digits) == 9 else digits


def masked(login: str) -> str:
    return login[:3] + "…" + login[-3:] if len(login) > 8 else login[:2] + "…"


async def send(method: str, url: str, headers: dict, data=None, body=None) -> tuple[int, str]:
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40)) as session:
            async with session.request(method, url, headers=headers, data=data, json=body) as r:
                return r.status, await r.text()
    except (aiohttp.ClientError, asyncio.TimeoutError):
        raise ConnectionError("no answer") from None


def blocked(status: int, text: str) -> bool:
    low = text[:4000].lower()
    return status in (403, 503) and ("just a moment" in low or "cf-chl" in low or "cloudflare" in low)


def refusal(status: int, text: str) -> str:
    """The words Uzum itself put into an error answer."""
    try:
        data = json.loads(text)
    except ValueError:
        return f"Uzum ответил ошибкой {status}"
    found = []
    if isinstance(data, dict):
        for item in [data, *(data.get("errors") or [])]:
            if isinstance(item, dict):
                found += [item.get(k) for k in ("error_description", "message", "detailMessage", "detail")
                          if isinstance(item.get(k), str)]
    words = clean("; ".join(dict.fromkeys(found)), 400)
    return f"Uzum: {words}" if words else f"Uzum ответил ошибкой {status}"


def _payload(data):
    """Some answers come wrapped in {payload: ...}, some not."""
    if isinstance(data, dict) and isinstance(data.get("payload"), (dict, list)):
        return data["payload"]
    return data


def _dates(data) -> list[dict]:
    raw = (data.get("timeSlots") if isinstance(data, dict) else data) or []
    out = []
    for s in raw:
        try:
            begin, end = int(s["timeFrom"]), int(s.get("timeTo") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        first = datetime.fromtimestamp(begin / 1000, TZ)
        span = first.strftime("%H:%M") + (datetime.fromtimestamp(end / 1000, TZ).strftime("–%H:%M") if end else "")
        out.append({"from": begin, "date": first.strftime("%d.%m.%Y"), "time": span})
    return sorted(out, key=lambda s: s["from"])


def _moment(value) -> int:
    """A date as Uzum gives it: milliseconds since 1970."""
    try:
        moment = int(value)
    except (TypeError, ValueError):
        moment = 0
    if not 10**12 <= moment < 10**13:
        raise CabinetError("Выберите дату")
    return moment


def clean_items(items) -> list[dict]:
    """What the screen sent -> the list Uzum expects."""
    if not isinstance(items, list) or not 0 < len(items) <= MAX_SKUS:
        raise CabinetError("Добавьте в поставку хотя бы один товар")
    out, seen = [], set()
    for i in items:
        try:
            sku, qty, price = int(i["id"]), int(i["qty"]), float(i["price"])
        except (KeyError, TypeError, ValueError):
            raise CabinetError("Проверьте количество и цену у каждого товара") from None
        if not 0 < qty <= MAX_QTY or not 0 < price < 1e10 or sku in seen:
            raise CabinetError("Проверьте количество и цену у каждого товара")
        seen.add(sku)
        out.append({"skuId": sku, "purchasePrice": int(price) if price.is_integer() else price, "quantityToStock": qty})
    return out


class SellerCabinet:
    def __init__(self, sklad: Sklad, accounts: list[tuple[str, str]], send=send):
        self.sklad, self.env, self.send = sklad, dict(accounts), send
        self.tokens: dict[str, tuple[str, float]] = {}  # only in memory: nothing about the sign-in is stored
        self.refused: dict[str, tuple[float, str]] = {}
        self.owner_of: dict[int, str] = {}
        self.used: dict[str, float] = {}
        self.lock = asyncio.Lock()

    @property
    def accounts(self) -> dict:
        """login -> password: those typed in the program win over the server variable."""
        typed = {r["login"]: r["password"] for r in
                 self.sklad.db.q("SELECT login, password FROM uzum_logins ORDER BY added_at, login")}
        out = dict(typed)
        for login, password in self.env.items():
            # a placeholder left in the variable is ignored as soon as a real sign-in has been typed
            if looks_like_login(login) or not typed:
                out.setdefault(login, password)
        return out

    def _forget(self):
        self.tokens.clear()
        self.refused.clear()
        self.owner_of.clear()

    def logins(self, user: dict) -> list[dict]:
        need(user, 3)
        return [{"id": r["id"], "login": masked(r["login"])} for r in
                self.sklad.db.q("SELECT rowid AS id, login FROM uzum_logins ORDER BY added_at, login")]

    async def add_login(self, user: dict, login, password):
        """Saved only if the cabinet really lets us in."""
        need(user, 3)
        login, password = str(login or "").strip().replace(" ", ""), str(password or "")
        if not looks_like_login(login) or len(login) > 100 or not 0 < len(password) <= 200:
            raise CabinetError("Введите телефон или email кабинета и пароль")
        db = self.sklad.db
        before = db.one("SELECT password FROM uzum_logins WHERE login=?", login)
        db.run("INSERT OR REPLACE INTO uzum_logins(login,password,added_at) VALUES(?,?,?)", login, password, now())
        self._forget()
        try:
            await self.token(login)
        except BaseException:
            if before:
                db.run("UPDATE uzum_logins SET password=? WHERE login=?", before["password"], login)
            else:
                db.run("DELETE FROM uzum_logins WHERE login=?", login)
            self._forget()
            raise
        self.sklad.event(user["id"], None, f"Подключён кабинет Uzum для поставок: {masked(login)}")

    def remove_login(self, user: dict, login_id):
        need(user, 3)
        self.sklad.db.run("DELETE FROM uzum_logins WHERE rowid=?", as_int(login_id, "Кабинет", 1))
        self._forget()

    @property
    def enabled(self) -> bool:
        return bool(self.accounts)

    # ---------- talking to the cabinet ----------
    async def _send(self, method: str, url: str, headers: dict, data=None, body=None) -> tuple[int, str]:
        status, text = await self.send(method, url, {"User-Agent": AGENT, "Accept": "application/json", **headers},
                                       data, body)
        if blocked(status, text):
            raise CabinetError(BLOCKED)
        return status, text

    async def token(self, login: str) -> str:
        known = self.tokens.get(login)
        if known and time.time() < known[1]:
            return known[0]
        if not looks_like_login(login):
            raise CabinetError(f"{BAD_LOGIN} Сейчас там: {masked(login)}")
        until, why = self.refused.get(login, (0, ""))
        if time.time() < until:
            raise CabinetError(why)
        try:
            status, text = await self._send("POST", f"{API}/oauth/token", {
                "Authorization": "Basic " + WEB_CLIENT, "Content-Type": "application/x-www-form-urlencoded"},
                data={"grant_type": "password", "username": norm_login(login), "password": self.accounts[login]})
            try:
                data = json.loads(text)
            except ValueError:
                data = {}
            if status != 200 or not isinstance(data, dict) or not data.get("access_token"):
                words = "неверный логин или пароль" if "Bad credentials" in text else refusal(status, text)
                raise CabinetError(f"Вход в кабинет {masked(login)} не удался: {words}")
        except ConnectionError:
            raise CabinetError(NO_ANSWER) from None
        except CabinetError as e:
            self.refused[login] = (time.time() + PAUSE, str(e))
            raise
        self.tokens[login] = (data["access_token"], time.time() + int(data.get("expires_in") or 3600) - 120)
        return data["access_token"]

    async def call(self, login: str, method: str, path: str, body=None):
        for attempt in (0, 1):
            token = await self.token(login)
            status, text = await self._send(method, f"{API}{path}", {"Authorization": f"Bearer {token}"}, body=body)
            if status == 401 and attempt == 0:
                self.tokens.pop(login, None)
                continue
            if status == 403 and not blocked(status, text):
                raise NoAccess(refusal(status, text))
            if status >= 400:
                raise CabinetError(refusal(status, text))
            try:
                data = json.loads(text) if text else None
            except ValueError:
                raise CabinetError("Кабинет Uzum ответил непонятно") from None
            if isinstance(data, dict) and data.get("errors") and not data.get("payload"):
                raise CabinetError(refusal(status, text))
            return data
        raise CabinetError("Кабинет Uzum не принял вход")

    async def login_for(self, shop_id: int) -> str:
        """The cabinet that owns this shop: found with a read-only request and remembered."""
        if not self.enabled:
            raise CabinetError(NOT_SET)
        if shop_id in self.owner_of:
            return self.owner_of[shop_id]
        problem = ""
        for login in self.accounts:
            try:
                await self.call(login, "GET", f"/seller/shop/{shop_id}/v2/invoice/dimensional-groups")
            except NoAccess:
                problem = problem or NO_RIGHTS
                continue
            except CabinetError as e:
                problem = str(e)
                continue
            except ConnectionError:
                problem = NO_ANSWER
                continue
            self.owner_of[shop_id] = login
            return login
        raise CabinetError(problem or NOT_SET)

    async def shop(self, shop_id: int, method: str, path: str, body=None):
        login = await self.login_for(shop_id)
        try:
            return await self.call(login, method, f"/seller/shop/{shop_id}{path}", body)
        except ConnectionError:
            raise CabinetError(NO_ANSWER) from None

    async def check(self, user: dict) -> list[dict]:
        """The owner's «does the sign-in work» button."""
        need(user, 3)
        if not self.enabled:
            raise CabinetError(NOT_SET)
        out = []
        for login in self.accounts:
            self.refused.pop(login, None)
            self.tokens.pop(login, None)
            try:
                await self.token(login)
                out.append({"login": masked(login), "ok": True, "message": "Вход работает"})
            except CabinetError as e:
                out.append({"login": masked(login), "ok": False, "message": str(e)})
        return out

    # ---------- what the «new supply» screen of the cabinet shows ----------
    def shops(self) -> list[dict]:
        return self.sklad.db.q("SELECT DISTINCT account, shop_id, shop FROM uzum_skus ORDER BY account, shop")

    async def groups(self, user: dict, shop_id) -> list[dict]:
        """Uzum does not mix large goods with the others in one supply."""
        need(user, 1)
        body = _payload(await self.shop(as_int(shop_id, "Магазин", 1), "GET", "/v2/invoice/dimensional-groups"))
        names = [g.get("group") for g in (body.get("dimensionalGroups") if isinstance(body, dict) else []) or []
                 if g.get("group")]
        if len(names) > 1 and "LARGE" in names:
            return [{"value": ",".join(n for n in names if n != "LARGE"), "label": "Обычный товар"},
                    {"value": "LARGE", "label": "Крупный товар"}]
        return [{"value": ",".join(names), "label": "Все товары"}]

    async def skus(self, user: dict, shop_id, group: str = "", search: str = "", page=0) -> dict:
        need(user, 1)
        shop_id, page = as_int(shop_id, "Магазин", 1), as_int(page or 0, "Страница")
        query = {"page": page, "size": PAGE}
        if search.strip():
            query["search"] = search.strip()[:80]
        if group:
            query["dimensionalGroups"] = group[:200]
        body = _payload(await self.shop(shop_id, "GET", f"/v2/invoice/sku-list?{urlencode(query)}"))
        raw = (body.get("skuList") if isinstance(body, dict) else body) or []
        ours = self._free()
        rows = []
        for s in raw:
            if s.get("skuId") is None:
                continue
            rows.append({"id": s["skuId"], "title": clean(s.get("productTitle"), 160), "sku": clean(s.get("skuTitle"), 120),
                         "chars": clean(s.get("characteristics"), 120), "barcode": clean(s.get("barcode"), 40),
                         "image": picture(s.get("imageHigh") or s.get("image")), "price": s.get("purchasePrice") or 0,
                         "stock": s.get("quantityActive"), "advice": s.get("recommendQty") or 0,
                         "ours": ours.get(s["skuId"])})
        return {"rows": rows, "more": len(raw) >= PAGE}

    def _free(self) -> dict:
        """SKU -> pieces on our own shelves (all warehouses)."""
        return {r["sku_id"]: r["free"] for r in self.sklad.db.q(
            "SELECT u.sku_id, COALESCE((SELECT SUM(qty) FROM moves m WHERE m.product_id=u.product_id AND m.bucket='good'),0) "
            "free FROM uzum_skus u WHERE u.product_id IS NOT NULL")}

    async def stocks(self, user: dict, shop_id, items) -> list[dict]:
        need(user, 1)
        shop_id, items = as_int(shop_id, "Магазин", 1), clean_items(items)
        body = _payload(await self.shop(shop_id, "POST", "/v2/invoice/sku/stocks",
                                        {"skuList": [{"skuId": s["skuId"]} for s in items]}))
        raw = (body.get("stocks") if isinstance(body, dict) else body) or []
        return [{"id": s["id"], "title": clean(s.get("title") or s["id"], 120), "address": clean(s.get("address"), 200),
                 "pool": s.get("poolSource")} for s in raw if s.get("id") is not None]

    async def _stock(self, user: dict, shop_id, items, stock_id) -> dict:
        for s in await self.stocks(user, shop_id, items):
            if str(s["id"]) == str(stock_id):
                return s
        raise CabinetError("Этот склад Uzum не принимает выбранные товары")

    async def slots(self, user: dict, shop_id, items, stock_id) -> list[dict]:
        stock = await self._stock(user, shop_id, items, stock_id)
        start = int(time.time() * 1000)
        return _dates(_payload(await self.shop(int(shop_id), "POST", "/v2/invoice/time-slot", {
            "skuList": clean_items(items), "poolSource": stock["pool"], "timeFrom": start + LEAD_MS,
            "timeTo": start + YEAR_MS})))

    # ---------- the date of an existing supply ----------
    def _invoice(self, invoice_id) -> dict:
        row = self.sklad.db.one("SELECT * FROM uzum_invoices WHERE id=?", as_int(invoice_id, "Накладная", 1))
        if not row:
            raise CabinetError("Накладная не найдена")
        return row

    async def _their_stock(self, row: dict) -> dict:
        data = _payload(await self.shop(row["shop_id"], "GET", f"/invoice/{row['id']}"))
        stock = data.get("stock") if isinstance(data, dict) else None
        if not stock or not stock.get("id"):
            raise CabinetError("Кабинет не отдал склад этой накладной")
        return stock

    async def dates(self, user: dict, invoice_id) -> list[dict]:
        need(user, 1)
        row = self._invoice(invoice_id)
        stock = await self._their_stock(row)
        return _dates(_payload(await self.shop(row["shop_id"], "POST", "/v2/invoice/time-slot/get", {
            "invoiceIds": [row["id"]], "poolSource": stock.get("poolSource"),
            "timeFrom": int(time.time() * 1000) + LEAD_MS})))

    async def set_date(self, user: dict, invoice_id, time_from, token: str):
        need(user, 1)
        row, time_from = self._invoice(invoice_id), _moment(time_from)
        async with self.lock:
            if not token or token in self.used:
                raise CabinetError("Эта кнопка уже сработала. Обновите страницу")
            stock = await self._their_stock(row)
            await self.shop(row["shop_id"], "POST", "/v2/invoice/time-slot/set", {
                "timeFrom": time_from, "invoiceIds": [row["id"]], "stockId": stock["id"],
                "poolSource": stock.get("poolSource")})
            self.used[token] = time.time()
            self.sklad.db.run("UPDATE uzum_invoices SET slot=? WHERE id=?", time_from // 1000, row["id"])
            self.sklad.event(user["id"], row["doc_id"], f"Изменена дата поставки №{row['number']} ({row['shop']})")

    # ---------- the day Uzum hands a return back ----------
    def _return(self, return_id) -> dict:
        db = self.sklad.db
        try:
            rid = int(return_id)  # Uzum numbers its returns in billions: as_int would call that too large
        except (TypeError, ValueError):
            raise CabinetError("Возврат не найден") from None
        row = db.one("SELECT * FROM uzum_returns WHERE id=?", rid)
        if not row:
            raise CabinetError("Возврат не найден")
        if row["status"] in ("COMPLETED", "CANCELED", "UTILIZED"):
            raise CabinetError("Этот возврат уже закрыт: дату выдачи выбрать нельзя")
        shop_id = row["shop_id"] or (db.one("SELECT shop_id FROM uzum_skus WHERE account=? AND shop=? LIMIT 1",
                                            row["account"], row["shop"]) or {}).get("shop_id")
        if not shop_id:
            raise CabinetError("Магазин этого возврата не найден. Нажмите «Обновить из Uzum»")
        return {**row, "shop_id": shop_id}

    async def return_dates(self, user: dict, return_id) -> list[dict]:
        need(user, 1)
        row = self._return(return_id)
        return _dates(_payload(await self.shop(row["shop_id"], "POST", "/return/time-slot/get", {
            "invoiceIds": [row["id"]], "timeFrom": int(time.time() * 1000) + 86400 * 1000})))

    async def set_return_date(self, user: dict, return_id, time_from, token: str):
        need(user, 1)
        row, time_from = self._return(return_id), _moment(time_from)
        async with self.lock:
            if not token or token in self.used:
                raise CabinetError("Эта кнопка уже сработала. Обновите страницу")
            await self.shop(row["shop_id"], "POST", f"/return/{row['id']}/time-slot", {"timeFrom": time_from})
            self.used[token] = time.time()
            self.sklad.db.run("UPDATE uzum_returns SET slot=?, shop_id=? WHERE id=?", time_from // 1000, row["shop_id"], row["id"])
            self.sklad.event(user["id"], None, f"Выбрана дата выдачи возврата №{row['number']} ({row['shop']})")
            self.sklad.notify(f"📅 Дата выдачи возврата №{row['number']} выбрана\nИП: {row['account']}\n"
                              f"Магазин: {row['shop']}\nВыбрал: {user['name']}", "return")

    # ---------- cancel ----------
    async def cancel(self, user: dict, invoice_id, return_goods: bool = False, accept_fine: bool = False) -> dict:
        """The cabinet's «Отменить поставку». It cannot be taken back, so everything is checked first. Owner or manager."""
        need_boss(user)
        db = self.sklad.db
        async with self.lock:
            row = self._invoice(invoice_id)
            if row["canceled"]:
                raise CabinetError("Эта накладная уже отменена")
            if invoice_state(row) != "waiting":
                raise CabinetError("Uzum уже принимает или принял этот товар: отменить накладную нельзя")
            if row["slot"] and row["slot"] - now() < FINE_WINDOW and not accept_fine:
                raise CabinetError("До приёмки меньше 48 часов: Uzum назначит штраф. "
                                   "Обновите страницу и подтвердите отмену со штрафом")
            login = await self.login_for(row["shop_id"])
            try:
                await self.call(login, "POST", f"/seller/shop/{row['shop_id']}/invoice/cancelInvoice", {"id": row["id"]})
            except ConnectionError:
                raise CabinetError("Связь с Uzum оборвалась. Накладная могла отмениться, а могла и нет: "
                                   "проверьте кабинет Uzum.") from None

            returned, warning, doc_id = False, "", row["doc_id"]
            if doc_id and return_goods:
                others = db.one("SELECT COUNT(*) n FROM uzum_invoices WHERE doc_id=? AND id<>? AND canceled=0",
                                doc_id, row["id"])["n"]
                if others:
                    warning = f"Товар не возвращён: в отгрузке №{doc_id} есть ещё накладные"
                else:
                    try:
                        self.sklad.act(user, doc_id, "cancel", {})
                        returned = True
                    except SkladError as e:
                        warning = f"Накладная отменена, но товар не возвращён: {e}"
            with db.tx():
                db.run("UPDATE uzum_invoices SET canceled=1, status='CANCELED', status_text='Отменена из склада', "
                       "doc_id=NULL, announced='done', act_state=2 WHERE id=?", row["id"])
                self.sklad.event(user["id"], doc_id, f"Отменена накладная Uzum №{row['number']} ({row['shop']})")
                self.sklad.notify(f"❌ Накладная №{row['number']} отменена\nИП: {row['account']}\nМагазин: {row['shop']}\n"
                                  f"В накладной: {row['total']} шт\nОтменил: {user['name']}"
                                  + ("\nТовар вернулся на склад" if returned else ""), "invoice")
        log.info("supply %s canceled in shop %s", row["number"] or "?", row["shop_id"])
        return {"returned": returned, "warning": warning}

    # ---------- create ----------
    async def create(self, user: dict, data: dict) -> dict:
        """Make the supply in Uzum and write the goods off our shelf: one button, as in the cabinet."""
        need(user, 1)
        shop_id = as_int(data.get("shop_id"), "Магазин", 1)
        items = clean_items(data.get("items"))
        token = clean(data.get("token"), 50)
        add_missing = bool(data.get("add_missing"))
        if add_missing:
            need(user, 2)
        db = self.sklad.db
        shop = db.one("SELECT account, shop FROM uzum_skus WHERE shop_id=? LIMIT 1", shop_id)
        if not shop:
            raise CabinetError("Магазин не найден. Нажмите «Обновить из Uzum»")
        async with self.lock:
            if not token or token in self.used:
                raise CabinetError("Эта накладная уже отправлена. Проверьте раздел «Накладные»")
            lines, wid = {}, None
            if data.get("write_off") is not False:  # checked before Uzum is touched: after it nothing can be taken back
                wid = self.sklad.warehouse(data.get("warehouse_id"))["id"]
                lines = self.lines_for(wid, [(i["skuId"], i["quantityToStock"]) for i in items], add_missing)
            stock = await self._stock(user, shop_id, data.get("items"), data.get("stock_id"))
            time_from = _moment(data.get("time_from"))
            login = await self.login_for(shop_id)
            self.used[token] = time.time()
            try:
                answer = await self.call(login, "POST", f"/seller/shop/{shop_id}/v2/invoice/create",
                                         {"skuList": items, "timeFrom": time_from, "stockId": stock["id"]})
            except ConnectionError:
                raise Unsure("Связь с Uzum оборвалась. Накладная могла создаться, а могла и нет: "
                                   "проверьте кабинет Uzum перед повтором.") from None
            except CabinetError:
                self.used.pop(token, None)  # Uzum said no: the same button may be pressed again
                raise
            return self._remember(user, data, shop, shop_id, items, _payload(answer), lines, wid, stock, time_from, token)

    def lines_for(self, wid: int, wanted: list, add_missing: bool) -> dict:
        """(SKU, pieces) -> {product: pieces}, refused if our shelf does not hold them."""
        lines: dict[int, int] = {}
        for sku_id, qty in wanted:
            row = self.sklad.db.one("SELECT product_id FROM uzum_skus WHERE sku_id=?", sku_id)
            if not row or not row["product_id"]:
                raise CabinetError("Одного из товаров нет в складе. Нажмите «Обновить из Uzum»")
            lines[row["product_id"]] = lines.get(row["product_id"], 0) + qty
        for pid, qty in lines.items():
            free = self.sklad.balance(pid, wid) - self.sklad.reserved(pid, wid)
            if free < qty and not add_missing:
                raise CabinetError(f"«{self.sklad.product(pid)['name']}»: на вашем складе свободно {free}, "
                                   f"а нужно {qty}. Сначала внесите товар: «Приход»")
        return lines

    def write_off(self, user: dict, invoice_id, warehouse_id, add_missing: bool = False) -> int:
        """A supply made in the cabinet (or in another program): take its goods off our shelf with one button."""
        need(user, 2 if add_missing else 1)
        with self.sklad.db.tx():
            row = self._invoice(invoice_id)
            if row["doc_id"] or row["canceled"]:
                raise CabinetError("Эта накладная уже списана или отменена")
            wid = self.sklad.warehouse(warehouse_id)["id"]
            items = [(i["sku_id"], i["qty"]) for i in json.loads(row["items"] or "[]") if i["qty"] > 0]
            if not items:
                raise CabinetError("Состав накладной ещё не загружен. Нажмите «Обновить из Uzum»")
            lines = self.lines_for(wid, items, add_missing)
            doc = self._ship(user, wid, lines, f"Накладная №{row['number']}", add_missing, f"inv-{row['id']}")
            if row["done"]:  # already accepted by Uzum: nothing left to wait for
                self.sklad.db.run("UPDATE docs SET status='done' WHERE id=?", doc)
            self.sklad.db.run("UPDATE uzum_invoices SET doc_id=? WHERE id=?", doc, row["id"])
        return doc

    def _ship(self, user, wid, lines, comment, add_missing, key) -> int:
        return self.sklad.create_doc(user, {
            "type": "ship", "warehouse_id": wid, "channel": "uzum", "sent": True, "add_missing": add_missing,
            "comment": comment, "client_key": key[:60],
            "lines": [{"product_id": pid, "qty": qty} for pid, qty in lines.items()]})["id"]

    def _remember(self, user, data, shop, shop_id, items, body, lines, wid, stock, time_from, token) -> dict:
        """The supply exists in Uzum now: nothing below may raise, or a second one would be made."""
        body = body if isinstance(body, dict) else {}
        number = clean(shown_number(body.get("invoiceNumber") or body.get("id") or body.get("invoiceId") or ""), 40)
        try:
            invoice_id = int(body.get("id") or body.get("invoiceId") or 0)
        except (TypeError, ValueError):
            invoice_id = 0
        doc_id, warning = None, ""
        total = sum(i["quantityToStock"] for i in items)
        if lines:
            try:
                comment = clean(data.get("comment"), 400)
                doc_id = self._ship(user, wid, lines,
                                    " · ".join(x for x in (f"Накладная №{number}" if number else "", comment) if x),
                                    bool(data.get("add_missing")), f"new-{token}")
            except SkladError as e:
                warning = f"Накладная создана, но со склада не списано: {e}"
        try:
            db = self.sklad.db
            titles = {r["sku_id"]: r["title"] for r in db.q("SELECT sku_id, title FROM uzum_skus WHERE shop_id=?", shop_id)}
            stored = [{"sku_id": i["skuId"], "title": titles.get(i["skuId"], ""), "qty": i["quantityToStock"],
                       "accepted": 0} for i in items]
            with db.tx():
                db.run("INSERT OR REPLACE INTO uzum_invoices(id,account,shop_id,shop,number,status,status_text,created,"
                       "accepted_at,total,accepted,items,done,canceled,doc_id,announced,slot,stock) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       invoice_id or -int(time.time() * 1000), shop["account"], shop_id, shop["shop"], number,
                       "CREATED", "Создана из склада", today(), "", total, 0,
                       json.dumps(stored, ensure_ascii=False), 0, 0, doc_id, "new", time_from // 1000, stock["title"])
                self.sklad.db.run("UPDATE uzum_invoices SET act_state=1, made_by=?, auto=?, batch_id=? WHERE shop_id=? AND number=?",
                                  user["name"], int(bool(data.get("auto"))), data.get("batch_id"), shop_id, number)
                self.sklad.event(user["id"], doc_id, f"Создана накладная Uzum №{number or '?'} ({shop['shop']}), {total} шт")
                from .uzum import _where_text, inv_title
                products = {r["sku_id"]: r["product_id"] for r in db.q("SELECT sku_id, product_id FROM uzum_skus")}
                head = inv_title({"shop": shop["shop"], "number": number, "slot": time_from // 1000})
                note = db.one("SELECT comment FROM docs WHERE id=?", doc_id) if doc_id else None
                # already written off: the boxes it was taken from; otherwise where to take it
                taken = f"\n📦 {note['comment']}" if note and note["comment"] else _where_text(db, stored, products)
                self.sklad.notify(f"🧾 {head}\nНовая накладная в Uzum\nНакладная №{number or '?'}\nИП: {shop['account']}\n"
                                  f"Магазин: {shop['shop']}\nВ накладной: {total} шт\nСоздал: {user['name']}"
                                  + taken, "invoice")
        except Exception:
            log.exception("supply %s was created in Uzum but not remembered", number)
            warning = warning or "Накладная создана в Uzum. В списке она появится после «Обновить из Uzum»"
        log.info("supply %s created in shop %s", number or "?", shop_id)
        return {"number": number, "doc_id": doc_id, "warning": warning, "at": now()}

    # ---------- the official act ----------
    async def act(self, user: dict, invoice_id) -> bytes:
        """«Акт отправки» exactly as Uzum generates it: the bytes are never edited."""
        need(user, 1)
        row = self._invoice(invoice_id)
        data = _payload(await self.shop(row["shop_id"], "GET",
                                        f"/invoice/printInvoice?{urlencode({'invoiceId': row['id']})}"))
        raw = data.get("pdf") if isinstance(data, dict) else None
        try:
            pdf = base64.b64decode("".join(str(raw or "").split(",", 1)[-1].split()), validate=True)
        except (binascii.Error, ValueError):
            pdf = b""
        if not pdf.startswith(b"%PDF"):
            raise CabinetError("Uzum не вернул файл акта")
        return pdf
