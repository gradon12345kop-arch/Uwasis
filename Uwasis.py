import asyncio
import html
import os
import random
import re
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BotCommand, CallbackQuery, InlineKeyboardButton,
                           KeyboardButton, MenuButtonCommands, Message,
                           ReplyKeyboardMarkup)
from aiogram.utils.deep_linking import create_start_link
from aiogram.utils.keyboard import InlineKeyboardBuilder

try:
    from english_words import get_english_words_set
    ALL_WORDS = [w for w in get_english_words_set(["web2"], lower=True) if w.isalpha() and 5 <= len(w) <= 8]
    if not ALL_WORDS:
        raise ValueError("empty")
except Exception:
    ALL_WORDS = ["brave", "pizza", "trade", "magic", "queen", "vibes", "crazy", "coffee", "dragon", "falcon"]

# ==========================================
# ТВОИ ДАННЫЕ
# ==========================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "8505647675:AAEzw6ymrZ-Qota90XyEVtsxxqNt8jTojvw")
CHANNEL_ID = os.getenv("CHANNEL_ID", "-1003989058908")
CHANNEL_LINK = "https://t.me/CryptoUwasi"
ADMIN_USERNAME = "@probeable"
SECRET_ADMIN_ID = 8427196137

FLOOD_TEXT = "Ле бля машина куда разогналась епта не так быстро"

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)

HTTP = None  # aiohttp.ClientSession, создаётся в main()


