"""Telegram bot: access, quick stock questions and notifications to the warehouse group."""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
from datetime import datetime

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramMigrateToChat, TelegramNetworkError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           KeyboardButton, LinkPreviewOptions, MenuButtonWebApp, Message, MessageEntity, ReplyKeyboardMarkup,
                           User, WebAppInfo)

from . import buy, excel, refill, trips, vision
from .core import STATUS_NAMES, TOPICS, TZ, Sklad, SkladError, is_boss, today
from .i18n import tr
from .tenants import CURRENT
from .uzum import date_passed, explain_shortage, invoice_state

log = logging.getLogger("bot")
ACT_TRIES = 12
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
HELP = "Пользуйтесь кнопками внизу. Чтобы найти товар, просто напишите часть названия."
# the buttons under the message field; the text of a pressed button comes back as a message
BUTTONS = {"app": "📦 Склад", "find": "🔍 Найти товар", "low": "⚠️ Заканчивается", "returns": "↩️ Возвраты",
           "tasks": "📋 Задания", "transit": "🚚 В пути", "summary": "📊 Сводка", "site": "🔗 Ссылка на сайт",
           "uzum": "🟣 Кабинеты Uzum", "invoices": "🧾 Накладные", "order": "📷 Заказ из Китая"}
ROWS = (("invoices", "tasks"), ("returns", "low"), ("transit", "find"), ("summary", "site"))
SWITCH = {"ru": "🌐 O‘zbekcha", "uz": "🌐 Русский"}
PRESSED = {tr(label, lang): key for key, label in BUTTONS.items() for lang in ("ru", "uz")}
PRESSED.update({label: "lang" for label in SWITCH.values()})


def keyboard(user: dict) -> ReplyKeyboardMarkup:
    lang = user.get("lang") or "ru"
    rows = [[KeyboardButton(text=tr(BUTTONS[key], lang)) for key in row] for row in ROWS]
    if is_boss(user):
        rows.insert(0, [KeyboardButton(text=tr(BUTTONS["order"], lang))])
    last = [KeyboardButton(text=SWITCH[lang])]
    if user["role"] == "owner":
        last.append(KeyboardButton(text=tr(BUTTONS["uzum"], lang)))
    return ReplyKeyboardMarkup(keyboard=rows + [last], resize_keyboard=True, is_persistent=True)


async def clear_commands(bot: Bot):
    """The list behind «/» is not needed any more: everything is on the buttons."""
    try:
        await bot.delete_my_commands()
    except TelegramAPIError as e:
        log.warning("commands not removed: %s", e)


NO_ADDRESS = ("У сайта пока нет адреса, поэтому не открываются ни ссылка, ни кнопка «Открыть склад».\n\n"
              "Railway → ваш сервис → Settings → Networking → Generate Domain (порт 8080), затем Deploy. "
              "Потом напишите мне /start ещё раз.")


class AddCabinet(StatesGroup):
    name = State()
    key = State()


class Shortage(StatesGroup):
    reason = State()


async def set_menu_button(bot: Bot, public_url: str):
    """The button next to the message field that opens the warehouse inside Telegram."""
    if not public_url.startswith("https://"):
        return
    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Склад", web_app=WebAppInfo(url=public_url)))
    except TelegramAPIError as e:
        log.warning("menu button not set: %s", e)


def chunks(text: str, size: int = 4000):
    part = ""
    for line in text.split("\n"):
        line = line[:size]
        if part and len(part) + len(line) + 1 > size:
            yield part
            part = ""
        part = f"{part}\n{line}" if part else line
    if part:
        yield part


def stock_lines(rows: list[dict], lang: str = "ru") -> str:
    if not rows:
        return tr("Ничего не нашёл. Напишите часть названия, артикул или штрихкод.", lang)
    uz = lang == "uz"
    out = []
    for r in rows:
        market = f"Uzum FBO {r['fbo']}, FBS/DBS {r['fbs']}" if r.get("on_uzum") else ""
        extra = [market, tr(f"в пути {r['inbound']}", lang) if r["inbound"] else "",
                 tr(f"резерв {r['reserve']}", lang) if r["reserve"] else "",
                 tr(f"брак {r['defect']}", lang) if r["defect"] else "",
                 tr(f"ячейка {r['cell']}", lang) if r["cell"] else "",
                 tr(f"полка {r['places']}", lang) if r.get("places") else ""]
        out.append(f"• {r['name']}: {r['good']} {'dona' if uz else 'шт'}" + "".join(f", {e}" for e in extra if e))
    return "\n".join(out)


MARKS = {"waiting": "🟠 Ждёт приёмки", "accepting": "🟠 Uzum принимает", "done": "✅ Принята",
         "short": "⚠️ Принята не полностью", "canceled": "❌ Отменена"}


def invoice_accounts(sklad: Sklad) -> list[str]:
    return [r["account"] for r in sklad.db.q(
        "SELECT account FROM uzum_skus UNION SELECT account FROM uzum_invoices ORDER BY account")]


def invoice_shops(sklad: Sklad, account: str) -> list[dict]:
    return sklad.db.q("SELECT shop_id, shop FROM uzum_invoices WHERE account=? "
                      "UNION SELECT shop_id, shop FROM uzum_skus WHERE account=? ORDER BY shop", account, account)


def without_ip(text: str) -> str:
    """The group is read by the staff: the line with the legal entity is left out."""
    return "\n".join(line for line in text.split("\n") if not line.startswith("ИП: "))


