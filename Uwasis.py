import asyncio
import random
import re
import requests
import time
import sqlite3
import os
from threading import Thread
from http.server import BaseHTTPRequestHandler, HTTPServer

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart, CommandObject
from aiogram.types import (Message, CallbackQuery, InlineKeyboardButton,
                           ReplyKeyboardMarkup, KeyboardButton)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.utils.deep_linking import create_start_link

try:
    from english_words import get_english_words_set
    ALL_WORDS = list(get_english_words_set(['web2'], lower=True))
except Exception:
    ALL_WORDS = ["brave", "pizza", "satan", "trade", "magic", "queen", "vibes", "crazy", "coffee", "dragon"]

# ==========================================
# ТВОИ ДАННЫЕ (секреты ТОЛЬКО через переменные окружения)
# ==========================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "8505647675:AAEzw6ymrZ-Qota90XyEVtsxxqNt8jTojvw") # <--- ЗАМЕНИ НА РЕАЛЬНЫЙ ТОКЕН
CHANNEL_ID = os.getenv("CHANNEL_ID", "-1003989058908")
CHANNEL_LINK = "https://t.me/CryptoUwasi"
ADMIN_USERNAME = "@probeable"
SECRET_ADMIN_ID = 8427196137

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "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")
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

if not BOT_TOKEN:
    raise SystemExit("Задай переменную окружения BOT_TOKEN")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)

