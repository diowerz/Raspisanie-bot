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
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.types import CallbackQuery
from aiogram.exceptions import TelegramBadRequest
from icalendar import Calendar
import recurring_ical_events

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# --- НАСТРОЙКИ ---
BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("Переменная BOT_TOKEN не задана!")

BASE_URL = "https://www.pilot-ipek.ru"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
}
PROXY_URL = "socks5h://gzvzPo:ewKq1V@95.181.157.71:8000"
PROXIES = {"http": PROXY_URL, "https": PROXY_URL} if PROXY_URL else None

GROUPS = ["И-26-1", "С-26-1", "И-26-3", "М-26-1", "О-26-1", "Ю-26-2"]
TEACHERS = [
    "Волкова", "Гончаренко", "Ефремова", "Михайлова",
    "Кузнецова", "Перевозчиков", "Рахимьянова", "Созонова",
    "Феденев", "Шахова", "Шкляева", "Шагиева", "Соковикова"
]

SIGNAL_CHAT_ID = int(os.environ.get("SIGNAL_CHAT_ID", -1004361834522))
SAMARA_TZ = ZoneInfo("Europe/Samara")
WEBHOOK_PORT = int(os.environ.get("PORT", 3000))

STANDARD_BELLS = [
    ("1", "08:30 – 10:00"), ("2", "10:10 – 11:40"), ("3", "12:00 – 13:30"),
    ("4", "13:40 – 15:10"), ("5", "15:30 – 17:00"), ("6", "17:10 – 18:40"), ("7", "18:50 – 20:20")
]
SATURDAY_BELLS = [
    ("1", "08:30 – 10:00"), ("2", "10:05 – 11:35"), ("3", "11:55 – 13:25"),
    ("4", "13:30 – 15:00"), ("5", "15:05 – 16:35"), ("6", "16:40 – 18:10")
]

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

SCHEDULE_CACHE = {}
SUBSCRIBERS = set()
LAST_NOTIF_MSGS = {}
ACTIVE_MESSAGES = {}
BELL_TIMES = set()
LAST_GLOBAL_UPDATE = 0
IS_UPDATING = False
UPDATE_LOCK = asyncio.Lock()
USER_SETTINGS = {}

# --- СОХРАНЕНИЕ СОСТОЯНИЯ ---
DATA_DIR = os.getenv('DATA_DIR', '/app/data')
MESSAGES_FILE = os.path.join(DATA_DIR, 'active_messages.json')
SCHEDULE_CACHE_FILE = os.path.join(DATA_DIR, 'schedule_cache.json')
USER_SETTINGS_FILE = os.path.join(DATA_DIR, 'user_settings.json')

