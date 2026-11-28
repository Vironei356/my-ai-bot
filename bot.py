import os
import io
import base64
import sqlite3
import asyncio
from datetime import datetime, timezone
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup, 
    InlineKeyboardButton, 
    LabeledPrice, 
    PreCheckoutQuery
)
from openai import AsyncOpenAI

# Попытка импорта библиотеки CryptoBot
try:
    from aiocryptopay import AioCryptoPay, Networks
    HAS_CRYPTO = True
except ImportError:
    HAS_CRYPTO = False

# 1. ЧТЕНИЕ ПЕРЕМЕННЫХ ОКРУЖЕНИЯ
TELEGRAM_TOKEN = os.getenv("BOT_TOKEN")
OPENAI_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.proxyapi.ru/openai/v1")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
CRYPTO_TOKEN = os.getenv("CRYPTO_PAY_TOKEN", None)

if not TELEGRAM_TOKEN:
    raise RuntimeError("На Render не задана переменная BOT_TOKEN")
if not OPENAI_KEY:
    raise RuntimeError("На Render не задана переменная OPENAI_API_KEY")

bot = Bot(token=TELEGRAM_TOKEN)
dp = Dispatcher()
ai_client = AsyncOpenAI(api_key=OPENAI_KEY, base_url=OPENAI_BASE_URL)

crypto = None
if HAS_CRYPTO and CRYPTO_TOKEN:
    crypto = AioCryptoPay(token=CRYPTO_TOKEN, network=Networks.MAIN_NET)

# 2. БАЗА ДАННЫХ
DB_PATH = "bot_users.db"

def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                balance INTEGER NOT NULL DEFAULT 10,
                total_spent INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS processed_payments (
                payment_id TEXT PRIMARY KEY,
                user_id INTEGER,
                requests_added INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

def register_user(user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT OR IGNORE INTO users (user_id, balance, total_spent) VALUES (?, 10, 0)", (user_id,))

def get_balance(user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
    if row is None:
        register_user(user_id)
        return 10
    return row[0]

def spend_balance(user_id: int, cost: int) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if not row:
            register_user(user_id)
            curr_balance = 10
        else:
            curr_balance = row[0]
            
        if curr_balance >= cost:
            conn.execute("UPDATE users SET balance = balance - ?, total_spent = total_spent + ? WHERE user_id = ?", (cost, cost, user_id))
            return True
        return False

def add_balance(user_id: int, amount: int):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT OR IGNORE INTO users (user_id, balance, total_spent) VALUES (?, 10, 0)", (user_id,))
        conn.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, user_id))

def is_payment_processed(payment_id: str) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT 1 FROM processed_payments WHERE payment_id = ?", (payment_id,)).fetchone()
        return row is not None

def record_payment(payment_id: str, user_id: int, requests_added: int):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT OR IGNORE INTO processed_payments (payment_id, user_id, requests_added) VALUES (?, ?, ?)",
                     (payment_id, user_id, requests_added))

def get_stats():
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*), SUM(total_spent) FROM users")
        users_count, spent_count = cursor.fetchone()
    return users_count or 0, spent_count or 0

def get_all_users():
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT user_id FROM users").fetchall()
    return [r[0] for r in rows]

init_db()

# 3. КЛАВИАТУРА МЕНЮ ВНИЗУ ЭКРАНА С ОТДЕЛЬНОЙ КНОПКОЙ «💳 Баланс»
main_menu_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="💳 Баланс"), KeyboardButton(text="💰 Пополнить баланс")],
        [KeyboardButton(text="👤 Мой профиль"), KeyboardButton(text="ℹ️ Помощь / Тарифы")]
    ],
    resize_keyboard=True
)

# 4. ТАРИФНЫЕ ПАКЕТЫ
PACKAGES = {
    "pack_35":  {"requests": 35,  "stars": 25,  "usdt": 0.35, "label": "35 запросов"},
    "pack_80":  {"requests": 80,  "stars": 50,  "usdt": 0.70, "label": "80 запросов"},
    "pack_180": {"requests": 180, "stars": 100, "usdt": 1.40, "label": "180 запросов"},
    "pack_500": {"requests": 500, "stars": 250, "usdt": 3.50, "label": "500 запросов"},
}

