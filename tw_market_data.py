from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import random
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass
from typing import Iterable

CODE_RE = re.compile(r"^\d{4,6}$")
DEFAULT_USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123 Safari/537.36"

_MEMORY_CACHE_MAX = 256
_MEMORY_CACHE_LOCK = threading.Lock()
_MEMORY_CACHE: OrderedDict[tuple[str, str], object] = OrderedDict()


def disk_cache_enabled() -> bool:
    """Return True only when disk caching is explicitly enabled via env var."""
    return os.environ.get("STOCK_USE_DISK_CACHE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def clear_memory_cache() -> None:
    """Clear the bounded in-memory response cache."""
    with _MEMORY_CACHE_LOCK:
        _MEMORY_CACHE.clear()


def _mem_cache_get(cache_dir: str, cache_key: str) -> tuple[bool, object]:
    """Fetch a value from the bounded in-memory cache."""
    key = (cache_dir, cache_key)
    with _MEMORY_CACHE_LOCK:
        if key not in _MEMORY_CACHE:
            return False, None
        _MEMORY_CACHE.move_to_end(key)
        return True, _MEMORY_CACHE[key]


def _mem_cache_set(cache_dir: str, cache_key: str, value: object) -> None:
    """Store a value in the bounded in-memory cache."""
    key = (cache_dir, cache_key)
    with _MEMORY_CACHE_LOCK:
        _MEMORY_CACHE[key] = value
        _MEMORY_CACHE.move_to_end(key)
        while len(_MEMORY_CACHE) > _MEMORY_CACHE_MAX:
            _MEMORY_CACHE.popitem(last=False)


@dataclass(frozen=True)
class DailyBar:
    """Represent daily OHLCV data for one listed or OTC stock."""

    date: dt.date
    code: str
    name: str
    open: float
    high: float
    low: float
    close: float
    volume: int
    market: str  # TWSE | TPEX


@dataclass(frozen=True)
class InstitutionTrade:
    """Represent one stock's institutional net trades for a trading day."""

    date: dt.date
    code: str
    name: str
    foreign_net: int
    trust_net: int
    dealer_net: int
    total_net: int
    market: str  # TWSE | TPEX


@dataclass(frozen=True)
class MarginTrade:
    """Represent one stock's daily margin and short-selling balances (in lots)."""

    date: dt.date
    code: str
    name: str
    market: str  # TWSE | TPEX
    financing_prev: int
    financing_balance: int
    financing_change: int
    financing_limit: int
    securities_prev: int
    securities_balance: int
    securities_change: int
    securities_limit: int
    offset: int


@dataclass(frozen=True)
class TdccHolderRow:
    """Represent one stock's weekly TDCC shareholding dispersion summary."""

    date: dt.date
    code: str
    total_holders: int
    total_shares: int
    holders_400: int
    shares_400: int
    pct_400: float
    holders_1000: int
    shares_1000: int
    pct_1000: float


def _to_roc_date(d: dt.date) -> str:
    """Format a date as a slash-separated ROC calendar date."""
    return f"{d.year - 1911:03d}/{d.month:02d}/{d.day:02d}"


def _to_roc_compact(d: dt.date) -> str:
    """Format a date as a compact ROC calendar date."""
    return f"{d.year - 1911:03d}{d.month:02d}{d.day:02d}"


def _roc_compact_to_date(s: str) -> dt.date:
    """Parse a seven-digit ROC date into a Gregorian date."""
    s = str(s).strip()
    if not re.match(r"^\d{7}$", s):
        raise ValueError(f"ROC date format unexpected: {s}")
    y = 1911 + int(s[:3])
    m = int(s[3:5])
    d = int(s[5:7])
    return dt.date(y, m, d)


def _parse_price(value: str) -> float | None:
    """Parse a formatted price, returning None for unavailable values."""
    v = str(value).strip()
    if not v or v in {"--", "---", "-", "N/A"}:
        return None
    v = v.replace(",", "")
    try:
        return float(v)
    except ValueError:
        return None


def _parse_int(value: str) -> int | None:
    """Parse a formatted numeric field as an integer."""
    v = str(value).strip()
    if not v or v in {"--", "---", "-", "N/A"}:
        return None
    v = v.replace(",", "")
    try:
        return int(float(v))
    except ValueError:
        return None


def _ssl_context() -> ssl.SSLContext:
    """Build an HTTPS context using certifi roots when available."""
    try:
        import certifi  # type: ignore

        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ctx = ssl.create_default_context()

    # Some endpoints (notably certain TW/TPEx hosts) may present certificate chains
    # that fail OpenSSL's strict X.509 checks (e.g., Missing Subject Key Identifier)
    # on some macOS/Python builds. Relax strict mode while keeping CA verification.
    try:
        strict_flag = getattr(ssl, "VERIFY_X509_STRICT", 0)
        if strict_flag:
            ctx.verify_flags &= ~strict_flag
    except Exception:
        pass

    return ctx


def _fetch_json_any(
    url: str,
    *,
    timeout: int = 30,
    retries: int = 3,
    user_agent: str = DEFAULT_USER_AGENT,
) -> object:
    """Like _fetch_json, but allows non-dict JSON payloads (e.g. list from OpenAPI)."""

    last_err: Exception | None = None
    context = _ssl_context()
    insecure_allowed = os.environ.get("STOCK_SCREENER_INSECURE") == "1"

    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": user_agent}
            )
            with urllib.request.urlopen(
                req, timeout=timeout, context=context
            ) as resp:
                raw = resp.read()
            return json.loads(raw.decode("utf-8", errors="replace"))
        except ssl.SSLCertVerificationError as e:
            last_err = e
            if insecure_allowed:
                context = ssl._create_unverified_context()  # noqa: S501
                continue
            break
        except (
            urllib.error.URLError,
            urllib.error.HTTPError,
            json.JSONDecodeError,
        ) as e:
            last_err = e
            if attempt == retries - 1:
                break
            time.sleep(1.2 * (2**attempt))

    if isinstance(last_err, ssl.SSLCertVerificationError):
        raise RuntimeError(
            "HTTPS 憑證驗證失敗。建議使用 conda/venv 的 Python 執行；"
            "或在你了解風險下暫時設定 STOCK_SCREENER_INSECURE=1"
        )
    raise RuntimeError(f"抓取失敗: {url} ({last_err})")


