"""
Channel analytics and video health.

Totals and per-video counts come from the YouTube Data API. Daily views, watch
time and subscriber changes come from the YouTube Analytics API, which needs the
yt-analytics.readonly permission. Results are cached to save quota.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Any, Dict, List, Optional, Tuple

from googleapiclient.discovery import build

from app.extensions import db
from app.models import ChannelAnalytics, ConnectedAccount, UploadJob, YouTubeChannel
from app.services.google_auth import get_valid_credentials
from app.services.youtube_service import get_uploads_playlist_id, get_youtube_client, parse_iso8601_duration

logger = logging.getLogger(__name__)

ANALYTICS_SCOPE = "https://www.googleapis.com/auth/yt-analytics.readonly"
RECENT_VIDEOS = 50
DAYS = 28


def has_analytics_scope(account: ConnectedAccount) -> bool:
    return ANALYTICS_SCOPE in (account.scopes_granted or "")


def _build_analytics_client(account: ConnectedAccount):
    return build("youtubeAnalytics", "v2", credentials=get_valid_credentials(account))


def owned_channels(user_id: int) -> List[YouTubeChannel]:
    return (
        YouTubeChannel.query.join(ConnectedAccount)
        .filter(ConnectedAccount.user_id == user_id, YouTubeChannel.is_active.is_(True))
        .order_by(YouTubeChannel.channel_name)
        .all()
    )


def cached(channel: YouTubeChannel) -> Optional[Dict[str, Any]]:
    row = ChannelAnalytics.query.filter_by(channel_id=channel.id).first()
    if not row:
        return None
    data = json.loads(row.payload)
    data["fetched_at"] = row.fetched_at
    return data


def _count(stats: dict, key: str) -> Optional[int]:
    return int(stats[key]) if stats.get(key) is not None else None


def health_flags(item: dict, requested_public: bool) -> List[str]:
    """Problems YouTube actually reports. A hidden "shadow ban" is not reported by any API."""
    status = item.get("status", {})
    content = item.get("contentDetails", {})
    flags = []
    if status.get("uploadStatus") == "rejected":
        flags.append(f"Rejected by YouTube ({status.get('rejectionReason', 'no reason given')})")
    elif status.get("uploadStatus") in ("failed", "deleted"):
        flags.append(f"Upload {status.get('uploadStatus')} ({status.get('failureReason', 'no reason given')})")
    restriction = content.get("regionRestriction") or {}
    if restriction.get("blocked"):
        flags.append(f"Blocked in {len(restriction['blocked'])} countries")
    elif "allowed" in restriction:
        flags.append(f"Only visible in {len(restriction['allowed'])} countries")
    if content.get("contentRating", {}).get("ytRating") == "ytAgeRestricted":
        flags.append("Age restricted")
    if requested_public and status.get("privacyStatus") == "private" and not status.get("publishAt"):
        flags.append("Private on YouTube although published as public")
    return flags


def _recent_videos(service, channel: YouTubeChannel) -> List[dict]:
    playlist_id, error = get_uploads_playlist_id(service, channel.channel_id)
    if not playlist_id:
        raise RuntimeError(error or "Could not find the channel's uploads.")
    response = service.playlistItems().list(
        part="contentDetails", playlistId=playlist_id, maxResults=RECENT_VIDEOS
    ).execute()
    ids = [i["contentDetails"]["videoId"] for i in response.get("items", [])]
    if not ids:
        return []
    items = service.videos().list(
        part="snippet,statistics,status,contentDetails", id=",".join(ids)
    ).execute().get("items", [])

    jobs = {
        j.destination_video_id: j
        for j in UploadJob.query.filter(UploadJob.destination_video_id.in_(ids)).all()
    }
    videos = []
    for item in items:
        stats = item.get("statistics", {})
        job = jobs.get(item["id"])
        requested_public = bool(job and job.upload_privacy and job.upload_privacy.value == "public")
        videos.append({
            "id": item["id"],
            "title": item["snippet"].get("title", ""),
            "published": item["snippet"].get("publishedAt", "")[:10],
            "privacy": item.get("status", {}).get("privacyStatus", ""),
            "views": _count(stats, "viewCount") or 0,
            "likes": _count(stats, "likeCount"),
            "comments": _count(stats, "commentCount"),
            "seconds": parse_iso8601_duration(item.get("contentDetails", {}).get("duration", "")),
            "is_short": bool(job and job.is_short),
            "flags": health_flags(item, requested_public),
        })
    return videos


def _daily_report(account: ConnectedAccount, channel: YouTubeChannel) -> List[dict]:
    end = date.today()
    start = end - timedelta(days=DAYS - 1)
    response = _build_analytics_client(account).reports().query(
        ids=f"channel=={channel.channel_id}",
        startDate=start.isoformat(),
        endDate=end.isoformat(),
        metrics="views,estimatedMinutesWatched,subscribersGained,subscribersLost",
        dimensions="day",
        sort="day",
    ).execute()
    names = [h["name"] for h in response.get("columnHeaders", [])]
    return [dict(zip(names, row)) for row in response.get("rows", [])]


def refresh(channel: YouTubeChannel) -> Tuple[bool, Optional[str]]:
    """Fetch a new snapshot from YouTube and store it."""
    account = channel.connected_account
    service, error = get_youtube_client(account)
    if not service:
        return False, error

    try:
        response = service.channels().list(part="statistics", id=channel.channel_id).execute()
        items = response.get("items", [])
        if not items:
            return False, "YouTube returned no data for this channel."
        stats = items[0].get("statistics", {})
        videos = _recent_videos(service, channel)
    except Exception as exc:
        logger.warning("Analytics refresh failed for channel %s: %s", channel.id, exc)
        return False, str(exc)

    daily, daily_error = [], None
    if not has_analytics_scope(account):
        daily_error = "Reconnect this channel to allow access to watch time and daily views."
    else:
        try:
            daily = _daily_report(account, channel)
        except Exception as exc:
            logger.warning("Analytics report failed for channel %s: %s", channel.id, exc)
            daily_error = (
                "YouTube Analytics did not return a report. Check that the YouTube Analytics API "
                "is enabled in your Google Cloud project."
            )

    typical = median([v["views"] for v in videos]) if videos else 0
    payload = {
        "subscribers": None if stats.get("hiddenSubscriberCount") else _count(stats, "subscriberCount"),
        "views": _count(stats, "viewCount"),
        "video_count": _count(stats, "videoCount"),
        "typical_views": int(typical),
        "videos": videos,
        "daily": daily,
        "daily_error": daily_error,
    }
    row = ChannelAnalytics.query.filter_by(channel_id=channel.id).first()
    if not row:
        row = ChannelAnalytics(channel_id=channel.id, payload="{}")
        db.session.add(row)
    row.payload = json.dumps(payload)
    row.fetched_at = datetime.now(timezone.utc)
    db.session.commit()
    return True, None