def invoice_text(sklad: Sklad, account: str, shop_id: int, lang: str = "ru", show_ip: bool = True) -> str:
    rows = sklad.db.q("SELECT * FROM uzum_invoices WHERE account=? AND shop_id=? ORDER BY created DESC, id DESC",
                      account, shop_id)
    total = len(rows)
    rows = [r for r in rows if not date_passed(r)]
    ahead = sorted((r for r in rows if invoice_state(r) in ("waiting", "accepting")), key=lambda r: r["slot"] or 9e12)
    rows = ahead[:15] + [r for r in rows if r not in ahead][:max(10 - len(ahead), 3)]
    if not rows:
        text = "В этом магазине накладных пока нет. Они загружаются из Uzum раз в 30 минут."
        if total:
            text = f"Поставок с датой впереди пока нет. Всего накладных этого магазина: {total}."
        return tr(text, lang)
    out = ([tr(f"ИП: {account}", lang)] if show_ip else []) + [tr(f"Магазин: {rows[0]['shop']}", lang)]
    for r in rows:
        out.append("\n" + tr(MARKS[invoice_state(r)], lang))
        out.append(tr(f"Накладная №{r['number']}", lang) + (f" · {r['created']}" if r["created"] else ""))
        if invoice_state(r) in ("waiting", "accepting"):
            when = datetime.fromtimestamp(r["slot"], TZ).strftime("%d.%m.%Y %H:%M") if r["slot"] else ""
            out.append(f"📅 {when}" if when else "📅 " + tr("Дата ещё не выбрана", lang))
        out.append(tr(f"План: {r['total']} шт", lang) + " · " + tr(f"Факт: {r['accepted']} шт", lang))
    return "\n".join(out)


