import os
import re
import json
import subprocess
import tempfile
import logging
from pathlib import Path

import yt_dlp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

MEDIA_URL_PATTERN = re.compile(
    r"https?://(?:www\.|m\.)?(?:x\.com|twitter\.com/[A-Za-z0-9_]+/status/\d+|youtube\.com/(?:watch\?v=|shorts/|live/)|youtu\.be/)[^\s]+",
    re.IGNORECASE,
)

MAX_BYTES = 50 * 1024 * 1024          # حد الرفع المباشر في بوتات تيليغرام (50MB)
TARGET_CHUNK_BYTES = 40 * 1024 * 1024  # حجم مستهدف آمن لكل جزء (40MB)
MAX_CHUNKS = 15                      # حد أقصى لعدد الأجزاء


def extract_media_url(text: str) -> str | None:
    match = MEDIA_URL_PATTERN.search(text or "")
    return match.group(0) if match else None


def get_cookies_file() -> str | None:
    cookie_path = os.environ.get("YTDLP_COOKIES_FILE", "").strip()
    if cookie_path and Path(cookie_path).is_file():
        return cookie_path
    return None


def get_video_duration(video_path: Path) -> float:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        str(video_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(res.stdout or "{}")
    duration = float(data.get("format", {}).get("duration") or 0.0)
    return max(duration, 1.0)


def split_video_into_parts(video_path: Path, parts_dir: Path) -> list[Path]:
    parts_dir.mkdir(parents=True, exist_ok=True)
    total_size = video_path.stat().st_size
    duration = get_video_duration(video_path)

    bytes_per_sec = total_size / duration
    segment_seconds = max(15, int(TARGET_CHUNK_BYTES / max(bytes_per_sec, 1.0)))

    output_pattern = str(parts_dir / "part_%03d.mp4")
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_path),
        "-c",
        "copy",
        "-map",
        "0",
        "-f",
        "segment",
        "-segment_time",
        str(segment_seconds),
        "-reset_timestamps",
        "1",
        output_pattern,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    parts = sorted(parts_dir.glob("part_*.mp4"))

    final_parts: list[Path] = []
    for idx, part in enumerate(parts, start=1):
        if not part.exists() or part.stat().st_size == 0:
            continue
        if part.stat().st_size > MAX_BYTES:
            reencoded = parts_dir / f"part_fit_{idx:03d}.mp4"
            reencode_cmd = [
                "ffmpeg",
                "-y",
                "-i",
                str(part),
                "-vf",
                "scale='min(854,iw)':-2",
                "-c:v",
                "libx264",
                "-crf",
                "29",
                "-preset",
                "fast",
                "-c:a",
                "aac",
                "-b:a",
                "96k",
                "-movflags",
                "+faststart",
                str(reencoded),
            ]
            subprocess.run(
                reencode_cmd,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if reencoded.exists() and reencoded.stat().st_size <= MAX_BYTES:
                final_parts.append(reencoded)
        else:
            final_parts.append(part)

    return final_parts


def download_media(url: str, output_dir: Path, mode: str) -> Path:
    out_template = str(output_dir / "%(id)s.%(ext)s")

    if mode == "audio":
        ydl_opts = {
            "format": "bestaudio/best",
            "outtmpl": out_template,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
        }
    else:
        ydl_opts = {
            "format": "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best[ext=mp4]/best",
            "outtmpl": out_template,
            "merge_output_format": "mp4",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
        }

    ydl_opts["extractor_args"] = {
        "youtube": {
            "player_client": ["ios", "web", "mweb"],
        }
    }

    cookie_file = get_cookies_file()
    if cookie_file:
        ydl_opts["cookiefile"] = cookie_file

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        base_path = Path(ydl.prepare_filename(info))
        target_ext = ".mp3" if mode == "audio" else ".mp4"

        if base_path.exists() and (mode != "audio" or base_path.suffix == ".mp3"):
            return base_path

        converted = base_path.with_suffix(target_ext)
        if converted.exists():
            return converted

        files = [
            p
            for p in output_dir.iterdir()
            if p.is_file() and not p.name.startswith("part_")
        ]
        if not files:
            raise FileNotFoundError("لم يتم العثور على ملف بعد التنزيل.")
        return max(files, key=lambda p: p.stat().st_mtime)


def build_merge_instructions(total_parts: int) -> str:
    """يبني أمر التجميع الجاهز حسب عدد الأجزاء."""
    part_names = [f"part_{i:03d}.mp4" for i in range(1, total_parts + 1)]
    list_lines = "\n".join(f"file '{name}'" for name in part_names)
    files_list_str = ", ".join(part_names)

    return (
        f"🧩 **إعادة تجميع ({total_parts}) أجزاء في ملف واحد**\n"
        f"تأكد أولاً من حفظ الملفات التالية في نفس المجلد:\n"
        f"`{files_list_str}`\n\n"
        f"**1) أنشئ ملف `list.txt` واكتب فيه:**\n"
        f"```text\n{list_lines}\n```\n\n"
        f"**2) شغّل الأمر التالي في الطرفية (Terminal / CMD):**\n"
        f"```bash\nffmpeg -f concat -safe 0 -i list.txt -c copy merged.mp4\n```"
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(
            "أهلاً بك! أرسل رابط منشور من X أو فيديو من YouTube وسأعطيك خيار تنزيل الفيديو أو الصوت."
        )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return

    url = extract_media_url(update.message.text)
    if not url:
        await update.message.reply_text("يرجى إرسال رابط صحيح من منصة X أو YouTube.")
        return

    user_id = update.effective_user.id
    context.user_data[f"url_{user_id}"] = url

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🎬 تنزيل فيديو", callback_data=f"dl:video:{user_id}"),
                InlineKeyboardButton("🎵 تنزيل صوت", callback_data=f"dl:audio:{user_id}"),
            ]
        ]
    )

    await update.message.reply_text(
        "اختر ما تريد تنزيله من هذا الرابط:",
        reply_markup=keyboard,
    )


