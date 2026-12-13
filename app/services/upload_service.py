"""
app/services/upload_service.py - YouTube resumable upload engine.

Handles:
  - Chunked resumable uploads with live progress, pause and cancel.
  - Videos and Shorts, scheduled release, made-for-kids and synthetic-media flags.
  - Duplicate prevention (library record, file fingerprint, live channel check).
  - Retry backoff, and waiting out quota and daily channel limits.
  - PublishingHistory, thumbnails and notifications.
  - Dispatching queued jobs within the concurrency limit.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Set, Tuple

from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload
from sqlalchemy import or_

from app.extensions import db
from app.models import (
    ApplicationSetting,
    NotificationType,
    PrivacyStatus,
    PublishingHistory,
    UploadJob,
    UploadStatus,
    Video,
    VideoStatus,
)
from app.services.media_service import file_fingerprint
from app.services.metadata_rules import clean_description, clean_tags, clean_title
from app.services.notification_service import create_notification
from app.services.video_service import parse_tags_to_list
from app.services.youtube_service import get_youtube_client, parse_iso8601_duration

logger = logging.getLogger(__name__)

# Resumable chunk size: 5MB (must be a multiple of 256KB per YouTube Data API specs)
UPLOAD_CHUNK_SIZE = 5 * 1024 * 1024
CHUNK_RETRIES = 5
RETRY_DELAYS_SECONDS = (60, 300, 900, 3600)

_upload_execution_lock = threading.Lock()
_active_job_ids: Set[int] = set()
_active_video_destination_pairs: Set[Tuple[int, int]] = set()

_dispatch_lock = threading.Lock()
_dispatched: dict = {}  # job_id -> worker thread


class _Stopped(Exception):
    """The user paused or removed the job while it was uploading."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    """SQLite returns naive datetimes; everything stored is UTC."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def get_max_retries() -> int:
    try:
        return max(0, min(10, int(ApplicationSetting.get("max_upload_retries", "3"))))
    except (TypeError, ValueError):
        return 3


def video_url_for(video_id: str, is_short: bool = False) -> str:
    return f"https://www.youtube.com/shorts/{video_id}" if is_short else f"https://youtu.be/{video_id}"


# ------------------------------------------------------------------ #
# Duplicate detection                                                 #
# ------------------------------------------------------------------ #

def is_duplicate_prevention_enabled() -> bool:
    """Return whether duplicate upload prevention is globally active."""
    val = ApplicationSetting.get("prevent_duplicate_uploads", "true")
    if val is None:
        return True
    return str(val).strip().lower() in ("true", "1", "yes", "on")


def ensure_content_hash(video: Video) -> Optional[str]:
    if not video.content_hash:
        video.content_hash = file_fingerprint(video.local_file_path)
    return video.content_hash


def check_duplicate_upload(
    video: Video,
    destination_channel_id: int,
    target_title: Optional[str] = None,
    exclude_job_id: Optional[int] = None,
) -> Tuple[bool, Optional[str], Optional[PublishingHistory]]:
    """
    Has this video already been published, or is it uploading, to this channel?

    Matches the library record, the source YouTube ID and the file contents.
    Titles are deliberately not compared: different videos often share one.

    Returns:
        (is_duplicate, reason_message, matched_history_or_None)
    """
    matches = [PublishingHistory.video_id == video.id]
    if video.youtube_video_id:
        matches.append(PublishingHistory.destination_video_id == video.youtube_video_id)
        matches.append(PublishingHistory.source_youtube_id == video.youtube_video_id)
    content_hash = ensure_content_hash(video)
    if content_hash:
        matches.append(PublishingHistory.content_hash == content_hash)

    query = PublishingHistory.query.filter(
        PublishingHistory.destination_channel_id == destination_channel_id,
        PublishingHistory.upload_status == "completed",
        or_(*matches),
    )
    if exclude_job_id:
        query = query.filter(or_(
            PublishingHistory.upload_job_id != exclude_job_id,
            PublishingHistory.upload_job_id.is_(None),
        ))
    record = query.order_by(PublishingHistory.uploaded_at.desc()).first()
    if record:
        when = record.uploaded_at.strftime("%Y-%m-%d %H:%M UTC") if record.uploaded_at else "previously"
        yt = f" [YouTube ID: {record.destination_video_id}]" if record.destination_video_id else ""
        return True, f"This video was already published to this channel on {when}{yt}", record

    jobs = UploadJob.query.filter(
        UploadJob.destination_channel_id == destination_channel_id,
        UploadJob.video_id == video.id,
    )
    if exclude_job_id:
        jobs = jobs.filter(UploadJob.id != exclude_job_id)

    done = jobs.filter(UploadJob.status == UploadStatus.COMPLETED).first()
    if done:
        yt = f" [YouTube ID: {done.destination_video_id}]" if done.destination_video_id else ""
        return True, f"UploadJob #{done.id} already completed uploading this video to this channel{yt}", None

    active = jobs.filter(UploadJob.status.in_([UploadStatus.UPLOADING, UploadStatus.PROCESSING])).first()
    if active:
        return True, f"UploadJob #{active.id} is currently uploading this video to this channel", None

    return False, None, None


