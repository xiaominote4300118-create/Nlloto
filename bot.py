import asyncio
import json
import logging
import os
import re
import time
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

START_TIME = time.time()
LAST_POLL_TIME = 0.0
LAST_ERROR = "—"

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
    d = load_data()
    arch = d["archive"]
    for draw_id, s in found:
        arch[str(draw_id)] = int(s)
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
        draw_id = None
        for k in ("number", "drawNumber", "drawNo", "edition", "circulation"):
            if k in obj and str(obj[k]).strip().isdigit():
                val = int(str(obj[k]).strip())
                if 100 <= val <= 9999999 and not (2000 <= val <= 2100):
                    draw_id = str(val)
                    break

        if draw_id:
            total = None
            for k in ("sum", "total", "winningSum", "sumValue", "resultSum"):
                if k in obj and str(obj[k]).strip().isdigit():
                    val = int(str(obj[k]).strip())
                    if 6 <= val <= 36:
                        total = val
                        break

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

    text = strip_html(html_text)
    for m in re.finditer(r"Тираж\s*0*(\d{3,7})[\s\S]{0,400}?Сумма\s*(\d{1,2})", text, re.IGNORECASE):
        did = str(int(m.group(1)))
        val = int(m.group(2))
        if 6 <= val <= 36:
            found[did] = val

    res = sorted(((k, v) for k, v in found.items()), key=lambda x: int(x[0]), reverse=True)
    return res

async def fetch_latest_draws() -> List[Tuple[str, int]]:
    global LAST_POLL_TIME, LAST_ERROR
    LAST_POLL_TIME = time.time()
    async with aiohttp.ClientSession() as session:
        for url in URLS:
            try:
                async with session.get(
                    url, headers=HEADERS, timeout=aiohttp.ClientTimeout(total=20), allow_redirects=True
                ) as r:
                    if r.status != 200:
                        LAST_ERROR = f"HTTP {r.status} на {url}"
                        continue
                    html_text = await r.text()
                    draws = parse_fortune_html(html_text)
                    if draws:
                        merge_archive(draws)
                        LAST_ERROR = "—"
                        return draws
                    else:
                        LAST_ERROR = f"Не нашёл тиражи на {url} (длина HTML {len(html_text)})"
            except Exception as e:
                LAST_ERROR = f"{type(e).__name__}: {e}"
                logging.warning(f"Fetch error {url}: {e}")
    return []

# ================== КОМБИНАЦИИ ==================
def generate_combos(archive: List[Tuple[str, int]]) -> str:
    if not archive:
        return "⚠️ Архив пуст. Подождите пару минут или проверьте доступ к nloto.ru."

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
    # убираем @имябота у команды, если написали в группе
    parts = text.strip().lower().split()
    if not parts:
        return ""
    first = parts[0].split("@")[0]
    if len(parts) > 1:
        return first + " " + " ".join(parts[1:])
    return first

@dp.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "🟢 Бот «Сумма Фортуны» запущен и на связи.\n\n"
        "Команды:\n"
        "!пинг или !жив — проверка\n"
        "!архив (или !архив 20) — архив тиражей\n"
        "!итог — последний тираж\n"
        "!комба — 3 комбинации по 200 тиражам\n"
        "!статус или !диаг — диагностика"
    )

@dp.message(F.text)
async def on_msg(message: Message):
    global LAST_ERROR
    try:
        text_low = clean_cmd(message.text or "")

        if text_low in ("!пинг", "!жив", "пинг", "жив", "/ping"):
            await message.reply("🟢 Я жив! Связь с ботом есть.")
            return

        if text_low in ("!статус", "!диаг", "/status"):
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
                await message.reply(f"⚠️ Не удалось получить архив.\nПричина: {LAST_ERROR}")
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

        if text_low == "!итог":
            await fetch_latest_draws()
            archive = get_archive_sorted()
            if not archive:
                await message.reply(f"⚠️ Не удалось получить последний тираж.\nПричина: {LAST_ERROR}")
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

        await message.reply("Команды: !пинг, !статус, !архив, !итог, !комба")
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
    last_heartbeat = time.time()
    while True:
        try:
            await fetch_latest_draws()
            now = time.time()
            if now - last_heartbeat >= 300:
                last_heartbeat = now
                arch = get_archive_sorted()
                logging.info(f"💓 HEARTBEAT: в архиве {len(arch)} тиражей, ошибка={LAST_ERROR}")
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
