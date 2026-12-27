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
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from icalendar import Calendar
import recurring_ical_events

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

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
BELL_TIMES = set()
LAST_GLOBAL_UPDATE = 0
UPDATE_LOCK = asyncio.Lock()
USER_SETTINGS = {}
REM_CACHE = {}
REM_CACHE_TTL = 300
ICS_TTL = 2 * 3600          # календарь группы качаем не чаще раза в 2 часа
PAGE_TTL = 30 * 60          # страница дня (все группы сразу)
CACHE_TTL = 30 * 60         # после этого сегодняшние и будущие дни перепроверяются
ICS_RAW_CACHE = {}
ICS_PARSED_CACHE = {}
PAGE_CACHE = {}
CACHE_TS = {}
NOTIFIED = {}               # то, о чём уже сообщали: {(группа, дата): [пары]}
PARSER_VERSION = 3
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
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        data = {'messages': {str(k): v for k, v in ACTIVE_MESSAGES.items()}, 'subscribers': list(SUBSCRIBERS), 'all_users': list(ALL_USERS)}
        with open(MESSAGES_FILE, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error(f"Ошибка сохранения состояния: {e}")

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
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(USER_SETTINGS_FILE, 'w', encoding='utf-8') as f:
            json.dump(USER_SETTINGS, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error(f"Ошибка сохранения настроек: {e}")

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
        new_teachers = set(teachers) - set(TEACHERS)
        GROUPS.extend(new_groups)
        if new_teachers:
            TEACHERS[:] = sorted(set(TEACHERS) | new_teachers)
        return bool(new_groups or new_teachers)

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
    groups = _extract_groups(raw)
    teachers = TEACHER_RE.findall(soup.get_text(" ", strip=True))
    if _add_to_directory(groups, teachers):
        _write_json(DIRECTORY_FILE, {'groups': GROUPS, 'teachers': TEACHERS})

DIRECTORY_URLS = ["/rasp/?m=group", "/rasp/", "/rasp/?tab=exams", "/rasp/?m=teacher"]
DIRECTORY_REFRESHED = 0

def refresh_directory():
    """Раз в 12 часов читает страницы, где есть списки всех групп и преподавателей."""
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
            _discover(BeautifulSoup(r.text, "html.parser"), r.text)
            DIRECTORY_REFRESHED = time.time()
        except Exception as e:
            report.append(f"{path}: ошибка {type(e).__name__}")
    return report, main_page

def load_directory():
    data = _read_json(DIRECTORY_FILE, {})
    _add_to_directory(data.get('groups', []), data.get('teachers', []))

# ---------- загрузка с сайта ----------
class DayResult(list):
    partial = False      # не загрузился календарь
    suspicious = False   # на странице вообще не нашлось карточек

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
    global FAIL_STREAK
    with DATA_LOCK:
        FAIL_STREAK = 0 if ok else FAIL_STREAK + 1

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
        soup = None
        try:
            r = _session().get(url, timeout=15)
            r.encoding = "utf-8"
            if r.status_code == 200:
                soup = BeautifulSoup(r.text, "html.parser")
            else:
                logging.error(f"Сайт ответил {r.status_code}: {url}")
        except Exception as e:
            logging.error(f"Network error: {e}")
        _note_site_result(soup is not None)
        PAGE_CACHE[url] = (time.time(), soup)
        while len(PAGE_CACHE) > 20:
            PAGE_CACHE.pop(min(list(PAGE_CACHE), key=lambda k: PAGE_CACHE[k][0]), None)
        if soup is not None and "m=teacher" not in url:
            _discover(soup, r.text)
        return soup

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

    "Красивый вид": "Красивай вид", "Выбери, где показывать таблицы.": "Выбири, гди паказывать таблецы.",
    "Если сообщения перестали показываться, отправь": "Если саабщения пирестали паказываца, атправь", "Расписание на день": "Расписане на динь", "Время": "Вримя", "Предмет": "Придмет", "Где": "Гди",
    "Впереди пока ничего нет.": "Впириди пака пуста.", "Прошедшие": "Пратухшие", "Дата": "Дята", "Месяц": "Месиц",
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

def rofl_replace(text: str) -> str:
    if not text:
        return text
    result = text
    for old in sorted(ROFL_REPLACEMENTS.keys(), key=len, reverse=True):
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

def _fix_break_time(t):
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

def _parse_group_item(it_div):
    """Разбор карточки пары на странице групп: <div class=it>предмет, пометки, <div class=m>препод · <b>каб.</b>."""
    meta = it_div.find("div", class_="m")
    tags = [t.get_text(" ", strip=True) for t in it_div.find_all("span", class_="tag", recursive=False)]
    subject = " ".join(p.strip() for p in it_div.find_all(string=True, recursive=False) if p.strip())
    teacher, cabinet, notes, subgroup = None, None, [], None
    for tag in tags:
        if tag.lower().startswith("п/гр"):
            subgroup = tag
        elif tag:
            notes.append(tag)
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
        teacher = " ".join(p.strip() for p in meta.find_all(string=True, recursive=False)).strip(" ·") or None
    subject, subject_note = _split_subject_note(subject)
    if subject_note:
        notes.append(subject_note)
    if teacher and subgroup:
        teacher = f"{teacher} ({subgroup})"
    elif subgroup:
        notes.append(subgroup)
    return {"subject": subject, "teacher": teacher, "cabinet": cabinet, "start": None, "end": None,
            "group": None, "note": ", ".join(dict.fromkeys(notes)) or None}

def fetch_day_data_sync(d, entity, is_teacher=False, max_age=PAGE_TTL, ics_age=ICS_TTL, use_ics=True):
    date_str = d.strftime("%Y-%m-%d")
    url = f"{BASE_URL}/rasp/?m=teacher&d={date_str}&q={quote(entity)}" if is_teacher else day_url(date_str)
    soup = get_day_page(url, max_age)
    if soup is None:
        return None
    partial = False
    container = None
    if is_teacher:
        container = soup.find("div", class_="card one") or soup.find("section", class_="card")
        no_cards = container is None
    else:
        target_group = _normalize_group(entity)
        cards = soup.find_all("section", class_="card")
        no_cards = not cards
        # сначала точное название, чтобы И-26-1 не совпала с И-26-10
        for c in cards:
            m = GROUP_RE.search(c.get("data-n", ""))
            if m and _normalize_group(m.group(0)) == target_group:
                container = c
                break
        if container is None:
            for c in cards:
                if re.search(re.escape(target_group) + r'(?!\d)', _normalize_group(c.get("data-n", ""))):
                    container = c
                    break
    raw_lessons = []
    if container is not None:
        for slot in container.find_all("div", class_="slot"):
            if "free" in slot.get("class", []):
                continue
            slot_start = slot.get("data-start", "")
            slot_end = slot.get("data-end", "")
            if not slot_start or not slot_end:
                continue
            is_dist = "дистанционно" in slot.get_text(separator=" ", strip=True).lower()
            num_div = slot.find("div", class_="n")
            base_pair_num = int(num_div.find("b").text.strip()) if num_div and num_div.find("b") else 0
            it_divs = slot.find_all("div", class_="it")
            if not it_divs:
                continue
            slot_items = []
            for it_div in it_divs:
                if not is_teacher and it_div.find("div", class_="m") is not None:
                    item = _parse_group_item(it_div)
                    if item["subject"]:
                        slot_items.append(item)
                    continue
                raw_text = it_div.get_text(separator="\n", strip=True)
                raw_text = re.sub(r'(\d{1,2}:\d{2})\s*\n\s*[-–—−]?\s*\n\s*(\d{1,2}:\d{2})', r'\1-\2', raw_text)
                lines = [line.strip() for line in raw_text.split("\n") if line.strip()]
                c_subj = c_teach = c_cab = c_start = c_end = c_group = c_note = None
                def flush():
                    nonlocal c_subj, c_teach, c_cab, c_start, c_end, c_group, c_note
                    if c_subj:
                        base_subj, subj_note = _split_subject_note(c_subj)
                        if subj_note:
                            c_note = (c_note + " " + subj_note).strip() if c_note else subj_note
                            c_subj = base_subj
                        slot_items.append({"subject": c_subj, "teacher": c_teach, "cabinet": c_cab, "start": c_start, "end": c_end, "group": c_group, "note": c_note})
                    c_subj = c_teach = c_cab = c_start = c_end = c_group = c_note = None
                for line in lines:
                    tm = re.search(r'(\d{1,2}:\d{2})\s*[-–—−]\s*(\d{1,2}:\d{2})', line)
                    if tm:
                        c_start = tm.group(1)
                        c_end = tm.group(2)
                        flush()
                    else:
                        fm = re.search(r'^с\s*(\d{1,2}:\d{2})', line, re.IGNORECASE)
                        if fm:
                            c_start = fm.group(1)
                            c_end = None
                            flush()
                        else:
                            if re.match(r'^п/гр', line, re.IGNORECASE):
                                continue
                            if not c_subj:
                                c_subj = line
                            elif "·" in line:
                                p0, p1 = line.split("·", 1)
                                p0 = p0.strip()
                                p1 = p1.strip().replace("каб.", "").strip()
                                if is_teacher:
                                    gm = re.search(r'([А-Яа-я0-9\-]+)', p0)
                                    if gm:
                                        c_group = gm.group(1)
                                    c_cab = p1
                                else:
                                    c_teach = p0
                                    c_cab = p1
                            elif "каб." in line.lower():
                                c_cab = line.lower().replace("каб.", "").strip()
                            elif not c_teach and not c_group:
                                if is_teacher:
                                    gm = re.search(r'([А-Яа-я0-9\-]+)', line)
                                    if gm:
                                        c_group = gm.group(1)
                                else:
                                    c_teach = line.replace("·", "").strip()
                            elif not c_cab:
                                c_cab = line.replace("каб.", "").replace("·", "").strip()
                            else:
                                if c_note:
                                    c_note += " " + line
                                else:
                                    c_note = line
                flush()
            if len(slot_items) > 0:
                for item in slot_items:
                    item["pair_num"] = base_pair_num
                    if not item.get("start"):
                        item["start"] = slot_start
                    if not item.get("end"):
                        item["end"] = slot_end
                    if item["start"] == item["end"]:
                        item["start"] = slot_start
                        item["end"] = slot_end
                    subj_low = (item.get("subject") or "").lower()
                    note_low = (item.get("note") or "").lower()
                    is_rv = ("разговоры о важном" in subj_low) or ("час общения" in subj_low)
                    is_event = is_rv or ("впр" in note_low) or ("впр" in subj_low)
                    if is_event:
                        if is_rv:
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
                        if en_time.hour == 11 and en_time.minute == 40:
                            en_time = datetime.strptime("11:30", "%H:%M").time()
                        if st_time.hour == 11 and st_time.minute == 40:
                            st_time = datetime.strptime("11:30", "%H:%M").time()
                    except ValueError:
                        continue
                    item["teacher"] = re.sub(r'[\s·]+$', '', item["teacher"]).strip() if item.get("teacher") else None
                    item["cabinet"] = re.sub(r'[\s·]+$', '', item["cabinet"]).strip() if item.get("cabinet") else None
                    item["group"] = re.sub(r'[\s·]+$', '', item["group"]).strip() if item.get("group") else None
                    raw_lessons.append({"pair_num": item["pair_num"], "start_time": st_time, "end_time": en_time, "subject": item["subject"], "teacher": item["teacher"], "group": item["group"], "cabinet": item["cabinet"], "is_distance": is_dist, "is_event": item.get("is_event", False), "note": item.get("note")})
    grouped = {}
    for les in raw_lessons:
        grouped.setdefault(les['pair_num'], []).append(les)
    final = []
    for base, grp in grouped.items():
        grp.sort(key=lambda x: x['start_time'])
        merged = []
        for item in grp:
            item_base = _normalize_subject(_split_subject_note(item['subject'])[0])
            match = next((m for m in merged if _normalize_subject(_split_subject_note(m['subject'])[0]) == item_base and m['start_time'] == item['start_time']), None)
            if match:
                if item.get('teacher') and item['teacher'] != match.get('teacher'):
                    match['teacher'] = f"{match['teacher']} / {item['teacher']}" if match.get('teacher') else item['teacher']
                if item.get('cabinet') and item['cabinet'] != match.get('cabinet'):
                    match['cabinet'] = f"{match['cabinet']} / {item['cabinet']}" if match.get('cabinet') else item['cabinet']
                if item.get('group') and item['group'] != match.get('group'):
                    match['group'] = f"{match['group']} / {item['group']}" if match.get('group') else item['group']
                if item.get('note'):
                    if match.get('note') and item['note'] not in match['note']:
                        match['note'] += " " + item['note']
                    elif not match.get('note'):
                        match['note'] = item['note']
                if item.get('end_time') and match.get('end_time') and item['end_time'] > match['end_time']:
                    match['end_time'] = item['end_time']
            else:
                merged.append(item)
        for i, les in enumerate(merged):
            if les.get('teacher') and " / " in les['teacher']:
                les['teacher'] = re.sub(r'\s*\(п/гр[^)]*\)', '', les['teacher'])
            if base == 0:
                les['display_num'] = "0"
            else:
                les['display_num'] = str(base) if i == 0 else f"{base}.5" if i == 1 else f"{base}.75" if i == 2 else f"{base}.{i}"
            final.append(les)
    final.sort(key=lambda x: (x['pair_num'], x['start_time']))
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
                    st = _fix_break_time(start_dt.time())
                    en = _fix_break_time(end_dt.time())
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
    result.suspicious = no_cards and not final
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

def _parse_month_days_from_text(text, acad_start_year):
    dates_pairs = {}
    current_month = None
    pending_day = None
    pending_pairs = ""
    def flush():
        nonlocal pending_day, pending_pairs
        if pending_day and current_month:
            year = acad_start_year if current_month >= 9 else acad_start_year + 1
            try:
                d = date(year, current_month, pending_day)
                dates_pairs[d] = pending_pairs
            except ValueError:
                pass
        pending_day = None
        pending_pairs = ""
    tokens = re.findall(r'[А-Яа-яЁё]+|\d+(?:[,.]\d+)*', text)
    for tok in tokens:
        low = tok.lower()
        if low in MONTH_MAP_RU:
            flush()
            current_month = MONTH_MAP_RU[low]
            continue
        if re.fullmatch(r'\d{1,2}(?:[,.]\d{1,2})+', tok):
            if pending_day:
                pending_pairs = tok.replace('.', ',')
            continue
        if re.fullmatch(r'\d{1,2}', tok):
            dnum = int(tok)
            if 1 <= dnum <= 31:
                flush()
                pending_day = dnum
            continue
    flush()
    return dates_pairs

def _parse_hours_block(txt):
    low = txt.lower()
    passed_pairs = passed_hours = plan_hours = None
    m_prog = re.search(r'(\d+)\s*пар[\s·•–—\n\-]*(\d+)\s*ч(?:\s*из\s*(\d+))?', txt, re.I)
    if m_prog:
        passed_pairs = int(m_prog.group(1))
        passed_hours = int(m_prog.group(2))
        if m_prog.group(3):
            plan_hours = int(m_prog.group(3))
    left_hours = left_pairs = None
    m_left = re.search(r'осталось\s*(\d+)\s*ч(?:\s*[\s·•–—\n\-]*(\d+)\s*пар)?', txt, re.I)
    if m_left:
        left_hours = int(m_left.group(1))
        if m_left.group(2):
            left_pairs = int(m_left.group(2))
    elif "план выполнен" in low:
        left_hours = 0
        left_pairs = 0
    plan_status = None
    if "план выполнен" in low:
        plan_status = 'done'
    elif "план набран с будущими" in low:
        plan_status = 'future'
    elif left_hours is not None:
        plan_status = 'left'
    return passed_pairs, passed_hours, plan_hours, left_hours, left_pairs, plan_status

def _parse_plan_table_html(html, group, period, acad_start_year):
    soup = BeautifulSoup(html, "html.parser")
    stats = {}
    totals = {}
    ahead_col_idx = None
    last_col_idx = None
    header_tr = soup.find("tr")
    if header_tr:
        ths = [th.get_text(" ", strip=True).lower() for th in header_tr.find_all(["th", "td"])]
        for idx, h_txt in enumerate(ths):
            if "впереди" in h_txt:
                ahead_col_idx = idx
            elif "последн" in h_txt:
                last_col_idx = idx
    for tr in soup.find_all("tr"):
        txt = tr.get_text("\n", strip=True)
        tds = tr.find_all("td", recursive=False) or tr.find_all("td")
        if "Итого" in txt and ("пар" in txt or "ч" in txt):
            for idx, td in enumerate(tds):
                t_d = td.get_text(" ", strip=True)
                mp = re.search(r'(\d+)\s*пар[\s·•–—\n\-]*(\d+)\s*ч(?:\s*из\s*(\d+))?', t_d, re.I)
                if mp:
                    totals['passed_pairs'] = int(mp.group(1))
                    totals['passed_hours'] = int(mp.group(2))
                    if mp.group(3):
                        totals['plan_hours'] = int(mp.group(3))
                elif ahead_col_idx is not None and idx == ahead_col_idx and re.fullmatch(r'\d+', t_d):
                    totals['ahead_pairs'] = int(t_d)
                elif ahead_col_idx is None and idx == len(tds) - 1 and re.fullmatch(r'\d+', t_d):
                    totals['ahead_pairs'] = int(t_d)
            continue
        if "Часы предмета" not in txt or len(tds) < 2:
            continue
        hours_idx = next((idx for idx, td in enumerate(tds) if "Часы предмета" in td.get_text(" ", strip=True)), None)
        if hours_idx is None:
            continue
        hours_txt = tds[hours_idx].get_text("\n", strip=True)
        subgroup = ""
        subject_raw = ""
        for idx in range(hours_idx - 1, -1, -1):
            cell_txt = tds[idx].get_text(" ", strip=True)
            if not cell_txt:
                continue
            m_sub = re.search(r'п/гр\s*([\d,\s]+)', cell_txt, re.I)
            if m_sub:
                sub_val = re.sub(r'\s+', ' ', m_sub.group(1).strip())
                if sub_val and f"п/гр {sub_val}" not in subgroup:
                    subgroup = (subgroup + ", " if subgroup else "") + f"п/гр {sub_val}"
                cleaned = re.sub(r'\(?\s*п/гр[^)]*\)?', '', cell_txt).strip()
                if cleaned and not re.fullmatch(r'[А-ЯA-Zа-яa-z]{1,4}-\d{2}-\d', cleaned):
                    subject_raw = cleaned
                    break
                continue
            if re.fullmatch(r'[А-ЯA-Zа-яa-z]{1,4}-\d{2}-\d', cell_txt):
                continue
            if cell_txt.lower() in ("группа", "предмет", "пары", "события"):
                continue
            subject_raw = cell_txt
            break
        subject_clean = re.sub(r'\(?\s*п/гр[^)]*\)?', '', subject_raw).strip()
        if not subject_clean:
            continue
        passed_pairs, passed_hours, plan_hours, left_hours, left_pairs, plan_status = _parse_hours_block(hours_txt)
        ahead_pairs = None
        last_txt = ""
        if ahead_col_idx is not None and ahead_col_idx < len(tds):
            ah_raw = tds[ahead_col_idx].get_text(" ", strip=True)
            if re.fullmatch(r'\d+', ah_raw):
                ahead_pairs = int(ah_raw)
        if last_col_idx is not None and last_col_idx < len(tds):
            lt_raw = tds[last_col_idx].get_text(" ", strip=True)
            if re.fullmatch(r'\d{2}\.\d{2}', lt_raw):
                last_txt = lt_raw
        if ahead_pairs is None or not last_txt:
            for td in tds[hours_idx + 1:]:
                rc = td.get_text(" ", strip=True)
                if not rc:
                    continue
                if not last_txt and re.fullmatch(r'\d{2}\.\d{2}', rc):
                    last_txt = rc
                elif ahead_pairs is None and re.fullmatch(r'\d+', rc):
                    ahead_pairs = int(rc)
        last_passed = last_txt if last_txt else "—"
        dates_pairs = {}
        next_tr = tr.find_next_sibling("tr")
        if next_tr and "Пары предмета" in next_tr.get_text():
            part = next_tr.get_text("\n", strip=True).split("Пары предмета", 1)[1]
            dates_pairs = _parse_month_days_from_text(part, acad_start_year)
        elif "Пары предмета" in txt:
            part = txt.split("Пары предмета", 1)[1]
            dates_pairs = _parse_month_days_from_text(part, acad_start_year)
        key = _normalize_subject(subject_clean)
        item = {'subject': subject_clean, 'subgroup': subgroup, 'passed_pairs': passed_pairs, 'passed_hours': passed_hours, 'plan_hours': plan_hours, 'plan_pairs': (plan_hours // 2) if plan_hours else None, 'left_hours': left_hours, 'left_pairs': left_pairs, 'ahead_pairs': ahead_pairs, 'last_passed': last_passed, 'plan_status': plan_status, 'dates_pairs': dates_pairs}
        if key in stats:
            base = stats[key]
            if subgroup and subgroup not in (base.get('subgroup') or ''):
                base['subgroup'] = f"{base['subgroup']}, {subgroup}".strip(', ')
            if base.get('passed_pairs') is not None and passed_pairs is not None:
                base['passed_pairs'] += passed_pairs
                base['passed_hours'] += (passed_hours or 0)
            elif passed_pairs is not None:
                base['passed_pairs'] = passed_pairs
                base['passed_hours'] = passed_hours
            if ahead_pairs is not None:
                base['ahead_pairs'] = (base.get('ahead_pairs') or 0) + ahead_pairs
            if last_passed and last_passed != "—":
                base['last_passed'] = last_passed
            base['dates_pairs'].update(dates_pairs)
        else:
            stats[key] = item
    if not stats:
        for tag in soup.find_all(True):
            txt = tag.get_text("\n", strip=True)
            if txt.count("Часы предмета") != 1:
                continue
            low = txt.lower()
            if not ("пар" in low and ("из" in low or "план" in low or "осталось" in low or "впереди" in low)):
                continue
            lines = [l.strip() for l in txt.split("\n") if l.strip()]
            idx = next((i for i, l in enumerate(lines) if "Часы предмета" in l), -1)
            if idx < 0:
                continue
            subgroup = ""
            for l in lines[:idx]:
                m = re.search(r'п/гр\s*([\d,\s]+)', l, re.I)
                if m:
                    sub_val = re.sub(r'\s+', ' ', m.group(1).strip())
                    subgroup = "п/гр " + sub_val
                    break
            subject = None
            for l in reversed(lines[:idx]):
                l_low = l.lower()
                if re.fullmatch(r'[А-ЯA-Zа-яa-z]{1,4}-\d{2}-\d', l):
                    continue
                if l_low.startswith("п/гр") or l_low.startswith("подгр"):
                    continue
                if l_low in ("пары", "события", "предмет", "группы", "преподаватели", "кабинеты", "экзамены", "впереди", "последняя"):
                    continue
                if re.fullmatch(r'[\d\s.,—–-]+', l):
                    continue
                subject = l
                break
            if not subject:
                continue
            subject_clean = re.sub(r'\(?\s*п/гр[^)]*\)?', '', subject).strip()
            if not subject_clean:
                continue
            passed_pairs, passed_hours, plan_hours, left_hours, left_pairs, plan_status = _parse_hours_block(txt)
            ahead_pairs = None
            m_ah = re.search(r'впереди\s*(\d+|—)', txt, re.I)
            if m_ah:
                ahead_pairs = int(m_ah.group(1)) if m_ah.group(1).isdigit() else None
            last_passed = "—"
            m_last = re.search(r'последняя\s*(\d{2}\.\d{2}|—)', txt, re.I)
            if m_last:
                last_passed = m_last.group(1)
            dates_pairs = {}
            if "Пары предмета" in txt:
                part = txt.split("Пары предмета", 1)[1]
                dates_pairs = _parse_month_days_from_text(part, acad_start_year)
            key = _normalize_subject(subject_clean)
            item = {'subject': subject_clean, 'subgroup': subgroup, 'passed_pairs': passed_pairs, 'passed_hours': passed_hours, 'plan_hours': plan_hours, 'plan_pairs': (plan_hours // 2) if plan_hours else None, 'left_hours': left_hours, 'left_pairs': left_pairs, 'ahead_pairs': ahead_pairs, 'last_passed': last_passed, 'plan_status': plan_status, 'dates_pairs': dates_pairs}
            if key not in stats:
                stats[key] = item
    if 'ahead_pairs' not in totals:
        totals['ahead_pairs'] = sum(v.get('ahead_pairs') or 0 for v in stats.values())
    if 'passed_pairs' not in totals:
        totals['passed_pairs'] = sum(v.get('passed_pairs') or 0 for v in stats.values())
    if 'passed_hours' not in totals:
        totals['passed_hours'] = sum(v.get('passed_hours') or 0 for v in stats.values())
    if 'plan_hours' not in totals:
        totals['plan_hours'] = sum(v.get('plan_hours') or 0 for v in stats.values())
    return stats, totals

def _fetch_plan_stats_html(group: str, period: str):
    now = now_samara()
    acad_start_year = now.year if now.month >= 8 else now.year - 1
    if period == "s1":
        urls = [f"{BASE_URL}/rasp/?m=group&sel={quote(group)}&v=subjects&p=s1", f"{BASE_URL}/rasp/?sel={quote(group)}&v=subjects&p=s1"]
    elif period == "s2":
        urls = [f"{BASE_URL}/rasp/?m=group&sel={quote(group)}&v=subjects&p=s2", f"{BASE_URL}/rasp/?sel={quote(group)}&v=subjects&p=s2", f"{BASE_URL}/rasp/?m=group&sel={quote(group)}&v=subjects&p=s2&from={acad_start_year+1}-02-01&to={acad_start_year+1}-07-31"]
    else:
        urls = [f"{BASE_URL}/rasp/?m=group&sel={quote(group)}&v=subjects&from={acad_start_year}-09-01&to={acad_start_year+1}-07-07", f"{BASE_URL}/rasp/?m=group&sel={quote(group)}&v=subjects&from={acad_start_year}-09-01&to={acad_start_year+1}-07-31", f"{BASE_URL}/rasp/?m=group&sel={quote(group)}&v=subjects&p=year", f"{BASE_URL}/rasp/?m=group&sel={quote(group)}&v=subjects&p=all"]
    html = None
    for url in urls:
        try:
            r = _session().get(url, timeout=20)
            r.encoding = "utf-8"
            if r.status_code == 200:
                low = r.text.lower()
                if "пока пусто" in low or "нет данных" in low:
                    if period == "s2":
                        return {}, {}
                    continue
                if "часы предмета" in low:
                    html = r.text
                    break
        except Exception as e:
            logging.error(f"HTML stats fetch error: {e}")
    if not html:
        if period == "year":
            s1_stats, _ = _fetch_plan_stats_html(group, "s1")
            s2_stats, _ = _fetch_plan_stats_html(group, "s2")
            merged = {}
            for src in (s1_stats, s2_stats):
                for k, v in src.items():
                    if k not in merged:
                        merged[k] = dict(v)
                        merged[k]['dates_pairs'] = dict(v.get('dates_pairs') or {})
                    else:
                        base = merged[k]
                        for field in ('passed_pairs', 'passed_hours', 'plan_hours', 'left_pairs', 'left_hours', 'ahead_pairs'):
                            val = v.get(field)
                            if val is not None:
                                if base.get(field) is None:
                                    base[field] = val
                                else:
                                    base[field] += val
                        base['dates_pairs'].update(v.get('dates_pairs') or {})
                        if v.get('last_passed') and v['last_passed'] != "—":
                            if not base.get('last_passed') or base['last_passed'] == "—":
                                base['last_passed'] = v['last_passed']
            totals = {'passed_pairs': sum(v.get('passed_pairs') or 0 for v in merged.values()), 'passed_hours': sum(v.get('passed_hours') or 0 for v in merged.values()), 'plan_hours': sum(v.get('plan_hours') or 0 for v in merged.values()), 'ahead_pairs': sum(v.get('ahead_pairs') or 0 for v in merged.values())}
            return merged, totals
        return {}, {}
    return _parse_plan_table_html(html, group, period, acad_start_year)

def fetch_subject_stats_sync(group: str, period: str = "s1"):
    html_stats, totals = _fetch_plan_stats_html(group, period)
    ics_map = _fetch_ics_dates_map(group, period) or {}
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
        items.append({'subject': subject, 'subgroup': subgroup, 'dates': dates_sorted, 'dates_pairs': dates_pairs, 'passed_pairs': passed_pairs, 'plan_pairs': plan_pairs, 'passed_hours': passed_hours, 'plan_hours': plan_hours, 'left_hours': left_hours, 'left_pairs': left_pairs, 'ahead_pairs': ahead_pairs, 'last_passed': last_passed, 'plan_status': plan_status})
    items.sort(key=lambda x: x['subject'].lower())
    if not totals:
        totals = {'passed_pairs': sum(i['passed_pairs'] or 0 for i in items), 'passed_hours': sum(i['passed_hours'] or 0 for i in items), 'plan_hours': sum(i['plan_hours'] or 0 for i in items), 'ahead_pairs': sum(i['ahead_pairs'] or 0 for i in items)}
    return items, totals

async def get_rem_data(group: str, period: str, force: bool = False):
    key = (group, period)
    now_ts = time.time()
    if not force and key in REM_CACHE and now_ts - REM_CACHE[key][0] < REM_CACHE_TTL:
        return REM_CACHE[key][1], REM_CACHE[key][2]
    items, totals = await asyncio.to_thread(fetch_subject_stats_sync, group, period)
    REM_CACHE[key] = (now_ts, items, totals)
    return items, totals

def store_result(key, result) -> bool:
    """Кладёт результат в кэш. Неудачная загрузка не затирает хорошие данные."""
    if result is None:
        return False
    old = SCHEDULE_CACHE.get(key)
    partial = getattr(result, 'partial', False)
    if old and (partial or getattr(result, 'suspicious', False)):
        return False
    SCHEDULE_CACHE[key] = list(result)
    # неполные данные перепроверяем уже через 5 минут
    CACHE_TS[key] = time.time() - (CACHE_TTL - 300 if partial else 0)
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
    fresh = key in SCHEDULE_CACHE and (is_past or time.time() - CACHE_TS.get(key, 0) < CACHE_TTL)
    if not fresh:
        lessons = await asyncio.to_thread(fetch_day_data_sync, target_date, entity, is_teacher)
        if lessons is not None:
            store_result(key, lessons)
            save_schedule_cache()
    return SCHEDULE_CACHE.get(key, [])

async def update_cache(notify=False, user_id=None, days=5):
    """notify=True: сигнал MacroDroid или /checknew, всё перекачивается и сравнивается с NOTIFIED."""
    global LAST_GLOBAL_UPDATE
    changes = {}
    async with UPDATE_LOCK:
        groups = [get_user_main_group(user_id)] if user_id else tracked_groups()
        dates = [now_samara() + timedelta(days=i) for i in range(days)]
        sem = asyncio.Semaphore(3)
        async def load_page(d):
            async with sem:
                return await asyncio.to_thread(get_day_page, day_url(d.strftime("%Y-%m-%d")), 0 if notify else 60)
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
            msg = await bot.send_message(user_id, text)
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
            await edit_by_id(user_id, data['msg_id'], text, markup)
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
            if time.time() - DIRECTORY_REFRESHED > 12 * 3600:
                await asyncio.to_thread(refresh_directory)
            should_update = is_bell or (is_new_hour and not in_class)
            if should_update:
                if is_new_hour:
                    prune_cache()
                last_updated_hour = now.hour
                unique_targets = set()
                today = now.strftime("%Y-%m-%d")
                for data in ACTIVE_MESSAGES.values():
                    if data.get('paused') or data['date_str'] < today:
                        continue
                    unique_targets.add((data['entity'], data['is_teacher'], data['date_str']))
                if unique_targets:
                    await update_targeted_cache(unique_targets)
                if ACTIVE_MESSAGES:
                    await refresh_active_messages()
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

async def handle_webhook(request):
    try:
        await run_signal_update()
        return web.Response(text="OK")
    except Exception as e:
        logging.error(f"Ошибка вебхука: {e}")
        return web.Response(text=f"Error: {e}", status=500)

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
              ("rich_rem", "Оставшиеся пары"), ("rich_where", "Где препод сейчас"))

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
    if getattr(text, "rich", None):
        await edit_by_id(message.chat.id, message.message_id, text, markup)
    else:
        await message.edit_text(str(text), reply_markup=markup, parse_mode="HTML")

async def send_screen(chat_id, text, markup):
    rich = getattr(text, "rich", None)
    if rich:
        try:
            return await bot.send_rich_message(chat_id=chat_id, rich_message=types.InputRichMessage(html=rich), reply_markup=markup)
        except TelegramBadRequest as e:
            await _report_rich_error(e)
    return await bot.send_message(chat_id, str(text), reply_markup=markup, parse_mode="HTML")

async def build_schedule_text(target_date, entity, is_teacher=False, user_id=None, countdown=True):
    lessons = await get_schedule_for_date(target_date, entity, is_teacher)
    months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
    days = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    date_str = f"{target_date.day} {months[target_date.month-1]} ({days[target_date.weekday()]})"
    type_str = "Преподаватель" if is_teacher else "Группа"
    rofl = get_user_rofl_mode(user_id) if user_id else False
    rofl_pairs = get_user_rofl_subjects(user_id) if user_id else False
    header = f"<b>Расписание на {date_str}</b>\n{type_str}: <b>{html.escape(entity, quote=False)}</b>\n\n"
    if rofl:
        header = rofl_replace(header)
    rows = []
    if not lessons:
        text = header + ("Зонятий нет\n\n" if rofl else "Занятий нет\n\n")
    else:
        text = header
        now_time = now_samara().time()
        is_today = target_date.date() == now_samara().date()
        is_past_day = target_date.date() < now_samara().date()
        next_start = min((l['start_time'] for l in lessons if l['start_time'] > now_time), default=None) if is_today else None
        for les in lessons:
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
    if LAST_GLOBAL_UPDATE:
        update_time = datetime.fromtimestamp(LAST_GLOBAL_UPDATE, SAMARA_TZ).strftime('%H:%M:%S')
        upd_label = "Обновлено:" if not rofl else rofl_replace("Обновлено:")
        text += f"<i>{upd_label} <code>{update_time}</code></i>"
    rich = None
    if rich_on(user_id, "rich_day"):
        title = ui(user_id, "Расписание на") + " " + (rofl_replace(date_str) if rofl else date_str)
        parts = [f"<h3>{title}</h3>", f"<p>{ui(user_id, type_str)}: <b>{_esc(entity)}</b></p>"]
        if rows:
            parts.append(r_table(["№", ui(user_id, "Время"), ui(user_id, "Пара")], rows, centered=(0, 1)))
        else:
            parts.append(f"<p>{ui(user_id, 'Занятий нет')}</p>")
        if LAST_GLOBAL_UPDATE:
            parts.append(f"<footer>{ui(user_id, 'Обновлено:')} {update_time}</footer>")
        rich = "".join(parts)
    return Screen(text, rich)

async def render_schedule(target_date, entity, is_teacher=False, user_id=None, is_home=False):
    text = await build_schedule_text(target_date, entity, is_teacher, user_id)
    rofl = get_user_rofl_mode(user_id) if user_id else False
    main_group = get_user_main_group(user_id) if user_id else DEFAULT_GROUP
    entity_encoded = f"t:{entity}" if is_teacher else f"g:{entity}"
    def B(txt):
        return rofl_replace(txt) if rofl else txt
    builder = InlineKeyboardBuilder()
    hide_quick = get_user_hide_quick_groups(user_id) if user_id else False
    if not hide_quick:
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
        rows = (len(group_btns) + 3) // 4
        per_row = (len(group_btns) + rows - 1) // rows
        for i in range(0, len(group_btns), per_row):
            builder.row(*group_btns[i:i+per_row])
    menu_row = [types.InlineKeyboardButton(text=B("Прочее"), callback_data=f"more:{entity_encoded}")]
    if not is_teacher and (not user_id or get_user_flag(user_id, "week_button", True)):
        menu_row.append(types.InlineKeyboardButton(text=B("Неделя"), callback_data=f"week:0:{entity_encoded}"))
    menu_row.append(types.InlineKeyboardButton(text=B("Настройки"), callback_data=f"settings:{entity_encoded}"))
    builder.row(*menu_row)
    prev_date = _shift_date(target_date, -1).strftime("%Y-%m-%d")
    next_date = _shift_date(target_date, 1).strftime("%Y-%m-%d")
    builder.row(types.InlineKeyboardButton(text=B("« Пред. день"), callback_data=f"date:{prev_date}:{entity_encoded}"), types.InlineKeyboardButton(text=B("Выбрать дату"), callback_data=f"cal:{target_date.year}:{target_date.month}:{entity_encoded}"), types.InlineKeyboardButton(text=B("След. день »"), callback_data=f"date:{next_date}:{entity_encoded}"))
    builder.row(types.InlineKeyboardButton(text=B("К текущему"), callback_data=f"actual:{entity_encoded}"), types.InlineKeyboardButton(text=B("Обновить"), callback_data=f"refresh:{entity_encoded}"), types.InlineKeyboardButton(text=B("Обновить день"), callback_data=f"refresh_day:{target_date.strftime('%Y-%m-%d')}:{entity_encoded}"))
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
    kb.row(types.InlineKeyboardButton(text=B("Оставшиеся пары"), callback_data=f"rem_menu:{entity_encoded}"))
    kb.row(types.InlineKeyboardButton(text=B("Где препод сейчас"), callback_data=f"pg:where:0:{entity_encoded}"))
    kb.row(types.InlineKeyboardButton(text=B("Экзамены и консультации"), callback_data=f"pg:exam:0:{entity_encoded}"))
    kb.row(types.InlineKeyboardButton(text=B("Календарь на телефон"), callback_data=f"ical:{entity_encoded}"))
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
    kb.row(
        types.InlineKeyboardButton(text=B("Рофлрежим"), callback_data=f"settings_rofl:{entity_encoded}"),
        types.InlineKeyboardButton(text=(B("Уведомления: [Вкл]") if notif_enabled else B("Уведомления: [Выкл]")), callback_data=f"toggle_notif:{entity_encoded}")
    )
    kb.row(types.InlineKeyboardButton(text=(B("Скрыть быстрые группы: [Вкл]") if hide_quick else B("Скрыть быстрые группы: [Выкл]")), callback_data=f"toggle_hide_quick:{entity_encoded}"))
    week_on = get_user_flag(user_id, "week_button", True)
    selected = get_user_flag(user_id, "actual_selected", False)
    kb.row(types.InlineKeyboardButton(text=(B("Кнопка «Неделя»: [Вкл]") if week_on else B("Кнопка «Неделя»: [Выкл]")), callback_data=f"flag:week_button:{entity_encoded}"))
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
        f"{B('Скрыть быстрые группы')}: {B('включено') if hide_quick else B('выключено')}\n\n"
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
        for les in await get_schedule_for_date(day, group):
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
        body = "\n".join(lines) or f"<i>{ui(user_id, 'нет занятий')}</i>"
        is_today = day.date() == today.date()
        mark = f" · {ui(user_id, 'сегодня')}" if is_today else ""
        blocks.append(f"<b><u>{names[i]} · {day.strftime('%d.%m')}</u></b>{mark}\n<blockquote>{body}</blockquote>")
        head = f"<b>{names[i]} · {day.strftime('%d.%m')}</b>{mark}"
        if rows:
            table = r_table([ui(user_id, "Время"), ui(user_id, "Пара")], rows, centered=(0,))
            rich.append(r_details(f"{head} — {ui(user_id, 'пар')}: {len(rows)}", table, opened=is_today))
        else:
            rich.append(f"<p>{head} — {ui(user_id, 'нет занятий')}</p>")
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

def _exam_events(group, since=None):
    fetched_at, cal = get_ics_calendar(group)
    if cal is None:
        return None
    if cal is False:
        return []
    now = now_samara()
    found = set()
    for ev in recurring_ical_events.of(cal).between(since or now, now + timedelta(days=240)):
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
    return sorted(found)

def _exam_rich(user_id, group, events, distort):
    """Все экзамены и консультации учебного года: ближайшие таблицами, прошедшие свёрнуты."""
    today = now_samara().date()
    week = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
    upcoming, past, seen = {}, [], set()
    for start, summary, location in events:
        subject, note, place, other = _parse_exam(summary, location)
        if (start, subject, note) in seen:
            continue
        seen.add((start, subject, note))
        if distort:
            subject, note = rofl_replace_subject(subject), rofl_replace_subject(note)
        info = r_lines(f"<b>{_esc(subject)}</b>", f"<i>{_esc(note)}</i>" if note else "",
                       _esc(fmt_cabinet(place)) if place else "", _esc(other) if other else "")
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
        text += "\n\n" + ui(user_id, "В календаре группы пока ничего нет.")
    days, seen = {}, set()
    week = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
    for start, summary, location in events or []:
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
        details = " · ".join(x for x in details if x)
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

def _teacher_today(surname):
    """Пары преподавателя за сегодня из общей страницы дня, без лишних запросов."""
    today = now_samara()
    if get_day_page(day_url(today.strftime("%Y-%m-%d"))) is None:
        return None
    found = {}
    pattern = re.compile(rf'(?<![а-яё]){re.escape(surname)}(?![а-яё])', re.IGNORECASE)
    for group in list(GROUPS):
        for les in fetch_day_data_sync(today, group, use_ics=False) or []:
            if les.get('teacher') and pattern.search(les['teacher']):
                place = "дистанционно" if les.get('is_distance') else fmt_cabinet(les.get('cabinet'))
                key = (les['start_time'], les['end_time'], place or "кабинет не указан")
                found.setdefault(key, []).append(group)
    return sorted(found.items())

@dp.callback_query(F.data.startswith("where:"))
async def handle_where(call: CallbackQuery):
    surname = call.data.split(":", 1)[1]
    user_id = call.from_user.id
    await call.answer(ui(user_id, "Ищу..."))
    rows = await asyncio.to_thread(_teacher_today, surname)
    now_time = now_samara().time()
    lines = [f"<b>{html.escape(surname, quote=False)} {ui(user_id, 'сегодня')}</b>", ""]
    if rows is None:
        lines.append(ui(user_id, "Сайт не отвечает, попробуй позже."))
    elif not rows:
        lines.append(ui(user_id, "Пар в расписании нет."))
    next_shown = False
    table = []
    for (start, end, place), groups in rows or []:
        running = start <= now_time < end
        mark = "●" if running else ("×" if end <= now_time else "○")
        if place in ("дистанционно", "кабинет не указан"):
            place = ui(user_id, place)
        line = f"{mark} <code>{start.strftime('%H:%M')}–{end.strftime('%H:%M')}</code> · <b>{html.escape(place, quote=False)}</b> · <i>{', '.join(groups)}</i>"
        if running:
            line += "\n   " + _countdown("конец", end, user_id)
        elif start > now_time and not next_shown:
            line += "\n   " + _countdown("начало", start, user_id)
            next_shown = True
        lines.append(line)
        when = ""
        if running:
            when = _countdown("конец", end, user_id)
        elif "начало" in line or "начяло" in line:
            when = _countdown("начало", start, user_id)
        table.append([f"{mark}<br/><code>{start.strftime('%H:%M')}</code><br/><code>{end.strftime('%H:%M')}</code>",
                      r_lines(f"<b>{_esc(place)}</b>", f"<i>{_esc(', '.join(groups))}</i>", when)])
    back = f"pg:where:0:g:{get_user_main_group(user_id)}"
    rich = None
    if table and rich_on(user_id, "rich_where"):
        rich = f"<h3>{_esc(surname)} {ui(user_id, 'сегодня')}</h3>" + r_table([ui(user_id, "Время"), ui(user_id, "Где")], table, centered=(0,))
    await show(call, Screen("\n".join(lines), rich), _back_kb(user_id, back))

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
        tnorm = _normalize_group(tok)
        if tnorm in groups_norm:
            return groups_norm[tnorm], False
        tsnorm = _normalize_subject(tok)
        for tn, tname in teachers_norm.items():
            if tsnorm and (tsnorm == tn or tsnorm in tn):
                return tname, True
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
    title = f"Расписание на {date_str} — {entity}"
    if rofl:
        title = rofl_replace(title)
    desc = f"{type_str}: {entity}. Нажми, чтобы отправить расписание в чат."
    if rofl:
        desc = rofl_replace(desc)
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
            await bot.send_message(user_id, broadcast_text)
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

@dp.callback_query(F.data.startswith("refresh:"))
async def handle_refresh(call: CallbackQuery):
    global LAST_GLOBAL_UPDATE
    register_user(call.from_user.id, save=True)
    if UPDATE_LOCK.locked():
        await call.answer(ui(call.from_user.id, "Обновление уже идет..."), show_alert=True)
        return
    entity_encoded = call.data.split(":", 1)[1]
    if time.time() - LAST_GLOBAL_UPDATE < 300:
        wait_mins = int((300 - (time.time() - LAST_GLOBAL_UPDATE)) / 60) + 1
        uid = call.from_user.id
        text = f"<b>{ui(uid, 'Подтверждение')}</b>\n\n{ui(uid, 'Кэш обновлялся недавно (осталось ждать')} {wait_mins} мин.).\n{ui(uid, 'Точно обновить данные с сайта?')}"
        kb = InlineKeyboardBuilder()
        kb.row(types.InlineKeyboardButton(text=ui(uid, "Да, обновить"), callback_data=f"confirm:{entity_encoded}"), types.InlineKeyboardButton(text=ui(uid, "Отмена"), callback_data=f"cancel:{entity_encoded}"))
        await edit_screen(call.message, text, kb.as_markup())
        await call.answer()
        return
    await call.answer(ui(call.from_user.id, "Запускаю глобальное обновление..."))
    await update_cache(notify=False, user_id=call.from_user.id)
    LAST_GLOBAL_UPDATE = time.time()
    if ACTIVE_MESSAGES:
        await refresh_active_messages()

@dp.callback_query(F.data.startswith("confirm:"))
async def handle_confirm_refresh(call: CallbackQuery):
    global LAST_GLOBAL_UPDATE
    register_user(call.from_user.id, save=True)
    await call.answer(ui(call.from_user.id, "Обновляю данные..."))
    await update_cache(notify=False, user_id=call.from_user.id)
    LAST_GLOBAL_UPDATE = time.time()
    if ACTIVE_MESSAGES:
        await refresh_active_messages()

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

@dp.callback_query(F.data.startswith("confirm_day:"))
async def handle_confirm_day(call: CallbackQuery):
    global LAST_GLOBAL_UPDATE
    register_user(call.from_user.id, save=True)
    parts = call.data.split(":", 2)
    date_str = parts[1]
    entity_encoded = parts[2]
    is_teacher = entity_encoded.startswith("t:")
    entity = entity_encoded.split(":", 1)[1]
    await call.answer(ui(call.from_user.id, "Обновляю выбранный день..."))
    await update_targeted_cache([(entity, is_teacher, date_str)], user_id=call.from_user.id, max_age=0)
    LAST_GLOBAL_UPDATE = time.time()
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
    uid = call.from_user.id
    rich = _rem_rich(uid, group, period_title, data, totals) if rich_on(uid, "rich_rem") else None
    await edit_screen(call.message, Screen("\n".join(lines), rich), kb.as_markup())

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

async def main():
    logging.info("Бот запущен. Загружаю кэш...")
    load_state()
    load_schedule_cache()
    load_user_settings()
    load_directory()
    load_notified()
    await asyncio.to_thread(refresh_directory)
    seed_notified(list(SCHEDULE_CACHE))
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
