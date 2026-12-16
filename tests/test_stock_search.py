"""Tests for stock code/name search, autocomplete API, and /kline lookup."""

from __future__ import annotations

import datetime as dt
import os
import tempfile
import unittest

from stock_db import (
    db_session,
    resolve_watchlist_code,
    search_stocks,
    upsert_bars,
)
from tw_market_data import DailyBar


class StockSearchTests(unittest.TestCase):
    """Verify code/name resolution, candidate search, and web routes."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "search.db")
        d1 = dt.date(2026, 12, 14)
        now = dt.datetime.now(dt.timezone.utc)
        with db_session(self.db_path) as conn:
            upsert_bars(
                conn,
                d1,
                [
                    DailyBar(d1, "2330", "台積電", 1000, 1010, 995, 1005, 10000, "TWSE"),
                    DailyBar(d1, "2303", "聯電", 50, 51, 49.5, 50.5, 20000, "TWSE"),
                    DailyBar(d1, "2454", "聯發科", 1300, 1320, 1290, 1310, 5000, "TWSE"),
                    DailyBar(d1, "00631L", "元大台灣50正2", 200, 205, 198, 204, 8000, "TWSE"),
                ],
                fetched_at=now,
            )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_resolve_and_search_stocks(self) -> None:
        with db_session(self.db_path) as conn:
            self.assertEqual(resolve_watchlist_code(conn, "2330"), ("2330", "台積電"))
            self.assertEqual(resolve_watchlist_code(conn, "台積電"), ("2330", "台積電"))
            self.assertEqual(resolve_watchlist_code(conn, "2330 台積電"), ("2330", "台積電"))
            self.assertEqual(resolve_watchlist_code(conn, "00631L"), ("00631L", "元大台灣50正2"))
            self.assertEqual(resolve_watchlist_code(conn, "聯"), (None, None))

            matches = search_stocks(conn, "聯")
            self.assertEqual([m["code"] for m in matches], ["2303", "2454"])

    def test_kline_name_search_candidates_and_autocomplete_api(self) -> None:
        try:
            from app import create_app
        except ImportError:
            self.skipTest("Flask/pandas not available in this Python environment")

        old_db = os.environ.get("STOCK_DB_PATH")
        os.environ["STOCK_DB_PATH"] = self.db_path
        try:
            app = create_app()
            client = app.test_client()

            # Exact Chinese name resolves directly to chart
            resp_exact = client.get("/kline?code=台積電")
            self.assertEqual(resp_exact.status_code, 200)
            html_exact = resp_exact.get_data(as_text=True)
            self.assertIn("2330 台積電", html_exact)
            self.assertIn("Plotly.newPlot", html_exact)

            # Autocomplete option format "2330 台積電" resolves directly
            resp_auto = client.get("/kline?code=2330+台積電")
            self.assertEqual(resp_auto.status_code, 200)
            self.assertIn("Plotly.newPlot", resp_auto.get_data(as_text=True))

            # Ambiguous partial name shows clickable candidate list
            resp_multi = client.get("/kline?code=聯")
            self.assertEqual(resp_multi.status_code, 200)
            html_multi = resp_multi.get_data(as_text=True)
            self.assertIn("找到多筆符合「聯」的股票", html_multi)
            self.assertIn("2303 聯電", html_multi)
            self.assertIn("2454 聯發科", html_multi)

            # Autocomplete JSON endpoint
            resp_api = client.get("/api/stocks/search?q=台")
            self.assertEqual(resp_api.status_code, 200)
            items = resp_api.get_json()["items"]
            self.assertEqual([i["code"] for i in items], ["2330", "00631L"])
        finally:
            if old_db is None:
                os.environ.pop("STOCK_DB_PATH", None)
            else:
                os.environ["STOCK_DB_PATH"] = old_db


if __name__ == "__main__":
    unittest.main()