def _fetch_json(
    url: str,
    *,
    timeout: int = 30,
    retries: int = 3,
    user_agent: str = DEFAULT_USER_AGENT,
) -> dict:
    """Fetch a JSON object with retries and verified HTTPS by default."""
    last_err: Exception | None = None
    context = _ssl_context()
    insecure_allowed = os.environ.get("STOCK_SCREENER_INSECURE") == "1"

    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": user_agent}
            )
            with urllib.request.urlopen(
                req, timeout=timeout, context=context
            ) as resp:
                raw = resp.read()
            return json.loads(raw.decode("utf-8", errors="replace"))
        except ssl.SSLCertVerificationError as e:
            last_err = e
            if insecure_allowed:
                context = ssl._create_unverified_context()  # noqa: S501
                continue
            break
        except (
            urllib.error.URLError,
            urllib.error.HTTPError,
            json.JSONDecodeError,
        ) as e:
            last_err = e
            if attempt == retries - 1:
                break
            time.sleep(1.2 * (2**attempt))

    if isinstance(last_err, ssl.SSLCertVerificationError):
        raise RuntimeError(
            "HTTPS 憑證驗證失敗。建議使用 conda/venv 的 Python 執行；"
            "或在你了解風險下暫時設定 STOCK_SCREENER_INSECURE=1"
        )
    raise RuntimeError(f"抓取失敗: {url} ({last_err})")


def _is_cacheable_payload(payload: object) -> bool:
    """Avoid caching TWSE/TPEx responses that explicitly report non-OK status."""
    if isinstance(payload, dict) and "stat" in payload:
        return str(payload.get("stat") or "").strip().upper() == "OK"
    return True


def _load_or_fetch_json(
    cache_dir: str, cache_key: str, url: str, *, use_cache: bool
) -> dict:
    """Load a cached JSON object (RAM by default, disk only if enabled) or fetch it."""
    use_disk = disk_cache_enabled()
    if use_cache:
        hit, cached = _mem_cache_get(cache_dir, cache_key)
        if hit and isinstance(cached, dict) and _is_cacheable_payload(cached):
            return cached
        if use_disk:
            path = os.path.join(cache_dir, f"{cache_key}.json")
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    payload = json.load(f)
                if _is_cacheable_payload(payload):
                    _mem_cache_set(cache_dir, cache_key, payload)
                    return payload

    payload = _fetch_json(url)
    if _is_cacheable_payload(payload):
        _mem_cache_set(cache_dir, cache_key, payload)
        if use_disk:
            os.makedirs(cache_dir, exist_ok=True)
            path = os.path.join(cache_dir, f"{cache_key}.json")
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, path)
    return payload


def _load_or_fetch_json_any(
    cache_dir: str, cache_key: str, url: str, *, use_cache: bool
) -> object:
    """Load or fetch cached JSON (RAM by default, disk only if enabled)."""
    use_disk = disk_cache_enabled()
    if use_cache:
        hit, cached = _mem_cache_get(cache_dir, cache_key)
        if hit and _is_cacheable_payload(cached):
            return cached
        if use_disk:
            path = os.path.join(cache_dir, f"{cache_key}.json")
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    payload = json.load(f)
                if _is_cacheable_payload(payload):
                    _mem_cache_set(cache_dir, cache_key, payload)
                    return payload

    payload = _fetch_json_any(url)
    if _is_cacheable_payload(payload):
        _mem_cache_set(cache_dir, cache_key, payload)
        if use_disk:
            os.makedirs(cache_dir, exist_ok=True)
            path = os.path.join(cache_dir, f"{cache_key}.json")
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, path)
    return payload