def get_buy_keyboard():
    buttons = [
        [InlineKeyboardButton(text="⭐ Оплата Telegram Stars", callback_data="buy_menu_stars")],
        [InlineKeyboardButton(text="💎 Оплата CryptoBot (USDT / TON)", callback_data="buy_menu_crypto")],
        [InlineKeyboardButton(text="❌ Закрыть", callback_data="close_menu")]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_stars_keyboard():
    buttons = [
        [InlineKeyboardButton(text="⭐ 25 Stars  ➔  35 запросов", callback_data="stars_pack_35")],
        [InlineKeyboardButton(text="⭐ 50 Stars  ➔  80 запросов", callback_data="stars_pack_80")],
        [InlineKeyboardButton(text="⭐ 100 Stars ➔ 180 запросов", callback_data="stars_pack_180")],
        [InlineKeyboardButton(text="⭐ 250 Stars ➔ 500 запросов", callback_data="stars_pack_500")],
        [InlineKeyboardButton(text="🔙 Назад к способам оплаты", callback_data="buy_menu_main")]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_crypto_keyboard():
    buttons = [
        [InlineKeyboardButton(text="💎 0.35 USDT ➔ 35 запросов", callback_data="crypto_pack_35")],
        [InlineKeyboardButton(text="💎 0.70 USDT ➔ 80 запросов", callback_data="crypto_pack_80")],
        [InlineKeyboardButton(text="💎 1.40 USDT ➔ 180 запросов", callback_data="crypto_pack_180")],
        [InlineKeyboardButton(text="💎 3.50 USDT ➔ 500 запросов", callback_data="crypto_pack_500")],
        [InlineKeyboardButton(text="🔙 Назад к способам оплаты", callback_data="buy_menu_main")]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)

# 5. СИСТЕМНЫЙ ПРОМПТ
def get_system_prompt():
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    return (
        f"Ты полезный и умный AI-ассистент в Telegram. "
        f"Текущее точное мировое время и дата: {now_utc}. "
        f"Если пользователь спрашивает время или дату в любом городе мира, "
        f"рассчитай местное время по часовому поясу относительно UTC. "
        f"Если прислан скриншот или изображение: детально изучи его, распознай текст и помоги. "
        f"Всегда отвечай вежливо и на русском языке."
    )

# 6. КОМАНДЫ И ОБРАБОТКА НИЖНИХ КНОПОК МЕНЮ
@dp.message(CommandStart())
async def start_handler(message: types.Message):
    register_user(message.from_user.id)
    balance = get_balance(message.from_user.id)
    await message.answer(
        f"Привет, {message.from_user.first_name}! Я умный AI-бот на базе ChatGPT 🤖\n\n"
        f"🎁 Вам начислено <b>10 бесплатных пробных запросов</b>!\n"
        f"Ваш текущий баланс: <b>{balance}</b> запросов.\n\n"
        f"<b>Списание запросов:</b>\n"
        f"• Текстовый вопрос: <b>1 запрос</b>\n"
        f"• Голосовое сообщение: <b>2 запроса</b>\n"
        f"• Анализ фото / скриншота: <b>3 запроса</b>\n\n"
        f"Используйте кнопки меню внизу для просмотра баланса и пополнения 👇",
        reply_markup=main_menu_keyboard,
        parse_mode="HTML"
    )

# Обработка отдельной кнопки «💳 Баланс» или команды /balance
@dp.message(F.text == "💳 Баланс")
@dp.message(Command("balance"))
async def balance_handler(message: types.Message):
    balance = get_balance(message.from_user.id)
    await message.answer(
        f"💳 <b>Ваш текущий баланс:</b>\n\n"
        f"⚡ Доступно: <b>{balance}</b> запросов к AI\n\n"
        f"Нажмите кнопку ниже, если хотите пополнить счёт 👇",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💰 Пополнить баланс", callback_data="buy_menu_main")]
        ]),
        parse_mode="HTML"
    )

