from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
import structlog

from config import COOKIES_PATH, DATA_DIR, MEDIA_DEGRADED_THRESHOLD, MEDIA_DEGRADED_WINDOW
from services.settings_store import get_settings

logger = structlog.get_logger(__name__)

TEMP_BASE = Path(tempfile.gettempdir()) / "vk_scheduler"
TEMP_BASE.mkdir(parents=True, exist_ok=True)

LOCAL_UPLOAD_DIR = DATA_DIR / "uploads"

TWITTER_DOMAINS = {"twitter.com", "x.com", "t.co"}
TIKTOK_DOMAINS = {"tiktok.com", "vm.tiktok.com"}
# Ссылка на твит: x.com / twitter.com и зеркала fxTwitter, VXTwitter, FixUpX
X_LINK_PATTERN = re.compile(
    r"https?://(?:www\.|mobile\.)?(?:x\.com|twitter\.com|fxtwitter\.com|vxtwitter\.com|fixupx\.com)/"
    r"([a-zA-Z0-9_]+)/status/(\d+)(?:/(?:photo|video)/\d+)?(?:\?[^\s]*)?",
    re.IGNORECASE,
)
# В отображаемом имени автора отрезаем «хвосты» после 🔜 / ▶ (включая ▶︎ и ▶️)
NAME_CUTOFF_PATTERN = re.compile(r"(?:🔜|▶).*$", re.DOTALL)
TWITTER_API_UA = (
    "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Mobile Safari/537.36"
)
FX_API_BASE = "https://api.fxtwitter.com"
VX_API_BASE = "https://api.vxtwitter.com"
TWITTER_API_TIMEOUT = 15      # секунд на один запрос к fx/vx-API
TWITTER_API_RETRIES = 3
TWITTER_API_RETRY_DELAYS = [1, 4]   # паузы после 1-й и 2-й попыток
TWITTER_PAUSE_SECONDS = 1      # пауза между twitter-ссылками (было 3)
_twitter_lock = asyncio.Lock()

_error_counts: dict[str, list[float]] = {}
DEGRADED_THRESHOLD = MEDIA_DEGRADED_THRESHOLD
DEGRADED_WINDOW = MEDIA_DEGRADED_WINDOW


def _domain_from_url(url: str) -> str:
    host = urlparse(url).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return host


class UnsafeUrlError(Exception):
    """URL запрещён к запросу: не http/https либо хост указывает на локальную/приватную сеть."""


