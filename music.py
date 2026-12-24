from __future__ import annotations

import asyncio
import base64
import html
import json
import logging
import os
import random
import re
import shutil
import ssl
import tempfile
import time
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Deque, Literal, Optional

from Crypto.Cipher import DES
import discord
import yt_dlp
from discord import app_commands
from discord.ext import commands

from config import BASE_DIR, BotConfig

logger = logging.getLogger("music_bot")

URL_REGEX = re.compile(r"^https?://", re.IGNORECASE)
YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
}

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

FFMPEG_BEFORE_OPTIONS = (
    "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -nostdin"
)
FFMPEG_OPTIONS = "-vn"

INVIDIOUS_SEED_INSTANCES: tuple[str, ...] = ("yt.chocolatemoo53.com",)
INVIDIOUS_INSTANCES_API = "https://api.invidious.io/instances.json?sort_by=health"
INVIDIOUS_PREFERRED_ITAGS: tuple[str, ...] = ("251", "140", "250", "249", "139")

FILLER_STOP_WORDS: frozenset[str] = frozenset(
    {
        "on", "in", "at", "by", "to", "of", "the", "and", "for", "from", "with",
        "my", "is", "it", "me", "be", "am", "are", "was", "ya", "ka", "ki", "ke",
        "ko", "se", "hai", "aur", "minutes", "minute", "min", "mins", "hours",
        "hour", "hr", "hrs", "seconds", "second", "sec", "secs", "repeat", "loop",
        "non", "stop", "nonstop", "mix", "remix", "version", "special", "slowed",
        "reverb", "lofi", "bass", "boosted", "extended", "full", "new", "latest",
        "best", "top", "trending", "viral", "status", "whatsapp", "short", "shorts",
        "cover", "mashup", "edit", "flip", "prod", "produced", "dir", "directed",
        "mixed", "mastered", "feat", "ft", "vs", "official", "music", "video",
        "audio", "lyric", "lyrics", "lyrical", "hd", "uhd", "4k", "song", "songs",
        "track", "tracks", "record", "records", "label", "production", "productions",
        "studio", "studios", "channel", "visualiser", "visualizer", "clean",
    }
)

GENERIC_AUTHOR_MARKERS: tuple[str, ...] = (
    "production", "productions", "records", "record", "music", "studio", "studios",
    "label", "t-series", "zeemusic", "sony", "channel", "edits", "clips", "status",
    "beats", "official", "entertainment", "topic", "lyrics", "lofi", "mix",
    "melody", "melodies", "vibes",
)

LOOP_TITLE_REGEX = re.compile(
    r"\b(?:\d+\s*(?:minutes?|mins?|hours?|hrs?)|loop|on\s+repeat|non\s*-?\s*stop|extended|1\s*hr)\b",
    re.IGNORECASE,
)

DERIVATIVE_STRONG_KEYWORDS: tuple[str, ...] = (
    "cover", "karaoke", "instrumental", "tribute", "ringtone", "parody",
    "reply version",
)
DERIVATIVE_LIGHT_KEYWORDS: tuple[str, ...] = (
    "remix", "slowed", "reverb", "8d", "nightcore", "sped up", "lofi",
    "lo-fi", "unplugged", "mashup", "acoustic", "relight", "bootleg", "vip",
    "flip", "orchestral",
)

VISITOR_DATA_REGEX = re.compile(r"^Cg[ts]")
INNERTUBE_SW_JS_DATA_URL = "https://music.youtube.com/sw.js_data"
INNERTUBE_PLAYER_URL = "https://music.youtube.com/youtubei/v1/player?prettyPrint=false"
INNERTUBE_CLIENTS: tuple[dict, ...] = (
    {
        "name": "VISIONOS",
        "clientName": "VISIONOS",
        "clientVersion": "0.1",
        "clientId": "101",
        "userAgent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15"
        ),
        "osName": "visionOS",
        "osVersion": "1.3.21O771",
        "deviceMake": "Apple",
        "deviceModel": "RealityDevice14,1",
    },
    {
        "name": "ANDROID_VR_1_65_10",
        "clientName": "ANDROID_VR",
        "clientVersion": "1.65.10",
        "clientId": "28",
        "userAgent": (
            "com.google.android.apps.youtube.vr.oculus/1.65.10 "
            "(Linux; U; Android 12L; eureka-user Build/SQ3A.220605.009.A1) gzip"
        ),
        "osName": "Android",
        "osVersion": "12L",
        "deviceMake": "Oculus",
        "deviceModel": "Quest 3",
        "androidSdkVersion": 32,
    },
)


def _build_ffmpeg_before_options(http_headers: Optional[dict[str, str]] = None) -> str:
    """Attach User-Agent and extra HTTP headers safely so proxied audio CDNs never 403."""
    parts = [FFMPEG_BEFORE_OPTIONS]
    if http_headers:
        ua = ""
        extra_lines: list[str] = []
        for k, v in http_headers.items():
            key = str(k).strip()
            val = str(v).replace("\r", "").replace("\n", "").strip()
            if not key or not val:
                continue
            if key.lower() == "user-agent":
                ua = val
            elif key.lower() in {"referer", "origin", "cookie", "authorization"}:
                extra_lines.append(f"{key}: {val}")
        if ua:
            safe_ua = ua.replace('"', "")
            parts.append(f'-user_agent "{safe_ua}"')
        if extra_lines:
            header_blob = "".join(f"{line}\r\n" for line in extra_lines).replace('"', "")
            parts.append(f'-headers "{header_blob}"')
    return " ".join(parts)


def _format_user_error(exc: Exception) -> str:
    """Keep Discord error messages concise and helpful instead of dumping raw wiki walls."""
    raw = str(exc).strip()
    low = raw.lower()
    if any(
        marker in low
        for marker in (
            "sign in to confirm",
            "failed to extract any player response",
            "bot check",
        )
    ):
        return (
            "YouTube ne cloud IP block kiya hua hai aur ye video Invidious / JioSaavn / "
            "SoundCloud par nahi mila. Song ka naam type karke try karo (e.g. `/play Alfaaz Hamza Malik`)."
        )
    if len(raw) > 220:
        return raw[:217] + "..."
    return raw


def _resolve_cookiefile() -> Optional[str]:
    """Support optional YouTube cookies (cookies.txt or YTDLP_COOKIES_B64 env) for cloud IPs."""
    b64 = os.getenv("YTDLP_COOKIES_B64", "").strip()
    if b64:
        try:
            decoded = base64.b64decode(b64)
            tmp_path = Path(tempfile.gettempdir()) / "lord_hax_yt_cookies.txt"
            tmp_path.write_bytes(decoded)
            return str(tmp_path)
        except Exception as exc:
            logger.warning("Failed to decode YTDLP_COOKIES_B64: %s", exc)
    local_cookies = BASE_DIR / "cookies.txt"
    if local_cookies.is_file():
        return str(local_cookies)
    return None


YTDL_BASE_OPTIONS: dict = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
    "nocheckcertificate": True,
    "ignoreerrors": False,
    "logtostderr": False,
    "geo_bypass": True,
    "socket_timeout": 10,
    "retries": 1,
    "extractor_args": {
        "youtube": {
            "player_client": ["android_vr", "default"],
        }
    },
}

if shutil.which("node"):
    YTDL_BASE_OPTIONS["js_runtimes"] = {"node": {}}

_COOKIE_FILE = _resolve_cookiefile()
if _COOKIE_FILE:
    YTDL_BASE_OPTIONS["cookiefile"] = _COOKIE_FILE
    logger.info("Loaded yt-dlp cookies file: %s", _COOKIE_FILE)

YTDL_PLAYLIST_OPTIONS: dict = {
    **YTDL_BASE_OPTIONS,
    "noplaylist": False,
    "extract_flat": "in_playlist",
    "ignoreerrors": True,
}


