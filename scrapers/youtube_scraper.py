"""
Scraper for YouTube channels using the public channel pages.

Uses the exact channel URLs provided (no API key).
"""

import json
import logging
import re
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import requests

from config import (
    REQUEST_DELAY,
    REQUEST_TIMEOUT,
    YOUTUBE_CHANNELS,
    YOUTUBE_INFLUENCER_CHANNELS,
    YOUTUBE_LOOKBACK_DAYS,
    YOUTUBE_MAX_ITEMS_PER_CHANNEL,
)
from scrapers import Article, debug_dir, save_debug

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}

def _normalize_channel_url(url: str) -> str:
    url = url.strip()
    if not url:
        return url
    # Keep exact path (e.g., /videos) as provided
    if url.endswith("/"):
        url = url[:-1]
    return url


def _channel_handle(url: str, fallback: str = "") -> str:
    """"SASSoftware" for https://www.youtube.com/@SASSoftware/videos (for debug file names)."""
    m = re.search(r"/@([^/?#]+)", url or "")
    if m:
        return m.group(1)
    m = re.search(r"/(?:channel|c|user)/([^/?#]+)", url or "")
    return m.group(1) if m else (fallback or "channel")


def _parse_published_date(published: str) -> Optional[datetime]:
    if not published:
        return None
    text = published.strip()
    try:
        if text.endswith("Z"):
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _extract_json_object(text: str, marker: str) -> Optional[str]:
    """
    Extract a JSON object that starts after the given marker using brace matching.
    """
    idx = text.find(marker)
    if idx == -1:
        return None
    start = text.find("{", idx)
    if start == -1:
        return None
    depth = 0
    for i in range(start, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None


def _extract_video_ids_from_channel_html(html_text: str) -> List[str]:
    """
    Extract video IDs from ytInitialData on a channel page.
    """
    json_text = _extract_json_object(html_text, "ytInitialData")
    if not json_text:
        return []
    # Video IDs appear as "videoId":"..."
    ids = re.findall(r'"videoId":"([a-zA-Z0-9_-]{11})"', json_text)
    # De-dupe while preserving order
    seen = set()
    ordered = []
    for vid in ids:
        if vid in seen:
            continue
        seen.add(vid)
        ordered.append(vid)
    return ordered


def _extract_text(node: Dict) -> str:
    if not node:
        return ""
    if "simpleText" in node and node["simpleText"]:
        return str(node["simpleText"])
    runs = node.get("runs") if isinstance(node, dict) else None
    if runs and isinstance(runs, list):
        return "".join(str(r.get("text", "")) for r in runs)
    return ""


def _iter_video_renderers(data) -> List[Dict]:
    """
    Collect videoRenderer entries from ytInitialData.
    """
    found = []
    if isinstance(data, dict):
        if "videoRenderer" in data:
            vr = data.get("videoRenderer")
            if isinstance(vr, dict):
                found.append(vr)
        for v in data.values():
            found.extend(_iter_video_renderers(v))
    elif isinstance(data, list):
        for item in data:
            found.extend(_iter_video_renderers(item))
    return found


def _iter_lockup_videos(data) -> List[Dict]:
    """
    Collect video entries from the 2026 channel-page layout (lockupViewModel).

    Each yields {"video_id", "title", "published_text"}; the relative time comes from the
    accessibility label ("21 hours ago", "2 weeks ago") when present, else the short text ("21h ago").
    """
    found = []
    if isinstance(data, dict):
        lvm = data.get("lockupViewModel")
        if isinstance(lvm, dict) and lvm.get("contentType") == "LOCKUP_CONTENT_TYPE_VIDEO":
            meta = (lvm.get("metadata") or {}).get("lockupMetadataViewModel") or {}
            title = str((meta.get("title") or {}).get("content") or "")
            published = ""
            rows = ((meta.get("metadata") or {}).get("contentMetadataViewModel") or {}).get("metadataRows") or []
            for row in rows:
                for part in row.get("metadataParts") or []:
                    label = str(part.get("accessibilityLabel") or "")
                    text = str((part.get("text") or {}).get("content") or "")
                    for cand in (label, text):
                        if cand.lower().endswith("ago") or "yesterday" in cand.lower():
                            published = published or cand
            found.append(
                {"video_id": str(lvm.get("contentId") or ""), "title": title, "published_text": published}
            )
        for v in data.values():
            found.extend(_iter_lockup_videos(v))
    elif isinstance(data, list):
        for item in data:
            found.extend(_iter_lockup_videos(item))
    return found


def _parse_relative_days(text: str) -> Optional[int]:
    """
    Parse relative publish time into days ago.
    Supports English and Hebrew.
    """
    if not text:
        return None
    t = text.strip().lower()

    if "yesterday" in t:
        return 1
    m = re.search(r"\b(\d+)\s*day", t)
    if m:
        return int(m.group(1))
    m = re.search(r"\b(\d+)\s*week", t)
    if m:
        return int(m.group(1)) * 7
    m = re.search(r"\b(\d+)\s*month", t)
    if m:
        return int(m.group(1)) * 30
    m = re.search(r"\b(\d+)\s*year", t)
    if m:
        return int(m.group(1)) * 365
    if any(k in t for k in ["hour", "minute", "second", "just now", "moment"]):
        return 0
    # Abbreviated form used by the 2026 channel pages ("21h ago", "1d ago", "2w ago", "1mo ago").
    m = re.search(r"\b(\d+)\s*(mo|y|w|d|h|m|s)\b", t)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        return {"mo": n * 30, "y": n * 365, "w": n * 7, "d": n}.get(unit, 0)

    # Hebrew: "אתמול" = yesterday
    if "אתמול" in t:
        return 1
    # Hebrew: "לפני X ימים" / "לפני יום"
    m = re.search(r"לפני\s+(\d+)\s+יום", t)
    if m:
        return int(m.group(1))
    m = re.search(r"לפני\s+(\d+)\s+ימים", t)
    if m:
        return int(m.group(1))
    if "לפני יום" in t:
        return 1
    if "לפני יומיים" in t:
        return 2
    if "לפני שעה" in t or "לפני דקות" in t or "לפני שניות" in t:
        return 0

    return None


def _extract_videos_from_channel_html(html_text: str) -> List[Dict]:
    """
    Extract video metadata from the /videos page.
    """
    json_text = _extract_json_object(html_text, "ytInitialData")
    if not json_text:
        return []
    try:
        data = json.loads(json_text)
    except Exception:
        return []

    videos = []
    for vr in _iter_video_renderers(data):  # legacy layout
        video_id = vr.get("videoId", "")
        title = _extract_text(vr.get("title", {}))
        published_text = _extract_text(vr.get("publishedTimeText", {}))
        if not video_id or not title:
            continue
        videos.append(
            {
                "video_id": video_id,
                "title": title,
                "published_text": published_text,
            }
        )
    videos.extend(  # 2026 layout
        v for v in _iter_lockup_videos(data) if re.fullmatch(r"[A-Za-z0-9_-]{11}", v["video_id"]) and v["title"]
    )
    # De-dupe by video_id
    seen = set()
    ordered = []
    for v in videos:
        if v["video_id"] in seen:
            continue
        seen.add(v["video_id"])
        ordered.append(v)
    return ordered


def _fetch_video_details(video_id: str) -> Optional[Dict]:
    url = f"https://www.youtube.com/watch?v={video_id}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
    except Exception:
        return None

    json_text = _extract_json_object(resp.text, "ytInitialPlayerResponse")
    if not json_text:
        return None

    try:
        data = json.loads(json_text)
    except Exception:
        return None

    details = data.get("videoDetails", {})
    micro = (
        data.get("microformat", {})
        .get("playerMicroformatRenderer", {})
    )
    return {
        "title": details.get("title", ""),
        "author": details.get("author", ""),
        "description": details.get("shortDescription", ""),
        "publish_date": micro.get("uploadDate") or micro.get("publishDate") or "",
        "url": url,
    }


def _scrape_channel_videos(channel: Dict, lookback_days: int, strict: bool = False) -> List[Article]:
    """
    Scrape one channel's /videos page.

    strict=False (standalone/legacy): any page failure returns [] silently.
    strict=True (digest fallback): raise RuntimeError if the page request fails or the page has no
    parseable ytInitialData / no videos at all (layout change), and keep a video whose own page
    could not be fetched (using the listing's title) instead of dropping it. Zero videos inside the
    lookback window on a parsed page is fine and returns [].
    """
    url = channel.get("url", "")
    source = channel.get("source", "YouTube")
    channel_name = channel.get("name", "")

    since_date = (datetime.now() - timedelta(days=lookback_days)).date()
    articles: List[Article] = []

    channel_page = _normalize_channel_url(url)
    try:
        page_resp = requests.get(channel_page, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        if debug_dir() is not None:  # $DIGEST_DEBUG_DIR: keep the page as served (even an error page)
            save_debug(f"youtube_{_channel_handle(channel_page, channel_name)}.html", page_resp.text or "")
        page_resp.raise_for_status()
    except Exception as e:
        logger.warning(f"Failed to fetch channel page: {channel_page} ({e})")
        if strict:
            raise RuntimeError(f"channel page request failed: {channel_page} ({type(e).__name__}: {e})") from e
        return []

    if strict:
        json_text = _extract_json_object(page_resp.text, "ytInitialData")
        try:
            parsed_ok = bool(json_text) and isinstance(json.loads(json_text), dict)
        except ValueError:
            parsed_ok = False
        if not parsed_ok:
            raise RuntimeError(f"no parseable ytInitialData on channel page: {channel_page}")

    video_items = _extract_videos_from_channel_html(page_resp.text)
    if not video_items:
        if strict:
            raise RuntimeError(f"no videos found on channel page (layout changed?): {channel_page}")
        return []

    for item in video_items[:YOUTUBE_MAX_ITEMS_PER_CHANNEL]:
        days_ago = _parse_relative_days(item.get("published_text", ""))
        if days_ago is None:
            continue
        if days_ago > lookback_days:
            continue

        details = _fetch_video_details(item["video_id"])
        if not details:
            if not strict:
                continue
            # Keep the video with the listing's own data rather than silently losing it.
            details = {"title": item.get("title", ""), "url": f"https://www.youtube.com/watch?v={item['video_id']}"}
        # Trust the channel page relative time for windowing.
        published_dt = datetime.now() - timedelta(days=days_ago)
        if published_dt.date() < since_date:
            continue

        date_str = published_dt.strftime("%B %d, %Y")
        articles.append(
            Article(
                title=details.get("title", "") or item.get("title", ""),
                url=details.get("url", f"https://www.youtube.com/watch?v={item['video_id']}"),
                date=date_str,
                author=details.get("author") or channel_name,
                excerpt=(details.get("description", "") or "")[:800],
                source=source,
                topics=[],
            )
        )
        # Be polite
        if REQUEST_DELAY:
            time.sleep(REQUEST_DELAY)

    return articles


def scrape_youtube() -> List[Article]:
    """
    Scrape recent videos from official and influencer YouTube channels.
    """
    logger.info("Starting YouTube scraping (official + influencers)...")

    all_articles: List[Article] = []
    seen_urls: set = set()
    lookback_days = YOUTUBE_LOOKBACK_DAYS

    channels = (YOUTUBE_CHANNELS or []) + (YOUTUBE_INFLUENCER_CHANNELS or [])
    for channel in channels:
        name = channel.get("name", "Unknown")
        logger.info(f"  Scraping YouTube channel: {name}")
        try:
            articles = _scrape_channel_videos(channel, lookback_days)
        except Exception as e:
            logger.warning(f"  Failed to scrape {name}: {e}")
            continue

        for art in articles:
            if art.url in seen_urls:
                continue
            seen_urls.add(art.url)
            all_articles.append(art)

    logger.info(f"YouTube scraping complete. Found {len(all_articles)} videos.")
    return all_articles


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    videos = scrape_youtube()
    for v in videos:
        print(f"[{v.date}] {v.title}")
        print(f"  URL: {v.url}")
        print(f"  Author: {v.author}")
        print()