def build_bot(sklad: Sklad, token: str, public_url: str, owner_id: int | None, data_dir=None, uzum=None,
              version: str = "", tenants=None, cabinet=None):
    bot = Bot(token)
    dp = Dispatcher()
    router = Router()
    dp.include_router(router)

    if tenants:  # one bot for all clients: every message opens the database of the person who wrote it
        async def pick(handler, event, data):
            who = getattr(event, "from_user", None)
            mark = CURRENT.set(tenants.find_by_tg(who.id if who else None) or tenants.main)
            try:
                return await handler(event, data)
            finally:
                CURRENT.reset(mark)

        router.message.outer_middleware(pick)
        router.callback_query.outer_middleware(pick)

    def lang_of(message: Message) -> str:
        user = sklad.user_by_tg(message.from_user.id) if message.from_user else None
        return (user or {}).get("lang") or "ru"

    async def reply(message: Message, text: str, **kw):
        for part in chunks(tr(text, lang_of(message))):
            await message.answer(part, link_preview_options=NO_PREVIEW, **kw)

    def member(message: Message) -> dict | None:
        if not message.from_user:
            return None
        if owner_id and message.from_user.id == owner_id and (not tenants or CURRENT.get() is tenants.main):
            return sklad.ensure_owner(owner_id)
        return sklad.user_by_tg(message.from_user.id)

    def open_keyboard(lang: str = "ru") -> InlineKeyboardMarkup | None:
        if not public_url.startswith("https://"):  # Telegram opens Mini Apps only over https
            return None
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text=tr("📦 Открыть склад", lang), web_app=WebAppInfo(url=public_url))]])

    async def denied(message: Message):
        if message.chat.type == "private":
            await reply(message, f"Нет доступа. Попросите владельца прислать приглашение.\nВаш ID: {message.from_user.id}")

    @router.message(CommandStart(), F.chat.type == "private")
    async def start(message: Message, command: CommandObject, state: FSMContext):
        arg = command.args or ""
        await state.clear()
        if arg.startswith("short_") and arg[6:].isdigit() and member(message):  # the button under «Недосдача»
            row = sklad.db.one("SELECT number, shop, total, accepted FROM uzum_invoices WHERE id=? AND short_state=1", int(arg[6:]))
            if not row:
                await reply(message, "Это задание уже закрыто")
                return
            await state.set_state(Shortage.reason)
            await state.update_data(invoice=int(arg[6:]))
            await reply(message, f"Накладная №{row['number']} ({row['shop']}): Uzum принял {row['accepted']} из {row['total']} шт.\n"
                                 "Напишите одним сообщением, почему не хватает.\n/cancel — отмена")
            return
        if tenants and arg.startswith("own_"):  # the owner of a client binds his Telegram with the code he was given
            try:
                ctx = tenants.claim_owner(arg[4:], message.from_user.id)
            except SkladError as e:
                await reply(message, str(e))
                return
            CURRENT.set(ctx)
            user = sklad.user_by_tg(message.from_user.id)
            await reply(message, f"Здравствуйте, {user['name']}! Вы подключены к складу.\n\n{HELP}", reply_markup=keyboard(user))
            return
        if tenants and arg.startswith("inv_") and tenants.by_code(arg[4:]):
            CURRENT.set(tenants.by_code(arg[4:]))
        if arg.startswith("inv_"):
            try:
                user = sklad.accept_invite(arg[4:], message.from_user.id)
            except SkladError as e:
                await reply(message, str(e))
                return
            if (message.from_user.language_code or "").startswith("uz"):
                sklad.set_lang(user, "uz")
                user = sklad.user(user["id"])
            await reply(message, f"Здравствуйте, {user['name']}! Вы подключены к складу.\n\n{HELP}",
                        reply_markup=keyboard(user))
            return
        user = member(message)
        if not user:
            await denied(message)
            return
        head = tr("Склад", user.get("lang") or "ru") + (f" v{version}" if version else "")
        await reply(message, f"{head}. {user['name']}\n\n{HELP}",
                    reply_markup=keyboard(user) if message.chat.type == "private" else None)
        if not public_url:
            await reply(message, NO_ADDRESS)

    @router.message(Command("open", "help"))
    async def open_cmd(message: Message):
        if not member(message):
            await denied(message)
            return
        markup = keyboard(member(message)) if message.chat.type == "private" else None
        await reply(message, HELP, reply_markup=markup)

    @router.message(Command("site"))
    async def site(message: Message):
        user = member(message)
        if not user:
            await denied(message)
            return
        if message.chat.type != "private":
            await reply(message, "Напишите /site мне в личные сообщения: ссылка на вход только для вас.")
            return
        if not public_url:
            await reply(message, NO_ADDRESS)
            return
        local = ("" if public_url.startswith("https://")
                 else "\n\nСейчас программа работает на компьютере: ссылка откроется только на нём и пока она запущена.")
        await reply(message, f"Ваша постоянная ссылка на склад:\n{public_url}/k/{sklad.link_key(user['id'])}\n\n"
                    "Сохраните её в закладки или на экран телефона. Это ваш вход: никому не пересылайте. "
                    f"Если она попала к чужому, напишите /newlink.{local}")

    @router.message(Command("newlink"), F.chat.type == "private")
    async def newlink(message: Message):
        user = member(message)
        if not user:
            await denied(message)
            return
        sklad.reset_link(user["id"])
        await reply(message, "Старая ссылка отключена. Нажмите «🔗 Ссылка на сайт», чтобы получить новую.")

    @router.message(F.chat.type == "private", F.text.in_(set(PRESSED)))
    async def pressed(message: Message, state: FSMContext):
        user = member(message)
        if not user:
            await denied(message)
            return
        await state.clear()
        key = PRESSED[message.text]
        if key == "lang":
            sklad.set_lang(user, "ru" if user.get("lang") == "uz" else "uz")
            user = sklad.user(user["id"])
            await reply(message, "Выбран русский язык.\nУведомления тоже будут на этом языке.",
                        reply_markup=keyboard(user))
        elif key == "app":
            button = open_keyboard(user.get("lang") or "ru")
            await reply(message, "Нажмите кнопку, чтобы открыть склад." if button else NO_ADDRESS, reply_markup=button)
        elif key == "invoices":
            accounts = invoice_accounts(sklad)
            if not accounts:
                return await reply(message, "Сначала добавьте кабинет Uzum: Ещё → Кабинеты Uzum")
            if user["role"] != "owner":  # the staff choose a shop at once
                return await reply(message, "Выберите магазин", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text=s["shop"], callback_data=f"nk:{n}:{s['shop_id']}")]
                    for n, name in enumerate(accounts) for s in invoice_shops(sklad, name)]))
            await reply(message, "Выберите ИП", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=name, callback_data=f"nk:{n}")] for n, name in enumerate(accounts)]))
        elif key == "order":
            if not is_boss(user):
                return await denied(message)
            await reply(message, "Пришлите скриншот заказа с 1688 или из WeChat. Можно несколько по одному.\n"
                                 "Длинный скриншот лучше прислать файлом, так цифры читаются точнее. Адрес, телефон и паспорт обрежьте.\n"
                                 "Я прочитаю товар, количество и юани. В «Товары в пути» он попадёт только после вашей проверки."
                        + ("" if vision.enabled() else "\n\n⚠️ Чтение скриншотов не подключено: нужен ключ GEMINI_API_KEY в Railway. "
                           "Скриншот сохраню, товар выберете сами."))
        elif key == "find":
            await reply(message, "Напишите часть названия, артикул или штрихкод.")
        elif key == "uzum":
            await cabinets_cmd(message, state)
        else:
            await {"low": low, "returns": returns_cmd, "tasks": tasks, "transit": transit,
                   "summary": summary, "site": site}[key](message)

    # ---------------- Uzum cabinets (owner, private chat only) ----------------
    def owner_of(user_id: int) -> dict | None:
        user = sklad.user_by_tg(user_id)
        return user if user and user["role"] == "owner" else None

    async def show_cabinets(message: Message, user: dict):
        items = uzum.cabinets(user)
        lines = ["🟣 Кабинеты Uzum"]
        for c in items:
            lines.append(f"\n{c['name']} · магазинов: {len(c['shops'])}" + (" (из настроек сервера)" if c["fixed"] else ""))
            lines += [f"   🏬 {s}" for s in c["shops"]]
        if not items:
            lines.append("Пока ничего не подключено.")
        status = uzum.status()
        if status["error"]:
            lines.append("\n⚠️ " + status["error"])
        rows = [[InlineKeyboardButton(text="➕ Добавить кабинет", callback_data="uz:add")]]
        rows += [[InlineKeyboardButton(text=f"🗑 {c['name']}", callback_data=f"uz:del:{i}")]
                 for i, c in enumerate(items) if not c["fixed"]]
        await reply(message, "\n".join(lines)[:4000], reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

    @router.message(Command("uzum"), F.chat.type == "private")
    async def cabinets_cmd(message: Message, state: FSMContext):
        user = member(message)
        if not user or user["role"] != "owner" or not uzum:
            await denied(message)
            return
        await state.clear()
        await show_cabinets(message, user)

    @router.callback_query(F.data.startswith("nk:"))
    async def invoices_pressed(call: CallbackQuery):
        user = sklad.user_by_tg(call.from_user.id)
        if not user or not call.message:
            return await call.answer()
        lang = user.get("lang") or "ru"
        parts = call.data.split(":")
        accounts = invoice_accounts(sklad)
        if int(parts[1]) >= len(accounts):
            return await call.answer(tr("Список изменился, нажмите «Накладные» ещё раз", lang))
        account = accounts[int(parts[1])]
        if len(parts) == 2 and user["role"] != "owner":
            return await call.answer(tr("Список изменился, нажмите «Накладные» ещё раз", lang))
        if len(parts) == 2:
            await call.message.answer(tr(f"ИП: {account}", lang), reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=s["shop"], callback_data=f"nk:{parts[1]}:{s['shop_id']}")]
                for s in invoice_shops(sklad, account)]))
        else:
            texts = list(chunks(invoice_text(sklad, account, int(parts[2]), lang, user["role"] == "owner")))
            create = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                text=tr("➕ Создать поставку", lang), web_app=WebAppInfo(url=f"{public_url.rstrip('/')}/?invoice={int(parts[2])}"))]]
            ) if public_url.startswith("https://") else None
            for n, part in enumerate(texts):
                await call.message.answer(part, link_preview_options=NO_PREVIEW,
                                          reply_markup=create if n == len(texts) - 1 else None)
        await call.answer()

    # ---------------- a screenshot of an order from China: owner and manager
    @router.message(F.chat.type == "private", F.photo | F.document.mime_type.startswith("image/"))
    async def order_shot(message: Message):
        user = member(message)
        if not user:
            return await denied(message)
        if not is_boss(user):
            return await reply(message, "Скриншоты заказов присылает владелец или менеджер.")
        file = message.photo[-1] if message.photo else message.document
        if (file.file_size or 0) > 6 * 1024 * 1024:
            return await reply(message, "Скриншот больше 6 МБ. Обрежьте его или пришлите как фото.")
        await reply(message, "Читаю скриншот, это до минуты…")
        content = (await bot.download(file)).read()
        kinds = {b"\xff\xd8\xff": ("jpg", "image/jpeg"), b"\x89PNG": ("png", "image/png"), b"RIFF": ("webp", "image/webp")}
        ext, mime = next((v for magic, v in kinds.items() if content.startswith(magic)), ("", ""))
        if not ext or (ext == "webp" and content[8:12] != b"WEBP"):
            return await reply(message, "Нужен скриншот JPG, PNG или WEBP.")
        home = CURRENT.get().home if tenants else data_dir
        name = f"{secrets.token_hex(16)}.{ext}"
        (home / "photos").mkdir(parents=True, exist_ok=True)
        (home / "photos" / name).write_bytes(content)
        read, problem = {"items": []}, ""
        try:
            read = await vision.read_order(content, mime, *buy.catalog(sklad))
        except SkladError as e:
            problem = str(e)
        ids = buy.add_drafts(sklad, user, name, read, problem)
        items = read["items"]
        names = {r["id"]: r["name"] for r in sklad.db.q("SELECT id, name FROM products")}
        lines = ["📷 Заказ прочитан. Проверьте и подтвердите:" if items else f"⚠️ {problem}\nСкриншот сохранён. Выберите товар сами:"]
        if items:
            goods = sum(i["sum_cny"] or i["qty"] * i["price_cny"] for i in items)
            parts = f"{sum(i['qty'] for i in items)} шт, товары {goods:g} ¥"
            if read["delivery_cny"]:
                parts += f" + доставка {read['delivery_cny']:g} ¥"
            if read["discount_cny"]:
                parts += f" − скидка {read['discount_cny']:g} ¥"
            if read["problems"]:
                lines.append("⚠️ Не сошлось, проверьте: " + "; ".join(read["problems"][:5]))
            elif read["total_cny"]:
                lines.append(f"{parts}. На скриншоте {read['total_cny']:g} ¥, ✅ сошлось")
            else:
                lines.append(f"{parts}. Итога на скриншоте не видно, впишите сами")
        for i in items[:20]:
            known = names.get(i.get("product_id"))
            lines.append(f"• {known or '❓ ' + i['title'] + (' ' + i['variant'] if i['variant'] else '')}: {i['qty']} шт"
                         + (f", {i['price_cny']:g} ¥ за штуку" if i["price_cny"] else ""))
        if any(not i.get("product_id") for i in items):
            lines.append("❓ — не нашёл такого товара. На сайте выберите похожий или нажмите «🆕 Новый товар». Я запомню.")
        lang, markup = user.get("lang") or "ru", None
        if public_url.startswith("https://"):
            url = f"{public_url.rstrip('/')}/?order={ids[0]}"
            markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=tr("✅ Проверить", lang), web_app=WebAppInfo(url=url))]])
        else:
            lines.append("Откройте сайт: Товары в пути → Ждёт проверки")
        await reply(message, "\n".join(lines), reply_markup=markup)

    @router.message(Shortage.reason, F.chat.type == "private", F.text, ~F.text.startswith("/"))
    async def shortage_reason(message: Message, state: FSMContext):
        user = member(message)
        data = await state.get_data()
        if not user:
            return await denied(message)
        try:
            explain_shortage(sklad, user, data.get("invoice"), message.text)
        except SkladError as e:
            return await reply(message, str(e))
        await state.clear()
        await reply(message, "Спасибо, причина записана.")

    # ---------------- «Приедет вовремя?»: yes, or the new day of arrival
    @router.callback_query(F.data.startswith("bt:"))
    async def arrival_pressed(call: CallbackQuery):
        user = sklad.user_by_tg(call.from_user.id)
        lang = (user or {}).get("lang") or "ru"
        if not is_boss(user) or not call.message:
            return await call.answer(tr("Решает владелец или менеджер", lang), show_alert=True)
        _, what, doc_id = call.data.split(":")
        try:
            if what == "ok":
                done = f"✅ Приедет вовремя. Ответил: {user['name']}"
            else:
                d = sklad.doc(int(doc_id))
                await call.answer(tr("Меняю дату…", lang))
                rows = await trips.reschedule(sklad, cabinet if cabinet and cabinet.enabled else None, user, d["id"],
                                              trips.shift(max(d["eta"] or today(), today()), int(what)))
                done = "📅 " + "\n".join(rows) + f"\nРешил: {user['name']}"
        except SkladError as e:
            try:
                return await call.answer(tr(str(e), lang)[:190], show_alert=True)
            except TelegramAPIError:
                return await call.message.reply(tr(str(e), lang))
        await call.message.edit_text(f"{call.message.text}\n\n{tr(done, lang)}", link_preview_options=NO_PREVIEW)
        try:
            await call.answer()
        except TelegramAPIError:
            pass

    # ---------------- an invoice whose goods are late: «Ждём» or «Отменить», owner and manager only
    @router.callback_query(F.data.startswith("bn:"))
    async def burning_pressed(call: CallbackQuery):
        user = sklad.user_by_tg(call.from_user.id)
        lang = (user or {}).get("lang") or "ru"
        if not is_boss(user) or not call.message:
            return await call.answer(tr("Решает владелец или менеджер", lang), show_alert=True)
        _, what, inv_id = call.data.split(":")

        def keys(*row):
            return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=tr(t, lang), callback_data=f"bn:{k}:{inv_id}") for t, k in row]])
        try:
            if what == "c":  # cancelling cannot be taken back: asked once more
                row = sklad.db.one("SELECT slot FROM uzum_invoices WHERE id=?", int(inv_id)) or {}
                fine = (row.get("slot") or 0) - datetime.now().timestamp() < 48 * 3600
                await call.message.edit_reply_markup(reply_markup=keys(("⚠️ Да, со штрафом" if fine else "Да, отменить", "y"), ("Нет", "n")))
                return await call.answer(tr("До приёмки меньше 48 часов: Uzum возьмёт штраф. Отменить?" if fine
                                            else "Накладная отменится в Uzum, вернуть её нельзя. Отменить?", lang), show_alert=True)
            if what == "n":
                await call.message.edit_reply_markup(reply_markup=keys(("⏳ Успеем", "w"), ("✕ Отменить", "c"), ("📅 Перенести", "d")))
                return await call.answer()
            if what == "d":  # the goods come later: the new day of arrival, the invoices follow it
                r = sklad.db.one("SELECT d.id, d.eta FROM uzum_invoices i JOIN docs d ON d.id=i.batch_id WHERE i.id=?", int(inv_id))
                if not r:
                    return await call.answer(tr("Дату этой накладной поменяйте на сайте: Накладные → Изменить дату", lang), show_alert=True)
                start = max(r["eta"] or today(), today())
                await call.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="📅 " + ".".join(reversed(trips.shift(start, n).split("-")[1:])), callback_data=f"bt:{n}:{r['id']}")
                     for n in (1, 2, 3, 5)]]))
                return await call.answer(tr("Когда теперь приедет товар?", lang), show_alert=True)
            if what == "w":
                done = trips.burn_wait(sklad, user, inv_id)
            elif what == "y" and cabinet:
                await call.answer(tr("Отменяю…", lang))
                await cabinet.cancel(user, inv_id, True, True)
                done = f"✕ Отменена. Решил: {user['name']}"
            else:
                return await call.answer()
        except SkladError as e:
            try:
                return await call.answer(tr(str(e), lang)[:190], show_alert=True)
            except TelegramAPIError:  # the press was already answered: write it under the message
                return await call.message.reply(tr(str(e), lang))
        await call.message.edit_text(f"{call.message.text}\n\n{tr(done, lang)}", link_preview_options=NO_PREVIEW)
        try:
            await call.answer()
        except TelegramAPIError:
            pass

    @router.callback_query(F.data.startswith("uz:"))
    async def cabinet_button(callback: CallbackQuery, state: FSMContext):
        user = owner_of(callback.from_user.id)
        if not user or not uzum or not callback.message or callback.message.chat.type != "private":
            await callback.answer()
            return
        if callback.data == "uz:add":
            await state.set_state(AddCabinet.name)
            await callback.message.answer("Напишите название кабинета, например: ИП Алиев\n/cancel — отмена")
        elif callback.data.startswith("uz:del:"):
            items = uzum.cabinets(user)
            index = callback.data.rsplit(":", 1)[1]
            if index.isdigit() and int(index) < len(items):
                name = items[int(index)]["name"]
                try:
                    uzum.remove_account(user, name)
                    await callback.message.answer(f"🗑 Кабинет «{name}» убран. Товары склада остались.")
                except SkladError as e:
                    await callback.message.answer(str(e))
        await callback.answer()

    @router.message(Command("cancel"), F.chat.type == "private")
    async def cancel(message: Message, state: FSMContext):
        await state.clear()
        await reply(message, "Отменено.")

    @router.message(AddCabinet.name, F.chat.type == "private", F.text, ~F.text.startswith("/"))
    async def cabinet_name(message: Message, state: FSMContext):
        await state.update_data(name=message.text.strip()[:40])
        await state.set_state(AddCabinet.key)
        await reply(message, "Теперь пришлите API-ключ этого кабинета.\nГде взять: seller.uzum.uz → Настройки → "
                    "«Ключи API».\nСообщение с ключом я сразу уберу из чата.")

    async def erase(message: Message):
        try:
            await message.delete()
        except TelegramAPIError:
            await reply(message, "⚠️ Не смог убрать сообщение с ключом. Уберите его из чата вручную.")

    @router.message(AddCabinet.key, F.chat.type == "private", F.text, ~F.text.startswith("/"))
    async def cabinet_key(message: Message, state: FSMContext):
        key = message.text.strip()
        await erase(message)
        data = await state.get_data()
        await state.clear()
        user = owner_of(message.from_user.id)
        if not user or not uzum:
            return
        try:
            shops = await uzum.add_account(user, data.get("name", ""), key)
        except SkladError as e:
            await reply(message, f"⚠️ {e}\nПопробуйте ещё раз: /uzum")
            return
        names = "\n".join(f"🏬 {s}" for s in shops)
        await reply(message, f"✅ {data.get('name')}: магазинов {len(shops)}\n{names}\n\nЗагружаю остатки, это займёт несколько минут.")
        uzum.kick()

    @router.message(Command("sklad"))
    async def bind_group(message: Message):
        user = member(message)
        if not user or user["role"] != "owner":
            return
        if message.chat.type == "private":
            await reply(message, "Добавьте меня в группу склада и напишите там /sklad.")
            return
        sklad.db.set_setting("topics_chat", "")
        sklad.db.run("UPDATE uzum_invoices SET act_state=0 WHERE act_state=1")  # no flood of old acts
        sklad.db.set_setting("group_chat", message.chat.id)
        sklad.db.set_setting("group_thread", message.message_thread_id if message.is_topic_message else "")
        await reply(message, "Готово. Уведомления склада будут приходить сюда.")

    @router.message(Command("sklad_off"))
    async def unbind_group(message: Message):
        user = member(message)
        if user and user["role"] == "owner":
            sklad.db.set_setting("group_chat", "")
            sklad.db.set_setting("topics_chat", "")
            await reply(message, "Группа отключена. Уведомления будут приходить вам в личные сообщения.")

    @router.message(Command("group"))
    async def bind_topics(message: Message):
        if message.sender_chat and message.sender_chat.id == message.chat.id:
            await reply(message, "Вы пишете как анонимный администратор. Выключите «Анонимность» в своих правах "
                                 "и напишите /group ещё раз.")
            return
        user = member(message)
        if not user or user["role"] != "owner":
            return
        if message.chat.type == "private":
            await reply(message, "Добавьте меня в группу с темами, сделайте администратором и напишите там /group.")
            return
        if not message.chat.is_forum:
            await reply(message, "В этой группе не включены «Темы». Включите их в настройках группы "
                                 "и напишите /group ещё раз.")
            return
        lang = user.get("lang") or "ru"
        same = str(message.chat.id) in (sklad.db.setting("topics_of"), sklad.db.setting("topics_chat"))
        topics = json.loads(sklad.db.setting("topics") or "{}") if same else {}
        failed = False
        for kind, name in TOPICS:
            if kind in topics:
                continue
            try:
                made = await bot.create_forum_topic(message.chat.id, tr(name, lang))
            except TelegramAPIError as e:
                log.warning("topic not created: %s", e)
                failed = True
                break
            topics[kind] = made.message_thread_id
        if topics:  # kept even if not all were made, so that a second try does not repeat them
            sklad.db.set_setting("topics", json.dumps(topics))
            sklad.db.set_setting("topics_chat", message.chat.id)
            sklad.db.set_setting("topics_of", message.chat.id)
            sklad.db.set_setting("topics_title", message.chat.title or "")
            sklad.db.run("UPDATE uzum_invoices SET act_state=0 WHERE act_state=1")  # no flood of old acts
        if failed:
            await reply(message, "Не смог создать темы. Сделайте меня администратором с правом «Управление темами» "
                                 "и напишите /group ещё раз.")
            return
        await reply(message, "Готово. Уведомления склада будут приходить по темам этой группы.")

    @router.message(Command("group_off"))
    async def unbind_topics(message: Message):
        user = member(message)
        if user and user["role"] == "owner":
            sklad.db.set_setting("topics_chat", "")
            await reply(message, "Группа с темами отключена.")

    @router.message(Command("priemka"))
    async def bind_acceptance(message: Message):
        user = member(message)
        if not user or user["role"] != "owner":
            return
        if message.chat.type == "private":
            await reply(message, "Напишите /priemka в теме группы, куда присылать приёмку Uzum.")
            return
        sklad.db.set_setting("accept_chat", message.chat.id)
        sklad.db.set_setting("accept_thread", message.message_thread_id if message.is_topic_message else "")
        await reply(message, "Готово. Приёмка Uzum (план и факт) будет приходить сюда.")

    @router.message(Command("priemka_off"))
    async def unbind_acceptance(message: Message):
        user = member(message)
        if user and user["role"] == "owner":
            sklad.db.set_setting("accept_chat", "")
            await reply(message, "Тема приёмки отключена. Приёмка будет приходить вместе с остальными уведомлениями.")

    @router.message(Command("stock"))
    async def stock_cmd(message: Message, command: CommandObject):
        if not member(message):
            await denied(message)
            return
        if not command.args:
            await reply(message, "Напишите так: /stock чехол")
            return
        await reply(message, stock_lines(sklad.find(command.args), lang_of(message)))

    @router.message(Command("low"))
    async def low(message: Message):
        user = member(message)
        if not user:
            await denied(message)
            return
        rows = [r for r in sklad.stock(user) if r["low"]]
        lang = lang_of(message)
        await reply(message, tr("🔻 Заканчиваются:", lang) + "\n" + stock_lines(rows[:60], lang)
                    if rows else "Всё выше минимума 👍")

    @router.message(Command("transit"))
    async def transit(message: Message):
        user = member(message)
        if not user:
            await denied(message)
            return
        out = []
        for d in sklad.docs(user, open_only=True):
            if (d["type"] == "supply") or d["status"] == "sent":
                lang = lang_of(message)
                eta = ", " + tr(f"ждём {d['eta']}", lang) if d["eta"] else ""
                out.append(f"\n{tr(sklad.title(d), lang)} · {tr(STATUS_NAMES[d['status']], lang).lower()}{eta}")
                out += [f"• {l['name']} — {l['qty']} {'dona' if lang == 'uz' else 'шт'}" for l in d["lines"][:10]]
        await reply(message, "\n".join(out).strip() or "Сейчас в пути ничего нет.")

    @router.message(Command("returns"))
    async def returns_cmd(message: Message):
        user = member(message)
        if not user:
            await denied(message)
            return
        lang = lang_of(message)
        out = [f"• №{r['number']} ({r['shop']}): {sum(l['qty'] for l in r['lines'])} {'dona' if lang == 'uz' else 'шт'}"
               + (", " + tr(f"платное хранение с {r['paid_from']}", lang) if r["paid_from"] else "")
               for r in sklad.waiting_returns(user)[:40]]
        await reply(message, tr("↩️ Возвраты Uzum к приёмке:", lang) + "\n" + "\n".join(out)
                    if out else "Возвратов к приёмке нет.")

    @router.message(Command("tasks"))
    async def tasks(message: Message):
        user = member(message)
        if not user:
            await denied(message)
            return
        lang = lang_of(message)
        out = [f"• {tr(sklad.title(d), lang)} — {tr(STATUS_NAMES[d['status']], lang).lower()} "
               f"({len(d['lines'])} {'ta' if lang == 'uz' else 'поз.'})" for d in sklad.docs(user, open_only=True)]
        markup = open_keyboard(lang) if message.chat.type == "private" else None
        await reply(message, "\n".join(out) or "Открытых заданий нет.", reply_markup=markup)

    @router.message(Command("summary"))
    async def summary(message: Message):
        if member(message):
            await reply(message, sklad.summary_text())
        else:
            await denied(message)

    @router.message(Command("excel"), F.chat.type == "private")
    async def excel_cmd(message: Message):
        user = member(message)
        if not user:
            await denied(message)
            return
        await message.answer_document(BufferedInputFile(excel.export_stock(sklad, user), f"ostatki-{today()}.xlsx"))

    @router.message(Command("backup"), F.chat.type == "private")
    async def backup_cmd(message: Message):
        user = member(message)
        if not user or user["role"] != "owner":
            await denied(message)
            return
        copy = sklad.db.export(data_dir / "backups") if data_dir else None
        if not copy:
            await reply(message, "Папка данных не задана.")
            return
        content = copy.read_bytes()
        copy.unlink()  # the temporary copy made above
        await message.answer_document(BufferedInputFile(content, copy.name), caption="Копия базы склада (без ключей Uzum)")

    @router.message(F.chat.type == "private", F.text, ~F.text.startswith("/"))
    async def search(message: Message):
        if not member(message):
            await denied(message)
            return
        await reply(message, stock_lines(sklad.find(message.text), lang_of(message)),
                    reply_markup=keyboard(member(message)) if message.chat.type == "private" else None)

    return bot, dp