# ==========================================
# ФЕЙКОВЫЙ ВЕБ-СЕРВЕР ДЛЯ ХОСТИНГА
# ==========================================
class WebServer(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is alive!")

def run_fake_server():
    port = int(os.getenv("PORT", 8080))
    server = HTTPServer(('0.0.0.0', port), WebServer)
    server.serve_forever()

# ==========================================
# СОСТОЯНИЯ
# ==========================================
class SniperState(StatesGroup):
    waiting_for_word = State()
class CheckState(StatesGroup):
    waiting_for_check = State()
class AIState(StatesGroup):
    waiting_for_ai_prompt = State()

# ==========================================
# БАЗА ДАННЫХ (SQLITE)
# ==========================================
DB_NAME = "bot_database.db"

def init_db():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("""CREATE TABLE IF NOT EXISTS users (
                        user_id INTEGER PRIMARY KEY,
                        first_name TEXT,
                        last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS favorites (
                        user_id INTEGER,
                        username TEXT,
                        PRIMARY KEY (user_id, username)
                    )""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS referrals (
                        referrer_id INTEGER,
                        referred_id INTEGER PRIMARY KEY
                    )""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS reservations (
                        username TEXT PRIMARY KEY,
                        user_id INTEGER,
                        expire_time REAL
                    )""")
    conn.commit()
    conn.close()

def add_user_to_db(user_id, first_name):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("INSERT OR IGNORE INTO users (user_id, first_name) VALUES (?, ?)", (user_id, first_name))
    cursor.execute("UPDATE users SET last_seen = CURRENT_TIMESTAMP WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()

def get_all_users_from_db():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT user_id, first_name FROM users")
    users = cursor.fetchall()
    conn.close()
    return users

def add_fav_to_db(user_id, username):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    try:
        cursor.execute("INSERT INTO favorites (user_id, username) VALUES (?, ?)", (user_id, username))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False
    finally:
        conn.close()

def get_favs_from_db(user_id):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT username FROM favorites WHERE user_id = ?", (user_id,))
    favs = [row[0] for row in cursor.fetchall()]
    conn.close()
    return favs

def clear_favs_from_db(user_id):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM favorites WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()

def process_referral_in_db(referrer_id, referred_id):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    try:
        cursor.execute("INSERT INTO referrals (referrer_id, referred_id) VALUES (?, ?)", (referrer_id, referred_id))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False
    finally:
        conn.close()

def get_referral_stats():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("""SELECT referrer_id, COUNT(referred_id) as ref_count
                      FROM referrals GROUP BY referrer_id ORDER BY ref_count DESC""")
    stats = cursor.fetchall()
    conn.close()
    return stats

# === БРОНЬ ===
def reserve_nick(username, user_id):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    expire = time.time() + 300
    try:
        cursor.execute("INSERT OR REPLACE INTO reservations (username, user_id, expire_time) VALUES (?, ?, ?)", (username, user_id, expire))
        conn.commit()
        return True
    except Exception:
        return False
    finally:
        conn.close()

def is_nick_reserved(username):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT user_id, expire_time FROM reservations WHERE username = ?", (username,))
    row = cursor.fetchone()
    if row:
        if time.time() > row[1]:
            cursor.execute("DELETE FROM reservations WHERE username = ?", (username,))
            conn.commit()
            conn.close()
            return False
        conn.close()
        return True
    conn.close()
    return False

init_db()

# ==========================================
# АНТИФЛУД И СТОП-КРАН
# ==========================================
USER_COOLDOWNS = {}
STOP_SEARCH = {}
COOLDOWN_TIME = 3

def check_flood(user_id):
    now = time.time()
    if user_id in USER_COOLDOWNS:
        if now - USER_COOLDOWNS[user_id] < COOLDOWN_TIME:
            return True
    USER_COOLDOWNS[user_id] = now
    return False

# ==========================================
# УЛУЧШЕННАЯ ПРОВЕРКА ЮЗОВ
# ==========================================
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

def valid_username(u):
    """Telegram: 5-32 символа, латиница/цифры/_, начинается с буквы, не кончается на _."""
    return bool(re.fullmatch(r"[a-z][a-z0-9_]{4,31}", u)) and not u.endswith("_")

def check_telegram(username):
    """Возвращает: FREE / TAKEN / RESERVED / INVALID / UNKNOWN (ошибка сети)."""
    if not valid_username(username):
        return "INVALID"
    if is_nick_reserved(username):
        return "RESERVED"
    for _ in range(2):
        try:
            r = requests.get(f"https://t.me/{username}", headers=HEADERS, timeout=6)
            if r.status_code == 200:
                t = r.text
                if "tgme_page_title" in t or "tgme_page_photo" in t:
                    return "TAKEN"
                return "FREE"
        except requests.RequestException:
            pass
        time.sleep(0.5)
    return "UNKNOWN"

def on_fragment(username):
    """True - ник есть на Fragment, False - нет, None - не удалось проверить."""
    for _ in range(2):
        try:
            r = requests.get(f"https://fragment.com/username/{username}",
                             headers=HEADERS, timeout=8, allow_redirects=False)
            if r.status_code == 200:
                return True
            if r.status_code in (301, 302, 303, 307, 308, 404):
                return False
        except requests.RequestException:
            pass
        time.sleep(0.5)
    return None

def check_username(username):
    """FREE только если ник свободен в Telegram И его нет на Fragment."""
    tg = check_telegram(username)
    if tg != "FREE":
        return tg
    fr = on_fragment(username)
    if fr is True:
        return "FRAGMENT"
    if fr is None:
        return "UNKNOWN"
    return "FREE"

async def acheck(username):
    """Неблокирующая обёртка, чтобы бот не вис во время поиска."""
    return await asyncio.to_thread(check_username, username)

def check_fragment_status(username):
    try:
        url = f"https://api-namecatcher.rocketname.com/public/score/{username}?lang=ru"
        resp = requests.get(url, headers=HEADERS, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            if data.get('fair_price_ton'): return "FOR_SALE", data.get('fair_price_ton')
            if data.get('score'): return "ON_FRAGMENT", None
    except Exception: pass

    try:
        fr_url = f"https://fragment.com/username/{username}"
        fr_resp = requests.get(fr_url, headers=HEADERS, timeout=5, allow_redirects=False)
        if fr_resp.status_code == 200:
            fr_text = fr_resp.text.lower()
            if "for sale" in fr_text or "auction" in fr_text: return "FOR_SALE", None
            if "sold" in fr_text: return "SOLD", None
            return "ON_FRAGMENT", None
    except Exception: pass
    return "NOT_ON_FRAGMENT", None

def get_translation(word):
    try:
        url = f"https://api.mymemory.translated.net/get?q={word}&langpair=en|ru"
        resp = requests.get(url, timeout=5)
        data = resp.json()
        if data['responseStatus'] == 200: return data['responseData']['translatedText']
    except Exception: pass
    return "Не удалось перевести."

def gen_random(length):
    return ''.join(random.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(length))

# === НОВЫЙ ГЕНЕРАТОР "ПОЧТИ ОДИНАКОВЫХ" БУКВ ===
def gen_almost_same_letters():
    """Генерирует ники типа oooop, ababab, l1l1l, zzzzz."""
    base = random.choice("abcdefghijklmnopqrstuvwxyz")
    variant = random.randint(1, 4)

    if variant == 1:
        # Повтор одной буквы + другая на конце (например, ooooop)
        length = random.randint(4, 6)
        other = random.choice("abcdefghijklmnopqrstuvwxyz")
        return (base * length) + other
    elif variant == 2:
        # Чередование двух букв (например, ababab)
        base2 = random.choice("abcdefghijklmnopqrstuvwxyz")
        length = random.randint(2, 3) * 2
        return (base + base2) * (length // 2)
    elif variant == 3:
        # Leet-замены (например, o0o0o или l1l1l)
        leet_map = {'o': '0', 'l': '1', 'e': '3', 'a': '4', 's': '5', 't': '7'}
        if base in leet_map:
            length = random.randint(2, 3)
            return (base + leet_map[base]) * length
        else:
            return base * random.randint(5, 6)
    else:
        # Классический повтор (например, zzzzz)
        length = random.randint(5, 7)
        return base * length

def make_cool_username(base_word):
    variants = [base_word]
    for letter, num in {'a': '4', 'e': '3', 'i': '1', 'o': '0', 's': '5', 't': '7'}.items():
        if letter in base_word: variants.append(base_word.replace(letter, num, 1))
    variants.append(base_word + random.choice("xyz"))
    variants.append(base_word + str(random.randint(1, 9)))
    return random.choice(variants)

def generate_sniper_variants(base_word):
    base_word = base_word.lower().replace("@", "")
    variants = {base_word}
    for i in range(1, 10): variants.add(f"{base_word}{i}")
    for char in ['x', 'z', 'v', 'q']: variants.add(f"{base_word}{char}")
    leet_map = {'a': '4', 'e': '3', 'i': '1', 'o': '0', 's': '5', 't': '7'}
    for letter, num in leet_map.items():
        if letter in base_word:
            variants.add(base_word.replace(letter, num))
            variants.add(base_word.replace(letter, num, 1))
    for v in list(variants):
        if len(variants) > 50: break
        variants.add(f"{v}{random.randint(1, 9)}")
    return random.sample(list(variants), min(25, len(variants)))

async def is_subscribed(user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id=CHANNEL_ID, user_id=user_id)
        if member.status in ["member", "administrator", "creator"]: return True
    except Exception: pass
    return False

# ==========================================
# КЛАВИАТУРЫ
# ==========================================
def get_reply_menu(is_admin=False):
    keyboard = [
        [KeyboardButton(text="🔍 Поиск"), KeyboardButton(text="👤 Профиль"), KeyboardButton(text="⭐ Избранное")],
        [KeyboardButton(text="🏁 Рефералы"), KeyboardButton(text="🕵️ Охота")]
    ]
    if is_admin:
        keyboard.append([KeyboardButton(text="⚙️ Админ-панель")])
    return ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True)

def get_search_menu():
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="🧠 ИИ-поиск", callback_data="ai_start"),
                InlineKeyboardButton(text="🎯 Снайпер", callback_data="sniper_start"))
    builder.row(InlineKeyboardButton(text="🎲 5 Букв", callback_data="f_5_rand"),
                InlineKeyboardButton(text="🔥 6 Букв", callback_data="f_6_word"),
                InlineKeyboardButton(text="🎰 Рандом 6", callback_data="f_6_rand"))
    builder.row(InlineKeyboardButton(text="📖 Поиск слов", callback_data="f_boost"),
                InlineKeyboardButton(text="🔍 Детектор", callback_data="check_start"))
    # ОБНОВЛЕННАЯ КНОПКА
    builder.row(InlineKeyboardButton(text="🔠 Похожие буквы", callback_data="f_same_letters"))
    builder.row(InlineKeyboardButton(text="🔙 В меню", callback_data="back_to_menu"))
    return builder.as_markup()

def get_main_menu():
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="🔍 Начать поиск ников", callback_data="open_search"))
    builder.row(InlineKeyboardButton(text="👤 Профиль", callback_data="my_profile"),
                InlineKeyboardButton(text="⭐ Избранное", callback_data="my_favs"))
    builder.row(InlineKeyboardButton(text="🏁 Гонка Рефералов", callback_data="giveaway_info"))
    builder.row(InlineKeyboardButton(text="🕵️ Охота", callback_data="hunt_check"))
    return builder.as_markup()

