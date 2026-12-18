"""Database synchronization trigger and status routes."""

from __future__ import annotations

from flask import Blueprint, current_app, jsonify, redirect, render_template, url_for

bp = Blueprint("sync", __name__)


@bp.post("/sync")
def sync():
    """Start a market-data update and redirect to the sync status page."""
    current_app.config["SYNC_MANAGER"].start_db_sync()
    return redirect(url_for("sync.sync_status"))


@bp.get("/sync/status")
def sync_status():
    """Render the market-data synchronization status page."""
    return render_template("sync_status.html")


@bp.get("/sync/state")
def sync_state_api():
    """Return the current sync status and recent log entries as JSON."""
    return jsonify(current_app.config["SYNC_MANAGER"].sync_state_snapshot())