# Обработка кнопки «💰 Пополнить баланс» или команды /buy
@dp.message(F.text == "💰 Пополнить баланс")
@dp.message(Command("buy"))
async def buy_handler(message: types.Message):
    balance = get_balance(message.from_user.id)
    await message.answer(
        f"💳 <b>Пополнение баланса</b>\n\n"
        f"Ваш текущий остаток: <b>{balance}</b> запросов.\n"
        f"Выберите удобный способ оплаты:",
        reply_markup=get_buy_keyboard(),
        parse_mode="HTML"
    )

# Обработка кнопки «👤 Мой профиль» или команды /profile
@dp.message(F.text == "👤 Мой профиль")
@dp.message(Command("profile"))
async def profile_handler(message: types.Message):
    balance = get_balance(message.from_user.id)
    await message.answer(
        f"👤 <b>Ваш профиль:</b>\n\n"
        f"🆔 Telegram ID: <code>{message.from_user.id}</code>\n"
        f"⚡ Доступно запросов: <b>{balance}</b>\n\n"
        f"Чтобы докупить запросы, нажмите кнопку ниже:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💰 Пополнить баланс", callback_data="buy_menu_main")]
        ]),
        parse_mode="HTML"
    )

# Обработка кнопки «ℹ️ Помощь / Тарифы»
@dp.message(F.text == "ℹ️ Помощь / Тарифы")
async def help_handler(message: types.Message):
    await message.answer(
        "ℹ️ <b>Информация и тарифы</b>\n\n"
        "• Текстовый вопрос — 1 запрос\n"
        "• Голосовое сообщение — 2 запроса\n"
        "• Анализ фото / скриншота — 3 запроса\n\n"
        "<b>Пакеты пополнения:</b>\n"
        "• 35 запросов = 25 ⭐ Stars или 0.35 USDT\n"
        "• 80 запросов = 50 ⭐ Stars или 0.70 USDT\n"
        "• 180 запросов = 100 ⭐ Stars или 1.40 USDT\n"
        "• 500 запросов = 250 ⭐ Stars или 3.50 USDT",
        parse_mode="HTML"
    )

# 7. ОБРАБОТКА ИНЛАЙН-МЕНЮ ОПЛАТЫ
@dp.callback_query(F.data == "buy_menu_main")
async def cb_buy_main(callback: types.CallbackQuery):
    balance = get_balance(callback.from_user.id)
    await callback.message.edit_text(
        f"💳 <b>Пополнение баланса</b>\n\n"
        f"Ваш текущий остаток: <b>{balance}</b> запросов.\n"
        f"Выберите способ оплаты:",
        reply_markup=get_buy_keyboard(),
        parse_mode="HTML"
    )

@dp.callback_query(F.data == "buy_menu_stars")
async def cb_buy_stars(callback: types.CallbackQuery):
    await callback.message.edit_text(
        "⭐ <b>Покупка за Telegram Stars</b>\n\n"
        "Выберите желаемый пакет запросов:",
        reply_markup=get_stars_keyboard(),
        parse_mode="HTML"
    )

@dp.callback_query(F.data == "buy_menu_crypto")
async def cb_buy_crypto(callback: types.CallbackQuery):
    if not crypto:
        await callback.answer("Оплата CryptoBot временно не настроена (проверьте токен в Render).", show_alert=True)
        return
    await callback.message.edit_text(
        "💎 <b>Покупка через CryptoBot (USDT / TON)</b>\n\n"
        "Выберите желаемый пакет запросов:",
        reply_markup=get_crypto_keyboard(),
        parse_mode="HTML"
    )

@dp.callback_query(F.data == "close_menu")
async def cb_close(callback: types.CallbackQuery):
    await callback.message.delete()

# 8. ОПЛАТА ЧЕРЕЗ TELEGRAM STARS
@dp.callback_query(F.data.startswith("stars_"))
async def process_stars_order(callback: types.CallbackQuery):
    pack_key = callback.data.replace("stars_", "")
    pack = PACKAGES.get(pack_key)
    if not pack:
        await callback.answer("Ошибка пакета")
        return
        
    prices = [LabeledPrice(label=pack["label"], amount=pack["stars"])]
    await callback.message.answer_invoice(
        title=f"Пакет {pack['requests']} запросов",
        description=f"Пополнение баланса AI-бота на {pack['requests']} запросов",
        prices=prices,
        provider_token="",  # Для Stars всегда пустая строка
        payload=f"stars_{callback.from_user.id}_{pack['requests']}_{pack_key}",
        currency="XTR"
    )
    await callback.answer()

