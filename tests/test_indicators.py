"""Tests for technical indicators (BB, MACD, KD, RSI) and /kline subplots."""

from __future__ import annotations

import datetime as dt
import os
import tempfile
import unittest

from indicators import (
    calculate_bollinger_bands,
    calculate_kd,
    calculate_macd,
    calculate_rsi,
)


class IndicatorCalculationTests(unittest.TestCase):
    """Verify Bollinger Bands, MACD, KD, and RSI on synthetic price series."""

    def test_bollinger_bands_flat_series(self) -> None:
        closes = [100.0] * 25
        bb = calculate_bollinger_bands(closes, period=20, num_std=2.0)
        self.assertIsNone(bb["mid"][18])
        self.assertAlmostEqual(float(bb["mid"][19]), 100.0)
        self.assertAlmostEqual(float(bb["upper"][19]), 100.0)
        self.assertAlmostEqual(float(bb["lower"][19]), 100.0)

    def test_macd_lengths_and_warmup(self) -> None:
        closes = [100.0 + i * 0.5 for i in range(45)]
        macd = calculate_macd(closes, fast=12, slow=26, signal=9)
        self.assertEqual(len(macd["dif"]), 45)
        self.assertEqual(len(macd["dea"]), 45)
        self.assertEqual(len(macd["hist"]), 45)
        # slow=26 warmup: index 24 is None, index 25 is first DIF
        self.assertIsNone(macd["dif"][24])
        self.assertIsNotNone(macd["dif"][25])
        # signal=9 on DIF starting at index 25: first DEA at index 33
        self.assertIsNone(macd["dea"][32])
        self.assertIsNotNone(macd["dea"][33])
        self.assertGreater(float(macd["dif"][-1]), 0.0)

    def test_kd_bounded_and_flat_stays_50(self) -> None:
        highs = [100.0] * 15
        lows = [100.0] * 15
        closes = [100.0] * 15
        kd = calculate_kd(highs, lows, closes, period=9)
        self.assertIsNone(kd["k"][7])
        self.assertAlmostEqual(float(kd["k"][8]), 50.0)
        self.assertAlmostEqual(float(kd["d"][8]), 50.0)

        # Rising series should push K > D > 50
        up_c = [100.0 + i for i in range(20)]
        up_h = [c + 1.0 for c in up_c]
        up_l = [c - 1.0 for c in up_c]
        up_kd = calculate_kd(up_h, up_l, up_c, period=9)
        self.assertGreater(float(up_kd["k"][-1]), float(up_kd["d"][-1]))
        self.assertLessEqual(float(up_kd["k"][-1]), 100.0)

    def test_rsi_monotone_up_is_100_and_down_is_0(self) -> None:
        up = [100.0 + i for i in range(20)]
        rsi_up = calculate_rsi(up, period=14)
        self.assertIsNone(rsi_up[13])
        self.assertAlmostEqual(float(rsi_up[14]), 100.0)

        down = [200.0 - i for i in range(20)]
        rsi_down = calculate_rsi(down, period=14)
        self.assertAlmostEqual(float(rsi_down[14]), 0.0)