async def _assert_public_http_url(url: str) -> None:
    """SSRF-защита: только http/https, хост обязан резолвиться в публичный адрес."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeUrlError(f"поддерживаются только http/https (получено: {parsed.scheme or 'пусто'})")
    host = parsed.hostname
    if not host:
        raise UnsafeUrlError("URL без хоста")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise UnsafeUrlError("некорректный порт")

    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise UnsafeUrlError(f"не удалось разрешить хост {host}: {exc}")

    for info in infos or []:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            raise UnsafeUrlError(f"хост {host} указывает на запрещённый адрес {ip}")


def _resolve_local_upload(url: str) -> Optional[Path]:
    """Локальный файл, загруженный через /api/upload/media, берём напрямую с диска
    вместо HTTP-запроса бэкенда к самому себе."""
    name = urlparse(url).path.rsplit("/", 1)[-1]
    if not name or "/" in name or "\\" in name or ".." in name:
        return None
    candidate = LOCAL_UPLOAD_DIR / name
    try:
        if candidate.is_file() and candidate.resolve().is_relative_to(LOCAL_UPLOAD_DIR.resolve()):
            return candidate
    except OSError:
        return None
    return None


def _record_error(domain: str) -> None:
    now = time.time()
    if domain not in _error_counts:
        _error_counts[domain] = []
    _error_counts[domain].append(now)
    _error_counts[domain] = [t for t in _error_counts[domain] if now - t < DEGRADED_WINDOW]


def get_degraded_parsers() -> list[dict[str, Any]]:
    now = time.time()
    result = []
    for domain, timestamps in _error_counts.items():
        recent = [t for t in timestamps if now - t < DEGRADED_WINDOW]
        if len(recent) >= DEGRADED_THRESHOLD:
            result.append({
                "domain": domain,
                "error_count": len(recent),
                "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(min(recent))),
            })
    return result


def is_degraded() -> bool:
    return len(get_degraded_parsers()) > 0


def reset_error_counts() -> None:
    _error_counts.clear()


@dataclass
class MediaItem:
    id: str
    type: str
    thumbnail_url: Optional[str] = None
    original_url: Optional[str] = None
    source_url: Optional[str] = None
    selected: bool = True
    source_tool: str = "yt-dlp"
    # Метаданные твита (заполняет Twitter-ветка extract_media) — для подписи поста
    source_type: Optional[str] = None
    source_author_name: Optional[str] = None
    source_screen_name: Optional[str] = None
    source_post_url: Optional[str] = None
    # Варианты того же видео по убыванию bitrate — запас при превышении лимита 50 МБ
    variants: list[str] = field(default_factory=list)


@dataclass
class ExtractResult:
    source_url: str
    media_items: list[MediaItem] = field(default_factory=list)
    error: Optional[str] = None
    already_used: bool = False


def _cookies_args() -> list[str]:
    if COOKIES_PATH.exists() and COOKIES_PATH.stat().st_size > 0:
        return ["--cookies", str(COOKIES_PATH)]
    return []


async def _run_process(cmd: list[str], timeout: int) -> tuple[str, str, int]:
    proc = None
    try:
        proc = await asyncio.wait_for(
            asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            ),
            timeout=5,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return stdout.decode("utf-8", errors="replace"), stderr.decode("utf-8", errors="replace"), proc.returncode
    except asyncio.TimeoutError:
        if proc is not None:
            _kill_process_tree(proc)
        raise TimeoutError(f"Process timed out after {timeout}s")


def _kill_process_tree(proc) -> None:
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _parse_ytdlp_json(raw: str) -> list[dict[str, Any]]:
    entries = []
    for line in raw.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries


def _media_from_ytdlp(entries: list[dict[str, Any]], url: str) -> list[MediaItem]:
    items = []
    for i, entry in enumerate(entries):
        item_id = f"yt_{i}_{hash(url) & 0xFFFFFF:06x}"

        if entry.get("duration") and entry.get("duration", 0) > 0:
            thumbnail = entry.get("thumbnail") or ""
            formats = entry.get("formats", [])
            best_url = ""
            for fmt in formats:
                if fmt.get("vcodec", "none") != "none" and fmt.get("height", 0) and fmt["height"] <= 1080:
                    best_url = fmt.get("url", "")
                    break
            if not best_url:
                for fmt in reversed(formats):
                    if fmt.get("url"):
                        best_url = fmt["url"]
                        break
            items.append(MediaItem(
                id=item_id,
                type="video",
                thumbnail_url=thumbnail,
                original_url=entry.get("webpage_url") or url,
                source_url=entry.get("webpage_url") or url,
                selected=True,
                source_tool="yt-dlp",
            ))
        else:
            url_val = entry.get("webpage_url") or entry.get("url") or url
            thumbnail = entry.get("thumbnail") or url_val
            items.append(MediaItem(
                id=item_id,
                type="photo",
                thumbnail_url=thumbnail,
                original_url=url_val,
                source_url=url_val,
                selected=True,
                source_tool="yt-dlp",
            ))

    if not items:
        thumbnail = entries[0].get("thumbnail", "") if entries else ""
        url_val = entries[0].get("webpage_url") or entries[0].get("url", "") or url
        items.append(MediaItem(
            id=f"yt_0_{hash(url) & 0xFFFFFF:06x}",
            type="photo",
            thumbnail_url=thumbnail or url_val,
            original_url=url_val,
            selected=True,
            source_tool="yt-dlp",
        ))

    return items


def _media_from_gallerydl(entries: list[Any], url: str) -> list[MediaItem]:
    items = []
    for i, entry in enumerate(entries):
        item_id = f"gdl_{i}_{hash(url) & 0xFFFFFF:06x}"
        file_url = ""

        if isinstance(entry, (list, tuple)):
            if len(entry) >= 3 and entry[0] == 3:
                file_url = entry[1] if isinstance(entry[1], str) else ""
            elif len(entry) >= 2 and isinstance(entry[1], dict):
                file_url = entry[1].get("url", "")
                if not file_url and isinstance(entry[0], str):
                    file_url = entry[0]
        elif isinstance(entry, dict):
            file_url = entry.get("url", "") or entry.get("image_url", "")

        if file_url:
            ext = file_url.lower().split("?")[0]
            is_video = any(ext.endswith(e) for e in (".mp4", ".mov", ".webm", ".m3u8"))
            items.append(MediaItem(
                id=item_id,
                type="video" if is_video else "photo",
                thumbnail_url=file_url,
                original_url=file_url,
                source_url=url,
                selected=True,
                source_tool="gallery-dl",
            ))

    return items


async def _extract_ytdlp(url: str, timeout: int) -> tuple[list[dict[str, Any]], bool]:
    cmd = [sys.executable, "-m", "yt_dlp", "--dump-json", "--no-download", "--flat-playlist"] + _cookies_args() + [url]
    logger.info("extract.ytdlp.start", url=url)
    stdout, stderr, rc = await _run_process(cmd, timeout)

    if rc != 0:
        error_text = stderr.lower()
        if "unsupported" in error_text or "extractorerror" in error_text or "no suitable" in error_text:
            raise UnsupportedByTool("yt-dlp", url, stderr)
        raise RuntimeError(f"yt-dlp failed (rc={rc}): {stderr[:500]}")

    return _parse_ytdlp_json(stdout), True


async def _extract_gallerydl(url: str, timeout: int) -> list[Any]:
    cmd = [sys.executable, "-m", "gallery_dl", "--dump-json"] + _cookies_args() + [url]
    logger.info("extract.gallerydl.start", url=url)
    stdout, stderr, rc = await _run_process(cmd, timeout)

    if rc != 0:
        raise RuntimeError(f"gallery-dl failed (rc={rc}): {stderr[:500]}")

    try:
        data = json.loads(stdout)
        if isinstance(data, list):
            return data
        return [data]
    except json.JSONDecodeError:
        entries = []
        for line in stdout.strip().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return entries


async def _try_direct_link(url: str, timeout: int) -> list[MediaItem]:
    logger.info("extract.direct_link", url=url)
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            resp = await client.head(url)
            content_type = resp.headers.get("content-type", "")

            if resp.status_code >= 400:
                resp = await client.get(url, follow_redirects=True)
                content_type = resp.headers.get("content-type", "")

            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}")

            if "image" in content_type or "video" in content_type:
                media_type = "video" if "video" in content_type else "photo"
                return [MediaItem(
                    id=f"direct_{hash(url) & 0xFFFFFF:06x}",
                    type=media_type,
                    thumbnail_url=url,
                    original_url=url,
                    selected=True,
                    source_tool="httpx",
                )]
            else:
                raise RuntimeError(f"Not a media file (content-type: {content_type})")

    except Exception as exc:
        raise RuntimeError(f"Direct link failed: {exc}") from exc


class UnsupportedByTool(Exception):
    def __init__(self, tool: str, url: str, detail: str = ""):
        self.tool = tool
        self.url = url
        self.detail = detail
        super().__init__(f"{tool} does not support {url}")


class TwitterApiError(Exception):
    """fx/vx-API не дал данных твита: сетевая ошибка, таймаут, антибот-защита, твит недоступен или без медиа."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def match_twitter_status(url: str) -> Optional[tuple[str, str]]:
    """(username, tweet_id) для ссылки на твит — x.com, twitter.com и зеркала; иначе None."""
    matched = X_LINK_PATTERN.search(url or "")
    if not matched:
        return None
    return matched.group(1), matched.group(2)


