import asyncio
import json
import logging
import os
import re
import time
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message

# ================== НАСТРОЙКИ ==================
BOT_TOKEN = (
    os.getenv("BOT_TOKEN")
    or os.getenv("TOKEN")
    or os.getenv("API_TOKEN")
    or os.getenv("TELEGRAM_BOT_TOKEN")
    or ""
).strip()

CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "30"))

DATA_DIR = os.getenv("DATA_DIR", "/app/data")
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except Exception:
    DATA_DIR = "."
DATA_FILE = os.path.join(DATA_DIR, "fortune_data.json")

API_URL = "https://nloto.ru/api/v2/products/104011/draws/history"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 13; Pixel 7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Mobile Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ru-RU,ru;q=0.9",
    "Referer": "https://nloto.ru/",
}

START_TIME = time.time()
LAST_ERROR = "—"
LAST_API_SNIPPET = ""

# ================== ХРАНИЛИЩЕ ==================
def load_data() -> dict:
    if not os.path.exists(DATA_FILE):
        return {"archive": {}}
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
            d.setdefault("archive", {})
            return d
    except Exception:
        return {"archive": {}}

def save_data(d: dict) -> None:
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, DATA_FILE)

def merge_archive(found: List[Tuple[str, int]]) -> None:
    d = load_data()
    arch = d["archive"]
    for draw_id, s in found:
        arch[str(draw_id)] = int(s)
    items = sorted(arch.items(), key=lambda kv: int(kv[0]), reverse=True)[:300]
    d["archive"] = {k: v for k, v in items}
    save_data(d)

def get_archive_sorted() -> List[Tuple[str, int]]:
    d = load_data()
    items = sorted(d["archive"].items(), key=lambda kv: int(kv[0]), reverse=True)
    return [(k, int(v)) for k, v in items]

# ================== УНИВЕРСАЛЬНЫЙ ПАРСИНГ API ==================
def find_numbers_in_obj(obj: Any) -> List[int]:
    """Рекурсивно собирает все числа из объекта (списки, вложенные словари)."""
    nums: List[int] = []

    def walk(x: Any) -> None:
        if isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for it in x:
                walk(it)
        elif isinstance(x, (int, float)):
            iv = int(x)
            if 0 <= iv <= 99:
                nums.append(iv)
        elif isinstance(x, str):
            s = x.strip()
            if s.isdigit():
                iv = int(s)
                if 0 <= iv <= 99:
                    nums.append(iv)

    walk(obj)
    return nums

def parse_api_response(data: Any) -> Tuple[List[Tuple[str, int]], Optional[str]]:
    """
    Возвращает (список тиражей, отладочный фрагмент).
    Ищет тиражи в любых списках (content, items, draws, data) и для каждого
    пытается вытащить номер и сумму чисел.
    """
    draws: List[Any] = []
    if isinstance(data, list):
        draws = data
    elif isinstance(data, dict):
        for key in ("content", "items", "draws", "data", "result"):
            if key in data and isinstance(data[key], list):
                draws = data[key]
                break

    result: List[Tuple[str, int]] = []
    snippet_parts: List[str] = []

    for draw in draws:
        if not isinstance(draw, dict):
            continue

        # 1) номер тиража
        draw_num = None
        for k in ("drawNum", "number", "drawNumber", "edition", "drawId", "id"):
            if k in draw and str(draw[k]).strip().isdigit():
                draw_num = str(draw[k]).strip().lstrip("0") or "0"
                break

        if not draw_num:
            continue

        # 2) ищем любые числа в объекте тиража
        all_nums = find_numbers_in_obj(draw)
        # Отфильтровываем возможные технические ID/годы, оставляем числа 1..6 для кубиков или 1..99
        # Но для "Суммы Фортуны" числа обычно 1..6 (кубики)
        dice_nums = [n for n in all_nums if 1 <= n <= 6]
        if len(dice_nums) >= 3:
            total = sum(dice_nums)
            if 6 <= total <= 36:
                result.append((draw_num, total))
                if len(snippet_parts) < 3:
                    snippet_parts.append(f"тираж {draw_num}: числа {dice_nums[:6]} -> сумма {total}")
                continue

        # Если чисел 1..6 не нашлось, возможно, это уже готовая сумма или другие числа
        # Ищем поля с суммой
        total_val = None
        for k in ("sum", "total", "winningSum", "sumValue", "resultSum", "score"):
            if k in draw and str(draw[k]).strip().isdigit():
                val = int(str(draw[k]).strip())
                if 6 <= val <= 36:
                    total_val = val
                    break
        if total_val is not None:
            result.append((draw_num, total_val))
            if len(snippet_parts) < 3:
                snippet_parts.append(f"тираж {draw_num}: сумма {total_val} (из поля)")
            continue

    debug_snippet = " | ".join(snippet_parts[:3]) if snippet_parts else "нет распознанных тиражей"
    return result, debug_snippet

