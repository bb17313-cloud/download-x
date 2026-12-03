import asyncio
import json
import logging
import os
import re
import subprocess
import tempfile
from pathlib import Path

from deep_translator import GoogleTranslator
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
import yt_dlp

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# مطابقة روابط منشورات X/Twitter وفيديوهات YouTube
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
    """يعيد مسار ملف الكوكيز إذا كان موجوداً ومضبوطاً في البيئة."""
    cookie_path = os.environ.get("YTDLP_COOKIES_FILE", "").strip()
    if cookie_path and Path(cookie_path).is_file():
        return cookie_path
    return None


def base_ydl_options() -> dict:
    opts: dict = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "extractor_args": {
            "youtube": {
                "player_client": ["ios", "web", "mweb"],
            }
        },
    }
    cookie_file = get_cookies_file()
    if cookie_file:
        opts["cookiefile"] = cookie_file
    return opts


def get_video_duration(video_path: Path) -> float:
    """يجلب مدة الفيديو بالثواني عبر ffprobe."""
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
    """يقسّم الفيديو إلى أجزاء بأحجام مستهدفة أقل من 50MB عبر ffmpeg."""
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
    """ينزّل فيديو MP4 أو صوت MP3 ويعيد مسار الملف."""
    out_template = str(output_dir / "%(id)s.%(ext)s")
    ydl_opts = base_ydl_options()
    ydl_opts["outtmpl"] = out_template

    if mode == "audio":
        ydl_opts.update(
            {
                "format": "bestaudio/best",
                "postprocessors": [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }
                ],
            }
        )
    else:
        ydl_opts.update(
            {
                "format": "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best[ext=mp4]/best",
                "merge_output_format": "mp4",
            }
        )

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


def fetch_subtitle_file(url: str, output_dir: Path) -> Path | None:
    """يجلب ملف ترجمة (SRT/VTT/TTML) إن وُجد على الرابط."""
    out_template = str(output_dir / "sub_%(id)s.%(ext)s")
    ydl_opts = base_ydl_options()
    ydl_opts.update(
        {
            "skip_download": True,
            "writesubtitles": True,
            "writeautomaticsub": True,
            "subtitleslangs": [
                "en",
                "en-US",
                "en-GB",
                "ar",
                "es",
                "fr",
                "de",
                "tr",
                "ja",
                "ko",
                "all",
            ],
            "subtitlesformat": "srt/vtt/best",
            "outtmpl": out_template,
        }
    )

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.extract_info(url, download=True)

    candidates = [
        p
        for p in output_dir.iterdir()
        if p.is_file()
        and p.name.startswith("sub_")
        and p.suffix.lower() in {".srt", ".vtt", ".ass", ".lrc"}
    ]
    if not candidates:
        return None

    # تفضيل الترجمة غير العربية أولاً لترجمتها إلى العربية، وإلا أخذ أي ملف ترجمة متاح
    non_ar = [p for p in candidates if ".ar." not in p.name.lower()]
    return non_ar[0] if non_ar else candidates[0]


def convert_to_srt_and_translate_ar(sub_path: Path, srt_out_path: Path) -> Path:
    """يحوّل ملف الترجمة إلى SRT ويترجم الأسطر النصية إلى العربية."""
    if sub_path.suffix.lower() != ".srt":
        converted_srt = sub_path.with_suffix(".srt")
        cmd = ["ffmpeg", "-y", "-i", str(sub_path), str(converted_srt)]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        sub_path = converted_srt

    raw_text = sub_path.read_text(encoding="utf-8", errors="ignore")
    blocks = re.split(r"\r?\n\r?\n", raw_text.strip())

    # تجميع الأسطر النصية لترجمتها على دفعات وتقليل طلبات الترجمة
    text_lines: list[str] = []
    parsed_blocks: list[tuple[str, str, list[int]]] = []

    timestamp_re = re.compile(
        r"\d{2}:\d{2}:\d{2}[,\.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,\.]\d{3}"
    )

    for block in blocks:
        lines = [ln.strip("\r") for ln in block.splitlines() if ln.strip("\r")]
        if len(lines) >= 3 and timestamp_re.search(lines[1]):
            idx_str = lines[0]
            time_str = lines[1].replace(".", ",")
            speech_lines = [re.sub(r"<[^>]+>", "", ln).strip() for ln in lines[2:]]
            speech_lines = [ln for ln in speech_lines if ln]
            indices: list[int] = []
            for s in speech_lines:
                indices.append(len(text_lines))
                text_lines.append(s)
            parsed_blocks.append((idx_str, time_str, indices))

    if not text_lines:
        raise ValueError("لم يتم العثور على نصوص ترجمة قابلة للقراءة.")

    translator = GoogleTranslator(source="auto", target="ar")
    translated_lines: list[str] = []
    batch_size = 25

    for i in range(0, len(text_lines), batch_size):
        batch = text_lines[i : i + batch_size]
        joined = "\n".join(batch)
        try:
            tr_joined = translator.translate(joined) or joined
            tr_parts = tr_joined.splitlines()
            if len(tr_parts) != len(batch):
                tr_parts = [translator.translate(item) or item for item in batch]
        except Exception:
            tr_parts = [translator.translate(item) or item for item in batch]
        translated_lines.extend(tr_parts)

    output_chunks: list[str] = []
    for idx_str, time_str, indices in parsed_blocks:
        ar_lines = [
            translated_lines[pos] if pos < len(translated_lines) else ""
            for pos in indices
        ]
        ar_lines = [ln.strip() for ln in ar_lines if ln.strip()]
        if ar_lines:
            output_chunks.append(f"{idx_str}\n{time_str}\n" + "\n".join(ar_lines))

    srt_out_path.write_text("\n\n".join(output_chunks) + "\n", encoding="utf-8")
    return srt_out_path