def load_state():
    global ACTIVE_MESSAGES, SUBSCRIBERS
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if os.path.exists(MESSAGES_FILE):
            with open(MESSAGES_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                ACTIVE_MESSAGES = {int(k): v for k, v in data.get('messages', {}).items()}
                SUBSCRIBERS = set(data.get('subscribers', []))
    except Exception as e:
        logging.error(f"Ошибка загрузки состояния: {e}")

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
        logging.error(f"Ошибка сохранения состояния: {e}")

def load_user_settings():
    global USER_SETTINGS
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if os.path.exists(USER_SETTINGS_FILE):
            with open(USER_SETTINGS_FILE, 'r', encoding='utf-8') as f:
                USER_SETTINGS = json.load(f)
    except Exception as e:
        logging.error(f"Ошибка загрузки настроек: {e}")

def save_user_settings():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(USER_SETTINGS_FILE, 'w', encoding='utf-8') as f:
            json.dump(USER_SETTINGS, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error(f"Ошибка сохранения настроек: {e}")

def get_user_main_group(user_id: int) -> str:
    return USER_SETTINGS.get(str(user_id), {}).get("main_group", GROUPS[0])

def set_user_main_group(user_id: int, group: str):
    uid = str(user_id)
    if uid not in USER_SETTINGS:
        USER_SETTINGS[uid] = {}
    USER_SETTINGS[uid]["main_group"] = group
    save_user_settings()

def get_user_notif_enabled(user_id: int) -> bool:
    return USER_SETTINGS.get(str(user_id), {}).get("notif_enabled", True)

def set_user_notif_enabled(user_id: int, enabled: bool):
    uid = str(user_id)
    if uid not in USER_SETTINGS:
        USER_SETTINGS[uid] = {}
    USER_SETTINGS[uid]["notif_enabled"] = enabled
    save_user_settings()

def get_user_rofl_mode(user_id: int) -> bool:
    return USER_SETTINGS.get(str(user_id), {}).get("rofl_mode", False)

def set_user_rofl_mode(user_id: int, enabled: bool):
    uid = str(user_id)
    if uid not in USER_SETTINGS:
        USER_SETTINGS[uid] = {}
    USER_SETTINGS[uid]["rofl_mode"] = enabled
    save_user_settings()

def load_schedule_cache():
    global SCHEDULE_CACHE, BELL_TIMES
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if not os.path.exists(SCHEDULE_CACHE_FILE): return
        with open(SCHEDULE_CACHE_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        restored = {}
        for item in data.get('entries', []):
            entity = item['entity']
            date_str = item['date']
            lessons = []
            for lesson in item.get('lessons', []):
                lesson = dict(lesson)
                lesson['start_time'] = datetime.strptime(lesson['start_time'], '%H:%M').time()
                lesson['end_time'] = datetime.strptime(lesson['end_time'], '%H:%M').time()
                lessons.append(lesson)
            restored[(entity, date_str)] = lessons
        SCHEDULE_CACHE = restored
        for lessons in SCHEDULE_CACHE.values():
            for lesson in lessons:
                BELL_TIMES.add(lesson['start_time'].strftime('%H:%M'))
                BELL_TIMES.add(lesson['end_time'].strftime('%H:%M'))
    except Exception as e:
        logging.error(f"Ошибка загрузки кэша: {e}")

def save_schedule_cache():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        entries = []
        for (entity, date_str), lessons in SCHEDULE_CACHE.items():
            serialized = []
            for lesson in lessons:
                item = dict(lesson)
                item['start_time'] = item['start_time'].strftime('%H:%M')
                item['end_time'] = item['end_time'].strftime('%H:%M')
                serialized.append(item)
            entries.append({'entity': entity, 'date': date_str, 'lessons': serialized})
        temp_file = SCHEDULE_CACHE_FILE + '.tmp'
        with open(temp_file, 'w', encoding='utf-8') as f:
            json.dump({'entries': entries}, f, ensure_ascii=False, indent=2)
        os.replace(temp_file, SCHEDULE_CACHE_FILE)
    except Exception as e:
        logging.error(f"Ошибка сохранения кэша: {e}")

# --- РОФЛРЕЖИМ ---
ROFL_REPLACEMENTS = {
    "Прочее": "Прачие",
    "Выберите действие": "Выберити действее",
    "Оставшиеся пары": "Аставшиися пяры",
    "оставшиеся пары": "аставшиися пяры",
    "Весь учебный год": "Весь учыбный год",
    "1 семестр": "1 симестр",
    "2 семестр": "2 симестр",
    "Появилось новое расписание": "Паявилось новае расписане",
    "Изменилось существующее расписание": "Изменилось сущиствующее расписане",
    "Расписание на": "Расписане на",
    "Занятий нет": "Зонятий нет",
    "Преподаватель": "Приподаватель",
    "Группа": "Група",
    "Обновлено:": "Обновлино:",
    "Обновить день": "Обновлить динь",
    "Обновить": "Обновлить",
    "Все преподаватели": "Вси приподы",
    "Все группы": "Вси групи",
    "Оставшиеся": "Аставшиися",
    "Настройки": "Настройке",
    "Уведомления": "Увидомления",
    "Основная группа": "Аснавная група",
    "Рофлрежим": "Рофларежым",
    "К текущему": "К типерешнему",
    "Пред. день": "Прид. динь",
    "След. день": "Слид. динь",
    "Выберите группу": "Выберити групу",
    "Выберите преподавателя": "Выберити припода",
    "Выберите дату": "Выберити дяту",
    "Назад": "Нозад",
    "пара": "пяра",
    "пары": "пяры",
    "пар": "пяр",
    "день": "динь",
    "января": "янворя",
    "февраля": "фивраля",
    "марта": "морта",
    "апреля": "априля",
    "мая": "моя",
    "июня": "йуня",
    "июля": "йуля",
    "августа": "офгуста",
    "сентября": "синтьабря",
    "октября": "актября",
    "ноября": "ноябня",
    "декабря": "дикобря",
    "понедельник": "понидельник",
    "вторник": "фторник",
    "среда": "срида",
    "четверг": "читверг",
    "пятница": "питница",
    "суббота": "субота",
    "воскресенье": "васкрисенье"
}

def rofl_replace(text: str) -> str:
    if not text:
        return text
    result = text
    for old in sorted(ROFL_REPLACEMENTS.keys(), key=len, reverse=True):
        result = result.replace(old, ROFL_REPLACEMENTS[old])
    return result

# --- ВСПОМОГАТЕЛЬНЫЕ ---
def now_samara():
    return datetime.now(SAMARA_TZ)

def _shift_date(d, delta):
    result = d + timedelta(days=delta)
    while result.weekday() == 6:
        result += timedelta(days=delta)
    return result

def _is_class_hours(now):
    wd = now.weekday()
    if wd == 6: return False
    bells = SATURDAY_BELLS if wd == 5 else STANDARD_BELLS
    times = []
    for _, rng in bells:
        for hh, mm in re.findall(r'(\d{1,2}):(\d{2})', rng):
            times.append((int(hh), int(mm)))
    if not times: return False
    cur = (now.hour, now.minute)
    return min(times) <= cur <= max(times)

def _format_changed_dates(dates, is_new=False, rofl=False):
    day_names = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
    months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
    parts = []
    for ds in sorted(set(dates)):
        d = datetime.strptime(ds, "%Y-%m-%d")
        parts.append(f"{day_names[d.weekday()]} {d.day} {months[d.month-1]}")
    dates_str = ", ".join(parts)
    prefix = "Появилось новое расписание: " if is_new else "Изменилось существующее расписание: "
    res = f"{prefix}{dates_str}"
    return rofl_replace(res) if rofl else res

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

def _normalize_subject(s: str) -> str:
    s = s.lower().replace('ё', 'е')
    s = re.sub(r'подгр\.?\s*\d+(?:\s*,\s*\d+)*', '', s)
    s = s.split(' · ')[0]
    s = re.sub(r'[^a-zа-я0-9 ]', '', s)
    return re.sub(r'\s+', ' ', s).strip()

def fetch_day_data_sync(d, entity, is_teacher=False):
    date_str = d.strftime("%Y-%m-%d")
    url = f"{BASE_URL}/rasp/?m=teacher&d={date_str}&q={quote(entity)}" if is_teacher else f"{BASE_URL}/rasp/?d={date_str}"
    try:
        r = requests.get(url, headers=HEADERS, timeout=15, proxies=PROXIES, verify=False)
        r.encoding = "utf-8"
        if r.status_code in (403, 429) or r.status_code >= 500: return None
    except Exception as e:
        logging.error(f"Network error: {e}")
        return None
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
            for item in slot_items:
                item["pair_num"] = base_pair_num
                if not item.get("start"): item["start"] = slot_start
                if not item.get("end"): item["end"] = slot_end
                if item["start"] == item["end"]: item["start"] = slot_start; item["end"] = slot_end

                subj_low = (item.get("subject") or "").lower()
                is_event = ("разговоры о важном" in subj_low) or ("час общения" in subj_low)
                if is_event:
                    item["pair_num"] = 0
                    if item["start"] in ("08:00", "08:30"):
                        item["start"] = "08:00"
                        item["end"] = "08:30"
                    item["is_event"] = True
                else:
                    item["is_event"] = False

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
                    "cabinet": item["cabinet"], "is_distance": is_dist,
                    "is_event": item.get("is_event", False)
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

# --- ПАРСЕР ОСТАВШИХСЯ ПАР ---
def _fetch_plan_stats_html(group: str, period: str):
    """Парсит HTML-таблицу v=subjects для получения плановых часов/остатков."""
    p = period if period in ("s1", "s2") else "year"
    urls = [
        f"{BASE_URL}/rasp/?m=group&sel={quote(group)}&v=subjects&p={p}",
        f"{BASE_URL}/rasp/?sel={quote(group)}&v=subjects&p={p}",
        f"{BASE_URL}/rasp/?m=group&sel={quote(group)}&v=subjects",
    ]
    for url in urls:
        try:
            r = requests.get(url, headers=HEADERS, timeout=20, proxies=PROXIES, verify=False)
            r.encoding = "utf-8"
            if r.status_code != 200: continue
            if "Часы предмета" not in r.text: continue
            soup = BeautifulSoup(r.text, "html.parser")
            stats = {}
            for tag in soup.find_all(True):
                txt = tag.get_text("\n", strip=True)
                if "Часы предмета" not in txt or txt.count("Часы предмета") != 1:
                    continue
                low = txt.lower()
                if not ("осталось" in low or "план" in low or "впереди" in low):
                    continue
                lines = [l.strip() for l in txt.split("\n") if l.strip()]
                idx = next((i for i, l in enumerate(lines) if "Часы предмета" in l), -1)
                if idx < 0: continue
                subject = None
                subgroup = ""
                for j in range(idx - 1, -1, -1):
                    cand = lines[j]
                    if re.fullmatch(r'[А-ЯA-Zа-яa-z]{1,4}-\d{2}-\d', cand):
                        continue
                    if cand.lower().startswith("подгр"):
                        subgroup = cand
                        continue
                    if cand.lower() in ("пары", "события", "предмет"):
                        continue
                    subject = cand
                    break
                if not subject: continue
                m = re.search(r'(\d+)\s*пар\s*·\s*(\d+)\s*ч\s*из\s*(\d+)', txt)
                passed_pairs = passed_hours = plan_hours = None
                if m:
                    passed_pairs = int(m.group(1))
                    passed_hours = int(m.group(2))
                    plan_hours = int(m.group(3))
                left_pairs = left_hours = None
                ml = re.search(r'осталось\s*(\d+)\s*ч(?:\s*·\s*(\d+)\s*пар)?', txt, re.I)
                if ml:
                    left_hours = int(ml.group(1))
                    if ml.group(2):
                        left_pairs = int(ml.group(2))
                elif "план выполнен" in low:
                    left_pairs = 0
                    left_hours = 0
                ahead = None
                ma = re.search(r'впереди\s*(\d+|—)', txt, re.I)
                if ma:
                    ahead = int(ma.group(1)) if ma.group(1).isdigit() else 0
                key = _normalize_subject(subject)
                stats[key] = {
                    'subject': subject,
                    'subgroup': subgroup,
                    'passed_pairs': passed_pairs,
                    'passed_hours': passed_hours,
                    'plan_hours': plan_hours,
                    'left_pairs': left_pairs,
                    'left_hours': left_hours,
                    'ahead_pairs': ahead,
                }
            if stats:
                return stats
        except Exception as e:
            logging.error(f"HTML stats error: {e}")
    return {}

def fetch_subject_stats_sync(group: str, period: str = "s1"):
    """Возвращает список предметов с количеством пар и датами (для кликабельности)."""
    now = now_samara()
    acad_start_year = now.year if now.month >= 8 else now.year - 1
    if period == "s1":
        start_dt = datetime(acad_start_year, 9, 1, tzinfo=SAMARA_TZ)
        end_dt = datetime(acad_start_year + 1, 1, 31, 23, 59, tzinfo=SAMARA_TZ)
    elif period == "s2":
        start_dt = datetime(acad_start_year + 1, 2, 1, tzinfo=SAMARA_TZ)
        end_dt = datetime(acad_start_year + 1, 7, 31, 23, 59, tzinfo=SAMARA_TZ)
    else:
        start_dt = datetime(acad_start_year, 9, 1, tzinfo=SAMARA_TZ)
        end_dt = datetime(acad_start_year + 1, 7, 31, 23, 59, tzinfo=SAMARA_TZ)

    url = f"{BASE_URL}/rasp/cal/group/{quote(group)}.ics"
    try:
        r = requests.get(url, headers=HEADERS, timeout=20, proxies=PROXIES, verify=False)
        if r.status_code != 200:
            logging.error(f"ICS fetch error: status {r.status_code}")
            return []
        cal = Calendar.from_ical(r.content)
        expanded = recurring_ical_events.of(cal).between(start_dt, end_dt)
    except Exception as e:
        logging.error(f"ICS parse/expand error: {e}")
        return []

    subjects = {}
    for ev in expanded:
        summary = str(ev.get('SUMMARY', '')).strip()
        if not summary: continue
        base = summary.split(" · ")[0].strip()
        low = base.lower()
        if "разговоры о важном" in low or "час общения" in low:
            continue
        dtstart = ev.get('DTSTART')
        if not dtstart: continue
        dt = dtstart.dt
        if isinstance(dt, datetime):
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=SAMARA_TZ)
        else:
            dt = datetime.combine(dt, datetime.min.time(), tzinfo=SAMARA_TZ)
        key = _normalize_subject(base)
        if key not in subjects:
            subjects[key] = {'subject': base, 'events': []}
        subjects[key]['events'].append(dt)

    html_stats = _fetch_plan_stats_html(group, period)
    result = []
    for key, data in subjects.items():
        events = sorted(data['events'])
        # уникальные даты (один день = одна пара), плюс сохраняем первую дату
        uniq_dates = {}
        for dt in events:
            uniq_dates[dt.date()] = dt
        dates_sorted = sorted(uniq_dates.keys())
        total_pairs = len(dates_sorted)
        if total_pairs == 0: continue
        # пройдено: даты, которые уже прошли (по дате)
        today = now.date()
        passed_pairs = sum(1 for d in dates_sorted if d < today)
        left_pairs = total_pairs - passed_pairs
        item = {
            'subject': data['subject'],
            'subgroup': '',
            'dates': dates_sorted,
            'total_pairs': total_pairs,
            'passed_pairs': passed_pairs,
            'passed_hours': passed_pairs * 2,
            'plan_hours': None,
            'left_pairs': left_pairs,
            'left_hours': left_pairs * 2,
            'ahead_pairs': left_pairs,
        }
        hs = html_stats.get(key)
        if hs:
            item.update({
                'subject': hs['subject'],
                'subgroup': hs['subgroup'],
                'passed_pairs': hs['passed_pairs'] if hs['passed_pairs'] is not None else item['passed_pairs'],
                'passed_hours': hs['passed_hours'] if hs['passed_hours'] is not None else item['passed_hours'],
                'plan_hours': hs['plan_hours'],
                'left_pairs': hs['left_pairs'] if hs['left_pairs'] is not None else item['left_pairs'],
                'left_hours': hs['left_hours'] if hs['left_hours'] is not None else item['left_hours'],
                'ahead_pairs': hs['ahead_pairs'] if hs['ahead_pairs'] is not None else item['ahead_pairs'],
            })
        result.append(item)

    # если HTML дал предметы, которых нет в ICS (маловероятно), добавим их без дат
    for key, hs in html_stats.items():
        if key not in subjects:
            result.append({
                'subject': hs['subject'],
                'subgroup': hs['subgroup'],
                'dates': [],
                'total_pairs': 0,
                'passed_pairs': hs['passed_pairs'] or 0,
                'passed_hours': hs['passed_hours'] or 0,
                'plan_hours': hs['plan_hours'],
                'left_pairs': hs['left_pairs'] or 0,
                'left_hours': hs['left_hours'] or 0,
                'ahead_pairs': hs['ahead_pairs'] or 0,
            })
    result.sort(key=lambda x: x['subject'])
    return result

def compare_lessons(old_lessons, new_lessons):
    def signature(lessons):
        result = []
        for lesson in lessons:
            start = lesson.get('start_time')
            end = lesson.get('end_time')
            result.append((
                str(lesson.get('pair_num', '')),
                start.strftime('%H:%M') if hasattr(start, 'strftime') else str(start or ''),
                end.strftime('%H:%M') if hasattr(end, 'strftime') else str(end or ''),
                (lesson.get('subject') or '').strip(),
                (lesson.get('teacher') or '').strip(),
                (lesson.get('cabinet') or '').strip(),
                (lesson.get('group') or '').strip(),
                bool(lesson.get('is_distance')),
            ))
        return sorted(result)
    return signature(old_lessons) == signature(new_lessons)

async def get_schedule_for_date(target_date, entity, is_teacher=False):
    global BELL_TIMES
    key = (entity, target_date.strftime("%Y-%m-%d"))
    if key not in SCHEDULE_CACHE:
        lessons = await asyncio.to_thread(fetch_day_data_sync, target_date, entity, is_teacher)
        if lessons is not None:
            SCHEDULE_CACHE[key] = lessons
            for les in lessons:
                BELL_TIMES.add(les['start_time'].strftime("%H:%M"))
                BELL_TIMES.add(les['end_time'].strftime("%H:%M"))
            save_schedule_cache()
        else:
            return []
    return SCHEDULE_CACHE.get(key, [])

async def update_cache(notify=False, user_id=None):
    global LAST_GLOBAL_UPDATE, IS_UPDATING, BELL_TIMES
    async with UPDATE_LOCK:
        if IS_UPDATING: return {}, {}
        IS_UPDATING = True

        if user_id:
            target_groups = [get_user_main_group(user_id)]
        else:
            target_groups = list(set([GROUPS[0]] + [get_user_main_group(uid) for uid in SUBSCRIBERS]))

        old_cache = SCHEDULE_CACHE.copy()
        checked_any = False

        sem = asyncio.Semaphore(8)
        async def fetch_one(g, date_obj, key):
            async with sem:
                res = await asyncio.to_thread(fetch_day_data_sync, date_obj, g, False)
            return key, res

        tasks = []
        for mg in target_groups:
            for i in range(0, 4):
                date = now_samara() + timedelta(days=i)
                key = (mg, date.strftime("%Y-%m-%d"))
                tasks.append(fetch_one(mg, date, key))

        results = await asyncio.gather(*tasks)
        group_new = {}
        group_changed = {}

        for key, result in results:
            if result is None: continue
            checked_any = True
            g = key[0]
            ds = key[1]
            group_new.setdefault(g, [])
            group_changed.setdefault(g, [])

            old_val = old_cache.get(key)
            if notify:
                if result:
                    if not old_val:
                        group_new[g].append(ds)
                    elif not compare_lessons(old_val, result):
                        group_changed[g].append(ds)
                elif old_val:
                    group_changed[g].append(ds)

            SCHEDULE_CACHE[key] = result
            for les in result:
                BELL_TIMES.add(les['start_time'].strftime("%H:%M"))
                BELL_TIMES.add(les['end_time'].strftime("%H:%M"))

        save_schedule_cache()
        if checked_any: LAST_GLOBAL_UPDATE = time.time()
        IS_UPDATING = False

        if notify:
            for g in target_groups:
                nd = group_new.get(g, [])
                cd = group_changed.get(g, [])
                if nd or cd:
                    await send_notifications(nd, cd, target_group=g)
        return group_new, group_changed

async def update_targeted_cache(entities_to_update, user_id=None):
    global LAST_GLOBAL_UPDATE, BELL_TIMES
    checked_any = False
    for entity, is_teacher, date_str in entities_to_update:
        date_obj = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SAMARA_TZ)
        new_lessons = await asyncio.to_thread(fetch_day_data_sync, date_obj, entity, is_teacher)
        if new_lessons is None: continue
        checked_any = True
        key = (entity, date_str)
        SCHEDULE_CACHE[key] = new_lessons
        for les in new_lessons:
            BELL_TIMES.add(les['start_time'].strftime("%H:%M"))
            BELL_TIMES.add(les['end_time'].strftime("%H:%M"))
    save_schedule_cache()
    if checked_any: LAST_GLOBAL_UPDATE = time.time()
    return [], []

async def get_actual_start_date(entity, is_teacher=False):
    today = now_samara().replace(hour=0, minute=0, second=0, microsecond=0)
    now_time = now_samara().time()
    for i in range(4):
        check_date = today + timedelta(days=i)
        key = (entity, check_date.strftime("%Y-%m-%d"))
        lessons = SCHEDULE_CACHE.get(key, [])
        if not lessons: continue
        if i == 0:
            if any(les['end_time'] > now_time for les in lessons):
                return check_date
            continue
        return check_date
    return today

async def send_notifications(new_dates, changed_dates, target_group=None):
    if not new_dates and not changed_dates: return
    for user_id in list(SUBSCRIBERS):
        if not get_user_notif_enabled(user_id): continue
        if target_group and get_user_main_group(user_id) != target_group: continue
        rofl = get_user_rofl_mode(user_id)
        messages = []
        if new_dates: messages.append(_format_changed_dates(new_dates, is_new=True, rofl=rofl))
        if changed_dates: messages.append(_format_changed_dates(changed_dates, is_new=False, rofl=rofl))
        text = "\n".join(messages)
        try:
            if str(user_id) in LAST_NOTIF_MSGS:
                for msg_id in LAST_NOTIF_MSGS[str(user_id)]:
                    try: await bot.delete_message(user_id, msg_id)
                    except: pass
                LAST_NOTIF_MSGS.pop(str(user_id), None)
            msg = await bot.send_message(user_id, text)
            LAST_NOTIF_MSGS[str(user_id)] = [msg.message_id]
            await asyncio.sleep(0.05)
        except Exception:
            pass

async def refresh_active_messages():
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
                except: pass
            elif "message is not modified" in e.message: pass
            else: logging.error(f"Ошибка редактирования: {e}")
        except Exception as e:
            logging.error(f"Ошибка обновления сообщения {user_id}: {e}")

async def background_scheduler():
    await asyncio.sleep(10)
    last_updated_hour = -1
    while True:
        try:
            now = now_samara()
            current_time_str = now.strftime("%H:%M")
            is_bell = current_time_str in BELL_TIMES
            is_new_hour = now.hour != last_updated_hour
            in_class = _is_class_hours(now)
            should_update = is_bell or (is_new_hour and not in_class)
            if should_update:
                last_updated_hour = now.hour
                unique_targets = set()
                for data in ACTIVE_MESSAGES.values():
                    unique_targets.add((data['entity'], data['is_teacher'], data['date_str']))
                if unique_targets:
                    await update_targeted_cache(unique_targets)
                if ACTIVE_MESSAGES:
                    await refresh_active_messages()
                await asyncio.sleep(60 if is_bell else 30)
            else:
                await asyncio.sleep(15)
        except Exception as e:
            logging.error(f"Ошибка планировщика: {e}")
            await asyncio.sleep(30)

async def handle_webhook(request):
    try:
        await update_cache(notify=True)
        if ACTIVE_MESSAGES: await refresh_active_messages()
        return web.Response(text="OK")
    except Exception as e:
        logging.error(f"Ошибка вебхука: {e}")
        return web.Response(text=f"Error: {e}", status=500)

# --- РЕНДЕР ---
async def render_schedule(target_date, entity, is_teacher=False, user_id=None):
    lessons = await get_schedule_for_date(target_date, entity, is_teacher)
    months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
    days = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    date_str = f"{target_date.day} {months[target_date.month-1]} ({days[target_date.weekday()]})"
    type_str = "Преподаватель" if is_teacher else "Группа"
    header = f"<b>Расписание на {date_str}</b>\n{type_str}: <b>{entity}</b>\n\n"

    rofl = get_user_rofl_mode(user_id) if user_id else False
    if rofl:
        header = rofl_replace(header)

    if not lessons:
        text = header + ("Зонятий нет\n\n" if rofl else "Занятий нет\n\n")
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
                if les.get('group'): info_lines.append(les['group'])
            else:
                if les.get('teacher'): info_lines.append(les['teacher'])
            if les.get('is_distance'):
                info_lines.append("дистанционно")
            elif les.get('cabinet'):
                info_lines.append(fmt_cabinet(les['cabinet']))

            info_str = "\n".join([f"<i>{x}</i>" for x in info_lines if x])

            pair_label = f"{les['display_num']} пара"
            if rofl:
                pair_label = rofl_replace(pair_label)

            text += f"{status} <b>{pair_label}</b> | {time_str}\n"
            text += f"<blockquote><b>{les['subject']}</b>\n{info_str}</blockquote>\n\n"

    if LAST_GLOBAL_UPDATE:
        update_time = datetime.fromtimestamp(LAST_GLOBAL_UPDATE, SAMARA_TZ).strftime('%H:%M:%S')
        upd_label = "Обновлено:" if not rofl else rofl_replace("Обновлено:")
        text += f"<i>{upd_label} <code>{update_time}</code></i>"

    builder = InlineKeyboardBuilder()
    main_group = get_user_main_group(user_id) if user_id else GROUPS[0]
    entity_encoded = f"t:{entity}" if is_teacher else f"g:{entity}"

    def B(txt):
        return rofl_replace(txt) if rofl else txt

    mg_text = f"[ {main_group} ]" if (main_group == entity and not is_teacher) else main_group
    builder.row(types.InlineKeyboardButton(text=mg_text, callback_data=f"grp:{main_group}"))
    builder.row(
        types.InlineKeyboardButton(text=B("Прочее"), callback_data=f"more:{entity_encoded}"),
        types.InlineKeyboardButton(text=B("Настройки"), callback_data=f"settings:{entity_encoded}")
    )

    prev_date = _shift_date(target_date, -1).strftime("%Y-%m-%d")
    next_date = _shift_date(target_date, 1).strftime("%Y-%m-%d")

    builder.row(
        types.InlineKeyboardButton(text=B("« Пред. день"), callback_data=f"date:{prev_date}:{entity_encoded}"),
        types.InlineKeyboardButton(text=B("Выбрать дату"), callback_data=f"cal:{target_date.year}:{target_date.month}:{entity_encoded}"),
        types.InlineKeyboardButton(text=B("След. день »"), callback_data=f"date:{next_date}:{entity_encoded}")
    )

    builder.row(
        types.InlineKeyboardButton(text=B("К текущему"), callback_data=f"actual:{entity_encoded}"),
        types.InlineKeyboardButton(text=B("Обновить"), callback_data=f"refresh:{entity_encoded}"),
        types.InlineKeyboardButton(text=B("Обновить день"), callback_data=f"refresh_day:{target_date.strftime('%Y-%m-%d')}:{entity_encoded}")
    )

    return text, builder.as_markup()

async def render_more_menu(user_id, entity_encoded):
    rofl = get_user_rofl_mode(user_id)
    def B(txt):
        return rofl_replace(txt) if rofl else txt
    kb = InlineKeyboardBuilder()
    kb.row(types.InlineKeyboardButton(text=B("Все группы"), callback_data="list_grp"))
    kb.row(types.InlineKeyboardButton(text=B("Все преподаватели"), callback_data="list_teach"))
    kb.row(types.InlineKeyboardButton(text=B("Оставшиеся пары"), callback_data=f"rem_menu:{entity_encoded}"))
    kb.row(types.InlineKeyboardButton(text=B("Назад"), callback_data=f"actual:{entity_encoded}"))
    text = f"<b>{B('Прочее')}</b>\n\n{B('Выберите действие:')}"
    return text, kb.as_markup()

async def render_settings(user_id, entity_encoded):
    current_group = get_user_main_group(user_id)
    notif_enabled = get_user_notif_enabled(user_id)
    rofl_enabled = get_user_rofl_mode(user_id)
    kb = InlineKeyboardBuilder()
    def B(txt):
        return rofl_replace(txt) if rofl_enabled else txt
    kb.row(types.InlineKeyboardButton(text=B("— Основная группа —"), callback_data="ignore"))
    for g in GROUPS:
        btn_text = f"[ {g} ]" if g == current_group else g
        kb.row(types.InlineKeyboardButton(text=btn_text, callback_data=f"set_group:{g}:{entity_encoded}"))
    kb.row(types.InlineKeyboardButton(text=B("— Уведомления —"), callback_data="ignore"))
    notif_text = B("Уведомления: [Вкл]") if notif_enabled else B("Уведомления: [Выкл]")
    kb.row(types.InlineKeyboardButton(text=notif_text, callback_data=f"toggle_notif:{entity_encoded}"))
    rofl_text = B("Рофлрежим: [Вкл]") if rofl_enabled else B("Рофлрежим: [Выкл]")
    kb.row(types.InlineKeyboardButton(text=rofl_text, callback_data=f"toggle_rofl:{entity_encoded}"))
    kb.row(types.InlineKeyboardButton(text=B("Назад"), callback_data=f"back_settings:{entity_encoded}"))
    text = (
        f"<b>{B('Настройки')}</b>\n\n"
        f"{B('Основная группа')}: <b>{current_group}</b>\n"
        f"{B('Уведомления')}: {'включены' if notif_enabled else 'выключены'}\n"
        f"{B('Рофлрежим')}: {'включен' if rofl_enabled else 'выключен'}\n\n"
        f"{B('Выберите группу для расписания и уведомлений:')}"
    )
    return text, kb.as_markup()

async def render_calendar(year, month, entity_encoded):
    kb = InlineKeyboardBuilder()
    pm = month - 1 if month > 1 else 12
    py = year if month > 1 else year - 1
    nm = month + 1 if month < 12 else 1
    ny = year if month < 12 else year + 1
    kb.row(
        types.InlineKeyboardButton(text="<", callback_data=f"cal:{py}:{pm}:{entity_encoded}"),
        types.InlineKeyboardButton(text=f"{calendar.month_name[month]} {year}", callback_data="ignore"),
        types.InlineKeyboardButton(text=">", callback_data=f"cal:{ny}:{nm}:{entity_encoded}")
    )
    kb.row(*[types.InlineKeyboardButton(text=d, callback_data="ignore") for d in ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]])
    month_days = calendar.monthcalendar(year, month)
    for week in month_days:
        row = []
        for day in week:
            if day == 0:
                row.append(types.InlineKeyboardButton(text=" ", callback_data="ignore"))
            else:
                date_str = f"{year}-{month:02d}-{day:02d}"
                row.append(types.InlineKeyboardButton(text=str(day), callback_data=f"date:{date_str}:{entity_encoded}"))
        kb.row(*row)
    kb.row(types.InlineKeyboardButton(text="Назад", callback_data=f"date:{now_samara().strftime('%Y-%m-%d')}:{entity_encoded}"))
    return f"<b>Выберите дату</b>", kb.as_markup()

