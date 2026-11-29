import os
import io
import base64
import asyncio
import sqlite3
from datetime import datetime, timezone
from urllib.parse import quote
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart, Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton,
    LabeledPrice, PreCheckoutQuery
)
from openai import AsyncOpenAI

try:
    import asyncpg
    HAS_ASYNCPG = True
except ImportError:
    HAS_ASYNCPG = False

# 1. ПЕРЕМЕННЫЕ ОКРУЖЕНИЯ
TELEGRAM_TOKEN = os.getenv("BOT_TOKEN")
OPENAI_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.proxyapi.ru/openai/v1")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DATABASE_URL = os.getenv("DATABASE_URL")
SQLITE_PATH = "bot_users.db"

if not TELEGRAM_TOKEN or not OPENAI_KEY:
    raise RuntimeError("Не заданы переменные BOT_TOKEN или OPENAI_API_KEY в Render")

bot = Bot(token=TELEGRAM_TOKEN)
dp = Dispatcher()
ai_client = AsyncOpenAI(api_key=OPENAI_KEY, base_url=OPENAI_BASE_URL)

pg_pool = None

# 2. РАБОТА С БАЗОЙ (NEON POSTGRESQL + РЕЗЕРВНЫЙ SQLITE)
async def init_db():
    global pg_pool
    if DATABASE_URL and HAS_ASYNCPG:
        try:
            # Очищаем строку для asyncpg от лишних параметров pooler'а, если они есть
            db_url = DATABASE_URL
            for remove_part in ("&channel_binding=require", "channel_binding=require&", "channel_binding=require"):
                db_url = db_url.replace(remove_part, "")

            pg_pool = await asyncpg.create_pool(dsn=db_url, ssl="require", min_size=1, max_size=10)
            async with pg_pool.acquire() as conn:
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS users (
                        user_id BIGINT PRIMARY KEY,
                        balance INT NOT NULL DEFAULT 10,
                        total_spent INT NOT NULL DEFAULT 0,
                        referrer_id BIGINT,
                        lang VARCHAR(10) NOT NULL DEFAULT 'ru'
                    );
                """)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS processed_payments (
                        payment_id TEXT PRIMARY KEY,
                        user_id BIGINT NOT NULL,
                        requests_added INT NOT NULL
                    );
                """)
            print("✅ Успешно подключено к облачной базе данных Neon (PostgreSQL)!")
            return
        except Exception as e:
            print(f"⚠️ Ошибка подключения к Neon: {e}. Переключаюсь на локальную базу.")

    # Резервный SQLite
    with sqlite3.connect(SQLITE_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                balance INTEGER NOT NULL DEFAULT 10,
                total_spent INTEGER NOT NULL DEFAULT 0,
                referrer_id INTEGER,
                lang TEXT NOT NULL DEFAULT 'ru'
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS processed_payments (
                payment_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                requests_added INTEGER NOT NULL
            )
        """)
    print("✅ Работаем с локальной базой данных.")

async def register_user(user_id: int, referrer_id: int | None = None) -> bool:
    if pg_pool:
        async with pg_pool.acquire() as conn:
            exists = await conn.fetchval("SELECT 1 FROM users WHERE user_id = $1", user_id)
            if exists:
                return False
            if referrer_id == user_id:
                referrer_id = None
            await conn.execute(
                "INSERT INTO users (user_id, balance, total_spent, referrer_id, lang) VALUES ($1, 10, 0, $2, 'ru')",
                user_id, referrer_id
            )
            return True
    else:
        with sqlite3.connect(SQLITE_PATH) as conn:
            if conn.execute("SELECT 1 FROM users WHERE user_id = ?", (user_id,)).fetchone():
                return False
            if referrer_id == user_id:
                referrer_id = None
            conn.execute(
                "INSERT INTO users (user_id, balance, total_spent, referrer_id, lang) VALUES (?, 10, 0, ?, 'ru')",
                (user_id, referrer_id)
            )
            return True

async def get_user_lang(user_id: int) -> str:
    if pg_pool:
        async with pg_pool.acquire() as conn:
            val = await conn.fetchval("SELECT lang FROM users WHERE user_id = $1", user_id)
            return val if val in ("ru", "en") else "ru"
    else:
        with sqlite3.connect(SQLITE_PATH) as conn:
            row = conn.execute("SELECT lang FROM users WHERE user_id = ?", (user_id,)).fetchone()
            return row[0] if row and row[0] in ("ru", "en") else "ru"

async def set_user_lang(user_id: int, lang: str):
    if pg_pool:
        async with pg_pool.acquire() as conn:
            await conn.execute("UPDATE users SET lang = $1 WHERE user_id = $2", lang, user_id)
    else:
        with sqlite3.connect(SQLITE_PATH) as conn:
            conn.execute("UPDATE users SET lang = ? WHERE user_id = ?", (lang, user_id))

async def get_balance(user_id: int) -> int:
    if pg_pool:
        async with pg_pool.acquire() as conn:
            val = await conn.fetchval("SELECT balance FROM users WHERE user_id = $1", user_id)
            if val is None:
                await register_user(user_id)
                return 10
            return val
    else:
        with sqlite3.connect(SQLITE_PATH) as conn:
            row = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
            if row is None:
                await register_user(user_id)
                return 10
            return row[0]

async def spend_balance(user_id: int, amount: int) -> bool:
    if pg_pool:
        async with pg_pool.acquire() as conn:
            res = await conn.execute(
                "UPDATE users SET balance = balance - $1, total_spent = total_spent + $1 WHERE user_id = $2 AND balance >= $1",
                amount, user_id
            )
            return res == "UPDATE 1"
    else:
        with sqlite3.connect(SQLITE_PATH) as conn:
            cur = conn.execute(
                "UPDATE users SET balance = balance - ?, total_spent = total_spent + ? WHERE user_id = ? AND balance >= ?",
                (amount, amount, user_id, amount)
            )
            return cur.rowcount == 1

async def add_balance(user_id: int, amount: int):
    if pg_pool:
        async with pg_pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO users (user_id, balance, total_spent, lang) VALUES ($1, $2, 0, 'ru')
                ON CONFLICT (user_id) DO UPDATE SET balance = users.balance + $2
                """,
                user_id, amount
            )
    else:
        with sqlite3.connect(SQLITE_PATH) as conn:
            conn.execute("INSERT OR IGNORE INTO users (user_id, balance) VALUES (?, 10)", (user_id,))
            conn.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, user_id))

