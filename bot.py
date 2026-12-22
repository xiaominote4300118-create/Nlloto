import asyncio
import json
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

URLS = [
    "https://nloto.ru/lottery/fortune/history",
    "https://nloto.ru/lottery/summa-fortuny/history",
    "https://nloto.ru/lottery/fortune",
]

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
        return {"last_sig": None, "archive": {}}
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
            d.setdefault("last_sig", None)
            d.setdefault("archive", {})
            return d
    except Exception:
        return {"last_sig": None, "archive": {}}

def save_data(d: dict) -> None:
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, DATA_FILE)

def merge_archive(found: List[Tuple[str, int]]) -> None:
    """Сохраняет новые тиражи в локальный архив."""
    d = load_data()
    arch = d["archive"]
    for draw_id, s in found:
        arch[str(draw_id)] = int(s)
    # Оставляем максимум 300 последних по номеру тиража
    items = sorted(arch.items(), key=lambda kv: int(kv[0]), reverse=True)[:300]
    d["archive"] = {k: v for k, v in items}
    if items:
        d["last_sig"] = f"{items[0][0]}:{items[0][1]}"
    save_data(d)

def get_archive_sorted() -> List[Tuple[str, int]]:
    d = load_data()
    items = sorted(d["archive"].items(), key=lambda kv: int(kv[0]), reverse=True)
    return [(k, int(v)) for k, v in items]

# ================== ПАРСИНГ БЕЗ BS4 ==================
def strip_html(html_text: str) -> str:
    html_text = re.sub(r"(?is)<script.*?</script>", " ", html_text)
    html_text = re.sub(r"(?is)<style.*?</style>", " ", html_text)
    text = re.sub(r"<[^>]+>", " ", html_text)
    text = re.sub(r"\s+", " ", text)
    return text

def walk_json_for_fortune(obj, out: Dict[str, int]) -> None:
    if isinstance(obj, dict):
        # Ищем номер тиража
        draw_id = None
        for k in ("number", "drawNumber", "drawNo", "edition", "circulation"):
            if k in obj and str(obj[k]).strip().isdigit():
                val = int(str(obj[k]).strip())
                if 100 <= val <= 9999999 and not (2000 <= val <= 2100):
                    draw_id = str(val)
                    break

        if draw_id:
            # 1) Прямое поле суммы
            total = None
            for k in ("sum", "total", "winningSum", "sumValue", "resultSum"):
                if k in obj and str(obj[k]).strip().isdigit():
                    val = int(str(obj[k]).strip())
                    if 6 <= val <= 36:
                        total = val
                        break

            # 2) Или сумма по массиву чисел/кубиков
            if total is None:
                for k in ("numbers", "dice", "balls", "combination", "winningCombination", "result"):
                    if k in obj and isinstance(obj[k], list):
                        vals = []
                        for x in obj[k]:
                            s = str(x).strip()
                            if s.isdigit():
                                vals.append(int(s))
                        if len(vals) >= 2 and all(1 <= v <= 6 for v in vals):
                            sm = sum(vals)
                            if 6 <= sm <= 36:
                                total = sm
                                break

            if total is not None:
                out[draw_id] = total

        for v in obj.values():
            walk_json_for_fortune(v, out)
    elif isinstance(obj, list):
        for it in obj:
            walk_json_for_fortune(it, out)

def parse_fortune_html(html_text: str) -> List[Tuple[str, int]]:
    found: Dict[str, int] = {}

    # 1) __NEXT_DATA__
    m_nd = re.search(
        r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
        html_text,
        re.DOTALL | re.IGNORECASE,
    )
    if m_nd:
        try:
            payload = json.loads(m_nd.group(1))
            walk_json_for_fortune(payload, found)
        except Exception as e:
            logging.warning(f"__NEXT_DATA__ parse error: {e}")

    # 2) Текстовый фолбэк: "Тираж 020864 ... Сумма 17"
    text = strip_html(html_text)
    for m in re.finditer(r"Тираж\s*0*(\d{3,7})[\s\S]{0,400}?Сумма\s*(\d{1,2})", text, re.IGNORECASE):
        did = str(int(m.group(1)))
        val = int(m.group(2))
        if 6 <= val <= 36:
            found[did] = val

    res = sorted(((k, v) for k, v in found.items()), key=lambda x: int(x[0]), reverse=True)
    return res

