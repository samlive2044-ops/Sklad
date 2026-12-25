"""Warehouse rules. Stock is never typed in by hand: it is the sum of the `moves` rows."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

from .boxes import Boxes
from .db import DB

TZ = timezone(timedelta(hours=5))  # Tashkent
RANK = {"worker": 1, "senior": 2, "manager": 2, "owner": 3}
ROLE_NAMES = {"owner": "Владелец", "senior": "Старший склада", "manager": "Менеджер", "worker": "Кладовщик"}
TYPES = {"supply": "Поставка", "ship": "Отгрузка", "transfer": "Перемещение",
         "return": "Возврат", "writeoff": "Списание", "count": "Пересчёт"}
STATUS_NAMES = {"planned": "План", "transit": "В пути", "received": "Принято", "sent": "Отправлено",
                "done": "Завершено", "pending": "Ждёт подтверждения", "canceled": "Отменено"}
CHANNELS = {"uzum": "Uzum", "olx": "OLX", "client": "Клиент", "other": "Другое"}
OPEN_STATUSES = ("planned", "transit", "sent", "pending")
CREATE_RANK = {"supply": 2, "ship": 1, "transfer": 1, "return": 1, "writeoff": 1, "count": 1}
MAX_QTY = 10_000_000
PICTURE_SIZE = "t_product_240_high.jpg"


def picture(url) -> str:
    """Uzum often gives only the key of a picture: https://images.uzum.uz/<key>. The file name is added here."""
    url = str(url or "").strip()
    if url.startswith("//"):
        url = "https:" + url
    if not url.startswith("https://") or len(url) > 400:
        return ""
    if url.startswith("https://images.uzum.uz/"):
        if re.search(r"/(t_product_[^/]*|original\.jpg)$", url):
            return url.rsplit("/", 1)[0] + "/" + PICTURE_SIZE
        if not re.search(r"\.(jpe?g|png|webp)$", url, re.I):
            return url.rstrip("/") + "/" + PICTURE_SIZE
    return url


class SkladError(Exception):
    """A message that is safe to show to the user."""


class Forbidden(SkladError):
    pass


VERSION = "7.5"  # shown by /start and on the supplies screen: one screenshot says what is deployed


# topics of the warehouse group, in the order they are created; the key is the kind of a notification
TOPICS = (("stock", "📦 Остатки"), ("transit", "🚚 Поставки в пути"), ("invoice", "🧾 Накладные"),
          ("accept", "📥 Приёмка Uzum"), ("return", "↩️ Возвраты"), ("task", "📋 Задания"),
          ("burn", "🔥 Сгорающие накладные"))


def now() -> int:
    return int(time.time())


def today() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d")


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def as_int(value, name: str, low: int = 0) -> int:
    try:
        if isinstance(value, float) and not value.is_integer():
            raise ValueError
        n = int(str(value).replace(" ", "").replace("\xa0", "") if not isinstance(value, float) else value)
    except (TypeError, ValueError):
        raise SkladError(f"{name}: нужно целое число") from None
    if not low <= n <= MAX_QTY * (1000 if name == "Себестоимость" else 1):
        raise SkladError(f"{name}: число вне допустимого диапазона")
    return n


def clean(value, limit: int = 200) -> str:
    return " ".join(str(value if value is not None else "").split())[:limit]


def need(user: dict, rank: int):
    if not user or not user.get("active") or RANK.get(user.get("role"), 0) < rank:
        raise Forbidden("Недостаточно прав")


def is_boss(user: dict) -> bool:
    """The owner and the manager. The manager has the same rank as the senior, so the role itself is checked."""
    return bool(user) and user.get("role") in ("owner", "manager")


def need_boss(user: dict):
    need(user, 2)
    if not is_boss(user):
        raise Forbidden("Это делает владелец или менеджер")


def money_value(value, what: str) -> float:
    text = str(value if value is not None else "").replace(" ", "").replace(",", ".")
    try:
        number = float(text or 0)
    except ValueError:
        raise SkladError(f"{what}: нужно число") from None
    if not 0 <= number <= 1_000_000_000:
        raise SkladError(f"{what}: нужно число от 0")
    return round(number, 4)


def day(value) -> str:
    """Uzum gives dates as seconds or milliseconds; the screen needs 2026-12-12."""
    text = str(value or "").strip()
    if text.isdigit() and len(text) >= 9:
        stamp = int(text)
        return datetime.fromtimestamp(stamp / 1000 if stamp > 10**11 else stamp, TZ).strftime("%Y-%m-%d")
    dotted = re.match(r"(\d{2})\.(\d{2})\.(\d{4})", text)  # Uzum also writes «30.10.2024»
    if dotted:
        return "-".join(reversed(dotted.groups()))
    return text[:10]


def as_id(value, name: str) -> int:
    """A number given by Uzum: much bigger than any quantity."""
    text = str(value if value is not None else "").strip()
    if not (text.isascii() and text.isdigit() and 0 < int(text) < 2**62):
        raise SkladError(f"{name}: неверный номер")
    return int(text)


def sku_code(row) -> str:
    """The SKU as the Uzum cabinet writes it. `uz_sku` is only its last part («БЕЛЫЙ»),
    the full one («GAMEPCS-PS4GAME-БЕЛЫЙ») is in the title of the stock row."""
    short = row.get("uz_sku") or ""
    full = [t for t in (row.get("title"), row.get("sku_title")) if t and short and t != short and t.endswith(short)]
    return max(full, key=len) if full else short or row.get("sku_title") or ""


