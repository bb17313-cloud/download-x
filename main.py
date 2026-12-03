import os
import re
import json
import shutil
import subprocess
import tempfile
import logging
from io import BytesIO
from pathlib import Path

import yt_dlp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputFile
from telegram.constants import ChatAction
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)
from telegram.request import HTTPXRequest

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

# غيّر إلى True إذا أردت حفظ الأجزاء مباشرة في تطبيق "الملفات" على الآيفون بأسماء part_001.mp4
SEND_PARTS_AS_FILES = True


def extract_media_url(text: str) -> str | None:
    match = MEDIA_URL_PATTERN.search(text or "")
    return match.group(0) if match else None


def get_cookies_file() -> str | None:
    cookie_path = os.environ.get("YTDLP_COOKIES_FILE", "").strip()
    if cookie_path and Path(cookie_path).is_file():
        return cookie_path
    return None


def ensure_ffmpeg_available() -> None:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise RuntimeError(
            "أداة ffmpeg أو ffprobe غير مثبتة في بيئة التشغيل. ثبّت ffmpeg أولاً لتقسيم الفيديوهات الكبيرة."
        )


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


def run_segment_command(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        err_tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        last_line = err_tail[-1] if err_tail else f"exit code {proc.returncode}"
        raise RuntimeError(f"فشل ffmpeg أثناء التقسيم: {last_line[:200]}")


def split_video_into_parts(video_path: Path, parts_dir: Path) -> list[Path]:
    ensure_ffmpeg_available()
    parts_dir.mkdir(parents=True, exist_ok=True)

    if not video_path.exists() or video_path.stat().st_size == 0:
        raise FileNotFoundError(f"ملف الفيديو الأصلي غير موجود: {video_path}")

    total_size = video_path.stat().st_size
    duration = get_video_duration(video_path)

    bytes_per_sec = total_size / duration
    segment_seconds = max(15, int(TARGET_CHUNK_BYTES / max(bytes_per_sec, 1.0)))
    output_pattern = str(parts_dir / "raw_part_%03d.mp4")

    copy_cmd = [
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
    try:
        run_segment_command(copy_cmd)
        raw_parts = [p for p in sorted(parts_dir.glob("raw_part_*.mp4")) if p.stat().st_size > 0]
    except RuntimeError:
        raw_parts = []

    if not raw_parts:
        for old_p in parts_dir.glob("raw_part_*"):
            old_p.unlink(missing_ok=True)

        encode_cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(video_path),
            "-vf",
            "scale='min(1280,iw)':-2",
            "-c:v",
            "libx264",
            "-crf",
            "26",
            "-preset",
            "fast",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-f",
            "segment",
            "-segment_time",
            str(segment_seconds),
            "-reset_timestamps",
            "1",
            "-movflags",
            "+faststart",
            output_pattern,
        ]
        run_segment_command(encode_cmd)
        raw_parts = [p for p in sorted(parts_dir.glob("raw_part_*.mp4")) if p.stat().st_size > 0]

    if not raw_parts:
        raise RuntimeError("لم ينتج أي جزء صالح بعد عملية التقسيم.")

    final_parts: list[Path] = []
    for idx, part in enumerate(raw_parts, start=1):
        target_name = parts_dir / f"part_{idx:03d}.mp4"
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
            run_segment_command(reencode_cmd)
            part.unlink(missing_ok=True)
            if reencoded.exists() and reencoded.stat().st_size <= MAX_BYTES:
                reencoded.replace(target_name)
                final_parts.append(target_name)
        else:
            part.replace(target_name)
            final_parts.append(target_name)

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
            if p.is_file() and not p.name.startswith("part_") and not p.name.startswith("raw_part_")
        ]
        if not files:
            raise FileNotFoundError("لم يتم العثور على ملف بعد التنزيل.")
        return max(files, key=lambda p: p.stat().st_mtime)


def build_merge_script_files(total_parts: int) -> tuple[BytesIO, BytesIO]:
    """ينشئ ملف دمج جاهز للويندوز (.bat) وملف لماك/لينكس (.sh) في الذاكرة."""
    part_names = [f"part_{i:03d}.mp4" for i in range(1, total_parts + 1)]
    list_lines = "\n".join(f"file '{name}'" for name in part_names)

    bat_content = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "(\r\n"
        + "\r\n".join(f"echo file '{name}'" for name in part_names)
        + "\r\n) > list.txt\r\n"
        "ffmpeg -y -f concat -safe 0 -i list.txt -c copy merged.mp4\r\n"
        "if exist list.txt del list.txt\r\n"
        "echo Done! Output: merged.mp4\r\n"
        "pause\r\n"
    )
    bat_buf = BytesIO(bat_content.encode("utf-8"))
    bat_buf.name = "merge_parts.bat"

    sh_content = (
        "#!/usr/bin/env bash\n"
        "set -e\n"
        f"cat << 'EOF' > list.txt\n{list_lines}\nEOF\n"
        "ffmpeg -y -f concat -safe 0 -i list.txt -c copy merged.mp4\n"
        "rm -f list.txt\n"
        'echo "Done! Output: merged.mp4"\n'
    )
    sh_buf = BytesIO(sh_content.encode("utf-8"))
    sh_buf.name = "merge_parts.sh"

    return bat_buf, sh_buf