async def fetch_latest_draws() -> List[Tuple[str, int]]:
    async with aiohttp.ClientSession() as session:
        for url in URLS:
            try:
                async with session.get(
                    url, headers=HEADERS, timeout=aiohttp.ClientTimeout(total=20), allow_redirects=True
                ) as r:
                    if r.status != 200:
                        continue
                    html_text = await r.text()
                    draws = parse_fortune_html(html_text)
                    if draws:
                        merge_archive(draws)
                        return draws
            except Exception as e:
                logging.warning(f"Fetch error {url}: {e}")
    return []

# ================== АНАЛИЗ И 3 КОМБИНАЦИИ ==================
def generate_combos(archive: List[Tuple[str, int]]) -> str:
    if not archive:
        return "⚠️ Архив пуст. Подождите пару минут или проверьте доступ к nloto.ru."

    # Берём до 200 последних тиражей
    data = archive[:200]
    sums = [s for _, s in data]
    n = len(sums)
    freq = Counter(sums)

    # 1) «Горячая» — взвешенная частота (свежие чуть важнее)
    weighted = Counter()
    for idx, s in enumerate(sums):
        weight = 1.3 if idx < 30 else (1.1 if idx < 80 else 1.0)
        weighted[s] += weight
    hot = weighted.most_common(1)[0][0]

    # 2) «Возврат» — сумма, которая давно не выпадала (в диапазоне 10..32)
    last_seen = {}
    for idx, s in enumerate(sums):
        if s not in last_seen:
            last_seen[s] = idx
    candidates_cold = [s for s in range(10, 33) if s not in last_seen or last_seen[s] >= 12]
    if candidates_cold:
        cold = max(candidates_cold, key=lambda x: (last_seen.get(x, 999), -freq.get(x, 0)))
    else:
        cold = max(range(10, 33), key=lambda x: last_seen.get(x, 0))

    # 3) «Баланс» — ближе к среднему/ожидаемому (~21) и не совпадает с hot/cold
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
    raise RuntimeError("Не задан токен бота!")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

@dp.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "👋 Бот лотереи «Сумма Фортуны»\n\n"
        "Команды:\n"
        "!архив или !архив 20 — архив последних тиражей\n"
        "!итог — результат последнего розыгрыша\n"
        "!комба — 3 комбинации по анализу до 200 тиражей"
    )

@dp.message(F.text)
async def on_msg(message: Message):
    text_low = message.text.strip().lower()

    if text_low.startswith("!архив"):
        parts = text_low.split()
        limit = 20
        if len(parts) > 1 and parts[1].isdigit():
            limit = max(1, min(50, int(parts[1])))

        await fetch_latest_draws()
        archive = get_archive_sorted()
        if not archive:
            await message.reply("⚠️ Не удалось получить архив тиражей.")
            return

        lines = [f"🍀 Архив «Сумма Фортуны» ({min(limit, len(archive))} тиражей):"]
        for draw_id, s in archive[:limit]:
            lines.append(f"Тираж {draw_id}: Сумма {s}")
        text = "\n".join(lines)

        # Режем длинные сообщения
        while len(text) > 3900:
            cut = text.rfind("\n", 0, 3900)
            if cut == -1:
                cut = 3900
            await message.answer(text[:cut])
            text = text[cut:].lstrip("\n")
        await message.answer(text)
        return

    if text_low == "!итог":
        draws = await fetch_latest_draws()
        archive = get_archive_sorted()
        if not archive:
            await message.reply("⚠️ Не удалось получить последний тираж.")
            return
        draw_id, s = archive[0]
        await message.reply(f"🍀 Сумма Фортуны\nТираж: {draw_id}\nСумма {s}")
        return

    if text_low in ("!комба", "!комбы", "!комбинации"):
        msg = await message.reply("🧠 Загружаю архив и анализирую...")
        await fetch_latest_draws()
        archive = get_archive_sorted()
        res = generate_combos(archive)
        await msg.edit_text(res)
        return

    await message.reply("Команды: !архив, !итог, !комба")

async def polling_loop():
    await asyncio.sleep(5)
    while True:
        try:
            await fetch_latest_draws()
        except Exception as e:
            logging.error(f"Poll error: {e}")
        await asyncio.sleep(CHECK_INTERVAL)

async def main():
    asyncio.create_task(polling_loop())
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
