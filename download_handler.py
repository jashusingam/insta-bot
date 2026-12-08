"""
download_handler.py — Download engine for Instagram and Twitter/X
Handles Reels/videos, single photos, multi-photo carousels, mixed photo+video carousels,
attached photo-post background music, Render Secret File / env cookie resolution,
daily quota, progress, and guaranteed cleanup.

"""

import asyncio
import json
import logging
import os
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import httpx
import yt_dlp
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from metadata_handler import COMMON_HEADERS, IMAGE_EXTS, MetadataHandler, load_netscape_cookies

logger = logging.getLogger(__name__)

# Telegram Bot API upload limits (with small safety margin)
TELEGRAM_MAX_FILE_MB = 49.5
TELEGRAM_MAX_PHOTO_MB = 9.8

# Render Secret File mount paths (checked in order)
RENDER_SECRET_COOKIE_PATHS = (
    "/etc/secrets/COOKIES_TXT",
    "/etc/secrets/instagram_cookies.txt",
)

QUALITY_PROFILES = {
    "hd": {
        "label": "⬇️  HD Quality (Max 720p)",
        "format": "bestvideo[height<=720]+bestaudio/best[height<=720]/best",
        "ext": "mp4",
        "width": None,
        "height": 720,
    },
    "sd": {
        "label": "⬇️  SD Quality (Max 360p)",
        "format": "bestvideo[height<=360]+bestaudio/best[height<=360]/best",
        "ext": "mp4",
        "width": None,
        "height": 360,
    },
    "audio": {
        "label": "🎵  Audio only",
        "format": "bestaudio/best",
        "ext": "mp3",
        "width": None,
        "height": None,
    },
}


def _normalise_cookie_text(raw: str) -> str:
    """Normalise line endings (and single-line escaped \\n) in Netscape cookie text."""
    text = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if "\n" not in text and "\\n" in text:
        text = text.replace("\\n", "\n")
    return text + "\n"


def _log_cookie_sanity(runtime_path: Path, source_label: str) -> None:
    """
    Verify the cookie file parses and check whether an Instagram sessionid exists.
    Never logs cookie values or secrets.
    """
    jar = load_netscape_cookies(str(runtime_path))
    has_session = bool(jar.get("sessionid"))
    if has_session:
        logger.info(
            "Loaded Instagram cookies from %s into private runtime file (sessionid present).",
            source_label,
        )
    else:
        logger.warning(
            "Loaded cookies from %s, but no Instagram 'sessionid' cookie was detected. "
            "Export cookies in Netscape format while logged into Instagram, or login-gated posts will fail.",
            source_label,
        )


def resolve_cookies_file(downloads_dir: str = "downloads") -> Optional[str]:
    """
    Securely locate Instagram cookies and copy them into a writable private runtime file.

    Priority:
      1. INSTAGRAM_COOKIES_FILE environment variable (custom path)
      2. /etc/secrets/COOKIES_TXT (Render Secret File named COOKIES_TXT)
      3. /etc/secrets/instagram_cookies.txt (Render Secret File named instagram_cookies.txt)
      4. COOKIES_TXT environment variable (raw Netscape cookie content)
      5. <downloads_dir>/cookies.txt (local development fallback)
    """
    downloads_path = Path(downloads_dir)
    downloads_path.mkdir(parents=True, exist_ok=True)
    runtime_path = downloads_path / ".runtime_cookies.txt"

    candidate_paths: list[tuple[str, str]] = []
    custom_path = os.getenv("INSTAGRAM_COOKIES_FILE")
    if custom_path:
        candidate_paths.append(("INSTAGRAM_COOKIES_FILE", custom_path))
    for secret_path in RENDER_SECRET_COOKIE_PATHS:
        candidate_paths.append((f"Render Secret File ({os.path.basename(secret_path)})", secret_path))

    for source_label, src in candidate_paths:
        if os.path.isfile(src) and os.path.getsize(src) > 0:
            try:
                raw = Path(src).read_text(encoding="utf-8", errors="ignore")
                runtime_path.write_text(_normalise_cookie_text(raw), encoding="utf-8")
                os.chmod(runtime_path, 0o600)
                _log_cookie_sanity(runtime_path, source_label)
                return str(runtime_path)
            except Exception as exc:
                logger.error("Failed to load cookies from %s: %s", source_label, exc)

    cookies_env = os.getenv("COOKIES_TXT")
    if cookies_env and cookies_env.strip():
        try:
            runtime_path.write_text(_normalise_cookie_text(cookies_env), encoding="utf-8")
            os.chmod(runtime_path, 0o600)
            _log_cookie_sanity(runtime_path, "COOKIES_TXT environment variable")
            return str(runtime_path)
        except Exception as exc:
            logger.error("Failed to write cookies from COOKIES_TXT: %s", exc)

    local_fallback = downloads_path / "cookies.txt"
    if local_fallback.is_file() and local_fallback.stat().st_size > 0:
        try:
            shutil.copyfile(local_fallback, runtime_path)
            os.chmod(runtime_path, 0o600)
            _log_cookie_sanity(runtime_path, "local downloads/cookies.txt")
            return str(runtime_path)
        except Exception as exc:
            logger.error("Failed to copy local cookies.txt: %s", exc)

    logger.warning(
        "No Instagram cookies found (checked INSTAGRAM_COOKIES_FILE, %s, COOKIES_TXT env, local cookies.txt). "
        "Login-required Instagram posts may fail.",
        ", ".join(RENDER_SECRET_COOKIE_PATHS),
    )
    return None