async def render_list_menu(entities, type_prefix, is_teacher):
    kb = InlineKeyboardBuilder()
    for e in entities:
        kb.row(types.InlineKeyboardButton(text=e, callback_data=f"{type_prefix}:{e}"))
    entity_encoded = f"t:{TEACHERS[0]}" if is_teacher else f"g:{GROUPS[0]}"
    kb.row(types.InlineKeyboardButton(text="Назад", callback_data=f"date:{now_samara().strftime('%Y-%m-%d')}:{entity_encoded}"))
    title = "Выберите преподавателя" if is_teacher else "Выберите группу"
    return f"<b>{title}</b>", kb.as_markup()

# --- ХЕНДЛЕРЫ ---
@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    user_id = message.from_user.id
    SUBSCRIBERS.add(user_id)
    main_group = get_user_main_group(user_id)
    actual_date = await get_actual_start_date(main_group, False)
    text, markup = await render_schedule(actual_date, main_group, False, user_id=user_id)
    msg = await message.answer(text, reply_markup=markup, parse_mode="HTML")
    ACTIVE_MESSAGES[user_id] = {'msg_id': msg.message_id, 'entity': main_group, 'is_teacher': False, 'date_str': actual_date.strftime("%Y-%m-%d")}
    save_state()

@dp.message(Command("settings"))
async def cmd_settings(message: types.Message):
    user_id = message.from_user.id
    main_group = get_user_main_group(user_id)
    text, markup = await render_settings(user_id, f"g:{main_group}")
    await message.answer(text, reply_markup=markup, parse_mode="HTML")

@dp.message(Command("raspupdate"))
async def cmd_raspupdate(message: types.Message):
    global IS_UPDATING
    if IS_UPDATING:
        await message.reply("Обновление уже идет...")
        return
    await message.reply("Запускаю глобальное обновление...")
    await update_cache(notify=False, user_id=message.from_user.id)
    if ACTIVE_MESSAGES: await refresh_active_messages()

@dp.message(F.chat.id == SIGNAL_CHAT_ID, F.text.contains("#ipek_update"))
async def handle_signal(message: types.Message):
    global IS_UPDATING
    if IS_UPDATING: return
    await update_cache(notify=False)
    if ACTIVE_MESSAGES: await refresh_active_messages()

@dp.callback_query(F.data == "ignore")
async def ignore_cb(call: CallbackQuery):
    await call.answer()

