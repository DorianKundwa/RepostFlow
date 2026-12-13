"""
app/routes/publish.py - Upload to one or many channels and collect the links.

  GET/POST /publish/                  — publish form
  GET      /publish/batch/<batch_id>  — progress and links for one publish
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from app.extensions import db
from app.models import Notification, SourceType, Video  # noqa: F401
from app.routes.videos import save_uploaded_video
from app.services.media_service import file_fingerprint
from app.services.metadata_rules import SHORTS_MAX_SECONDS, short_problem
from app.services.publish_service import (
    PublishRequest,
    batch_jobs,
    daily_upload_limit,
    destination_channels,
    publish,
    uploads_in_last_day,
)
from app.services.upload_service import dispatch_pending_jobs
from app.services.video_service import add_video_from_local_file

publish_bp = Blueprint("publish", __name__)

CATEGORIES = [
    ("22", "People & Blogs"), ("24", "Entertainment"), ("23", "Comedy"), ("10", "Music"),
    ("20", "Gaming"), ("27", "Education"), ("28", "Science & Technology"), ("17", "Sports"),
    ("26", "Howto & Style"), ("1", "Film & Animation"), ("2", "Autos & Vehicles"),
    ("15", "Pets & Animals"), ("19", "Travel & Events"), ("25", "News & Politics"),
    ("29", "Nonprofits & Activism"),
]


def _release_time(local_value: str, offset_minutes: str):
    """Browser datetime-local plus JavaScript getTimezoneOffset() -> aware UTC."""
    if not local_value:
        return None
    local = datetime.fromisoformat(local_value)
    return (local + timedelta(minutes=int(offset_minutes or 0))).replace(tzinfo=timezone.utc)


def _library_video():
    """The video to publish: a new browser upload, or one already in the library."""
    uploaded = request.files.get("video_file")
    if uploaded and uploaded.filename:
        path = save_uploaded_video(uploaded)
        existing = Video.query.filter_by(content_hash=file_fingerprint(path)).first()
        if existing and existing.local_file_path and Path(existing.local_file_path).is_file():
            Path(path).unlink(missing_ok=True)
            return existing, None
        video, error = add_video_from_local_file(
            file_path=path,
            source_type=SourceType.LOCAL_FOLDER,
            title=request.form.get("title", "").strip() or None,
        )
        if not video:
            Path(path).unlink(missing_ok=True)
        return video, error
    video_id = request.form.get("video_id", type=int)
    video = db.session.get(Video, video_id) if video_id else None
    return video, None if video else "Upload a file or choose a video from the library."


def _form_request(channel_ids) -> PublishRequest:
    form = request.form
    kids = form.get("made_for_kids")
    overrides = {
        cid: {key: form.get(f"{key}_{cid}", "") for key in ("title", "description", "tags")}
        for cid in channel_ids
    }
    return PublishRequest(
        channel_ids=channel_ids,
        title=form.get("title", "").strip(),
        description=form.get("description", ""),
        tags=form.get("tags", ""),
        category_id=form.get("category_id", "22"),
        privacy=form.get("privacy", "private"),
        format=form.get("format", "auto"),
        made_for_kids={"yes": True, "no": False}.get(kids),
        synthetic_media=bool(form.get("synthetic_media")),
        notify_subscribers=bool(form.get("notify_subscribers")),
        allow_duplicate=bool(form.get("allow_duplicate")),
        accept_same_content=bool(form.get("accept_same_content")),
        release_at=_release_time(form.get("release_at", ""), form.get("tz_offset", "0")),
        gap_minutes=max(0, min(10080, form.get("gap_minutes", 0, type=int))),
        overrides=overrides,
    )


@publish_bp.route("/", methods=["GET", "POST"])
@login_required
def index():
    selected_video = request.values.get("video_id", type=int)
    errors = []

    if request.method == "POST":
        video, error = _library_video()
        if video:
            selected_video = video.id
            try:
                req = _form_request(request.form.getlist("channel_ids", type=int))
            except ValueError:
                req, errors = None, ["The scheduled date is not valid."]
            if req:
                batch_id, errors, warnings = publish(current_user.id, video, req)
                if batch_id:
                    for warning in warnings:
                        flash(warning, "warning")
                    if not current_app.config.get("TESTING"):
                        app = current_app._get_current_object()
                        dispatch_pending_jobs(app, len(req.channel_ids))
                    return redirect(url_for("publish.batch", batch_id=batch_id))
        else:
            errors = [error]

    videos = (
        Video.query.filter(Video.local_file_path.isnot(None))
        .order_by(Video.detected_at.desc())
        .limit(200)
        .all()
    )
    channels = destination_channels(current_user.id)
    shorts = {v.id: short_problem(v.width, v.height, v.duration_seconds) is None for v in videos}
    return render_template(
        "publish.html",
        videos=videos,
        shorts=shorts,
        channels=channels,
        used_today={c.id: uploads_in_last_day(c.id) for c in channels},
        daily_limit=daily_upload_limit(),
        categories=CATEGORIES,
        selected_video=selected_video,
        errors=errors,
        form=request.form,
        picked=request.form.getlist("channel_ids", type=int),
        shorts_max=SHORTS_MAX_SECONDS,
    ), (400 if errors else 200)


@publish_bp.route("/batch/<batch_id>")
@login_required
def batch(batch_id: str):
    jobs = batch_jobs(batch_id, current_user.id)
    if not jobs:
        abort(404)
    return render_template("publish_batch.html", jobs=jobs)
