"""
Pulls live YouTube numbers into the DB so the dashboard (which only reads the
DB) can show them: per-channel subscribers / total views, and per-video
views / likes / comments for every video we've published.

Uses each channel's own OAuth token (youtube_tokens table) — read-only calls
(channels.list, videos.list), ~3 quota units per channel per run.

Also stores the public comments on each channel (commentThreads.list). Those
need YOUTUBE_DATA_API_KEY, because our OAuth scopes can't read comments; ~1
quota unit per channel per run. Comments held for review aren't public, so
they don't appear.

Usage (from backend/):
    python scripts/sync_youtube_stats.py
    python scripts/sync_youtube_stats.py --channel aita
Run on a schedule by .github/workflows/stats.yml.
"""
import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `import app.*` works

import requests  # noqa: E402
from googleapiclient.discovery import build  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.db import SessionLocal, init_db  # noqa: E402
from app.core.models import Channel, Comment, Video  # noqa: E402
from app.services.youtube_client import NotAuthorized, get_credentials  # noqa: E402


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def sync_channel(db, channel: Channel) -> str:
    try:
        creds = get_credentials(channel.key)
    except NotAuthorized:
        return "not authorized"
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    now = datetime.now(timezone.utc)

    items = yt.channels().list(part="snippet,statistics", mine=True).execute().get("items", [])
    if not items:
        return "no channel returned"
    ch = items[0]
    stats = ch.get("statistics", {})
    channel.yt_channel_id = ch["id"]
    channel.yt_title = ch.get("snippet", {}).get("title")
    channel.subscribers = None if stats.get("hiddenSubscriberCount") else _int(stats.get("subscriberCount"))
    channel.total_views = _int(stats.get("viewCount"))
    channel.yt_video_count = _int(stats.get("videoCount"))
    channel.stats_updated_at = now

    videos = (
        db.query(Video)
        .filter(Video.channel_id == channel.id, Video.youtube_video_id.isnot(None))
        .all()
    )
    by_id = {v.youtube_video_id: v for v in videos}
    ids = list(by_id)
    for i in range(0, len(ids), 50):
        resp = yt.videos().list(part="statistics", id=",".join(ids[i : i + 50])).execute()
        for item in resp.get("items", []):
            v, st = by_id[item["id"]], item.get("statistics", {})
            v.views, v.likes, v.comments = _int(st.get("viewCount")), _int(st.get("likeCount")), _int(st.get("commentCount"))
            v.stats_updated_at = now
    db.commit()
    return f"{channel.subscribers} subs, {channel.total_views} views, {len(ids)} videos"


_API = "https://www.googleapis.com/youtube/v3"
_MAX_PAGES = 5  # 500 newest threads per channel


def _api_get(path: str, params: dict) -> dict:
    # Key goes in a header, never the URL: these logs are public.
    resp = requests.get(f"{_API}/{path}", params=params, headers={"X-Goog-Api-Key": settings.youtube_data_api_key}, timeout=30)
    if resp.status_code != 200:
        error = resp.json().get("error", {}) if "json" in resp.headers.get("content-type", "") else {}
        reason = (error.get("errors") or [{}])[0].get("reason", "")
        raise RuntimeError(f"{path} HTTP {resp.status_code} {reason}".strip())
    return resp.json()


def _comment_row(item: dict, channel: Channel, video_id: str | None) -> Comment:
    s = item["snippet"]
    published = s.get("publishedAt")
    return Comment(
        id=item["id"],
        channel_id=channel.id,
        youtube_video_id=video_id,
        parent_id=s.get("parentId"),
        author=s.get("authorDisplayName"),
        text=s.get("textDisplay"),
        likes=_int(s.get("likeCount")) or 0,
        by_owner=(s.get("authorChannelId") or {}).get("value") == channel.yt_channel_id,
        published_at=datetime.fromisoformat(published.replace("Z", "+00:00")) if published else None,
        fetched_at=datetime.now(timezone.utc),
    )


def sync_comments(db, channel: Channel) -> str:
    if not settings.youtube_data_api_key:
        return "comments skipped (no API key)"
    if not channel.yt_channel_id:
        return "comments skipped (channel id unknown)"

    rows, token, pages = [], None, 0
    while pages < _MAX_PAGES:
        params = {"part": "snippet,replies", "allThreadsRelatedToChannelId": channel.yt_channel_id,
                  "maxResults": 100, "order": "time", "textFormat": "plainText"}
        if token:
            params["pageToken"] = token
        data = _api_get("commentThreads", params)
        pages += 1
        for thread in data.get("items", []):
            top = thread["snippet"]["topLevelComment"]
            video_id = thread["snippet"].get("videoId")
            rows.append(_comment_row(top, channel, video_id))
            replies = thread.get("replies", {}).get("comments", [])
            if thread["snippet"].get("totalReplyCount", 0) > len(replies):  # the thread only carries a few
                replies = _api_get("comments", {"part": "snippet", "parentId": top["id"], "maxResults": 100,
                                                "textFormat": "plainText"}).get("items", [])
            rows.extend(_comment_row(r, channel, video_id) for r in replies)
        token = data.get("nextPageToken")
        if not token:
            break

    for row in rows:
        db.merge(row)
    if not token:  # we saw everything, so anything else stored was deleted or removed on YouTube
        stale = db.query(Comment).filter(Comment.channel_id == channel.id)
        if rows:
            stale = stale.filter(Comment.id.notin_([r.id for r in rows]))
        stale.delete(synchronize_session=False)
    db.commit()
    return f"{len(rows)} comments"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--channel", default=None)
    args = parser.parse_args()

    init_db()
    db = SessionLocal()
    try:
        q = db.query(Channel)
        if args.channel:
            q = q.filter(Channel.key == args.channel)
        for channel in q.order_by(Channel.id).all():
            try:
                print(f"{channel.key}: {sync_channel(db, channel)}")
            except Exception as exc:  # noqa: BLE001 — one channel failing shouldn't stop the rest
                db.rollback()
                print(f"{channel.key}: FAILED {str(exc)[:200]}")
            try:
                print(f"{channel.key}: {sync_comments(db, channel)}")  # counts only, no comment text in logs
            except Exception as exc:  # noqa: BLE001 — comments are extra, never block the stats
                db.rollback()
                print(f"{channel.key}: comments FAILED {str(exc)[:200]}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
