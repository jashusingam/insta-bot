"""
metadata_handler.py — Fetch and format video/photo/carousel metadata (Instagram + Twitter/X)
Includes Instagram v1 API / embed / HTML photo+carousel fallback, photo-post music extraction,
and Twitter/X photo/carousel fallback.
"""

import asyncio
import html
import json
import logging
import os
import re
from datetime import datetime
from http.cookiejar import MozillaCookieJar
from typing import Optional

import httpx
import yt_dlp

logger = logging.getLogger(__name__)

# Supported Instagram URL patterns (Reels, Posts, IGTV, Share links, Profile-prefixed, Mobile)
INSTAGRAM_PATTERNS = [
    r"https?://(?:www\.|m\.)?instagram\.com/(?:[\w.]+/)?(?:reel|reels|p|tv)/[\w\-]+/?(?:\?[^\s]*)?",
    r"https?://(?:www\.|m\.)?instagram\.com/share/(?:(?:reel|p|tv)/)?[\w\-]+/?(?:\?[^\s]*)?",
    r"https?://instagr\.am/(?:reel|reels|p|tv|share)/[\w\-]+/?(?:\?[^\s]*)?",
]

# Supported Twitter / X URL patterns
TWITTER_PATTERNS = [
    r"https?://(?:www\.|mobile\.)?(?:twitter|x)\.com/\w+/status/\d+(?:\?[^\s]*)?",
    r"https?://(?:www\.|mobile\.)?(?:twitter|x)\.com/i/status/\d+(?:\?[^\s]*)?",
    r"https?://t\.co/[\w]+",
]

IMAGE_EXTS = {"jpg", "jpeg", "png", "webp", "gif"}

COMMON_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

