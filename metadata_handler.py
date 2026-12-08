"""
metadata_handler.py — Fetch and format video/photo metadata (Instagram + Twitter/X)
"""

import os
import re
import html
import asyncio
import logging
from datetime import datetime
from typing import Optional

import yt_dlp

logger = logging.getLogger(__name__)

# Supported Instagram URL patterns
INSTAGRAM_PATTERNS = [
    r"https?://(www\.)?instagram\.com/(reel|reels|p|tv|share)/[\w\-]+/?",
    r"https?://(www\.)?instagram\.com/[\w\.]+/(reel|p|tv)/[\w\-]+/?",
    r"https?://instagr\.am/(reel|p|tv|share)/[\w\-]+/?",
]

# Supported Twitter / X URL patterns
TWITTER_PATTERNS = [
    r"https?://(www\.)?(twitter|x)\.com/\w+/status/\d+",
    r"https?://(www\.)?(twitter|x)\.com/i/status/\d+",
    r"https?://t\.co/[\w]+",
]

IMAGE_EXTS = {"jpg", "jpeg", "png", "webp", "gif"}
VIDEO_EXTS = {"mp4", "webm", "mov", "m4v", "mkv"}


def is_video_entry(entry: dict) -> bool:
    """
    Decide whether a yt-dlp info entry is a video (vs. a photo).

    Instagram formats don't always carry vcodec info, so several signals are
    checked: codec fields, video-like extensions, entry extension, duration.
    """
    for f in entry.get("formats") or []:
        if (f.get("vcodec") or "none") not in ("none", ""):
            return True
        if (f.get("ext") or "").lower() in VIDEO_EXTS:
            return True
    if (entry.get("ext") or "").lower() in VIDEO_EXTS:
        return True
    if entry.get("duration"):
        return True
    return False