def canonical_tweet_url(url: str) -> Optional[str]:
    """Канонический https://x.com/{username}/status/{id} для ссылки на твит, иначе None."""
    matched = match_twitter_status(url)
    if not matched:
        return None
    return f"https://x.com/{matched[0]}/status/{matched[1]}"


def tweet_url_from_sources(urls: list[str]) -> Optional[str]:
    """URL первого твита среди источников поста — по нему подпись в TG ведёт на сам пост."""
    for url in urls or []:
        canonical = canonical_tweet_url(str(url))
        if canonical:
            return canonical
    return None


def _clean_author_name(name: Any, fallback: str) -> str:
    cleaned = NAME_CUTOFF_PATTERN.sub("", str(name or "")).strip()
    return cleaned if cleaned else str(fallback).strip()


def _parse_fx_tweet(data: dict[str, Any], username: str, tweet_id: str) -> Optional[dict[str, Any]]:
    """Ответ fx-API: tweet.author.{screen_name,name}, tweet.media.all (запас: photos + videos)."""
    tweet = data.get("tweet")
    if not isinstance(tweet, dict):
        return None
    author = tweet.get("author") or {}
    media_obj = tweet.get("media") or {}
    raw_items = media_obj.get("all") or []
    if not raw_items:
        raw_items = list(media_obj.get("photos") or []) + list(media_obj.get("videos") or [])
    return _build_tweet_data(
        raw_items, author.get("name"),
        str(author.get("screen_name") or username).strip(), tweet_id,
        photo_types=("photo", "image"),
    )