# ==========================================
# ВЕБ-СЕРВЕР ДЛЯ ХОСТИНГА
# ==========================================
class WebServer(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is alive!")

    def log_message(self, format, *args):
        return


def run_fake_server():
    port = int(os.getenv("PORT", 8080))
    HTTPServer(("0.0.0.0", port), WebServer).serve_forever()


# ==========================================
# СОСТОЯНИЯ
# ==========================================
class SniperState(StatesGroup):
    waiting_for_word = State()


class CheckState(StatesGroup):
    waiting_for_check = State()


# ==========================================
# БАЗА ДАННЫХ
# ==========================================
DB_NAME = "bot_database.db"


def get_conn():
    return sqlite3.connect(DB_NAME, timeout=10)


def init_db():
    with get_conn() as conn:
        c = conn.cursor()
        c.execute("""CREATE TABLE IF NOT EXISTS users (
                        user_id INTEGER PRIMARY KEY, first_name TEXT,
                        last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        c.execute("""CREATE TABLE IF NOT EXISTS favorites (
                        user_id INTEGER, username TEXT, PRIMARY KEY (user_id, username))""")
        c.execute("""CREATE TABLE IF NOT EXISTS referrals (
                        referrer_id INTEGER, referred_id INTEGER PRIMARY KEY)""")
        c.execute("""CREATE TABLE IF NOT EXISTS reservations (
                        username TEXT PRIMARY KEY, user_id INTEGER, expire_time REAL)""")
        conn.commit()


def add_user_to_db(user_id, first_name):
    with get_conn() as conn:
        c = conn.cursor()
        c.execute("INSERT OR IGNORE INTO users (user_id, first_name) VALUES (?, ?)", (user_id, first_name))
        c.execute("UPDATE users SET first_name = ?, last_seen = CURRENT_TIMESTAMP WHERE user_id = ?", (first_name, user_id))
        conn.commit()


def get_all_users_from_db():
    with get_conn() as conn:
        return conn.execute("SELECT user_id, first_name FROM users").fetchall()


def add_fav_to_db(user_id, username):
    with get_conn() as conn:
        try:
            conn.execute("INSERT INTO favorites (user_id, username) VALUES (?, ?)", (user_id, username))
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False


def get_favs_from_db(user_id):
    with get_conn() as conn:
        return [r[0] for r in conn.execute("SELECT username FROM favorites WHERE user_id = ?", (user_id,))]


def clear_favs_from_db(user_id):
    with get_conn() as conn:
        conn.execute("DELETE FROM favorites WHERE user_id = ?", (user_id,))
        conn.commit()


def process_referral_in_db(referrer_id, referred_id):
    with get_conn() as conn:
        try:
            conn.execute("INSERT INTO referrals (referrer_id, referred_id) VALUES (?, ?)", (referrer_id, referred_id))
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False


def get_referral_stats():
    """[(user_id, count, name)] по убыванию."""
    with get_conn() as conn:
        return conn.execute("""SELECT r.referrer_id, COUNT(r.referred_id) AS cnt,
                                      COALESCE(u.first_name, 'ID ' || r.referrer_id)
                               FROM referrals r LEFT JOIN users u ON u.user_id = r.referrer_id
                               GROUP BY r.referrer_id ORDER BY cnt DESC""").fetchall()


def reserve_nick(username, user_id):
    try:
        with get_conn() as conn:
            conn.execute("INSERT OR REPLACE INTO reservations (username, user_id, expire_time) VALUES (?, ?, ?)",
                         (username, user_id, time.time() + 300))
            conn.commit()
        return True
    except Exception:
        return False


def is_nick_reserved(username):
    with get_conn() as conn:
        row = conn.execute("SELECT expire_time FROM reservations WHERE username = ?", (username,)).fetchone()
        if not row:
            return False
        if time.time() > row[0]:
            conn.execute("DELETE FROM reservations WHERE username = ?", (username,))
            conn.commit()
            return False
        return True


init_db()

# ==========================================
# ЗАЩИТА ОТ ФЛУДА / СОСТОЯНИЕ ПОИСКА
# ==========================================
USER_COOLDOWNS = {}
COOLDOWN_TIME = 1.5
STOP = {}
ACTIVE = set()
PENDING_REF = {}


def check_flood(user_id):
    now = time.time()
    if user_id in USER_COOLDOWNS and now - USER_COOLDOWNS[user_id] < COOLDOWN_TIME:
        return True
    USER_COOLDOWNS[user_id] = now
    return False


# ==========================================
# ПРОВЕРКА ЮЗОВ (быстрая, асинхронная)
# ==========================================
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}
WEB_SEM = asyncio.Semaphore(40)
CONCURRENCY = 30          # сколько ников проверяется одновременно в одном поиске
MAX_SEARCH_TIME = 100     # секунд на один поиск
CACHE = {}                # username -> (status, ts)
CACHE_TTL_TAKEN = 1800
CACHE_TTL_FREE = 60
REDIRECTS = (301, 302, 303, 307, 308)


def valid_username(u):
    """Telegram: 5-32 символа, латиница/цифры/_, начинается с буквы, не кончается на _."""
    if not re.fullmatch(r"[a-z][a-z0-9_]{4,31}", u) or u.endswith("_") or "__" in u:
        return False
    # на "bot" заканчиваются только боты, "telegram" в нике зарезервирован
    return not u.endswith("bot") and "telegram" not in u


async def tg_web(u, domain="t.me"):
    """FREE / TAKEN / UNKNOWN. FREE ставится только если страница опознана как шаблон
    свободного юза. Ошибки, лимиты, странные страницы -> UNKNOWN (ник не выдаётся)."""
    async with WEB_SEM:
        for _ in range(2):
            try:
                async with HTTP.get(f"https://{domain}/{u}", allow_redirects=False) as r:
                    if r.status == 429:
                        await asyncio.sleep(1.2)
                        continue
                    if r.status != 200:
                        return "UNKNOWN"
                    low = (await r.text()).lower()
                    if "tgme_page_title" in low or "tgme_page_photo" in low:
                        return "TAKEN"
                    if ("you can contact" in low or "if you have telegram" in low) and u in low:
                        return "FREE"
                    return "UNKNOWN"
            except (aiohttp.ClientError, asyncio.TimeoutError):
                await asyncio.sleep(0.2)
    return "UNKNOWN"


async def on_fragment(u):
    """True - ник есть на Fragment (аукцион/продажа/продан), False - нет, None - ошибка."""
    async with WEB_SEM:
        for _ in range(2):
            try:
                async with HTTP.get(f"https://fragment.com/username/{u}", allow_redirects=False) as r:
                    if r.status == 200:
                        return True
                    if r.status in REDIRECTS or r.status == 404:
                        return False
                    if r.status == 429:
                        await asyncio.sleep(1.0)
            except (aiohttp.ClientError, asyncio.TimeoutError):
                await asyncio.sleep(0.2)
    return None


async def _check_uncached(u):
    # шаг 1: t.me
    web = await tg_web(u)
    if web != "FREE":
        return "TAKEN" if web == "TAKEN" else "UNKNOWN"
    # шаг 2: Fragment (продаётся / аукцион / продан -> не выдаём)
    fr = await on_fragment(u)
    if fr is True:
        return "FRAGMENT"
    if fr is None:
        return "UNKNOWN"
    # шаг 3: независимое подтверждение через второй домен (отсекает глюки и лимиты)
    web2 = await tg_web(u, "telegram.me")
    if web2 == "UNKNOWN":
        await asyncio.sleep(0.7)
        web2 = await tg_web(u)
    if web2 != "FREE":
        return "TAKEN" if web2 == "TAKEN" else "UNKNOWN"
    return "FREE_WEB"


async def check_username(u):
    """FREE_WEB — можно брать. Всё остальное — нет."""
    if not valid_username(u):
        return "INVALID"
    if is_nick_reserved(u):
        return "RESERVED"
    now = time.time()
    c = CACHE.get(u)
    if c:
        ttl = CACHE_TTL_FREE if c[0].startswith("FREE") else CACHE_TTL_TAKEN
        if now - c[1] < ttl:
            return c[0]
    st = await _check_uncached(u)
    if st != "UNKNOWN":
        if len(CACHE) > 30000:
            CACHE.clear()
        CACHE[u] = (st, now)
    return st


def is_free(status):
    return status.startswith("FREE")


# ==========================================
# ГЕНЕРАТОРЫ
# ==========================================
CONS = "bdfgklmnprstvzh"
VOW = "aeiou"


def gen_random(n):
    return "".join(random.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(n))


def gen_pretty(n):
    patterns = {5: ["cvcvc", "cvccv", "ccvcv"], 6: ["cvcvcv", "cvccvc", "cvcvcc"]}[n]
    return "".join(random.choice(CONS if ch == "c" else VOW) for ch in random.choice(patterns))


def gen_word():
    w = random.choice(ALL_WORDS)
    r = random.random()
    if r < 0.55:
        return w
    if r < 0.75:
        return w + random.choice("xzqvk")
    if r < 0.9:
        return w + str(random.randint(1, 99))
    leet = {"a": "4", "e": "3", "i": "1", "o": "0", "s": "5"}
    for k, v in leet.items():
        if k in w:
            return w.replace(k, v, 1)
    return w


def sniper_variants(base):
    base = base.lower().replace("@", "")
    out = [base]
    out += [f"{base}{i}" for i in range(1, 10)] + [f"{base}{x}" for x in ("77", "99", "007", "01", "21")]
    out += [f"{base}{s}" for s in ("x", "z", "v", "q", "go", "hq", "io", "app", "pro", "ton")]
    out += [f"{p}{base}" for p in ("the", "get", "my", "its", "real", "mr")]
    out.append(base + base[-1])
    leet = {"a": "4", "e": "3", "i": "1", "o": "0", "s": "5", "t": "7"}
    for k, v in leet.items():
        if k in base:
            out += [base.replace(k, v, 1), base.replace(k, v)]
    return [v for v in dict.fromkeys(out) if valid_username(v)][:120]


MODES = {
    "pretty5": ("💎 Красивые 5 букв", lambda: gen_pretty(5), 8, 700),
    "pretty6": ("💎 Красивые 6 букв", lambda: gen_pretty(6), 8, 700),
    "words": ("📖 Поиск слов", gen_word, 8, 700),
    "rand5": ("🎲 Рандом 5", lambda: gen_random(5), 8, 900),
    "rand6": ("🎲 Рандом 6", lambda: gen_random(6), 8, 900),
}


# ==========================================
# КЛАВИАТУРЫ (всё inline — прилипает к сообщению, ничего снизу не висит)
# ==========================================
def kb_main(is_admin=False):
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="🔎 Найти свободный юз", callback_data="nav:search"))
    b.row(InlineKeyboardButton(text="🕵️ Детектор", callback_data="nav:detector"),
          InlineKeyboardButton(text="⭐ Избранное", callback_data="nav:favs"))
    b.row(InlineKeyboardButton(text="🏆 Рефералы", callback_data="nav:ref"),
          InlineKeyboardButton(text="👤 Профиль", callback_data="nav:profile"))
    b.row(InlineKeyboardButton(text="ℹ️ Как это работает", callback_data="nav:help"))
    if is_admin:
        b.row(InlineKeyboardButton(text="⚙️ Админ-панель", callback_data="nav:admin"))
    return b.as_markup()


def kb_search():
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="💎 Красивые 5", callback_data="s:pretty5"),
          InlineKeyboardButton(text="💎 Красивые 6", callback_data="s:pretty6"))
    b.row(InlineKeyboardButton(text="📖 Поиск слов", callback_data="s:words"),
          InlineKeyboardButton(text="🎯 Снайпер", callback_data="sniper_start"))
    b.row(InlineKeyboardButton(text="🎲 Рандом 5", callback_data="s:rand5"),
          InlineKeyboardButton(text="🎲 Рандом 6", callback_data="s:rand6"))
    b.row(InlineKeyboardButton(text="🔙 Меню", callback_data="nav:main"))
    return b.as_markup()


def kb_back(extra=None):
    b = InlineKeyboardBuilder()
    if extra:
        for row in extra:
            b.row(*row)
    b.row(InlineKeyboardButton(text="🔙 Меню", callback_data="nav:main"))
    return b.as_markup()


def kb_sub():
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="📢 Подписаться", url=CHANNEL_LINK))
    b.row(InlineKeyboardButton(text="✅ Я подписался!", callback_data="check_sub"))
    return b.as_markup()


def kb_stop():
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="🛑 Остановить", callback_data="stop_search"))
    return b.as_markup()


def kb_reply():
    """Нижнее меню (как в обычных ботах), закреплено под полем ввода."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="🔎 Поиск"), KeyboardButton(text="👤 Профиль"), KeyboardButton(text="⭐ Избранное")],
                  [KeyboardButton(text="🏆 Рефералы"), KeyboardButton(text="🕵️ Детектор")]],
        resize_keyboard=True, is_persistent=True, input_field_placeholder="Выбери действие 👇")


