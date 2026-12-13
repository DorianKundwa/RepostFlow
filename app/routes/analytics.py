"""
app/routes/analytics.py - Channel analytics.

  GET  /analytics/          — totals per channel, or one channel's detail (?channel=<id>)
  POST /analytics/refresh   — fetch fresh numbers from YouTube
"""

from __future__ import annotations

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from app.services import analytics_service

analytics_bp = Blueprint("analytics", __name__)


@analytics_bp.route("/")
@login_required
def index():
    rows = [(c, analytics_service.cached(c)) for c in analytics_service.owned_channels(current_user.id)]
    selected_id = request.args.get("channel", type=int)
    selected = next((r for r in rows if r[0].id == selected_id), rows[0] if rows else None)
    channel, data = selected if selected else (None, None)
    peak = max((d.get("views", 0) for d in (data or {}).get("daily", [])), default=0)
    return render_template(
        "analytics.html",
        rows=rows,
        channel=channel,
        data=data,
        peak=peak,
        needs_scope=bool(channel) and not analytics_service.has_analytics_scope(channel.connected_account),
    )


@analytics_bp.route("/refresh", methods=["POST"])
@login_required
def refresh():
    wanted = request.form.get("channel", type=int)
    channels = [
        c for c in analytics_service.owned_channels(current_user.id)
        if wanted is None or c.id == wanted
    ]
    for channel in channels:
        ok, error = analytics_service.refresh(channel)
        if not ok:
            flash(f"{channel.channel_name}: {error}", "danger")
    return redirect(url_for("analytics.index", channel=wanted))
