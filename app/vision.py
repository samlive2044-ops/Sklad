"""Reads a screenshot of a 1688 order with Gemini: which goods, how many, for how many yuan.
Works only when GEMINI_API_KEY is set (the owner puts it in Railway); without it the order is typed by hand."""
from __future__ import annotations

import base64
import json
import os

import aiohttp

from .core import SkladError

URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
# Google closes old models: the next one is tried when a model is gone (404)
MODELS = ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite")
PROMPT = (
    "This is a screenshot of an order on 1688.com or another Chinese wholesale site. "
    "List every ordered position. Answer only JSON: "
    '{"items": [{"title": "product name as written", "variant": "colour / size / model, empty if none", '
    '"qty": whole number of pieces, "price_cny": price of ONE piece in yuan really paid (not the crossed-out old price), '
    '"sum_cny": the sum of this line as written, 0 if it is not shown}], '
    '"supplier": "shop or factory name, empty if not shown", "goods_name": "text after 品名 if it is visible, else empty", '
    '"delivery_cny": delivery inside China (运费), 0 if free or not shown, "discount_cny": all discounts together, 0 if none, '
    '"total_cny": the sum really paid (实付款), 0 if not shown}. '
    "Do not invent positions or numbers that are not on the screenshot. Never return the address, phones or names of people."
)
CATALOG_PROMPT = (
    "\nThe screenshot may also be a chat (WeChat) with an order. For every position add \"product_id\": the number of the same "
    "product from the list of OUR goods below (compare the kind of the product, the colour, the size and the picture; our names are "
    "Russian), or 0 if none of them clearly fits. Never guess. When product_id is 0 add \"similar\": up to 5 numbers of OUR goods "
    "of the same kind, the closest first, or an empty list.\nOUR goods, one per line: product_id|name|colour and size|shop\n"
)
AGAIN = "\nYour previous reading does not add up: {problem}. Read the numbers again carefully, digit by digit."


def enabled() -> bool:
    return bool(os.environ.get("GEMINI_API_KEY", "").strip())


def _text(answer: dict) -> str:
    """The answer without the model's own thoughts, which may come as separate parts."""
    return "".join(p.get("text", "") for p in answer["candidates"][0]["content"]["parts"] if not p.get("thought"))


def _number(value) -> float:
    try:
        return max(round(float(str(value or 0).replace(",", "").replace("¥", "").strip() or 0), 2), 0)
    except (TypeError, ValueError):
        return 0.0


def _line(value, most: int) -> str:
    return " ".join(str(value or "").split())[:most]


def parse_answer(answer: dict, ids: set | None = None) -> dict:
    """ids: our products the model was allowed to choose from; any other number is dropped."""
    try:
        text = _text(answer)
        data = json.loads(text.strip().removeprefix("```json").removesuffix("```"))
        if not isinstance(data, dict):
            raise TypeError
    except (KeyError, IndexError, ValueError, TypeError, AttributeError):
        raise SkladError("ИИ не смог прочитать скриншот. Впишите товары вручную.") from None
    out = []
    items = data.get("items")
    for item in (items if isinstance(items, list) else [])[:60]:
        if not isinstance(item, dict):
            continue
        qty, title = int(_number(item.get("qty"))), _line(item.get("title"), 160)
        if title and qty:
            out.append({"title": title, "variant": _line(item.get("variant"), 80), "qty": qty,
                        "price_cny": _number(item.get("price_cny")), "sum_cny": _number(item.get("sum_cny"))})
            if ids is not None:
                found = str(item.get("product_id") or "")
                out[-1]["product_id"] = int(found) if found.isdigit() and int(found) in ids else None
                near = item.get("similar")
                near = [int(x) for x in (near if isinstance(near, list) else [])[:5] if str(x).isdigit() and int(x) in ids]
                if near and not out[-1]["product_id"]:
                    out[-1]["similar"] = list(dict.fromkeys(near))
    if not out:
        raise SkladError("На скриншоте не нашлось товаров с количеством. Впишите вручную.")
    return {"items": out, "supplier": _line(data.get("supplier"), 100), "goods_name": _line(data.get("goods_name"), 100),
            "delivery_cny": _number(data.get("delivery_cny")), "discount_cny": _number(data.get("discount_cny")),
            "total_cny": _number(data.get("total_cny"))}


def near(a: float, b: float) -> bool:
    """Equal up to rounding: 1 yuan or half a percent, whichever is bigger."""
    return abs(a - b) <= max(1, 0.005 * max(a, b)) + 1e-9


