"""Tests for TDCC shareholding dispersion parsing, DB retention, and routes."""

from __future__ import annotations

import datetime as dt
import os
import tempfile
import unittest
from unittest import mock

from stock_db import (
    db_session,
    list_tdcc_dates,
    select_tdcc_change_rank,
    select_tdcc_for_code,
    upsert_bars,
    upsert_tdcc_holders,
)
from tw_market_data import DailyBar, TdccHolderRow, parse_tdcc_holders_csv


class ParseTdccCsvTests(unittest.TestCase):
    """Verify TDCC Open Data CSV parsing for 400-lot and 1000-lot tiers."""

    def test_parses_bom_csv_and_aggregates_levels(self) -> None:
        csv_text = "\ufeff" + "\n".join(
            [
                "資料日期,證券代號,持股分級,人數,股數,占集保庫存數比例%",
                "20261211,2330,1,1000,500000,5.00",
                "20261211,2330,12,20,1000000,10.00",
                "20261211,2330,13,10,1500000,15.00",
                "20261211,2330,14,5,500000,5.00",
                "20261211,2330,15,15,6500000,65.00",
                "20261211,2330,17,1050,10000000,100.00",
            ]
        )
        data_date, rows = parse_tdcc_holders_csv(csv_text)
        self.assertEqual(data_date, dt.date(2026, 12, 11))
        self.assertEqual(len(rows), 1)

        r = rows[0]
        self.assertEqual(r.code, "2330")
        self.assertEqual(r.total_holders, 1050)
        self.assertEqual(r.total_shares, 10000000)
        self.assertEqual(r.holders_400, 50)
        self.assertEqual(r.shares_400, 9500000)
        self.assertAlmostEqual(r.pct_400, 95.0)
        self.assertEqual(r.holders_1000, 15)
        self.assertEqual(r.shares_1000, 6500000)
        self.assertAlmostEqual(r.pct_1000, 65.0)


