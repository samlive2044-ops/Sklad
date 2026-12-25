"""Website and Telegram Mini App: the same pages and JSON API for both."""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
import segno
from aiohttp import web
from aiogram.utils.web_app import safe_parse_webapp_init_data

from . import excel
from .money import Money
from .core import (CHANNELS, TOPICS, ROLE_NAMES, STATUS_NAMES, TYPES, Forbidden, Sklad, SkladError, as_int, is_boss, need, need_boss, today)
from .uzum import close_shortage, explain_shortage, invoice_facts, invoice_list, lost_goods, paid_storage, settle_drop, shortages
from .cabinet import NOT_SET, CabinetError
from . import buy, refill, trips, vision
from .tenants import CURRENT, Ctx, Live, MAIN, Tenants

log = logging.getLogger("web")
STATIC = Path(__file__).resolve().parent.parent / "webapp"
COOKIE = "sklad"
SESSION_TTL = 365 * 86400
CSP = ("default-src 'self'; script-src 'self' https://telegram.org https://unpkg.com; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: blob: https://*.uzum.uz; media-src 'self' blob:; connect-src 'self' https://telegram.org; "
       "frame-ancestors 'self' https://web.telegram.org; base-uri 'none'; form-action 'self'")


def qr_rows(code: str) -> list[str]:
    matrix = segno.make(code, error="l", micro=False, boost_error=False).matrix
    return ["".join("1" if dot else "0" for dot in row) for row in matrix]


PICTURE_WAIT = 12


SCRAPERS = ("curl", "wget", "httpx", "python-requests", "scrapy", "go-http", "libwww", "axios", "node-fetch", "java/")


def image_ext(content: bytes) -> str | None:
    """The real kind of a picture by its first bytes."""
    ext = next((e for magic, e in {b"\xff\xd8\xff": "jpg", b"\x89PNG": "png", b"RIFF": "webp"}.items() if content.startswith(magic)), None)
    return None if ext == "webp" and content[8:12] != b"WEBP" else ext


class _Photos:
    """The pictures folder of the client whose request is being served."""

    def __truediv__(self, name):
        return CURRENT.get().home / "photos" / name

    def mkdir(self, **kw):
        (CURRENT.get().home / "photos").mkdir(**kw)