def _parse_vx_tweet(data: dict[str, Any], username: str, tweet_id: str) -> Optional[dict[str, Any]]:
    """Ответ vx-API: user_screen_name, user_name, media_extended[] (type: image|photo|video|gif)."""
    return _build_tweet_data(
        data.get("media_extended") or [], data.get("user_name"),
        str(data.get("user_screen_name") or username).strip(), tweet_id,
        photo_types=("image", "photo"),
    )


def _variant_is_mp4(v: dict[str, Any]) -> bool:
    """Вариант видео годится только mp4: HLS-плейлист (.m3u8) — текст, скачивать его нельзя."""
    content_type = str(v.get("content_type") or "")
    if content_type:
        return content_type == "video/mp4"
    return urlparse(str(v.get("url"))).path.lower().endswith(".mp4")


def _build_tweet_data(
    raw_items: Any, author_name_raw: Any, screen_name: str, tweet_id: str, photo_types: tuple[str, ...],
) -> Optional[dict[str, Any]]:
    if not screen_name:
        return None
    media: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for item in raw_items or []:
        if not isinstance(item, dict):
            continue
        m_type = str(item.get("type") or "").lower()
        m_url = str(item.get("url") or "")
        if not m_url or m_url in seen_urls:
            continue
        seen_urls.add(m_url)
        entry = {
            "url": m_url,
            "thumbnail_url": str(item.get("thumbnail_url") or ""),
            "variants": [],
        }
        if m_type in photo_types:
            entry["type"] = "photo"
        elif m_type in ("video", "gif"):
            entry["type"] = "video"   # gif отдаётся как mp4
            entry["variants"] = [
                str(v.get("url")) for v in sorted(
                    (v for v in (item.get("variants") or [])
                     if isinstance(v, dict) and v.get("url") and _variant_is_mp4(v)),
                    key=lambda v: v.get("bitrate") or 0, reverse=True,
                )
            ]
        else:
            continue
        media.append(entry)

    if not media:
        return None
    return {
        "author_name": _clean_author_name(author_name_raw, screen_name),
        "screen_name": screen_name,
        "post_url": f"https://x.com/{screen_name}/status/{tweet_id}",
        "media": media,
    }


def _twimg_thumbnail(url: str) -> str:
    """Для превью вместо оригинала берём средний размер CDN Twitter."""
    return url.replace("name=orig", "name=medium") if "name=orig" in url else url


def _twitter_media_items(tweet: dict[str, Any], tweet_id: str) -> list[MediaItem]:
    items: list[MediaItem] = []
    for i, m in enumerate(tweet["media"]):
        is_video = m["type"] == "video"
        url = m["url"]
        thumbnail = m.get("thumbnail_url") or ""
        if not is_video:
            if "format=webp" in url:
                url = url.replace("format=webp", "format=jpg")
            thumbnail = thumbnail or _twimg_thumbnail(url)
        items.append(MediaItem(
            id=f"tw_{tweet_id}_{i}",
            type="video" if is_video else "photo",
            thumbnail_url=thumbnail or url,
            original_url=url,
            source_url=tweet["post_url"],
            selected=True,
            source_tool="httpx",
            source_type="twitter",
            source_author_name=tweet["author_name"],
            source_screen_name=tweet["screen_name"],
            source_post_url=tweet["post_url"],
            variants=list(m.get("variants") or []),
        ))
    return items


def _domain_degraded(domain: str) -> bool:
    now = time.time()
    recent = [t for t in _error_counts.get(domain, []) if now - t < DEGRADED_WINDOW]
    return len(recent) >= DEGRADED_THRESHOLD


