"""
Advanced Instagram & Twitter/X Downloader Telegram Bot
my_bot.py — Main entry point (Render / Koyeb compatible with background health server)
Supports: videos (HD/SD/Audio), single photos, carousels (photos, videos, mixed)
"""

import os
import sys
import html
import time
import shutil
import logging
import asyncio
import threading
from contextlib import ExitStack
from http.server import HTTPServer, BaseHTTPRequestHandler

from telegram import Update, BotCommand, InputMediaPhoto, InputMediaVideo
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes,
)
from download_handler import DownloadHandler
from metadata_handler import MetadataHandler

# ─── Logging ────────────────────────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    level=logging.INFO,
    handlers=[logging.FileHandler("bot.log"), logging.StreamHandler(sys.stdout)],
)
# httpx logs full request URLs at INFO level, and Telegram API URLs contain the
# bot token. Keep these loggers quiet so the token never lands in logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# ─── Web Service Health Check Server ─────────────────────────────────────────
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
        # Fixes 501 Not Implemented error for HEAD requests from monitoring bots
        self._send_ok()

    def log_message(self, format, *args):
        return  # suppress routine ping logs

def start_health_server():
    port = int(os.getenv("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    logger.info(f"Health check server running on port {port}")
    server.serve_forever()

# ─── Config & Validation ────────────────────────────────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN or BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
    logger.error("CRITICAL: BOT_TOKEN environment variable is missing or invalid!")
    sys.exit(1)

def _load_allowed_users() -> set:
    """ALLOWED_USERS env var (comma-separated IDs) overrides the built-in default list."""
    raw = os.getenv("ALLOWED_USERS", "").strip()
    if raw:
        try:
            return {int(x) for x in raw.replace(" ", "").split(",") if x}
        except ValueError:
            logger.error("ALLOWED_USERS is malformed; falling back to the default list.")
    return {1362997526, 7509064576, 1531684547}

ALLOWED_USERS = _load_allowed_users()
MAX_DAILY_MB  = int(os.getenv("MAX_DAILY_MB", "1024"))
MAX_PARALLEL  = int(os.getenv("MAX_PARALLEL_DOWNLOADS", "2"))
DOWNLOADS_DIR = "downloads"
COOKIES_FILE  = os.path.join(DOWNLOADS_DIR, "cookies.txt")

# Telegram bot upload limits
MAX_VIDEO_MB = 49      # bots can upload up to 50 MB
MAX_PHOTO_MB = 10      # larger photos are sent as documents (up to 50 MB)
UPLOAD_TIMEOUTS = dict(read_timeout=180, write_timeout=180, connect_timeout=30, pool_timeout=30)

os.makedirs(DOWNLOADS_DIR, exist_ok=True)

# ── Instagram cookies ───────────────────────────────────────────────────────
# Render Secret Files are mounted read-only at /etc/secrets/<name>. yt-dlp
# rewrites its cookie jar, so we copy the secret to a writable path first.
SECRET_COOKIES = os.getenv("COOKIES_SECRET_PATH", "/etc/secrets/instagram_cookies.txt")

def _prepare_cookies() -> None:
    source = None
    if os.path.isfile(SECRET_COOKIES):
        shutil.copyfile(SECRET_COOKIES, COOKIES_FILE)
        source = "Render secret file"
    elif os.getenv("COOKIES_TXT"):
        with open(COOKIES_FILE, "w", encoding="utf-8") as f:
            f.write(os.environ["COOKIES_TXT"])
        source = "COOKIES_TXT env var"

    if not source:
        logger.warning("No Instagram cookies found - login-only posts will fail.")
        return

    try:
        os.chmod(COOKIES_FILE, 0o600)
    except OSError:
        pass
    with open(COOKIES_FILE, encoding="utf-8", errors="ignore") as f:
        content = f.read()
    # Only booleans are logged - never the cookie contents.
    logger.info("Cookies loaded from %s | netscape_header=%s | has_sessionid=%s",
                source, content.lstrip().startswith("# Netscape HTTP Cookie File"),
                "sessionid" in content)

_prepare_cookies()

download_handler = DownloadHandler(downloads_dir=DOWNLOADS_DIR,
                                   cookies_file=COOKIES_FILE,
                                   max_daily_mb=MAX_DAILY_MB)
metadata_handler = MetadataHandler()

# Users with a request currently in progress (one at a time per user)
BUSY: set = set()
_semaphore = None

def get_semaphore() -> asyncio.Semaphore:
    """Global cap on simultaneous downloads (keeps the Render instance healthy)."""
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(MAX_PARALLEL)
    return _semaphore

# ─── Helpers ────────────────────────────────────────────────────────────────
def friendly_error(exc: Exception) -> str:
    """Translate raw yt-dlp / network errors into clear user-facing messages."""
    m = str(exc).lower()
    if "cancelled" in m or "canceled" in m:
        return "Download cancelled."
    if "empty media response" in m or "login required" in m or "cookies" in m \
            or "log in" in m or "logged-in" in m or "checkpoint" in m:
        return ("Instagram requires login for this post, and the bot's Instagram "
                "session was rejected or has expired. The bot owner needs to refresh the cookies.")
    if "private" in m:
        return "This post belongs to a private account that the bot can't access."
    if "not found" in m or "404" in m or "unavailable" in m or "removed" in m:
        return "This post is unavailable or has been deleted."
    if "429" in m or "rate" in m or "too many" in m:
        return "Instagram is rate-limiting the bot right now. Please try again in a few minutes."
    if "unsupported url" in m:
        return "This link type isn't supported."
    if "no media could be downloaded" in m or "no media entries" in m:
        return ("No media could be downloaded from this post. It may need login, "
                "or the post type isn't supported.")
    if "exceed" in m and "limit" in m:
        return str(exc)
    if "timed out" in m or "timeout" in m:
        return "The connection timed out. Please try again."
    return "Something went wrong while downloading. Please try again."

async def safe_edit(message, text: str, **kwargs) -> None:
    """Edit a message, ignoring 'not modified' / flood / deleted-message errors."""
    try:
        await message.edit_text(text, **kwargs)
    except Exception as exc:
        logger.debug("edit_text ignored: %s", exc)

def _progress_bar(pct: float, width: int = 10) -> str:
    filled = int(width * pct / 100)
    return "█" * filled + "░" * (width - filled)

async def _send_one(message, item: dict, caption) -> None:
    """Send a single item as video / photo / document, closing the file afterwards."""
    kw = {"caption": caption, "parse_mode": "HTML"} if caption else {}
    with open(item["filepath"], "rb") as fh:
        if item["kind"] == "video":
            await message.reply_video(video=fh, supports_streaming=True, **kw, **UPLOAD_TIMEOUTS)
        elif item["kind"] == "photo":
            await message.reply_photo(photo=fh, **kw, **UPLOAD_TIMEOUTS)
        else:
            await message.reply_document(document=fh, **kw, **UPLOAD_TIMEOUTS)

async def _send_items(message, items: list, caption: str) -> int:
    """
    Send downloaded items using send_photo / send_video / send_media_group.
    - batches of up to 10 (Telegram's media-group limit), photos+videos mixed
    - photos over 10 MB go out as documents
    - if a group is rejected, items are re-sent one by one as documents
    Returns the number of items that could not be sent.
    """
    pending = {"caption": caption}
    def take_caption():
        c, pending["caption"] = pending["caption"], None
        return c

    docs = [dict(r, kind="document") for r in items
            if r["kind"] == "photo" and r["size_mb"] > MAX_PHOTO_MB]
    media = [r for r in items if not (r["kind"] == "photo" and r["size_mb"] > MAX_PHOTO_MB)]
    failed = 0

    for start in range(0, len(media), 10):
        batch = media[start:start + 10]
        try:
            if len(batch) == 1:
                await _send_one(message, batch[0], take_caption())
            else:
                cap = take_caption()
                with ExitStack() as stack:
                    group = []
                    for j, r in enumerate(batch):
                        fh = stack.enter_context(open(r["filepath"], "rb"))
                        kw = {"caption": cap, "parse_mode": "HTML"} if (j == 0 and cap) else {}
                        if r["kind"] == "video":
                            group.append(InputMediaVideo(fh, supports_streaming=True, **kw))
                        else:
                            group.append(InputMediaPhoto(fh, **kw))
                    await message.reply_media_group(group, **UPLOAD_TIMEOUTS)
        except Exception:
            logger.exception("Sending batch failed; falling back to individual documents")
            for r in batch:
                try:
                    await _send_one(message, dict(r, kind="document"), None)
                except Exception:
                    failed += 1
                    logger.exception("Document fallback failed for %s", r["filepath"])

    for r in docs:
        try:
            await _send_one(message, r, take_caption())
        except Exception:
            failed += 1
            logger.exception("Sending oversized photo as document failed")
    return failed

# ── Commands ────────────────────────────────────────────────────────────────
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    await update.message.reply_html(
        f"👋 Hello <b>{html.escape(user.first_name or 'there')}</b>!\n\n"
        "📥 <b>Media Downloader Bot</b>\n\n"
        "Send me any Instagram or Twitter/X link and I'll download it for you.\n\n"
        "🎬 Supports:\n• Instagram Reels, Posts, Photos, Carousels\n• Twitter/X Videos and Photos\n\n"
        "📋 Commands:\n/start — Welcome\n/help — Usage\n/status — Daily usage\n/cancel — Cancel download\n/about — Bot info\n\n"
        "⚡ Powered by yt-dlp"
    )

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_html(
        "📖 <b>How to use:</b>\n\n"
        "1️⃣ Copy an Instagram or Twitter/X link\n"
        "2️⃣ Paste it here\n"
        "3️⃣ Reels/videos → choose quality\nPhotos and carousels → sent automatically\n\n"
        "🎬 Video qualities:\n• HD up to 720p\n• SD up to 360p\n• 🎵 Audio only\n\n"
        "🖼 Photo support:\n• Single photos\n• Carousels with photos and/or videos\n\n"
        f"⚠️ Daily limit: {MAX_DAILY_MB} MB per user\n"
        f"⚠️ Telegram limit: videos up to {MAX_VIDEO_MB} MB"
    )

async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid  = update.effective_user.id
    used = download_handler.get_daily_usage(uid)
    pct  = (used / MAX_DAILY_MB) * 100
    bar  = _progress_bar(pct)
    await update.message.reply_html(
        f"📊 <b>Your Daily Usage</b>\n<code>{bar}</code> {pct:.1f}%\n"
        f"Used: {used:.2f} MB\nLimit: {MAX_DAILY_MB} MB\nLeft: {max(0, MAX_DAILY_MB - used):.2f} MB"
    )

async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if download_handler.cancel_download(uid):
        await update.message.reply_text("❌ Cancelling your download…")
    else:
        await update.message.reply_text("ℹ️ No active download.")

async def cmd_about(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_html(
        "🤖 <b>Media Downloader Bot</b>\nVersion 3.1.0\nEngine yt-dlp\nFramework python-telegram-bot\n\n"
        "Supports:\n• Instagram — Reels, Posts, Photos, Carousels\n• Twitter/X — Videos and Photos"
    )

# ── URL handler ──────────────────────────────────────────────────────────────
async def handle_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid  = update.effective_user.id
    text = (update.message.text or "").strip()

    if ALLOWED_USERS and uid not in ALLOWED_USERS:
        await update.message.reply_text("🚫 Not authorised.")
        return

    url = metadata_handler.extract_url(text)
    if not url:
        await update.message.reply_text(
            "⚠️ Unsupported link. Send an Instagram (Reel/post) or Twitter/X link.")
        return

    used = download_handler.get_daily_usage(uid)
    if used >= MAX_DAILY_MB:
        await update.message.reply_text("🚫 Daily limit reached.")
        return

    if uid in BUSY:
        await update.message.reply_text("⏳ Still working on your previous request. Please wait.")
        return

    BUSY.add(uid)
    try:
        download_handler.purge_stale()
        status_msg = await update.message.reply_text("🔍 Fetching info…")
        try:
            async with get_semaphore():
                meta = await metadata_handler.fetch_metadata(url, COOKIES_FILE)
        except Exception as exc:
            logger.exception("Metadata fetch failed for user %s", uid)
            await safe_edit(status_msg, f"❌ {friendly_error(exc)}")
            return

        if meta.get("is_photo") or meta.get("is_carousel"):
            await _handle_photo(update, context, status_msg, url, meta, uid)
            return

        context.user_data["pending_url"]  = url
        context.user_data["pending_meta"] = meta
        keyboard = download_handler.build_quality_keyboard(meta, uid)
        await safe_edit(
            status_msg,
            metadata_handler.format_meta_message(meta, used, MAX_DAILY_MB),
            parse_mode="HTML",
            reply_markup=keyboard,
        )
    finally:
        BUSY.discard(uid)

async def _handle_photo(update, context, status_msg, url, meta, uid):
    """Photos, photo carousels, video carousels and mixed carousels."""
    used = download_handler.get_daily_usage(uid)
    await safe_edit(
        status_msg,
        metadata_handler.format_photo_message(meta, used, MAX_DAILY_MB),
        parse_mode="HTML",
    )

    results: list = []
    try:
        async with get_semaphore():
            results = await download_handler.download_carousel(url, uid, COOKIES_FILE)

        sendable, skipped = [], 0
        for r in results:
            if r["kind"] == "video" and r["size_mb"] > MAX_VIDEO_MB:
                skipped += 1
            elif r["kind"] == "photo" and r["size_mb"] > MAX_VIDEO_MB:
                skipped += 1
            else:
                sendable.append(r)
        if not sendable:
            raise ValueError("All items exceed Telegram's upload size limit.")

        await safe_edit(status_msg, f"📤 Uploading {len(sendable)} item(s)…")
        caption = (
            f"🖼 <b>{html.escape(meta.get('title', 'Post'))}</b>\n"
            f"👤 @{html.escape(str(meta.get('uploader', 'unknown')))}\n"
            f"🔗 <a href=\"{html.escape(url, quote=True)}\">Original</a>"
        )
        failed = await _send_items(update.message, sendable, caption)

        notes = []
        if skipped:
            notes.append(f"{skipped} item(s) skipped (over Telegram's {MAX_VIDEO_MB} MB limit)")
        if failed:
            notes.append(f"{failed} item(s) failed to upload")
        if notes:
            await update.message.reply_text("ℹ️ " + "; ".join(notes) + ".")
        try:
            await status_msg.delete()
        except Exception:
            pass
    except Exception as exc:
        logger.exception("Photo/carousel flow failed for user %s", uid)
        await safe_edit(status_msg, f"❌ {friendly_error(exc)}")
    finally:
        download_handler.cleanup_list(results)

# ── Quality-button callback (single video / Reel flow) ───────────────────────
async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    uid  = query.from_user.id
    data = query.data or ""
    if not data.startswith("dl:"):
        return
    if ALLOWED_USERS and uid not in ALLOWED_USERS:
        return

    quality = data[3:]
    msg = query.message

    if quality == "cancel":
        download_handler.cancel_download(uid)
        context.user_data.pop("pending_url", None)
        context.user_data.pop("pending_meta", None)
        await safe_edit(msg, "❌ Cancelled.")
        return

    url  = context.user_data.get("pending_url")
    meta = context.user_data.get("pending_meta") or {}
    if not url:
        await safe_edit(msg, "⚠️ Session expired. Please send the link again.")
        return

    if uid in BUSY:
        await msg.reply_text("⏳ Still working on your previous request. Please wait.")
        return

    BUSY.add(uid)
    result = None
    try:
        await safe_edit(msg, f"⏳ Downloading {quality.upper()}…")

        last = {"t": 0.0}
        def _on_progress(p: float) -> None:
            now = time.monotonic()
            if now - last["t"] < 2.5 and p < 100:
                return
            last["t"] = now
            asyncio.create_task(safe_edit(msg, f"📥 {p:.0f}% done"))

        async with get_semaphore():
            result = await download_handler.download(url, quality, uid, COOKIES_FILE, _on_progress)

        if result["size_mb"] > MAX_VIDEO_MB:
            hint = "Try SD quality or audio only." if quality == "hd" else \
                   "Try a lower quality." if quality == "sd" else ""
            await safe_edit(
                msg,
                f"⚠️ The file is {result['size_mb']:.0f} MB, over Telegram's {MAX_VIDEO_MB} MB "
                f"limit for bots. {hint}",
            )
            return

        await safe_edit(msg, "📤 Uploading…")
        title    = html.escape(meta.get("title", "Video"))
        uploader = html.escape(str(meta.get("uploader", "unknown")))
        caption = (f"📹 <b>{title}</b>\n👤 @{uploader}\n"
                   f"📦 {result['size_mb']:.2f} MB | {quality.upper()}")
        with open(result["filepath"], "rb") as fh:
            if quality == "audio":
                await msg.reply_audio(audio=fh, caption=caption, parse_mode="HTML",
                                      **UPLOAD_TIMEOUTS)
            else:
                await msg.reply_video(video=fh, caption=caption, parse_mode="HTML",
                                      supports_streaming=True, **UPLOAD_TIMEOUTS)
        try:
            await msg.delete()
        except Exception:
            pass
    except Exception as exc:
        logger.exception("Video download flow failed for user %s", uid)
        await safe_edit(msg, f"❌ {friendly_error(exc)}")
    finally:
        BUSY.discard(uid)
        if result:
            download_handler.cleanup(result.get("filepath"))

# ── Error Handler ───────────────────────────────────────────────────────────
async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Exception while handling an update:", exc_info=context.error)

# ── Bot startup ────────────────────────────────────────────────────────────
async def post_init(application: Application) -> None:
    await application.bot.set_my_commands([
        BotCommand("start",  "Welcome message"),
        BotCommand("help",   "Usage guide"),
        BotCommand("status", "Daily usage stats"),
        BotCommand("cancel", "Cancel current download"),
        BotCommand("about",  "Bot info"),
    ])
    logger.info("Bot commands registered successfully.")

def main() -> None:
    # 1. Background HTTP server for Render health checks
    threading.Thread(target=start_health_server, daemon=True).start()

    # 2. Telegram application.
    #    concurrent_updates lets /cancel and other users' messages be handled
    #    while a download is running (otherwise updates queue up one by one).
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)
        .post_init(post_init)
        .build()
    )

    app.add_handler(CommandHandler("start",  cmd_start))
    app.add_handler(CommandHandler("help",   cmd_help))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("about",  cmd_about))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_url))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_error_handler(error_handler)

    logger.info("Bot polling is active…")
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
    )

if __name__ == "__main__":
    main()
