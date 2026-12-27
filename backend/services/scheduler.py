from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Optional

import pytz
import structlog

from services.media_downloader import tweet_url_from_sources
from services.settings_store import get_settings
from services.vk_api import VkApiError, call_method

logger = structlog.get_logger(__name__)

_slot_cache: dict[str, dict[str, Any]] = {}
CACHE_TTL = 300


def _make_session_key() -> str:
    return str(uuid.uuid4())


def _get_cached_slots(session_key: str) -> Optional[set[datetime]]:
    entry = _slot_cache.get(session_key)
    if not entry:
        return None
    if time.time() > entry["expires_at"]:
        del _slot_cache[session_key]
        return None
    return entry["slots"]


def _set_cached_slots(session_key: str, slots: set[datetime]) -> None:
    _slot_cache[session_key] = {
        "slots": slots,
        "expires_at": time.time() + CACHE_TTL,
    }


def invalidate_cache(session_key: Optional[str] = None) -> None:
    if session_key:
        _slot_cache.pop(session_key, None)
    else:
        _slot_cache.clear()


async def fetch_occupied_slots_from_vk(group_id: int) -> set[datetime]:
    occupied: set[datetime] = set()
    offset = 0
    count = 100

    while True:
        try:
            result = await call_method("wall.get", {
                "owner_id": f"-{group_id}",
                "filter": "postponed",
                "offset": offset,
                "count": count,
            })
        except VkApiError as exc:
            logger.warning("scheduler.vk_wall_get_failed", error=str(exc))
            break

        items = result.get("items", []) if isinstance(result, dict) else []
        for item in items:
            pub_date = item.get("publish_date")
            if pub_date:
                occupied.add(datetime.fromtimestamp(pub_date, tz=pytz.UTC))

        if len(items) < count:
            break
        offset += count

    logger.info("scheduler.fetched_occupied_vk", count=len(occupied))
    return occupied


async def fetch_occupied_slots_from_tg(channel: int | str) -> set[datetime]:
    occupied: set[datetime] = set()
    try:
        from services import telegram_api
        scheduled = await telegram_api.get_scheduled(channel)
        for msg in scheduled:
            date_str = msg.get("date")
            if date_str:
                try:
                    dt = datetime.fromisoformat(date_str)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=pytz.UTC)
                    occupied.add(dt)
                except Exception:
                    pass
    except Exception as exc:
        logger.warning("scheduler.tg_get_scheduled_failed", error=str(exc))

    logger.info("scheduler.fetched_occupied_tg", count=len(occupied))
    return occupied


async def get_occupied_slots(
    session_key: Optional[str],
    group_id: int,
    platform: str = "vk",
    tg_channel: Optional[int | str] = None,
) -> tuple[str, set[datetime]]:
    if session_key:
        cached = _get_cached_slots(session_key)
        if cached is not None:
            logger.debug("scheduler.cache_hit", session_key=session_key, count=len(cached))
            return session_key, cached

    new_key = session_key or _make_session_key()
    occupied: set[datetime] = set()

    if platform in ("vk", "both") and group_id:
        vk_slots = await fetch_occupied_slots_from_vk(group_id)
        occupied |= vk_slots

    if platform in ("tg", "both") and tg_channel:
        tg_slots = await fetch_occupied_slots_from_tg(tg_channel)
        occupied |= tg_slots

    _set_cached_slots(new_key, occupied)
    return new_key, occupied


def assign_slots(
    post_count: int,
    start_date: str,
    time_slots: list[str],
    timezone_name: str,
    occupied: set[datetime],
) -> list[datetime]:
    tz = pytz.timezone(timezone_name)
    start = datetime.strptime(start_date, "%Y-%m-%d").date()

    schedule: list[datetime] = []
    current_date = start
    max_iterations = post_count * 10
    iteration = 0

    while len(schedule) < post_count and iteration < max_iterations:
        iteration += 1
        for slot_time in time_slots:
            if len(schedule) >= post_count:
                break

            hour, minute = map(int, slot_time.split(":"))
            naive_dt = datetime(current_date.year, current_date.month, current_date.day, hour, minute)
            aware_dt = tz.localize(naive_dt)

            if aware_dt not in occupied and aware_dt not in schedule:
                schedule.append(aware_dt)

        current_date += timedelta(days=1)

    return schedule


POST_TYPES = ("art", "fursuit", "video")