class KlineIndicatorRouteTests(unittest.TestCase):
    """Verify /kline renders indicator traces and institutional subplot."""

    def test_kline_renders_all_selected_indicators(self) -> None:
        try:
            from app import create_app
            from stock_db import (
                db_session,
                upsert_bars,
                upsert_institution_trades,
            )
            from tw_market_data import DailyBar, InstitutionTrade
        except ImportError:
            self.skipTest("Flask/pandas not available in this Python environment")

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "kline_ind.db")
            now = dt.datetime.now(dt.timezone.utc)
            base = dt.date(2026, 10, 1)
            with db_session(db_path) as conn:
                for i in range(45):
                    d = base + dt.timedelta(days=i)
                    c = 100.0 + i * 0.4 + (1.5 if i % 2 == 0 else -1.0)
                    upsert_bars(
                        conn,
                        d,
                        [DailyBar(d, "2330", "台積電", c - 0.5, c + 1.5, c - 1.5, c, 10000, "TWSE")],
                        fetched_at=now,
                    )
                    upsert_institution_trades(
                        conn,
                        d,
                        [InstitutionTrade(d, "2330", "台積電", 500000, 100000, -50000, 550000, "TWSE")],
                    )

            old_db = os.environ.get("STOCK_DB_PATH")
            os.environ["STOCK_DB_PATH"] = db_path
            try:
                app = create_app()
                client = app.test_client()

                import json
                import re

                resp = client.get(
                    "/kline?code=2330&ind=bb&ind=inst&ind=macd&ind=kd&ind=rsi"
                )
                self.assertEqual(resp.status_code, 200)
                html = resp.get_data(as_text=True)
                match = re.search(
                    r"const fig = JSON\.parse\((\".*?\")\);", html, re.DOTALL
                )
                self.assertIsNotNone(match, "Expected Plotly JSON payload in HTML")
                fig_obj = json.loads(json.loads(match.group(1)))
                trace_names = {t.get("name") for t in fig_obj.get("data", [])}
                for expected in (
                    "BB上軌",
                    "BB下軌",
                    "外資(張)",
                    "投信(張)",
                    "自營商(張)",
                    "三大合計(張)",
                    "MACD柱",
                    "DIF",
                    "DEA",
                    "K(9)",
                    "D(9)",
                    "RSI(14)",
                ):
                    self.assertIn(expected, trace_names)
            finally:
                if old_db is None:
                    os.environ.pop("STOCK_DB_PATH", None)
                else:
                    os.environ["STOCK_DB_PATH"] = old_db


class StrategyKdFilterTests(unittest.TestCase):
    """Verify /strategy KD(9,3,3) filter and KD瘋狗 preset."""

    def _build_temp_db(self, db_path: str) -> None:
        from stock_db import db_session, upsert_bars
        from tw_market_data import DailyBar

        now = dt.datetime.now(dt.timezone.utc)
        base = dt.date(2026, 10, 1)
        dates = [base + dt.timedelta(days=i) for i in range(25)]

        with db_session(db_path) as conn:
            for i, d in enumerate(dates):
                bars: list[DailyBar] = []

                # 1101: steadily rising with close == high (RSV=100 every day)
                c1 = 100.0 + i * 2.0
                bars.append(DailyBar(d, "1101", "強勢股", c1 - 1.0, c1, c1 - 2.0, c1, 1000, "TWSE"))

                # 1102: flat prices (K=50, D=50)
                bars.append(DailyBar(d, "1102", "盤整股", 100.0, 100.0, 100.0, 100.0, 1000, "TWSE"))

                # 1103: rises sharply only on the last 2 days (streak < 3 for both > 80)
                if i < 23:
                    c3 = 100.0
                    bars.append(DailyBar(d, "1103", "短彈股", 100.0, 100.0, 100.0, c3, 1000, "TWSE"))
                else:
                    c3 = 100.0 + (i - 22) * 10.0
                    bars.append(DailyBar(d, "1103", "短彈股", c3 - 1.0, c3, c3 - 2.0, c3, 1000, "TWSE"))

                # 1104: rising sharply earlier, but missing bar on the latest day (stale)
                if i < 24:
                    c4 = 100.0 + i * 2.0
                    bars.append(DailyBar(d, "1104", "停牌股", c4 - 1.0, c4, c4 - 2.0, c4, 1000, "TWSE"))

                # 1105: steadily falling with close == low (RSV=0 every day)
                c5 = 200.0 - i * 2.0
                bars.append(DailyBar(d, "1105", "弱勢股", c5 + 1.0, c5 + 2.0, c5, c5, 1000, "TWSE"))

                upsert_bars(conn, d, bars, fetched_at=now)

    def test_strategy_kd_filters_and_mad_dog_preset(self) -> None:
        try:
            from app import create_app
        except ImportError:
            self.skipTest("Flask/pandas not available in this Python environment")

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "strategy_kd.db")
            self._build_temp_db(db_path)

            old_db = os.environ.get("STOCK_DB_PATH")
            os.environ["STOCK_DB_PATH"] = db_path
            try:
                app = create_app()
                client = app.test_client()

                # 1. /strategy renders KD瘋狗 preset and KD form fields
                resp_home = client.get("/strategy")
                self.assertEqual(resp_home.status_code, 200)
                html_home = resp_home.get_data(as_text=True)
                self.assertIn("KD瘋狗", html_home)
                for field in ('name="kd_target"', 'name="kd_op"', 'name="kd_val"', 'name="kd_days"'):
                    self.assertIn(field, html_home)

                # 2. KD瘋狗 preset matches only 1101 (both K & D > 80 for >= 3 consecutive days)
                resp_mad = client.get(
                    "/strategy?preset=kd_mad_dog&kd_target=both&kd_op=gt&kd_val=80&kd_days=3"
                )
                self.assertEqual(resp_mad.status_code, 200)
                html_mad = resp_mad.get_data(as_text=True)
                for header in ("K(9)", "D(9)", "KD連續達標(天)"):
                    self.assertIn(header, html_mad)
                self.assertIn("1101", html_mad)
                self.assertNotIn("1102", html_mad)
                self.assertNotIn("1103", html_mad)
                self.assertNotIn("1104", html_mad)
                self.assertNotIn("1105", html_mad)

                # 3. Oversold filter matches only 1105 (both K & D < 20 for >= 2 days)
                resp_low = client.get(
                    "/strategy?kd_target=both&kd_op=lt&kd_val=20&kd_days=2"
                )
                self.assertEqual(resp_low.status_code, 200)
                html_low = resp_low.get_data(as_text=True)
                self.assertIn("1105", html_low)
                self.assertNotIn("1101", html_low)
                self.assertNotIn("1102", html_low)
                self.assertNotIn("1103", html_low)
                self.assertNotIn("1104", html_low)

                # 4. Single-line target filter with kd_val=0 and omitted kd_days (defaults to 1)
                resp_zero = client.get("/strategy?kd_target=k&kd_op=gte&kd_val=0")
                self.assertEqual(resp_zero.status_code, 200)
                html_zero = resp_zero.get_data(as_text=True)
                self.assertIn("K(9)", html_zero)
                self.assertIn("1101", html_zero)
                self.assertIn("1102", html_zero)
                self.assertIn("1103", html_zero)
                self.assertNotIn("1104", html_zero)
                self.assertIn("1105", html_zero)
            finally:
                if old_db is None:
                    os.environ.pop("STOCK_DB_PATH", None)
                else:
                    os.environ["STOCK_DB_PATH"] = old_db


