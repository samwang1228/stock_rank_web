from __future__ import annotations

import contextlib
import datetime as dt
import os
import sqlite3
from dataclasses import dataclass
from typing import Iterable

from tw_market_data import DailyBar, InstitutionTrade, MarginTrade, TdccHolderRow

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS day_meta (
  date TEXT PRIMARY KEY,
  twse_count INTEGER NOT NULL,
  tpex_count INTEGER NOT NULL,
  fetched_at TEXT NOT NULL
);

-- Cache known non-trading days (weekends/holidays) to avoid re-fetching.
CREATE TABLE IF NOT EXISTS non_trading_days (
    date TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);

-- Track TWSE T86 fetch attempts per date to avoid repeatedly requesting days that always return empty.
CREATE TABLE IF NOT EXISTS inst_meta (
    date TEXT PRIMARY KEY,
    fetched_at TEXT NOT NULL,
    count INTEGER NOT NULL
);

-- Track institutional fetch attempts per (date, market). Newer version used by both TWSE/TPEX.
-- Keep the old `inst_meta` for backward compatibility.
CREATE TABLE IF NOT EXISTS inst_fetch_meta (
    date TEXT NOT NULL,
    market TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    count INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'updated',
    PRIMARY KEY (date, market)
);

CREATE TABLE IF NOT EXISTS bars (
  date TEXT NOT NULL,
  code TEXT NOT NULL,
  name TEXT NOT NULL,
  market TEXT NOT NULL,
  open REAL NOT NULL,
  high REAL NOT NULL,
  low REAL NOT NULL,
  close REAL NOT NULL,
  volume INTEGER NOT NULL,
  PRIMARY KEY (date, code)
);

CREATE INDEX IF NOT EXISTS idx_bars_code_date ON bars(code, date);

CREATE TABLE IF NOT EXISTS inst_trades (
    date TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    market TEXT NOT NULL,
    foreign_net INTEGER NOT NULL,
    trust_net INTEGER NOT NULL,
    dealer_net INTEGER NOT NULL,
    total_net INTEGER NOT NULL,
    PRIMARY KEY (date, code)
);

CREATE INDEX IF NOT EXISTS idx_inst_trades_code_date ON inst_trades(code, date);

CREATE TABLE IF NOT EXISTS margin_fetch_meta (
    date TEXT NOT NULL,
    market TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    count INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'updated',
    PRIMARY KEY (date, market)
);

CREATE TABLE IF NOT EXISTS stock_margin (
    date TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    market TEXT NOT NULL,
    financing_prev INTEGER NOT NULL,
    financing_balance INTEGER NOT NULL,
    financing_change INTEGER NOT NULL,
    financing_limit INTEGER NOT NULL DEFAULT 0,
    securities_prev INTEGER NOT NULL,
    securities_balance INTEGER NOT NULL,
    securities_change INTEGER NOT NULL,
    securities_limit INTEGER NOT NULL DEFAULT 0,
    offset INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (date, code)
);

CREATE INDEX IF NOT EXISTS idx_stock_margin_code_date ON stock_margin(code, date);

CREATE TABLE IF NOT EXISTS tdcc_holders (
    date TEXT NOT NULL,
    code TEXT NOT NULL,
    total_holders INTEGER NOT NULL,
    total_shares INTEGER NOT NULL,
    holders_400 INTEGER NOT NULL,
    shares_400 INTEGER NOT NULL,
    pct_400 REAL NOT NULL,
    holders_1000 INTEGER NOT NULL,
    shares_1000 INTEGER NOT NULL,
    pct_1000 REAL NOT NULL,
    PRIMARY KEY (date, code)
);

CREATE INDEX IF NOT EXISTS idx_tdcc_holders_code_date ON tdcc_holders(code, date);

