"""SQLite storage. One process owns the database, every change goes through tx()."""
from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY, tg_id INTEGER UNIQUE, name TEXT NOT NULL,
    role TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, created_at INTEGER);
CREATE TABLE IF NOT EXISTS invites (
    code TEXT PRIMARY KEY, name TEXT, role TEXT, expires INTEGER, used INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS tokens (      -- one time login links and browser sessions, hashed
    hash TEXT PRIMARY KEY, kind TEXT, user_id INTEGER, expires INTEGER);
CREATE TABLE IF NOT EXISTS warehouses (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, article TEXT DEFAULT '', barcode TEXT DEFAULT '',
    category TEXT DEFAULT '', min_qty INTEGER DEFAULT 0, cost INTEGER DEFAULT 0,
    archived INTEGER DEFAULT 0, created_at INTEGER);
CREATE TABLE IF NOT EXISTS cells (
    product_id INTEGER, warehouse_id INTEGER, cell TEXT, PRIMARY KEY (product_id, warehouse_id));
CREATE TABLE IF NOT EXISTS uzum_skus (   -- last numbers reported by Uzum, never part of our own balance
    sku_id INTEGER PRIMARY KEY, account TEXT, shop_id INTEGER, shop TEXT, title TEXT, fbo INTEGER, fbs INTEGER,
    fbs_on INTEGER, dbs_on INTEGER, product_id INTEGER, updated_at INTEGER);
CREATE TABLE IF NOT EXISTS uzum_returns (  -- return invoices reported by Uzum
    id INTEGER PRIMARY KEY, account TEXT, shop TEXT, number TEXT, type TEXT, status TEXT, created TEXT,
    paid_from TEXT, items TEXT, doc_id INTEGER, hidden INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS uzum_invoices (  -- supply invoices to the Uzum warehouse: plan against fact
    id INTEGER PRIMARY KEY, account TEXT, shop_id INTEGER, shop TEXT, number TEXT, status TEXT, status_text TEXT,
    created TEXT, accepted_at TEXT, total INTEGER, accepted INTEGER, items TEXT, done INTEGER DEFAULT 0,
    canceled INTEGER DEFAULT 0, doc_id INTEGER, announced TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS card_names (  -- names of Uzum cards typed by the team
    grp TEXT PRIMARY KEY, ru TEXT DEFAULT '', uz TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS uzum_accounts (   -- cabinets added inside the program
    name TEXT PRIMARY KEY, token TEXT NOT NULL, added_at INTEGER);
CREATE TABLE IF NOT EXISTS uzum_logins (     -- seller cabinet sign-ins typed by the owner, for supplies
    login TEXT PRIMARY KEY, password TEXT NOT NULL, added_at INTEGER);
CREATE TABLE IF NOT EXISTS partners (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, kind TEXT, phone TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY, partner_id INTEGER, direction TEXT, amount INTEGER, day TEXT, category TEXT, note TEXT,
    created_by INTEGER, created_at INTEGER, deleted INTEGER DEFAULT 0, client_key TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS docs (
    id INTEGER PRIMARY KEY, type TEXT, status TEXT, warehouse_id INTEGER, to_warehouse_id INTEGER,
    party TEXT DEFAULT '', channel TEXT DEFAULT '', eta TEXT DEFAULT '', comment TEXT DEFAULT '',
    created_by INTEGER, created_at INTEGER, updated_at INTEGER, updated_by INTEGER,
    client_key TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS doc_lines (
    id INTEGER PRIMARY KEY, doc_id INTEGER, product_id INTEGER,
    qty INTEGER NOT NULL,        -- ordered / planned / counted
    done_qty INTEGER,            -- received good; for counts: what the system showed at the time of counting
    defect_qty INTEGER DEFAULT 0, bucket TEXT DEFAULT 'good');
CREATE TABLE IF NOT EXISTS moves (       -- the only source of stock balances
    id INTEGER PRIMARY KEY, doc_id INTEGER, product_id INTEGER, warehouse_id INTEGER,
    bucket TEXT, qty INTEGER, created_at INTEGER, user_id INTEGER);
CREATE TABLE IF NOT EXISTS boxes (       -- where the goods stand; the quantity on the books is in moves
    id INTEGER PRIMARY KEY, warehouse_id INTEGER, place TEXT DEFAULT '', doc_id INTEGER, received INTEGER,
    created_by INTEGER, client_key TEXT);
CREATE TABLE IF NOT EXISTS box_items (
    box_id INTEGER, product_id INTEGER, qty INTEGER CHECK (qty >= 0), PRIMARY KEY (box_id, product_id));
CREATE TABLE IF NOT EXISTS box_moves (
    id INTEGER PRIMARY KEY, box_id INTEGER, product_id INTEGER, doc_id INTEGER, qty INTEGER, user_id INTEGER, at INTEGER);
CREATE INDEX IF NOT EXISTS box_items_p ON box_items(product_id);
CREATE INDEX IF NOT EXISTS box_moves_d ON box_moves(doc_id, product_id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, at INTEGER, user_id INTEGER, doc_id INTEGER, text TEXT);
CREATE TABLE IF NOT EXISTS outbox (      -- group notifications waiting to be sent by the bot
    id INTEGER PRIMARY KEY, at INTEGER, text TEXT, sent INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS order_drafts (  -- orders from China read from a screenshot, not confirmed yet
    id INTEGER PRIMARY KEY, created_at INTEGER, created_by INTEGER, photo TEXT DEFAULT '', status TEXT DEFAULT 'new',
    note TEXT DEFAULT '', data TEXT DEFAULT '{}', doc_id INTEGER);
CREATE TABLE IF NOT EXISTS auto_invoices (  -- invoices approved with one button, made in Uzum one by one
    id INTEGER PRIMARY KEY, day TEXT, shop_id INTEGER, items TEXT, status TEXT DEFAULT 'wait', note TEXT DEFAULT '',
    tries INTEGER DEFAULT 0, next_at INTEGER DEFAULT 0, created_at INTEGER, created_by INTEGER, number TEXT DEFAULT '', token TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS goods_memory (  -- what was on a Chinese screenshot -> our product, confirmed by a person
    id INTEGER PRIMARY KEY, title TEXT, variant TEXT DEFAULT '', supplier TEXT DEFAULT '', photo TEXT DEFAULT '',
    product_id INTEGER, kit_to TEXT DEFAULT '', updated_at INTEGER);
CREATE TABLE IF NOT EXISTS sku_days (  -- sales and the stock on Uzum day by day: the speed is counted from the days in stock
    sku_id INTEGER, day TEXT, sold INTEGER DEFAULT 0, fbo INTEGER, PRIMARY KEY (sku_id, day));
CREATE TABLE IF NOT EXISTS sku_own (  -- sales a day typed by hand
    sku_id INTEGER PRIMARY KEY, daily REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX IF NOT EXISTS moves_pw ON moves(product_id, warehouse_id);
CREATE INDEX IF NOT EXISTS lines_doc ON doc_lines(doc_id);
"""


COLUMNS = {  # added after version 1: CREATE TABLE above does not change a table that already exists
    "uzum_invoices": ["slot INTEGER DEFAULT 0", "stock TEXT DEFAULT ''", "raw TEXT DEFAULT ''",
                      "act_state INTEGER DEFAULT 0", "act_tries INTEGER DEFAULT 0", "act_at INTEGER DEFAULT 0",
                      "short_state INTEGER DEFAULT 0", "short_note TEXT DEFAULT ''", "made_by TEXT DEFAULT ''",
                      "auto INTEGER DEFAULT 0", "burn TEXT DEFAULT ''", "burn_day TEXT DEFAULT ''",
                      # off: 0 not written off yet, 1 written off, 2 the shelf was counted later, 3 the shelf lacks the goods
                      "off INTEGER DEFAULT 0", "batch_id INTEGER", "less INTEGER DEFAULT 0", "short_how TEXT DEFAULT ''"],
    "auto_invoices": ["batch_id INTEGER"],
    "products": ["price INTEGER DEFAULT 0", "photo TEXT DEFAULT ''", "cost_cny REAL DEFAULT 0",
                 "cost_usd REAL DEFAULT 0", "comm_pct REAL DEFAULT 0", "per_box INTEGER DEFAULT 0",
                 "full_box INTEGER DEFAULT 0", "temp TEXT DEFAULT ''"],  # temp: a new product without an Uzum card yet
    "docs": ["partner_id INTEGER", "rate_cny REAL DEFAULT 0", "rate_usd REAL DEFAULT 0", "cargo_usd REAL DEFAULT 0",
             "total_cny REAL DEFAULT 0", "card TEXT DEFAULT ''", "batch_no INTEGER DEFAULT 0", "ordered TEXT DEFAULT ''",
             "arrived_at TEXT DEFAULT ''", "shot TEXT DEFAULT ''", "arrive_photo TEXT DEFAULT ''",
             "places INTEGER DEFAULT 0", "kit TEXT DEFAULT ''", "fresh INTEGER DEFAULT 0", "card_said INTEGER DEFAULT 0",
             "auto_take INTEGER DEFAULT 0", "auto_by INTEGER", "auto_plan TEXT DEFAULT ''", "auto_done INTEGER DEFAULT 0",
             "eta_asked TEXT DEFAULT ''", "pack_said INTEGER DEFAULT 0"],
    "doc_lines": ["yuan REAL DEFAULT 0", "price INTEGER DEFAULT 0", "cost INTEGER DEFAULT 0", "price_cny REAL DEFAULT 0", "cargo_usd REAL DEFAULT 0"],
    "uzum_skus": ["image TEXT DEFAULT ''", "barcode TEXT DEFAULT ''", "sku_title TEXT DEFAULT ''",
                  "product_title TEXT DEFAULT ''", "listed INTEGER DEFAULT 0",
                  "uz_product INTEGER", "uz_sku TEXT DEFAULT ''", "sold30 INTEGER",
                  "price30 INTEGER DEFAULT 0", "comm30 INTEGER DEFAULT 0", "log30 INTEGER DEFAULT 0",
                  "uz_title TEXT DEFAULT ''", "variant TEXT DEFAULT ''",
                  "uz_title_uz TEXT DEFAULT ''", "variant_uz TEXT DEFAULT ''",
                  "card_price INTEGER DEFAULT 0", "card_comm REAL DEFAULT 0", "card_comm_min REAL DEFAULT 0",
                  "category TEXT DEFAULT ''", "sold_all INTEGER DEFAULT 0", "sold60 INTEGER DEFAULT 0",
                  "returned INTEGER DEFAULT 0", "missing INTEGER DEFAULT 0", "defected INTEGER DEFAULT 0",
                  "pending INTEGER DEFAULT 0", "paid_amount INTEGER DEFAULT 0", "paid_price INTEGER DEFAULT 0",
                  "pstorage INTEGER DEFAULT 0", "rev30 INTEGER DEFAULT 0", "rev60 INTEGER DEFAULT 0"],
    "uzum_returns": ["work TEXT DEFAULT ''", "shop_id INTEGER DEFAULT 0", "slot INTEGER DEFAULT 0",
                     "sort_state TEXT DEFAULT ''", "util_doc INTEGER", "act_photo TEXT DEFAULT ''",
                     "act_ok INTEGER DEFAULT 0", "warned TEXT DEFAULT ''"],
    "users": ["lang TEXT DEFAULT ''"],
    "outbox": ["kind TEXT DEFAULT ''", "tries INTEGER DEFAULT 0", "next_at INTEGER DEFAULT 0", "opts TEXT DEFAULT ''"],
}


class DB:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        for table, columns in COLUMNS.items():
            have = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for column in columns:
                if column.split()[0] not in have:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
                    if column.startswith("off "):  # accepted before 7.5: the shelf already lives with it
                        self.conn.execute("UPDATE uzum_invoices SET off=1 WHERE done=1 OR canceled=1 OR doc_id IS NOT NULL")
        # dates saved before 4.2 as «30.10.2024» sorted by the day of the month: rewritten as 2024-10-30
        for table, column in (("uzum_invoices", "created"), ("uzum_invoices", "accepted_at"),
                              ("uzum_returns", "created"), ("uzum_returns", "paid_from")):
            self.conn.execute(f"UPDATE {table} SET {column}=substr({column},7,4)||'-'||substr({column},4,2)||'-'||"
                              f"substr({column},1,2) WHERE {column} GLOB '[0-3][0-9].[01][0-9].2[0-9][0-9][0-9]*'")
        if not self.one("SELECT 1 FROM warehouses"):
            self.run("INSERT INTO warehouses(name) VALUES (?)", "Основной склад")
        self._depth = 0

    def q(self, sql: str, *args) -> list[dict]:
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql: str, *args) -> dict | None:
        r = self.conn.execute(sql, args).fetchone()
        return dict(r) if r else None

    def run(self, sql: str, *args) -> int:
        return self.conn.execute(sql, args).lastrowid

    @contextmanager
    def tx(self):
        """All or nothing. Nested calls join the outer transaction."""
        if self._depth:
            yield
            return
        self.conn.execute("BEGIN IMMEDIATE")
        self._depth = 1
        try:
            yield
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        finally:
            self._depth = 0

    def setting(self, key: str, default: str = "") -> str:
        r = self.one("SELECT value FROM settings WHERE key=?", key)
        return r["value"] if r else default

    def set_setting(self, key: str, value) -> None:
        self.run("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 key, str(value))

    def export(self, folder: str | Path) -> Path:
        """A copy that may leave the server: without Uzum keys, cabinet passwords, sign in links and sessions."""
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / f"kopiya-{time.strftime('%Y-%m-%d')}.db"
        out = sqlite3.connect(dest)
        self.conn.backup(out)
        for table in ("uzum_accounts", "uzum_logins", "tokens", "invites"):
            out.execute(f"DELETE FROM {table}")
        out.execute("DELETE FROM settings WHERE key='link_secret' OR key LIKE 'link_salt:%'")
        out.commit()
        out.execute("VACUUM")  # removed rows must not stay inside the file
        out.close()
        return dest

    def backup(self, folder: str | Path, keep: int = 14) -> Path:
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / f"sklad-{time.strftime('%Y-%m-%d')}.db"
        out = sqlite3.connect(dest)
        with out:
            self.conn.backup(out)
        out.close()
        for old in sorted(folder.glob("sklad-*.db"))[:-keep]:
            old.unlink()
        return dest