def _best_image_url(entry: dict) -> tuple[Optional[str], str]:
    """
    Extract the best direct image URL and file extension from a yt-dlp info entry.
    Priority: image-typed format -> top-level url -> thumbnail.
    """
    formats = entry.get("formats") or []
    image_fmts = [
        f for f in formats
        if (f.get("ext") or "").lower() in IMAGE_EXTS and f.get("url")
    ]
    if image_fmts:
        best = max(
            image_fmts,
            key=lambda f: (
                f.get("filesize")
                or f.get("filesize_approx")
                or (f.get("width") or 0) * (f.get("height") or 0)
                or 0
            ),
        )
        return best["url"], (best.get("ext") or "jpg").lower()

    top_url = entry.get("url") or ""
    top_ext = (entry.get("ext") or "").lower()
    if top_url and top_ext in IMAGE_EXTS:
        return top_url, top_ext
    if top_url:
        url_ext = top_url.split("?")[0].rsplit(".", 1)[-1].lower()
        if url_ext in IMAGE_EXTS:
            return top_url, url_ext

    thumbnail = entry.get("thumbnail") or ""
    if thumbnail:
        thumb_ext = thumbnail.split("?")[0].rsplit(".", 1)[-1].lower()
        if thumb_ext not in IMAGE_EXTS:
            thumb_ext = "jpg"
        logger.info("Using thumbnail as image source (best available for this entry).")
        return thumbnail, thumb_ext

    return None, "jpg"