def build_app(sklad, bot_token: str = "", public_url: str = "", bot_name: str = "", uzum=None, data_dir=None,
              cabinet=None) -> web.Application:
    """sklad is the registry of clients (Tenants); a single Sklad still works, as the only, main client."""
    secure = public_url.startswith("https://")
    if isinstance(sklad, Tenants):
        tenants = sklad
    else:
        tenants = Tenants.single(Ctx(MAIN, "Склад", Path(data_dir) if data_dir else None, sklad, Money(sklad), uzum, cabinet))
    sklad, money, uzum, cabinet = Live("sklad"), Live("money"), Live("uzum"), Live("cabinet")
    photos = _Photos()

    def which_client(request: web.Request) -> Ctx:
        """Whose database this request is about: from Telegram, from the cookie, from a link. Unknown means the main one
        (where a foreign token simply does not exist)."""
        init_data = request.headers.get("X-Init-Data", "")
        if init_data and bot_token:
            try:
                data = safe_parse_webapp_init_data(bot_token, init_data)
                return tenants.find_by_tg(data.user.id if data.user else None) or tenants.main
            except ValueError:
                return tenants.main
        key = request.match_info.get("key")
        if key is not None:  # a personal address names its own database, whatever cookie the browser holds
            return (tenants.get(key.split("~", 1)[0]) if "~" in key else None) or tenants.main
        for raw in (request.query.get("t", ""), request.cookies.get(COOKIE, "")):
            if "~" in raw:
                ctx = tenants.get(raw.split("~", 1)[0])
                if ctx:
                    return ctx
        return tenants.main

    def current_user(request: web.Request) -> dict | None:
        init_data = request.headers.get("X-Init-Data", "")
        if init_data and bot_token:
            try:
                data = safe_parse_webapp_init_data(bot_token, init_data)
            except ValueError:
                return None
            when = data.auth_date
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if not data.user or (datetime.now(timezone.utc) - when).total_seconds() > 86400:
                return None
            return sklad.user_by_tg(data.user.id)
        token = request.cookies.get(COOKIE, "")
        if not token:
            return None
        # a browser cookie is sent automatically, so changes also need our own header (other sites cannot add it)
        if request.method == "POST" and request.headers.get("X-Sklad") != "1":
            return None
        return sklad.check_token(token, "session")

    @web.middleware
    async def guard(request: web.Request, handler):
        ua = request.headers.get("User-Agent", "").lower()
        if request.path.startswith(("/static/", "/sw.js")) and (not ua or any(w in ua for w in SCRAPERS)):
            return web.Response(status=403, text="")  # stops the lazy copy with curl, not a determined one
        mark = CURRENT.set(which_client(request))
        try:
            return await inside(request, handler)
        finally:
            CURRENT.reset(mark)

    async def inside(request: web.Request, handler):
        try:
            if request.path.startswith("/api/"):
                user = current_user(request)
                if not user:
                    return web.json_response({"error": "Нет доступа. Откройте склад через бота."}, status=401)
                request["user"] = user
            response = await handler(request)
        except Forbidden as e:
            response = web.json_response({"error": str(e)}, status=403)
        except SkladError as e:
            response = web.json_response({"error": str(e)}, status=400)
        except web.HTTPException:
            raise
        except (KeyError, TypeError, ValueError, AttributeError):
            log.exception("bad request %s", request.path)
            response = web.json_response({"error": "Неверные данные запроса"}, status=400)
        except Exception:
            log.exception("error %s", request.path)
            response = web.json_response({"error": "Ошибка на сервере. Действие не выполнено."}, status=500)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    async def body(request) -> dict:
        try:
            data = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise SkladError("Неверные данные запроса") from None
        if not isinstance(data, dict):
            raise SkladError("Неверные данные запроса")
        return data

    def page(name: str, kind: str):
        async def handler(_):
            return web.Response(body=(STATIC / name).read_bytes(), content_type=kind, charset="utf-8")
        return handler

    async def manifest(_):
        return web.json_response({"name": "Склад", "short_name": "Склад", "display": "standalone",
                                  "background_color": "#f8fafc", "theme_color": "#1e293b",
                                  "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}]})

    async def icon(_):
        svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96"><rect width="96" height="96" rx="20" '
               'fill="#1e293b"/><path d="M18 42 48 22l30 20v32H18z" fill="none" stroke="#34d399" stroke-width="6" '
               'stroke-linejoin="round"/><path d="M34 74V52h28v22M34 63h28" fill="none" stroke="#34d399" stroke-width="6"/></svg>')
        return web.Response(text=svg, content_type="image/svg+xml")

    async def health(_):
        return web.json_response({"ok": True})

    # -------------------------------------------------------- sign in by a one time link from the bot
    def simple_page(inner: str) -> web.Response:
        return web.Response(content_type="text/html", text=(
            '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<link rel="stylesheet" href="/static/app.css"><title>Склад</title><main class="gate">' + inner + "</main>"))

    async def login_page(request):
        # a button, not an automatic sign in: link previews must not spend the one time token
        token = html.escape(request.query.get("t", ""), quote=True)
        return simple_page('<h1>Склад</h1><p>Войти на этом устройстве?</p><form method="post" action="/login">'
                           f'<input type="hidden" name="t" value="{token}"><button class="btn primary">Войти</button></form>')

    async def login(request):
        form = await request.post()
        raw = str(form.get("t", ""))
        ctx = tenants.get(raw.split("~", 1)[0]) if "~" in raw else None
        if ctx:
            CURRENT.set(ctx)
        user = sklad.check_token(raw, "login", consume=True)
        if not user:
            return simple_page("<h1>Ссылка не действует</h1><p>Она одноразовая и живёт 10 минут. "
                               "Нажмите в боте «Ссылка на сайт», чтобы получить новую.</p>")
        response = web.Response(status=303, headers={"Location": "/"})
        response.set_cookie(COOKIE, sklad.make_token(user["id"], "session", SESSION_TTL), max_age=SESSION_TTL,
                            httponly=True, samesite="Lax", secure=secure, path="/")
        return response

    SIGNIN = ('<h1>Склад</h1><form method="post" action="/signin"><label>Почта<input name="login" '
              'autocomplete="username" required></label><label>Пароль<input name="password" type="password" '
              'autocomplete="current-password" required></label><button class="btn primary">Войти</button></form>'
              '<p class="sub">Входя, вы соглашаетесь пользоваться складом только для своей работы, не копировать '
              'программу и не передавать доступ другим людям.</p>')

    REGISTER = ('<h1>Регистрация в складе</h1><form method="post" action="/register"><input type="hidden" name="c" '
                'value="{code}">{mail}<label>Пароль (не короче 8 символов)<input name="password" type="password" '
                'autocomplete="new-password" minlength="8" required></label><label>Пароль ещё раз<input name="again" '
                'type="password" autocomplete="new-password" minlength="8" required></label>'
                '<button class="btn primary">Зарегистрироваться</button></form><p class="sub">Пароль знаете только вы: '
                'он хранится в зашифрованном виде, владелец сервиса его не видит. Регистрируясь, вы соглашаетесь '
                'пользоваться складом только для своей работы, не копировать программу и не передавать доступ.</p>')

    def register_form(code: str, row: dict, error: str = "") -> web.Response:
        mail = "" if row["login"] else ('<label>Ваша почта<input name="email" type="email" autocomplete="email" '
                                        'required></label>')
        note = f'<p class="error">{html.escape(error)}</p>' if error else ""
        return simple_page(note + REGISTER.format(code=html.escape(code, quote=True), mail=mail))

    async def register_page(request):
        code = request.query.get("c", "")
        row = tenants.pending(code)
        if not row:
            return simple_page("<h1>Ссылка не действует</h1><p>Она одноразовая и живёт 3 дня. Попросите новую.</p>")
        return register_form(code, row)

    async def register(request):
        form = await request.post()
        code = str(form.get("c", ""))
        row = tenants.pending(code)
        if not row:
            return simple_page("<h1>Ссылка не действует</h1><p>Она одноразовая и живёт 3 дня. Попросите новую.</p>")
        try:
            ctx = tenants.register(code, str(form.get("email", "")), str(form.get("password", "")), str(form.get("again", "")))
        except SkladError as e:
            return register_form(code, row, str(e))
        owner = ctx.sklad.db.one("SELECT * FROM users WHERE role='owner' AND active=1 ORDER BY id")
        response = web.Response(status=303, headers={"Location": "/"})
        response.set_cookie(COOKIE, ctx.sklad.make_token(owner["id"], "session", SESSION_TTL), max_age=SESSION_TTL,
                            httponly=True, samesite="Lax", secure=secure, path="/")
        return response

    async def signin_page(_):
        return simple_page(SIGNIN)

    async def signin(request):
        form = await request.post()
        ip = request.headers.get("X-Forwarded-For", "").split(",")[-1].strip() or request.remote or ""
        try:
            ctx = tenants.verify(str(form.get("login", "")), str(form.get("password", "")), ip)
        except SkladError as e:
            return simple_page(f'<h1>Вход</h1><p>{html.escape(str(e))}</p><p><a href="/signin">Назад</a></p>')
        owner = ctx.sklad.db.one("SELECT * FROM users WHERE role='owner' AND active=1 ORDER BY id") if ctx else None
        if not owner:
            return simple_page('<h1>Вход</h1><p>Неверный логин или пароль.</p><p><a href="/signin">Назад</a></p>')
        response = web.Response(status=303, headers={"Location": "/"})
        response.set_cookie(COOKIE, ctx.sklad.make_token(owner["id"], "session", SESSION_TTL), max_age=SESSION_TTL,
                            httponly=True, samesite="Lax", secure=secure, path="/")
        return response

    def admin(request):
        """Only the owner of the main database runs the service for the others."""
        need(request["user"], 3)
        if CURRENT.get().slug != MAIN:
            raise Forbidden("Это может только владелец сервиса")

    async def clients(request):
        admin(request)
        return web.json_response({"clients": tenants.clients(), "bot": bot_name, "site": public_url.rstrip("/")})

    def start_link(code: str) -> str:
        return f"https://t.me/{bot_name}?start=own_{code}" if bot_name else ""

    def reg_link(reg: str) -> str:
        return f"{public_url.rstrip('/')}/register?c={reg}"

    async def client_add(request):
        admin(request)
        made = tenants.create((await body(request)).get("name", ""))
        return web.json_response({"link": reg_link(made["reg"]), "tg": start_link(made["code"])})

    async def client_reset(request):
        admin(request)
        return web.json_response({"link": reg_link(tenants.reset_password((await body(request))["slug"])["reg"])})

    async def client_code(request):
        admin(request)
        code = tenants.new_code((await body(request))["slug"])
        return web.json_response({"code": code, "link": start_link(code)})

    async def client_active(request):
        admin(request)
        data = await body(request)
        tenants.set_active(data["slug"], bool(data.get("active")))
        return web.json_response({"ok": True})

    async def permanent(request):
        """A person's own address: opening it signs in this browser."""
        user = sklad.check_link(request.match_info["key"])
        if not user:
            return simple_page("<h1>Ссылка не действует</h1><p>Нажмите в боте «Ссылка на сайт» и откройте новую ссылку.</p>")
        response = web.Response(body=(STATIC / "index.html").read_bytes(), content_type="text/html", charset="utf-8")
        current = sklad.check_token(request.cookies.get(COOKIE, ""), "session")
        if not current or current["id"] != user["id"]:
            response.set_cookie(COOKIE, sklad.make_token(user["id"], "session", SESSION_TTL), max_age=SESSION_TTL,
                                httponly=True, samesite="Lax", secure=secure, path="/")
        return response

    async def cabinets(request):
        if not uzum:
            raise SkladError("Uzum не подключён")
        return web.json_response({"cabinets": uzum.cabinets(request["user"])})

    async def cabinet_add(request):
        if not uzum:
            raise SkladError("Uzum не подключён")
        data = await body(request)
        shops = await uzum.add_account(request["user"], data.get("name", ""), data.get("key", ""))
        uzum.kick()
        return web.json_response({"shops": shops})

    async def cabinet_remove(request):
        if not uzum:
            raise SkladError("Uzum не подключён")
        uzum.remove_account(request["user"], (await body(request))["name"])
        return web.json_response({"ok": True})

    async def logout(request):
        sklad.db.run("DELETE FROM tokens WHERE user_id=? AND kind='session'", request["user"]["id"])
        response = web.json_response({"ok": True})
        response.del_cookie(COOKIE, path="/")
        return response

    # -------------------------------------------------------- API
    async def me(request):
        u = request["user"]
        return web.json_response({
            "user": {"id": u["id"], "name": u["name"], "role": u["role"], "role_name": ROLE_NAMES[u["role"]]},
            "warehouses": sklad.warehouses(), "types": TYPES, "statuses": STATUS_NAMES, "channels": CHANNELS,
            "today": today(), "lang": u.get("lang") or "", "bot": bot_name, "uzum": bool(uzum and uzum.enabled),
            "client": CURRENT.get().name, "admin": CURRENT.get().slug == MAIN and u["role"] == "owner",
            "vision": vision.enabled()})

    async def language(request):
        sklad.set_lang(request["user"], (await body(request)).get("lang"))
        return web.json_response({"ok": True})

    async def card_name(request):
        data = await body(request)
        sklad.card_name(request["user"], data.get("group"), data.get("ru"), data.get("uz"))
        return web.json_response({"ok": True})

    async def dictionary(_):
        return web.Response(text="window.UZ = " + (STATIC / "uz.json").read_text(encoding="utf-8") + ";",
                            content_type="application/javascript", charset="utf-8")

    async def dashboard(request):
        data = sklad.dashboard(request["user"])
        data["tasks"] += refill.tasks(sklad, request["user"])["count"]
        return web.json_response(data)

    async def tasks_get(request):
        out = refill.tasks(sklad, request["user"])
        out["short"] = shop_only(request["user"], shortages(sklad, request["user"]))
        return web.json_response(out)

    def shop_only(u: dict, items: list) -> list:
        if u["role"] != "owner":  # the staff works with shops, not with legal entities
            for x in items:
                x.pop("account", None)
        return items

    async def stock(request):
        wid = request.query.get("warehouse") or None
        return web.json_response({"rows": sklad.stock(request["user"], wid), "uzum": uzum.status() if uzum else None})

    async def uzum_sync(request):
        need(request["user"], 2)
        if not (uzum and uzum.enabled):
            raise SkladError("Сначала добавьте кабинет Uzum: Ещё → Кабинеты Uzum")
        if uzum.lock.locked():
            raise SkladError("Остатки уже обновляются, подождите минуту")
        return web.json_response(await uzum.run())

    async def returns(request):
        u = request["user"]
        done = sklad.returns_done(u)
        for d in done:
            d["actions"] = []
            hide_money(u, d)
        return web.json_response({"waiting": sklad.waiting_returns(u), "done": done,
                                  "skipped": sklad.skipped_returns(u), "utilized": sklad.utilized_returns(u),
                                  "sorting": sklad.sorting_returns(u), "here": sklad.utilized_here(u)})

    async def return_utilize(request):
        data = await body(request)
        return web.json_response(sklad.utilize_return(request["user"], data.get("id"), bool(data.get("keep"))))

    async def return_act(request):
        need(request["user"], 1)
        form = await request.post()
        upload = form.get("file")
        if not isinstance(upload, web.FileField):
            raise SkladError("Выберите фото акта")
        content = upload.file.read()
        kinds = {b"\xff\xd8\xff": "jpg", b"\x89PNG": "png", b"RIFF": "webp"}
        ext = next((e for magic, e in kinds.items() if content.startswith(magic)), None)
        if ext == "webp" and content[8:12] != b"WEBP":
            ext = None
        if not ext or len(content) > 6 * 1024 * 1024:
            raise SkladError("Нужно фото JPG, PNG или WEBP до 6 МБ")
        name = f"{secrets.token_hex(16)}.{ext}"
        photos.mkdir(parents=True, exist_ok=True)
        (photos / name).write_bytes(content)
        return web.json_response(sklad.set_return_act(request["user"], form.get("id"), name))

    async def return_act_ok(request):
        return web.json_response(sklad.approve_return_act(request["user"], (await body(request)).get("id")))

    async def return_state(request):
        data = await body(request)
        sklad.return_state(request["user"], data["id"], data.get("state"))
        return web.json_response({"ok": True})

    async def return_accept(request):
        data = await body(request)
        return web.json_response(sklad.accept_return(request["user"], data["id"], data["warehouse_id"], data["lines"]))

    async def return_hide(request):
        sklad.hide_return(request["user"], (await body(request))["id"])
        return web.json_response({"ok": True})

    async def money_get(request):
        return web.json_response(money.overview(request["user"]))

    async def partner_save(request):
        return web.json_response({"id": money.save_partner(request["user"], await body(request))})

    async def payment_add(request):
        return web.json_response({"id": money.add_payment(request["user"], await body(request))})

    async def payment_delete(request):
        money.delete_payment(request["user"], (await body(request))["id"])
        return web.json_response({"ok": True})

    async def doc_money_get(request):
        return web.json_response(money.doc_money(request["user"], request.query.get("id", "")))

    async def doc_money_set(request):
        return web.json_response(money.set_doc_money(request["user"], await body(request)))

    async def report(request):
        q, u = request.query, request["user"]
        kind = q.get("kind")
        if kind == "profit":
            return web.json_response(money.profit(u, q.get("from", ""), q.get("to", "")))
        if kind == "uzum":
            return web.json_response(money.uzum_summary(u))
        if kind == "shop":
            return web.json_response(money.shop_list(u, q.get("account", ""), q.get("shop", ""), q.get("days") or 45))
        if kind == "movement":
            return web.json_response(money.movement(u, q.get("from", ""), q.get("to", "")))
        return web.json_response(money.purchase(u, q.get("days") or 45))

    async def invoices(request):
        rows = invoice_list(sklad, request["user"])
        known = sklad.db.one("SELECT COUNT(*) n FROM uzum_invoices")["n"]
        return web.json_response({"invoices": rows, "known": known, "facts": invoice_facts(sklad),
                                  "uzum": uzum.status() if uzum else None})

    def seller():
        if not (cabinet and cabinet.enabled):
            raise CabinetError(NOT_SET)
        return cabinet

    async def cabinet_shops(request):
        ready = bool(cabinet and cabinet.enabled)
        return web.json_response({"enabled": ready, "note": "" if ready else NOT_SET,
                                  "shops": cabinet.shops() if ready else []})

    async def group_info(request):
        need(request["user"], 3)
        chat = sklad.db.setting("topics_chat")
        topics = json.loads(sklad.db.setting("topics") or "{}") if chat else {}
        return web.json_response({"bot": bot_name, "connected": bool(chat or sklad.db.setting("group_chat")),
                                  "title": sklad.db.setting("topics_title") if chat else "",
                                  "topics": [name for kind, name in TOPICS if kind in topics],
                                  "acts": bool(cabinet and cabinet.enabled),
                                  "error": sklad.db.setting("tg_error") or sklad.db.setting("pin_error") or ""})

    async def group_test(request):
        need(request["user"], 3)
        chat = sklad.db.setting("topics_chat")
        topics = json.loads(sklad.db.setting("topics") or "{}") if chat else {}
        for kind, name in TOPICS:
            if kind in topics:
                sklad.notify(f"✅ Проверка темы {name}", kind)
        if not topics:
            sklad.notify("✅ Проверка группы склада")
        return web.json_response({"ok": True})

    async def group_off(request):
        need(request["user"], 3)
        for key in ("topics_chat", "group_chat", "accept_chat"):
            sklad.db.set_setting(key, "")
        return web.json_response({"ok": True})

    async def cabinet_logins(request):
        return web.json_response({"logins": cabinet.logins(request["user"]) if cabinet else []})

    async def cabinet_login(request):
        d = await body(request)
        if not cabinet:
            raise SkladError("Uzum не подключён")
        await cabinet.add_login(request["user"], d.get("login"), d.get("password"))
        return web.json_response({"ok": True})

    async def cabinet_login_remove(request):
        d = await body(request)
        if not cabinet:
            raise SkladError("Uzum не подключён")
        cabinet.remove_login(request["user"], d.get("id"))
        return web.json_response({"ok": True})

    async def cabinet_check(request):
        return web.json_response({"results": await seller().check(request["user"])})

    async def cabinet_groups(request):
        return web.json_response({"groups": await seller().groups(request["user"], request.query.get("shop"))})

    async def cabinet_skus(request):
        q = request.query
        return web.json_response(await seller().skus(request["user"], q.get("shop"), q.get("group", ""),
                                                     q.get("q", ""), q.get("page", 0)))

    async def cabinet_stocks(request):
        d = await body(request)
        return web.json_response({"stocks": await seller().stocks(request["user"], d.get("shop_id"), d.get("items"))})

    async def cabinet_slots(request):
        d = await body(request)
        return web.json_response({"slots": await seller().slots(request["user"], d.get("shop_id"), d.get("items"),
                                                                d.get("stock_id"))})

    async def cabinet_create(request):
        # the goods leave our shelf when Uzum begins to accept them, not when the invoice is made
        return web.json_response(await seller().create(request["user"], {**await body(request), "write_off": False, "auto": False, "batch_id": None}))

    async def cabinet_dates(request):
        return web.json_response({"slots": await seller().dates(request["user"], request.query.get("id"))})

    async def cabinet_set_date(request):
        d = await body(request)
        await seller().set_date(request["user"], d.get("id"), d.get("time_from"), str(d.get("token") or ""))
        return web.json_response({"ok": True})

    async def return_dates(request):
        return web.json_response({"slots": await seller().return_dates(request["user"], request.query.get("id"))})

    async def return_set_date(request):
        d = await body(request)
        await seller().set_return_date(request["user"], d.get("id"), d.get("time_from"), str(d.get("token") or ""))
        return web.json_response({"ok": True})

    async def cabinet_cancel(request):
        d = await body(request)
        return web.json_response(await seller().cancel(request["user"], d.get("id"), bool(d.get("return_goods")),
                                                       bool(d.get("accept_fine"))))

    async def invoice_write_off(request):
        d = await body(request)
        if not cabinet:
            raise SkladError("Uzum не подключён")
        return web.json_response({"doc_id": cabinet.write_off(request["user"], d.get("id"), d.get("warehouse_id"),
                                                              bool(d.get("add_missing")))})

    async def labels(request):
        items = sklad.labels(request["user"])
        for item in items:  # the same content as in Uzum's own label: the barcode number and nothing else
            item["qr"] = qr_rows(item["barcode"]) if item["barcode"] else None
        return web.json_response({"items": items})

    async def labels_receive(request):
        doc = sklad.receive_labels(request["user"], await body(request))
        return web.json_response({"id": doc["id"]})

    async def barcodes(request):
        return web.json_response({"made": sklad.make_barcodes(request["user"])})

    async def fbs(request):
        need(request["user"], 2)
        if not (uzum and uzum.enabled):
            raise SkladError("Сначала добавьте кабинет Uzum: Ещё → Кабинеты Uzum")
        data = await body(request)
        return web.json_response({"amount": await uzum.set_fbs(request["user"], data["sku_id"], data["amount"])})

    async def photo_upload(request):
        need(request["user"], 2)
        form = await request.post()
        upload = form.get("file")
        if not isinstance(upload, web.FileField):
            raise SkladError("Выберите фото")
        content = upload.file.read()
        kinds = {b"\xff\xd8\xff": "jpg", b"\x89PNG": "png", b"RIFF": "webp"}
        ext = next((e for magic, e in kinds.items() if content.startswith(magic)), None)
        if not ext or len(content) > 3 * 1024 * 1024:
            raise SkladError("Нужно фото JPG, PNG или WEBP до 3 МБ")
        pid = sklad.product(form.get("product_id"))["id"]
        name = f"{secrets.token_hex(16)}.{ext}"  # unguessable: <img> tags cannot send the Mini App header
        photos.mkdir(parents=True, exist_ok=True)
        (photos / name).write_bytes(content)
        old = sklad.set_photo(request["user"], pid, name)
        if old:
            (photos / old).unlink(missing_ok=True)
        return web.json_response({"url": f"/photo/{name}"})

    async def photo(request):
        name = request.match_info["name"]
        if not re.fullmatch(r"[0-9a-f]{32}\.(jpg|png|webp)", name) or not (photos / name).is_file():
            raise web.HTTPNotFound()
        kind = {"jpg": "jpeg"}.get(name[-3:], name.rsplit(".", 1)[1])
        return web.Response(body=(photos / name).read_bytes(), content_type=f"image/{kind}")

    thumbs = Path(data_dir or ".") / "thumbs"  # small copies of Uzum pictures, fetched once
    fetching: set = set()
    making: set = set()

    def thumb_file(url: str) -> Path:
        return thumbs / (hashlib.sha1(url.encode()).hexdigest() + ".jpg")

    async def fetch_pictures(urls: list):
        gate = asyncio.Semaphore(12)

        async def one(session, url):
            try:
                async with gate, session.get(url, allow_redirects=False) as answer:
                    if answer.status != 200 or (answer.content_length or 0) >= 3 * 1024 * 1024:
                        return
                    content = await answer.read()
            except (aiohttp.ClientError, asyncio.TimeoutError):
                return  # the table keeps the link instead
            small = excel.thumbnail(content)
            if small:
                thumbs.mkdir(parents=True, exist_ok=True)
                thumb_file(url).write_bytes(small)

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
            await asyncio.gather(*(one(session, url) for url in urls))

    async def pictures(rows) -> dict:
        """Thumbnails for the cost table. The file is never held back: what is not fetched in PICTURE_WAIT
        seconds goes on loading behind and is in the next download."""
        found, missing = {}, []
        for r in rows[:1500]:
            url = r["image"] or ""
            if url.startswith("/photo/") and (photos / url[7:]).is_file():
                small = excel.thumbnail((photos / url[7:]).read_bytes())
                if small:
                    found[r["id"]] = small
            elif url.startswith("https://images.uzum.uz/") and not thumb_file(url).is_file():
                missing.append(url)
        running = {task for task in fetching if not task.done()}
        if missing and not running:
            fetching.clear()
            running = {asyncio.ensure_future(fetch_pictures(list(dict.fromkeys(missing))))}
            fetching.update(running)
        if running:
            await asyncio.wait(running, timeout=PICTURE_WAIT)
        for r in rows[:1500]:
            url = r["image"] or ""
            if url.startswith("https://images.uzum.uz/") and thumb_file(url).is_file():
                found[r["id"]] = thumb_file(url).read_bytes()
        return found

    def hide_money(u: dict, d: dict) -> dict:
        """Prices of a batch (yuan, rates, cargo, cost) are for the owner; the manager sees them in the batches only."""
        if u["role"] != "owner" and not (is_boss(u) and d.get("type") == "supply"):
            for key in ("rate_cny", "rate_usd", "cargo_usd", "total_cny", "shot", "check"):
                d.pop(key, None)
            for line in d.get("lines") or []:
                for key in ("price_cny", "cargo_usd", "cost", "yuan"):
                    line.pop(key, None)
            kit = json.loads(d["kit"] or "[]") if isinstance(d.get("kit"), str) else d.get("kit") or []
            d["kit"] = [{k: v for k, v in x.items() if k != "yuan"} for x in kit]
        return d

    async def docs(request):
        u = request["user"]
        items = sklad.docs(u, open_only=request.query.get("open") == "1")
        for d in items:
            d["actions"] = sklad.actions(u, d)
            hide_money(u, d)
        return web.json_response({"docs": items})

    async def rates(request):
        need(request["user"], 3)
        return web.json_response(sklad.rates())

    async def rates_save(request):
        data = await body(request)
        return web.json_response(sklad.set_rates(request["user"], data.get("cny"), data.get("usd")))

    async def price_save(request):
        data = await body(request)
        return web.json_response({"price": sklad.set_price(request["user"], list(data.get("ids") or [])[:5000], data.get("price"))})

    async def lost(request):
        return web.json_response({"lost": lost_goods(sklad, request["user"]), "paid": paid_storage(sklad, request["user"])})

    async def shortage_list(request):
        return web.json_response({"items": shop_only(request["user"], shortages(sklad, request["user"]))})

    async def shortage_close(request):
        data = await body(request)
        return web.json_response(close_shortage(sklad, request["user"], data.get("id"), data.get("note"), data.get("how") or ""))

    async def unsettled_drop(request):
        return web.json_response(settle_drop(sklad, request["user"], (await body(request)).get("id")))

    async def batch_save(request):
        data = await body(request)
        return web.json_response(sklad.set_batch(request["user"], data.get("id"), data))

    async def batches(request):
        return web.json_response({"batches": sklad.batches(request["user"], request.query.get("product"))})

    async def shortage_reason(request):
        data = await body(request)
        return web.json_response(explain_shortage(sklad, request["user"], data.get("id"), data.get("note")))

    # ---------------- goods on the way from China
    async def transit(request):
        u = request["user"]
        need(u, 1)
        rows = sklad.db.q("SELECT id FROM docs WHERE type='supply' AND status IN ('planned','transit') ORDER BY eta='', eta, id")
        came = sklad.db.q("SELECT id FROM docs WHERE type='supply' AND status='received' ORDER BY updated_at DESC, id DESC LIMIT 100")

        linked = refill.links(sklad)

        def view(r):
            d = sklad.doc(r["id"])
            d = hide_money(u, {**d, **buy.card_view(sklad, d), "actions": sklad.actions(u, d), "invoices": linked.get(d["id"], [])})
            return shop_only(u, [d])[0]
        out = {"coming": [view(r) for r in rows], "came": [view(r) for r in came], "drafts": []}
        if is_boss(u):
            out.update(drafts=buy.drafts(sklad, u), rates=buy.last_rates(sklad, u))
        return web.json_response(out)

    async def order_save(request):
        u, data = request["user"], await body(request)
        before = sklad.doc(data["id"]) if data.get("id") else None
        d = (buy.edit_order if before else buy.confirm_draft if data.get("draft") else buy.create_order)(sklad, u, data)
        asks = refill.after_edit(sklad, before, d) if before else {"off": [], "move": []}
        make_ticked()
        return web.json_response({**hide_money(u, d), "asks": asks})

    def make_ticked():
        """The tick is the consent: the invoices of ticked batches are made at once if the cabinet is connected."""
        if refill.make_batches(sklad) and cabinet and cabinet.enabled:
            work_soon(cabinet)

    def work_soon(ready_cabinet):
        task = asyncio.create_task(trips.work(sklad, ready_cabinet))
        making.add(task)  # otherwise the task may be thrown away before it finishes
        task.add_done_callback(making.discard)

    async def order_item(request):
        return web.json_response(buy.move_item(sklad, request["user"], await body(request)))

    async def order_link(request):
        d = buy.link_card(sklad, request["user"], await body(request))
        make_ticked()
        return web.json_response({"id": d["id"]})

    async def order_plan(request):
        return web.json_response(refill.preview(sklad, request["user"], await body(request)))

    async def order_move(request):
        data = await body(request)
        return web.json_response({"lines": await trips.reschedule(sklad, cabinet if cabinet and cabinet.enabled else None, request["user"],
                                                                 data.get("id"), data.get("eta"))})

    async def memory_get(request):
        return web.json_response({"items": buy.memory_list(sklad, request["user"])})

    async def memory_post(request):
        return web.json_response(buy.memory_save(sklad, request["user"], await body(request)))

    async def order_drop(request):
        buy.delete_draft(sklad, request["user"], (await body(request)).get("draft"))
        return web.json_response({"ok": True})

    async def order_arrive(request):
        d = buy.arrive(sklad, request["user"], await body(request))
        refill.tick(sklad)
        if cabinet and cabinet.enabled:
            work_soon(cabinet)
        return web.json_response(hide_money(request["user"], d))

    async def order_fact(request):
        return web.json_response(hide_money(request["user"], buy.set_fact(sklad, request["user"], await body(request))))

    async def order_photo(request):
        need(request["user"], 1)
        form = await request.post()
        upload = form.get("file")
        if not isinstance(upload, web.FileField):
            raise SkladError("Выберите фото")
        content = upload.file.read()
        ext = image_ext(content)
        if not ext or len(content) > 6 * 1024 * 1024:
            raise SkladError("Нужно фото JPG, PNG или WEBP до 6 МБ")
        name = f"{secrets.token_hex(16)}.{ext}"
        photos.mkdir(parents=True, exist_ok=True)
        (photos / name).write_bytes(content)
        try:
            return web.json_response(buy.set_arrive_photo(sklad, request["user"], form.get("id"), name))
        except SkladError:
            (photos / name).unlink(missing_ok=True)
            raise

    # ---------------- automatic invoices
    async def refill_get(request):
        u = request["user"]
        need_boss(u)
        out = {**refill.table(sklad, u), "late": refill.late(sklad), "connected": bool(cabinet and cabinet.enabled)}
        shop_only(u, out["cards"] + [i for c in out["cards"] for i in c["items"]])
        return web.json_response(out)

    async def refill_take(request):
        ready_cabinet = seller()  # without a sign-in nothing is taken
        done = refill.take(sklad, request["user"], await body(request))
        work_soon(ready_cabinet)  # the first ones are made at once
        return web.json_response(done)

    async def refill_checked(request):
        return web.json_response(refill.checked(sklad, request["user"]))

    async def refill_daily(request):
        data = await body(request)
        return web.json_response(refill.set_daily(sklad, request["user"], data.get("sku_id"), data.get("daily")))

    async def refill_less(request):
        return web.json_response(refill.go_with_less(sklad, request["user"], (await body(request)).get("id")))

    async def refill_wait(request):
        return web.json_response({"text": trips.burn_wait(sklad, request["user"], (await body(request)).get("id"))})

    async def trips_queue(request):
        data = await body(request)
        return web.json_response(trips.queue_act(sklad, request["user"], data.get("id"), bool(data.get("again"))))

    async def trips_settings(request):
        return web.json_response(trips.save_settings(sklad, request["user"], await body(request)))

    async def per_box(request):
        data = await body(request)
        return web.json_response({"per_box": trips.set_per_box(sklad, request["user"], list(data.get("ids") or [])[:500], data.get("qty"), data.get("full"))})

    async def helper(request):
        u = request["user"]
        need(u, 1)
        data = await body(request)
        count_key = f"help:{u['id']}:{today()}"
        used = int(sklad.db.setting(count_key) or 0)
        if used >= vision.HELP_LIMIT:
            raise SkladError(f"На сегодня вопросов больше нет (лимит {vision.HELP_LIMIT}). Спросите владельца.")
        pages = {str(k)[:20]: str(v)[:40] for k, v in list((data.get("pages") or {}).items())[:20]} if isinstance(data.get("pages"), dict) else {}
        sklad.db.set_setting(count_key, str(used + 1))
        try:
            answer = await vision.ask(data.get("question"), data.get("selected"), str(data.get("page") or "")[:20],
                                      "uz" if data.get("lang") == "uz" else "ru", pages)
        except Exception:
            sklad.db.set_setting(count_key, str(max(int(sklad.db.setting(count_key) or 1) - 1, 0)))
            raise
        return web.json_response(answer)

    async def seasonal_save(request):
        data = await body(request)
        return web.json_response({"seasonal": money.set_seasonal(request["user"], data.get("id"), data.get("on"))})

    async def comm_save(request):
        data = await body(request)
        return web.json_response({"pct": sklad.set_comm(request["user"], list(data.get("ids") or [])[:5000], data.get("pct"))})

    async def cost_save(request):
        data = await body(request)
        total = sklad.set_cost(request["user"], list(data.get("ids") or [])[:5000], data.get("cny"), data.get("usd"), data.get("cost"),
                               bool(data.get("keep")))
        return web.json_response({"cost": total})

    async def box_list(request):
        return web.json_response(sklad.boxes(request["user"], request.query.get("warehouse")))

    async def box_one(request):
        return web.json_response(sklad.box(request["user"], request.query.get("id", "")))

    async def box_add(request):
        return web.json_response(sklad.add_boxes(request["user"], await body(request)))

    async def box_place(request):
        data = await body(request)
        return web.json_response(sklad.move_box(request["user"], data["id"], data.get("place", "")))

    async def box_disband(request):
        data = await body(request)
        ids = data["ids"] if data.get("ids") is not None else [data["id"]]
        return web.json_response(sklad.disband_many(request["user"], ids, bool(data.get("writeoff")), data.get("reason") or ""))

    async def box_item(request):
        data = await body(request)
        return web.json_response(sklad.set_box_item(request["user"], data["id"], data["product_id"], data["qty"]))

    async def pick(request):
        return web.json_response(sklad.pick(request["user"], request.query.get("doc", "")))

    async def qr(request):  # pictures for the stickers: box numbers and shelf addresses
        need(request["user"], 1)
        codes = [c[:30] for c in request.query.get("codes", "").split(",") if c][:100]
        return web.json_response({c: qr_rows(c) for c in codes})

    async def product_card(request):
        return web.json_response(sklad.card(request["user"], request.query.get("id", "")))

    async def product_save(request):
        data = await body(request)
        pid = as_int(data["id"], "Товар", 1) if data.get("id") else None
        return web.json_response({"id": sklad.save_product(request["user"], data, pid)})

    async def product_archive(request):
        sklad.archive_product(request["user"], (await body(request))["id"])
        return web.json_response({"ok": True})

    async def cell(request):
        data = await body(request)
        sklad.set_cell(request["user"], data["product_id"], data["warehouse_id"], data.get("cell", ""))
        return web.json_response({"ok": True})

    async def doc_create(request):
        return web.json_response(hide_money(request["user"], sklad.create_doc(request["user"], await body(request))))

    async def doc_act(request):
        data = await body(request)
        return web.json_response(hide_money(request["user"], sklad.act(request["user"], data["id"], data["action"], data)))

    async def warehouse_save(request):
        data = await body(request)
        wid = as_int(data["id"], "Склад", 1) if data.get("id") else None
        return web.json_response({"id": sklad.save_warehouse(request["user"], data.get("name", ""), wid)})

    async def staff(request):
        return web.json_response({"staff": sklad.staff(request["user"])})

    async def staff_save(request):
        data = await body(request)
        sklad.set_staff(request["user"], as_int(data["id"], "Сотрудник", 1), data.get("active"), data.get("role"))
        return web.json_response({"ok": True})

    async def invite(request):
        data = await body(request)
        code = sklad.invite(request["user"], data.get("name", ""), data.get("role", ""))
        link = f"https://t.me/{bot_name}?start=inv_{code}" if bot_name else ""
        return web.json_response({"link": link, "code": code})

    async def journal(request):
        need(request["user"], 2)
        return web.json_response({"events": sklad.db.q(
            "SELECT e.at, e.text, e.doc_id, u.name user FROM events e LEFT JOIN users u ON u.id=e.user_id "
            "ORDER BY e.id DESC LIMIT 200")})

    async def file_link(request):
        """Downloads do not carry the Mini App header, so they get a short lived one time address."""
        data = await body(request)
        u = request["user"]
        kind = data.get("kind") if data.get("kind") in ("template", "backup", "act", "cost") else "stock"
        if kind == "act":
            number = as_int(data.get("id"), "Накладная", 1)
            return web.json_response({"url": f"/download?k=act&id={number}&t={sklad.make_token(u['id'], kind, 300)}"})
        if kind in ("backup", "cost"):
            need(u, 3)
        token = sklad.make_token(u["id"], kind, 300)
        return web.json_response({"url": f"/download?k={kind}&t={token}"})

    async def download(request):
        kind = request.query.get("k") if request.query.get("k") in ("template", "backup", "act", "cost") else "stock"
        user = sklad.check_token(request.query.get("t", ""), kind, consume=True)
        if not user:
            return simple_page("<h1>Ссылка не действует</h1><p>Нажмите «Скачать» ещё раз.</p>")
        if kind == "act":
            try:  # opened by the browser itself: the reason must be a page, not {"error": ...}
                pdf = await seller().act(user, request.query.get("id"))
            except SkladError as e:
                return simple_page(f"<h1>Акт не получен</h1><p>{html.escape(str(e))}</p>")
            sklad.db.run("UPDATE uzum_invoices SET act_state=1, act_tries=0, act_at=0 WHERE id=? AND act_state<>2",
                         as_int(request.query.get("id"), "Накладная", 1))  # once: the group gets it too
            return web.Response(body=pdf, headers={"Content-Type": "application/pdf",
                                                   "Content-Disposition": 'attachment; filename="akt-otpravki.pdf"'})
        if kind == "backup":
            need(user, 3)
            copy = sklad.db.export(CURRENT.get().home / "backups")
            content = copy.read_bytes()
            copy.unlink()  # the temporary copy made above
            return web.Response(body=content, headers={
                "Content-Disposition": f'attachment; filename="{copy.name}"', "Content-Type": "application/octet-stream"})
        if kind == "cost":
            found = await pictures(excel.cost_rows(sklad, user))
            content, name = excel.cost_template(sklad, user, public_url.rstrip("/"), found), "sebestoimost.xlsx"
        elif kind == "template":
            content, name = excel.template(), "shablon.xlsx"
        else:
            content, name = excel.export_stock(sklad, user), f"ostatki-{time.strftime('%Y-%m-%d')}.xlsx"
        return web.Response(body=content, headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"})

    async def import_file(request):
        need(request["user"], 3)
        form = await request.post()
        upload = form.get("file")
        if not isinstance(upload, web.FileField):
            raise SkladError("Выберите файл Excel")
        result = excel.import_products(sklad, request["user"], upload.file.read(), form.get("warehouse_id"))
        return web.json_response(result)

    app = web.Application(middlewares=[guard], client_max_size=16 * 1024 * 1024)
    app.add_routes([
        web.get("/", page("index.html", "text/html")),
        web.get("/static/app.css", page("app.css", "text/css")),
        web.get("/static/app.js", page("app.js", "application/javascript")),
        web.get("/static/fx.js", page("fx.js", "application/javascript")),
        web.get("/static/gsap.min.js", page("gsap.min.js", "application/javascript")),
        web.get("/static/lenis.min.js", page("lenis.min.js", "application/javascript")),
        web.get("/static/extra.js", page("extra.js", "application/javascript")),
        web.get("/static/invoice.js", page("invoice.js", "application/javascript")),
        web.get("/static/transit.js", page("transit.js", "application/javascript")),
        web.get("/static/trips.js", page("trips.js", "application/javascript")),
        web.get("/static/boxes.js", page("boxes.js", "application/javascript")),
        web.get("/api/boxes", box_list), web.get("/api/box", box_one), web.post("/api/boxes", box_add),
        web.post("/api/box/place", box_place), web.post("/api/box/disband", box_disband), web.post("/api/box/item", box_item), web.get("/api/pick", pick),
        web.get("/api/qr", qr),
        web.get("/api/rates", rates), web.post("/api/rates", rates_save), web.post("/api/cost", cost_save), web.post("/api/price", price_save), web.post("/api/seasonal", seasonal_save), web.post("/api/batch", batch_save), web.get("/api/batches", batches), web.get("/api/shortages", shortage_list), web.get("/api/tasks", tasks_get), web.post("/api/unsettled/drop", unsettled_drop), web.get("/api/lost", lost), web.post("/api/help", helper), web.post("/api/shortage/close", shortage_close),
        web.post("/api/shortage/reason", shortage_reason), web.get("/api/transit", transit), web.post("/api/order", order_save),
        web.post("/api/order/drop", order_drop), web.post("/api/order/arrive", order_arrive), web.post("/api/order/fact", order_fact),
        web.post("/api/order/photo", order_photo), web.post("/api/order/item", order_item), web.post("/api/order/link", order_link),
        web.post("/api/order/plan", order_plan), web.post("/api/order/move", order_move), web.get("/api/memory", memory_get), web.post("/api/memory", memory_post),
        web.get("/api/refill", refill_get), web.post("/api/refill/take", refill_take), web.post("/api/refill/checked", refill_checked),
        web.post("/api/refill/daily", refill_daily), web.post("/api/refill/less", refill_less), web.post("/api/refill/wait", refill_wait),
        web.post("/api/trips/queue", trips_queue),
        web.post("/api/trips/settings", trips_settings), web.post("/api/per-box", per_box), web.post("/api/comm", comm_save),
        web.get("/static/i18n.js", page("i18n.js", "application/javascript")), web.get("/static/uz.js", dictionary),
        web.post("/api/lang", language), web.post("/api/card-name", card_name),
        web.get("/sw.js", page("sw.js", "application/javascript")), web.get("/photo/{name}", photo),
        web.get("/api/money", money_get), web.post("/api/partner", partner_save), web.post("/api/payment", payment_add),
        web.post("/api/payment/delete", payment_delete), web.get("/api/doc/money", doc_money_get),
        web.post("/api/doc/money", doc_money_set), web.get("/api/report", report), web.post("/api/barcodes", barcodes),
        web.get("/api/labels", labels), web.post("/api/labels/receive", labels_receive),
        web.post("/api/uzum/fbs", fbs), web.post("/api/photo", photo_upload),
        web.get("/manifest.webmanifest", manifest), web.get("/icon.svg", icon), web.get("/health", health),
        web.get("/login", login_page), web.post("/login", login), web.get("/download", download),
        web.get("/signin", signin_page), web.post("/signin", signin), web.get("/register", register_page), web.post("/register", register),
        web.get("/api/clients", clients), web.post("/api/clients", client_add), web.post("/api/clients/reset", client_reset),
        web.post("/api/clients/code", client_code), web.post("/api/clients/active", client_active),
        web.post("/api/logout", logout), web.get("/api/me", me), web.get("/k/{key}", permanent),
        web.get("/api/uzum/accounts", cabinets), web.post("/api/uzum/accounts", cabinet_add),
        web.post("/api/uzum/accounts/delete", cabinet_remove), web.get("/api/dashboard", dashboard),
        web.get("/api/stock", stock), web.get("/api/invoices", invoices),
        web.get("/api/group", group_info), web.post("/api/group/test", group_test),
        web.post("/api/group/off", group_off),
        web.get("/api/cabinet/shops", cabinet_shops), web.get("/api/cabinet/logins", cabinet_logins),
        web.post("/api/cabinet/login", cabinet_login), web.post("/api/cabinet/login/remove", cabinet_login_remove),
        web.post("/api/cabinet/check", cabinet_check),
        web.get("/api/cabinet/groups", cabinet_groups), web.get("/api/cabinet/skus", cabinet_skus),
        web.post("/api/cabinet/stocks", cabinet_stocks), web.post("/api/cabinet/slots", cabinet_slots),
        web.post("/api/cabinet/create", cabinet_create), web.get("/api/cabinet/dates", cabinet_dates),
        web.post("/api/cabinet/date", cabinet_set_date), web.post("/api/cabinet/cancel", cabinet_cancel),
        web.get("/api/cabinet/return-dates", return_dates), web.post("/api/cabinet/return-date", return_set_date), web.post("/api/invoices/write-off", invoice_write_off),
        web.get("/api/docs", docs), web.post("/api/docs", doc_create),
        web.post("/api/doc/act", doc_act), web.get("/api/product", product_card),
        web.post("/api/product", product_save), web.post("/api/product/archive", product_archive),
        web.post("/api/cell", cell), web.post("/api/uzum", uzum_sync),
        web.get("/api/returns", returns), web.post("/api/returns/accept", return_accept), web.post("/api/returns/utilize", return_utilize), web.post("/api/returns/act", return_act), web.post("/api/returns/act-ok", return_act_ok),
        web.post("/api/returns/hide", return_hide),
        web.post("/api/returns/state", return_state), web.post("/api/warehouse", warehouse_save),
        web.get("/api/staff", staff), web.post("/api/staff", staff_save), web.post("/api/invite", invite),
        web.get("/api/journal", journal), web.post("/api/file", file_link), web.post("/api/import", import_file),
    ])
    return app