async def _twitter_api_get(url: str) -> dict[str, Any]:
    """JSON из fx/vx-API: браузерный UA, до TWITTER_API_RETRIES попыток с паузами.
    Если домен уже в degraded-окне — одна попытка, чтобы пачка ссылок не висела на ретраях.
    Ошибки транспорта, 5xx, 429, 403 и не-JSON пишутся в окно degraded; 403, не-JSON и прочие 4xx
    (404 — твит недоступен) не повторяются — такие ответы повторами не обходятся."""
    await _assert_public_http_url(url)
    domain = _domain_from_url(url)
    attempts = 1 if _domain_degraded(domain) else TWITTER_API_RETRIES
    last_error = "нет ответа"

    for attempt in range(attempts):
        status: Optional[int] = None
        bad_body = False
        try:
            async with httpx.AsyncClient(
                timeout=TWITTER_API_TIMEOUT,
                follow_redirects=True,
                headers={"User-Agent": TWITTER_API_UA, "Accept": "application/json"},
            ) as client:
                resp = await client.get(url)
            status = resp.status_code
            if status == 200:
                try:
                    data = resp.json()
                except ValueError:
                    # не-JSON — например, страница Cloudflare «Just a moment...» или HTML vx-API
                    last_error = "не-JSON ответ (антибот-защита или твит недоступен)"
                    bad_body = True
                else:
                    if isinstance(data, dict):
                        logger.info("extract.twitter_api_ok", api=domain, attempt=attempt + 1)
                        return data
                    last_error = "неожиданный формат JSON"
                    bad_body = True
            else:
                last_error = f"HTTP {status}"
        except (httpx.TimeoutException, httpx.HTTPError) as exc:
            last_error = type(exc).__name__[:100]

        if status is None or status >= 500 or status == 429:
            _record_error(domain)
        elif status == 403 or bad_body:
            # Cloudflare-challenge и HTML вместо JSON повторами не обходятся —
            # пишем в degraded и сразу выходим
            _record_error(domain)
            break
        elif 400 <= status < 500:
            break  # повторять бессмысленно

        if attempt < attempts - 1:
            await asyncio.sleep(TWITTER_API_RETRY_DELAYS[min(attempt, len(TWITTER_API_RETRY_DELAYS) - 1)])

    logger.warning("extract.twitter_api_error", api=domain, url=url[:100], error=last_error)
    raise TwitterApiError(last_error)


async def _fetch_tweet_data(username: str, tweet_id: str) -> dict[str, Any]:
    """Данные твита: fx-API, при неудаче — vx-API.
    Возвращает {author_name, screen_name, post_url, media: [{type, url, thumbnail_url, variants}]};
    если ни один источник не дал медиа — TwitterApiError с причинами по обоим."""
    reasons: list[str] = []
    for api_name, base, parse in (
        ("fx", FX_API_BASE, _parse_fx_tweet),
        ("vx", VX_API_BASE, _parse_vx_tweet),
    ):
        try:
            data = await _twitter_api_get(f"{base}/{username}/status/{tweet_id}")
        except (TwitterApiError, UnsafeUrlError) as exc:
            reasons.append(f"{api_name}: {exc}")
            continue
        tweet = parse(data, username, tweet_id)
        if tweet:
            return tweet
        reasons.append(f"{api_name}: твит без медиа")
    raise TwitterApiError("Не удалось извлечь медиа из твита (" + "; ".join(reasons) + ")")


async def _extract_twitter_api(url: str, matched: tuple[str, str]) -> list[MediaItem]:
    username, tweet_id = matched
    tweet = await _fetch_tweet_data(username, tweet_id)
    items = _twitter_media_items(tweet, tweet_id)
    logger.info("extract.twitter.success", url=url[:100], count=len(items))
    return items