class Sklad(Boxes):
    slug = ""  # the code of the client whose database this is; empty for the main one

    def __init__(self, db: DB):
        self.db = db

    # ---------------------------------------------------------------- people
    def user(self, user_id: int) -> dict | None:
        return self.db.one("SELECT * FROM users WHERE id=? AND active=1", user_id)

    def user_by_tg(self, tg_id: int) -> dict | None:
        return self.db.one("SELECT * FROM users WHERE tg_id=? AND active=1", tg_id)

    def ensure_owner(self, tg_id: int | None = None, name: str = "Владелец") -> dict:
        with self.db.tx():
            owner = self.db.one("SELECT * FROM users WHERE role='owner' ORDER BY id")
            if not owner:
                uid = self.db.run("INSERT INTO users(tg_id,name,role,created_at) VALUES(?,?, 'owner', ?)",
                                  tg_id, name, now())
                return self.user(uid)
            if tg_id and owner["tg_id"] != tg_id:
                self.db.run("UPDATE users SET tg_id=NULL WHERE tg_id=? AND id<>?", tg_id, owner["id"])
                self.db.run("UPDATE users SET tg_id=?, active=1 WHERE id=?", tg_id, owner["id"])
            return self.user(owner["id"])

    def make_token(self, user_id: int, kind: str, ttl: int) -> str:
        token = secrets.token_urlsafe(24)
        self.db.run("DELETE FROM tokens WHERE expires<?", now())
        self.db.run("INSERT INTO tokens(hash,kind,user_id,expires) VALUES(?,?,?,?)",
                    digest(token), kind, user_id, now() + ttl)
        return f"{self.slug}~{token}" if self.slug else token  # the prefix tells the site whose database to open

    def check_token(self, token: str, kind: str, consume: bool = False) -> dict | None:
        token = (token or "").rsplit("~", 1)[-1]
        with self.db.tx():
            r = self.db.one("SELECT * FROM tokens WHERE hash=? AND kind=? AND expires>?", digest(token or ""), kind, now())
            if not r:
                return None
            if consume:
                self.db.run("DELETE FROM tokens WHERE hash=?", r["hash"])
            return self.user(r["user_id"])

    def _link_sign(self, user_id: int) -> str:
        """The secret part of a person's permanent address. The same until it is reset."""
        with self.db.tx():
            secret = self.db.setting("link_secret")
            if not secret:
                secret = secrets.token_hex(32)
                self.db.set_setting("link_secret", secret)
        salt = self.db.setting(f"link_salt:{user_id}", "0")
        sign = hmac.new(secret.encode(), f"{user_id}:{salt}".encode(), hashlib.sha256).hexdigest()[:40]
        return f"{user_id}.{sign}"

    def link_key(self, user_id: int) -> str:
        return (f"{self.slug}~" if self.slug else "") + self._link_sign(user_id)

    def check_link(self, key: str) -> dict | None:
        key = (key or "").rsplit("~", 1)[-1]
        head = (key or "").split(".", 1)[0]
        if not (head.isascii() and head.isdigit() and len(head) < 10):
            return None
        user = self.db.one("SELECT * FROM users WHERE id=? AND active=1", int(head))
        if not user or not hmac.compare_digest(self._link_sign(user["id"]).encode(), key.encode()):
            return None
        return user

    def reset_link(self, user_id: int):
        """The old address stops working and every browser is signed out."""
        with self.db.tx():
            salt = int(self.db.setting(f"link_salt:{user_id}", "0"))
            self.db.set_setting(f"link_salt:{user_id}", salt + 1)
            self.db.run("DELETE FROM tokens WHERE user_id=?", user_id)

    def invite(self, user: dict, name: str, role: str) -> str:
        need(user, 3)
        name = clean(name, 60)
        if not name or role not in ("senior", "manager", "worker"):
            raise SkladError("Укажите имя и роль сотрудника")
        code = secrets.token_urlsafe(9)
        self.db.run("INSERT INTO invites(code,name,role,expires) VALUES(?,?,?,?)", code, name, role, now() + 2 * 86400)
        return f"{self.slug}_{code}" if self.slug else code  # the bot learns from the prefix which client this is

    def accept_invite(self, code: str, tg_id: int) -> dict:
        if self.slug and code.startswith(self.slug + "_"):
            code = code[len(self.slug) + 1:]
        with self.db.tx():
            inv = self.db.one("SELECT * FROM invites WHERE code=? AND used=0 AND expires>?", code, now())
            if not inv:
                raise SkladError("Приглашение не действует: попросите у владельца новое")
            old = self.db.one("SELECT * FROM users WHERE tg_id=?", tg_id)
            if old and old["role"] == "owner":
                raise SkladError("Вы владелец, приглашение вам не нужно")
            if old:
                self.db.run("UPDATE users SET name=?, role=?, active=1 WHERE id=?", inv["name"], inv["role"], old["id"])
                uid = old["id"]
            else:
                uid = self.db.run("INSERT INTO users(tg_id,name,role,created_at) VALUES(?,?,?,?)",
                                  tg_id, inv["name"], inv["role"], now())
            self.db.run("UPDATE invites SET used=1 WHERE code=?", code)
            self.event(uid, None, f"{inv['name']} подключился ({ROLE_NAMES[inv['role']]})")
            self.notify(f"👤 {inv['name']} подключился к складу: {ROLE_NAMES[inv['role']]}")
            return self.user(uid)

    def staff(self, user: dict) -> list[dict]:
        need(user, 3)
        return self.db.q("SELECT id,name,role,active, tg_id IS NOT NULL AS linked FROM users ORDER BY active DESC, id")

    def set_staff(self, user: dict, staff_id: int, active: bool | None = None, role: str | None = None):
        need(user, 3)
        with self.db.tx():
            target = self.db.one("SELECT * FROM users WHERE id=?", staff_id)
            if not target or target["role"] == "owner":
                raise SkladError("Этого сотрудника изменить нельзя")
            if role:
                if role not in ("senior", "manager", "worker"):
                    raise SkladError("Неизвестная роль")
                self.db.run("UPDATE users SET role=? WHERE id=?", role, staff_id)
            if active is not None:
                self.db.run("UPDATE users SET active=? WHERE id=?", int(bool(active)), staff_id)
                if not active:
                    self.reset_link(staff_id)
            self.event(user["id"], None, f"Изменён доступ: {target['name']}")

    # ---------------------------------------------------------------- journal
    def event(self, user_id, doc_id, text: str):
        self.db.run("INSERT INTO events(at,user_id,doc_id,text) VALUES(?,?,?,?)", now(), user_id, doc_id, text)

    def notify(self, text: str, kind: str = "", **opts):
        """kind: the topic of the group (see TOPICS); "" goes to the common chat.
        opts for the bot: buttons (rows of {text, data | start}), pin, mention (tag the staff)."""
        self.db.run("INSERT INTO outbox(at,text,kind,opts) VALUES(?,?,?,?)", now(), text, kind,
                    json.dumps(opts, ensure_ascii=False) if opts else "")

    # ---------------------------------------------------------------- warehouses and products
    def warehouses(self) -> list[dict]:
        return self.db.q("SELECT * FROM warehouses WHERE active=1 ORDER BY id")

    def warehouse(self, wid) -> dict:
        w = self.db.one("SELECT * FROM warehouses WHERE id=? AND active=1", as_int(wid, "Склад", 1))
        if not w:
            raise SkladError("Склад не найден")
        return w

    def save_warehouse(self, user: dict, name: str, wid: int | None = None) -> int:
        need(user, 3)
        name = clean(name, 60)
        if not name:
            raise SkladError("Введите название склада")
        if wid:
            self.warehouse(wid)
            self.db.run("UPDATE warehouses SET name=? WHERE id=?", name, wid)
            return wid
        return self.db.run("INSERT INTO warehouses(name) VALUES(?)", name)

    def product(self, pid) -> dict:
        p = self.db.one("SELECT * FROM products WHERE id=?", as_int(pid, "Товар", 1))
        if not p:
            raise SkladError("Товар не найден")
        return p

    def save_product(self, user: dict, data: dict, pid: int | None = None) -> int:
        need(user, 2)
        with self.db.tx():
            old = self.product(pid) if pid else {}
            row = {k: clean(data.get(k, old.get(k, "")), 160) for k in ("name", "article", "barcode", "category")}
            if not row["name"]:
                raise SkladError("Введите название товара")
            row["min_qty"] = as_int(data.get("min_qty", old.get("min_qty", 0)) or 0, "Минимальный остаток")
            row["cost"] = old.get("cost", 0)
            if user["role"] == "owner" and "cost" in data:
                row["cost"] = as_int(data.get("cost") or 0, "Себестоимость")
                if old and row["cost"] != old["cost"]:  # typed in sum: the old currency price no longer applies
                    row["cost_cny"] = row["cost_usd"] = 0
            row["price"] = old.get("price", 0)
            if user["role"] == "owner" and "price" in data:
                row["price"] = as_int(data.get("price") or 0, "Цена продажи")
            for key, title in (("barcode", "штрихкод"), ("article", "артикул")):
                if row[key]:
                    twin = self.db.one(f"SELECT id,name FROM products WHERE {key}=? AND archived=0 AND id<>?",
                                       row[key], pid or 0)
                    if twin:
                        raise SkladError(f"Такой {title} уже у товара «{twin['name']}»")
            cols = list(row)
            if pid:
                self.db.run(f"UPDATE products SET {', '.join(c + '=?' for c in cols)} WHERE id=?",
                            *[row[c] for c in cols], pid)
            else:
                pid = self.db.run(f"INSERT INTO products({', '.join(cols)}, created_at) VALUES({','.join('?' * len(cols))},?)",
                                  *[row[c] for c in cols], now())
            self.event(user["id"], None, f"Товар сохранён: {row['name']}")
            return pid

    # ---------------------------------------------------------------- batches: every supply from China has its own cost
    def _batch_money(self, doc_id: int, data: dict):
        d = self.db.one("SELECT rate_cny, rate_usd, cargo_usd FROM docs WHERE id=?", doc_id)

        def pick(key, what):
            return money_value(data[key], what) if data.get(key) not in (None, "") else d[key]
        self.db.run("UPDATE docs SET cargo_usd=?, rate_cny=?, rate_usd=? WHERE id=?",
                    pick("cargo_usd", "Карго"), pick("rate_cny", "Курс юаня"), pick("rate_usd", "Курс доллара"), doc_id)

    def _pieces(self, doc_id: int) -> int:
        """Pieces the money of a batch is divided by: ordered while it is on the way, really arrived after that."""
        return self.db.one("SELECT COALESCE(SUM(COALESCE(done_qty,qty)+COALESCE(defect_qty,0)),0) n FROM doc_lines "
                           "WHERE doc_id=?", doc_id)["n"]

    def batch_prices(self, doc_id: int):
        """Every colour has its own yuan price (yuan); what was really paid is spread in proportion to them.
        Batches without such prices (all before 7.5): one piece = the sum / pieces."""
        total, pieces = self.db.one("SELECT total_cny FROM docs WHERE id=?", doc_id)["total_cny"], self._pieces(doc_id)
        worth = self.db.one("SELECT COALESCE(SUM(yuan*(COALESCE(done_qty,qty)+COALESCE(defect_qty,0))),0) n FROM doc_lines "
                            "WHERE doc_id=?", doc_id)["n"]
        if worth:
            self.db.run("UPDATE doc_lines SET price_cny=ROUND(yuan*?,6) WHERE doc_id=?", total / worth if total else 1, doc_id)
        elif total and pieces:
            self.db.run("UPDATE doc_lines SET price_cny=? WHERE doc_id=?", round(total / pieces, 6), doc_id)

    def batch_cost(self, doc_id: int):
        """Cost of one piece of this batch = yuan price x yuan rate + cargo of the batch / its pieces x dollar rate.
        The product takes the cost of its latest received batch."""
        self.batch_prices(doc_id)
        d = self.db.one("SELECT rate_cny, rate_usd, cargo_usd FROM docs WHERE id=?", doc_id)
        lines = self.db.q("SELECT id, product_id, price_cny FROM doc_lines WHERE doc_id=?", doc_id)
        pieces = self._pieces(doc_id)
        per = (d["cargo_usd"] or 0) / pieces if pieces else 0
        for l in lines:
            if not l["price_cny"]:
                continue
            unit = int(round(l["price_cny"] * (d["rate_cny"] or 0) + per * (d["rate_usd"] or 0)))
            self.db.run("UPDATE doc_lines SET cost=?, cargo_usd=? WHERE id=?", unit, round(per, 4), l["id"])
            latest = self.db.one("SELECT d.id FROM docs d JOIN doc_lines x ON x.doc_id=d.id WHERE d.type='supply' "
                                 "AND d.status='received' AND x.product_id=? AND x.price_cny>0 ORDER BY d.id DESC LIMIT 1",
                                 l["product_id"])
            if unit and latest and latest["id"] == doc_id:
                self.db.run("UPDATE products SET cost=?, cost_cny=0, cost_usd=0 WHERE id=?", unit, l["product_id"])

    def set_batch(self, user: dict, doc_id, data: dict) -> dict:
        """Cargo and rates of a batch, also after it arrived: the cost is counted again."""
        need(user, 3)
        with self.db.tx():
            d = self.doc(doc_id)
            if d["type"] != "supply" or d["status"] == "canceled":
                raise SkladError("Это не партия товара")
            self._batch_money(d["id"], data)
            if d["status"] == "received":
                self.batch_cost(d["id"])
            return self.doc(d["id"])

    def batches(self, user: dict, pid) -> list[dict]:
        need(user, 3)
        pid = self.product(pid)["id"]
        rows = self.db.q("SELECT d.id doc, d.status, d.created_at, d.batch_no, d.rate_cny, d.rate_usd, "
                         "l.qty, l.done_qty, l.defect_qty, l.price_cny, l.cargo_usd, l.cost FROM doc_lines l JOIN docs d ON d.id=l.doc_id "
                         "WHERE d.type='supply' AND d.status<>'canceled' AND l.product_id=? AND (l.price_cny>0 OR l.cost>0) "
                         "ORDER BY d.id", pid)
        for n, r in enumerate(rows, 1):
            r["number"] = r.pop("batch_no") or n
        return rows

    # ---------------------------------------------------------------- cost price in yuan and dollars
    def rates(self) -> dict:
        return {k: float(self.db.setting("rate_" + k, "0") or 0) for k in ("cny", "usd")}

    def set_rates(self, user: dict, cny, usd) -> dict:
        need(user, 3)
        with self.db.tx():
            cny, usd = money_value(cny, "Курс юаня"), money_value(usd, "Курс доллара")
            self.db.set_setting("rate_cny", cny)
            self.db.set_setting("rate_usd", usd)
            # prices typed in a currency follow the new rate; without that rate the old sum stays
            self.db.run("UPDATE products SET cost=CAST(ROUND(cost_cny*?+cost_usd*?) AS INTEGER) "
                        "WHERE (cost_cny>0 OR cost_usd>0) AND (cost_cny=0 OR ?>0) AND (cost_usd=0 OR ?>0)",
                        cny, usd, cny, usd)
        return self.rates()

    def set_cost(self, user: dict, ids: list, cny=0, usd=0, cost=0, keep=False) -> int:
        """Yuan and dollars are added together (the goods and their delivery); without them the sum is typed.
        keep: for many products at once, an empty currency field leaves what each product already has."""
        need(user, 3)
        cny, usd = money_value(cny, "Цена в юанях"), money_value(usd, "Цена в долларах")
        rate = self.rates()
        if cny and not rate["cny"]:
            raise SkladError("Сначала впишите курс юаня")
        if usd and not rate["usd"]:
            raise SkladError("Сначала впишите курс доллара")
        typed = money_value(cost, "Себестоимость")
        total = 0
        with self.db.tx():
            for pid in ids:
                p = self.product(pid)
                one_cny, one_usd = cny, usd
                if keep and (cny or usd):
                    one_cny, one_usd = cny or p["cost_cny"], usd or p["cost_usd"]
                    if (one_cny and not rate["cny"]) or (one_usd and not rate["usd"]):
                        raise SkladError("Сначала впишите курс")
                total = round(one_cny * rate["cny"] + one_usd * rate["usd"]) if one_cny or one_usd else round(typed)
                self.db.run("UPDATE products SET cost=?, cost_cny=?, cost_usd=? WHERE id=?",
                            total, one_cny, one_usd, p["id"])
        return total

    def set_price(self, user: dict, ids: list, price) -> int:
        """The selling price typed by the owner; without it the average price of the last 30 days is used."""
        need(user, 3)
        value = round(money_value(price, "Цена продажи"))
        with self.db.tx():
            for pid in ids:
                self.db.run("UPDATE products SET price=? WHERE id=?", value, self.product(pid)["id"])
        return value

    def set_comm(self, user: dict, ids: list, pct) -> float:
        """The Uzum commission of a category in percent, typed by the owner; empty = taken from the sales."""
        need(user, 3)
        value = round(money_value(pct, "Комиссия"), 2)
        if value > 100:
            raise SkladError("Комиссия не может быть больше 100%")
        with self.db.tx():
            for pid in ids:
                self.db.run("UPDATE products SET comm_pct=? WHERE id=?", value, self.product(pid)["id"])
        return value

    def set_photo(self, user: dict, pid: int, name: str) -> str:
        need(user, 2)
        old = self.product(pid)["photo"]
        self.db.run("UPDATE products SET photo=? WHERE id=?", name, pid)
        return old

    def make_barcodes(self, user: dict) -> int:
        """Give a code to every product without one, so that labels can be printed and scanned."""
        need(user, 2)
        with self.db.tx():
            empty = self.db.q("SELECT id FROM products WHERE barcode='' AND archived=0")
            for r in empty:
                self.db.run("UPDATE products SET barcode=? WHERE id=?", f"2{r['id']:011d}", r["id"])
            return len(empty)

    def labels(self, user: dict) -> list[dict]:
        """One row per Uzum SKU (as on the cabinet's label page), then our own goods that Uzum does not know."""
        need(user, 1)
        own = {r["grp"]: r for r in self.db.q("SELECT * FROM card_names")}
        items, seen = [], set()
        for r in self.db.q("SELECT u.*, p.id pid, p.name pname, p.barcode pcode, p.article particle, p.photo pphoto "
                           "FROM uzum_skus u JOIN products p ON p.id=u.product_id WHERE p.archived=0 "
                           "ORDER BY u.shop, u.title, u.sku_id"):
            seen.add(r["pid"])
            named = own.get(f"u{r['shop_id']}-{r['uz_product']}", {}) if r["uz_product"] else {}
            items.append({"key": f"s{r['sku_id']}", "product_id": r["pid"], "shop": r["shop"] or "",
                          "name": named.get("ru") or r["uz_title"] or r["pname"],
                          "name_uz": named.get("uz") or r["uz_title_uz"] or "",
                          "variant": r["variant"] or "", "variant_uz": r["variant_uz"] or "",
                          "code": sku_code(r) or r["particle"] or "",
                          "barcode": r["barcode"] or r["pcode"] or "",
                          "image": "/photo/" + r["pphoto"] if r["pphoto"] else r["image"] or ""})
        for p in self.db.q("SELECT * FROM products WHERE archived=0 ORDER BY name"):
            if p["id"] not in seen:
                items.append({"key": f"p{p['id']}", "product_id": p["id"], "shop": "", "name": p["name"], "name_uz": "",
                              "variant": "", "variant_uz": "", "code": p["article"] or "", "barcode": p["barcode"] or "",
                              "image": "/photo/" + p["photo"] if p["photo"] else ""})
        return items

    def receive_labels(self, user: dict, data: dict) -> dict:
        """The employee glued the labels and counted: those pieces go to our warehouse."""
        need(user, 1)
        total: dict[int, int] = {}
        for line in data.get("lines") or []:
            pid = self.product(line.get("product_id"))["id"]
            qty = as_int(line.get("qty", 0) or 0, "Количество")
            if qty:
                total[pid] = total.get(pid, 0) + qty  # one product can be sold in two shops
        return self.create_doc(user, {
            "type": "supply", "arrived": True, "warehouse_id": data.get("warehouse_id") or self.warehouses()[0]["id"],
            "client_key": data.get("client_key"), "comment": "Приход после наклейки этикеток",
            "lines": [{"product_id": pid, "qty": qty} for pid, qty in total.items()]}, labels=True)

    def set_cell(self, user: dict, pid: int, wid: int, cell: str):
        need(user, 1)
        self.product(pid)
        self.warehouse(wid)
        self.db.run("INSERT INTO cells(product_id,warehouse_id,cell) VALUES(?,?,?) "
                    "ON CONFLICT(product_id,warehouse_id) DO UPDATE SET cell=excluded.cell", pid, wid, clean(cell, 30))

    def archive_product(self, user: dict, pid: int):
        need(user, 3)
        with self.db.tx():
            p = self.product(pid)
            if self.db.one("SELECT SUM(qty) s FROM moves WHERE product_id=?", pid)["s"]:
                raise SkladError("Нельзя убрать товар, пока он есть на складе")
            marks = ",".join("?" * len(OPEN_STATUSES))
            if self.db.one(f"SELECT 1 FROM doc_lines l JOIN docs d ON d.id=l.doc_id WHERE l.product_id=? "
                           f"AND d.status IN ({marks})", pid, *OPEN_STATUSES):
                raise SkladError("Товар есть в незавершённой операции")
            self.db.run("UPDATE products SET archived=1 WHERE id=?", pid)
            self.event(user["id"], None, f"Товар убран: {p['name']}")

    # ---------------------------------------------------------------- balances
    def balance(self, pid: int, wid: int, bucket: str = "good") -> int:
        return self.db.one("SELECT COALESCE(SUM(qty),0) s FROM moves WHERE product_id=? AND warehouse_id=? AND bucket=?",
                           pid, wid, bucket)["s"]

    def reserved(self, pid: int, wid: int, except_doc: int = 0) -> int:
        return self.db.one("SELECT COALESCE(SUM(l.qty),0) s FROM doc_lines l JOIN docs d ON d.id=l.doc_id "
                           "WHERE d.type IN ('ship','transfer') AND d.status='planned' AND d.id<>? "
                           "AND l.product_id=? AND d.warehouse_id=?", except_doc, pid, wid)["s"]

    def total_good(self, pid: int) -> int:
        return self.db.one("SELECT COALESCE(SUM(qty),0) s FROM moves WHERE product_id=? AND bucket='good'", pid)["s"]

    def set_lang(self, user: dict, lang: str):
        need(user, 1)
        if lang not in ("ru", "uz"):
            raise SkladError("Неверные данные запроса")
        self.db.run("UPDATE users SET lang=? WHERE id=?", lang, user["id"])

    def card_name(self, user: dict, group: str, ru: str, uz: str):
        """Our own name of a card in both languages; an empty field brings back the Uzum name."""
        need(user, 2)
        group = clean(group, 60)
        if not group:
            raise SkladError("Неверные данные запроса")
        ru, uz = clean(ru, 120), clean(uz, 120)
        self.db.run("INSERT OR REPLACE INTO card_names(grp,ru,uz) VALUES(?,?,?)", group, ru, uz)

    def stock(self, user: dict, warehouse_id: int | None = None) -> list[dict]:
        need(user, 1)
        wid = self.warehouse(warehouse_id)["id"] if warehouse_id else None

        def grouped(sql: str, *args) -> dict:
            return {r["product_id"]: r["n"] for r in self.db.q(sql, *args)}

        def where(column: str) -> tuple[str, tuple]:
            return (f" AND {column}=?", (wid,)) if wid else ("", ())

        f, a = where("warehouse_id")
        good = grouped(f"SELECT product_id, SUM(qty) n FROM moves WHERE bucket='good'{f} GROUP BY product_id", *a)
        bad = grouped(f"SELECT product_id, SUM(qty) n FROM moves WHERE bucket='defect'{f} GROUP BY product_id", *a)
        base = "SELECT l.product_id, SUM(l.qty) n FROM doc_lines l JOIN docs d ON d.id=l.doc_id WHERE "
        f, a = where("d.warehouse_id")
        reserve = grouped(base + f"d.type IN ('ship','transfer') AND d.status='planned'{f} GROUP BY l.product_id", *a)
        leaving = grouped(base + f"d.type='ship' AND d.status='sent'{f} GROUP BY l.product_id", *a)
        inbound = grouped(base + f"d.type='supply' AND d.status IN ('planned','transit'){f} GROUP BY l.product_id", *a)
        f, a = where("d.to_warehouse_id")
        moving = grouped(base + f"d.type='transfer' AND d.status='sent'{f} GROUP BY l.product_id", *a)
        since = now() - 30 * 86400
        f, a = where("m.warehouse_id")
        shipped = grouped("SELECT m.product_id, -SUM(m.qty) n FROM moves m JOIN docs d ON d.id=m.doc_id "
                          f"WHERE d.type='ship' AND m.created_at>?{f} GROUP BY m.product_id", since, *a)
        # sales outside Uzum: goods sent to Uzum warehouses are not sold yet
        f, a = where("m.warehouse_id")
        direct = grouped("SELECT m.product_id, -SUM(m.qty) n FROM moves m JOIN docs d ON d.id=m.doc_id "
                         f"WHERE d.type='ship' AND d.channel<>'uzum' AND m.created_at>?{f} GROUP BY m.product_id", since, *a)
        shops: dict[int, list[str]] = {}
        for r in self.db.q("SELECT DISTINCT product_id, shop FROM uzum_skus ORDER BY shop"):
            shops.setdefault(r["product_id"], []).append(r["shop"])
        by_shop: dict[int, list] = {}  # [IP, shop, FBO, FBS, sold, SKU numbers] so the screen can show one IP or one shop
        for r in self.db.q("SELECT product_id, account, shop, SUM(fbo) fbo, SUM(fbs) fbs, SUM(sold30) sold, "
                           "GROUP_CONCAT(sku_id, ' ') skus, SUM(COALESCE(paid_amount,0)) paid FROM uzum_skus "
                           "GROUP BY product_id, account, shop ORDER BY account, shop"):
            by_shop.setdefault(r["product_id"], []).append(
                [r["account"], r["shop"], r["fbo"], r["fbs"], r["sold"] or 0, r["skus"] or "", r["paid"] or 0])
        cells: dict[int, list[str]] = {}
        f, a = where("warehouse_id")
        for r in self.db.q(f"SELECT * FROM cells WHERE cell<>''{f} ORDER BY warehouse_id", *a):
            cells.setdefault(r["product_id"], []).append(r["cell"])

        places: dict[int, list[str]] = {}  # shelves where the boxes of the product stand
        f, a = where("b.warehouse_id")
        for r in self.db.q("SELECT DISTINCT i.product_id, b.place FROM box_items i JOIN boxes b ON b.id=i.box_id "
                           f"WHERE i.qty>0 AND b.place<>''{f} ORDER BY b.place", *a):
            places.setdefault(r["product_id"], []).append(r["place"])

        images = {r["product_id"]: r["image"] for r in self.db.q(
            "SELECT product_id, MAX(image) image FROM uzum_skus GROUP BY product_id")}
        uzum = {r["product_id"]: r for r in self.db.q(
            "SELECT product_id, SUM(fbo) fbo, SUM(fbs) fbs, MAX(fbs_on) fbs_on, MAX(dbs_on) dbs_on, SUM(sold30) sold, "
            "SUM(MAX(COALESCE(sold60,0), COALESCE(sold30,0))) sold60, SUM(MAX(COALESCE(sold_all,0), COALESCE(sold60,0), COALESCE(sold30,0))) sold_all, "
            "COALESCE(SUM(rev30),0) rev30, COALESCE(SUM(rev60),0) rev60 FROM uzum_skus GROUP BY product_id")}

        # what the pieces sold in 30 days really earned: by product, by Uzum card and by category (for goods never sold)
        sums = ("SUM(price30*sold30) pw, SUM(comm30*sold30) cw, SUM(log30*sold30) lw, "
                "SUM(CASE WHEN price30>0 THEN sold30 ELSE 0 END) sw")
        econ = {r["product_id"]: r for r in self.db.q(f"SELECT product_id, {sums} FROM uzum_skus WHERE sold30>0 GROUP BY product_id")}
        card_econ = {(r["shop_id"], r["uz_product"]): r for r in self.db.q(
            f"SELECT shop_id, uz_product, {sums} FROM uzum_skus WHERE sold30>0 AND uz_product IS NOT NULL GROUP BY shop_id, uz_product")}
        cat_econ = {r["category"]: r for r in self.db.q(
            f"SELECT category, {sums} FROM uzum_skus WHERE sold30>0 AND category<>'' GROUP BY category")}

        cards: dict[int, dict] = {}
        for r in self.db.q("SELECT product_id, shop_id, uz_product, uz_title, variant, uz_title_uz, variant_uz, title, uz_sku, sku_title, "
                           "category, card_price, card_comm, card_comm_min FROM uzum_skus "
                           "ORDER BY sku_id"):
            cards.setdefault(r["product_id"], r)

        named = {r["grp"]: r for r in self.db.q("SELECT * FROM card_names")}
        temps = {r["id"]: r["temp"] for r in self.db.q("SELECT id, temp FROM products WHERE temp<>''")}

        def names(pid: int) -> dict:
            c = cards.get(pid, {})
            group = f"u{c['shop_id']}-{c['uz_product']}" if c.get("uz_product") else temps.get(pid) or f"p{pid}"
            own = named.get(group, {})
            return {"group": group, "card": own.get("ru") or c.get("uz_title") or "",
                    "card_uz": own.get("uz") or c.get("uz_title_uz") or "",
                    "variant": c.get("variant") or "", "variant_uz": c.get("variant_uz") or "", "sku": sku_code(c)}

        rows = []
        for p in self.db.q("SELECT * FROM products WHERE archived=0 ORDER BY name"):
            pid = p["id"]
            have, res = good.get(pid, 0), reserve.get(pid, 0)
            coming = inbound.get(pid, 0) + moving.get(pid, 0)
            sold = shipped.get(pid, 0)
            for_sale = max(have - res, 0)
            sales_known = pid in uzum and uzum[pid]["sold"] is not None
            if sales_known:  # Uzum sales plus our own sales; the stock in Uzum counts too
                sold = uzum[pid]["sold"] + direct.get(pid, 0)
                for_sale = max(have - res, uzum[pid]["fbs"], 0) + uzum[pid]["fbo"]
            total_have = have if not wid else self.total_good(pid)
            row = {
                "id": pid, "name": p["name"], "article": p["article"], "barcode": p["barcode"],
                "image": f"/photo/{p['photo']}" if p["photo"] else picture(images.get(pid)),
                "shops": shops.get(pid, []), "uz": by_shop.get(pid, []), "sold": max(sold, 0), "sales_known": sales_known,
                "paid": sum(x[6] for x in by_shop.get(pid, [])),
                "card": cards.get(pid, {}).get("uz_title") or "",
                "sold60": (uzum[pid]["sold60"] or 0) if pid in uzum else 0,
                "sold_all": (uzum[pid]["sold_all"] or 0) if pid in uzum else 0,
                **names(pid),
                "category": p["category"], "min_qty": p["min_qty"], "per_box": p["per_box"] or 0, "full_box": p["full_box"] or 0,
                "temp": p["temp"] or "", "cell": ", ".join(cells.get(pid, [])),
                "places": ", ".join(places.get(pid, [])),
                "good": have, "reserve": res, "available": have - res, "inbound": coming,
                "outbound": leaving.get(pid, 0), "defect": bad.get(pid, 0),
                # FBS/DBS is what Uzum offers from our own shelf, so it is not added a second time
                "total": have + coming + leaving.get(pid, 0) + (0 if wid or pid not in uzum else uzum[pid]["fbo"]),
                "on_uzum": pid in uzum,
                "fbo": uzum[pid]["fbo"] if pid in uzum else 0,
                "fbs": uzum[pid]["fbs"] if pid in uzum else 0,
                "schemes": "+".join(n for n, on in (("FBS", uzum.get(pid, {}).get("fbs_on")),
                                                    ("DBS", uzum.get(pid, {}).get("dbs_on"))) if on),
                "oversold": not wid and pid in uzum and uzum[pid]["fbs"] > max(have - res, 0),
                "days": int(for_sale * 30 / sold) if sold > 0 else None,
                "low": p["min_qty"] > 0 and total_have <= p["min_qty"],
                "stale": have > 0 and sold <= 0 and p["created_at"] < since,
            }
            if user["role"] == "owner":
                row.update(cost=p["cost"], cost_cny=p["cost_cny"], cost_usd=p["cost_usd"])
                e, c0 = econ.get(pid), cards.get(pid) or {}
                card_e = card_econ.get((c0.get("shop_id"), c0.get("uz_product"))) if c0.get("uz_product") else None
                kind = c0.get("category") or p["category"]
                cat_e = cat_econ.get(kind) if kind else None
                src, use = "", None
                for name, cand in (("uzum", e), ("card", card_e), ("category", cat_e)):
                    if cand and cand["sw"] and cand["pw"]:
                        src, use = name, cand
                        break
                priced = next((x for x in (e, card_e) if x and x["sw"] and x["pw"]), None)
                price_uzum = round(priced["pw"] / priced["sw"]) if priced else 0
                price_card = c0.get("card_price") or 0  # the price written in the card now, when nothing was sold yet
                logistics = round(use["lw"] / use["sw"]) if use and src != "category" else 0
                comm_auto = round(use["cw"] * 100 / use["pw"], 1) if use else 0
                if c0.get("card_comm"):  # the commission written in this SKU's Uzum card comes first, not an average
                    comm_auto, src = c0["card_comm"], "cardapi"
                row.update(price_own=p["price"], price_uzum=price_uzum or price_card,
                           price=p["price"] or price_uzum or price_card,
                           comm_manual=p["comm_pct"] or 0, comm_auto=comm_auto, comm_src=src, logi=logistics,
                           rev30=uzum[pid]["rev30"] if pid in uzum else 0, rev60=uzum[pid]["rev60"] if pid in uzum else 0,
                           uz_category=c0.get("category") or "",
                           comm_range=[c0.get("card_comm_min") or 0, c0.get("card_comm") or 0])
            rows.append(row)
        return rows

    def card(self, user: dict, pid: int) -> dict:
        need(user, 1)
        p = self.product(pid)
        if user["role"] != "owner":
            for key in ("cost", "cost_cny", "cost_usd"):
                p.pop(key, None)
            p.pop("price", None)
        cells = {r["warehouse_id"]: r["cell"] for r in self.db.q("SELECT * FROM cells WHERE product_id=?", p["id"])}
        places = [{"id": w["id"], "name": w["name"], "good": self.balance(p["id"], w["id"]),
                   "reserve": self.reserved(p["id"], w["id"]), "defect": self.balance(p["id"], w["id"], "defect"),
                   "cell": cells.get(w["id"], "")} for w in self.warehouses()]
        history = self.db.q(
            "SELECT m.created_at at, m.qty, m.bucket, d.id doc_id, d.type, w.name warehouse, u.name user "
            "FROM moves m JOIN docs d ON d.id=m.doc_id JOIN warehouses w ON w.id=m.warehouse_id "
            "LEFT JOIN users u ON u.id=m.user_id WHERE m.product_id=? ORDER BY m.id DESC LIMIT 100", p["id"])
        uzum = self.db.q("SELECT sku_id, account, shop, title, fbo, fbs, fbs_on, dbs_on, listed, image FROM uzum_skus "
                         "WHERE product_id=? ORDER BY shop", p["id"])
        for u in uzum:
            u["image"] = picture(u["image"])
        boxes = self.db.q("SELECT b.id, b.place, i.qty, w.name warehouse FROM box_items i JOIN boxes b ON b.id=i.box_id "
                          "JOIN warehouses w ON w.id=b.warehouse_id WHERE i.product_id=? AND i.qty>0 "
                          "ORDER BY b.received, b.id", p["id"])
        return {"product": p, "places": places, "history": history, "uzum": uzum, "boxes": boxes}

    # ---------------------------------------------------------------- operations
    def move(self, doc_id: int, pid: int, wid: int, qty: int, user: dict, bucket: str = "good"):
        if not qty:
            return
        if qty < 0 and self.balance(pid, wid, bucket) + qty < 0:
            have = self.balance(pid, wid, bucket)
            raise SkladError(f"«{self.product(pid)['name']}»: на складе только {have}, нужно {-qty}")
        self.db.run("INSERT INTO moves(doc_id,product_id,warehouse_id,bucket,qty,created_at,user_id) VALUES(?,?,?,?,?,?,?)",
                    doc_id, pid, wid, bucket, qty, now(), user["id"])
        if bucket == "good":
            self._boxes_follow(doc_id, pid, wid, qty, user)

    def _check_free(self, pid: int, wid: int, qty: int, except_doc: int = 0):
        held = self.reserved(pid, wid, except_doc)
        free = self.balance(pid, wid) - held
        if qty > free:
            note = f" (в резерве {held})" if held else ""
            raise SkladError(f"«{self.product(pid)['name']}»: на вашем складе свободно {max(free, 0)}, а нужно {qty}{note}. "
                             "Сначала внесите товар: «Приход»")

    def doc(self, doc_id) -> dict:
        d = self.db.one("SELECT d.*, w.name warehouse, w2.name to_warehouse, u.name author, u2.name editor FROM docs d "
                        "LEFT JOIN warehouses w ON w.id=d.warehouse_id LEFT JOIN warehouses w2 ON w2.id=d.to_warehouse_id "
                        "LEFT JOIN users u ON u.id=d.created_by LEFT JOIN users u2 ON u2.id=d.updated_by WHERE d.id=?",
                        as_int(doc_id, "Номер операции", 1))
        if not d:
            raise SkladError("Операция не найдена")
        d["lines"] = self.db.q("SELECT l.id, l.doc_id, l.product_id, l.qty, l.done_qty, l.defect_qty, l.bucket, "
                               "l.price_cny, l.yuan, l.cargo_usd, l.cost, p.name, p.article, p.barcode, p.temp FROM doc_lines l "
                               "JOIN products p ON p.id=l.product_id WHERE l.doc_id=? ORDER BY l.id", d["id"])
        d.pop("client_key", None)
        d.pop("partner_id", None)
        return d

    def docs(self, user: dict, open_only: bool = False, limit: int = 100) -> list[dict]:
        need(user, 1)
        marks = ",".join("?" * len(OPEN_STATUSES))
        if open_only:
            ids = self.db.q(f"SELECT id FROM docs WHERE status IN ({marks}) ORDER BY id DESC", *OPEN_STATUSES)
        else:  # the latest ones, and every unfinished one however old
            ids = self.db.q(f"SELECT id FROM docs WHERE status IN ({marks}) OR id IN "
                            "(SELECT id FROM docs ORDER BY id DESC LIMIT ?) ORDER BY id DESC",
                            *OPEN_STATUSES, min(max(limit, 1), 500))
        out = [self.doc(r["id"]) for r in ids]
        linked: dict[int, list] = {}
        for r in self.db.q("SELECT doc_id, number, shop, status_text, total, accepted, done FROM uzum_invoices "
                           "WHERE doc_id IS NOT NULL ORDER BY id"):
            linked.setdefault(r.pop("doc_id"), []).append(r)
        for d in out:
            d["invoices"] = linked.get(d["id"], [])
        return out

    def title(self, d: dict) -> str:
        return f"{TYPES[d['type']]} №{d['id']}"

    def _summary(self, d: dict, limit: int = 12) -> str:
        lines = [f"• {l['name']} — {l['qty']} шт" + (f", брак {l['defect_qty']} шт" if l["defect_qty"] else "")
                 for l in d["lines"][:limit]]
        if len(d["lines"]) > limit:
            lines.append(f"…и ещё {len(d['lines']) - limit}")
        return "\n".join(lines)

    def create_doc(self, user: dict, data: dict, labels: bool = False) -> dict:
        kind = data.get("type")
        if kind not in TYPES:
            raise SkladError("Неизвестная операция")
        need(user, 1 if labels else CREATE_RANK[kind])  # who glues the labels also takes the pieces in
        key = clean(data.get("client_key"), 60) or None
        with self.db.tx():
            if key:
                twin = self.db.one("SELECT id FROM docs WHERE client_key=?", key)
                if twin:
                    return self.doc(twin["id"])
            wid = self.warehouse(data.get("warehouse_id"))["id"]
            to_wid = None
            if kind == "transfer":
                to_wid = self.warehouse(data.get("to_warehouse_id"))["id"]
                if to_wid == wid:
                    raise SkladError("Выберите другой склад назначения")
            channel = data.get("channel") if kind == "ship" else ""
            if kind == "ship" and channel not in CHANNELS:
                raise SkladError("Выберите, куда отгружаете")
            eta = clean(data.get("eta"), 10)
            if eta:
                try:
                    datetime.strptime(eta, "%Y-%m-%d")
                except ValueError:
                    raise SkladError("Дата должна быть в виде ГГГГ-ММ-ДД") from None
            comment = clean(data.get("comment"), 500)
            if kind == "writeoff" and not comment:
                raise SkladError("Напишите причину списания")

            raw = data.get("lines") or []
            if not isinstance(raw, list) or not raw or len(raw) > 2000:
                raise SkladError("Добавьте хотя бы один товар")
            boss = is_boss(user)
            yuan: dict[int, float] = {}  # product -> price of one piece in yuan, a supply only
            lines, seen = [], set()
            for item in raw:
                p = self.product(item.get("product_id"))
                bucket = "defect" if item.get("bucket") == "defect" and kind == "writeoff" else "good"
                if (p["id"], bucket) in seen:
                    raise SkladError(f"«{p['name']}» добавлен дважды")
                seen.add((p["id"], bucket))
                if kind == "supply" and boss and item.get("price_cny"):
                    yuan[p["id"]] = money_value(item.get("price_cny"), f"{p['name']}: цена в юанях")
                if kind == "count":  # two unapproved counts would correct the same shortage twice
                    other = self.db.one("SELECT d.id FROM docs d JOIN doc_lines l ON l.doc_id=d.id WHERE d.type='count' "
                                        "AND d.status='pending' AND d.warehouse_id=? AND l.product_id=?", wid, p["id"])
                    if other:
                        raise SkladError(f"«{p['name']}» уже посчитан в пересчёте №{other['id']}: его ещё не подтвердили")
                qty = as_int(item.get("qty", 0), p["name"], 0 if kind in ("count", "return") else 1)
                defect = as_int(item.get("defect_qty", 0) or 0, p["name"]) if kind == "return" else 0
                if kind == "return" and qty + defect == 0:
                    raise SkladError(f"«{p['name']}»: укажите количество")
                lines.append((p["id"], qty, defect, bucket))

            if kind == "ship" and data.get("add_missing"):
                need(user, 2)  # taking goods in is the senior's right, here too
                short = [{"product_id": pid, "qty": qty - (self.balance(pid, wid) - self.reserved(pid, wid))}
                         for pid, qty, _, _ in lines]
                short = [line for line in short if line["qty"] > 0]
                if short:
                    self.create_doc(user, {"type": "supply", "arrived": True, "warehouse_id": wid, "lines": short,
                                           "comment": "Лежало на складе, внесено при отгрузке"})

            status = {"supply": "transit", "ship": "planned", "transfer": "planned",
                      "return": "done", "writeoff": "pending", "count": "pending"}[kind]
            if kind == "supply" and data.get("planned"):
                status = "planned"
            doc_id = self.db.run(
                "INSERT INTO docs(type,status,warehouse_id,to_warehouse_id,party,channel,eta,comment,created_by,created_at,"
                "updated_at,updated_by,client_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                kind, status, wid, to_wid, clean(data.get("party"), 100), channel, eta, comment,
                user["id"], now(), now(), user["id"], key)
            if kind == "supply" and boss:  # the batch keeps the rates of its own day
                rate = self.rates()
                self.db.run("UPDATE docs SET rate_cny=?, rate_usd=?, cargo_usd=? WHERE id=?",
                            money_value(data.get("rate_cny") or rate["cny"], "Курс юаня"),
                            money_value(data.get("rate_usd") or rate["usd"], "Курс доллара"),
                            money_value(data.get("cargo_usd") or 0, "Карго"), doc_id)
            for pid, qty, defect, bucket in lines:
                expected = self.balance(pid, wid) if kind == "count" else None
                if kind in ("ship", "transfer"):
                    self._check_free(pid, wid, qty, except_doc=doc_id)
                if kind == "writeoff" and self.balance(pid, wid, bucket) < qty:
                    raise SkladError(f"«{self.product(pid)['name']}»: столько нет на складе")
                self.db.run("INSERT INTO doc_lines(doc_id,product_id,qty,done_qty,defect_qty,bucket,price_cny) "
                            "VALUES(?,?,?,?,?,?,?)", doc_id, pid, qty, expected, defect, bucket, yuan.get(pid, 0))
                if kind == "return":
                    self.db.run("UPDATE doc_lines SET cost=(SELECT cost FROM products WHERE id=?) WHERE doc_id=? "
                                "AND product_id=?", pid, doc_id, pid)
                    self.move(doc_id, pid, wid, qty, user)
                    self.move(doc_id, pid, wid, defect, user, "defect")

            d = self.doc(doc_id)
            self.event(user["id"], doc_id, f"{self.title(d)}: создано")
            if kind == "supply" and data.get("arrived"):  # the goods are already here: take them in at once
                return self.act(user, doc_id, "receive", {})
            if kind == "count" and data.get("apply"):  # the owner corrects the number right away
                need(user, 3)
                return self.act(user, doc_id, "approve", {})
            if kind == "ship" and data.get("sent"):  # handed over: written off now, no buttons to press
                self.act(user, doc_id, "send", {})
                note = self.box_note(doc_id)  # the comment says which boxes the goods were taken from
                if note:
                    self.db.run("UPDATE docs SET comment=? WHERE id=?", (comment + " · " if comment else "") + note, doc_id)
                if channel != "uzum":  # Uzum ones wait until the warehouse accepts the invoice
                    self.db.run("UPDATE docs SET status='done' WHERE id=?", doc_id)
                return self.doc(doc_id)
            who = user["name"]
            if kind == "supply":
                head = "🚚 Товар в пути" if status == "transit" else "📝 План поставки"
                self.notify(f"{head} · {self.title(d)}" + (f"\nОжидаем: {eta}" if eta else "") + f"\n{self._summary(d)}\nДобавил: {who}", "transit")
            elif kind == "ship":
                self.notify(f"📋 Задание: собрать отгрузку №{doc_id} ({CHANNELS[channel]})\nСклад: {d['warehouse']}\n{self._summary(d)}\nСоздал: {who}", "task")
            elif kind == "transfer":
                self.notify(f"📋 Задание: перемещение №{doc_id}\n{d['warehouse']} → {d['to_warehouse']}\n{self._summary(d)}", "task")
            elif kind == "return":
                self.notify(f"↩️ {self.title(d)} принят на склад «{d['warehouse']}»\n{self._summary(d)}\nПринял: {who}", "return")
            elif kind == "writeoff":
                self.notify(f"⚠️ Списание №{doc_id} ждёт подтверждения\nПричина: {comment}\n{self._summary(d)}\nСоздал: {who}", "task")
            elif RANK[user["role"]] >= 3:
                return self.act(user, doc_id, "approve", {})
            else:
                diff = [f"• {l['name']}: было {l['done_qty']}, насчитали {l['qty']}" for l in d["lines"] if l["qty"] != l["done_qty"]]
                self.notify(f"🔎 Пересчёт №{doc_id} ждёт подтверждения (расхождений: {len(diff)})\n" + "\n".join(diff[:12]) + f"\nСчитал: {who}", "task")
            return self.doc(doc_id)

    ALLOWED = {
        ("supply", "planned"): {"send": 2, "receive": 1, "cancel": 2},
        ("supply", "transit"): {"receive": 1, "cancel": 2},
        ("ship", "planned"): {"send": 1, "cancel": 2},
        ("ship", "sent"): {"deliver": 2, "cancel": 2},
        ("transfer", "planned"): {"send": 1, "cancel": 2},
        ("transfer", "sent"): {"receive": 1, "cancel": 2},
        ("writeoff", "pending"): {"approve": 2, "cancel": 2},
        ("count", "pending"): {"approve": 3, "cancel": 3},
    }

    def actions(self, user: dict, d: dict) -> list[str]:
        return [a for a, rank in self.ALLOWED.get((d["type"], d["status"]), {}).items() if RANK[user["role"]] >= rank]

    def undo(self, user: dict, doc_id) -> dict:
        """Take back a finished operation: stock returns to what it was without it."""
        need(user, 3)
        with self.db.tx():
            d = self.doc(doc_id)
            if d["status"] not in ("done", "received") or d["type"] not in ("supply", "ship", "return", "writeoff", "count", "transfer"):
                raise SkladError(f"{self.title(d)}: эту операцию нельзя отменить")
            moves = self.db.q("SELECT product_id, warehouse_id, bucket, SUM(qty) n FROM moves WHERE doc_id=? "
                              "GROUP BY product_id, warehouse_id, bucket ORDER BY SUM(qty)", d["id"])
            for m in moves:  # raises if the goods have already left the warehouse
                self.move(d["id"], m["product_id"], m["warehouse_id"], -m["n"], user, m["bucket"])
            self.db.run("UPDATE uzum_invoices SET doc_id=NULL WHERE doc_id=?", d["id"])
            self.db.run("UPDATE uzum_returns SET doc_id=NULL, work='' WHERE doc_id=?", d["id"])
            self.db.run("UPDATE docs SET status='canceled', client_key=NULL, updated_at=?, updated_by=? WHERE id=?",
                        now(), user["id"], d["id"])
            self.event(user["id"], d["id"], f"{self.title(d)}: отменено")
            self.notify(f"✖️ {self.title(d)} отменена ({user['name']}), остатки возвращены")
            return self.doc(d["id"])

    def act(self, user: dict, doc_id: int, action: str, data: dict) -> dict:
        if action == "undo":
            return self.undo(user, doc_id)
        with self.db.tx():
            d = self.doc(doc_id)
            allowed = self.ALLOWED.get((d["type"], d["status"]), {})
            if action not in allowed:
                raise SkladError(f"{self.title(d)} уже в статусе «{STATUS_NAMES[d['status']]}». Обновите список.")
            need(user, allowed[action])
            kind, wid, who = d["type"], d["warehouse_id"], user["name"]
            touched = [l["product_id"] for l in d["lines"]]
            before = {pid: self.total_good(pid) for pid in touched}
            message = ""

            if action == "cancel":
                status = "canceled"
                if d["status"] == "sent":  # goods come back to the warehouse they left
                    for l in d["lines"]:
                        self.move(d["id"], l["product_id"], wid, l["qty"], user)
                    self.db.run("UPDATE uzum_invoices SET doc_id=NULL WHERE doc_id=?", d["id"])
                message = f"✖️ {self.title(d)} отменена ({who})"
            elif kind == "supply" and action == "send":
                status = "transit"
                message = f"🚚 {self.title(d)} выехала, товар в пути\n{self._summary(d)}"
            elif kind == "supply" and action == "receive":
                status = "received"
                if is_boss(user) and any(data.get(k) not in (None, "") for k in ("cargo_usd", "rate_cny", "rate_usd")):
                    self._batch_money(d["id"], data)
                got = {int(x["line_id"]): x for x in data.get("lines") or []}
                notes, rest = [], []
                for l in d["lines"]:
                    x = got.get(l["id"], {})
                    good = as_int(x.get("done_qty", l["qty"]), l["name"])
                    bad = as_int(x.get("defect_qty", 0) or 0, l["name"])
                    self.move(d["id"], l["product_id"], wid, good, user)
                    self.move(d["id"], l["product_id"], wid, bad, user, "defect")
                    self.db.run("UPDATE doc_lines SET done_qty=?, defect_qty=? WHERE id=?", good, bad, l["id"])
                    price = self.db.one("SELECT price FROM doc_lines WHERE id=?", l["id"])["price"]
                    if price and good:  # cost price is the price of the latest purchase
                        self.db.run("UPDATE products SET cost=?, cost_cny=0, cost_usd=0 WHERE id=?", price, l["product_id"])
                    short = l["qty"] - good - bad
                    note = f"• {l['name']} — {good} шт"
                    if bad:
                        note += f", брак {bad}"
                    if short > 0:
                        note += f", не хватает {short}"
                        rest.append((l["product_id"], short, l.get("price_cny") or 0, l["yuan"] or 0))
                    elif short < 0:
                        note += f", лишних {-short}"
                    notes.append(note)
                if rest and data.get("keep_rest"):
                    new_id = self.db.run(
                        "INSERT INTO docs(type,status,warehouse_id,party,eta,comment,created_by,created_at,updated_at,updated_by) "
                        "VALUES('supply','transit',?,?,?,?,?,?,?,?)",
                        wid, d["party"], "", f"Остаток поставки №{d['id']}", user["id"], now(), now(), user["id"])
                    # the rest is the same batch: its part of the yuan goes with it, the cargo is typed when it comes
                    ordered = sum(l["qty"] for l in d["lines"])
                    paid = self.db.one("SELECT total_cny FROM docs WHERE id=?", d["id"])["total_cny"] or 0
                    part = round(paid * sum(r[1] for r in rest) / ordered, 4) if ordered else 0
                    worth = sum(l["qty"] * (l["yuan"] or 0) for l in d["lines"])
                    if worth:
                        part = round(paid * sum(r[1] * r[3] for r in rest) / worth, 4)
                    self.db.run("UPDATE docs SET rate_cny=?, rate_usd=?, total_cny=?, card=?, batch_no=?, ordered=?, shot=? WHERE id=?",
                                d["rate_cny"], d["rate_usd"], part, d["card"], d["batch_no"], d["ordered"], d["shot"], new_id)
                    self.db.run("UPDATE docs SET total_cny=? WHERE id=?", round(paid - part, 4), d["id"])
                    self.db.run("UPDATE docs SET fresh=?, auto_take=?, auto_by=? WHERE id=?", d["fresh"], d["auto_take"], d["auto_by"], new_id)
                    for pid, qty, cny, yuan in rest:
                        self.db.run("INSERT INTO doc_lines(doc_id,product_id,qty,price_cny,yuan) VALUES(?,?,?,?,?)", new_id, pid, qty, cny, yuan)
                    notes.append(f"Недостающее остаётся в пути: поставка №{new_id}")
                message = f"📦 Товар прибыл · {self.title(d)} → {d['warehouse']}\n" + "\n".join(notes[:15]) + f"\nПринял: {who}"
            elif kind in ("ship", "transfer") and action == "send":
                status = "sent"
                for l in d["lines"]:
                    self._check_free(l["product_id"], wid, l["qty"], except_doc=d["id"])
                    self.move(d["id"], l["product_id"], wid, -l["qty"], user)
                    self.db.run("UPDATE doc_lines SET cost=(SELECT cost FROM products WHERE id=?) WHERE id=?",
                                l["product_id"], l["id"])
                where = CHANNELS.get(d["channel"]) if kind == "ship" else d["to_warehouse"]
                note = f"\n💬 {d['comment']}" if d["comment"] else ""
                message = f"📤 Отправлено · {self.title(d)} → {where}\n{self._summary(d)}{note}\nОтправил: {who}"
            elif kind == "ship" and action == "deliver":
                status = "done"
                message = f"✅ {self.title(d)} доставлена ({CHANNELS.get(d['channel'])})"
            elif kind == "transfer" and action == "receive":
                status = "done"
                for l in d["lines"]:
                    self.move(d["id"], l["product_id"], d["to_warehouse_id"], l["qty"], user)
                message = f"✅ {self.title(d)} принято на склад «{d['to_warehouse']}» ({who})"
            elif kind == "writeoff" and action == "approve":
                status = "done"
                for l in d["lines"]:
                    if l["bucket"] == "good":
                        self._check_free(l["product_id"], wid, l["qty"])
                    self.move(d["id"], l["product_id"], wid, -l["qty"], user, l["bucket"])
                message = f"🗑 {self.title(d)} подтверждено ({who})\n{self._summary(d)}"
            else:  # count approve
                status = "done"
                diff = []
                for l in d["lines"]:
                    delta = l["qty"] - l["done_qty"]  # relative to what was on the books while counting
                    self.move(d["id"], l["product_id"], wid, delta, user)
                    if delta:
                        diff.append(f"• {l['name']}: {delta:+d}")
                message = f"🔎 {self.title(d)} подтверждён, склад «{d['warehouse']}»\n" + ("\n".join(diff[:15]) if diff else "Расхождений нет")

            self.db.run("UPDATE docs SET status=?, updated_at=?, updated_by=? WHERE id=?", status, now(), user["id"], d["id"])
            if kind == "supply" and action == "receive":
                self.db.run("UPDATE docs SET arrived_at=? WHERE id=? AND COALESCE(arrived_at,'')=''", today(), d["id"])
                self.batch_cost(d["id"])
            self.event(user["id"], d["id"], f"{self.title(d)}: {STATUS_NAMES[status].lower()}")
            self.notify(message, "stock")
            self._low_alerts(before)
            return self.doc(d["id"])

    def _low_alerts(self, before: dict):
        for pid, old in before.items():
            p = self.product(pid)
            new = self.total_good(pid)
            if p["min_qty"] > 0 and new <= p["min_qty"] < old:
                head = "❌ Закончился" if new <= 0 else "🔻 Заканчивается"
                self.notify(f"{head}: {p['name']}\nОсталось {new} шт (минимум {p['min_qty']})", "stock")

    # ---------------------------------------------------------------- returns announced by Uzum
    def _returns(self, where: str) -> list[dict]:
        links = {r["sku_id"]: r for r in self.db.q(
            "SELECT u.sku_id, p.id product_id, p.name FROM uzum_skus u JOIN products p ON p.id=u.product_id")}
        out = []
        for r in self.db.q(f"SELECT * FROM uzum_returns WHERE {where} ORDER BY id DESC LIMIT 200"):
            merged: dict = {}
            for item in json.loads(r.pop("items") or "[]"):
                link = links.get(item["sku_id"])
                key = link["product_id"] if link else f"sku{item['sku_id']}"
                line = merged.setdefault(key, {"product_id": link["product_id"] if link else None,
                                               "name": link["name"] if link else item["title"], "qty": 0})
                line["qty"] += item["qty"]
            r["lines"] = list(merged.values())
            r["created"], r["paid_from"] = day(r["created"]), day(r["paid_from"])
            out.append(r)
        return out

    def waiting_returns(self, user: dict) -> list[dict]:
        need(user, 1)
        return self._returns("hidden=0 AND doc_id IS NULL AND status NOT IN ('CANCELED','UTILIZED')")

    def skipped_returns(self, user: dict) -> list[dict]:
        need(user, 1)
        return self._returns("hidden=1 AND doc_id IS NULL AND status NOT IN ('CANCELED','UTILIZED')")

    def utilized_returns(self, user: dict) -> list[dict]:
        need(user, 1)
        return self._returns("doc_id IS NULL AND status='UTILIZED'")

    def return_state(self, user: dict, return_id, state: str):
        """new: waits; processing: being sorted now; skip: will not be taken in."""
        need(user, 2 if state == "skip" else 1)
        if state not in ("new", "processing", "skip"):
            raise SkladError("Неизвестное состояние возврата")
        with self.db.tx():
            rid = as_id(return_id, "Номер возврата")
            r = self.db.one("SELECT number, hidden FROM uzum_returns WHERE id=? AND doc_id IS NULL", rid)
            if not r:
                raise SkladError("Этот возврат уже принят. Обновите список.")
            if r["hidden"] and state != "skip":
                need(user, 2)
            self.db.run("UPDATE uzum_returns SET hidden=?, work=? WHERE id=?", int(state == "skip"),
                        "processing" if state == "processing" else "", rid)
            words = {"new": "снова ждёт приёмки", "processing": "в обработке", "skip": "не принимаем"}
            self.event(user["id"], None, f"Возврат Uzum №{r['number']}: {words[state]}")

    def accept_return(self, user: dict, return_id, warehouse_id, lines: list) -> dict:
        """The employee counted what really arrived; it goes to stock as an ordinary return."""
        need(user, 1)
        with self.db.tx():
            rid = as_id(return_id, "Номер возврата")
            r = next((x for x in self.waiting_returns(user) if x["id"] == rid), None)
            if not r:
                raise SkladError("Этот возврат уже принят или скрыт. Обновите список.")
            expected = {l["product_id"] for l in r["lines"]}
            if None in expected:
                raise SkladError("Есть товар, которого нет в списке склада: сначала нажмите «Обновить из Uzum»")
            if not lines or {as_int(l.get("product_id"), "Товар", 1) for l in lines} - expected:
                raise SkladError("Список товаров не совпадает с возвратом")
            d = self.create_doc(user, {"type": "return", "warehouse_id": warehouse_id, "client_key": f"uzret{rid}",
                                       "party": f"Uzum, возврат №{r['number']}", "lines": [
                                           l for l in lines if as_int(l.get("qty") or 0, "Годные") +
                                           as_int(l.get("defect_qty") or 0, "Брак") > 0]})
            bad = any(as_int(l.get("defect_qty") or 0, "Брак") > 0 for l in lines)
            self.db.run("UPDATE uzum_returns SET doc_id=?, sort_state=? WHERE id=?", d["id"], "sorting" if bad else "", rid)
            return d

    # ---------------------------------------------------------------- after a return: the defect is sorted out
    def _defects(self, doc_id) -> list[dict]:
        d = self.doc(doc_id)
        return [{"product_id": l["product_id"], "name": l["name"], "qty": l["defect_qty"] or 0}
                for l in d["lines"] if (l["defect_qty"] or 0) > 0]

    def sorting_returns(self, user: dict) -> list[dict]:
        need(user, 1)
        rows = self._returns("doc_id IS NOT NULL AND sort_state='sorting'")
        for r in rows:
            r["defects"] = self._defects(r["doc_id"])
        return rows

    def utilized_here(self, user: dict) -> list[dict]:
        need(user, 1)
        rows = self._returns("doc_id IS NOT NULL AND sort_state='utilized'")
        for r in rows:  # a write-off keeps the pieces in qty, not in defect_qty
            r["defects"] = [{"name": l["name"], "qty": l["qty"]} for l in self.doc(r["util_doc"])["lines"]] if r["util_doc"] else []
        return rows

    def utilize_return(self, user: dict, return_id, keep: bool = False) -> dict:
        """The defect of a return is thrown away (written off our stock), or kept as defect."""
        need(user, 2)
        with self.db.tx():
            rid = as_id(return_id, "Номер возврата")
            r = self.db.one("SELECT * FROM uzum_returns WHERE id=? AND sort_state='sorting'", rid)
            if not r:
                raise SkladError("Этот возврат уже разобран. Обновите список.")
            if keep:
                self.db.run("UPDATE uzum_returns SET sort_state='kept' WHERE id=?", rid)
                self.event(user["id"], r["doc_id"], f"Брак из возврата №{r['number']} оставлен на складе")
                return {"ok": True}
            wid = self.doc(r["doc_id"])["warehouse_id"]
            lines = []
            for x in self._defects(r["doc_id"]):
                qty = min(x["qty"], self.balance(x["product_id"], wid, "defect"))
                if qty > 0:
                    lines.append({"product_id": x["product_id"], "qty": qty, "bucket": "defect"})
            util = None
            if lines:
                d = self.create_doc(user, {"type": "writeoff", "warehouse_id": wid, "lines": lines,
                                           "comment": f"Утилизация брака из возврата Uzum №{r['number']}"})
                self.act(user, d["id"], "approve", {})
                util = d["id"]
            self.db.run("UPDATE uzum_returns SET sort_state='utilized', util_doc=? WHERE id=?", util, rid)
            self.event(user["id"], util, f"Брак из возврата №{r['number']} утилизирован")
            return {"ok": True, "doc_id": util}

    def set_return_act(self, user: dict, return_id, photo: str) -> dict:
        need(user, 1)
        with self.db.tx():
            rid = as_id(return_id, "Номер возврата")
            r = self.db.one("SELECT number, shop FROM uzum_returns WHERE id=?", rid)
            if not r:
                raise SkladError("Возврат не найден")
            self.db.run("UPDATE uzum_returns SET act_photo=?, act_ok=0 WHERE id=?", photo, rid)
            self.event(user["id"], None, f"Акт возврата №{r['number']}: приложено фото")
            self.notify(f"📄 Акт возврата №{r['number']} ({r['shop']}) приложил {user['name']}.\n"
                        "Владелец: проверьте фото и одобрите на сайте: Возвраты.", "return")
        return {"ok": True}

    def approve_return_act(self, user: dict, return_id) -> dict:
        need(user, 3)
        with self.db.tx():
            rid = as_id(return_id, "Номер возврата")
            r = self.db.one("SELECT number FROM uzum_returns WHERE id=? AND act_photo<>''", rid)
            if not r:
                raise SkladError("У этого возврата нет фото акта")
            self.db.run("UPDATE uzum_returns SET act_ok=1 WHERE id=?", rid)
            self.event(user["id"], None, f"Акт возврата №{r['number']} одобрен")
        return {"ok": True}

    def hide_return(self, user: dict, return_id):
        need(user, 2)
        with self.db.tx():
            rid = as_id(return_id, "Номер возврата")
            r = self.db.one("SELECT number FROM uzum_returns WHERE id=? AND doc_id IS NULL AND hidden=0", rid)
            if not r:
                raise SkladError("Этот возврат уже принят или скрыт. Обновите список.")
            self.db.run("UPDATE uzum_returns SET hidden=1 WHERE id=?", rid)
            self.event(user["id"], None, f"Возврат Uzum №{r['number']} убран из списка без приёмки")

    def returns_done(self, user: dict, limit: int = 200) -> list[dict]:
        need(user, 1)
        ids = self.db.q("SELECT id FROM docs WHERE type='return' AND status<>'canceled' ORDER BY id DESC LIMIT ?", limit)
        out = []
        for r in ids:
            d = self.doc(r["id"])
            source = self.db.one("SELECT id, account, shop, act_photo, act_ok FROM uzum_returns WHERE doc_id=?", d["id"]) or {}
            d["account"], d["shop"] = source.get("account", ""), source.get("shop", "")
            d["return_id"], d["act_photo"], d["act_ok"] = source.get("id"), source.get("act_photo", ""), source.get("act_ok", 0)
            out.append(d)
        return out

    # ---------------------------------------------------------------- reports
    def dashboard(self, user: dict) -> dict:
        rows = self.stock(user)
        tasks = self.docs(user, open_only=True)
        data = {
            "products": len(rows), "good": sum(r["good"] for r in rows), "inbound": sum(r["inbound"] for r in rows),
            "outbound": sum(r["outbound"] for r in rows), "defect": sum(r["defect"] for r in rows),
            "low": sum(r["low"] for r in rows), "zero": sum(r["good"] <= 0 for r in rows),
            "fbo": sum(r["fbo"] for r in rows), "oversold": sum(r["oversold"] for r in rows),
            "tasks": len(tasks) + self.db.one("SELECT COUNT(*) n FROM uzum_invoices WHERE short_state=1")["n"], "warehouses": len(self.warehouses()),
            "overdue": sum(1 for d in tasks if d["type"] == "supply" and d["eta"] and d["eta"] < today()),
        }
        if user["role"] == "owner":
            data["value"] = sum(r["good"] * r["cost"] for r in rows)
        return data

    def summary_text(self) -> str:
        """Daily message for the group: no prices."""
        viewer = {"id": 0, "role": "worker", "active": 1}
        rows, tasks = self.stock(viewer), self.docs(viewer, open_only=True)
        low = [r for r in rows if r["low"]]
        out = [f"📊 Склад на {today()}",
               f"Товаров: {len(rows)} · на складах: {sum(r['good'] for r in rows)} шт · в пути: {sum(r['inbound'] for r in rows)} шт"]
        if low:
            out.append(f"\n🔻 Заканчиваются ({len(low)}):")
            out += [f"• {r['name']} — {r['good']} шт" for r in low[:20]]
        if tasks:
            out.append(f"\n📋 Открытые операции ({len(tasks)}):")
            for d in tasks[:20]:
                late = " ⏰ опаздывает" if d["type"] == "supply" and d["eta"] and d["eta"] < today() else ""
                out.append(f"• {self.title(d)} — {STATUS_NAMES[d['status']].lower()}{late}")
        return "\n".join(out)

    def find(self, query: str, limit: int = 10) -> list[dict]:
        q = clean(query).casefold()
        rows = self.stock({"id": 0, "role": "worker", "active": 1})
        if not q:
            return []
        return [r for r in rows if q in r["name"].casefold() or q in r["sku"].casefold() or q in r["article"].casefold() or q == r["barcode"].casefold()][:limit]