@dp.pre_checkout_query()
async def process_pre_checkout(pre_checkout_query: PreCheckoutQuery):
    await pre_checkout_query.answer(ok=True)

@dp.message(F.successful_payment)
async def process_successful_payment(message: types.Message):
    sp = message.successful_payment
    payload_parts = sp.invoice_payload.split("_")
    if len(payload_parts) >= 3 and payload_parts[0] == "stars":
        user_id = int(payload_parts[1])
        requests_count = int(payload_parts[2])
        payment_id = f"tgstars_{sp.telegram_payment_charge_id}"
        
        if not is_payment_processed(payment_id):
            add_balance(user_id, requests_count)
            record_payment(payment_id, user_id, requests_count)
            new_bal = get_balance(user_id)
            await message.answer(
                f"🎉 <b>Оплата через Telegram Stars прошла успешно!</b>\n\n"
                f"Вам начислено: <b>+{requests_count}</b> запросов.\n"
                f"Ваш текущий баланс: <b>{new_bal}</b> запросов. Приятного пользования!",
                parse_mode="HTML"
            )

# 9. ОПЛАТА ЧЕРЕЗ CRYPTOBOT
@dp.callback_query(F.data.startswith("crypto_"))
async def process_crypto_order(callback: types.CallbackQuery):
    if not crypto:
        await callback.answer("CryptoBot не подключен")
        return
    pack_key = callback.data.replace("crypto_", "")
    pack = PACKAGES.get(pack_key)
    if not pack:
        await callback.answer("Ошибка пакета")
        return

    try:
        invoice = await crypto.create_invoice(
            asset="USDT",
            amount=pack["usdt"],
            description=f"Пополнение баланса на {pack['requests']} запросов",
            payload=f"crypto_{callback.from_user.id}_{pack['requests']}_{pack_key}"
        )
        
        pay_kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"💳 Оплатить {pack['usdt']} USDT в @CryptoBot", url=invoice.bot_invoice_url)],
            [InlineKeyboardButton(text="🔄 Проверить оплату", callback_data=f"checkpay_{invoice.invoice_id}_{pack['requests']}")],
            [InlineKeyboardButton(text="🔙 Отмена", callback_data="buy_menu_crypto")]
        ])
        
        await callback.message.edit_text(
            f"💎 <b>Счёт на оплату сформирован!</b>\n\n"
            f"Пакет: <b>{pack['requests']} запросов</b>\n"
            f"Сумма: <b>{pack['usdt']} USDT</b> (в CryptoBot можно оплатить и монетой TON)\n\n"
            f"1. Нажмите кнопку оплаты ниже и подтвердите перевод.\n"
            f"2. После подтверждения нажмите «Проверить оплату».",
            reply_markup=pay_kb,
            parse_mode="HTML"
        )
    except Exception as e:
        print(f"Ошибка создания CryptoBot инвойса: {e}")
        await callback.answer("Ошибка при создании счета CryptoBot. Попробуйте позже.", show_alert=True)