@dp.callback_query(F.data.startswith("more:"))
async def handle_more_menu(call: CallbackQuery):
    entity_encoded = call.data.split(":", 1)[1]
    text, markup = await render_more_menu(call.from_user.id, entity_encoded)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data.startswith("grp:"))
async def handle_group_select(call: CallbackQuery):
    group = call.data.split(":")[1]
    today = now_samara()
    text, markup = await render_schedule(today, group, False, user_id=call.from_user.id)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    ACTIVE_MESSAGES[call.from_user.id] = {'msg_id': call.message.message_id, 'entity': group, 'is_teacher': False, 'date_str': today.strftime("%Y-%m-%d")}
    save_state()
    await call.answer()

@dp.callback_query(F.data.startswith("teach:"))
async def handle_teach_select(call: CallbackQuery):
    teach = call.data.split(":")[1]
    today = now_samara()
    text, markup = await render_schedule(today, teach, True, user_id=call.from_user.id)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    ACTIVE_MESSAGES[call.from_user.id] = {'msg_id': call.message.message_id, 'entity': teach, 'is_teacher': True, 'date_str': today.strftime("%Y-%m-%d")}
    save_state()
    await call.answer()

@dp.callback_query(F.data.startswith("date:"))
async def handle_date_select(call: CallbackQuery):
    _, date_str, entity_encoded = call.data.split(":", 2)
    target_date = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SAMARA_TZ)
    is_teacher = entity_encoded.startswith("t:")
    entity = entity_encoded.split(":", 1)[1]
    text, markup = await render_schedule(target_date, entity, is_teacher, user_id=call.from_user.id)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    ACTIVE_MESSAGES[call.from_user.id] = {'msg_id': call.message.message_id, 'entity': entity, 'is_teacher': is_teacher, 'date_str': date_str}
    save_state()
    await call.answer()

@dp.callback_query(F.data.startswith("actual:"))
async def handle_actual_date(call: CallbackQuery):
    user_id = call.from_user.id
    main_group = get_user_main_group(user_id)
    actual_date = await get_actual_start_date(main_group, False)
    text, markup = await render_schedule(actual_date, main_group, False, user_id=user_id)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    ACTIVE_MESSAGES[user_id] = {'msg_id': call.message.message_id, 'entity': main_group, 'is_teacher': False, 'date_str': actual_date.strftime("%Y-%m-%d")}
    save_state()
    await call.answer()

@dp.callback_query(F.data.startswith("cal:"))
async def handle_calendar(call: CallbackQuery):
    _, year, month, entity_encoded = call.data.split(":", 3)
    text, markup = await render_calendar(int(year), int(month), entity_encoded)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data == "list_grp")
async def handle_list_grp(call: CallbackQuery):
    text, markup = await render_list_menu(GROUPS, "grp", False)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data == "list_teach")
async def handle_list_teach(call: CallbackQuery):
    text, markup = await render_list_menu(TEACHERS, "teach", True)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data.startswith("refresh:"))
async def handle_refresh(call: CallbackQuery):
    global LAST_GLOBAL_UPDATE, IS_UPDATING
    if IS_UPDATING:
        await call.answer("Обновление уже идет...", show_alert=True)
        return
    entity_encoded = call.data.split(":", 1)[1]
    if time.time() - LAST_GLOBAL_UPDATE < 300:
        wait_mins = int((300 - (time.time() - LAST_GLOBAL_UPDATE)) / 60) + 1
        text = f"<b>Подтверждение</b>\n\nКэш обновлялся недавно (осталось ждать {wait_mins} мин.).\nТочно обновить данные с сайта?"
        kb = InlineKeyboardBuilder()
        kb.row(types.InlineKeyboardButton(text="Да, обновить", callback_data=f"confirm:{entity_encoded}"),
               types.InlineKeyboardButton(text="Отмена", callback_data=f"cancel:{entity_encoded}"))
        await call.message.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML")
        await call.answer()
        return
    await call.answer("Запускаю глобальное обновление...")
    await update_cache(notify=False, user_id=call.from_user.id)
    LAST_GLOBAL_UPDATE = time.time()
    if ACTIVE_MESSAGES: await refresh_active_messages()

@dp.callback_query(F.data.startswith("confirm:"))
async def handle_confirm_refresh(call: CallbackQuery):
    global LAST_GLOBAL_UPDATE
    await call.answer("Обновляю данные...")
    await update_cache(notify=False, user_id=call.from_user.id)
    LAST_GLOBAL_UPDATE = time.time()
    if ACTIVE_MESSAGES: await refresh_active_messages()

@dp.callback_query(F.data.startswith("refresh_day:"))
async def handle_refresh_day(call: CallbackQuery):
    global LAST_GLOBAL_UPDATE, IS_UPDATING
    if IS_UPDATING:
        await call.answer("Обновление уже идет...", show_alert=True)
        return
    parts = call.data.split(":", 2)
    date_str = parts[1]
    entity_encoded = parts[2]
    is_teacher = entity_encoded.startswith("t:")
    entity = entity_encoded.split(":", 1)[1]
    if time.time() - LAST_GLOBAL_UPDATE < 300:
        wait_mins = int((300 - (time.time() - LAST_GLOBAL_UPDATE)) / 60) + 1
        text = f"<b>Подтверждение</b>\n\nКэш обновлялся недавно (осталось ждать {wait_mins} мин.).\nТочно обновить данные с сайта?"
        kb = InlineKeyboardBuilder()
        kb.row(types.InlineKeyboardButton(text="Да, обновить", callback_data=f"confirm_day:{date_str}:{entity_encoded}"),
               types.InlineKeyboardButton(text="Отмена", callback_data=f"cancel:{date_str}:{entity_encoded}"))
        await call.message.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML")
        await call.answer()
        return
    await call.answer("Обновляю выбранный день...")
    await update_targeted_cache([(entity, is_teacher, date_str)], user_id=call.from_user.id)
    LAST_GLOBAL_UPDATE = time.time()
    target_date = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SAMARA_TZ)
    text, markup = await render_schedule(target_date, entity, is_teacher, user_id=call.from_user.id)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    ACTIVE_MESSAGES[call.from_user.id] = {'msg_id': call.message.message_id, 'entity': entity, 'is_teacher': is_teacher, 'date_str': date_str}
    save_state()

@dp.callback_query(F.data.startswith("confirm_day:"))
async def handle_confirm_day(call: CallbackQuery):
    global LAST_GLOBAL_UPDATE
    parts = call.data.split(":", 2)
    date_str = parts[1]
    entity_encoded = parts[2]
    is_teacher = entity_encoded.startswith("t:")
    entity = entity_encoded.split(":", 1)[1]
    await call.answer("Обновляю выбранный день...")
    await update_targeted_cache([(entity, is_teacher, date_str)], user_id=call.from_user.id)
    LAST_GLOBAL_UPDATE = time.time()
    target_date = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SAMARA_TZ)
    text, markup = await render_schedule(target_date, entity, is_teacher, user_id=call.from_user.id)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    ACTIVE_MESSAGES[call.from_user.id] = {'msg_id': call.message.message_id, 'entity': entity, 'is_teacher': is_teacher, 'date_str': date_str}
    save_state()

@dp.callback_query(F.data.startswith("cancel:"))
async def handle_cancel_refresh(call: CallbackQuery):
    parts = call.data.split(":", 2)
    date_str = parts[1]
    entity_encoded = parts[2]
    is_teacher = entity_encoded.startswith("t:")
    entity = entity_encoded.split(":", 1)[1]
    target_date = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SAMARA_TZ)
    text, markup = await render_schedule(target_date, entity, is_teacher, user_id=call.from_user.id)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    await call.answer("Отменено")

@dp.callback_query(F.data.startswith("settings:"))
async def handle_settings(call: CallbackQuery):
    entity_encoded = call.data.split(":", 1)[1]
    text, markup = await render_settings(call.from_user.id, entity_encoded)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data.startswith("set_group:"))
async def handle_set_group(call: CallbackQuery):
    _, group, entity_encoded = call.data.split(":", 2)
    set_user_main_group(call.from_user.id, group)
    await call.answer(f"Основная группа: {group}", show_alert=True)
    text, markup = await render_settings(call.from_user.id, entity_encoded)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")

@dp.callback_query(F.data.startswith("toggle_notif:"))
async def handle_toggle_notif_settings(call: CallbackQuery):
    user_id = call.from_user.id
    entity_encoded = call.data.split(":", 1)[1]
    current = get_user_notif_enabled(user_id)
    set_user_notif_enabled(user_id, not current)
    new_state = "включены" if not current else "выключены"
    await call.answer(f"Уведомления {new_state}", show_alert=True)
    text, markup = await render_settings(user_id, entity_encoded)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")

@dp.callback_query(F.data.startswith("toggle_rofl:"))
async def handle_toggle_rofl(call: CallbackQuery):
    user_id = call.from_user.id
    entity_encoded = call.data.split(":", 1)[1]
    current = get_user_rofl_mode(user_id)
    set_user_rofl_mode(user_id, not current)
    await call.answer("Рофлрежим переключен", show_alert=True)
    text, markup = await render_settings(user_id, entity_encoded)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")

@dp.callback_query(F.data.startswith("back_settings:"))
async def handle_back_settings(call: CallbackQuery):
    entity_encoded = call.data.split(":", 1)[1]
    is_teacher = entity_encoded.startswith("t:")
    entity = entity_encoded.split(":", 1)[1]
    today = now_samara()
    text, markup = await render_schedule(today, entity, is_teacher, user_id=call.from_user.id)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    ACTIVE_MESSAGES[call.from_user.id] = {'msg_id': call.message.message_id, 'entity': entity, 'is_teacher': is_teacher, 'date_str': today.strftime("%Y-%m-%d")}
    save_state()
    await call.answer()

@dp.callback_query(F.data.startswith("toggle:"))
async def handle_toggle_notif(call: CallbackQuery):
    entity_encoded = call.data.split(":", 2)[2]
    text, markup = await render_settings(call.from_user.id, entity_encoded)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    await call.answer("Уведомления теперь в настройках")

# --- ОСТАВШИЕСЯ ПАРЫ ---
PERIOD_NAMES = {"s1": "1 семестр", "s2": "2 семестр", "year": "Весь учебный год"}

@dp.callback_query(F.data.startswith("rem_menu:"))
async def handle_rem_menu(call: CallbackQuery):
    default_group = call.data.split(":", 1)[1]
    if default_group.startswith("t:"):
        default_group = get_user_main_group(call.from_user.id)
    rofl = get_user_rofl_mode(call.from_user.id)
    kb = InlineKeyboardBuilder()
    kb.row(types.InlineKeyboardButton(text=("Выберити групу:" if rofl else "Выберите группу:"), callback_data="ignore"))
    for g in GROUPS:
        kb.row(types.InlineKeyboardButton(text=g, callback_data=f"rem_show:{g}:s1"))
    kb.row(types.InlineKeyboardButton(text=("Нозад" if rofl else "Назад"), callback_data=f"more:g:{default_group}"))
    title = "Аставшиися пяры" if rofl else "Оставшиеся пары"
    await call.message.edit_text(f"<b>{title}</b>\n\n", reply_markup=kb.as_markup(), parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data.startswith("rem_show:"))