def get_sub_menu():
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="📢 Подписаться", url=CHANNEL_LINK))
    builder.row(InlineKeyboardButton(text="✅ Я подписался!", callback_data="check_sub"))
    return builder.as_markup()

def get_action_kb(username):
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="❤️ В избранное", callback_data=f"fav_{username}"),
                InlineKeyboardButton(text="⏳ Бронь", callback_data=f"reserve_{username}"))
    builder.row(InlineKeyboardButton(text="🎁 Подарить", callback_data=f"gift_{username}"),
                InlineKeyboardButton(text="📖 Перевод", callback_data=f"trans_{username}"))
    builder.row(InlineKeyboardButton(text="🛑 СТОП", callback_data="stop_search"))
    return builder.as_markup()

# ==========================================
# ХЕНДЛЕРЫ
# ==========================================
@router.message(CommandStart())
async def start_handler(message: Message, command: CommandObject = None):
    user_id = message.from_user.id
    first_name = message.from_user.first_name or f"User_{user_id}"
    is_admin = (user_id == SECRET_ADMIN_ID)
    add_user_to_db(user_id, first_name)

    if not await is_subscribed(user_id):
        await message.answer("🛑 <b>Доступ закрыт!</b>\n\nПодпишись на канал.", reply_markup=get_sub_menu(), parse_mode="HTML")
        return

    if command and command.args:
        try:
            referrer_id = int(command.args)
            if referrer_id != user_id:
                if process_referral_in_db(referrer_id, user_id):
                    try: await bot.send_message(referrer_id, f"🎉 По твоей ссылке зашел новый друг! Тебе начислено +10 баллов.")
                    except: pass
        except ValueError: pass

    text = "🚀 <b>Добро пожаловать в UwasiSearch!</b>\n\n👇 Жми «Поиск» или выбирай действие на клавиатуре:"
    await message.answer(text, reply_markup=get_reply_menu(is_admin), parse_mode="HTML")
    await message.answer("Главное меню:", reply_markup=get_main_menu())

