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
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from openai import AsyncOpenAI

# 1. Чтение системных переменных окружения из Render
TELEGRAM_TOKEN = os.getenv("BOT_TOKEN")
OPENAI_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.proxyapi.ru/openai/v1")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

if not TELEGRAM_TOKEN:
    raise RuntimeError("На Render не задана переменная BOT_TOKEN")
if not OPENAI_KEY:
    raise RuntimeError("На Render не задана переменная OPENAI_API_KEY")

bot = Bot(token=TELEGRAM_TOKEN)
dp = Dispatcher()
ai_client = AsyncOpenAI(api_key=OPENAI_KEY, base_url=OPENAI_BASE_URL)

# 2. Локальная база данных SQLite
DB_PATH = "bot_users.db"

def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                total_requests INTEGER NOT NULL DEFAULT 0
            )
        """)

def add_user_action(user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
        conn.execute("UPDATE users SET total_requests = total_requests + 1 WHERE user_id = ?", (user_id,))

def get_user_requests(user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT total_requests FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return row[0] if row else 0

def get_stats():
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*), SUM(total_requests) FROM users")
        users_count, req_count = cursor.fetchone()
    return users_count or 0, req_count or 0

def get_all_users():
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT user_id FROM users").fetchall()
    return [r[0] for r in rows]

init_db()

# 3. Инструкция для нейросети (Текущее мировое время + зрение)
def get_system_prompt():
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    return (
        f"Ты полезный и умный AI-ассистент в Telegram. "
        f"Текущее точное мировое время и дата прямо сейчас: {now_utc}. "
        f"Если пользователь спрашивает текущее время или дату в любом городе или стране мира "
        f"(например, в Чикаго, Ярославле, Москве, Нью-Йорке, Токио и т.д.), "
        f"рассчитай точное местное время, исходя из часового пояса города относительно переданного времени UTC, "
        f"с учетом зимнего/летнего времени, и назови точный час и минуту. "
        f"Если пользователь прислал изображение или скриншот: внимательно изучи его, "
        f"прочитай текст, реши задачу, объясни интерфейс или найди ошибку. "
        f"Всегда отвечай вежливо и на русском языке."
    )

# 4. Клавиатуры для Админ-панели
admin_keyboard = InlineKeyboardMarkup(
    inline_keyboard=[
        [InlineKeyboardButton(text="📊 Статистика", callback_data="admin_stats")],
        [InlineKeyboardButton(text="📢 Сделать рассылку", callback_data="admin_broadcast")],
        [InlineKeyboardButton(text="❌ Закрыть", callback_data="admin_close")]
    ]
)

class BroadcastState(StatesGroup):
    waiting_for_text = State()

# 5. Обработка команды /admin (Только для вас)
@dp.message(Command("admin"))
async def admin_cmd(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer(
        "👑 <b>Панель администратора</b>\n\nВыберите действие в меню ниже:",
        reply_markup=admin_keyboard,
        parse_mode="HTML"
    )

@dp.callback_query(F.data == "admin_stats")
async def stats_callback(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        return
    users_count, req_count = get_stats()
    await callback.message.edit_text(
        f"📊 <b>Статистика бота:</b>\n\n"
        f"👥 Всего пользователей: <b>{users_count}</b>\n"
        f"💬 Обработано запросов к ИИ: <b>{req_count}</b>",
        reply_markup=admin_keyboard,
        parse_mode="HTML"
    )

@dp.callback_query(F.data == "admin_broadcast")
async def broadcast_callback(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        return
    await state.set_state(BroadcastState.waiting_for_text)
    await callback.message.answer("✏️ Напишите текст сообщения для рассылки всем пользователям:")

@dp.message(BroadcastState.waiting_for_text)
async def process_broadcast(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    users = get_all_users()
    sent_count = 0
    status_msg = await message.answer(f"⏳ Начинаю рассылку для {len(users)} чел...")
    for uid in users:
        try:
            await bot.send_message(chat_id=uid, text=message.text)
            sent_count += 1
            await asyncio.sleep(0.05)
        except Exception:
            pass
    await status_msg.edit_text(f"✅ Рассылка завершена!\nДоставлено: {sent_count} из {len(users)}")

@dp.callback_query(F.data == "admin_close")
async def close_callback(callback: types.CallbackQuery):
    if callback.from_user.id == ADMIN_ID:
        await callback.message.delete()

# 6. Базовые команды пользователей (/start, /profile)
@dp.message(CommandStart())
async def start_handler(message: types.Message):
    add_user_action(message.from_user.id)
    await message.answer(
        "Привет! Я умный AI-бот с искусственным интеллектом 🤖\n\n"
        "Вы можете:\n"
        "✍️ Написать вопрос текстом (включая точное время в любом городе)\n"
        "🎤 Отправить голосовое сообщение\n"
        "📸 Прислать фото или скриншот — я внимательно изучу и помогу!\n\n"
        "Команда /profile покажет вашу статистику."
    )

@dp.message(Command("profile"))
async def profile_handler(message: types.Message):
    requests_count = get_user_requests(message.from_user.id)
    await message.answer(
        "👤 <b>Ваш профиль:</b>\n\n"
        f"🆔 Ваш Telegram ID: <code>{message.from_user.id}</code>\n"
        f"💬 Запросов к ИИ: <b>{requests_count}</b>",
        parse_mode="HTML"
    )

# 7. Обработка фото и скриншотов (Vision)
@dp.message(F.photo)
async def photo_handler(message: types.Message):
    add_user_action(message.from_user.id)
    await message.bot.send_chat_action(chat_id=message.chat.id, action="typing")
    try:
        photo = message.photo[-1]
        telegram_file = await bot.get_file(photo.file_id)
        image_stream = io.BytesIO()
        await bot.download_file(telegram_file.file_path, destination=image_stream)
        
        base64_img = base64.b64encode(image_stream.getvalue()).decode("utf-8")
        user_caption = message.caption or "Внимательно изучи это изображение или скриншот и помоги мне, объясни что делать или реши задачу."

        response = await ai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": get_system_prompt()},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_caption},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/jpeg;base64,{base64_img}"
                            }
                        }
                    ]
                }
            ],
            max_tokens=1000
        )
        answer = response.choices[0].message.content
        await message.answer(answer)
    except Exception as e:
        print(f"Ошибка фото: {e}")
        await message.answer("Произошла ошибка при анализе изображения. Попробуйте еще раз.")

# 8. Обработка голосовых сообщений (Whisper + ChatGPT)
@dp.message(F.voice)
async def voice_handler(message: types.Message):
    add_user_action(message.from_user.id)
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

        answer = response.choices[0].message.content
        await message.answer(
            f"🗣 <b>Вы спросили:</b>\n<i>«{user_text}»</i>\n\n🤖 <b>Ответ:</b>\n{answer}",
            parse_mode="HTML"
        )
    except Exception as e:
        print(f"Ошибка голосового: {e}")
        await message.answer("Произошла ошибка при обработке голосового сообщения.")

# 9. Обработка обычного текста
@dp.message(F.text)
async def text_handler(message: types.Message):
    user_text = message.text.strip()
    if not user_text:
        return

    add_user_action(message.from_user.id)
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
        answer = response.choices[0].message.content
        await message.answer(answer)
    except Exception as e:
        print(f"Ошибка текста: {e}")
        await message.answer("Произошла ошибка при ответе нейросети. Попробуйте позже.")

# 10. Встроенный сервер для поддержания работы 24/7 на Render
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

    print("Бот успешно запущен и готов к работе!")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
