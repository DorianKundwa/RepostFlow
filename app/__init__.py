"""
app/__init__.py - Application factory for RepostFlow.

Creates and configures the Flask application, registers extensions,
blueprints, and sets up logging and storage directories.
"""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

from flask import Flask

from config import get_config
from app.extensions import db, login_manager, csrf


def create_app(config_override=None) -> Flask:
    """
    Application factory.

    Args:
        config_override: Optional config class to use instead of the
                         environment-selected one. Useful in tests.

    Returns:
        Configured Flask application instance.
    """
    app = Flask(__name__, instance_relative_config=False)

    # ---------------------------------------------------------------- #
    # Configuration                                                      #
    # ---------------------------------------------------------------- #
    cfg = config_override or get_config()
    app.config.from_object(cfg)

    # ---------------------------------------------------------------- #
    # Ensure required directories exist                                  #
    # ---------------------------------------------------------------- #
    _ensure_directories(app)

    # ---------------------------------------------------------------- #
    # Logging                                                            #
    # ---------------------------------------------------------------- #
    _configure_logging(app)

    # ---------------------------------------------------------------- #
    # Extensions                                                         #
    # ---------------------------------------------------------------- #
    db.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)

    # Flask-Login user loader
    from app.models import User

    @login_manager.user_loader
    def load_user(user_id: str):
        return db.session.get(User, int(user_id))

    # ---------------------------------------------------------------- #
    # Blueprints                                                         #
    # ---------------------------------------------------------------- #
    _register_blueprints(app)
    _register_template_context(app)

    if app.config.get("TRUST_PROXY"):
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    # ---------------------------------------------------------------- #
    # Security Hardening Headers                                         #
    # ---------------------------------------------------------------- #
    _register_security_headers(app)

    # ---------------------------------------------------------------- #
    # Database initialisation                                            #
    # ---------------------------------------------------------------- #
    with app.app_context():
        db.create_all()
        _migrate_database_schema(app)
        _seed_default_settings(app)

    app.logger.info("RepostFlow started (env=%s)", os.environ.get("FLASK_ENV", "development"))
    return app


# ------------------------------------------------------------------ #
# Private helpers                                                     #
# ------------------------------------------------------------------ #

def _ensure_directories(app: Flask) -> None:
    """Create storage and log directories if they do not exist."""
    dirs = [
        app.config["STORAGE_DIR"],
        app.config["VIDEOS_DIR"],
        app.config["THUMBNAILS_DIR"],
        app.config["TEMP_DIR"],
        app.config["CREDENTIALS_DIR"],
        app.config["LOGS_DIR"],
        app.config["BASE_DIR"] / "instance",
    ]
    for d in dirs:
        Path(d).mkdir(parents=True, exist_ok=True)


