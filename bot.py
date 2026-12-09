import logging
import re
import asyncio
import os
import calendar
import time
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from urllib.parse import quote
from bs4 import BeautifulSoup
import requests
import urllib3
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.types import CallbackQuery
from aiogram.exceptions import TelegramBadRequest

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# --- НАСТРОЙКИ ---
BOT_TOKEN = os.environ.get("BOT_TOKEN")
BASE_URL = "https://www.pilot-ipek.ru"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
}
PROXY_URL = "socks5h://gzvzPo:ewKq1V@95.181.157.71:8000"
PROXIES = {"http": PROXY_URL, "https": PROXY_URL}

GROUPS = ["И-26-1", "С-26-1", "И-26-3", "М-26-1", "О-26-1"]

TEACHERS = [
    "Волкова", "Гончаренко", "Ефремова", "Михайлова",
    "Кузнецова", "Перевозчиков", "Рахимьянова", "Созонова",
    "Феденев", "Шахова", "Шкляева", "Шагиева",
    "Соковикова"
]

SIGNAL_CHAT_ID = -1004361834522
SAMARA_TZ = ZoneInfo("Europe/Samara")

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

SCHEDULE_CACHE = {}
SUBSCRIBERS = set()
LAST_NOTIF_MSG = {}
ACTIVE_MESSAGES = {}
BELL_TIMES = set()

LAST_GLOBAL_UPDATE = 0
IS_UPDATING = False
UPDATE_LOCK = asyncio.Lock()

# --- СОХРАНЕНИЕ СОСТОЯНИЯ ---
DATA_DIR = os.getenv('DATA_DIR', '/app/data')
MESSAGES_FILE = os.path.join(DATA_DIR, 'active_messages.json')

