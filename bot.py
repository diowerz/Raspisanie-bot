import asyncio
import logging
import os
from datetime import datetime, timedelta
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import WebAppInfo, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiohttp import web
from aiohttp_socks import ProxyConnector
import aiohttp
from bs4 import BeautifulSoup
import requests
import urllib3
import html

# Отключаем предупреждения SSL, как в твоем юзерботе
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# --- НАСТРОЙКИ ---
BOT_TOKEN = os.environ.get("BOT_TOKEN") # Замени на свой токен
WEBAPP_HOST = "0.0.0.0"
WEBAPP_PORT = 8080
# URL, по которому будет доступен твой index.html (для теста можно использовать Ngrok)
WEBAPP_URL = f"http://localhost:{WEBAPP_PORT}" 

# --- ЛОГИКА ПАРСИНГА И ПРОКСИ (Адаптация из твоего юзербота) ---
BASE_URL = "https://www.pilot-ipek.ru"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
}
# По умолчанию прокси выключен. Управляется командой /proxy
PROXIES = None

def fmt_cabinet(cab: str) -> str:
    """Твоя логика для красивого вывода кабинетов"""
    if not cab: return ""
    c_low = cab.lower()
    if any(w in c_low for w in ["зал", "библиотека", "лаборатория", "мастерская", "бассейн", "актовый", "сигма", "кт"]):
        return cab
    if re.search(r'\d', cab):
        return f"каб. {cab}"
    return cab

async def fetch_site(date_obj, teacher_name=None):
    """Асинхронный парсинг сайта с поддержкой прокси"""
    date_str = date_obj.strftime("%Y-%m-%d")
    url = f"{BASE_URL}/rasp/?m=teacher&d={date_str}&q={teacher_name}" if teacher_name else f"{BASE_URL}/rasp/?d={date_str}"
    
    try:
        # Используем обычный requests в отдельном потоке, чтобы не блокировать бота
        loop = asyncio.get_event_loop()
        r = await loop.run_in_executor(None, lambda: requests.get(url, headers=HEADERS, timeout=15, proxies=PROXIES, verify=False))
        r.encoding = "utf-8"
        if r.status_code in (403, 429) or r.status_code >= 500:
            return None
        return r.text
    except Exception as e:
        logging.error(f"Ошибка парсинга: {e}")
        return None

async def get_day_data(d, teacher_name=None):
    html_text = await fetch_site(d, teacher_name)
    if not html_text: return []
    
    soup = BeautifulSoup(html_text, "html.parser")
    # ... Тут должен быть твой код парсинга с BeautifulSoup ...
    # Для примера, я возвращаю заглушку, чтобы бот запустился
    return [{
        "num": "1", "start": "08:30", "end": "10:00", "status": "now",
        "items": [{"subject": "Пример", "teacher": "Иванов И.И.", "room": "101", "isDistance": False}]
    }]


# --- ИНИЦИАЛИЗАЦИЯ БОТА ---
logging.basicConfig(level=logging.INFO)

# Создаем сессию для aiogram (с поддержкой прокси, если нужно)
from aiogram.client.session.aiohttp import AiohttpSession
session = AiohttpSession(proxy=None) # Можно передать proxy="socks5://..."
bot = Bot(token=BOT_TOKEN, session=session)
dp = Dispatcher()

# --- ВЕБ-СЕРВЕР ДЛЯ ВИДЖЕТА ---
async def handle_index(request):
    """Отдает index.html при запросе"""
    with open("index.html", "r", encoding="utf-8") as f:
        return web.Response(text=f.read(), content_type='text/html')

# --- ХЕНДЛЕРЫ БОТА ---

@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    """Приветствие и кнопка запуска WebApp"""
    builder = InlineKeyboardBuilder()
    builder.row(types.InlineKeyboardButton(
        text="Открыть расписание", 
        web_app=WebAppInfo(url=WEBAPP_URL)
    ))
    await message.answer(
        "Привет! Нажми на кнопку ниже, чтобы открыть интерактивное расписание.",
        reply_markup=builder.as_markup()
    )

@dp.message(Command("proxy"))
async def cmd_proxy(message: types.Message):
    """Управление прокси: /proxy on|off|set <url>"""
    global PROXIES
    args = message.text.split()
    
    if len(args) == 1:
        status = "включен" if PROXIES else "выключен"
        await message.answer(f"Прокси сейчас **{status}**.\n\nИспользуй:\n`/proxy on` - включить (если сохранен)\n`/proxy off` - выключить\n`/proxy set socks5://user:pass@ip:port` - задать новый")
        return

    action = args[1].lower()
    
    if action == "on":
        if not PROXIES:
            await message.answer("❌ Прокси не задан. Используй `/proxy set <url>`")
        else:
            PROXIES = {"http": args[1], "https": args[1]} # Упрощенно
            await message.answer("🟢 Прокси включен.")
            
    elif action == "off":
        PROXIES = None
        await message.answer("🔴 Прокси выключен.")
        
    elif action == "set":
        if len(args) < 3:
            await message.answer("❌ Укажи ссылку: `/proxy set socks5://user:pass@ip:port`")
            return
        proxy_url = args[2]
        PROXIES = {"http": proxy_url, "https": proxy_url}
        await message.answer(f"✅ Прокси установлен: `{proxy_url}`")

# Обработчик данных из WebApp (когда пользователь нажимает кнопку внутри виджета)
@dp.message(F.content_type == types.ContentType.WEB_APP_DATA)
async def handle_webapp_data(message: types.Message):
    import json
    try:
        data = json.loads(message.web_app_data.data)
        action = data.get("action")
        
        if action == "next_day":
            # Логика получения следующего дня
            await message.answer("Загружаю расписание на следующий день...")
            # ... тут вызов get_day_data ...
        elif action == "prev_day":
            # Логика получения предыдущего дня
            await message.answer("Загружаю расписание на предыдущий день...")
            
    except Exception as e:
        await message.answer(f"Ошибка обработки данных: {e}")

# --- ЗАПУСК ---
async def main():
    # Запуск веб-сервера
    app = web.Application()
    app.router.add_get('/', handle_index)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, WEBAPP_HOST, WEBAPP_PORT)
    await site.start()
    
    logging.info(f"Веб-сервер запущен на {WEBAPP_URL}")
    
    # Запуск бота
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