@dp.callback_query(F.data.startswith("checkpay_"))
async def check_crypto_payment(callback: types.CallbackQuery):
    parts = callback.data.split("_")
    invoice_id = int(parts[1])
    requests_count = int(parts[2])
    
    try:
        invoices = await crypto.get_invoices(invoice_ids=invoice_id)
        target = invoices[0] if isinstance(invoices, list) else invoices
        
        if target and target.status == "paid":
            pay_id = f"crypto_{invoice_id}"
            if not is_payment_processed(pay_id):
                add_balance(callback.from_user.id, requests_count)
                record_payment(pay_id, callback.from_user.id, requests_count)
                new_bal = get_balance(callback.from_user.id)
                await callback.message.edit_text(
                    f"🎉 <b>Оплата криптовалютой получена!</b>\n\n"
                    f"Начислено: <b>+{requests_count}</b> запросов.\n"
                    f"Ваш баланс: <b>{new_bal}</b> запросов.",
                    parse_mode="HTML"
                )
            else:
                await callback.answer("Этот счёт уже был зачислен ранее!", show_alert=True)
        else:
            await callback.answer("⏳ Оплата ещё не поступила. Попробуйте через несколько секунд после перевода.", show_alert=True)
    except Exception as e:
        print(f"Ошибка проверки инвойса: {e}")
        await callback.answer("Не удалось проверить счет. Попробуйте через минуту.", show_alert=True)

# 10. АДМИН-ПАНЕЛЬ (/admin)
admin_keyboard = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="📊 Статистика", callback_data="admin_stats")],
    [InlineKeyboardButton(text="📢 Рассылка", callback_data="admin_broadcast")],
    [InlineKeyboardButton(text="❌ Закрыть", callback_data="close_menu")]
])

class BroadcastState(StatesGroup):
    waiting_for_text = State()

@dp.message(Command("admin"))
async def admin_cmd(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer("👑 <b>Панель администратора:</b>", reply_markup=admin_keyboard, parse_mode="HTML")

@dp.callback_query(F.data == "admin_stats")
async def stats_callback(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        return
    users_count, spent_count = get_stats()
    await callback.message.edit_text(
        f"📊 <b>Статистика:</b>\n\n"
        f"👥 Всего пользователей: <b>{users_count}</b>\n"
        f"⚡ Всего обработано запросов: <b>{spent_count}</b>",
        reply_markup=admin_keyboard,
        parse_mode="HTML"
    )

@dp.callback_query(F.data == "admin_broadcast")
async def broadcast_callback(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        return
    await state.set_state(BroadcastState.waiting_for_text)
    await callback.message.answer("✏️ Введите текст для рассылки всем пользователям:")

@dp.message(BroadcastState.waiting_for_text)
async def process_broadcast(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    users = get_all_users()
    sent_count = 0
    status_msg = await message.answer(f"⏳ Рассылаю для {len(users)} чел...")
    for uid in users:
        try:
            await bot.send_message(chat_id=uid, text=message.text)
            sent_count += 1
            await asyncio.sleep(0.05)
        except Exception:
            pass
    await status_msg.edit_text(f"✅ Рассылка завершена!\nДоставлено: {sent_count} из {len(users)}")

# 11. ОБРАБОТКА МЕДИА С ПРОВЕРКОЙ БАЛАНСА

def check_and_notify_balance(user_id: int, cost: int) -> bool:
    if spend_balance(user_id, cost):
        return True
    return False

# Анализ фото (стоимость: 3 запроса)
@dp.message(F.photo)
async def photo_handler(message: types.Message):
    cost = 3
    if not check_and_notify_balance(message.from_user.id, cost):
        bal = get_balance(message.from_user.id)
        await message.answer(
            f"❌ <b>Недостаточно запросов на балансе!</b>\n\n"
            f"Для анализа фото требуется: <b>3 запроса</b>\n"
            f"У вас осталось: <b>{bal}</b>\n\n"
            f"Нажмите кнопку ниже, чтобы пополнить баланс:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="💰 Пополнить баланс", callback_data="buy_menu_main")]
            ]),
            parse_mode="HTML"
        )
        return

    await message.bot.send_chat_action(chat_id=message.chat.id, action="typing")
    try:
        photo = message.photo[-1]
        telegram_file = await bot.get_file(photo.file_id)
        image_stream = io.BytesIO()
        await bot.download_file(telegram_file.file_path, destination=image_stream)
        base64_img = base64.b64encode(image_stream.getvalue()).decode("utf-8")
        user_caption = message.caption or "Изучи это изображение и подробно ответь."

        response = await ai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": get_system_prompt()},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_caption},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64_img}"}}
                    ]
                }
            ],
            max_tokens=1000
        )
        rem_bal = get_balance(message.from_user.id)
        await message.answer(f"{response.choices[0].message.content}\n\n<i>(Списано 3 запроса. Остаток: {rem_bal})</i>", parse_mode="HTML")
    except Exception as e:
        print(f"Ошибка фото: {e}")
        add_balance(message.from_user.id, cost)
        await message.answer("Произошла ошибка при анализе изображения. Запросы возвращены.")