async def handle_rem_show(call: CallbackQuery):
    _, group, period = call.data.split(":", 2)
    rofl = get_user_rofl_mode(call.from_user.id)
    await call.answer("Загружаю...")
    data = await asyncio.to_thread(fetch_subject_stats_sync, group, period)
    period_name = PERIOD_NAMES.get(period, period)
    if rofl:
        period_name = rofl_replace(period_name)
    lines = [f"<b>{'Аставшиися пяры' if rofl else 'Оставшиеся пары'} ({group}, {period_name})</b>\n"]
    kb = InlineKeyboardBuilder()

    if not data:
        lines.append("Нет данных или не удалось распарсить.")
    else:
        for idx, item in enumerate(data):
            subj = item['subject']
            subgroup = item.get('subgroup') or ''
            if subgroup:
                subj_display = f"{subj} {subgroup}"
            else:
                subj_display = subj
            passed_p = item.get('passed_pairs')
            passed_h = item.get('passed_hours')
            plan_h = item.get('plan_hours')
            left_p = item.get('left_pairs')
            left_h = item.get('left_hours')
            ahead = item.get('ahead_pairs')
            line = f"• <b>{subj_display}</b>: "
            if plan_h is not None and passed_p is not None and passed_h is not None:
                line += f"{passed_p} пар · {passed_h} ч из {plan_h} ч"
                if left_p is not None and left_h is not None:
                    line += f", осталось {left_h} ч · {left_p} пар"
                elif ahead is not None:
                    line += f", впереди {ahead}"
            else:
                line += f"пройдено {passed_p or 0} пар ({passed_h or 0} ч), осталось {left_p or 0} пар ({left_h or 0} ч)"
            if rofl:
                line = rofl_replace(line)
            lines.append(line)
            kb.row(types.InlineKeyboardButton(text=subj_display, callback_data=f"rem_subj:{group}:{period}:{idx}"))

    periods_order = [("s1", "1 семестр"), ("s2", "2 семестр"), ("year", "Весь учебный год")]
    row_btns = []
    for p_code, p_name in periods_order:
        if p_code == period: continue
        btn_text = p_name if not rofl else rofl_replace(p_name)
        row_btns.append(types.InlineKeyboardButton(text=btn_text, callback_data=f"rem_show:{group}:{p_code}"))
    for i in range(0, len(row_btns), 2):
        kb.row(*row_btns[i:i+2])

    kb.row(types.InlineKeyboardButton(text=("Другая група" if rofl else "Другая группа"), callback_data=f"rem_menu:{group}"))
    kb.row(types.InlineKeyboardButton(text=("Нозад" if rofl else "Назад"), callback_data=f"more:g:{group}"))
    await call.message.edit_text("\n".join(lines), reply_markup=kb.as_markup(), parse_mode="HTML")

@dp.callback_query(F.data.startswith("rem_subj:"))
async def handle_rem_subj(call: CallbackQuery):
    _, group, period, idx_str = call.data.split(":", 3)
    idx = int(idx_str)
    rofl = get_user_rofl_mode(call.from_user.id)
    await call.answer("Загружаю даты...")
    all_data = await asyncio.to_thread(fetch_subject_stats_sync, group, period)
    if idx >= len(all_data):
        await call.answer("Данные устарели, откройте заново", show_alert=True)
        return
    item = all_data[idx]
    subj = item['subject']
    subgroup = item.get('subgroup') or ''
    subj_display = f"{subj} {subgroup}".strip()
    dates = item.get('dates') or []
    if not dates:
        await call.answer("Нет дат для этого предмета", show_alert=True)
        return

    period_name = PERIOD_NAMES.get(period, period)
    if rofl:
        period_name = rofl_replace(period_name)
    lines = [f"<b>{'Даты пяр' if rofl else 'Даты пар'} — {subj_display} ({period_name})</b>\n"]
    kb = InlineKeyboardBuilder()
    # кнопки дат, по 5 в ряд, кликабельные — открывают расписание на этот день
    row = []
    for d in dates:
        btn_text = d.strftime("%d.%m")
        row.append(types.InlineKeyboardButton(text=btn_text, callback_data=f"date:{d.strftime('%Y-%m-%d')}:g:{group}"))
        if len(row) == 5:
            kb.row(*row)
            row = []
    if row:
        kb.row(*row)
    kb.row(types.InlineKeyboardButton(text=("Нозад" if rofl else "Назад"), callback_data=f"rem_show:{group}:{period}"))
    await call.message.edit_text("\n".join(lines), reply_markup=kb.as_markup(), parse_mode="HTML")

async def main():
    logging.info("Бот запущен. Загружаю кэш...")
    load_state()
    load_schedule_cache()
    load_user_settings()
    await update_cache(notify=False)
    asyncio.create_task(background_scheduler())
    app = web.Application()
    app.router.add_post('/webhook/update', handle_webhook)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', WEBHOOK_PORT)
    await site.start()
    logging.info(f"Веб-сервер запущен на порту {WEBHOOK_PORT}.")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())import logging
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
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.types import CallbackQuery
from aiogram.exceptions import TelegramBadRequest
from icalendar import Calendar
import recurring_ical_events

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# --- НАСТРОЙКИ ---
BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("Переменная BOT_TOKEN не задана!")

BASE_URL = "https://www.pilot-ipek.ru"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
}
PROXY_URL = "socks5h://gzvzPo:ewKq1V@95.181.157.71:8000"
PROXIES = {"http": PROXY_URL, "https": PROXY_URL} if PROXY_URL else None

GROUPS = ["И-26-1", "С-26-1", "И-26-3", "М-26-1", "О-26-1", "Ю-26-2"]
TEACHERS = [
    "Волкова", "Гончаренко", "Ефремова", "Михайлова",
    "Кузнецова", "Перевозчиков", "Рахимьянова", "Созонова",
    "Феденев", "Шахова", "Шкляева", "Шагиева", "Соковикова"
]

SIGNAL_CHAT_ID = int(os.environ.get("SIGNAL_CHAT_ID", -1004361834522))
SAMARA_TZ = ZoneInfo("Europe/Samara")
WEBHOOK_PORT = int(os.environ.get("PORT", 3000))

STANDARD_BELLS = [
    ("1", "08:30 – 10:00"), ("2", "10:10 – 11:40"), ("3", "12:00 – 13:30"),
    ("4", "13:40 – 15:10"), ("5", "15:30 – 17:00"), ("6", "17:10 – 18:40"), ("7", "18:50 – 20:20")
]
SATURDAY_BELLS = [
    ("1", "08:30 – 10:00"), ("2", "10:05 – 11:35"), ("3", "11:55 – 13:25"),
    ("4", "13:30 – 15:00"), ("5", "15:05 – 16:35"), ("6", "16:40 – 18:10")
]

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

SCHEDULE_CACHE = {}
SUBSCRIBERS = set()
LAST_NOTIF_MSGS = {}
ACTIVE_MESSAGES = {}
BELL_TIMES = set()
LAST_GLOBAL_UPDATE = 0
IS_UPDATING = False
UPDATE_LOCK = asyncio.Lock()
USER_SETTINGS = {}

# --- СОХРАНЕНИЕ СОСТОЯНИЯ ---
DATA_DIR = os.getenv('DATA_DIR', '/app/data')
MESSAGES_FILE = os.path.join(DATA_DIR, 'active_messages.json')
SCHEDULE_CACHE_FILE = os.path.join(DATA_DIR, 'schedule_cache.json')
USER_SETTINGS_FILE = os.path.join(DATA_DIR, 'user_settings.json')

