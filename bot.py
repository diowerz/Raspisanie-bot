import logging
import re
import asyncio
import os
import calendar
import time
import json
import html
from urllib.parse import unquote
import threading
from datetime import datetime, timedelta, date
from functools import lru_cache
from contextvars import ContextVar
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
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from icalendar import Calendar
import recurring_ical_events

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

try:
    import lxml  # noqa: F401  (если установлен, страницы разбираются в несколько раз быстрее)
    HTML_PARSER = "lxml"
except ImportError:
    HTML_PARSER = "html.parser"

BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("Переменная BOT_TOKEN не задана!")

BOT_USERNAME = os.environ.get("BOT_USERNAME", "raspisanie_app")
BASE_URL = "https://www.pilot-ipek.ru"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"}
PROXY_URL = os.environ.get("PROXY_URL")
PROXIES = {"http": PROXY_URL, "https": PROXY_URL} if PROXY_URL else None

GROUPS = ["И-26-1", "С-26-1", "И-26-3", "М-26-1", "О-26-1", "Ю-26-2"]
DEFAULT_GROUP = "И-26-1"
TEACHERS = ["Волкова", "Гончаренко", "Ефремова", "Михайлова", "Кузнецова", "Перевозчиков", "Рахимьянова", "Созонова", "Феденев", "Шахова", "Шкляева", "Шагиева", "Соковикова"]

OWNER_ID = int(os.environ.get("OWNER_ID", 5407664029))
SAMARA_TZ = ZoneInfo("Europe/Samara")
WEBHOOK_PORT = int(os.environ.get("PORT", 3000))

STANDARD_BELLS = [("1", "08:30 – 10:00"), ("2", "10:10 – 11:40"), ("3", "12:00 – 13:30"), ("4", "13:40 – 15:10"), ("5", "15:30 – 17:00"), ("6", "17:10 – 18:40"), ("7", "18:50 – 20:20")]
SATURDAY_BELLS = [("1", "08:30 – 10:00"), ("2", "10:05 – 11:35"), ("3", "11:55 – 13:25"), ("4", "13:30 – 15:00"), ("5", "15:05 – 16:35"), ("6", "16:40 – 18:10")]

logging.basicConfig(level=logging.INFO)
if not PROXY_URL:
    logging.warning("Переменная PROXY_URL не задана, запросы к сайту идут без прокси")
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

SCHEDULE_CACHE = {}
SUBSCRIBERS = set()
ALL_USERS = set()
LAST_NOTIF_MSGS = {}
ACTIVE_MESSAGES = {}
BELL_TIMES = {"11:30"}
LAST_GLOBAL_UPDATE = 0
UPDATE_LOCK = asyncio.Lock()
USER_SETTINGS = {}
REM_CACHE = {}
REM_CACHE_TTL = 300
REM_LOCKS = {}
CACHE_ONLY = ContextVar("cache_only", default=False)    # ночная перерисовка без похода на сайт
PAGE_HASH = {}              # отпечаток пар группы за день: по нему видно, что расписание изменилось
LAST_FAIL = 0.0
TEACHER_NAMES = {}          # «Фамилия» -> полные имена с сайта (бывает несколько написаний)
ROOMS = []                  # все кабинеты из списка на сайте
FETCHED_AT = {}             # когда реально получены данные: {(группа, дата): время}
EXAM_PAGE_TTL = 3 * 3600
CACHE_SAVE_EVERY = 30
CACHE_DIRTY = False
CACHE_SAVED_AT = 0.0
SIGNAL_TASK = None
SIGNAL_AGAIN = False
ICS_TTL = 2 * 3600          # календарь группы качаем не чаще раза в 2 часа
PAGE_TTL = 30 * 60          # страница дня (все группы сразу)
CACHE_TTL = 30 * 60         # после этого сегодняшние и будущие дни перепроверяются
ICS_RAW_CACHE = {}
ICS_PARSED_CACHE = {}
PAGE_CACHE = {}
CACHE_TS = {}
NOTIFIED = {}               # то, о чём уже сообщали: {(группа, дата): [пары]}
PARSER_VERSION = 5
NOTIFIED_GROUPS = set()     # группы, для которых уже есть точка отсчёта
FETCH_LOCKS = {}
FETCH_LOCKS_GUARD = threading.Lock()
DATA_LOCK = threading.Lock()
THREAD_LOCAL = threading.local()
FAIL_STREAK = 0
SITE_ALERT_SENT = False

DATA_DIR = os.getenv('DATA_DIR', '/app/data')
MESSAGES_FILE = os.path.join(DATA_DIR, 'active_messages.json')
SCHEDULE_CACHE_FILE = os.path.join(DATA_DIR, 'schedule_cache.json')
USER_SETTINGS_FILE = os.path.join(DATA_DIR, 'user_settings.json')
NOTIFIED_FILE = os.path.join(DATA_DIR, 'notified.json')
DIRECTORY_FILE = os.path.join(DATA_DIR, 'directory.json')

def register_user(user_id: int, save: bool = True):
    if user_id not in ALL_USERS:
        ALL_USERS.add(user_id)
        if save:
            save_state()