# === ОБРАБОТКА НИЖНЕЙ КЛАВИАТУРЫ ===
@router.message(F.text == "🔍 Поиск")
async def reply_search_handler(message: Message):
    await message.answer("👇 Выбери режим поиска:", reply_markup=get_search_menu())

@router.message(F.text == "🕵️ Охота")
async def reply_hunt_handler(message: Message):
    await hunt_check_handler_logic(message, message.from_user.id)

@router.message(F.text == "👤 Профиль")
async def reply_profile_handler(message: Message):
    user_id = message.from_user.id
    stats = get_referral_stats()
    my_count = 0
    place = "Не в топе"
    for i, (uid, count) in enumerate(stats, 1):
        if uid == user_id:
            my_count = count
            place = f"{i} место"
            break
    ref_link = await create_start_link(bot, str(user_id))
    text = (f"👤 <b>Твой профиль:</b>\n\n👥 Друзей: {my_count}\n💎 Баллов: {my_count * 10}\n🥇 Место: {place}\n\n🔗 <b>Твоя реф. ссылка:</b>\n<code>{ref_link}</code>")
    await message.answer(text, parse_mode="HTML", disable_web_page_preview=True)

@router.message(F.text == "⭐ Избранное")
async def reply_favs_handler(message: Message):
    user_id = message.from_user.id
    favs = get_favs_from_db(user_id)
    if not favs:
        await message.answer("У тебя пока нет избранных ников.")
    else:
        text = "⭐ <b>Твои избранные ники:</b>\n\n" + "\n".join([f"• @{f}" for f in favs])
        builder = InlineKeyboardBuilder()
        builder.row(InlineKeyboardButton(text="🗑 Очистить всё", callback_data="clear_all_favs"))
        await message.answer(text, reply_markup=builder.as_markup(), parse_mode="HTML")