async def get_referrals_count(user_id: int) -> int:
    if pg_pool:
        async with pg_pool.acquire() as conn:
            val = await conn.fetchval("SELECT COUNT(*) FROM users WHERE referrer_id = $1", user_id)
            return val or 0
    else:
        with sqlite3.connect(SQLITE_PATH) as conn:
            row = conn.execute("SELECT COUNT(*) FROM users WHERE referrer_id = ?", (user_id,)).fetchone()
            return row[0] if row else 0

async def get_all_users():
    if pg_pool:
        async with pg_pool.acquire() as conn:
            rows = await conn.fetch("SELECT user_id FROM users")
            return [r["user_id"] for r in rows]
    else:
        with sqlite3.connect(SQLITE_PATH) as conn:
            return [r[0] for r in conn.execute("SELECT user_id FROM users").fetchall()]

async def credit_payment_once(payment_id: str, user_id: int, amount: int) -> bool:
    if pg_pool:
        async with pg_pool.acquire() as conn:
            try:
                await conn.execute(
                    "INSERT INTO processed_payments (payment_id, user_id, requests_added) VALUES ($1, $2, $3)",
                    payment_id, user_id, amount
                )
                await add_balance(user_id, amount)
                return True
            except asyncpg.UniqueViolationError:
                return False
    else:
        with sqlite3.connect(SQLITE_PATH) as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO processed_payments (payment_id, user_id, requests_added) VALUES (?, ?, ?)",
                (payment_id, user_id, amount)
            )
            if cur.rowcount != 1:
                return False
            conn.execute("INSERT OR IGNORE INTO users (user_id, balance) VALUES (?, 10)", (user_id,))
            conn.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, user_id))
            return True

