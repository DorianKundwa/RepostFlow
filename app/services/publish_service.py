"""
Publish one video to one or many channels.

Validates everything first and creates either all the upload jobs or none.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from app.extensions import db
from app.models import (
    ApplicationSetting,
    ChannelRole,
    ConnectedAccount,
    PrivacyStatus,
    UploadJob,
    UploadStatus,
    Video,
    VideoStatus,
    YouTubeChannel,
)
from app.services.metadata_rules import check_text, short_problem
from app.services.upload_service import check_duplicate_upload, get_max_retries
from app.services.video_service import parse_tags_to_json, parse_tags_to_list

FORMATS = ("auto", "video", "short")
OPEN_STATUSES = [
    UploadStatus.PENDING, UploadStatus.UPLOADING, UploadStatus.PROCESSING,
    UploadStatus.PAUSED, UploadStatus.AWAITING_FILE,
]


@dataclass
class PublishRequest:
    channel_ids: List[int]
    title: str
    description: str = ""
    tags: str = ""
    category_id: str = "22"
    privacy: str = "private"
    format: str = "auto"
    made_for_kids: Optional[bool] = None
    synthetic_media: bool = False
    notify_subscribers: bool = True
    allow_duplicate: bool = False
    accept_same_content: bool = False
    release_at: Optional[datetime] = None  # aware UTC
    gap_minutes: int = 0
    overrides: Dict[int, Dict[str, str]] = field(default_factory=dict)  # channel id -> title/description/tags


def destination_channels(user_id: int) -> List[YouTubeChannel]:
    return (
        YouTubeChannel.query.join(ConnectedAccount)
        .filter(
            ConnectedAccount.user_id == user_id,
            ConnectedAccount.is_active.is_(True),
            YouTubeChannel.is_active.is_(True),
            YouTubeChannel.role.in_([ChannelRole.DESTINATION, ChannelRole.BOTH]),
        )
        .order_by(YouTubeChannel.channel_name)
        .all()
    )


def daily_upload_limit() -> int:
    try:
        return max(1, int(ApplicationSetting.get("max_daily_uploads_per_channel", "10")))
    except (TypeError, ValueError):
        return 10


def uploads_in_last_day(channel_id: int) -> int:
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    return UploadJob.query.filter(
        UploadJob.destination_channel_id == channel_id,
        UploadJob.created_at >= since,
        UploadJob.status != UploadStatus.FAILED,
    ).count()


def publish(user_id: int, video: Video, req: PublishRequest) -> Tuple[Optional[str], List[str], List[str]]:
    """
    Returns (batch_id, errors, warnings). batch_id is None when nothing was queued.
    """
    errors: List[str] = []
    warnings: List[str] = []

    available = {c.id: c for c in destination_channels(user_id)}
    channels = [available[i] for i in dict.fromkeys(req.channel_ids) if i in available]
    if not channels:
        errors.append("Choose at least one destination channel.")
    if not video.local_file_path:
        errors.append("This video has no local file to upload.")
    if req.format not in FORMATS:
        errors.append("Unknown format.")
    if req.made_for_kids is None:
        errors.append("Say whether the video is made for kids (required by law and by YouTube).")
    try:
        privacy = PrivacyStatus(req.privacy)
    except ValueError:
        privacy = PrivacyStatus.PRIVATE

    problem = short_problem(video.width, video.height, video.duration_seconds)
    if req.format == "short" and problem:
        errors.append(f"This cannot be published as a Short. {problem}")
    is_short = problem is None and req.format != "video"
    if req.format == "video" and problem is None:
        warnings.append("This video is vertical or square and at most 3 minutes, so YouTube will treat it as a Short anyway.")
        is_short = True

    now = datetime.now(timezone.utc)
    if req.release_at and req.release_at <= now + timedelta(minutes=5):
        errors.append("The scheduled release time must be at least 5 minutes from now.")

    metadata = []
    for channel in channels:
        own = req.overrides.get(channel.id, {})
        title = (own.get("title") or req.title).strip()
        description = (own.get("description") or req.description).strip()
        tags = (own.get("tags") or req.tags).strip()
        if not title:
            errors.append(f"A title is required for {channel.channel_name}.")
        metadata.append((channel, title, description, tags))

    if len(channels) > 1 and not req.accept_same_content:
        errors.append(
            "You are posting one video to several channels. YouTube can treat identical "
            "uploads across channels as spam, so tick the confirmation to continue."
        )

    limit = daily_upload_limit()
    for channel, title, description, tags in metadata:
        if not req.allow_duplicate:
            duplicate, reason, _ = check_duplicate_upload(video, channel.id)
            queued = UploadJob.query.filter(
                UploadJob.video_id == video.id,
                UploadJob.destination_channel_id == channel.id,
                UploadJob.status.in_(OPEN_STATUSES),
            ).first()
            if duplicate:
                errors.append(f"{channel.channel_name}: {reason}.")
            elif queued:
                errors.append(f"{channel.channel_name}: already in the queue (job #{queued.id}).")
        if uploads_in_last_day(channel.id) >= limit:
            errors.append(f"{channel.channel_name}: daily limit of {limit} uploads reached (change it in Settings).")

    if errors:
        return None, errors, warnings

    for _, title, description, tags in metadata:
        for warning in check_text(title, description, parse_tags_to_list(parse_tags_to_json(tags))):
            if warning not in warnings:
                warnings.append(warning)
    if len(channels) > 1 and len({(t, d) for _, t, d, _ in metadata}) == 1:
        warnings.append("All channels get the same title and description. Writing a different one per channel is safer.")
    if len(channels) > 1 and not req.gap_minutes:
        warnings.append("All channels upload at the same time. Spacing them out looks less like bulk posting.")

    batch_id = str(uuid.uuid4())
    for index, (channel, title, description, tags) in enumerate(metadata):
        delay = timedelta(minutes=max(0, req.gap_minutes) * index)
        db.session.add(UploadJob(
            video_id=video.id,
            destination_channel_id=channel.id,
            batch_id=batch_id,
            idempotency_key=batch_id,
            status=UploadStatus.PENDING,
            upload_title=title,
            upload_description=description,
            upload_tags=parse_tags_to_json(tags),
            upload_privacy=privacy,
            category_id=req.category_id or "22",
            is_short=is_short,
            made_for_kids=bool(req.made_for_kids),
            contains_synthetic_media=req.synthetic_media,
            notify_subscribers=req.notify_subscribers,
            allow_duplicate=req.allow_duplicate,
            metadata_locked=True,
            max_retries=get_max_retries(),
            # Scheduled: upload now, YouTube releases later. Otherwise delay the upload itself.
            publish_at=req.release_at + delay if req.release_at else None,
            not_before=None if req.release_at or not delay else now + delay,
        ))
    video.status = VideoStatus.QUEUED
    db.session.commit()
    return batch_id, [], warnings


def batch_jobs(batch_id: str, user_id: int) -> List[UploadJob]:
    return (
        UploadJob.query.join(YouTubeChannel, UploadJob.destination_channel_id == YouTubeChannel.id)
        .join(ConnectedAccount, YouTubeChannel.connected_account_id == ConnectedAccount.id)
        .filter(UploadJob.batch_id == batch_id, ConnectedAccount.user_id == user_id)
        .order_by(UploadJob.id)
        .all()
    )
