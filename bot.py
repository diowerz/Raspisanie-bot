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

# Если в твоей версии aiogram есть SendWidget, он импортируется так:
from aiogram.methods import SendWidget

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# --- НАСТРОЙКИ ---
BOT_TOKEN = os.environ.get("BOT_TOKEN")
WEBAPP_HOST = "0.0.0.0"
WEBAPP_PORT = int(os.environ.get("PORT", 3000))
BASE_URL = "https://www.pilot-ipek.ru"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
}

# --- ТВОЙ ПРОКСИ ---
PROXY_URL = "socks5://gzvzPo:ewKq1V@95.181.157.71:8000"
PROXIES = {"http": PROXY_URL, "https": PROXY_URL}

SIGNAL_CHAT_ID = -1004361834522

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# --- ПАРСЕР ИЗ ТВОЕГО ЮЗЕРБОТА (Полный) ---
STANDARD_BELLS = [("1 ", "08:30 – 10:00 "), ("2 ", "10:10 – 11:40 "), ("3 ", "12:00 – 13:30 "), ("4 ", "13:40 – 15:10 "), ("5 ", "15:30 – 17:00 "), ("6 ", "17:10 – 18:40 "), ("7 ", "18:50 – 20:20 ")]
SATURDAY_BELLS = [("1 ", "08:30 – 10:00 "), ("2 ", "10:05 – 11:35 "), ("3 ", "11:55 – 13:25 "), ("4 ", "13:30 – 15:00 "), ("5 ", "15:05 – 16:35 "), ("6 ", "16:40 – 18:10 ")]

def fmt_cabinet(cab: str) -> str:
    if not cab: return ""
    c_low = cab.lower()
    if any(w in c_low for w in ["зал", "библиотека", "лаборатория", "мастерская", "бассейн", "актовый", "сигма", "кт"]):
        return cab
    if re.search(r'\d', cab): return f"каб. {cab}"
    return cab

def _normalize_group(s: str) -> str:
    return re.sub(r'[^a-zA-Zа-яА-Я0-9]', '', s).lower().replace('ё', 'е')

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