def get_ffmpeg_path() -> str:
    """Return system ffmpeg if installed, otherwise fallback to bundled imageio-ffmpeg."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(
            "FFmpeg not found. Install FFmpeg or `pip install imageio-ffmpeg`."
        ) from exc


def format_duration(seconds: Optional[int | float]) -> str:
    if seconds is None:
        return "Live"
    total = int(seconds)
    if total <= 0:
        return "Live"
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


@dataclass
class Track:
    title: str
    webpage_url: str
    requester_id: int
    requester_name: str
    duration: Optional[int] = None
    thumbnail: Optional[str] = None
    uploader: Optional[str] = None
    stream_url: Optional[str] = None
    http_headers: dict[str, str] = field(default_factory=dict)
    source: str = "youtube"
    youtube_id: Optional[str] = None
    stream_fetched_at: float = 0.0

    @property
    def duration_text(self) -> str:
        return format_duration(self.duration)


class YTDLPExtractor:
    """Multi-source audio resolver (InnerTube VISIONOS/ANDROID_VR + Invidious + JioSaavn 320kbps + SoundCloud + yt-dlp)."""

    _yt_blocked_until: float = 0.0
    _innertube_blocked_until: float = 0.0
    _visitor_data: Optional[str] = None
    _visitor_data_fetched_at: float = 0.0
    _ssl_ctx = ssl.create_default_context()
    _invidious_hosts: list[str] = list(INVIDIOUS_SEED_INSTANCES)
    _invidious_hosts_updated_at: float = 0.0
    _invidious_preferred_host: Optional[str] = None
    _invidious_preferred_until: float = 0.0
    _invidious_bad_hosts: dict[str, float] = {}

    @classmethod
    def _find_visitor_data_token(cls, obj: object) -> Optional[str]:
        if isinstance(obj, str):
            if len(obj) >= 16 and VISITOR_DATA_REGEX.match(obj):
                return obj
            return None
        if isinstance(obj, list):
            for item in obj:
                hit = cls._find_visitor_data_token(item)
                if hit:
                    return hit
        elif isinstance(obj, dict):
            for val in obj.values():
                hit = cls._find_visitor_data_token(val)
                if hit:
                    return hit
        return None

    @classmethod
    def _get_visitor_data(cls, *, force_refresh: bool = False) -> Optional[str]:
        """Fetch anonymous YouTube Music visitorData token from sw.js_data (cached 2h)."""
        now = time.monotonic()
        if (
            not force_refresh
            and cls._visitor_data
            and (now - cls._visitor_data_fetched_at) < 7200
        ):
            return cls._visitor_data
        try:
            req = urllib.request.Request(
                INNERTUBE_SW_JS_DATA_URL,
                headers={
                    "User-Agent": BROWSER_USER_AGENT,
                    "Accept": "*/*",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            with urllib.request.urlopen(req, timeout=8, context=cls._ssl_ctx) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
            if raw.startswith(")]}'"):
                raw = raw[4:]
            data = json.loads(raw)
            token = cls._find_visitor_data_token(data)
            if token:
                cls._visitor_data = token
                cls._visitor_data_fetched_at = now
                return token
        except Exception as exc:
            logger.debug("Failed to fetch YouTube visitorData: %s", exc)
        return cls._visitor_data if not force_refresh else None

    @classmethod
    def _probe_stream_range(
        cls,
        url: str,
        *,
        headers: Optional[dict[str, str]] = None,
        range_spec: str = "bytes=0-63",
        timeout: int = 6,
    ) -> bool:
        """Verify stream URL serves real media bytes at the requested Range offset (rejects 403/1MiB previews)."""
        req_headers = {"User-Agent": BROWSER_USER_AGENT, "Range": range_spec}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, headers=req_headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=cls._ssl_ctx) as resp:
                status = getattr(resp, "status", 200)
                ctype = (resp.headers.get("Content-Type") or "").lower()
                chunk = resp.read(64)
                if status not in (200, 206) or not chunk:
                    return False
                if ctype and not any(
                    ok in ctype for ok in ("audio/", "video/", "application/octet-stream")
                ):
                    return False
                return True
        except Exception as exc:
            logger.debug("Stream range probe (%s) failed for %s: %s", range_spec, url[:80], exc)
            return False

    @classmethod
    def _innertube_resolve_video(
        cls,
        video_id: str,
        requester_id: int,
        requester_name: str,
        override_webpage_url: Optional[str] = None,
    ) -> tuple[Optional[Track], Optional[dict]]:
        """Resolve direct full-file YouTube audio via anonymous InnerTube VISIONOS / ANDROID_VR 1.65.10."""
        if time.monotonic() < cls._innertube_blocked_until:
            return None, None

        visitor_data = cls._get_visitor_data()
        if not visitor_data:
            return None, None

        region = os.getenv("YT_REGION", "IN").strip().upper() or "IN"
        meta_hint: Optional[dict] = None
        saw_bot_block = False
        refreshed_once = False

        for cfg in INNERTUBE_CLIENTS:
            for _attempt in range(2):
                client_payload = {
                    "clientName": cfg["clientName"],
                    "clientVersion": cfg["clientVersion"],
                    "osName": cfg["osName"],
                    "osVersion": cfg["osVersion"],
                    "deviceMake": cfg["deviceMake"],
                    "deviceModel": cfg["deviceModel"],
                    "gl": region,
                    "hl": "en",
                    "visitorData": visitor_data,
                }
                if "androidSdkVersion" in cfg:
                    client_payload["androidSdkVersion"] = cfg["androidSdkVersion"]
                body = json.dumps(
                    {
                        "context": {"client": client_payload},
                        "videoId": video_id,
                    }
                ).encode("utf-8")
                req = urllib.request.Request(
                    INNERTUBE_PLAYER_URL,
                    data=body,
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "X-Goog-Api-Format-Version": "1",
                        "X-YouTube-Client-Name": cfg["clientId"],
                        "X-YouTube-Client-Version": cfg["clientVersion"],
                        "X-Origin": "https://music.youtube.com",
                        "Referer": "https://music.youtube.com/",
                        "X-Goog-Visitor-Id": visitor_data,
                        "User-Agent": cfg["userAgent"],
                    },
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=8, context=cls._ssl_ctx) as resp:
                        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                except Exception as exc:
                    logger.warning("InnerTube %s failed for %s: %s", cfg["name"], video_id, exc)
                    break

                details = data.get("videoDetails") or {}
                if details and details.get("title"):
                    meta_hint = details

                ps = data.get("playabilityStatus") or {}
                status = str(ps.get("status") or "")
                reason = str(ps.get("reason") or "")
                if status != "OK":
                    low_reason = reason.lower()
                    if any(m in low_reason for m in ("not a bot", "sign in to confirm")):
                        saw_bot_block = True
                    if status in ("LOGIN_REQUIRED", "UNPLAYABLE") and not refreshed_once:
                        refreshed_once = True
                        new_vd = cls._get_visitor_data(force_refresh=True)
                        if new_vd and new_vd != visitor_data:
                            visitor_data = new_vd
                            continue
                    logger.warning(
                        "InnerTube %s unavailable for %s: %s (%s)",
                        cfg["name"],
                        video_id,
                        status,
                        reason[:100],
                    )
                    break

                adaptive = (data.get("streamingData") or {}).get("adaptiveFormats") or []
                audio_fmts = [
                    f
                    for f in adaptive
                    if str(f.get("mimeType") or "").startswith("audio/") and f.get("url")
                ]
                if not audio_fmts:
                    break

                chosen = None
                for preferred_itag in INVIDIOUS_PREFERRED_ITAGS:
                    match = next((f for f in audio_fmts if str(f.get("itag")) == preferred_itag), None)
                    if match:
                        chosen = match
                        break
                if chosen is None:
                    chosen = max(audio_fmts, key=lambda f: int(f.get("bitrate") or 0))

                stream_url = str(chosen["url"])
                headers = {"User-Agent": cfg["userAgent"]}
                clen_raw = chosen.get("contentLength")
                clen = int(clen_raw) if str(clen_raw or "").isdigit() else 0
                # Probe past the ~1 MiB preview cap when possible so playback never stalls at ~60s
                range_spec = "bytes=1200000-1200511" if clen > 1_250_000 else "bytes=0-63"
                if not cls._probe_stream_range(stream_url, headers=headers, range_spec=range_spec, timeout=6):
                    logger.warning(
                        "InnerTube %s range probe rejected %s (itag=%s, range=%s)",
                        cfg["name"],
                        video_id,
                        chosen.get("itag"),
                        range_spec,
                    )
                    break

                length_raw = details.get("lengthSeconds")
                duration = int(length_raw) if str(length_raw or "").isdigit() else None
                title = html.unescape(str(details.get("title") or "YouTube Audio")).strip()
                author = html.unescape(str(details.get("author") or "YouTube")).strip()
                thumbs = (details.get("thumbnail") or {}).get("thumbnails") or []
                thumb = (
                    str(thumbs[-1]["url"])
                    if thumbs and str(thumbs[-1].get("url") or "").startswith("https://")
                    else f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
                )
                logger.info(
                    "Resolved via InnerTube (%s, itag=%s): %s (%ss)",
                    cfg["name"],
                    chosen.get("itag"),
                    title,
                    duration,
                )
                return (
                    Track(
                        title=title,
                        webpage_url=override_webpage_url or f"https://www.youtube.com/watch?v={video_id}",
                        requester_id=requester_id,
                        requester_name=requester_name,
                        duration=duration,
                        thumbnail=thumb,
                        uploader=author,
                        stream_url=stream_url,
                        http_headers=headers,
                        source="innertube",
                        youtube_id=video_id,
                        stream_fetched_at=time.monotonic(),
                    ),
                    meta_hint,
                )

        if saw_bot_block:
            cls._innertube_blocked_until = time.monotonic() + 300
            logger.warning("InnerTube blocked by bot check on this host; cooling down for 5m.")
        return None, meta_hint

    @staticmethod
    def _is_url(query: str) -> bool:
        return bool(URL_REGEX.match(query.strip()))

    @classmethod
    def _prefer_cloud_fast_path(cls) -> bool:
        """On Render without YouTube cookies (or after a recent YT IP block), avoid blocked direct YT calls."""
        if _COOKIE_FILE:
            return False
        if os.getenv("RENDER", "").strip().lower() == "true":
            return True
        return time.monotonic() < cls._yt_blocked_until

    @staticmethod
    def _extract_youtube_id(url: str) -> Optional[str]:
        parsed = urllib.parse.urlparse(url.strip())
        host = parsed.netloc.lower()
        if host not in YOUTUBE_HOSTS:
            return None
        qs = urllib.parse.parse_qs(parsed.query)
        if host == "youtu.be":
            seg = parsed.path.strip("/").split("/")[0]
            return seg or None
        for prefix in ("/shorts/", "/embed/", "/live/"):
            if parsed.path.startswith(prefix):
                seg = parsed.path.split(prefix, 1)[1].split("/")[0]
                return seg or None
        if "v" in qs and qs["v"]:
            return qs["v"][0]
        return None

    @staticmethod
    def _extract_playlist_id(url: str) -> Optional[str]:
        parsed = urllib.parse.urlparse(url.strip())
        host = parsed.netloc.lower()
        if host not in YOUTUBE_HOSTS:
            return None
        qs = urllib.parse.parse_qs(parsed.query)
        list_id = qs.get("list", [""])[0]
        if not list_id:
            return None
        if list_id.startswith(("RD", "LM", "WL", "LL")) or "start_radio" in qs:
            return None
        if parsed.path.rstrip("/") == "/playlist":
            return list_id
        return None

    @staticmethod
    def _normalize_url(url: str) -> tuple[str, bool]:
        """Return (normalized_url, is_explicit_playlist).

        Strips YouTube auto-mix/radio parameters (`list=RD...`, `start_radio=1`) from watch
        URLs so single songs play cleanly instead of triggering huge radio playlist scrapes.
        """
        parsed = urllib.parse.urlparse(url.strip())
        host = parsed.netloc.lower()
        if host not in YOUTUBE_HOSTS:
            return url.strip(), False

        qs = urllib.parse.parse_qs(parsed.query)
        video_id: Optional[str] = None
        if host == "youtu.be":
            seg = parsed.path.strip("/").split("/")[0]
            if seg:
                video_id = seg
        elif parsed.path.startswith("/shorts/"):
            seg = parsed.path.split("/shorts/", 1)[1].split("/")[0]
            if seg:
                video_id = seg
        elif "v" in qs and qs["v"]:
            video_id = qs["v"][0]

        list_id = qs.get("list", [""])[0]
        is_radio_or_mix = (
            list_id.startswith(("RD", "LM", "WL", "LL"))
            or "start_radio" in qs
        )

        if parsed.path.rstrip("/") == "/playlist" and list_id and not is_radio_or_mix:
            return f"https://www.youtube.com/playlist?list={list_id}", True

        if video_id:
            if list_id and not is_radio_or_mix and parsed.path.rstrip("/") != "/watch":
                return url.strip(), True
            return f"https://www.youtube.com/watch?v={video_id}", False

        return url.strip(), bool(list_id and not is_radio_or_mix)

    @staticmethod
    def _clean_search_title(title: str) -> str:
        """Clean a YouTube video title while preserving song + artist names."""
        s = html.unescape(title)
        s = re.sub(r"[\(\[\{][^)\]\}]*[\)\]\}]", " ", s)
        s = re.sub(r"#\w+", " ", s)
        s = re.sub(
            r"\b(?:prod\.?|produced|dir\.?|directed|mixed|mastered)\s+by\b.*$",
            " ",
            s,
            flags=re.IGNORECASE,
        )
        s = re.sub(
            r"\b\d+\s*(?:minutes?|mins?|hours?|hrs?|seconds?|secs?)\s*(?:on\s+repeat|loop|mix|non\s*-?\s*stop|version|repeat)?\b",
            " ",
            s,
            flags=re.IGNORECASE,
        )
        s = re.sub(
            r"\b(?:on\s+repeat|non\s*-?\s*stop|slowed\s*(?:\+|&|and|n)?\s*reverb|special\s+version)\b",
            " ",
            s,
            flags=re.IGNORECASE,
        )
        s = re.sub(r"[\U00010000-\U0010ffff\u2600-\u27bf\ufe0f]+", " ", s)
        s = re.sub(r"[|•·/\\\-–—.,!?&+×]+", " ", s)
        s = re.sub(
            r"\b(official|music|video|audio|lyric|lyrics|lyrical|4k|hd|uhd|full\s*song|full\s*video|new\s*song|latest\s*song|song|ft\.?|feat\.?|prod\.?|records?|record|music\s*label|t-series|zeemusic|sony\s*music|kripa|visualiser|visualizer|whatsapp|status)\b",
            " ",
            s,
            flags=re.IGNORECASE,
        )
        s = re.sub(r"\s+[xX]\s+", " ", f" {s} ")
        s = re.sub(r"\s+", " ", s).strip(" -–—:")
        return s

    @staticmethod
    def _parse_iso8601_duration(iso_str: str) -> Optional[int]:
        """Parse YouTube meta itemprop='duration' values like 'PT4M44S' into seconds."""
        m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", (iso_str or "").strip(), re.IGNORECASE)
        if not m:
            return None
        hours = int(m.group(1) or 0)
        mins = int(m.group(2) or 0)
        secs = int(m.group(3) or 0)
        total = hours * 3600 + mins * 60 + secs
        return total if total > 0 else None

    @staticmethod
    def _tokenize(text: str) -> set[str]:
        return {
            w for w in re.findall(r"[a-z0-9]+", html.unescape(text).lower())
            if len(w) >= 2
        }

    @classmethod
    def _core_tokens(cls, text: str) -> set[str]:
        raw = cls._tokenize(text)
        filtered = {
            w
            for w in raw
            if w not in FILLER_STOP_WORDS
            and not (w.isdigit() and (len(w) <= 2 or w.startswith(("201", "202", "199"))))
        }
        return filtered

    @classmethod
    def _is_generic_author(cls, author: Optional[str]) -> bool:
        if not author:
            return True
        low = author.lower()
        return any(m in low for m in GENERIC_AUTHOR_MARKERS)

    @classmethod
    def _build_search_candidates(
        cls,
        raw_title: str,
        author_hint: Optional[str] = None,
    ) -> tuple[list[str], set[str], set[str], set[str]]:
        """Build ranked, deduplicated search queries plus (anchor_tokens, all_core_tokens, author_tokens)."""
        unescaped = html.unescape(raw_title or "").strip()
        raw_segments = [seg.strip() for seg in re.split(r"[|•·–—]+|\s+-\s+", unescaped) if seg.strip()]
        clean_segments: list[str] = []
        for seg in raw_segments:
            c = cls._clean_search_title(seg)
            if c and cls._core_tokens(c):
                clean_segments.append(c)

        full_cleaned = cls._clean_search_title(unescaped)
        if not full_cleaned:
            full_cleaned = " ".join(clean_segments) or unescaped

        anchor_tokens = cls._core_tokens(clean_segments[0]) if clean_segments else cls._core_tokens(full_cleaned)
        all_core_tokens = cls._core_tokens(full_cleaned)
        if not all_core_tokens:
            all_core_tokens = cls._tokenize(full_cleaned)

        author_tokens: set[str] = set()
        clean_author = ""
        if author_hint and not cls._is_generic_author(author_hint):
            clean_author = cls._clean_search_title(author_hint)
            author_tokens = cls._core_tokens(clean_author)

        def _cap(q: str, max_words: int = 10) -> str:
            ws = q.split()
            return " ".join(ws[:max_words]) if ws else q

        candidates: list[str] = []
        base_seg = clean_segments[0] if clean_segments else _cap(full_cleaned, 6)
        if clean_author and author_tokens and not author_tokens.issubset(anchor_tokens):
            # Highest precision: "Song Title + Channel/Artist" (hits exact studio uploads immediately)
            candidates.append(_cap(f"{base_seg} {clean_author}", 10))
        if len(clean_segments) >= 2:
            # Next: "Song + Segment 2" (e.g. "Alfaaz Hamza Malik Zain Zohaib")
            candidates.append(_cap(f"{clean_segments[0]} {clean_segments[1]}", 10))
            second_words = clean_segments[1].split()
            if len(second_words) > 2:
                candidates.append(_cap(f"{clean_segments[0]} {' '.join(second_words[:2])}", 10))
        if len(clean_segments) >= 3:
            # Handles "Song | SEO Description | Artist"
            candidates.append(_cap(f"{clean_segments[0]} {clean_segments[-1]}", 10))
        if full_cleaned:
            candidates.append(_cap(full_cleaned, 10))
        words = full_cleaned.split()
        if len(words) > 4:
            candidates.append(" ".join(words[:4]))
        if clean_segments and len(clean_segments[0]) >= 4:
            candidates.append(_cap(clean_segments[0], 6))

        seen: set[str] = set()
        deduped: list[str] = []
        for q in candidates:
            q_norm = re.sub(r"\s+", " ", q).strip()
            if q_norm and q_norm.lower() not in seen:
                seen.add(q_norm.lower())
                deduped.append(q_norm)
        return deduped, anchor_tokens, all_core_tokens, author_tokens

    @classmethod
    def _score_candidate(
        cls,
        candidate_title: str,
        candidate_artist: str,
        anchor_tokens: set[str],
        all_core_tokens: set[str],
        *,
        author_tokens: Optional[set[str]] = None,
        strict_match: bool,
        requested_text: str = "",
        candidate_duration: Optional[int | float] = None,
        expected_duration: Optional[int] = None,
        is_loop_video: bool = False,
    ) -> float:
        """Score a candidate using anchor/core tokens, artist match, duration proximity, and cover penalty."""
        cand_title_tokens = cls._tokenize(candidate_title)
        cand_artist_tokens = cls._tokenize(candidate_artist)
        cand_tokens = cand_title_tokens | cand_artist_tokens
        if not all_core_tokens:
            return -1.0
        matched = all_core_tokens & cand_tokens
        if not matched:
            return -1.0
        if strict_match:
            if anchor_tokens:
                anchor_matched = len(anchor_tokens & cand_tokens)
                if anchor_matched == 0:
                    return -1.0
                if len(anchor_tokens) >= 3 and anchor_matched < 2:
                    return -1.0
            if len(all_core_tokens) >= 2 and len(matched) < 2:
                return -1.0

        anchor_ratio = (
            len(anchor_tokens & cand_tokens) / len(anchor_tokens)
            if anchor_tokens
            else 1.0
        )
        core_ratio = len(matched) / len(all_core_tokens)
        score = (0.55 * anchor_ratio) + (0.45 * core_ratio)

        # Strongly prefer exact artist/channel matches over random same-title uploads
        if author_tokens:
            artist_hits = len(author_tokens & cand_artist_tokens) / len(author_tokens)
            any_hits = len(author_tokens & cand_tokens) / len(author_tokens)
            score += max(0.65 * artist_hits, 0.35 * any_hits)

        # Reward duration proximity and penalize wildly different lengths (skip for loop/repeat videos)
        if (
            not is_loop_video
            and expected_duration
            and expected_duration > 0
            and candidate_duration
            and candidate_duration > 0
        ):
            cand_dur = int(candidate_duration)
            diff = abs(cand_dur - expected_duration)
            ratio = max(cand_dur, expected_duration) / max(min(cand_dur, expected_duration), 1)
            if diff <= 10:
                score += 0.40
            elif diff <= 30:
                score += 0.25
            elif diff <= 60:
                score += 0.05
            elif ratio >= 1.8 or diff >= 180:
                score -= 0.55
            elif ratio >= 1.4 or diff >= 90:
                score -= 0.25

        cand_low = html.unescape(f"{candidate_title} {candidate_artist}").lower()
        req_low = html.unescape(requested_text).lower()
        for kw in DERIVATIVE_STRONG_KEYWORDS:
            if re.search(rf"\b{re.escape(kw)}\b", cand_low) and kw not in req_low:
                score -= 0.50
                break
        for kw in DERIVATIVE_LIGHT_KEYWORDS:
            if re.search(rf"\b{re.escape(kw)}\b", cand_low) and kw not in req_low:
                score -= 0.25
                break
        return score

    @classmethod
    def _http_get_json(cls, url: str, timeout: int = 6) -> dict | list:
        req = urllib.request.Request(url, headers={"User-Agent": BROWSER_USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout, context=cls._ssl_ctx) as resp:
            return json.loads(resp.read().decode("utf-8", errors="ignore"))

    @classmethod
    def _get_invidious_hosts(cls) -> list[str]:
        """Return candidate healthy Invidious API hosts, refreshed dynamically from api.invidious.io."""
        now = time.monotonic()
        if now - cls._invidious_hosts_updated_at > 1800:
            cls._invidious_hosts_updated_at = now
            hosts: list[str] = []
            try:
                data = cls._http_get_json(INVIDIOUS_INSTANCES_API, timeout=6)
                if isinstance(data, list):
                    for entry in data:
                        if not isinstance(entry, list) or len(entry) < 2 or not isinstance(entry[1], dict):
                            continue
                        host, meta = str(entry[0]).strip(), entry[1]
                        if meta.get("type") == "https" and meta.get("api") is True and host:
                            hosts.append(host)
            except Exception as exc:
                logger.debug("Invidious instance list refresh failed: %s", exc)
            for seed in INVIDIOUS_SEED_INSTANCES:
                if seed not in hosts:
                    hosts.append(seed)
            if hosts:
                cls._invidious_hosts = hosts

        ordered: list[str] = []
        if (
            cls._invidious_preferred_host
            and now < cls._invidious_preferred_until
            and cls._invidious_bad_hosts.get(cls._invidious_preferred_host, 0.0) <= now
        ):
            ordered.append(cls._invidious_preferred_host)
        for h in cls._invidious_hosts:
            if h not in ordered and cls._invidious_bad_hosts.get(h, 0.0) <= now:
                ordered.append(h)
        if not ordered:
            # All hosts temporarily cooled down — try seed host once
            ordered = list(INVIDIOUS_SEED_INSTANCES)
        return ordered

    @classmethod
    def _probe_stream_url(cls, url: str, headers: Optional[dict[str, str]] = None, timeout: int = 5) -> bool:
        """Verify stream URL serves actual media bytes (200/206 audio/video), not 403 or HTML."""
        req_headers = {"User-Agent": BROWSER_USER_AGENT, "Range": "bytes=0-63"}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, headers=req_headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=cls._ssl_ctx) as resp:
                status = getattr(resp, "status", 200)
                ctype = (resp.headers.get("Content-Type") or "").lower()
                chunk = resp.read(64)
                if status not in (200, 206) or not chunk:
                    return False
                if ctype and not any(
                    ok in ctype for ok in ("audio/", "video/", "application/octet-stream")
                ):
                    return False
                return True
        except Exception as exc:
            logger.debug("Stream probe failed for %s: %s", url[:80], exc)
            return False

    @staticmethod
    def _pick_invidious_audio_format(adaptive_formats: list[dict]) -> Optional[dict]:
        audio = [f for f in adaptive_formats if str(f.get("type") or "").startswith("audio/")]
        if not audio:
            return None
        for preferred_itag in INVIDIOUS_PREFERRED_ITAGS:
            match = next((f for f in audio if str(f.get("itag")) == preferred_itag), None)
            if match:
                return match
        return max(audio, key=lambda f: int(f.get("bitrate") or 0) if str(f.get("bitrate") or "").isdigit() else 0)

    @staticmethod
    def _pick_invidious_thumbnail(thumbnails: list[dict], video_id: str) -> str:
        for pref in ("high", "medium", "sddefault", "default"):
            for t in thumbnails:
                if t.get("quality") == pref and str(t.get("url") or "").startswith("https://"):
                    return str(t["url"])
        return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"

    @classmethod
    def _invidious_resolve_video(
        cls,
        video_id: str,
        requester_id: int,
        requester_name: str,
        override_webpage_url: Optional[str] = None,
    ) -> Optional[Track]:
        """Resolve exact YouTube video/Short audio via healthy Invidious proxied stream (`local=true`)."""
        headers = {"User-Agent": BROWSER_USER_AGENT}
        for host in cls._get_invidious_hosts()[:4]:
            try:
                data = cls._http_get_json(f"https://{host}/api/v1/videos/{video_id}", timeout=7)
                if not isinstance(data, dict):
                    continue
                audio_fmt = cls._pick_invidious_audio_format(data.get("adaptiveFormats") or [])
                if not audio_fmt or not audio_fmt.get("itag"):
                    continue
                itag = str(audio_fmt["itag"])
                proxy_url = f"https://{host}/latest_version?id={video_id}&itag={itag}&local=true"
                if not cls._probe_stream_url(proxy_url, headers=headers, timeout=6):
                    logger.warning("Invidious proxy probe rejected %s on %s", video_id, host)
                    cls._invidious_bad_hosts[host] = time.monotonic() + 600
                    continue

                cls._invidious_preferred_host = host
                cls._invidious_preferred_until = time.monotonic() + 900
                length_raw = data.get("lengthSeconds")
                duration = int(length_raw) if str(length_raw or "").isdigit() else None
                title = html.unescape(str(data.get("title") or "YouTube Audio")).strip()
                author = html.unescape(str(data.get("author") or "YouTube")).strip()
                thumb = cls._pick_invidious_thumbnail(data.get("videoThumbnails") or [], video_id)
                logger.info(
                    "Resolved via Invidious (%s, itag=%s): %s (%ss)",
                    host,
                    itag,
                    title,
                    duration,
                )
                return Track(
                    title=title,
                    webpage_url=override_webpage_url or f"https://www.youtube.com/watch?v={video_id}",
                    requester_id=requester_id,
                    requester_name=requester_name,
                    duration=duration,
                    thumbnail=thumb,
                    uploader=author,
                    stream_url=proxy_url,
                    http_headers=dict(headers),
                    source="invidious",
                    youtube_id=video_id,
                    stream_fetched_at=time.monotonic(),
                )
            except Exception as exc:
                logger.warning("Invidious video lookup failed on %s for %s: %s", host, video_id, exc)
                cls._invidious_bad_hosts[host] = time.monotonic() + 600
        return None

    @classmethod
    def _invidious_resolve_playlist(
        cls,
        list_id: str,
        requester_id: int,
        requester_name: str,
        max_playlist_items: int,
    ) -> list[Track]:
        """Resolve YouTube playlists via Invidious API (tracks resolved lazily on play)."""
        for host in cls._get_invidious_hosts()[:3]:
            try:
                data = cls._http_get_json(f"https://{host}/api/v1/playlists/{list_id}", timeout=8)
                if not isinstance(data, dict):
                    continue
                videos = data.get("videos") or []
                tracks: list[Track] = []
                for v in videos[:max_playlist_items]:
                    vid = v.get("videoId")
                    if not vid:
                        continue
                    length_raw = v.get("lengthSeconds")
                    duration = int(length_raw) if str(length_raw or "").isdigit() else None
                    tracks.append(
                        Track(
                            title=html.unescape(str(v.get("title") or "Unknown Title")).strip(),
                            webpage_url=f"https://www.youtube.com/watch?v={vid}",
                            requester_id=requester_id,
                            requester_name=requester_name,
                            duration=duration,
                            thumbnail=cls._pick_invidious_thumbnail(v.get("videoThumbnails") or [], str(vid)),
                            uploader=html.unescape(str(v.get("author") or "YouTube")).strip(),
                            stream_url=None,
                            http_headers={"User-Agent": BROWSER_USER_AGENT},
                            source="invidious",
                            youtube_id=str(vid),
                        )
                    )
                if tracks:
                    cls._invidious_preferred_host = host
                    cls._invidious_preferred_until = time.monotonic() + 900
                    logger.info("Resolved %d playlist track(s) via Invidious (%s).", len(tracks), host)
                    return tracks
            except Exception as exc:
                logger.warning("Invidious playlist lookup failed on %s for %s: %s", host, list_id, exc)
                cls._invidious_bad_hosts[host] = time.monotonic() + 600
        return []

    @classmethod
    def _invidious_search(
        cls,
        query: str,
        requester_id: int,
        requester_name: str,
    ) -> list[Track]:
        """Search YouTube via Invidious API and return the first playable proxied video track."""
        encoded = urllib.parse.urlencode({"q": query, "type": "video"})
        for host in cls._get_invidious_hosts()[:3]:
            try:
                results = cls._http_get_json(f"https://{host}/api/v1/search?{encoded}", timeout=7)
                if not isinstance(results, list):
                    continue
                for item in results[:3]:
                    if not isinstance(item, dict) or item.get("type") != "video":
                        continue
                    vid = item.get("videoId")
                    if not vid:
                        continue
                    track = cls._invidious_resolve_video(str(vid), requester_id, requester_name)
                    if track:
                        return [track]
            except Exception as exc:
                logger.warning("Invidious search failed on %s for '%s': %s", host, query, exc)
                cls._invidious_bad_hosts[host] = time.monotonic() + 600
        return []

    @staticmethod
    def _fetch_youtube_oembed(video_url: str) -> Optional[dict]:
        """Fetch YouTube video title/thumbnail/author via public oEmbed (works on cloud IPs)."""
        try:
            oembed_url = "https://www.youtube.com/oembed?" + urllib.parse.urlencode(
                {"url": video_url, "format": "json"}
            )
            req = urllib.request.Request(
                oembed_url,
                headers={"User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                return json.loads(resp.read().decode("utf-8", errors="ignore"))
        except Exception as exc:
            logger.debug("oEmbed lookup failed for %s: %s", video_url, exc)
            return None

    @classmethod
    def _fetch_youtube_duration(cls, video_url: str) -> Optional[int]:
        """Best-effort duration lookup from public YouTube watch HTML (returns None if blocked)."""
        try:
            req = urllib.request.Request(
                video_url,
                headers={
                    "User-Agent": BROWSER_USER_AGENT,
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            with urllib.request.urlopen(req, timeout=5, context=cls._ssl_ctx) as resp:
                # Meta/player JSON duration appears early in the document; cap read to 1.5 MB
                snippet = resp.read(1_500_000).decode("utf-8", errors="ignore")
            m = re.search(r'"lengthSeconds":"(\d+)"', snippet)
            if m:
                val = int(m.group(1))
                return val if val > 0 else None
            m2 = re.search(r'itemprop="duration"\s+content="(PT[^"]+)"', snippet)
            if m2:
                return cls._parse_iso8601_duration(m2.group(1))
        except Exception as exc:
            logger.debug("Watch-page duration lookup failed for %s: %s", video_url, exc)
        return None

    @staticmethod
    def _decrypt_saavn_url(enc_url: str, has_320: bool) -> str:
        cipher = DES.new(b"38346591", DES.MODE_ECB)
        raw = cipher.decrypt(base64.b64decode(enc_url.strip()))
        pad = raw[-1]
        url = raw[:-pad].decode("utf-8").replace("http://", "https://")
        target = "_320.mp4" if has_320 else "_160.mp4"
        return url.replace("_96.mp4", target)

    @classmethod
    def _saavn_search_scored(
        cls,
        query: str,
        requester_id: int,
        requester_name: str,
        *,
        strict_match: bool = False,
        override_webpage_url: Optional[str] = None,
        author_hint: Optional[str] = None,
        expected_duration: Optional[int] = None,
        is_loop_video: bool = False,
    ) -> tuple[list[Track], float]:
        """Search JioSaavn for full-length studio audio (320kbps/160kbps) and return (tracks, best_score)."""
        search_queries, anchor_tokens, all_core_tokens, author_tokens = cls._build_search_candidates(
            query, author_hint=author_hint
        )
        best_track: Optional[Track] = None
        best_score = -1.0

        for saavn_q in search_queries[:5]:
            api_url = "https://www.jiosaavn.com/api.php?" + urllib.parse.urlencode(
                {
                    "__call": "search.getResults",
                    "_format": "json",
                    "_marker": "0",
                    "api_version": "4",
                    "ctx": "web6dot0",
                    "n": "8",
                    "p": "1",
                    "q": saavn_q,
                }
            )
            try:
                data = cls._http_get_json(api_url, timeout=6)
            except Exception as exc:
                logger.warning("JioSaavn request failed for '%s': %s", saavn_q, exc)
                continue
            results = data.get("results") if isinstance(data, dict) else []
            for idx, song in enumerate(results or []):
                mi = song.get("more_info") or {}
                enc = mi.get("encrypted_media_url")
                if not enc:
                    continue

                title = html.unescape(song.get("title") or "").strip()
                artists = ", ".join(
                    html.unescape(a.get("name", ""))
                    for a in (mi.get("artistMap") or {}).get("primary_artists", [])
                    if a.get("name")
                )
                duration_raw = mi.get("duration")
                duration = int(duration_raw) if str(duration_raw or "").isdigit() else None
                raw_score = cls._score_candidate(
                    title,
                    artists,
                    anchor_tokens,
                    all_core_tokens,
                    author_tokens=author_tokens,
                    strict_match=strict_match,
                    requested_text=query,
                    candidate_duration=duration,
                    expected_duration=expected_duration,
                    is_loop_video=is_loop_video,
                )
                if strict_match and raw_score < 0.45:
                    continue
                if not strict_match and raw_score <= 0.0:
                    continue
                # Slight preference for earlier JioSaavn relevance rank
                score = raw_score - (idx * 0.015)

                if score > best_score:
                    has_320 = str(mi.get("320kbps", "")).lower() == "true"
                    stream_url = cls._decrypt_saavn_url(enc, has_320)
                    thumb = (song.get("image") or "").replace("150x150", "500x500") or None
                    display_title = f"{title} — {artists}" if artists else (title or saavn_q)

                    best_score = score
                    best_track = Track(
                        title=display_title,
                        webpage_url=override_webpage_url or song.get("perma_url") or stream_url,
                        requester_id=requester_id,
                        requester_name=requester_name,
                        duration=duration,
                        thumbnail=thumb,
                        uploader=artists or mi.get("label") or "JioSaavn",
                        stream_url=stream_url,
                        http_headers={"User-Agent": BROWSER_USER_AGENT},
                        source="saavn",
                        stream_fetched_at=time.monotonic(),
                    )
            if best_track is not None and best_score >= 1.55:
                break

        if best_track is None:
            return [], -1.0
        return [best_track], best_score

    @classmethod
    def _saavn_search(
        cls,
        query: str,
        requester_id: int,
        requester_name: str,
        *,
        strict_match: bool = False,
        override_webpage_url: Optional[str] = None,
        author_hint: Optional[str] = None,
    ) -> list[Track]:
        """Search JioSaavn for full-length studio audio (320kbps/160kbps, ~0.2s)."""
        tracks, score = cls._saavn_search_scored(
            query,
            requester_id,
            requester_name,
            strict_match=strict_match,
            override_webpage_url=override_webpage_url,
            author_hint=author_hint,
        )
        if tracks:
            logger.info("Resolved via JioSaavn (score=%.2f): %s (%ss)", score, tracks[0].title, tracks[0].duration)
        return tracks

    @classmethod
    def _extract_youtube_once(
        cls,
        target: str,
        *,
        is_playlist: bool,
        max_playlist_items: int,
    ) -> Optional[dict]:
        """Single fast yt-dlp attempt (avoids 70s retry loops when cloud IP is blocked)."""
        if is_playlist:
            opts = {
                **YTDL_PLAYLIST_OPTIONS,
                "playlistend": max_playlist_items,
            }
        else:
            opts = {
                **YTDL_BASE_OPTIONS,
                "noplaylist": True,
            }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(target, download=False)
        except Exception as exc:
            err_lower = str(exc).lower()
            if any(
                marker in err_lower
                for marker in (
                    "failed to extract any player response",
                    "sign in to confirm",
                    "http error 403",
                )
            ):
                cls._yt_blocked_until = time.monotonic() + 1800
                logger.warning("YouTube appears IP-blocked on this host; caching fast path for 30m.")
            raise

    @classmethod
    async def search_tracks(
        cls,
        query: str,
        requester: discord.abc.User,
        max_playlist_items: int = 50,
    ) -> list[Track]:
        return await asyncio.to_thread(
            cls._search_tracks_sync, query, requester.id, requester.display_name, max_playlist_items
        )

    @classmethod
    def _info_to_tracks(
        cls,
        info: Optional[dict],
        *,
        is_url: bool,
        requester_id: int,
        requester_name: str,
        max_playlist_items: int,
        override_title: Optional[str] = None,
    ) -> list[Track]:
        if not info:
            return []

        entries = info.get("entries")
        if entries is not None:
            raw_items = [entry for entry in entries if entry]
            if not is_url:
                raw_items = raw_items[:1]
            else:
                raw_items = raw_items[:max_playlist_items]
        else:
            raw_items = [info]

        tracks: list[Track] = []
        for item in raw_items:
            webpage_url = item.get("webpage_url") or item.get("url")
            if not webpage_url:
                continue
            if not URL_REGEX.match(webpage_url):
                webpage_url = f"https://www.youtube.com/watch?v={webpage_url}"

            stream_url = item.get("url") if item.get("acodec") or item.get("vcodec") else None
            if stream_url and stream_url == webpage_url:
                stream_url = None

            thumbnail = item.get("thumbnail")
            if not thumbnail and item.get("thumbnails"):
                thumbnail = item["thumbnails"][-1].get("url")

            headers = dict(item.get("http_headers") or {})
            if "User-Agent" not in headers and "user-agent" not in {k.lower() for k in headers}:
                headers["User-Agent"] = BROWSER_USER_AGENT
            extractor_key = str(item.get("extractor_key") or item.get("ie_key") or "").lower()
            source = "soundcloud" if "soundcloud" in extractor_key or "soundcloud.com" in webpage_url.lower() else "youtube"
            tracks.append(
                Track(
                    title=override_title or item.get("title") or "Unknown Title",
                    webpage_url=webpage_url,
                    requester_id=requester_id,
                    requester_name=requester_name,
                    duration=item.get("duration"),
                    thumbnail=thumbnail,
                    uploader=item.get("uploader") or item.get("channel"),
                    stream_url=stream_url,
                    http_headers=headers,
                    source=source,
                    youtube_id=cls._extract_youtube_id(webpage_url) if source == "youtube" else None,
                    stream_fetched_at=time.monotonic() if stream_url else 0.0,
                )
            )
        return tracks

    @classmethod
    def _soundcloud_fallback_scored(
        cls,
        search_query: str,
        requester_id: int,
        requester_name: str,
        *,
        strict_match: bool = False,
        author_hint: Optional[str] = None,
        expected_duration: Optional[int] = None,
        is_loop_video: bool = False,
    ) -> tuple[list[Track], float]:
        """Fallback to SoundCloud across ranked candidates and return (tracks, best_score)."""
        search_queries, anchor_tokens, all_core_tokens, author_tokens = cls._build_search_candidates(
            search_query, author_hint=author_hint
        )
        opts = {
            "format": "bestaudio/best",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "nocheckcertificate": True,
            "geo_bypass": True,
            "ignoreerrors": True,
            "socket_timeout": 10,
            "retries": 1,
        }

        best_entry: Optional[dict] = None
        best_score = -1.0
        with yt_dlp.YoutubeDL(opts) as ydl:
            for sc_query in search_queries[:5]:
                logger.info("Falling back to SoundCloud search for: '%s'", sc_query)
                try:
                    info = ydl.extract_info(f"scsearch5:{sc_query}", download=False)
                except Exception as exc:
                    logger.warning("SoundCloud search failed for '%s': %s", sc_query, exc)
                    continue
                entries = [e for e in (info.get("entries") or []) if e] if info else []
                if not entries:
                    continue

                full_entries = [
                    e
                    for e in entries
                    if isinstance(e, dict)
                    and e.get("url")
                    and (e.get("duration") or 0) > 45
                    and "preview" not in (e.get("url") or "").lower()
                    and not e.get("drm")
                ]
                pool = full_entries if full_entries else [
                    e for e in entries if isinstance(e, dict) and e.get("url") and not e.get("drm")
                ]
                for entry in pool:
                    score = cls._score_candidate(
                        str(entry.get("title") or ""),
                        str(entry.get("uploader") or entry.get("channel") or ""),
                        anchor_tokens,
                        all_core_tokens,
                        author_tokens=author_tokens,
                        strict_match=strict_match,
                        requested_text=search_query,
                        candidate_duration=entry.get("duration"),
                        expected_duration=expected_duration,
                        is_loop_video=is_loop_video,
                    )
                    if strict_match and score < 0.45:
                        continue
                    if not strict_match and score <= 0.0:
                        continue
                    if score > best_score:
                        best_score = score
                        best_entry = entry
                if best_entry is not None and best_score >= 1.55:
                    break

        if best_entry is None:
            return [], -1.0

        tracks = cls._info_to_tracks(
            best_entry,
            is_url=False,
            requester_id=requester_id,
            requester_name=requester_name,
            max_playlist_items=1,
        )
        for t in tracks:
            t.source = "soundcloud"
        return tracks, best_score

    @classmethod
    def _soundcloud_fallback(
        cls,
        search_query: str,
        requester_id: int,
        requester_name: str,
        *,
        strict_match: bool = False,
        author_hint: Optional[str] = None,
    ) -> list[Track]:
        """Fallback to SoundCloud across ranked candidates, filtering out 30s Go+ previews."""
        tracks, score = cls._soundcloud_fallback_scored(
            search_query,
            requester_id,
            requester_name,
            strict_match=strict_match,
            author_hint=author_hint,
        )
        if tracks:
            logger.info("Resolved via SoundCloud (score=%.2f): %s", score, tracks[0].title)
        return tracks

    @classmethod
    def _fast_cloud_resolve(
        cls,
        query: str,
        is_url: bool,
        search_target: str,
        requester_id: int,
        requester_name: str,
    ) -> list[Track]:
        """Multi-layer cloud resolution: Invidious proxy (YT URLs) + best of JioSaavn/SoundCloud + Invidious search."""
        is_yt_url = is_url and any(h in search_target.lower() for h in ("youtube.com", "youtu.be"))
        video_id = cls._extract_youtube_id(search_target) if is_yt_url else None
        lookup_query = query
        override_url: Optional[str] = None
        author_hint: Optional[str] = None

        # For explicit YouTube URLs / Shorts, try direct InnerTube (VISIONOS/ANDROID_VR 1.65.10), then Invidious
        expected_duration: Optional[int] = None
        is_loop_video = False
        if is_yt_url and video_id:
            it_track, it_meta = cls._innertube_resolve_video(
                video_id,
                requester_id,
                requester_name,
                override_webpage_url=search_target,
            )
            if it_track:
                return [it_track]

            inv_track = cls._invidious_resolve_video(
                video_id,
                requester_id,
                requester_name,
                override_webpage_url=search_target,
            )
            if inv_track:
                return [inv_track]

            if it_meta and it_meta.get("title"):
                lookup_query = html.unescape(str(it_meta["title"]))
                author_hint = html.unescape(str(it_meta.get("author") or "")) or None
                len_raw = it_meta.get("lengthSeconds")
                if str(len_raw or "").isdigit():
                    expected_duration = int(len_raw)
            else:
                oembed = cls._fetch_youtube_oembed(search_target)
                if not oembed or not oembed.get("title"):
                    return []
                lookup_query = oembed["title"]
                author_hint = oembed.get("author_name")

            override_url = search_target
            is_loop_video = bool(LOOP_TITLE_REGEX.search(lookup_query))
            if is_loop_video:
                expected_duration = None
            elif not expected_duration:
                expected_duration = cls._fetch_youtube_duration(search_target)
                if expected_duration:
                    logger.info("Fetched YouTube duration for %s: %ss", video_id, expected_duration)

        # 1. JioSaavn 320kbps studio audio (instant, never bot-blocked)
        saavn_tracks: list[Track] = []
        saavn_score = -1.0
        try:
            saavn_tracks, saavn_score = cls._saavn_search_scored(
                lookup_query,
                requester_id,
                requester_name,
                strict_match=is_yt_url,
                override_webpage_url=override_url,
                author_hint=author_hint,
                expected_duration=expected_duration,
                is_loop_video=is_loop_video,
            )
            early_threshold = 1.30 if is_yt_url else 0.95
            if saavn_tracks and saavn_score >= early_threshold:
                logger.info(
                    "Resolved via JioSaavn (score=%.2f): %s (%ss)",
                    saavn_score,
                    saavn_tracks[0].title,
                    saavn_tracks[0].duration,
                )
                return saavn_tracks
        except Exception as saavn_exc:
            logger.warning("JioSaavn lookup failed for '%s': %s", lookup_query, saavn_exc)

        # 2. Check SoundCloud when JioSaavn missed or returned a weaker/derivative match
        sc_tracks: list[Track] = []
        sc_score = -1.0
        try:
            sc_tracks, sc_score = cls._soundcloud_fallback_scored(
                lookup_query,
                requester_id,
                requester_name,
                strict_match=is_yt_url,
                author_hint=author_hint,
                expected_duration=expected_duration,
                is_loop_video=is_loop_video,
            )
        except Exception as sc_exc:
            logger.warning("SoundCloud fallback failed for '%s': %s", lookup_query, sc_exc)

        if saavn_tracks and sc_tracks:
            if sc_score > saavn_score:
                logger.info(
                    "Resolved via SoundCloud (score=%.2f > JioSaavn %.2f): %s",
                    sc_score,
                    saavn_score,
                    sc_tracks[0].title,
                )
                return sc_tracks
            logger.info(
                "Resolved via JioSaavn (score=%.2f >= SoundCloud %.2f): %s (%ss)",
                saavn_score,
                sc_score,
                saavn_tracks[0].title,
                saavn_tracks[0].duration,
            )
            return saavn_tracks
        if saavn_tracks:
            logger.info(
                "Resolved via JioSaavn (score=%.2f): %s (%ss)",
                saavn_score,
                saavn_tracks[0].title,
                saavn_tracks[0].duration,
            )
            return saavn_tracks
        if sc_tracks:
            logger.info("Resolved via SoundCloud (score=%.2f): %s", sc_score, sc_tracks[0].title)
            return sc_tracks

        # 3. For text queries not found on JioSaavn/SoundCloud, search YouTube via Invidious proxy
        if not is_yt_url:
            inv_results = cls._invidious_search(lookup_query, requester_id, requester_name)
            if inv_results:
                return inv_results

        return []

    @classmethod
    def _search_tracks_sync(
        cls,
        query: str,
        requester_id: int,
        requester_name: str,
        max_playlist_items: int,
    ) -> list[Track]:
        cleaned = query.strip()
        is_url = cls._is_url(cleaned)
        is_playlist = False

        if is_url:
            search_target, is_playlist = cls._normalize_url(cleaned)
        else:
            search_target = f"ytsearch1:{cleaned}"

        is_yt_or_search = (not is_url) or any(
            h in search_target.lower() for h in ("youtube.com", "youtu.be")
        )

        # On Render cloud without YT cookies (or when YT IP is blocked), use cloud-safe multi-source stack
        tried_cloud = False
        if is_yt_or_search and cls._prefer_cloud_fast_path():
            tried_cloud = True
            if is_playlist:
                list_id = cls._extract_playlist_id(search_target)
                if list_id:
                    inv_pl = cls._invidious_resolve_playlist(
                        list_id, requester_id, requester_name, max_playlist_items
                    )
                    if inv_pl:
                        return inv_pl
            else:
                fast_tracks = cls._fast_cloud_resolve(
                    cleaned, is_url, search_target, requester_id, requester_name
                )
                if fast_tracks:
                    return fast_tracks

        # Direct yt-dlp extraction (local PC, non-YouTube URLs, cookies configured, or last-resort fallback)
        try:
            info = cls._extract_youtube_once(
                search_target,
                is_playlist=is_playlist,
                max_playlist_items=max_playlist_items,
            )
            tracks = cls._info_to_tracks(
                info,
                is_url=is_url,
                requester_id=requester_id,
                requester_name=requester_name,
                max_playlist_items=max_playlist_items,
            )
            if tracks:
                return tracks
        except Exception as primary_exc:
            logger.warning("Primary yt-dlp extraction failed for '%s': %s", search_target, primary_exc)
            if is_yt_or_search and not tried_cloud:
                if not is_playlist:
                    fallback_tracks = cls._fast_cloud_resolve(
                        cleaned, is_url, search_target, requester_id, requester_name
                    )
                    if fallback_tracks:
                        return fallback_tracks
                else:
                    list_id = cls._extract_playlist_id(search_target)
                    if list_id:
                        inv_pl = cls._invidious_resolve_playlist(
                            list_id, requester_id, requester_name, max_playlist_items
                        )
                        if inv_pl:
                            return inv_pl
            raise primary_exc

        return []

    @classmethod
    async def resolve_stream(cls, track: Track) -> Track:
        """Fetch a fresh playable audio stream URL right before starting playback."""
        if track.source == "saavn" and track.stream_url:
            return track
        if (
            track.source in ("invidious", "innertube")
            and track.stream_url
            and (time.monotonic() - track.stream_fetched_at) < 900
        ):
            return track
        return await asyncio.to_thread(cls._resolve_stream_sync, track)

    @classmethod
    def _apply_resolved_track(cls, target: Track, resolved: Track) -> Track:
        target.stream_url = resolved.stream_url
        target.http_headers = dict(resolved.http_headers or {"User-Agent": BROWSER_USER_AGENT})
        target.duration = resolved.duration or target.duration
        target.thumbnail = resolved.thumbnail or target.thumbnail
        target.uploader = resolved.uploader or target.uploader
        target.source = resolved.source
        target.stream_fetched_at = time.monotonic()
        return target

    @classmethod
    def _resolve_stream_sync(cls, track: Track) -> Track:
        if track.source == "saavn" and track.stream_url:
            return track

        if track.source in ("invidious", "innertube"):
            vid = track.youtube_id or cls._extract_youtube_id(track.webpage_url)
            if vid:
                it_resolved, _ = cls._innertube_resolve_video(
                    vid,
                    track.requester_id,
                    track.requester_name,
                    override_webpage_url=track.webpage_url,
                )
                if it_resolved and it_resolved.stream_url:
                    return cls._apply_resolved_track(track, it_resolved)
                resolved = cls._invidious_resolve_video(
                    vid,
                    track.requester_id,
                    track.requester_name,
                    override_webpage_url=track.webpage_url,
                )
                if resolved and resolved.stream_url:
                    return cls._apply_resolved_track(track, resolved)
            # Fall back to JioSaavn / SoundCloud by title if direct YouTube/Invidious fails mid-playlist
            for fn in (cls._saavn_search, cls._soundcloud_fallback):
                try:
                    alts = fn(
                        track.title,
                        track.requester_id,
                        track.requester_name,
                        strict_match=True,
                        author_hint=track.uploader,
                    )
                    if alts and alts[0].stream_url:
                        return cls._apply_resolved_track(track, alts[0])
                except Exception as exc:
                    logger.warning("Fallback stream resolve failed for '%s': %s", track.title, exc)

        if track.source == "youtube" and cls._prefer_cloud_fast_path():
            vid = track.youtube_id or cls._extract_youtube_id(track.webpage_url)
            if vid:
                it_resolved, _ = cls._innertube_resolve_video(
                    vid,
                    track.requester_id,
                    track.requester_name,
                    override_webpage_url=track.webpage_url,
                )
                if it_resolved and it_resolved.stream_url:
                    return cls._apply_resolved_track(track, it_resolved)
                resolved = cls._invidious_resolve_video(
                    vid,
                    track.requester_id,
                    track.requester_name,
                    override_webpage_url=track.webpage_url,
                )
                if resolved and resolved.stream_url:
                    return cls._apply_resolved_track(track, resolved)

        info = cls._extract_youtube_once(
            track.webpage_url,
            is_playlist=False,
            max_playlist_items=1,
        )
        if not info:
            raise RuntimeError(f"Could not extract stream for: {track.title}")

        if "entries" in info and info["entries"]:
            info = next((e for e in info["entries"] if e), None)
            if not info:
                raise RuntimeError(f"No playable stream found for: {track.title}")

        stream_url = info.get("url")
        if not stream_url:
            raise RuntimeError(f"No audio stream URL returned for: {track.title}")

        track.stream_url = stream_url
        track.title = info.get("title") or track.title
        track.duration = info.get("duration") or track.duration
        track.uploader = info.get("uploader") or info.get("channel") or track.uploader
        track.thumbnail = info.get("thumbnail") or track.thumbnail
        headers = dict(info.get("http_headers") or {})
        if "user-agent" not in {k.lower() for k in headers}:
            headers["User-Agent"] = BROWSER_USER_AGENT
        track.http_headers = headers
        track.stream_fetched_at = time.monotonic()
        return track


class MusicControlsView(discord.ui.View):
    """Interactive buttons attached to the Now Playing message."""

    def __init__(self, player: "GuildPlayer"):
        super().__init__(timeout=None)
        self.player = player
        self._sync_labels()

    def _sync_labels(self) -> None:
        vc = self.player.voice_client
        is_paused = bool(vc and vc.is_paused())
        self.pause_resume_btn.label = "Resume" if is_paused else "Pause"
        self.pause_resume_btn.emoji = "▶️" if is_paused else "⏸️"

        loop_labels = {
            "off": "Loop: Off",
            "song": "Loop: Song",
            "queue": "Loop: Queue",
        }
        self.loop_btn.label = loop_labels[self.player.loop_mode]
        self.loop_btn.style = (
            discord.ButtonStyle.success
            if self.player.loop_mode != "off"
            else discord.ButtonStyle.secondary
        )

    async def _validate_user_vc(self, interaction: discord.Interaction) -> bool:
        member = interaction.user
        vc = self.player.voice_client
        if not isinstance(member, discord.Member) or not member.voice or not member.voice.channel:
            await interaction.response.send_message(
                "Pehle voice channel join karo, phir buttons use kar sakte ho.",
                ephemeral=True,
            )
            return False
        if vc and vc.channel and member.voice.channel.id != vc.channel.id:
            await interaction.response.send_message(
                f"Tumhe {vc.channel.mention} voice channel mein hona chahiye.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Pause", emoji="⏸️", style=discord.ButtonStyle.primary)
    async def pause_resume_btn(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        if not await self._validate_user_vc(interaction):
            return
        vc = self.player.voice_client
        if not vc or (not vc.is_playing() and not vc.is_paused()):
            await interaction.response.send_message("Abhi koi song play nahi ho raha.", ephemeral=True)
            return
        if vc.is_paused():
            vc.resume()
            msg = "Resumed playback."
        else:
            vc.pause()
            msg = "Paused playback."
        self._sync_labels()
        await interaction.response.edit_message(view=self)
        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(label="Skip", emoji="⏭️", style=discord.ButtonStyle.secondary)
    async def skip_btn(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        if not await self._validate_user_vc(interaction):
            return
        vc = self.player.voice_client
        if not vc or (not vc.is_playing() and not vc.is_paused()):
            await interaction.response.send_message("Skip karne ke liye koi song nahi chal raha.", ephemeral=True)
            return
        self.player.skip_requested = True
        vc.stop()
        await interaction.response.send_message("Skipped to next track.", ephemeral=True)

    @discord.ui.button(label="Loop: Off", emoji="🔁", style=discord.ButtonStyle.secondary)
    async def loop_btn(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        if not await self._validate_user_vc(interaction):
            return
        cycle: dict[Literal["off", "song", "queue"], Literal["off", "song", "queue"]] = {
            "off": "song",
            "song": "queue",
            "queue": "off",
        }
        self.player.loop_mode = cycle[self.player.loop_mode]
        self._sync_labels()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Shuffle", emoji="🔀", style=discord.ButtonStyle.secondary)
    async def shuffle_btn(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        if not await self._validate_user_vc(interaction):
            return
        if len(self.player.queue) < 2:
            await interaction.response.send_message(
                "Shuffle karne ke liye queue mein kam se kam 2 songs chahiye.",
                ephemeral=True,
            )
            return
        self.player.shuffle()
        await interaction.response.send_message("Queue shuffled!", ephemeral=True)

    @discord.ui.button(label="Stop", emoji="⏹️", style=discord.ButtonStyle.danger)
    async def stop_btn(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        if not await self._validate_user_vc(interaction):
            return
        await interaction.response.send_message("Stopped music and cleared queue.", ephemeral=True)
        await self.player.stop_and_disconnect()


class GuildPlayer:
    """Manages audio playback, queue, loop mode, volume, and auto-disconnect per Discord server."""

    def __init__(self, bot: commands.Bot, guild: discord.Guild, config: BotConfig, ffmpeg_path: str):
        self.bot = bot
        self.guild = guild
        self.config = config
        self.ffmpeg_path = ffmpeg_path

        self.queue: Deque[Track] = deque()
        self.current: Optional[Track] = None
        self.text_channel: Optional[discord.abc.Messageable] = None
        self.loop_mode: Literal["off", "song", "queue"] = "off"
        self.volume: float = 0.75
        self.skip_requested: bool = False

        self._lock = asyncio.Lock()
        self._idle_task: Optional[asyncio.Task] = None
        self._now_playing_msg: Optional[discord.Message] = None

    @property
    def voice_client(self) -> Optional[discord.VoiceClient]:
        vc = self.guild.voice_client
        return vc if isinstance(vc, discord.VoiceClient) else None

    def shuffle(self) -> None:
        items = list(self.queue)
        random.shuffle(items)
        self.queue = deque(items)

    def _cancel_idle_timer(self) -> None:
        if self._idle_task and not self._idle_task.done():
            self._idle_task.cancel()
        self._idle_task = None

    def _start_idle_timer(self) -> None:
        self._cancel_idle_timer()

        async def _auto_disconnect() -> None:
            try:
                await asyncio.sleep(self.config.inactivity_timeout)
                vc = self.voice_client
                if vc and vc.is_connected() and not vc.is_playing() and not vc.is_paused():
                    await self.stop_and_disconnect(notify=True)
            except asyncio.CancelledError:
                pass

        self._idle_task = self.bot.loop.create_task(_auto_disconnect())

    async def _clear_old_controls(self) -> None:
        if self._now_playing_msg is not None:
            try:
                await self._now_playing_msg.edit(view=None)
            except discord.HTTPException:
                pass
            self._now_playing_msg = None

    def _bot_icon_url(self) -> Optional[str]:
        return self.bot.user.display_avatar.url if self.bot.user else None

    def build_now_playing_embed(self, track: Track) -> discord.Embed:
        embed = discord.Embed(
            title="Now Playing",
            description=f"**[{track.title}]({track.webpage_url})**",
            color=self.config.embed_color,
        )
        embed.add_field(name="Duration", value=track.duration_text, inline=True)
        embed.add_field(name="Volume", value=f"{int(self.volume * 100)}%", inline=True)
        embed.add_field(name="Loop", value=self.loop_mode.capitalize(), inline=True)
        if track.uploader:
            embed.add_field(name="Channel", value=track.uploader, inline=True)
        embed.add_field(name="Requested by", value=f"<@{track.requester_id}>", inline=True)
        embed.add_field(name="Up Next", value=f"{len(self.queue)} song(s)", inline=True)
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        embed.set_footer(text=self.config.bot_name, icon_url=self._bot_icon_url())
        return embed

    async def enqueue(self, tracks: list[Track], text_channel: discord.abc.Messageable) -> bool:
        """Add tracks to the queue and start playback immediately if idle. Returns True if playback started."""
        self.text_channel = text_channel
        self._cancel_idle_timer()
        self.queue.extend(tracks)

        vc = self.voice_client
        if vc and not vc.is_playing() and not vc.is_paused() and self.current is None:
            await self.play_next()
            return True
        return False

    async def play_next(self) -> None:
        async with self._lock:
            vc = self.voice_client
            if not vc or not vc.is_connected():
                self.current = None
                self.queue.clear()
                await self._clear_old_controls()
                return

            if vc.is_playing() or vc.is_paused():
                return

            finished_track = self.current
            was_skipped = self.skip_requested
            self.skip_requested = False

            if finished_track is not None and not was_skipped:
                if self.loop_mode == "song":
                    self.queue.appendleft(finished_track)
                elif self.loop_mode == "queue":
                    self.queue.append(finished_track)

            while self.queue:
                next_track = self.queue.popleft()
                try:
                    # Always refresh stream URL if missing or reused via loop
                    if not next_track.stream_url or next_track is finished_track:
                        await YTDLPExtractor.resolve_stream(next_track)

                    audio = discord.FFmpegPCMAudio(
                        next_track.stream_url,
                        executable=self.ffmpeg_path,
                        before_options=_build_ffmpeg_before_options(next_track.http_headers),
                        options=FFMPEG_OPTIONS,
                    )
                    source = discord.PCMVolumeTransformer(audio, volume=self.volume)
                    self.current = next_track

                    def _after_play(error: Optional[Exception]) -> None:
                        if error:
                            logger.error("Playback error in guild %s: %s", self.guild.id, error)
                        fut = asyncio.run_coroutine_threadsafe(self.play_next(), self.bot.loop)
                        try:
                            fut.result()
                        except Exception as cb_err:
                            logger.debug("After-play callback exception: %s", cb_err)

                    vc.play(source, after=_after_play)
                    self._cancel_idle_timer()

                    await self._clear_old_controls()
                    if self.text_channel:
                        embed = self.build_now_playing_embed(next_track)
                        view = MusicControlsView(self)
                        try:
                            self._now_playing_msg = await self.text_channel.send(
                                embed=embed, view=view
                            )
                        except discord.HTTPException:
                            pass
                    return
                except Exception as exc:
                    logger.exception("Failed to play '%s': %s", next_track.title, exc)
                    if self.text_channel:
                        try:
                            await self.text_channel.send(
                                f"Track skip kar diya kyunki stream load nahi ho payi: **{next_track.title}** (`{_format_user_error(exc)}`)"
                            )
                        except discord.HTTPException:
                            pass

            # Queue finished
            self.current = None
            await self._clear_old_controls()
            self._start_idle_timer()

    async def stop_and_disconnect(self, notify: bool = False) -> None:
        self._cancel_idle_timer()
        self.queue.clear()
        self.current = None
        self.loop_mode = "off"
        self.skip_requested = True

        vc = self.voice_client
        if vc:
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            if vc.is_connected():
                await vc.disconnect(force=False)

        await self._clear_old_controls()
        if notify and self.text_channel:
            try:
                await self.text_channel.send("Inactivity ki wajah se voice channel leave kar diya.")
            except discord.HTTPException:
                pass


class MusicCog(commands.Cog):
    def __init__(self, bot: commands.Bot, config: BotConfig):
        self.bot = bot
        self.config = config
        self.ffmpeg_path = get_ffmpeg_path()
        self.players: dict[int, GuildPlayer] = {}
        logger.info("Using FFmpeg executable: %s", self.ffmpeg_path)

    def get_player(self, guild: discord.Guild) -> GuildPlayer:
        player = self.players.get(guild.id)
        if player is None:
            player = GuildPlayer(self.bot, guild, self.config, self.ffmpeg_path)
            self.players[guild.id] = player
        return player

    async def _ensure_voice(self, ctx: commands.Context) -> Optional[discord.VoiceClient]:
        if not ctx.guild or not isinstance(ctx.author, discord.Member):
            await ctx.send("Ye command sirf Discord server ke andar kaam karti hai.")
            return None

        if not ctx.author.voice or not ctx.author.voice.channel:
            await ctx.send("Pehle kisi Voice Channel mein join karo, phir `/play` chalao!")
            return None

        target_channel = ctx.author.voice.channel
        vc = ctx.guild.voice_client

        if vc is None:
            perms = target_channel.permissions_for(ctx.guild.me)
            if not perms.connect or not perms.speak:
                await ctx.send(
                    f"Mujhe {target_channel.mention} mein **Connect** aur **Speak** permission chahiye."
                )
                return None
            for attempt in range(2):
                try:
                    return await target_channel.connect(self_deaf=True, timeout=20.0, reconnect=True)
                except (asyncio.TimeoutError, discord.ClientException) as exc:
                    stale = ctx.guild.voice_client
                    if stale:
                        try:
                            await stale.disconnect(force=True)
                        except Exception:
                            pass
                    if attempt == 0:
                        logger.warning(
                            "Voice connect attempt 1 failed in %s (%s); retrying...",
                            target_channel.id,
                            exc,
                        )
                        await asyncio.sleep(1.5)
                        continue
                    logger.warning("Voice connect failed after retry in %s: %s", target_channel.id, exc)
                    await ctx.send(
                        "Voice channel connect hone mein timeout ho gaya. 2 second baad dobara `/play` try karo!"
                    )
                    return None

        if vc.channel.id != target_channel.id:
            if vc.is_playing() or vc.is_paused():
                await ctx.send(
                    f"Main abhi {vc.channel.mention} mein play kar raha hoon. Wahan join karo ya pehle `/stop` karo."
                )
                return None
            await vc.move_to(target_channel)

        return vc

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        vc = member.guild.voice_client
        if not vc or not vc.channel:
            return

        # If the bot itself was disconnected manually by an admin
        if member.id == self.bot.user.id and after.channel is None:
            player = self.players.get(member.guild.id)
            if player:
                player.queue.clear()
                player.current = None
                player._cancel_idle_timer()
                await player._clear_old_controls()
            return

        # Auto-leave if no human listeners remain in the bot's channel
        if before.channel == vc.channel and after.channel != vc.channel:
            humans = [m for m in vc.channel.members if not m.bot]
            if not humans:
                player = self.get_player(member.guild)
                await player.stop_and_disconnect()

    @commands.hybrid_command(
        name="play",
        aliases=["p"],
        description="Song name ya YouTube link se music play karo",
    )
    @app_commands.describe(query="Song ka naam ya YouTube link")
    async def play(self, ctx: commands.Context, *, query: str) -> None:
        await ctx.defer()
        vc = await self._ensure_voice(ctx)
        if not vc or not ctx.guild:
            return

        player = self.get_player(ctx.guild)
        try:
            tracks = await YTDLPExtractor.search_tracks(
                query,
                ctx.author,
                max_playlist_items=self.config.max_playlist_items,
            )
        except Exception as exc:
            logger.exception("yt-dlp search failed for query '%s': %s", query, exc)
            await ctx.send(f"Song search/load karte waqt error aa gaya: `{_format_user_error(exc)}`")
            return

        if not tracks:
            await ctx.send(f"Koi matching song nahi mila for: `{query}`")
            return

        started_now = await player.enqueue(tracks, ctx.channel)

        if len(tracks) == 1:
            track = tracks[0]
            if started_now:
                await ctx.send(f"Playing: **{track.title}** (`{track.duration_text}`)")
            else:
                embed = discord.Embed(
                    title="Added to Queue",
                    description=f"**[{track.title}]({track.webpage_url})**",
                    color=self.config.embed_color,
                )
                embed.add_field(name="Duration", value=track.duration_text, inline=True)
                embed.add_field(name="Position", value=f"#{len(player.queue)}", inline=True)
                embed.add_field(name="Requested by", value=ctx.author.mention, inline=True)
                if track.thumbnail:
                    embed.set_thumbnail(url=track.thumbnail)
                bot_icon = self.bot.user.display_avatar.url if self.bot.user else None
                embed.set_footer(text=self.config.bot_name, icon_url=bot_icon)
                await ctx.send(embed=embed)
        else:
            await ctx.send(
                f"Playlist se **{len(tracks)} songs** queue mein add ho gaye! (Max limit: {self.config.max_playlist_items})"
            )

    @commands.hybrid_command(name="pause", description="Current song ko pause karo")
    async def pause(self, ctx: commands.Context) -> None:
        vc = ctx.guild.voice_client if ctx.guild else None
        if not vc or not vc.is_playing():
            await ctx.send("Abhi koi song play nahi ho raha.")
            return
        vc.pause()
        await ctx.send("Paused! `/resume` se dobara chala sakte ho.")

    @commands.hybrid_command(name="resume", aliases=["r"], description="Paused song ko resume karo")
    async def resume(self, ctx: commands.Context) -> None:
        vc = ctx.guild.voice_client if ctx.guild else None
        if not vc or not vc.is_paused():
            await ctx.send("Koi song paused nahi hai.")
            return
        vc.resume()
        await ctx.send("Resumed playback!")

    @commands.hybrid_command(name="skip", aliases=["s", "next"], description="Current song skip karo")
    async def skip(self, ctx: commands.Context) -> None:
        if not ctx.guild:
            return
        vc = ctx.guild.voice_client
        if not vc or (not vc.is_playing() and not vc.is_paused()):
            await ctx.send("Skip karne ke liye koi song nahi chal raha.")
            return
        player = self.get_player(ctx.guild)
        skipped_title = player.current.title if player.current else "current track"
        player.skip_requested = True
        vc.stop()
        await ctx.send(f"Skipped: **{skipped_title}**")

    @commands.hybrid_command(name="stop", description="Music band karo aur queue clear karo")
    async def stop(self, ctx: commands.Context) -> None:
        if not ctx.guild:
            return
        player = self.get_player(ctx.guild)
        await player.stop_and_disconnect()
        await ctx.send("Music stopped aur queue clear ho gayi.")

    @commands.hybrid_command(name="queue", aliases=["q"], description="Current queue dekho")
    async def queue(self, ctx: commands.Context) -> None:
        if not ctx.guild:
            return
        player = self.get_player(ctx.guild)
        if not player.current and not player.queue:
            await ctx.send("Queue abhi khaali hai. `/play <song>` se song chalao!")
            return

        lines: list[str] = []
        if player.current:
            lines.append(
                f"**Now Playing:** [{player.current.title}]({player.current.webpage_url}) "
                f"(`{player.current.duration_text}`)\n"
            )

        if player.queue:
            preview = list(player.queue)[:15]
            lines.append("**Up Next:**")
            for idx, track in enumerate(preview, start=1):
                lines.append(
                    f"`{idx}.` [{track.title}]({track.webpage_url}) (`{track.duration_text}`)"
                )
            remaining = len(player.queue) - len(preview)
            if remaining > 0:
                lines.append(f"... aur **{remaining}** more song(s)")
        else:
            lines.append("*Queue mein aur koi song nahi hai.*")

        bot_icon = self.bot.user.display_avatar.url if self.bot.user else None
        embed = discord.Embed(
            title=f"{self.config.bot_name} — Queue",
            description="\n".join(lines),
            color=self.config.embed_color,
        )
        if bot_icon:
            embed.set_thumbnail(url=bot_icon)
        embed.set_footer(
            text=f"Loop: {player.loop_mode.capitalize()} | Volume: {int(player.volume * 100)}%",
            icon_url=bot_icon,
        )
        await ctx.send(embed=embed)

    @commands.hybrid_command(
        name="nowplaying",
        aliases=["np"],
        description="Abhi kaunsa song chal raha hai dekho",
    )
    async def nowplaying(self, ctx: commands.Context) -> None:
        if not ctx.guild:
            return
        player = self.get_player(ctx.guild)
        if not player.current:
            await ctx.send("Abhi koi song nahi chal raha.")
            return
        await ctx.send(
            embed=player.build_now_playing_embed(player.current),
            view=MusicControlsView(player),
        )

    @commands.hybrid_command(
        name="loop",
        description="Loop mode set karo (off / song / queue)",
    )
    @app_commands.describe(mode="Loop mode chuno: off, song, ya queue")
    async def loop(
        self,
        ctx: commands.Context,
        mode: Optional[Literal["off", "song", "queue"]] = None,
    ) -> None:
        if not ctx.guild:
            return
        player = self.get_player(ctx.guild)
        if mode is None:
            cycle: dict[Literal["off", "song", "queue"], Literal["off", "song", "queue"]] = {
                "off": "song",
                "song": "queue",
                "queue": "off",
            }
            player.loop_mode = cycle[player.loop_mode]
        else:
            player.loop_mode = mode
        await ctx.send(f"Loop mode set to: **{player.loop_mode.capitalize()}**")

    @commands.hybrid_command(name="shuffle", description="Queue ke songs shuffle karo")
    async def shuffle(self, ctx: commands.Context) -> None:
        if not ctx.guild:
            return
        player = self.get_player(ctx.guild)
        if len(player.queue) < 2:
            await ctx.send("Shuffle karne ke liye queue mein kam se kam 2 songs chahiye.")
            return
        player.shuffle()
        await ctx.send(f"Queue mein **{len(player.queue)} songs** shuffle ho gaye!")

    @commands.hybrid_command(
        name="remove",
        aliases=["rm"],
        description="Queue se kisi number ka song hatao",
    )
    @app_commands.describe(position="Queue list mein song ka number (1 se start)")
    async def remove(self, ctx: commands.Context, position: int) -> None:
        if not ctx.guild:
            return
        player = self.get_player(ctx.guild)
        if position < 1 or position > len(player.queue):
            await ctx.send(f"Valid position daalo (`1` se `{len(player.queue)}` ke beech).")
            return
        items = list(player.queue)
        removed = items.pop(position - 1)
        player.queue = deque(items)
        await ctx.send(f"Queue se remove kar diya: **{removed.title}**")

    @commands.hybrid_command(name="clear", description="Upcoming queue ko khaali karo")
    async def clear(self, ctx: commands.Context) -> None:
        if not ctx.guild:
            return
        player = self.get_player(ctx.guild)
        count = len(player.queue)
        player.queue.clear()
        await ctx.send(f"Queue se **{count} song(s)** clear kar diye.")

    @commands.hybrid_command(
        name="volume",
        aliases=["vol"],
        description="Volume set karo (1 se 150 percent)",
    )
    @app_commands.describe(level="Volume percentage (1 - 150)")
    async def volume(self, ctx: commands.Context, level: int) -> None:
        if not ctx.guild:
            return
        if level < 1 or level > 150:
            await ctx.send("Volume `1` se `150` ke beech rakho.")
            return
        player = self.get_player(ctx.guild)
        player.volume = level / 100.0
        vc = player.voice_client
        if vc and isinstance(vc.source, discord.PCMVolumeTransformer):
            vc.source.volume = player.volume
        await ctx.send(f"Volume set to **{level}%**")

    @commands.hybrid_command(name="join", description="Bot ko apne voice channel mein bulao")
    async def join(self, ctx: commands.Context) -> None:
        vc = await self._ensure_voice(ctx)
        if vc and vc.channel:
            await ctx.send(f"Joined {vc.channel.mention}!")

    @commands.hybrid_command(
        name="leave",
        aliases=["dc", "disconnect"],
        description="Bot ko voice channel se disconnect karo",
    )
    async def leave(self, ctx: commands.Context) -> None:
        if not ctx.guild:
            return
        vc = ctx.guild.voice_client
        if not vc or not vc.is_connected():
            await ctx.send("Main abhi kisi voice channel mein nahi hoon.")
            return
        player = self.get_player(ctx.guild)
        await player.stop_and_disconnect()
        await ctx.send("Disconnected from voice channel.")

    @commands.hybrid_command(name="help", description="Saare music commands ki list dekho")
    async def help_cmd(self, ctx: commands.Context) -> None:
        p = self.config.command_prefix
        embed = discord.Embed(
            title=f"{self.config.bot_name} — Commands",
            description=(
                f"Tum **slash commands** (`/play`) ya **prefix commands** (`{p}play`) dono use kar sakte ho."
            ),
            color=self.config.embed_color,
        )
        embed.add_field(
            name="Playback",
            value=(
                f"`/play <song ya YouTube link>` (`{p}p`) — Song play ya queue karo\n"
                f"`/pause` — Pause karo\n"
                f"`/resume` (`{p}r`) — Resume karo\n"
                f"`/skip` (`{p}s`) — Next song pe jao\n"
                f"`/stop` — Band karke VC leave karo\n"
                f"`/nowplaying` (`{p}np`) — Current song dekho"
            ),
            inline=False,
        )
        embed.add_field(
            name="Queue & Controls",
            value=(
                f"`/queue` (`{p}q`) — Queue list dekho\n"
                f"`/loop [off|song|queue]` — Loop toggle karo\n"
                f"`/shuffle` — Queue shuffle karo\n"
                f"`/remove <number>` (`{p}rm`) — Song queue se hatao\n"
                f"`/clear` — Queue clear karo\n"
                f"`/volume <1-150>` (`{p}vol`) — Volume badlo\n"
                f"`/join` / `/leave` (`{p}dc`) — VC join ya leave karo"
            ),
            inline=False,
        )
        bot_icon = self.bot.user.display_avatar.url if self.bot.user else None
        embed.set_footer(text=self.config.bot_name, icon_url=bot_icon)
        if bot_icon:
            embed.set_thumbnail(url=bot_icon)
        await ctx.send(embed=embed)


async def setup(bot: commands.Bot, config: BotConfig) -> None:
    await bot.add_cog(MusicCog(bot, config))