async def get_stats():
    if pg_pool:
        async with pg_pool.acquire() as conn:
            users = await conn.fetchval("SELECT COUNT(*) FROM users") or 0
            spent = await conn.fetchval("SELECT COALESCE(SUM(total_spent), 0) FROM users") or 0
            return users, spent
    else:
        with sqlite3.connect(SQLITE_PATH) as conn:
            users, spent = conn.execute("SELECT COUNT(*), COALESCE(SUM(total_spent), 0) FROM users").fetchone()
            return users, spent

# 3. ТЕКСТЫ И ЛОКАЛИЗАЦИЯ
TEXT = {
    "ru": {
        "first": (
            "Привет, {name}! Я умный AI-бот на базе ChatGPT 🤖\n\n"
            "🎁 Вам начислено <b>10 бесплатных пробных запросов</b>!\n"
            "Ваш баланс: <b>{balance}</b> запросов.\n\n"
            "<b>Списание запросов:</b>\n"
            "• Текстовый вопрос: <b>1 запрос</b>\n"
            "• Голосовое сообщение: <b>2 запроса</b>\n"
            "• Анализ фото / скриншота: <b>3 запроса</b>\n\n"
            "Используйте кнопки меню внизу для управления 👇"
        ),
        "return": (
            "С возвращением, {name}! 🤖\n\n"
            "Ваш текущий баланс: <b>{balance}</b> запросов.\n\n"
            "Задайте мне любой вопрос текстом, голосом или пришлите фото!"
        ),
        "balance": "💳 <b>Ваш баланс:</b>\n\n⚡ Доступно: <b>{balance}</b> запросов к AI\n👥 Приглашено друзей: <b>{refs}</b> чел.\n\nВыберите действие ниже 👇",
        "profile": "👤 <b>Ваш профиль:</b>\n\n🆔 Telegram ID: <code>{uid}</code>\n⚡ Доступно запросов: <b>{balance}</b>\n👥 Приглашено друзей: <b>{refs}</b> чел.",
        "choose_lang": "🌐 <b>Выберите язык интерфейса / Select language:</b>",
        "lang_changed": "✅ Язык успешно изменён на <b>Русский 🇷🇺</b>!",
        "ref": (
            "🎁 <b>Реферальная программа</b>\n\n"
            "Приглашайте друзей и получайте <b>+3 бесплатных запроса</b> за каждого!\n\n"
            "🔗 <b>Ваша ссылка:</b>\n<code>{link}</code>\n\n"
            "👥 Вы уже пригласили: <b>{refs}</b> чел."
        ),
        "no_balance": "❌ <b>Недостаточно запросов на балансе!</b>\n\nТребуется: <b>{cost}</b> запр.\nУ вас осталось: <b>{balance}</b>\n\nПополните баланс или пригласите друга по ссылке:",
        "ai_error": "Ошибка связи с нейросетью. Запрос возвращён на баланс.",
        "help": (
            "ℹ️ <b>Информация и тарифы</b>\n\n"
            "• Текстовый вопрос — 1 запрос\n"
            "• Голосовое сообщение — 2 запроса\n"
            "• Анализ фото / скриншота — 3 запроса\n\n"
            "<b>Пополнение через Telegram Stars:</b>\n"
            "• 35 запросов = 25 ⭐ Stars\n"
            "• 80 запросов = 50 ⭐ Stars\n"
            "• 180 запросов = 100 ⭐ Stars\n"
            "• 500 запросов = 250 ⭐ Stars\n\n"
            "🎁 <i>Приглашайте друзей по кнопке «Пригласить друга» и получайте по +3 запроса бесплатно!</i>"
        ),
        "choose_pack": "⭐ <b>Пополнение баланса за Telegram Stars:</b>\n\nВыберите желаемый пакет запросов:",
        "share_btn": "🚀 Поделиться с другом",
        "topup_btn": "💰 Пополнить баланс",
        "ref_btn": "🎁 Реферальная программа",
        "back_btn": "🔙 К балансу",
        "close_btn": "❌ Закрыть"
    },
    "en": {
        "first": (
            "Hello, {name}! I am an AI assistant powered by ChatGPT 🤖\n\n"
            "🎁 You received <b>10 free trial requests</b>!\n"
            "Your balance: <b>{balance}</b> requests.\n\n"
            "<b>Usage costs:</b>\n"
            "• Text: <b>1 request</b>\n"
            "• Voice note: <b>2 requests</b>\n"
            "• Photo / Screenshot: <b>3 requests</b>\n\n"
            "Use the buttons below to navigate 👇"
        ),
        "return": (
            "Welcome back, {name}! 🤖\n\n"
            "Your balance: <b>{balance}</b> requests.\n\n"
            "Ask me anything using text, voice notes, or photos!"
        ),
        "balance": "💳 <b>Your balance:</b>\n\n⚡ Available: <b>{balance}</b> AI requests\n👥 Invited friends: <b>{refs}</b> users\n\nChoose an action below 👇",
        "profile": "👤 <b>Your profile:</b>\n\n🆔 Telegram ID: <code>{uid}</code>\n⚡ Available requests: <b>{balance}</b>\n👥 Invited friends: <b>{refs}</b> users",
        "choose_lang": "🌐 <b>Select language / Выберите язык:</b>",
        "lang_changed": "✅ Language changed to <b>English 🇬🇧</b>!",
        "ref": (
            "🎁 <b>Referral Program</b>\n\n"
            "Invite friends and get <b>+3 free requests</b> for each new user!\n\n"
            "🔗 <b>Your link:</b>\n<code>{link}</code>\n\n"
            "👥 Total invited: <b>{refs}</b> users."
        ),
        "no_balance": "❌ <b>Not enough requests on balance!</b>\n\nRequired: <b>{cost}</b>\nYour balance: <b>{balance}</b>\n\nTop up your balance or invite a friend:",
        "ai_error": "Could not connect to AI. Request returned to balance.",
        "help": (
            "ℹ️ <b>Info & Pricing</b>\n\n"
            "• Text question — 1 request\n"
            "• Voice message — 2 requests\n"
            "• Photo / Screenshot — 3 requests\n\n"
            "<b>Top-up via Telegram Stars:</b>\n"
            "• 35 requests = 25 ⭐ Stars\n"
            "• 80 requests = 50 ⭐ Stars\n"
            "• 180 requests = 100 ⭐ Stars\n"
            "• 500 requests = 250 ⭐ Stars\n\n"
            "🎁 <i>Invite friends with your link to get +3 free requests!</i>"
        ),
        "choose_pack": "⭐ <b>Top up via Telegram Stars:</b>\n\nSelect a request package:",
        "share_btn": "🚀 Share with a friend",
        "topup_btn": "💰 Top up balance",
        "ref_btn": "🎁 Referral program",
        "back_btn": "🔙 Back to balance",
        "close_btn": "❌ Close"
    }
}

