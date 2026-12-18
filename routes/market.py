"""Market overview, historical data API, and market sync routes."""

from __future__ import annotations

import json

from flask import (
    Blueprint,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from routes import get_db_path
from services.chart_service import _daily_change_info, _volume_change_directions
from services.market_service import _build_industry_data, _build_market_context
from stock_db import (
    db_session,
    latest_market_overview_date,
    select_market_overview,
)

bp = Blueprint("market", __name__)


@bp.get("/")
def index():
    """Redirect the site root to the market overview page."""
    return redirect(url_for("market.market"))


@bp.get("/market")
def market():
    """Render the market overview, recent data, and sector analysis."""
    sync_manager = current_app.config["SYNC_MANAGER"]
    with db_session(get_db_path()) as conn:
        chart_rows = [
            dict(row) for row in reversed(select_market_overview(conn, limit=61))
        ]
        market_change_labels, market_directions = _daily_change_info(
            [
                float(row["index_open"])
                if row["index_open"] is not None
                else None
                for row in chart_rows
            ],
            [float(row["index_close"]) for row in chart_rows],
        )
        market_volume_directions = _volume_change_directions(
            [
                float(row["index_volume"])
                if row["index_volume"] is not None
                else None
                for row in chart_rows
            ]
        )
        for row, label, direction, volume_direction in zip(
            chart_rows,
            market_change_labels,
            market_directions,
            market_volume_directions,
            strict=True,
        ):
            row["daily_change_label"] = label
            row["daily_change_direction"] = direction
            row["volume_change_direction"] = volume_direction

        recent_rows = [dict(row) for row in select_market_overview(conn, limit=5)]
        latest = latest_market_overview_date(conn)
        unavailable = sorted(
            {
                part
                for row in recent_rows
                for part in str(row.get("source_status") or "").split("；")
                if part
            }
        )
        industry_rows, industry_details, industry_latest = _build_industry_data(
            conn
        )
        market_context = _build_market_context(conn)

    return render_template(
        "market.html",
        latest=latest,
        chart_data=json.dumps(chart_rows, ensure_ascii=False, default=str),
        rows=recent_rows,
        unavailable=unavailable,
        sync_state=sync_manager.market_sync_state,
        industry_rows=industry_rows,
        industry_details=industry_details,
        industry_latest=industry_latest,
        market_context=market_context,
    )


@bp.get("/market/data")
def market_data_api():
    """Return a page of historical market-overview data as JSON."""
    page = max(0, int(request.args.get("page", "0")))
    with db_session(get_db_path()) as conn:
        rows = [
            dict(row)
            for row in select_market_overview(conn, limit=20, offset=page * 20)
        ]
    return jsonify({"page": page, "rows": rows, "has_next": len(rows) == 20})


@bp.post("/market/update")
def update_market():
    """Start a market-overview update and redirect to its page."""
    current_app.config["SYNC_MANAGER"].start_market_sync()
    return redirect(url_for("market.market"))
