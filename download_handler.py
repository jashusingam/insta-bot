"""
download_handler.py — Download engine for Instagram and Twitter/X
Handles videos, single photos, carousels (photos + videos), daily quota,
progress, cancellation and cleanup.

Key design for photos / carousels:
  yt-dlp is used ONLY to extract direct media URLs (skip_download=True).
  httpx then downloads the bytes directly. This avoids yt-dlp's video
  format-selection logic ("No video formats found" on photo posts) and
  lets every carousel item be handled individually (photo or video).
"""

import os
import re
import json
import time
import shutil
import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import httpx
import yt_dlp
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from metadata_handler import IMAGE_EXTS, VIDEO_EXTS, is_video_entry

logger = logging.getLogger(__name__)

# Files created by this module are named "<user_id>_<timestamp>..."
_TEMP_NAME_RE = re.compile(r"^\d+_\d+")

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

_COMMON_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
}


# ── Media-URL helpers ─────────────────────────────────────────────────────────

def _best_image_url(entry: dict) -> tuple:
    """
    Extract the best direct image URL and extension from a yt-dlp info entry.
    Returns (url | None, ext).
    Priority: image-typed format → top-level url → thumbnail.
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
        logger.info("Using thumbnail as image source (best available for this entry)")
        return thumbnail, thumb_ext

    return None, "jpg"


def _pick_media(entry: dict) -> tuple:
    """
    Decide what a carousel entry is and where to fetch it.
    Returns (kind, url | None, ext) where kind is 'video' or 'photo'.

    For videos, a progressive (audio+video) HTTP format is preferred, then the
    highest resolution. If only video-only streams exist the clip may be silent.
    """
    if is_video_entry(entry):
        cands = []
        for f in entry.get("formats") or []:
            if not f.get("url"):
                continue
            fext = (f.get("ext") or "").lower()
            vcodec = f.get("vcodec")
            looks_video = (vcodec not in (None, "none", "")) or fext in VIDEO_EXTS
            if not looks_video:
                continue
            if (f.get("protocol") or "https") not in ("http", "https"):
                continue
            cands.append(f)
        if cands:
            best = max(
                cands,
                key=lambda f: (
                    f.get("acodec") != "none",
                    f.get("height") or 0,
                    f.get("tbr") or 0,
                ),
            )
            bext = (best.get("ext") or "").lower()
            return "video", best["url"], bext if bext in VIDEO_EXTS else "mp4"
        top = entry.get("url")
        if top and (entry.get("ext") or "").lower() in VIDEO_EXTS:
            return "video", top, entry["ext"].lower()
        return "video", None, "mp4"

    url, ext = _best_image_url(entry)
    return "photo", url, ext


class DownloadHandler:

    def __init__(
        self,
        downloads_dir: str = "downloads",
        cookies_file: str = "downloads/cookies.txt",
        max_daily_mb: float = 1024.0,
    ):
        self.downloads_dir = Path(downloads_dir)
        self.cookies_file = cookies_file
        self.max_daily_mb = max_daily_mb

        self.downloads_dir.mkdir(parents=True, exist_ok=True)

        self._usage: dict = {}
        self._active: dict = {}
        self._cancelled: set = set()

        self._usage_file = self.downloads_dir / ".usage.json"
        self._load_usage()

        self._ffmpeg_dir = self._resolve_ffmpeg()
        self.purge_stale()

    # ── Public API ────────────────────────────────────────────────────────────

    def get_daily_usage(self, uid: int) -> float:
        self._ensure_fresh(uid)
        return self._usage.get(uid, {}).get("used_mb", 0.0)

    def cancel_download(self, uid: int) -> bool:
        """Flag the user's running download for cancellation. True if one was active."""
        if uid in self._active:
            self._cancelled.add(uid)
            return True
        return False

    def build_quality_keyboard(self, meta: dict, uid: int) -> InlineKeyboardMarkup:
        rows = [
            [InlineKeyboardButton(profile["label"], callback_data=f"dl:{key}")]
            for key, profile in QUALITY_PROFILES.items()
        ]
        rows.append([InlineKeyboardButton("❌  Cancel", callback_data="dl:cancel")])
        return InlineKeyboardMarkup(rows)

    # ── Video / audio download (single Reel or video) ─────────────────────────

    async def download(
        self,
        url: str,
        quality: str,
        user_id: int,
        cookies_file: str,
        progress_callback: Optional[Callable[[float], None]] = None,
    ) -> dict:
        if quality == "cancel":
            raise ValueError("Download cancelled by user.")

        profile = QUALITY_PROFILES.get(quality)
        if not profile:
            raise ValueError(f"Unknown quality: {quality}")

        ts = int(time.time())
        out_path = self.downloads_dir / f"{user_id}_{ts}.%(ext)s"

        main_loop = asyncio.get_running_loop()
        pct_holder = [0.0]
        cancelled = self._cancelled

        def _progress_hook(d):
            if user_id in cancelled:
                raise yt_dlp.utils.DownloadCancelled("Download cancelled by user.")
            if not progress_callback:
                return
            if d["status"] == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 1
                downloaded = d.get("downloaded_bytes", 0)
                pct = min(downloaded / total * 100, 99.9)
                if pct - pct_holder[0] >= 5:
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
            "progress_hooks": [_progress_hook],
            "socket_timeout": 30,
            "retries": 5,
            "http_headers": _COMMON_HEADERS,
        }
        if self._ffmpeg_dir:
            ydl_opts["ffmpeg_location"] = self._ffmpeg_dir
        if cookies_file and os.path.isfile(cookies_file):
            ydl_opts["cookiefile"] = cookies_file

        if quality == "audio":
            ydl_opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]

        loop = asyncio.get_running_loop()

        def _run():
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                self._active[user_id] = ydl
                try:
                    ydl.download([url])
                finally:
                    self._active.pop(user_id, None)

        try:
            await loop.run_in_executor(None, _run)
            filepath = self._find_file(self.downloads_dir, user_id, ts)
            if not filepath:
                raise FileNotFoundError("Downloaded file was not found.")
        except BaseException:
            # Remove partial / leftover files on any failure
            self._cleanup_prefix(user_id, ts)
            raise
        finally:
            self._cancelled.discard(user_id)

        size_mb = os.path.getsize(filepath) / (1024 * 1024)
        self._add_usage(user_id, size_mb)

        return {
            "filepath": filepath,
            "size_mb": size_mb,
            "width": profile["width"],
            "height": profile["height"],
        }

    # ── Photo + carousel download (photos AND videos) ─────────────────────────

    async def download_carousel(self, url: str, user_id: int, cookies_file: str) -> list:
        """
        Download every item of a post (single photo, photo carousel, video
        carousel or mixed carousel).

        1. yt-dlp extract_info(skip_download=True) → direct media URLs
        2. httpx streams each item to disk

        Returns [{"kind": "photo"|"video", "filepath": str, "size_mb": float}, ...]
        """
        ts = int(time.time())

        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "socket_timeout": 20,
            "http_headers": _COMMON_HEADERS,
        }
        if cookies_file and os.path.isfile(cookies_file):
            ydl_opts["cookiefile"] = cookies_file

        loop = asyncio.get_running_loop()

        def _extract():
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                return ydl.extract_info(url, download=False)

        info = await loop.run_in_executor(None, _extract)

        if info.get("_type") == "playlist":
            entries = [e for e in (info.get("entries") or []) if e]
        else:
            entries = [info]
        if not entries:
            raise ValueError("No media entries found for this URL.")

        results: list = []
        self._active[user_id] = True
        try:
            async with httpx.AsyncClient(
                headers=_COMMON_HEADERS, follow_redirects=True, timeout=60.0
            ) as client:
                for i, entry in enumerate(entries, 1):
                    if user_id in self._cancelled:
                        raise yt_dlp.utils.DownloadCancelled("Download cancelled by user.")

                    kind, media_url, ext = _pick_media(entry)
                    if not media_url:
                        logger.warning("Entry %d/%d: no %s URL found, skipping",
                                       i, len(entries), kind)
                        continue

                    path = self.downloads_dir / f"{user_id}_{ts}_{i:02d}.{ext}"
                    ok = False
                    for attempt in (1, 2, 3):
                        try:
                            async with client.stream("GET", media_url) as resp:
                                resp.raise_for_status()
                                with open(path, "wb") as fh:
                                    async for chunk in resp.aiter_bytes():
                                        fh.write(chunk)
                            ok = True
                            break
                        except Exception as exc:
                            logger.warning("Entry %d (%s) attempt %d failed: %s",
                                           i, kind, attempt, exc)
                            await asyncio.sleep(1.5 * attempt)
                    if not ok:
                        self.cleanup(str(path))
                        continue

                    size_mb = path.stat().st_size / (1024 * 1024)
                    self._add_usage(user_id, size_mb)
                    results.append({"kind": kind, "filepath": str(path), "size_mb": size_mb})
                    logger.info("Entry %d/%d (%s) downloaded - %.2f MB",
                                i, len(entries), kind, size_mb)
        except BaseException:
            self.cleanup_list(results)
            raise
        finally:
            self._active.pop(user_id, None)
            self._cancelled.discard(user_id)

        if not results:
            raise FileNotFoundError(
                "No media could be downloaded from this post. "
                "If it needs login, the Instagram cookies may be missing or expired."
            )
        return results

    # Backwards-compatible alias (old name)
    async def download_image(self, url: str, user_id: int, cookies_file: str) -> list:
        return await self.download_carousel(url, user_id, cookies_file)

    # ── Cleanup ───────────────────────────────────────────────────────────────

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
                logger.info("Cleaned up %s", filepath)
            except Exception as exc:
                logger.warning("Cleanup failed for %s: %s", filepath, exc)

    def cleanup_list(self, results: list) -> None:
        for r in results:
            self.cleanup(r.get("filepath"))

    def _cleanup_prefix(self, uid: int, ts: int) -> None:
        prefix = f"{uid}_{ts}"
        for f in self.downloads_dir.iterdir():
            if f.is_file() and f.name.startswith(prefix):
                self.cleanup(str(f))

    def purge_stale(self, max_age_s: int = 3600) -> None:
        """Delete leftover temp downloads older than max_age_s (never touches cookies/usage)."""
        now = time.time()
        try:
            for f in self.downloads_dir.iterdir():
                if not f.is_file() or not _TEMP_NAME_RE.match(f.name):
                    continue
                if now - f.stat().st_mtime > max_age_s:
                    self.cleanup(str(f))
        except Exception as exc:
            logger.warning("purge_stale failed: %s", exc)

    # ── Internal ──────────────────────────────────────────────────────────────

    def _resolve_ffmpeg(self) -> Optional[str]:
        """
        Return a directory containing an 'ffmpeg' executable for yt-dlp,
        or None to use the system PATH. Falls back to the imageio-ffmpeg binary.
        """
        if shutil.which("ffmpeg"):
            return None
        try:
            import imageio_ffmpeg
            exe = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception as exc:
            logger.warning("No system ffmpeg and imageio-ffmpeg unavailable: %s", exc)
            return None
        try:
            bin_dir = self.downloads_dir / ".bin"
            bin_dir.mkdir(exist_ok=True)
            link = bin_dir / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
            if not link.exists():
                try:
                    link.symlink_to(exe)
                except OSError:
                    shutil.copyfile(exe, link)
                os.chmod(link, 0o755)
            logger.info("Using bundled ffmpeg from imageio-ffmpeg")
            return str(bin_dir)
        except Exception as exc:
            logger.warning("Could not set up bundled ffmpeg: %s", exc)
            return None

    def _find_file(self, directory: Path, uid: int, ts: int) -> Optional[str]:
        prefix = f"{uid}_{ts}"
        for f in directory.iterdir():
            if (f.is_file() and f.name.startswith(prefix)
                    and not f.name.endswith((".part", ".ytdl"))):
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
                with open(self._usage_file) as f:
                    raw = json.load(f)
                self._usage = {int(k): v for k, v in raw.items()}
                logger.info("Loaded usage data for %d users.", len(self._usage))
            except Exception as exc:
                logger.warning("Could not load usage file: %s", exc)

    def _save_usage(self) -> None:
        try:
            with open(self._usage_file, "w") as f:
                json.dump(self._usage, f, indent=2)
        except Exception as exc:
            logger.warning("Could not save usage file: %s", exc)