PACKAGES = {
    "35":  {"requests": 35,  "stars": 25,  "label_ru": "⭐ 25 Stars  ➔  35 запросов",  "label_en": "⭐ 25 Stars  ➔  35 requests"},
    "80":  {"requests": 80,  "stars": 50,  "label_ru": "⭐ 50 Stars  ➔  80 запросов",  "label_en": "⭐ 50 Stars  ➔  80 requests"},
    "180": {"requests": 180, "stars": 100, "label_ru": "⭐ 100 Stars ➔ 180 запросов", "label_en": "⭐ 100 Stars ➔ 180 requests"},
    "500": {"requests": 500, "stars": 250, "label_ru": "⭐ 250 Stars ➔ 500 запросов", "label_en": "⭐ 250 Stars ➔ 500 requests"},
}

def main_keyboard(lang: str):
    if lang == "ru":
        rows = [
            [KeyboardButton(text="🚀 Старт"), KeyboardButton(text="💳 Баланс")],
            [KeyboardButton(text="💰 Пополнить баланс"), KeyboardButton(text="🎁 Пригласить друга")],
            [KeyboardButton(text="👤 Мой профиль"), KeyboardButton(text="🌐 Язык / Language")],
            [KeyboardButton(text="ℹ️ Помощь / Тарифы")]
        ]
    else:
        rows = [
            [KeyboardButton(text="🚀 Start"), KeyboardButton(text="💳 Balance")],
            [KeyboardButton(text="💰 Top up balance"), KeyboardButton(text="🎁 Invite a friend")],
            [KeyboardButton(text="👤 My profile"), KeyboardButton(text="🌐 Language / Язык")],
            [KeyboardButton(text="ℹ️ Help / Pricing")]
        ]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)