class MetadataHandler:
    """Validates Instagram/Twitter URLs and fetches video/photo metadata via yt-dlp."""

    # ── URL helpers ───────────────────────────────────────────────────────────

    def extract_url(self, text: str) -> Optional[str]:
        """Return the first supported URL found in the text (or None)."""
        for pattern in INSTAGRAM_PATTERNS + TWITTER_PATTERNS:
            m = re.search(pattern, text)
            if m:
                return m.group(0)
        return None

    def is_instagram_url(self, text: str) -> bool:
        return any(re.search(p, text) for p in INSTAGRAM_PATTERNS)

    def is_twitter_url(self, text: str) -> bool:
        return any(re.search(p, text) for p in TWITTER_PATTERNS)

    def is_supported_url(self, text: str) -> bool:
        return self.is_instagram_url(text) or self.is_twitter_url(text)

    def detect_platform(self, text: str) -> str:
        if self.is_instagram_url(text):
            return "instagram"
        if self.is_twitter_url(text):
            return "twitter"
        return "unknown"

    # ── Metadata ──────────────────────────────────────────────────────────────

    async def fetch_metadata(self, url: str, cookies_file: Optional[str] = None) -> dict:
        """
        Fetch metadata for an Instagram or Twitter/X URL.
        Works for videos, single photos, and carousels.
        Returns a normalised dict — check meta['is_photo'] / meta['is_carousel'].
        """
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "socket_timeout": 20,
            "http_headers": {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                )
            },
        }
        if cookies_file and os.path.isfile(cookies_file):
            ydl_opts["cookiefile"] = cookies_file

        loop = asyncio.get_running_loop()

        def _extract():
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                return ydl.extract_info(url, download=False)

        info = await loop.run_in_executor(None, _extract)
        return self._normalise(info)

    # ── Private ───────────────────────────────────────────────────────────────

    def _normalise(self, info: dict) -> dict:
        """Convert raw yt-dlp info dict into a clean summary."""
        duration = info.get("duration", 0) or 0
        is_photo, photo_count = self._detect_photo(info)

        if info.get("_type") == "playlist":
            item_count = len([e for e in (info.get("entries") or []) if e])
        else:
            item_count = 1

        return {
            "title": self._clean_title(info.get("title") or info.get("description") or "Media"),
            "uploader": info.get("uploader") or info.get("channel") or "unknown",
            "uploader_id": info.get("uploader_id") or "",
            "duration": duration,
            "duration_str": self._fmt_duration(duration),
            "thumbnail": info.get("thumbnail") or "",
            "like_count": info.get("like_count"),
            "view_count": info.get("view_count"),
            "comment_count": info.get("comment_count"),
            "upload_date": self._fmt_date(info.get("upload_date") or ""),
            "webpage_url": info.get("webpage_url") or "",
            "formats": self._summarise_formats(info.get("formats") or []),
            # Photo / carousel fields
            "is_photo": is_photo,
            "photo_count": photo_count,
            "item_count": item_count,
            "is_carousel": info.get("_type") == "playlist" and item_count > 1,
        }

    @staticmethod
    def _detect_photo(info: dict) -> tuple:
        """
        Detect whether this post contains photos.
        Returns (is_photo: bool, photo_count: int).

        Handles single photos, carousels (photos or mixed), Twitter multi-image tweets.
        """
        if info.get("_type") == "playlist":
            entries = [e for e in (info.get("entries") or []) if e]
            image_entries = [e for e in entries if not is_video_entry(e)]
            if image_entries:
                return True, len(image_entries)
            return False, 0

        if not is_video_entry(info):
            ext = (info.get("ext") or "").lower()
            formats = info.get("formats") or []
            if ext in IMAGE_EXTS or any(
                (f.get("ext") or "").lower() in IMAGE_EXTS for f in formats
            ):
                return True, 1
        return False, 0

    @staticmethod
    def _clean_title(title: str, max_len: int = 80) -> str:
        title = title.replace("\n", " ").strip()
        return title[:max_len] + "…" if len(title) > max_len else title

    @staticmethod
    def _fmt_duration(seconds: int) -> str:
        m, s = divmod(int(seconds), 60)
        h, m = divmod(m, 60)
        if h:
            return f"{h}:{m:02d}:{s:02d}"
        return f"{m}:{s:02d}"

    @staticmethod
    def _fmt_date(raw: str) -> str:
        if len(raw) == 8:
            try:
                return datetime.strptime(raw, "%Y%m%d").strftime("%d %b %Y")
            except ValueError:
                pass
        return raw

    @staticmethod
    def _summarise_formats(formats: list) -> list:
        seen, out = set(), []
        for f in formats:
            w = f.get("width")
            h = f.get("height")
            ext = f.get("ext", "?")
            key = f"{w}x{h}"
            if key not in seen and w and h:
                seen.add(key)
                out.append({
                    "resolution": key,
                    "ext": ext,
                    "filesize": f.get("filesize") or f.get("filesize_approx"),
                })
        return out

    # ── Message formatters (all user-controlled text is HTML-escaped) ─────────

    @staticmethod
    def format_meta_message(meta: dict, used_mb: float, max_mb: float) -> str:
        """Build the HTML caption shown above the quality keyboard (video flow)."""
        lines = [
            f"🎬 <b>{html.escape(meta['title'])}</b>",
            f"👤  @{html.escape(str(meta['uploader']))}",
        ]
        if meta["duration"]:
            lines.append(f"⏱  Duration: <code>{meta['duration_str']}</code>")
        if meta["upload_date"]:
            lines.append(f"📅  Uploaded: {meta['upload_date']}")
        if meta["view_count"] is not None:
            lines.append(f"👁  Views: {meta['view_count']:,}")
        if meta["like_count"] is not None:
            lines.append(f"❤️  Likes: {meta['like_count']:,}")
        remaining = max(0, max_mb - used_mb)
        lines += [
            "",
            f"📊  Daily quota: <b>{used_mb:.1f} / {max_mb} MB</b>  (left: {remaining:.1f} MB)",
            "",
            "🎚  <b>Choose quality:</b>",
        ]
        return "\n".join(lines)

    @staticmethod
    def format_photo_message(meta: dict, used_mb: float, max_mb: float) -> str:
        """Build the HTML status text shown while downloading photos / carousels."""
        if meta.get("is_carousel"):
            n = meta.get("item_count", 1)
            label = f"Carousel with {n} items"
        else:
            label = "1 photo"
        lines = [
            f"🖼  <b>{html.escape(meta['title'])}</b>",
            f"👤  @{html.escape(str(meta['uploader']))}",
            f"📸  {label} detected",
        ]
        if meta["upload_date"]:
            lines.append(f"📅  Uploaded: {meta['upload_date']}")
        if meta["like_count"] is not None:
            lines.append(f"❤️  Likes: {meta['like_count']:,}")
        remaining = max(0, max_mb - used_mb)
        lines += [
            "",
            f"📊  Daily quota: <b>{used_mb:.1f} / {max_mb} MB</b>  (left: {remaining:.1f} MB)",
            "",
            "⏳  Downloading…",
        ]
        return "\n".join(lines)