async def extract_media(url: str) -> ExtractResult:
    settings = await get_settings()
    timeout = settings.get("ytdlp_timeout_seconds", 30)
    domain = _domain_from_url(url)

    result = ExtractResult(source_url=url)

    try:
        await _assert_public_http_url(url)
    except UnsafeUrlError as exc:
        logger.warning("extract.url_rejected", url=url[:100], error=str(exc))
        result.error = f"Ссылка отклонена: {exc}"
        return result

    matched = match_twitter_status(url)
    if matched:
        # Твиты — через fx/vx-API (без cookies и внешних CLI); все twitter-ссылки по одной
        async with _twitter_lock:
            try:
                result.media_items = await _extract_twitter_api(url, matched)
            except TwitterApiError as exc:
                result.error = str(exc)
            await asyncio.sleep(TWITTER_PAUSE_SECONDS)
        return result

    # Прочие twitter-ссылки (t.co, профили) — прежний путь через gallery-dl/yt-dlp
    if is_twitter_url(url):
        async with _twitter_lock:
            try:
                entries = await _extract_gallerydl(url, timeout)
                result.media_items = _media_from_gallerydl(entries, url)
                logger.info("extract.gallerydl.twitter", url=url, count=len(result.media_items))
            except Exception as exc:
                logger.warning("extract.gallerydl.twitter_error", url=url, error=str(exc))

            if not result.media_items:
                try:
                    entries, _ = await _extract_ytdlp(url, timeout)
                    result.media_items = _media_from_ytdlp(entries, url)
                    logger.info("extract.ytdlp.twitter_fallback", url=url, count=len(result.media_items))
                except Exception as exc:
                    logger.warning("extract.ytdlp.twitter_error", url=url, error=str(exc))

            if not result.media_items:
                result.error = "Не удалось извлечь медиа из Twitter"

            await asyncio.sleep(TWITTER_PAUSE_SECONDS)
            return result

    try:
        entries, _ = await _extract_ytdlp(url, timeout)
        result.media_items = _media_from_ytdlp(entries, url)
        logger.info("extract.ytdlp.success", url=url, count=len(result.media_items))
        return result
    except UnsupportedByTool:
        logger.info("extract.ytdlp.unsupported", url=url, domain=domain)
        _record_error(domain)
    except TimeoutError:
        result.error = "Превышено время ожидания при извлечении медиа"
        _record_error(domain)
        return result
    except Exception as exc:
        logger.warning("extract.ytdlp.error", url=url, error=str(exc))
        _record_error(domain)

    try:
        entries = await _extract_gallerydl(url, timeout)
        result.media_items = _media_from_gallerydl(entries, url)
        logger.info("extract.gallerydl.success", url=url, count=len(result.media_items))
        return result
    except TimeoutError:
        result.error = "Превышено время ожидания при извлечении медиа (gallery-dl)"
        _record_error(domain)
        return result
    except Exception as exc:
        logger.warning("extract.gallerydl.error", url=url, error=str(exc))
        _record_error(domain)

    try:
        result.media_items = await _try_direct_link(url, timeout)
        logger.info("extract.direct.success", url=url)
        return result
    except Exception as exc:
        logger.warning("extract.direct.error", url=url, error=str(exc))
        result.error = f"Не удалось извлечь медиа: {exc}"
        return result


def is_twitter_url(url: str) -> bool:
    return _domain_from_url(url) in TWITTER_DOMAINS


def is_tiktok_url(url: str) -> bool:
    return _domain_from_url(url) in TIKTOK_DOMAINS


