"""Tests for per-stock margin/short-sale parsing, storage, and strategy filters."""

from __future__ import annotations

import datetime as dt
import os
import tempfile
import unittest

from unittest import mock

from stock_db import (
    db_session,
    select_margin_change_candidates,
    select_margin_rank,
    select_market_overview,
    select_short_margin_ratio_candidates,
    select_stock_margin_for_code,
    upsert_bars,
    upsert_market_overview,
    upsert_stock_margin,
)
from tw_market_data import (
    DailyBar,
    MarginTrade,
    _load_or_fetch_json,
    clear_memory_cache,
    fetch_twse_margin_payload,
    parse_twse_margin_trades,
)


class ParseTwseMarginTradesTests(unittest.TestCase):
    """Verify TWSE MI_MARGN payload parsing into per-stock margin records."""

    def test_parses_stock_table_and_skips_market_summary_table(self) -> None:
        payload = {
            "stat": "OK",
            "date": "20261214",
            "tables": [
                {
                    "title": "115年12月14日 信用交易統計",
                    "fields": ["項目", "買進", "賣出", "現金(券)償還", "前日餘額", "今日餘額"],
                    "data": [["融資(交易單位)", "100", "90", "0", "1,000", "1,010"]],
                },
                {
                    "title": "115年12月14日 融資融券彙總 (全部)",
                    "fields": [
                        "代號",
                        "名稱",
                        "買進",
                        "賣出",
                        "現金償還",
                        "前日餘額",
                        "今日餘額",
                        "次一營業日限額",
                        "買進",
                        "賣出",
                        "現券償還",
                        "前日餘額",
                        "今日餘額",
                        "次一營業日限額",
                        "資券互抵",
                        "註記",
                    ],
                    "data": [
                        [
                            "2330",
                            "台積電",
                            "100",
                            "250",
                            "0",
                            "20,000",
                            "19,850",
                            "6,000,000",
                            "10",
                            "60",
                            "0",
                            "1,000",
                            "1,050",
                            "6,000,000",
                            "15",
                            " ",
                        ],
                        [
                            "0050",
                            "元大台灣50",
                            "50",
                            "20",
                            "0",
                            "5,000",
                            "5,030",
                            "100,000",
                            "0",
                            "0",
                            "0",
                            "0",
                            "0",
                            "100,000",
                            "0",
                            " ",
                        ],
                    ],
                },
            ],
        }

        trades = parse_twse_margin_trades(payload, dt.date(2026, 12, 14))
        self.assertEqual(len(trades), 2)

        tsmc = trades[0]
        self.assertEqual(tsmc.code, "2330")
        self.assertEqual(tsmc.name, "台積電")
        self.assertEqual(tsmc.financing_prev, 20000)
        self.assertEqual(tsmc.financing_balance, 19850)
        self.assertEqual(tsmc.financing_change, -150)
        self.assertEqual(tsmc.financing_limit, 6000000)
        self.assertEqual(tsmc.securities_prev, 1000)
        self.assertEqual(tsmc.securities_balance, 1050)
        self.assertEqual(tsmc.securities_change, 50)
        self.assertEqual(tsmc.offset, 15)

    def test_fetch_margin_payload_defaults_to_memory_only_without_disk_writes(
        self,
    ) -> None:
        clear_memory_cache()
        d = dt.date(2026, 12, 9)
        ok_payload = {"stat": "OK", "date": "20261209", "tables": []}
        with tempfile.TemporaryDirectory() as cache_dir:
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("STOCK_USE_DISK_CACHE", None)
                with mock.patch(
                    "tw_market_data._fetch_json_any", return_value=ok_payload
                ) as mocked:
                    result = fetch_twse_margin_payload(
                        d, cache_dir=cache_dir, use_cache=True
                    )
                    self.assertEqual(result, ok_payload)
                    mocked.assert_called_once()
                # No file written to disk by default
                self.assertEqual(os.listdir(cache_dir), [])

                # Second call hits in-memory cache without refetching
                with mock.patch(
                    "tw_market_data._fetch_json_any",
                    side_effect=AssertionError("should hit RAM cache"),
                ):
                    result2 = fetch_twse_margin_payload(
                        d, cache_dir=cache_dir, use_cache=True
                    )
                    self.assertEqual(result2, ok_payload)

    def test_fetch_margin_payload_refetches_stale_empty_cache_when_disk_cache_enabled(
        self,
    ) -> None:
        import json

        clear_memory_cache()
        d = dt.date(2026, 12, 9)
        with tempfile.TemporaryDirectory() as cache_dir:
            cache_path = os.path.join(cache_dir, "market_margin_20261209.json")
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump({"stat": "很抱歉，沒有符合條件的資料"}, f, ensure_ascii=False)

            ok_payload = {"stat": "OK", "date": "20261209", "tables": []}
            with mock.patch.dict(
                os.environ, {"STOCK_USE_DISK_CACHE": "1"}, clear=False
            ):
                with mock.patch(
                    "tw_market_data._fetch_json_any", return_value=ok_payload
                ) as mocked:
                    result = fetch_twse_margin_payload(
                        d, cache_dir=cache_dir, use_cache=True
                    )
                    self.assertEqual(result, ok_payload)
                    mocked.assert_called_once()

                # Clear RAM cache so second call must read valid OK disk cache.
                clear_memory_cache()
                with mock.patch(
                    "tw_market_data._fetch_json_any",
                    side_effect=AssertionError("should use valid OK cache"),
                ):
                    cached_result = fetch_twse_margin_payload(
                        d, cache_dir=cache_dir, use_cache=True
                    )
                    self.assertEqual(cached_result, ok_payload)

                # Non-OK response for a new date must not be written to cache.
                d_new = dt.date(2026, 12, 16)
                new_cache_path = os.path.join(
                    cache_dir, "market_margin_20261216.json"
                )
                empty_payload = {"stat": "很抱歉，沒有符合條件的資料"}
                with mock.patch(
                    "tw_market_data._fetch_json_any", return_value=empty_payload
                ):
                    res2 = fetch_twse_margin_payload(
                        d_new, cache_dir=cache_dir, use_cache=True
                    )
                    self.assertEqual(res2, empty_payload)
                self.assertFalse(os.path.exists(new_cache_path))

    def test_load_or_fetch_json_does_not_cache_non_ok_stat_in_memory(
        self,
    ) -> None:
        clear_memory_cache()
        empty = {"stat": "很抱歉，沒有符合條件的資料"}
        ok = {"stat": "OK", "data": [[1, 2]]}
        with tempfile.TemporaryDirectory() as cache_dir:
            with mock.patch(
                "tw_market_data._fetch_json", side_effect=[empty, ok]
            ) as mocked:
                r1 = _load_or_fetch_json(
                    cache_dir, "twse_20261218", "https://example.test", use_cache=True
                )
                r2 = _load_or_fetch_json(
                    cache_dir, "twse_20261218", "https://example.test", use_cache=True
                )
                self.assertEqual(r1, empty)
                self.assertEqual(r2, ok)
                self.assertEqual(mocked.call_count, 2)

    def test_parse_taifex_openapi_foreign_net_short(self) -> None:
        from market_data import _parse_taifex_openapi_foreign_net_short

        payload = [
            {
                "Date": "20261224",
                "ContractCode": "臺股期貨",
                "Item": "外資及陸資",
                "OpenInterest(Long)": "6071",
                "OpenInterest(Short)": "105555",
                "OpenInterest(Net)": "-99484",
            },
            {
                "Date": "20261224",
                "ContractCode": "小型臺指期貨",
                "Item": "外資及陸資",
                "OpenInterest(Long)": "100",
                "OpenInterest(Short)": "200",
            },
        ]
        parsed = _parse_taifex_openapi_foreign_net_short(payload)
        self.assertEqual(parsed, {"2026-12-24": 99484})

    def test_parse_finmind_foreign_net_short(self) -> None:
        from market_data import _parse_finmind_foreign_net_short

        payload = {
            "msg": "success",
            "status": 200,
            "data": [
                {
                    "date": "2026-12-22",
                    "institutional_investors": "自營商",
                    "long_open_interest_balance_volume": 1000,
                    "short_open_interest_balance_volume": 3000,
                },
                {
                    "date": "2026-12-22",
                    "institutional_investors": "投信",
                    "long_open_interest_balance_volume": 100000,
                    "short_open_interest_balance_volume": 3000,
                },
                {
                    "date": "2026-12-22",
                    "institutional_investors": "外資",
                    "long_open_interest_balance_volume": 4000,
                    "short_open_interest_balance_volume": 109166,
                },
                {
                    "date": "2026-12-23",
                    "institutional_investors": "外資及陸資",
                    "long_open_interest_balance_volume": 5000,
                    "short_open_interest_balance_volume": 103603,
                },
            ],
        }
        parsed = _parse_finmind_foreign_net_short(payload)
        self.assertEqual(
            parsed,
            {"2026-12-22": 105166, "2026-12-23": 98603},
        )
        self.assertEqual(_parse_finmind_foreign_net_short([]), {})

    def test_recompute_futures_short_changes(self) -> None:
        from market_data import _recompute_futures_short_changes

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "fut.db")
            with db_session(db_path) as conn:
                for day_s, total in (
                    ("2026-12-21", 107488),
                    ("2026-12-22", 105166),
                    ("2026-12-23", 98603),
                    ("2026-12-24", 99484),
                ):
                    upsert_market_overview(
                        conn,
                        {
                            "date": day_s,
                            "index_close": 38000.0,
                            "futures_short_total": total,
                            "fetched_at": "2026-12-26T12:00:00+00:00",
                            "source_status": "",
                        },
                    )
                _recompute_futures_short_changes(conn)
                rows = conn.execute(
                    "SELECT date, futures_short_change FROM market_overview ORDER BY date ASC"
                ).fetchall()
                self.assertEqual(
                    [(r["date"], r["futures_short_change"]) for r in rows],
                    [
                        ("2026-12-21", None),
                        ("2026-12-22", -2322),
                        ("2026-12-23", -6563),
                        ("2026-12-24", 881),
                    ],
                )