def load_state():
    global ACTIVE_MESSAGES, SUBSCRIBERS
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if os.path.exists(MESSAGES_FILE):
            with open(MESSAGES_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                ACTIVE_MESSAGES = {int(k): v for k, v in data.get('messages', {}).items()}
                SUBSCRIBERS = set(data.get('subscribers', []))
    except Exception as e:
        logging.error(f"Ошибка загрузки состояния: {e}")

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
        logging.error(f"Ошибка сохранения состояния: {e}")

def load_user_settings():
    global USER_SETTINGS
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if os.path.exists(USER_SETTINGS_FILE):
            with open(USER_SETTINGS_FILE, 'r', encoding='utf-8') as f:
                USER_SETTINGS = json.load(f)
    except Exception as e:
        logging.error(f"Ошибка загрузки настроек: {e}")

def save_user_settings():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(USER_SETTINGS_FILE, 'w', encoding='utf-8') as f:
            json.dump(USER_SETTINGS, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error(f"Ошибка сохранения настроек: {e}")

def get_user_main_group(user_id: int) -> str:
    return USER_SETTINGS.get(str(user_id), {}).get("main_group", GROUPS[0])

def set_user_main_group(user_id: int, group: str):
    uid = str(user_id)
    if uid not in USER_SETTINGS:
        USER_SETTINGS[uid] = {}
    USER_SETTINGS[uid]["main_group"] = group
    save_user_settings()

def get_user_notif_enabled(user_id: int) -> bool:
    return USER_SETTINGS.get(str(user_id), {}).get("notif_enabled", True)

def set_user_notif_enabled(user_id: int, enabled: bool):
    uid = str(user_id)
    if uid not in USER_SETTINGS:
        USER_SETTINGS[uid] = {}
    USER_SETTINGS[uid]["notif_enabled"] = enabled
    save_user_settings()

def get_user_rofl_mode(user_id: int) -> bool:
    return USER_SETTINGS.get(str(user_id), {}).get("rofl_mode", False)

def set_user_rofl_mode(user_id: int, enabled: bool):
    uid = str(user_id)
    if uid not in USER_SETTINGS:
        USER_SETTINGS[uid] = {}
    USER_SETTINGS[uid]["rofl_mode"] = enabled
    save_user_settings()

def load_schedule_cache():
    global SCHEDULE_CACHE, BELL_TIMES
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if not os.path.exists(SCHEDULE_CACHE_FILE): return
        with open(SCHEDULE_CACHE_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        restored = {}
        for item in data.get('entries', []):
            entity = item['entity']
            date_str = item['date']
            lessons = []
            for lesson in item.get('lessons', []):
                lesson = dict(lesson)
                lesson['start_time'] = datetime.strptime(lesson['start_time'], '%H:%M').time()
                lesson['end_time'] = datetime.strptime(lesson['end_time'], '%H:%M').time()
                lessons.append(lesson)
            restored[(entity, date_str)] = lessons
        SCHEDULE_CACHE = restored
        for lessons in SCHEDULE_CACHE.values():
            for lesson in lessons:
                BELL_TIMES.add(lesson['start_time'].strftime('%H:%M'))
                BELL_TIMES.add(lesson['end_time'].strftime('%H:%M'))
    except Exception as e:
        logging.error(f"Ошибка загрузки кэша: {e}")

def save_schedule_cache():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        entries = []
        for (entity, date_str), lessons in SCHEDULE_CACHE.items():
            serialized = []
            for lesson in lessons:
                item = dict(lesson)
                item['start_time'] = item['start_time'].strftime('%H:%M')
                item['end_time'] = item['end_time'].strftime('%H:%M')
                serialized.append(item)
            entries.append({'entity': entity, 'date': date_str, 'lessons': serialized})
        temp_file = SCHEDULE_CACHE_FILE + '.tmp'
        with open(temp_file, 'w', encoding='utf-8') as f:
            json.dump({'entries': entries}, f, ensure_ascii=False, indent=2)
        os.replace(temp_file, SCHEDULE_CACHE_FILE)
    except Exception as e:
        logging.error(f"Ошибка сохранения кэша: {e}")

# --- РОФЛРЕЖИМ ---
ROFL_REPLACEMENTS = {
    "Прочее": "Прачие",
    "Выберите действие": "Выберити действее",
    "Оставшиеся пары": "Аставшиися пяры",
    "оставшиеся пары": "аставшиися пяры",
    "Появилось новое расписание": "Паявилось новае расписане",
    "Изменилось существующее расписание": "Изменилось сущиствующее расписане",
    "Расписание на": "Расписане на",
    "Занятий нет": "Зонятий нет",
    "Преподаватель": "Приподаватель",
    "Группа": "Група",
    "Обновлено:": "Обновлино:",
    "Обновить день": "Обновлить динь",
    "Обновить": "Обновлить",
    "Все преподаватели": "Вси приподы",
    "Все группы": "Вси групи",
    "Оставшиеся": "Аставшиися",
    "Настройки": "Настройке",
    "Уведомления": "Увидомления",
    "Основная группа": "Аснавная група",
    "Рофлрежим": "Рофларежым",
    "К текущему": "К типерешнему",
    "Пред. день": "Прид. динь",
    "След. день": "Слид. динь",
    "Выберите группу": "Выберити групу",
    "Выберите преподавателя": "Выберити припода",
    "Выберите дату": "Выберити дяту",
    "Назад": "Нозад",
    "пара": "пяра",
    "пары": "пяры",
    "пар": "пяр",
    "день": "динь",
    "января": "янворя",
    "февраля": "фивраля",
    "марта": "морта",
    "апреля": "априля",
    "мая": "моя",
    "июня": "йуня",
    "июля": "йуля",
    "августа": "офгуста",
    "сентября": "синтьабря",
    "октября": "актября",
    "ноября": "ноябня",
    "декабря": "дикобря",
    "понедельник": "понидельник",
    "вторник": "фторник",
    "среда": "срида",
    "четверг": "читверг",
    "пятница": "питница",
    "суббота": "субота",
    "воскресенье": "васкрисенье"
}

def rofl_replace(text: str) -> str:
    if not text:
        return text
    result = text
    for old in sorted(ROFL_REPLACEMENTS.keys(), key=len, reverse=True):
        result = result.replace(old, ROFL_REPLACEMENTS[old])
    return result

# --- ВСПОМОГАТЕЛЬНЫЕ ---
def now_samara():
    return datetime.now(SAMARA_TZ)

def _shift_date(d, delta):
    result = d + timedelta(days=delta)
    while result.weekday() == 6:
        result += timedelta(days=delta)
    return result

def _is_class_hours(now):
    wd = now.weekday()
    if wd == 6: return False
    bells = SATURDAY_BELLS if wd == 5 else STANDARD_BELLS
    times = []
    for _, rng in bells:
        for hh, mm in re.findall(r'(\d{1,2}):(\d{2})', rng):
            times.append((int(hh), int(mm)))
    if not times: return False
    cur = (now.hour, now.minute)
    return min(times) <= cur <= max(times)

def _format_changed_dates(dates, is_new=False, rofl=False):
    day_names = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
    months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
    parts = []
    for ds in sorted(set(dates)):
        d = datetime.strptime(ds, "%Y-%m-%d")
        parts.append(f"{day_names[d.weekday()]} {d.day} {months[d.month-1]}")
    dates_str = ", ".join(parts)
    prefix = "Появилось новое расписание: " if is_new else "Изменилось существующее расписание: "
    res = f"{prefix}{dates_str}"
    return rofl_replace(res) if rofl else res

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
        if r.status_code in (403, 429) or r.status_code >= 500: return None
    except Exception as e:
        logging.error(f"Network error: {e}")
        return None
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
            for item in slot_items:
                item["pair_num"] = base_pair_num
                if not item.get("start"): item["start"] = slot_start
                if not item.get("end"): item["end"] = slot_end
                if item["start"] == item["end"]: item["start"] = slot_start; item["end"] = slot_end

                subj_low = (item.get("subject") or "").lower()
                is_event = ("разговоры о важном" in subj_low) or ("час общения" in subj_low)
                if is_event:
                    item["pair_num"] = 0
                    if item["start"] in ("08:00", "08:30"):
                        item["start"] = "08:00"
                        item["end"] = "08:30"
                    item["is_event"] = True
                else:
                    item["is_event"] = False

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
                    "cabinet": item["cabinet"], "is_distance": is_dist,
                    "is_event": item.get("is_event", False)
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

# --- ПАРСЕР ОСТАВШИХСЯ ПАР (ЧЕРЕЗ ICS + RRULE) ---
def fetch_remaining_pairs_sync(group: str, sem: str = "s1"):
    url = f"{BASE_URL}/rasp/cal/group/{quote(group)}.ics"
    try:
        r = requests.get(url, headers=HEADERS, timeout=20, proxies=PROXIES, verify=False)
        r.encoding = "utf-8"
        if r.status_code != 200:
            logging.error(f"ICS fetch error: status {r.status_code}")
            return []
    except Exception as e:
        logging.error(f"ICS fetch error: {e}")
        return []

    try:
        cal = Calendar.from_ical(r.content)
    except Exception as e:
        logging.error(f"ICS parse error: {e}")
        return []

    now = now_samara()
    acad_start_year = now.year if now.month >= 8 else now.year - 1
    if sem == "s1":
        sem_start = datetime(acad_start_year, 9, 1, tzinfo=SAMARA_TZ)
        sem_end = datetime(acad_start_year + 1, 1, 31, 23, 59, tzinfo=SAMARA_TZ)
    else:
        sem_start = datetime(acad_start_year + 1, 2, 1, tzinfo=SAMARA_TZ)
        sem_end = datetime(acad_start_year + 1, 7, 31, 23, 59, tzinfo=SAMARA_TZ)

    try:
        expanded = recurring_ical_events.of(cal).between(sem_start, sem_end)
    except Exception as e:
        logging.error(f"RRULE expand error: {e}")
        return []

    subjects = {}
    for ev in expanded:
        summary = str(ev.get('SUMMARY', '')).strip()
        if not summary:
            continue
        dtstart = ev.get('DTSTART')
        if not dtstart: continue
        start = dtstart.dt
        if isinstance(start, datetime):
            if start.tzinfo is None:
                start = start.replace(tzinfo=SAMARA_TZ)
        else:
            start = datetime.combine(start, datetime.min.time(), tzinfo=SAMARA_TZ)

        if summary not in subjects:
            subjects[summary] = {'subject': summary, 'dates': []}
        subjects[summary]['dates'].append(start.date())

    today = now.date()
    result = []
    for subj, data in subjects.items():
        all_dates = sorted(set(data['dates']))
        future_dates = [d for d in all_dates if d >= today]
        if not future_dates:
            continue
        total_pairs = len(all_dates)
        left_pairs = len(future_dates)
        result.append({
            'subject': subj,
            'total_pairs': total_pairs,
            'total_hours': total_pairs * 2,
            'left_pairs': left_pairs,
            'left_hours': left_pairs * 2,
            'dates': future_dates,
        })
    result.sort(key=lambda x: x['subject'])
    return result

def compare_lessons(old_lessons, new_lessons):
    def signature(lessons):
        result = []
        for lesson in lessons:
            start = lesson.get('start_time')
            end = lesson.get('end_time')
            result.append((
                str(lesson.get('pair_num', '')),
                start.strftime('%H:%M') if hasattr(start, 'strftime') else str(start or ''),
                end.strftime('%H:%M') if hasattr(end, 'strftime') else str(end or ''),
                (lesson.get('subject') or '').strip(),
                (lesson.get('teacher') or '').strip(),
                (lesson.get('cabinet') or '').strip(),
                (lesson.get('group') or '').strip(),
                bool(lesson.get('is_distance')),
            ))
        return sorted(result)
    return signature(old_lessons) == signature(new_lessons)

async def get_schedule_for_date(target_date, entity, is_teacher=False):
    global BELL_TIMES
    key = (entity, target_date.strftime("%Y-%m-%d"))
    if key not in SCHEDULE_CACHE:
        lessons = await asyncio.to_thread(fetch_day_data_sync, target_date, entity, is_teacher)
        if lessons is not None:
            SCHEDULE_CACHE[key] = lessons
            for les in lessons:
                BELL_TIMES.add(les['start_time'].strftime("%H:%M"))
                BELL_TIMES.add(les['end_time'].strftime("%H:%M"))
            save_schedule_cache()
        else:
            return []
    return SCHEDULE_CACHE.get(key, [])

async def update_cache(notify=False, user_id=None):
    global LAST_GLOBAL_UPDATE, IS_UPDATING, BELL_TIMES
    async with UPDATE_LOCK:
        if IS_UPDATING: return {}, {}
        IS_UPDATING = True

        if user_id:
            target_groups = [get_user_main_group(user_id)]
        else:
            target_groups = list(set([GROUPS[0]] + [get_user_main_group(uid) for uid in SUBSCRIBERS]))

        old_cache = SCHEDULE_CACHE.copy()
        checked_any = False

        sem = asyncio.Semaphore(8)
        async def fetch_one(g, date_obj, key):
            async with sem:
                res = await asyncio.to_thread(fetch_day_data_sync, date_obj, g, False)
            return key, res

        tasks = []
        for mg in target_groups:
            for i in range(0, 4):
                date = now_samara() + timedelta(days=i)
                key = (mg, date.strftime("%Y-%m-%d"))
                tasks.append(fetch_one(mg, date, key))

        results = await asyncio.gather(*tasks)
        group_new = {}
        group_changed = {}

        for key, result in results:
            if result is None: continue
            checked_any = True
            g = key[0]
            ds = key[1]
            group_new.setdefault(g, [])
            group_changed.setdefault(g, [])

            old_val = old_cache.get(key)
            if notify:
                if result:
                    if not old_val:
                        group_new[g].append(ds)
                    elif not compare_lessons(old_val, result):
                        group_changed[g].append(ds)
                elif old_val:
                    group_changed[g].append(ds)

            SCHEDULE_CACHE[key] = result
            for les in result:
                BELL_TIMES.add(les['start_time'].strftime("%H:%M"))
                BELL_TIMES.add(les['end_time'].strftime("%H:%M"))

        save_schedule_cache()
        if checked_any: LAST_GLOBAL_UPDATE = time.time()
        IS_UPDATING = False

        if notify:
            for g in target_groups:
                nd = group_new.get(g, [])
                cd = group_changed.get(g, [])
                if nd or cd:
                    await send_notifications(nd, cd, target_group=g)
        return group_new, group_changed

async def update_targeted_cache(entities_to_update, user_id=None):
    global LAST_GLOBAL_UPDATE, BELL_TIMES
    checked_any = False
    for entity, is_teacher, date_str in entities_to_update:
        date_obj = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SAMARA_TZ)
        new_lessons = await asyncio.to_thread(fetch_day_data_sync, date_obj, entity, is_teacher)
        if new_lessons is None: continue
        checked_any = True
        key = (entity, date_str)
        SCHEDULE_CACHE[key] = new_lessons
        for les in new_lessons:
            BELL_TIMES.add(les['start_time'].strftime("%H:%M"))
            BELL_TIMES.add(les['end_time'].strftime("%H:%M"))
    save_schedule_cache()
    if checked_any: LAST_GLOBAL_UPDATE = time.time()
    return [], []

async def get_actual_start_date(entity, is_teacher=False):
    today = now_samara().replace(hour=0, minute=0, second=0, microsecond=0)
    now_time = now_samara().time()
    for i in range(4):
        check_date = today + timedelta(days=i)
        key = (entity, check_date.strftime("%Y-%m-%d"))
        lessons = SCHEDULE_CACHE.get(key, [])
        if not lessons: continue
        if i == 0:
            if any(les['end_time'] > now_time for les in lessons):
                return check_date
            continue
        return check_date
    return today

async def send_notifications(new_dates, changed_dates, target_group=None):
    if not new_dates and not changed_dates: return
    for user_id in list(SUBSCRIBERS):
        if not get_user_notif_enabled(user_id): continue
        if target_group and get_user_main_group(user_id) != target_group: continue
        rofl = get_user_rofl_mode(user_id)
        messages = []
        if new_dates: messages.append(_format_changed_dates(new_dates, is_new=True, rofl=rofl))
        if changed_dates: messages.append(_format_changed_dates(changed_dates, is_new=False, rofl=rofl))
        text = "\n".join(messages)
        try:
            if str(user_id) in LAST_NOTIF_MSGS:
                for msg_id in LAST_NOTIF_MSGS[str(user_id)]:
                    try: await bot.delete_message(user_id, msg_id)
                    except: pass
                LAST_NOTIF_MSGS.pop(str(user_id), None)
            msg = await bot.send_message(user_id, text)
            LAST_NOTIF_MSGS[str(user_id)] = [msg.message_id]
            await asyncio.sleep(0.05)
        except Exception:
            pass

async def refresh_active_messages():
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
                except: pass
            elif "message is not modified" in e.message: pass
            else: logging.error(f"Ошибка редактирования: {e}")
        except Exception as e:
            logging.error(f"Ошибка обновления сообщения {user_id}: {e}")

async def background_scheduler():
    await asyncio.sleep(10)
    last_updated_hour = -1
    while True:
        try:
            now = now_samara()
            current_time_str = now.strftime("%H:%M")
            is_bell = current_time_str in BELL_TIMES
            is_new_hour = now.hour != last_updated_hour
            in_class = _is_class_hours(now)
            should_update = is_bell or (is_new_hour and not in_class)
            if should_update:
                last_updated_hour = now.hour
                unique_targets = set()
                for data in ACTIVE_MESSAGES.values():
                    unique_targets.add((data['entity'], data['is_teacher'], data['date_str']))
                if unique_targets:
                    await update_targeted_cache(unique_targets)
                if ACTIVE_MESSAGES:
                    await refresh_active_messages()
                await asyncio.sleep(60 if is_bell else 30)
            else:
                await asyncio.sleep(15)
        except Exception as e:
            logging.error(f"Ошибка планировщика: {e}")
            await asyncio.sleep(30)

async def handle_webhook(request):
    try:
        await update_cache(notify=True)
        if ACTIVE_MESSAGES: await refresh_active_messages()
        return web.Response(text="OK")
    except Exception as e:
        logging.error(f"Ошибка вебхука: {e}")
        return web.Response(text=f"Error: {e}", status=500)

# --- РЕНДЕР ---
async def render_schedule(target_date, entity, is_teacher=False, user_id=None):
    lessons = await get_schedule_for_date(target_date, entity, is_teacher)
    months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
    days = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    date_str = f"{target_date.day} {months[target_date.month-1]} ({days[target_date.weekday()]})"
    type_str = "Преподаватель" if is_teacher else "Группа"
    header = f"<b>Расписание на {date_str}</b>\n{type_str}: <b>{entity}</b>\n\n"

    rofl = get_user_rofl_mode(user_id) if user_id else False
    if rofl:
        header = rofl_replace(header)

    if not lessons:
        text = header + ("Зонятий нет\n\n" if rofl else "Занятий нет\n\n")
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
                if les.get('group'): info_lines.append(les['group'])
            else:
                if les.get('teacher'): info_lines.append(les['teacher'])
            if les.get('is_distance'):
                info_lines.append("дистанционно")
            elif les.get('cabinet'):
                info_lines.append(fmt_cabinet(les['cabinet']))

            info_str = "\n".join([f"<i>{x}</i>" for x in info_lines if x])

            # ИСПРАВЛЕНО: для 0 пары просто пишем "0 пара"
            pair_label = f"{les['display_num']} пара"
            if rofl:
                pair_label = rofl_replace(pair_label)

            text += f"{status} <b>{pair_label}</b> | {time_str}\n"
            text += f"<blockquote><b>{les['subject']}</b>\n{info_str}</blockquote>\n\n"

    if LAST_GLOBAL_UPDATE:
        update_time = datetime.fromtimestamp(LAST_GLOBAL_UPDATE, SAMARA_TZ).strftime('%H:%M:%S')
        upd_label = "Обновлено:" if not rofl else rofl_replace("Обновлено:")
        text += f"<i>{upd_label} <code>{update_time}</code></i>"

    builder = InlineKeyboardBuilder()
    main_group = get_user_main_group(user_id) if user_id else GROUPS[0]
    entity_encoded = f"t:{entity}" if is_teacher else f"g:{entity}"

    def B(txt):
        return rofl_replace(txt) if rofl else txt

    mg_text = f"[ {main_group} ]" if (main_group == entity and not is_teacher) else main_group
    builder.row(types.InlineKeyboardButton(text=mg_text, callback_data=f"grp:{main_group}"))
    builder.row(
        types.InlineKeyboardButton(text=B("Прочее"), callback_data=f"more:{entity_encoded}"),
        types.InlineKeyboardButton(text=B("Настройки"), callback_data=f"settings:{entity_encoded}")
    )

    prev_date = _shift_date(target_date, -1).strftime("%Y-%m-%d")
    next_date = _shift_date(target_date, 1).strftime("%Y-%m-%d")

    builder.row(
        types.InlineKeyboardButton(text=B("« Пред. день"), callback_data=f"date:{prev_date}:{entity_encoded}"),
        types.InlineKeyboardButton(text=B("Выбрать дату"), callback_data=f"cal:{target_date.year}:{target_date.month}:{entity_encoded}"),
        types.InlineKeyboardButton(text=B("След. день »"), callback_data=f"date:{next_date}:{entity_encoded}")
    )

    builder.row(
        types.InlineKeyboardButton(text=B("К текущему"), callback_data=f"actual:{entity_encoded}"),
        types.InlineKeyboardButton(text=B("Обновить"), callback_data=f"refresh:{entity_encoded}"),
        types.InlineKeyboardButton(text=B("Обновить день"), callback_data=f"refresh_day:{target_date.strftime('%Y-%m-%d')}:{entity_encoded}")
    )

    return text, builder.as_markup()

async def render_more_menu(user_id, entity_encoded):
    rofl = get_user_rofl_mode(user_id)
    def B(txt):
        return rofl_replace(txt) if rofl else txt
    kb = InlineKeyboardBuilder()
    kb.row(types.InlineKeyboardButton(text=B("Все группы"), callback_data="list_grp"))
    kb.row(types.InlineKeyboardButton(text=B("Все преподаватели"), callback_data="list_teach"))
    kb.row(types.InlineKeyboardButton(text=B("Оставшиеся пары"), callback_data=f"rem_menu:{entity_encoded}"))
    kb.row(types.InlineKeyboardButton(text=B("Назад"), callback_data=f"actual:{entity_encoded}"))
    text = f"<b>{B('Прочее')}</b>\n\n{B('Выберите действие:')}"
    return text, kb.as_markup()

async def render_settings(user_id, entity_encoded):
    current_group = get_user_main_group(user_id)
    notif_enabled = get_user_notif_enabled(user_id)
    rofl_enabled = get_user_rofl_mode(user_id)
    kb = InlineKeyboardBuilder()
    def B(txt):
        return rofl_replace(txt) if rofl_enabled else txt
    kb.row(types.InlineKeyboardButton(text=B("— Основная группа —"), callback_data="ignore"))
    for g in GROUPS:
        btn_text = f"[ {g} ]" if g == current_group else g
        kb.row(types.InlineKeyboardButton(text=btn_text, callback_data=f"set_group:{g}:{entity_encoded}"))
    kb.row(types.InlineKeyboardButton(text=B("— Уведомления —"), callback_data="ignore"))
    notif_text = B("Уведомления: [Вкл]") if notif_enabled else B("Уведомления: [Выкл]")
    kb.row(types.InlineKeyboardButton(text=notif_text, callback_data=f"toggle_notif:{entity_encoded}"))
    rofl_text = B("Рофлрежим: [Вкл]") if rofl_enabled else B("Рофлрежим: [Выкл]")
    kb.row(types.InlineKeyboardButton(text=rofl_text, callback_data=f"toggle_rofl:{entity_encoded}"))
    kb.row(types.InlineKeyboardButton(text=B("Назад"), callback_data=f"back_settings:{entity_encoded}"))
    text = (
        f"<b>{B('Настройки')}</b>\n\n"
        f"{B('Основная группа')}: <b>{current_group}</b>\n"
        f"{B('Уведомления')}: {'включены' if notif_enabled else 'выключены'}\n"
        f"{B('Рофлрежим')}: {'включен' if rofl_enabled else 'выключен'}\n\n"
        f"{B('Выберите группу для расписания и уведомлений:')}"
    )
    return text, kb.as_markup()

async def render_calendar(year, month, entity_encoded):
    kb = InlineKeyboardBuilder()
    pm = month - 1 if month > 1 else 12
    py = year if month > 1 else year - 1
    nm = month + 1 if month < 12 else 1
    ny = year if month < 12 else year + 1
    kb.row(
        types.InlineKeyboardButton(text="<", callback_data=f"cal:{py}:{pm}:{entity_encoded}"),
        types.InlineKeyboardButton(text=f"{calendar.month_name[month]} {year}", callback_data="ignore"),
        types.InlineKeyboardButton(text=">", callback_data=f"cal:{ny}:{nm}:{entity_encoded}")
    )
    kb.row(*[types.InlineKeyboardButton(text=d, callback_data="ignore") for d in ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]])
    month_days = calendar.monthcalendar(year, month)
    for week in month_days:
        row = []
        for day in week:
            if day == 0:
                row.append(types.InlineKeyboardButton(text=" ", callback_data="ignore"))
            else:
                date_str = f"{year}-{month:02d}-{day:02d}"
                row.append(types.InlineKeyboardButton(text=str(day), callback_data=f"date:{date_str}:{entity_encoded}"))
        kb.row(*row)
    kb.row(types.InlineKeyboardButton(text="Назад", callback_data=f"date:{now_samara().strftime('%Y-%m-%d')}:{entity_encoded}"))
    return f"<b>Выберите дату</b>", kb.as_markup()

async def render_list_menu(entities, type_prefix, is_teacher):
    kb = InlineKeyboardBuilder()
    for e in entities:
        kb.row(types.InlineKeyboardButton(text=e, callback_data=f"{type_prefix}:{e}"))
    entity_encoded = f"t:{TEACHERS[0]}" if is_teacher else f"g:{GROUPS[0]}"
    kb.row(types.InlineKeyboardButton(text="Назад", callback_data=f"date:{now_samara().strftime('%Y-%m-%d')}:{entity_encoded}"))
    title = "Выберите преподавателя" if is_teacher else "Выберите группу"
    return f"<b>{title}</b>", kb.as_markup()

# --- ХЕНДЛЕРЫ ---
@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    user_id = message.from_user.id
    SUBSCRIBERS.add(user_id)
    main_group = get_user_main_group(user_id)
    actual_date = await get_actual_start_date(main_group, False)
    text, markup = await render_schedule(actual_date, main_group, False, user_id=user_id)
    msg = await message.answer(text, reply_markup=markup, parse_mode="HTML")
    ACTIVE_MESSAGES[user_id] = {'msg_id': msg.message_id, 'entity': main_group, 'is_teacher': False, 'date_str': actual_date.strftime("%Y-%m-%d")}
    save_state()

@dp.message(Command("settings"))
async def cmd_settings(message: types.Message):
    user_id = message.from_user.id
    main_group = get_user_main_group(user_id)
    text, markup = await render_settings(user_id, f"g:{main_group}")
    await message.answer(text, reply_markup=markup, parse_mode="HTML")

@dp.message(Command("raspupdate"))
async def cmd_raspupdate(message: types.Message):
    global IS_UPDATING
    if IS_UPDATING:
        await message.reply("Обновление уже идет...")
        return
    await message.reply("Запускаю глобальное обновление...")
    await update_cache(notify=False, user_id=message.from_user.id)
    if ACTIVE_MESSAGES: await refresh_active_messages()

@dp.message(F.chat.id == SIGNAL_CHAT_ID, F.text.contains("#ipek_update"))
async def handle_signal(message: types.Message):
    global IS_UPDATING
    if IS_UPDATING: return
    await update_cache(notify=False)
    if ACTIVE_MESSAGES: await refresh_active_messages()

@dp.callback_query(F.data == "ignore")
async def ignore_cb(call: CallbackQuery):
    await call.answer()

@dp.callback_query(F.data.startswith("more:"))
async def handle_more_menu(call: CallbackQuery):
    entity_encoded = call.data.split(":", 1)[1]
    text, markup = await render_more_menu(call.from_user.id, entity_encoded)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data.startswith("grp:"))