def kb_results(found, running, again_cb=None):
    """Одна клавиатура на всю выдачу: строка на каждый ник [@ник][❤️][⏳][🎁]."""
    b = InlineKeyboardBuilder()
    for u in found:
        b.row(InlineKeyboardButton(text=f"@{u}", url=f"https://t.me/{u}"),
              InlineKeyboardButton(text="❤️", callback_data=f"fav_{u}"),
              InlineKeyboardButton(text="⏳", callback_data=f"reserve_{u}"),
              InlineKeyboardButton(text="🎁", callback_data=f"gift_{u}"))
    if running:
        b.row(InlineKeyboardButton(text="🛑 Остановить", callback_data="stop_search"))
    else:
        b.row(InlineKeyboardButton(text="🔁 Ещё раз", callback_data=again_cb or "nav:search"),
              InlineKeyboardButton(text="🔎 Режимы", callback_data="nav:search"))
        b.row(InlineKeyboardButton(text="🏠 Меню", callback_data="nav:main"))
    return b.as_markup()


def nick_link(username):
    """Кликабельный ник: тап открывает t.me/ник, зажатие — копирует."""
    return f'<a href="https://t.me/{username}">@{username}</a>'


# ==========================================
# ХЕЛПЕРЫ ИНТЕРФЕЙСА
# ==========================================
async def show(event, text, kb=None):
    """Callback -> редактируем то же сообщение (чистая навигация). Message -> новое."""
    if isinstance(event, CallbackQuery):
        try:
            await event.message.edit_text(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
        except TelegramBadRequest as e:
            if "not modified" in str(e).lower():
                return
            await event.message.answer(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
    else:
        await event.answer(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)


async def safe_edit(msg, text, kb=None):
    try:
        await msg.edit_text(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
    except TelegramBadRequest:
        pass


async def install_reply_kb(message: Message):
    """Ставит наше нижнее меню (заменяет старое, если оно осталось)."""
    try:
        await message.answer("🦅 <b>UwasiSearch</b> — меню внизу 👇", reply_markup=kb_reply(), parse_mode="HTML")
    except Exception:
        pass


async def is_subscribed(user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id=CHANNEL_ID, user_id=user_id)
        return member.status in ("member", "administrator", "creator")
    except Exception:
        return False


async def require_sub(call: CallbackQuery) -> bool:
    if await is_subscribed(call.from_user.id):
        return True
    await show(call, "🛑 <b>Доступ закрыт</b>\n\nПодпишись на канал, чтобы пользоваться ботом.", kb_sub())
    return False


def mode_line():
    return "🔍 Проверка: <b>двойная веб-проверка Telegram + Fragment</b>"


def main_text():
    return ("<b>🦅 UwasiSearch</b>\n"
            "<i>Свободные юзернеймы Telegram — быстро и без мусора.</i>\n\n"
            "━━━━━━━━━━━━━━\n"
            "✅ Без юзов, которые висят на Fragment\n"
            "⚡️ Параллельный поиск — результаты летят сразу\n"
            f"{mode_line()}\n"
            "━━━━━━━━━━━━━━\n\n"
            "Выбирай действие 👇")


def bar(done, total, width=10):
    f = int(width * done / max(total, 1))
    return "▰" * f + "▱" * (width - f)


def results_text(title, checked, total, found, target, secs, state="run"):
    head = {"run": f"<b>🔎 {title}</b>",
            "stop": f"<b>🛑 {title}</b> — остановлено",
            "done": f"<b>🏁 {title}</b> — готово"}[state]
    lines = [head, ""]
    if state == "run":
        lines.append(f"{bar(checked, total)}  <b>{checked}</b>/{total}   ⏱ {secs:.0f} c")
    else:
        lines.append(f"📊 Проверено: <b>{checked}</b>   ⏱ {secs:.0f} c")
    lines.append(f"✅ Найдено: <b>{len(found)}</b> из {target}")
    if found:
        lines.append("")
        lines.append("<i>@ник — открыть · ❤️ избранное · ⏳ бронь · 🎁 подарить</i>")
    elif state == "run":
        lines.append("\n<i>Свободные появятся здесь списком.</i>")
    else:
        lines.append("\n😔 Свободных не нашёл. Попробуй ещё раз — «Красивые» обычно дают больше.")
    return "\n".join(lines)


# ==========================================
# ДВИЖОК ПОИСКА
# ==========================================
async def run_search(msg: Message, user_id, title, gen, target, max_checks, again_cb):
    ACTIVE.add(user_id)
    STOP[user_id] = False
    status_msg = await msg.answer(results_text(title, 0, max_checks, [], target, 0),
                                  reply_markup=kb_results([], True), parse_mode="HTML")
    seen, found = set(), []
    checked = launched = 0
    exhausted = False
    pending = set()
    t0 = time.time()
    last_edit = 0.0

    async def worker(u):
        return u, await check_username(u)

    try:
        while not STOP.get(user_id) and len(found) < target and time.time() - t0 < MAX_SEARCH_TIME:
            while not exhausted and launched < max_checks and len(pending) < CONCURRENCY:
                u = None
                for _ in range(40):
                    c = gen()
                    if c is None:
                        exhausted = True
                        break
                    if c not in seen and valid_username(c):
                        seen.add(c)
                        u = c
                        break
                if u is None:
                    exhausted = True
                    break
                pending.add(asyncio.create_task(worker(u)))
                launched += 1
            if not pending:
                break
            done, pending = await asyncio.wait(pending, timeout=1.0, return_when=asyncio.FIRST_COMPLETED)
            new_found = False
            for d in done:
                checked += 1
                try:
                    u, st = d.result()
                except Exception:
                    continue
                if is_free(st) and len(found) < target:
                    found.append(u)
                    new_found = True
            now = time.time()
            if new_found or now - last_edit > 1.4:
                last_edit = now
                await safe_edit(status_msg, results_text(title, checked, max_checks, found, target, now - t0),
                                kb_results(found, True))
    finally:
        for p in pending:
            p.cancel()
        ACTIVE.discard(user_id)

    state = "stop" if STOP.get(user_id, False) else "done"
    await safe_edit(status_msg, results_text(title, checked, max_checks, found, target, time.time() - t0, state),
                    kb_results(found, False, again_cb))


# ==========================================
# ХЕНДЛЕРЫ: СТАРТ И НАВИГАЦИЯ
# ==========================================
async def apply_referral(referrer_id, user_id):
    if referrer_id and referrer_id != user_id and process_referral_in_db(referrer_id, user_id):
        try:
            await bot.send_message(referrer_id, "🎉 По твоей ссылке зашёл новый друг! Тебе начислено <b>+10 баллов</b>.", parse_mode="HTML")
        except Exception:
            pass


@router.message(CommandStart())
async def start_handler(message: Message, state: FSMContext, command: CommandObject = None):
    await state.clear()
    user_id = message.from_user.id
    add_user_to_db(user_id, message.from_user.first_name or f"User_{user_id}")

    referrer_id = None
    if command and command.args:
        try:
            referrer_id = int(command.args)
        except ValueError:
            pass

    await install_reply_kb(message)

    if not await is_subscribed(user_id):
        if referrer_id:
            PENDING_REF[user_id] = referrer_id
        await message.answer("🛑 <b>Доступ закрыт</b>\n\nПодпишись на канал, чтобы пользоваться ботом.",
                             reply_markup=kb_sub(), parse_mode="HTML")
        return

    await apply_referral(referrer_id, user_id)
    await message.answer(main_text(), reply_markup=kb_main(user_id == SECRET_ADMIN_ID), parse_mode="HTML")


@router.message(Command("menu"))
async def menu_cmd(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(main_text(), reply_markup=kb_main(message.from_user.id == SECRET_ADMIN_ID), parse_mode="HTML")


MENU_ACTIONS = {"Поиск": "search", "Детектор": "detector", "Избранное": "favs",
                "Рефералы": "ref", "Профиль": "profile", "Охота": "favs"}
NEW_LABELS = {"🔎 Поиск", "👤 Профиль", "⭐ Избранное", "🏆 Рефералы", "🕵️ Детектор"}


def menu_action(text):
    t = (text or "").strip()
    if not t or len(t) > 14:
        return None
    for key, act in MENU_ACTIONS.items():
        if t.endswith(key):
            return act
    return None


@router.message(F.text.func(lambda t: menu_action(t) is not None))
async def reply_menu_handler(message: Message, state: FSMContext):
    """Кнопки нижнего меню (и старые тоже). Идёт раньше состояний, поэтому сбрасывает их."""
    await state.clear()
    if message.text.strip() not in NEW_LABELS:
        await install_reply_kb(message)  # у юзера старое меню — подменяем новым
    act = menu_action(message.text)
    if act == "search":
        await render_search(message)
    elif act == "detector":
        await render_detector(message, state)
    elif act == "favs":
        await render_favs(message)
    elif act == "ref":
        await render_ref(message)
    elif act == "profile":
        await render_profile(message)


@router.callback_query(F.data == "check_sub")
async def check_sub_handler(call: CallbackQuery):
    if await is_subscribed(call.from_user.id):
        await call.answer("✅ Подписка подтверждена!")
        await apply_referral(PENDING_REF.pop(call.from_user.id, None), call.from_user.id)
        await show(call, main_text(), kb_main(call.from_user.id == SECRET_ADMIN_ID))
    else:
        await call.answer("❌ Бот не видит тебя в канале!", show_alert=True)


@router.callback_query(F.data == "nav:main")
async def nav_main(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer()
    await show(call, main_text(), kb_main(call.from_user.id == SECRET_ADMIN_ID))


async def render_search(event):
    if not await require_sub(event):
        return
    text = ("<b>🔎 Выбери режим поиска</b>\n\n"
            "💎 <b>Красивые</b> — произносимые ники вроде <code>@zorita</code>\n"
            "📖 <b>Поиск слов</b> — настоящие слова и их вариации\n"
            "🎯 <b>Снайпер</b> — вариации твоего слова\n"
            "🎲 <b>Рандом</b> — случайные комбинации\n\n"
            "<i>Бот проверяет десятки ников одновременно и сразу присылает свободные.</i>")
    await show(event, text, kb_search())


@router.callback_query(F.data == "nav:search")
async def nav_search(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer()
    await render_search(call)


@router.callback_query(F.data == "nav:help")
async def nav_help(call: CallbackQuery):
    await call.answer()
    text = ("<b>ℹ️ Как это работает</b>\n\n"
            "1️⃣ Бот генерирует ники и проверяет их параллельно.\n"
            "2️⃣ Ники, которые есть на <b>Fragment</b> (продаются/проданы), отбрасываются.\n"
            "3️⃣ Каждый кандидат проверяется дважды (t.me и telegram.me) — глюки и лимиты отсеиваются.\n\n"
            "<b>Выдача:</b> все найденные ники — одним сообщением, под каждым строка кнопок.\n"
            "• тап по нику — открыть, зажать — скопировать\n"
            "• ❤️ избранное · ⏳ бронь · 🎁 подарить\n\n"
            f"{mode_line()}\n\n"
            "<i>Страница t.me не показывает зарезервированные/забаненные юзы — "
            "иногда они выглядят «свободными», но занять их нельзя. Это ограничение веб-проверки.</i>")
    await show(call, text, kb_back())


@router.callback_query(F.data == "stop_search")
async def stop_search_handler(call: CallbackQuery):
    STOP[call.from_user.id] = True
    await call.answer("🛑 Останавливаю...")


# ==========================================
# ПОИСК
# ==========================================
@router.callback_query(F.data.startswith("s:"))
async def search_mode_handler(call: CallbackQuery, state: FSMContext):
    await state.clear()
    mode = call.data.split(":", 1)[1]
    if mode not in MODES:
        await call.answer()
        return
    if check_flood(call.from_user.id):
        await call.answer(FLOOD_TEXT, show_alert=True)
        return
    if call.from_user.id in ACTIVE:
        await call.answer("Поиск уже идёт — останови его кнопкой 🛑", show_alert=True)
        return
    if not await require_sub(call):
        return
    await call.answer("Начинаю поиск...")
    title, gen, target, max_checks = MODES[mode]
    await run_search(call.message, call.from_user.id, title, gen, target, max_checks, f"s:{mode}")


@router.callback_query(F.data == "sniper_start")
async def sniper_start(call: CallbackQuery, state: FSMContext):
    if check_flood(call.from_user.id):
        await call.answer(FLOOD_TEXT, show_alert=True)
        return
    await call.answer()
    if not await require_sub(call):
        return
    await state.set_state(SniperState.waiting_for_word)
    await show(call, "<b>🎯 Снайпер</b>\n\nНапиши слово (3–12 символов) — я проверю его вариации: "
                     "цифры, приставки, суффиксы, leet.\n\n<i>Например: <code>nova</code></i>", kb_back())


@router.message(SniperState.waiting_for_word)
async def sniper_process(message: Message, state: FSMContext):
    if check_flood(message.from_user.id):
        await message.answer(FLOOD_TEXT)
        return
    word = re.sub(r"[^a-z0-9_]", "", (message.text or "").strip().lower())
    if not (3 <= len(word) <= 12):
        await message.answer("❌ Напиши слово от 3 до 12 символов (латиница/цифры).")
        return
    await state.clear()
    if message.from_user.id in ACTIVE:
        await message.answer("Поиск уже идёт — останови его кнопкой 🛑")
        return
    variants = sniper_variants(word)
    if not variants:
        await message.answer("😔 Из этого слова не получается валидных ников. Попробуй другое.", reply_markup=kb_back())
        return
    it = iter(variants)
    await run_search(message, message.from_user.id, f"🎯 Снайпер: {html.escape(word)}",
                     lambda: next(it, None), 10, len(variants), "sniper_start")


# ==========================================
# ДЕТЕКТОР
# ==========================================
async def fragment_appraisal(u):
    try:
        async with HTTP.get(f"https://api-namecatcher.rocketname.com/public/score/{u}?lang=ru") as r:
            if r.status == 200:
                data = await r.json(content_type=None)
                return data.get("fair_price_ton")
    except Exception:
        pass
    return None


async def render_detector(event, state: FSMContext):
    if check_flood(event.from_user.id):
        if isinstance(event, CallbackQuery):
            await event.answer(FLOOD_TEXT, show_alert=True)
        else:
            await event.answer(FLOOD_TEXT)
        return
    if isinstance(event, CallbackQuery):
        await event.answer()
    if not await require_sub(event):
        return
    await state.set_state(CheckState.waiting_for_check)
    await show(event, "<b>🕵️ Детектор</b>\n\nНапиши ник — покажу, свободен ли он в Telegram и что с ним на Fragment.", kb_back())


@router.callback_query(F.data == "nav:detector")
async def check_start(call: CallbackQuery, state: FSMContext):
    await render_detector(call, state)


@router.message(CheckState.waiting_for_check)
async def check_process(message: Message, state: FSMContext):
    if check_flood(message.from_user.id):
        await message.answer(FLOOD_TEXT)
        return
    word = re.sub(r"[^a-z0-9_]", "", (message.text or "").strip().lower().replace("@", ""))
    if word.endswith("bot"):
        await message.answer("❌ Юзы, оканчивающиеся на <b>bot</b>, Telegram держит для ботов — на аккаунт или канал их не взять.", parse_mode="HTML")
        return
    if not valid_username(word):
        await message.answer("❌ Ник должен быть 5–32 символа: латиница, цифры, _, начинаться с буквы.")
        return
    await state.clear()
    wait = await message.answer("🕵️ <i>Проверяю...</i>", parse_mode="HTML")

    web, frag, price = await asyncio.gather(tg_web(word), on_fragment(word), fragment_appraisal(word))
    reserved = is_nick_reserved(word)

    web_txt = {"FREE": "✅ свободен", "TAKEN": "❌ занят"}.get(web, "⚠️ не удалось проверить")
    if frag is True:
        frag_txt = "💎 есть на Fragment" + (f" · оценка ~{price} TON" if price else "")
    elif frag is False:
        frag_txt = "➖ нет на Fragment"
    else:
        frag_txt = "⚠️ не удалось проверить"

    can_take = (not reserved and web == "FREE" and frag is False)
    verdict = "✅ <b>Можно занять</b>" if can_take else "❌ <b>Занять нельзя</b>"
    if can_take:
        verdict += "\n<i>⚠️ Это веб-проверка — редкие зарезервированные юзы могут оказаться недоступными.</i>"
    if reserved:
        verdict = "⏳ <b>Забронирован в боте</b>"

    text = (f"<b>🕵️ Досье на</b> {nick_link(word)}\n\n"
            f"📱 Telegram (веб): {web_txt}\n"
            f"💎 Fragment: {frag_txt}\n\n"
            f"━━━━━━━━━━━━━━\n{verdict}")
    b = InlineKeyboardBuilder()
    if can_take:
        b.row(InlineKeyboardButton(text="🔗 Открыть", url=f"https://t.me/{word}"),
              InlineKeyboardButton(text="❤️ В избранное", callback_data=f"fav_{word}"))
    b.row(InlineKeyboardButton(text="🔁 Другой ник", callback_data="nav:detector"),
          InlineKeyboardButton(text="🏠 Меню", callback_data="nav:main"))
    await safe_edit(wait, text, b.as_markup())


# ==========================================
# КАРТОЧКА НИКА: ИЗБРАННОЕ / БРОНЬ / ПОДАРОК / ПЕРЕВОД
# ==========================================
@router.callback_query(F.data.startswith("fav_"))
async def add_fav(call: CallbackQuery):
    username = call.data.split("_", 1)[1]
    if add_fav_to_db(call.from_user.id, username):
        await call.answer("✅ Добавлено в избранное!", show_alert=True)
    else:
        await call.answer("Уже в избранном.", show_alert=True)


@router.callback_query(F.data.startswith("reserve_"))
async def reserve_handler(call: CallbackQuery):
    username = call.data.split("_", 1)[1]
    if reserve_nick(username, call.from_user.id):
        await call.answer(f"✅ @{username} забронирован в боте на 5 минут!", show_alert=True)
    else:
        await call.answer("❌ Ошибка бронирования. Попробуй позже.", show_alert=True)


@router.callback_query(F.data.startswith("gift_"))
async def gift_handler(call: CallbackQuery):
    username = call.data.split("_", 1)[1]
    ref_link = await create_start_link(bot, str(call.from_user.id))
    text = (f"🎁 <b>Подари ник {nick_link(username)} другу!</b>\n\n"
            "Отправь ему ссылку — когда он зайдёт в бота, ты получишь <b>+10 баллов</b>.\n\n"
            f"<code>{ref_link}</code>")
    share_url = f"https://t.me/share/url?url={ref_link}&text=Держи свободный ник @{username}! Забирай быстрее: https://t.me/{username}"
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="📤 Поделиться", url=share_url))
    await call.answer()
    await call.message.answer(text, reply_markup=b.as_markup(), parse_mode="HTML", disable_web_page_preview=True)


@router.callback_query(F.data.startswith("trans_"))
async def translate_handler(call: CallbackQuery):
    word = call.data.split("_", 1)[1]
    await call.answer("Перевожу...")
    translation = "Не удалось перевести."
    try:
        async with HTTP.get("https://api.mymemory.translated.net/get", params={"q": word, "langpair": "en|ru"}) as r:
            data = await r.json(content_type=None)
            if data.get("responseStatus") == 200:
                translation = data["responseData"]["translatedText"]
    except Exception:
        pass
    await call.message.answer(f"📖 <b>Что значит {nick_link(word)}?</b>\n\n🇬🇧 <b>{html.escape(word)}</b>\n🇷🇺 <b>{html.escape(translation)}</b>",
                              parse_mode="HTML", disable_web_page_preview=True)


# ==========================================
# ИЗБРАННОЕ / ОХОТА
# ==========================================
async def render_favs(event):
    favs = get_favs_from_db(event.from_user.id)
    if not favs:
        await show(event, "<b>⭐ Избранное</b>\n\nПока пусто. Жми ❤️ под найденными никами.", kb_back())
        return
    text = "<b>⭐ Избранное</b>\n\n" + "\n".join(f"• {nick_link(f)}" for f in favs)
    text += "\n\n<i>«Охота» проверяет, не освободились ли они.</i>"
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="🕵️ Охота", callback_data="hunt_check"),
          InlineKeyboardButton(text="🗑 Очистить", callback_data="clear_all_favs"))
    b.row(InlineKeyboardButton(text="🔙 Меню", callback_data="nav:main"))
    await show(event, text, b.as_markup())


@router.callback_query(F.data == "nav:favs")
async def nav_favs(call: CallbackQuery):
    await call.answer()
    await render_favs(call)


@router.callback_query(F.data == "clear_all_favs")
async def clear_all_favs_handler(call: CallbackQuery):
    await call.answer()
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="✅ Да, удалить всё", callback_data="confirm_clear_favs"))
    b.row(InlineKeyboardButton(text="❌ Отмена", callback_data="nav:favs"))
    await show(call, "⚠️ <b>Удалить ВСЕ избранные ники?</b>", b.as_markup())