def check(read: dict) -> list[str]:
    """Plain arithmetic, without the AI: what does not add up in the reading."""
    out, goods = [], 0.0
    for i in read["items"]:
        count = i["qty"] * i["price_cny"]
        goods += i["sum_cny"] or count
        if i["sum_cny"] and count and not near(count, i["sum_cny"]):
            out.append(f"строка «{_line(i['title'] + ' ' + i['variant'], 60)}»: {i['qty']} × {i['price_cny']:g} = {count:g} ¥, "
                       f"а на скриншоте {i['sum_cny']:g} ¥")
    total, counted = read["total_cny"], goods + read["delivery_cny"] - read["discount_cny"]
    if total and not near(counted, total):
        out.append(f"итог: товары {goods:g} ¥" + (f" + доставка {read['delivery_cny']:g} ¥" if read["delivery_cny"] else "")
                   + (f" − скидка {read['discount_cny']:g} ¥" if read["discount_cny"] else "")
                   + f" = {counted:g} ¥, а на скриншоте {total:g} ¥")
    return out


async def read_order(image: bytes, mime: str, catalog: str = "", ids: set | None = None) -> dict:
    """The reading with «problems»: empty when the numbers add up. If they do not, the picture is read once more."""
    if not enabled():
        raise SkladError("Чтение скриншотов не подключено: нужен ключ GEMINI_API_KEY в Railway")

    async def once(extra: str = "") -> dict:
        body = {"contents": [{"parts": [{"text": PROMPT + (CATALOG_PROMPT + catalog if catalog else "") + extra},
                                        {"inline_data": {"mime_type": mime, "data": base64.b64encode(image).decode()}}]}],
                "generationConfig": {"response_mime_type": "application/json"}}
        read = parse_answer(await _generate(body), ids)
        return {**read, "problems": check(read)}
    first = await once()
    if not first["problems"]:
        return first
    try:
        second = await once(AGAIN.format(problem="; ".join(first["problems"])[:600]))
    except SkladError:
        return first
    return second if len(second["problems"]) <= len(first["problems"]) else first


# ---------------------------------------------------------------- the helper for the staff: a question about the program
GUIDE = """Программа «Склад»: сайт и Telegram-бот для склада товаров, которые продаются на Uzum Market.
Роли: кладовщик (работает с товаром), старший (принимает, подтверждает, видит отчёты по складу), менеджер (остатки, накладные, возвраты, отчёты), владелец (всё, деньги, себестоимость).
Разделы:
- Остатки: поиск по названию, SKU, штрихкоду; плитки «На моих складах», «На Uzum»; карточка товара со всеми SKU. Кнопки «➕ Приход», «📤 Отгрузка», «Другие операции» (перемещение, списание брака, пересчёт). Фильтр по ИП и магазину.
- Товары в пути: заказы из Китая. Владелец или менеджер нажимает в боте «📷 Заказ из Китая» и шлёт скриншот; программа читает строки и сверяет суммы. Заказ появляется в «Ждёт проверки», его подтверждают или удаляют. Можно добавить руками: «➕ Добавить заказ». У каждого цвета своя «¥ за 1 шт» вместе с доставкой; ✅ значит, что сумма сошлась с «Итого заплатили», красный ✕ значит, что не сошлась: исправьте цену или нажмите «Разложить разницу». «🧠 Память товаров» помнит, какое название у поставщика какой это ваш товар. Нажмите на строку, чтобы открыть партию. «Товар приехал»: впишите, сколько пришло по каждому цвету, товар сам попадёт в «Мой склад». Ошиблись после приёмки: «Изменить по факту». Юани, курсы и карго видят только владелец и менеджер.
- Новый товар без карточки: в заказе «🆕 Новый товар». Менеджер получает задание «Создать карточку товара». Карточку создают в кабинете Uzum, потом здесь нажимают «✅ Карточка готова» и выбирают SKU каждого цвета.
- Автоматическая накладная: галочка «Взять автоматическую накладную» в партии. Программа сама создаёт накладные в Uzum на дату прихода плюс 2 дня. Без галочки ничего не создаёт. Партия опаздывает: накладная становится красной, кнопки «📅 Перенести дату», «✕ Отменить», «⏳ Успеем».
- Накладные: поставки в Uzum. Вкладки: «🤖 Автоматические» (программа советует, что закончилось или скоро закончится на Uzum, менеджер каждый день проверяет, отмечает товары и нажимает «Взять накладную»), «✍️ Ручные» («➕ Создать поставку в Uzum»), «По дате», «По ИП и магазинам», «Недосдача», «Принятые». Одна накладная = одна коробка = одна карточка товара. Со склада товар списывается сам, когда Uzum начинает его принимать, нажимать ничего не нужно. Если Uzum принял меньше, появляется «Недосдача»: сотрудник пишет причину, старший, менеджер или владелец закрывает: «Нашли у себя» (товар вернётся на склад) или «Потерялось у Uzum».
- Потеряшки: товар, который должен быть у Uzum, но его нет (сверка по накладным), и платное хранение.
- Коробки: товар в коробках с номерами, расформировать коробку.
- Возвраты: вкладки Новые → В обработке → Сортировка → Принятые → Утилизированы Uzum → Утилизированы у нас. Выбрать дату выдачи, «Принять на склад», посчитать годные и брак. Брак: «🗑 Утилизировать брак» или «Оставить в браке». «📷 Фото акта» — владелец одобряет акт. Бот предупреждает, когда возврат скоро уйдёт в платное хранение.
- Этикетки: печать штрихкодов для Uzum, размеры 43×25, 58×40 и листы A4.
- История: все операции; ошибку отменяет владелец.
- Себестоимость (владелец): карточками, цена в Китае ¥, карго $, комиссия из карточки Uzum, прибыль; вкладка «Юнит-экономика» — расчёт прибыли, маржи, ROI, точки безубыточности.
- Задания: что нужно сделать (отгрузить, принять, подтвердить); у каждого задания есть подсказка «Что делать». Отгрузка на Uzum ждёт, пока Uzum примет накладную, нажимать ничего не нужно. «Не списано»: Uzum уже принимает товар, а по программе его меньше; внесите приход или пересчитайте.
- Отчёты: «Продажи Uzum» (30, 60 дней, всё время, выручка), «Что заказать», «Мой склад: приход и расход».
- Ещё (владелец): сотрудники и роли, кабинеты Uzum, склады, курс, уведомления в группу Telegram.
Язык: кнопка 🌐 RU/UZ. Тёмная тема и узкое меню в «Ещё»."""

