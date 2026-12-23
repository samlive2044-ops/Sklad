"""Sklad: warehouse website, Telegram Mini App and notification bot in one process.

python main.py           start
python main.py --open    start and open the website on this computer as the owner
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import webbrowser
from pathlib import Path

from aiohttp import web

from app.core import Sklad
from app.db import DB

from app.core import VERSION
ROOT = Path(__file__).resolve().parent
log = logging.getLogger("sklad")


def load_env():
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip())


def addresses(env, port: int) -> tuple[bool, str, str]:
    """(running on Railway, host to listen on, address of the site as people open it; empty if there is none yet)."""
    hosted = any(env.get(k) for k in ("RAILWAY_PROJECT_ID", "RAILWAY_SERVICE_ID", "RAILWAY_ENVIRONMENT",
                                      "RAILWAY_ENVIRONMENT_NAME", "RAILWAY_PUBLIC_DOMAIN"))
    url = (env.get("PUBLIC_URL") or env.get("RAILWAY_PUBLIC_DOMAIN") or "").strip().rstrip("/")
    if url and "://" not in url:
        url = "https://" + url
    if not url and not hosted:
        url = f"http://127.0.0.1:{port}"  # only for trying the program on one computer
    return hosted, env.get("HOST") or ("0.0.0.0" if hosted else "127.0.0.1"), url


def number(name: str, default: str = "") -> int | None:
    value = os.getenv(name, default).strip()
    if not value:
        return None
    if not value.lstrip("-").isdigit():
        sys.exit(f"Ошибка настройки: {name} должно быть числом, а там «{value}»")
    return int(value)


async def run():
    load_env()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    token = os.getenv("BOT_TOKEN", "").strip()
    if token and (":" not in token or " " in token):
        sys.exit("Ошибка настройки: BOT_TOKEN не похож на токен от @BotFather")
    owner_id = number("OWNER_ID")
    if token and not owner_id:
        sys.exit("Ошибка настройки: укажите OWNER_ID (ваш Telegram ID, узнать у @userinfobot)")
    port = number("PORT", "8090")
    hosted, host, public_url = addresses(os.environ, port)
    data_dir = Path(os.getenv("DATA_DIR") or ("/data" if hosted else ROOT / "data"))

    sklad = Sklad(DB(data_dir / "sklad.db"))
    owner = sklad.ensure_owner(owner_id)
    log.info("VERSION %s, database %s", VERSION, data_dir / "sklad.db")

    from app.bot import background, build_bot, clear_commands, set_menu_button
    from app.uzum import UzumSync, parse_accounts
    from app.web import build_app
    from app.cabinet import SellerCabinet, parse_cabinets
    from app.money import Money
    from app.tenants import MAIN, Ctx, Live, Tenants

    if not public_url:
        log.warning("У сайта нет адреса: Railway -> Settings -> Networking -> Generate Domain, затем Deploy")
    uzum = UzumSync(sklad, parse_accounts(os.getenv("UZUM_ACCOUNTS", "")))
    cabinet = SellerCabinet(sklad, parse_cabinets(os.getenv("UZUM_CABINETS", "")))
    log.info("Кабинеты Uzum для создания поставок: %d", len(cabinet.accounts))
    # every client has his own database; the main one is the one that existed before clients appeared
    tenants = Tenants(Ctx(MAIN, "Основной склад", data_dir, sklad, Money(sklad), uzum, cabinet), data_dir)
    bot = dp = None
    bot_name = ""
    if token:
        bot, dp = build_bot(Live("sklad"), token, public_url, owner_id, data_dir, Live("uzum"), VERSION, tenants, Live("cabinet"))
        bot_name = (await bot.get_me()).username
    else:
        log.warning("BOT_TOKEN не задан: работает только сайт, без уведомлений в Telegram")

    runner = web.AppRunner(build_app(tenants, token, public_url, bot_name, None, data_dir, None), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    log.info("Сайт: %s", public_url)
    if "--open" in sys.argv:
        link = f"{public_url}/login?t={sklad.make_token(owner['id'], 'login', 600)}"
        print(f"\nВход владельца (одноразовая ссылка, 10 минут):\n{link}\n", flush=True)
        webbrowser.open(link)

    hour, minutes, backup = number("SUMMARY_HOUR", "9"), number("UZUM_SYNC_MINUTES", "30"), os.getenv("BACKUP_TO_TELEGRAM", "1") != "0"

    def start(ctx):
        """Background work of one client: notifications, backups, and the sync with his Uzum cabinets."""
        who = owner_id if ctx.slug == MAIN else ctx.owner_tg
        ctx.tasks += [asyncio.create_task(background(bot, ctx.sklad, who, ctx.home, hour, backup, ctx.cabinet)),
                      asyncio.create_task(ctx.uzum.forever(minutes))]

    tenants.on_new = start
    for ctx in tenants.active():
        start(ctx)
    log.info("Клиентов в сервисе: %d", len(tenants.active()))
    try:
        if dp:
            await set_menu_button(bot, public_url)
            await clear_commands(bot)
            await bot.delete_webhook()
            await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
        else:
            await asyncio.Event().wait()
    finally:
        for ctx in tenants.active():
            for task in ctx.tasks:
                task.cancel()
        await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
