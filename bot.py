import os
import io
import sqlite3
import asyncio
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from openai import AsyncOpenAI

TELEGRAM_TOKEN = os.getenv("BOT_TOKEN")
OPENAI_KEY = os.getenv("OPENAI_API_KEY")
BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.proxyapi.ru/openai/v1")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

bot = Bot(token=TELEGRAM_TOKEN)
dp = Dispatcher()
ai_client = AsyncOpenAI(api_key=OPENAI_KEY, base_url=BASE_URL)

def init_db():
    conn = sqlite3.connect("bot_users.db")
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            total_requests INTEGER DEFAULT 0
        )
    """)
    conn.commit()
    conn.close()

def add_user(user_id):
    conn = sqlite3.connect("bot_users.db")
    cursor = conn.cursor()
    cursor.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
    cursor.execute("UPDATE users SET total_requests = total_requests + 1 WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()

def get_stats():
    conn = sqlite3.connect("bot_users.db")
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*), SUM(total_requests) FROM users")
    users_count, requests_count = cursor.fetchone()
    conn.close()
    return users_count or 0, requests_count or 0

def get_all_users():
    conn = sqlite3.connect("bot_users.db")
    cursor = conn.cursor()
    cursor.execute("SELECT user_id FROM users")
    rows = cursor.fetchall()
    conn.close()
    return [r[0] for r in rows]

init_db()

admin_keyboard = InlineKeyboardMarkup(
    inline_keyboard=[
        [InlineKeyboardButton(text="📊 Статистика", callback_data="admin_stats")],
        [InlineKeyboardButton(text="📢 Сделать рассылку", callback_data="admin_broadcast")],
        [InlineKeyboardButton(text="❌ Закрыть", callback_data="admin_close")]
    ]
)

class BroadcastState(StatesGroup):
    waiting_for_text = State()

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

@dp.message(CommandStart())
async def start_cmd(message: types.Message):
    add_user(message.from_user.id)
    await message.answer(
        "Привет! Я бот с искусственным интеллектом ChatGPT 🤖\n\n"
        "Напишите мне любой вопрос или отправьте голосовое сообщение! 🎙"
    )

@dp.message(F.voice)
async def voice_handler(message: types.Message):
    add_user(message.from_user.id)
    await message.bot.send_chat_action(chat_id=message.chat.id, action="typing")
    try:
        file = await bot.get_file(message.voice.file_id)
        file_bytes = io.BytesIO()
        await bot.download_file(file.file_path, destination=file_bytes)
        transcription = await ai_client.audio.transcriptions.create(
            model="whisper-1",
            file=("voice.ogg", file_bytes.getvalue(), "audio/ogg")
        )
        user_text = transcription.text
        response = await ai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": "Ты полезный и вежливый AI-ассистент."},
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
        await message.answer("Не удалось обработать голосовое. Попробуйте еще раз.")
        print(f"Ошибка: {e}")

@dp.message(F.text)
async def text_handler(message: types.Message):
    add_user(message.from_user.id)
    await message.bot.send_chat_action(chat_id=message.chat.id, action="typing")
    try:
        response = await ai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": "Ты полезный и вежливый AI-ассистент."},
                {"role": "user", "content": message.text}
            ],
            max_tokens=800
        )
        answer = response.choices[0].message.content
        await message.answer(answer)
    except Exception as e:
        await message.answer("Произошла ошибка при ответе нейросети. Попробуйте позже.")
        print(f"Ошибка: {e}")

async def handle_ping(request):
    return web.Response(text="Bot is running!")

async def main():
    app = web.Application()
    app.router.add_get("/", handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print("Бот успешно запущен!")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