def load_state():
    global ACTIVE_MESSAGES, SUBSCRIBERS, ALL_USERS
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if os.path.exists(MESSAGES_FILE):
            with open(MESSAGES_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                ACTIVE_MESSAGES = {int(k): v for k, v in data.get('messages', {}).items()}
                SUBSCRIBERS = set(data.get('subscribers', []))
                ALL_USERS = set(data.get('all_users', []))
                ALL_USERS |= SUBSCRIBERS
                ALL_USERS |= set(ACTIVE_MESSAGES.keys())
    except Exception as e:
        logging.error(f"Ошибка загрузки состояния: {e}")

def save_state():
    _write_json(MESSAGES_FILE, {'messages': {str(k): v for k, v in ACTIVE_MESSAGES.items()},
                                'subscribers': list(SUBSCRIBERS), 'all_users': list(ALL_USERS)})

def load_user_settings():
    global USER_SETTINGS, ALL_USERS
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if os.path.exists(USER_SETTINGS_FILE):
            with open(USER_SETTINGS_FILE, 'r', encoding='utf-8') as f:
                USER_SETTINGS = json.load(f)
            for k in USER_SETTINGS.keys():
                if str(k).isdigit():
                    ALL_USERS.add(int(k))
    except Exception as e:
        logging.error(f"Ошибка загрузки настроек: {e}")

def save_user_settings():
    _write_json(USER_SETTINGS_FILE, USER_SETTINGS)

def _uid_dict(user_id):
    uid = str(user_id)
    if uid not in USER_SETTINGS:
        USER_SETTINGS[uid] = {}
    return USER_SETTINGS[uid]

def get_user_main_group(user_id: int) -> str:
    return USER_SETTINGS.get(str(user_id), {}).get("main_group", DEFAULT_GROUP)

def set_user_main_group(user_id: int, group: str):
    d = _uid_dict(user_id)
    d["main_group"] = group
    save_user_settings()

def get_user_extra_groups(user_id: int):
    v = USER_SETTINGS.get(str(user_id), {}).get("extra_groups", [])
    return v if isinstance(v, list) else []

def set_user_extra_groups(user_id: int, groups):
    d = _uid_dict(user_id)
    d["extra_groups"] = list(groups)
    save_user_settings()

def get_user_notif_enabled(user_id: int) -> bool:
    return USER_SETTINGS.get(str(user_id), {}).get("notif_enabled", True)

def set_user_notif_enabled(user_id: int, enabled: bool):
    d = _uid_dict(user_id)
    d["notif_enabled"] = enabled
    save_user_settings()

def get_user_rofl_mode(user_id: int) -> bool:
    return USER_SETTINGS.get(str(user_id), {}).get("rofl_mode", False)

def set_user_rofl_mode(user_id: int, enabled: bool):
    d = _uid_dict(user_id)
    d["rofl_mode"] = enabled
    save_user_settings()

def get_user_rofl_pairs(user_id: int) -> bool:
    return USER_SETTINGS.get(str(user_id), {}).get("rofl_pairs", False)

def set_user_rofl_pairs(user_id: int, enabled: bool):
    d = _uid_dict(user_id)
    d["rofl_pairs"] = enabled
    save_user_settings()

def get_user_hide_quick_groups(user_id: int) -> bool:
    return USER_SETTINGS.get(str(user_id), {}).get("hide_quick_groups", False)

def set_user_hide_quick_groups(user_id: int, enabled: bool):
    d = _uid_dict(user_id)
    d["hide_quick_groups"] = enabled
    save_user_settings()

def get_user_rofl_subjects(user_id: int) -> bool:
    # подпункт работает только вместе с основным рофлрежимом
    return get_user_rofl_mode(user_id) and get_user_rofl_pairs(user_id)

def get_user_flag(user_id: int, name: str, default: bool) -> bool:
    return USER_SETTINGS.get(str(user_id), {}).get(name, default)

def set_user_flag(user_id: int, name: str, value: bool):
    _uid_dict(user_id)[name] = value
    save_user_settings()

def _write_json(path, data):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        temp = path + '.tmp'
        with open(temp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(temp, path)
    except Exception as e:
        logging.error(f"Ошибка записи {path}: {e}")

def _read_json(path, default):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        logging.error(f"Ошибка чтения {path}: {e}")
        return default

# ---------- списки групп и преподавателей с сайта ----------
GROUP_RE = re.compile(r'(?<![а-яёa-z0-9])\d?[а-яё]{1,6}-(\d{2})-\d{1,2}[а-яё]{0,2}(?![а-яё0-9])', re.IGNORECASE)
TEACHER_RE = re.compile(r'([А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?)\s+[А-ЯЁ]\.\s?[А-ЯЁ]\.')

def _add_to_directory(groups, teachers) -> bool:
    with DATA_LOCK:
        known = {_normalize_group(g) for g in GROUPS}
        new_groups = sorted(g for g in set(groups) if _normalize_group(g) not in known)
        # если полный список преподавателей уже есть, угадывать фамилии по тексту не нужно
        new_teachers = set() if TEACHER_NAMES else set(teachers) - set(TEACHERS)
        GROUPS.extend(new_groups)
        if new_teachers:
            TEACHERS[:] = sorted(set(TEACHERS) | new_teachers)
        return bool(new_groups or new_teachers)

def _parse_picks(soup):
    """Готовые списки из <script id="picks">: группы, преподаватели (полное имя), кабинеты."""
    tag = soup.find("script", id="picks")
    if tag is None or not tag.string:
        return None
    try:
        data = json.loads(tag.string)
        return {kind: [str(item[0]).strip() for item in data[kind]["items"] if item and str(item[0]).strip()]
                for kind in ("group", "teacher", "room")}
    except (ValueError, KeyError, TypeError, IndexError):
        return None

def _teacher_keys(full_names):
    """Ключ преподавателя = фамилия. Однофамильцев с разными инициалами различаем по инициалам."""
    by_surname = {}
    for full in full_names:
        parts = full.replace(".", ". ").split()
        if parts:
            initials = "".join(p[0] + "." for p in parts[1:3])
            by_surname.setdefault(parts[0], []).append((initials, full))
    result = {}
    for surname, items in by_surname.items():
        several = len({ini[:2] for ini, _ in items if ini}) > 1
        for initials, full in items:
            key = f"{surname} {initials}" if several and initials else surname
            result.setdefault(key, []).append(full)
    for names in result.values():
        names.sort(key=len, reverse=True)
    return result

def _directory_data():
    return {'groups': GROUPS, 'teachers': TEACHERS, 'teacher_names': TEACHER_NAMES, 'rooms': ROOMS}

def _apply_picks(picks) -> bool:
    with DATA_LOCK:
        before_state = json.dumps(_directory_data(), ensure_ascii=False, sort_keys=True)
        known = {_normalize_group(g) for g in GROUPS}
        GROUPS.extend(sorted(g for g in set(picks["group"]) if _normalize_group(g) not in known))
        names = _teacher_keys(picks["teacher"])
        if names:
            TEACHER_NAMES.update(names)          # без clear(): другие потоки читают словарь
            for gone in [k for k in TEACHER_NAMES if k not in names]:
                TEACHER_NAMES.pop(gone, None)
            TEACHERS[:] = sorted(names)
        if picks["room"]:
            ROOMS[:] = picks["room"]
        return before_state != json.dumps(_directory_data(), ensure_ascii=False, sort_keys=True)

def _extract_groups(raw: str):
    """Все названия групп из кода страницы: текст, атрибуты, ссылки, списки, скрипты."""
    text = html.unescape(unquote(raw))
    text = re.sub(r'\\u([0-9a-fA-F]{4})', lambda m: chr(int(m.group(1), 16)), text)
    text = re.sub('[\u2010-\u2015\u2212]', '-', text)
    year = now_samara().year % 100
    found = {}
    for m in GROUP_RE.finditer(text):
        if not year - 5 <= int(m.group(1)) <= year:
            continue
        name = m.group(0)
        key = _normalize_group(name)
        # вариант с заглавными буквами лучше, чем записанный целиком строчными
        if key not in found or found[key].islower():
            found[key] = name
    return [n.upper() if n.islower() else n for n in found.values()]

def _discover(soup, raw):
    picks = _parse_picks(soup)
    if picks:
        changed = _apply_picks(picks)
    else:
        teachers = [] if TEACHER_NAMES else TEACHER_RE.findall(soup.get_text(" ", strip=True))
        changed = _add_to_directory(_extract_groups(raw), teachers)
    if changed:
        _write_json(DIRECTORY_FILE, _directory_data())
    return bool(picks)

DIRECTORY_URLS = ["/rasp/", "/rasp/?m=group", "/rasp/?tab=exams", "/rasp/?m=teacher"]
DIRECTORY_REFRESHED = 0

def refresh_directory():
    """Раз в 12 часов читает списки всех групп, преподавателей и кабинетов."""
    global DIRECTORY_REFRESHED
    report, main_page = [], None
    for path in DIRECTORY_URLS:
        try:
            r = _session().get(BASE_URL + path, timeout=15)
            r.encoding = "utf-8"
            if r.status_code != 200:
                report.append(f"{path}: ответ {r.status_code}")
                continue
            report.append(f"{path}: групп найдено {len(_extract_groups(r.text))}")
            main_page = main_page or r.text
            complete = _discover(BeautifulSoup(r.text, HTML_PARSER), r.text)
            DIRECTORY_REFRESHED = time.time()
            if complete:
                break          # полный список получен, остальные страницы не нужны
        except Exception as e:
            report.append(f"{path}: ошибка {type(e).__name__}")
    if not DIRECTORY_REFRESHED:
        DIRECTORY_REFRESHED = time.time() - 11 * 3600      # повторим через час
    return report, main_page

def load_directory():
    data = _read_json(DIRECTORY_FILE, {})
    names = data.get('teacher_names') or {}
    if names:
        TEACHER_NAMES.update(names)
        TEACHERS[:] = sorted(names)
    ROOMS[:] = data.get('rooms', [])
    _add_to_directory(data.get('groups', []), data.get('teachers', []))

# ---------- API: всё расписание одним файлом для виджета и любых клиентов ----------
API_FILE = os.path.join(DATA_DIR, 'api.json')
API_LOCK = threading.Lock()
API_DATA = {"max": "", "checked": 0, "days": {}}     # days: дата -> {"updated": unix, "groups": {группа: [пары]}}
API_ARCHIVE = {}        # прошедшие дни по запросу (?from=...), только в памяти
API_BUDGET = []         # когда ради таких запросов ходили на сайт
API_BUDGET_PER_HOUR = 30    # API открытое: чужие запросы не должны довести до бана по IP
API_SUBGROUP = re.compile(r'\s*\(?(п/гр\s*[\d, ]*\d)\)?')

def _api_lesson(lesson) -> dict:
    teacher, note, subgroup = lesson["teacher"] or "", lesson["note"] or "", ""
    found = API_SUBGROUP.search(teacher) or API_SUBGROUP.search(note)
    if found:
        subgroup = found.group(1)
        teacher = API_SUBGROUP.sub("", teacher).strip(" ,")
        note = API_SUBGROUP.sub("", note).strip(" ,")
    start, end = lesson["start_time"], lesson["end_time"]
    return {"n": lesson["pair_num"], "s": start.hour * 60 + start.minute, "e": end.hour * 60 + end.minute,
            "j": lesson["subject"], "c": lesson["cabinet"] or "", "t": teacher, "m": note,
            "sg": subgroup, "d": bool(lesson["is_distance"])}

def api_collect(soup, date_str):
    """Вызывается после каждой удачной загрузки страницы дня. Отдельных запросов к сайту API не делает."""
    field = soup.find("input", id="d")
    cards = soup.find_all("section", class_="card")
    if field is None and not cards and not _is_empty_day(soup):
        return                                  # это не страница расписания
    with API_LOCK:
        API_DATA["checked"] = int(time.time())  # сайт отвечает, даже если на эту дату ничего не выложено
        if field is not None and field.get("max"):
            API_DATA["max"] = field["max"]
    # сайт подставил другой день или расписания на дату нет
    other_day = field is not None and field.get("value") and field["value"] != date_str
    if other_day or (not cards and not _is_empty_day(soup)):
        with API_LOCK:
            _write_json(API_FILE, API_DATA)
        return
    groups = {}
    for card in cards:
        keys = dict.fromkeys(_normalize_group(word) for word in card.get("data-n", "").split())
        lessons = [_api_lesson(l) for l in _slot_lessons(card, False)]
        for key in keys:
            if any(ch.isdigit() for ch in key):
                groups[key] = lessons
    today = datetime.now(SAMARA_TZ).strftime("%Y-%m-%d")
    with API_LOCK:
        entry = {"updated": int(time.time()), "groups": groups}
        if date_str < today:
            API_ARCHIVE[date_str] = entry
            while len(API_ARCHIVE) > 40:
                del API_ARCHIVE[next(iter(API_ARCHIVE))]
        else:
            API_DATA["days"][date_str] = entry
        for old in [d for d in API_DATA["days"] if d < today]:
            del API_DATA["days"][old]
        _write_json(API_FILE, API_DATA)

def api_load():
    data = _read_json(API_FILE, {})
    if isinstance(data.get("days"), dict):
        API_DATA.update(data)

def _api_dates(start: str, today) -> list:
    """7 дней начиная со start без воскресений. Пусто, если дата неверная или слишком далёкая."""
    try:
        first = datetime.strptime(start, "%Y-%m-%d").date()
    except ValueError:
        return []
    if not -200 <= (first - today).days <= 14:
        return []
    days = [first + timedelta(days=i) for i in range(7)]
    return [d.strftime("%Y-%m-%d") for d in days if d.weekday() != 6]

async def _api_fetch(dates: list):
    """Догружает с сайта только те даты, которых ещё нет, и не чаще лимита."""
    now_ts = time.time()
    API_BUDGET[:] = [t for t in API_BUDGET if now_ts - t < 3600]
    missing = [d for d in dates if d not in API_ARCHIVE and d not in API_DATA["days"]]
    missing = missing[:max(0, API_BUDGET_PER_HOUR - len(API_BUDGET))]
    API_BUDGET.extend([now_ts] * len(missing))
    sem = asyncio.Semaphore(3)
    async def load(d):
        async with sem:
            soup = await asyncio.to_thread(get_day_page, day_url(d), 6 * 3600)
            if soup is not None and d not in API_ARCHIVE:
                api_collect(soup, d)        # страница могла прийти из кэша бота
    await asyncio.gather(*[load(d) for d in missing], return_exceptions=True)

async def handle_api(request):
    """GET /api/schedule                      все группы, с сегодняшнего дня
    GET /api/schedule?group=И-26-1            одна группа
    GET /api/schedule?group=И-26-1&from=2026-10-23   неделя с этой даты (для проверки)"""
    wanted = _normalize_group(request.query.get("group", ""))
    today = now_samara().strftime("%Y-%m-%d")
    dates = _api_dates(request.query.get("from", ""), now_samara().date())
    if dates:
        await _api_fetch(dates)
    with API_LOCK:
        if dates:
            known = {**API_ARCHIVE, **API_DATA["days"]}
            days = {d: known[d] for d in dates if d in known}
        else:
            days = {d: v for d, v in sorted(API_DATA["days"].items()) if d >= today}
        published, checked = API_DATA["max"], API_DATA["checked"]
    if wanted:
        days = {d: {"updated": v["updated"], "groups": {wanted: v["groups"].get(wanted, [])}}
                for d, v in days.items()}
    body = {"v": 1, "max": published, "checked": checked, "days": days}
    return web.json_response(body, dumps=lambda o: json.dumps(o, ensure_ascii=False, separators=(",", ":")),
                             headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"})

# ---------- загрузка с сайта ----------
class DayResult(list):
    partial = False      # не загрузился календарь
    suspicious = False   # на странице вообще не нашлось карточек
    fetched_at = None

def _session():
    if not hasattr(THREAD_LOCAL, 'session'):
        session = requests.Session()
        session.headers.update(HEADERS)
        if PROXIES:
            session.proxies.update(PROXIES)
        session.verify = False
        THREAD_LOCAL.session = session
    return THREAD_LOCAL.session

def _lock_for(key):
    with FETCH_LOCKS_GUARD:
        return FETCH_LOCKS.setdefault(key, threading.Lock())

def _note_site_result(ok: bool):
    global FAIL_STREAK, LAST_FAIL
    with DATA_LOCK:
        FAIL_STREAK = 0 if ok else FAIL_STREAK + 1
        if not ok:
            LAST_FAIL = time.time()

def get_day_page(url: str, max_age: float = PAGE_TTL):
    """Разобранная страница дня или None. Один запрос на все группы."""
    with _lock_for(url):
        entry = PAGE_CACHE.get(url)
        if entry:
            age = time.time() - entry[0]
            if entry[1] is None and age < 30 and max_age > 0:
                return None
            if entry[1] is not None and age <= max_age:
                return entry[1]
        # сигнал и «Обновить день» (max_age=0) проходят всегда
        if max_age > 0 and FAIL_STREAK >= 3 and time.time() - LAST_FAIL < 30:
            return None
        soup = None
        try:
            r = _session().get(url, timeout=15)
            r.encoding = "utf-8"
            if r.status_code == 200:
                soup = BeautifulSoup(r.text, HTML_PARSER)
            else:
                logging.error(f"Сайт ответил {r.status_code}: {url}")
        except Exception as e:
            logging.error(f"Network error: {e}")
        _note_site_result(soup is not None)
        with DATA_LOCK:          # страницы грузятся из разных потоков
            PAGE_CACHE[url] = (time.time(), soup)
            while len(PAGE_CACHE) > 32:
                PAGE_CACHE.pop(min(PAGE_CACHE, key=lambda k: PAGE_CACHE[k][0]), None)
        if soup is not None and url.startswith(f"{BASE_URL}/rasp/?d="):
            _discover(soup, r.text)
            try:
                api_collect(soup, url[-10:])
            except Exception as e:          # API не должен ломать бота
                logging.error(f"Ошибка API: {e}")
        return soup

def _page_time(url):
    entry = PAGE_CACHE.get(url)
    return entry[0] if entry else time.time()

def day_url(date_str: str) -> str:
    return f"{BASE_URL}/rasp/?d={date_str}"

def get_ics_calendar(group: str, max_age: float = ICS_TTL):
    """(время загрузки, календарь). Календарь None, если скачать не удалось."""
    with _lock_for("ics:" + group):
        entry = ICS_RAW_CACHE.get(group)
        now_ts = time.time()
        if entry and now_ts - entry[0] <= max_age:
            return entry[0], entry[1]
        if entry and now_ts - entry[2] < 60:
            return entry[0], entry[1]
        cal = None
        try:
            r = _session().get(f"{BASE_URL}/rasp/cal/group/{quote(group)}.ics", timeout=20)
            if r.status_code == 200:
                cal = Calendar.from_ical(r.content)
            elif r.status_code == 404:
                cal = False      # у группы нет календаря
            else:
                logging.error(f"ICS fetch error: status {r.status_code}")
        except Exception as e:
            logging.error(f"ICS fetch error: {e}")
        if cal is None:
            old_ts, old_cal = (entry[0], entry[1]) if entry else (0, None)
            ICS_RAW_CACHE[group] = (old_ts, old_cal, now_ts)
            return old_ts, old_cal
        ICS_RAW_CACHE[group] = (now_ts, cal, now_ts)
        return now_ts, cal

def load_schedule_cache():
    global SCHEDULE_CACHE, BELL_TIMES
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if not os.path.exists(SCHEDULE_CACHE_FILE):
            return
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

def save_schedule_cache(force=False):
    """Пишет кэш расписания не чаще раза в CACHE_SAVE_EVERY секунд."""
    global CACHE_DIRTY, CACHE_SAVED_AT
    if not force and time.time() - CACHE_SAVED_AT < CACHE_SAVE_EVERY:
        CACHE_DIRTY = True
        return
    CACHE_DIRTY, CACHE_SAVED_AT = False, time.time()
    entries = []
    for (entity, date_str), lessons in list(SCHEDULE_CACHE.items()):
        serialized = [dict(l, start_time=l['start_time'].strftime('%H:%M'), end_time=l['end_time'].strftime('%H:%M'))
                      for l in lessons]
        entries.append({'entity': entity, 'date': date_str, 'lessons': serialized})
    _write_json(SCHEDULE_CACHE_FILE, {'entries': entries})

ROFL_REPLACEMENTS = {
    "ОСТАВШИЕСЯ ПАРЫ": "АСТАВШИИСЯ ПЯРЫ", "Оставшиеся пары": "Аставшиися пяры", "оставшиеся пары": "аставшиися пяры",
    "Главное меню": "Главнае миню", "Прочее": "Прачие", "Выберите действие": "Выберити действее",
    "учебный год": "учыбный год", "1 семестр": "1 симестр", "2 семестр": "2 симестр", "семестр": "симестр",
    "план выполнен": "план выпалнин", "план набран с будущими парами": "план набран с будищими пярами",
    "план набран с будущими": "план набран с будищими", "последняя": "послидняя", "впереди": "фпириди",
    "осталось": "асталось", "Итого": "Итога", "Пока пусто": "Пока пуста",
    "несколько пар в день — номера пар": "нискалька пяр ф динь — номера пяр",
    "К списку предметов": "К списку приподов", "Другая группа": "Другая група",
    "Появилось новое расписание": "Паявилось новае расписане",
    "Изменилось существующее расписание": "Изменилось сущиствующее расписане",
    "Расписание на": "Расписане на", "Занятий нет": "Зонятий нет", "Преподаватель": "Приподаватель",
    "Группа": "Група", "Обновлено:": "Обновлино:", "Обновить день": "Обновлить динь", "Обновить": "Обновлить",
    "Все преподаватели": "Вси приподы", "Все группы": "Вси групи", "Оставшиеся": "Аставшиися",
    "Настройки": "Настройке", "Уведомления": "Увидомления", "Основная группа": "Аснавная група",
    "Рофлрежим": "Рофларежым", "К текущему": "К типерешнему", "Пред. день": "Прид. динь", "След. день": "Слид. динь",
    "Выберите группу": "Выберити групу", "Выберите преподавателя": "Выберити припода",
    "Выберите дату": "Выберити дяту", "Выбрать дату": "Вибрать дяту", "Событие": "сабыте", "Назад": "Нозад",
    "пара": "пяра", "пары": "пяры", "пар": "пяр", "день": "динь", "января": "янворя", "февраля": "фивраля",
    "марта": "морта", "апреля": "априля", "мая": "моя", "июня": "йуня", "июля": "йуля", "августа": "офгуста",
    "сентября": "синтьабря", "октября": "актября", "ноября": "ноябня", "декабря": "дикобря",
    "понедельник": "понидельник", "вторник": "фторник", "среда": "срида", "четверг": "читверг",
    "пятница": "питница", "суббота": "субота", "воскресенье": "васкрисенье",

    "Вид бота: лёгкий": "Вид бота: лёхкий", "Вид бота: полный": "Вид бота: жырный", "Вид бота": "Вид бота",
    "лёгкий, только расписание": "лёхкий, толька расписане", "полный": "жырный",
    "2 пара до 11:30 (по факту)": "2 пяра да 11:30 (па факту)", "2 пара до 11:40 (по расписанию)": "2 пяра да 11:40 (па расписаню)",
    "Поделиться расписанием": "Паделицца расписанем",
    "окно": "акно",
    "Кнопки под расписанием": "Кнопачки пад расписанем", "Быстрые группы": "Быстрыи групы", "Отдельной строкой": "Атдельнай строчкой",
    "Убрать": "Убрать нафиг", "Сбросить как было": "Вирнуть как было",
    "Сверху показано, как стоят кнопки. Нажми на кнопку, потом двигай её стрелками или убери.": "Сверху видна, как стоят кнопачки. Тыкни кнопачку, патом двигай стрелачками или убири.",
    "Убранные кнопки возвращаются через «+». «Настройки» убрать нельзя.": "Убраныи вазвращаюцца чериз «+». «Настройке» убрать низя.",
    "Расписание кабинета": "Расписане кабенета", "Свободно кабинетов": "Пустых кабенетов", "занято": "занята", "Залы и прочее": "Залы и прачие",
    "Заняты": "Заниты", "Этаж": "Итаж", "Свободны": "Свабодны", "свободен": "свабоден", "Кабинеты": "Кабенеты", "Кабинет": "Кабенет", "Кто": "Хто",
    "Выбери кабинет:": "Выбири кабенет:", "Список кабинетов не загрузился, попробуй позже.": "Кабенеты ни загрузились, папробуй пожжэ.",
    "Весь день свободен по расписанию.": "Весь динь пустой па расписаню.", "каб.": "каб.",
    "Когда следующая пара": "Кагда следущая пяра", "Позже (кабинет ещё не выложен)": "Пожжэ (кабенет ищё ни выложен)",
    "Дальше пар не стоит": "Дальшэ пяр нету", "консультация": "кансультацыя", "Когда": "Кагда", "Где и кто": "Гди и хто",
    "Не удалось получить список предметов, попробуй позже.": "Придметы ни загрузились, папробуй пожжэ.",
    "Красивый вид": "Красивай вид", "Выбери, где показывать таблицы.": "Выбири, гди паказывать таблецы.",
    "Если сообщения перестали показываться, отправь": "Если саабщения пирестали паказываца, атправь", "Расписание на день": "Расписане на динь", "Время": "Вримя", "Предмет": "Придмет", "Где": "Гди",
    "Впереди пока ничего нет.": "Впириди пака пуста.",
    "Не удалось загрузить расписание, сайт не отвечает. Нажми «Обновить день».": "Расписане ни загрузилось, сайтек прилёг. Жмакни «Обновлить динь».",
    "не загрузилось": "ни загрузилось", "Свободные кабинеты": "Свабодныи кабенеты", "Ищу свободные кабинеты...": "Ищу пустыи кабенеты...",
    "В этот день пар нет, все кабинеты свободны по расписанию.": "В этат динь пяр нету, все кабенеты пустыи.",
    "Свободны по расписанию. Кабинет может быть закрыт.": "Свабодны па расписаню. Кабенет можыт быть закрыт.",
    "Свободных кабинетов нет.": "Пустых кабенетов нету.", "Ещё свободны": "Ищё свабодны", "этаж": "итаж",
    "Следующий день": "Следущий динь", "Понедельник": "Понидельник", "Сегодня": "Сиводня",
    "Предметы преподавателя": "Придметы припода", "Открыть расписание": "Аткрыть расписане",
    "ещё предметов": "ищё придметов", "Что-то пошло не так, попробуй ещё раз.": "Чота сламалось, тыкни ищё раз.",
    "Нажми, чтобы отправить расписание в чат.": "Жмакни, штоб кинуть расписане в чат.",
    "Консультации и экзамены впереди": "Кансультацыи и икзамены фпириди",
    "консультации и экзамены": "кансультацыи и икзамены", "прошло": "прашло", "Прошедшие": "Пратухшие", "Дата": "Дята", "Месяц": "Месиц",
    "Числа": "Чисила", "Подробно": "Падробна", "Было": "Была", "Осталось": "Асталось", "Впереди": "Фпириди",
    "Где препод сейчас: выберите фамилию": "Гди припод ща: выбери фамилею",
    "Где препод сейчас": "Гди припод ща", "сегодня": "сиводня", "Пар в расписании нет.": "Пяр нету, чиль.",
    "Сайт не отвечает, попробуй позже.": "Сайтек прилёг, папробуй пожжэ.",
    "Ищу...": "Ищу припода...", "Загружаю неделю...": "Гружу нидилю...", "Загружаю даты...": "Гружу дяты...",
    "Загружаю...": "Гружу...", "кабинет не указан": "кабенет хз", "дистанционно": "дистанцыонна", "дист.": "дист.",
    "Экзамены и консультации: выберите группу": "Игзамины и кансультацыи: выбери групу",
    "Экзамены и консультации": "Игзамины и кансультацыи",
    "Не удалось загрузить календарь, попробуй позже.": "Колиндарь ни загрузился, папробуй пожжэ.",
    "В календаре группы пока ничего нет.": "В колиндаре пока пустата.",
    "Кнопка «Неделя»": "Кнопачка «Нидиля»", "Прошлая неделя": "Прошлоя нидиля", "Эта неделя": "Эта нидиля",
    "Следующая неделя": "Следущая нидиля", "Неделя": "Нидиля", "нет занятий": "зонятий нет",
    "Календарь на телефон": "Колиндарь на тилифон",
    "Скопируй ссылку и добавь в приложении календаря как подписку по URL.": "Скапируй сылку и дабавь в колиндарь падпиской па URL.",
    "Google Календарь: на сайте": "Гугол Колиндарь: на сайте", "«Другие календари» → «Добавить по URL».": "«Другие календари» → «Добавить по URL» (вот туды).",
    "iPhone: Настройки → Календарь → Учётные записи → Подписной календарь.": "Яблакафон: Настройки → Календарь → Учётные записи → Подписной календарь.",
    "Все кнопки": "Вси кнопачки", "Инлайн-режим расписания": "Инлайн-рижим расписаня", "Инлайн-режим": "Инлайн-рижим",
    "Скрыть быстрые группы": "Спрятать быстрыи групы", "«К текущему»: открытая": "«К типерешнему»: аткрытая",
    "«К текущему»: основная": "«К типерешнему»: аснавная", "[Вкл]": "[Вкл!]", "[Выкл]": "[Выкл :(]",
    "Основная группа": "Аснавная група", "Это основная группа": "Эта аснавная група", "Доп. группы очищены": "Доп. групы пачищины",
    "Очистить доп. группы": "Пачистить доп. групы", "Доп. группы": "Доп. групы", "Другие группы": "Астальные групы",
    "курс": "курц", "осн.": "асн.", "Выбраны": "Вибраны", "Выбрана": "Вибрана",
    "Обновление уже идет...": "Уже абнавляю, падажди...", "Запускаю глобальное обновление...": "Запускаю обнавлению усего...",
    "Обновляю данные...": "Абнавляю даные...", "Обновляю выбранный день...": "Абнавляю динь...", "Открываю день...": "Аткрываю динь...",
    "Отменено": "Атминино", "Да, обновить": "Да, абнавить", "Отмена": "Атмена", "Подтверждение": "Падтвиржение",
    "Кэш обновлялся недавно (осталось ждать": "Кэш недавна абнавлялся (ждать ищё", "Точно обновить данные с сайта?": "Точна абнавлять с сайта?",
    "Быстрые группы скрыты": "Быстрыи групы спрятаны", "Быстрые группы показаны": "Быстрыи групы паказаны",
    "Рофлрежим переключен": "Рофларежым переключён", "Рофлорежим для пар переключен": "Рофлорежим для пяр переключён",
    "Сначала включи рофлрежим": "Снячала включи рофларежым", "Данные устарели, откройте заново": "Даные пратухли, аткрой занава",
    "Уведомления теперь в настройках": "Увидомления типерь в настройках",
    "убрали": "убралеи", "добавили": "дабавили", "теперь дистанционно": "типерь дистанцыонна", "теперь очно": "типерь вочна",
    "пометка": "паметка", "убрана": "убрали ваще", "конец": "канец", "начало": "начяло", "включены": "включины",
    "выключены": "выключины", "включено": "включино", "выключено": "выключино", "включен": "фключён",
    "Январь": "Янворь", "Февраль": "Фивраль", "Март": "Морт", "Апрель": "Апрэль", "Май": "Мой", "Июнь": "Йунь",
    "Июль": "Йуль", "Август": "Офгуст", "Сентябрь": "Синтьябрь", "Октябрь": "Актябрь", "Ноябрь": "Ноябнь", "Декабрь": "Дикобрь",
}

ROFL_SUBJECT_REPLACEMENTS = {
    "физическая культура": "физичиская культура",
    "математика": "матиматика",
    "история": "исторея",
    "литература": "литиратура",
    "русский язык": "руский изык",
    "иностранный язык": "иностраный изык",
    "информатика": "информатека",
    "биология": "беология",
    "география": "геаграфия",
    "химия": "хемия",
    "обществознание": "общиствознание",
    "обзр": "обзыр",
    "физика": "фезика",
    "разговоры о важном": "разгаворы а важном",
    "час общения": "час абщения",
    "консультация": "кансультация",
}

ROFL_ORDER = []   # заполняется ниже, после всех словарей

@lru_cache(maxsize=2048)
def rofl_replace(text: str) -> str:
    if not text:
        return text
    result = text
    for old in ROFL_ORDER:
        result = result.replace(old, ROFL_REPLACEMENTS[old])
    return result

def ui(user_id, text: str) -> str:
    """Надпись интерфейса с учётом рофлрежима. Фамилии, группы и ссылки сюда не передавать."""
    return rofl_replace(text) if get_user_rofl_mode(user_id) else text

def _keep_case(src: str, new: str) -> str:
    if src.isupper() and len(src) > 1:
        return new.upper()
    if src[:1].isupper():
        return new[:1].upper() + new[1:]
    return new

def _soft_distort_word(match) -> str:
    word = match.group(0)
    for old, new in (("о", "а"), ("и", "е"), ("е", "и")):
        pos = word.find(old, 1)
        if pos != -1:
            return word[:pos] + new + word[pos + 1:]
    return word

@lru_cache(maxsize=2048)
def rofl_replace_subject(text: str) -> str:
    if not text:
        return text
    result = text
    found = False
    for old, new in sorted(ROFL_SUBJECT_REPLACEMENTS.items(), key=lambda x: len(x[0]), reverse=True):
        result, n = re.subn(rf"(?<![а-яё]){re.escape(old)}(?![а-яё])", lambda m: _keep_case(m.group(0), new), result, flags=re.IGNORECASE)
        found = found or n > 0
    if not found:
        # предмета нет в списке: меняем по одной гласной в длинных словах
        result = re.sub(r"[А-Яа-яЁё]{6,}", _soft_distort_word, result)
    return result

ROFL_ORDER.extend(sorted(ROFL_REPLACEMENTS, key=len, reverse=True))

def now_samara():
    return datetime.now(SAMARA_TZ)

def _shift_date(d, delta):
    result = d + timedelta(days=delta)
    while result.weekday() == 6:
        result += timedelta(days=delta)
    return result

def _is_class_hours(now):
    wd = now.weekday()
    if wd == 6:
        return False
    bells = SATURDAY_BELLS if wd == 5 else STANDARD_BELLS
    times = []
    for _, rng in bells:
        for hh, mm in re.findall(r'(\d{1,2}):(\d{2})', rng):
            times.append((int(hh), int(mm)))
    if not times:
        return False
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
    if not cab:
        return ""
    c_low = cab.lower()
    if c_low.startswith("каб"):
        return cab[0].lower() + cab[1:]
    if any(w in c_low for w in ["зал", "библиотека", "лаборатория", "мастерская", "бассейн", "актовый", "сигма", "кт", "коворкинг", "студия", "площадка", "стадион", "корпус"]):
        return cab
    if re.search(r'\d', cab):
        return f"каб. {cab}"
    return cab

def _normalize_group(s: str) -> str:
    return re.sub(r'[^a-zA-Zа-яА-Я0-9]', '', s).lower().replace('ё', 'е')

def _normalize_subject(s: str) -> str:
    s = s.lower().replace('ё', 'е')
    s = re.sub(r'\(?\s*п/гр[^)]*\)?', ' ', s)
    s = re.sub(r'подгр[^)]*', ' ', s)
    s = s.split(' · ')[0]
    s = re.sub(r'[^a-zа-я0-9 ]', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()

def _split_subject_note(s: str):
    if not s:
        return "", None
    m = re.search(r'\s*\((консультация|конс\.?|экзамен|зач[её]т|впр|кр|срез|тест)\)\s*$', s, re.IGNORECASE)
    if m:
        note = m.group(1).strip()
        base = s[:m.start()].strip()
        return base, note
    return s.strip(), None

def _progress_bar(done, total, width=10):
    if not total or total <= 0:
        return "▱" * width
    ratio = max(0.0, min(1.0, done / total))
    filled = int(round(ratio * width))
    return "▰" * filled + "▱" * (width - filled)

def _period_for_date(d):
    if isinstance(d, datetime):
        d = d.date()
    if d.month >= 9 or d.month == 1:
        return "s1"
    if 2 <= d.month <= 7:
        return "s2"
    return "s1"

def _pair_num_from_time(t):
    for num_str, rng in STANDARD_BELLS + SATURDAY_BELLS:
        tm = re.search(r'(\d{1,2}):(\d{2})', rng)
        if not tm:
            continue
        hh = int(tm.group(1))
        mm = int(tm.group(2))
        start_min = hh * 60 + mm
        cur = t.hour * 60 + t.minute
        if abs(cur - start_min) <= 10:
            return int(num_str)
    return 0

def user_lessons(user_id, lessons):
    """Пары с учётом настройки «2 пара до»: по расписанию 11:40, по факту 11:30."""
    if not user_id or not get_user_flag(user_id, "early_end", False):
        return lessons
    return [dict(l, end_time=_early_end(l['end_time'])) for l in lessons]

def windows_before(lessons, day, early=False):
    """{индекс пары: [(номер, начало, конец) окон перед ней]}. Окно — пропущенный номер между парами."""
    bells = dict(SATURDAY_BELLS if day.weekday() == 5 else STANDARD_BELLS)
    result, previous = {}, 0
    for index, lesson in enumerate(lessons):
        number = lesson.get('pair_num') or 0
        if not number:
            continue          # событие вне сетки пар
        for missing in range(previous + 1, number) if previous else ():
            if str(missing) in bells:
                start, end = [datetime.strptime(x.strip(), "%H:%M").time() for x in bells[str(missing)].split("–")]
                result.setdefault(index, []).append((missing, start, _early_end(end) if early else end))
        previous = max(previous, number)
    return result

def _early_end(t):
    if t.hour == 11 and t.minute == 40:
        return t.replace(minute=30)
    return t

def _fetch_ics_dates_map(group: str, period: str, max_age: float = ICS_TTL):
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
    fetched_at, cal = get_ics_calendar(group, max_age)
    if cal is None:
        return None
    if cal is False:
        return {}
    cached = ICS_PARSED_CACHE.get((group, period))
    if cached and cached[0] == fetched_at:
        return cached[1]
    try:
        expanded = recurring_ical_events.of(cal).between(start_dt, end_dt)
    except Exception as e:
        logging.error(f"ICS parse/expand error: {e}")
        return None
    result = {}
    for ev in expanded:
        summary = str(ev.get('SUMMARY', '')).strip()
        if not summary:
            continue
        base = summary.split(" · ")[0].strip()
        low = base.lower()
        if "разговоры о важном" in low or "час общения" in low:
            continue
        dtstart = ev.get('DTSTART')
        dtend = ev.get('DTEND')
        if not dtstart:
            continue
        start = dtstart.dt
        if isinstance(start, datetime):
            if start.tzinfo is None:
                start = start.replace(tzinfo=SAMARA_TZ)
        else:
            start = datetime.combine(start, datetime.min.time(), tzinfo=SAMARA_TZ)
        if dtend is not None:
            end = dtend.dt
            if isinstance(end, datetime):
                if end.tzinfo is None:
                    end = end.replace(tzinfo=SAMARA_TZ)
            else:
                end = datetime.combine(end, datetime.min.time(), tzinfo=SAMARA_TZ)
        else:
            end = start + timedelta(hours=1, minutes=30)
        subject, note = _split_subject_note(base)
        key = _normalize_subject(subject)
        if key not in result:
            result[key] = {'subject': subject, 'counts': {}, 'events': [], 'seen': set(), 'notes': {}}
        slot_key = (start.replace(second=0, microsecond=0), end.replace(second=0, microsecond=0))
        # пометку храним для конкретной пары, а не для всего предмета
        if note:
            result[key]['notes'].setdefault(slot_key, set()).add(note)
        if slot_key in result[key]['seen']:
            continue
        result[key]['seen'].add(slot_key)
        d = start.date()
        result[key]['counts'][d] = result[key]['counts'].get(d, 0) + 1
        result[key]['events'].append((start, end))
    for k in list(result.keys()):
        result[k].pop('seen', None)
    ICS_PARSED_CACHE[(group, period)] = (fetched_at, result)
    return result


EXAM_WORDS = re.compile(r'экзамен|зач[её]т|консультац|аттестац|квалификац', re.IGNORECASE)
MARK_WORDS = re.compile(r'^(пересдач|консультац|экзамен$|зач[её]т$|диф\.?\s*зач[её]т|аттестац|комиссия)', re.IGNORECASE)
TIME_RANGE_RE = re.compile(r'(\d{1,2}:\d{2})\s*[-–—−]\s*(\d{1,2}:\d{2})')

def _parse_item(it_div, is_teacher=False):
    """Одна карточка пары: <div class=it>предмет, пометки, <div class=m>кто · <b>где</b></div></div>.
    На странице групп в .m преподаватель и кабинет, на странице преподавателя — группы и кабинет."""
    meta = it_div.find("div", class_="m")
    tags = [t.get_text(" ", strip=True) for t in it_div.find_all("span", class_="tag", recursive=False)]
    subject = " ".join(p.strip() for p in it_div.find_all(string=True, recursive=False) if p.strip())
    who, cabinet, notes, subgroup = None, None, [], None
    for tag in tags:
        if tag.lower().startswith("п/гр"):
            subgroup = tag
        elif tag:
            notes.append(tag)
    # «Информатика · Пересдача экзамена»: пометка не должна быть частью названия
    parts = [p.strip() for p in subject.split("·") if p.strip()]
    if len(parts) > 1:
        notes += [p for p in parts[1:] if MARK_WORDS.search(p)]
        parts = parts[:1] + [p for p in parts[1:] if not MARK_WORDS.search(p)]
    subject = " · ".join(parts)
    start = end = None
    if meta is not None:
        for bold in meta.find_all("b"):
            for part in (p.strip() for p in bold.get_text(" ", strip=True).split("·")):
                if not part:
                    continue
                if EXAM_WORDS.search(part):
                    notes.append(part)
                elif not cabinet:
                    cabinet = re.sub(r'^каб\.\s*', '', part, flags=re.IGNORECASE)
                else:
                    notes.append(part)
        who = " ".join(p.strip() for p in meta.find_all(string=True, recursive=False)).strip(" ·") or None
    times = TIME_RANGE_RE.search(it_div.get_text(" ", strip=True))
    if times:
        start, end = times.group(1), times.group(2)
        subject = TIME_RANGE_RE.sub("", subject).strip(" ·")
    subject, subject_note = _split_subject_note(subject)
    if subject_note:
        notes.append(subject_note)
    teacher = group = None
    if is_teacher:
        if who:
            group = re.sub(r'\s+(п/гр\s*[\d, ]*\d)', r' (\1)', who)
        if subgroup:
            group = f"{group} ({subgroup})" if group else None
    else:
        teacher = who
        if teacher and subgroup:
            teacher = f"{teacher} ({subgroup})"
        elif subgroup:
            notes.append(subgroup)
    return {"subject": subject, "teacher": teacher, "cabinet": cabinet, "start": start, "end": end,
            "group": group, "note": ", ".join(dict.fromkeys(notes)) or None,
            "distance": "дистанционно" in it_div.get_text(" ", strip=True).lower()}

def _clock(value: str):
    return datetime.strptime(value, "%H:%M").time()

def _slot_lessons(container, is_teacher):
    lessons = []
    for slot in container.find_all("div", class_="slot"):
        if "free" in slot.get("class", []):
            continue
        slot_start, slot_end = slot.get("data-start", ""), slot.get("data-end", "")
        items = slot.find_all("div", class_="it")
        if not slot_start or not slot_end or not items:
            continue
        num = slot.find("div", class_="n")
        bold = num.find("b") if num else None
        pair_num = int(bold.text.strip()) if bold and bold.text.strip().isdigit() else 0
        # «дистанционно», написанное не внутри карточки, относится ко всем парам слота
        shared = "".join(t.get_text(" ", strip=True) for t in slot.find_all("span", class_="tag")
                         if t.find_parent("div", class_="it") is None)
        slot_distance = "дистанционно" in shared.lower()
        for it_div in items:
            item = _parse_item(it_div, is_teacher)
            if not item["subject"]:
                continue
            start, end = item["start"] or slot_start, item["end"] or slot_end
            if start == end:
                start, end = slot_start, slot_end
            number = pair_num
            subj_low = item["subject"].lower()
            note_low = (item["note"] or "").lower()
            is_talk = "разговоры о важном" in subj_low or "час общения" in subj_low
            if is_talk:
                number = 0
                if start in ("08:00", "08:30"):
                    start, end = "08:00", "08:30"
            try:
                start_time, end_time = _clock(start), _clock(end)
            except ValueError:
                continue
            clean = lambda v: re.sub(r'[\s·]+$', '', v).strip() if v else None
            lessons.append({"pair_num": number, "start_time": start_time, "end_time": end_time,
                            "subject": item["subject"], "teacher": clean(item["teacher"]),
                            "group": clean(item["group"]), "cabinet": clean(item["cabinet"]),
                            "is_distance": item["distance"] or slot_distance,
                            "is_event": is_talk or "впр" in note_low or "впр" in subj_low,
                            "note": item["note"]})
    return lessons

def _join(match, item, field, separator):
    value = item.get(field)
    if not value:
        return                     # у второй подгруппы этого поля нет, добавлять нечего
    current = match.get(field) or ""
    present = value in current if field == "note" else value in current.split(separator)
    if value != current and not present:
        match[field] = f"{current}{separator}{value}" if current else value

def _merge_lessons(raw, is_teacher):
    """Склеивает подгруппы одной пары и нумерует «окна» внутри слота."""
    grouped = {}
    for lesson in raw:
        grouped.setdefault(lesson['pair_num'], []).append(lesson)
    final = []
    for base, group in grouped.items():
        group.sort(key=lambda x: x['start_time'])
        merged = []
        for item in group:
            key = _normalize_subject(item['subject'])
            # у преподавателя «консультация» и обычная пара в один час — разные строки
            match = next((m for m in merged if m['start_time'] == item['start_time']
                          and _normalize_subject(m['subject']) == key
                          and (not is_teacher or m.get('note') == item.get('note'))), None)
            if not match:
                merged.append(item)
                continue
            _join(match, item, 'teacher', " / ")
            _join(match, item, 'cabinet', " / ")
            _join(match, item, 'group', ", " if is_teacher else " / ")
            _join(match, item, 'note', " ")
            match['end_time'] = max(match['end_time'], item['end_time'])
        for i, lesson in enumerate(merged):
            if lesson.get('teacher') and " / " in lesson['teacher']:
                lesson['teacher'] = re.sub(r'\s*\(п/гр[^)]*\)', '', lesson['teacher'])
            if base == 0 or is_teacher or i == 0:
                lesson['display_num'] = str(base)
            else:
                lesson['display_num'] = f"{base}.5" if i == 1 else f"{base}.75" if i == 2 else f"{base}.{i}"
            final.append(lesson)
    final.sort(key=lambda x: (x['pair_num'], x['start_time']))
    return final

def _group_cards(soup):
    """{название: карточка} и список всех карточек; считается один раз на страницу."""
    cached = getattr(soup, "ipek_cards", None)
    if not isinstance(cached, tuple):
        cards = soup.find_all("section", class_="card")
        index = {}
        for card in cards:
            found = GROUP_RE.search(card.get("data-n", ""))
            if found:
                index.setdefault(_normalize_group(found.group(0)), card)
        cached = soup.ipek_cards = (index, cards)
    return cached

def _find_group_card(soup, group):
    index, cards = _group_cards(soup)
    target = _normalize_group(group)
    if target in index:          # сначала точное название, чтобы И-26-1 не совпала с И-26-10
        return index[target], bool(cards)
    for card in cards:
        if re.search(re.escape(target) + r'(?!\d)', _normalize_group(card.get("data-n", ""))):
            return card, True
    return None, bool(cards)

def _is_empty_day(soup) -> bool:
    return soup.find("div", class_="empty") is not None

def teacher_urls(date_str, key):
    names = TEACHER_NAMES.get(key)
    base = f"{BASE_URL}/rasp/?m=teacher&d={date_str}"
    if names:
        return [f"{base}&sel={quote(name)}" for name in names]
    return [f"{base}&q={quote(key)}"]

def _teacher_lessons(date_str, key, max_age):
    """(пары, страница пустая/непонятная) или None, если сайт не ответил."""
    raw, understood = [], True
    for url in teacher_urls(date_str, key):
        soup = get_day_page(url, max_age)
        if soup is None:
            return None
        card = soup.find("div", class_="card one")
        if card is None:
            surname = key.split()[0].lower()
            card = next((c for c in soup.find_all("section", class_="card")
                         if c.get("data-n", "").lower().startswith(surname)), None)
        if card is not None:
            raw += _slot_lessons(card, True)
        elif not _is_empty_day(soup):
            understood = False
    return raw, not understood

def fetch_day_data_sync(d, entity, is_teacher=False, max_age=PAGE_TTL, ics_age=ICS_TTL, use_ics=True):
    date_str = d.strftime("%Y-%m-%d")
    partial = False
    if is_teacher:
        loaded = _teacher_lessons(date_str, entity, max_age)
        if loaded is None:
            return None
        raw_lessons, unclear = loaded
    else:
        soup = get_day_page(day_url(date_str), max_age)
        if soup is None:
            return None
        container, has_cards = _find_group_card(soup, entity)
        unclear = not has_cards and not _is_empty_day(soup)
        raw_lessons = _slot_lessons(container, False) if container is not None else []
        if not unclear:
            mark = hash(tuple((l['pair_num'], l['start_time'], l['subject'], l['teacher'], l['cabinet'], l['note']) for l in raw_lessons))
            if PAGE_HASH.get((entity, date_str), mark) != mark:
                ics_age = min(ics_age, 60)
            PAGE_HASH[(entity, date_str)] = mark
    final = _merge_lessons(raw_lessons, is_teacher)
    if not is_teacher and use_ics:
        try:
            period = _period_for_date(d)
            ics_map = _fetch_ics_dates_map(entity, period, ics_age)
            if ics_map is None:
                partial = True
                ics_map = {}
            day = d.date()
            for data in ics_map.values():
                base_subj = data['subject']
                norm = _normalize_subject(base_subj)
                for (start_dt, end_dt) in data.get('events', []):
                    if start_dt.date() != day:
                        continue
                    slot_key = (start_dt.replace(second=0, microsecond=0), end_dt.replace(second=0, microsecond=0))
                    ics_note = ", ".join(sorted(data.get('notes', {}).get(slot_key, ()))) or None
                    st = start_dt.time()
                    en = end_dt.time()
                    found = None
                    for les in final:
                        les_base = _normalize_subject(_split_subject_note(les['subject'])[0])
                        if les_base == norm and abs((les['start_time'].hour * 60 + les['start_time'].minute) - (st.hour * 60 + st.minute)) <= 5:
                            found = les
                            break
                    if found:
                        if ics_note:
                            old_note = found.get('note') or ""
                            if ics_note.lower() not in old_note.lower():
                                found['note'] = f"{old_note} {ics_note}".strip()
                            if en > found['end_time']:
                                found['end_time'] = en
                        continue
                    subj_low = base_subj.lower()
                    if "разговоры о важном" in subj_low or "час общения" in subj_low:
                        pair_num = 0
                        st = datetime.strptime("08:00", "%H:%M").time()
                        en = datetime.strptime("08:30", "%H:%M").time()
                        is_ev = True
                    else:
                        pair_num = _pair_num_from_time(st)
                        is_ev = "впр" in subj_low or bool(ics_note and "впр" in ics_note.lower())
                    final.append({"pair_num": pair_num, "start_time": st, "end_time": en, "subject": base_subj, "teacher": None, "group": None, "cabinet": None, "is_distance": False, "is_event": is_ev, "note": ics_note, "display_num": "0" if pair_num == 0 else str(pair_num)})
            final.sort(key=lambda x: (x['pair_num'], x['start_time']))
        except Exception as e:
            logging.error(f"ICS merge error: {e}")
            partial = True
    result = DayResult(final)
    result.partial = partial
    result.suspicious = unclear and not final
    urls = teacher_urls(date_str, entity) if is_teacher else [day_url(date_str)]
    result.fetched_at = min(_page_time(u) for u in urls)
    return result

def _compute_from_ics(events):
    now_dt = now_samara()
    ahead = 0
    last_passed_dt = None
    for (start_dt, end_dt) in events:
        if end_dt <= now_dt:
            if last_passed_dt is None or end_dt > last_passed_dt:
                last_passed_dt = end_dt
        else:
            ahead += 1
    ahead_result = ahead if ahead > 0 else None
    last_result = last_passed_dt.date().strftime('%d.%m') if last_passed_dt else '—'
    return ahead_result, last_result

MONTH_MAP_RU = {'январь': 1, 'февраль': 2, 'март': 3, 'апрель': 4, 'май': 5, 'июнь': 6, 'июль': 7, 'август': 8, 'сентябрь': 9, 'октябрь': 10, 'ноябрь': 11, 'декабрь': 12}
MONTH_NAMES_NOM = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
MONTH_GENITIVE_RU = {'января': 1, 'февраля': 2, 'марта': 3, 'апреля': 4, 'мая': 5, 'июня': 6, 'июля': 7, 'августа': 8, 'сентября': 9, 'октября': 10, 'ноября': 11, 'декабря': 12}


def _parse_hours_block(txt):
    """Разбирает «52 пары · 104 ч из 104 ... осталось 4 ч · 2 пары»."""
    low = txt.lower()
    passed_pairs = passed_hours = plan_hours = None
    m_prog = re.search(r'(\d+)\s*пар[аы]?[\s·•–—\-]*(\d+)\s*ч(?:\s*из\s*(\d+))?', low)
    if m_prog:
        passed_pairs = int(m_prog.group(1))
        passed_hours = int(m_prog.group(2))
        if m_prog.group(3):
            plan_hours = int(m_prog.group(3))
    left_hours = left_pairs = None
    plan_status = None
    m_left = re.search(r'осталось\s*(\d+)\s*ч(?:[\s·•–—\-]*(\d+)\s*пар)?', low)
    if "план выполнен" in low:
        left_hours, left_pairs, plan_status = 0, 0, 'done'
    else:
        if m_left:
            left_hours = int(m_left.group(1))
            left_pairs = int(m_left.group(2)) if m_left.group(2) else left_hours // 2
            plan_status = 'left'
        if "план набран с будущими" in low:
            plan_status = 'future'
    return passed_pairs, passed_hours, plan_hours, left_hours, left_pairs, plan_status

def _parse_dates_block(block, acad_start_year):
    """Даты блока «Пары предмета»: ({дата: номера пар, если их несколько}, пар впереди, будущие даты)."""
    dates_pairs, future, ahead = {}, set(), 0
    for month_div in block.select("div.mon"):
        head = month_div.find("b")
        month = MONTH_MAP_RU.get(head.get_text(strip=True).lower()) if head else None
        if not month:
            continue
        year = acad_start_year if month >= 9 else acad_start_year + 1
        for link in month_div.select("a.d"):
            small = link.find("small")
            day_text = next(iter(link.stripped_strings), "")
            if not day_text.isdigit():
                continue
            try:
                d = date(year, month, int(day_text))
            except ValueError:
                continue
            dates_pairs[d] = small.get_text(strip=True) if small else ""
            if "fut" in (link.get("class") or []):
                future.add(d)
                ahead += len(dates_pairs[d].split(",")) if dates_pairs[d] else 1
    return dates_pairs, ahead, future

def _parse_plan_table_html(html, group, period, acad_start_year, teacher=False):
    """Вкладка «По предметам»: строки details.sr и строка «Итого»."""
    soup = BeautifulSoup(html, HTML_PARSER)
    stats, totals = {}, {}
    for row in soup.select("details.sr"):
        summary = row.find("summary")
        subj = summary.select_one(".subj") if summary else None
        done = summary.select_one(".done") if summary else None
        if not subj or not done:
            continue
        subject = subj.get_text(" ", strip=True)
        cell_grp = summary.select_one(".grp")
        small = cell_grp.find("small") if cell_grp else None
        subgroup = small.get_text(" ", strip=True) if small else ""
        group_name = " ".join(s.strip() for s in cell_grp.find_all(string=True, recursive=False)).strip() if cell_grp else ""
        # в ячейке два блока: сначала часы предмета, потом консультации и экзамены
        cell = done.get_text(" ", strip=True)
        main_txt, _, extra_txt = cell.partition("Консультации и экзамены")
        passed_pairs, passed_hours, plan_hours, left_hours, left_pairs, plan_status = _parse_hours_block(main_txt)

        dates_pairs, ahead, consult_dates = {}, 0, []
        for block in row.select("div.dates"):
            title = block.find("strong")
            found, fut_count, fut_days = _parse_dates_block(block, acad_start_year)
            if title and "консультац" in title.get_text().lower():
                consult_dates = sorted(fut_days)
            else:
                dates_pairs, ahead = found, fut_count

        _, extra_done_hours, _, _, _, _ = _parse_hours_block(extra_txt)
        m_fut = re.search(r'впереди\s*(\d+)\s*ч', extra_txt.lower())
        last = summary.select_one(".last")
        last_txt = last.get_text(strip=True) if last else ""
        item = {
            'subject': subject, 'subgroup': subgroup, 'group': group_name,
            'passed_pairs': passed_pairs, 'passed_hours': passed_hours, 'plan_hours': plan_hours,
            'plan_pairs': (plan_hours // 2) if plan_hours else None,
            'left_hours': left_hours, 'left_pairs': left_pairs, 'plan_status': plan_status,
            'ahead_pairs': ahead or None,
            'last_passed': last_txt if re.fullmatch(r'\d{2}\.\d{2}', last_txt) else "—",
            'dates_pairs': dates_pairs,
            'consult_done': extra_done_hours or 0,
            'consult_ahead': int(m_fut.group(1)) if m_fut else 0,
            'consult_dates': consult_dates,
        }
        key = _normalize_subject(subject)
        if teacher:
            key = f"{key}|{group_name}|{subgroup}"
        if key in stats:
            key = f"{key} {subgroup}"
        stats[key] = item

    total_row = soup.select_one(".row.total")
    if total_row:
        tp, th, ph = _parse_hours_block(total_row.get_text(" ", strip=True))[:3]
        if tp is not None:
            totals.update(passed_pairs=tp, passed_hours=th)
        if ph is not None:
            totals['plan_hours'] = ph
    for field in ('passed_pairs', 'passed_hours', 'plan_hours'):
        totals.setdefault(field, sum(v.get(field) or 0 for v in stats.values()))
    totals['ahead_pairs'] = sum(v.get('ahead_pairs') or 0 for v in stats.values())
    return stats, totals

def _fetch_plan_stats_html(group: str, period: str):
    now = now_samara()
    acad_start_year = now.year if now.month >= 8 else now.year - 1
    base = f"{BASE_URL}/rasp/?m=group&sel={quote(group)}&v=subjects&p={period}"
    urls = [base, f"{BASE_URL}/rasp/?sel={quote(group)}&v=subjects&p={period}"]
    if period == "s2":
        urls.append(f"{base}&from={acad_start_year+1}-02-01&to={acad_start_year+1}-07-31")
    for url in urls:
        try:
            r = _session().get(url, timeout=20)
            r.encoding = "utf-8"
            if r.status_code != 200:
                continue
            low = r.text.lower()
            if "часы предмета" in low:
                return _parse_plan_table_html(r.text, group, period, acad_start_year)
            if period == "s2" and ("пока пусто" in low or "нет данных" in low):
                break
        except Exception as e:
            logging.error(f"HTML stats fetch error: {e}")
            break          # сеть не отвечает, запасной адрес не поможет
    return {}, {}

def fetch_subject_stats_sync(group: str, period: str = "s1"):
    html_stats, totals = _fetch_plan_stats_html(group, period)
    ics_map = {} if html_stats else (_fetch_ics_dates_map(group, period) or {})
    today = now_samara().date()
    all_keys = set(html_stats.keys()) | set(ics_map.keys())
    items = []
    for key in all_keys:
        h = html_stats.get(key)
        i = ics_map.get(key)
        if h:
            subject = h['subject']
            subgroup = h.get('subgroup') or ''
            dates_pairs = h.get('dates_pairs') or {}
            dates_set = set(dates_pairs.keys())
            passed_pairs = h.get('passed_pairs')
            passed_hours = h.get('passed_hours')
            plan_hours = h.get('plan_hours')
            left_hours = h.get('left_hours')
            left_pairs = h.get('left_pairs')
            ahead_pairs = h.get('ahead_pairs')
            last_passed = h.get('last_passed') or '—'
            plan_status = h.get('plan_status')
            if i:
                for d in i['counts'].keys():
                    if d not in dates_pairs:
                        dates_pairs[d] = ""
                dates_set |= set(i['counts'].keys())
                if i.get('events'):
                    calc_ahead, calc_last = _compute_from_ics(i['events'])
                    if ahead_pairs is None:
                        ahead_pairs = calc_ahead
                    if last_passed == '—':
                        last_passed = calc_last
            if passed_pairs is None and i:
                past_dates = [d for d in dates_set if d < today]
                passed_pairs = sum(i['counts'].get(d, 1) for d in past_dates)
                passed_hours = passed_pairs * 2
            if plan_hours is None and i and period != "year":
                plan_hours = len(dates_set) * 2
            if left_hours is None and plan_hours is not None and passed_hours is not None:
                left_hours = max(0, plan_hours - passed_hours)
                left_pairs = left_hours // 2
            if not plan_status and plan_hours and passed_hours is not None:
                if passed_hours >= plan_hours:
                    plan_status = 'done'
                elif ahead_pairs and left_pairs and ahead_pairs == left_pairs:
                    plan_status = 'future'
                else:
                    plan_status = 'left'
        else:
            subject = i['subject']
            subgroup = ''
            dates_pairs = {}
            ics_counts = i['counts']
            for d, cnt in ics_counts.items():
                dates_pairs[d] = ""
            dates_set = set(ics_counts.keys())
            passed_pairs = passed_hours = plan_hours = left_hours = left_pairs = None
            ahead_pairs = None
            last_passed = '—'
            plan_status = None
        dates_sorted = sorted(dates_set)
        if not h:
            events = i.get('events') or []
            if events:
                now_dt = now_samara()
                passed_pairs = sum(1 for (s, e) in events if e <= now_dt)
                passed_hours = passed_pairs * 2
                total_pairs = len(events)
                if period != "year":
                    plan_hours = total_pairs * 2
                    left_hours = max(0, plan_hours - passed_hours)
                    left_pairs = left_hours // 2
                calc_ahead, calc_last = _compute_from_ics(events)
                ahead_pairs = calc_ahead
                last_passed = calc_last
            else:
                past_dates = [d for d in dates_sorted if d < today]
                passed_pairs = sum(ics_counts.get(d, 1) for d in past_dates)
                passed_hours = passed_pairs * 2
                total_pairs = sum(ics_counts.get(d, 1) for d in dates_sorted)
                if period != "year":
                    plan_hours = total_pairs * 2
                    left_hours = max(0, plan_hours - passed_hours)
                    left_pairs = left_hours // 2
                future_dates = [d for d in dates_sorted if d > today]
                ahead_pairs = sum(ics_counts.get(d, 1) for d in future_dates) or None
                last_passed = max(past_dates).strftime('%d.%m') if past_dates else '—'
        plan_pairs = plan_hours // 2 if plan_hours else None
        items.append({'subject': subject, 'subgroup': subgroup, 'dates': dates_sorted, 'dates_pairs': dates_pairs, 'passed_pairs': passed_pairs, 'plan_pairs': plan_pairs, 'passed_hours': passed_hours, 'plan_hours': plan_hours, 'left_hours': left_hours, 'left_pairs': left_pairs, 'ahead_pairs': ahead_pairs, 'last_passed': last_passed, 'plan_status': plan_status,
                      'consult_done': h.get('consult_done', 0) if h else 0,
                      'consult_ahead': h.get('consult_ahead', 0) if h else 0,
                      'consult_dates': h.get('consult_dates', []) if h else []})
    items.sort(key=lambda x: x['subject'].lower())
    if not totals:
        totals = {'passed_pairs': sum(i['passed_pairs'] or 0 for i in items), 'passed_hours': sum(i['passed_hours'] or 0 for i in items), 'plan_hours': sum(i['plan_hours'] or 0 for i in items), 'ahead_pairs': sum(i['ahead_pairs'] or 0 for i in items)}
    return items, totals

async def get_rem_data(group: str, period: str, force: bool = False):
    key = (group, period)
    async with REM_LOCKS.setdefault(key, asyncio.Lock()):      # десять нажатий сразу = один запрос
        cached = REM_CACHE.get(key)
        if not force and cached:
            ttl = REM_CACHE_TTL if cached[1] else 30
            if time.time() - cached[0] < ttl:
                return cached[1], cached[2]
        items, totals = await asyncio.to_thread(fetch_subject_stats_sync, group, period)
        if not items and cached and cached[1]:
            items, totals = cached[1], cached[2]           # сайт не ответил: старые данные лучше пустых
        REM_CACHE[key] = (time.time(), items, totals)
        return items, totals

def store_result(key, result) -> bool:
    """Кладёт результат в кэш. Неудачная загрузка не затирает хорошие данные."""
    if result is None:
        return False
    old = SCHEDULE_CACHE.get(key)
    partial = getattr(result, 'partial', False)
    if old and (partial or getattr(result, 'suspicious', False)):
        return False
    if not old and getattr(result, 'suspicious', False):
        return False          # непонятная страница — не выдаём её за «занятий нет»
    fetched_at = getattr(result, 'fetched_at', None) or time.time()
    SCHEDULE_CACHE[key] = list(result)
    FETCHED_AT[key] = fetched_at
    # неполные данные перепроверяем уже через 5 минут
    CACHE_TS[key] = fetched_at - (CACHE_TTL - 300 if partial else 0)
    for les in result:
        BELL_TIMES.add(les['start_time'].strftime("%H:%M"))
        BELL_TIMES.add(les['end_time'].strftime("%H:%M"))
    return not partial

def _signature(lessons):
    rows = []
    for les in lessons:
        rows.append({
            'pair': les.get('pair_num', 0),
            'start': les['start_time'].strftime('%H:%M'),
            'end': les['end_time'].strftime('%H:%M'),
            'subject': (les.get('subject') or '').strip(),
            'teacher': (les.get('teacher') or '').strip(),
            'cabinet': (les.get('cabinet') or '').strip(),
            'distance': bool(les.get('is_distance')),
            'note': (les.get('note') or '').strip(),
        })
    return sorted(rows, key=lambda r: (r['pair'], r['start'], r['subject'], r['teacher']))

def _diff_day(old, new, distort=False, rofl=False):
    """Список строк «что изменилось» за один день."""
    def name(row):
        return rofl_replace_subject(row['subject']) if distort else row['subject']
    changes = []
    for pair in sorted({r['pair'] for r in old + new}):
        label = f"{pair} пара" if pair else "Событие"
        gone = [r for r in old if r['pair'] == pair and r not in new]
        added = [r for r in new if r['pair'] == pair and r not in old]
        for o in list(gone):
            match = next((n for n in added if n['subject'] == o['subject']), None)
            if not match:
                continue
            gone.remove(o)
            added.remove(match)
            parts = []
            if o['cabinet'] != match['cabinet']:
                parts.append(f"каб. {o['cabinet'] or '—'} → {match['cabinet'] or '—'}")
            if o['teacher'] != match['teacher']:
                parts.append(f"{o['teacher'] or '—'} → {match['teacher'] or '—'}")
            if (o['start'], o['end']) != (match['start'], match['end']):
                parts.append(f"{o['start']}–{o['end']} → {match['start']}–{match['end']}")
            if o['distance'] != match['distance']:
                parts.append("теперь дистанционно" if match['distance'] else "теперь очно")
            if o['note'] != match['note']:
                parts.append(f"пометка: {match['note'] or 'убрана'}")
            changes.append(f"{label}, {name(match)}: {', '.join(parts)}")
        while gone and added:
            changes.append(f"{label}: {name(gone.pop(0))} → {name(added.pop(0))}")
        changes += [f"{label}: убрали {name(r)}" for r in gone]
        changes += [f"{label}: добавили {name(r)} ({r['start']}–{r['end']})" for r in added]
    if rofl:
        # искажаем только служебные слова, не фамилии и не названия
        words = ("теперь дистанционно", "теперь очно", "добавили", "убрали", "пометка", "убрана", "Событие", "пара")
        for i, line in enumerate(changes):
            for w in words:
                line = line.replace(w, rofl_replace(w))
            changes[i] = line
    return changes

def save_notified():
    entries = [{'group': g, 'date': d, 'lessons': v} for (g, d), v in NOTIFIED.items()]
    _write_json(NOTIFIED_FILE, {'parser': PARSER_VERSION, 'groups': sorted(NOTIFIED_GROUPS), 'entries': entries})

def load_notified():
    data = _read_json(NOTIFIED_FILE, {})
    if data.get('parser') != PARSER_VERSION:
        # кэш разобран по-старому: начинаем отсчёт заново
        SCHEDULE_CACHE.clear()
        return
    NOTIFIED_GROUPS.update(data.get('groups', []))
    for item in data.get('entries', []):
        NOTIFIED[(item['group'], item['date'])] = item['lessons']

def seed_notified(keys):
    """Для групп, о которых ещё не было уведомлений, запоминаем текущее без рассылки."""
    new_groups = {g for g, _ in keys} - NOTIFIED_GROUPS
    for key in keys:
        if key[0] in new_groups and key in SCHEDULE_CACHE:
            NOTIFIED[key] = _signature(SCHEDULE_CACHE[key])
            NOTIFIED_GROUPS.add(key[0])
    save_notified()

def prune_cache():
    today = now_samara().date()
    keep_from = (today - timedelta(days=14)).strftime("%Y-%m-%d")
    for key in [k for k in SCHEDULE_CACHE if k[1] < keep_from]:
        SCHEDULE_CACHE.pop(key, None)
        CACHE_TS.pop(key, None)
        FETCHED_AT.pop(key, None)
    for key in [k for k in PAGE_HASH if k[1] < keep_from]:
        PAGE_HASH.pop(key, None)
    for key in [k for k in NOTIFIED if k[1] < today.strftime("%Y-%m-%d")]:
        NOTIFIED.pop(key, None)

def tracked_groups():
    return sorted({DEFAULT_GROUP} | {get_user_main_group(uid) for uid in SUBSCRIBERS if get_user_notif_enabled(uid)})

async def check_site_health():
    global SITE_ALERT_SENT
    try:
        if FAIL_STREAK >= 3 and not SITE_ALERT_SENT:
            await bot.send_message(OWNER_ID, f"Сайт расписания не отвечает ({FAIL_STREAK} неудач подряд). Проверь сайт и прокси.")
            SITE_ALERT_SENT = True
        elif FAIL_STREAK == 0 and SITE_ALERT_SENT:
            await bot.send_message(OWNER_ID, "Сайт расписания снова отвечает.")
            SITE_ALERT_SENT = False
    except Exception as e:
        logging.error(f"Не удалось отправить алерт: {e}")

async def get_schedule_for_date(target_date, entity, is_teacher=False):
    date_str = target_date.strftime("%Y-%m-%d")
    key = (entity, date_str)
    is_past = date_str < now_samara().strftime("%Y-%m-%d")
    fresh = key in SCHEDULE_CACHE and (is_past or CACHE_ONLY.get() or time.time() - CACHE_TS.get(key, 0) < CACHE_TTL)
    if not fresh:
        lessons = await asyncio.to_thread(fetch_day_data_sync, target_date, entity, is_teacher)
        if lessons is not None:
            store_result(key, lessons)
            save_schedule_cache()
    return SCHEDULE_CACHE.get(key, [])

async def update_cache(notify=False, user_id=None, days=7, page_age=60):
    """notify=True: сигнал MacroDroid или /checknew, всё перекачивается и сравнивается с NOTIFIED."""
    global LAST_GLOBAL_UPDATE
    changes = {}
    async with UPDATE_LOCK:
        groups = [get_user_main_group(user_id)] if user_id else tracked_groups()
        dates = [now_samara() + timedelta(days=i) for i in range(days)]
        dates = [d for d in dates if d.weekday() != 6]
        sem = asyncio.Semaphore(3)
        async def load_page(d):
            async with sem:
                return await asyncio.to_thread(get_day_page, day_url(d.strftime("%Y-%m-%d")), 0 if notify else page_age)
        pages = await asyncio.gather(*[load_page(d) for d in dates])
        keys = []
        checked_any = False
        for g in groups:
            known = g in NOTIFIED_GROUPS
            for d, page in zip(dates, pages):
                if page is None:
                    continue
                key = (g, d.strftime("%Y-%m-%d"))
                result = await asyncio.to_thread(fetch_day_data_sync, d, g, False, 3600, 60 if notify else ICS_TTL)
                if not store_result(key, result):
                    continue
                checked_any = True
                keys.append(key)
                if not notify or not known:
                    continue
                old = NOTIFIED.get(key)
                new = _signature(SCHEDULE_CACHE[key])
                if old != new and (old or new):
                    changes.setdefault(g, []).append((key[1], old or [], new))
                NOTIFIED[key] = new
        seed_notified(keys)
        save_schedule_cache()
        if checked_any:
            LAST_GLOBAL_UPDATE = time.time()
    if changes:
        await send_notifications(changes)
    await check_site_health()
    return changes

async def update_targeted_cache(entities_to_update, user_id=None, max_age=60):
    global LAST_GLOBAL_UPDATE
    checked_any = False
    for entity, is_teacher, date_str in entities_to_update:
        date_obj = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SAMARA_TZ)
        new_lessons = await asyncio.to_thread(fetch_day_data_sync, date_obj, entity, is_teacher, max_age)
        if new_lessons is not None:
            checked_any = True
            store_result((entity, date_str), new_lessons)
    save_schedule_cache()
    if checked_any:
        LAST_GLOBAL_UPDATE = time.time()
    await check_site_health()

async def get_actual_start_date(entity, is_teacher=False):
    today = now_samara().replace(hour=0, minute=0, second=0, microsecond=0)
    now_time = now_samara().time()
    for i in range(6):
        check_date = today + timedelta(days=i)
        lessons = await get_schedule_for_date(check_date, entity, is_teacher)
        if lessons and (i > 0 or any(les['end_time'] > now_time for les in lessons)):
            return check_date
    return today

def forget_user(user_id: int, completely: bool):
    ACTIVE_MESSAGES.pop(user_id, None)
    SUBSCRIBERS.discard(user_id)
    if completely:
        ALL_USERS.discard(user_id)
        if USER_SETTINGS.pop(str(user_id), None) is not None:
            save_user_settings()
    save_state()

def handle_forbidden(user_id: int, error):
    text = str(error).lower()
    forget_user(user_id, completely="blocked" in text or "deactivated" in text)

def _notification_text(days, rofl, distort):
    new_dates = [ds for ds, old, new in days if not old]
    lines = []
    if new_dates:
        lines.append(_format_changed_dates(new_dates, is_new=True, rofl=rofl))
    changed = [(ds, old, new) for ds, old, new in days if old]
    if changed:
        lines.append(rofl_replace("Изменилось существующее расписание:") if rofl else "Изменилось существующее расписание:")
    week = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    for ds, old, new in changed:
        d = datetime.strptime(ds, "%Y-%m-%d")
        lines.append(f"\n{week[d.weekday()]} {d.strftime('%d.%m')}:")
        lines += [f"• {c}" for c in _diff_day(old, new, distort, rofl)]
    text = "\n".join(lines)
    return text if len(text) <= 3900 else text[:3900] + "\n…"

async def _send_retry(chat_id, text):
    try:
        return await bot.send_message(chat_id, text)
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after + 1)
        return await bot.send_message(chat_id, text)

async def send_notifications(changes):
    for user_id in list(SUBSCRIBERS):
        if not get_user_notif_enabled(user_id):
            continue
        days = changes.get(get_user_main_group(user_id))
        if not days:
            continue
        text = _notification_text(days, get_user_rofl_mode(user_id), get_user_rofl_subjects(user_id))
        try:
            for msg_id in LAST_NOTIF_MSGS.pop(str(user_id), []):
                try:
                    await bot.delete_message(user_id, msg_id)
                except Exception:
                    pass
            msg = await _send_retry(user_id, text)
            LAST_NOTIF_MSGS[str(user_id)] = [msg.message_id]
            await asyncio.sleep(0.05)
        except TelegramForbiddenError as e:
            handle_forbidden(user_id, e)
        except Exception as e:
            logging.error(f"Ошибка уведомления {user_id}: {e}")

async def refresh_active_messages(resend=True):
    today = now_samara().strftime("%Y-%m-%d")
    for user_id, data in list(ACTIVE_MESSAGES.items()):
        # открыто другое меню или прошедший день: не трогаем
        if data.get('paused') or data['date_str'] < today:
            continue
        try:
            text, markup = await render_schedule(datetime.strptime(data['date_str'], "%Y-%m-%d").replace(tzinfo=SAMARA_TZ), data['entity'], data['is_teacher'], user_id=user_id, is_home=data.get('is_home', False))
            if ACTIVE_MESSAGES.get(user_id) is not data or data.get('paused'):
                continue
            await edit_by_id(user_id, data['msg_id'], text, markup)
            await asyncio.sleep(0.05)
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except TelegramForbiddenError as e:
            handle_forbidden(user_id, e)
        except TelegramBadRequest as e:
            if "message to edit not found" in e.message or "message can't be edited" in e.message:
                if not resend:
                    continue
                try:
                    msg = await send_screen(user_id, text, markup)
                    ACTIVE_MESSAGES[user_id]['msg_id'] = msg.message_id
                    save_state()
                except Exception:
                    pass
            elif "message is not modified" in e.message:
                pass
            else:
                logging.error(f"Ошибка редактирования: {e}")
        except Exception as e:
            logging.error(f"Ошибка обновления сообщения {user_id}: {e}")

def _auto_hours(now) -> bool:
    """Сам по себе бот ходит на сайт только с 7:00 до 20:00. Сигнал и кнопки работают всегда."""
    return "07:00" <= now.strftime("%H:%M") <= "20:00"

async def background_scheduler():
    await asyncio.sleep(10)
    last_updated_hour = -1
    last_days_hour = None
    while True:
        try:
            if CACHE_DIRTY:
                save_schedule_cache()
            now = now_samara()
            auto = _auto_hours(now)
            # раз в час освежаем ближайшие дни для всех нужных групп (одна страница на все группы)
            if auto and (now.date(), now.hour) != last_days_hour:
                last_days_hour = (now.date(), now.hour)
                await update_cache(notify=False, page_age=50 * 60)
            is_bell = now.strftime("%H:%M") in BELL_TIMES
            is_new_hour = now.hour != last_updated_hour
            should_update = is_bell or (is_new_hour and not _is_class_hours(now))
            if auto and time.time() - DIRECTORY_REFRESHED > 12 * 3600:
                await asyncio.to_thread(refresh_directory)
            if should_update:
                if is_new_hour:
                    prune_cache()
                last_updated_hour = now.hour
                today = now.strftime("%Y-%m-%d")
                targets = {(d['entity'], d['is_teacher'], d['date_str']) for d in ACTIVE_MESSAGES.values()
                           if not d.get('paused') and d['date_str'] >= today}
                if auto and targets:
                    await update_targeted_cache(targets)
                if ACTIVE_MESSAGES:
                    token = CACHE_ONLY.set(not auto)     # вне 7–20 только отметки пар из кэша
                    try:
                        await refresh_active_messages()
                    finally:
                        CACHE_ONLY.reset(token)
                await asyncio.sleep(60 if is_bell else 30)
            else:
                await check_site_health()
                await asyncio.sleep(15)
        except Exception as e:
            logging.error(f"Ошибка планировщика: {e}")
            await asyncio.sleep(30)

async def run_signal_update():
    """Общее обновление для вебхука MacroDroid и команды /checknew."""
    changes = await update_cache(notify=True)
    if ACTIVE_MESSAGES:
        await refresh_active_messages(resend=False)
    return changes

async def _signal_worker():
    global SIGNAL_AGAIN
    while True:
        SIGNAL_AGAIN = False
        try:
            await run_signal_update()
        except Exception as e:
            logging.error(f"Ошибка вебхука: {e}")
        if not SIGNAL_AGAIN:
            return
        await asyncio.sleep(20)     # пачку уведомлений обрабатываем одним повтором, сайт не долбим

async def handle_webhook(request):
    """Отвечаем MacroDroid сразу, проверка идёт в фоне."""
    global SIGNAL_TASK, SIGNAL_AGAIN
    if SIGNAL_TASK and not SIGNAL_TASK.done():
        SIGNAL_AGAIN = True
    else:
        SIGNAL_TASK = asyncio.create_task(_signal_worker())
    return web.Response(text="OK")

def _countdown(word: str, t, user_id=None) -> str:
    """Telegram сам показывает «через 25 минут» и обновляет это без редактирования."""
    moment = datetime.combine(now_samara().date(), t, tzinfo=SAMARA_TZ)
    if user_id:
        word = ui(user_id, word)
    return f'{word} <tg-time unix="{int(moment.timestamp())}" format="r">в {t.strftime("%H:%M")}</tg-time>'

# ---------- «Красивый вид» (rich-сообщения Telegram) ----------
RICH_ERROR_REPORTED = False

class Screen(str):
    """Обычный текст экрана. В .rich лежит rich-HTML, если у пользователя включён красивый вид."""
    def __new__(cls, plain: str, rich: str = None):
        obj = super().__new__(cls, plain)
        obj.rich = rich
        return obj

def rich_available() -> bool:
    return hasattr(types, "InputRichMessage")     # нужен aiogram 3.29.1 или новее

RICH_PARTS = (("rich_day", "Расписание на день"), ("rich_week", "Неделя"), ("rich_exam", "Экзамены и консультации"),
              ("rich_rem", "Оставшиеся пары"), ("rich_where", "Где препод сейчас"),
              ("rich_room", "Кабинеты"))

def rich_on(user_id, part: str) -> bool:
    return (bool(user_id) and rich_available() and get_user_flag(user_id, "rich_view", False)
            and get_user_flag(user_id, part, True))

def _esc(value) -> str:
    return html.escape(str(value), quote=False)

def r_lines(*parts) -> str:
    return "<br/>".join(p for p in parts if p)

def r_table(headers, rows, centered=()) -> str:
    out = ["<table bordered striped>", "<tr>" + "".join(f"<th>{h}</th>" for h in headers) + "</tr>"]
    for row in rows:
        cells = "".join(f'<td align="center">{c}</td>' if i in centered else f"<td>{c}</td>" for i, c in enumerate(row))
        out.append(f"<tr>{cells}</tr>")
    out.append("</table>")
    return "".join(out)

def r_details(summary: str, body: str, opened: bool = False) -> str:
    return f"<details{' open' if opened else ''}><summary>{summary}</summary>{body}</details>"

async def _report_rich_error(error):
    """Пишет в лог и один раз за запуск сообщает админу, почему красивый вид не отправился."""
    global RICH_ERROR_REPORTED
    logging.error(f"Rich-сообщение не отправилось: {error}")
    if not RICH_ERROR_REPORTED:
        RICH_ERROR_REPORTED = True
        try:
            await bot.send_message(OWNER_ID, f"Красивый вид не отправился, показан обычный. Ошибка: {str(error)[:500]}")
        except Exception:
            pass

async def edit_by_id(chat_id, message_id, text, markup):
    rich = getattr(text, "rich", None)
    if rich:
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=message_id, rich_message=types.InputRichMessage(html=rich), reply_markup=markup)
            return
        except TelegramBadRequest as e:
            if any(x in e.message for x in ("message is not modified", "message to edit not found", "message can't be edited")):
                raise
            await _report_rich_error(e)
    await bot.edit_message_text(text=str(text), chat_id=chat_id, message_id=message_id, reply_markup=markup, parse_mode="HTML")

async def edit_screen(message, text, markup):
    try:
        if getattr(text, "rich", None):
            await edit_by_id(message.chat.id, message.message_id, text, markup)
        else:
            await message.edit_text(str(text), reply_markup=markup, parse_mode="HTML")
    except TelegramBadRequest as e:
        if "message is not modified" not in e.message:
            raise

async def send_screen(chat_id, text, markup):
    rich = getattr(text, "rich", None)
    if rich:
        try:
            return await bot.send_rich_message(chat_id=chat_id, rich_message=types.InputRichMessage(html=rich), reply_markup=markup)
        except TelegramBadRequest as e:
            await _report_rich_error(e)
    return await bot.send_message(chat_id, str(text), reply_markup=markup, parse_mode="HTML")

async def build_schedule_text(target_date, entity, is_teacher=False, user_id=None, countdown=True):
    lessons = user_lessons(user_id, await get_schedule_for_date(target_date, entity, is_teacher))
    months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
    days = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    date_str = f"{target_date.day} {months[target_date.month-1]} ({days[target_date.weekday()]})"
    type_str = "Преподаватель" if is_teacher else "Группа"
    rofl = get_user_rofl_mode(user_id) if user_id else False
    rofl_pairs = get_user_rofl_subjects(user_id) if user_id else False
    # фамилии и названия групп рофлрежим не трогает
    header = f"<b>{ui(user_id, f'Расписание на {date_str}')}</b>\n{ui(user_id, type_str)}: <b>{html.escape(entity, quote=False)}</b>\n\n"
    key = (entity, target_date.strftime("%Y-%m-%d"))
    failed = key not in SCHEDULE_CACHE
    empty_text = "Не удалось загрузить расписание, сайт не отвечает. Нажми «Обновить день»." if failed else "Занятий нет"
    rows = []
    if not lessons:
        text = header + ui(user_id, empty_text) + "\n\n"
    else:
        text = header
        now_time = now_samara().time()
        is_today = target_date.date() == now_samara().date()
        is_past_day = target_date.date() < now_samara().date()
        next_start = min((l['start_time'] for l in lessons if l['start_time'] > now_time), default=None) if is_today else None
        windows = windows_before(lessons, target_date, bool(user_id) and get_user_flag(user_id, "early_end", False))
        for index, les in enumerate(lessons):
            for number, start, end in windows.get(index, []):
                past = is_past_day or (is_today and end <= now_time)
                mark = "●" if is_today and start <= now_time < end else ("×" if past else "○")
                label, word = ui(user_id, f"{number} пара"), ui(user_id, "окно")
                text += f"{mark} <b>{label}</b> | <code>{start.strftime('%H:%M')} - {end.strftime('%H:%M')}</code>\n<blockquote><i>{word}</i></blockquote>\n\n"
                rows.append([f"{number}<br/>{mark}", f"<code>{start.strftime('%H:%M')}</code><br/><code>{end.strftime('%H:%M')}</code>",
                             f"<i>{word}</i>"])
            ip = is_past_day or (is_today and les['end_time'] <= now_time)
            iw = is_today and les['start_time'] <= now_time < les['end_time']
            if iw:
                status = "●"
            elif ip:
                status = "×"
            else:
                status = "○"
            time_str = f"<code>{les['start_time'].strftime('%H:%M')} - {les['end_time'].strftime('%H:%M')}</code>"
            info_lines = []
            if is_teacher:
                if les.get('group'):
                    info_lines.append(les['group'])
            else:
                if les.get('teacher'):
                    info_lines.append(les['teacher'])
            if les.get('is_distance'):
                info_lines.append("дистанцыонна" if rofl else "дистанционно")
            elif les.get('cabinet'):
                info_lines.append(fmt_cabinet(les['cabinet']))
            if les.get('note'):
                info_lines.append(rofl_replace_subject(les['note']) if rofl_pairs else les['note'])
            info_str = "\n".join([f"<i>{html.escape(x, quote=False)}</i>" for x in info_lines if x])
            if countdown and iw:
                info_str += "\n" + _countdown("конец", les['end_time'], user_id)
            elif countdown and is_today and les['start_time'] == next_start:
                info_str += "\n" + _countdown("начало", les['start_time'], user_id)
            if les.get('is_event'):
                pair_label = "Событие"
            else:
                pair_label = f"{les['display_num']} пара"
            if rofl:
                pair_label = rofl_replace(pair_label)
            subj_text = les['subject']
            if rofl_pairs:
                subj_text = rofl_replace_subject(subj_text)
            number = "—" if les.get('is_event') else les['display_num']
            details = [f"<i>{_esc(x)}</i>" for x in info_lines if x]
            if countdown and iw:
                details.append(_countdown("конец", les['end_time'], user_id))
            elif countdown and is_today and les['start_time'] == next_start:
                details.append(_countdown("начало", les['start_time'], user_id))
            rows.append([f"{number}<br/>{status}",
                         f"<code>{les['start_time'].strftime('%H:%M')}</code><br/><code>{les['end_time'].strftime('%H:%M')}</code>",
                         r_lines(f"<b>{_esc(subj_text)}</b>", *details)])
            text += f"{status} <b>{pair_label}</b> | {time_str}\n"
            text += f"<blockquote><b>{html.escape(subj_text, quote=False)}</b>\n{info_str}</blockquote>\n\n"
    updated_at = FETCHED_AT.get(key, LAST_GLOBAL_UPDATE)
    if updated_at and not failed:
        update_time = datetime.fromtimestamp(updated_at, SAMARA_TZ).strftime('%H:%M:%S')
        upd_label = "Обновлено:" if not rofl else rofl_replace("Обновлено:")
        text += f"<i>{upd_label} <code>{update_time}</code></i>"
    rich = None
    if rich_on(user_id, "rich_day"):
        title = ui(user_id, "Расписание на") + " " + (rofl_replace(date_str) if rofl else date_str)
        parts = [f"<h3>{title}</h3>", f"<p>{ui(user_id, type_str)}: <b>{_esc(entity)}</b></p>"]
        if rows:
            parts.append(r_table(["№", ui(user_id, "Время"), ui(user_id, "Пара")], rows, centered=(0, 1)))
        else:
            parts.append(f"<p>{ui(user_id, empty_text)}</p>")
        if updated_at and not failed:
            parts.append(f"<footer>{ui(user_id, 'Обновлено:')} {update_time}</footer>")
        rich = "".join(parts)
    return Screen(text, rich)

# ---------- свои кнопки под расписанием ----------
BUTTON_NAMES = {"groups": "Быстрые группы", "more": "Прочее", "week": "Неделя", "settings": "Настройки",
                "prev": "« Пред. день", "cal": "Выбрать дату", "next": "След. день »",
                "actual": "К текущему", "refresh": "Обновить", "day": "Обновить день"}
DEFAULT_LAYOUT = [["groups"], ["more", "week", "settings"], ["prev", "cal", "next"], ["actual", "refresh", "day"]]
MAX_IN_ROW = 4

def get_layout(user_id):
    saved = USER_SETTINGS.get(str(user_id), {}).get("layout")
    if saved is None:
        # пока человек ничего не двигал, учитываем прежние переключатели «Неделя» и «Быстрые группы»
        hidden = set()
        if user_id and not get_user_flag(user_id, "week_button", True):
            hidden.add("week")
        if user_id and get_user_hide_quick_groups(user_id):
            hidden.add("groups")
        saved = [[b for b in row if b not in hidden] for row in DEFAULT_LAYOUT]
    rows, seen = [], set()
    for row in saved:
        row = [b for b in row if b in BUTTON_NAMES and not (b in seen or seen.add(b))]
        if row:
            rows.append(row)
    if "settings" not in seen:          # без неё настройки не открыть
        rows.append(["settings"])
    return rows

def set_layout(user_id, rows):
    _uid_dict(user_id)["layout"] = [row for row in rows if row]
    save_user_settings()

def move_button(rows, button, direction):
    """Новая раскладка после сдвига кнопки: left, right, up, down, own (на отдельную строку)."""
    rows = [list(row) for row in rows]
    r = next((i for i, row in enumerate(rows) if button in row), None)
    if r is None:
        return rows
    row = rows[r]
    c = row.index(button)
    if direction in ("left", "right"):
        other = c - 1 if direction == "left" else c + 1
        if 0 <= other < len(row):
            row[c], row[other] = row[other], row[c]
    elif direction == "own":
        if len(row) > 1:
            row.remove(button)
            rows.insert(r + 1, [button])
    elif direction in ("up", "down"):
        step = -1 if direction == "up" else 1
        t = r + step
        alone = len(row) == 1
        if 0 <= t < len(rows):
            target = rows[t]
            if button != "groups" and "groups" not in target and len(target) < MAX_IN_ROW:
                row.remove(button)
                target.append(button)
            elif alone:
                rows[r], rows[t] = rows[t], rows[r]
            else:                       # соседняя строка занята: встаём отдельной строкой за ней
                row.remove(button)
                rows.insert(t if step < 0 else t + 1, [button])
        elif not alone:
            row.remove(button)
            rows.insert(0 if step < 0 else len(rows), [button])
    return [row for row in rows if row]

def render_buttons_editor(user_id, selected, entity_encoded):
    rows = get_layout(user_id)
    kb = InlineKeyboardBuilder()
    def button(text, action, target="-"):
        return types.InlineKeyboardButton(text=text, callback_data=f"kb:{action}:{target}:{entity_encoded}")
    shown = {b for row in rows for b in row}
    for row in rows:
        kb.row(*[button(f"[ {ui(user_id, BUTTON_NAMES[b])} ]" if b == selected else ui(user_id, BUTTON_NAMES[b]), "sel", b)
                 for b in row])
    if selected in shown:
        arrows = [button("↑", "up", selected), button("↓", "down", selected)]
        if selected != "groups":
            arrows = [button("←", "left", selected)] + arrows + [button("→", "right", selected)]
        kb.row(*arrows)
        actions = [] if selected == "groups" else [button(ui(user_id, "Отдельной строкой"), "own", selected)]
        if selected != "settings":
            actions.append(button(ui(user_id, "Убрать"), "hide", selected))
        if actions:
            kb.row(*actions)
    hidden = [b for b in BUTTON_NAMES if b not in shown]
    for i in range(0, len(hidden), 2):
        kb.row(*[button(f"+ {ui(user_id, BUTTON_NAMES[b])}", "add", b) for b in hidden[i:i + 2]])
    kb.row(button(ui(user_id, "Сбросить как было"), "reset"))
    kb.row(*nav_buttons(user_id, f"settings:{entity_encoded}"))
    text = (f"<b>{ui(user_id, 'Кнопки под расписанием')}</b>\n\n"
            f"{ui(user_id, 'Сверху показано, как стоят кнопки. Нажми на кнопку, потом двигай её стрелками или убери.')}\n"
            f"{ui(user_id, 'Убранные кнопки возвращаются через «+». «Настройки» убрать нельзя.')}")
    return text, kb.as_markup()

@dp.callback_query(F.data.startswith("kb:"))
async def handle_buttons_editor(call: CallbackQuery):
    _, action, target, entity_encoded = call.data.split(":", 3)
    user_id = call.from_user.id
    register_user(user_id, save=True)
    rows, selected = get_layout(user_id), target
    if action in ("left", "right", "up", "down", "own"):
        set_layout(user_id, move_button(rows, target, action))
    elif action == "hide" and target != "settings":
        set_layout(user_id, [[b for b in row if b != target] for row in rows])
        selected = "-"
    elif action == "add" and target in BUTTON_NAMES and not any(target in row for row in rows):
        set_layout(user_id, [[target]] + rows if target == "groups" else rows + [[target]])
    elif action == "reset":
        _uid_dict(user_id).pop("layout", None)
        _uid_dict(user_id).pop("week_button", None)
        _uid_dict(user_id).pop("hide_quick_groups", None)
        save_user_settings()
        selected = "-"
    await show(call, *render_buttons_editor(user_id, selected, entity_encoded))
    await call.answer()

async def render_schedule(target_date, entity, is_teacher=False, user_id=None, is_home=False):
    text = await build_schedule_text(target_date, entity, is_teacher, user_id)
    rofl = get_user_rofl_mode(user_id) if user_id else False
    main_group = get_user_main_group(user_id) if user_id else DEFAULT_GROUP
    entity_encoded = f"t:{entity}" if is_teacher else f"g:{entity}"
    def B(txt):
        return rofl_replace(txt) if rofl else txt
    light = bool(user_id) and get_user_flag(user_id, "light", False)
    prev_date = _shift_date(target_date, -1).strftime("%Y-%m-%d")
    next_date = _shift_date(target_date, 1).strftime("%Y-%m-%d")
    callbacks = {
        "more": None if light else f"more:{entity_encoded}",
        "week": None if is_teacher else f"week:0:{entity_encoded}",
        "settings": f"settings:{entity_encoded}",
        "prev": f"date:{prev_date}:{entity_encoded}",
        "cal": f"cal:{target_date.year}:{target_date.month}:{entity_encoded}",
        "next": f"date:{next_date}:{entity_encoded}",
        "actual": f"actual:{entity_encoded}",
        "refresh": f"refresh:{entity_encoded}",
        "day": f"refresh_day:{target_date.strftime('%Y-%m-%d')}:{entity_encoded}",
    }
    builder = InlineKeyboardBuilder()

    def quick_groups():
        groups_to_show = [main_group]
        if user_id:
            for g in get_user_extra_groups(user_id):
                if g != main_group and g not in groups_to_show:
                    groups_to_show.append(g)
        group_btns = []
        for g in groups_to_show:
            btn_text = f"[{g}]" if (g == entity and not is_teacher) else g
            group_btns.append(types.InlineKeyboardButton(text=btn_text, callback_data=f"grp:{g}"))
        # до 4 в строке, строки по возможности равные: 4 -> 4, 5 -> 3+2, 6 -> 3+3
        lines = (len(group_btns) + 3) // 4
        per_row = (len(group_btns) + lines - 1) // lines
        for i in range(0, len(group_btns), per_row):
            builder.row(*group_btns[i:i+per_row])

    for row in get_layout(user_id):
        if "groups" in row:
            quick_groups()
            continue
        buttons = [types.InlineKeyboardButton(text=B(BUTTON_NAMES[b]), callback_data=callbacks[b]) for b in row if callbacks.get(b)]
        if buttons:
            builder.row(*buttons)
    # «К текущему» и так ведёт на главный экран. Кнопка нужна только тем,
    # у кого «К текущему» настроено на открытую группу или преподавателя.
    other = is_teacher or entity != main_group
    if other and user_id and get_user_flag(user_id, "actual_selected", False):
        builder.row(types.InlineKeyboardButton(text=B("Главное меню"), callback_data="home"))
    return text, builder.as_markup()

async def render_more_menu(user_id, entity_encoded):
    rofl = get_user_rofl_mode(user_id)
    def B(txt):
        return rofl_replace(txt) if rofl else txt
    kb = InlineKeyboardBuilder()
    kb.row(types.InlineKeyboardButton(text=B("Все группы"), callback_data=f"list_grp:{entity_encoded}"))
    kb.row(types.InlineKeyboardButton(text=B("Все преподаватели"), callback_data=f"list_teach:{entity_encoded}"))
    kb.row(types.InlineKeyboardButton(text=B("Когда следующая пара"), callback_data=f"next:{entity_encoded}"))
    kb.row(types.InlineKeyboardButton(text=B("Оставшиеся пары"), callback_data=f"rem_menu:{entity_encoded}"))
    kb.row(types.InlineKeyboardButton(text=B("Где препод сейчас"), callback_data=f"pg:where:0:{entity_encoded}"))
    if entity_encoded.startswith("t:"):
        kb.row(types.InlineKeyboardButton(text=B("Предметы преподавателя"), callback_data=f"tsubj:{entity_encoded}"))
    kb.row(types.InlineKeyboardButton(text=B("Свободные кабинеты"), callback_data=f"free:0:0:{entity_encoded}"))
    kb.row(types.InlineKeyboardButton(text=B("Экзамены и консультации"), callback_data=f"pg:exam:0:{entity_encoded}"))
    kb.row(types.InlineKeyboardButton(text=B("Календарь на телефон"), callback_data=f"ical:{entity_encoded}"))
    entity = entity_encoded.split(":", 1)[1]
    active = ACTIVE_MESSAGES.get(user_id)
    shown = active['date_str'] if active and active.get('entity') == entity else now_samara().strftime("%Y-%m-%d")
    day, month = shown[8:10], shown[5:7]
    # открывает выбор чата с готовым инлайн-запросом на открытый день
    kb.row(types.InlineKeyboardButton(text=B("Поделиться расписанием"), switch_inline_query=f"{day}.{month}, {entity}"))
    kb.row(types.InlineKeyboardButton(text=B("Инлайн-режим"), callback_data=f"inline_help:{entity_encoded}"))
    kb.row(*nav_buttons(user_id, "home"))
    text = f"<b>{B('Прочее')}</b>\n\n{B('Выберите действие:')}\n\n<i>Разроботчек: @diowerz</i>"
    return text, kb.as_markup()

def _build_settings_root(user_id, entity_encoded):
    current_group = get_user_main_group(user_id)
    notif_enabled = get_user_notif_enabled(user_id)
    rofl_enabled = get_user_rofl_mode(user_id)
    rofl_pairs = get_user_rofl_pairs(user_id)
    hide_quick = get_user_hide_quick_groups(user_id)
    kb = InlineKeyboardBuilder()
    def B(txt):
        return rofl_replace(txt) if rofl_enabled else txt
    kb.row(
        types.InlineKeyboardButton(text=B("Основная группа"), callback_data=f"settings_main:{entity_encoded}"),
        types.InlineKeyboardButton(text=B("Доп. группы"), callback_data=f"settings_extra:{entity_encoded}")
    )
    light = get_user_flag(user_id, "light", False)
    early = get_user_flag(user_id, "early_end", False)
    row = [types.InlineKeyboardButton(text=(B("Уведомления: [Вкл]") if notif_enabled else B("Уведомления: [Выкл]")), callback_data=f"toggle_notif:{entity_encoded}")]
    if not light or rofl_enabled:          # включённый рофлрежим должно быть чем выключить
        row.insert(0, types.InlineKeyboardButton(text=B("Рофлрежим"), callback_data=f"settings_rofl:{entity_encoded}"))
    kb.row(*row)
    kb.row(types.InlineKeyboardButton(text=(B("Вид бота: лёгкий") if light else B("Вид бота: полный")), callback_data=f"flag:light:{entity_encoded}"))
    kb.row(types.InlineKeyboardButton(text=(B("2 пара до 11:30 (по факту)") if early else B("2 пара до 11:40 (по расписанию)")), callback_data=f"flag:early_end:{entity_encoded}"))
    if not light:
        kb.row(types.InlineKeyboardButton(text=B("Кнопки под расписанием"), callback_data=f"kb:open:-:{entity_encoded}"))
        selected = get_user_flag(user_id, "actual_selected", False)
        kb.row(types.InlineKeyboardButton(text=(B("«К текущему»: открытая") if selected else B("«К текущему»: основная")), callback_data=f"flag:actual_selected:{entity_encoded}"))
        rich_view = get_user_flag(user_id, "rich_view", False)
        kb.row(types.InlineKeyboardButton(text=(B("Красивый вид: [Вкл]") if rich_view else B("Красивый вид: [Выкл]")), callback_data=f"richmenu:{entity_encoded}"))
    kb.row(*nav_buttons(user_id, f"back_settings:{entity_encoded}"))
    text = (
        f"<b>{B('Настройки')}</b>\n\n"
        f"{B('Основная группа')}: <b>{current_group}</b>\n"
        f"{B('Доп. группы')}: <b>{', '.join(get_user_extra_groups(user_id)) or B('нет')}</b>\n"
        f"{B('Уведомления')}: {B('включены') if notif_enabled else B('выключены')}\n"
        f"{B('Рофлрежим')}: {B('включен') if rofl_enabled else B('выключен')}\n"
        + (f"└ Рофлорежим для пар: {B('включен') if rofl_pairs else B('выключен')}\n" if rofl_enabled else "") +
        f"{B('Вид бота')}: {B('лёгкий, только расписание') if light else B('полный')}\n\n"
        f"<i>Разроботчек: @diowerz</i>"
    )
    return text, kb.as_markup()

async def render_settings_root(user_id, entity_encoded):
    text, markup = _build_settings_root(user_id, entity_encoded)
    return text, markup



async def render_settings_rofl(user_id, entity_encoded):
    rofl_enabled = get_user_rofl_mode(user_id)
    rofl_pairs = get_user_rofl_pairs(user_id)
    kb = InlineKeyboardBuilder()
    kb.row(types.InlineKeyboardButton(text=("Рофларежым: [Вкл!]" if rofl_enabled else "Рофлрежим: [Выкл]"), callback_data=f"toggle_rofl:{entity_encoded}"))
    if rofl_enabled:
        kb.row(types.InlineKeyboardButton(text=("└ Рофлорежим для пар: [Вкл!]" if rofl_pairs else "└ Рофлорежим для пар: [Выкл :(]"), callback_data=f"toggle_rofl_pairs:{entity_encoded}"))
    kb.row(*nav_buttons(user_id, f"settings:{entity_encoded}"))
    if rofl_enabled:
        text = ("<b>Рофларежым</b>\n\nОн каверкает надписи и кнопачки.\n"
                "Падпункт «Рофлорежим для пар» каверкает ищё названия придметов.\n\n<i>Разроботчек: @diowerz</i>")
    else:
        text = ("<b>Рофлрежим</b>\n\nРофлрежим меняет надписи интерфейса (расписание, кнопки и т.п.).\n"
                "Подпункт «Рофлорежим для пар» (виден при включённом рофлрежиме) коверкает ещё названия предметов.\n\n"
                "<i>Разроботчек: @diowerz</i>")
    return text, kb.as_markup()

async def render_inline_help(user_id, entity_encoded):
    text = (
        "<b>Инлайн-режим расписания</b>\n\n"
        "В любом чате напиши <code>@" + BOT_USERNAME + " ...</code>\n\n"
        "Примеры:\n"
        "• <code>с</code> — сегодня для основной группы\n"
        "• <code>с, с-26-1</code> — сегодня для С-26-1\n"
        "• <code>с, созонова</code> — сегодня для Созоновой\n"
        "• <code>9.09</code> — 9 сентября\n"
        "• <code>9.12, с-26-1</code> — 9 декабря для С-26-1\n"
        "• <code>9 ноября</code> — 9 ноября\n"
        "• <code>и-26-1</code>, <code>и261</code>, <code>И-26-1</code> — группа\n"
        "• <code>созонова</code>, <code>соковикова</code> — преподаватель\n\n"
        "Можно писать через запятую или через пробел.\n"
        "Если группа/препод не указаны — берётся твоя основная группа из настроек.\n\n"
        "<i>Разроботчек: @diowerz</i>"
    )
    if get_user_rofl_mode(user_id):
        for old, new in (("Инлайн-режим расписания", "Инлайн-рижим расписаня"), ("В любом чате напиши", "В любом чати напеши"),
                         ("Примеры:", "Примерчики:"), ("сегодня для основной группы", "сиводня для аснавной групы"),
                         ("сегодня для", "сиводня для"), ("группа\n", "група\n"), ("преподаватель", "припод"),
                         ("Можно писать через запятую или через пробел.", "Можна песать чериз запитую или прабел."),
                         ("Если группа/препод не указаны — берётся твоя основная группа из настроек.", "Ни указал групу/припода — возьму твою аснавную из настроек.")):
            text = text.replace(old, new)
    kb = InlineKeyboardBuilder()
    kb.row(*nav_buttons(user_id, f"more:{entity_encoded}"))
    return text, kb.as_markup()

async def render_calendar(year, month, entity_encoded, user_id):
    kb = InlineKeyboardBuilder()
    pm = month - 1 if month > 1 else 12
    py = year if month > 1 else year - 1
    nm = month + 1 if month < 12 else 1
    ny = year if month < 12 else year + 1
    kb.row(types.InlineKeyboardButton(text="<", callback_data=f"cal:{py}:{pm}:{entity_encoded}"), types.InlineKeyboardButton(text=f"{ui(user_id, MONTH_NAMES_NOM[month-1])} {year}", callback_data="ignore"), types.InlineKeyboardButton(text=">", callback_data=f"cal:{ny}:{nm}:{entity_encoded}"))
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
    kb.row(*nav_buttons(user_id, f"date:{now_samara().strftime('%Y-%m-%d')}:{entity_encoded}"))
    return f"<b>{ui(user_id, 'Выберите дату')}</b>", kb.as_markup()


PICKERS = {
    'grp': "Выберите группу",
    'teach': "Выберите преподавателя",
    'main': "Основная группа",
    'extra': "Доп. группы",
    'rem': "Оставшиеся пары: выберите группу",
    'exam': "Экзамены и консультации: выберите группу",
    'where': "Где препод сейчас: выберите фамилию",
}
PAGE_SIZE = 24

def course_of(group: str) -> int:
    """Курс по году набора в названии; 9 = не определён."""
    m = GROUP_RE.search(group)
    if not m:
        return 9
    now = now_samara()
    start_year = now.year if now.month >= 8 else now.year - 1
    course = start_year % 100 - int(m.group(1)) + 1
    return course if 1 <= course <= 6 else 9

def groups_by_course():
    result = {}
    for g in sorted(GROUPS):
        result.setdefault(course_of(g), []).append(g)
    return dict(sorted(result.items()))

def group_page(group: str) -> str:
    """Курс и страница, на которой лежит группа."""
    items = groups_by_course().get(course_of(group), [])
    index = items.index(group) if group in items else 0
    return f"{course_of(group)}.{index // PAGE_SIZE}"

def nav_buttons(user_id, back_cb: str, extra=()):
    """Нижний ряд любого меню. «Главное меню» появляется, только если «Назад» ведёт не на главный экран."""
    rofl = get_user_rofl_mode(user_id)
    main_group = get_user_main_group(user_id)
    today = now_samara().strftime("%Y-%m-%d")
    row = [types.InlineKeyboardButton(text=rofl_replace("Назад") if rofl else "Назад", callback_data=back_cb), *extra]
    if back_cb not in ("home", f"back_settings:g:{main_group}", f"date:{today}:g:{main_group}"):
        row.append(types.InlineKeyboardButton(text=rofl_replace("Главное меню") if rofl else "Главное меню", callback_data="home"))
    return row

def render_picker(user_id, kind, page, entity_encoded):
    """page: "0" — первый экран, "1.0" — курс 1, страница 0; у преподавателей просто номер."""
    rofl = get_user_rofl_mode(user_id)
    def B(txt):
        return rofl_replace(txt) if rofl else txt
    by_teacher = kind in ('teach', 'where')
    main_group = get_user_main_group(user_id)
    extras = get_user_extra_groups(user_id)
    course, _, number = str(page).partition('.')
    courses = {} if by_teacher else groups_by_course()
    back = f"settings:{entity_encoded}" if kind in ('main', 'extra') else f"more:{entity_encoded}"
    title = B(PICKERS[kind])
    kb = InlineKeyboardBuilder()
    course_menu = not by_teacher and len(courses) > 1 and int(course) not in courses
    if course_menu:
        buttons = []
        for c, items in courses.items():
            name = B("Другие группы") if c == 9 else f"{c} {B('курс')}"
            buttons.append(types.InlineKeyboardButton(text=f"{name} ({len(items)})", callback_data=f"pg:{kind}:{c}.0:{entity_encoded}"))
        for i in range(0, len(buttons), 2):
            kb.row(*buttons[i:i + 2])
    else:
        if by_teacher:
            items, number, prefix = list(TEACHERS), course, ""
        else:
            c = int(course) if int(course) in courses else next(iter(courses), 9)
            items, prefix = courses.get(c, []), f"{c}."
            if len(courses) > 1:
                title += f" · {B('Другие группы') if c == 9 else f'{c} ' + B('курс')}"
                back = f"pg:{kind}:0:{entity_encoded}"
        pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
        number = max(0, min(int(number or 0), pages - 1))
        buttons = []
        for item in items[number * PAGE_SIZE:(number + 1) * PAGE_SIZE]:
            label = item
            if kind == 'main':
                label = f"[ {item} ]" if item == main_group else item
                data = f"set_group:{item}:{entity_encoded}"
            elif kind == 'extra':
                label = f"{item} ({B('осн.')})" if item == main_group else (f"[✓] {item}" if item in extras else item)
                data = "ignore" if item == main_group else f"toggle_extra:{item}:{entity_encoded}"
            elif kind == 'rem':
                data = f"rem_show:{item}:{_period_for_date(now_samara())}"
            elif kind == 'exam':
                data = f"exam:{item}"
            elif kind == 'where':
                data = f"where:{item}"
            else:
                data = f"{kind}:{item}"
            buttons.append(types.InlineKeyboardButton(text=label, callback_data=data))
        per_row = 2 if by_teacher else 3
        for i in range(0, len(buttons), per_row):
            kb.row(*buttons[i:i + per_row])
        if pages > 1:
            kb.row(types.InlineKeyboardButton(text="«", callback_data=f"pg:{kind}:{prefix}{(number - 1) % pages}:{entity_encoded}"),
                   types.InlineKeyboardButton(text=f"{number + 1}/{pages}", callback_data="ignore"),
                   types.InlineKeyboardButton(text="»", callback_data=f"pg:{kind}:{prefix}{(number + 1) % pages}:{entity_encoded}"))
    if kind == 'extra':
        kb.row(types.InlineKeyboardButton(text=B("Очистить доп. группы"), callback_data=f"clear_extra:{entity_encoded}"))
    kb.row(*nav_buttons(user_id, back))
    text = f"<b>{title}</b>"
    if kind == 'main':
        text += f"\n\n{B('Выбрана')}: <b>{main_group}</b>"
    elif kind == 'extra':
        text += f"\n\n{B('Выбраны')}: <b>{', '.join(extras) or B('нет')}</b>"
    return text, kb.as_markup()

def _back_kb(user_id, back_cb, extra_rows=()):
    kb = InlineKeyboardBuilder()
    for row in extra_rows:
        kb.row(*row)
    kb.row(*nav_buttons(user_id, back_cb))
    return kb.as_markup()

async def show(call, text, markup):
    try:
        await edit_screen(call.message, text, markup)
    except TelegramBadRequest as e:
        if "message is not modified" not in e.message:
            raise

@dp.callback_query.outer_middleware()
async def pause_tracking(handler, call, data):
    """Пока открыто меню, планировщик не должен заменять его расписанием."""
    active = ACTIVE_MESSAGES.get(call.from_user.id)
    if active and call.message and active.get('msg_id') == call.message.message_id:
        if not call.data.startswith(("ignore", "refresh:", "confirm:", "cancel:")):
            active['paused'] = True
    return await handler(call, data)

@dp.callback_query(F.data.startswith("pg:"))
async def handle_page(call: CallbackQuery):
    _, kind, page, entity_encoded = call.data.split(":", 3)
    await show(call, *render_picker(call.from_user.id, kind, page, entity_encoded))
    await call.answer()

def render_rich_menu(user_id, entity_encoded):
    enabled = get_user_flag(user_id, "rich_view", False)
    kb = InlineKeyboardBuilder()
    kb.row(types.InlineKeyboardButton(text=ui(user_id, "Красивый вид: [Вкл]" if enabled else "Красивый вид: [Выкл]"), callback_data=f"rich:rich_view:{entity_encoded}"))
    if enabled:
        for flag, name in RICH_PARTS:
            state = "[Вкл]" if get_user_flag(user_id, flag, True) else "[Выкл]"
            kb.row(types.InlineKeyboardButton(text=ui(user_id, f"{name}: {state}"), callback_data=f"rich:{flag}:{entity_encoded}"))
    kb.row(*nav_buttons(user_id, f"settings:{entity_encoded}"))
    text = (f"<b>{ui(user_id, 'Красивый вид')}</b>\n\n{ui(user_id, 'Выбери, где показывать таблицы.')}\n"
            f"{ui(user_id, 'Если сообщения перестали показываться, отправь')} /view")
    return text, kb.as_markup()

@dp.callback_query(F.data.startswith("richmenu:"))
async def handle_rich_menu(call: CallbackQuery):
    await show(call, *render_rich_menu(call.from_user.id, call.data.split(":", 1)[1]))
    await call.answer()

@dp.callback_query(F.data.startswith("rich:"))
async def handle_rich_toggle(call: CallbackQuery):
    _, flag, entity_encoded = call.data.split(":", 2)
    user_id = call.from_user.id
    default = flag != "rich_view"
    if flag == "rich_view" and not get_user_flag(user_id, flag, False) and not rich_available():
        await call.answer("Красивый вид пока недоступен: на сервере старая версия aiogram.", show_alert=True)
        return
    set_user_flag(user_id, flag, not get_user_flag(user_id, flag, default))
    await show(call, *render_rich_menu(user_id, entity_encoded))
    await call.answer()

@dp.callback_query(F.data.startswith("flag:"))
async def handle_flag(call: CallbackQuery):
    _, name, entity_encoded = call.data.split(":", 2)
    user_id = call.from_user.id
    set_user_flag(user_id, name, not get_user_flag(user_id, name, name == "week_button"))
    await show(call, *_build_settings_root(user_id, entity_encoded))
    await call.answer()

@dp.callback_query(F.data.startswith("week:"))
async def handle_week(call: CallbackQuery):
    _, offset, _, group = call.data.split(":", 3)
    offset = int(offset) if offset in ("-1", "0", "1") else 0     # только прошлая, эта и следующая
    user_id = call.from_user.id
    await call.answer(ui(user_id, "Загружаю неделю..."))
    today = now_samara().replace(hour=0, minute=0, second=0, microsecond=0)
    anchor = today + timedelta(days=1) if today.weekday() == 6 else today
    monday = anchor - timedelta(days=anchor.weekday()) + timedelta(weeks=offset)
    distort = get_user_rofl_subjects(user_id)
    titles = {-1: "Прошлая неделя", 0: "Эта неделя", 1: "Следующая неделя"}
    names = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб"]
    blocks = [f"<b>{ui(user_id, titles[offset])} · {html.escape(group, quote=False)}</b>\n"
              f"<i>{monday.strftime('%d.%m')} – {(monday + timedelta(days=5)).strftime('%d.%m')}</i>"]
    rich = [f"<h3>{ui(user_id, titles[offset])} · {_esc(group)}</h3>",
            f"<p><i>{monday.strftime('%d.%m')} – {(monday + timedelta(days=5)).strftime('%d.%m')}</i></p>"]
    for i in range(6):
        day = monday + timedelta(days=i)
        lines, rows = [], []
        day_lessons = await get_schedule_for_date(day, group)
        windows = windows_before(day_lessons, day)
        for index, les in enumerate(day_lessons):
            for number, start, _ in windows.get(index, []):
                word = f"{ui(user_id, 'окно')} ({number} {ui(user_id, 'пара')})"
                lines.append(f"<code>{start.strftime('%H:%M')}</code> <i>{word}</i>")
                rows.append([f"<code>{start.strftime('%H:%M')}</code>", f"<i>{word}</i>"])
            subject = rofl_replace_subject(les['subject']) if distort else les['subject']
            note = les.get('note')
            if note and distort:
                note = rofl_replace_subject(note)
            place = ui(user_id, "дистанционно") if les.get('is_distance') else fmt_cabinet(les.get('cabinet'))
            line = f"<code>{les['start_time'].strftime('%H:%M')}</code> <b>{html.escape(subject, quote=False)}</b>"
            details = ", ".join(x for x in (note, place) if x)
            if details:
                line += f" · <i>{html.escape(details, quote=False)}</i>"
            lines.append(line)
            rows.append([f"<code>{les['start_time'].strftime('%H:%M')}</code>",
                         r_lines(f"<b>{_esc(subject)}</b>", f"<i>{_esc(les['teacher'])}</i>" if les.get('teacher') else "",
                                 f"<i>{_esc(details)}</i>" if details else "")])
        none_text = "нет занятий" if (group, day.strftime("%Y-%m-%d")) in SCHEDULE_CACHE else "не загрузилось"
        body = "\n".join(lines) or f"<i>{ui(user_id, none_text)}</i>"
        is_today = day.date() == today.date()
        mark = f" · {ui(user_id, 'сегодня')}" if is_today else ""
        blocks.append(f"<b><u>{names[i]} · {day.strftime('%d.%m')}</u></b>{mark}\n<blockquote>{body}</blockquote>")
        head = f"<b>{names[i]} · {day.strftime('%d.%m')}</b>{mark}"
        if rows:
            table = r_table([ui(user_id, "Время"), ui(user_id, "Пара")], rows, centered=(0,))
            rich.append(r_details(f"{head} — {ui(user_id, 'пар')}: {len(day_lessons)}", table, opened=is_today))
        else:
            rich.append(f"<p>{head} — {ui(user_id, none_text)}</p>")
    others = [types.InlineKeyboardButton(text=ui(user_id, titles[o]), callback_data=f"week:{o}:g:{group}") for o in (-1, 0, 1) if o != offset]
    text = Screen("\n".join(blocks), "".join(rich) if rich_on(user_id, "rich_week") else None)
    await show(call, text, _back_kb(user_id, f"date:{today.strftime('%Y-%m-%d')}:g:{group}", [others]))

def _parse_exam(summary: str, location: str):
    """('Биология', 'консультация', '107', '') из 'Биология (консультация) · 107' и '107'."""
    def room(value):
        return re.sub(r'^каб(инет)?\.?\s*', '', value.strip(), flags=re.IGNORECASE).lower()
    parts = [p.strip() for p in summary.split(" · ") if p.strip()] or [summary]
    subject, note = _split_subject_note(parts[0])
    place, other = location.strip(), []
    for part in parts[1:]:
        if re.fullmatch(r'(каб(инет)?\.?\s*)?\d{1,4}[а-яё]?', part, re.IGNORECASE):
            place = place or part
        elif room(part) != room(place):
            other.append(part)
    return subject, note or "", place, ", ".join(other)

def _parse_exam_page(soup):
    """{группа: [(начало, предмет, «консультация»/«экзамен», кабинет, преподаватель)]}"""
    result = {}
    for section in soup.select("section.exams-group"):
        head = section.find("h3")
        if not head:
            continue
        items = result.setdefault(_normalize_group(head.get_text(strip=True)), [])
        for row in section.select("table.exams-table tbody tr"):
            title, cells = row.find("th"), row.find_all("td")
            if not title:
                continue
            teacher_tag = title.find("span", class_="exams-teacher")
            teacher = teacher_tag.get_text(" ", strip=True) if teacher_tag else ""
            subject = " ".join(s.strip() for s in title.find_all(string=True, recursive=False) if s.strip())
            for kind, cell in zip(("консультация", "экзамен"), cells):
                stamps = [t.get("datetime", "") for t in cell.find_all("time")]
                if len(stamps) < 2:
                    continue
                try:
                    start = datetime.strptime(f"{stamps[0]} {stamps[1][:5]}", "%Y-%m-%d %H:%M").replace(tzinfo=SAMARA_TZ)
                except ValueError:
                    continue
                place = cell.find("span")
                items.append((start, subject, kind, place.get_text(strip=True) if place else "", teacher))
    return result

def _short_name(full: str) -> str:
    parts = full.split()
    return " ".join([parts[0], "".join(p[0] + "." for p in parts[1:3])]).strip() if parts else ""

def _exam_page(group):
    soup = get_day_page(f"{BASE_URL}/rasp/?tab=exams", EXAM_PAGE_TTL)
    if soup is None:
        return []
    cached = getattr(soup, "ipek_exams", None)
    if not isinstance(cached, dict):
        cached = soup.ipek_exams = _parse_exam_page(soup)
    return cached.get(_normalize_group(group), [])

def _exam_events(group, since=None):
    """[(начало, название, кабинет, преподаватель)]: календарь группы плюс страница экзаменов."""
    since = since or now_samara()
    official = [item for item in _exam_page(group) if item[0] >= since]
    fetched_at, cal = get_ics_calendar(group)
    if cal is None and not official:
        return None
    now = now_samara()
    found = set()
    for ev in recurring_ical_events.of(cal).between(since, now + timedelta(days=240)) if cal else []:
        summary = str(ev.get('SUMMARY', '')).strip()
        if not re.search(r'консульт|конс\.|экзамен|зач[её]т|квалификац', summary, re.IGNORECASE):
            continue
        start = ev.get('DTSTART').dt
        if not isinstance(start, datetime):
            start = datetime.combine(start, datetime.min.time(), tzinfo=SAMARA_TZ)
        elif start.tzinfo is None:
            start = start.replace(tzinfo=SAMARA_TZ)
        start = start.astimezone(SAMARA_TZ)
        found.add((start, summary, str(ev.get('LOCATION', '') or '').strip()))
    teachers = {item[0]: _short_name(item[4]) for item in official}
    result = [(start, summary, location, teachers.pop(start, "")) for start, summary, location in sorted(found)]
    listed = {item[0] for item in result}
    for start, subject, kind, place, teacher in official:
        if start not in listed:
            result.append((start, f"{subject} ({kind})", place, _short_name(teacher)))
    return sorted(result)

def _exam_rich(user_id, group, events, distort):
    """Все экзамены и консультации учебного года: ближайшие таблицами, прошедшие свёрнуты."""
    today = now_samara().date()
    week = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
    upcoming, past, seen = {}, [], set()
    for start, summary, location, teacher in events:
        subject, note, place, other = _parse_exam(summary, location)
        if (start, subject, note) in seen:
            continue
        seen.add((start, subject, note))
        if distort:
            subject, note = rofl_replace_subject(subject), rofl_replace_subject(note)
        info = r_lines(f"<b>{_esc(subject)}</b>", f"<i>{_esc(note)}</i>" if note else "",
                       _esc(fmt_cabinet(place)) if place else "", _esc(other) if other else "",
                       f"<i>{_esc(teacher)}</i>" if teacher else "")
        if start.date() < today:
            past.append([start.strftime('%d.%m'), info])
        else:
            upcoming.setdefault(start.date(), []).append([f"<code>{start.strftime('%H:%M')}</code>", info])
    parts = [f"<h3>{ui(user_id, 'Экзамены и консультации')}</h3>", f"<p><b>{_esc(group)}</b></p>"]
    headers = [ui(user_id, "Время"), ui(user_id, "Предмет")]
    for day, rows in list(upcoming.items())[:60]:
        parts.append(f"<h5>{day.strftime('%d.%m')} · {ui(user_id, week[day.weekday()])}</h5>")
        parts.append(r_table(headers, rows, centered=(0,)))
    if not upcoming:
        parts.append(f"<p>{ui(user_id, 'Впереди пока ничего нет.')}</p>")
    if past:
        table = r_table([ui(user_id, "Дата"), ui(user_id, "Предмет")], past[-100:], centered=(0,))
        parts.append(r_details(f"{ui(user_id, 'Прошедшие')} ({len(past)})", table))
    return "".join(parts)

@dp.callback_query(F.data.startswith("exam:"))
async def handle_exams(call: CallbackQuery):
    group = call.data.split(":", 1)[1]
    user_id = call.from_user.id
    await call.answer(ui(user_id, "Загружаю..."))
    now = now_samara()
    year_start = datetime(now.year if now.month >= 8 else now.year - 1, 9, 1, tzinfo=SAMARA_TZ)
    everything = await asyncio.to_thread(_exam_events, group, year_start)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    events = None if everything is None else [e for e in everything if e[0] >= today]
    distort = get_user_rofl_subjects(user_id)
    text = f"<b>{ui(user_id, 'Экзамены и консультации')} · {html.escape(group, quote=False)}</b>"
    if events is None:
        text += "\n\n" + ui(user_id, "Не удалось загрузить календарь, попробуй позже.")
    elif not events:
        text += "\n\n" + ui(user_id, "Впереди пока ничего нет." if everything else "В календаре группы пока ничего нет.")
    days, seen = {}, set()
    week = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
    for start, summary, location, teacher in events or []:
        subject, note, place, other = _parse_exam(summary, location)
        if (start, subject, note) in seen:
            continue
        seen.add((start, subject, note))
        if distort:
            subject, note = rofl_replace_subject(subject), rofl_replace_subject(note)
        line = f"<code>{start.strftime('%H:%M')}</code> <b>{html.escape(subject, quote=False)}</b>"
        if note:
            line += f" · <i>{html.escape(note, quote=False)}</i>"
        details = [fmt_cabinet(place) if place else "", other]
        details = " · ".join(x for x in details + [teacher] if x)
        if details:
            line += f"\n{html.escape(details, quote=False)}"
        days.setdefault(start.date(), []).append(line)
    for day, lines in days.items():
        block = f"\n\n<b><u>{day.strftime('%d.%m')} · {ui(user_id, week[day.weekday()])}</u></b>\n<blockquote>" + "\n".join(lines) + "</blockquote>"
        if len(text) + len(block) > 3900:
            text += "\n\n…"
            break
        text += block
    back = f"pg:exam:{group_page(group)}:g:{get_user_main_group(user_id)}"
    rich = _exam_rich(user_id, group, everything, distort) if everything and rich_on(user_id, "rich_exam") else None
    await show(call, Screen(text, rich), _back_kb(user_id, back))


@dp.callback_query(F.data.startswith("where:"))
async def handle_where(call: CallbackQuery):
    teacher = call.data.split(":", 1)[1]
    user_id = call.from_user.id
    await call.answer(ui(user_id, "Ищу..."))
    today = now_samara()
    lessons = user_lessons(user_id, await get_schedule_for_date(today, teacher, True))
    loaded = (teacher, today.strftime("%Y-%m-%d")) in SCHEDULE_CACHE
    now_time = today.time()
    distort = get_user_rofl_subjects(user_id)
    title = f"{html.escape(teacher, quote=False)} {ui(user_id, 'сегодня')}"
    lines = [f"<b>{title}</b>", ""]
    if not loaded:
        lines.append(ui(user_id, "Сайт не отвечает, попробуй позже."))
    elif not lessons:
        lines.append(ui(user_id, "Пар в расписании нет."))
    next_shown = False
    table = []
    for les in lessons:
        start, end = les['start_time'], les['end_time']
        running = start <= now_time < end
        mark = "●" if running else ("×" if end <= now_time else "○")
        if les.get('is_distance'):
            place = ui(user_id, "дистанционно")
        else:
            place = fmt_cabinet(les.get('cabinet')) or ui(user_id, "кабинет не указан")
        subject = rofl_replace_subject(les['subject']) if distort else les['subject']
        if les.get('note'):
            subject += f" · {rofl_replace_subject(les['note']) if distort else les['note']}"
        groups = les.get('group') or ""
        when = ""
        if running:
            when = _countdown("конец", end, user_id)
        elif start > now_time and not next_shown:
            when = _countdown("начало", start, user_id)
            next_shown = True
        line = (f"{mark} <code>{start.strftime('%H:%M')}–{end.strftime('%H:%M')}</code> · <b>{_esc(place)}</b>\n"
                f"   {_esc(subject)} · <i>{_esc(groups)}</i>")
        if when:
            line += "\n   " + when
        lines.append(line)
        table.append([f"{mark}<br/><code>{start.strftime('%H:%M')}</code><br/><code>{end.strftime('%H:%M')}</code>",
                      r_lines(f"<b>{_esc(place)}</b>", _esc(subject), f"<i>{_esc(groups)}</i>", when)])
    main_group = get_user_main_group(user_id)
    buttons = [[types.InlineKeyboardButton(text=ui(user_id, "Открыть расписание"), callback_data=f"teach:{teacher}"),
                types.InlineKeyboardButton(text=ui(user_id, "Предметы преподавателя"), callback_data=f"tsubj:t:{teacher}")]]
    rich = None
    if table and rich_on(user_id, "rich_where"):
        rich = f"<h3>{title}</h3>" + r_table([ui(user_id, "Время"), ui(user_id, "Где")], table, centered=(0,))
    await show(call, Screen("\n".join(lines), rich), _back_kb(user_id, f"pg:where:0:g:{main_group}", buttons))

def _room_day(date_str):
    """({номер пары: (начало, конец)}, {кабинет: пары}, все кабинеты) или None."""
    soup = get_day_page(f"{BASE_URL}/rasp/?m=room&d={date_str}")
    if soup is None:
        return None
    slots, lessons, seen = {}, {}, []
    for card in soup.find_all("section", class_="card"):
        link = card.find("a", class_="ch")
        found = re.search(r'[?&]sel=([^&]+)', link.get("href", "")) if link else None
        if not found:
            continue
        room = unquote(found.group(1).replace("+", " "))
        seen.append(room)
        for slot in card.find_all("div", class_="slot"):
            num = slot.find("div", class_="n")
            bold = num.find("b") if num else None
            if not bold or not bold.text.strip().isdigit():
                continue
            try:
                slots[int(bold.text.strip())] = (_clock(slot.get("data-start", "")), _clock(slot.get("data-end", "")))
            except ValueError:
                continue
        # на странице кабинета в жирном — преподаватель, перед ним группы
        lessons[room] = _merge_lessons(_slot_lessons(card, True), True)
    if not seen and not _is_empty_day(soup):
        return None
    return slots, lessons, list(ROOMS) or seen

def _room_date(offset):
    now = now_samara()
    day = now if now.weekday() != 6 else now + timedelta(days=1)
    return _shift_date(day, 1) if offset == "1" else day

async def _load_rooms(user_id, day):
    loaded = await asyncio.to_thread(_room_day, day.strftime("%Y-%m-%d"))
    if loaded and get_user_flag(user_id, "early_end", False):
        slots, lessons, rooms = loaded
        loaded = ({n: (a, _early_end(b)) for n, (a, b) in slots.items()},
                  {r: user_lessons(user_id, l) for r, l in lessons.items()}, rooms)
    return loaded

def _day_title(day):
    return f"{day.strftime('%d.%m')} ({['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс'][day.weekday()]})"

def _day_switch(user_id, offset, callback):
    """Ряд «сегодня / следующий день»; callback — функция от offset."""
    labels = ("Сегодня" if now_samara().weekday() != 6 else "Понедельник", "Следующий день")
    return [types.InlineKeyboardButton(text=ui(user_id, f"[ {name} ]" if offset == str(i) else name), callback_data=callback(i))
            for i, name in enumerate(labels)]

def _room_title(user_id, room):
    return f"{ui(user_id, 'каб.')} {room}" if room[:1].isdigit() else room

@dp.callback_query(F.data.startswith("free:"))
async def handle_free_rooms(call: CallbackQuery):
    _, offset, pair, entity_encoded = call.data.split(":", 3)
    user_id = call.from_user.id
    await call.answer(ui(user_id, "Ищу свободные кабинеты..."))
    now = now_samara()
    day = _room_date(offset)
    loaded = await _load_rooms(user_id, day)
    title = f"{ui(user_id, 'Свободные кабинеты')} · {_day_title(day)}"
    text, rich, rows = f"<b>{title}</b>", None, []
    if loaded is None:
        text += "\n\n" + ui(user_id, "Сайт не отвечает, попробуй позже.")
    elif not loaded[0]:
        text += "\n\n" + ui(user_id, "В этот день пар нет, все кабинеты свободны по расписанию.")
    else:
        slots, lessons, rooms = loaded
        selected = int(pair) if pair.isdigit() and int(pair) in slots else None
        if selected is None:
            # текущая или ближайшая пара
            upcoming = [n for n in sorted(slots) if day.date() > now.date() or slots[n][1] > now.time()]
            selected = upcoming[0] if upcoming else max(slots)
        start, end = slots[selected]
        busy = {room: [l for l in items if l['pair_num'] == selected] for room, items in lessons.items()}
        busy = {room: items for room, items in busy.items() if items}
        free = [r for r in rooms if r[:1].isdigit() and r not in busy]
        halls = [r for r in rooms if not r[:1].isdigit() and r != "Дистанционно" and r not in busy]
        floors = {}
        for room in free:
            floors.setdefault(room[0], []).append(room)
        when = f"{selected} {ui(user_id, 'пара')} · {start.strftime('%H:%M')}–{end.strftime('%H:%M')}"
        counts = f"{ui(user_id, 'Свободно кабинетов')}: {len(free)} · {ui(user_id, 'занято')}: {len(busy)}"
        text += f"\n<code>{when}</code>\n<i>{counts}</i>"
        for floor, items in sorted(floors.items()):
            text += f"\n\n<b>{floor} {ui(user_id, 'этаж')}</b>\n<blockquote>{_esc(' · '.join(items))}</blockquote>"
        if not free:
            text += "\n\n" + ui(user_id, "Свободных кабинетов нет.")
        if halls:
            text += f"\n\n<b>{ui(user_id, 'Залы и прочее')}</b>\n<blockquote>{_esc(' · '.join(halls))}</blockquote>"
        taken = []
        for room, items in sorted(busy.items()):
            who = "; ".join(f"{l.get('cabinet') or '—'} — {l['subject']}" for l in items)
            taken.append((room, who))
        if taken:
            block = "\n".join(f"▸ <b>{_esc(_room_title(user_id, r))}</b>: {_esc(w)}" for r, w in taken)
            if len(text) + len(block) < 3800:
                text += f"\n\n<b>{ui(user_id, 'Заняты')}</b>\n<blockquote expandable>{block}</blockquote>"
        note = ui(user_id, "Свободны по расписанию. Кабинет может быть закрыт.")
        text += f"\n\n<i>{note}</i>"
        if rich_on(user_id, "rich_room"):
            parts = [f"<h3>{title}</h3>", f"<p><b>{when}</b><br/><i>{counts}</i></p>"]
            table = [[floor, _esc(", ".join(items))] for floor, items in sorted(floors.items())]
            if halls:
                table.append(["—", _esc(", ".join(halls))])
            if table:
                parts.append(r_table([ui(user_id, "Этаж"), ui(user_id, "Свободны")], table, centered=(0,)))
            else:
                parts.append(f"<p>{ui(user_id, 'Свободных кабинетов нет.')}</p>")
            if taken:
                parts.append(r_details(f"{ui(user_id, 'Заняты')} ({len(taken)})",
                                       r_table([ui(user_id, "Кабинет"), ui(user_id, "Кто")],
                                               [[_esc(r), _esc(w)] for r, w in taken], centered=(0,))))
            parts.append(f"<footer>{note}</footer>")
            rich = "".join(parts)
        rows.append([types.InlineKeyboardButton(text=f"[{n}]" if n == selected else str(n),
                                                callback_data=f"free:{offset}:{n}:{entity_encoded}") for n in sorted(slots)])
    rows.append(_day_switch(user_id, offset, lambda i: f"free:{i}:0:{entity_encoded}"))
    rows.append([types.InlineKeyboardButton(text=ui(user_id, "Расписание кабинета"), callback_data=f"rooms:{offset}:{entity_encoded}")])
    await show(call, Screen(text, rich), _back_kb(user_id, f"more:{entity_encoded}", rows))

@dp.callback_query(F.data.startswith("rooms:"))
async def handle_room_list(call: CallbackQuery):
    _, offset, entity_encoded = call.data.split(":", 2)
    user_id = call.from_user.id
    await call.answer()
    if not ROOMS:
        await asyncio.to_thread(refresh_directory)
    def button(i, room):
        return types.InlineKeyboardButton(text=room, callback_data=f"room:{offset}:{i}:{entity_encoded}")
    numbered = [button(i, r) for i, r in enumerate(ROOMS) if r[:1].isdigit()]
    halls = [button(i, r) for i, r in enumerate(ROOMS) if not r[:1].isdigit() and r != "Дистанционно"]
    rows = [numbered[i:i + 5] for i in range(0, len(numbered), 5)] + [halls[i:i + 2] for i in range(0, len(halls), 2)]
    text = f"<b>{ui(user_id, 'Расписание кабинета')}</b>\n\n"
    text += ui(user_id, "Выбери кабинет:" if rows else "Список кабинетов не загрузился, попробуй позже.")
    await show(call, text, _back_kb(user_id, f"free:{offset}:0:{entity_encoded}", rows))

@dp.callback_query(F.data.startswith("room:"))
async def handle_room(call: CallbackQuery):
    _, offset, index, entity_encoded = call.data.split(":", 3)
    user_id = call.from_user.id
    if int(index) >= len(ROOMS):
        await call.answer(ui(user_id, "Данные устарели, откройте заново"), show_alert=True)
        return
    await call.answer(ui(user_id, "Загружаю..."))
    room = ROOMS[int(index)]
    day = _room_date(offset)
    loaded = await _load_rooms(user_id, day)
    heading = f"{_room_title(user_id, room)} · {_day_title(day)}"
    text, rich = f"<b>{_esc(heading)}</b>", None
    now = now_samara()
    distort = get_user_rofl_subjects(user_id)
    if loaded is None:
        text += "\n\n" + ui(user_id, "Сайт не отвечает, попробуй позже.")
    else:
        slots, lessons, _ = loaded
        items = lessons.get(room, [])
        if not items:
            text += "\n\n" + ui(user_id, "Весь день свободен по расписанию.")
        table = []
        for number in sorted(set(slots) | {l['pair_num'] for l in items}) if items else []:
            here = [l for l in items if l['pair_num'] == number]
            start, end = slots.get(number) or (here[0]['start_time'], here[0]['end_time'])
            is_now = day.date() == now.date() and start <= now.time() < end
            past = day.date() == now.date() and end <= now.time()
            mark = "●" if is_now else ("×" if past else "○")
            text += f"\n\n{mark} <b>{number} {ui(user_id, 'пара')}</b> | <code>{start.strftime('%H:%M')} - {end.strftime('%H:%M')}</code>"
            cell = []
            for l in here:
                subject = rofl_replace_subject(l['subject']) if distort else l['subject']
                note = l.get('note')
                if note and distort:
                    note = rofl_replace_subject(note)
                details = [x for x in (l.get('cabinet'), l.get('group'), note) if x]
                text += f"\n<blockquote><b>{_esc(subject)}</b>\n" + "\n".join(f"<i>{_esc(x)}</i>" for x in details) + "</blockquote>"
                cell.append(r_lines(f"<b>{_esc(subject)}</b>", *[f"<i>{_esc(x)}</i>" for x in details]))
            if not here:
                text += f"\n<blockquote><i>{ui(user_id, 'свободен')}</i></blockquote>"
                cell.append(f"<i>{ui(user_id, 'свободен')}</i>")
            table.append([f"{number}<br/>{mark}", f"<code>{start.strftime('%H:%M')}</code><br/><code>{end.strftime('%H:%M')}</code>",
                          "<br/>".join(cell)])
        if table and rich_on(user_id, "rich_room"):
            rich = f"<h3>{_esc(heading)}</h3>" + r_table(["№", ui(user_id, "Время"), ui(user_id, "Пара")], table, centered=(0, 1))
    rows = [_day_switch(user_id, offset, lambda i: f"room:{i}:{index}:{entity_encoded}")]
    await show(call, Screen(text, rich), _back_kb(user_id, f"rooms:{offset}:{entity_encoded}", rows))

# ---------- когда следующая пара по каждому предмету ----------
def _next_from_stats(item, today):
    """Ближайшая будущая дата предмета из «По предметам» (на этот день расписание ещё не выложено)."""
    dates = sorted(d for d in item.get('dates') or [] if d > today)
    return (dates[0], (item.get('dates_pairs') or {}).get(dates[0], "")) if dates else None

async def next_lessons(group, days=7):
    """[(предмет, дата или None, пара или None, номера пар текстом, дата консультации или None)]"""
    now = now_samara()
    today = now.date()
    stats, _ = await get_rem_data(group, _period_for_date(now))
    found = {}
    for i in range(days):
        d = now + timedelta(days=i)
        if d.weekday() == 6:
            continue
        for lesson in await get_schedule_for_date(d, group):
            if lesson.get('is_event') or (i == 0 and lesson['end_time'] <= now.time()):
                continue
            found.setdefault(_normalize_subject(lesson['subject']), (lesson['subject'], d.date(), lesson))
    result, seen = [], set()
    for item in stats:
        key = _normalize_subject(item['subject'])
        if key in seen:
            continue
        seen.add(key)
        consult = next((d for d in item.get('consult_dates') or [] if d >= today), None)
        if key in found:
            _, day, lesson = found[key]
            result.append((item['subject'], day, lesson, "", consult))
        else:
            later = _next_from_stats(item, today + timedelta(days=days - 1))
            result.append((item['subject'], later[0] if later else None, None, later[1] if later else "", consult))
    for key, (subject, day, lesson) in found.items():
        if key not in seen:
            result.append((subject, day, lesson, "", None))
    result.sort(key=lambda r: (r[1] is None, r[1] or today, r[2]['start_time'] if r[2] else datetime.min.time(), r[0]))
    return result

@dp.callback_query(F.data.startswith("next:"))
async def handle_next(call: CallbackQuery):
    entity_encoded = call.data.split(":", 1)[1]
    user_id = call.from_user.id
    is_teacher = entity_encoded.startswith("t:")
    group = get_user_main_group(user_id) if is_teacher else entity_encoded.split(":", 1)[1]
    await call.answer(ui(user_id, "Загружаю..."))
    rows = await next_lessons(group)
    if get_user_flag(user_id, "early_end", False):
        rows = [(a, b, user_lessons(user_id, [c])[0] if c else None, d, e) for a, b, c, d, e in rows]
    distort = get_user_rofl_subjects(user_id)
    week = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    today = now_samara().date()
    title = ui(user_id, "Когда следующая пара")
    text = f"<b>{title}</b>\n<i>{_esc(group)}</i>"
    ready, waiting, nothing, table = [], [], [], []
    for subject, day, lesson, numbers, consult in rows:
        shown = rofl_replace_subject(subject) if distort else subject
        extra = f"{ui(user_id, 'консультация')} {consult.strftime('%d.%m')}" if consult else ""
        if lesson:
            date_text = ui(user_id, "сегодня") if day == today else f"{week[day.weekday()]} {day.strftime('%d.%m')}"
            when = f"{date_text}, {lesson['start_time'].strftime('%H:%M')}"
            place = ui(user_id, "дистанционно") if lesson.get('is_distance') else fmt_cabinet(lesson.get('cabinet'))
            details = " · ".join(x for x in (place, lesson.get('teacher'), lesson.get('note'), extra) if x)
            ready.append(f"▸ <b>{_esc(shown)}</b>\n<code>{when}</code>" + (f"\n<i>{_esc(details)}</i>" if details else ""))
        elif day:
            when = f"{week[day.weekday()]} {day.strftime('%d.%m')}"
            if numbers:
                when += f", {numbers} {ui(user_id, 'пара')}"
            details = extra
            waiting.append(f"▸ {_esc(shown)} — <code>{when}</code>" + (f" · {extra}" if extra else ""))
        else:
            when, details = "—", extra
            nothing.append(shown + (f" ({extra})" if extra else ""))
        table.append([f"<b>{_esc(shown)}</b>", when, _esc(details) if details else "—"])
    if not rows:
        text += "\n\n" + ui(user_id, "Не удалось получить список предметов, попробуй позже.")
    if ready:
        text += "\n\n" + "\n\n".join(ready)
    if waiting:
        text += f"\n\n<b>{ui(user_id, 'Позже (кабинет ещё не выложен)')}</b>\n<blockquote expandable>" + "\n".join(waiting) + "</blockquote>"
    if nothing:
        text += f"\n\n<b>{ui(user_id, 'Дальше пар не стоит')}</b>\n<blockquote expandable>{_esc(', '.join(nothing))}</blockquote>"
    if len(re.sub(r'<[^>]+>', '', text)) > 4000:
        text = f"<b>{title}</b>\n<i>{_esc(group)}</i>\n\n" + "\n\n".join(ready[:20])
    rich = None
    if table and rich_on(user_id, "rich_rem"):
        rich = (f"<h3>{title}</h3><p><i>{_esc(group)}</i></p>"
                + r_table([ui(user_id, "Предмет"), ui(user_id, "Когда"), ui(user_id, "Где и кто")], table[:80], centered=(1,)))
    await show(call, Screen(text, rich), _back_kb(user_id, f"more:{entity_encoded}"))

def _fetch_teacher_stats(key, period):
    """(строки, итоги) по странице «По предметам» преподавателя или None, если сайт не ответил."""
    now = now_samara()
    year = now.year if now.month >= 8 else now.year - 1
    rows, totals = [], {}
    for name in TEACHER_NAMES.get(key, []):
        try:
            r = _session().get(f"{BASE_URL}/rasp/?m=teacher&sel={quote(name)}&v=subjects&p={period}", timeout=20)
            r.encoding = "utf-8"
            if r.status_code != 200:
                return None
        except Exception as e:
            logging.error(f"Teacher stats fetch error: {e}")
            return None
        stats, total = _parse_plan_table_html(r.text, key, period, year, teacher=True)
        rows += stats.values()
        for field, value in total.items():
            totals[field] = totals.get(field, 0) + (value or 0)
    return rows, totals

async def get_teacher_stats(key, period):
    cache_key = ("t:" + key, period)
    cached = REM_CACHE.get(cache_key)
    if cached and time.time() - cached[0] < REM_CACHE_TTL:
        return cached[1], cached[2]
    loaded = await asyncio.to_thread(_fetch_teacher_stats, key, period)
    if loaded is None:
        return None
    REM_CACHE[cache_key] = (time.time(), *loaded)
    return loaded

@dp.callback_query(F.data.startswith("tsubj:"))
async def handle_teacher_subjects(call: CallbackQuery):
    entity_encoded = call.data.split(":", 1)[1]
    teacher = entity_encoded.split(":", 1)[1]
    user_id = call.from_user.id
    await call.answer(ui(user_id, "Загружаю..."))
    period = _period_for_date(now_samara())
    loaded = await get_teacher_stats(teacher, period)
    distort = get_user_rofl_subjects(user_id)
    header = (f"<b>{ui(user_id, 'Предметы преподавателя')}</b>\n"
              f"<i>{_esc(teacher)} · {ui(user_id, PERIOD_NAMES.get(period, period))}</i>")
    text, rich = header, None
    if loaded is None:
        text += "\n\n" + ui(user_id, "Сайт не отвечает, попробуй позже.")
    elif not loaded[0]:
        text += "\n\n" + ui(user_id, "Пока пусто")
    else:
        rows, totals = loaded
        plan = f" {ui(user_id, 'из')} {totals['plan_hours']}" if totals.get('plan_hours') else ""
        summary = (f"{ui(user_id, 'Итого')}: {totals.get('passed_pairs', 0)} {ui(user_id, 'пар')} · "
                   f"{totals.get('passed_hours', 0)}{plan} ч · {ui(user_id, 'впереди')}: {totals.get('ahead_pairs', 0)}")
        text += f"\n<code>{summary}</code>"
        subjects = {}
        for item in rows:
            subjects.setdefault(item['subject'], []).append(item)
        table = []
        hidden = 0
        for subject, items in sorted(subjects.items(), key=lambda x: x[0].lower()):
            shown = rofl_replace_subject(subject) if distort else subject
            lines = []
            for item in sorted(items, key=lambda x: (x['group'], x['subgroup'])):
                group = item['group'] + (f" ({item['subgroup']})" if item['subgroup'] else "")
                done = f"{item.get('passed_hours') or 0}" + (f"/{item['plan_hours']}" if item.get('plan_hours') else "") + " ч"
                ahead = item.get('ahead_pairs')
                tail = f" · {ui(user_id, 'впереди')} {ahead}" if ahead else ""
                lines.append(f"{_esc(group)}: <code>{done}</code>{tail}")
                table.append([f"<b>{_esc(shown)}</b>", _esc(group), done, ahead or "—"])
            block = f"\n\n▸ <b>{_esc(shown)}</b>\n<blockquote expandable>" + "\n".join(lines) + "</blockquote>"
            if len(text) + len(block) > 3900:
                hidden += 1
            else:
                text += block
        if hidden:
            text += f"\n\n… {ui(user_id, 'ещё предметов')}: {hidden}"
        if rich_on(user_id, "rich_rem"):
            rich = (f"<h3>{ui(user_id, 'Предметы преподавателя')}</h3><p><i>{_esc(teacher)}</i></p><p><b>{summary}</b></p>"
                    + r_table([ui(user_id, "Предмет"), ui(user_id, "Группа"), ui(user_id, "Было"), ui(user_id, "Впереди")],
                              table[:150], centered=(2, 3)))
    buttons = [[types.InlineKeyboardButton(text=ui(user_id, "Открыть расписание"), callback_data=f"teach:{teacher}")]]
    await show(call, Screen(text, rich), _back_kb(user_id, f"more:{entity_encoded}", buttons))

@dp.callback_query(F.data.startswith("ical:"))
async def handle_ical(call: CallbackQuery):
    entity_encoded = call.data.split(":", 1)[1]
    user_id = call.from_user.id
    group = get_user_main_group(user_id)
    lines = [f"<b>{ui(user_id, 'Календарь на телефон')} · {group}</b>", "",
             ui(user_id, "Скопируй ссылку и добавь в приложении календаря как подписку по URL."),
             f"<code>{BASE_URL}/rasp/cal/group/{quote(group)}.ics</code>", "",
             ui(user_id, "Google Календарь: на сайте") + " calendar.google.com " + ui(user_id, "«Другие календари» → «Добавить по URL»."),
             ui(user_id, "iPhone: Настройки → Календарь → Учётные записи → Подписной календарь.")]
    await show(call, "\n".join(lines), _back_kb(user_id, f"more:{entity_encoded}"))

def _parse_inline_date(parts):
    now = now_samara()
    acad_start_year = now.year if now.month >= 8 else now.year - 1
    remaining = []
    target_date = None
    i = 0
    while i < len(parts):
        tok = parts[i].strip().strip(',;')
        if not tok:
            i += 1
            continue
        low = tok.lower()
        if low in ('с', 'сегодня', 'today'):
            target_date = now.date()
            i += 1
            continue
        if low in ('з', 'завтра', 'tomorrow'):
            target_date = (now + timedelta(days=1)).date()
            i += 1
            continue
        if low in ('пз', 'послезавтра'):
            target_date = (now + timedelta(days=2)).date()
            i += 1
            continue
        if low in ('в', 'вчера', 'yesterday'):
            target_date = (now - timedelta(days=1)).date()
            i += 1
            continue
        if low in ('пв', 'позавчера'):
            target_date = (now - timedelta(days=2)).date()
            i += 1
            continue
        m = re.fullmatch(r'(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?', tok)
        if m:
            day = int(m.group(1))
            month = int(m.group(2))
            if m.group(3):
                y = int(m.group(3))
                year = 2000 + y if y < 100 else y
            else:
                year = acad_start_year if month >= 9 else acad_start_year + 1
            try:
                target_date = date(year, month, day)
            except ValueError:
                pass
            i += 1
            continue
        if i + 1 < len(parts):
            next_tok = parts[i + 1].strip().strip(',;').lower()
            if re.fullmatch(r'\d{1,2}', tok) and next_tok in MONTH_GENITIVE_RU:
                day = int(tok)
                month = MONTH_GENITIVE_RU[next_tok]
                year = acad_start_year if month >= 9 else acad_start_year + 1
                try:
                    target_date = date(year, month, day)
                except ValueError:
                    pass
                i += 2
                continue
        remaining.append(tok)
        i += 1
    return target_date, remaining

def _parse_inline_entity(parts, user_id):
    groups_norm = {_normalize_group(g): g for g in GROUPS}
    teachers_norm = {_normalize_subject(t): t for t in TEACHERS}
    for tok in parts:
        tok = tok.strip().strip(',;')
        if not tok:
            continue
        group = groups_norm.get(_normalize_group(tok))
        if group:
            return group, False
        name = _normalize_subject(tok)
        if name in teachers_norm:
            return teachers_norm[name], True
        # по паре букв не угадываем: «и» иначе находит случайного преподавателя
        if len(name) >= 3:
            match = next((t for n, t in teachers_norm.items() if n.startswith(name)), None)
            if match:
                return match, True
    return get_user_main_group(user_id), False

def parse_inline_query(query, user_id):
    q = query.strip()
    parts = re.split(r'[\s,;]+', q)
    parts = [p.strip().strip(',;') for p in parts if p.strip()]
    target_date, rem = _parse_inline_date(parts)
    if target_date is None:
        target_date = now_samara().date()
    entity, is_teacher = _parse_inline_entity(rem, user_id)
    return target_date, entity, is_teacher

@dp.inline_query()
async def inline_query_handler(inline_query: types.InlineQuery):
    user_id = inline_query.from_user.id
    register_user(user_id, save=False)
    query_raw = inline_query.query.strip()
    target_date, entity, is_teacher = parse_inline_query(query_raw, user_id)
    target_dt = datetime.combine(target_date, datetime.min.time(), tzinfo=SAMARA_TZ)
    rofl = get_user_rofl_mode(user_id)
    try:
        text = await build_schedule_text(target_dt, entity, is_teacher, user_id, countdown=False)
    except Exception as e:
        text = f"Не удалось получить расписание: {e}"
    months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
    days = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    date_str = f"{target_date.day} {months[target_date.month-1]} ({days[target_date.weekday()]})"
    type_str = "Преподаватель" if is_teacher else "Группа"
    title = f"{ui(user_id, f'Расписание на {date_str}')} — {entity}"
    desc = f"{ui(user_id, type_str)}: {entity}. {ui(user_id, 'Нажми, чтобы отправить расписание в чат.')}"
    kb = types.InlineKeyboardMarkup(inline_keyboard=[[types.InlineKeyboardButton(text="Открыть бота", url=f"https://t.me/{BOT_USERNAME}")]])
    results = []
    results.append(types.InlineQueryResultArticle(id=f"sch_{target_date.strftime('%Y%m%d')}_{entity}_{int(is_teacher)}", title=title, description=desc, input_message_content=types.InputTextMessageContent(message_text=text, parse_mode="HTML"), reply_markup=kb))
    help_text = (
        "<b>Инлайн-режим расписания</b>\n\n"
        "Примеры запросов:\n"
        "• <code>с</code> — сегодня\n"
        "• <code>з</code> — завтра\n"
        "• <code>пз</code> — послезавтра\n"
        "• <code>в</code> — вчера\n"
        "• <code>пв</code> — позавчера\n"
        "• <code>9.09</code> — 9 сентября\n"
        "• <code>9 ноября</code> — 9 ноября\n"
        "• <code>и-26-1</code> — группа И-26-1\n"
        "• <code>созонова</code> — преподаватель Созонова\n"
        "• <code>с, и-26-1</code> — сегодня для И-26-1\n"
        "• <code>з, созонова</code> — завтра для Созоновой\n"
        "• <code>9.09, и-26-1</code> — 9 сентября для И-26-1\n\n"
        "Можно писать через запятую или через пробел.\n"
        "Если группа/препод не указаны — берётся твоя основная группа из настроек.\n\n"
        "<i>Разроботчек: @diowerz</i>"
    )
    results.append(types.InlineQueryResultArticle(id="help_inline_schedule", title="Подсказка по инлайн-режиму", description="с, з, пз, в, пв, 9.09, и-26-1, созонова...", input_message_content=types.InputTextMessageContent(message_text=help_text, parse_mode="HTML")))
    await inline_query.answer(results, cache_time=0, is_personal=True)

@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    user_id = message.from_user.id
    register_user(user_id, save=False)
    SUBSCRIBERS.add(user_id)
    main_group = get_user_main_group(user_id)
    actual_date = await get_actual_start_date(main_group, False)
    text, markup = await render_schedule(actual_date, main_group, False, user_id=user_id, is_home=True)
    msg = await send_screen(message.chat.id, text, markup)
    ACTIVE_MESSAGES[user_id] = {'msg_id': msg.message_id, 'entity': main_group, 'is_teacher': False, 'date_str': actual_date.strftime("%Y-%m-%d"), 'is_home': True}
    save_state()

@dp.message(Command("view"))
async def cmd_view(message: types.Message):
    """Переключает красивый вид без кнопок: если клиент не показывает rich-сообщения, до настроек не добраться."""
    user_id = message.from_user.id
    register_user(user_id, save=True)
    enable = not get_user_flag(user_id, "rich_view", False)
    if enable and not rich_available():
        await message.answer("Красивый вид пока недоступен: на сервере старая версия aiogram.")
        return
    set_user_flag(user_id, "rich_view", enable)
    if enable:
        await message.answer("Красивый вид включён. Если расписание не показывается, отправь /view ещё раз.")
    else:
        await message.answer("Красивый вид выключен.")
    # сразу присылаем свежее расписание, старое сообщение могло не отображаться
    main_group = get_user_main_group(user_id)
    actual_date = await get_actual_start_date(main_group, False)
    text, markup = await render_schedule(actual_date, main_group, False, user_id=user_id, is_home=True)
    msg = await send_screen(message.chat.id, text, markup)
    ACTIVE_MESSAGES[user_id] = {'msg_id': msg.message_id, 'entity': main_group, 'is_teacher': False, 'date_str': actual_date.strftime("%Y-%m-%d"), 'is_home': True}
    save_state()

@dp.message(Command("stats"))
async def cmd_stats(message: types.Message):
    if message.from_user.id != OWNER_ID:
        return
    register_user(message.from_user.id, save=True)
    total_users = len(ALL_USERS)
    notif_subs = len(SUBSCRIBERS)
    active_msgs = len(ACTIVE_MESSAGES)
    enabled_notifs = sum(1 for uid in ALL_USERS if get_user_notif_enabled(uid))
    await message.reply(
        f"<b>Статистика бота</b>\n\n"
        f"Всего пользователей (за всё время): <code>{total_users}</code>\n"
        f"В рассылке (SUBSCRIBERS): <code>{notif_subs}</code>\n"
        f"С включёнными уведомлениями: <code>{enabled_notifs}</code>\n"
        f"Активных отслеживаемых сообщений: <code>{active_msgs}</code>\n\n"
        f"<i>Разроботчек: @diowerz</i>",
        parse_mode="HTML"
    )

async def _broadcast(message: types.Message, user_ids):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.reply(f"Напиши так: {parts[0]} Текст сообщения")
        return
    broadcast_text = parts[1].strip()
    sent = 0
    failed = 0
    for user_id in user_ids:
        try:
            await _send_retry(user_id, broadcast_text)
            sent += 1
            await asyncio.sleep(0.05)
        except TelegramForbiddenError as e:
            handle_forbidden(user_id, e)
            failed += 1
        except Exception:
            failed += 1
    await message.reply(f"Готово. Отправлено: {sent}, ошибок: {failed}")

@dp.message(Command("broadcast"))
async def cmd_broadcast(message: types.Message):
    if message.from_user.id != OWNER_ID:
        return
    register_user(message.from_user.id, save=True)
    await _broadcast(message, [uid for uid in SUBSCRIBERS if get_user_notif_enabled(uid)])

@dp.message(Command("broadcastall"))
async def cmd_broadcastall(message: types.Message):
    if message.from_user.id != OWNER_ID:
        return
    register_user(message.from_user.id, save=True)
    await _broadcast(message, list(ALL_USERS | SUBSCRIBERS))

@dp.message(Command("checknew"))
async def cmd_checknew(message: types.Message):
    if message.from_user.id != OWNER_ID:
        return
    register_user(message.from_user.id, save=True)
    await message.reply("Проверяю новое расписание...")
    changes = await run_signal_update()
    if FAIL_STREAK:
        await message.reply("Сайт отвечает с ошибками, проверка могла быть неполной.")
    if changes:
        await message.reply("Готово.\n" + "\n".join(f"{g}: дней с изменениями {len(v)}" for g, v in sorted(changes.items())))
    else:
        await message.reply("Новых или изменённых пар не найдено.")


@dp.callback_query(F.data == "ignore")
async def ignore_cb(call: CallbackQuery):
    await call.answer()

@dp.callback_query(F.data == "home")
async def handle_home(call: CallbackQuery):
    user_id = call.from_user.id
    register_user(user_id, save=True)
    main_group = get_user_main_group(user_id)
    actual_date = await get_actual_start_date(main_group, False)
    text, markup = await render_schedule(actual_date, main_group, False, user_id=user_id, is_home=True)
    await edit_screen(call.message, text, markup)
    ACTIVE_MESSAGES[user_id] = {'msg_id': call.message.message_id, 'entity': main_group, 'is_teacher': False, 'date_str': actual_date.strftime("%Y-%m-%d"), 'is_home': True}
    save_state()
    await call.answer()

@dp.callback_query(F.data.startswith("more:"))
async def handle_more_menu(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    entity_encoded = call.data.split(":", 1)[1]
    text, markup = await render_more_menu(call.from_user.id, entity_encoded)
    await edit_screen(call.message, text, markup)
    await call.answer()

@dp.callback_query(F.data.startswith("inline_help:"))
async def handle_inline_help(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    entity_encoded = call.data.split(":", 1)[1]
    text, markup = await render_inline_help(call.from_user.id, entity_encoded)
    await edit_screen(call.message, text, markup)
    await call.answer()

@dp.callback_query(F.data.startswith("grp:"))
async def handle_group_select(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    group = call.data.split(":")[1]
    today = now_samara()
    user_id = call.from_user.id
    main_group = get_user_main_group(user_id)
    is_home = (group == main_group)
    text, markup = await render_schedule(today, group, False, user_id=user_id, is_home=is_home)
    await edit_screen(call.message, text, markup)
    ACTIVE_MESSAGES[user_id] = {'msg_id': call.message.message_id, 'entity': group, 'is_teacher': False, 'date_str': today.strftime("%Y-%m-%d"), 'is_home': is_home}
    save_state()
    await call.answer()

@dp.callback_query(F.data.startswith("teach:"))
async def handle_teach_select(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    teach = call.data.split(":")[1]
    today = now_samara()
    user_id = call.from_user.id
    text, markup = await render_schedule(today, teach, True, user_id=user_id, is_home=False)
    await edit_screen(call.message, text, markup)
    ACTIVE_MESSAGES[user_id] = {'msg_id': call.message.message_id, 'entity': teach, 'is_teacher': True, 'date_str': today.strftime("%Y-%m-%d"), 'is_home': False}
    save_state()
    await call.answer()

@dp.callback_query(F.data.startswith("date:"))
async def handle_date_select(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    _, date_str, entity_encoded = call.data.split(":", 2)
    target_date = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SAMARA_TZ)
    is_teacher = entity_encoded.startswith("t:")
    entity = entity_encoded.split(":", 1)[1]
    user_id = call.from_user.id
    main_group = get_user_main_group(user_id)
    is_home = (not is_teacher and entity == main_group and date_str == now_samara().strftime("%Y-%m-%d"))
    text, markup = await render_schedule(target_date, entity, is_teacher, user_id=user_id, is_home=is_home)
    await edit_screen(call.message, text, markup)
    ACTIVE_MESSAGES[user_id] = {'msg_id': call.message.message_id, 'entity': entity, 'is_teacher': is_teacher, 'date_str': date_str, 'is_home': is_home}
    save_state()
    await call.answer()

@dp.callback_query(F.data.startswith("actual:"))
async def handle_actual_date(call: CallbackQuery):
    user_id = call.from_user.id
    register_user(user_id, save=True)
    await call.answer()
    main_group = get_user_main_group(user_id)
    entity, is_teacher = main_group, False
    if get_user_flag(user_id, "actual_selected", False):
        encoded = call.data.split(":", 1)[1]
        is_teacher = encoded.startswith("t:")
        entity = encoded.split(":", 1)[1]
    is_home = not is_teacher and entity == main_group
    actual_date = await get_actual_start_date(entity, is_teacher)
    text, markup = await render_schedule(actual_date, entity, is_teacher, user_id=user_id, is_home=is_home)
    await show(call, text, markup)
    ACTIVE_MESSAGES[user_id] = {'msg_id': call.message.message_id, 'entity': entity, 'is_teacher': is_teacher, 'date_str': actual_date.strftime("%Y-%m-%d"), 'is_home': is_home}
    save_state()

@dp.callback_query(F.data.startswith("cal:"))
async def handle_calendar(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    _, year, month, entity_encoded = call.data.split(":", 3)
    text, markup = await render_calendar(int(year), int(month), entity_encoded, call.from_user.id)
    await edit_screen(call.message, text, markup)
    await call.answer()

@dp.callback_query(F.data.startswith("list_grp"))
async def handle_list_grp(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    parts = call.data.split(":", 1)
    entity_encoded = parts[1] if len(parts) > 1 and ":" in parts[1] else f"g:{get_user_main_group(call.from_user.id)}"
    await show(call, *render_picker(call.from_user.id, "grp", 0, entity_encoded))
    await call.answer()

@dp.callback_query(F.data.startswith("list_teach"))
async def handle_list_teach(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    parts = call.data.split(":", 1)
    entity_encoded = parts[1] if len(parts) > 1 and ":" in parts[1] else f"g:{get_user_main_group(call.from_user.id)}"
    await show(call, *render_picker(call.from_user.id, "teach", 0, entity_encoded))
    await call.answer()

def _viewed(user_id, entity_encoded, message_id):
    """(кто, препод ли, дата) того, что сейчас на экране."""
    is_teacher = entity_encoded.startswith("t:")
    entity = entity_encoded.split(":", 1)[1]
    date_str = now_samara().strftime("%Y-%m-%d")
    active = ACTIVE_MESSAGES.get(user_id)
    if active and active.get('msg_id') == message_id and active.get('entity') == entity:
        date_str = active['date_str']
    return entity, is_teacher, date_str

async def _open_day(call, entity, is_teacher, date_str):
    user_id = call.from_user.id
    is_home = (not is_teacher and entity == get_user_main_group(user_id)
               and date_str == now_samara().strftime("%Y-%m-%d"))
    target = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SAMARA_TZ)
    text, markup = await render_schedule(target, entity, is_teacher, user_id=user_id, is_home=is_home)
    await edit_screen(call.message, text, markup)
    ACTIVE_MESSAGES[user_id] = {'msg_id': call.message.message_id, 'entity': entity, 'is_teacher': is_teacher,
                                'date_str': date_str, 'is_home': is_home}
    save_state()

async def _refresh_everything(call, entity_encoded):
    global LAST_GLOBAL_UPDATE
    user_id = call.from_user.id
    entity, is_teacher, date_str = _viewed(user_id, entity_encoded, call.message.message_id)
    await update_cache(notify=False, user_id=user_id)
    if is_teacher or entity != get_user_main_group(user_id):
        await update_targeted_cache([(entity, is_teacher, date_str)], max_age=0)
    LAST_GLOBAL_UPDATE = time.time()
    await _open_day(call, entity, is_teacher, date_str)

@dp.callback_query(F.data.startswith("refresh:"))
async def handle_refresh(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    uid = call.from_user.id
    if UPDATE_LOCK.locked():
        await call.answer(ui(uid, "Обновление уже идет..."), show_alert=True)
        return
    entity_encoded = call.data.split(":", 1)[1]
    if time.time() - LAST_GLOBAL_UPDATE < 300:
        wait_mins = int((300 - (time.time() - LAST_GLOBAL_UPDATE)) / 60) + 1
        text = f"<b>{ui(uid, 'Подтверждение')}</b>\n\n{ui(uid, 'Кэш обновлялся недавно (осталось ждать')} {wait_mins} мин.).\n{ui(uid, 'Точно обновить данные с сайта?')}"
        kb = InlineKeyboardBuilder()
        kb.row(types.InlineKeyboardButton(text=ui(uid, "Да, обновить"), callback_data=f"confirm:{entity_encoded}"), types.InlineKeyboardButton(text=ui(uid, "Отмена"), callback_data=f"cancel:{entity_encoded}"))
        await edit_screen(call.message, text, kb.as_markup())
        await call.answer()
        return
    await call.answer(ui(uid, "Запускаю глобальное обновление..."))
    await _refresh_everything(call, entity_encoded)

@dp.callback_query(F.data.startswith("confirm:"))
async def handle_confirm_refresh(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    await call.answer(ui(call.from_user.id, "Обновляю данные..."))
    await _refresh_everything(call, call.data.split(":", 1)[1])

@dp.callback_query(F.data.startswith("refresh_day:"))
async def handle_refresh_day(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    if UPDATE_LOCK.locked():
        await call.answer(ui(call.from_user.id, "Обновление уже идет..."), show_alert=True)
        return
    parts = call.data.split(":", 2)
    date_str = parts[1]
    entity_encoded = parts[2]
    is_teacher = entity_encoded.startswith("t:")
    entity = entity_encoded.split(":", 1)[1]
    await call.answer(ui(call.from_user.id, "Обновляю выбранный день..."))
    await update_targeted_cache([(entity, is_teacher, date_str)], user_id=call.from_user.id, max_age=0)
    target_date = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SAMARA_TZ)
    user_id = call.from_user.id
    main_group = get_user_main_group(user_id)
    is_home = (not is_teacher and entity == main_group and date_str == now_samara().strftime("%Y-%m-%d"))
    text, markup = await render_schedule(target_date, entity, is_teacher, user_id=user_id, is_home=is_home)
    await edit_screen(call.message, text, markup)
    ACTIVE_MESSAGES[user_id] = {'msg_id': call.message.message_id, 'entity': entity, 'is_teacher': is_teacher, 'date_str': date_str, 'is_home': is_home}
    save_state()


@dp.callback_query(F.data.startswith("cancel:"))
async def handle_cancel_refresh(call: CallbackQuery):
    user_id = call.from_user.id
    register_user(user_id, save=True)
    entity_encoded = call.data.split(":", 1)[1]
    is_teacher = entity_encoded.startswith("t:")
    entity = entity_encoded.split(":", 1)[1]
    # в кнопке нет даты: берём ту, что была открыта в этом сообщении
    date_str = now_samara().strftime("%Y-%m-%d")
    active = ACTIVE_MESSAGES.get(user_id)
    if active and active.get('msg_id') == call.message.message_id and active.get('entity') == entity:
        date_str = active['date_str']
    target_date = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SAMARA_TZ)
    main_group = get_user_main_group(user_id)
    is_home = (not is_teacher and entity == main_group and date_str == now_samara().strftime("%Y-%m-%d"))
    text, markup = await render_schedule(target_date, entity, is_teacher, user_id=user_id, is_home=is_home)
    await edit_screen(call.message, text, markup)
    await call.answer(ui(call.from_user.id, "Отменено"))

@dp.callback_query(F.data.startswith("settings:"))
async def handle_settings(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    entity_encoded = call.data.split(":", 1)[1]
    text, markup = await render_settings_root(call.from_user.id, entity_encoded)
    await edit_screen(call.message, text, markup)
    await call.answer()

@dp.callback_query(F.data.startswith("settings_main:"))
async def handle_settings_main(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    parts = call.data.split(":", 1)
    entity_encoded = parts[1] if len(parts) > 1 and ":" in parts[1] else f"g:{get_user_main_group(call.from_user.id)}"
    await show(call, *render_picker(call.from_user.id, "main", 0, entity_encoded))
    await call.answer()

@dp.callback_query(F.data.startswith("settings_extra:"))
async def handle_settings_extra(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    parts = call.data.split(":", 1)
    entity_encoded = parts[1] if len(parts) > 1 and ":" in parts[1] else f"g:{get_user_main_group(call.from_user.id)}"
    await show(call, *render_picker(call.from_user.id, "extra", 0, entity_encoded))
    await call.answer()

@dp.callback_query(F.data.startswith("settings_rofl:"))
async def handle_settings_rofl(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    entity_encoded = call.data.split(":", 1)[1]
    text, markup = await render_settings_rofl(call.from_user.id, entity_encoded)
    await edit_screen(call.message, text, markup)
    await call.answer()

@dp.callback_query(F.data.startswith("toggle_extra:"))
async def handle_toggle_extra(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    _, group, entity_encoded = call.data.split(":", 2)
    main_group = get_user_main_group(call.from_user.id)
    if group == main_group:
        await call.answer(ui(call.from_user.id, "Это основная группа"), show_alert=True)
        return
    extras = get_user_extra_groups(call.from_user.id)
    if group in extras:
        extras.remove(group)
    else:
        extras.append(group)
    set_user_extra_groups(call.from_user.id, extras)
    await show(call, *render_picker(call.from_user.id, "extra", group_page(group), entity_encoded))
    await call.answer()

@dp.callback_query(F.data.startswith("clear_extra:"))
async def handle_clear_extra(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    entity_encoded = call.data.split(":", 1)[1]
    set_user_extra_groups(call.from_user.id, [])
    await show(call, *render_picker(call.from_user.id, "extra", 0, entity_encoded))
    await call.answer(ui(call.from_user.id, "Доп. группы очищены"))

@dp.callback_query(F.data.startswith("set_group:"))
async def handle_set_group(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    _, group, entity_encoded = call.data.split(":", 2)
    set_user_main_group(call.from_user.id, group)
    extras = get_user_extra_groups(call.from_user.id)
    if group in extras:
        extras.remove(group)
        set_user_extra_groups(call.from_user.id, extras)
    await call.answer(f"Основная группа: {group}", show_alert=True)
    await show(call, *render_picker(call.from_user.id, "main", group_page(group), entity_encoded))

@dp.callback_query(F.data.startswith("toggle_notif:"))
async def handle_toggle_notif_settings(call: CallbackQuery):
    user_id = call.from_user.id
    register_user(user_id, save=True)
    entity_encoded = call.data.split(":", 1)[1]
    current = get_user_notif_enabled(user_id)
    set_user_notif_enabled(user_id, not current)
    if not current:
        SUBSCRIBERS.add(user_id)
        save_state()
    new_state = "включены" if not current else "выключены"
    await call.answer(f"Уведомления {new_state}", show_alert=True)
    text, markup = await render_settings_root(user_id, entity_encoded)
    await edit_screen(call.message, text, markup)

@dp.callback_query(F.data.startswith("toggle_hide_quick:"))
async def handle_toggle_hide_quick(call: CallbackQuery):
    user_id = call.from_user.id
    register_user(user_id, save=True)
    entity_encoded = call.data.split(":", 1)[1]
    current = get_user_hide_quick_groups(user_id)
    set_user_hide_quick_groups(user_id, not current)
    await call.answer(ui(call.from_user.id, "Быстрые группы скрыты") if not current else "Быстрые группы показаны", show_alert=True)
    text, markup = await render_settings_root(user_id, entity_encoded)
    await edit_screen(call.message, text, markup)

@dp.callback_query(F.data.startswith("toggle_rofl:"))
async def handle_toggle_rofl(call: CallbackQuery):
    user_id = call.from_user.id
    register_user(user_id, save=True)
    entity_encoded = call.data.split(":", 1)[1]
    current = get_user_rofl_mode(user_id)
    set_user_rofl_mode(user_id, not current)
    await call.answer(ui(call.from_user.id, "Рофлрежим переключен"), show_alert=True)
    text, markup = await render_settings_rofl(user_id, entity_encoded)
    await edit_screen(call.message, text, markup)

@dp.callback_query(F.data.startswith("toggle_rofl_pairs:"))
async def handle_toggle_rofl_pairs(call: CallbackQuery):
    user_id = call.from_user.id
    register_user(user_id, save=True)
    entity_encoded = call.data.split(":", 1)[1]
    if not get_user_rofl_mode(user_id):
        await call.answer(ui(call.from_user.id, "Сначала включи рофлрежим"), show_alert=True)
        return
    current = get_user_rofl_pairs(user_id)
    set_user_rofl_pairs(user_id, not current)
    await call.answer(ui(call.from_user.id, "Рофлорежим для пар переключен"), show_alert=True)
    text, markup = await render_settings_rofl(user_id, entity_encoded)
    await edit_screen(call.message, text, markup)

@dp.callback_query(F.data.startswith("back_settings:"))
async def handle_back_settings(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    entity_encoded = call.data.split(":", 1)[1]
    is_teacher = entity_encoded.startswith("t:")
    entity = entity_encoded.split(":", 1)[1]
    today = now_samara()
    user_id = call.from_user.id
    main_group = get_user_main_group(user_id)
    is_home = (not is_teacher and entity == main_group)
    text, markup = await render_schedule(today, entity, is_teacher, user_id=user_id, is_home=is_home)
    await edit_screen(call.message, text, markup)
    ACTIVE_MESSAGES[user_id] = {'msg_id': call.message.message_id, 'entity': entity, 'is_teacher': is_teacher, 'date_str': today.strftime("%Y-%m-%d"), 'is_home': is_home}
    save_state()
    await call.answer()

@dp.callback_query(F.data.startswith("toggle:"))
async def handle_toggle_notif(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    entity_encoded = call.data.split(":", 2)[2]
    text, markup = await render_settings_root(call.from_user.id, entity_encoded)
    await edit_screen(call.message, text, markup)
    await call.answer(ui(call.from_user.id, "Уведомления теперь в настройках"))

PERIOD_NAMES = {"s1": "1 семестр", "s2": "2 семестр"}

@dp.callback_query(F.data.startswith("rem_menu:"))
async def handle_rem_menu(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    parts = call.data.split(":", 1)
    entity_encoded = parts[1] if len(parts) > 1 and ":" in parts[1] else f"g:{get_user_main_group(call.from_user.id)}"
    await show(call, *render_picker(call.from_user.id, "rem", 0, entity_encoded))
    await call.answer()

def consult_info(item) -> str:
    """«было 2 ч · впереди 2 ч · 29.12» или пустая строка."""
    parts = []
    if item.get('consult_done'):
        parts.append(f"прошло {item['consult_done']} ч")
    if item.get('consult_ahead'):
        parts.append(f"впереди {item['consult_ahead']} ч")
    if item.get('consult_dates'):
        parts.append(", ".join(d.strftime('%d.%m') for d in item['consult_dates']))
    return " · ".join(parts)

def _rem_rich(user_id, group, period_title, data, totals):
    rofl_subjects = get_user_rofl_subjects(user_id)
    def value(x):
        return "—" if x is None else x
    parts = [f"<h3>{ui(user_id, 'Оставшиеся пары')}</h3>", f"<p><i>{_esc(group)} · {period_title}</i></p>"]
    if totals and totals.get('passed_pairs') is not None and totals.get('passed_hours') is not None:
        plan = f" / {totals['plan_hours']}" if totals.get('plan_hours') else ""
        parts.append(f"<p>{ui(user_id, 'Итого')}: <b>{totals['passed_pairs']} {ui(user_id, 'пар')} · {totals['passed_hours']}{plan} ч</b></p>")
    rows, blocks = [], []
    for item in data[:80]:
        subject = rofl_replace_subject(item['subject']) if rofl_subjects else item['subject']
        if item.get('subgroup'):
            subject += f" ({item['subgroup']})"
        status = item.get('plan_status')
        if status == 'done':
            left = ui(user_id, "план выполнен")
        elif status == 'future':
            left = ui(user_id, "план набран с будущими парами")
        else:
            left = f"{value(item.get('left_pairs'))}"
        rows.append([f"<b>{_esc(subject)}</b>", value(item.get('passed_pairs')), left, value(item.get('ahead_pairs'))])
        body = []
        if item.get('passed_hours') is not None and item.get('plan_hours'):
            body.append(f"<p><code>{item['passed_hours']}/{item['plan_hours']} ч</code> {_progress_bar(item['passed_hours'], item['plan_hours'])}</p>")
        if item.get('left_hours') is not None:
            body.append(f"<p>{ui(user_id, 'осталось')}: <b>{item['left_hours']} ч</b></p>")
        body.append(f"<p>{ui(user_id, 'последняя')}: <code>{item.get('last_passed') or '—'}</code></p>")
        if consult_info(item):
            body.append(f"<p>{ui(user_id, 'консультации и экзамены')}: <b>{ui(user_id, consult_info(item))}</b></p>")
        months = {}
        pairs = item.get('dates_pairs') or {}
        for d in sorted(set(item.get('dates') or [])):
            months.setdefault((d.year, d.month), []).append(f"{d.day}·{pairs[d]}" if pairs.get(d) else str(d.day))
        if months:
            body.append(r_table([ui(user_id, "Месяц"), ui(user_id, "Числа")],
                                [[ui(user_id, MONTH_NAMES_NOM[m - 1]), ", ".join(days)] for (_, m), days in months.items()]))
        blocks.append(r_details(_esc(subject), "".join(body)))
    if rows:
        parts.append(r_table([ui(user_id, "Предмет"), ui(user_id, "Было"), ui(user_id, "Осталось"), ui(user_id, "Впереди")], rows, centered=(1, 2, 3)))
        upcoming = [f"{_esc(rofl_replace_subject(i['subject']) if rofl_subjects else i['subject'])} — {', '.join(d.strftime('%d.%m') for d in i['consult_dates'])}"
                    for i in data if i.get('consult_dates')]
        if upcoming:
            parts.append(f"<p>{ui(user_id, 'Консультации и экзамены впереди')}:<br>{'<br>'.join(upcoming)}</p>")
        parts.append(f"<h5>{ui(user_id, 'Подробно')}</h5>")
        parts += blocks
    else:
        parts.append(f"<p>{ui(user_id, 'Пока пусто')}</p>")
    return "".join(parts)

@dp.callback_query(F.data.startswith("rem_show:"))
async def handle_rem_show(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    _, group, period = call.data.split(":", 2)
    rofl = get_user_rofl_mode(call.from_user.id)
    rofl_pairs = get_user_rofl_subjects(call.from_user.id)
    await call.answer(ui(call.from_user.id, "Загружаю..."))
    data, totals = await get_rem_data(group, period)
    period_name = PERIOD_NAMES.get(period, period)
    period_title = rofl_replace(period_name) if rofl else period_name
    title = "АСТАВШИИСЯ ПЯРЫ" if rofl else "ОСТАВШИЕСЯ ПАРЫ"
    lines = [f"<b>{title}</b>", f"<i>{group} · {period_title}</i>", ""]
    if totals and (totals.get('passed_pairs') or totals.get('plan_hours') or totals.get('ahead_pairs')):
        tp = totals.get('passed_pairs')
        th = totals.get('passed_hours')
        ph = totals.get('plan_hours')
        ah = totals.get('ahead_pairs')
        if ah is None:
            ah = sum(x.get('ahead_pairs') or 0 for x in data)
        if tp is not None and th is not None:
            itogo = rofl_replace("Итого") if rofl else "Итого"
            if ph:
                tot_line = f"<code>{itogo}: {tp} пар · {th} ч из {ph} ч</code>"
            else:
                tot_line = f"<code>{itogo}: {tp} пар · {th} ч</code>"
            if ah is not None:
                aw_lbl = rofl_replace("впереди") if rofl else "впереди"
                tot_line += f" · {aw_lbl}: <b>{ah}</b>"
            lines.append(tot_line)
            lines.append("")
    kb = InlineKeyboardBuilder()
    if not data:
        lines.append("Пока пусто")
    else:
        chunk = []
        chunk_subjects = []
        for idx, item in enumerate(data):
            subj = item['subject']
            subgrp = item.get('subgroup') or ''
            if rofl_pairs:
                subj = rofl_replace_subject(subj)
            subj_display = f"{subj} ({subgrp})" if subgrp else subj
            passed_p = item.get('passed_pairs')
            plan_p = item.get('plan_pairs')
            passed_h = item.get('passed_hours')
            plan_h = item.get('plan_hours')
            left_p = item.get('left_pairs')
            left_h = item.get('left_hours')
            ahead = item.get('ahead_pairs')
            last_p = item.get('last_passed') or '—'
            plan_status = item.get('plan_status')
            item_lines = [f"▸ <b>{html.escape(subj_display, quote=False)}</b>"]
            if passed_h is not None and plan_h:
                bar = _progress_bar(passed_h, plan_h)
                combo_parts = []
                if passed_p is not None and plan_p:
                    combo_parts.append(f"{passed_p}/{plan_p} пар")
                combo_parts.append(f"{passed_h}/{plan_h} ч")
                item_lines.append(f"<code>{' · '.join(combo_parts)}</code> {bar}")
            elif passed_h is not None:
                combo_parts = []
                if passed_p is not None:
                    combo_parts.append(f"{passed_p} пар")
                combo_parts.append(f"{passed_h} ч")
                item_lines.append(f"<code>{' · '.join(combo_parts)}</code>")
            elif passed_p is not None:
                item_lines.append(f"<code>{passed_p} пар</code>")
            if plan_status == 'done':
                st = "план выполнен"
                item_lines.append(f"<i>{rofl_replace(st) if rofl else st}</i>")
            elif plan_status == 'future':
                st = "план набран с будущими парами"
                item_lines.append(f"<i>{rofl_replace(st) if rofl else st}</i>")
            elif left_h is not None and left_p is not None:
                lh_txt = rofl_replace("осталось") if rofl else "осталось"
                item_lines.append(f"{lh_txt}: <b>{left_h} ч · {left_p} пар</b>")
            elif left_p is not None:
                lh_txt = rofl_replace("осталось") if rofl else "осталось"
                item_lines.append(f"{lh_txt}: <b>{left_p} пар</b>")
            last_lbl = rofl_replace("последняя") if rofl else "последняя"
            ahead_lbl = rofl_replace("впереди") if rofl else "впереди"
            ahead_str = "—" if ahead is None else str(ahead)
            item_lines.append(f"{last_lbl}: <code>{last_p}</code>")
            item_lines.append(f"{ahead_lbl}: <code>{ahead_str}</code>")
            if consult_info(item):
                extra = f"консультации и экзамены: {consult_info(item)}"
                item_lines.append(rofl_replace(extra) if rofl else extra)
            chunk.append("\n".join(item_lines).rstrip())
            chunk_subjects.append(html.escape(subj_display, quote=False))
            if len(chunk) == 3:
                header_line = ", ".join(chunk_subjects)
                block = "<b>" + header_line + "</b>\n\n" + "\n\n".join(chunk)
                lines.append("<blockquote expandable>" + block + "</blockquote>")
                chunk = []
                chunk_subjects = []
        if chunk:
            header_line = ", ".join(chunk_subjects)
            block = "<b>" + header_line + "</b>\n\n" + "\n\n".join(chunk)
            lines.append("<blockquote expandable>" + block + "</blockquote>")
        btns = []
        for idx, item in enumerate(data):
            subj = item['subject']
            subgrp = item.get('subgroup') or ''
            if rofl_pairs:
                subj = rofl_replace_subject(subj)
            subj_display = f"{subj} ({subgrp})" if subgrp else subj
            btns.append(types.InlineKeyboardButton(text=subj_display, callback_data=f"rem_subj:{group}:{period}:{idx}"))
        for i in range(0, len(btns), 2):
            kb.row(*btns[i:i+2])
    period_btns = []
    for p_code, p_name in (("s1", "1 семестр"), ("s2", "2 семестр")):
        if p_code == period:
            label = f"[ {rofl_replace(p_name) if rofl else p_name} ]"
        else:
            label = rofl_replace(p_name) if rofl else p_name
        period_btns.append(types.InlineKeyboardButton(text=label, callback_data=f"rem_show:{group}:{p_code}"))
    kb.row(*period_btns)
    kb.row(types.InlineKeyboardButton(text=("Другая група" if rofl else "Другая группа"), callback_data=f"rem_menu:g:{group}"))
    kb.row(*nav_buttons(call.from_user.id, f"rem_menu:g:{group}"))
    plain = "\n".join(lines)
    if len(re.sub(r'<[^>]+>', '', plain)) > 4000:
        # слишком много предметов: оставляем по строке на предмет, подробности — по кнопкам
        short = lines[:3]
        for item in data:
            name = rofl_replace_subject(item['subject']) if rofl_pairs else item['subject']
            done = f"{item.get('passed_hours') or 0}" + (f"/{item['plan_hours']}" if item.get('plan_hours') else "")
            short.append(f"▸ {html.escape(name, quote=False)}: <code>{done} ч</code>")
        plain = "\n".join(short)[:4000]
    uid = call.from_user.id
    rich = _rem_rich(uid, group, period_title, data, totals) if rich_on(uid, "rich_rem") else None
    await edit_screen(call.message, Screen(plain, rich), kb.as_markup())

@dp.callback_query(F.data.startswith("rem_subj:"))
async def handle_rem_subj(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    _, group, period, idx_str = call.data.split(":", 3)
    idx = int(idx_str)
    rofl = get_user_rofl_mode(call.from_user.id)
    rofl_pairs = get_user_rofl_subjects(call.from_user.id)
    await call.answer(ui(call.from_user.id, "Загружаю даты..."))
    data, totals = await get_rem_data(group, period)
    if idx >= len(data):
        await call.answer(ui(call.from_user.id, "Данные устарели, откройте заново"), show_alert=True)
        return
    item = data[idx]
    subj = item['subject']
    subgrp = item.get('subgroup') or ''
    if rofl_pairs:
        subj = rofl_replace_subject(subj)
    subj_display = f"{subj} ({subgrp})" if subgrp else subj
    period_name = PERIOD_NAMES.get(period, period)
    p_title = rofl_replace(period_name) if rofl else period_name
    passed_p = item.get('passed_pairs')
    plan_p = item.get('plan_pairs')
    passed_h = item.get('passed_hours')
    plan_h = item.get('plan_hours')
    left_p = item.get('left_pairs')
    left_h = item.get('left_hours')
    ahead = item.get('ahead_pairs')
    last_p = item.get('last_passed') or '—'
    plan_status = item.get('plan_status')
    lines = [f"<b>{html.escape(subj_display, quote=False)}</b>", f"<i>{group} · {p_title}</i>", ""]
    if passed_h is not None and plan_h:
        bar = _progress_bar(passed_h, plan_h)
        combo_parts = []
        if passed_p is not None and plan_p:
            combo_parts.append(f"{passed_p}/{plan_p} пар")
        combo_parts.append(f"{passed_h}/{plan_h} ч")
        lines.append(f"<code>{' · '.join(combo_parts)}</code> {bar}")
    elif passed_h is not None:
        combo_parts = []
        if passed_p is not None:
            combo_parts.append(f"{passed_p} пар")
        combo_parts.append(f"{passed_h} ч")
        lines.append(f"<code>{' · '.join(combo_parts)}</code>")
    if plan_status == 'done':
        st = "план выполнен"
        lines.append(f"<i>{rofl_replace(st) if rofl else st}</i>")
    elif plan_status == 'future':
        st = "план набран с будущими парами"
        lines.append(f"<i>{rofl_replace(st) if rofl else st}</i>")
    elif left_h is not None and left_p is not None:
        lines.append(f"{rofl_replace('осталось') if rofl else 'осталось'}: <b>{left_h} ч · {left_p} пар</b>")
    elif left_p is not None:
        lines.append(f"{rofl_replace('осталось') if rofl else 'осталось'}: <b>{left_p} пар</b>")
    lines.append(f"{rofl_replace('последняя') if rofl else 'последняя'}: <code>{last_p}</code>")
    lines.append(f"{rofl_replace('впереди') if rofl else 'впереди'}: <code>{'—' if ahead is None else ahead}</code>")
    if consult_info(item):
        extra = f"консультации и экзамены: {consult_info(item)}"
        lines.append(rofl_replace(extra) if rofl else extra)
    lines.append("")
    dates = item.get('dates') or []
    dates_pairs = item.get('dates_pairs') or {}
    by_month = {}
    for d in dates:
        by_month.setdefault((d.year, d.month), []).append(d)
    for (y, m), dlist in sorted(by_month.items()):
        mname = MONTH_NAMES_NOM[m-1]
        if rofl:
            mname = rofl_replace(mname)
        day_parts = []
        for d in sorted(set(dlist)):
            pairs = dates_pairs.get(d, "")
            if pairs:
                day_parts.append(f"{d.day}·{pairs}")
            else:
                day_parts.append(str(d.day))
        lines.append(f"<b>{mname}:</b> <code>{', '.join(day_parts)}</code>")
    if any(dates_pairs.get(d, "") for d in dates):
        lines.append("")
        hint = "9·1,2 — несколько пар в день, указаны номера пар"
        lines.append(f"<i>{rofl_replace(hint) if rofl else hint}</i>")
    kb = InlineKeyboardBuilder()
    row = []
    for d in sorted(set(dates)):
        pairs = dates_pairs.get(d, "")
        lbl = d.strftime("%d.%m")
        if pairs:
            lbl += f"·{pairs}"
        row.append(types.InlineKeyboardButton(text=lbl, callback_data=f"rem_date:{group}:{period}:{idx}:{d.strftime('%Y-%m-%d')}"))
        if len(row) == 5:
            kb.row(*row)
            row = []
    if row:
        kb.row(*row)
    kb.row(*nav_buttons(call.from_user.id, f"rem_show:{group}:{period}", [types.InlineKeyboardButton(text=("К списку приподов" if rofl else "К списку предметов"), callback_data=f"rem_show:{group}:{period}")]))
    await edit_screen(call.message, "\n".join(lines), kb.as_markup())

@dp.callback_query(F.data.startswith("rem_date:"))
async def handle_rem_date(call: CallbackQuery):
    register_user(call.from_user.id, save=True)
    _, group, period, idx_str, date_str = call.data.split(":", 4)
    rofl = get_user_rofl_mode(call.from_user.id)
    target_date = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SAMARA_TZ)
    await call.answer(ui(call.from_user.id, "Открываю день..."))
    text = await build_schedule_text(target_date, group, False, call.from_user.id)
    kb = InlineKeyboardBuilder()
    kb.row(*nav_buttons(call.from_user.id, f"rem_subj:{group}:{period}:{idx_str}", [types.InlineKeyboardButton(text=("К списку приподов" if rofl else "К списку предметов"), callback_data=f"rem_show:{group}:{period}")]))
    await edit_screen(call.message, text, kb.as_markup())

@dp.errors()
async def on_error(event):
    """Ошибка в одной кнопке не должна оставлять «часики» и молчать."""
    error = event.exception
    if "query is too old" in str(error) or "message is not modified" in str(error):
        return True
    logging.error("Ошибка обработчика", exc_info=error)
    call = getattr(event.update, "callback_query", None)
    if call:
        try:
            await call.answer(ui(call.from_user.id, "Что-то пошло не так, попробуй ещё раз."), show_alert=True)
        except Exception:
            pass
    return True

async def warm_up():
    """Списки и кэш грузятся в фоне: бот отвечает сразу, даже если сайт тормозит."""
    try:
        await asyncio.to_thread(refresh_directory)
        seed_notified(list(SCHEDULE_CACHE))
        await update_cache(notify=False)
    except Exception as e:
        logging.error(f"Ошибка первой загрузки: {e}")
    await background_scheduler()

async def main():
    logging.info("Бот запущен. Загружаю кэш...")
    load_state()
    load_schedule_cache()
    load_user_settings()
    load_directory()
    load_notified()
    api_load()
    warm_task = asyncio.create_task(warm_up())
    app = web.Application()
    app.router.add_post('/webhook/update', handle_webhook)
    app.router.add_get('/api/schedule', handle_api)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', WEBHOOK_PORT)
    await site.start()
    logging.info(f"Веб-сервер запущен на порту {WEBHOOK_PORT}.")
    try:
        await dp.start_polling(bot)
    finally:
        warm_task.cancel()
        save_schedule_cache(force=True)
        await runner.cleanup()

if __name__ == "__main__":
    asyncio.run(main())