# === ОЧИСТКА ИЗБРАННОГО ===
@router.callback_query(F.data == "clear_all_favs")
async def clear_all_favs_handler(call: CallbackQuery):
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="✅ Да, удалить всё", callback_data="confirm_clear_favs"))
    builder.row(InlineKeyboardButton(text="❌ Отмена", callback_data="back_to_menu"))
    await call.message.edit_text("⚠️ <b>Ты уверен, что хочешь удалить ВСЕ избранные ники?</b>", reply_markup=builder.as_markup(), parse_mode="HTML")

@router.callback_query(F.data == "confirm_clear_favs")
async def confirm_clear_favs_handler(call: CallbackQuery):
    clear_favs_from_db(call.from_user.id)
    await call.message.edit_text("✅ <b>Избранное полностью очищено!</b>", parse_mode="HTML")

@router.message(F.text == "🏁 Рефералы")
async def reply_giveaway_handler(message: Message):
    await giveaway_info_logic(message)

@router.message(F.text == "⚙️ Админ-панель")
async def reply_admin_handler(message: Message):
    if message.from_user.id != SECRET_ADMIN_ID: return
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="👥 Список юзеров", callback_data="admin_users"))
    builder.row(InlineKeyboardButton(text="🏁 Статистика Рефералов", callback_data="admin_stats"))
    await message.answer("⚙️ <b>Админ-панель:</b>", reply_markup=builder.as_markup(), parse_mode="HTML")

@router.callback_query(F.data == "admin_users")
async def admin_users_handler(call: CallbackQuery):
    if call.from_user.id != SECRET_ADMIN_ID: return
    users = get_all_users_from_db()
    text = f"👥 <b>Всего юзеров:</b> {len(users)}\n\nПоследние 20:\n"
    for uid, name in users[-20:]: text += f"• {name} (<code>{uid}</code>)\n"
    await call.message.answer(text, parse_mode="HTML")

@router.callback_query(F.data == "admin_stats")
async def admin_stats_handler(call: CallbackQuery):
    if call.from_user.id != SECRET_ADMIN_ID: return
    stats = get_referral_stats()
    text = "🏁 <b>Общая статистика рефералов:</b>\n\n"
    if not stats: text += "Пока пусто."
    else:
        for i, (uid, count) in enumerate(stats[:10], 1): text += f"{i}. ID {uid} — {count} друзей\n"
    await call.message.answer(text, parse_mode="HTML")

async def giveaway_info_logic(message: Message):
    stats = get_referral_stats()
    text = ("🏁 <b>ГОНКА РЕФЕРАЛОВ (350 STARS)!</b>\n\n🔥 За каждого друга +10 баллов!\n\n"
            f"📩 <b>Победителю писать:</b> {ADMIN_USERNAME}\n\n👇 <b>Таблица лидеров:</b>\n")
    if not stats: text += "Пока нет ни одного участника. Стань первым!"
    else:
        for i, (uid, count) in enumerate(stats[:10], 1):
            medal = "🥇" if i == 1 else "🥈" if i == 2 else "🥉" if i == 3 else "🔹"
            text += f"{medal} {i}. ID {uid} — <b>{count * 10}</b> баллов ({count} друзей)\n"
    await message.answer(text, parse_mode="HTML")

@router.callback_query(F.data == "giveaway_info")
async def giveaway_info_cb(call: CallbackQuery):
    await giveaway_info_logic(call.message)

async def hunt_check_handler_logic(message: Message, user_id: int):
    favs = get_favs_from_db(user_id)
    if not favs:
        await message.answer("У тебя пусто в избранном. Сначала добавь ники для охоты!")
        return
    await message.answer("🕵️ <i>Начинаю охоту за твоими избранными никами...</i>", parse_mode="HTML")
    found = []
    for nick in favs:
        if await acheck(nick) == "FREE":
            found.append(nick)
    if found:
        text = "🎉 <b>УРА! Твои ники освободились:</b>\n\n"
        for f in found:
            text += f"✅ <b>@{f}</b> — СВОБОДЕН!\n👉 https://t.me/{f}\n\n"
        await message.answer(text, parse_mode="HTML")
    else:
        await message.answer("😔 Пока все твои ники заняты. Попробуй позже.")

@router.callback_query(F.data == "hunt_check")
async def hunt_check_cb(call: CallbackQuery):
    await call.answer()
    await hunt_check_handler_logic(call.message, call.from_user.id)