class StrategyMacdCrossTests(unittest.TestCase):
    """Verify /strategy MACD(12,26,9) golden/death cross checkboxes and KD+MACD presets."""

    @staticmethod
    def _build_kd_high_golden_cross() -> list[tuple[float, float, float]]:
        """Return (high, low, close) bars ending on a MACD golden cross with K>80 & D>80."""
        closes = (
            [100.0] * 20
            + [100.0 + i * 1.0 for i in range(18)]
            + [117.0 - i * 0.8 for i in range(1, 15)]
        )
        for _ in range(40):
            closes.append(closes[-1] + 0.6)
            if len(closes) >= 35:
                macd = calculate_macd(closes, fast=12, slow=26, signal=9)
                dif, dea = macd["dif"], macd["dea"]
                if (
                    dif[-2] is not None
                    and dea[-2] is not None
                    and dif[-1] is not None
                    and dea[-1] is not None
                    and dif[-2] <= dea[-2]
                    and dif[-1] > dea[-1]
                ):
                    highs = [c for c in closes]
                    lows = [c - 2.0 for c in closes]
                    kd = calculate_kd(highs, lows, closes, period=9)
                    if (
                        kd["k"][-1] is not None
                        and kd["d"][-1] is not None
                        and kd["k"][-1] > 80.0
                        and kd["d"][-1] > 80.0
                    ):
                        return list(zip(highs, lows, closes, strict=True))
        raise AssertionError("Failed to construct KD>80 + MACD golden cross series")

    @staticmethod
    def _build_kd_low_golden_cross() -> list[tuple[float, float, float]]:
        """Return (high, low, close) bars ending on a MACD golden cross with K<20 & D<20."""
        closes = [200.0] * 25
        for _ in range(12):
            closes.append(closes[-1] - 6.0)
        for _ in range(50):
            closes.append(closes[-1])
            if len(closes) >= 35:
                macd = calculate_macd(closes, fast=12, slow=26, signal=9)
                dif, dea = macd["dif"], macd["dea"]
                if (
                    dif[-2] is not None
                    and dea[-2] is not None
                    and dif[-1] is not None
                    and dea[-1] is not None
                    and dif[-2] <= dea[-2]
                    and dif[-1] > dea[-1]
                ):
                    # Highs above close keep RSV near 0 during flat stabilization so KD stays < 20
                    highs = [c + 10.0 for c in closes]
                    lows = [c for c in closes]
                    kd = calculate_kd(highs, lows, closes, period=9)
                    if (
                        kd["k"][-1] is not None
                        and kd["d"][-1] is not None
                        and kd["k"][-1] < 20.0
                        and kd["d"][-1] < 20.0
                    ):
                        return list(zip(highs, lows, closes, strict=True))
        raise AssertionError("Failed to construct KD<20 + MACD golden cross series")

    @staticmethod
    def _build_death_cross() -> list[tuple[float, float, float]]:
        """Return (high, low, close) bars ending on a MACD death cross."""
        closes = [100.0] * 20 + [100.0 + i * 1.5 for i in range(20)]
        for _ in range(30):
            closes.append(closes[-1] - 2.0)
            if len(closes) >= 35:
                macd = calculate_macd(closes, fast=12, slow=26, signal=9)
                dif, dea = macd["dif"], macd["dea"]
                if (
                    dif[-2] is not None
                    and dea[-2] is not None
                    and dif[-1] is not None
                    and dea[-1] is not None
                    and dif[-2] >= dea[-2]
                    and dif[-1] < dea[-1]
                ):
                    highs = [c + 2.0 for c in closes]
                    lows = [c for c in closes]
                    return list(zip(highs, lows, closes, strict=True))
        raise AssertionError("Failed to construct MACD death cross series")

    def _build_temp_db(self, db_path: str) -> None:
        from stock_db import db_session, upsert_bars
        from tw_market_data import DailyBar

        now = dt.datetime.now(dt.timezone.utc)
        s_high = self._build_kd_high_golden_cross()
        s_low = self._build_kd_low_golden_cross()
        s_death = self._build_death_cross()

        max_len = max(len(s_high), len(s_low), len(s_death), 45)
        base = dt.date(2026, 9, 1)
        dates = [base + dt.timedelta(days=i) for i in range(max_len)]

        def _pad(series: list[tuple[float, float, float]]) -> list[tuple[float, float, float]]:
            pad_len = max_len - len(series)
            if pad_len <= 0:
                return series
            h0, l0, c0 = series[0]
            return [(h0, l0, c0)] * pad_len + series

        s_high_p = _pad(s_high)
        s_low_p = _pad(s_low)
        s_death_p = _pad(s_death)

        # Re-verify padded series still satisfy target conditions on the final bar
        for label, s_chk, kd_check in (
            ("2101", s_high_p, lambda k, d: k > 80.0 and d > 80.0),
            ("2102", s_low_p, lambda k, d: k < 20.0 and d < 20.0),
        ):
            hs, ls, cs = zip(*s_chk, strict=True)
            m = calculate_macd(cs, fast=12, slow=26, signal=9)
            kd = calculate_kd(hs, ls, cs, period=9)
            self.assertLessEqual(float(m["dif"][-2]), float(m["dea"][-2]), label)
            self.assertGreater(float(m["dif"][-1]), float(m["dea"][-1]), label)
            self.assertTrue(kd_check(float(kd["k"][-1]), float(kd["d"][-1])), label)

        _, _, cs_death = zip(*s_death_p, strict=True)
        m_d = calculate_macd(cs_death, fast=12, slow=26, signal=9)
        self.assertGreaterEqual(float(m_d["dif"][-2]), float(m_d["dea"][-2]))
        self.assertLess(float(m_d["dif"][-1]), float(m_d["dea"][-1]))

        with db_session(db_path) as conn:
            for i, d in enumerate(dates):
                h1, l1, c1 = s_high_p[i]
                h2, l2, c2 = s_low_p[i]
                h3, l3, c3 = s_death_p[i]
                bars: list[DailyBar] = [
                    DailyBar(d, "2101", "高檔金叉", c1 - 0.5, h1, l1, c1, 1000, "TWSE"),
                    DailyBar(d, "2102", "低檔金叉", c2 + 0.5, h2, l2, c2, 1000, "TWSE"),
                    DailyBar(d, "2103", "死亡交叉股", c3 + 0.5, h3, l3, c3, 1000, "TWSE"),
                    DailyBar(d, "2104", "盤整股", 100.0, 100.0, 100.0, 100.0, 1000, "TWSE"),
                ]
                # 2105: stale copy of 2101 missing the latest asof bar
                if i < max_len - 1:
                    bars.append(
                        DailyBar(d, "2105", "停牌金叉", c1 - 0.5, h1, l1, c1, 1000, "TWSE")
                    )
                upsert_bars(conn, d, bars, fetched_at=now)

    def test_strategy_macd_cross_checkboxes_and_kd_presets(self) -> None:
        try:
            from app import create_app
        except ImportError:
            self.skipTest("Flask/pandas not available in this Python environment")

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "strategy_macd.db")
            self._build_temp_db(db_path)

            old_db = os.environ.get("STOCK_DB_PATH")
            os.environ["STOCK_DB_PATH"] = db_path
            try:
                app = create_app()
                client = app.test_client()

                # 1. /strategy renders both new presets and MACD checkboxes
                resp_home = client.get("/strategy")
                self.assertEqual(resp_home.status_code, 200)
                html_home = resp_home.get_data(as_text=True)
                self.assertIn("強勢主升共振（KD&gt;80＋MACD金叉）", html_home)
                self.assertIn("低檔築底翻多（KD&lt;20＋MACD金叉）", html_home)
                self.assertIn('name="macd_golden"', html_home)
                self.assertIn('name="macd_death"', html_home)

                # 2. Golden cross checkbox matches 2101 and 2102 only
                resp_gold = client.get("/strategy?macd_golden=1")
                self.assertEqual(resp_gold.status_code, 200)
                html_gold = resp_gold.get_data(as_text=True)
                for header in ("MACD交叉", "DIF", "DEA", "OSC", "黃金交叉"):
                    self.assertIn(header, html_gold)
                self.assertIn("2101", html_gold)
                self.assertIn("2102", html_gold)
                self.assertNotIn("2103", html_gold)
                self.assertNotIn("2104", html_gold)
                self.assertNotIn("2105", html_gold)

                # 3. Death cross checkbox matches 2103 only
                resp_death = client.get("/strategy?macd_death=1")
                self.assertEqual(resp_death.status_code, 200)
                html_death = resp_death.get_data(as_text=True)
                self.assertIn("死亡交叉", html_death)
                self.assertIn("2103", html_death)
                self.assertNotIn("2101", html_death)
                self.assertNotIn("2102", html_death)
                self.assertNotIn("2104", html_death)
                self.assertNotIn("2105", html_death)

                # 4. Both checkboxes match either golden or death cross
                resp_both = client.get("/strategy?macd_golden=1&macd_death=1")
                self.assertEqual(resp_both.status_code, 200)
                html_both = resp_both.get_data(as_text=True)
                self.assertIn("2101", html_both)
                self.assertIn("2102", html_both)
                self.assertIn("2103", html_both)
                self.assertNotIn("2104", html_both)
                self.assertNotIn("2105", html_both)

                # 5. Preset: KD > 80 + MACD golden cross matches only 2101
                resp_high = client.get(
                    "/strategy?preset=kd_high_macd_golden&kd_target=both&kd_op=gt&kd_val=80&kd_days=1&macd_golden=1"
                )
                self.assertEqual(resp_high.status_code, 200)
                html_high = resp_high.get_data(as_text=True)
                self.assertIn("2101", html_high)
                self.assertNotIn("2102", html_high)
                self.assertNotIn("2103", html_high)
                self.assertNotIn("2104", html_high)
                self.assertNotIn("2105", html_high)

                # 6. Preset: KD < 20 + MACD golden cross matches only 2102
                resp_low = client.get(
                    "/strategy?preset=kd_low_macd_golden&kd_target=both&kd_op=lt&kd_val=20&kd_days=1&macd_golden=1"
                )
                self.assertEqual(resp_low.status_code, 200)
                html_low = resp_low.get_data(as_text=True)
                self.assertIn("2102", html_low)
                self.assertNotIn("2101", html_low)
                self.assertNotIn("2103", html_low)
                self.assertNotIn("2104", html_low)
                self.assertNotIn("2105", html_low)
            finally:
                if old_db is None:
                    os.environ.pop("STOCK_DB_PATH", None)
                else:
                    os.environ["STOCK_DB_PATH"] = old_db


if __name__ == "__main__":
    unittest.main()
