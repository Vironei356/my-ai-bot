import os
import io
import sqlite3
import asyncio
from datetime import datetime, timezone
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart, Command
from openai import AsyncOpenAI

TELEGRAM_TOKEN = os.getenv("BOT_TOKEN")
OPENAI_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.proxyapi.ru/openai/v1")

if not TELEGRAM_TOKEN:
    raise RuntimeError("На Render не задана переменная BOT_TOKEN")
if not OPENAI_KEY:
    raise RuntimeError("На Render не задана переменная OPENAI_API_KEY")

bot = Bot(token=TELEGRAM_TOKEN)
dp = Dispatcher()
ai_client = AsyncOpenAI(api_key=OPENAI_KEY, base_url=OPENAI_BASE_URL)

DB_PATH = "bot_users.db"

def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                total_requests INTEGER NOT NULL DEFAULT 0
            )
        """)

def register_user(user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))

def add_request(user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
        conn.execute("UPDATE users SET total_requests = total_requests + 1 WHERE user_id = ?", (user_id,))

def get_user_requests(user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT total_requests FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return row[0] if row else 0

init_db()

# Функция генерации системного промпта с точным временем серверов
def get_system_prompt():
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    return (
        f"Ты полезный и умный AI-ассистент в Telegram. "
        f"Текущее точное мировое время и дата прямо сейчас: {now_utc}. "
        f"Если пользователь спрашивает текущее время или дату в любом городе или стране мира "
        f"(например, в Чикаго, Ярославле, Москве, Нью-Йорке, Токио и т.д.), "
        f"рассчитай точное местное время, исходя из часового пояса города относительно переданного времени UTC, "
        f"с учетом зимнего/летнего времени, и назови точный час и минуту. "
        f"Всегда отвечай вежливо и на русском языке."
    )

@dp.message(CommandStart())
async def start_handler(message: types.Message):
    register_user(message.from_user.id)
    await message.answer(
        "Привет! Я умный AI-бот с искусственным интеллектом 🤖\n\n"
        "Вы можете:\n"
        "✍️ Написать вопрос текстом (включая «Сколько времени в Чикаго или Ярославле?»)\n"
        "🎤 Отправить голосовое сообщение!\n\n"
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

# 1. ОБРАБОТКА ГОЛОСОВЫХ СООБЩЕНИЙ
@dp.message(F.voice)
async def voice_handler(message: types.Message):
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
        add_request(message.from_user.id)
        await message.answer(
            f"🗣 <b>Вы спросили:</b>\n<i>«{user_text}»</i>\n\n🤖 <b>Ответ:</b>\n{answer}",
            parse_mode="HTML"
        )
    except Exception as e:
        print(f"Ошибка голосового: {e}")
        await message.answer("Произошла ошибка при обработке голосового сообщения.")

# 2. ОБРАБОТКА ТЕКСТОВЫХ СООБЩЕНИЙ
@dp.message(F.text)
async def text_handler(message: types.Message):
    user_text = message.text.strip()
    if not user_text:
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
        answer = response.choices[0].message.content
        add_request(message.from_user.id)
        await message.answer(answer)
    except Exception as e:
        print(f"Ошибка текста: {e}")
        await message.answer("Произошла ошибка при ответе нейросети. Попробуйте позже.")

# Мини-сервер для поддержания работы 24/7 на Render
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