def burn_subtitles_into_video(video_path: Path, srt_path: Path, output_path: Path) -> Path:
    """يدمج ملف الترجمة العربية مباشرة على الفيديو عبر ffmpeg."""
    video_path = Path(video_path)
    srt_path = Path(srt_path)
    output_path = Path(output_path)

    if not video_path.exists() or video_path.stat().st_size == 0:
        raise FileNotFoundError(f"ملف الفيديو غير موجود أو فارغ: {video_path}")
    if not srt_path.exists() or srt_path.stat().st_size == 0:
        raise FileNotFoundError(f"ملف الترجمة غير موجود أو فارغ: {srt_path}")

    output_path.parent.mkdir(parents=True, exist_ok=True)

    safe_srt_name = "ar_subs.srt"
    safe_srt_path = output_path.parent / safe_srt_name
    created_temp_srt = False

    try:
        if safe_srt_path.resolve() != srt_path.resolve():
            srt_content = srt_path.read_text(encoding="utf-8")
            safe_srt_path.write_text(srt_content, encoding="utf-8")
            created_temp_srt = True

        # استخدام خط متوفر غالباً على Ubuntu مثل DejaVu Sans لتجنب فشل رسم الحروف العربية
        force_style = (
            "FontName=DejaVu Sans,"
            "FontSize=18,"
            "PrimaryColour=&H00FFFFFF,"
            "OutlineColour=&H80000000,"
            "BorderStyle=3,"
            "Outline=1,"
            "Shadow=0,"
            "Alignment=2,"
            "MarginV=24,"
            "Encoding=1"
        )
        vf_filter = f"subtitles={safe_srt_name}:force_style='{force_style}'"

        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(video_path),
            "-vf",
            vf_filter,
            "-c:v",
            "libx264",
            "-crf",
            "26",
            "-preset",
            "veryfast",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(output_path),
        ]

        proc = subprocess.run(
            cmd,
            cwd=str(output_path.parent),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        if proc.returncode != 0 or not output_path.exists() or output_path.stat().st_size == 0:
            stderr_lines = [line.strip() for line in (proc.stderr or "").splitlines() if line.strip()]
            err_tail = " | ".join(stderr_lines[-3:]) if stderr_lines else "فشل دمج الترجمة في ffmpeg"
            raise RuntimeError(f"ffmpeg burn error: {err_tail[:300]}")

        return output_path

    finally:
        if created_temp_srt and safe_srt_path.exists():
            try:
                safe_srt_path.unlink()
            except OSError:
                pass


async def _safe_delete_message(msg) -> None:
    try:
        if msg is not None:
            await msg.delete()
    except Exception:
        pass


async def send_video_with_limit(
    update_or_query_msg,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    video_path: Path,
    tmp_path: Path,
    caption: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    """يرسل الفيديو مباشرة إذا كان <= 50MB أو يجزّئه تلقائياً إذا تجاوز 50MB."""
    size = video_path.stat().st_size
    if size <= MAX_BYTES:
        with video_path.open("rb") as f:
            await update_or_query_msg.reply_video(
                video=f,
                supports_streaming=True,
                caption=caption,
                reply_markup=reply_markup,
            )
        return

    chunks = await asyncio.to_thread(
        split_video_into_parts, video_path, tmp_path / f"chunks_{video_path.stem}"
    )
    if not chunks or len(chunks) > MAX_CHUNKS:
        await update_or_query_msg.reply_text(
            "حجم الفيديو أكبر من حد 50MB وتعذّر تقسيمه ضمن الحدود المسموحة."
        )
        return

    total_parts = len(chunks)
    for idx, chunk_path in enumerate(chunks, start=1):
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VIDEO)
        part_markup = reply_markup if idx == total_parts else None
        with chunk_path.open("rb") as part_file:
            await update_or_query_msg.reply_video(
                video=part_file,
                supports_streaming=True,
                caption=f"{caption} — الجزء {idx} من {total_parts}",
                reply_markup=part_markup,
            )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(
            "أهلاً بك! أرسل رابط منشور من X أو فيديو من YouTube وسأعطيك خيار تنزيل الفيديو أو الصوت، مع إمكانية ترجمة الفيديو للعربية."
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
    if len(parts) != 3:
        return

    action_type, mode_or_sub, owner_id = parts
    url = context.user_data.get(f"url_{owner_id}")
    if not url:
        await query.edit_message_text("انتهت صلاحية هذا الطلب، أرسل الرابط من جديد.")
        return

    # حالة الضغط على زر "🌐 ترجمة للعربية" أسفل الفيديو المرسل
    if action_type == "tr" and mode_or_sub == "ar":
        status_msg = await query.message.reply_text(
            "جاري البحث عن ترجمة للفيديو وترجمتها إلى العربية..."
        )
        await context.bot.send_chat_action(
            chat_id=query.message.chat_id,
            action=ChatAction.TYPING,
        )

        try:
            with tempfile.TemporaryDirectory() as tmp_dir:
                tmp_path = Path(tmp_dir)
                raw_sub = await asyncio.to_thread(fetch_subtitle_file, url, tmp_path)
                if not raw_sub:
                    await status_msg.edit_text(
                        "لم يتم العثور على ترجمة متاحة لهذا الفيديو على المنصة (قد يكون المقطع بدون ترجمة نصية أو يحتاج تفريغاً صوتياً)."
                    )
                    return

                ar_srt = await asyncio.to_thread(
                    convert_to_srt_and_translate_ar,
                    raw_sub,
                    tmp_path / "arabic.srt",
                )
                ar_srt = Path(ar_srt)

                if not ar_srt.exists() or ar_srt.stat().st_size == 0:
                    raise RuntimeError("فشل إنشاء ملف الترجمة العربية أو الملف فارغ.")

                with ar_srt.open("rb") as srt_file:
                    await query.message.reply_document(
                        document=srt_file,
                        filename="arabic.srt",
                        caption="ملف الترجمة العربية (SRT)",
                    )

                await status_msg.edit_text(
                    "تمت الترجمة، جاري تنزيل الفيديو ودمج الترجمة العربية..."
                )
                await context.bot.send_chat_action(
                    chat_id=query.message.chat_id,
                    action=ChatAction.UPLOAD_VIDEO,
                )

                orig_video = await asyncio.to_thread(
                    download_media, url, tmp_path, mode="video"
                )
                subtitled_video = await asyncio.to_thread(
                    burn_subtitles_into_video,
                    Path(orig_video),
                    ar_srt,
                    tmp_path / "subtitled_ar.mp4",
                )

                await send_video_with_limit(
                    update_or_query_msg=query.message,
                    context=context,
                    chat_id=query.message.chat_id,
                    video_path=Path(subtitled_video),
                    tmp_path=tmp_path,
                    caption="تم دمج الترجمة العربية بنجاح.",
                )
                await _safe_delete_message(status_msg)

        except Exception as exc:
            logger.exception("Error translating video to Arabic: %s", exc)
            err_lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
            err_line = err_lines[-1][:180] if err_lines else "سبب غير معروف"
            try:
                await status_msg.edit_text(
                    f"تعذّر إتمام ترجمة الفيديو أو دمجها.\nالسبب: {err_line}"
                )
            except Exception:
                await query.message.reply_text(
                    f"تعذّر إتمام ترجمة الفيديو أو دمجها.\nالسبب: {err_line}"
                )
        return

    if action_type != "dl":
        return

    mode = mode_or_sub
    label = "الصوت" if mode == "audio" else "الفيديو"
    await query.edit_message_text(f"جاري تنزيل {label}، يرجى الانتظار...")

    chat_action = ChatAction.UPLOAD_VOICE if mode == "audio" else ChatAction.UPLOAD_VIDEO
    await context.bot.send_chat_action(chat_id=query.message.chat_id, action=chat_action)

    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            file_path = await asyncio.to_thread(download_media, url, tmp_path, mode=mode)

            if not file_path.exists() or file_path.stat().st_size == 0:
                await query.edit_message_text(f"تعذّر العثور على {label} صالح في هذا الرابط.")
                return

            if mode == "audio":
                if file_path.stat().st_size > MAX_BYTES:
                    await query.edit_message_text(
                        "حجم ملف الصوت أكبر من حد الرفع المباشر في تيليغرام (50MB)."
                    )
                    return
                with file_path.open("rb") as media_file:
                    await query.message.reply_audio(
                        audio=media_file,
                        title=file_path.stem,
                        caption="تم استخراج الصوت بنجاح.",
                    )
                await _safe_delete_message(query.message)
                return

            translate_keyboard = InlineKeyboardMarkup(
                [[InlineKeyboardButton("🌐 ترجمة للعربية", callback_data=f"tr:ar:{owner_id}")]]
            )

            await send_video_with_limit(
                update_or_query_msg=query.message,
                context=context,
                chat_id=query.message.chat_id,
                video_path=file_path,
                tmp_path=tmp_path,
                caption="تم تنزيل الفيديو بنجاح.",
                reply_markup=translate_keyboard,
            )
            await _safe_delete_message(query.message)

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
