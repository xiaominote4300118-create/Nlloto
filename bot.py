import asyncio
import logging
import os
import random
import re
from collections import Counter
from typing import Dict, List, Optional, Tuple

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message
from bs4 import BeautifulSoup

# ================== НАСТРОЙКИ ==================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "30"))  # проверка каждые 30 сек

DATA_FILE = "fortune_data.json"
HISTORY_URL = "https://nloto.ru/lottery/fortune/history"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 13; Pixel 7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Mobile Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9",
    "Referer": "https://nloto.ru/",
}

# ================== ХРАНИЛИЩЕ ==================
def load_data() -> dict:
    if not os.path.exists(DATA_FILE):
        return {"last_sig": {}, "last_draw": {}}
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
            d.setdefault("last_sig", {})
            d.setdefault("last_draw", {})
            return d
    except Exception:
        return {"last_sig": {}, "last_draw": {}}

def save_data(d: dict) -> None:
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, DATA_FILE)

def get_last_sig(key: str) -> Optional[str]:
    return load_data()["last_sig"].get(key)

def set_last_sig(key: str, sig: str) -> None:
    d = load_data()
    d["last_sig"][key] = sig
    save_data(d)

def get_last_draw(key: str) -> Optional[int]:
    v = load_data()["last_draw"].get(key)
    return int(v) if str(v).isdigit() else None

def set_last_draw(key: str, draw_id: str) -> None:
    if str(draw_id).isdigit():
        d = load_data()
        d["last_draw"][key] = str(int(draw_id))
        save_data(d)

# ================== ПАРСИНГ АРХИВА ==================
async def fetch_history(session: aiohttp.ClientSession, limit: int = 20) -> List[Tuple[str, int]]:
    """
    Возвращает список (номер_тиража, сумма) из HTML-страницы архива.
    """
    try:
        async with session.get(HISTORY_URL, headers=HEADERS, timeout=aiohttp.ClientTimeout(total=20)) as r:
            if r.status != 200:
                logging.warning(f"HTTP {r.status} for {HISTORY_URL}")
                return []
            html = await r.text()
    except Exception as e:
        logging.warning(f"Fetch error: {e}")
        return []

    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)

    # Ищем блоки вида: "Тираж 020864 ... Сумма 17"
    pattern = re.compile(r"Тираж\s*(\d{4,7}).*?Сумма\s*(\d{1,2})", re.DOTALL)
    matches = pattern.findall(text)

    results: List[Tuple[str, int]] = []
    for draw_id, sum_str in matches:
        try:
            results.append((draw_id, int(sum_str)))
        except ValueError:
            continue

    # Если на странице оказалось меньше нужного количества, возвращаем что есть
    return results[:limit]

async def fetch_archive(limit: int = 20) -> List[Tuple[str, int]]:
    async with aiohttp.ClientSession() as session:
        return await fetch_history(session, limit)

# ================== АНАЛИЗ И КОМБИНАЦИИ ==================
def generate_combos_from_archive(archive: List[Tuple[str, int]]) -> str:
    """
    Строит 3 комбинации (суммы) на основе частотного анализа архива.
    """
    if not archive:
        return "⚠️ Архив пуст, не могу проанализировать."

    sums = [s for _, s in archive]
    total = len(sums)
    freq = Counter(sums)

    # 1. Самая частая сумма (горячая)
    hot_sum = freq.most_common(1)[0][0]

    # 2. Сумма, которая давно не выпадала (возврат)
    last_seen = {}
    for idx, s in enumerate(sums):
        if s not in last_seen:
            last_seen[s] = idx
    # Чем больше индекс, тем "свежее" сумма; ищем сумму с максимальным "возрастом"
    cold_sum = max(last_seen.keys(), key=lambda x: last_seen[x]) if last_seen else hot_sum

    # 3. Сбалансированная сумма (ближе к среднему)
    mean_sum = sum(sums) / total
    balanced_sum = min(freq.keys(), key=lambda x: abs(x - mean_sum))

    lines = [
        f"🍀 Сумма Фортуны — 3 комбинации (анализ {total} тиражей):",
        f"1) Горячая (частая): Сумма {hot_sum}",
        f"2) Возврат (давно не было): Сумма {cold_sum}",
        f"3) Баланс (ближе к среднему): Сумма {balanced_sum}",
    ]
    return "\n".join(lines)

# ================== БОТ ==================
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN!")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

@dp.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "👋 Бот лотереи «Сумма Фортуны»\n\n"
        "Команды:\n"
        "!архив — показать последние 20 тиражей\n"
        "!итог — показать результат последнего тиража\n"
        "!комба — 3 комбинации на основе анализа 200 тиражей"
    )

@dp.message(F.text)
async def on_msg(message: Message):
    text_low = message.text.strip().lower()

    if text_low == "!архив":
        archive = await fetch_archive(20)
        if not archive:
            await message.reply("⚠️ Не удалось получить архив.")
            return
        lines = ["🍀 Архив «Сумма Фортуны» (последние 20):"]
        for draw_id, s in archive:
            lines.append(f"Тираж {draw_id}: Сумма {s}")
        await message.reply("\n".join(lines))

    elif text_low == "!итог":
        archive = await fetch_archive(1)
        if not archive:
            await message.reply("⚠️ Не удалось получить последний тираж.")
            return
        draw_id, s = archive[0]
        await message.reply(f"🍀 Сумма Фортуны\nТираж: {draw_id}\nСумма: {s}")
        set_last_draw("fortune", draw_id)

    elif text_low == "!комба":
        # Для анализа берем максимум 200 тиражей (если сайт отдаст больше, лимит сработает)
        archive = await fetch_archive(200)
        if not archive:
            await message.reply("⚠️ Не удалось получить архив для анализа.")
            return
        result = generate_combos_from_archive(archive)
        await message.reply(result)

    else:
        await message.reply("Неизвестная команда. Доступно: !архив, !итог, !комба")

async def polling_loop():
    await asyncio.sleep(5)
    while True:
        try:
            archive = await fetch_archive(1)
            if archive:
                draw_id, s = archive[0]
                sig = f"{draw_id}:{s}"
                if get_last_sig("fortune") != sig:
                    set_last_sig("fortune", sig)
                    set_last_draw("fortune", draw_id)
                    # Автоматическая отправка при появлении нового тиража
                    # (если нужно, чтобы бот сам писал в чат, добавьте сюда отправку)
                    logging.info(f"Новый тираж: {draw_id}, Сумма {s}")
        except Exception as e:
            logging.error(f"Poll error: {e}")
        await asyncio.sleep(CHECK_INTERVAL)

async def main():
    asyncio.create_task(polling_loop())
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