def balance_buttons(lang: str):
    t = TEXT[lang]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t["topup_btn"], callback_data="buy_main")],
        [InlineKeyboardButton(text=t["ref_btn"], callback_data="ref_open")]
    ])

def stars_packages_keyboard(lang: str):
    t = TEXT[lang]
    rows = []
    for key, pack in PACKAGES.items():
        label = pack["label_ru"] if lang == "ru" else pack["label_en"]
        rows.append([InlineKeyboardButton(text=label, callback_data=f"stars_{key}")])
    rows.append([InlineKeyboardButton(text=t["close_btn"], callback_data="close")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def system_prompt(lang: str):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    lang_name = "Russian" if lang == "ru" else "English"
    return (
        f"You are a helpful and smart AI assistant in Telegram. "
        f"Current exact UTC world time and date: {now}. "
        f"If the user asks for time/date in any city or country worldwide, calculate exact local time relative to UTC with DST. "
        f"If an image is provided: thoroughly analyze it, read text and answer accurately. "
        f"Always reply politely in {lang_name}."
    )

# 4. ХЕНДЛЕРЫ
@dp.message(CommandStart())
@dp.message(F.text.in_(["🚀 Старт", "🚀 Start"]))
async def start_handler(message: types.Message, command: CommandObject | None = None):
    uid = message.from_user.id
    referrer = None
    if command and command.args and command.args.startswith("ref_"):
        try:
            candidate = int(command.args[4:])
            if candidate != uid:
                referrer = candidate
        except ValueError:
            pass

    is_new = await register_user(uid, referrer)
    lang = await get_user_lang(uid)
    balance = await get_balance(uid)

    if is_new:
        if referrer:
            await add_balance(referrer, 3)
            try:
                await bot.send_message(
                    referrer,
                    "🎉 <b>По вашей ссылке зарегистрировался новый пользователь!</b>\nВам начислено <b>+3 бесплатных запроса</b> 🎁",
                    parse_mode="HTML"
                )
            except Exception:
                pass
        text = TEXT[lang]["first"].format(name=message.from_user.first_name or "", balance=balance)
    else:
        text = TEXT[lang]["return"].format(name=message.from_user.first_name or "", balance=balance)

    await message.answer(text, reply_markup=main_keyboard(lang), parse_mode="HTML")

@dp.message(Command("lang"))
@dp.message(F.text.in_(["🌐 Язык / Language", "🌐 Language / Язык"]))
async def language_handler(message: types.Message):
    lang = await get_user_lang(message.from_user.id)
    await message.answer(
        TEXT[lang]["choose_lang"],
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🇷🇺 Русский", callback_data="lang_ru"),
            InlineKeyboardButton(text="🇬🇧 English", callback_data="lang_en")
        ]]),
        parse_mode="HTML"
    )

@dp.callback_query(F.data.in_(["lang_ru", "lang_en"]))
async def set_language(callback: types.CallbackQuery):
    lang = callback.data.split("_")[1]
    await register_user(callback.from_user.id)
    await set_user_lang(callback.from_user.id, lang)
    await callback.message.delete()
    await callback.message.answer(TEXT[lang]["lang_changed"], reply_markup=main_keyboard(lang), parse_mode="HTML")
    await callback.answer()

@dp.message(Command("balance"))
@dp.message(F.text.in_(["💳 Баланс", "💳 Balance"]))
async def balance_handler(message: types.Message):
    uid = message.from_user.id
    lang = await get_user_lang(uid)
    balance = await get_balance(uid)
    refs = await get_referrals_count(uid)
    await message.answer(
        TEXT[lang]["balance"].format(balance=balance, refs=refs),
        reply_markup=balance_buttons(lang),
        parse_mode="HTML"
    )

@dp.message(Command("profile"))
@dp.message(F.text.in_(["👤 Мой профиль", "👤 My profile"]))
async def profile_handler(message: types.Message):
    uid = message.from_user.id
    lang = await get_user_lang(uid)
    balance = await get_balance(uid)
    refs = await get_referrals_count(uid)
    await message.answer(
        TEXT[lang]["profile"].format(uid=uid, balance=balance, refs=refs),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=TEXT[lang]["topup_btn"], callback_data="buy_main")]
        ]),
        parse_mode="HTML"
    )