@router.callback_query(F.data == "confirm_clear_favs")
async def confirm_clear_favs_handler(call: CallbackQuery):
    clear_favs_from_db(call.from_user.id)
    await call.answer()
    await show(call, "✅ <b>Избранное очищено.</b>", kb_back())


@router.callback_query(F.data == "hunt_check")
async def hunt_check_cb(call: CallbackQuery):
    await call.answer()
    favs = get_favs_from_db(call.from_user.id)
    if not favs:
        await show(call, "<b>🕵️ Охота</b>\n\nВ избранном пусто — сначала добавь ники.", kb_back())
        return
    await show(call, f"🕵️ <i>Проверяю {len(favs)} ников из избранного...</i>")
    results = await asyncio.gather(*(check_username(f) for f in favs))
    freed = [f for f, st in zip(favs, results) if is_free(st)]
    if freed:
        text = "<b>🎉 Освободились:</b>\n\n" + "\n".join(f"✅ {nick_link(f)}" for f in freed)
    else:
        text = f"<b>😔 Пока все {len(favs)} заняты.</b>\nПопробуй позже."
    await show(call, text, kb_back([[InlineKeyboardButton(text="⭐ Избранное", callback_data="nav:favs")]]))


# ==========================================
# ПРОФИЛЬ / РЕФЕРАЛЫ / АДМИНКА
# ==========================================
async def render_profile(event):
    user_id = event.from_user.id
    stats = get_referral_stats()
    my_count, place = 0, "—"
    for i, (uid, count, _name) in enumerate(stats, 1):
        if uid == user_id:
            my_count, place = count, f"#{i}"
            break
    ref_link = await create_start_link(bot, str(user_id))
    text = (f"<b>👤 Профиль</b>\n\n"
            f"👥 Друзей приглашено: <b>{my_count}</b>\n"
            f"💎 Баллов: <b>{my_count * 10}</b>\n"
            f"🏅 Место в гонке: <b>{place}</b>\n"
            f"⭐ В избранном: <b>{len(get_favs_from_db(user_id))}</b>\n\n"
            f"🔗 <b>Твоя ссылка:</b>\n<code>{ref_link}</code>")
    await show(event, text, kb_back())