async def download_media_file(
    media_item: MediaItem,
    task_id: str,
    max_size_mb: int,
) -> Optional[Path]:
    task_dir = TEMP_BASE / task_id
    task_dir.mkdir(parents=True, exist_ok=True)

    url = media_item.original_url or ""

    if media_item.source_tool == "local":
        local_path = _resolve_local_upload(url)
        if local_path:
            logger.info("download.local_upload", path=str(local_path))
            return local_path
        logger.warning("download.local_upload_not_found", url=url[:100])
        return None

    if url:
        try:
            await _assert_public_http_url(url)
            source = media_item.source_url or ""
            if source and source != url:
                await _assert_public_http_url(source)
        except UnsafeUrlError as exc:
            logger.warning("download.url_rejected", url=url[:100], error=str(exc))
            return None

    ext = _guess_extension(url, media_item.type)
    # id приходит с клиента — очищаем от разделителей путей и проверяем,
    # что итоговый путь остаётся внутри TEMP_BASE
    safe_id = re.sub(r"[^A-Za-z0-9_\-]", "_", str(media_item.id))[:100] or "media"
    filename = f"{safe_id}{ext}"
    filepath = task_dir / filename
    try:
        if not filepath.resolve().is_relative_to(TEMP_BASE.resolve()):
            logger.warning("download.path_rejected", path=str(filepath))
            return None
    except OSError:
        return None

    settings = await get_settings()
    timeout = settings.get("ytdlp_timeout_seconds", 30)

    if is_twitter_url(url) or is_tiktok_url(url):
        return await _download_ytdlp(url, filepath, timeout, max_size_mb)

    if url.startswith("http://") or url.startswith("https://"):
        result = await _download_httpx(url, filepath, timeout, max_size_mb)
        if result and result.exists() and media_item.type == "video":
            size_mb = result.stat().st_size / (1024 * 1024)
            if size_mb > 50:
                logger.info("download.too_large_for_tg", url=url, size_mb=round(size_mb, 1))
                result.unlink(missing_ok=True)
                # Сначала — более лёгкие варианты того же видео из ответа fx-API (без yt-dlp и cookies)
                result = await _download_twitter_variant(media_item, filepath, timeout)
                if result is None:
                    re_url = media_item.source_url or url
                    result = await _download_ytdlp_quality_limited(re_url, filepath, timeout, max_size_mb)
        if result:
            return result

    if media_item.source_tool == "yt-dlp":
        return await _download_ytdlp(url, filepath, timeout, max_size_mb)
    elif media_item.source_tool == "gallery-dl":
        return await _download_gallerydl(url, filepath, timeout, max_size_mb)

    return await _download_httpx(url, filepath, timeout, max_size_mb)


def _guess_extension(url: str, media_type: str) -> str:
    if "format=png" in url.lower():
        return ".png"
    for ext in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".mp4", ".mov", ".webm"):
        if ext in url.lower():
            return ext
    return ".mp4" if media_type == "video" else ".jpg"


async def _download_ytdlp(url: str, filepath: Path, timeout: int, max_size_mb: int) -> Optional[Path]:
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "-f", "bestvideo[height<=1080]+bestaudio/best[height<=1080]",
        "--no-playlist",
        "-o", str(filepath),
    ] + _cookies_args() + [url]

    logger.info("download.ytdlp.start", url=url, path=str(filepath))
    try:
        _, stderr, rc = await _run_process(cmd, timeout * 2)
        if rc != 0:
            logger.error("download.ytdlp.failed", url=url, stderr=stderr[:300])
            return None

        actual = _find_downloaded_file(filepath)
        if actual and actual.stat().st_size > max_size_mb * 1024 * 1024:
            actual.unlink(missing_ok=True)
            logger.warning("download.file_too_large", url=url, size=actual.stat().st_size)
            return None
        return actual
    except TimeoutError:
        logger.error("download.ytdlp.timeout", url=url)
        return None


async def _download_ytdlp_quality_limited(url: str, filepath: Path, timeout: int, max_size_mb: int) -> Optional[Path]:
    max_bytes = 50 * 1024 * 1024
    for height in (720, 480, 360):
        cmd = [
            sys.executable, "-m", "yt_dlp",
            "-f", f"bestvideo[height<={height}]+bestaudio/best[height<={height}]/best",
            "--no-playlist",
            "-o", str(filepath),
        ] + _cookies_args() + [url]

        logger.info("download.ytdlp.quality_limited", url=url, height=height)
        try:
            _, stderr, rc = await _run_process(cmd, timeout * 2)
            if rc != 0:
                continue

            actual = _find_downloaded_file(filepath)
            if actual:
                size = actual.stat().st_size
                if size <= max_bytes:
                    logger.info("download.ytdlp.quality_ok", url=url, height=height, size=size)
                    return actual
                logger.info("download.ytdlp.still_too_large", url=url, height=height, size=size)
                actual.unlink(missing_ok=True)
        except TimeoutError:
            logger.error("download.ytdlp.quality_timeout", url=url, height=height)

    logger.warning("download.ytdlp.quality_all_failed", url=url)
    return None


async def _download_twitter_variant(media_item: MediaItem, filepath: Path, timeout: int) -> Optional[Path]:
    """Варианты видео из ответа fx-API по убыванию bitrate — берём первый, влезающий в 50 МБ."""
    for variant in media_item.variants or []:
        if not variant or variant == media_item.original_url:
            continue
        try:
            await _assert_public_http_url(variant)
        except UnsafeUrlError as exc:
            logger.warning("download.variant_url_rejected", url=variant[:100], error=str(exc))
            continue
        result = await _download_httpx(variant, filepath, timeout, 50)
        if result:
            logger.info("download.twitter_variant_ok", url=variant[:100])
            return result
    return None