CREATE TABLE IF NOT EXISTS market_cap_meta (
    asof_date TEXT PRIMARY KEY,
    company_info_date TEXT,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS market_caps (
    asof_date TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    issued_shares INTEGER NOT NULL,
    close REAL NOT NULL,
    market_cap INTEGER NOT NULL,
    PRIMARY KEY (asof_date, code)
);

CREATE INDEX IF NOT EXISTS idx_market_caps_asof_cap ON market_caps(asof_date, market_cap DESC);

CREATE TABLE IF NOT EXISTS watchlist (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    sort_order INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS watchlist_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 大盤專用資料；不跟個股行情 prune，保留歷史以支援分頁查詢。
CREATE TABLE IF NOT EXISTS market_overview (
        date TEXT PRIMARY KEY,
        index_open REAL,
        index_high REAL,
        index_low REAL,
        index_close REAL,
        index_volume INTEGER,
        margin_maintenance REAL,
        financing_balance INTEGER,
        financing_change INTEGER,
        foreign_net INTEGER,
        trust_net INTEGER,
        dealer_net INTEGER,
        futures_short_total INTEGER,
        futures_short_change INTEGER,
        vixtwn REAL,
        financing_change_00631l INTEGER,
        securities_change_00631l INTEGER,
        financing_change_0050 INTEGER,
        securities_change_0050 INTEGER,
        fetched_at TEXT NOT NULL,
        source_status TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_market_overview_date ON market_overview(date DESC);
"""

DEFAULT_WATCHLIST = (
    ("3711", "日月光投控", 1),
    ("2449", "京元電子", 2),
    ("3450", "聯鈞", 3),
    ("2408", "南亞科", 4),
    ("8358", "金居", 5),
    ("2454", "聯發科", 6),
)


@dataclass(frozen=True)
class DayMeta:
    """Store per-market bar counts and fetch time for one trading date."""

    date: dt.date
    twse_count: int
    tpex_count: int
    fetched_at: dt.datetime


def connect(db_path: str) -> sqlite3.Connection:
    """Open a SQLite connection with row access by column name."""
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path, detect_types=sqlite3.PARSE_DECLTYPES)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """Create database tables and apply lightweight schema migrations."""
    conn.executescript(SCHEMA)
    inst_fetch_columns = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(inst_fetch_meta)")
    }
    if "status" not in inst_fetch_columns:
        conn.execute(
            "ALTER TABLE inst_fetch_meta ADD COLUMN status TEXT NOT NULL DEFAULT 'updated'"
        )

    # Reconcile legacy zero-count attempts against the rows actually stored.
    conn.execute(
        "UPDATE inst_fetch_meta SET count=(SELECT COUNT(*) FROM inst_trades "
        "WHERE inst_trades.date=inst_fetch_meta.date AND inst_trades.market=inst_fetch_meta.market), "
        "status='updated' WHERE EXISTS (SELECT 1 FROM inst_trades "
        "WHERE inst_trades.date=inst_fetch_meta.date AND inst_trades.market=inst_fetch_meta.market)"
    )
    conn.execute(
        "UPDATE margin_fetch_meta SET status='pending' WHERE count=0 AND status='updated'"
    )

    columns = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(market_overview)")
    }
    if "margin_market_value" not in columns:
        conn.execute(
            "ALTER TABLE market_overview ADD COLUMN margin_market_value INTEGER"
        )
    for column in (
        "financing_change_00631l",
        "securities_change_00631l",
        "financing_change_0050",
        "securities_change_0050",
    ):
        if column not in columns:
            conn.execute(
                f"ALTER TABLE market_overview ADD COLUMN {column} INTEGER"
            )
    initialized = conn.execute(
        "SELECT 1 FROM watchlist_meta WHERE key='defaults_initialized' LIMIT 1"
    ).fetchone()
    if initialized is None:
        conn.executemany(
            "INSERT OR IGNORE INTO watchlist(code, name, sort_order) VALUES(?,?,?)",
            DEFAULT_WATCHLIST,
        )
        conn.execute(
            "INSERT INTO watchlist_meta(key, value) VALUES('defaults_initialized', '1')"
        )
    conn.commit()


def _date_to_str(d: dt.date) -> str:
    """Serialize a date as an ISO-8601 database key."""
    return d.isoformat()


def _str_to_date(s: str) -> dt.date:
    """Parse an ISO-8601 database date into a date object."""
    return dt.date.fromisoformat(s)


def upsert_day(
    conn: sqlite3.Connection,
    d: dt.date,
    twse: list[DailyBar],
    tpex: list[DailyBar],
    fetched_at: dt.datetime,
) -> None:
    """Store one day's TWSE and TPEX bars and refresh its metadata."""
    upsert_bars(conn, d, twse + tpex, fetched_at=fetched_at)


def upsert_bars(
    conn: sqlite3.Connection,
    d: dt.date,
    bars: list[DailyBar],
    *,
    fetched_at: dt.datetime,
) -> None:
    """Upsert bars for a date, then recompute day_meta counts from DB.

    This allows syncing TWSE/TPEX independently without accidentally resetting the other market's counts.
    """

    date_s = _date_to_str(d)
    with conn:
        if bars:
            rows = [
                (
                    date_s,
                    b.code,
                    b.name,
                    b.market,
                    float(b.open),
                    float(b.high),
                    float(b.low),
                    float(b.close),
                    int(b.volume),
                )
                for b in bars
            ]

            conn.executemany(
                "INSERT INTO bars(date, code, name, market, open, high, low, close, volume) VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(date, code) DO UPDATE SET "
                "name=excluded.name, market=excluded.market, open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close, volume=excluded.volume",
                rows,
            )

        counts = {"TWSE": 0, "TPEX": 0}
        cur = conn.execute(
            "SELECT market, COUNT(*) AS cnt FROM bars WHERE date=? GROUP BY market",
            (date_s,),
        )
        for r in cur.fetchall():
            counts[str(r["market"])] = int(r["cnt"])

        conn.execute(
            "INSERT INTO day_meta(date, twse_count, tpex_count, fetched_at) VALUES(?,?,?,?) "
            "ON CONFLICT(date) DO UPDATE SET twse_count=excluded.twse_count, tpex_count=excluded.tpex_count, fetched_at=excluded.fetched_at",
            (
                date_s,
                int(counts.get("TWSE", 0)),
                int(counts.get("TPEX", 0)),
                fetched_at.isoformat(timespec="seconds"),
            ),
        )


def upsert_bars_partial(conn: sqlite3.Connection, bars: list[DailyBar]) -> int:
    """Upsert bars without updating `day_meta`.

    This is intended for best-effort backfills (e.g., from yfinance) where we may
    only have a subset of tickers for a given date. Updating `day_meta` in that
    case would corrupt trading-day counts.
    """

    if not bars:
        return 0

    with conn:
        rows = [
            (
                _date_to_str(b.date),
                b.code,
                b.name,
                b.market,
                float(b.open),
                float(b.high),
                float(b.low),
                float(b.close),
                int(b.volume),
            )
            for b in bars
        ]

        conn.executemany(
            "INSERT INTO bars(date, code, name, market, open, high, low, close, volume) VALUES(?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(date, code) DO NOTHING",
            rows,
        )

    return len(bars)


def upsert_institution_trades(
    conn: sqlite3.Connection,
    d: dt.date,
    trades: list[InstitutionTrade],
) -> None:
    """Insert or update institutional net trades for one market date."""
    date_s = _date_to_str(d)
    with conn:
        if not trades:
            return
        rows = [
            (
                date_s,
                t.code,
                t.name,
                t.market,
                int(t.foreign_net),
                int(t.trust_net),
                int(t.dealer_net),
                int(t.total_net),
            )
            for t in trades
        ]
        conn.executemany(
            "INSERT INTO inst_trades(date, code, name, market, foreign_net, trust_net, dealer_net, total_net) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(date, code) DO UPDATE SET "
            "name=excluded.name, market=excluded.market, foreign_net=excluded.foreign_net, trust_net=excluded.trust_net, dealer_net=excluded.dealer_net, total_net=excluded.total_net",
            rows,
        )


def upsert_stock_margin(
    conn: sqlite3.Connection,
    d: dt.date,
    trades: list[MarginTrade],
) -> None:
    """Insert or update per-stock margin and short-selling balances for one date."""
    date_s = _date_to_str(d)
    with conn:
        if not trades:
            return
        rows = [
            (
                date_s,
                t.code,
                t.name,
                t.market,
                int(t.financing_prev),
                int(t.financing_balance),
                int(t.financing_change),
                int(t.financing_limit),
                int(t.securities_prev),
                int(t.securities_balance),
                int(t.securities_change),
                int(t.securities_limit),
                int(t.offset),
            )
            for t in trades
        ]
        conn.executemany(
            "INSERT INTO stock_margin("
            "date, code, name, market, "
            "financing_prev, financing_balance, financing_change, financing_limit, "
            "securities_prev, securities_balance, securities_change, securities_limit, offset"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(date, code) DO UPDATE SET "
            "name=excluded.name, market=excluded.market, "
            "financing_prev=excluded.financing_prev, financing_balance=excluded.financing_balance, "
            "financing_change=excluded.financing_change, financing_limit=excluded.financing_limit, "
            "securities_prev=excluded.securities_prev, securities_balance=excluded.securities_balance, "
            "securities_change=excluded.securities_change, securities_limit=excluded.securities_limit, "
            "offset=excluded.offset",
            rows,
        )


def latest_stock_margin_date(conn: sqlite3.Connection) -> dt.date | None:
    """Return the most recent date with stored per-stock margin data."""
    row = conn.execute(
        "SELECT date FROM stock_margin ORDER BY date DESC LIMIT 1"
    ).fetchone()
    return _str_to_date(row["date"]) if row else None


def select_stock_margin_for_code(
    conn: sqlite3.Connection,
    *,
    code: str,
    days: int = 10,
) -> list[dict[str, object]]:
    """Return recent margin/short-sale rows for a stock, newest date first."""
    days_i = int(days)
    if days_i <= 0:
        raise ValueError("days must be positive")

    rows = conn.execute(
        """
        SELECT date, code, name, market,
               financing_prev, financing_balance, financing_change, financing_limit,
               securities_prev, securities_balance, securities_change, securities_limit,
               offset
        FROM stock_margin
        WHERE code = ?
        ORDER BY date DESC
        LIMIT ?
        """,
        (code, days_i),
    ).fetchall()

    out: list[dict[str, object]] = []
    for row in rows:
        f_bal = int(row["financing_balance"])
        s_bal = int(row["securities_balance"])
        f_lim = int(row["financing_limit"])
        out.append(
            {
                "date": str(row["date"]),
                "code": str(row["code"]),
                "name": str(row["name"]),
                "market": str(row["market"]),
                "financing_prev": int(row["financing_prev"]),
                "financing_balance": f_bal,
                "financing_change": int(row["financing_change"]),
                "financing_limit": f_lim,
                "securities_prev": int(row["securities_prev"]),
                "securities_balance": s_bal,
                "securities_change": int(row["securities_change"]),
                "securities_limit": int(row["securities_limit"]),
                "offset": int(row["offset"]),
                "short_margin_ratio": (
                    (s_bal / f_bal) * 100.0 if f_bal > 0 else None
                ),
                "financing_usage_pct": (
                    (f_bal / f_lim) * 100.0 if f_lim > 0 else None
                ),
            }
        )
    return out


def select_margin_change_candidates(
    conn: sqlite3.Connection,
    *,
    days: int,
    direction: str,
) -> tuple[list[dict[str, object]], list[dt.date]]:
    """Filter stocks by cumulative financing change over the latest N margin days."""
    direction_norm = str(direction or "").strip().lower()
    if direction_norm not in {"increase", "decrease"}:
        raise ValueError(f"Unknown margin direction: {direction}")

    days_i = int(days)
    if days_i <= 0:
        raise ValueError("days must be positive")

    date_rows = conn.execute(
        "SELECT DISTINCT date FROM stock_margin ORDER BY date DESC LIMIT ?",
        (days_i,),
    ).fetchall()
    used_dates = sorted(_str_to_date(r["date"]) for r in date_rows)
    if len(used_dates) < days_i:
        return [], used_dates

    latest_s = used_dates[-1].isoformat()
    placeholders = ",".join("?" for _ in used_dates)
    date_strings = [d.isoformat() for d in used_dates]
    comparator = "< 0" if direction_norm == "decrease" else "> 0"
    order_dir = "ASC" if direction_norm == "decrease" else "DESC"

    rows = conn.execute(
        f"""
        WITH agg AS (
          SELECT code,
                 MAX(name) AS name,
                 SUM(financing_change) AS financing_change_sum,
                 SUM(securities_change) AS securities_change_sum
          FROM stock_margin
          WHERE date IN ({placeholders})
          GROUP BY code
          HAVING SUM(financing_change) {comparator}
        )
        SELECT agg.code,
               COALESCE(latest.name, agg.name) AS name,
               agg.financing_change_sum,
               agg.securities_change_sum,
               latest.financing_balance,
               latest.securities_balance
        FROM agg
        JOIN stock_margin latest
          ON latest.code = agg.code AND latest.date = ?
        ORDER BY agg.financing_change_sum {order_dir}, agg.code ASC
        """,
        (*date_strings, latest_s),
    ).fetchall()

    out: list[dict[str, object]] = []
    for row in rows:
        f_bal = int(row["financing_balance"])
        s_bal = int(row["securities_balance"])
        out.append(
            {
                "code": str(row["code"]),
                "name": str(row["name"]),
                "financing_change_sum": int(row["financing_change_sum"]),
                "securities_change_sum": int(row["securities_change_sum"]),
                "financing_balance": f_bal,
                "securities_balance": s_bal,
                "short_margin_ratio": (
                    (s_bal / f_bal) * 100.0 if f_bal > 0 else None
                ),
            }
        )
    return out, used_dates


def select_short_margin_ratio_candidates(
    conn: sqlite3.Connection,
    *,
    min_ratio_pct: float,
) -> tuple[list[dict[str, object]], dt.date | None]:
    """Filter stocks whose latest short/margin ratio meets or exceeds min_ratio_pct."""
    latest = latest_stock_margin_date(conn)
    if latest is None:
        return [], None

    rows = conn.execute(
        """
        SELECT code, name, financing_balance, financing_change,
               securities_balance, securities_change,
               (CAST(securities_balance AS REAL) / CAST(financing_balance AS REAL)) * 100.0 AS short_margin_ratio
        FROM stock_margin
        WHERE date = ?
          AND financing_balance > 0
          AND (CAST(securities_balance AS REAL) / CAST(financing_balance AS REAL)) * 100.0 >= ?
        ORDER BY short_margin_ratio DESC, code ASC
        """,
        (latest.isoformat(), float(min_ratio_pct)),
    ).fetchall()

    out = [
        {
            "code": str(row["code"]),
            "name": str(row["name"]),
            "financing_balance": int(row["financing_balance"]),
            "financing_change": int(row["financing_change"]),
            "securities_balance": int(row["securities_balance"]),
            "securities_change": int(row["securities_change"]),
            "short_margin_ratio": float(row["short_margin_ratio"]),
        }
        for row in rows
    ]
    return out, latest


def select_margin_rank(
    conn: sqlite3.Connection,
    *,
    kind: str = "financing",
    windows: tuple[int, ...] = (1, 3, 7, 14, 30),
    sort_by: str = "1",
    direction: str = "desc",
    limit: int = 200,
) -> tuple[list[dict[str, object]], dt.date | None, int]:
    """Rank stocks by multi-window financing/securities changes and usage rate."""
    kind_norm = (
        "securities"
        if str(kind or "").strip().lower() == "securities"
        else "financing"
    )
    change_col = (
        "securities_change"
        if kind_norm == "securities"
        else "financing_change"
    )
    direction_norm = (
        "asc" if str(direction or "").strip().lower() == "asc" else "desc"
    )
    max_w = max(windows) if windows else 1

    date_rows = conn.execute(
        "SELECT DISTINCT date FROM stock_margin ORDER BY date DESC LIMIT ?",
        (max_w,),
    ).fetchall()
    if not date_rows:
        return [], None, 0

    date_strings = [str(r["date"]) for r in date_rows]
    latest_s = date_strings[0]
    latest_d = _str_to_date(latest_s)
    available_days = len(date_strings)

    window_sets = {
        w: set(date_strings[:w]) for w in windows if available_days >= w
    }
    placeholders = ",".join("?" for _ in date_strings)
    raw = conn.execute(
        f"""
        SELECT date, code, name,
               financing_balance, financing_change, financing_limit,
               securities_balance, securities_change
        FROM stock_margin
        WHERE date IN ({placeholders})
        """,
        date_strings,
    ).fetchall()

    by_code: dict[str, dict[str, object]] = {}
    for row in raw:
        code = str(row["code"])
        date_s = str(row["date"])
        entry = by_code.setdefault(
            code,
            {
                "code": code,
                "name": str(row["name"]),
                "has_latest": False,
                "financing_balance": 0,
                "financing_limit": 0,
                "securities_balance": 0,
                "changes": {w: 0 for w in window_sets},
            },
        )
        if date_s == latest_s:
            entry["has_latest"] = True
            entry["name"] = str(row["name"])
            entry["financing_balance"] = int(row["financing_balance"])
            entry["financing_limit"] = int(row["financing_limit"])
            entry["securities_balance"] = int(row["securities_balance"])

        delta = int(row[change_col])
        changes_map: dict[int, int] = entry["changes"]  # type: ignore[assignment]
        for w, dset in window_sets.items():
            if date_s in dset:
                changes_map[w] = int(changes_map[w]) + delta

    rows: list[dict[str, object]] = []
    for entry in by_code.values():
        if not entry["has_latest"]:
            continue
        f_bal = int(entry["financing_balance"])
        f_lim = int(entry["financing_limit"])
        s_bal = int(entry["securities_balance"])
        changes_map = entry["changes"]  # type: ignore[assignment]
        changes_out: dict[int, int | None] = {
            w: (int(changes_map[w]) if w in window_sets else None)
            for w in windows
        }
        rows.append(
            {
                "code": str(entry["code"]),
                "name": str(entry["name"]),
                "financing_balance": f_bal,
                "securities_balance": s_bal,
                "changes": changes_out,
                "short_margin_ratio": (
                    (s_bal / f_bal) * 100.0 if f_bal > 0 else None
                ),
                "financing_usage_pct": (
                    (f_bal / f_lim) * 100.0 if f_lim > 0 else None
                ),
            }
        )

    def _sort_val(item: dict[str, object]) -> float | None:
        if sort_by == "usage":
            val = item["financing_usage_pct"]
            return float(val) if val is not None else None
        try:
            w_key = int(sort_by)
        except ValueError:
            w_key = windows[0]
        val = item["changes"].get(w_key)  # type: ignore[union-attr]
        return float(val) if val is not None else None

    def _sort_key(item: dict[str, object]):
        val = _sort_val(item)
        if val is None:
            return (1, 0.0, str(item["code"]))
        return (
            0,
            val if direction_norm == "asc" else -val,
            str(item["code"]),
        )

    rows.sort(key=_sort_key)
    return rows[: max(1, int(limit))], latest_d, available_days


def upsert_tdcc_holders(
    conn: sqlite3.Connection,
    d: dt.date,
    rows: list[TdccHolderRow],
    *,
    keep_calendar_days: int = 61,
) -> None:
    """Upsert weekly TDCC holder summaries and prune rows older than 61 days."""
    date_s = _date_to_str(d)
    with conn:
        if rows:
            payload = [
                (
                    date_s,
                    r.code,
                    int(r.total_holders),
                    int(r.total_shares),
                    int(r.holders_400),
                    int(r.shares_400),
                    float(r.pct_400),
                    int(r.holders_1000),
                    int(r.shares_1000),
                    float(r.pct_1000),
                )
                for r in rows
            ]
            conn.executemany(
                "INSERT INTO tdcc_holders("
                "date, code, total_holders, total_shares, "
                "holders_400, shares_400, pct_400, "
                "holders_1000, shares_1000, pct_1000"
                ") VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(date, code) DO UPDATE SET "
                "total_holders=excluded.total_holders, total_shares=excluded.total_shares, "
                "holders_400=excluded.holders_400, shares_400=excluded.shares_400, pct_400=excluded.pct_400, "
                "holders_1000=excluded.holders_1000, shares_1000=excluded.shares_1000, pct_1000=excluded.pct_1000",
                payload,
            )

        if keep_calendar_days > 0:
            latest_row = conn.execute(
                "SELECT MAX(date) AS max_date FROM tdcc_holders"
            ).fetchone()
            if latest_row and latest_row["max_date"]:
                latest_d = _str_to_date(str(latest_row["max_date"]))
                cutoff = (
                    latest_d - dt.timedelta(days=int(keep_calendar_days))
                ).isoformat()
                conn.execute(
                    "DELETE FROM tdcc_holders WHERE date < ?", (cutoff,)
                )


def list_tdcc_dates(
    conn: sqlite3.Connection, *, limit: int | None = None, desc: bool = True
) -> list[dt.date]:
    """Return distinct stored TDCC weekly dates."""
    sql = "SELECT DISTINCT date FROM tdcc_holders ORDER BY date " + (
        "DESC" if desc else "ASC"
    )
    if limit is not None:
        sql += " LIMIT ?"
        rows = conn.execute(sql, (int(limit),)).fetchall()
    else:
        rows = conn.execute(sql).fetchall()
    return [_str_to_date(r["date"]) for r in rows]


def latest_tdcc_date(conn: sqlite3.Connection) -> dt.date | None:
    """Return the newest stored TDCC weekly date."""
    dates = list_tdcc_dates(conn, limit=1, desc=True)
    return dates[0] if dates else None


def select_tdcc_for_code(
    conn: sqlite3.Connection, *, code: str, limit: int = 12
) -> list[dict[str, object]]:
    """Return weekly TDCC rows for a stock (newest first) with week-over-week diffs."""
    rows = conn.execute(
        """
        SELECT date, code, total_holders, total_shares,
               holders_400, shares_400, pct_400,
               holders_1000, shares_1000, pct_1000
        FROM tdcc_holders
        WHERE code = ?
        ORDER BY date DESC
        LIMIT ?
        """,
        (code, max(1, int(limit))),
    ).fetchall()

    out: list[dict[str, object]] = []
    for idx, row in enumerate(rows):
        prev = rows[idx + 1] if idx + 1 < len(rows) else None
        out.append(
            {
                "date": str(row["date"]),
                "code": str(row["code"]),
                "total_holders": int(row["total_holders"]),
                "total_shares": int(row["total_shares"]),
                "holders_400": int(row["holders_400"]),
                "shares_400": int(row["shares_400"]),
                "pct_400": float(row["pct_400"]),
                "holders_1000": int(row["holders_1000"]),
                "shares_1000": int(row["shares_1000"]),
                "pct_1000": float(row["pct_1000"]),
                "pct_400_diff": (
                    float(row["pct_400"]) - float(prev["pct_400"])
                    if prev is not None
                    else None
                ),
                "pct_1000_diff": (
                    float(row["pct_1000"]) - float(prev["pct_1000"])
                    if prev is not None
                    else None
                ),
                "holders_400_diff": (
                    int(row["holders_400"]) - int(prev["holders_400"])
                    if prev is not None
                    else None
                ),
                "holders_1000_diff": (
                    int(row["holders_1000"]) - int(prev["holders_1000"])
                    if prev is not None
                    else None
                ),
                "total_holders_diff": (
                    int(row["total_holders"]) - int(prev["total_holders"])
                    if prev is not None
                    else None
                ),
            }
        )
    return out


def select_tdcc_change_rank(
    conn: sqlite3.Connection,
    *,
    tier: str = "400",
    weeks: int = 1,
    direction: str = "increase",
    min_diff: float | None = None,
    limit: int = 200,
) -> tuple[list[dict[str, object]], dt.date | None, dt.date | None]:
    """Rank stocks by large-holder percentage change over N TDCC weekly snapshots.

    When only one TDCC snapshot exists and no min_diff filter is requested,
    returns the latest snapshot ordered by large-holder percentage so the page
    remains informative on first sync.
    """
    tier_norm = "1000" if str(tier).strip() == "1000" else "400"
    pct_col = "pct_1000" if tier_norm == "1000" else "pct_400"
    holders_col = "holders_1000" if tier_norm == "1000" else "holders_400"
    direction_norm = (
        "decrease"
        if str(direction or "").strip().lower() == "decrease"
        else "increase"
    )
    weeks_i = max(1, int(weeks))

    dates = list_tdcc_dates(conn, desc=True)
    if not dates:
        return [], None, None

    has_bars = (
        conn.execute("SELECT 1 FROM bars LIMIT 1").fetchone() is not None
    )
    name_join = "JOIN latest_names ln" if has_bars else "LEFT JOIN latest_names ln"

    latest_d = dates[0]
    if len(dates) <= weeks_i:
        if min_diff is not None:
            return [], latest_d, None
        # Single-week fallback for /tdcc display
        rows = conn.execute(
            f"""
            WITH latest_names AS (
                SELECT b.code, b.name
                FROM bars b
                JOIN (
                    SELECT code, MAX(date) AS max_date FROM bars GROUP BY code
                ) m ON m.code = b.code AND m.max_date = b.date
            )
            SELECT t.code,
                   COALESCE(ln.name, '') AS name,
                   t.{pct_col} AS latest_pct,
                   t.{holders_col} AS latest_holders,
                   t.total_holders AS total_holders
            FROM tdcc_holders t
            {name_join} ON ln.code = t.code
            WHERE t.date = ?
            ORDER BY t.{pct_col} DESC, t.code ASC
            LIMIT ?
            """,
            (latest_d.isoformat(), max(1, int(limit))),
        ).fetchall()
        out = [
            {
                "code": str(r["code"]),
                "name": str(r["name"]),
                "latest_pct": float(r["latest_pct"]),
                "prev_pct": None,
                "pct_diff": None,
                "latest_holders": int(r["latest_holders"]),
                "holders_diff": None,
                "total_holders": int(r["total_holders"]),
                "total_holders_diff": None,
            }
            for r in rows
        ]
        return out, latest_d, None

    prev_d = dates[weeks_i]
    if direction_norm == "decrease":
        where_cmp = "(cur.pct - prev.pct) < 0"
        order_dir = "ASC"
        extra_params: tuple[object, ...] = ()
    else:
        if min_diff is not None:
            where_cmp = "(cur.pct - prev.pct) >= ?"
            extra_params = (float(min_diff),)
        else:
            where_cmp = "(cur.pct - prev.pct) > 0"
            extra_params = ()
        order_dir = "DESC"

    rows = conn.execute(
        f"""
        WITH latest_names AS (
            SELECT b.code, b.name
            FROM bars b
            JOIN (
                SELECT code, MAX(date) AS max_date FROM bars GROUP BY code
            ) m ON m.code = b.code AND m.max_date = b.date
        ),
        cur AS (
            SELECT code,
                   {pct_col} AS pct,
                   {holders_col} AS holders,
                   total_holders
            FROM tdcc_holders
            WHERE date = ?
        ),
        prev AS (
            SELECT code,
                   {pct_col} AS pct,
                   {holders_col} AS holders,
                   total_holders
            FROM tdcc_holders
            WHERE date = ?
        )
        SELECT cur.code,
               COALESCE(ln.name, '') AS name,
               cur.pct AS latest_pct,
               prev.pct AS prev_pct,
               (cur.pct - prev.pct) AS pct_diff,
               cur.holders AS latest_holders,
               (cur.holders - prev.holders) AS holders_diff,
               cur.total_holders AS total_holders,
               (cur.total_holders - prev.total_holders) AS total_holders_diff
        FROM cur
        JOIN prev ON prev.code = cur.code
        {name_join} ON ln.code = cur.code
        WHERE {where_cmp}
        ORDER BY pct_diff {order_dir}, cur.code ASC
        LIMIT ?
        """,
        (latest_d.isoformat(), prev_d.isoformat(), *extra_params, max(1, int(limit))),
    ).fetchall()

    out = [
        {
            "code": str(r["code"]),
            "name": str(r["name"]),
            "latest_pct": float(r["latest_pct"]),
            "prev_pct": float(r["prev_pct"]),
            "pct_diff": float(r["pct_diff"]),
            "latest_holders": int(r["latest_holders"]),
            "holders_diff": int(r["holders_diff"]),
            "total_holders": int(r["total_holders"]),
            "total_holders_diff": int(r["total_holders_diff"]),
        }
        for r in rows
    ]
    return out, latest_d, prev_d


def has_day(conn: sqlite3.Connection, d: dt.date) -> bool:
    """Return whether the database contains metadata for a trading date."""
    cur = conn.execute(
        "SELECT 1 FROM day_meta WHERE date=?", (_date_to_str(d),)
    )
    return cur.fetchone() is not None


def list_trading_dates(
    conn: sqlite3.Connection, limit: int | None = None, *, desc: bool = False
) -> list[dt.date]:
    """Return stored trading dates in ascending or descending order."""
    sql = "SELECT date FROM day_meta ORDER BY date " + (
        "DESC" if desc else "ASC"
    )
    if limit is not None:
        sql += " LIMIT ?"
        cur = conn.execute(sql, (int(limit),))
    else:
        cur = conn.execute(sql)
    return [_str_to_date(r["date"]) for r in cur.fetchall()]


def latest_trading_date(conn: sqlite3.Connection) -> dt.date | None:
    """Return the most recent date recorded in trading-day metadata."""
    cur = conn.execute("SELECT date FROM day_meta ORDER BY date DESC LIMIT 1")
    row = cur.fetchone()
    return _str_to_date(row["date"]) if row else None


def upsert_market_overview(
    conn: sqlite3.Connection, row: dict[str, object]
) -> None:
    """Upsert one calendar date; unavailable sources remain NULL."""
    columns = (
        "date",
        "index_open",
        "index_high",
        "index_low",
        "index_close",
        "index_volume",
        "margin_maintenance",
        "margin_market_value",
        "financing_balance",
        "financing_change",
        "foreign_net",
        "trust_net",
        "dealer_net",
        "futures_short_total",
        "futures_short_change",
        "vixtwn",
        "financing_change_00631l",
        "securities_change_00631l",
        "financing_change_0050",
        "securities_change_0050",
        "fetched_at",
        "source_status",
    )
    values = tuple(row.get(column) for column in columns)
    preserve_if_null = set(columns[1:]) - {"fetched_at", "source_status"}
    update_clauses = [
        (
            f"{column}=COALESCE(excluded.{column}, market_overview.{column})"
            if column in preserve_if_null
            else f"{column}=excluded.{column}"
        )
        for column in columns[1:]
    ]
    with conn:
        conn.execute(
            "INSERT INTO market_overview("
            + ",".join(columns)
            + ") VALUES("
            + ",".join("?" for _ in columns)
            + ") "
            "ON CONFLICT(date) DO UPDATE SET " + ",".join(update_clauses),
            values,
        )


def select_market_overview(
    conn: sqlite3.Connection, *, limit: int = 20, offset: int = 0
) -> list[sqlite3.Row]:
    """Fetch paginated market-overview rows with a valid index close."""
    return conn.execute(
        "SELECT * FROM market_overview WHERE index_close IS NOT NULL ORDER BY date DESC LIMIT ? OFFSET ?",
        (max(1, int(limit)), max(0, int(offset))),
    ).fetchall()


def market_overview_dates(conn: sqlite3.Connection) -> list[dt.date]:
    """Return dates for which a market-overview index close is available."""
    rows = conn.execute(
        "SELECT date FROM market_overview WHERE index_close IS NOT NULL ORDER BY date ASC"
    ).fetchall()
    return [_str_to_date(row["date"]) for row in rows]


def latest_market_overview_date(conn: sqlite3.Connection) -> dt.date | None:
    """Return the newest date with a valid market-overview index close."""
    row = conn.execute(
        "SELECT date FROM market_overview WHERE index_close IS NOT NULL ORDER BY date DESC LIMIT 1"
    ).fetchone()
    return _str_to_date(row["date"]) if row else None


def prune_to_last_n_days(
    conn: sqlite3.Connection, keep_trading_days: int
) -> None:
    """Remove bars, institutional trades, and metadata older than the limit."""
    dates = list_trading_dates(conn, desc=True)
    # Guardrail: never prune when DB has fewer than the target days.
    # This prevents partial sync/crash from deleting most historical data.
    if len(dates) < keep_trading_days:
        return
    if len(dates) == keep_trading_days:
        return
    with conn:
        conn.execute(
            "DELETE FROM bars WHERE date NOT IN (SELECT date FROM day_meta ORDER BY date DESC LIMIT ?)",
            (int(keep_trading_days),),
        )
        conn.execute(
            "DELETE FROM inst_trades WHERE date NOT IN (SELECT date FROM day_meta ORDER BY date DESC LIMIT ?)",
            (int(keep_trading_days),),
        )
        conn.execute(
            "DELETE FROM stock_margin WHERE date NOT IN (SELECT date FROM day_meta ORDER BY date DESC LIMIT ?)",
            (int(keep_trading_days),),
        )
        conn.execute(
            "DELETE FROM day_meta WHERE date NOT IN (SELECT date FROM day_meta ORDER BY date DESC LIMIT ?)",
            (int(keep_trading_days),),
        )

        # 市值快照不跟著交易日 prune（更新頻率較低；保留歷史快照）


@dataclass(frozen=True)
class BarRow:
    """Represent one stored daily OHLCV bar."""

    date: dt.date
    open: float
    high: float
    low: float
    close: float
    volume: int


def get_last_n_bars_for_code(
    conn: sqlite3.Connection, code: str, n: int
) -> list[BarRow]:
    """Fetch up to N most recent bars for a stock in chronological order."""
    n_i = int(n)
    if n_i <= 0:
        return []

    rows = conn.execute(
        "SELECT date, open, high, low, close, volume FROM bars WHERE code=? ORDER BY date DESC LIMIT ?",
        (code, n_i),
    ).fetchall()

    out = [
        BarRow(
            date=_str_to_date(r["date"]),
            open=float(r["open"]),
            high=float(r["high"]),
            low=float(r["low"]),
            close=float(r["close"]),
            volume=int(r["volume"]),
        )
        for r in rows
    ]
    out.reverse()  # back to ASC for plotting
    return out


def get_bars_for_code(
    conn: sqlite3.Connection, code: str, dates: Iterable[dt.date] | None = None
) -> list[BarRow]:
    """Fetch all bars for a stock or only bars on the requested dates."""
    if dates is None:
        cur = conn.execute(
            "SELECT date, open, high, low, close, volume FROM bars WHERE code=? ORDER BY date ASC",
            (code,),
        )
        rows = cur.fetchall()
    else:
        ds = [_date_to_str(d) for d in dates]
        if not ds:
            return []
        placeholders = ",".join(["?"] * len(ds))
        cur = conn.execute(
            f"SELECT date, open, high, low, close, volume FROM bars WHERE code=? AND date IN ({placeholders}) ORDER BY date ASC",
            (code, *ds),
        )
        rows = cur.fetchall()

    return [
        BarRow(
            date=_str_to_date(r["date"]),
            open=float(r["open"]),
            high=float(r["high"]),
            low=float(r["low"]),
            close=float(r["close"]),
            volume=int(r["volume"]),
        )
        for r in rows
    ]


def get_code_name(conn: sqlite3.Connection, code: str) -> str | None:
    """Return the latest stored company name for a stock code."""
    cur = conn.execute(
        "SELECT name FROM bars WHERE code=? ORDER BY date DESC LIMIT 1",
        (code,),
    )
    row = cur.fetchone()
    return str(row["name"]) if row else None


def list_watchlist(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Return saved watchlist entries in their configured display order."""
    return conn.execute(
        "SELECT code, name FROM watchlist ORDER BY sort_order ASC, code ASC"
    ).fetchall()


def add_watchlist_code(conn: sqlite3.Connection, code: str, name: str) -> None:
    """Add a stock to the watchlist without duplicating an existing entry."""
    row = conn.execute(
        "SELECT COALESCE(MAX(sort_order), 0) + 1 AS next_order FROM watchlist"
    ).fetchone()
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO watchlist(code, name, sort_order) VALUES(?,?,?)",
            (code, name, int(row["next_order"])),
        )


def delete_watchlist_code(conn: sqlite3.Connection, code: str) -> None:
    """Remove a stock code from the watchlist."""
    with conn:
        conn.execute("DELETE FROM watchlist WHERE code=?", (code,))


def select_closes_for_dates(
    conn: sqlite3.Connection, dates: list[dt.date]
) -> list[sqlite3.Row]:
    """Fetch close prices for all stocks on the requested dates."""
    if not dates:
        return []
    ds = [_date_to_str(d) for d in dates]
    placeholders = ",".join(["?"] * len(ds))
    cur = conn.execute(
        f"SELECT code, name, date, close FROM bars WHERE date IN ({placeholders}) ORDER BY code ASC, date ASC",
        ds,
    )
    return cur.fetchall()


def select_close_volume_for_dates(
    conn: sqlite3.Connection, dates: list[dt.date]
) -> list[sqlite3.Row]:
    """Fetch close prices and volumes for all stocks on the requested dates."""
    if not dates:
        return []
    ds = [_date_to_str(d) for d in dates]
    placeholders = ",".join(["?"] * len(ds))
    cur = conn.execute(
        f"SELECT code, name, date, close, volume FROM bars WHERE date IN ({placeholders}) ORDER BY code ASC, date ASC",
        ds,
    )
    return cur.fetchall()


def select_closes_for_last_n_trading_days(
    conn: sqlite3.Connection, n: int
) -> list[sqlite3.Row]:
    """Fetch stock closes across the latest N trading dates."""
    cur_dates = conn.execute(
        "SELECT date FROM day_meta ORDER BY date DESC LIMIT ?", (int(n),)
    ).fetchall()
    dates = [_str_to_date(r["date"]) for r in cur_dates]
    dates.sort()
    return select_closes_for_dates(conn, dates)


def select_bars_for_last_n_trading_days(
    conn: sqlite3.Connection,
    n: int,
    *,
    codes: Iterable[str] | None = None,
) -> dict[str, tuple[str, list[BarRow]]]:
    """Fetch chronological OHLCV bars over the latest N trading dates per stock."""
    cur_dates = conn.execute(
        "SELECT date FROM day_meta ORDER BY date DESC LIMIT ?", (int(n),)
    ).fetchall()
    date_strings = sorted(str(r["date"]) for r in cur_dates)
    if not date_strings:
        return {}

    date_ph = ",".join("?" for _ in date_strings)
    params: list[object] = list(date_strings)
    code_clause = ""
    if codes is not None:
        code_list = sorted({str(c) for c in codes})
        if not code_list:
            return {}
        code_ph = ",".join("?" for _ in code_list)
        code_clause = f" AND code IN ({code_ph})"
        params.extend(code_list)

    rows = conn.execute(
        f"""
        SELECT date, code, name, open, high, low, close, volume
        FROM bars
        WHERE date IN ({date_ph}){code_clause}
        ORDER BY code ASC, date ASC
        """,
        params,
    ).fetchall()

    grouped: dict[str, tuple[str, list[BarRow]]] = {}
    for r in rows:
        code = str(r["code"])
        name = str(r["name"])
        bar = BarRow(
            date=_str_to_date(r["date"]),
            open=float(r["open"]),
            high=float(r["high"]),
            low=float(r["low"]),
            close=float(r["close"]),
            volume=int(r["volume"]),
        )
        if code not in grouped:
            grouped[code] = (name, [bar])
        else:
            prev_name, bar_list = grouped[code]
            bar_list.append(bar)
            grouped[code] = (name or prev_name, bar_list)
    return grouped


def select_institution_net_buy_rank(
    conn: sqlite3.Connection,
    *,
    days: int,
    inst: str,
    limit: int = 200,
) -> tuple[list[sqlite3.Row], list[dt.date]]:
    """Return ranked net-buy rows and the trading dates used.

    Each row contains `code`, `name`, and `net`. Dates are returned in
    ascending order.
    """

    inst = (inst or "").strip().lower()
    col_map = {
        "foreign": "foreign_net",
        "trust": "trust_net",
        "dealer": "dealer_net",
        "total": "total_net",
        "foreign_trust": "foreign_net + trust_net",
    }
    col = col_map.get(inst)
    if not col:
        raise ValueError(f"Unknown inst: {inst}")

    days_i = int(days)
    if days_i <= 0:
        raise ValueError("days must be positive")

    cur_dates = conn.execute(
        "SELECT date FROM day_meta ORDER BY date DESC LIMIT ?", (days_i,)
    ).fetchall()
    used_dates = [_str_to_date(r["date"]) for r in cur_dates]
    used_dates.sort()
    if not used_dates:
        return [], []

    # 只彙總 day_meta 內的最後 N 個交易日，避免 holiday/weekend
    rows = conn.execute(
        f"""
        WITH last_dates AS (
          SELECT date FROM day_meta ORDER BY date DESC LIMIT ?
        )
        SELECT it.code AS code,
               MAX(it.name) AS name,
               SUM(it.{col}) AS net
        FROM inst_trades it
        JOIN last_dates ld ON ld.date = it.date
        WHERE it.market = 'TWSE'
        GROUP BY it.code
        HAVING net > 0
        ORDER BY net DESC, it.code ASC
        LIMIT ?
        """,
        (days_i, int(limit)),
    ).fetchall()

    return rows, used_dates


def select_institution_consecutive_buy(
    conn: sqlite3.Connection,
    *,
    days: int,
    inst: str,
) -> list[sqlite3.Row]:
    """Return listed stocks with net buys on each of the latest N trading days."""

    inst = (inst or "").strip().lower()
    col_map = {
        "foreign": "foreign_net",
        "trust": "trust_net",
        "dealer": "dealer_net",
        "total": "total_net",
        "foreign_trust": "foreign_net + trust_net",
    }
    col = col_map.get(inst)
    if not col:
        raise ValueError(f"Unknown inst: {inst}")

    days_i = int(days)
    if days_i <= 0:
        raise ValueError("days must be positive")

    return conn.execute(
        f"""
        WITH last_dates AS (
          SELECT date FROM day_meta
          ORDER BY date DESC
          LIMIT ?
        )
        SELECT it.code AS code,
               MAX(it.name) AS name,
               COUNT(DISTINCT it.date) AS consecutive_days
        FROM inst_trades it
        JOIN last_dates ld ON ld.date = it.date
        WHERE it.market = 'TWSE'
        GROUP BY it.code
        HAVING COUNT(DISTINCT it.date) = (SELECT COUNT(*) FROM last_dates)
           AND SUM(CASE WHEN it.{col} > 0 THEN 1 ELSE 0 END) = (SELECT COUNT(*) FROM last_dates)
        ORDER BY it.code ASC
        """,
        (days_i,),
    ).fetchall()


def select_institution_trades_for_code(
    conn: sqlite3.Connection,
    *,
    code: str,
    days: int = 10,
) -> list[sqlite3.Row]:
    """Return institutional net trades for a stock over its latest N trading days.

    Results are ordered by date in ascending order.
    """

    days_i = int(days)
    if days_i <= 0:
        raise ValueError("days must be positive")

    return conn.execute(
        """
        WITH last_dates AS (
          SELECT date FROM day_meta ORDER BY date DESC LIMIT ?
        )
        SELECT it.date, it.foreign_net, it.trust_net, it.dealer_net, it.total_net
        FROM inst_trades it
        JOIN last_dates ld ON ld.date = it.date
        WHERE it.code = ?
        ORDER BY it.date DESC
        """,
        (days_i, code),
    ).fetchall()


def select_institution_net_buy_rank_full(
    conn: sqlite3.Connection,
    *,
    days: int,
    inst: str,
    market: str,
    limit: int = 200,
) -> tuple[list[sqlite3.Row], list[dt.date]]:
    """Return ranked market-wide net-buy rows and the dates used.

    Rows include each institution's net amount and the selected sort amount;
    dates are returned in ascending order.
    """

    market = str(market or "").strip().upper()
    if market not in {"TWSE", "TPEX"}:
        raise ValueError(f"Unknown market: {market}")

    inst = (inst or "").strip().lower()
    col_map = {
        "foreign": "foreign_net",
        "trust": "trust_net",
        "dealer": "dealer_net",
        "total": "total_net",
        "foreign_trust": "foreign_net + trust_net",
    }
    expr = col_map.get(inst)
    if not expr:
        raise ValueError(f"Unknown inst: {inst}")

    days_i = int(days)
    if days_i <= 0:
        raise ValueError("days must be positive")

    cur_dates = conn.execute(
        "SELECT date FROM day_meta ORDER BY date DESC LIMIT ?", (days_i,)
    ).fetchall()
    used_dates = [_str_to_date(r["date"]) for r in cur_dates]
    used_dates.sort()
    if not used_dates:
        return [], []

    rows = conn.execute(
        f"""
        WITH last_dates AS (
          SELECT date FROM day_meta ORDER BY date DESC LIMIT ?
        )
        SELECT it.code AS code,
               MAX(it.name) AS name,
               SUM(it.foreign_net) AS foreign_net,
               SUM(it.trust_net) AS trust_net,
               SUM(it.dealer_net) AS dealer_net,
               SUM(it.total_net) AS total_net,
               SUM(it.{expr}) AS sort_net
        FROM inst_trades it
        JOIN last_dates ld ON ld.date = it.date
        WHERE it.market = ?
        GROUP BY it.code
        HAVING SUM(it.{expr}) > 0
        ORDER BY sort_net DESC, it.code ASC
        LIMIT ?
        """,
        (days_i, market, int(limit)),
    ).fetchall()

    return rows, used_dates


def upsert_market_caps(
    conn: sqlite3.Connection,
    *,
    asof_date: dt.date,
    company_info_date: str | None,
    rows: list[tuple[str, str, int, float, int]],
    fetched_at: dt.datetime,
) -> None:
    """Store a market-cap snapshot for the given date.

    Each row contains `(code, name, issued_shares, close, market_cap)`.
    """

    asof_s = _date_to_str(asof_date)
    with conn:
        conn.execute("DELETE FROM market_caps WHERE asof_date=?", (asof_s,))
        conn.execute(
            "INSERT INTO market_cap_meta(asof_date, company_info_date, fetched_at) VALUES(?,?,?) "
            "ON CONFLICT(asof_date) DO UPDATE SET company_info_date=excluded.company_info_date, fetched_at=excluded.fetched_at",
            (
                asof_s,
                company_info_date,
                fetched_at.isoformat(timespec="seconds"),
            ),
        )
        if not rows:
            return
        conn.executemany(
            "INSERT INTO market_caps(asof_date, code, name, issued_shares, close, market_cap) VALUES(?,?,?,?,?,?)",
            [
                (asof_s, code, name, int(shares), float(close), int(mcap))
                for (code, name, shares, close, mcap) in rows
            ],
        )


def latest_market_cap_date(conn: sqlite3.Connection) -> dt.date | None:
    """Return the newest date with a saved market-cap snapshot."""
    row = conn.execute(
        "SELECT asof_date FROM market_cap_meta ORDER BY asof_date DESC LIMIT 1"
    ).fetchone()
    return _str_to_date(row["asof_date"]) if row else None


def get_market_cap_meta(
    conn: sqlite3.Connection, asof_date: dt.date
) -> sqlite3.Row | None:
    """Fetch snapshot metadata for a market-cap date."""
    row = conn.execute(
        "SELECT * FROM market_cap_meta WHERE asof_date=?",
        (_date_to_str(asof_date),),
    ).fetchone()
    return row


def select_market_cap_top(
    conn: sqlite3.Connection,
    *,
    asof_date: dt.date,
    limit: int = 200,
) -> list[sqlite3.Row]:
    """Return the largest market-cap stocks for a snapshot date."""
    cur = conn.execute(
        "SELECT code, name, issued_shares, close, market_cap FROM market_caps WHERE asof_date=? ORDER BY market_cap DESC, code ASC LIMIT ?",
        (_date_to_str(asof_date), int(limit)),
    )
    return cur.fetchall()


def resolve_watchlist_code(
    conn: sqlite3.Connection, query: str
) -> tuple[str | None, str | None]:
    """Resolve a stock query by exact code, exact name, or unambiguous match."""
    value = str(query or "").strip()
    if not value:
        return None, None

    # Support autocomplete selections like "2330 台積電"
    first_token = value.split()[0]
    row = conn.execute(
        "SELECT code, name FROM bars WHERE code=? ORDER BY date DESC LIMIT 1",
        (value,),
    ).fetchone()
    if row:
        return str(row["code"]), str(row["name"])

    if first_token != value:
        row = conn.execute(
            "SELECT code, name FROM bars WHERE code=? ORDER BY date DESC LIMIT 1",
            (first_token,),
        ).fetchone()
        if row:
            return str(row["code"]), str(row["name"])

    row = conn.execute(
        "SELECT code, name FROM bars WHERE name=? ORDER BY date DESC LIMIT 1",
        (value,),
    ).fetchone()
    if row:
        return str(row["code"]), str(row["name"])

    rows = conn.execute(
        """
        SELECT code, name
        FROM (
            SELECT code, name, MAX(date) AS max_date
            FROM bars
            WHERE name LIKE ?
            GROUP BY code
        )
        ORDER BY max_date DESC, code ASC
        LIMIT 2
        """,
        (f"%{value}%",),
    ).fetchall()
    if len(rows) == 1:
        return str(rows[0]["code"]), str(rows[0]["name"])
    return None, None


def search_stocks(
    conn: sqlite3.Connection,
    query: str,
    *,
    limit: int = 20,
) -> list[dict[str, str]]:
    """Search stored stocks by code or name, prioritizing exact and prefix matches."""
    value = str(query or "").strip()
    if not value:
        return []

    like_contains = f"%{value}%"
    like_prefix = f"{value}%"
    rows = conn.execute(
        """
        WITH latest_stocks AS (
            SELECT b.code, b.name
            FROM bars b
            JOIN (
                SELECT code, MAX(date) AS max_date
                FROM bars
                GROUP BY code
            ) m ON m.code = b.code AND m.max_date = b.date
        )
        SELECT code, name
        FROM latest_stocks
        WHERE code LIKE ? OR name LIKE ?
        ORDER BY
            CASE
                WHEN code = ? THEN 0
                WHEN name = ? THEN 1
                WHEN code LIKE ? THEN 2
                WHEN name LIKE ? THEN 3
                ELSE 4
            END,
            code ASC
        LIMIT ?
        """,
        (
            like_contains,
            like_contains,
            value,
            value,
            like_prefix,
            like_prefix,
            max(1, int(limit)),
        ),
    ).fetchall()
    return [
        {"code": str(row["code"]), "name": str(row["name"])} for row in rows
    ]


@contextlib.contextmanager
def db_session(db_path: str):
    """Yield an initialized database connection and always close it."""
    conn = connect(db_path)
    try:
        init_db(conn)
        yield conn
    finally:
        conn.close()