class DownloadHandler:

    def __init__(
        self,
        downloads_dir: str = "downloads",
        cookies_file: Optional[str] = None,
        max_daily_mb: float = 1024.0,
    ):
        self.downloads_dir = Path(downloads_dir)
        self.cookies_file = cookies_file
        self.max_daily_mb = max_daily_mb

        self.downloads_dir.mkdir(parents=True, exist_ok=True)

        self._usage: dict[int, dict] = {}
        self._active: dict[int, yt_dlp.YoutubeDL] = {}

        self._usage_file = self.downloads_dir / ".usage.json"
        self._load_usage()

    # ── Public API ────────────────────────────────────────────────────────────

    def get_daily_usage(self, uid: int) -> float:
        self._ensure_fresh(uid)
        return self._usage.get(uid, {}).get("used_mb", 0.0)

    def cancel_download(self, uid: int) -> bool:
        ydl = self._active.pop(uid, None)
        if ydl:
            try:
                ydl.stop_download()
            except Exception:
                pass
            return True
        return False

    def build_quality_keyboard(self, meta: dict, uid: int) -> InlineKeyboardMarkup:
        rows = [
            [InlineKeyboardButton(profile["label"], callback_data=f"dl:{key}")]
            for key, profile in QUALITY_PROFILES.items()
        ]
        rows.append([InlineKeyboardButton("❌  Cancel", callback_data="dl:cancel")])
        return InlineKeyboardMarkup(rows)

    def purge_stale_files(self) -> int:
        """Delete leftover temporary media files in downloads_dir on startup."""
        keep = {".usage.json", ".runtime_cookies.txt", "cookies.txt"}
        removed = 0
        for item in self.downloads_dir.iterdir():
            if item.is_file() and item.name not in keep:
                try:
                    item.unlink()
                    removed += 1
                except Exception as exc:
                    logger.warning("Could not remove stale file %s: %s", item.name, exc)
        if removed:
            logger.info("Purged %d stale temporary file(s) from %s.", removed, self.downloads_dir)
        return removed

    # ── Single video / Reel download ──────────────────────────────────────────

    async def download(
        self,
        url: str,
        quality: str,
        user_id: int,
        cookies_file: Optional[str] = None,
        progress_callback: Optional[Callable[[float], None]] = None,
    ) -> dict:
        if quality == "cancel":
            raise ValueError("Download cancelled by user.")

        profile = QUALITY_PROFILES.get(quality)
        if not profile:
            raise ValueError(f"Unknown quality: {quality}")

        active_cookies = cookies_file or self.cookies_file
        ts = int(time.time())
        out_path = self.downloads_dir / f"{user_id}_{ts}.%(ext)s"

        main_loop = asyncio.get_running_loop()
        pct_holder = [0.0]

        def _progress_hook(d):
            if not progress_callback:
                return
            if d["status"] == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 1
                downloaded = d.get("downloaded_bytes", 0)
                pct = min(downloaded / total * 100, 99.9)
                if pct - pct_holder[0] >= 10:
                    pct_holder[0] = pct
                    self._safe_progress(main_loop, progress_callback, pct)
            elif d["status"] == "finished":
                self._safe_progress(main_loop, progress_callback, 100.0)

        ydl_opts = {
            "format": profile["format"],
            "outtmpl": str(out_path),
            "merge_output_format": "mp4",
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "progress_hooks": [_progress_hook],
            "socket_timeout": 30,
            "retries": 5,
            "http_headers": COMMON_HEADERS,
        }

        if active_cookies and os.path.isfile(active_cookies) and os.path.getsize(active_cookies) > 0:
            ydl_opts["cookiefile"] = active_cookies

        if quality == "audio":
            ydl_opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]

        def _run():
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                self._active[user_id] = ydl
                try:
                    ydl.download([url])
                finally:
                    self._active.pop(user_id, None)

        await main_loop.run_in_executor(None, _run)

        filepath = self._find_file(self.downloads_dir, user_id, ts, profile["ext"])
        if not filepath:
            raise FileNotFoundError("Downloaded file was not found.")

        size_mb = os.path.getsize(filepath) / (1024 * 1024)
        self._add_usage(user_id, size_mb)

        return {
            "type": "audio" if quality == "audio" else "video",
            "filepath": filepath,
            "size_mb": size_mb,
            "width": profile["width"],
            "height": profile["height"],
        }

    # ── Photo-post background song download ───────────────────────────────────

    async def download_audio_url(
        self,
        audio_url: str,
        user_id: int,
        cookies_file: Optional[str] = None,
        ext: str = "m4a",
    ) -> dict:
        """Download a direct audio/music track attached to an Instagram photo post."""
        active_cookies = cookies_file or self.cookies_file
        cookies = load_netscape_cookies(active_cookies)
        ts = int(time.time())
        filepath = self.downloads_dir / f"{user_id}_{ts}_music.{ext}"

        try:
            async with httpx.AsyncClient(
                headers=COMMON_HEADERS,
                cookies=cookies,
                follow_redirects=True,
                timeout=30.0,
            ) as client:
                await self._stream_to_file(client, audio_url, filepath)
            size_mb = filepath.stat().st_size / (1024 * 1024)
            self._add_usage(user_id, size_mb)
            logger.info("Photo-post music downloaded — %.2f MB", size_mb)
            return {"type": "audio", "filepath": str(filepath), "size_mb": size_mb}
        except Exception:
            self.cleanup(str(filepath))
            raise

    # ── Photo & Carousel (Photos, Videos, or Mixed) download ──────────────────

    async def download_media_items(
        self,
        url: str,
        user_id: int,
        cookies_file: Optional[str] = None,
        media_items: Optional[list] = None,
        quality: str = "hd",
    ) -> list[dict]:
        """
        Download single photo, multi-photo carousel, multi-video carousel, or mixed carousel.

        Returns a list of dicts:
          [{"type": "photo" | "video", "filepath": str, "size_mb": float}, ...]
        """
        active_cookies = cookies_file or self.cookies_file
        ts = int(time.time())
        results: list[dict] = []

        # Path A: Pre-extracted direct URLs (from Instagram photo/carousel fallback)
        if media_items:
            cookies = load_netscape_cookies(active_cookies)
            async with httpx.AsyncClient(
                headers=COMMON_HEADERS,
                cookies=cookies,
                follow_redirects=True,
                timeout=45.0,
            ) as client:
                for i, item in enumerate(media_items, start=1):
                    item_url = item.get("url")
                    item_type = item.get("type", "photo")
                    ext = item.get("ext") or ("mp4" if item_type == "video" else "jpg")
                    if not item_url:
                        continue

                    filepath = self.downloads_dir / f"{user_id}_{ts}_{i:02d}.{ext}"
                    try:
                        await self._stream_to_file(client, item_url, filepath)
                        size_mb = filepath.stat().st_size / (1024 * 1024)
                        self._add_usage(user_id, size_mb)
                        results.append({
                            "type": item_type,
                            "filepath": str(filepath),
                            "size_mb": size_mb,
                        })
                        logger.info(
                            "Media %d/%d (%s) downloaded — %.2f MB",
                            i, len(media_items), item_type, size_mb,
                        )
                    except Exception as exc:
                        logger.error("Failed to download %s %d: %s", item_type, i, exc)
                        self.cleanup(str(filepath))

            if not results:
                raise FileNotFoundError("No media items could be downloaded from this post.")
            return results

        # Path B: Extract entries via yt-dlp (skip_download=True) and download each item by type
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "socket_timeout": 20,
            "http_headers": COMMON_HEADERS,
        }
        if active_cookies and os.path.isfile(active_cookies) and os.path.getsize(active_cookies) > 0:
            ydl_opts["cookiefile"] = active_cookies

        main_loop = asyncio.get_running_loop()

        def _extract():
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                return ydl.extract_info(url, download=False)

        info = await main_loop.run_in_executor(None, _extract)
        entries = [e for e in (info.get("entries") or []) if e] if info.get("_type") == "playlist" else [info]
        if not entries:
            raise ValueError("No media entries found for this URL.")

        cookies = load_netscape_cookies(active_cookies)
        profile = QUALITY_PROFILES.get(quality, QUALITY_PROFILES["hd"])

        async with httpx.AsyncClient(
            headers=COMMON_HEADERS,
            cookies=cookies,
            follow_redirects=True,
            timeout=45.0,
        ) as client:
            for i, entry in enumerate(entries, start=1):
                if MetadataHandler._is_entry_video(entry):
                    item_res = await self._download_carousel_video_entry(
                        entry=entry,
                        fallback_url=url,
                        index=i,
                        user_id=user_id,
                        ts=ts,
                        profile=profile,
                        cookies_file=active_cookies,
                        main_loop=main_loop,
                    )
                    if item_res:
                        results.append(item_res)
                else:
                    img_url, ext = _best_image_url(entry)
                    if not img_url:
                        logger.warning("No image URL found for entry %d — skipping.", i)
                        continue
                    filepath = self.downloads_dir / f"{user_id}_{ts}_{i:02d}.{ext}"
                    try:
                        await self._stream_to_file(client, img_url, filepath)
                        size_mb = filepath.stat().st_size / (1024 * 1024)
                        self._add_usage(user_id, size_mb)
                        results.append({
                            "type": "photo",
                            "filepath": str(filepath),
                            "size_mb": size_mb,
                        })
                        logger.info("Image %d/%d downloaded — %.2f MB", i, len(entries), size_mb)
                    except Exception as exc:
                        logger.error("Failed to download image %d: %s", i, exc)
                        self.cleanup(str(filepath))

        if not results:
            raise FileNotFoundError(
                "No media could be downloaded from this post. "
                "If it's a private account or login-gated post, verify Instagram cookies."
            )

        return results

    async def download_image(
        self,
        url: str,
        user_id: int,
        cookies_file: Optional[str] = None,
        media_items: Optional[list] = None,
    ) -> list[dict]:
        """Backward-compatible wrapper around download_media_items for photo posts."""
        return await self.download_media_items(
            url=url,
            user_id=user_id,
            cookies_file=cookies_file,
            media_items=media_items,
        )

    async def _download_carousel_video_entry(
        self,
        entry: dict,
        fallback_url: str,
        index: int,
        user_id: int,
        ts: int,
        profile: dict,
        cookies_file: Optional[str],
        main_loop: asyncio.AbstractEventLoop,
    ) -> Optional[dict]:
        """Download a single video item inside a carousel with a unique indexed filename."""
        entry_url = entry.get("webpage_url") or entry.get("url") or fallback_url
        prefix = f"{user_id}_{ts}_{index:02d}"
        out_path = self.downloads_dir / f"{prefix}.%(ext)s"

        ydl_opts = {
            "format": profile["format"],
            "outtmpl": str(out_path),
            "merge_output_format": "mp4",
            "quiet": True,
            "no_warnings": True,
            "playlist_items": str(index),
            "socket_timeout": 30,
            "retries": 3,
            "http_headers": COMMON_HEADERS,
        }
        if cookies_file and os.path.isfile(cookies_file) and os.path.getsize(cookies_file) > 0:
            ydl_opts["cookiefile"] = cookies_file

        def _run():
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([entry_url])

        try:
            await main_loop.run_in_executor(None, _run)
            filepath = self._find_by_prefix(self.downloads_dir, prefix)
            if not filepath:
                logger.warning("Carousel video %d did not produce an output file.", index)
                return None
            size_mb = os.path.getsize(filepath) / (1024 * 1024)
            self._add_usage(user_id, size_mb)
            logger.info("Carousel video %d downloaded — %.2f MB", index, size_mb)
            return {"type": "video", "filepath": filepath, "size_mb": size_mb}
        except Exception as exc:
            logger.error("Failed to download carousel video %d: %s", index, exc)
            return None

    @staticmethod
    async def _stream_to_file(client: httpx.AsyncClient, url: str, dest: Path) -> None:
        """Stream an HTTP response to disk to avoid holding large files in memory."""
        async with client.stream("GET", url) as resp:
            resp.raise_for_status()
            with open(dest, "wb") as f:
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    f.write(chunk)

    # ── Shared helpers ────────────────────────────────────────────────────────

    @staticmethod
    def _safe_progress(
        loop: asyncio.AbstractEventLoop,
        callback: Callable[[float], None],
        pct: float,
    ) -> None:
        try:
            loop.call_soon_threadsafe(callback, pct)
        except Exception as exc:
            logger.warning("Could not schedule progress update: %s", exc)

    def cleanup(self, filepath: Optional[str]) -> None:
        if filepath and os.path.isfile(filepath):
            try:
                os.remove(filepath)
                logger.info("Cleaned up %s", os.path.basename(filepath))
            except Exception as exc:
                logger.warning("Cleanup failed for %s: %s", filepath, exc)

    def cleanup_list(self, results: list) -> None:
        for r in results:
            self.cleanup(r.get("filepath"))

    # ── Internal ──────────────────────────────────────────────────────────────

    @staticmethod
    def _find_by_prefix(directory: Path, prefix: str) -> Optional[str]:
        for f in directory.iterdir():
            if f.is_file() and (f.stem == prefix or f.name.startswith(prefix + ".")):
                return str(f)
        return None

    def _find_file(self, directory: Path, uid: int, ts: int, ext: str) -> Optional[str]:
        prefix = f"{uid}_{ts}"
        found = self._find_by_prefix(directory, prefix)
        if found:
            return found
        for f in sorted(
            directory.glob(f"*.{ext}"),
            key=lambda x: x.stat().st_mtime,
            reverse=True,
        ):
            if str(uid) in f.name:
                return str(f)
        return None

    def _ensure_fresh(self, uid: int) -> None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        rec = self._usage.get(uid)
        if not rec or rec["date"] != today:
            self._usage[uid] = {"date": today, "used_mb": 0.0}

    def _add_usage(self, uid: int, mb: float) -> None:
        self._ensure_fresh(uid)
        self._usage[uid]["used_mb"] += mb
        self._save_usage()

    def _load_usage(self) -> None:
        if self._usage_file.exists():
            try:
                with open(self._usage_file, encoding="utf-8") as f:
                    raw = json.load(f)
                self._usage = {int(k): v for k, v in raw.items()}
                logger.info("Loaded usage data for %d users.", len(self._usage))
            except Exception as exc:
                logger.warning("Could not load usage file: %s", exc)

    def _save_usage(self) -> None:
        try:
            with open(self._usage_file, "w", encoding="utf-8") as f:
                json.dump(self._usage, f, indent=2)
        except Exception as exc:
            logger.warning("Could not save usage file: %s", exc)
