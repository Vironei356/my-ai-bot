import os
import io
import sqlite3
import asyncio

from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart, Command
from openai import AsyncOpenAI


TELEGRAM_TOKEN = os.getenv("BOT_TOKEN")
OPENAI_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_BASE_URL = os.getenv(
    "OPENAI_BASE_URL",
    "https://api.proxyapi.ru/openai/v1"
)

if not TELEGRAM_TOKEN:
    raise RuntimeError("На Render не задана переменная BOT_TOKEN")
if not OPENAI_KEY:
    raise RuntimeError("На Render не задана переменная OPENAI_API_KEY")


bot = Bot(token=TELEGRAM_TOKEN)
dp = Dispatcher()
ai_client = AsyncOpenAI(
    api_key=OPENAI_KEY,
    base_url=OPENAI_BASE_URL
)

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
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id) VALUES (?)",
            (user_id,)
        )


def add_request(user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id) VALUES (?)",
            (user_id,)
        )
        conn.execute(
            "UPDATE users SET total_requests = total_requests + 1 "
            "WHERE user_id = ?",
            (user_id,)
        )


def get_user_requests(user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT total_requests FROM users WHERE user_id = ?",
            (user_id,)
        ).fetchone()
    return row[0] if row else None


init_db()


@dp.message(CommandStart())
async def start_handler(message: types.Message):
    register_user(message.from_user.id)
    await message.answer(
        "Привет! Я AI-бот 🤖\n\n"
        "Напишите вопрос текстом или отправьте голосовое сообщение."
    )


@dp.message(Command("profile"))
async def profile_handler(message: types.Message):
    requests_count = get_user_requests(message.from_user.id)

    if requests_count is None:
        register_user(message.from_user.id)
        requests_count = 0

    await message.answer(
        "👤 Ваш профиль\n\n"
        f"🆔 Telegram ID: {message.from_user.id}\n"
        f"💬 Запросов к ИИ: {requests_count}"
    )


@dp.message(F.voice)
async def voice_handler(message: types.Message):
    await message.bot.send_chat_action(
        chat_id=message.chat.id,
        action="typing"
    )

    try:
        telegram_file = await bot.get_file(message.voice.file_id)
        audio_data = io.BytesIO()
        await bot.download_file(
            telegram_file.file_path,
            destination=audio_data
        )
        audio_data.seek(0)

        transcription = await ai_client.audio.transcriptions.create(
            model="whisper-1",
            file=("voice.ogg", audio_data.getvalue(), "audio/ogg")
        )
        user_text = transcription.text.strip()

        if not user_text:
            await message.answer("Не удалось распознать речь. Попробуйте записать ещё раз.")
            return

        response = await ai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {
                    "role": "system",
                    "content": "Ты полезный и вежливый AI-ассистент. Отвечай на русском, если пользователь пишет по-русски."
                },
                {"role": "user", "content": user_text}
            ],
            max_tokens=800
        )

        answer = response.choices[0].message.content
        if not answer:
            answer = "Не удалось получить текстовый ответ. Попробуйте ещё раз."

        add_request(message.from_user.id)
        await message.answer(
            f"🗣 Вы сказали: «{user_text}»\n\n🤖 Ответ:\n{answer}"
        )

    except Exception as e:
        print(f"Ошибка обработки голосового: {e}")
        await message.answer(
            "Не получилось обработать голосовое сообщение. "
            "Проверьте логи Render или попробуйте отправить текстом."
        )


@dp.message(F.text)
async def text_handler(message: types.Message):
    user_text = message.text.strip()

    if not user_text:
        return

    await message.bot.send_chat_action(
        chat_id=message.chat.id,
        action="typing"
    )

    try:
        response = await ai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {
                    "role": "system",
                    "content": "Ты полезный и вежливый AI-ассистент. Отвечай на русском, если пользователь пишет по-русски."
                },
                {"role": "user", "content": user_text}
            ],
            max_tokens=800
        )

        answer = response.choices[0].message.content
        if not answer:
            answer = "Не удалось получить ответ. Попробуйте задать вопрос иначе."

        add_request(message.from_user.id)
        await message.answer(answer)

    except Exception as e:
        print(f"Ошибка запроса к нейросети: {e}")
        await message.answer(
            "Не удалось получить ответ от нейросети. Попробуйте позже."
        )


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

    print("Бот запущен")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