def _twse_daily_url(d: dt.date) -> str:
    """Build the TWSE daily-prices endpoint URL for a date."""
    return f"https://www.twse.com.tw/exchangeReport/MI_INDEX?response=json&date={d:%Y%m%d}&type=ALL"


def _tpex_daily_url(d: dt.date) -> str:
    """Build the TPEx daily-prices endpoint URL for a date."""
    roc = urllib.parse.quote(_to_roc_date(d))
    return f"https://www.tpex.org.tw/web/stock/aftertrading/daily_close_quotes/stk_quote_result.php?l=zh-tw&o=json&d={roc}&s=0,asc,0"


def _tpex_openapi_daily_url() -> str:
    """Return the TPEx latest daily-prices OpenAPI URL."""
    return (
        "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
    )


def _twse_openapi_company_basic_url() -> str:
    """Return the TWSE company basic-information OpenAPI URL."""
    return "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"


@dataclass(frozen=True)
class CompanyShareInfo:
    """Store a listed company's name and issued ordinary-share count."""

    code: str
    name: str
    issued_shares: int


def fetch_twse_company_share_info(
    *,
    cache_dir: str,
    use_cache: bool = True,
) -> tuple[str | None, list[CompanyShareInfo]]:
    """Fetch listed-company details, including issued ordinary shares.

    Return the publication date and company rows. The date uses compact ROC
    notation, such as `1150427`.
    """

    payload = _load_or_fetch_json_any(
        cache_dir,
        "twse_company_basic",
        _twse_openapi_company_basic_url(),
        use_cache=use_cache,
    )
    if not isinstance(payload, list) or not payload:
        return None, []

    asof_roc = str(payload[0].get("出表日期") or "").strip() or None
    out: list[CompanyShareInfo] = []
    for row in payload:
        try:
            code = str(row.get("公司代號") or "").strip()
            if not CODE_RE.match(code):
                continue
            name = str(
                row.get("公司簡稱") or row.get("公司名稱") or ""
            ).strip()
            if not name:
                continue
            if _is_derivative_like(name):
                continue
            issued_raw = row.get("已發行普通股數或TDR原股發行股數")
            issued = _parse_int(issued_raw)
            if issued is None or issued <= 0:
                continue
            out.append(
                CompanyShareInfo(
                    code=code, name=name, issued_shares=int(issued)
                )
            )
        except Exception:
            continue

    return asof_roc, out


def _twse_t86_url(d: dt.date) -> str:
    """Build the TWSE institutional-trading endpoint URL for a date."""
    # 三大法人買賣超日報（上市）
    return f"https://www.twse.com.tw/fund/T86?response=json&date={d:%Y%m%d}&selectType=ALL"


def _tpex_3inst_url(d: dt.date) -> str:
    """Build the TPEx institutional-trading endpoint URL for a date."""
    # 三大法人買賣明細資訊（上櫃）
    roc = urllib.parse.quote(_to_roc_date(d))
    return f"https://www.tpex.org.tw/web/stock/3insti/daily_trade/3itrade_hedge_result.php?l=zh-tw&d={roc}"


def _parse_tpex_3inst(payload: dict, d: dt.date) -> list[InstitutionTrade]:
    """Parse TPEx institutional data, ignoring stale or malformed dates."""
    if str(payload.get("stat") or "").lower() != "ok":
        return []

    tables = payload.get("tables") or []
    if not tables or not isinstance(tables, list):
        return []

    table = tables[0] if isinstance(tables[0], dict) else None
    if not table:
        return []

    # TPEx 回傳的是 ROC 日期字串（例如 115/04/29）。非交易日有時會回前一交易日；若不一致視為無資料。
    try:
        table_date = str(table.get("date") or "").strip()
        if table_date and table_date != _to_roc_date(d):
            return []
    except Exception:
        return []

    fields = [str(x).strip() for x in (table.get("fields") or [])]
    if len(fields) < 24:
        return []

    # 欄位順序（fields_len=24, row_len=24）：
    # 0 code, 1 name,
    # 2..22: 7 組 (buy,sell,net) => net index = 4,7,10,13,16,19,22
    # 23: 三大法人買賣超股數合計
    # 我們採用：
    # - 外資(含外資自營商) net => index 10
    # - 投信 net => index 13
    # - 自營商合計 net => index 22
    # - 三大法人合計 net => index 23
    i_code, i_name = 0, 1
    i_foreign_net, i_trust_net, i_dealer_net, i_total_net = 10, 13, 22, 23
    max_i = max(i_total_net, i_dealer_net, i_trust_net, i_foreign_net)

    out: list[InstitutionTrade] = []
    for row in (table.get("data") or []) or []:
        if not isinstance(row, list) or len(row) <= max_i:
            continue

        code = str(row[i_code]).strip()
        if not CODE_RE.match(code):
            continue
        name = str(row[i_name]).strip()
        if _is_derivative_like(name):
            continue

        foreign_net = _parse_int(row[i_foreign_net])
        trust_net = _parse_int(row[i_trust_net])
        dealer_net = _parse_int(row[i_dealer_net])
        total_net = _parse_int(row[i_total_net])
        if None in {foreign_net, trust_net, dealer_net, total_net}:
            continue

        out.append(
            InstitutionTrade(
                date=d,
                code=code,
                name=name,
                foreign_net=int(foreign_net),
                trust_net=int(trust_net),
                dealer_net=int(dealer_net),
                total_net=int(total_net),
                market="TPEX",
            )
        )

    return out