class TdccDbAndRoutesTests(unittest.TestCase):
    """Verify 61-day retention, weekly change ranking, and web endpoints."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "tdcc.db")
        self.d_old = dt.date(2026, 9, 1)  # > 61 days before 2026-12-11
        self.d1 = dt.date(2026, 12, 4)
        self.d2 = dt.date(2026, 12, 11)
        now = dt.datetime.now(dt.timezone.utc)

        with db_session(self.db_path) as conn:
            upsert_bars(
                conn,
                self.d2,
                [
                    DailyBar(self.d2, "2330", "台積電", 1000, 1010, 995, 1005, 10000, "TWSE"),
                    DailyBar(self.d2, "2317", "鴻海", 200, 205, 198, 202, 20000, "TWSE"),
                ],
                fetched_at=now,
            )
            upsert_tdcc_holders(
                conn,
                self.d_old,
                [
                    TdccHolderRow(self.d_old, "2330", 1000, 10000000, 40, 8000000, 80.0, 10, 6000000, 60.0),
                ],
                keep_calendar_days=61,
            )
            upsert_tdcc_holders(
                conn,
                self.d1,
                [
                    TdccHolderRow(self.d1, "2330", 1050, 10000000, 48, 8500000, 85.0, 14, 6400000, 64.0),
                    TdccHolderRow(self.d1, "2317", 5000, 10000000, 100, 7000000, 70.0, 30, 5000000, 50.0),
                    # Unlisted TDCC security (not in bars) should be filtered out of rankings
                    TdccHolderRow(self.d1, "000218", 1, 10000000, 1, 10000000, 100.0, 1, 10000000, 100.0),
                ],
                keep_calendar_days=61,
            )
            upsert_tdcc_holders(
                conn,
                self.d2,
                [
                    TdccHolderRow(self.d2, "2330", 1020, 10000000, 52, 8800000, 88.0, 16, 6650000, 66.5),
                    TdccHolderRow(self.d2, "2317", 5100, 10000000, 95, 6800000, 68.0, 28, 4900000, 49.0),
                    TdccHolderRow(self.d2, "000218", 1, 10000000, 1, 10000000, 100.0, 1, 10000000, 100.0),
                ],
                keep_calendar_days=61,
            )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_prunes_rows_older_than_61_days(self) -> None:
        with db_session(self.db_path) as conn:
            dates = list_tdcc_dates(conn, desc=True)
            self.assertEqual(dates, [self.d2, self.d1])

    def test_select_tdcc_for_code_and_change_rank(self) -> None:
        with db_session(self.db_path) as conn:
            hist = select_tdcc_for_code(conn, code="2330", limit=10)
            self.assertEqual(len(hist), 2)
            self.assertAlmostEqual(float(hist[0]["pct_400_diff"]), 3.0)
            self.assertAlmostEqual(float(hist[0]["pct_1000_diff"]), 2.5)
            self.assertEqual(hist[0]["total_holders_diff"], -30)
            self.assertIsNone(hist[1]["pct_400_diff"])

            inc_rows, latest_d, prev_d = select_tdcc_change_rank(
                conn, tier="400", weeks=1, direction="increase"
            )
            self.assertEqual(latest_d, self.d2)
            self.assertEqual(prev_d, self.d1)
            self.assertEqual([r["code"] for r in inc_rows], ["2330"])
            self.assertAlmostEqual(float(inc_rows[0]["pct_diff"]), 3.0)

            dec_rows, _, _ = select_tdcc_change_rank(
                conn, tier="400", weeks=1, direction="decrease"
            )
            self.assertEqual([r["code"] for r in dec_rows], ["2317"])
            self.assertAlmostEqual(float(dec_rows[0]["pct_diff"]), -2.0)

    def test_tdcc_kline_strategy_and_update_routes(self) -> None:
        try:
            from app import create_app
        except ImportError:
            self.skipTest("Flask/pandas not available in this Python environment")

        old_db = os.environ.get("STOCK_DB_PATH")
        os.environ["STOCK_DB_PATH"] = self.db_path
        try:
            app = create_app()
            client = app.test_client()

            # /tdcc ranking page
            resp = client.get("/tdcc?tier=400&weeks=1&dir=increase")
            self.assertEqual(resp.status_code, 200)
            html = resp.get_data(as_text=True)
            self.assertIn("2330", html)
            self.assertIn("+3.00%", html)

            # /kline shows TDCC table
            kline_resp = client.get("/kline?code=2330")
            self.assertEqual(kline_resp.status_code, 200)
            kline_html = kline_resp.get_data(as_text=True)
            self.assertIn("集保大戶持股比例變化", kline_html)
            self.assertIn("+3.00%", kline_html)

            # /strategy filters by TDCC large-holder increase
            strat_resp = client.get(
                "/strategy?tdcc_tier=400&tdcc_weeks=1&tdcc_min_diff=1.0"
            )
            self.assertEqual(strat_resp.status_code, 200)
            strat_html = strat_resp.get_data(as_text=True)
            self.assertIn("2330", strat_html)
            self.assertNotIn("2317", strat_html)

            # POST /tdcc/update mocks fetch and redirects to /tdcc?updated=1
            d3 = dt.date(2026, 12, 18)
            fake_rows = [
                TdccHolderRow(d3, "2330", 1010, 10000000, 55, 9000000, 90.0, 17, 6800000, 68.0),
            ]
            with mock.patch("routes.rankings.fetch_tdcc_holders", return_value=(d3, fake_rows)):
                upd = client.post("/tdcc/update")
                self.assertEqual(upd.status_code, 302)
                self.assertIn("/tdcc?updated=1", upd.headers["Location"])
        finally:
            if old_db is None:
                os.environ.pop("STOCK_DB_PATH", None)
            else:
                os.environ["STOCK_DB_PATH"] = old_db


if __name__ == "__main__":
    unittest.main()