def _find_on_channel(service, channel_id: str, title: str, duration: Optional[float]) -> Optional[dict]:
    """
    Look for the same video among the channel's recent uploads. Title AND length
    must match, so two videos that only share a title are both uploaded.
    """
    from app.services.youtube_service import fetch_recent_playlist_items, get_uploads_playlist_id

    if not duration or not title or title.lower() in ("untitled video", "untitled"):
        return None
    playlist_id, _ = get_uploads_playlist_id(service, channel_id)
    if not playlist_id:
        return None
    items, _ = fetch_recent_playlist_items(service, playlist_id, max_results=30)
    same_title = [i for i in items if i.get("title", "").strip().lower() == title.lower()]
    if not same_title:
        return None
    response = service.videos().list(
        part="contentDetails", id=",".join(i["video_id"] for i in same_title)
    ).execute()
    lengths = {
        v["id"]: parse_iso8601_duration(v.get("contentDetails", {}).get("duration", ""))
        for v in response.get("items", [])
    }
    for item in same_title:
        length = lengths.get(item["video_id"])
        if length is not None and abs(length - duration) <= 1.5:
            return item
    return None


# ------------------------------------------------------------------ #
# Thumbnails                                                          #
# ------------------------------------------------------------------ #

def _resolve_path(path: Optional[str]) -> Optional[Path]:
    if not path:
        return None
    resolved = Path(path)
    if not resolved.is_absolute():
        try:
            from flask import current_app
            resolved = Path(current_app.config["BASE_DIR"]) / resolved
        except Exception:
            pass
    return resolved if resolved.is_file() else None


def ensure_local_thumbnail(video: Video, target_dir: Path) -> Optional[str]:
    """
    Ensure a local thumbnail file is available on disk for uploading to YouTube.
    If only video.thumbnail_url is present, downloads and optimizes it.
    """
    local = _resolve_path(video.local_thumbnail_path)
    if local:
        return str(local.resolve())

    if video.thumbnail_url and video.thumbnail_url.startswith("https://"):
        try:
            import urllib.request
            target_dir.mkdir(parents=True, exist_ok=True)
            raw_path = target_dir / f"downloaded_raw_{video.id}.jpg"
            final_path = target_dir / f"custom_{video.id}_downloaded.jpg"

            req = urllib.request.Request(
                video.thumbnail_url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
            )
            with urllib.request.urlopen(req, timeout=15) as resp, open(raw_path, "wb") as out_f:
                out_f.write(resp.read())

            from app.services.thumbnail_service import optimize_thumbnail
            ok, _ = optimize_thumbnail(str(raw_path), str(final_path))
            raw_path.unlink(missing_ok=True)
            if ok and final_path.is_file():
                video.local_thumbnail_path = str(final_path.resolve())
                db.session.commit()
                return str(final_path.resolve())
        except Exception as e_dl:
            logger.warning("Could not download remote thumbnail for video %s: %s", video.id, e_dl)

    return None


