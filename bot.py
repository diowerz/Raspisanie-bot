import logging
import re
import asyncio
from datetime import datetime, timedelta
from bs4 import BeautifulSoup
import requests
import urllib3
import os
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.types import CallbackQuery

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# --- НАСТРОЙКИ ---
BOT_TOKEN = os.environ.get("BOT_TOKEN") # Токен из переменных окружения хостинга
BASE_URL = "https://www.pilot-ipek.ru"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
}
# Твой прокси
PROXY_URL = "socks5h://gzvzPo:ewKq1V@95.181.157.71:8000"
PROXIES = {"http": PROXY_URL, "https": PROXY_URL}

# Твой список групп
GROUPS = ["И-26-1", "С-26-1"]

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# --- ЛОГИКА ПАРСИНГА ---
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

def get_day_data(d, group_name):
    """Синхронный парсер, вызываемый в отдельном потоке"""
    date_str = d.strftime("%Y-%m-%d")
    url = f"{BASE_URL}/rasp/?d={date_str}"
    
    try:
        r = requests.get(url, headers=HEADERS, timeout=15, proxies=PROXIES, verify=False)
        r.encoding = "utf-8"
        if r.status_code in (403, 429) or r.status_code >= 500: return []
        html_text = r.text
    except Exception as e:
        logging.error(f"Proxy/Net error: {e}")
        return None

    soup = BeautifulSoup(html_text, "html.parser")
    target_group = _normalize_group(group_name)
    group_card = None
    for c in soup.find_all("section", class_="card"):
        if target_group in _normalize_group(c.get("data-n", "")): group_card = c; break
    
    if not group_card: return []
    
    raw_lessons = []
    for slot in group_card.find_all("div", class_="slot"):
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
            
            c_subj=c_teach=c_cab=c_start=c_end=None
            def flush():
                nonlocal c_subj,c_teach,c_cab,c_start,c_end
                if c_subj: slot_items.append({"subject":c_subj,"teacher":c_teach,"cabinet":c_cab,"start":c_start,"end":c_end})
                c_subj=c_teach=c_cab=c_start=c_end=None
                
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
                            c_teach=p0; c_cab=p1
                        elif "каб." in line.lower(): c_cab=line.lower().replace("каб.","").strip()
                        elif not c_teach: c_teach=line.replace("·","").strip()
                        elif not c_cab: c_cab=line.replace("каб.","").replace("·","").strip()
                        else: flush(); c_subj=line
            flush()

        if len(slot_items) > 0:
            # ЖЕСТКАЯ ЛОГИКА С РАЗГОВОРАМИ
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

                raw_lessons.append({
                    "pair_num": item["pair_num"], "start_time": st_time, "end_time": en_time,
                    "subject": item["subject"], "teacher": item["teacher"],
                    "cabinet": item["cabinet"], "is_distance": is_dist
                })

    # Группировка и нумерация
    grouped={}
    for les in raw_lessons: grouped.setdefault(les['pair_num'],[]).append(les)
    final=[]
    for base,grp in grouped.items():
        grp.sort(key=lambda x:x['start_time'])
        for i,les in enumerate(grp):
            les['display_num']=str(base) if i==0 else f"{base}.5" if i==1 else f"{base}.75" if i==2 else f"{base}.{i}"
            final.append(les)
    final.sort(key=lambda x:(x['pair_num'],x['start_time']))
    return final