def load_state():
    global ACTIVE_MESSAGES, SUBSCRIBERS
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if os.path.exists(MESSAGES_FILE):
            with open(MESSAGES_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                ACTIVE_MESSAGES = {int(k): v for k, v in data.get('messages', {}).items()}
                SUBSCRIBERS = set(data.get('subscribers', []))
            logging.info(f"Загружено состояние: {len(ACTIVE_MESSAGES)} сообщений, {len(SUBSCRIBERS)} подписчиков.")
    except Exception as e:
        logging.error(f"Ошибка при загрузке состояния: {e}")

def save_state():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        data = {
            'messages': {str(k): v for k, v in ACTIVE_MESSAGES.items()},
            'subscribers': list(SUBSCRIBERS)
        }
        with open(MESSAGES_FILE, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error(f"Ошибка при сохранении состояния: {e}")

# --- ВСПОМОГАТЕЛЬНЫЕ ---
def now_samara():
    return datetime.now(SAMARA_TZ)

def fmt_cabinet(cab: str) -> str:
    if not cab: return ""
    c_low = cab.lower()
    if any(w in c_low for w in ["зал", "библиотека", "лаборатория", "мастерская", "бассейн", "актовый", "сигма", "кт", "коворкинг", "студия", "площадка", "стадион", "корпус"]):
        return cab
    if re.search(r'\d', cab):
        return f"каб. {cab}"
    return cab

def _normalize_group(s: str) -> str:
    return re.sub(r'[^a-zA-Zа-яА-Я0-9]', '', s).lower().replace('ё', 'е')

def fetch_day_data_sync(d, entity, is_teacher=False):
    date_str = d.strftime("%Y-%m-%d")
    url = f"{BASE_URL}/rasp/?m=teacher&d={date_str}&q={quote(entity)}" if is_teacher else f"{BASE_URL}/rasp/?d={date_str}"
    
    try:
        r = requests.get(url, headers=HEADERS, timeout=15, proxies=PROXIES, verify=False)
        r.encoding = "utf-8"
        if r.status_code in (403, 429) or r.status_code >= 500: return []
    except Exception as e:
        logging.error(f"Proxy/Net error: {e}")
        return []

    soup = BeautifulSoup(r.text, "html.parser")
    
    if is_teacher:
        card = soup.find("div", class_="card one") or soup.find("section", class_="card")
        if not card: return []
        container = card
    else:
        target_group = _normalize_group(entity)
        container = None
        for c in soup.find_all("section", class_="card"):
            if target_group in _normalize_group(c.get("data-n", "")):
                container = c
                break
        if not container: return []
    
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
            
            c_subj=c_teach=c_cab=c_start=c_end=c_group=None
            def flush():
                nonlocal c_subj,c_teach,c_cab,c_start,c_end,c_group
                if c_subj: slot_items.append({"subject":c_subj,"teacher":c_teach,"cabinet":c_cab,"start":c_start,"end":c_end,"group":c_group})
                c_subj=c_teach=c_cab=c_start=c_end=c_group=None
                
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
                            if is_teacher:
                                gm=re.search(r'([А-Яа-я0-9\-]+)',p0)
                                if gm: c_group=gm.group(1)
                                c_cab=p1
                            else:
                                c_teach=p0; c_cab=p1
                        elif "каб." in line.lower(): c_cab=line.lower().replace("каб.","").strip()
                        elif not c_teach and not c_group:
                            if is_teacher:
                                gm=re.search(r'([А-Яа-я0-9\-]+)',line)
                                if gm: c_group=gm.group(1)
                            else: c_teach=line.replace("·","").strip()
                        elif not c_cab: c_cab=line.replace("каб.","").replace("·","").strip()
                        else: flush(); c_subj=line
            flush()

        if len(slot_items) > 0:
            razg_item = None
            other_items = []
            for item in slot_items:
                if "разговоры о важном" in (item.get("subject") or "").lower() or "час общения" in (item.get("subject") or "").lower():
                    razg_item = item
                else:
                    other_items.append(item)
                    
            if razg_item and other_items:
                if slot_start in ["08:00", "08:30"]:
                    razg_item["start"] = "08:00"; razg_item["end"] = "08:30"; razg_item["pair_num"] = 0
                    for other in other_items:
                        other["start"] = "08:30"; other["end"] = slot_end; other["pair_num"] = base_pair_num
                    slot_items = [razg_item] + other_items
                else:
                    en_dt = datetime.strptime(slot_end, "%H:%M")
                    split_time = (en_dt - timedelta(minutes=30)).strftime("%H:%M")
                    razg_item["start"] = split_time; razg_item["end"] = slot_end; razg_item["pair_num"] = base_pair_num
                    for other in other_items:
                        other["start"] = slot_start; other["end"] = split_time; other["pair_num"] = base_pair_num
                    slot_items = other_items + [razg_item]
            else:
                for item in slot_items:
                    item["pair_num"] = base_pair_num
                    if not item.get("start"): item["start"] = slot_start
                    if not item.get("end"): item["end"] = slot_end
                    if item["start"] == item["end"]: item["start"] = slot_start; item["end"] = slot_end

            for item in slot_items:
                try:
                    st_time = datetime.strptime(item["start"], "%H:%M").time()
                    en_time = datetime.strptime(item["end"], "%H:%M").time()
                    if en_time.hour == 11 and en_time.minute == 40: en_time = datetime.strptime("11:30", "%H:%M").time()
                    if st_time.hour == 11 and st_time.minute == 40: st_time = datetime.strptime("11:30", "%H:%M").time()
                except ValueError: continue
                
                item["teacher"] = re.sub(r'[\s·]+$','',item["teacher"]).strip() if item.get("teacher") else None
                item["cabinet"] = re.sub(r'[\s·]+$','',item["cabinet"]).strip() if item.get("cabinet") else None
                item["group"] = re.sub(r'[\s·]+$','',item["group"]).strip() if item.get("group") else None

                raw_lessons.append({
                    "pair_num": item["pair_num"], "start_time": st_time, "end_time": en_time,
                    "subject": item["subject"], "teacher": item["teacher"], "group": item["group"],
                    "cabinet": item["cabinet"], "is_distance": is_dist
                })

    grouped={}
    for les in raw_lessons: grouped.setdefault(les['pair_num'],[]).append(les)
    final=[]
    for base,grp in grouped.items():
        grp.sort(key=lambda x:x['start_time'])
        
        merged = []
        for item in grp:
            match = next((m for m in merged if m['subject'] == item['subject'] and m['start_time'] == item['start_time']), None)
            if match:
                if item.get('teacher') and item['teacher'] != match.get('teacher'):
                    match['teacher'] = f"{match['teacher']} / {item['teacher']}" if match.get('teacher') else item['teacher']
                if item.get('cabinet') and item['cabinet'] != match.get('cabinet'):
                    match['cabinet'] = f"{match['cabinet']} / {item['cabinet']}" if match.get('cabinet') else item['cabinet']
                if item.get('group') and item['group'] != match.get('group'):
                    match['group'] = f"{match['group']} / {item['group']}" if match.get('group') else item['group']
            else:
                merged.append(item)
                
        for i,les in enumerate(merged):
            les['display_num']=str(base) if i==0 else f"{base}.5" if i==1 else f"{base}.75" if i==2 else f"{base}.{i}"
            final.append(les)
            
    final.sort(key=lambda x:(x['pair_num'],x['start_time']))
    return final

async def get_schedule_for_date(target_date, entity, is_teacher=False):
    key = (entity, target_date.strftime("%Y-%m-%d"))
    if key not in SCHEDULE_CACHE:
        lessons = await asyncio.to_thread(fetch_day_data_sync, target_date, entity, is_teacher)
        SCHEDULE_CACHE[key] = lessons
    return SCHEDULE_CACHE[key]

async def update_cache(notify=False):
    global LAST_GLOBAL_UPDATE, IS_UPDATING, BELL_TIMES
    async with UPDATE_LOCK:
        if IS_UPDATING: return False
        IS_UPDATING = True
        logging.info("Глобальное обновление кэша...")
        
        old_cache = SCHEDULE_CACHE.copy()
        new_cache = {}
        
        tasks = []
        keys = []
        
        for group in GROUPS:
            for i in range(-7, 15):
                date = now_samara() + timedelta(days=i)
                key = (group, date.strftime("%Y-%m-%d"))
                keys.append(key)
                tasks.append(asyncio.to_thread(fetch_day_data_sync, date, group, False))
                
        for teach in TEACHERS:
            for i in range(-7, 15):
                date = now_samara() + timedelta(days=i)
                key = (teach, date.strftime("%Y-%m-%d"))
                keys.append(key)
                tasks.append(asyncio.to_thread(fetch_day_data_sync, date, teach, True))
        
        results = await asyncio.gather(*tasks)
        
        BELL_TIMES.clear()
        for key, result in zip(keys, results):
            new_cache[key] = result
            for les in result:
                BELL_TIMES.add(les['start_time'].strftime("%H:%M"))
                BELL_TIMES.add(les['end_time'].strftime("%H:%M"))
            
        SCHEDULE_CACHE.clear()
        SCHEDULE_CACHE.update(new_cache)
        
        LAST_GLOBAL_UPDATE = time.time()
        IS_UPDATING = False

        has_changes = False
        if notify:
            today_str = now_samara().strftime("%Y-%m-%d")
            tomorrow_str = (now_samara() + timedelta(days=1)).strftime("%Y-%m-%d")
            for key in keys:
                if key[1] in [today_str, tomorrow_str]:
                    if old_cache.get(key, []) != new_cache.get(key, []):
                        has_changes = True
                        break
                        
            if has_changes:
                await send_notifications()
                
        return has_changes

async def update_targeted_cache(entities_to_update):
    global LAST_GLOBAL_UPDATE, BELL_TIMES
    
    updated_any = False
    
    for entity, is_teacher, date_str in entities_to_update:
        date_obj = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SAMARA_TZ)
        new_lessons = await asyncio.to_thread(fetch_day_data_sync, date_obj, entity, is_teacher)
        
        key = (entity, date_str)
        old_lessons = SCHEDULE_CACHE.get(key, [])
        
        if old_lessons != new_lessons:
            updated_any = True
            SCHEDULE_CACHE[key] = new_lessons
            for les in new_lessons:
                BELL_TIMES.add(les['start_time'].strftime("%H:%M"))
                BELL_TIMES.add(les['end_time'].strftime("%H:%M"))
                
    if updated_any:
        LAST_GLOBAL_UPDATE = time.time()
        
    return updated_any

async def get_actual_start_date(entity, is_teacher=False):
    today = now_samara()
    lessons = await get_schedule_for_date(today, entity, is_teacher)
    now_time = today.time()
    
    if lessons and any(les['end_time'] > now_time for les in lessons):
        return today
        
    return today + timedelta(days=1)

async def send_notifications():
    logging.info("Рассылка уведомлений об изменениях...")
    for user_id in list(SUBSCRIBERS):
        try:
            if user_id in LAST_NOTIF_MSG:
                try: await bot.delete_message(user_id, LAST_NOTIF_MSG[user_id])
                except: pass
            
            msg = await bot.send_message(user_id, "Появилось новое расписание!\nНажми /start, чтобы посмотреть.", parse_mode="HTML")
            LAST_NOTIF_MSG[user_id] = msg.message_id
            await asyncio.sleep(0.05)
        except Exception:
            pass

async def refresh_active_messages():
    """Перерисовывает все сообщения, которые сейчас открыты у пользователей"""
    for user_id, data in list(ACTIVE_MESSAGES.items()):
        try:
            text, markup = await render_schedule(
                datetime.strptime(data['date_str'], "%Y-%m-%d").replace(tzinfo=SAMARA_TZ),
                data['entity'], data['is_teacher'], user_id=user_id
            )
            await bot.edit_message_text(
                text=text, chat_id=user_id, message_id=data['msg_id'],
                reply_markup=markup, parse_mode="HTML"
            )
        except TelegramBadRequest as e:
            if "message to edit not found" in e.message or "message can't be edited" in e.message:
                try:
                    msg = await bot.send_message(user_id, text, reply_markup=markup, parse_mode="HTML")
                    ACTIVE_MESSAGES[user_id]['msg_id'] = msg.message_id
                    save_state()
                    logging.info(f"Сообщение для {user_id} было старше 48ч. Отправлено новое.")
                except Exception as send_err:
                    logging.error(f"Не удалось отправить новое сообщение: {send_err}")
            elif "message is not modified" in e.message:
                pass
            else:
                logging.error(f"Ошибка при редактировании: {e}")
        except Exception as e:
            logging.error(f"Ошибка при обновлении сообщения {user_id}: {e}")

async def background_scheduler():
    logging.info("Планировщик звонков и ежечасного обновления запущен.")
    await asyncio.sleep(10)
    
    last_updated_hour = -1
    
    while True:
        try:
            now = now_samara()
            current_time_str = now.strftime("%H:%M")
            
            is_bell = current_time_str in BELL_TIMES
            is_new_hour = now.hour != last_updated_hour
            
            if is_bell or is_new_hour:
                logging.info(f"Сработал триггер (звонок: {is_bell}, новый час: {is_new_hour}). Обновляю...")
                
                last_updated_hour = now.hour
                
                unique_targets = set()
                for data in ACTIVE_MESSAGES.values():
                    unique_targets.add((data['entity'], data['is_teacher'], data['date_str']))
                
                has_changes = False
                if unique_targets:
                    has_changes = await update_targeted_cache(unique_targets)
                
                global LAST_GLOBAL_UPDATE
                LAST_GLOBAL_UPDATE = time.time()
                
                if has_changes:
                    await send_notifications()
                
                if ACTIVE_MESSAGES:
                    await refresh_active_messages()
                
                if is_bell:
                    await asyncio.sleep(60)
                else:
                    await asyncio.sleep(30)
            else:
                await asyncio.sleep(15)
        except Exception as e:
            logging.error(f"Ошибка в планировщике: {e}")
            await asyncio.sleep(30)

# --- РЕНДЕР ---
async def render_schedule(target_date, entity, is_teacher=False, user_id=None):
    lessons = await get_schedule_for_date(target_date, entity, is_teacher)
    
    months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
    days = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    date_str = f"{target_date.day} {months[target_date.month-1]} ({days[target_date.weekday()]})"
    
    type_str = "Преподаватель" if is_teacher else "Группа"
    header = f"<b>Расписание на {date_str}</b>\n{type_str}: <b>{entity}</b>\n\n"
    
    if not lessons:
        text = header + "Занятий нет\n\n" 
    else:
        text = header
        now_time = now_samara().time()
        is_today = target_date.date() == now_samara().date()
        is_past_day = target_date.date() < now_samara().date()
        
        for les in lessons:
            ip = is_past_day or (is_today and les['end_time'] <= now_time)
            iw = is_today and les['start_time'] <= now_time < les['end_time']
            
            if iw: status = "●"
            elif ip: status = "×"
            else: status = "○"
            
            time_str = f"<code>{les['start_time'].strftime('%H:%M')} - {les['end_time'].strftime('%H:%M')}</code>"
            
            info_lines = []
            if is_teacher:
                if les.get('group'): 
                    info_lines.append(les[