async def handle_group_select(call: CallbackQuery):
    group = call.data.split(":")[1]
    today = now_samara()
    text, markup = await render_schedule(today, group, False, user_id=call.from_user.id)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    ACTIVE_MESSAGES[call.from_user.id] = {'msg_id': call.message.message_id, 'entity': group, 'is_teacher': False, 'date_str': today.strftime("%Y-%m-%d")}
    save_state()
    await call.answer()

@dp.callback_query(F.data.startswith("teach:"))
async def handle_teach_select(call: CallbackQuery):
    teach = call.data.split(":")[1]
    today = now_samara()
    text, markup = await render_schedule(today, teach, True, user_id=call.from_user.id)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    ACTIVE_MESSAGES[call.from_user.id] = {'msg_id': call.message.message_id, 'entity': teach, 'is_teacher': True, 'date_str': today.strftime("%Y-%m-%d")}
    save_state()
    await call.answer()

@dp.callback_query(F.data.startswith("date:"))
async def handle_date_select(call: CallbackQuery):
    _, date_str, entity_encoded = call.data.split(":", 2)
    target_date = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SAMARA_TZ)
    is_teacher = entity_encoded.startswith("t:")
    entity = entity_encoded.split(":", 1)[1]
    text, markup = await render_schedule(target_date, entity, is_teacher, user_id=call.from_user.id)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    ACTIVE_MESSAGES[call.from_user.id] = {'msg_id': call.message.message_id, 'entity': entity, 'is_teacher': is_teacher, 'date_str': date_str}
    save_state()
    await call.answer()

@dp.callback_query(F.data.startswith("actual:"))
async def handle_actual_date(call: CallbackQuery):
    user_id = call.from_user.id
    main_group = get_user_main_group(user_id)
    actual_date = await get_actual_start_date(main_group, False)
    text, markup = await render_schedule(actual_date, main_group, False, user_id=user_id)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    ACTIVE_MESSAGES[user_id] = {'msg_id': call.message.message_id, 'entity': main_group, 'is_teacher': False, 'date_str': actual_date.strftime("%Y-%m-%d")}
    save_state()
    await call.answer()

