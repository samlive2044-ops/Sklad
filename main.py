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

VERSION = "2.0"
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
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "")
    port = number("PORT", "8090")
    host = os.getenv("HOST") or ("0.0.0.0" if domain else "127.0.0.1")
    public_url = (os.getenv("PUBLIC_URL") or (f"https://{domain}" if domain else f"http://127.0.0.1:{port}")).rstrip("/")
    data_dir = Path(os.getenv("DATA_DIR") or ("/data" if domain else ROOT / "data"))

    sklad = Sklad(DB(data_dir / "sklad.db"))
    owner = sklad.ensure_owner(owner_id)
    log.info("VERSION %s, database %s", VERSION, data_dir / "sklad.db")

    from app.bot import background, build_bot
    from app.uzum import UzumSync, parse_accounts
    from app.web import build_app

    bot = dp = None
    bot_name = ""
    if token:
        bot, dp = build_bot(sklad, token, public_url, owner_id, data_dir)
        bot_name = (await bot.get_me()).username
    else:
        log.warning("BOT_TOKEN не задан: работает только сайт, без уведомлений в Telegram")

    uzum = UzumSync(sklad, parse_accounts(os.getenv("UZUM_ACCOUNTS", "")))
    runner = web.AppRunner(build_app(sklad, token, public_url, bot_name, uzum, data_dir), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    log.info("Сайт: %s", public_url)
    if "--open" in sys.argv:
        link = f"{public_url}/login?t={sklad.make_token(owner['id'], 'login', 600)}"
        print(f"\nВход владельца (одноразовая ссылка, 10 минут):\n{link}\n", flush=True)
        webbrowser.open(link)

    job = asyncio.create_task(background(bot, sklad, owner_id, data_dir, number("SUMMARY_HOUR", "9"),
                                     os.getenv("BACKUP_TO_TELEGRAM", "1") != "0"))
    market = asyncio.create_task(uzum.forever(number("UZUM_SYNC_MINUTES", "30")))
    try:
        if dp:
            await bot.delete_webhook()
            await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
        else:
            await asyncio.Event().wait()
    finally:
        job.cancel()
        market.cancel()
        await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