async def handle_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return

    await query.answer()
    parts = query.data.split(":")

    # معالجة زر إعادة التجميع بعد التنزيل
    if len(parts) == 2 and parts[0] == "merge":
        owner_id = parts[1]
        total_parts = context.user_data.get(f"parts_{owner_id}")
        if not total_parts:
            await query.message.reply_text(
                "انتهت صلاحية بيانات الأجزاء، أعد إرسال الرابط وتنزيله من جديد."
            )
            return

        await query.message.reply_text(
            build_merge_instructions(int(total_parts)),
            parse_mode="Markdown",
        )
        return

    if len(parts) != 3 or parts[0] != "dl":
        return

    _, mode, owner_id = parts
    url = context.user_data.get(f"url_{owner_id}")
    if not url:
        await query.edit_message_text("انتهت صلاحية هذا الطلب، أرسل الرابط من جديد.")
        return

    label = "الصوت" if mode == "audio" else "الفيديو"
    await query.edit_message_text(f"جاري تنزيل {label}، يرجى الانتظار...")

    action = ChatAction.UPLOAD_VOICE if mode == "audio" else ChatAction.UPLOAD_VIDEO
    await context.bot.send_chat_action(chat_id=query.message.chat_id, action=action)

    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            file_path = download_media(url, tmp_path, mode=mode)

            if not file_path.exists() or file_path.stat().st_size == 0:
                await query.edit_message_text(f"تعذّر العثور على {label} صالح في هذا الرابط.")
                return

            file_size = file_path.stat().st_size

            if file_size <= MAX_BYTES:
                with file_path.open("rb") as media_file:
                    if mode == "audio":
                        await query.message.reply_audio(
                            audio=media_file,
                            title=file_path.stem,
                            caption="تم استخراج الصوت بنجاح.",
                        )
                    else:
                        await query.message.reply_video(
                            video=media_file,
                            supports_streaming=True,
                            caption="تم تنزيل الفيديو بنجاح.",
                        )
                await query.delete_message()
                return

            if mode == "audio":
                await query.edit_message_text(
                    "حجم ملف الصوت أكبر من حد الرفع المباشر في تيليغرام (50MB)."
                )
                return

            await query.edit_message_text(
                "حجم الفيديو أكبر من 50MB، جاري تجزئته وإرساله على أجزاء..."
            )
            chunks = split_video_into_parts(file_path, tmp_path / "parts")

            if not chunks or len(chunks) > MAX_CHUNKS:
                await query.edit_message_text(
                    "الفيديو كبير جداً أو تعذّر تقسيمه ضمن الحدود المسموحة."
                )
                return

            total_parts = len(chunks)
            context.user_data[f"parts_{owner_id}"] = total_parts

            for idx, chunk_path in enumerate(chunks, start=1):
                await context.bot.send_chat_action(
                    chat_id=query.message.chat_id,
                    action=ChatAction.UPLOAD_VIDEO,
                )
                with chunk_path.open("rb") as part_file:
                    await query.message.reply_video(
                        video=part_file,
                        supports_streaming=True,
                        caption=f"الجزء {idx} من {total_parts}",
                    )

            merge_keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "🧩 إعادة تجميع الأجزاء بعد التنزيل",
                            callback_data=f"merge:{owner_id}",
                        )
                    ]
                ]
            )

            await query.message.reply_text(
                f"تم إرسال جميع الأجزاء ({total_parts} أجزاء). بعد حفظها على جهازك، اضغط الزر أدناه للحصول على خطوات وأمر إعادة التجميع في ملف واحد:",
                reply_markup=merge_keyboard,
            )
            await query.delete_message()

    except yt_dlp.utils.DownloadError as exc:
        err_text = str(exc).strip()
        logger.error("yt-dlp DownloadError for %s: %s", url, err_text)
        short_err = err_text.splitlines()[-1][:200] if err_text else "سبب غير معروف"
        await query.edit_message_text(
            f"تعذّر تنزيل {label}.\nالسبب: {short_err}"
        )
    except Exception as exc:
        logger.exception("Error processing %s: %s", mode, exc)
        await query.edit_message_text("حدث خطأ أثناء التنزيل أو الإرسال.")


def main() -> None:
    token = (
        os.environ.get("TELEGRAM_BOT_TOKEN")
        or os.environ.get("BOT_TOKEN")
        or os.environ.get("TELEGRAM BOT_TOKEN")
    )
    if not token:
        raise RuntimeError(
            "يرجى ضبط متغير البيئة TELEGRAM_BOT_TOKEN أو BOT_TOKEN قبل تشغيل البوت."
        )

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(CallbackQueryHandler(handle_button))

    logger.info("Bot is running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