@dp.callback_query(F.data.startswith("cal:"))
async def handle_calendar(call: CallbackQuery):
    _, year, month, entity_encoded = call.data.split(":", 3)
    text, markup = await render_calendar(int(year), int(month), entity_encoded)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data == "list_grp")
async def handle_list_grp(call: CallbackQuery):
    text, markup = await render_list_menu(GROUPS, "grp", False)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data == "list_teach")
async def handle_list_teach(call: CallbackQuery):
    text, markup = await render_list_menu(TEACHERS, "teach", True)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data.startswith("refresh:"))
async def handle_refresh(call: CallbackQuery):
    global LAST_GLOBAL_UPDATE, IS_UPDATING
    if IS_UPDATING:
        await call.answer("Обновление уже идет...", show_alert=True)
        return
    entity_encoded = call.data.split(":", 1)[1]
    if time.time() - LAST_GLOBAL_UPDATE < 300:
        wait_mins = int((300 - (time.time() - LAST_GLOBAL_UPDATE)) / 60) + 1
        text = f"<b>Подтверждение</b>\n\nКэш обновлялся недавно (осталось ждать {wait_mins} мин.).\nТочно обновить данные с сайта?"
        kb = InlineKeyboardBuilder()
        kb.row(types.InlineKeyboardButton(text="Да, обновить", callback_data=f"confirm:{entity_encoded}"),
               types.InlineKeyboardButton(text="Отмена", callback_data=f"cancel:{entity_encoded}"))
        await call.message.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML")
        await call.answer()
        return
    await call.answer("Запускаю глобальное обновление...")
    await update_cache(notify=False, user_id=call.from_user.id)
    LAST_GLOBAL_UPDATE = time.time()
    if ACTIVE_MESSAGES: await refresh_active_messages()

@dp.callback_query(F.data.startswith("confirm:"))
async def handle_confirm_refresh(call: CallbackQuery):
    global LAST_GLOBAL_UPDATE
    await call.answer("Обновляю данные...")
    await update_cache(notify=False, user_id=call.from_user.id)
    LAST_GLOBAL_UPDATE = time.time()
    if ACTIVE_MESSAGES: await refresh_active_messages()

@dp.callback_query(F.data.startswith("refresh_day:"))
async def handle_refresh_day(call: CallbackQuery):
    global LAST_GLOBAL_UPDATE, IS_UPDATING
    if IS_UPDATING:
        await call.answer("Обновление уже идет...", show_alert=True)
        return
    parts = call.data.split(":", 2)
    date_str = parts[1]
    entity_encoded = parts[2]
    is_teacher = entity_encoded.startswith("t:")
    entity = entity_encoded.split(":", 1)[1]
    if time.time() - LAST_GLOBAL_UPDATE < 300:
        wait_mins = int((300 - (time.time() - LAST_GLOBAL_UPDATE)) / 60) + 1
        text = f"<b>Подтверждение</b>\n\nКэш обновлялся недавно (осталось ждать {wait_mins} мин.).\nТочно обновить данные с сайта?"
        kb = InlineKeyboardBuilder()
        kb.row(types.InlineKeyboardButton(text="Да, обновить", callback_data=f"confirm_day:{date_str}:{entity_encoded}"),
               types.InlineKeyboardButton(text="Отмена", callback_data=f"cancel:{date_str}:{entity_encoded}"))
        await call.message.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML")
        await call.answer()
        return
    await call.answer("Обновляю выбранный день...")
    await update_targeted_cache([(entity, is_teacher, date_str)], user_id=call.from_user.id)
    LAST_GLOBAL_UPDATE = time.time()
    target_date = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SAMARA_TZ)
    text, markup = await render_schedule(target_date, entity, is_teacher, user_id=call.from_user.id)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    ACTIVE_MESSAGES[call.from_user.id] = {'msg_id': call.message.message_id, 'entity': entity, 'is_teacher': is_teacher, 'date_str': date_str}
    save_state()

@dp.callback_query(F.data.startswith("confirm_day:"))
async def handle_confirm_day(call: CallbackQuery):
    global LAST_GLOBAL_UPDATE
    parts = call.data.split(":", 2)
    date_str = parts[1]
    entity_encoded = parts[2]
    is_teacher = entity_encoded.startswith("t:")
    entity = entity_encoded.split(":", 1)[1]
    await call.answer("Обновляю выбранный день...")
    await update_targeted_cache([(entity, is_teacher, date_str)], user_id=call.from_user.id)
    LAST_GLOBAL_UPDATE = time.time()
    target_date = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SAMARA_TZ)
    text, markup = await render_schedule(target_date, entity, is_teacher, user_id=call.from_user.id)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    ACTIVE_MESSAGES[call.from_user.id] = {'msg_id': call.message.message_id, 'entity': entity, 'is_teacher': is_teacher, 'date_str': date_str}
    save_state()

@dp.callback_query(F.data.startswith("cancel:"))
async def handle_cancel_refresh(call: CallbackQuery):
    parts = call.data.split(":", 2)
    date_str = parts[1]
    entity_encoded = parts[2]
    is_teacher = entity_encoded.startswith("t:")
    entity = entity_encoded.split(":", 1)[1]
    target_date = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SAMARA_TZ)
    text, markup = await render_schedule(target_date, entity, is_teacher, user_id=call.from_user.id)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    await call.answer("Отменено")

@dp.callback_query(F.data.startswith("settings:"))
async def handle_settings(call: CallbackQuery):
    entity_encoded = call.data.split(":", 1)[1]
    text, markup = await render_settings(call.from_user.id, entity_encoded)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data.startswith("set_group:"))
async def handle_set_group(call: CallbackQuery):
    _, group, entity_encoded = call.data.split(":", 2)
    set_user_main_group(call.from_user.id, group)
    await call.answer(f"Основная группа: {group}", show_alert=True)
    text, markup = await render_settings(call.from_user.id, entity_encoded)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")

@dp.callback_query(F.data.startswith("toggle_notif:"))
async def handle_toggle_notif_settings(call: CallbackQuery):
    user_id = call.from_user.id
    entity_encoded = call.data.split(":", 1)[1]
    current = get_user_notif_enabled(user_id)
    set_user_notif_enabled(user_id, not current)
    new_state = "включены" if not current else "выключены"
    await call.answer(f"Уведомления {new_state}", show_alert=True)
    text, markup = await render_settings(user_id, entity_encoded)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")

@dp.callback_query(F.data.startswith("toggle_rofl:"))
async def handle_toggle_rofl(call: CallbackQuery):
    user_id = call.from_user.id
    entity_encoded = call.data.split(":", 1)[1]
    current = get_user_rofl_mode(user_id)
    set_user_rofl_mode(user_id, not current)
    await call.answer("Рофлрежим переключен", show_alert=True)
    text, markup = await render_settings(user_id, entity_encoded)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")

@dp.callback_query(F.data.startswith("back_settings:"))
async def handle_back_settings(call: CallbackQuery):
    entity_encoded = call.data.split(":", 1)[1]
    is_teacher = entity_encoded.startswith("t:")
    entity = entity_encoded.split(":", 1)[1]
    today = now_samara()
    text, markup = await render_schedule(today, entity, is_teacher, user_id=call.from_user.id)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    ACTIVE_MESSAGES[call.from_user.id] = {'msg_id': call.message.message_id, 'entity': entity, 'is_teacher': is_teacher, 'date_str': today.strftime("%Y-%m-%d")}
    save_state()
    await call.answer()

@dp.callback_query(F.data.startswith("toggle:"))
async def handle_toggle_notif(call: CallbackQuery):
    entity_encoded = call.data.split(":", 2)[2]
    text, markup = await render_settings(call.from_user.id, entity_encoded)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    await call.answer("Уведомления теперь в настройках")

# --- ОСТАВШИЕСЯ ПАРЫ ---
@dp.callback_query(F.data.startswith("rem_menu:"))
async def handle_rem_menu(call: CallbackQuery):
    default_group = call.data.split(":", 1)[1]
    if default_group.startswith("t:"):
        default_group = get_user_main_group(call.from_user.id)
    rofl = get_user_rofl_mode(call.from_user.id)
    kb = InlineKeyboardBuilder()
    kb.row(types.InlineKeyboardButton(text=("Выберити групу:" if rofl else "Выберите группу:"), callback_data="ignore"))
    for g in GROUPS:
        kb.row(types.InlineKeyboardButton(text=g, callback_data=f"rem_show:{g}:s1"))
    kb.row(types.InlineKeyboardButton(text=("Нозад" if rofl else "Назад"), callback_data=f"more:g:{default_group}"))
    title = "Аставшиися пяры" if rofl else "Оставшиеся пары"
    await call.message.edit_text(f"<b>{title}</b>\n\n", reply_markup=kb.as_markup(), parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data.startswith("rem_show:"))
async def handle_rem_show(call: CallbackQuery):
    _, group, sem = call.data.split(":", 2)
    rofl = get_user_rofl_mode(call.from_user.id)
    await call.answer("Загружаю...")
    data = await asyncio.to_thread(fetch_remaining_pairs_sync, group, sem)
    sem_name = "1 семестр" if sem == "s1" else "2 семестр"
    if rofl:
        sem_name = rofl_replace(sem_name)
    lines = [f"<b>{'Аставшиися пяры' if rofl else 'Оставшиеся пары'} ({group}, {sem_name})</b>\n"]
    kb = InlineKeyboardBuilder()

    if not data:
        lines.append("Нет данных или не удалось распарсить.")
    else:
        for idx, item in enumerate(data):
            subj = item['subject']
            left_p = item['left_pairs']
            left_h = item['left_hours']
            tot_h = item['total_hours']
            line = f"• <b>{subj}</b>: "
            if left_p is not None and left_h is not None:
                line += f"осталось {left_p} пар ({left_h} ч из {tot_h} ч)"
            elif left_h is not None:
                line += f"осталось {left_h} ч из {tot_h} ч"
            else:
                line += "нет данных об остатке"
            if rofl:
                line = rofl_replace(line)
            lines.append(line)
            kb.row(types.InlineKeyboardButton(text=f"📅 {subj}", callback_data=f"rem_subj:{group}:{sem}:{idx}"))

    other_sem = "s2" if sem == "s1" else "s1"
    other_sem_name = "2 семестр" if sem == "s1" else "1 семестр"
    if rofl: other_sem_name = rofl_replace(other_sem_name)
    kb.row(types.InlineKeyboardButton(text=other_sem_name, callback_data=f"rem_show:{group}:{other_sem}"))
    kb.row(types.InlineKeyboardButton(text=("Другая група" if rofl else "Другая группа"), callback_data=f"rem_menu:{group}"))
    kb.row(types.InlineKeyboardButton(text=("Нозад" if rofl else "Назад"), callback_data=f"more:g:{group}"))
    await call.message.edit_text("\n".join(lines), reply_markup=kb.as_markup(), parse_mode="HTML")

@dp.callback_query(F.data.startswith("rem_subj:"))
async def handle_rem_subj(call: CallbackQuery):
    _, group, sem, idx_str = call.data.split(":", 3)
    idx = int(idx_str)
    rofl = get_user_rofl_mode(call.from_user.id)
    await call.answer("Загружаю даты...")
    all_data = await asyncio.to_thread(fetch_remaining_pairs_sync, group, sem)
    if idx >= len(all_data):
        await call.answer("Данные устарели, откройте заново", show_alert=True)
        return
    subj_data = all_data[idx]
    subj = subj_data['subject']
    dates = subj_data['dates']

    lines = [f"<b>{'Даты пяр' if rofl else 'Даты пар'} — {subj}</b>\n"]
    for d in dates:
        lines.append(d.strftime("%d.%m.%Y"))

    kb = InlineKeyboardBuilder()
    kb.row(types.InlineKeyboardButton(text=("Нозад" if rofl else "Назад"), callback_data=f"rem_show:{group}:{sem}"))
    await call.message.edit_text("\n".join(lines), reply_markup=kb.as_markup(), parse_mode="HTML")

async def main():
    logging.info("Бот запущен. Загружаю кэш...")
    load_state()
    load_schedule_cache()
    load_user_settings()
    await update_cache(notify=False)
    asyncio.create_task(background_scheduler())
    app = web.Application()
    app.router.add_post('/webhook/update', handle_webhook)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', WEBHOOK_PORT)
    await site.start()
    logging.info(f"Веб-сервер запущен на порту {WEBHOOK_PORT}.")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