def _parse_twse_t86(payload: dict, d: dt.date) -> list[InstitutionTrade]:
    """Parse a TWSE T86 response into per-stock institutional net trades."""
    if payload.get("stat") != "OK":
        return []

    fields = [str(x).strip() for x in payload.get("fields", [])]

    def idx(name: str) -> int | None:
        """Find a TWSE field position, or None when it is absent."""
        try:
            return fields.index(name)
        except ValueError:
            return None

    i_code = idx("證券代號")
    i_name = idx("證券名稱")
    i_foreign = idx("外陸資買賣超股數(不含外資自營商)")
    i_trust = idx("投信買賣超股數")
    i_dealer = idx("自營商買賣超股數")
    i_total = idx("三大法人買賣超股數")

    if None in {i_code, i_name, i_foreign, i_trust, i_dealer, i_total}:
        return []

    max_i = max(
        int(i_code),
        int(i_name),
        int(i_foreign),
        int(i_trust),
        int(i_dealer),
        int(i_total),
    )

    out: list[InstitutionTrade] = []
    for row in payload.get("data", []) or []:
        if not row:
            continue
        # 有些列會缺少尾端欄位（例如部分證券），避免 IndexError
        if not isinstance(row, list) or len(row) <= max_i:
            continue
        code = str(row[i_code]).strip()
        if not CODE_RE.match(code):
            continue
        name = str(row[i_name]).strip()
        if _is_derivative_like(name):
            continue

        foreign_net = _parse_int(row[i_foreign])
        trust_net = _parse_int(row[i_trust])
        dealer_net = _parse_int(row[i_dealer])
        total_net = _parse_int(row[i_total])
        if None in {foreign_net, trust_net, dealer_net, total_net}:
            continue

        out.append(
            InstitutionTrade(
                date=d,
                code=code,
                name=name,
                foreign_net=int(foreign_net),
                trust_net=int(trust_net),
                dealer_net=int(dealer_net),
                total_net=int(total_net),
                market="TWSE",
            )
        )

    return out


def _is_derivative_like(name: str) -> bool:
    """Identify likely warrants and other derivative securities by name."""
    # 保守排除典型權證/牛熊證關鍵字
    n = name.strip()
    keywords = ("權證", "牛", "熊", "購", "售")
    return any(k in n for k in keywords)


def _parse_twse_daily(payload: dict, d: dt.date) -> list[DailyBar]:
    """Parse a TWSE daily market response into OHLCV bars."""
    if payload.get("stat") != "OK":
        return []

    table = None
    for t in payload.get("tables", []):
        title = t.get("title") or ""
        if "每日收盤行情(全部)" in title:
            table = t
            break
    if not table:
        return []

    fields = [str(x).strip() for x in table.get("fields", [])]

    def idx(name: str) -> int | None:
        """Find a TWSE quote field position, or None if absent."""
        try:
            return fields.index(name)
        except ValueError:
            return None

    i_code = idx("證券代號")
    i_name = idx("證券名稱")
    i_vol = idx("成交股數")
    i_open = idx("開盤價")
    # TWSE 有時欄位帶前置空白
    i_high = idx("最高價")
    if i_high is None:
        i_high = idx(" 最高價")
    i_low = idx("最低價")
    i_close = idx("收盤價")

    if None in {i_code, i_name, i_vol, i_open, i_high, i_low, i_close}:
        return []

    bars: list[DailyBar] = []
    for row in table.get("data", []):
        if not row:
            continue
        code = str(row[i_code]).strip()
        if not CODE_RE.match(code):
            continue
        name = str(row[i_name]).strip()
        if _is_derivative_like(name):
            continue

        vol = _parse_int(row[i_vol])
        o = _parse_price(row[i_open])
        h = _parse_price(row[i_high])
        low = _parse_price(row[i_low])
        c = _parse_price(row[i_close])
        if None in {vol, o, h, low, c}:
            continue

        bars.append(
            DailyBar(
                date=d,
                code=code,
                name=name,
                open=float(o),
                high=float(h),
                low=float(low),
                close=float(c),
                volume=int(vol),
                market="TWSE",
            )
        )
    return bars


