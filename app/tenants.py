"""Many clients, one service. Every client has his own folder with his own database, so nothing is shared by
mistake: the code never has to remember «whose row is this», it simply opens another file.

The registry (tenants.db) holds only who may sign in: a login, a salted hash of the password and a one time code
that binds the client's Telegram. The client's goods, keys of Uzum and people live in his own sklad.db.
"""
from __future__ import annotations

import contextvars
import hashlib
import hmac
import logging
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .core import Sklad, SkladError, now
from .db import DB
from .money import Money

log = logging.getLogger("tenants")
CURRENT: contextvars.ContextVar = contextvars.ContextVar("client", default=None)
MAIN = "main"
EMAIL = re.compile(r"[^@\s]{1,64}@[^@\s]{1,100}\.[^@\s.]{2,20}")
REG_DAYS = 3  # how long the registration link lives
TRIES, WINDOW = 8, 900  # wrong passwords allowed from one address or for one login, and for how many seconds


def _hash(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def _same(password: str, stored: str) -> bool:
    try:
        _, salt, digest = stored.split("$")
        calc = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1)
        return hmac.compare_digest(calc.hex(), digest)
    except (ValueError, TypeError):
        return False


DUMMY = _hash("no such client")  # an unknown login costs the same time as a wrong password


@dataclass
class Ctx:
    """Everything that belongs to one client."""
    slug: str
    name: str
    dir: Path | None
    sklad: Sklad
    money: Money
    uzum: object | None = None
    cabinet: object | None = None
    tasks: list = field(default_factory=list)

    @property
    def home(self) -> Path:
        return self.dir or Path(".")

    def owner_tg(self) -> int | None:
        row = self.sklad.db.one("SELECT tg_id FROM users WHERE role='owner' ORDER BY id")
        return (row or {}).get("tg_id")


class Live:
    """Looks like one object, but always points at the client whose request is being served right now."""

    def __init__(self, field_name: str):
        object.__setattr__(self, "_field", field_name)

    def _target(self):
        ctx = CURRENT.get()
        target = getattr(ctx, self._field, None) if ctx else None
        if target is None:
            raise AttributeError(self._field)
        return target

    def __getattr__(self, name):
        return getattr(self._target(), name)

    def __bool__(self):
        ctx = CURRENT.get()
        return bool(ctx and getattr(ctx, self._field, None) is not None)


def make_ctx(slug: str, name: str, folder: Path) -> Ctx:
    from .cabinet import SellerCabinet
    from .uzum import UzumSync
    folder.mkdir(parents=True, exist_ok=True)
    sklad = Sklad(DB(folder / "sklad.db"))
    sklad.slug = slug
    sklad.ensure_owner(None, name)
    return Ctx(slug, name, folder, sklad, Money(sklad), UzumSync(sklad, []), SellerCabinet(sklad, []))


