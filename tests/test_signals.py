"""Tests for technical pattern signals and /signals route."""

from __future__ import annotations

import datetime as dt
import os
import tempfile
import unittest

from services.signal_service import evaluate_stock_signals, scan_technical_signals
from stock_db import (
    BarRow,
    db_session,
    upsert_bars,
    upsert_market_overview,
)
from tw_market_data import DailyBar


class SignalEvaluationTests(unittest.TestCase):
    """Verify individual technical signal rules on controlled OHLCV series."""

    def test_detects_new_high_ma_bull_and_rs_strong(self) -> None:
        base = dt.date(2026, 9, 1)
        bars = [
            BarRow(
                date=base + dt.timedelta(days=i),
                open=100.0 + i,
                high=101.0 + i,
                low=99.5 + i,
                close=100.5 + i,
                volume=1_000_000,
            )
            for i in range(60)
        ]
        # Flat index -> stock strongly outperforms over 20 days
        index_closes = {b.date.isoformat(): 20000.0 for b in bars}
        ev = evaluate_stock_signals(bars, index_closes_by_date=index_closes)
        self.assertIsNotNone(ev)
        assert ev is not None
        flags = ev["flags"]
        self.assertIn("high_60", flags)
        self.assertIn("high_30", flags)
        self.assertNotIn("high_90", flags)
        self.assertIn("ma_bull", flags)
        self.assertIn("rs_strong", flags)
        self.assertGreater(float(ev["rs_20"]), 5.0)

    def test_detects_90_day_high_and_shows_highest_tier_badge_only(self) -> None:
        base = dt.date(2026, 7, 1)
        bars = [
            BarRow(
                date=base + dt.timedelta(days=i),
                open=100.0 + i * 0.5,
                high=101.0 + i * 0.5,
                low=99.5 + i * 0.5,
                close=100.5 + i * 0.5,
                volume=1_000_000,
            )
            for i in range(95)
        ]
        ev = evaluate_stock_signals(bars)
        self.assertIsNotNone(ev)
        assert ev is not None
        flags = ev["flags"]
        self.assertIn("high_90", flags)
        self.assertIn("high_60", flags)
        self.assertIn("high_30", flags)
        tag_keys = [k for k, _ in ev["tags"]]  # type: ignore[misc]
        self.assertIn("high_90", tag_keys)
        self.assertNotIn("high_60", tag_keys)
        self.assertNotIn("high_30", tag_keys)

    def test_detects_squeeze_breakout_vol_bull_candle_and_gap_up(self) -> None:
        base = dt.date(2026, 10, 1)
        # 25 flat tight days -> MA5/10/20 spread is 0%
        bars = [
            BarRow(
                date=base + dt.timedelta(days=i),
                open=100.0,
                high=100.5,
                low=99.5,
                close=100.0,
                volume=1_000_000,
            )
            for i in range(25)
        ]
        # Breakout day: gap up (low 102 > prev high 100.5), strong body (102 -> 106), 2x volume
        bars.append(
            BarRow(
                date=base + dt.timedelta(days=25),
                open=102.0,
                high=106.5,
                low=102.0,
                close=106.0,
                volume=2_000_000,
            )
        )
        ev = evaluate_stock_signals(bars)
        self.assertIsNotNone(ev)
        assert ev is not None
        flags = ev["flags"]
        self.assertIn("ma_squeeze_breakout", flags)
        self.assertIn("vol_bull_candle", flags)
        self.assertIn("gap_up", flags)
        self.assertIn("high_60", flags)

    def test_scan_technical_signals_and_route(self) -> None:
        try:
            from app import create_app
        except ImportError:
            self.skipTest("Flask/pandas not available in this Python environment")

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "signals.db")
            now = dt.datetime.now(dt.timezone.utc)
            base = dt.date(2026, 10, 1)
            with db_session(db_path) as conn:
                for i in range(25):
                    d = base + dt.timedelta(days=i)
                    upsert_bars(
                        conn,
                        d,
                        [
                            DailyBar(d, "2330", "台積電", 100, 100.5, 99.5, 100, 1_000_000, "TWSE"),
                            DailyBar(d, "9999", "冷門股", 100, 100.5, 99.5, 100, 10_000, "TWSE"),
                        ],
                        fetched_at=now,
                    )
                    upsert_market_overview(
                        conn,
                        {
                            "date": d.isoformat(),
                            "index_close": 20000.0,
                            "fetched_at": now.isoformat(timespec="seconds"),
                            "source_status": "",
                        },
                    )
                d_last = base + dt.timedelta(days=25)
                upsert_bars(
                    conn,
                    d_last,
                    [
                        DailyBar(d_last, "2330", "台積電", 102, 106.5, 102, 106, 2_000_000, "TWSE"),
                        DailyBar(d_last, "9999", "冷門股", 102, 106.5, 102, 106, 20_000, "TWSE"),
                    ],
                    fetched_at=now,
                )
                upsert_market_overview(
                    conn,
                    {
                        "date": d_last.isoformat(),
                        "index_close": 20000.0,
                        "fetched_at": now.isoformat(timespec="seconds"),
                        "source_status": "",
                    },
                )

                rows, asof, counts = scan_technical_signals(
                    conn, signal="gap_up", min_volume_lots=500
                )
                self.assertEqual(asof, d_last)
                # 9999 filtered out by min_volume_lots=500 (only 20 lots)
                self.assertEqual([r["code"] for r in rows], ["2330"])
                self.assertEqual(counts["gap_up"], 1)

            old_db = os.environ.get("STOCK_DB_PATH")
            os.environ["STOCK_DB_PATH"] = db_path
            try:
                app = create_app()
                client = app.test_client()
                resp = client.get("/signals?signal=all&min_vol=500")
                self.assertEqual(resp.status_code, 200)
                html = resp.get_data(as_text=True)
                self.assertIn("2330", html)
                self.assertIn("跳空缺口", html)
                self.assertIn("帶量長紅", html)
                self.assertIn("糾結突破", html)
                self.assertNotIn("9999", html)
            finally:
                if old_db is None:
                    os.environ.pop("STOCK_DB_PATH", None)
                else:
                    os.environ["STOCK_DB_PATH"] = old_db


if __name__ == "__main__":
    unittest.main()
