import os
import io
import asyncio
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart
from openai import AsyncOpenAI

# Читаем ключи из настроек Render
TELEGRAM_TOKEN = os.getenv("BOT_TOKEN")
OPENAI_KEY = os.getenv("OPENAI_API_KEY")
BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.proxyapi.ru/openai/v1")

bot = Bot(token=TELEGRAM_TOKEN)
dp = Dispatcher()
ai_client = AsyncOpenAI(api_key=OPENAI_KEY, base_url=BASE_URL)

@dp.message(CommandStart())
async def start_cmd(message: types.Message):
    await message.answer(
        "Привет! Я бот с искусственным интеллектом ChatGPT 🤖\n\n"
        "Вы можете:\n"
        "✍️ Написать мне вопрос текстом\n"
        "🎤 Отправить голосовое сообщение!"
    )

# 1. ОБРАБОТКА ГОЛОСОВЫХ СООБЩЕНИЙ
@dp.message(F.voice)
async def voice_handler(message: types.Message):
    await message.bot.send_chat_action(chat_id=message.chat.id, action="typing")
    try:
        # Скачиваем голосовой файл из Telegram в память
        file_id = message.voice.file_id
        file = await bot.get_file(file_id)
        file_in_memory = io.BytesIO()
        await bot.download_file(file.file_path, destination=file_in_memory)
        
        # Отправляем в Whisper для расшифровки голоса в текст
        transcription = await ai_client.audio.transcriptions.create(
            model="whisper-1",
            file=("voice.ogg", file_in_memory.getvalue(), "audio/ogg")
        )
        user_text = transcription.text

        # Отправляем распознанный текст в ChatGPT
        response = await ai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": "Ты полезный и вежливый AI-ассистент в Telegram."},
                {"role": "user", "content": user_text}
            ],
            max_tokens=800
        )
        answer = response.choices[0].message.content

        # Отправляем результат: что распознали и сам ответ
        await message.answer(
            f"🗣 <b>Вы спросили:</b>\n<i>«{user_text}»</i>\n\n"
            f"🤖 <b>Ответ:</b>\n{answer}",
            parse_mode="HTML"
        )

    except Exception as e:
        await message.answer("Не удалось распознать голосовое сообщение. Попробуйте ещё раз.")
        print(f"Ошибка голосового: {e}")

# 2. ОБРАБОТКА ОБЫЧНОГО ТЕКСТА
@dp.message(F.text)
async def text_handler(message: types.Message):
    await message.bot.send_chat_action(chat_id=message.chat.id, action="typing")
    try:
        response = await ai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": "Ты полезный и вежливый AI-ассистент в Telegram."},
                {"role": "user", "content": message.text}
            ],
            max_tokens=800
        )
        answer = response.choices[0].message.content
        await message.answer(answer)
    except Exception as e:
        await message.answer("Произошла ошибка при ответе нейросети. Попробуйте еще раз позже.")
        print(f"Ошибка текста: {e}")

# 3. МИНИ-СЕРВЕР ДЛЯ РАБОТЫ 24/7 НА RENDER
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