def destination(sklad: Sklad, kind: str) -> tuple:
    """(setting prefix, chat, topic) for a notification of this kind."""
    chat = sklad.db.setting("topics_chat")
    if chat:
        return "topics", chat, json.loads(sklad.db.setting("topics") or "{}").get(kind)
    where = "accept" if kind in ("accept", "invoice") and sklad.db.setting("accept_chat") else "group"
    return where, sklad.db.setting(f"{where}_chat"), sklad.db.setting(f"{where}_thread")


async def buttons(bot: Bot, rows, lang: str) -> InlineKeyboardMarkup | None:
    """rows from Sklad.notify: {text, data} is answered here, {text, start} opens the private chat with the bot."""
    if not rows:
        return None
    name = (await bot.me()).username if any("start" in b for row in rows for b in row) else ""
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=tr(b["text"], lang), **({"url": f"https://t.me/{name}?start={b['start']}"} if "start" in b else {"callback_data": b["data"]}))
        for b in row] for row in rows])


def tagged(sklad: Sklad, text: str) -> tuple[str, list[MessageEntity]]:
    """The staff is called by name under the message: every name is a mention, so each phone rings."""
    size = lambda s: len(s.encode("utf-16-le")) // 2  # Telegram counts in UTF-16
    entities, text = [], text + "\n\n👥 "
    for n, u in enumerate(sklad.db.q("SELECT tg_id, name FROM users WHERE active=1 AND tg_id IS NOT NULL ORDER BY id LIMIT 20")):
        text += ", " if n else ""
        entities.append(MessageEntity(type="text_mention", offset=size(text), length=size(u["name"]),
                                      user=User(id=u["tg_id"], is_bot=False, first_name=u["name"])))
        text += u["name"]
    return (text, entities) if entities else (text[:-4], [])