async def fetch_latest_draws() -> List[Tuple[str, int]]:
    global LAST_ERROR, LAST_API_SNIPPET
    try:
        async with aiohttp.ClientSession() as session:
            params = {"page": 0, "size": 50}
            async with session.get(
                API_URL,
                headers=HEADERS,
                params=params,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as r:
                if r.status != 200:
                    LAST_ERROR = f"HTTP {r.status} от API"
                    logging.warning(LAST_ERROR)
                    return []
                data = await r.json()
    except Exception as e:
        LAST_ERROR = f"{type(e).__name__}: {e}"
        logging.warning(f"Ошибка запроса к API: {e}")
        return []

    draws, snippet = parse_api_response(data)
    LAST_API_SNIPPET = snippet

    if draws:
        merge_archive(draws)
        LAST_ERROR = "—"
    else:
        LAST_ERROR = "API вернул данные, но не удалось извлечь тиражи"

    return draws

# ================== КОМБИНАЦИИ ==================
def generate_combos(archive: List[Tuple[str, int]]) -> str:
    if not archive:
        return "⚠️ Архив пуст. Подождите пару минут или проверьте доступ к API."

    data = archive[:200]
    sums = [s for _, s in data]
    n = len(sums)
    freq = Counter(sums)

    weighted = Counter()
    for idx, s in enumerate(sums):
        weight = 1.3 if idx < 30 else (1.1 if idx < 80 else 1.0)
        weighted[s] += weight
    hot = weighted.most_common(1)[0][0]

    last_seen = {}
    for idx, s in enumerate(sums):
        if s not in last_seen:
            last_seen[s] = idx
    candidates_cold = [s for s in range(10, 33) if s not in last_seen or last_seen[s] >= 12]
    if candidates_cold:
        cold = max(candidates_cold, key=lambda x: (last_seen.get(x, 999), -freq.get(x, 0)))
    else:
        cold = max(range(10, 33), key=lambda x: last_seen.get(x, 0))

    mean_val = sum(sums) / n if n else 21.0
    forbidden = {hot, cold}
    balance_candidates = [s for s in range(8, 35) if s not in forbidden]
    if not balance_candidates:
        balance_candidates = list(range(8, 35))
    balance = min(balance_candidates, key=lambda x: abs(x - mean_val) - freq.get(x, 0) * 0.15)

    return (
        f"🍀 Сумма Фортуны — 3 комбинации (анализ {n} тиражей):\n"
        f"1) Сумма {hot}\n"
        f"2) Сумма {cold}\n"
        f"3) Сумма {balance}"
    )

# ================== БОТ ==================
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
if not BOT_TOKEN:
    raise RuntimeError("Не задан токен бота (BOT_TOKEN / TOKEN / API_TOKEN)!")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

def clean_cmd(text: str) -> str:
    parts = text.strip().lower().split()
    if not parts:
        return ""
    first = parts[0].split("@")[0]
    if first.startswith("/"):
        first = "!" + first[1:]
    if len(parts) > 1:
        return first + " " + " ".join(parts[1:])
    return first

@dp.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "🟢 Бот «Сумма Фортуны» запущен и на связи.\n\n"
        "Команды (можно с ! или /):\n"
        "!пинг или !жив — проверка\n"
        "!архив (или !архив 20) — архив тиражей\n"
        "!итог — последний тираж\n"
        "!комба — 3 комбинации по 200 тиражам\n"
        "!статус или !диаг — диагностика (показывает отладку API)"
    )