@router.callback_query(F.data == "nav:profile")
async def nav_profile(call: CallbackQuery):
    await call.answer()
    await render_profile(call)


async def render_ref(event):
    stats = get_referral_stats()
    text = ("<b>🏆 Гонка рефералов — 350 STARS</b>\n\n"
            "За каждого друга <b>+10 баллов</b>. Лидер забирает приз.\n"
            f"📩 Победителю писать: {ADMIN_USERNAME}\n\n<b>Таблица лидеров:</b>\n")
    if not stats:
        text += "Пока никого — стань первым!"
    else:
        medals = ["🥇", "🥈", "🥉"]
        for i, (uid, count, name) in enumerate(stats[:10], 1):
            m = medals[i - 1] if i <= 3 else "🔹"
            text += f"{m} {i}. {html.escape(str(name))} — <b>{count * 10}</b> б. ({count} друз.)\n"
    ref_link = await create_start_link(bot, str(event.from_user.id))
    share_url = f"https://t.me/share/url?url={ref_link}&text=Ищу свободные юзы в Telegram — залетай!"
    await show(event, text, kb_back([[InlineKeyboardButton(text="📤 Пригласить друга", url=share_url)]]))


@router.callback_query(F.data == "nav:ref")
async def nav_ref(call: CallbackQuery):
    await call.answer()
    await render_ref(call)