async def pin(bot: Bot, sklad: Sklad, chat: int, message_id: int) -> None:
    """The new summary is pinned instead of yesterday's. Without the right to pin the message is simply there."""
    old = sklad.db.setting("pinned")
    try:
        await bot.pin_chat_message(chat, message_id, disable_notification=True)
        sklad.db.set_setting("pinned", f"{chat}:{message_id}")
        sklad.db.set_setting("pin_error", "")
    except TelegramAPIError as e:
        log.warning("summary not pinned: %s", e)
        sklad.db.set_setting("pin_error", "Бот не может закреплять сообщения: дайте ему право «Закрепление сообщений» в группе")
        return
    if old.startswith(f"{chat}:"):
        try:
            await bot.unpin_chat_message(chat, message_id=int(old.split(":")[1]))
        except TelegramAPIError as e:
            log.warning("old summary not unpinned: %s", e)


async def send_outbox(bot: Bot, sklad: Sklad, owner_id: int | None) -> None:
    """Deliver queued notifications one by one; a message is marked sent only after Telegram accepted it."""
    for item in sklad.db.q("SELECT * FROM outbox WHERE sent=0 AND next_at<=? ORDER BY id LIMIT 10",
                           int(datetime.now().timestamp())):
        where, chat, thread = destination(sklad, item["kind"])
        target = int(chat) if chat else owner_id
        if not target:
            return
        try:
            reader = sklad.db.one("SELECT lang FROM users WHERE role='owner' ORDER BY id") or {}
            text = without_ip(item["text"]) if chat else item["text"]
            lang, opts = reader.get("lang") or "ru", json.loads(item["opts"] or "{}")
            parts = list(chunks(tr(text, lang), 3500 if opts.get("mention") else 4000))
            markup, entities = await buttons(bot, opts.get("buttons"), lang), None
            if chat and opts.get("mention"):
                parts[-1], entities = tagged(sklad, parts[-1])
            for n, part in enumerate(parts):
                last = n == len(parts) - 1
                sent = await bot.send_message(target, part, message_thread_id=int(thread) if chat and thread else None,
                                              link_preview_options=NO_PREVIEW, reply_markup=markup if last else None,
                                              entities=entities if last else None)
                if n == 0 and chat and opts.get("pin"):
                    await pin(bot, sklad, target, sent.message_id)
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
            return
        except TelegramMigrateToChat as e:
            sklad.db.set_setting(f"{where}_chat", e.migrate_to_chat_id)
            return
        except TelegramAPIError as e:
            if where == "topics" and "thread not found" in str(e).lower():  # somebody deleted the topic
                topics = json.loads(sklad.db.setting("topics") or "{}")
                topics.pop(item["kind"], None)
                sklad.db.set_setting("topics", json.dumps(topics))
                return
            log.warning("notification %s not sent: %s", item["id"], e)
            sklad.db.set_setting("tg_error", f"{datetime.now(TZ):%d.%m %H:%M} {str(e)[:200]}")
            if isinstance(e, TelegramNetworkError):  # no connection: everything waits, nothing is counted
                return
            tries = item["tries"] + 1
            sklad.db.run("UPDATE outbox SET tries=?, next_at=?, sent=? WHERE id=?", tries,
                         int(datetime.now().timestamp()) + 60 * tries, 2 if tries >= 50 else 0, item["id"])
            continue
        sklad.db.run("UPDATE outbox SET sent=1 WHERE id=?", item["id"])
        sklad.db.set_setting("tg_error", "")
        await asyncio.sleep(3)  # Telegram allows about 20 messages a minute in a group