IG_WEB_APP_ID = "936619743392459"
IG_SHORTCODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def load_netscape_cookies(cookies_file: Optional[str]) -> httpx.Cookies:
    """
    Parse a Netscape-format cookies.txt file into an httpx.Cookies jar.
    Never logs cookie values.
    """
    jar = httpx.Cookies()
    if not cookies_file or not os.path.isfile(cookies_file):
        return jar

    try:
        mozilla_jar = MozillaCookieJar(cookies_file)
        mozilla_jar.load(ignore_discard=True, ignore_expires=True)
        for cookie in mozilla_jar:
            jar.set(cookie.name, cookie.value, domain=cookie.domain, path=cookie.path)
        return jar
    except Exception:
        try:
            with open(cookies_file, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    parts = line.split("\t")
                    if len(parts) >= 7:
                        domain, _, path, _, _, name, value = parts[:7]
                        jar.set(name, value, domain=domain, path=path)
        except Exception as exc:
            logger.warning("Could not parse cookie file for HTTP client: %s", type(exc).__name__)
    return jar


def classify_error(exc: Exception) -> str:
    """
    Convert raw yt-dlp / HTTP / Telegram exceptions into clear, user-friendly messages.
    """
    msg = str(exc).lower()

    if any(k in msg for k in (
        "empty media response",
        "login required",
        "use --cookies",
        "cookies-from-browser",
        "not logged in",
        "challenge_required",
        "checkpoint_required",
        "authentication",
    )):
        return (
            "🔐 Instagram requires login to access this post, or the bot's Instagram cookies have expired.\n"
            "Please refresh the Instagram cookies on the server and try again."
        )

    if any(k in msg for k in (
        "private",
        "restricted",
        "only available to followers",
        "not available",
        "does not exist",
        "page isn't available",
        "404",
    )):
        return (
            "🔒 This post is unavailable. It may belong to a private account, "
            "be age-restricted, or have been deleted."
        )

    if any(k in msg for k in ("429", "rate limit", "too many requests", "please wait a few minutes")):
        return (
            "⏳ Instagram temporarily rate-limited requests. "
            "Please wait a few minutes and try again."
        )

    if any(k in msg for k in ("timed out", "timeout", "connection reset", "temporary failure in name resolution")):
        return "🌐 Network timeout while contacting the platform. Please try again in a moment."

    if "unsupported url" in msg or "invalid url" in msg:
        return "⚠️ That link doesn't look like a supported Instagram or Twitter/X post."

    if "no video" in msg or "no media" in msg:
        return "⚠️ No downloadable photo or video could be found in this post."

    return "❌ Could not process this post right now. Please check the link or try again later."


class MetadataHandler:
    """Validates Instagram/Twitter URLs and fetches video/photo/carousel/music metadata."""

    def extract_url(self, text: str) -> Optional[str]:
        """Extract the first supported Instagram or Twitter/X URL from message text."""
        for pattern in INSTAGRAM_PATTERNS + TWITTER_PATTERNS:
            match = re.search(pattern, text)
            if match:
                return match.group(0)
        return None

    def is_instagram_url(self, text: str) -> bool:
        return any(re.search(pattern, text) for pattern in INSTAGRAM_PATTERNS)

    def is_twitter_url(self, text: str) -> bool:
        return any(re.search(pattern, text) for pattern in TWITTER_PATTERNS)

    def is_supported_url(self, text: str) -> bool:
        return self.is_instagram_url(text) or self.is_twitter_url(text)

    def detect_platform(self, text: str) -> str:
        if self.is_instagram_url(text):
            return "instagram"
        if self.is_twitter_url(text):
            return "twitter"
        return "unknown"

    async def fetch_metadata(self, url: str, cookies_file: Optional[str] = None) -> dict:
        """
        Fetch metadata for an Instagram or Twitter/X URL.
        Works for Reels/videos, single photos, photo carousels, mixed carousels,
        and background music attached to Instagram photo posts.
        """
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "socket_timeout": 20,
            "http_headers": COMMON_HEADERS,
        }

        if cookies_file and os.path.isfile(cookies_file) and os.path.getsize(cookies_file) > 0:
            ydl_opts["cookiefile"] = cookies_file
            logger.debug("Using cookie file for metadata extraction: %s", os.path.basename(cookies_file))
        elif self.is_instagram_url(url):
            logger.warning("Extracting Instagram metadata without cookies; login-gated posts may fail.")

        loop = asyncio.get_running_loop()

        def _extract():
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                return ydl.extract_info(url, download=False)

        try:
            info = await loop.run_in_executor(None, _extract)
            meta = self._normalise(info)
            if (
                self.is_instagram_url(url)
                and meta.get("media_type") in ("photo", "carousel")
                and not meta.get("music")
            ):
                meta["music"] = await self.fetch_instagram_music(url, cookies_file)
            return meta
        except Exception as exc:
            err_lower = str(exc).lower()
            photo_fallback_triggers = (
                "no video",
                "no formats",
                "requested format is not available",
                "no media",
            )
            if self.is_instagram_url(url) and any(p in err_lower for p in photo_fallback_triggers):
                logger.info(
                    "yt-dlp could not extract video (%s); switching to Instagram photo/carousel fallback.",
                    type(exc).__name__,
                )
                return await self._fetch_instagram_photo_fallback(url, cookies_file)

            if self.is_twitter_url(url) and any(p in err_lower for p in photo_fallback_triggers):
                logger.info(
                    "yt-dlp could not extract video (%s); switching to Twitter/X photo fallback.",
                    type(exc).__name__,
                )
                return await self._fetch_twitter_photo_fallback(url)

            raise

    # ── Twitter/X photo & carousel fallback ───────────────────────────────────

    async def _fetch_twitter_photo_fallback(self, url: str) -> dict:
        """
        Extract photos/videos from a Twitter/X post using FxTwitter API
        with fallback to Twitter's official syndication API.
        """
        async with httpx.AsyncClient(
            headers=COMMON_HEADERS,
            follow_redirects=True,
            timeout=20.0,
        ) as client:
            resolved_url = url
            if "t.co/" in url:
                try:
                    r = await client.get(url)
                    resolved_url = str(r.url)
                except Exception:
                    pass

            m = re.search(r"/status/(\d+)", resolved_url)
            if not m:
                raise ValueError("No media items could be extracted from this Twitter/X post.")
            tweet_id = m.group(1)

            # 1. FxTwitter public JSON API
            try:
                resp = await client.get(f"https://api.fxtwitter.com/status/{tweet_id}")
                if resp.status_code == 200:
                    tweet = (resp.json() or {}).get("tweet") or {}
                    media_obj = tweet.get("media") or {}
                    media_items = []
                    for item in media_obj.get("all") or []:
                        if item.get("type") == "photo" and item.get("url"):
                            media_items.append({"type": "photo", "url": item["url"], "ext": "jpg"})
                        elif item.get("type") in ("video", "gif") and item.get("url"):
                            media_items.append({"type": "video", "url": item["url"], "ext": "mp4"})
                    if media_items:
                        author = (tweet.get("author") or {}).get("screen_name") or "unknown"
                        title = tweet.get("text") or "Twitter/X Post"
                        likes = tweet.get("likes")
                        logger.info("Extracted %d item(s) via FxTwitter API.", len(media_items))
                        return self._build_fallback_meta(media_items, title, author, likes, resolved_url)
            except Exception as exc:
                logger.info("FxTwitter API failed: %s", type(exc).__name__)

            # 2. Twitter official syndication API
            try:
                resp = await client.get(
                    f"https://cdn.syndication.twimg.com/tweet-result?id={tweet_id}&token=a"
                )
                if resp.status_code == 200:
                    data = resp.json() or {}
                    media_items = []
                    for detail in data.get("mediaDetails") or []:
                        mtype = detail.get("type")
                        if mtype == "photo" and detail.get("media_url_https"):
                            media_items.append({
                                "type": "photo",
                                "url": f"{detail['media_url_https']}?format=jpg&name=large",
                                "ext": "jpg",
                            })
                        elif mtype in ("video", "animated_gif"):
                            variants = (detail.get("video_info") or {}).get("variants") or []
                            mp4s = [v for v in variants if v.get("content_type") == "video/mp4" and v.get("url")]
                            if mp4s:
                                best = max(mp4s, key=lambda v: v.get("bitrate") or 0)
                                media_items.append({"type": "video", "url": best["url"], "ext": "mp4"})
                    if media_items:
                        author = (data.get("user") or {}).get("screen_name") or "unknown"
                        title = data.get("text") or "Twitter/X Post"
                        likes = data.get("favorite_count")
                        logger.info("Extracted %d item(s) via Twitter syndication API.", len(media_items))
                        return self._build_fallback_meta(media_items, title, author, likes, resolved_url)
            except Exception as exc:
                logger.info("Twitter syndication API failed: %s", type(exc).__name__)

        raise ValueError("No media items could be extracted from this Twitter/X post.")

    # ── Instagram photo / carousel / music extraction ─────────────────────────

    @staticmethod
    def _shortcode_to_media_id(shortcode: str) -> Optional[int]:
        """Convert an Instagram post shortcode (e.g. 'Cx123Ab') to its numeric media_id."""
        # Strip any private-post suffix if present (first 11 chars for standard shortcodes)
        clean = shortcode.split("?")[0].strip("/")
        media_id = 0
        for ch in clean:
            idx = IG_SHORTCODE_ALPHABET.find(ch)
            if idx == -1:
                return None
            media_id = media_id * 64 + idx
        return media_id if media_id > 0 else None

    @staticmethod
    def _extract_balanced_json(text: str, start_pos: int) -> Optional[dict]:
        """Decode a complete JSON object starting at `start_pos` using raw_decode."""
        try:
            decoder = json.JSONDecoder()
            obj, _ = decoder.raw_decode(text, start_pos)
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None

    async def fetch_instagram_music(
        self, url: str, cookies_file: Optional[str] = None
    ) -> Optional[dict]:
        """
        Best-effort lookup for background music attached to an Instagram photo/carousel post.
        Never raises — returns None if no music is attached or Instagram doesn't expose it.
        """
        shortcode = self._extract_instagram_shortcode(url)
        if not shortcode:
            return None

        cookies = load_netscape_cookies(cookies_file)
        csrf_token = cookies.get("csrftoken") or ""
        headers = {
            **COMMON_HEADERS,
            "X-IG-App-ID": IG_WEB_APP_ID,
            "X-Requested-With": "XMLHttpRequest",
            "Referer": "https://www.instagram.com/",
        }
        if csrf_token:
            headers["X-CSRFToken"] = csrf_token

        media_id = self._shortcode_to_media_id(shortcode)
        endpoints = []
        if media_id:
            endpoints.append(f"https://www.instagram.com/api/v1/media/{media_id}/info/")
        endpoints.append(f"https://www.instagram.com/p/{shortcode}/?__a=1&__d=dis")

        try:
            async with httpx.AsyncClient(
                headers=headers,
                cookies=cookies,
                follow_redirects=True,
                timeout=10.0,
            ) as client:
                for ep in endpoints:
                    resp = await client.get(ep)
                    if resp.status_code == 200 and "application/json" in resp.headers.get("content-type", ""):
                        payload = resp.json()
                        items = payload.get("items")
                        if isinstance(items, list) and items:
                            return self._extract_instagram_music(items[0])
        except Exception as exc:
            logger.debug("Optional Instagram music lookup skipped: %s", type(exc).__name__)
        return None

    async def _fetch_instagram_photo_fallback(
        self, url: str, cookies_file: Optional[str] = None
    ) -> dict:
        """
        Multi-stage fallback for Instagram photo posts, carousels, and attached songs.
        Tries in order:
          1. Instagram v1 Media Info API (/api/v1/media/<media_id>/info/) [authenticated]
          2. Instagram JSON endpoint (?__a=1&__d=dis) [authenticated]
          3. Instagram public embed endpoint (/p/<shortcode>/embed/captioned/) [cookie-free]
          4. Instagram post HTML page (clean unauthenticated for og:image + embedded JSON)
        """
        cookies = load_netscape_cookies(cookies_file)
        csrf_token = cookies.get("csrftoken") or ""

        api_headers = {
            **COMMON_HEADERS,
            "Accept": "*/*",
            "X-IG-App-ID": IG_WEB_APP_ID,
            "X-Requested-With": "XMLHttpRequest",
            "Referer": "https://www.instagram.com/",
        }
        if csrf_token:
            api_headers["X-CSRFToken"] = csrf_token

        async with httpx.AsyncClient(
            headers=api_headers,
            cookies=cookies,
            follow_redirects=True,
            timeout=20.0,
        ) as auth_client:
            shortcode = self._extract_instagram_shortcode(url)

            # Resolve /share/ links to get the real shortcode
            if not shortcode and "/share/" in url:
                try:
                    head_resp = await auth_client.get(url, headers=COMMON_HEADERS)
                    shortcode = self._extract_instagram_shortcode(str(head_resp.url))
                    if shortcode:
                        url = str(head_resp.url)
                except Exception as exc:
                    logger.info("Could not resolve Instagram share URL: %s", type(exc).__name__)

            # 1. Try Instagram v1 Media Info API (/api/v1/media/<media_id>/info/)
            if shortcode:
                media_id = self._shortcode_to_media_id(shortcode)
                if media_id:
                    v1_url = f"https://www.instagram.com/api/v1/media/{media_id}/info/"
                    try:
                        resp = await auth_client.get(v1_url)
                        ctype = resp.headers.get("content-type", "")
                        if resp.status_code == 200 and "application/json" in ctype:
                            parsed = self._parse_instagram_json_payload(resp.json(), url)
                            if parsed and parsed.get("media_items"):
                                logger.info(
                                    "Extracted %d item(s) via Instagram v1 media info API.",
                                    parsed["total_items"],
                                )
                                return parsed
                        else:
                            logger.info(
                                "Instagram v1 API returned status=%d content-type=%s",
                                resp.status_code,
                                ctype.split(";")[0],
                            )
                    except Exception as exc:
                        logger.info("Instagram v1 API failed: %s", type(exc).__name__)

            # 2. Try Instagram JSON endpoint (?__a=1&__d=dis)
            if shortcode:
                api_url = f"https://www.instagram.com/p/{shortcode}/?__a=1&__d=dis"
                try:
                    resp = await auth_client.get(api_url)
                    ctype = resp.headers.get("content-type", "")
                    if resp.status_code == 200 and "application/json" in ctype:
                        parsed = self._parse_instagram_json_payload(resp.json(), url)
                        if parsed and parsed.get("media_items"):
                            logger.info("Extracted %d item(s) via Instagram JSON endpoint.", parsed["total_items"])
                            return parsed
                    else:
                        logger.info(
                            "Instagram JSON endpoint returned status=%d content-type=%s",
                            resp.status_code,
                            ctype.split(";")[0],
                        )
                except Exception as exc:
                    logger.info("Instagram JSON endpoint failed: %s", type(exc).__name__)

        # Use a COOKIE-FREE client for public embed & HTML SSR meta tags
        # (sending sessionid makes Instagram serve a client-side React SPA without og:image)
        async with httpx.AsyncClient(
            headers=COMMON_HEADERS,
            follow_redirects=True,
            timeout=20.0,
        ) as pub_client:
            # 3. Try Instagram embed endpoint (/p/<shortcode>/embed/captioned/)
            if shortcode:
                embed_url = f"https://www.instagram.com/p/{shortcode}/embed/captioned/"
                try:
                    embed_resp = await pub_client.get(embed_url)
                    if embed_resp.status_code == 200:
                        parsed_embed = self._parse_instagram_embed_html(embed_resp.text, url)
                        if parsed_embed and parsed_embed.get("media_items"):
                            logger.info(
                                "Extracted %d item(s) via Instagram embed endpoint.",
                                parsed_embed["total_items"],
                            )
                            return parsed_embed
                    else:
                        logger.info("Instagram embed endpoint returned status=%d", embed_resp.status_code)
                except Exception as exc:
                    logger.info("Instagram embed endpoint failed: %s", type(exc).__name__)

            # 4. Try clean unauthenticated HTML page (for og:image / SSR meta tags)
            canonical_url = f"https://www.instagram.com/p/{shortcode}/" if shortcode else url
            try:
                resp = await pub_client.get(
                    canonical_url,
                    headers={
                        "User-Agent": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
                        "Accept": "text/html,application/xhtml+xml",
                        "Accept-Language": "en-US,en;q=0.9",
                    },
                )
                if resp.status_code == 429:
                    raise RuntimeError("Instagram rate limit (429)")
                if resp.status_code == 200 and "accounts/login" not in str(resp.url).lower():
                    parsed_html = self._parse_instagram_html(resp.text, url)
                    if parsed_html and parsed_html.get("media_items"):
                        logger.info(
                            "Extracted %d item(s) via Instagram post HTML.",
                            parsed_html["total_items"],
                        )
                        return parsed_html
                logger.warning(
                    "Instagram fallback exhausted for shortcode=%s (status=%d, final_url=%s, html_len=%d).",
                    shortcode,
                    resp.status_code,
                    str(resp.url).split("?")[0],
                    len(resp.text),
                )
            except RuntimeError:
                raise
            except Exception as exc:
                logger.warning("Instagram HTML fallback failed: %s", type(exc).__name__)

        raise ValueError("No media items could be extracted from this Instagram post.")

    @staticmethod
    def _extract_instagram_shortcode(url: str) -> Optional[str]:
        match = re.search(r"instagram\.com/(?:[\w.]+/)?(?:p|reel|reels|tv)/([\w\-]+)", url)
        return match.group(1) if match else None

    @staticmethod
    def _extract_instagram_music(item: dict) -> Optional[dict]:
        """
        Extract attached background music / song metadata and direct audio URL from an
        Instagram v1 media item (supports both licensed music_info and original_sound_info).
        """
        if not isinstance(item, dict):
            return None

        for container_key in ("music_metadata", "clips_metadata"):
            container = item.get(container_key)
            if not isinstance(container, dict):
                continue

            music_info = container.get("music_info") or {}
            asset = music_info.get("music_asset_info") or {}
            audio_url = asset.get("progressive_download_url") or asset.get("fast_start_progressive_download_url")
            if audio_url:
                duration_ms = asset.get("duration_in_ms") or 0
                artist = (
                    asset.get("display_artist")
                    or (asset.get("ig_artist") or {}).get("username")
                    or "Unknown Artist"
                )
                return {
                    "url": audio_url,
                    "title": asset.get("title") or "Instagram Audio",
                    "artist": artist,
                    "duration": int(duration_ms // 1000) if duration_ms else None,
                    "ext": "m4a",
                }

            orig = container.get("original_sound_info") or {}
            orig_url = orig.get("progressive_download_url")
            if orig_url:
                duration_ms = orig.get("duration_in_ms") or 0
                artist = (orig.get("ig_artist") or {}).get("username") or "Original Audio"
                return {
                    "url": orig_url,
                    "title": orig.get("original_audio_title") or "Original Audio",
                    "artist": artist,
                    "duration": int(duration_ms // 1000) if duration_ms else None,
                    "ext": "m4a",
                }

        return None

    def _parse_instagram_json_payload(self, payload: dict, url: str) -> Optional[dict]:
        """Parse Instagram's v1 items[] or GraphQL shortcode_media JSON structure."""
        media_items = []
        title = "Instagram Post"
        uploader = "unknown"
        like_count = None
        music = None

        items = payload.get("items")
        if isinstance(items, list) and items:
            item = items[0]
            user = item.get("user") or {}
            uploader = user.get("username") or uploader
            caption_obj = item.get("caption") or {}
            if isinstance(caption_obj, dict) and caption_obj.get("text"):
                title = caption_obj["text"]
            like_count = item.get("like_count")
            music = self._extract_instagram_music(item)

            carousel = item.get("carousel_media")
            if isinstance(carousel, list) and carousel:
                for child in carousel:
                    extracted = self._extract_v1_media_item(child)
                    if extracted:
                        media_items.append(extracted)
            else:
                extracted = self._extract_v1_media_item(item)
                if extracted:
                    media_items.append(extracted)

        if not media_items:
            sm = (payload.get("graphql") or {}).get("shortcode_media") or payload.get("shortcode_media")
            if isinstance(sm, dict):
                uploader = (sm.get("owner") or {}).get("username") or uploader
                edges = ((sm.get("edge_media_to_caption") or {}).get("edges")) or []
                if edges:
                    title = (edges[0].get("node") or {}).get("text") or title
                like_count = (sm.get("edge_media_preview_like") or {}).get("count")

                sidecar = ((sm.get("edge_sidecar_to_children") or {}).get("edges")) or []
                if sidecar:
                    for edge in sidecar:
                        node = edge.get("node") or {}
                        if node.get("is_video") and node.get("video_url"):
                            media_items.append({"type": "video", "url": node["video_url"], "ext": "mp4"})
                        elif node.get("display_url"):
                            media_items.append({"type": "photo", "url": node["display_url"], "ext": "jpg"})
                else:
                    if sm.get("is_video") and sm.get("video_url"):
                        media_items.append({"type": "video", "url": sm["video_url"], "ext": "mp4"})
                    elif sm.get("display_url"):
                        media_items.append({"type": "photo", "url": sm["display_url"], "ext": "jpg"})

        if not media_items:
            return None

        return self._build_fallback_meta(media_items, title, uploader, like_count, url, music=music)

    def _parse_instagram_embed_html(self, embed_text: str, url: str) -> Optional[dict]:
        """
        Parse Instagram's /embed/captioned/ HTML page using balanced JSON decoding
        (fixing nested-brace truncation) and EmbeddedMediaImage fallback.
        """
        # 1. Balanced JSON decode for window.__additionalDataLoaded or "gql_data": {
        for marker_pattern in (
            r'window\.__additionalDataLoaded\([^,]+,\s*(?=\{)',
            r'"gql_data"\s*:\s*(?=\{)',
        ):
            m = re.search(marker_pattern, embed_text)
            if m:
                data = self._extract_balanced_json(embed_text, m.end())
                if data:
                    parsed = self._parse_instagram_json_payload(data, url)
                    if parsed and parsed.get("media_items"):
                        return parsed

        # 2. Unescape JS-escaped JSON string (`\"shortcode_media\"`) used in newer embeds
        if r'\"shortcode_media\"' in embed_text:
            for ctx_match in re.finditer(r'"((?:\\.|[^"\\])*\\?"shortcode_media\\?"(?:\\.|[^"\\])*)"', embed_text):
                try:
                    decoded_str = json.loads(f'"{ctx_match.group(1)}"')
                    ctx_obj = json.loads(decoded_str)
                    gql = (
                        (ctx_obj.get("context") or {}).get("gql_data")
                        or ctx_obj.get("gql_data")
                        or ctx_obj
                    )
                    if isinstance(gql, dict):
                        parsed = self._parse_instagram_json_payload(gql, url)
                        if parsed and parsed.get("media_items"):
                            return parsed
                except Exception:
                    pass

        # 3. Direct EmbeddedMediaImage <img> fallback (single photo)
        img_match = re.search(
            r'<img[^>]+class="[^"]*EmbeddedMediaImage[^"]*"[^>]+src="([^"]+)"',
            embed_text,
        ) or re.search(
            r'<img[^>]+src="([^"]+)"[^>]+class="[^"]*EmbeddedMediaImage[^"]*"',
            embed_text,
        )
        if img_match:
            img_url = html.unescape(img_match.group(1))
            user_match = re.search(r'class="UsernameText"[^>]*>([^<]+)<', embed_text)
            uploader = html.unescape(user_match.group(1)).strip() if user_match else "unknown"
            return self._build_fallback_meta(
                [{"type": "photo", "url": img_url, "ext": "jpg"}],
                "Instagram Photo",
                uploader,
                None,
                url,
                music=None,
            )

        return None

    @staticmethod
    def _extract_v1_media_item(node: dict) -> Optional[dict]:
        """Extract best photo or video URL from an Instagram v1 media node."""
        video_versions = node.get("video_versions") or []
        if video_versions:
            best_vid = max(video_versions, key=lambda v: (v.get("width") or 0) * (v.get("height") or 0))
            if best_vid.get("url"):
                return {"type": "video", "url": best_vid["url"], "ext": "mp4"}

        candidates = (node.get("image_versions2") or {}).get("candidates") or []
        if candidates:
            best_img = max(candidates, key=lambda c: (c.get("width") or 0) * (c.get("height") or 0))
            if best_img.get("url"):
                return {"type": "photo", "url": best_img["url"], "ext": "jpg"}
        return None

    @staticmethod
    def _extract_meta_content(page_text: str, prop_name: str) -> Optional[str]:
        """Extract content from a <meta> tag regardless of attribute order."""
        for tag in re.findall(r"<meta\b[^>]+>", page_text, flags=re.IGNORECASE):
            if re.search(rf'(?:property|name)=["\']{re.escape(prop_name)}["\']', tag, flags=re.IGNORECASE):
                cm = re.search(r'content=["\']([^"\']+)["\']', tag, flags=re.IGNORECASE)
                if cm:
                    return html.unescape(cm.group(1))
        return None

    def _parse_instagram_html(self, page_text: str, url: str) -> Optional[dict]:
        """Parse embedded JSON or og:image/twitter:image meta tags from Instagram post HTML."""
        # 1. Check for embedded v1 web_info JSON inside <script type="application/json">
        for script_body in re.findall(
            r'<script[^>]+type="application/json"[^>]*>(.*?)</script>',
            page_text,
            flags=re.DOTALL,
        ):
            if "xdt_api__v1__media__shortcode__web_info" not in script_body and "shortcode_media" not in script_body:
                continue
            try:
                blob = json.loads(script_body)
                found = self._find_media_dict_in_blob(blob)
                if found:
                    parsed = self._parse_instagram_json_payload(found, url)
                    if parsed and parsed.get("media_items"):
                        return parsed
            except Exception:
                pass

        media_items = []
        title = "Instagram Photo"
        uploader = "unknown"

        og_title = self._extract_meta_content(page_text, "og:title")
        if og_title:
            title = og_title
            user_match = re.search(r"(@?[\w.]+)\s+on Instagram", og_title)
            if user_match:
                uploader = user_match.group(1).lstrip("@")

        # 2. Balanced JSON decode for edge_sidecar_to_children
        sidecar_marker = re.search(r'"edge_sidecar_to_children"\s*:\s*(?=\{)', page_text)
        if sidecar_marker:
            sidecar_data = self._extract_balanced_json(page_text, sidecar_marker.end())
            if sidecar_data:
                for edge in sidecar_data.get("edges") or []:
                    node = edge.get("node") or {}
                    if node.get("is_video") and node.get("video_url"):
                        media_items.append({"type": "video", "url": node["video_url"], "ext": "mp4"})
                    elif node.get("display_url"):
                        media_items.append({"type": "photo", "url": node["display_url"], "ext": "jpg"})

        # 3. Single photo og:image / twitter:image fallback
        if not media_items:
            img_url = (
                self._extract_meta_content(page_text, "og:image")
                or self._extract_meta_content(page_text, "twitter:image")
            )
            if img_url:
                media_items.append({"type": "photo", "url": img_url, "ext": "jpg"})

        if not media_items:
            return None

        return self._build_fallback_meta(media_items, title, uploader, None, url, music=None)

    @classmethod
    def _find_media_dict_in_blob(cls, obj) -> Optional[dict]:
        """Recursively locate an Instagram items[] or shortcode_media dict inside a JSON blob."""
        if isinstance(obj, dict):
            if "xdt_api__v1__media__shortcode__web_info" in obj:
                sub = obj["xdt_api__v1__media__shortcode__web_info"]
                if isinstance(sub, dict) and sub.get("items"):
                    return sub
            if "shortcode_media" in obj and isinstance(obj["shortcode_media"], dict):
                return obj
            for val in obj.values():
                res = cls._find_media_dict_in_blob(val)
                if res:
                    return res
        elif isinstance(obj, list):
            for el in obj:
                res = cls._find_media_dict_in_blob(el)
                if res:
                    return res
        return None

    def _build_fallback_meta(
        self,
        media_items: list,
        title: str,
        uploader: str,
        like_count: Optional[int],
        url: str,
        music: Optional[dict] = None,
    ) -> dict:
        photo_count = sum(1 for m in media_items if m["type"] == "photo")
        video_count = sum(1 for m in media_items if m["type"] == "video")
        total = len(media_items)
        is_carousel = total > 1
        is_mixed = photo_count > 0 and video_count > 0
        is_photo = photo_count > 0 and video_count == 0

        if is_carousel:
            media_type = "carousel"
        elif is_photo:
            media_type = "photo"
        else:
            media_type = "video"

        return {
            "title": self._clean_title(title),
            "uploader": uploader,
            "uploader_id": uploader,
            "duration": 0,
            "duration_str": "0:00",
            "thumbnail": media_items[0]["url"] if media_items else "",
            "like_count": like_count,
            "view_count": None,
            "comment_count": None,
            "upload_date": "",
            "webpage_url": url,
            "formats": [],
            "media_type": media_type,
            "is_photo": is_photo,
            "is_carousel": is_carousel,
            "is_mixed": is_mixed,
            "photo_count": photo_count,
            "video_count": video_count,
            "total_items": total,
            "media_items": media_items,
            "music": music,
        }

    # ── Normalisation ─────────────────────────────────────────────────────────

    def _normalise(self, info: dict) -> dict:
        """Convert raw yt-dlp info dict into a clean, unified summary."""
        duration = info.get("duration", 0) or 0
        media_info = self._classify_media(info)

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
            "media_type": media_info["media_type"],
            "is_photo": media_info["is_photo"],
            "is_carousel": media_info["is_carousel"],
            "is_mixed": media_info["is_mixed"],
            "photo_count": media_info["photo_count"],
            "video_count": media_info["video_count"],
            "total_items": media_info["total_items"],
            "media_items": [],
            "music": None,
        }

    @classmethod
    def _is_entry_video(cls, entry: dict) -> bool:
        """Determine whether a single yt-dlp info entry contains a real video stream."""
        formats = entry.get("formats") or []
        if formats:
            has_video = any(
                f.get("vcodec", "none") not in ("none", None, "")
                and (f.get("ext") or "").lower() not in IMAGE_EXTS
                for f in formats
            )
            if has_video:
                return True
            has_image = any((f.get("ext") or "").lower() in IMAGE_EXTS for f in formats)
            if has_image:
                return False

        ext = (entry.get("ext") or "").lower()
        if ext in IMAGE_EXTS:
            return False
        return bool(entry.get("duration")) or ext in {"mp4", "mov", "webm", "m4v"}

    @classmethod
    def _classify_media(cls, info: dict) -> dict:
        """
        Classify a yt-dlp info dict into:
        - media_type: 'video' | 'photo' | 'carousel'
        - counts for photos and videos
        """
        if info.get("_type") == "playlist":
            entries = [e for e in (info.get("entries") or []) if e]
            photo_count = 0
            video_count = 0
            for entry in entries:
                if cls._is_entry_video(entry):
                    video_count += 1
                else:
                    photo_count += 1

            total = photo_count + video_count
            if total > 1:
                return {
                    "media_type": "carousel",
                    "is_photo": photo_count > 0 and video_count == 0,
                    "is_carousel": True,
                    "is_mixed": photo_count > 0 and video_count > 0,
                    "photo_count": photo_count,
                    "video_count": video_count,
                    "total_items": total,
                }
            if photo_count == 1:
                return {
                    "media_type": "photo",
                    "is_photo": True,
                    "is_carousel": False,
                    "is_mixed": False,
                    "photo_count": 1,
                    "video_count": 0,
                    "total_items": 1,
                }
            return {
                "media_type": "video",
                "is_photo": False,
                "is_carousel": False,
                "is_mixed": False,
                "photo_count": 0,
                "video_count": max(video_count, 1),
                "total_items": max(total, 1),
            }

        if not cls._is_entry_video(info):
            return {
                "media_type": "photo",
                "is_photo": True,
                "is_carousel": False,
                "is_mixed": False,
                "photo_count": 1,
                "video_count": 0,
                "total_items": 1,
            }

        return {
            "media_type": "video",
            "is_photo": False,
            "is_carousel": False,
            "is_mixed": False,
            "photo_count": 0,
            "video_count": 1,
            "total_items": 1,
        }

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

    # ── Message formatters (HTML-escaped) ─────────────────────────────────────

    @staticmethod
    def format_meta_message(meta: dict, used_mb: float, max_mb: float) -> str:
        """Build the HTML caption shown above the quality keyboard (single video flow)."""
        title = html.escape(meta.get("title") or "Video")
        uploader = html.escape(meta.get("uploader") or "unknown")
        lines = [f"🎬 <b>{title}</b>", f"👤 @{uploader}"]
        if meta.get("duration"):
            lines.append(f"⏱ Duration: <code>{meta['duration_str']}</code>")
        if meta.get("upload_date"):
            lines.append(f"📅 Uploaded: {html.escape(meta['upload_date'])}")
        if meta.get("view_count") is not None:
            lines.append(f"👁 Views: {meta['view_count']:,}")
        if meta.get("like_count") is not None:
            lines.append(f"❤️ Likes: {meta['like_count']:,}")
        remaining = max(0.0, max_mb - used_mb)
        lines += [
            "",
            f"📊 Daily quota: <b>{used_mb:.1f} / {max_mb} MB</b> (left: {remaining:.1f} MB)",
            "",
            "🎚 <b>Choose quality:</b>",
        ]
        return "\n".join(lines)

    @staticmethod
    def format_photo_message(meta: dict, used_mb: float, max_mb: float) -> str:
        """Build the HTML caption shown while downloading single photo, carousel, and song."""
        title = html.escape(meta.get("title") or "Media")
        uploader = html.escape(meta.get("uploader") or "unknown")
        photos = meta.get("photo_count", 0)
        videos = meta.get("video_count", 0)

        parts = []
        if photos:
            parts.append(f"{photos} photo{'s' if photos != 1 else ''}")
        if videos:
            parts.append(f"{videos} video{'s' if videos != 1 else ''}")
        summary = " + ".join(parts) if parts else "1 photo"

        lines = [
            f"🖼 <b>{title}</b>",
            f"👤 @{uploader}",
            f"📸 {summary} detected",
        ]
        music = meta.get("music")
        if music and music.get("url"):
            song_title = html.escape(music.get("title") or "Instagram Audio")
            song_artist = html.escape(music.get("artist") or "Unknown Artist")
            lines.append(f"🎵 Song: <b>{song_title}</b> — {song_artist}")
        if meta.get("upload_date"):
            lines.append(f"📅 Uploaded: {html.escape(meta['upload_date'])}")
        if meta.get("like_count") is not None:
            lines.append(f"❤️ Likes: {meta['like_count']:,}")
        remaining = max(0.0, max_mb - used_mb)
        lines += [
            "",
            f"📊 Daily quota: <b>{used_mb:.1f} / {max_mb} MB</b> (left: {remaining:.1f} MB)",
            "",
            "⏳ Downloading media…",
        ]
        return "\n".join(lines)