@router.callback_query(F.data.startswith("gift_"))
async def gift_handler(call: CallbackQuery):
    username = call.data.split("_", 1)[1]
    user_id = call.from_user.id
    ref_link = await create_start_link(bot, str(user_id))
    text = (f"🎁 <b>Подари ник @{username} другу!</b>\n\nСкопируй ссылку и отправь другу. Когда он зайдет и заберет ник, ты получишь +10 баллов!\n\n<code>{ref_link}</code>\n\n👇 <b>Жми, чтобы поделиться:</b>")
    share_url = f"https://t.me/share/url?url={ref_link}&text=Держи свободный ник @{username}! Забирай быстрее: https://t.me/{username}"
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="📤 Поделиться", url=share_url))
    await call.message.answer(text, reply_markup=builder.as_markup(), parse_mode="HTML")

@router.callback_query(F.data.startswith("reserve_"))
async def reserve_handler(call: CallbackQuery):
    username = call.data.split("_", 1)[1]
    user_id = call.from_user.id
    if reserve_nick(username, user_id):
        await call.answer(f"✅ Ник @{username} забронирован за тобой на 5 минут!", show_alert=True)
    else:
        await call.answer("❌ Ошибка бронирования. Попробуй позже.", show_alert=True)

@router.callback_query(F.data == "stop_search")
async def stop_search_handler(call: CallbackQuery):
    STOP_SEARCH[call.from_user.id] = True
    await call.answer("🛑 Останавливаю поиск...", show_alert=True)

@router.callback_query(F.data == "ai_start")
async def ai_start(call: CallbackQuery, state: FSMContext):
    if check_flood(call.from_user.id):
        await call.answer("Ле бля машина куда разогналась епта не так быстро", show_alert=True)
        return
    await state.set_state(AIState.waiting_for_ai_prompt)
    await call.message.answer("🧠 <b>ИИ-Генератор активирован!</b>\n\nНапиши тему (например: <i>«крипта, неон, космос»</i>):", parse_mode="HTML")

@router.message(AIState.waiting_for_ai_prompt)
async def ai_process(message: Message, state: FSMContext):
    if check_flood(message.from_user.id):
        await message.answer("Ле бля машина куда разогналась епта не так быстро")
        return
    await state.clear()
    prompt = message.text
    msg = await message.answer("🧠 <i>ИИ думает...</i>", parse_mode="HTML")
    headers = {"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json"}
    data = {
        "model": "openrouter/free",
        "messages": [
            {"role": "system", "content": "Ты креативный помощник. Придумай 10 коротких ников для Telegram на английском (только буквы, без цифр, длина от 5 до 10 букв). Ответь просто списком через запятую."},
            {"role": "user", "content": prompt}
        ]
    }
    try:
        response = await asyncio.to_thread(requests.post, OPENROUTER_URL, headers=headers, json=data, timeout=30)
        if response.status_code != 200:
            await msg.edit_text(f"❌ Ошибка API ({response.status_code})")
            return
        raw_content = response.json()['choices'][0]['message']['content']
        words = [w.strip().lower() for w in raw_content.replace("\n", ",").split(",") if w.strip()]
        await msg.edit_text("🔍 <i>Проверяю ники на свободу...</i>", parse_mode="HTML")
        free_nicks = []
        for w in words:
            clean = ''.join(e for e in w if e.isalnum())
            if len(clean) >= 5 and await acheck(clean) == "FREE":
                free_nicks.append(clean)
                if len(free_nicks) >= 5: break
        if not free_nicks:
            await msg.edit_text("😔 Все ники заняты. Попробуй другую тему.")
            return
        text = "🧠 <b>ИИ нашел свободные ники:</b>\n\n"
        for w in free_nicks: text += f"✅ <b>@{w}</b>\n"
        builder = InlineKeyboardBuilder()
        for w in free_nicks:
            builder.row(InlineKeyboardButton(text=f"❤️ @{w}", callback_data=f"fav_{w}"),
                        InlineKeyboardButton(text=f"⏳ Бронь", callback_data=f"reserve_{w}"))
        builder.row(InlineKeyboardButton(text="🔙 В меню", callback_data="back_to_menu"))
        await msg.edit_text(text, reply_markup=builder.as_markup(), parse_mode="HTML")
    except Exception as e:
        await msg.edit_text(f"❌ Ошибка: {str(e)}")