def upload_video_thumbnail_with_retry(
    service,
    video_id: str,
    thumbnail_path: str,
    max_retries: int = 4,
    initial_delay: float = 2.0,
) -> Tuple[bool, Optional[str]]:
    """
    Upload custom thumbnail to YouTube with retry logic and exponential backoff
    to handle YouTube's asynchronous video entity propagation delay (404 videoNotFound).
    """
    tp = Path(thumbnail_path)
    if not tp.is_file():
        return False, f"Thumbnail file not found on disk: {thumbnail_path}"

    delay = initial_delay
    last_err = None

    for attempt in range(max_retries):
        try:
            # YouTube propagation delay: brief wait on first attempt
            if attempt == 0 and initial_delay > 0:
                time.sleep(initial_delay)

            thumb_media = MediaFileUpload(str(tp), mimetype="image/jpeg", resumable=False)
            service.thumbnails().set(videoId=video_id, media_body=thumb_media).execute()
            logger.info("Custom thumbnail uploaded for YouTube video %s on attempt %d", video_id, attempt + 1)
            return True, None
        except HttpError as exc:
            status = getattr(getattr(exc, "resp", None), "status", 0)
            content = str(getattr(exc, "content", b""))
            last_err = f"HTTP {status}: {content}"
            if (status in (404, 500, 502, 503) or "videoNotFound" in content) and attempt < max_retries - 1:
                time.sleep(delay)
                delay *= 2
                continue
            if status == 403:
                err_msg = "Channel lacks custom thumbnail privileges (phone verification required on YouTube Studio)."
                logger.warning("Could not set thumbnail for video %s: %s (%s)", video_id, err_msg, content)
                return False, err_msg
            return False, str(exc)
        except Exception as exc:
            logger.warning("Unexpected error uploading thumbnail for video %s: %s", video_id, exc)
            last_err = str(exc)
            if attempt < max_retries - 1:
                time.sleep(delay)
                delay *= 2
                continue
            return False, str(exc)

    return False, last_err or "Max retries exceeded uploading thumbnail."


def _set_thumbnail(service, job: UploadJob, video: Video, video_id: str) -> None:
    from flask import current_app
    from app.services.thumbnail_service import optimize_thumbnail

    thumb_dir = Path(current_app.config["THUMBNAILS_DIR"])
    source = _resolve_path(job.upload_thumbnail_path)
    # The video's current thumbnail wins, so edits made after queuing apply.
    resolved = ensure_local_thumbnail(video, thumb_dir) or (str(source.resolve()) if source else None)
    if not resolved:
        return

    opt_path = thumb_dir / f"upload_thumb_{video_id}_{uuid.uuid4().hex[:6]}.jpg"
    ok, _ = optimize_thumbnail(resolved, str(opt_path))
    upload_file = str(opt_path.resolve()) if (ok and opt_path.is_file()) else resolved

    success, err = upload_video_thumbnail_with_retry(
        service=service,
        video_id=video_id,
        thumbnail_path=upload_file,
        initial_delay=0.0 if current_app.config.get("TESTING") else 2.0,
    )
    opt_path.unlink(missing_ok=True)
    if not success:
        job.error_message = f"Uploaded, but the thumbnail was not set: {err}"
        db.session.commit()


# ------------------------------------------------------------------ #
# Execution                                                           #
# ------------------------------------------------------------------ #

def execute_upload_job(job_id: int, app=None) -> Tuple[bool, Optional[str]]:
    """
    Execute a single UploadJob using the official YouTube resumable upload mechanism.
    Safe to call from several threads; each job runs at most once at a time.
    """
    with _upload_execution_lock:
        if job_id in _active_job_ids:
            return False, f"UploadJob #{job_id} is already in progress."

        job = db.session.get(UploadJob, job_id)
        if not job:
            return False, f"UploadJob #{job_id} not found."
        if job.status == UploadStatus.COMPLETED:
            return False, f"Job #{job_id} is already in state 'completed'."
        if job.status == UploadStatus.PAUSED:
            return False, f"Job #{job_id} is paused."

        pair = (job.video_id, job.destination_channel_id)
        if pair in _active_video_destination_pairs:
            return False, f"Another upload for video #{job.video_id} to this channel is currently active."

        # Claim in the database so that a second process cannot take the same job.
        try:
            claimed = UploadJob.query.filter(
                UploadJob.id == job_id,
                UploadJob.status.in_([UploadStatus.PENDING, UploadStatus.FAILED, UploadStatus.AWAITING_FILE]),
            ).update({
                "status": UploadStatus.UPLOADING,
                "started_at": _utcnow(),
                "last_attempt_at": _utcnow(),
                "not_before": None,
                "progress_percent": 0,
            }, synchronize_session=False)
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            return False, f"Database error starting job: {exc}"
        if not claimed:
            return False, f"UploadJob #{job_id} is already in progress."

        _active_job_ids.add(job_id)
        _active_video_destination_pairs.add(pair)

    try:
        return _run_claimed_job(job_id)
    except _Stopped:
        db.session.rollback()
        return False, f"Job #{job_id} was paused or cancelled."
    except Exception as exc:
        db.session.rollback()
        return _record_exception(job_id, exc)
    finally:
        with _upload_execution_lock:
            _active_job_ids.discard(job_id)
            _active_video_destination_pairs.discard(pair)


