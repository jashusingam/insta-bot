"""
my_bot.py — Instagram & Twitter/X Media Downloader Telegram Bot (python-telegram-bot v22)
Supports Reels, Single Photos, Carousels (Photos & Mixed), and Photo-Post Background Music.
"""

import asyncio
import html
import logging
import os
import sys
import threading
import time
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram import BotCommand, InputMediaPhoto, InputMediaVideo, Update
from telegram.error import BadRequest, RetryAfter
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from download_handler import (
    TELEGRAM_MAX_FILE_MB,
    TELEGRAM_MAX_PHOTO_MB,
    DownloadHandler,
    resolve_cookies_file,
)
from metadata_handler import MetadataHandler, classify_error

# ─── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    level=logging.INFO,
    handlers=[logging.FileHandler("bot.log"), logging.StreamHandler(sys.stdout)],
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


# ─── Web Service Health Check Server ──────────────────────────────────────────
class HealthCheckHandler(BaseHTTPRequestHandler):
    """Responds to Render/Koyeb HTTP health checks and keep-alive pings (GET & HEAD)."""

    def _send_ok(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()

    def do_GET(self):
        self._send_ok()
        self.wfile.write(b"Bot is online and healthy!")

    def do_HEAD(self):
        self._send_ok()

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.getenv("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    logger.info("Health check server running on port %d", port)
    server.serve_forever()


# ─── Config & Validation ──────────────────────────────────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN or BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
    logger.error("CRITICAL: BOT_TOKEN environment variable is missing or invalid!")
    sys.exit(1)

_allowed_env = os.getenv("ALLOWED_USERS", "").strip()
if _allowed_env:
    ALLOWED_USERS = {int(x.strip()) for x in _allowed_env.split(",") if x.strip().isdigit()}
else:
    ALLOWED_USERS = {1362997526, 7509064576, 1531684547}

MAX_DAILY_MB = int(os.getenv("MAX_DAILY_MB", "1024"))
MAX_CONCURRENT_DOWNLOADS = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2"))
DOWNLOADS_DIR = "downloads"

os.makedirs(DOWNLOADS_DIR, exist_ok=True)
COOKIES_FILE = resolve_cookies_file(DOWNLOADS_DIR)

download_handler = DownloadHandler(
    downloads_dir=DOWNLOADS_DIR,
    cookies_file=COOKIES_FILE,
    max_daily_mb=MAX_DAILY_MB,
)
download_handler.purge_stale_files()
metadata_handler = MetadataHandler()

# Concurrency controls to protect Render memory/CPU
_download_semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
_active_users: set[int] = set()


# ── Commands ──────────────────────────────────────────────────────────────────
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    first_name = html.escape(user.first_name or "there")
    await update.message.reply_html(
        f"👋 Hello <b>{first_name}</b>!\n\n"
        "📥 <b>Media Downloader Bot</b>\n\n"
        "Send me any Instagram or Twitter/X link and I'll download it for you.\n\n"
        "🎬 Supports:\n"
        "• Instagram Reels, Single Photos, Carousels (Photos & Mixed)\n"
        "• Background music / songs attached to Instagram photo posts\n"
        "• Twitter/X Videos and Photos\n\n"
        "📋 Commands:\n"
        "/start — Welcome\n"
        "/help — Usage\n"
        "/status — Daily usage\n"
        "/cancel — Cancel download\n"
        "/about — Bot info\n\n"
        "⚡ Powered by yt-dlp"
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_html(
        "📖 <b>How to use:</b>\n\n"
        "1️⃣ Copy an Instagram or Twitter/X link\n"
        "2️⃣ Paste it here\n"
        "3️⃣ Reels/Videos → choose quality\n"
        "   Photos & Carousels → sent automatically (+ attached song if present)\n\n"
        "🎬 Video qualities:\n"
        "• HD up to 720p\n"
        "• SD up to 360p\n"
        "• 🎵 Audio only\n\n"
        "🖼 Photo & Carousel support:\n"
        "• Single photos\n"
        "• Multi-photo & mixed photo/video carousels\n"
        "• 🎵 Background music for Instagram photo posts\n\n"
        f"⚠️ Daily limit: {MAX_DAILY_MB} MB per user (Telegram max: 50 MB/file)"
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    used = download_handler.get_daily_usage(uid)
    pct = min((used / MAX_DAILY_MB) * 100, 100.0)
    bar = _progress_bar(pct)
    await update.message.reply_html(
        f"📊 <b>Your Daily Usage</b>\n<code>{bar}</code> {pct:.1f}%\n"
        f"Used: {used:.2f} MB\n"
        f"Limit: {MAX_DAILY_MB} MB\n"
        f"Left: {max(0.0, MAX_DAILY_MB - used):.2f} MB"
    )


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if download_handler.cancel_download(uid):
        await update.message.reply_text("❌ Download cancelled.")
    else:
        await update.message.reply_text("ℹ️ No active download.")


async def cmd_about(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    auth_status = "Configured" if COOKIES_FILE else "Not configured"
    await update.message.reply_html(
        "🤖 <b>Media Downloader Bot</b>\n"
        "Version 3.2.0\n"
        "Engine: yt-dlp + httpx\n"
        "Framework: python-telegram-bot v22\n"
        f"Instagram Auth: {auth_status}\n\n"
        "Supports:\n"
        "• Instagram — Reels, Single Photos, Carousels, & Photo-Post Music\n"
        "• Twitter/X — Videos and Photos"
    )


# ── URL handler ───────────────────────────────────────────────────────────────
async def handle_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    raw_text = (update.message.text or "").strip()

    if ALLOWED_USERS and uid not in ALLOWED_USERS:
        await update.message.reply_text("🚫 Not authorised.")
        return

    url = metadata_handler.extract_url(raw_text)
    if not url:
        await update.message.reply_text(
            "⚠️ Unsupported link. Please send a valid Instagram or Twitter/X post/Reel URL."
        )
        return

    if uid in _active_users:
        await update.message.reply_text(
            "⏳ You already have a download in progress. Please wait for it to finish or use /cancel."
        )
        return

    used = download_handler.get_daily_usage(uid)
    if used >= MAX_DAILY_MB:
        await update.message.reply_text("🚫 Daily limit reached. Your quota resets at midnight UTC.")
        return

    status_msg = await update.message.reply_text("🔍 Fetching post info…")
    try:
        meta = await metadata_handler.fetch_metadata(url, COOKIES_FILE)
    except Exception as exc:
        logger.warning("Metadata fetch failed for user %d: %s", uid, exc)
        await _safe_edit(status_msg, classify_error(exc))
        return

    media_type = meta.get("media_type", "video")
    if media_type in ("photo", "carousel") or meta.get("is_photo"):
        await _handle_photo_or_carousel(update, context, status_msg, url, meta, uid)
        return

    context.user_data["pending_url"] = url
    context.user_data["pending_meta"] = meta
    keyboard = download_handler.build_quality_keyboard(meta, uid)
    await _safe_edit(
        status_msg,
        metadata_handler.format_meta_message(meta, used, MAX_DAILY_MB),
        parse_mode="HTML",
        reply_markup=keyboard,
    )


async def _handle_photo_or_carousel(update, context, status_msg, url: str, meta: dict, uid: int) -> None:
    """Download and send a single photo, carousel, and any attached background song."""
    used = download_handler.get_daily_usage(uid)
    await _safe_edit(
        status_msg,
        metadata_handler.format_photo_message(meta, used, MAX_DAILY_MB),
        parse_mode="HTML",
    )

    _active_users.add(uid)
    results: list[dict] = []
    music_result: dict | None = None
    try:
        async with _download_semaphore:
            results = await download_handler.download_media_items(
                url=url,
                user_id=uid,
                cookies_file=COOKIES_FILE,
                media_items=meta.get("media_items") or None,
            )

            music_meta = meta.get("music")
            if music_meta and music_meta.get("url"):
                try:
                    music_result = await download_handler.download_audio_url(
                        audio_url=music_meta["url"],
                        user_id=uid,
                        cookies_file=COOKIES_FILE,
                        ext=music_meta.get("ext", "m4a"),
                    )
                except Exception as exc:
                    logger.warning("Could not download attached photo-post song: %s", exc)
                    music_result = None

        await _safe_edit(status_msg, f"📤 Uploading {len(results)} item(s) to Telegram…")

        safe_title = html.escape(meta.get("title") or "Media")
        safe_uploader = html.escape(meta.get("uploader") or "unknown")
        safe_url = html.escape(url, quote=True)
        caption = f"🖼 <b>{safe_title}</b>\n👤 @{safe_uploader}\n🔗 <a href='{safe_url}'>Original</a>"

        skipped_large = []
        sendable = []
        for item in results:
            if item["size_mb"] > TELEGRAM_MAX_FILE_MB:
                skipped_large.append(item)
            else:
                sendable.append(item)

        if not sendable:
            await _safe_edit(
                status_msg,
                "⚠️ All media items in this post exceed Telegram's 50 MB upload limit.",
            )
            return

        await _send_media_items(update.message, sendable, caption)

        # Send attached background song if available and within Telegram's size limit
        if music_result and music_result["size_mb"] <= TELEGRAM_MAX_FILE_MB:
            music_meta = meta.get("music") or {}
            song_title = music_meta.get("title") or "Instagram Audio"
            song_artist = music_meta.get("artist") or "Unknown Artist"
            audio_caption = (
                f"🎵 <b>{html.escape(song_title)}</b> — {html.escape(song_artist)}\n"
                f"📦 {music_result['size_mb']:.2f} MB"
            )
            with open(music_result["filepath"], "rb") as fh:
                await update.message.reply_audio(
                    audio=fh,
                    title=song_title,
                    performer=song_artist,
                    duration=music_meta.get("duration"),
                    caption=audio_caption,
                    parse_mode="HTML",
                )

        if skipped_large:
            await update.message.reply_text(
                f"ℹ️ {len(skipped_large)} item(s) were skipped because they exceeded Telegram's 50 MB limit."
            )

        await _safe_delete(status_msg)

    except Exception as exc:
        logger.error("Photo/carousel flow failed for user %d: %s", uid, exc)
        await _safe_edit(status_msg, classify_error(exc))
    finally:
        _active_users.discard(uid)
        download_handler.cleanup_list(results)
        if music_result:
            download_handler.cleanup(music_result.get("filepath"))


async def _send_media_items(message, items: list[dict], caption: str) -> None:
    """
    Send 1 or more photos/videos via Telegram:
      - 1 item -> reply_photo (or reply_document if >10 MB) / reply_video
      - 2+ items -> chunked reply_media_group (max 10 items per group; trailing 1 sent solo)
    Always closes all file handles via ExitStack.
    """
    if len(items) == 1:
        await _send_single_media_item(message, items[0], caption)
        return

    groupable = [
        item for item in items
        if not (item["type"] == "photo" and item["size_mb"] > TELEGRAM_MAX_PHOTO_MB)
    ]
    oversized_photos = [
        item for item in items
        if item["type"] == "photo" and item["size_mb"] > TELEGRAM_MAX_PHOTO_MB
    ]

    caption_sent = False
    for start in range(0, len(groupable), 10):
        chunk = groupable[start : start + 10]
        if len(chunk) == 1:
            await _send_single_media_item(message, chunk[0], caption if not caption_sent else None)
            caption_sent = True
            continue

        with ExitStack() as stack:
            media_group = []
            for idx, item in enumerate(chunk):
                fh = stack.enter_context(open(item["filepath"], "rb"))
                item_caption = caption if (not caption_sent and idx == 0) else None
                item_parse = "HTML" if item_caption else None

                if item["type"] == "video":
                    media_group.append(
                        InputMediaVideo(
                            media=fh,
                            caption=item_caption,
                            parse_mode=item_parse,
                            supports_streaming=True,
                        )
                    )
                else:
                    media_group.append(
                        InputMediaPhoto(
                            media=fh,
                            caption=item_caption,
                            parse_mode=item_parse,
                        )
                    )
            await message.reply_media_group(media_group)
            caption_sent = True

    for item in oversized_photos:
        with open(item["filepath"], "rb") as fh:
            await message.reply_document(
                document=fh,
                caption=caption if not caption_sent else None,
                parse_mode="HTML" if not caption_sent else None,
            )
            caption_sent = True


async def _send_single_media_item(message, item: dict, caption: str | None) -> None:
    parse_mode = "HTML" if caption else None
    with open(item["filepath"], "rb") as fh:
        if item["type"] == "video":
            await message.reply_video(
                video=fh,
                caption=caption,
                parse_mode=parse_mode,
                supports_streaming=True,
            )
        elif item["size_mb"] > TELEGRAM_MAX_PHOTO_MB:
            await message.reply_document(
                document=fh,
                caption=caption,
                parse_mode=parse_mode,
            )
        else:
            await message.reply_photo(
                photo=fh,
                caption=caption,
                parse_mode=parse_mode,
            )


# ── Video quality callback handler ────────────────────────────────────────────
async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    uid = query.from_user.id
    data = query.data or ""
    if not data.startswith("dl:"):
        return

    quality = data[3:]
    url = context.user_data.get("pending_url")
    meta = context.user_data.get("pending_meta") or {}

    if quality == "cancel":
        download_handler.cancel_download(uid)
        await _safe_edit(query.message, "❌ Download cancelled.")
        return

    if not url:
        await _safe_edit(query.message, "⚠️ Session expired. Please send the link again.")
        return

    if uid in _active_users:
        await query.answer("You already have an active download.", show_alert=True)
        return

    _active_users.add(uid)
    result = None
    last_edit_ts = [0.0]

    def _on_progress(pct: float) -> None:
        now = time.monotonic()
        if pct < 100.0 and (now - last_edit_ts[0]) < 2.5:
            return
        last_edit_ts[0] = now
        bar = _progress_bar(pct)
        asyncio.create_task(
            _safe_edit(
                query.message,
                f"📥 Downloading {quality.upper()}…\n<code>{bar}</code> {pct:.0f}%",
                parse_mode="HTML",
            )
        )

    try:
        await _safe_edit(query.message, f"⏳ Starting {quality.upper()} download…")
        async with _download_semaphore:
            result = await download_handler.download(
                url=url,
                quality=quality,
                user_id=uid,
                cookies_file=COOKIES_FILE,
                progress_callback=_on_progress,
            )

        size_mb = result["size_mb"]
        if size_mb > TELEGRAM_MAX_FILE_MB:
            hint = " Try <b>SD Quality</b> or <b>Audio only</b>." if quality == "hd" else ""
            await _safe_edit(
                query.message,
                f"⚠️ Downloaded file is <b>{size_mb:.1f} MB</b>, which exceeds Telegram's 50 MB limit.{hint}",
                parse_mode="HTML",
            )
            return

        await _safe_edit(query.message, f"📤 Uploading ({size_mb:.1f} MB)…")

        safe_title = html.escape(meta.get("title") or "Video")
        safe_uploader = html.escape(meta.get("uploader") or "unknown")
        caption = (
            f"📹 <b>{safe_title}</b>\n"
            f"👤 @{safe_uploader}\n"
            f"📦 {size_mb:.2f} MB | {quality.upper()}"
        )

        with open(result["filepath"], "rb") as fh:
            if quality == "audio":
                await query.message.reply_audio(
                    audio=fh,
                    caption=caption,
                    parse_mode="HTML",
                )
            else:
                await query.message.reply_video(
                    video=fh,
                    caption=caption,
                    parse_mode="HTML",
                    supports_streaming=True,
                )

        await _safe_delete(query.message)

    except Exception as exc:
        logger.error("Video download failed for user %d: %s", uid, exc)
        await _safe_edit(query.message, classify_error(exc))
    finally:
        _active_users.discard(uid)
        if result:
            download_handler.cleanup(result.get("filepath"))


# ── Safe Telegram UI helpers ──────────────────────────────────────────────────
async def _safe_edit(message, text: str, **kwargs) -> None:
    try:
        await message.edit_text(text, **kwargs)
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            logger.debug("edit_text BadRequest: %s", exc)
    except RetryAfter as exc:
        logger.warning("Telegram flood control during edit_text; retry after %ss", exc.retry_after)
    except Exception as exc:
        logger.debug("edit_text failed: %s", exc)


async def _safe_delete(message) -> None:
    try:
        await message.delete()
    except Exception:
        pass


# ── Error Handler ─────────────────────────────────────────────────────────────
async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Unhandled exception while processing update:", exc_info=context.error)


# ── Helper ────────────────────────────────────────────────────────────────────
def _progress_bar(pct: float, width: int = 10) -> str:
    pct = max(0.0, min(100.0, pct))
    filled = int(width * pct / 100)
    return "█" * filled + "░" * (width - filled)


# ── Bot startup ───────────────────────────────────────────────────────────────
async def post_init(application: Application) -> None:
    await application.bot.set_my_commands([
        BotCommand("start", "Welcome message"),
        BotCommand("help", "Usage guide"),
        BotCommand("status", "Daily usage stats"),
        BotCommand("cancel", "Cancel current download"),
        BotCommand("about", "Bot info"),
    ])
    logger.info("Bot commands registered successfully.")


def main() -> None:
    threading.Thread(target=start_health_server, daemon=True).start()

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("about", cmd_about))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_url))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_error_handler(error_handler)

    logger.info("Bot polling is active… (max concurrent downloads: %d)", MAX_CONCURRENT_DOWNLOADS)
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
