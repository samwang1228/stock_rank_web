"""Flask Blueprint registrations and shared request helpers."""

from __future__ import annotations

import datetime as dt

from flask import current_app

from stock_db import db_session, latest_trading_date


def get_db_path() -> str:
    """Return the configured SQLite database path for the active Flask app."""
    return str(current_app.config["STOCK_DB_PATH"])


def get_cache_dir() -> str:
    """Return the configured cache directory for the active Flask app."""
    return str(current_app.config["STOCK_CACHE_DIR"])


def get_db_latest_date() -> dt.date | None:
    """Return the latest trading date stored in the active database."""
    with db_session(get_db_path()) as conn:
        return latest_trading_date(conn)
