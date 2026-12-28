"""Flask application factory for Stock Dog (股狗)."""

from __future__ import annotations

import os

from flask import Flask

from routes.backtest import bp as backtest_bp
from routes.market import bp as market_bp
from routes.rankings import bp as rankings_bp
from routes.stocks import bp as stocks_bp
from routes.strategy import STRATEGY_PRESETS
from routes.strategy import bp as strategy_bp
from routes.sync import bp as sync_bp

# Re-export pure helpers so existing imports and unit tests remain compatible.
from services.chart_service import (
    CANDLE_HOVER_INFO,
    DAILY_DIRECTION_COLORS,
    KLINE_INDICATOR_OPTIONS,
    _daily_change_info,
    _ma,
    _volume_change_directions,
)
from services.market_service import (
    ReturnRow,
    _add_rotation_scores,
    _build_industry_data,
    _build_market_context,
    _percentile_ranks,
)
from services.sync_service import SyncManager

BASE_DIR = os.path.dirname(__file__)
DEFAULT_DB_PATH = os.path.join(BASE_DIR, "data", "stock.db")
DEFAULT_CACHE_DIR = os.path.join(BASE_DIR, ".cache")

__all__ = [
    "BASE_DIR",
    "CANDLE_HOVER_INFO",
    "DAILY_DIRECTION_COLORS",
    "DEFAULT_CACHE_DIR",
    "DEFAULT_DB_PATH",
    "KLINE_INDICATOR_OPTIONS",
    "STRATEGY_PRESETS",
    "ReturnRow",
    "_add_rotation_scores",
    "_build_industry_data",
    "_build_market_context",
    "_daily_change_info",
    "_ma",
    "_percentile_ranks",
    "_volume_change_directions",
    "create_app",
]


def create_app() -> Flask:
    """Create the Flask application and register its modular Blueprints."""
    app = Flask(__name__)
    db_path = os.environ.get("STOCK_DB_PATH", DEFAULT_DB_PATH)
    cache_dir = os.environ.get("STOCK_CACHE_DIR", DEFAULT_CACHE_DIR)

    app.config["BASE_DIR"] = BASE_DIR
    app.config["STOCK_DB_PATH"] = db_path
    app.config["STOCK_CACHE_DIR"] = cache_dir
    app.config["SYNC_MANAGER"] = SyncManager(
        db_path=db_path, cache_dir=cache_dir
    )

    app.register_blueprint(market_bp)
    app.register_blueprint(stocks_bp)
    app.register_blueprint(rankings_bp)
    app.register_blueprint(strategy_bp)
    app.register_blueprint(backtest_bp)
    app.register_blueprint(sync_bp)
    return app


if __name__ == "__main__":
    app = create_app()
    app.run(
        host="127.0.0.1", port=int(os.environ.get("PORT", "5001")), debug=True
    )