@router.callback_query(F.data.startswith("f_"))
async def find_handler(call: CallbackQuery):
    if check_flood(call.from_user.id):
        await call.answer("Ле бля машина куда разогналась епта не так быстро", show_alert=True)
        return
    if not await is_subscribed(call.from_user.id):
        await call.message.answer("Сначала подпишись на канал!", reply_markup=get_sub_menu())
        return

    await call.answer("Начинаю поиск...")
    data = call.data.split("_")
    user_id = call.from_user.id
    STOP_SEARCH[user_id] = False

    if data[1] == "boost":
        mode, length, check_count = "boost", 0, 25
        await call.message.edit_text("📖 <b>Поиск слов...</b>", parse_mode="HTML")
    elif data[1] == "same" and data[2] == "letters":
        mode, length, check_count = "same_letters", 0, 25
        await call.message.edit_text("🔠 <b>Ищу ники из похожих букв...</b>", parse_mode="HTML")
    else:
        length, mode, check_count = int(data[1]), data[2], 25
        await call.message.edit_text(f"🔍 <b>Сканирую...</b>", parse_mode="HTML")

    found_count = 0
    for _ in range(check_count):
        if STOP_SEARCH.get(user_id, False):
            await call.message.answer("🛑 Поиск остановлен.", parse_mode="HTML")
            break
        if mode == "rand": username = gen_random(length)
        elif mode == "word": username = make_cool_username(random.choice(ALL_WORDS))[:6]
        elif mode == "boost":
            candidates = [w for w in ALL_WORDS if 5 <= len(w) <= 10 and w.isalpha()]
            if not candidates: candidates = ALL_WORDS
            username = make_cool_username(random.choice(candidates))[:10]
        elif mode == "same_letters":
            username = gen_almost_same_letters() # ИСПОЛЬЗУЕМ НОВУЮ ФУНКЦИЮ

        if await acheck(username) == "FREE":
            found_count += 1
            await call.message.answer(f"✅ <b>@{username}</b> — СВОБОДЕН!\n👉 https://t.me/{username}", reply_markup=get_action_kb(username), parse_mode="HTML")
            await asyncio.sleep(1)
        await asyncio.sleep(0.4)

    if found_count == 0 and not STOP_SEARCH.get(user_id, False):
        await call.message.answer("😔 <b>Ничего не нашёл.</b>", parse_mode="HTML")
    await call.message.answer("Выбери режим:", reply_markup=get_search_menu())

@router.message(SniperState.waiting_for_word)
async def sniper_process(message: Message, state: FSMContext):
    if check_flood(message.from_user.id):
        await message.answer("Ле бля машина куда разогналась епта не так быстро")
        return
    await state.clear()
    word = message.text.strip().lower().replace("@", "")
    if len(word) < 4 or len(word) > 12:
        await message.answer("❌ Напиши слово от 4 до 12 букв.")
        return
    user_id = message.from_user.id
    STOP_SEARCH[user_id] = False
    await message.answer(f"🔍 <b>Снайпер сканирует:</b> {word}...", parse_mode="HTML")
    variants = generate_sniper_variants(word)
    found_count = 0

    for username in variants:
        if STOP_SEARCH.get(user_id, False):
            await message.answer("🛑 Поиск остановлен.", parse_mode="HTML")
            break
        if await acheck(username) == "FREE":
            found_count += 1
            await message.answer(f"✅ <b>@{username}</b> — СВОБОДЕН!\n👉 https://t.me/{username}", reply_markup=get_action_kb(username), parse_mode="HTML")
            await asyncio.sleep(1)
        await asyncio.sleep(0.3)

    if found_count == 0 and not STOP_SEARCH.get(user_id, False):
        await message.answer(f"😔 <b>По слову {word} ничего нет.</b>", parse_mode="HTML")
    await message.answer("Выбери режим:", reply_markup=get_main_menu())

@router.callback_query(F.data.startswith("fav_"))
async def add_fav(call: CallbackQuery):
    username = call.data.split("_", 1)[1]
    if add_fav_to_db(call.from_user.id, username):
        await call.answer("✅ Добавлено в избранное!", show_alert=True)
    else:
        await call.answer("Уже в избранном.", show_alert=True)