class StockMarginDbTests(unittest.TestCase):
    """Verify stock_margin persistence and strategy query helpers."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.d1 = dt.date(2026, 12, 11)
        self.d2 = dt.date(2026, 12, 14)

        with db_session(self.db_path) as conn:
            upsert_stock_margin(
                conn,
                self.d1,
                [
                    MarginTrade(
                        date=self.d1,
                        code="2330",
                        name="台積電",
                        market="TWSE",
                        financing_prev=1000,
                        financing_balance=950,
                        financing_change=-50,
                        financing_limit=10000,
                        securities_prev=100,
                        securities_balance=120,
                        securities_change=20,
                        securities_limit=10000,
                        offset=5,
                    ),
                    MarginTrade(
                        date=self.d1,
                        code="2317",
                        name="鴻海",
                        market="TWSE",
                        financing_prev=500,
                        financing_balance=600,
                        financing_change=100,
                        financing_limit=10000,
                        securities_prev=10,
                        securities_balance=12,
                        securities_change=2,
                        securities_limit=10000,
                        offset=1,
                    ),
                ],
            )
            upsert_stock_margin(
                conn,
                self.d2,
                [
                    MarginTrade(
                        date=self.d2,
                        code="2330",
                        name="台積電",
                        market="TWSE",
                        financing_prev=950,
                        financing_balance=900,
                        financing_change=-50,
                        financing_limit=10000,
                        securities_prev=120,
                        securities_balance=180,
                        securities_change=60,
                        securities_limit=10000,
                        offset=8,
                    ),
                    MarginTrade(
                        date=self.d2,
                        code="2317",
                        name="鴻海",
                        market="TWSE",
                        financing_prev=600,
                        financing_balance=650,
                        financing_change=50,
                        financing_limit=10000,
                        securities_prev=12,
                        securities_balance=13,
                        securities_change=1,
                        securities_limit=10000,
                        offset=0,
                    ),
                    MarginTrade(
                        date=self.d2,
                        code="9999",
                        name="零融資測試",
                        market="TWSE",
                        financing_prev=0,
                        financing_balance=0,
                        financing_change=0,
                        financing_limit=0,
                        securities_prev=5,
                        securities_balance=5,
                        securities_change=0,
                        securities_limit=0,
                        offset=0,
                    ),
                ],
            )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_select_stock_margin_for_code_computes_ratios(self) -> None:
        with db_session(self.db_path) as conn:
            rows = select_stock_margin_for_code(conn, code="2330", days=10)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["date"], "2026-12-14")
            self.assertAlmostEqual(float(rows[0]["short_margin_ratio"]), 20.0)
            self.assertAlmostEqual(float(rows[0]["financing_usage_pct"]), 9.0)

            zero_rows = select_stock_margin_for_code(conn, code="9999", days=10)
            self.assertEqual(len(zero_rows), 1)
            self.assertIsNone(zero_rows[0]["short_margin_ratio"])
            self.assertIsNone(zero_rows[0]["financing_usage_pct"])

    def test_select_margin_change_candidates_filters_by_direction(self) -> None:
        with db_session(self.db_path) as conn:
            dec_rows, dec_dates = select_margin_change_candidates(
                conn, days=2, direction="decrease"
            )
            self.assertEqual(dec_dates, [self.d1, self.d2])
            self.assertEqual([r["code"] for r in dec_rows], ["2330"])
            self.assertEqual(dec_rows[0]["financing_change_sum"], -100)

            inc_rows, _ = select_margin_change_candidates(
                conn, days=2, direction="increase"
            )
            self.assertEqual([r["code"] for r in inc_rows], ["2317"])
            self.assertEqual(inc_rows[0]["financing_change_sum"], 150)

            empty_rows, _ = select_margin_change_candidates(
                conn, days=5, direction="decrease"
            )
            self.assertEqual(empty_rows, [])

    def test_select_short_margin_ratio_candidates(self) -> None:
        with db_session(self.db_path) as conn:
            rows, latest = select_short_margin_ratio_candidates(
                conn, min_ratio_pct=10.0
            )
            self.assertEqual(latest, self.d2)
            self.assertEqual([r["code"] for r in rows], ["2330"])
            self.assertAlmostEqual(float(rows[0]["short_margin_ratio"]), 20.0)

    def test_upsert_market_overview_preserves_existing_non_null_fields(
        self,
    ) -> None:
        with db_session(self.db_path) as conn:
            upsert_market_overview(
                conn,
                {
                    "date": "2026-10-01",
                    "index_close": 23000.0,
                    "financing_balance": 320000000,
                    "foreign_net": 15000000000,
                    "futures_short_total": 35000,
                    "fetched_at": "2026-10-01T12:00:00+00:00",
                    "source_status": "",
                },
            )
            # Later sync only updates index_close and leaves margin/inst/futures as None.
            upsert_market_overview(
                conn,
                {
                    "date": "2026-10-01",
                    "index_close": 23005.0,
                    "fetched_at": "2026-12-16T12:00:00+00:00",
                    "source_status": "",
                },
            )
            rows = select_market_overview(conn, limit=5)
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertAlmostEqual(float(row["index_close"]), 23005.0)
            self.assertEqual(int(row["financing_balance"]), 320000000)
            self.assertEqual(int(row["foreign_net"]), 15000000000)
            self.assertEqual(int(row["futures_short_total"]), 35000)

    def test_select_margin_rank_windows_and_usage_sort(self) -> None:
        with db_session(self.db_path) as conn:
            rows, latest_d, avail = select_margin_rank(
                conn,
                kind="financing",
                windows=(1, 3, 7, 14, 30),
                sort_by="1",
                direction="desc",
            )
            self.assertEqual(latest_d, self.d2)
            self.assertEqual(avail, 2)
            # 2317 (+50) > 9999 (0) > 2330 (-50) on 1-day financing change
            self.assertEqual([r["code"] for r in rows], ["2317", "9999", "2330"])
            self.assertEqual(rows[0]["changes"][1], 50)
            self.assertIsNone(rows[0]["changes"][3])

            # Sort by financing_usage_pct descending: 2330 (9%) > 2317 (6.5%) > 9999 (None)
            usage_rows, _, _ = select_margin_rank(
                conn,
                kind="financing",
                windows=(1, 3, 7, 14, 30),
                sort_by="usage",
                direction="desc",
            )
            self.assertEqual([r["code"] for r in usage_rows], ["2330", "2317", "9999"])
            self.assertAlmostEqual(float(usage_rows[0]["financing_usage_pct"]), 9.0)

            # Securities 1-day change descending: 2330 (+60) > 2317 (+1) > 9999 (0)
            sec_rows, _, _ = select_margin_rank(
                conn,
                kind="securities",
                windows=(1, 3, 7, 14, 30),
                sort_by="1",
                direction="desc",
            )
            self.assertEqual([r["code"] for r in sec_rows], ["2330", "2317", "9999"])
            self.assertEqual(sec_rows[0]["changes"][1], 60)


class MarginWebRoutesTests(unittest.TestCase):
    """Verify /kline and /strategy render margin/short data and filters."""

    def test_kline_and_strategy_margin_routes(self) -> None:
        try:
            from app import create_app
        except ImportError:
            self.skipTest("Flask/pandas not available in this Python environment")

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "web.db")
            d1 = dt.date(2026, 12, 11)
            d2 = dt.date(2026, 12, 14)
            now = dt.datetime.now(dt.timezone.utc)
            with db_session(db_path) as conn:
                upsert_bars(
                    conn,
                    d1,
                    [
                        DailyBar(d1, "2330", "台積電", 1000, 1010, 995, 1005, 10000, "TWSE"),
                    ],
                    fetched_at=now,
                )
                upsert_bars(
                    conn,
                    d2,
                    [
                        DailyBar(d2, "2330", "台積電", 1005, 1020, 1000, 1015, 12000, "TWSE"),
                    ],
                    fetched_at=now,
                )
                upsert_stock_margin(
                    conn,
                    d1,
                    [
                        MarginTrade(d1, "2330", "台積電", "TWSE", 1000, 950, -50, 10000, 100, 120, 20, 10000, 5),
                    ],
                )
                upsert_stock_margin(
                    conn,
                    d2,
                    [
                        MarginTrade(d2, "2330", "台積電", "TWSE", 950, 900, -50, 10000, 120, 180, 60, 10000, 8),
                    ],
                )

            old_db = os.environ.get("STOCK_DB_PATH")
            os.environ["STOCK_DB_PATH"] = db_path
            try:
                app = create_app()
                client = app.test_client()

                kline_resp = client.get("/kline?code=2330")
                self.assertEqual(kline_resp.status_code, 200)
                kline_html = kline_resp.get_data(as_text=True)
                self.assertIn("近十個交易日融資／融券與券資比（張）", kline_html)
                self.assertIn("20.00%", kline_html)

                strat_resp = client.get(
                    "/strategy?margin_days=2&margin_dir=decrease&min_short_ratio=15"
                )
                self.assertEqual(strat_resp.status_code, 200)
                strat_html = strat_resp.get_data(as_text=True)
                self.assertIn("2330", strat_html)
                self.assertIn("-100", strat_html)
                self.assertIn("20.00%", strat_html)

                margin_resp = client.get("/margin?kind=financing&sort=usage&dir=desc")
                self.assertEqual(margin_resp.status_code, 200)
                margin_html = margin_resp.get_data(as_text=True)
                self.assertIn("當日融資使用率(%)", margin_html)
                self.assertIn("9.00%", margin_html)
            finally:
                if old_db is None:
                    os.environ.pop("STOCK_DB_PATH", None)
                else:
                    os.environ["STOCK_DB_PATH"] = old_db


if __name__ == "__main__":
    unittest.main()