class Tenants:
    def __init__(self, main: Ctx, data_dir: Path | None = None):
        self.main, self.dir = main, (Path(data_dir) if data_dir else None)
        if self.dir:
            self.dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.dir / "tenants.db") if self.dir else ":memory:", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self.db.executescript(
            "CREATE TABLE IF NOT EXISTS tenants (slug TEXT PRIMARY KEY, name TEXT NOT NULL, login TEXT UNIQUE, "
            "pw TEXT DEFAULT '', active INTEGER DEFAULT 1, owner_code TEXT DEFAULT '', created_at INTEGER, "
            "reg_code TEXT DEFAULT '', reg_expires INTEGER DEFAULT 0);")
        try:  # a registry made by an earlier build
            self.db.execute("ALTER TABLE tenants ADD COLUMN reg_code TEXT DEFAULT ''")
            self.db.execute("ALTER TABLE tenants ADD COLUMN reg_expires INTEGER DEFAULT 0")
        except sqlite3.OperationalError:
            pass
        self.db.execute("INSERT OR IGNORE INTO tenants(slug,name,created_at) VALUES(?,?,?)", (MAIN, main.name, now()))
        self.db.commit()
        self.cache: dict[str, Ctx] = {MAIN: main}
        self.fails: dict[str, list[float]] = {}
        self.where: dict[int, str] = {}
        self.on_new = None  # called with a client's Ctx when it appears, to start his background work

    # ------------------------------------------------------------------ registry
    def _one(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args).fetchone()

    def _all(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def _run(self, sql, *args):
        with self.lock:
            self.db.execute(sql, args)
            self.db.commit()

    def get(self, slug: str) -> Ctx | None:
        if slug == MAIN:
            return self.main
        row = self._one("SELECT * FROM tenants WHERE slug=? AND active=1", slug or "")
        if not row or not self.dir:
            return None
        if slug not in self.cache:
            self.cache[slug] = make_ctx(slug, row["name"], self.dir / "tenants" / slug)
        return self.cache[slug]

    def active(self) -> list[Ctx]:
        rows = self._all("SELECT slug FROM tenants WHERE active=1 AND slug<>? ORDER BY created_at, slug", MAIN)
        return [self.main] + [c for c in (self.get(r["slug"]) for r in rows) if c]

    def clients(self) -> list[dict]:
        out = []
        for r in self._all("SELECT * FROM tenants WHERE slug<>? ORDER BY created_at, slug", MAIN):
            ctx = self.get(r["slug"]) if r["active"] else None
            out.append({"slug": r["slug"], "name": r["name"], "login": r["login"], "active": bool(r["active"]),
                        "created_at": r["created_at"], "linked": bool(ctx and ctx.owner_tg()),
                        "waiting_code": bool(r["owner_code"])})
        return out

    def _exists(self, slug: str):
        if slug == MAIN or not self._one("SELECT 1 FROM tenants WHERE slug=?", slug):
            raise SkladError("Клиент не найден")

    def create(self, name: str) -> dict:
        """A place for a new client. He chooses his own e-mail and password on the registration page."""
        if not self.dir:
            raise SkladError("Клиентов можно добавлять только на сервере с постоянной папкой данных")
        name = " ".join((name or "").split())[:60]
        if len(name) < 2:
            raise SkladError("Напишите имя клиента")
        slug, reg, code = "c" + secrets.token_hex(3), secrets.token_urlsafe(16), secrets.token_urlsafe(9)
        self._run("INSERT INTO tenants(slug,name,owner_code,reg_code,reg_expires,created_at) VALUES(?,?,?,?,?,?)",
                  slug, name, code, reg, now() + REG_DAYS * 86400, now())
        ctx = self.get(slug)
        if self.on_new:
            self.on_new(ctx)
        return {"slug": slug, "reg": reg, "code": code}

    def reset_password(self, slug: str) -> dict:
        """No password is made here: the client gets a link and chooses a new one himself."""
        self._exists(slug)
        reg = secrets.token_urlsafe(16)
        self._run("UPDATE tenants SET reg_code=?, reg_expires=? WHERE slug=?", reg, now() + REG_DAYS * 86400, slug)
        return {"reg": reg}

    def pending(self, reg: str) -> dict | None:
        """The client waiting behind a registration link (None if it is wrong, used or old)."""
        row = self._one("SELECT * FROM tenants WHERE reg_code=? AND reg_code<>'' AND reg_expires>? AND active=1", reg or "", now())
        return dict(row) if row else None

    def register(self, reg: str, email: str, password: str, again: str) -> Ctx:
        row = self.pending(reg)
        if not row:
            raise SkladError("Ссылка не действует: попросите новую")
        email = (row["login"] or email or "").strip().lower()
        if not row["login"] and not EMAIL.fullmatch(email):
            raise SkladError("Напишите настоящий адрес почты")
        if len(password or "") < 8:
            raise SkladError("Пароль: не короче 8 символов")
        if password != again:
            raise SkladError("Пароли не совпадают")
        if not row["login"] and self._one("SELECT 1 FROM tenants WHERE login=?", email):
            raise SkladError("Эта почта уже зарегистрирована")
        self._run("UPDATE tenants SET login=?, pw=?, reg_code='', reg_expires=0 WHERE slug=?", email, _hash(password), row["slug"])
        self.fails.clear()
        return self.get(row["slug"])

    def new_code(self, slug: str) -> str:
        self._exists(slug)
        code = secrets.token_urlsafe(9)
        self._run("UPDATE tenants SET owner_code=? WHERE slug=?", code, slug)
        return code

    def set_active(self, slug: str, active: bool):
        self._exists(slug)
        self._run("UPDATE tenants SET active=? WHERE slug=?", 1 if active else 0, slug)
        self.where = {k: v for k, v in self.where.items() if v != slug}
        if active:
            ctx = self.get(slug)
            if ctx and self.on_new and not ctx.tasks:
                self.on_new(ctx)
        else:
            ctx = self.cache.pop(slug, None)
            for task in (ctx.tasks if ctx else []):
                task.cancel()
            if ctx:
                ctx.tasks.clear()

    # ------------------------------------------------------------------ who is this
    def verify(self, login: str, password: str, ip: str) -> Ctx | None:
        login = (login or "").strip().lower()[:100]
        moment = time.time()
        keys = (f"ip:{ip}", f"login:{login}")
        for key in keys:
            self.fails[key] = [t for t in self.fails.get(key, []) if moment - t < WINDOW]
            if len(self.fails[key]) >= TRIES:
                raise SkladError("Слишком много неверных попыток. Подождите 15 минут.")
        row = self._one("SELECT * FROM tenants WHERE login=? AND active=1 AND pw<>''", login)
        good = _same(password or "", row["pw"] if row else DUMMY)
        if not (row and good):
            for key in keys:
                self.fails[key].append(moment)
            return None
        return self.get(row["slug"])

    def find_by_tg(self, tg_id: int | None) -> Ctx | None:
        """The client in whose database this Telegram person works. The main one is asked first."""
        if not tg_id:
            return None
        slug = self.where.get(tg_id)
        ctx = self.get(slug) if slug else None
        if ctx and ctx.sklad.user_by_tg(tg_id):
            return ctx
        for ctx in self.active():
            if ctx.sklad.user_by_tg(tg_id):
                self.where[tg_id] = ctx.slug
                return ctx
        return None

    def by_code(self, code: str) -> Ctx | None:
        """A client's invitation code starts with his own slug: «c1a2b3c_xxxxxxxx»."""
        head = (code or "").split("_", 1)[0]
        return self.get(head) if head != MAIN and "_" in (code or "") else None

    def claim_owner(self, code: str, tg_id: int) -> Ctx:
        row = self._one("SELECT * FROM tenants WHERE owner_code=? AND owner_code<>'' AND active=1", code or "")
        if not row:
            raise SkladError("Код не действует: попросите новый")
        other = self.find_by_tg(tg_id)
        if other and other.slug != row["slug"]:
            raise SkladError("Этот Telegram уже подключён к другому складу")
        ctx = self.get(row["slug"])
        ctx.sklad.ensure_owner(tg_id)
        self._run("UPDATE tenants SET owner_code='' WHERE slug=?", row["slug"])
        self.where[tg_id] = row["slug"]
        return ctx

    @classmethod
    def single(cls, main: Ctx) -> "Tenants":
        return cls(main, None)
