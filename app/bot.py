"""Telegram bot: access, quick stock questions and notifications to the warehouse group."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramMigrateToChat, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           LinkPreviewOptions, MenuButtonWebApp, Message, WebAppInfo)

from . import excel
from .core import STATUS_NAMES, TZ, Sklad, SkladError, today

log = logging.getLogger("bot")
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
HELP = ("Команды:\n/open — открыть склад\n/site — моя постоянная ссылка на сайт\n/uzum — кабинеты Uzum (владелец)\n/stock чехол — остаток товара\n"
        "/low — что заканчивается\n/returns — возвраты Uzum к приёмке\n/transit — что в пути\n/tasks — открытые задания\n/summary — сводка")


NO_ADDRESS = ("У сайта пока нет адреса, поэтому не открываются ни ссылка, ни кнопка «Открыть склад».\n\n"
              "Railway → ваш сервис → Settings → Networking → Generate Domain (порт 8080), затем Deploy. "
              "Потом напишите мне /start ещё раз.")


class AddCabinet(StatesGroup):
    name = State()
    key = State()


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


def stock_lines(rows: list[dict]) -> str:
    if not rows:
        return "Ничего не нашёл. Напишите часть названия, артикул или штрихкод."
    out = []
    for r in rows:
        market = f"Uzum FBO {r['fbo']}, FBS/DBS {r['fbs']}" if r.get("on_uzum") else ""
        extra = [market, f"в пути {r['inbound']}" if r["inbound"] else "", f"резерв {r['reserve']}" if r["reserve"] else "",
                 f"брак {r['defect']}" if r["defect"] else "", f"ячейка {r['cell']}" if r["cell"] else ""]
        out.append(f"• {r['name']}: {r['good']} шт" + "".join(f", {e}" for e in extra if e))
    return "\n".join(out)


def build_bot(sklad: Sklad, token: str, public_url: str, owner_id: int | None, data_dir=None, uzum=None,
              version: str = ""):
    bot = Bot(token)
    dp = Dispatcher()
    router = Router()
    dp.include_router(router)

    async def reply(message: Message, text: str, **kw):
        for part in chunks(text):
            await message.answer(part, link_preview_options=NO_PREVIEW, **kw)

    def member(message: Message) -> dict | None:
        if not message.from_user:
            return None
        if owner_id and message.from_user.id == owner_id:
            return sklad.ensure_owner(owner_id)
        return sklad.user_by_tg(message.from_user.id)

    def open_keyboard() -> InlineKeyboardMarkup | None:
        if not public_url.startswith("https://"):  # Telegram opens Mini Apps only over https
            return None
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="📦 Открыть склад", web_app=WebAppInfo(url=public_url))]])

    async def denied(message: Message):
        if message.chat.type == "private":
            await reply(message, f"Нет доступа. Попросите владельца прислать приглашение.\nВаш ID: {message.from_user.id}")

    @router.message(CommandStart(), F.chat.type == "private")
    async def start(message: Message, command: CommandObject):
        arg = command.args or ""
        if arg.startswith("inv_"):
            try:
                user = sklad.accept_invite(arg[4:], message.from_user.id)
            except SkladError as e:
                await reply(message, str(e))
                return
            await reply(message, f"Здравствуйте, {user['name']}! Вы подключены к складу.\n\n{HELP}",
                        reply_markup=open_keyboard())
            return
        user = member(message)
        if not user:
            await denied(message)
            return
        await reply(message, f"Склад{' v' + version if version else ''}. {user['name']}\n\n{HELP}\n\n"
                    "Можно просто написать название товара.", reply_markup=open_keyboard())
        if not public_url:
            await reply(message, NO_ADDRESS)

    @router.message(Command("open", "help"))
    async def open_cmd(message: Message):
        if not member(message):
            await denied(message)
            return
        keyboard = open_keyboard() if message.chat.type == "private" else None
        await reply(message, HELP, reply_markup=keyboard)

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
        await reply(message, "Старая ссылка отключена. Напишите /site, чтобы получить новую.")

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
        sklad.db.set_setting("group_chat", message.chat.id)
        sklad.db.set_setting("group_thread", message.message_thread_id if message.is_topic_message else "")
        await reply(message, "Готово. Уведомления склада будут приходить сюда.")

    @router.message(Command("sklad_off"))
    async def unbind_group(message: Message):
        user = member(message)
        if user and user["role"] == "owner":
            sklad.db.set_setting("group_chat", "")
            await reply(message, "Группа отключена. Уведомления будут приходить вам в личные сообщения.")

    @router.message(Command("stock"))
    async def stock_cmd(message: Message, command: CommandObject):
        if not member(message):
            await denied(message)
            return
        if not command.args:
            await reply(message, "Напишите так: /stock чехол")
            return
        await reply(message, stock_lines(sklad.find(command.args)))

    @router.message(Command("low"))
    async def low(message: Message):
        user = member(message)
        if not user:
            await denied(message)
            return
        rows = [r for r in sklad.stock(user) if r["low"]]
        await reply(message, "🔻 Заканчиваются:\n" + stock_lines(rows[:60]) if rows else "Всё выше минимума 👍")

    @router.message(Command("transit"))
    async def transit(message: Message):
        user = member(message)
        if not user:
            await denied(message)
            return
        out = []
        for d in sklad.docs(user, open_only=True):
            if (d["type"] == "supply") or d["status"] == "sent":
                eta = f", ждём {d['eta']}" if d["eta"] else ""
                out.append(f"\n{sklad.title(d)} · {STATUS_NAMES[d['status']].lower()}{eta}")
                out += [f"• {l['name']} — {l['qty']} шт" for l in d["lines"][:10]]
        await reply(message, "\n".join(out).strip() or "Сейчас в пути ничего нет.")

    @router.message(Command("returns"))
    async def returns_cmd(message: Message):
        user = member(message)
        if not user:
            await denied(message)
            return
        out = [f"• №{r['number']} ({r['shop']}): {sum(l['qty'] for l in r['lines'])} шт"
               + (f", платное хранение с {r['paid_from']}" if r["paid_from"] else "")
               for r in sklad.waiting_returns(user)[:40]]
        await reply(message, "↩️ Возвраты Uzum к приёмке:\n" + "\n".join(out) if out else "Возвратов к приёмке нет.")

    @router.message(Command("tasks"))
    async def tasks(message: Message):
        user = member(message)
        if not user:
            await denied(message)
            return
        out = [f"• {sklad.title(d)} — {STATUS_NAMES[d['status']].lower()} ({len(d['lines'])} поз.)"
               for d in sklad.docs(user, open_only=True)]
        keyboard = open_keyboard() if message.chat.type == "private" else None
        await reply(message, "\n".join(out) or "Открытых заданий нет.", reply_markup=keyboard)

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
        await reply(message, stock_lines(sklad.find(message.text)))

    return bot, dp


async def send_outbox(bot: Bot, sklad: Sklad, owner_id: int | None) -> None:
    """Deliver queued notifications one by one; a message is marked sent only after Telegram accepted it."""
    for item in sklad.db.q("SELECT * FROM outbox WHERE sent=0 ORDER BY id LIMIT 10"):
        chat = sklad.db.setting("group_chat")
        thread = sklad.db.setting("group_thread")
        target = int(chat) if chat else owner_id
        if not target:
            return
        try:
            for part in chunks(item["text"]):
                await bot.send_message(target, part, message_thread_id=int(thread) if chat and thread else None,
                                       link_preview_options=NO_PREVIEW)
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
            return
        except TelegramMigrateToChat as e:
            sklad.db.set_setting("group_chat", e.migrate_to_chat_id)
            return
        except TelegramAPIError as e:
            log.warning("notification %s not sent: %s", item["id"], e)
            if sklad.db.one("SELECT at FROM outbox WHERE id=?", item["id"])["at"] < datetime.now().timestamp() - 86400:
                sklad.db.run("UPDATE outbox SET sent=2 WHERE id=?", item["id"])  # give up after a day
            return
        sklad.db.run("UPDATE outbox SET sent=1 WHERE id=?", item["id"])
        await asyncio.sleep(3)  # Telegram allows about 20 messages a minute in a group


async def background(bot: Bot | None, sklad: Sklad, owner_id: int | None, data_dir, summary_hour: int,
                     send_backup: bool = True) -> None:
    while True:
        try:
            now = datetime.now(TZ)
            day = now.strftime("%Y-%m-%d")
            if sklad.db.setting("backup_day") != day:
                sklad.db.backup(data_dir / "backups")
                sklad.db.run("DELETE FROM outbox WHERE sent<>0 AND at<?", int(now.timestamp()) - 30 * 86400)
                sklad.db.set_setting("backup_day", day)
            if bot:
                if now.hour >= summary_hour and sklad.db.setting("summary_day") != day:
                    sklad.notify(sklad.summary_text())
                    sklad.db.set_setting("summary_day", day)
                await send_outbox(bot, sklad, owner_id)
                sent = int(sklad.db.setting("backup_sent", "0"))
                if send_backup and owner_id and now.timestamp() - sent > 7 * 86400 and now.hour >= summary_hour:
                    copy = sklad.db.export(data_dir / "backups")
                    content = copy.read_bytes()
                    copy.unlink()  # the temporary copy made above
                    sklad.db.set_setting("backup_sent", int(now.timestamp()))  # once a week even if it fails
                    await bot.send_document(owner_id, BufferedInputFile(content, copy.name),
                                            caption="Еженедельная копия базы склада. Храните её у себя.")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("background job failed")
        await asyncio.sleep(5)
