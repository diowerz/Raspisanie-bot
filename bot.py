import asyncio
import logging
import os
import re
import json
from datetime import datetime, timedelta
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import WebAppInfo, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiohttp import web
import requests
from bs4 import BeautifulSoup
import urllib3

# Отключаем предупреждения SSL
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# --- НАСТРОЙКИ ---
BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("Не задан BOT_TOKEN!")

WEBAPP_HOST = "0.0.0.0"
WEBAPP_PORT = int(os.environ.get("PORT", 3000)) 
BASE_URL = "https://www.pilot-ipek.ru"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
}

# --- ТВОЙ ПРОКСИ ---
PROXY_URL = "socks5://gzvzPo:ewKq1V@95.181.157.71:8000"
PROXIES = {"http": PROXY_URL, "https": PROXY_URL}

# --- НАСТРОЙКИ ГРУППЫ СИГНАЛА ---
# ВАЖНО: Твой бот должен быть админом в этой группе!
SIGNAL_CHAT_ID = -1004361834522 # Замени на реальный ID группы (если он отличается)

logging.basicConfig(level=logging.INFO)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# Хранилище для активных групп/чатов, куда мы закрепили расписание
active_chats = {}

# --- ВЕБ-СЕРВЕР ДЛЯ РАЗДАЧИ HTML ---
async def handle_index(request):
    try:
        with open("index.html", "r", encoding="utf-8") as f:
            return web.Response(text=f.read(), content_type='text/html')
    except FileNotFoundError:
        return web.Response(text="index.html не найден", status=404)

# --- ПАРСИНГ (Берем твой код из юзербота) ---
def fmt_cabinet(cab: str) -> str:
    if not cab: return ""
    c_low = cab.lower()
    if any(w in c_low for w in ["зал", "библиотека", "лаборатория", "мастерская", "бассейн", "актовый", "сигма", "кт"]):
        return cab
    if re.search(r'\d', cab): return f"каб. {cab}"
    return cab

async def fetch_site(date_obj, teacher_name=None):
    date_str = date_obj.strftime("%Y-%m-%d")
    url = f"{BASE_URL}/rasp/?m=teacher&d={date_str}&q={teacher_name}" if teacher_name else f"{BASE_URL}/rasp/?d={date_str}"
    
    try:
        loop = asyncio.get_event_loop()
        r = await loop.run_in_executor(None, lambda: requests.get(url, headers=HEADERS, timeout=15, proxies=PROXIES, verify=False))
        r.encoding = "utf-8"
        if r.status_code in (403, 429) or r.status_code >= 500: return None
        return r.text
    except Exception as e:
        logging.error(f"Ошибка сети: {e}")
        return None

async def get_day_data(d, teacher_name=None):
    html_text = await fetch_site(d, teacher_name)
    if not html_text: return []
    
    soup = BeautifulSoup(html_text, "html.parser")
    # ... ТУТ ВСТАВЬ СВОЙ КОД BEAUTIFULSOUP ИЗ ЮЗЕРБОТА ...
    # Пока заглушка:
    return [{"num": "1", "start": "08:30", "end": "10:00", "status": "now", "items": [{"subject": "Пример", "teacher": "Иванов И.И.", "room": "101", "isDistance": False}]}]

# --- ПЛАНИРОВЩИК (Логика из юзербота) ---
def get_next_update_time(now: datetime) -> datetime:
    weekday = now.weekday() 
    # Суббота/Воскресенье
    if weekday == 6: return now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    
    # Стандартные звонки (можно дописать SATURDAY_BELLS)
    bells = [("08:30", "10:00"), ("10:10", "11:40"), ("12:00", "13:30"), ("13:40", "15:10")]
    boundaries = []
    for start, end in bells:
        for t in (start, end):
            h, m = map(int, t.split(':'))
            boundaries.append(now.replace(hour=h, minute=m, second=0, microsecond=0))
            
    future_bounds = [b for b in boundaries if b > now]
    return future_bounds[0] if future_bounds else now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)

# --- ФОНОВОЕ ОБНОВЛЕНИЕ ---
async def chat_updater_loop():
    """Фоновый цикл обновления всех активных чатов"""
    while True:
        try:
            if not active_chats:
                await asyncio.sleep(60)
                continue
                
            now = datetime.now()
            next_update = get_next_update_time(now)
            sleep_seconds = (next_update - now).total_seconds()
            
            if sleep_seconds > 0:
                await asyncio.sleep(sleep_seconds + 2)
                
            # После пробуждения обновляем
            logging.info("Плановое обновление расписания...")
            await force_refresh_all_chats()
            
        except Exception as e:
            logging.error(f"Ошибка в планировщике: {e}")
            await asyncio.sleep(60)

async def force_refresh_all_chats():
    """Принудительно обновляет сообщения во всех активных чатах"""
    for chat_id, msg_id in list(active_chats.items()):
        try:
            # Тут ты вызываешь функцию парсинга и генерации HTML для виджета
            # И редактируешь сообщение через bot.edit_message_text() или bot.edit_message_reply_markup()
            pass 
        except Exception as e:
            logging.error(f"Не удалось обновить {chat_id}: {e}")

# --- ХЕНДЛЕРЫ БОТА ---

@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    webapp_url = os.environ.get("WEBAPP_URL", "https://твой-домен.хостинг.ру")
    
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(
        text="Открыть расписание", 
        web_app=WebAppInfo(url=webapp_url)
    ))
    await message.answer(
        "Привет! Нажми на кнопку ниже, чтобы открыть интерактивное расписание.",
        reply_markup=builder.as_markup()
    )

# --- СИГНАЛ ОБНОВЛЕНИЯ ИЗ ГРУППЫ ---
@dp.message(F.chat.id == SIGNAL_CHAT_ID, F.text.contains("#ipek_update"))
async def handle_signal(message: types.Message):
    logging.info("Получен сигнал #ipek_update! Обновляю расписание...")
    
    # Если у тебя есть активные чаты, обновляем их
    await force_refresh_all_chats()
    
    # Можно отправить реакцию или ответить в группу, что обновлено
    # await message.reply("Расписание обновлено!")

# --- ЗАПУСК ---
async def main():
    # Запуск веб-сервера (для WebApp)
    app = web.Application()
    app.router.add_get('/', handle_index)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, WEBAPP_HOST, WEBAPP_PORT)
    await site.start()
    logging.info(f"Веб-сервер запущен на порту {WEBAPP_PORT}")
    
    # Запуск фонового обновления
    asyncio.create_task(chat_updater_loop())
    
    # Запуск бота
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