# Помощь и Тарифы (работает и на кнопку, и на текст, и на /help)
@dp.message(Command("help"))
@dp.message(F.text.func(lambda text: bool(text and ("помощь" in text.lower() or "тариф" in text.lower() or "help" in text.lower() or "pricing" in text.lower()))))
async def help_handler(message: types.Message):
    lang = await get_user_lang(message.from_user.id)
    await message.answer(TEXT[lang]["help"], parse_mode="HTML")

async def send_referral(target, uid: int):
    lang = await get_user_lang(uid)
    t = TEXT[lang]
    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start=ref_{uid}"
    share_url = f"https://t.me/share/url?url={quote(link)}&text={quote('Попробуй крутого AI-бота в Telegram!' if lang == 'ru' else 'Check out this smart AI bot in Telegram!')}"
    refs = await get_referrals_count(uid)
    text = t["ref"].format(link=link, refs=refs)
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t["share_btn"], url=share_url)],
        [InlineKeyboardButton(text=t["back_btn"], callback_data="balance_back")]
    ])
    if isinstance(target, types.CallbackQuery):
        await target.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
        await target.answer()
    else:
        await target.answer(text, reply_markup=markup, parse_mode="HTML")

@dp.message(Command("ref"))
@dp.message(F.text.in_(["🎁 Пригласить друга", "🎁 Invite a friend"]))
async def referral_handler(message: types.Message):
    await send_referral(message, message.from_user.id)

@dp.callback_query(F.data == "ref_open")
async def referral_callback(callback: types.CallbackQuery):
    await send_referral(callback, callback.from_user.id)

@dp.callback_query(F.data == "balance_back")
async def balance_back(callback: types.CallbackQuery):
    uid = callback.from_user.id
    lang = await get_user_lang(uid)
    balance = await get_balance(uid)
    refs = await get_referrals_count(uid)
    await callback.message.edit_text(
        TEXT[lang]["balance"].format(balance=balance, refs=refs),
        reply_markup=balance_buttons(lang),
        parse_mode="HTML"
    )
    await callback.answer()

@dp.message(Command("buy"))
@dp.message(F.text.in_(["💰 Пополнить баланс", "💰 Top up balance"]))
async def buy_handler(message: types.Message):
    lang = await get_user_lang(message.from_user.id)
    await message.answer(TEXT[lang]["choose_pack"], reply_markup=stars_packages_keyboard(lang), parse_mode="HTML")

@dp.callback_query(F.data == "buy_main")
async def buy_main(callback: types.CallbackQuery):
    lang = await get_user_lang(callback.from_user.id)
    await callback.message.edit_text(TEXT[lang]["choose_pack"], reply_markup=stars_packages_keyboard(lang), parse_mode="HTML")
    await callback.answer()

@dp.callback_query(F.data == "close")
async def close_callback(callback: types.CallbackQuery):
    await callback.message.delete()
    await callback.answer()

@dp.callback_query(F.data.startswith("stars_"))
async def stars_invoice(callback: types.CallbackQuery):
    key = callback.data.removeprefix("stars_")
    pack = PACKAGES.get(key)
    if not pack:
        await callback.answer("Ошибка пакета", show_alert=True)
        return
    await callback.message.answer_invoice(
        title=f"Пакет {pack['requests']} запросов",
        description=f"Пополнение баланса AI-бота на {pack['requests']} запросов",
        payload=f"stars:{callback.from_user.id}:{pack['requests']}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=f"{pack['requests']} запросов", amount=pack["stars"])],
    )
    await callback.answer()

@dp.pre_checkout_query(lambda query: True)
async def pre_checkout(query: PreCheckoutQuery):
    await query.answer(ok=True)