def _configure_logging(app: Flask) -> None:
    """Set up console + rotating-file logging."""
    log_level = getattr(logging, app.config.get("LOG_LEVEL", "INFO"), logging.INFO)
    log_file = Path(app.config["LOGS_DIR"]) / "repostflow.log"

    formatter = logging.Formatter(
        "[%(asctime)s] %(levelname)s in %(module)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Rotating file handler (10 MB per file, keep 5)
    file_handler = RotatingFileHandler(log_file, maxBytes=10_485_760, backupCount=5)
    file_handler.setFormatter(formatter)
    file_handler.setLevel(log_level)

    # Console handler
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    console_handler.setLevel(log_level)

    root = logging.getLogger()
    root.setLevel(log_level)
    # Avoid duplicate handlers when Flask reloader restarts the process.
    if not root.handlers:
        root.addHandler(file_handler)
        root.addHandler(console_handler)

    app.logger.setLevel(log_level)


def _register_blueprints(app: Flask) -> None:
    """Import and register all route blueprints."""
    from app.routes.dashboard import dashboard_bp
    from app.routes.channels import channels_bp
    from app.routes.videos import videos_bp
    from app.routes.automation import automation_bp
    from app.routes.uploads import uploads_bp
    from app.routes.settings import settings_bp
    from app.routes.auth import auth_bp
    from app.routes.oauth import oauth_bp
    from app.routes.publish import publish_bp
    from app.routes.analytics import analytics_bp

    app.register_blueprint(dashboard_bp)
    app.register_blueprint(channels_bp, url_prefix="/channels")
    app.register_blueprint(videos_bp, url_prefix="/videos")
    app.register_blueprint(automation_bp, url_prefix="/automation")
    app.register_blueprint(uploads_bp, url_prefix="/uploads")
    app.register_blueprint(settings_bp, url_prefix="/settings")
    app.register_blueprint(auth_bp, url_prefix="/auth")
    app.register_blueprint(oauth_bp, url_prefix="/oauth")
    app.register_blueprint(publish_bp, url_prefix="/publish")
    app.register_blueprint(analytics_bp, url_prefix="/analytics")


def _register_template_context(app: Flask) -> None:
    """Give every page the notification menu data."""
    from flask_login import current_user
    from app.models import Notification, UploadJob, UploadStatus

    @app.context_processor
    def notification_context():
        if not current_user.is_authenticated:
            return {}
        query = Notification.query.filter_by(user_id=current_user.id, is_read=False)
        open_uploads = UploadJob.query.filter(
            UploadJob.status.in_([UploadStatus.PENDING, UploadStatus.UPLOADING, UploadStatus.PROCESSING])
        ).count()
        return {
            "open_uploads": open_uploads,
            "unread_count": query.count(),
            "notifications": query.order_by(Notification.created_at.desc()).limit(20).all(),
        }

def _migrate_database_schema(app: Flask) -> None:
    """Add columns introduced after a database was created, then repair old data."""
    from sqlalchemy import inspect, text

    additions = {
        "automation_rule": {"prevent_duplicates": "BOOLEAN NOT NULL DEFAULT 1"},
        "video": {"content_hash": "VARCHAR(64)"},
        "publishing_history": {"content_hash": "VARCHAR(64)", "source_youtube_id": "VARCHAR(255)"},
        "upload_job": {
            "category_id": "VARCHAR(10)",
            "is_short": "BOOLEAN NOT NULL DEFAULT 0",
            "made_for_kids": "BOOLEAN NOT NULL DEFAULT 0",
            "contains_synthetic_media": "BOOLEAN NOT NULL DEFAULT 0",
            "notify_subscribers": "BOOLEAN NOT NULL DEFAULT 1",
            "set_thumbnail": "BOOLEAN NOT NULL DEFAULT 1",
            "allow_duplicate": "BOOLEAN NOT NULL DEFAULT 0",
            "metadata_locked": "BOOLEAN NOT NULL DEFAULT 0",
            "batch_id": "VARCHAR(36)",
            "publish_at": "DATETIME",
            "not_before": "DATETIME",
        },
    }
    added = []
    inspector = inspect(db.engine)
    with db.engine.begin() as conn:
        for table, columns in additions.items():
            existing = {c["name"] for c in inspector.get_columns(table)}
            for name, ddl in columns.items():
                if name not in existing:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
                    added.append(f"{table}.{name}")

        if "upload_job.metadata_locked" in added:
            conn.execute(text("UPDATE upload_job SET metadata_locked = 1 WHERE automation_rule_id IS NOT NULL"))

        # Clear references to rows that no longer exist (IDs get reused).
        for table, column, target in (
            ("publishing_history", "video_id", "video"),
            ("publishing_history", "upload_job_id", "upload_job"),
            ("upload_job", "automation_rule_id", "automation_rule"),
        ):
            conn.execute(text(
                f"UPDATE {table} SET {column} = NULL WHERE {column} IS NOT NULL "
                f"AND {column} NOT IN (SELECT id FROM {target})"
            ))

    if added:
        app.logger.info("Migrated schema: added %s", ", ".join(added))
        _backfill_content_hashes()


def _backfill_content_hashes() -> None:
    """Fingerprint existing library files so duplicate detection covers them."""
    from app.models import PublishingHistory, Video
    from app.services.media_service import file_fingerprint

    for video in Video.query.filter(Video.content_hash.is_(None)).all():
        video.content_hash = file_fingerprint(video.local_file_path)
    db.session.flush()
    for record in PublishingHistory.query.filter(PublishingHistory.video_id.isnot(None)).all():
        video = db.session.get(Video, record.video_id)
        if video:
            record.content_hash = record.content_hash or video.content_hash
            record.source_youtube_id = record.source_youtube_id or video.youtube_video_id
    db.session.commit()


def _seed_default_settings(app: Flask) -> None:
    """
    Insert default ApplicationSetting rows on first run.
    Uses INSERT OR IGNORE semantics: safe to call on every startup.
    """
    from app.models import ApplicationSetting

    defaults = [
        ("app_name", "RepostFlow", "Application display name", "string"),
        ("default_privacy", app.config.get("DEFAULT_PRIVACY", "private"), "Default upload privacy", "string"),
        ("max_concurrent_uploads", str(app.config.get("MAX_CONCURRENT_UPLOADS", 2)), "Max simultaneous uploads", "int"),
        ("youtube_poll_interval", str(app.config.get("YOUTUBE_POLL_INTERVAL", 300)), "YouTube poll interval (seconds)", "int"),
        ("auto_copy_metadata", "true", "Automatically copy metadata when reposting", "bool"),
        ("auto_copy_thumbnail", "true", "Automatically copy thumbnail when reposting", "bool"),
        ("prevent_duplicate_uploads", "true", "Prevent uploading the same video multiple times to the same destination channel", "bool"),
        ("max_upload_retries", "3", "Maximum upload retry attempts", "int"),
        ("max_daily_uploads_per_channel", "10", "Publish page: uploads per channel per 24 hours", "int"),
        ("log_level", app.config.get("LOG_LEVEL", "INFO"), "Logging level", "string"),
    ]

    for key, value, description, vtype in defaults:
        existing = ApplicationSetting.query.filter_by(key=key).first()
        if existing is None:
            db.session.add(ApplicationSetting(
                key=key, value=value, description=description, value_type=vtype
            ))

    db.session.commit()


def _register_security_headers(app: Flask) -> None:
    """Attach enterprise security headers to all HTTP responses."""
    @app.after_request
    def set_security_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "geolocation=(), camera=(), microphone=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "font-src 'self' https://cdn.jsdelivr.net; "
            "img-src 'self' data: https:; "
            "media-src 'self' blob:; "
            "connect-src 'self'; "
            "frame-ancestors 'self';"
        )
        return response