@dp.message(F.text)
async def on_msg(message: Message):
    global LAST_ERROR
    try:
        text_low = clean_cmd(message.text or "")

        if text_low in ("!пинг", "!жив", "пинг", "жив", "!ping"):
            await message.reply("🟢 Я жив! Связь с ботом есть.")
            return

        if text_low in ("!статус", "!диаг", "!status"):
            uptime = int(time.time() - START_TIME)
            mins, secs = divmod(uptime, 60)
            hours, mins = divmod(mins, 60)
            arch = get_archive_sorted()
            last_draw = f"№{arch[0][0]} Сумма {arch[0][1]}" if arch else "нет данных"
            await message.reply(
                f"📊 Диагностика:\n"
                f"Аптайм: {hours}ч {mins}м {secs}с\n"
                f"Тиражей в архиве: {len(arch)}\n"
                f"Последний: {last_draw}\n"
                f"Последняя ошибка: {LAST_ERROR}\n"
                f"Отладка API: {LAST_API_SNIPPET}\n"
                f"Интервал опроса: {CHECK_INTERVAL} сек"
            )
            return

        if text_low.startswith("!архив"):
            parts = text_low.split()
            limit = 20
            if len(parts) > 1 and parts[1].isdigit():
                limit = max(1, min(50, int(parts[1])))

            await fetch_latest_draws()
            archive = get_archive_sorted()
            if not archive:
                await message.reply(f"⚠️ Не удалось получить архив.\nПричина: {LAST_ERROR}\nОтладка: {LAST_API_SNIPPET}")
                return

            lines = [f"🍀 Архив «Сумма Фортуны» ({min(limit, len(archive))} тиражей):"]
            for draw_id, s in archive[:limit]:
                lines.append(f"Тираж {draw_id}: Сумма {s}")
            text = "\n".join(lines)

            while len(text) > 3900:
                cut = text.rfind("\n", 0, 3900)
                if cut == -1:
                    cut = 3900
                await message.answer(text[:cut])
                text = text[cut:].lstrip("\n")
            await message.answer(text)
            return

        if text_low in ("!итог", "!itog"):
            await fetch_latest_draws()
            archive = get_archive_sorted()
            if not archive:
                await message.reply(f"⚠️ Не удалось получить последний тираж.\nПричина: {LAST_ERROR}\nОтладка: {LAST_API_SNIPPET}")
                return
            draw_id, s = archive[0]
            await message.reply(f"🍀 Сумма Фортуны\nТираж: {draw_id}\nСумма {s}")
            return

        if text_low in ("!комба", "!комбы", "!комбинации", "!comba"):
            msg = await message.reply("🧠 Загружаю архив и анализирую...")
            await fetch_latest_draws()
            archive = get_archive_sorted()
            res = generate_combos(archive)
            await msg.edit_text(res)
            return

        await message.reply("Команды: /пинг или !пинг, /статус, /архив, /итог, /комба")
    except Exception as e:
        LAST_ERROR = f"{type(e).__name__}: {e}"
        logging.error(f"Handler error: {e}")
        try:
            await message.reply(f"❌ Ошибка обработки: {e}")
        except Exception:
            pass

async def polling_loop():
    global LAST_ERROR
    await asyncio.sleep(5)
    while True:
        try:
            await fetch_latest_draws()
            arch = get_archive_sorted()
            logging.info(f"💓 HEARTBEAT: в архиве {len(arch)} тиражей, ошибка={LAST_ERROR}, debug={LAST_API_SNIPPET}")
        except Exception as e:
            LAST_ERROR = f"{type(e).__name__}: {e}"
            logging.error(f"Poll error: {e}")
        await asyncio.sleep(CHECK_INTERVAL)

async def main():
    me = await bot.get_me()
    logging.info(f"✅ БОТ ЗАПУЩЕН: @{me.username} (id={me.id})")
    asyncio.create_task(polling_loop())
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