def _finish_without_upload(job: UploadJob, video: Video, youtube_id: Optional[str], url: Optional[str], note: str) -> None:
    job.status = UploadStatus.COMPLETED
    job.progress_percent = 100
    job.completed_at = _utcnow()
    job.destination_video_id = youtube_id
    job.destination_video_url = url
    job.error_message = note
    _mark_video_if_done(video, job.id)
    db.session.commit()


def _mark_video_if_done(video: Video, job_id: int) -> None:
    remaining = UploadJob.query.filter(
        UploadJob.video_id == video.id,
        UploadJob.id != job_id,
        UploadJob.status.in_([UploadStatus.PENDING, UploadStatus.UPLOADING, UploadStatus.PROCESSING]),
    ).count()
    if remaining == 0:
        video.status = VideoStatus.UPLOADED


def _check_not_stopped(job_id: int) -> None:
    status = db.session.query(UploadJob.status).filter(UploadJob.id == job_id).scalar()
    if status != UploadStatus.UPLOADING:
        raise _Stopped()


def _history_for(job: UploadJob, video: Video, **fields) -> PublishingHistory:
    return PublishingHistory(
        upload_job_id=job.id,
        video_id=video.id if video else None,
        source_channel_id=video.source_channel_id if video else None,
        destination_channel_id=job.destination_channel_id,
        content_hash=video.content_hash if video else None,
        source_youtube_id=video.youtube_video_id if video else None,
        **fields,
    )


def build_request_body(job: UploadJob, video: Video) -> dict:
    """The videos.insert body for this job."""
    if job.metadata_locked:
        title, description, tags_raw = job.upload_title, job.upload_description, job.upload_tags
    else:
        title = job.upload_title or video.title
        description = job.upload_description or video.description
        tags_raw = job.upload_tags or video.tags

    snippet = {
        "title": clean_title(title),
        "description": clean_description(description),
        "categoryId": job.category_id or video.category_id or "22",
    }
    tags = clean_tags(parse_tags_to_list(tags_raw))
    if tags:
        snippet["tags"] = tags

    status = {
        "privacyStatus": (job.upload_privacy or PrivacyStatus.PRIVATE).value,
        "selfDeclaredMadeForKids": bool(job.made_for_kids),
        "containsSyntheticMedia": bool(job.contains_synthetic_media),
    }
    publish_at = _as_utc(job.publish_at)
    if publish_at and publish_at > _utcnow():
        # YouTube releases a scheduled video itself; it must be private until then.
        status["privacyStatus"] = "private"
        status["publishAt"] = publish_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"snippet": snippet, "status": status}