@dp.message(F.successful_payment)
async def successful_payment(message: types.Message):
    p = message.successful_payment
    try:
        prefix, owner, amount = p.invoice_payload.split(":")
        uid, credits = int(owner), int(amount)
        if prefix != "stars" or uid != message.from_user.id:
            await message.answer("Платёж не удалось сопоставить с заказом.")
            return
        if await credit_payment_once(f"stars:{p.telegram_payment_charge_id}", uid, credits):
            new_bal = await get_balance(uid)
            await message.answer(
                f"🎉 <b>Оплата через Telegram Stars прошла успешно!</b>\n\n"
                f"Вам начислено: <b>+{credits}</b> запросов.\n"
                f"Ваш текущий баланс: <b>{new_bal}</b> запросов. Приятного пользования!",
                parse_mode="HTML"
            )
        else:
            await message.answer("Этот счёт уже был зачислен ранее.")
    except Exception as exc:
        print(f"Ошибка платежа: {exc}")
        await message.answer("Не удалось обработать платёж. Обратитесь к администратору.")

# 5. СЕКРЕТНАЯ КОМАНДА /give (ТОЛЬКО ДЛЯ ВАС, ЛЮБОЕ ЧИСЛО)
@dp.message(Command("give"))
async def give_cmd_handler(message: types.Message, command: CommandObject):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return

    args = (command.args or "").split()
    if not args:
        await message.answer("Использование:\n`/give 50` — начислить себе любое число\n`/give 123456789 50` — начислить пользователю по ID", parse_mode="Markdown")
        return
    try:
        if len(args) == 1:
            amount = int(args[0])
            target_id = message.from_user.id
        else:
            target_id = int(args[0])
            amount = int(args[1])

        await add_balance(target_id, amount)
        new_b = await get_balance(target_id)
        await message.answer(f"✅ Успешно начислено <b>+{amount}</b> запросов пользователю <code>{target_id}</code>!\nБаланс: <b>{new_b}</b>", parse_mode="HTML")
        if target_id != message.from_user.id:
            try:
                await bot.send_message(target_id, f"🎁 Администратор начислил вам <b>+{amount}</b> запросов!\nВаш баланс: <b>{new_b}</b>", parse_mode="HTML")
            except Exception:
                pass
    except ValueError:
        await message.answer("Укажите число цифрами. Пример: `/give 50`", parse_mode="Markdown")

class BroadcastState(StatesGroup):
    waiting_for_text = State()

@dp.message(Command("admin"))
async def admin_handler(message: types.Message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return
    users, spent = await get_stats()
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 Статистика", callback_data="admin_stats")],
        [InlineKeyboardButton(text="📢 Рассылка", callback_data="admin_broadcast")]
    ])
    await message.answer(f"👑 <b>Панель администратора:</b>\n\n👥 Пользователей: <b>{users}</b>\n⚡ Списано запросов: <b>{spent}</b>\n\n💡 <i>Чтобы выдать баланс:</i> <code>/give 50</code>", reply_markup=keyboard, parse_mode="HTML")

@dp.callback_query(F.data == "admin_stats")
async def admin_stats(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID or not ADMIN_ID:
        await callback.answer()
        return
    users, spent = await get_stats()
    await callback.message.edit_text(f"📊 <b>Статистика бота:</b>\n\n👥 Всего пользователей: <b>{users}</b>\n⚡ Всего выполнено запросов: <b>{spent}</b>", parse_mode="HTML")
    await callback.answer()

@dp.callback_query(F.data == "admin_broadcast")
async def admin_broadcast(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID or not ADMIN_ID:
        await callback.answer()
        return
    await state.set_state(BroadcastState.waiting_for_text)
    await callback.message.answer("✏️ Введите текст для рассылки всем пользователям (для отмены отправьте /cancel):")
    await callback.answer()

@dp.message(Command("cancel"), BroadcastState.waiting_for_text)
async def cancel_broadcast(message: types.Message, state: FSMContext):
    if message.from_user.id == ADMIN_ID:
        await state.clear()
        await message.answer("Рассылка отменена.")

@dp.message(BroadcastState.waiting_for_text)
async def process_broadcast(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        await state.clear()
        return
    if not message.text:
        await message.answer("Поддерживается только текстовая рассылка.")
        return
    await state.clear()
    users = await get_all_users()
    sent = 0
    status = await message.answer(f"⏳ Рассылаю для {len(users)} пользователей…")
    for uid in users:
        try:
            await bot.send_message(uid, message.text)
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            pass
    await status.edit_text(f"✅ Рассылка завершена!\nДоставлено: {sent} из {len(users)}")

# 6. НЕЙРОСЕТИ
async def ask_ai(message: types.Message, user_text: str, cost: int, image_url: str | None = None):
    uid = message.from_user.id
    lang = await get_user_lang(uid)
    if not await spend_balance(uid, cost):
        bal = await get_balance(uid)
        await message.answer(
            TEXT[lang]["no_balance"].format(cost=cost, balance=bal),
            reply_markup=balance_buttons(lang),
            parse_mode="HTML"
        )
        return
    try:
        await bot.send_chat_action(message.chat.id, "typing")
        content = user_text if image_url is None else [
            {"type": "text", "text": user_text or "Опиши изображение."},
            {"type": "image_url", "image_url": {"url": image_url}}
        ]
        result = await ai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "system", "content": system_prompt(lang)}, {"role": "user", "content": content}],
            max_tokens=1000
        )
        rem_bal = await get_balance(uid)
        await message.answer(f"{result.choices[0].message.content}\n\n<i>(Остаток: {rem_bal} запр.)</i>", parse_mode="HTML")
    except Exception as exc:
        print(f"Ошибка AI: {exc}")
        await add_balance(uid, cost)
        await message.answer(TEXT[lang]["ai_error"])