def _parse_tpex_daily(payload: dict, d: dt.date) -> list[DailyBar]:
    """Parse a TPEx daily market response into OHLCV bars."""
    if str(payload.get("stat")).lower() != "ok":
        return []

    # TPEx 在休市/非交易日可能回傳「前一交易日」資料；若日期不一致則視為該日無資料
    try:
        payload_date = str(payload.get("date") or "").strip()
        if payload_date and payload_date.isdigit():
            if payload_date != d.strftime("%Y%m%d"):
                return []
    except Exception:
        return []

    tables = payload.get("tables") or []
    if not tables:
        return []

    table = tables[0]
    # TPEx 欄位名稱可能含空白
    raw_fields = [str(x) for x in table.get("fields", [])]
    fields = [f.strip().replace(" ", "") for f in raw_fields]

    def idx(name: str) -> int | None:
        """Find a normalized TPEx quote field position, if present."""
        try:
            return fields.index(name)
        except ValueError:
            return None

    i_code = idx("代號")
    i_name = idx("名稱")
    i_close = idx("收盤")
    i_open = idx("開盤")
    i_high = idx("最高")
    i_low = idx("最低")
    # 成交股數在欄位中可能叫「成交股 數」
    i_vol = None
    for i, f in enumerate(fields):
        if f in {"成交股數", "成交股數量", "成交股數(股)", "成交股數(張)"}:
            i_vol = i
            break
        if "成交股" in f and "數" in f:
            i_vol = i
            break

    if None in {i_code, i_name, i_vol, i_open, i_high, i_low, i_close}:
        return []

    max_i = max(
        int(i_code),
        int(i_name),
        int(i_vol),
        int(i_open),
        int(i_high),
        int(i_low),
        int(i_close),
    )

    bars: list[DailyBar] = []
    for row in table.get("data", []):
        if not row:
            continue
        if not isinstance(row, list) or len(row) <= max_i:
            continue
        code = str(row[i_code]).strip()
        if not CODE_RE.match(code):
            continue
        name = str(row[i_name]).strip()
        if _is_derivative_like(name):
            continue

        vol = _parse_int(row[i_vol])
        o = _parse_price(row[i_open])
        h = _parse_price(row[i_high])
        low = _parse_price(row[i_low])
        c = _parse_price(row[i_close])
        if None in {vol, o, h, low, c}:
            continue

        bars.append(
            DailyBar(
                date=d,
                code=code,
                name=name,
                open=float(o),
                high=float(h),
                low=float(low),
                close=float(c),
                volume=int(vol),
                market="TPEX",
            )
        )

    return bars


def fetch_twse_daily_bars(
    d: dt.date,
    *,
    cache_dir: str,
    use_cache: bool = True,
) -> list[DailyBar]:
    """Fetch and parse one date of TWSE daily bars."""
    # 台股不在週六/週日交易；避免週末端點回傳前一交易日而誤寫日期
    if d.weekday() >= 5:
        return []
    payload = _load_or_fetch_json(
        cache_dir, f"twse_{d:%Y%m%d}", _twse_daily_url(d), use_cache=use_cache
    )
    return _parse_twse_daily(payload, d)


def fetch_tpex_daily_bars(
    d: dt.date,
    *,
    cache_dir: str,
    use_cache: bool = True,
) -> list[DailyBar]:
    """Fetch and parse one date of TPEx daily bars."""
    # 台股不在週六/週日交易；避免週末端點回前一交易日而誤寫日期
    if d.weekday() >= 5:
        return []
    payload = _load_or_fetch_json(
        cache_dir, f"tpex_{d:%Y%m%d}", _tpex_daily_url(d), use_cache=use_cache
    )
    return _parse_tpex_daily(payload, d)


def fetch_twse_institution_trades(
    d: dt.date,
    *,
    cache_dir: str,
    use_cache: bool = True,
) -> list[InstitutionTrade]:
    """Fetch and parse one date of TWSE institutional trades."""
    # 台股不在週六/週日交易；避免週末端點回傳前一交易日而誤寫日期
    if d.weekday() >= 5:
        return []
    payload = _load_or_fetch_json(
        cache_dir,
        f"twse_t86_{d:%Y%m%d}",
        _twse_t86_url(d),
        use_cache=use_cache,
    )
    return _parse_twse_t86(payload, d)


def fetch_tpex_institution_trades(
    d: dt.date,
    *,
    cache_dir: str,
    use_cache: bool = True,
) -> list[InstitutionTrade]:
    """Fetch and parse one date of TPEx institutional trades."""
    # 台股不在週六/週日交易；避免週末端點回前一交易日而誤寫日期
    if d.weekday() >= 5:
        return []
    payload = _load_or_fetch_json(
        cache_dir,
        f"tpex_3inst_{_to_roc_compact(d)}",
        _tpex_3inst_url(d),
        use_cache=use_cache,
    )
    return _parse_tpex_3inst(payload, d)