def _run_claimed_job(job_id: int) -> Tuple[bool, Optional[str]]:
    job = db.session.get(UploadJob, job_id)
    video = job.video

    def stop(status: UploadStatus, message: str):
        job.status = status
        job.error_message = message
        db.session.commit()
        return False, message

    if not video:
        return stop(UploadStatus.FAILED, "Associated video record missing.")
    if not video.local_file_path or not os.path.isfile(video.local_file_path):
        return stop(UploadStatus.AWAITING_FILE, "Local original video file is missing on disk.")

    channel = job.destination_channel
    if not channel or not channel.is_active:
        return stop(UploadStatus.FAILED, "Destination channel is missing or inactive.")

    prevent = (
        not job.allow_duplicate
        and (job.automation_rule.prevent_duplicates if job.automation_rule else True)
        and is_duplicate_prevention_enabled()
    )
    if prevent:
        is_dup, reason, record = check_duplicate_upload(video, channel.id, exclude_job_id=job.id)
        if is_dup:
            _finish_without_upload(
                job, video,
                record.destination_video_id if record else None,
                record.destination_video_url if record else None,
                f"Skipped: Duplicate upload prevented ({reason}).",
            )
            return False, f"Duplicate upload prevented: {reason}"

    account = channel.connected_account
    if not account or not account.is_active:
        return stop(UploadStatus.FAILED, f"Google account for channel '{channel.channel_name}' is disconnected.")

    service, err = get_youtube_client(account)
    if err or not service:
        message = err or "Failed to obtain valid YouTube API credentials."
        _handle_job_failure(job, message)
        db.session.commit()
        return False, message

    body = build_request_body(job, video)

    if prevent:
        try:
            item = _find_on_channel(service, channel.channel_id, body["snippet"]["title"], video.duration_seconds)
        except Exception as exc:
            logger.debug("Live channel duplicate check skipped: %s", exc)
            item = None
        if item:
            found_id = item["video_id"]
            url = video_url_for(found_id, job.is_short)
            if not PublishingHistory.query.filter_by(
                destination_channel_id=channel.id, destination_video_id=found_id
            ).first():
                db.session.add(_history_for(
                    job, video,
                    video_title=body["snippet"]["title"],
                    upload_status="completed",
                    privacy_status=body["status"]["privacyStatus"],
                    destination_video_id=found_id,
                    destination_video_url=url,
                    uploaded_at=item.get("published_at") or _utcnow(),
                ))
            _finish_without_upload(job, video, found_id, url, f"Skipped: Video already exists on YouTube ({found_id}).")
            return False, f"Duplicate upload prevented: Video already exists on YouTube ({found_id})"

    logger.info("Starting upload for Job #%s (Video #%s) -> '%s'", job.id, video.id, channel.channel_name)
    media = MediaFileUpload(video.local_file_path, chunksize=UPLOAD_CHUNK_SIZE, resumable=True, mimetype="video/*")
    request = service.videos().insert(
        part="snippet,status",
        body=body,
        media_body=media,
        notifySubscribers=bool(job.notify_subscribers),
    )

    response = None
    while response is None:
        _check_not_stopped(job_id)
        progress, response = request.next_chunk(num_retries=CHUNK_RETRIES)
        if progress:
            UploadJob.query.filter(UploadJob.id == job_id).update(
                {"progress_percent": min(99, max(0, int(progress.progress() * 100)))},
                synchronize_session=False,
            )
            db.session.commit()

    video_id = response.get("id")
    if not video_id:
        raise RuntimeError("YouTube API did not return an uploaded video ID.")

    # Record success first: nothing after this point may cause a re-upload.
    url = video_url_for(video_id, job.is_short)
    job.destination_video_id = video_id
    job.destination_video_url = url
    job.progress_percent = 100
    job.status = UploadStatus.COMPLETED
    job.completed_at = _utcnow()
    job.error_message = None
    db.session.add(_history_for(
        job, video,
        video_title=body["snippet"]["title"],
        upload_status="completed",
        privacy_status=body["status"]["privacyStatus"],
        destination_video_id=video_id,
        destination_video_url=url,
        uploaded_at=_utcnow(),
    ))
    _mark_video_if_done(video, job.id)
    db.session.commit()
    logger.info("Upload successful for Job #%s: %s", job.id, url)

    try:
        wants_thumbnail = job.automation_rule.copy_thumbnail if job.automation_rule else True
        # A 16:9 thumbnail would be letterboxed on a vertical Short.
        if wants_thumbnail and job.set_thumbnail and not job.is_short:
            _set_thumbnail(service, job, video, video_id)
        create_notification(
            user_id=account.user_id,
            title="Video Published",
            message=f"'{body['snippet']['title']}' uploaded to {channel.channel_name}.",
            type=NotificationType.SUCCESS,
            related_url=url,
        )
    except Exception as exc:
        db.session.rollback()
        logger.warning("Post-upload step failed for Job #%s: %s", job_id, exc)

    return True, None


# ------------------------------------------------------------------ #
# Failure handling                                                    #
# ------------------------------------------------------------------ #