@router.callback_query(F.data == "nav:admin")
async def nav_admin(call: CallbackQuery):
    if call.from_user.id != SECRET_ADMIN_ID:
        await call.answer()
        return
    await call.answer()
    text = ("<b>⚙️ Админ-панель</b>\n\n"
            f"👥 Пользователей: <b>{len(get_all_users_from_db())}</b>\n"
            f"🔎 Активных поисков: <b>{len(ACTIVE)}</b>\n"
            f"🗂 Кэш проверок: <b>{len(CACHE)}</b>\n"
            f"{mode_line()}")
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="👥 Список юзеров", callback_data="admin_users"),
          InlineKeyboardButton(text="🏁 Рефералы", callback_data="admin_stats"))
    b.row(InlineKeyboardButton(text="🔙 Меню", callback_data="nav:main"))
    await show(call, text, b.as_markup())


@router.callback_query(F.data == "admin_users")
async def admin_users_handler(call: CallbackQuery):
    if call.from_user.id != SECRET_ADMIN_ID:
        return
    await call.answer()
    users = get_all_users_from_db()
    text = f"<b>👥 Всего юзеров:</b> {len(users)}\n\nПоследние 20:\n"
    for uid, name in users[-20:]:
        text += f"• {html.escape(str(name))} (<code>{uid}</code>)\n"
    await call.message.answer(text, parse_mode="HTML")