def _first_twitter_media(media_items: Optional[list[dict[str, Any]]]) -> Optional[dict[str, Any]]:
    for mi in media_items or []:
        if isinstance(mi, dict) and mi.get("source_type") == "twitter":
            return mi
    return None


def resolve_tweet_link(
    media_items: Optional[list[dict[str, Any]]],
    source_urls: list[str],
) -> Optional[str]:
    """URL твита, на который ведёт подпись в TG: из метаданных первого Twitter-медиа поста,
    а если их нет (например, при редактировании — там доступны только источники) — из первого
    твита среди источников."""
    meta = _first_twitter_media(media_items)
    if meta and meta.get("source_post_url"):
        return str(meta["source_post_url"])
    return tweet_url_from_sources(source_urls)


def build_post_texts(
    post_type: str,
    media_items: Optional[list[dict[str, Any]]],
    source_urls: list[str],
) -> dict[str, Any]:
    """Тексты поста для каждой платформы: {vk_text, tg_text, tg_link_url, author_name}.

    Twitter-пост: VK — хэштег + имя сьютера, TG — хэштег + «🐾 {тип}: {имя} 🐾» (ссылка на твит).
    Прочие источники: «Source: {url}» в обеих платформах (в VK при публикации ссылка сокращается).
    Локальные файлы: только строка хэштега.
    """
    hashtag_line = f"✯ #{post_type}@xkemonox ✯"
    meta = _first_twitter_media(media_items)
    if meta:
        # имя — в одну строку: иначе строка подписи в TG не найдётся регэкспом
        author = " ".join(str(meta.get("source_author_name") or "").split())
        link = resolve_tweet_link(media_items, source_urls)
        if author and link:
            return {
                "vk_text": f"{hashtag_line}\n\n{author}",
                "tg_text": f"{hashtag_line}\n\n🐾 {post_type}: {author} 🐾",
                "tg_link_url": link,
                "author_name": author,
            }

    first_url = source_urls[0] if source_urls else ""
    if not first_url or first_url.startswith("local:"):
        return {"vk_text": hashtag_line, "tg_text": hashtag_line, "tg_link_url": None, "author_name": None}

    text = f"{hashtag_line}\n\nSource: {first_url}"
    return {"vk_text": text, "tg_text": text, "tg_link_url": None, "author_name": None}


async def generate_preview(
    post_groups: list[dict[str, Any]],
    post_type: str,
    start_date: str,
    time_slots: list[str],
    timezone_name: str,
    session_key: Optional[str],
    platform: str = "vk",
) -> tuple[str, list[dict[str, Any]]]:
    settings = await get_settings()
    group_id = settings.get("vk_group_id")
    tg_channel = settings.get("tg_channel_id")

    if platform in ("vk", "both") and not group_id:
        raise ValueError("VK Group ID is not configured")
    if platform in ("tg", "both") and not tg_channel:
        raise ValueError("Telegram channel is not configured")

    session_key, occupied = await get_occupied_slots(
        session_key, group_id, platform=platform, tg_channel=tg_channel,
    )
    schedule = assign_slots(len(post_groups), start_date, time_slots, timezone_name, occupied)

    if len(schedule) < len(post_groups):
        raise ValueError(
            f"Недостаточно свободных слотов: назначено {len(schedule)} из {len(post_groups)} постов. "
            "Добавьте временные слоты или выберите более позднюю дату начала."
        )

    posts = []
    for i, group in enumerate(post_groups):
        source_urls = group.get("source_urls", [])
        media_item_ids = group.get("media_item_ids", [])
        # полные объекты медиа группы присылает фронтенд — по ним определяется подпись
        media_items = group.get("media_items") or []

        texts = build_post_texts(post_type, media_items, source_urls)
        # post_text — совместимое поле: текст «основной» платформы
        post_text = texts["tg_text"] if platform == "tg" else texts["vk_text"]

        post = {
            "id": str(uuid.uuid4()),
            "post_type": post_type,
            "scheduled_at": schedule[i].isoformat() if i < len(schedule) else None,
            "media_item_ids": media_item_ids,
            "post_text": post_text,
            "vk_text": texts["vk_text"],
            "tg_text": texts["tg_text"],
            "tg_link_url": texts["tg_link_url"],
            "author_name": texts["author_name"],
            "source_urls": source_urls,
            "platform": platform,
        }
        posts.append(post)

    return session_key, posts