HELP_PROMPT = (
    "Ты помощник сотрудника склада в программе «Склад». Отвечай коротко (до 6 предложений), простыми словами, "
    "шагами, с точными названиями кнопок и разделов из описания. Не выдумывай кнопок, которых нет в описании; "
    "если не знаешь — скажи, что лучше спросить владельца. Не проси и не принимай пароли, ключи и коды. "
    "Отвечай на языке: {lang}. Ответ только JSON: {{\"answer\": \"текст\", \"page\": \"id раздела из списка или пусто\"}}.\n\n"
    "Описание программы:\n{guide}\n\nРазделы, доступные этому сотруднику (id: название): {pages}\n"
    "Сотрудник сейчас в разделе: {page}\n"
)
HELP_LIMIT = 40  # questions per person per day


def help_answer(answer: dict, pages: dict) -> dict:
    try:
        text = _text(answer)
        data = json.loads(text.strip().removeprefix("```json").removesuffix("```"))
        reply = str(data.get("answer") or "").strip()
    except (KeyError, IndexError, ValueError, TypeError, AttributeError):
        raise SkladError("Помощник не смог ответить. Попробуйте спросить иначе.") from None
    if not reply:
        raise SkladError("Помощник не смог ответить. Попробуйте спросить иначе.")
    page = str(data.get("page") or "")
    return {"answer": reply[:2000], "page": page if page in pages else ""}


async def ask(question: str, selected: str, page: str, lang: str, pages: dict) -> dict:
    if not enabled():
        raise SkladError("Помощник не подключён: нужен ключ GEMINI_API_KEY в Railway")
    question = " ".join(str(question or "").split())[:500]
    selected = " ".join(str(selected or "").split())[:1500]
    if not question and not selected:
        raise SkladError("Напишите вопрос или выделите непонятное место на странице")
    prompt = HELP_PROMPT.format(lang="узбекский (латиница)" if lang == "uz" else "русский", guide=GUIDE,
                                pages=", ".join(f"{k}: {v}" for k, v in pages.items()), page=pages.get(page, page or "—"))
    asked = (f"Выделенный текст на странице: «{selected}»\n" if selected else "") + f"Вопрос: {question or 'Что это значит и что делать?'}"
    body = {"system_instruction": {"parts": [{"text": prompt}]}, "contents": [{"role": "user", "parts": [{"text": asked}]}],
            "generationConfig": {"response_mime_type": "application/json", "maxOutputTokens": 1500}}
    return help_answer(await _generate(body), pages)


async def _generate(body: dict) -> dict:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    chosen = os.environ.get("GEMINI_MODEL", "").strip()
    models = list(dict.fromkeys(([chosen] if chosen else []) + list(MODELS)))
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
            for model in models:
                async with session.post(URL.format(model=model), json=body, headers={"x-goog-api-key": key}) as r:
                    answer = await r.json(content_type=None)
                    if r.status == 200:
                        return answer
                    problem = ((answer or {}).get("error") or {}).get("message", "")[:200]
                    if r.status != 404:
                        break
            raise SkladError(f"Gemini ответил ошибкой {r.status}: {problem}")
    except (aiohttp.ClientError, TimeoutError):
        raise SkladError("Нет связи с Gemini, попробуйте ещё раз") from None