async def _download_gallerydl(url: str, filepath: Path, timeout: int, max_size_mb: int) -> Optional[Path]:
    cmd = [sys.executable, "-m", "gallery_dl", "-d", str(filepath.parent)] + _cookies_args() + [url]

    logger.info("download.gallerydl.start", url=url)
    try:
        _, stderr, rc = await _run_process(cmd, timeout * 2)
        if rc != 0:
            logger.error("download.gallerydl.failed", url=url, stderr=stderr[:300])
            return None

        actual = _find_downloaded_file(filepath.parent)
        if actual and actual.stat().st_size > max_size_mb * 1024 * 1024:
            actual.unlink(missing_ok=True)
            return None
        return actual
    except TimeoutError:
        logger.error("download.gallerydl.timeout", url=url)
        return None


async def _download_httpx(url: str, filepath: Path, timeout: int, max_size_mb: int) -> Optional[Path]:
    logger.info("download.httpx.start", url=url)

    # Пишем только внутри TEMP_BASE и без обхода каталогов (../)
    if ".." in str(filepath):
        logger.error("download.httpx.bad_path", path=str(filepath))
        return None
    try:
        if not filepath.resolve().is_relative_to(TEMP_BASE.resolve()):
            logger.error("download.httpx.bad_path", path=str(filepath))
            return None
    except OSError:
        return None
    safe_path = filepath

    # CDN (pbs.twimg.com и др.) троттлят одиночные запросы и не-браузерные UA —
    # поэтому браузерный User-Agent и до 3 попыток с паузами
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    }
    delays = [2, 8]

    for attempt in range(3):
        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=headers) as client:
                async with client.stream("GET", url) as resp:
                    if resp.status_code >= 400:
                        logger.warning("download.httpx.bad_status", url=url[:100],
                                       status=resp.status_code, attempt=attempt + 1)
                    else:
                        size = 0
                        max_bytes = max_size_mb * 1024 * 1024
                        fd = os.open(safe_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
                        try:
                            with os.fdopen(fd, "wb") as f:
                                async for chunk in resp.aiter_bytes(8192):
                                    size += len(chunk)
                                    if size > max_bytes:
                                        f.close()
                                        safe_path.unlink(missing_ok=True)
                                        logger.warning("download.httpx.too_large", url=url)
                                        return None
                                    f.write(chunk)
                        except BaseException:
                            safe_path.unlink(missing_ok=True)
                            raise
                        return safe_path
        except Exception as exc:
            logger.warning("download.httpx.error", url=url[:100],
                           attempt=attempt + 1, error=str(exc)[:200])

        if attempt < len(delays):
            await asyncio.sleep(delays[attempt])

    logger.error("download.httpx.all_retries_failed", url=url[:100])
    return None


def _find_downloaded_file(path: Path) -> Optional[Path]:
    # Сканируем каталог только после проверки: путь без ../ и внутри TEMP_BASE
    path_str = str(path)
    if ".." in path_str:
        return None
    try:
        resolved = path.resolve()
        if not resolved.is_relative_to(TEMP_BASE.resolve()):
            return None
    except OSError:
        return None

    if path.exists() and path.is_file():
        return path

    parent = resolved.parent
    if parent.exists():
        candidates = sorted(parent.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        for c in candidates:
            if c.is_file() and c.suffix in (".mp4", ".mkv", ".webm", ".jpg", ".jpeg", ".png", ".gif", ".webp"):
                return c
    return None


async def cleanup_old_temp_dirs(max_age_hours: int = 24) -> int:
    now = time.time()
    removed = 0
    if not TEMP_BASE.exists():
        return 0

    for d in TEMP_BASE.iterdir():
        if d.is_dir():
            age = now - d.stat().st_mtime
            if age > max_age_hours * 3600:
                try:
                    import shutil
                    shutil.rmtree(d)
                    removed += 1
                except Exception as exc:
                    logger.warning("cleanup.failed", path=str(d), error=str(exc))

    if removed:
        logger.info("cleanup.removed", count=removed)
    return removed