def fetch_tpex_latest_snapshot(
    *,
    cache_dir: str,
    use_cache: bool = True,
) -> tuple[dt.date, list[DailyBar]]:
    """Fetch the latest OTC daily quote snapshot from the TPEx OpenAPI.

    This endpoint currently returns only the latest date and does not support
    historical queries.
    """

    url = _tpex_openapi_daily_url()
    payload = _load_or_fetch_json(
        cache_dir, "tpex_openapi_latest", url, use_cache=use_cache
    )
    if not isinstance(payload, list) or not payload:
        return (dt.date.today(), [])

    snapshot_date = _roc_compact_to_date(payload[0].get("Date"))
    bars: list[DailyBar] = []
    for row in payload:
        try:
            code = str(row.get("SecuritiesCompanyCode", "")).strip()
            if not CODE_RE.match(code):
                continue
            name = str(row.get("CompanyName", "")).strip()
            if _is_derivative_like(name):
                continue
            o = _parse_price(row.get("Open"))
            h = _parse_price(row.get("High"))
            low = _parse_price(row.get("Low"))
            c = _parse_price(row.get("Close"))
            v = _parse_int(row.get("TradingShares"))
            if None in {o, h, low, c, v}:
                continue
            bars.append(
                DailyBar(
                    date=snapshot_date,
                    code=code,
                    name=name,
                    open=float(o),
                    high=float(h),
                    low=float(low),
                    close=float(c),
                    volume=int(v),
                    market="TPEX",
                )
            )
        except Exception:
            continue

    return snapshot_date, bars


def fetch_daily_bars(
    d: dt.date,
    *,
    cache_dir: str,
    use_cache: bool = True,
    per_request_delay: float = 0.4,
) -> tuple[list[DailyBar], list[DailyBar]]:
    """Return TWSE and TPEx bars; both lists are usually empty on holidays."""

    # 台股不在週六/週日交易；直接視為非交易日
    if d.weekday() >= 5:
        return [], []

    twse_payload = _load_or_fetch_json(
        cache_dir, f"twse_{d:%Y%m%d}", _twse_daily_url(d), use_cache=use_cache
    )
    time.sleep(per_request_delay + random.random() * 0.2)
    tpex_cache_key = f"tpex_{d:%Y%m%d}"
    tpex_url = _tpex_daily_url(d)
    tpex_payload = _load_or_fetch_json(
        cache_dir, tpex_cache_key, tpex_url, use_cache=use_cache
    )

    # TPEx 在休市或端點異常時，可能回傳非查詢日的資料；若遇到日期不一致，嘗試繞過 cache 再抓一次
    # 以避免 cache 被「錯日資料」污染，導致後續回補永遠拿不到正確日期。
    try:
        payload_date = str(tpex_payload.get("date") or "").strip()
        if (
            payload_date
            and payload_date.isdigit()
            and payload_date != d.strftime("%Y%m%d")
        ):
            fresh = _fetch_json(tpex_url)
            fresh_date = str(fresh.get("date") or "").strip()
            if (
                fresh_date
                and fresh_date.isdigit()
                and fresh_date == d.strftime("%Y%m%d")
            ):
                # overwrite cache with the correct payload
                _mem_cache_set(cache_dir, tpex_cache_key, fresh)
                if disk_cache_enabled():
                    os.makedirs(cache_dir, exist_ok=True)
                    path = os.path.join(cache_dir, f"{tpex_cache_key}.json")
                    tmp = f"{path}.tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(fresh, f, ensure_ascii=False)
                    os.replace(tmp, path)
                tpex_payload = fresh
    except Exception:
        # 保守：出錯就交給 parser 判斷回空
        pass

    return _parse_twse_daily(twse_payload, d), _parse_tpex_daily(
        tpex_payload, d
    )


def _twse_margin_url(d: dt.date) -> str:
    """Build the TWSE MI_MARGN endpoint URL for a date."""
    return (
        "https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN"
        f"?response=json&date={d:%Y%m%d}&selectType=ALL"
    )