@router.callback_query(F.data.startswith("trans_"))
async def translate_handler(call: CallbackQuery):
    word = call.data.split("_", 1)[1]
    await call.answer("Перевожу...")
    translation = await asyncio.to_thread(get_translation, word)
    text = f"📖 <b>Что значит @{word}?</b>\n\n🇬🇧 <b>{word}</b>\n🇷🇺 <b>{translation}</b>"
    await call.message.answer(text, parse_mode="HTML")

@router.callback_query(F.data == "sniper_start")
async def sniper_start(call: CallbackQuery, state: FSMContext):
    if check_flood(call.from_user.id):
        await call.answer("Ле бля машина куда разогналась епта не так быстро", show_alert=True)
        return
    await state.set_state(SniperState.waiting_for_word)
    await call.message.answer("🎯 <b>Снайпер активирован!</b>\n\nНапиши слово:", parse_mode="HTML")

@router.callback_query(F.data == "check_start")
async def check_start(call: CallbackQuery, state: FSMContext):
    if check_flood(call.from_user.id):
        await call.answer("Ле бля машина куда разогналась епта не так быстро", show_alert=True)
        return
    await state.set_state(CheckState.waiting_for_check)
    await call.message.answer("🔍 <b>Ник-Детектор активирован!</b>\n\nНапиши ник:", parse_mode="HTML")

@router.message(CheckState.waiting_for_check)
async def check_process(message: Message, state: FSMContext):
    if check_flood(message.from_user.id):
        await message.answer("Ле бля машина куда разогналась епта не так быстро")
        return
    await state.clear()
    word = message.text.strip().lower().replace("@", "")
    if not valid_username(word):
        await message.answer("❌ Ник должен быть 5–32 символа: латиница, цифры, _, начинаться с буквы.")
        return

    tg_status = await asyncio.to_thread(check_telegram, word)
    frag_status, price = await asyncio.to_thread(check_fragment_status, word)

    if tg_status == "FREE": status_text = "✅ <b>СВОБОДЕН</b>"
    elif tg_status == "RESERVED": status_text = "⏳ <b>ЗАБРОНИРОВАН</b>"
    elif tg_status == "UNKNOWN": status_text = "⚠️ <b>Не удалось проверить</b>"
    else: status_text = "❌ <b>ЗАНЯТ</b>"

    frag_text = "❌ <b>Нет на Fragment</b>"
    if frag_status == "FOR_SALE": frag_text = "💰 <b>Продается</b>" + (f" (~{price} TON)" if price else "")
    elif frag_status == "SOLD": frag_text = "🔒 <b>Продан на Fragment</b>"
    elif frag_status == "ON_FRAGMENT": frag_text = "💎 <b>Есть на Fragment</b>"

    really_free = tg_status == "FREE" and frag_status == "NOT_ON_FRAGMENT"
    text = f"🕵️ <b>Досье на @{word}:</b>\n\n📱 <b>TG:</b> {status_text}\n💎 <b>Fragment:</b> {frag_text}"
    await message.answer(text, reply_markup=get_action_kb(word) if really_free else None, parse_mode="HTML")
    await message.answer("Выбери режим:", reply_markup=get_main_menu())

@router.callback_query(F.data == "open_search")
async def open_search_cb(call: CallbackQuery):
    await call.message.edit_text("👇 Выбери режим поиска:", reply_markup=get_search_menu())

@router.callback_query(F.data == "back_to_menu")
async def back_to_menu_handler(call: CallbackQuery):
    await call.message.edit_text("👇 Главное меню:", reply_markup=get_main_menu())

@router.callback_query(F.data == "check_sub")
async def check_sub_handler(call: CallbackQuery):
    if await is_subscribed(call.from_user.id):
        await call.message.edit_text("✅ <b>Подписка подтверждена!</b>\n\nНажми /start чтобы начать.", parse_mode="HTML")
    else:
        await call.answer("❌ Бот не видит тебя в канале!", show_alert=True)

async def main():
    Thread(target=run_fake_server, daemon=True).start()
    print("БОТ ЗАПУЩЕН! (строгая проверка: Telegram + Fragment, поиск похожих букв)")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