def _next_quota_reset() -> datetime:
    """Quota resets at midnight Pacific; 08:00 UTC is at or just after that all year."""
    now = _utcnow()
    reset = now.replace(hour=8, minute=0, second=0, microsecond=0)
    return reset if reset > now else reset + timedelta(days=1)


def _record_exception(job_id: int, exc: Exception) -> Tuple[bool, str]:
    kind = "transient"
    if isinstance(exc, HttpError):
        detail = f"{exc} {getattr(exc, 'content', b'')!s} {getattr(exc, 'reason', '')}"
        status = getattr(exc.resp, "status", 0)
        message = f"YouTube API error ({status}): {exc.reason}"
        if "uploadLimitExceeded" in detail:
            kind = "channel_limit"
            message = "This channel reached YouTube's daily upload limit. It will retry in 24 hours."
        elif "quotaExceeded" in detail or "rateLimitExceeded" in detail:
            kind = "quota"
            message = "YouTube API daily quota exceeded. Uploads wait until the quota resets."
        elif status == 400:
            kind = "permanent"
    else:
        message = f"Upload error: {exc}"

    logger.error("Upload job #%s failed: %s", job_id, exc, exc_info=not isinstance(exc, HttpError))
    job = db.session.get(UploadJob, job_id)
    if not job:
        return False, message
    if job.destination_video_id:  # YouTube already has it
        job.status = UploadStatus.COMPLETED
        db.session.commit()
        return True, message
    _handle_job_failure(job, message, kind)
    db.session.commit()
    return False, message


def _handle_job_failure(job: UploadJob, error_message: str, kind: str = "transient") -> None:
    """Count the attempt, then wait and retry, or mark the job permanently failed."""
    job.retry_count += 1
    job.last_attempt_at = _utcnow()
    job.error_message = error_message

    if kind in ("quota", "channel_limit"):
        # Not the job's fault: keep it queued and hold its neighbours too.
        until = _next_quota_reset() if kind == "quota" else _utcnow() + timedelta(hours=24)
        job.status = UploadStatus.PENDING
        job.not_before = until
        others = UploadJob.query.filter(UploadJob.status == UploadStatus.PENDING, UploadJob.id != job.id)
        if kind == "channel_limit":
            others = others.filter(UploadJob.destination_channel_id == job.destination_channel_id)
        others.update({"not_before": until}, synchronize_session=False)
        return

    if kind != "permanent" and job.retry_count < job.max_retries:
        job.status = UploadStatus.PENDING
        delay = RETRY_DELAYS_SECONDS[min(job.retry_count, len(RETRY_DELAYS_SECONDS)) - 1]
        job.not_before = _utcnow() + timedelta(seconds=delay)
        logger.warning("Job #%s failed (attempt %d/%d); retrying in %ds.", job.id, job.retry_count, job.max_retries, delay)
        return

    job.status = UploadStatus.FAILED
    video = job.video
    db.session.add(_history_for(
        job, video,
        video_title=job.upload_title or (video.title if video else "Unknown"),
        upload_status="failed",
        privacy_status=(job.upload_privacy or PrivacyStatus.PRIVATE).value,
        error_message=error_message,
        uploaded_at=_utcnow(),
    ))
    if video and not any(other.status != UploadStatus.FAILED for other in video.upload_jobs if other.id != job.id):
        video.status = VideoStatus.FAILED
    account = job.destination_channel.connected_account if job.destination_channel else None
    if account:
        create_notification(
            user_id=account.user_id,
            title="Upload Failed",
            message=f"Job #{job.id} ('{job.upload_title}') failed: {error_message}",
            type=NotificationType.ERROR,
            related_url="/uploads/",
        )


# ------------------------------------------------------------------ #
# Job controls                                                        #
# ------------------------------------------------------------------ #

def _owned_job(job_id: int, user_id: int) -> Tuple[Optional[UploadJob], Optional[str]]:
    job = db.session.get(UploadJob, job_id)
    if not job:
        return None, "Job not found."
    channel = job.destination_channel
    if channel and channel.connected_account.user_id != user_id:
        return None, "Access denied."
    return job, None


def _commit() -> Tuple[bool, Optional[str]]:
    try:
        db.session.commit()
        return True, None
    except Exception as exc:
        db.session.rollback()
        return False, str(exc)


