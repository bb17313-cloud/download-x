import os
import re
import tempfile
import logging
from pathlib import Path

import yt_dlp
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# مطابقة روابط منشورات X أو Twitter
X_URL_PATTERN = re.compile(
    r"https?://(?:www\.)?(?:x\.com|twitter\.com)/[A-Za-z0-9_]+/status/\d+\S*",
    re.IGNORECASE,
)


def extract_x_url(text: str) -> str | None:
    match = X_URL_PATTERN.search(text or "")
    return match.group(0) if match else None


def download_video(url: str, output_dir: Path) -> Path:
    """ينزّل أفضل صيغة MP4 متوافقة مع تيليغرام ويعيد مسار الملف."""
    out_template = str(output_dir / "%(id)s.%(ext)s")
    ydl_opts = {
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "outtmpl": out_template,
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        downloaded_path = Path(ydl.prepare_filename(info))
        if not downloaded_path.exists():
            mp4_candidate = downloaded_path.with_suffix(".mp4")
            if mp4_candidate.exists():
                return mp4_candidate
        return downloaded_path


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(
            "أهلاً بك! أرسل لي رابط منشور يحتوي على فيديو من منصة X وسأحاول تنزيله وإرساله لك."
        )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return

    url = extract_x_url(update.message.text)
    if not url:
        await update.message.reply_text("يرجى إرسال رابط منشور صحيح من منصة X أو Twitter.")
        return

    status_msg = await update.message.reply_text("جاري استخراج وتنزيل الفيديو، انتظر قليلاً...")
    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.UPLOAD_VIDEO)

    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            video_path = download_video(url, Path(tmp_dir))

            if not video_path.exists() or video_path.stat().st_size == 0:
                await status_msg.edit_text("تعذّر العثور على ملف فيديو صالح في هذا الرابط.")
                return

            # حد الرفع المباشر في بوتات تيليغرام غالباً 50 ميجابايت
            max_bytes = 50 * 1024 * 1024
            if video_path.stat().st_size > max_bytes:
                await status_msg.edit_text("حجم الفيديو أكبر من الحد المسموح به للرفع المباشر عبر البوت (50MB).")
                return

            with video_path.open("rb") as video_file:
                await update.message.reply_video(
                    video=video_file,
                    supports_streaming=True,
                    caption="تم التنزيل بنجاح.",
                )

            await status_msg.delete()

    except yt_dlp.utils.DownloadError:
        await status_msg.edit_text("تعذّر تنزيل الفيديو. قد يكون المنشور خاصاً، محذوفاً، أو مقيداً من المنصة.")
    except Exception as exc:
        logger.exception("Unexpected error while downloading video: %s", exc)
        await status_msg.edit_text("حدث خطأ غير متوقع أثناء المعالجة.")


def main() -> None:
    token = os.environ.get("TELEGRAM BOT_TOKEN")
    if not token:
        raise RuntimeError("يرجى ضبط متغير البيئة TELEGRAM BOT_TOKEN قبل تشغيل البوت.")

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info("Bot is running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
