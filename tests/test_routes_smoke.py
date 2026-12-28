"""Smoke tests verifying all modular Blueprint routes render without errors."""

from __future__ import annotations

import os
import tempfile
import unittest


class RoutesSmokeTests(unittest.TestCase):
    """Ensure every registered GET endpoint responds without 4xx/5xx/BuildError."""

    def test_all_get_routes_respond_cleanly(self) -> None:
        try:
            from app import create_app
        except ImportError:
            self.skipTest("Flask/pandas not available in this Python environment")

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "smoke.db")
            old_db = os.environ.get("STOCK_DB_PATH")
            os.environ["STOCK_DB_PATH"] = db_path
            try:
                app = create_app()
                client = app.test_client()

                resp_root = client.get("/")
                self.assertEqual(resp_root.status_code, 302)
                self.assertIn("/market", resp_root.headers["Location"])

                get_paths = [
                    "/market",
                    "/market/data",
                    "/gainers",
                    "/turnover",
                    "/vol-up",
                    "/near-ma",
                    "/signals",
                    "/revenue",
                    "/inst",
                    "/inst-otc",
                    "/margin",
                    "/tdcc",
                    "/market-cap",
                    "/kline",
                    "/watchlist",
                    "/api/stocks/search?q=2330",
                    "/strategy",
                    "/backtest",
                    "/sync/status",
                    "/sync/state",
                ]
                for path in get_paths:
                    with self.subTest(path=path):
                        resp = client.get(path)
                        self.assertEqual(
                            resp.status_code,
                            200,
                            f"{path} returned {resp.status_code}",
                        )
            finally:
                if old_db is None:
                    os.environ.pop("STOCK_DB_PATH", None)
                else:
                    os.environ["STOCK_DB_PATH"] = old_db


if __name__ == "__main__":
    unittest.main()