def reset_for_retry(job: UploadJob) -> None:
    job.status = UploadStatus.PENDING
    job.error_message = None
    job.progress_percent = 0
    job.retry_count = 0
    job.not_before = None


def retry_job(job_id: int, user_id: int) -> Tuple[bool, Optional[str]]:
    """Queue a job again with a fresh retry count."""
    job, err = _owned_job(job_id, user_id)
    if err:
        return False, err
    if job.status in (UploadStatus.UPLOADING, UploadStatus.PROCESSING, UploadStatus.COMPLETED):
        return False, f"Cannot retry a job that is {job.status.value}."
    reset_for_retry(job)
    return _commit()


def pause_job(job_id: int, user_id: int) -> Tuple[bool, Optional[str]]:
    """Pause a queued or uploading job. A running upload stops at its next chunk."""
    job, err = _owned_job(job_id, user_id)
    if err:
        return False, err
    if job.status in (UploadStatus.COMPLETED, UploadStatus.FAILED):
        return False, f"Cannot pause job in status '{job.status.value}'."
    job.status = UploadStatus.PAUSED
    return _commit()


def resume_job(job_id: int, user_id: int) -> Tuple[bool, Optional[str]]:
    """Resume a paused job (the upload restarts from the beginning)."""
    job, err = _owned_job(job_id, user_id)
    if err:
        return False, err
    if job.status != UploadStatus.PAUSED:
        return False, f"Job is not paused (status: '{job.status.value}')."
    job.status = UploadStatus.PENDING
    job.progress_percent = 0
    job.not_before = None
    return _commit()


def cancel_job(job_id: int, user_id: int) -> Tuple[bool, Optional[str]]:
    """Cancel and delete an upload job."""
    job, err = _owned_job(job_id, user_id)
    if err:
        return False, err
    db.session.delete(job)
    return _commit()


# ------------------------------------------------------------------ #
# Queue dispatch                                                      #
# ------------------------------------------------------------------ #

def recover_interrupted_jobs() -> int:
    """
    Call once when background services start. Jobs left 'uploading' by a crash
    are paused, not retried: YouTube may already have received the whole file.
    """
    stuck = UploadJob.query.filter(
        UploadJob.status.in_([UploadStatus.UPLOADING, UploadStatus.PROCESSING])
    ).all()
    for job in stuck:
        if job.destination_video_id:
            job.status = UploadStatus.COMPLETED
        else:
            job.status = UploadStatus.PAUSED
            job.error_message = "Interrupted by a restart. Check the channel, then press Resume to upload again."
    db.session.commit()
    return len(stuck)


def dispatch_pending_jobs(app, max_concurrent: int) -> int:
    """Start due pending jobs on background threads, up to the concurrency limit."""
    with _dispatch_lock:
        for job_id, thread in list(_dispatched.items()):
            if thread.is_alive() is not True:
                del _dispatched[job_id]

        busy = {
            row[0] for row in db.session.query(UploadJob.id).filter(
                UploadJob.status.in_([UploadStatus.UPLOADING, UploadStatus.PROCESSING])
            )
        } | set(_dispatched)
        slots = max_concurrent - len(busy)
        if slots <= 0:
            return 0

        due = (
            UploadJob.query.filter(
                UploadJob.status == UploadStatus.PENDING,
                or_(UploadJob.not_before.is_(None), UploadJob.not_before <= _utcnow()),
            )
            .order_by(UploadJob.created_at.asc(), UploadJob.id.asc())
            .all()
        )
        ids = [j.id for j in due if j.id not in busy and j.id not in _active_job_ids][:slots]
        for job_id in ids:
            thread = threading.Thread(
                target=_worker, args=(app, job_id), daemon=True, name=f"UploadWorker-{job_id}"
            )
            _dispatched[job_id] = thread
            thread.start()
        return len(ids)


def _worker(app, job_id: int) -> None:
    with app.app_context():
        execute_upload_job(job_id, app)


def run_job_in_background(job_id: int, app) -> None:
    """Launch execute_upload_job in a detached background thread."""
    threading.Thread(target=_worker, args=(app, job_id), daemon=True, name=f"UploadWorker-Job{job_id}").start()