def build_iphone_merge_guide(total_parts: int) -> str:
    """خطوات عملية مباشرة على الآيفون دون كمبيوتر."""
    part_names = "، ".join(f"`part_{i:03d}.mp4`" for i in range(1, total_parts + 1))
    return (
        f"📱 **دمج ({total_parts}) أجزاء مباشرة على الآيفون بدون كمبيوتر:**\n\n"
        f"1️⃣ احفظ الأجزاء ({part_names}) في مجلد واحد داخل تطبيق **الملفات (Files)** على الآيفون.\n"
        f"2️⃣ افتح تطبيق **اختصارات (Shortcuts)** وأنشئ اختصاراً بسيطاً:\n"
        f"   • **الحصول على ملفات (Get File)** من المجلد واختر الأجزاء بالترتيب.\n"
        f"   • **دمج مقاطع الفيديو (Combine Videos)**.\n"
        f"   • **حفظ الفيديو (Save to Photo Album)** أو **حفظ الملف (Save File)**.\n\n"
        f"💡 *ملاحظة:* في iOS لا يمكن تشغيل ملفات `.bat` أو `.sh` مباشرة، لذلك حفظ الملفات في تطبيق **الملفات** واستخدام **اختصارات (Shortcuts)** هو الطريقة المباشرة على الآيفون."
    )


def format_short_error(exc: Exception) -> str:
    msg = str(exc).strip().splitlines()[-1] if str(exc).strip() else "تفاصيل غير متوفرة"
    msg = msg.replace("`", "'")
    return f"{type(exc).__name__}: {msg[:220]}"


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

    # دمج مباشر على الآيفون (إرشادات Shortcuts + حفظ الملفات)
    if len(parts) == 2 and parts[0] == "merge_iphone":
        owner_id = parts[1]
        total_parts = context.user_data.get(f"parts_{owner_id}")
        if not total_parts:
            await query.message.reply_text(
                "انتهت صلاحية بيانات الأجزاء، أعد إرسال الرابط وتنزيله من جديد."
            )
            return

        await query.message.reply_text(
            build_iphone_merge_guide(int(total_parts)),
            parse_mode="Markdown",
        )
        return

    # إرسال ملفات السكربت الجاهزة للكمبيوتر (ويندوز / ماك / لينكس)
    if len(parts) == 2 and parts[0] == "merge_files":
        owner_id = parts[1]
        total_parts = context.user_data.get(f"parts_{owner_id}")
        if not total_parts:
            await query.message.reply_text(
                "انتهت صلاحية بيانات الأجزاء، أعد إرسال الرابط وتنزيله من جديد."
            )
            return

        bat_buf, sh_buf = build_merge_script_files(int(total_parts))
        await query.message.reply_document(
            document=InputFile(bat_buf, filename="merge_parts.bat"),
            caption="🪟 سكربت الدمج التلقائي لويندوز (ضعه في نفس مجلد الأجزاء وشغّله بنقرة مزدوجة).",
        )
        await query.message.reply_document(
            document=InputFile(sh_buf, filename="merge_parts.sh"),
            caption="🍎🐧 سكربت الدمج التلقائي لماك/لينكس (شغّله عبر: bash merge_parts.sh).",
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
                if not chunk_path.exists():
                    raise FileNotFoundError(f"الجزء المفقود: {chunk_path}")
                await context.bot.send_chat_action(
                    chat_id=query.message.chat_id,
                    action=ChatAction.UPLOAD_DOCUMENT if SEND_PARTS_AS_FILES else ChatAction.UPLOAD_VIDEO,
                )
                with chunk_path.open("rb") as part_file:
                    if SEND_PARTS_AS_FILES:
                        await query.message.reply_document(
                            document=InputFile(part_file, filename=chunk_path.name),
                            caption=f"الجزء {idx} من {total_parts} ({chunk_path.name})",
                        )
                    else:
                        await query.message.reply_video(
                            video=part_file,
                            supports_streaming=True,
                            caption=f"الجزء {idx} من {total_parts} ({chunk_path.name})",
                        )

            merge_keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "📱 دمج على الآيفون",
                            callback_data=f"merge_iphone:{owner_id}",
                        ),
                        InlineKeyboardButton(
                            "💻 سكربت للكمبيوتر",
                            callback_data=f"merge_files:{owner_id}",
                        ),
                    ]
                ]
            )

            await query.message.reply_text(
                f"تم إرسال جميع الأجزاء ({total_parts} أجزاء).\n"
                f"اختر طريقة الدمج المناسبة لجهازك:",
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
    except (FileNotFoundError, subprocess.CalledProcessError, TelegramError, RuntimeError, Exception) as exc:
        logger.exception("Error processing %s: %s", mode, exc)
        err_detail = format_short_error(exc)
        try:
            await query.edit_message_text(
                f"حدث خطأ أثناء التنزيل أو الإرسال.\n`{err_detail}`",
                parse_mode="Markdown",
            )
        except Exception:
            await query.message.reply_text(
                f"حدث خطأ أثناء التنزيل أو الإرسال.\n{err_detail}"
            )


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

    request = HTTPXRequest(
        connect_timeout=30.0,
        read_timeout=180.0,
        write_timeout=180.0,
        pool_timeout=30.0,
    )

    app = Application.builder().token(token).request(request).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(CallbackQueryHandler(handle_button))

    logger.info("Bot is running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