@dp.message(F.photo)
async def photo_handler(message: types.Message):
    try:
        photo = message.photo[-1]
        file = await bot.get_file(photo.file_id)
        stream = io.BytesIO()
        await bot.download_file(file.file_path, destination=stream)
        data = base64.b64encode(stream.getvalue()).decode("ascii")
        await ask_ai(message, message.caption or "Изучи изображение и помоги.", 3, f"data:image/jpeg;base64,{data}")
    except Exception as exc:
        print(f"Ошибка фото: {exc}")
        await message.answer("Не удалось загрузить изображение.")

@dp.message(F.voice)
async def voice_handler(message: types.Message):
    uid = message.from_user.id
    lang = await get_user_lang(uid)
    if not await spend_balance(uid, 2):
        bal = await get_balance(uid)
        await message.answer(
            TEXT[lang]["no_balance"].format(cost=2, balance=bal),
            reply_markup=balance_buttons(lang),
            parse_mode="HTML"
        )
        return
    try:
        file = await bot.get_file(message.voice.file_id)
        stream = io.BytesIO()
        await bot.download_file(file.file_path, destination=stream)
        transcription = await ai_client.audio.transcriptions.create(
            model="whisper-1",
            file=("voice.ogg", stream.getvalue(), "audio/ogg")
        )
        text = transcription.text.strip()
        if not text:
            await add_balance(uid, 2)
            await message.answer(TEXT[lang]["ai_error"])
            return
        result = await ai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "system", "content": system_prompt(lang)}, {"role": "user", "content": text}],
            max_tokens=1000
        )
        rem_bal = await get_balance(uid)
        await message.answer(
            f"🗣 <b>Вы спросили:</b>\n<i>«{text}»</i>\n\n🤖 <b>Ответ:</b>\n{result.choices[0].message.content}\n\n<i>(Списано 2 запр. Остаток: {rem_bal})</i>",
            parse_mode="HTML"
        )
    except Exception as exc:
        print(f"Ошибка голоса: {exc}")
        await add_balance(uid, 2)
        await message.answer(TEXT[lang]["ai_error"])

@dp.message(F.text)
async def text_handler(message: types.Message):
    text = message.text.strip()
    if text.startswith("/"):
        return
    controls = {
        "🚀 Старт", "🚀 Start",
        "💳 Баланс", "💳 Balance", "💰 Пополнить баланс", "💰 Top up balance",
        "🎁 Пригласить друга", "🎁 Invite a friend", "👤 Мой профиль", "👤 My profile",
        "🌐 Язык / Language", "🌐 Language / Язык", "ℹ️ Помощь / Тарифы", "ℹ️ Help / Pricing"
    }
    if text in controls:
        return
    await ask_ai(message, text, 1)

# 7. ВЕБ-СЕРВЕР ДЛЯ RENDER (24/7)
async def health(request: web.Request):
    return web.Response(text="Bot is running!")

async def main():
    await init_db()

    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "8080"))).start()
    print("Бот успешно запущен!")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
