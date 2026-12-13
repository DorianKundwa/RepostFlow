"""
Stage 10: multi-channel publishing, Shorts, links, analytics and regression tests
for upload-engine bugs.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from werkzeug.security import generate_password_hash

from app import create_app
from app.extensions import db
from app.models import (
    ApplicationSetting,
    AutomationRule,
    ChannelAnalytics,
    ChannelRole,
    ConnectedAccount,
    PublishingHistory,
    SourceType,
    UploadJob,
    UploadStatus,
    User,
    Video,
    VideoStatus,
    YouTubeChannel,
)
from app.services import analytics_service, publish_service, upload_service
from app.services.metadata_rules import clean_tags, clean_title, short_problem
from app.services.video_detector import _names_match, _sanitize_for_matching
from config import DevelopmentConfig


class Config(DevelopmentConfig):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    SQLALCHEMY_ENGINE_OPTIONS = {}
    WTF_CSRF_ENABLED = False


@pytest.fixture
def app():
    application = create_app(config_override=Config)
    with application.app_context():
        yield application
        db.session.remove()
        db.drop_all()


@pytest.fixture
def data(app, tmp_path):
    user = User(username="owner", email="owner@example.test",
                password_hash=generate_password_hash("test-password-123"))
    db.session.add(user)
    db.session.flush()
    account = ConnectedAccount(user_id=user.id, google_account_id="g1", email="g@example.test")
    db.session.add(account)
    db.session.flush()
    channels = []
    for i in (1, 2):
        channel = YouTubeChannel(
            connected_account_id=account.id, channel_id=f"UC_test_{i}",
            channel_name=f"Channel {i}", role=ChannelRole.DESTINATION, is_active=True,
        )
        db.session.add(channel)
        channels.append(channel)
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"clip-bytes")
    video = Video(
        source_type=SourceType.LOCAL_FOLDER, title="My Clip", description="original text",
        tags='["original"]', local_file_path=str(media), width=1080, height=1920,
        duration_seconds=30, status=VideoStatus.READY,
    )
    db.session.add(video)
    db.session.commit()
    return {"user": user, "account": account, "channels": channels, "video": video}


def request_for(data, **changes):
    values = {
        "channel_ids": [c.id for c in data["channels"]], "title": "Shared title",
        "made_for_kids": False, "accept_same_content": True, "privacy": "public",
    }
    values.update(changes)
    return publish_service.PublishRequest(**values)


def publish_jobs(data, **changes):
    batch, errors, _ = publish_service.publish(data["user"].id, data["video"], request_for(data, **changes))
    assert not errors, errors
    return publish_service.batch_jobs(batch, data["user"].id)


def fake_youtube(video_id="new_id"):
    service = MagicMock()
    service.videos().insert.return_value.next_chunk.return_value = (None, {"id": video_id})
    service.playlistItems().list().execute.return_value = {"items": []}
    return service


def run(job_id, service):
    with patch.object(upload_service, "get_youtube_client", return_value=(service, None)), \
         patch.object(upload_service, "MediaFileUpload"):
        return upload_service.execute_upload_job(job_id)


# -- publishing ----------------------------------------------------------

def test_publish_creates_one_job_per_channel_with_own_text(data):
    second = data["channels"][1]
    jobs = publish_jobs(data, overrides={second.id: {"title": "Other title"}}, gap_minutes=60)
    assert [j.upload_title for j in jobs] == ["Shared title", "Other title"]
    assert all(j.is_short and j.metadata_locked for j in jobs)
    assert jobs[0].not_before is None
    assert jobs[1].not_before is not None


@pytest.mark.parametrize("changes, message", [
    ({"made_for_kids": None}, "made for kids"),
    ({"accept_same_content": False}, "several channels"),
    ({"channel_ids": []}, "at least one"),
])
def test_publish_rejects_missing_declarations(data, changes, message):
    batch, errors, _ = publish_service.publish(data["user"].id, data["video"], request_for(data, **changes))
    assert batch is None and UploadJob.query.count() == 0
    assert any(message in e for e in errors)


def test_publish_rejects_long_video_as_short(data):
    data["video"].duration_seconds = 200
    batch, errors, _ = publish_service.publish(data["user"].id, data["video"], request_for(data, format="short"))
    assert batch is None and "3 minutes" in errors[0]


def test_publish_blocks_a_second_copy(data):
    publish_jobs(data)
    batch, errors, _ = publish_service.publish(data["user"].id, data["video"], request_for(data))
    assert batch is None and "already in the queue" in errors[0]


def test_daily_limit(data):
    ApplicationSetting.set("max_daily_uploads_per_channel", "1")
    publish_jobs(data)
    _, errors, _ = publish_service.publish(data["user"].id, data["video"], request_for(data, allow_duplicate=True))
    assert any("daily limit" in e for e in errors)


def test_upload_sends_declarations_and_returns_shorts_link(data):
    release = datetime.now(timezone.utc) + timedelta(days=1)
    job = publish_jobs(data, release_at=release, synthetic_media=True)[0]
    service = fake_youtube()
    assert run(job.id, service) == (True, None)
    body = service.videos().insert.call_args.kwargs["body"]
    assert body["status"]["privacyStatus"] == "private"
    assert body["status"]["publishAt"].endswith("Z")
    assert body["status"]["containsSyntheticMedia"] is True
    assert body["status"]["selfDeclaredMadeForKids"] is False
    # Blank description and tags stay blank instead of copying the library text.
    assert body["snippet"]["description"] == "" and "tags" not in body["snippet"]
    job = db.session.get(UploadJob, job.id)
    assert job.destination_video_url == "https://www.youtube.com/shorts/new_id"


def test_batch_page_and_publish_form(app, data):
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(data["user"].id)
    response = client.post("/publish/", data={
        "video_id": data["video"].id, "channel_ids": [data["channels"][0].id],
        "title": "From the form", "made_for_kids": "no", "privacy": "unlisted",
    })
    assert response.status_code == 302
    assert b"From the form" in client.get(response.headers["Location"]).data
    assert client.get("/publish/").status_code == 200
    assert client.get("/publish/batch/unknown").status_code == 404


# -- upload engine regressions -------------------------------------------

def test_different_video_with_same_title_is_uploaded(data, tmp_path):
    first = publish_jobs(data)[0]
    run(first.id, fake_youtube("one"))
    other = tmp_path / "other.mp4"
    other.write_bytes(b"different-bytes")
    video = Video(source_type=SourceType.LOCAL_FOLDER, title="My Clip", local_file_path=str(other),
                  status=VideoStatus.READY)
    db.session.add(video)
    db.session.commit()
    assert not upload_service.check_duplicate_upload(video, data["channels"][0].id, "Shared title")[0]


def test_same_file_imported_again_is_a_duplicate(data):
    first = publish_jobs(data)[0]
    run(first.id, fake_youtube())
    copy = Video(source_type=SourceType.LOCAL_FOLDER, title="Renamed",
                 local_file_path=data["video"].local_file_path, status=VideoStatus.READY)
    db.session.add(copy)
    db.session.commit()
    assert upload_service.check_duplicate_upload(copy, data["channels"][0].id)[0]


def test_reused_video_id_does_not_inherit_history(data):
    video = data["video"]
    db.session.add(PublishingHistory(video_id=video.id, destination_channel_id=data["channels"][0].id,
                                     upload_status="completed"))
    db.session.commit()
    db.session.delete(video)
    db.session.commit()
    assert PublishingHistory.query.one().video_id is None


def test_deleted_rule_is_not_inherited(data):
    rule = AutomationRule(user_id=data["user"].id, name="r", source_type=SourceType.LOCAL_FOLDER)
    db.session.add(rule)
    db.session.commit()
    job = publish_jobs(data)[0]
    job.automation_rule_id = rule.id
    db.session.commit()
    db.session.delete(rule)
    db.session.commit()
    db.session.expire_all()
    assert db.session.get(UploadJob, job.id).automation_rule_id is None


def test_pause_during_upload_stops_it(data):
    job = publish_jobs(data)[0]
    job_id, user_id = job.id, data["user"].id
    service = fake_youtube()
    progress = MagicMock()
    progress.progress.return_value = 0.5

    def chunk(**_):
        upload_service.pause_job(job_id, user_id)
        return progress, None

    service.videos().insert.return_value.next_chunk.side_effect = chunk
    success, _ = run(job_id, service)
    assert not success
    assert db.session.get(UploadJob, job_id).status == UploadStatus.PAUSED
    assert service.videos().insert.return_value.next_chunk.call_count == 1


def test_quota_error_waits_instead_of_failing(data):
    from googleapiclient.errors import HttpError
    jobs = publish_jobs(data)
    response = MagicMock(status=403, reason="quotaExceeded")
    service = fake_youtube()
    service.videos().insert.side_effect = HttpError(response, b'{"error":{"errors":[{"reason":"quotaExceeded"}]}}')
    for _ in range(5):
        run(jobs[0].id, service)
    db.session.expire_all()
    assert all(j.status == UploadStatus.PENDING and j.not_before for j in UploadJob.query.all())


def test_error_after_upload_does_not_upload_again(data):
    job = publish_jobs(data)[0]
    with patch.object(upload_service, "create_notification", side_effect=RuntimeError("boom")):
        assert run(job.id, fake_youtube()) == (True, None)
    assert db.session.get(UploadJob, job.id).status == UploadStatus.COMPLETED


def test_interrupted_jobs_are_paused_for_review(data):
    job = publish_jobs(data)[0]
    job.status = UploadStatus.UPLOADING
    db.session.commit()
    assert upload_service.recover_interrupted_jobs() == 1
    assert job.status == UploadStatus.PAUSED


@pytest.mark.parametrize("title, stem, expected", [
    ("Top 10 goals", "1", False),
    ("Мой клип", "Другое видео", False),
    ("Summer trip", "summer_trip", True),
    ("Summer trip 2026", "summer_trip_2026_final", True),
])
def test_file_name_matching(title, stem, expected):
    assert _names_match(_sanitize_for_matching(title), _sanitize_for_matching(stem)) is expected


def test_metadata_limits():
    assert clean_title("<b>" + "x" * 200) == "b" + "x" * 99
    assert len(",".join(clean_tags(["a" * 100] + [f"tag{i}" for i in range(200)]))) <= 500
    assert short_problem(1920, 1080, 30)
    assert short_problem(1080, 1080, 180) is None


def test_login_does_not_redirect_off_site(app, data):
    response = app.test_client().post(
        "/auth/login?next=https://evil.example",
        data={"username": "owner", "password": "test-password-123"},
    )
    assert response.status_code == 302 and "evil.example" not in response.headers["Location"]


# -- analytics -----------------------------------------------------------

def test_analytics_refresh_stores_numbers_and_flags(app, data):
    channel = data["channels"][0]
    service = MagicMock()
    service.channels().list().execute.return_value = {
        "items": [{"statistics": {"subscriberCount": "12", "viewCount": "345", "videoCount": "1"},
                   "contentDetails": {"relatedPlaylists": {"uploads": "UU1"}}}]
    }
    service.playlistItems().list().execute.return_value = {"items": [{"contentDetails": {"videoId": "v1"}}]}
    service.videos().list().execute.return_value = {"items": [{
        "id": "v1", "snippet": {"title": "Hello", "publishedAt": "2026-12-01T00:00:00Z"},
        "statistics": {"viewCount": "99"}, "contentDetails": {"duration": "PT30S"},
        "status": {"uploadStatus": "rejected", "rejectionReason": "duplicate", "privacyStatus": "public"},
    }]}
    with patch.object(analytics_service, "get_youtube_client", return_value=(service, None)):
        assert analytics_service.refresh(channel) == (True, None)
    stored = analytics_service.cached(channel)
    assert stored["views"] == 345 and stored["videos"][0]["views"] == 99
    assert "duplicate" in stored["videos"][0]["flags"][0]
    assert "Reconnect" in stored["daily_error"]
    assert ChannelAnalytics.query.count() == 1

    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(data["user"].id)
    page = client.get(f"/analytics/?channel={channel.id}")
    assert page.status_code == 200 and b"Hello" in page.data

    stored_row = ChannelAnalytics.query.one()
    stored_row.payload = stored_row.payload.replace(
        '"daily": []',
        '"daily": [{"day": "2026-12-01", "views": 5, "estimatedMinutesWatched": 9, '
        '"subscribersGained": 2, "subscribersLost": 1}]',
    )
    db.session.commit()
    assert b"Daily views" in client.get(f"/analytics/?channel={channel.id}").data