# Голосовые сообщения (стоимость: 2 запроса)
@dp.message(F.voice)
async def voice_handler(message: types.Message):
    cost = 2
    if not check_and_notify_balance(message.from_user.id, cost):
        bal = get_balance(message.from_user.id)
        await message.answer(
            f"❌ <b>Недостаточно запросов на балансе!</b>\n\n"
            f"Для голосового сообщения требуется: <b>2 запроса</b>\n"
            f"У вас осталось: <b>{bal}</b>\n\n"
            f"Нажмите кнопку ниже для пополнения:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="💰 Пополнить баланс", callback_data="buy_menu_main")]
            ]),
            parse_mode="HTML"
        )
        return

    await message.bot.send_chat_action(chat_id=message.chat.id, action="typing")
    try:
        telegram_file = await bot.get_file(message.voice.file_id)
        audio_data = io.BytesIO()
        await bot.download_file(telegram_file.file_path, destination=audio_data)
        audio_data.seek(0)

        transcription = await ai_client.audio.transcriptions.create(
            model="whisper-1",
            file=("voice.ogg", audio_data.getvalue(), "audio/ogg")
        )
        user_text = transcription.text.strip()
        if not user_text:
            add_balance(message.from_user.id, cost)
            await message.answer("Не удалось расслышать речь. Попробуйте еще раз.")
            return

        response = await ai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": get_system_prompt()},
                {"role": "user", "content": user_text}
            ],
            max_tokens=800
        )
        rem_bal = get_balance(message.from_user.id)
        await message.answer(
            f"🗣 <b>Вы спросили:</b>\n<i>«{user_text}»</i>\n\n"
            f"🤖 <b>Ответ:</b>\n{response.choices[0].message.content}\n\n"
            f"<i>(Списано 2 запроса. Остаток: {rem_bal})</i>",
            parse_mode="HTML"
        )
    except Exception as e:
        print(f"Ошибка голосового: {e}")
        add_balance(message.from_user.id, cost)
        await message.answer("Ошибка при обработке голосового сообщения. Запросы возвращены.")

# Текстовые сообщения (стоимость: 1 запрос)
@dp.message(F.text)
async def text_handler(message: types.Message):
    user_text = message.text.strip()
    if not user_text:
        return

    cost = 1
    if not check_and_notify_balance(message.from_user.id, cost):
        bal = get_balance(message.from_user.id)
        await message.answer(
            f"❌ <b>Ваши запросы закончились!</b>\n\n"
            f"Текущий баланс: <b>{bal}</b> запросов.\n"
            f"Нажмите кнопку <b>«💰 Пополнить баланс»</b> внизу, чтобы докупить запросы:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="💰 Пополнить баланс", callback_data="buy_menu_main")]
            ]),
            parse_mode="HTML"
        )
        return

    await message.bot.send_chat_action(chat_id=message.chat.id, action="typing")
    try:
        response = await ai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": get_system_prompt()},
                {"role": "user", "content": user_text}
            ],
            max_tokens=800
        )
        rem_bal = get_balance(message.from_user.id)
        await message.answer(f"{response.choices[0].message.content}\n\n<i>(Остаток: {rem_bal} запр.)</i>", parse_mode="HTML")
    except Exception as e:
        print(f"Ошибка текста: {e}")
        add_balance(message.from_user.id, cost)
        await message.answer("Ошибка связи с нейросетью. Запрос возвращен на баланс.")

# 12. ВЕБ-СЕРВЕР 24/7
async def health_check(request: web.Request):
    return web.Response(text="Bot is running!")

async def main():
    app = web.Application()
    app.router.add_get("/", health_check)

    runner = web.AppRunner(app)
    await runner.setup()

    port = int(os.getenv("PORT", "8080"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

    print("Бот успешно запущен!")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