async def send_acts(bot: Bot, sklad: Sklad, cabinet) -> None:
    """The act of a new invoice goes to the group by itself: Uzum's own file, one at a time."""
    _, chat, thread = destination(sklad, "invoice")
    owner = sklad.db.one("SELECT * FROM users WHERE role='owner' ORDER BY id")
    if not chat or not owner or not cabinet or not cabinet.enabled:
        return
    row = sklad.db.one("SELECT * FROM uzum_invoices WHERE act_state=1 AND canceled=0 AND id>0 AND act_at<=? "
                       "ORDER BY act_at, id LIMIT 1", int(datetime.now().timestamp()))
    if not row:
        return
    number = row["number"] or row["id"]
    try:
        pdf = await cabinet.act(owner, row["id"])
        caption = (f"🧾 Накладная №{number}\nМагазин: {row['shop']}\n"
                   f"В накладной: {row['total']} шт")
        if row["slot"]:
            caption += "\nДата поставки: " + datetime.fromtimestamp(row["slot"], TZ).strftime("%d.%m.%Y %H:%M")
        await bot.send_document(int(chat), BufferedInputFile(pdf, f"akt-{number}.pdf"),
                                caption=tr(caption, owner.get("lang") or "ru"),
                                message_thread_id=int(thread) if thread else None)
    except Exception as e:  # whatever it was, this act waits and the next one gets its turn
        tries = row["act_tries"] + 1
        log.warning("act of invoice %s not sent (try %s): %s", number, tries, e)
        sklad.db.run("UPDATE uzum_invoices SET act_state=?, act_tries=?, act_at=? WHERE id=?",
                     3 if tries >= ACT_TRIES else 1, tries, int(datetime.now().timestamp()) + 600 * tries, row["id"])
        if tries >= ACT_TRIES:
            sklad.notify(f"⚠️ Акт накладной №{number} не получен. Скачайте его в разделе «Накладные».\n{e}", "invoice")
    else:
        sklad.db.run("UPDATE uzum_invoices SET act_state=2 WHERE id=?", row["id"])