def parse_twse_margin_trades(payload: object, d: dt.date) -> list[MarginTrade]:
    """Parse TWSE MI_MARGN response into per-stock margin and short-sale rows."""
    if not isinstance(payload, dict):
        return []
    if str(payload.get("stat") or "").upper() != "OK":
        return []

    tables: list[dict] = []
    for key in ("tables", "data"):
        raw_tables = payload.get(key)
        if isinstance(raw_tables, list):
            tables.extend(t for t in raw_tables if isinstance(t, dict))

    for table in tables:
        fields = [
            str(x).strip()
            for x in (table.get("fields") or table.get("columns") or [])
        ]
        rows = table.get("data") or []
        if not isinstance(rows, list) or "代號" not in fields or "名稱" not in fields:
            continue

        code_idx = fields.index("代號")
        name_idx = fields.index("名稱")
        prev_indices = [i for i, f in enumerate(fields) if f == "前日餘額"]
        today_indices = [i for i, f in enumerate(fields) if f == "今日餘額"]
        limit_indices = [
            i for i, f in enumerate(fields) if "限額" in f
        ]
        offset_idx = fields.index("資券互抵") if "資券互抵" in fields else None

        if len(prev_indices) < 2 or len(today_indices) < 2:
            continue

        f_prev_idx, s_prev_idx = prev_indices[0], prev_indices[1]
        f_today_idx, s_today_idx = today_indices[0], today_indices[1]
        f_limit_idx = limit_indices[0] if len(limit_indices) >= 1 else None
        s_limit_idx = limit_indices[1] if len(limit_indices) >= 2 else None
        required_max = max(
            code_idx, name_idx, f_prev_idx, f_today_idx, s_prev_idx, s_today_idx
        )

        out: list[MarginTrade] = []
        for raw in rows:
            if not isinstance(raw, list) or len(raw) <= required_max:
                continue
            code = str(raw[code_idx]).strip()
            name = str(raw[name_idx]).strip()
            if not code or not name:
                continue

            f_prev = _parse_int(raw[f_prev_idx])
            f_bal = _parse_int(raw[f_today_idx])
            s_prev = _parse_int(raw[s_prev_idx])
            s_bal = _parse_int(raw[s_today_idx])
            if None in {f_prev, f_bal, s_prev, s_bal}:
                continue

            f_limit = (
                _parse_int(raw[f_limit_idx])
                if f_limit_idx is not None and len(raw) > f_limit_idx
                else None
            )
            s_limit = (
                _parse_int(raw[s_limit_idx])
                if s_limit_idx is not None and len(raw) > s_limit_idx
                else None
            )
            offset_val = (
                _parse_int(raw[offset_idx])
                if offset_idx is not None and len(raw) > offset_idx
                else None
            )

            out.append(
                MarginTrade(
                    date=d,
                    code=code,
                    name=name,
                    market="TWSE",
                    financing_prev=int(f_prev),
                    financing_balance=int(f_bal),
                    financing_change=int(f_bal) - int(f_prev),
                    financing_limit=int(f_limit or 0),
                    securities_prev=int(s_prev),
                    securities_balance=int(s_bal),
                    securities_change=int(s_bal) - int(s_prev),
                    securities_limit=int(s_limit or 0),
                    offset=int(offset_val or 0),
                )
            )
        return out

    return []


def fetch_twse_margin_payload(
    d: dt.date,
    *,
    cache_dir: str,
    use_cache: bool = True,
) -> dict:
    """Load or fetch TWSE MI_MARGN JSON, ignoring and never caching non-OK payloads."""
    if d.weekday() >= 5:
        return {}
    cache_key = f"market_margin_{d:%Y%m%d}"
    use_disk = disk_cache_enabled()
    if use_cache:
        hit, cached = _mem_cache_get(cache_dir, cache_key)
        if (
            hit
            and isinstance(cached, dict)
            and str(cached.get("stat") or "").upper() == "OK"
        ):
            return cached
        if use_disk:
            path = os.path.join(cache_dir, f"{cache_key}.json")
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        disk_cached = json.load(f)
                    if (
                        isinstance(disk_cached, dict)
                        and str(disk_cached.get("stat") or "").upper() == "OK"
                    ):
                        _mem_cache_set(cache_dir, cache_key, disk_cached)
                        return disk_cached
                except Exception:
                    pass

    payload = _fetch_json_any(_twse_margin_url(d))
    if isinstance(payload, dict) and str(payload.get("stat") or "").upper() == "OK":
        _mem_cache_set(cache_dir, cache_key, payload)
        if use_disk:
            os.makedirs(cache_dir, exist_ok=True)
            path = os.path.join(cache_dir, f"{cache_key}.json")
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, path)
        return payload
    return payload if isinstance(payload, dict) else {}


def fetch_twse_margin_trades(
    d: dt.date,
    *,
    cache_dir: str,
    use_cache: bool = True,
) -> list[MarginTrade]:
    """Fetch TWSE MI_MARGN per-stock margin/short rows, sharing the market cache."""
    if d.weekday() >= 5:
        return []
    try:
        payload = fetch_twse_margin_payload(
            d, cache_dir=cache_dir, use_cache=use_cache
        )
    except Exception:
        return []
    return parse_twse_margin_trades(payload, d)


TDCC_OD_URL = "https://smart.tdcc.com.tw/opendata/getOD.ashx?id=1-5"


