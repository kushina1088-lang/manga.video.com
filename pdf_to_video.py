import asyncio
import logging
import os
import subprocess
from pathlib import Path
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiogram.enums import ChatAction
import fitz  # PyMuPDF
import edge_tts

# SOZLAMALAR
BOT_TOKEN = os.getenv("BOT_TOKEN")
PORT = int(os.getenv("PORT", "10000"))
VOICE = "uz-UZ-SardorNeural"
WORK_DIR = Path("bot_storage")
WORK_DIR.mkdir(exist_ok=True)

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable topilmadi!")

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


def extract_pdf_content(pdf_path: Path):
    doc = fitz.open(pdf_path)
    image_paths = []
    full_text = []

    for i, page in enumerate(doc):
        pix = page.get_pixmap(dpi=150)
        img_path = WORK_DIR / f"page_{i:03d}.png"
        pix.save(str(img_path))
        image_paths.append(img_path)

        text = page.get_text("text").strip()
        if text:
            full_text.append(text)

    doc.close()
    return image_paths, " ".join(full_text)


async def generate_audio_and_subtitles(text: str, audio_path: Path, srt_path: Path):
    words = text.split()
    if len(words) > 220:
        text = " ".join(words[:220]) + "..."

    communicate = edge_tts.Communicate(text, VOICE)
    submaker = edge_tts.SubMaker()

    with open(audio_path, "wb") as audio_file:
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                audio_file.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                submaker.feed(chunk)

    with open(srt_path, "w", encoding="utf-8") as srt_file:
        srt_file.write(submaker.get_srt())


def get_audio_duration(audio_path: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(audio_path)
    ]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return float(result.stdout.strip())


def build_video(image_paths: list[Path], audio_path: Path, srt_path: Path, output_path: Path):
    duration = get_audio_duration(audio_path)
    duration_per_img = duration / max(len(image_paths), 1)

    list_file = WORK_DIR / "images.txt"
    with open(list_file, "w", encoding="utf-8") as f:
        for img in image_paths:
            abs_img = str(img.resolve()).replace("\\", "/")
            f.write(f"file '{abs_img}'\n")
            f.write(f"duration {duration_per_img:.3f}\n")
        last_img = str(image_paths[-1].resolve()).replace("\\", "/")
        f.write(f"file '{last_img}'\n")

    srt_escaped = str(srt_path.resolve()).replace("\\", "/").replace(":", "\\:")

    cmd = [
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0", "-i", str(list_file),
        "-i", str(audio_path),
        "-vf", f"scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2,subtitles='{srt_escaped}':force_style='FontSize=18,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Alignment=2,MarginV=40'",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-shortest",
        str(output_path)
    ]
    subprocess.run(cmd, check=True)


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    welcome_text = (
        "Salom! Xush kelibsiz! Menga manga yoki manhva PDF sini "
        "tashlang. Men o'shani subtitr bilan video qilib, "
        "ovozlashtirib sizga qaytarib tashlab beraman."
    )
    await message.answer(welcome_text)


@dp.message(F.document)
async def handle_pdf(message: types.Message):
    doc = message.document
    if not doc.file_name or not doc.file_name.lower().endswith(".pdf"):
        await message.answer("Iltimos, faqat PDF fayl yuboring!")
        return

    status_msg = await message.answer("Fayl qabul qilindi, ish jarayoni boshlandi...")
    await bot.send_chat_action(chat_id=message.chat.id, action=ChatAction.UPLOAD_VIDEO)

    try:
        pdf_path = WORK_DIR / f"{doc.file_id}.pdf"
        await bot.download(doc, destination=str(pdf_path))

        await bot.edit_message_text("1/3: Sahifalar ajratilmoqda...", chat_id=message.chat.id, message_id=status_msg.message_id)
        images, text = extract_pdf_content(pdf_path)

        if not text:
            await message.answer("Diqqat: PDF ichida matn qatlami topilmadi. Bu rasm ko'rinishidagi skanerlangan fayl bo'lishi mumkin.")
            return

        audio_path = WORK_DIR / f"{doc.file_id}.mp3"
        srt_path = WORK_DIR / f"{doc.file_id}.srt"
        output_video = WORK_DIR / f"{doc.file_id}_output.mp4"

        await bot.edit_message_text("2/3: O'zbekcha diktor ovozi va subtitr yaratilmoqda...", chat_id=message.chat.id, message_id=status_msg.message_id)
        await generate_audio_and_subtitles(text, audio_path, srt_path)

        await bot.edit_message_text("3/3: Video montaj qilinmoqda...", chat_id=message.chat.id, message_id=status_msg.message_id)
        build_video(images, audio_path, srt_path, output_video)

        await bot.edit_message_text("Video tayyor! Yuborilmoqda...", chat_id=message.chat.id, message_id=status_msg.message_id)
        await bot.send_video(chat_id=message.chat.id, video=types.FSInputFile(str(output_video)))
        await status_msg.delete()

    except Exception as e:
        await message.answer(f"Xatolik yuz berdi: {str(e)}")
    finally:
        for temp_file in WORK_DIR.glob(f"{doc.file_id}*"):
            try:
                temp_file.unlink()
            except OSError:
                pass


async def health_handler(request: web.Request) -> web.Response:
    return web.Response(text="OK")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logging.info(f"Health server listening on port {PORT}")


async def main():
    await start_web_server()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