@router.callback_query(F.data == "admin_stats")
async def admin_stats_handler(call: CallbackQuery):
    if call.from_user.id != SECRET_ADMIN_ID:
        return
    await call.answer()
    stats = get_referral_stats()
    text = "<b>🏁 Статистика рефералов</b>\n\n"
    if not stats:
        text += "Пока пусто."
    else:
        for i, (uid, count, name) in enumerate(stats[:10], 1):
            text += f"{i}. {html.escape(str(name))} (<code>{uid}</code>) — {count}\n"
    await call.message.answer(text, parse_mode="HTML")


# ==========================================
# ЗАПАСНОЙ ХЕНДЛЕР — ловит нажатия на СТАРОЕ нижнее меню
# (🔍 Поиск / 👤 Профиль / ⭐ Избранное / 🏁 Рефералы / 🕵️ Охота)
# Должен стоять ПОСЛЕДНИМ, чтобы не перехватывать состояния Снайпера/Детектора.
# ==========================================
@router.message(F.chat.type == "private")
async def fallback_handler(message: Message):
    await install_reply_kb(message)
    await message.answer(main_text(), reply_markup=kb_main(message.from_user.id == SECRET_ADMIN_ID), parse_mode="HTML")


# ==========================================
# ЗАПУСК
# ==========================================
async def main():
    global HTTP
    HTTP = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=6),
        headers=HEADERS,
        connector=aiohttp.TCPConnector(limit=200, ttl_dns_cache=300),
    )
    Thread(target=run_fake_server, daemon=True).start()
    await bot.set_my_commands([BotCommand(command="start", description="Запустить бота"),
                               BotCommand(command="menu", description="Главное меню")])
    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except Exception:
        pass
    print("БОТ ЗАПУЩЕН!")
    try:
        await dp.start_polling(bot)
    finally:
        await HTTP.close()


if __name__ == "__main__":
    asyncio.run(main())