def parse_tdcc_holders_csv(
    csv_text: str,
) -> tuple[dt.date | None, list[TdccHolderRow]]:
    """Parse TDCC open-data shareholding dispersion CSV into per-stock rows.

    Level 12-15 = >= 400 lots (> 400,000 shares); level 15 = >= 1,000 lots;
    level 17 = total row per stock.
    """
    text = (csv_text or "").lstrip("\ufeff").strip()
    if not text:
        return None, []

    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if not header:
        return None, []
    fields = [str(col).strip() for col in header]

    def _find_col(candidates: tuple[str, ...], fallback: int) -> int:
        for idx, name in enumerate(fields):
            if any(cand in name for cand in candidates):
                return idx
        return fallback

    date_idx = _find_col(("資料日期", "日期"), 0)
    code_idx = _find_col(("證券代號", "代號"), 1)
    level_idx = _find_col(("持股分級", "分級"), 2)
    holders_idx = _find_col(("人數",), 3)
    shares_idx = _find_col(("股數",), 4)
    pct_idx = _find_col(("比例",), 5)
    min_cols = max(date_idx, code_idx, level_idx, holders_idx, shares_idx, pct_idx) + 1

    agg: dict[str, dict[str, float | int]] = {}
    data_date: dt.date | None = None

    for raw in reader:
        if len(raw) < min_cols:
            continue
        date_raw = str(raw[date_idx]).strip()
        if data_date is None and len(date_raw) == 8 and date_raw.isdigit():
            try:
                data_date = dt.date(
                    int(date_raw[:4]), int(date_raw[4:6]), int(date_raw[6:8])
                )
            except ValueError:
                pass

        code = str(raw[code_idx]).strip()
        level = _parse_int(raw[level_idx])
        holders = _parse_int(raw[holders_idx])
        shares = _parse_int(raw[shares_idx])
        pct = _parse_price(raw[pct_idx])
        if not code or level is None:
            continue
        holders_i = int(holders or 0)
        shares_i = int(shares or 0)
        pct_f = float(pct or 0.0)

        entry = agg.setdefault(
            code,
            {
                "total_holders": 0,
                "total_shares": 0,
                "sum_holders": 0,
                "sum_shares": 0,
                "holders_400": 0,
                "shares_400": 0,
                "pct_400_sum": 0.0,
                "holders_1000": 0,
                "shares_1000": 0,
                "pct_1000_sum": 0.0,
            },
        )
        if level == 17:
            entry["total_holders"] = holders_i
            entry["total_shares"] = shares_i
        elif 1 <= level <= 15:
            entry["sum_holders"] = int(entry["sum_holders"]) + holders_i
            entry["sum_shares"] = int(entry["sum_shares"]) + shares_i
            if level in (12, 13, 14, 15):
                entry["holders_400"] = int(entry["holders_400"]) + holders_i
                entry["shares_400"] = int(entry["shares_400"]) + shares_i
                entry["pct_400_sum"] = float(entry["pct_400_sum"]) + pct_f
            if level == 15:
                entry["holders_1000"] = int(entry["holders_1000"]) + holders_i
                entry["shares_1000"] = int(entry["shares_1000"]) + shares_i
                entry["pct_1000_sum"] = float(entry["pct_1000_sum"]) + pct_f

    if data_date is None:
        return None, []

    out: list[TdccHolderRow] = []
    for code, entry in sorted(agg.items()):
        total_holders = int(entry["total_holders"]) or int(entry["sum_holders"])
        total_shares = int(entry["total_shares"]) or int(entry["sum_shares"])
        shares_400 = int(entry["shares_400"])
        shares_1000 = int(entry["shares_1000"])
        pct_400 = (
            (shares_400 / total_shares) * 100.0
            if total_shares > 0
            else float(entry["pct_400_sum"])
        )
        pct_1000 = (
            (shares_1000 / total_shares) * 100.0
            if total_shares > 0
            else float(entry["pct_1000_sum"])
        )
        out.append(
            TdccHolderRow(
                date=data_date,
                code=code,
                total_holders=total_holders,
                total_shares=total_shares,
                holders_400=int(entry["holders_400"]),
                shares_400=shares_400,
                pct_400=pct_400,
                holders_1000=int(entry["holders_1000"]),
                shares_1000=shares_1000,
                pct_1000=pct_1000,
            )
        )
    return data_date, out


def fetch_tdcc_holders(
    *,
    timeout: int = 45,
    retries: int = 3,
    user_agent: str = DEFAULT_USER_AGENT,
) -> tuple[dt.date | None, list[TdccHolderRow]]:
    """Fetch the latest weekly TDCC shareholding dispersion CSV."""
    last_err: Exception | None = None
    context = _ssl_context()
    insecure_allowed = os.environ.get("STOCK_SCREENER_INSECURE") == "1"

    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                TDCC_OD_URL, headers={"User-Agent": user_agent}
            )
            with urllib.request.urlopen(
                req, timeout=timeout, context=context
            ) as resp:
                raw = resp.read()
            text = raw.decode("utf-8-sig", errors="replace")
            return parse_tdcc_holders_csv(text)
        except ssl.SSLCertVerificationError as e:
            last_err = e
            if insecure_allowed:
                context = ssl._create_unverified_context()  # noqa: S501
                continue
            break
        except (urllib.error.URLError, urllib.error.HTTPError, OSError) as e:
            last_err = e
            if attempt == retries - 1:
                break
            time.sleep(1.2 * (2**attempt))

    if isinstance(last_err, ssl.SSLCertVerificationError):
        raise RuntimeError(
            "HTTPS 憑證驗證失敗。建議使用 conda/venv 的 Python 執行；"
            "或在你了解風險下暫時設定 STOCK_SCREENER_INSECURE=1"
        )
    raise RuntimeError(f"抓取集保股權分散表失敗: {last_err}")


def iter_calendar_days_back(end_date: dt.date) -> Iterable[dt.date]:
    """Yield calendar dates from the end date backwards without a limit."""
    cursor = end_date
    while True:
        yield cursor
        cursor -= dt.timedelta(days=1)