async def get_day_data(d, group_name, teacher_name=None):
    html_text = await fetch_site(d, teacher_name)
    if not html_text: return []
    soup = BeautifulSoup(html_text, "html.parser")
    
    if teacher_name:
        card = soup.find("div", class_="card one") or soup.find("section", class_="card")
        if not card: return []
        container = card
    else:
        target_group = _normalize_group(group_name)
        group_card = None
        for c in soup.find_all("section", class_="card"):
            if target_group in _normalize_group(c.get("data-n", "")): group_card = c; break
        if not group_card: return []
        container = group_card
        
    raw_lessons = []
    for slot in container.find_all("div", class_="slot"):
        if "free" in slot.get("class", []): continue
        slot_start = slot.get("data-start", ""); slot_end = slot.get("data-end", "")
        if not slot_start or not slot_end: continue
        is_dist = "дистанционно" in slot.get_text(separator=" ", strip=True).lower()
        num_div = slot.find("div", class_="n")
        base_pair_num = int(num_div.find("b").text.strip()) if num_div and num_div.find("b") else 0
        it_divs = slot.find_all("div", class_="it")
        if not it_divs: continue
        slot_items = []
        for it_div in it_divs:
            raw_text = it_div.get_text(separator="\n", strip=True)
            raw_text = re.sub(r'(\d{1,2}:\d{2})\s*\n\s*[-–—−]?\s*\n\s*(\d{1,2}:\d{2})', r'\1-\2', raw_text)
            lines = [line.strip() for line in raw_text.split("\n") if line.strip()]
            c_subj=c_teach=c_cab=c_group=c_start=c_end=None
            
            def flush():
                nonlocal c_subj,c_teach,c_cab,c_group,c_start,c_end
                if c_subj: slot_items.append({"subject":c_subj,"teacher":c_teach,"cabinet":c_cab,"group":c_group,"start":c_start,"end":c_end})
                c_subj=c_teach=c_cab=c_group=c_start=c_end=None
                
            for line in lines:
                tm = re.search(r'(\d{1,2}:\d{2})\s*[-–—−]\s*(\d{1,2}:\d{2})', line)
                if tm: c_start=tm.group(1); c_end=tm.group(2); flush()
                else:
                    fm = re.search(r'^с\s*(\d{1,2}:\d{2})', line, re.IGNORECASE)
                    if fm: c_start=fm.group(1); c_end=None; flush()
                    else:
                        if re.match(r'^п/гр', line, re.IGNORECASE): continue
                        if not c_subj: c_subj=line
                        elif "·" in line:
                            p0,p1 = line.split("·",1); p0=p0.strip(); p1=p1.strip().replace("каб.","").strip()
                            if teacher_name:
                                gm=re.search(r'([А-Яа-я0-9\-]+)',p0)
                                if gm: c_group=gm.group(1)
                                c_cab=p1
                            else: c_teach=p0; c_cab=p1
                        elif "каб." in line.lower(): c_cab=line.lower().replace("каб.","").strip()
                        elif not c_teach and not c_group:
                            if teacher_name:
                                gm=re.search(r'([А-Яа-я0-9\-]+)',line)
                                if gm: c_group=gm.group(1)
                            else: c_teach=line.replace("·","").strip()
                        elif not c_cab: c_cab=line.replace("каб.","").replace("·","").strip()
                        else: flush(); c_subj=line
            flush()
            
        if len(slot_items)>0:
            prev_end=slot_start
            for i,item in enumerate(slot_items):
                if not item["start"]: item["start"]=prev_end
                if not item["end"]:
                    ns=slot_end
                    for j in range(i+1,len(slot_items)):
                        if slot_items[j]["start"]: ns=slot_items[j]["start"]; break
                    item["end"]=ns
                if item["start"] == item["end"]:
                    item["start"] = slot_start; item["end"] = slot_end
                prev_end=item["end"]
                if item["end"]=="11:40": item["end"]="11:30"
                if item["start"]=="11:40": item["start"]="11:30"
                try:
                    h,m=item["start"].split(":"); item["start"]=f"{int(h):02d}:{m}"
                    h,m=item["end"].split(":"); item["end"]=f"{int(h):02d}:{m}"
                except ValueError: continue
                item["teacher"]=re.sub(r'[\s·]+$','',item["teacher"]).strip() if item.get("teacher") else None
                item["cabinet"]=re.sub(r'[\s·]+$','',item["cabinet"]).strip() if item.get("cabinet") else None
                item["group"]=re.sub(r'[\s·]+$','',item["group"]).strip() if item.get("group") else None
                
            subjects=set(item.get("subject") for item in slot_items)
            if len(subjects)==1:
                try:
                    st_time=datetime.strptime(slot_start,"%H:%M").time(); en_time=datetime.strptime(slot_end,"%H:%M").time()
                except ValueError: continue
                raw_lessons.append({"num":str(base_pair_num),"start_time":st_time,"end_time":en_time,"subject":slot_items[0]["subject"],"is_distance":is_dist,"items":slot_items})
            else:
                fst=slot_items[0]["start"]; fen=slot_items[0]["end"]
                same=all(it["start"]==fst and it["end"]==fen for it in slot_items)
                if same:
                    try:
                        st_time=datetime.strptime(slot_start,"%H:%M").time(); en_time=datetime.strptime(slot_end,"%H:%M").time()
                    except ValueError: continue
                    raw_lessons.append({"num":str(base_pair_num),"start_time":st_time,"end_time":en_time,"subject":slot_items[0]["subject"],"is_distance":is_dist,"items":slot_items})
                else:
                    for item in slot_items:
                        try:
                            st_time=datetime.strptime(item["start"],"%H:%M").time(); en_time=datetime.strptime(item["end"],"%H:%M").time()
                        except ValueError: continue
                        raw_lessons.append({"num":str(base_pair_num),"start_time":st_time,"end_time":en_time,"subject":item["subject"],"is_distance":is_dist,"items":[item]})
    
    # Группировка и сортировка
    grouped={}
    for les in raw_lessons: grouped.setdefault(les['num'],[]).append(les)
    final=[]
    for base,grp in grouped.items():
        grp.sort(key=lambda x:x['start_time'])
        for i,les in enumerate(grp):
            les['display_num']=str(base) if i==0 else f"{base}.5" if i==1 else f"{base}.75" if i==2 else f"{base}.{i}"
            final.append(les)
    final.sort(key=lambda x:(int(x['num'].split('.')[0]), x['start_time']))
    
    # Форматирование под JS
    js_data = []
    now_time = datetime.now().time()
    for les in final:
        is_now = les['start_time'] <= now_time < les['end_time']
        is_past = les['end_time'] <= now_time
        status = "now" if is_now else "past" if is_past else "future"
        
        items_js = []
        for item in les['items']:
            items_js.append({
                "subject": item["subject"],
                "teacher": item["teacher"] or "",
                "room": fmt_cabinet(item["cabinet"]) if item.get("cabinet") else "",
                "isDistance": les["is_distance"]
            })
            
        js_data.append({
            "num": les['display_num'],
            "start": les['start_time'].strftime("%H:%M"),
            "end": les['end_time'].strftime("%H:%M"),
            "status": status,
            "items": items_js
        })
    return js_data