async def background(bot: Bot | None, sklad: Sklad, owner_id: int | None, data_dir, summary_hour: int,
                     send_backup: bool = True, cabinet=None) -> None:
    while True:
        now = datetime.now(TZ)
        day = now.strftime("%Y-%m-%d")
        oid = owner_id() if callable(owner_id) else owner_id  # a client's owner may bind his Telegram later

        async def daily():
            if sklad.db.setting("backup_day") != day:
                sklad.db.backup(data_dir / "backups")
                sklad.db.run("DELETE FROM outbox WHERE sent<>0 AND at<?", int(now.timestamp()) - 30 * 86400)
                sklad.db.set_setting("backup_day", day)

        async def summary():
            if bot and now.hour >= summary_hour and sklad.db.setting("summary_day") != day:
                sklad.notify(sklad.summary_text())
                sklad.db.set_setting("summary_day", day)

        async def to_uzum():
            """Approved invoices whose date has opened, late goods, the morning list of trips."""
            if cabinet and cabinet.enabled:
                await trips.work(sklad, cabinet, 3)
            if now.minute % 10 == 0:
                trips.burning(sklad)
                refill.tick(sklad)
            if now.hour >= summary_hour:
                trips.summary(sklad)
                refill.morning(sklad)
                refill.ask_arrival(sklad)

        async def messages():
            if bot:
                await send_outbox(bot, sklad, oid)
                await send_acts(bot, sklad, cabinet)

        async def weekly():
            if bot:
                sent = int(sklad.db.setting("backup_sent", "0"))
                if send_backup and oid and now.timestamp() - sent > 7 * 86400 and now.hour >= summary_hour:
                    copy = sklad.db.export(data_dir / "backups")
                    content = copy.read_bytes()
                    copy.unlink()  # the temporary copy made above
                    sklad.db.set_setting("backup_sent", int(now.timestamp()))  # once a week even if it fails
                    await bot.send_document(oid, BufferedInputFile(content, copy.name),
                                            caption="Еженедельная копия базы склада. Храните её у себя.")

        for job in (daily, summary, to_uzum, messages, weekly):
            try:
                await job()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("background job %s failed", job.__name__)
        await asyncio.sleep(5)