# --- ГЕНЕРАЦИЯ ТЕКСТА И КНОПОК ---
async def render_schedule(target_date, group_name):
    lessons = await asyncio.to_thread(get_day_data, target_date, group_name)
    
    # Красивая дата
    months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
    days = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    date_str = f"{target_date.day} {months[target_date.month-1]} ({days[target_date.weekday()]})"
    
    header = f"📅 <b>Расписание на {date_str}</b>\n👥 <b>Группа:</b> {group_name}\n\n"
    
    if lessons is None:
        text = header + "❌ <b>Ошибка сети.</b> Проверьте прокси или доступность сайта."
    elif not lessons:
        text = header + "🎉 <b>Занятий нет</b>"
    else:
        text = header
        now_time = datetime.now().time()
        is_today = target_date.date() == datetime.now().date()
        is_past_day = target_date.date() < datetime.now().date()
        
        for les in lessons:
            ip = is_past_day or (is_today and les['end_time'] <= now_time)
            iw = is_today and les['start_time'] <= now_time < les['end_time']
            
            if is_now := iw: status = "🟢" # Идет сейчас
            elif ip: status = "🔴" # Прошла
            else: status = "⚪" # Будет
            
            time_str = f"{les['start_time'].strftime('%H:%M')} - {les['end_time'].strftime('%H:%M')}"
            
            # Форматирование предметов
            subj_parts = []
            if 'items' in les: # Мульти-пара
                items = les['items']
                if len(items) > 1:
                    for it in items:
                        info = [fmt_cabinet(it.get('cabinet'))]
                        if it.get('teacher'): info.append(it['teacher'])
                        if les.get('is_distance'): info.append("дист.")
                        info_str = ", ".join([x for x in info if x])
                        subj_parts.append(f"• <b>{it['subject']}</b> ({info_str})")
                    subj_str = "\n".join(subj_parts)
                else:
                    it = items[0]
                    info = [fmt_cabinet(it.get('cabinet'))]
                    if it.get('teacher'): info.append(it['teacher'])
                    if les.get('is_distance'): info.append("дист.")
                    info_str = ", ".join([x for x in info if x])
                    subj_str = f"<b>{it['subject']}</b> ({info_str})"
            else:
                info = [fmt_cabinet(les.get('cabinet'))]
                if les.get('teacher'): info.append(les['teacher'])
                if les.get('is_distance'): info.append("дист.")
                info_str = ", ".join([x for x in info if x])
                subj_str = f"<b>{les['subject']}</b> ({info_str})"

            if iw:
                text += f"{status} <b>{les['display_num']} пара</b> | <code>{time_str}</code>\n{subj_str}\n\n"
            else:
                text += f"{status} <b>{les['display_num']} пара</b> | {time_str}\n{subj_str}\n\n"

    # --- КЛАВИАТУРА ---
    builder = InlineKeyboardBuilder()
    
    # 1. Ряд групп
    row_groups = []
    for g in GROUPS:
        # Активную группу помечаем галочкой
        btn_text = f"✅ {g}" if g == group_name else g
        row_groups.append(types.InlineKeyboardButton(text=btn_text, callback_data=f"grp:{g}"))
    builder.row(*row_groups)
    
    # 2. Ряд дат (Вчера, Сегодня, Завтра)
    prev_date = (target_date - timedelta(days=1)).strftime("%Y-%m-%d")
    next_date = (target_date + timedelta(days=1)).strftime("%Y-%m-%d")
    today_date = datetime.now().strftime("%Y-%m-%d")
    
    builder.row(
        types.InlineKeyboardButton(text="⬅️ Вчера", callback_data=f"date:{prev_date}:{group_name}"),
        types.InlineKeyboardButton(text="📅 Сегодня", callback_data=f"date:{today_date}:{group_name}"),
        types.InlineKeyboardButton(text="Завтра ➡️", callback_data=f"date:{next_date}:{group_name}")
    )
    
    # 3. Кнопка сброса (возврат на сегодня)
    builder.row(types.InlineKeyboardButton(text="🔄 Сбросить на сегодня", callback_data=f"reset:{group_name}"))

    return text, builder.as_markup()

# --- ХЕНДЛЕРЫ ---

@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    today = datetime.now()
    default_group = GROUPS[0]
    
    text, markup = await render_schedule(today, default_group)
    await message.answer(text, reply_markup=markup, parse_mode="HTML")

@dp.callback_query(F.data.startswith("grp:"))
async def handle_group_select(call: CallbackQuery):
    group = call.data.split(":")[1]
    # При смене группы оставляем текущую дату (или можно сбрасывать на сегодня, но так удобнее)
    # Но проще сбрасывать на сегодня
    today = datetime.now()
    text, markup = await render_schedule(today, group)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    await call.answer(f"Выбрана группа {group}")

@dp.callback_query(F.data.startswith("date:"))
async def handle_date_select(call: CallbackQuery):
    _, date_str, group = call.data.split(":")
    target_date = datetime.strptime(date_str, "%Y-%m-%d")
    
    text, markup = await render_schedule(target_date, group)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data.startswith("reset:"))
async def handle_reset(call: CallbackQuery):
    group = call.data.split(":")[1]
    today = datetime.now()
    text, markup = await render_schedule(today, group)
    await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    await call.answer("Сброшено на сегодня")

async def main():
    logging.info("Бот запущен...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