# --- ВЕБ-СЕРВЕР ---
async def handle_index(request):
    with open("index.html", "r", encoding="utf-8") as f:
        return web.Response(text=f.read(), content_type='text/html')

# --- ХЕНДЛЕРЫ ---

@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    webapp_url = os.environ.get("WEBAPP_URL", "https://твой-домен.com")
    
    # 1. Отправляем обычную кнопку WebApp (для групп)
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="Открыть расписание (WebApp)", web_app=WebAppInfo(url=webapp_url)))
    await message.answer("WebApp версия (открывается в окне):", reply_markup=builder.as_markup())

    # 2. Пытаемся отправить HTML-виджет (только для лички)
    try:
        with open("index.html", "r", encoding="utf-8") as f:
            html_code = f.read()
        # Отправляем сырой запрос на отправку виджета
        await bot(SendWidget(
            chat_id=message.chat.id,
            html=html_code,
            width=400,
            height=600,
            allow_queries=True
        ))
    except Exception as e:
        logging.error(f"Виджет не поддерживается: {e}")

# Обработка запросов ОТ виджета (когда пользователь нажимает кнопки)
@dp.widget_query()
async def handle_widget_query(query):
    try:
        data = json.loads(query.data)
        action = data.get("action")
        
        if action == "fetch":
            date_str = data.get("date")
            group = data.get("entity", "И-26-1")
            target_date = datetime.strptime(date_str, "%Y-%m-%d")
            schedule_data = await get_day_data(target_date.date(), group)
            await query.answer(json.dumps(schedule_data))
            
    except Exception as e:
        logging.error(f"Ошибка виджета: {e}")
        await query.answer(json.dumps({"error": str(e)}))

# --- СИГНАЛ ОБНОВЛЕНИЯ ---
@dp.message(F.chat.id == SIGNAL_CHAT_ID, F.text.contains("#ipek_update"))
async def handle_signal(message: types.Message):
    logging.info("Получен сигнал #ipek_update! Обновляю...")
    # Тут можно добавить рассылку всем, кто нажал /start
    # Но пока оставим просто лог

# --- ЗАПУСК ---
async def main():
    app = web.Application()
    app.router.add_get('/', handle_index)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, WEBAPP_HOST, WEBAPP_PORT)
    await site.start()
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
