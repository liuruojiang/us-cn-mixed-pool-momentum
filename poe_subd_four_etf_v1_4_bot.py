# poe: name=SubD-Four-ETF-Next-Open-V14
# poe: privacy_shield=half
import math
import hashlib
import io
import json
import tempfile
import re
import sys
import time
import warnings
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from threading import RLock
from typing import Literal, Optional

import numpy as np
import pandas as pd
import requests

try:
    from fastapi_poe.types import SettingsResponse
except Exception:
    @dataclass
    class SettingsResponse:
        allow_attachments: bool = True
        introduction_message: str = ""

try:
    import akshare as ak
    _HAS_AKSHARE = True
except ImportError:
    _HAS_AKSHARE = False


try:
    poe
except NameError:
    try:
        import fastapi_poe as poe
    except Exception:
        poe = None


class _LocalBotError(Exception):
    pass


class _LocalQuery:
    text = " ".join(sys.argv[1:]).strip() or "参数"


class _LocalMessage:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def write(self, value):
        sys.stdout.buffer.write(str(value).encode("utf-8", errors="replace"))
        sys.stdout.buffer.flush()

    def overwrite(self, value):
        prefix = "\r\x1b[F\x1b[2K" if value == "" else "\r\x1b[2K"
        sys.stdout.buffer.write((prefix + str(value)).encode("utf-8", errors="replace"))
        sys.stdout.buffer.flush()

    def attach_file(self, *_args, **_kwargs):
        return None


class _PoeCompatProxy:
    def __init__(self, base):
        self._base = base

    def __getattr__(self, name):
        if self._base is not None and hasattr(self._base, name):
            return getattr(self._base, name)
        if name == "BotError":
            return _LocalBotError
        if name == "query":
            return _LocalQuery()
        if name == "start_message":
            return lambda: _LocalMessage()
        if name == "update_settings":
            return lambda _settings: None
        raise AttributeError(name)


poe = _PoeCompatProxy(poe)


# ════════════════════════════════════════════════════════════════
#  Constants
# ════════════════════════════════════════════════════════════════

ASSETS = {
    "159915.SZ": "CYB100_ETF",
    "159941.SZ": "NASDAQ_ETF",
    "513520.SH": "NIKKEI_ETF",
    "518880.SH": "GOLD_ETF",
}

ASSET_NAMES = {
    "159915.SZ": "创业板100ETF",
    "159941.SZ": "纳指ETF",
    "513520.SH": "日经ETF",
    "518880.SH": "黄金ETF",
    "CASH": "现金",
}

# --- Scoring ---
LOOKBACK = 25
TRADING_DAYS = 252
SCORE_MIN = 0.5
SCORE_MAX = 5.5
DEFAULT_VOL_WINDOW = 80
DEFAULT_MAX_LEV = 1.0

# --- V1.4 Strategy ---
VERSION = "1.4"
START_DATE = pd.Timestamp("2010-01-01")
EVAL_START = pd.Timestamp("2020-01-02")
R2_THRESHOLD = 0.25
TARGET_VOL = None
TARGET_VOL_ENABLED = False
OVERHEAT_ENABLED = False
STAGED_ENTRY_ENABLED = False
CASH_ANNUAL_YIELD = 0.0
SWITCH_BUFFER = 1.00
INITIAL_ENTRY_FRACTION = 1.00
ONE_WAY_COST = 0.001

V14_SCENARIO = "v1_4_next_open_score_0p5_5p5_r2_0p25"
CN_TZ = timezone(timedelta(hours=8))
CONFIRMED_CLOSE_CUTOFF = dt_time(15, 30)
OFFICIAL_CLOSE_TIME = dt_time(15, 0)
LIVE_QUOTE_MAX_AGE = pd.Timedelta(minutes=2)
LIVE_QUOTE_MAX_SKEW = pd.Timedelta(seconds=30)
LIVE_QUOTE_FUTURE_TOLERANCE = pd.Timedelta(seconds=10)
LIVE_PRICE_HISTORY_TODAY_MAX_DIFF = 0.03
LIVE_PRICE_LIMIT_TOLERANCE = 1e-9
ETF_PRICE_TICK = Decimal("0.001")
LIVE_PRICE_LIMIT_RATIO_BY_CODE = {code: 0.10 for code in ASSETS}
LIVE_PRICE_LIMIT_RATIO_BY_CODE["159915.SZ"] = 0.20
DAILY_CACHE_TTL = timedelta(minutes=5)
LIVE_CACHE_STALE_IF_ERROR_MAX_AGE = LIVE_QUOTE_MAX_AGE.to_pytimedelta()
TRADING_CALENDAR_CACHE_PATH = Path(
    f"outputs/cn_trading_days_cache_v14_{START_DATE.strftime('%Y%m%d')}.csv"
)
ADJUSTMENT_QFQ = "qfq/front-adjusted"
QFQ_ADJUSTMENT_ALLOWLIST = {ADJUSTMENT_QFQ}
SOURCE_DETAIL_AKSHARE_QFQ = "adjust=qfq"
SOURCE_DETAIL_EASTMONEY_FQT1 = "fqt=1"
SOURCE_DETAIL_TENCENT_QFQ = "qfqday"
SOURCE_DETAIL_TENCENT_VERIFIED_DAY_QFQ = (
    "qfq request; 513520.SH day verified vs Eastmoney fqt=1 "
    "(1729 rows through 2026-08-07; max close diff 0.001)"
)
TENCENT_VERIFIED_DAY_QFQ_CODES = {"513520.SH"}
TENCENT_FQKLINE_PAGE_SIZE = 640
MAX_ADJUSTED_DAILY_ABS_RETURN = 0.35
# Minimum history independently verified in the 2026-09-24 qfq snapshot.
# These are coverage anchors, not ETF listing dates.
VERIFIED_HISTORY_FIRST = {
    "159915.SZ": pd.Timestamp("2011-12-09"),
    "159941.SZ": pd.Timestamp("2015-07-13"),
    "513520.SH": pd.Timestamp("2019-06-25"),
    "518880.SH": pd.Timestamp("2013-07-29"),
}


class DeterministicProviderSchemaError(RuntimeError):
    pass
APPROVED_QFQ_HISTORICAL_SOURCES = {
    ("akshare.fund_etf_hist_em daily close", SOURCE_DETAIL_AKSHARE_QFQ),
    ("Eastmoney push2his kline", SOURCE_DETAIL_EASTMONEY_FQT1),
    ("Tencent fqkline", SOURCE_DETAIL_TENCENT_QFQ),
    ("Tencent fqkline", SOURCE_DETAIL_TENCENT_VERIFIED_DAY_QFQ),
}


# ════════════════════════════════════════════════════════════════
#  Data Classes
# ════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class RunConfig:
    source: Literal["akshare_em_qfq"]
    one_way_cost: float
    start_date: pd.Timestamp
    end_date: pd.Timestamp
    output_tag: str
    target_vols: tuple[float, ...]
    vol_window: int
    max_lev: float


# ════════════════════════════════════════════════════════════════
#  Data Loading
# ════════════════════════════════════════════════════════════════

def _eastmoney_market_id(code: str) -> str:
    ticker, suffix = code.split(".")
    return f"{'0' if suffix == 'SZ' else '1'}.{ticker}"


def _eastmoney_symbol(code: str) -> str:
    return code.split(".", 1)[0]


def _tencent_fq_symbol(code: str) -> str:
    ticker, suffix = code.split(".")
    return f"{'sz' if suffix == 'SZ' else 'sh'}{ticker}"


HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json,text/plain,*/*",
    "Referer": "https://gu.qq.com/",
}
_HTTP_SESSION = requests.Session()


def _http_get(url: str, **kwargs):
    return _HTTP_SESSION.get(url, **kwargs)


def _source_record(
    code: str,
    source: str,
    adjustment: str,
    close: pd.Series,
    source_detail: str = "",
) -> dict:
    non_na = close.dropna()
    if non_na.empty:
        raise RuntimeError(f"{source} returned empty close series for {code}")
    return {
        "code": code,
        "name": ASSETS[code],
        "source": source,
        "adjustment": adjustment,
        "source_detail": source_detail,
        "first": non_na.index.min().date().isoformat(),
        "last": non_na.index.max().date().isoformat(),
        "rows": int(non_na.shape[0]),
    }


def _validate_qfq_sources(sources: pd.DataFrame) -> None:
    if sources.empty or "adjustment" not in sources.columns:
        raise RuntimeError("No qfq source metadata was returned")
    non_qfq: list[str] = []
    unapproved: list[str] = []
    for row in sources.itertuples(index=False):
        code = str(getattr(row, "code", "") or "").strip()
        source = str(getattr(row, "source", "") or "").strip()
        adjustment = str(getattr(row, "adjustment", "") or "").strip().lower()
        detail = str(getattr(row, "source_detail", "") or "").strip()
        if adjustment not in QFQ_ADJUSTMENT_ALLOWLIST:
            non_qfq.append(f"{code}:{source}[{adjustment}]")
        elif (source, detail) not in APPROVED_QFQ_HISTORICAL_SOURCES:
            unapproved.append(f"{code}:{source}[{detail}]")
    if non_qfq:
        raise RuntimeError("Non-qfq data source rejected: " + ", ".join(non_qfq[:6]))
    if unapproved:
        raise RuntimeError(
            "Unapproved qfq historical source rejected: " + ", ".join(unapproved[:6])
        )


def _daily_bars(df: pd.DataFrame, code: str, end_date: pd.Timestamp, source: str) -> pd.DataFrame:
    """Keep all fields on a single adjusted basis. Never manufacture an opening price."""
    data = df.set_index(pd.to_datetime(df["date"]))[["open", "close", "high", "low", "volume"]]
    data = data.astype(float).sort_index()
    _validate_historical_close(code, data.close, end_date, source)
    if (not np.isfinite(data.to_numpy()).all() or (data <= 0).any().any()
            or (data.high < data[["open", "close", "low"]].max(axis=1)).any()
            or (data.low > data[["open", "close", "high"]].min(axis=1)).any()):
        raise ValueError(f"{source} invalid OHLC or volume for {code}")
    # Eastmoney's historic rounding differs from the pinned Tencent edition.
    # Match the entire seven-session signature, including unchanged neighbours.
    # Never adjust just the close or transplant an old basis after rebasing.
    if code == "159941.SZ":
        window = data.loc["2020-08-20":"2020-08-28"]
        dates = pd.bdate_range("2020-08-20", "2020-08-28")
        eastmoney = (0.611, 0.624, 0.640, 0.660, 0.648, 0.672, 0.678)
        tencent = (0.611, 0.623, 0.640, 0.659, 0.648, 0.671, 0.678)
        if (window.index.equals(dates) and tuple(window.close) not in (eastmoney, tencent)
                and any((window.close.to_numpy() == known).any() for known in (eastmoney, tencent))):
            # A partial change is not proof of a new adjustment basis. Try a
            # different complete series. Never splice rows from another edition.
            raise ValueError("159941 historical rounding signature changed; verify another provider")
        if window.index.equals(dates) and tuple(window.close) == eastmoney:
            # Tencent fqkline QFQ snapshot through 2026-12-18 (validation.json).
            rows = dates[[1, 3, 5]]
            fields = ["open", "close", "high", "low"]
            pinned = np.array([[.617, .623, .625, .617],
                               [.645, .659, .661, .641],
                               [.660, .671, .673, .655]])
            if np.max(np.abs(data.loc[rows, fields].to_numpy() - pinned)) > .001000001:
                raise ValueError("159941 history outside verified rounding range")
            data.loc[rows, fields] = pinned
            data.attrs["history_alignment"] = "159941.SZ 2020-08-21/25/27 开高低收按腾讯前复权快照统一"
    return data


def _load_akshare_eastmoney_qfq_bars(code: str, end_date: pd.Timestamp) -> pd.DataFrame:
    if not _HAS_AKSHARE:
        raise RuntimeError("akshare is not installed")
    symbol = _eastmoney_symbol(code)
    last_error = None
    for attempt in range(1, 4):
        try:
            df = ak.fund_etf_hist_em(
                symbol=symbol,
                period="daily",
                start_date="20100101",
                end_date=end_date.strftime("%Y%m%d"),
                adjust="qfq",
            )
            if not df.empty:
                break
        except Exception as exc:
            last_error = exc
        time.sleep(1.5 * attempt)
    else:
        raise RuntimeError(f"AkShare Eastmoney qfq returned no rows for {code} / {symbol}; last_error={last_error}")
    bars = df.rename(columns={"日期": "date", "开盘": "open", "收盘": "close",
                              "最高": "high", "最低": "low", "成交量": "volume"})
    return _daily_bars(bars, code, end_date, "akshare.fund_etf_hist_em daily close")


def _load_eastmoney_bars(code: str, end_date: pd.Timestamp) -> pd.DataFrame:
    """Fallback: fetch historical kline from Eastmoney HTTP API (fqt=1 = qfq)."""
    url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    params = {
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        "ut": "7eea3edcaed734bea9cbfc24409ed989",
        "klt": "101",
        "fqt": "1",
        "beg": "20100101",
        "end": end_date.strftime("%Y%m%d"),
        "secid": _eastmoney_market_id(code),
    }
    data = None
    last_error = None
    for attempt in range(1, 4):
        try:
            resp = _http_get(url, params=params, timeout=20, headers=HTTP_HEADERS)
            resp.raise_for_status()
            data = (resp.json().get("data") or {}).get("klines") or []
            if data:
                break
        except Exception as exc:
            last_error = exc
        time.sleep(1.5 * attempt)
    if not data:
        raise RuntimeError(f"Eastmoney returned no data for {code}; last_error={last_error}")
    rows = [item.split(",") for item in data]
    df = pd.DataFrame(rows)
    col_names = [
        "date", "open", "close", "high", "low", "volume",
        "amount", "amplitude", "pct_change", "px_change", "turnover_rate",
    ]
    df = df.iloc[:, :len(col_names)]
    df.columns = col_names
    return _daily_bars(df, code, end_date, "Eastmoney push2his kline")


def _validate_adjusted_close_continuity(code: str, close: pd.Series, source: str) -> None:
    returns = close.dropna().pct_change().abs().dropna()
    if returns.empty:
        return
    bad = returns[returns > MAX_ADJUSTED_DAILY_ABS_RETURN]
    if bad.empty:
        return
    first_date = pd.Timestamp(bad.index[0]).date().isoformat()
    raise RuntimeError(
        f"{source} adjusted close continuity check failed for {code}: "
        f"{first_date} abs_return={float(bad.iloc[0]):.2%}"
    )


def _reject_unverified_gaps(code: str, missing: pd.DatetimeIndex) -> None:
    # The frozen acceptance ledger contains this one historical valuation gap.
    # Never infer a suspension for a different symbol or a new missing date.
    if code == "159915.SZ":
        missing = missing.drop(pd.Timestamp("2021-02-08"), errors="ignore")
    if len(missing):
        raise RuntimeError(f"{code} 缺少 {missing[0].date()} 已上市交易日行情，暂停计算")


def _validate_historical_close(
    code: str, close: pd.Series, end_date: pd.Timestamp, source: str,
    expected_sessions: pd.DatetimeIndex | None = None,
) -> None:
    if not isinstance(close, pd.Series) or close.empty:
        raise RuntimeError(f"{source} returned empty history for {code}")
    dates = pd.DatetimeIndex(close.index)
    if (
        dates.hasnans or dates.tz is not None or not dates.is_unique
        or not dates.is_monotonic_increasing or not dates.equals(dates.normalize())
    ):
        raise RuntimeError(f"{source} history dates must be valid, unique, sorted daily dates for {code}")
    if (dates.dayofweek >= 5).any():
        raise RuntimeError(f"{source} history contains unexpected non-trading dates for {code}")
    if expected_sessions is not None and len(dates.difference(expected_sessions)):
        raise RuntimeError(f"{source} history contains unexpected non-trading dates for {code}")
    values = pd.to_numeric(close, errors="coerce")
    bad = close.notna() & (values.isna() | ~np.isfinite(values) | (values <= 0))
    if bad.any():
        raise RuntimeError(f"{source} history contains invalid prices for {code}")
    observed = values.dropna()
    if observed.empty:
        raise RuntimeError(f"{source} returned empty history for {code}")
    end = pd.Timestamp(end_date).normalize()
    if observed.index.max() > end:
        raise RuntimeError(f"{source} history extends beyond requested end_date for {code}")
    anchor = VERIFIED_HISTORY_FIRST.get(code)
    if anchor is not None and end >= anchor:
        if observed.index.min() > anchor:
            raise RuntimeError(
                f"{source} partial history coverage for {code}: "
                f"first={observed.index.min().date()}, verified first={anchor.date()}"
            )
        if end >= anchor + pd.Timedelta(days=2 * LOOKBACK) and len(observed) < LOOKBACK:
            raise RuntimeError(f"{source} history has insufficient scoring rows for {code}")
    if expected_sessions is not None:
        window = expected_sessions[(expected_sessions >= observed.index[0]) & (expected_sessions <= end)]
        _reject_unverified_gaps(code, window.difference(observed.index))
    _validate_adjusted_close_continuity(code, observed, source)


def _load_tencent_qfq_bars(code: str, end_date: pd.Timestamp) -> pd.DataFrame:
    """Fetch Tencent qfq OHLC, with independently verified day-key exceptions."""
    url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
    symbol = _tencent_fq_symbol(code)
    rows: list[list[str]] = []
    current_end = pd.Timestamp(end_date).normalize()
    last_error = None
    page_size = int(TENCENT_FQKLINE_PAGE_SIZE)
    payload_key: str | None = None
    for _page in range(16):
        page_rows: list[list[str]] | None = None
        page_error: Exception | None = None
        missing_qfqday_error: RuntimeError | None = None
        params = {
            "param": f"{symbol},day,{START_DATE.date().isoformat()},{current_end.date().isoformat()},{page_size},qfq",
        }
        for attempt in range(1, 4):
            try:
                resp = _http_get(url, params=params, timeout=20, headers=HTTP_HEADERS)
                resp.raise_for_status()
                payload = resp.json()
                data = payload.get("data") or {}
                if not isinstance(data, dict):
                    raise RuntimeError(f"Tencent returned non-object data for {code}: {payload.get('msg', '')}")
                node = data.get(symbol) or {}
                if "qfqday" in node:
                    page_payload_key = "qfqday"
                elif code in TENCENT_VERIFIED_DAY_QFQ_CODES and "day" in node:
                    page_payload_key = "day"
                else:
                    missing_qfqday_error = DeterministicProviderSchemaError(
                        f"Tencent fqkline adjusted response missing qfqday for {code}"
                    )
                    raise missing_qfqday_error
                if payload_key is not None and page_payload_key != payload_key:
                    missing_qfqday_error = DeterministicProviderSchemaError(
                        f"Tencent fqkline qfqday/day payload changed; refusing partial history for {code}"
                    )
                    raise missing_qfqday_error
                payload_key = page_payload_key
                page_error = None
                missing_qfqday_error = None
                page_rows = node.get(payload_key) or []
                if page_rows:
                    break
            except DeterministicProviderSchemaError as exc:
                if rows:
                    raise RuntimeError(
                        f"Tencent fqkline qfqday missing; refusing partial history for {code}"
                    ) from exc
                raise
            except Exception as exc:
                page_error = exc
                last_error = exc
            time.sleep(0.5 * attempt)
        if missing_qfqday_error is not None:
            if rows:
                raise RuntimeError(
                    f"Tencent fqkline qfqday missing; refusing partial history for {code}"
                ) from missing_qfqday_error
            raise missing_qfqday_error
        if page_rows is None:
            if rows:
                raise RuntimeError(
                    f"Tencent fqkline refusing partial history for {code} after provider failure: "
                    f"{page_error}"
                ) from page_error
            raise RuntimeError(
                f"Tencent fqkline qfq provider failure for {code}: {page_error}"
            ) from page_error
        if not page_rows:
            if not rows:
                raise RuntimeError(f"Tencent fqkline qfq returned no data for {code}; last_error={last_error}")
            anchor = VERIFIED_HISTORY_FIRST.get(code)
            first_observed = pd.DatetimeIndex(pd.to_datetime([item[0] for item in rows])).min()
            if anchor is not None and first_observed.normalize() > anchor:
                raise RuntimeError(f"Tencent fqkline premature empty page; refusing partial history for {code}")
            break
        page_dates = pd.DatetimeIndex(pd.to_datetime([item[0] for item in page_rows]))
        if (
            page_dates.hasnans or not page_dates.is_unique
            or not page_dates.equals(page_dates.normalize())
            or page_dates.max() > current_end or page_dates.min() < START_DATE
        ):
            raise RuntimeError(f"Tencent fqkline page outside requested history or invalid dates for {code}")
        rows = page_rows + rows
        first_date = pd.Timestamp(page_dates.min()).normalize()
        if len(page_rows) < page_size or first_date <= START_DATE:
            break
        next_end = first_date - pd.Timedelta(days=1)
        if next_end >= current_end:
            raise RuntimeError(f"Tencent fqkline page made no history progress for {code}")
        if next_end < START_DATE:
            break
        current_end = next_end
        time.sleep(0.2)

    df = pd.DataFrame(rows)
    if df.empty:
        raise RuntimeError(f"Tencent fqkline qfq normalized to empty for {code}")
    col_names = ["date", "open", "close", "high", "low", "volume"]
    df = df.iloc[:, :len(col_names)]
    df.columns = col_names
    bars = _daily_bars(df, code, end_date, "Tencent fqkline")
    bars.attrs["source_detail"] = (
        SOURCE_DETAIL_TENCENT_VERIFIED_DAY_QFQ if payload_key == "day" else SOURCE_DETAIL_TENCENT_QFQ
    )
    return bars


def _eastmoney_quote_time(value: object) -> str:
    ts = int(float(value))
    return datetime.fromtimestamp(ts, CN_TZ).strftime("%Y-%m-%d %H:%M:%S%z")


LIVE_QUOTE_COLUMNS = [
    "code",
    "price",
    "quote_time",
    "source",
    "source_execution_eligible",
    "prev_close",
    "limit_down",
    "limit_up",
    "volume",
    "amount",
]
LIVE_EXECUTION_ELIGIBLE_SOURCES = {"Eastmoney push2"}
EASTMONEY_LIVE_ENDPOINTS = (
    ("https://push2.eastmoney.com/api/qt/ulist.np/get", "Eastmoney push2", True),
    ("https://push2delay.eastmoney.com/api/qt/ulist.np/get", "Eastmoney push2delay", False),
)


class IncompleteLiveSnapshot(RuntimeError):
    pass


def _format_code_list(codes: list[str] | set[str]) -> str:
    return ",".join(sorted(str(code) for code in codes)) or "-"


def _live_snapshot_error(
    *,
    missing: set[str] | list[str] | None = None,
    duplicates: set[str] | list[str] | None = None,
    invalid: list[str] | None = None,
) -> str:
    parts = ["Incomplete live quote snapshot"]
    if missing:
        parts.append(f"missing={_format_code_list(set(missing))}")
    if duplicates:
        parts.append(f"duplicate={_format_code_list(set(duplicates))}")
    if invalid:
        parts.append("invalid=" + ",".join(str(item) for item in invalid))
    return "; ".join(parts)


def _explicit_bool_value(value: object, default: bool = False) -> bool:
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if value is None:
        return default
    try:
        if pd.isna(value):
            return default
    except (TypeError, ValueError):
        pass
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "y"}:
            return True
        if text in {"0", "false", "no", "n", ""}:
            return False
        return default
    if isinstance(value, (int, np.integer)):
        return int(value) == 1
    return default


def _source_execution_eligible(source: object, explicit_flag: object = False) -> bool:
    source_name = str(source or "").strip()
    return bool(
        source_name in LIVE_EXECUTION_ELIGIBLE_SOURCES
        and _explicit_bool_value(explicit_flag, False)
    )


def _optional_positive_float(value: object) -> float:
    number = _float(value, default=math.nan)
    return number if math.isfinite(number) and number > 0 else math.nan


def _optional_nonnegative_float(value: object) -> float:
    number = _float(value, default=math.nan)
    return number if math.isfinite(number) and number >= 0 else math.nan


def _decimal_from_number(value: object) -> Decimal | None:
    number = _optional_positive_float(value)
    if not math.isfinite(number):
        return None
    try:
        return Decimal(str(number))
    except (InvalidOperation, ValueError):
        return None


def _is_etf_tick_price(value: object) -> bool:
    dec = _decimal_from_number(value)
    if dec is None:
        return False
    return dec == dec.quantize(ETF_PRICE_TICK, rounding=ROUND_HALF_UP)


def _live_price_limit_ratio(code: str) -> float:
    return float(LIVE_PRICE_LIMIT_RATIO_BY_CODE.get(str(code).strip(), 0.10))


def _price_limit_bounds_from_prev_close(code: str, prev_close: object) -> tuple[float, float]:
    previous = _decimal_from_number(prev_close)
    if previous is None:
        return math.nan, math.nan
    ratio = Decimal(str(_live_price_limit_ratio(code)))
    lower = (previous * (Decimal("1") - ratio)).quantize(ETF_PRICE_TICK, rounding=ROUND_HALF_UP)
    upper = (previous * (Decimal("1") + ratio)).quantize(ETF_PRICE_TICK, rounding=ROUND_HALF_UP)
    if abs(previous - lower) < ETF_PRICE_TICK:
        lower = max(previous - ETF_PRICE_TICK, ETF_PRICE_TICK)
    if abs(upper - previous) < ETF_PRICE_TICK:
        upper = previous + ETF_PRICE_TICK
    return float(lower), float(upper)


def _prev_close_matches_reference(vendor_prev_close: float, independent_prev_close: float) -> bool:
    vendor = _decimal_from_number(vendor_prev_close)
    reference = _decimal_from_number(independent_prev_close)
    if vendor is None or reference is None:
        return False
    return abs(vendor - reference) <= ETF_PRICE_TICK


def _normalize_price_limit_fields(
    code: str,
    prev_close: object = math.nan,
    limit_down: object = math.nan,
    limit_up: object = math.nan,
) -> tuple[float, float, float]:
    previous = _optional_positive_float(prev_close)
    lower = _optional_positive_float(limit_down)
    upper = _optional_positive_float(limit_up)
    if math.isfinite(previous) and not (math.isfinite(lower) and math.isfinite(upper)):
        derived_lower, derived_upper = _price_limit_bounds_from_prev_close(code, previous)
        if not math.isfinite(lower):
            lower = derived_lower
        if not math.isfinite(upper):
            upper = derived_upper
    return previous, lower, upper


def _all_quotes_execution_eligible(quotes: pd.DataFrame) -> bool:
    if quotes is None or quotes.empty:
        return False
    return all(
        _explicit_bool_value(getattr(row, "source_execution_eligible", False), False)
        for row in quotes.itertuples(index=False)
    )


def _normalize_live_quote_rows(
    rows: list[dict],
    requested_codes: list[str],
    *,
    source: str,
    source_execution_eligible: bool,
    now: datetime | None = None,
    require_today: bool = False,
    expected_quote_date: pd.Timestamp | None = None,
) -> pd.DataFrame:
    requested_codes = list(dict.fromkeys(requested_codes))
    requested_set = set(requested_codes)
    suffix_by_ticker = {code.split(".", 1)[0]: code for code in requested_codes}
    now_ts = pd.Timestamp(_as_bj_datetime(now)) if now is not None else None
    if expected_quote_date is None and now_ts is not None:
        expected_quote_date = pd.Timestamp(now_ts.date()).normalize()
    elif expected_quote_date is not None:
        expected_quote_date = pd.Timestamp(expected_quote_date).normalize()
    seen_counts: dict[str, int] = {}
    parsed_by_code: dict[str, dict[str, object]] = {}
    invalid: list[str] = []

    for item in rows:
        ticker = str(item.get("f12", "")).strip()
        code = suffix_by_ticker.get(ticker)
        if not code:
            continue
        seen_counts[code] = seen_counts.get(code, 0) + 1
        price = _float(item.get("f2"), default=math.nan)
        if not math.isfinite(price) or price <= 0:
            invalid.append(f"{code}:price")
            continue
        try:
            quote_time = _eastmoney_quote_time(item.get("f124"))
        except Exception:
            invalid.append(f"{code}:quote_time")
            continue
        quote_ts = _parse_quote_time(quote_time)
        if quote_ts is None or quote_ts.year < 2000:
            invalid.append(f"{code}:quote_time")
            continue
        if now_ts is not None and quote_ts > now_ts + LIVE_QUOTE_FUTURE_TOLERANCE:
            invalid.append(f"{code}:future_quote_time")
            continue
        if (
            require_today
            and expected_quote_date is not None
            and pd.Timestamp(quote_ts.date()).normalize() != expected_quote_date
        ):
            invalid.append(f"{code}:quote_date")
            continue
        prev_close, limit_down, limit_up = _normalize_price_limit_fields(code, item.get("f18", math.nan))
        volume = _optional_nonnegative_float(item.get("f5", math.nan))
        amount = _optional_nonnegative_float(item.get("f6", math.nan))
        parsed_by_code[code] = {
            "code": code,
            "price": price,
            "quote_time": _format_quote_time(quote_ts),
            "source": source,
            "source_execution_eligible": _source_execution_eligible(source, source_execution_eligible),
            "prev_close": prev_close,
            "limit_down": limit_down,
            "limit_up": limit_up,
            "volume": volume,
            "amount": amount,
        }

    duplicates = {code for code, count in seen_counts.items() if count > 1}
    returned_codes = set(parsed_by_code)
    missing = requested_set - returned_codes
    if missing or duplicates or invalid or returned_codes != requested_set or len(parsed_by_code) != len(requested_codes):
        raise IncompleteLiveSnapshot(
            _live_snapshot_error(missing=missing, duplicates=duplicates, invalid=invalid)
        )
    return pd.DataFrame(
        [parsed_by_code[code] for code in requested_codes],
        columns=LIVE_QUOTE_COLUMNS,
    )


def _normalize_live_quote_frame(
    quotes: pd.DataFrame,
    requested_codes: list[str],
    *,
    now: datetime | None = None,
    require_today: bool = False,
    expected_quote_date: pd.Timestamp | None = None,
) -> pd.DataFrame:
    requested_codes = list(dict.fromkeys(requested_codes))
    requested_set = set(requested_codes)
    if quotes is None or quotes.empty:
        raise IncompleteLiveSnapshot(_live_snapshot_error(missing=requested_set))
    now_ts = pd.Timestamp(_as_bj_datetime(now)) if now is not None else None
    if expected_quote_date is None and now_ts is not None:
        expected_quote_date = pd.Timestamp(now_ts.date()).normalize()
    elif expected_quote_date is not None:
        expected_quote_date = pd.Timestamp(expected_quote_date).normalize()
    seen_counts: dict[str, int] = {}
    parsed_by_code: dict[str, dict[str, object]] = {}
    invalid: list[str] = []

    for row in quotes.itertuples(index=False):
        code = str(getattr(row, "code", "")).strip()
        if code not in requested_set:
            continue
        seen_counts[code] = seen_counts.get(code, 0) + 1
        try:
            price = float(getattr(row, "price"))
        except Exception:
            invalid.append(f"{code}:price")
            continue
        if not math.isfinite(price) or price <= 0:
            invalid.append(f"{code}:price")
            continue
        quote_ts = _parse_quote_time(getattr(row, "quote_time", None))
        if quote_ts is None or quote_ts.year < 2000:
            invalid.append(f"{code}:quote_time")
            continue
        if now_ts is not None and quote_ts > now_ts + LIVE_QUOTE_FUTURE_TOLERANCE:
            invalid.append(f"{code}:future_quote_time")
            continue
        if (
            require_today
            and expected_quote_date is not None
            and pd.Timestamp(quote_ts.date()).normalize() != expected_quote_date
        ):
            invalid.append(f"{code}:quote_date")
            continue
        source = str(getattr(row, "source", "") or "").strip()
        explicit_flag = getattr(row, "source_execution_eligible", False)
        prev_close, limit_down, limit_up = _normalize_price_limit_fields(
            code,
            getattr(row, "prev_close", math.nan),
            getattr(row, "limit_down", math.nan),
            getattr(row, "limit_up", math.nan),
        )
        volume = _optional_nonnegative_float(getattr(row, "volume", math.nan))
        amount = _optional_nonnegative_float(getattr(row, "amount", math.nan))
        parsed_by_code[code] = {
            "code": code,
            "price": price,
            "quote_time": _format_quote_time(quote_ts),
            "source": source or "live quote",
            "source_execution_eligible": _source_execution_eligible(source, explicit_flag),
            "prev_close": prev_close,
            "limit_down": limit_down,
            "limit_up": limit_up,
            "volume": volume,
            "amount": amount,
        }

    duplicates = {code for code, count in seen_counts.items() if count > 1}
    returned_codes = set(parsed_by_code)
    missing = requested_set - returned_codes
    if missing or duplicates or invalid or returned_codes != requested_set or len(parsed_by_code) != len(requested_codes):
        raise IncompleteLiveSnapshot(
            _live_snapshot_error(missing=missing, duplicates=duplicates, invalid=invalid)
        )
    return pd.DataFrame(
        [parsed_by_code[code] for code in requested_codes],
        columns=LIVE_QUOTE_COLUMNS,
    )


def _live_quote_temporal_quality(quotes: pd.DataFrame, received_at: datetime) -> tuple[bool, str]:
    received_ts = pd.Timestamp(_as_bj_datetime(received_at))
    quote_times: list[pd.Timestamp] = []
    stale_codes: list[str] = []
    invalid: list[str] = []
    for row in quotes.itertuples(index=False):
        code = str(getattr(row, "code", "")).strip()
        quote_ts = _parse_quote_time(getattr(row, "quote_time", None))
        if quote_ts is None:
            invalid.append(f"{code}:quote_time")
            continue
        quote_times.append(quote_ts)
        quote_age = received_ts - quote_ts
        if quote_ts.date() != received_ts.date() or quote_ts > received_ts + LIVE_QUOTE_FUTURE_TOLERANCE:
            invalid.append(f"{code}:quote_time")
        elif quote_age > LIVE_QUOTE_MAX_AGE:
            stale_codes.append(code)
    if invalid:
        return False, "invalid=" + ",".join(invalid)
    if stale_codes:
        return False, "stale=" + _format_code_list(set(stale_codes))
    if quote_times:
        max_skew = max(quote_times) - min(quote_times)
        if max_skew > LIVE_QUOTE_MAX_SKEW:
            return False, f"skew_seconds={max_skew.total_seconds():.0f}"
    return True, ""


def _live_quote_candidate_quality_key(
    quotes: pd.DataFrame,
    received_at: datetime,
) -> tuple[float, float, float, float, float, float]:
    if quotes is None or quotes.empty:
        return (math.inf, math.inf, math.inf, math.inf, math.inf, math.inf)
    received_ts = pd.Timestamp(_as_bj_datetime(received_at))
    quote_times: list[pd.Timestamp] = []
    invalid_count = 0
    stale_count = 0
    for row in quotes.itertuples(index=False):
        quote_ts = _parse_quote_time(getattr(row, "quote_time", None))
        if quote_ts is None:
            invalid_count += 1
            continue
        quote_times.append(quote_ts)
        quote_age = received_ts - quote_ts
        if (
            quote_ts.date() != received_ts.date()
            or quote_ts > received_ts + LIVE_QUOTE_FUTURE_TOLERANCE
            or quote_age > LIVE_QUOTE_MAX_AGE
        ):
            stale_count += 1
    if not quote_times:
        return (invalid_count or math.inf, math.inf, math.inf, math.inf, math.inf, math.inf)
    max_quote_time = max(quote_times)
    min_quote_time = min(quote_times)
    max_age = max(max((received_ts - quote_ts).total_seconds(), 0.0) for quote_ts in quote_times)
    max_skew = max((max_quote_time - min_quote_time).total_seconds(), 0.0)
    max_age_limit = float(LIVE_QUOTE_MAX_AGE.total_seconds())
    max_skew_limit = float(LIVE_QUOTE_MAX_SKEW.total_seconds())
    age_ratio = max_age / max_age_limit if max_age_limit > 0 else math.inf
    skew_ratio = max_skew / max_skew_limit if max_skew_limit > 0 else math.inf
    worst_violation = max(age_ratio, skew_ratio)
    source_penalty = 0.0 if _all_quotes_execution_eligible(quotes) else 1.0
    return (
        float(invalid_count),
        float(worst_violation),
        float(stale_count),
        float(age_ratio + skew_ratio),
        source_penalty,
        -float(max_quote_time.timestamp()),
    )


def _better_live_quote_candidate(
    current: pd.DataFrame | None,
    candidate: pd.DataFrame,
    received_at: datetime,
) -> pd.DataFrame:
    if current is None:
        return candidate
    current_key = _live_quote_candidate_quality_key(current, received_at)
    candidate_key = _live_quote_candidate_quality_key(candidate, received_at)
    return candidate if candidate_key < current_key else current


def _missing_vendor_prev_close_codes(quotes: pd.DataFrame) -> list[str]:
    missing: list[str] = []
    for row in quotes.itertuples(index=False):
        code = str(getattr(row, "code", "")).strip()
        vendor_previous = _optional_positive_float(getattr(row, "prev_close", math.nan))
        if not math.isfinite(vendor_previous):
            missing.append(code)
    return missing


def _demote_live_quote_execution(quotes: pd.DataFrame) -> pd.DataFrame:
    out = quotes.copy()
    out["source_execution_eligible"] = False
    return out


def _validate_live_quote_prices_against_history(
    prices: pd.DataFrame,
    quotes: pd.DataFrame,
    today: pd.Timestamp,
) -> None:
    if prices is None or prices.empty or quotes is None or quotes.empty:
        return
    price_lookup = prices.copy()
    price_lookup.index = pd.DatetimeIndex(price_lookup.index).normalize()
    today = pd.Timestamp(today).normalize()
    invalid: list[str] = []
    for row in quotes.itertuples(index=False):
        code = str(getattr(row, "code", "")).strip()
        if code not in price_lookup.columns:
            continue
        quote_price = _optional_positive_float(getattr(row, "price", math.nan))
        if not math.isfinite(quote_price):
            invalid.append(f"{code}:price")
            continue
        if not _is_etf_tick_price(quote_price):
            invalid.append(f"{code}:price_tick={quote_price:.6f}")
            continue
        series = pd.to_numeric(price_lookup[code], errors="coerce")
        prev_history = series.loc[series.index < today].dropna()
        independent_previous = _optional_positive_float(prev_history.iloc[-1]) if not prev_history.empty else math.nan
        if not math.isfinite(independent_previous):
            invalid.append(f"{code}:prev_close_reference_missing")
            continue
        vendor_previous = _optional_positive_float(getattr(row, "prev_close", math.nan))
        if math.isfinite(vendor_previous):
            if not _is_etf_tick_price(vendor_previous):
                invalid.append(f"{code}:prev_close_tick={vendor_previous:.6f}")
                continue
            if not _prev_close_matches_reference(vendor_previous, independent_previous):
                diff = abs(vendor_previous / independent_previous - 1.0)
                invalid.append(f"{code}:prev_close_reference_diff={diff:.2%}")
                continue
        previous = independent_previous
        limit_down, limit_up = _price_limit_bounds_from_prev_close(code, previous)
        if math.isfinite(limit_down) and math.isfinite(limit_up):
            if quote_price < limit_down - LIVE_PRICE_LIMIT_TOLERANCE or quote_price > limit_up + LIVE_PRICE_LIMIT_TOLERANCE:
                detail = f"{code}:price_limit={quote_price:.4f} not_in [{limit_down:.4f},{limit_up:.4f}]"
                if math.isfinite(previous):
                    detail += f":prev_close_return={quote_price / previous - 1.0:.2%}"
                invalid.append(detail)
        history_today = series.loc[series.index == today].dropna()
        if not history_today.empty:
            today_close = _optional_positive_float(history_today.iloc[-1])
            if math.isfinite(today_close):
                diff = abs(quote_price / today_close - 1.0)
                if diff > LIVE_PRICE_HISTORY_TODAY_MAX_DIFF:
                    invalid.append(f"{code}:history_today_diff={diff:.2%}:requires_backup_review")
                    continue
    if invalid:
        raise IncompleteLiveSnapshot(_live_snapshot_error(invalid=invalid))


def load_live_quotes(
    codes: list[str],
    now: datetime | None = None,
    reference_prices: pd.DataFrame | None = None,
    expected_quote_date: pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Fetch paired live price and vendor quote time for the ETF pool."""
    codes = list(dict.fromkeys(codes))
    if not codes:
        return pd.DataFrame(columns=LIVE_QUOTE_COLUMNS)
    request_ts = _as_bj_datetime(now)
    if expected_quote_date is None:
        expected_quote_date = pd.Timestamp(request_ts.date()).normalize()
    else:
        expected_quote_date = pd.Timestamp(expected_quote_date).normalize()
    params = {
        "fltt": "2",
        "invt": "2",
        "fields": "f12,f14,f2,f5,f6,f18,f124",
        "secids": ",".join(_eastmoney_market_id(code) for code in codes),
    }
    errors: list[str] = []
    best_monitor_candidate: pd.DataFrame | None = None
    for url, source, source_execution_eligible in EASTMONEY_LIVE_ENDPOINTS:
        for attempt in range(1, 3):
            try:
                resp = _http_get(url, params=params, timeout=10, headers=HTTP_HEADERS)
                resp.raise_for_status()
                response_received_at = _now_bj()
                payload = resp.json()
                rows = ((payload.get("data") or {}).get("diff") or [])
                candidate = _normalize_live_quote_rows(
                    rows,
                    codes,
                    source=source,
                    source_execution_eligible=source_execution_eligible,
                    now=response_received_at,
                    require_today=True,
                    expected_quote_date=expected_quote_date,
                )
                if reference_prices is not None:
                    try:
                        _validate_live_quote_prices_against_history(reference_prices, candidate, expected_quote_date)
                    except IncompleteLiveSnapshot as exc:
                        errors.append(f"{source} attempt {attempt}: price quality rejected: {exc}")
                        if attempt < 2:
                            time.sleep(0.5 * attempt)
                        continue
                    missing_prev_close = _missing_vendor_prev_close_codes(candidate)
                    if missing_prev_close:
                        candidate = _demote_live_quote_execution(candidate)
                        errors.append(
                            f"{source} attempt {attempt}: vendor prev_close missing; monitor only="
                            + _format_code_list(set(missing_prev_close))
                        )
                fresh_enough, quality_reason = _live_quote_temporal_quality(candidate, response_received_at)
                if not fresh_enough:
                    best_monitor_candidate = _better_live_quote_candidate(
                        best_monitor_candidate,
                        candidate,
                        response_received_at,
                    )
                    errors.append(f"{source} attempt {attempt}: quote quality rejected: {quality_reason}")
                    if attempt < 2:
                        time.sleep(0.5 * attempt)
                    continue
                if _all_quotes_execution_eligible(candidate):
                    return candidate
                best_monitor_candidate = _better_live_quote_candidate(
                    best_monitor_candidate,
                    candidate,
                    response_received_at,
                )
                errors.append(f"{source} attempt {attempt}: source permission rejected")
                if attempt < 2:
                    time.sleep(0.5 * attempt)
                continue
            except IncompleteLiveSnapshot as exc:
                errors.append(f"{source} attempt {attempt}: {exc}")
            except Exception as exc:
                errors.append(f"{source} attempt {attempt}: {str(exc)[:120]}")
            if attempt < 2:
                time.sleep(0.5 * attempt)
    if best_monitor_candidate is not None:
        return best_monitor_candidate
    raise RuntimeError("Eastmoney live quote unavailable. " + " | ".join(errors[-6:]))


BAR_CACHE_PATH = Path("outputs/subd_v14_confirmed_bars.json")


def _save_bars(bars: dict, sources: pd.DataFrame) -> None:
    """One atomic snapshot, no appending/rebasing across adjustment vintages."""
    try:
        payload = json.dumps({
            "sources": sources.to_dict("records"),
            "bars": {code: data.to_csv(index_label="date") for code, data in bars.items()},
        }, ensure_ascii=False)
        checksum = hashlib.sha256(payload.encode()).hexdigest()
        BAR_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf8", dir=BAR_CACHE_PATH.parent,
                                         delete=False, prefix="subd_v14_") as tmp:
            tmp.write(checksum + "\n" + payload)
        Path(tmp.name).replace(BAR_CACHE_PATH)
    except OSError:
        # Hosted Poe environments may have a read-only filesystem.
        return


def _cached_bars(end: pd.Timestamp):
    checksum, payload = BAR_CACHE_PATH.read_text(encoding="utf8").split("\n", 1)
    if hashlib.sha256(payload.encode()).hexdigest() != checksum:
        raise ValueError("行情缓存完整性校验失败")
    saved = json.loads(payload)
    sources = pd.DataFrame(saved["sources"])
    _validate_qfq_sources(sources)
    if sources.code.tolist() != list(ASSETS) or set(saved["bars"]) != set(ASSETS):
        raise ValueError("行情缓存资产不匹配")
    opens, closes = {}, {}
    for row in sources.itertuples(index=False):
        c = row.code
        frame = pd.read_csv(io.StringIO(saved["bars"][c]), float_precision="round_trip")
        data = _daily_bars(frame, c, end, row.source)
        if (data.index[-1] != end or row.last != str(end.date()) or row.rows != len(data)
                or row.first != str(data.index[0].date())):
            raise ValueError(f"{c} 缓存未覆盖所需确认日 {end.date()}")
        opens[c], closes[c] = data.open, data.close
    sources.attrs["cache_date"] = str(end.date())
    return pd.DataFrame(closes).sort_index(), pd.DataFrame(opens).sort_index(), sources


def _load_public_bars_with_per_code_fallback(codes: list[str], end_date: pd.Timestamp) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    closes, opens = {}, {}
    accepted = {}
    sources: list[dict] = []
    errors: list[str] = []
    expected_sessions: pd.DatetimeIndex | None = None
    calendar_start: pd.Timestamp | None = None
    calendar_unavailable = False
    for code in codes:
        providers = [
            (
                "akshare.fund_etf_hist_em daily close",
                ADJUSTMENT_QFQ,
                SOURCE_DETAIL_AKSHARE_QFQ,
                _load_akshare_eastmoney_qfq_bars,
            ),
            (
                "Tencent fqkline",
                ADJUSTMENT_QFQ,
                SOURCE_DETAIL_TENCENT_QFQ,
                _load_tencent_qfq_bars,
            ),
            (
                "Eastmoney push2his kline",
                ADJUSTMENT_QFQ,
                SOURCE_DETAIL_EASTMONEY_FQT1,
                _load_eastmoney_bars,
            ),
        ]
        # Raw helpers remain diagnostic-only; do not fetch data the formal path rejects.
        for source_name, adjustment, source_detail, loader in providers:
            try:
                bars = loader(code, end_date)
                close = bars.close
                if close.index[-1] != end_date:
                    raise ValueError(f"Expected confirmed session {end_date.date()}, got {close.index[-1].date()}")
                _validate_historical_close(code, close, end_date, source_name)
                first_observed = pd.Timestamp(close.first_valid_index()).normalize()
                if not calendar_unavailable and (calendar_start is None or first_observed < calendar_start):
                    # Reuse alignment's calendar at actual observed coverage,
                    # without requiring dates before any ETF has data.
                    calendar_start = first_observed
                    expected_sessions = _expected_cn_trading_days(calendar_start, pd.Timestamp(end_date).normalize())
                    calendar_unavailable = expected_sessions is None
                expected_sessions = _recover_calendar_price_conflict(
                    calendar_start, pd.Timestamp(end_date).normalize(), close.index, expected_sessions,
                )
                _validate_historical_close(code, close, end_date, source_name, expected_sessions)
                source_detail = str(bars.attrs.get("source_detail") or source_detail)
                record = _source_record(code, source_name, adjustment, close, source_detail)
                record["history_alignment"] = bars.attrs.get("history_alignment", "")
                closes[code], opens[code] = close, bars.open
                accepted[code] = bars
                sources.append(record)
                break
            except Exception as exc:
                errors.append(f"{code} {source_name}: {str(exc)[:160]}")
        else:
            raise RuntimeError("All historical data sources failed. " + " | ".join(errors[-8:]))
    source_frame = pd.DataFrame(sources)
    _validate_qfq_sources(source_frame)
    source_frame.attrs["bars_to_save"] = accepted
    return pd.DataFrame(closes).sort_index(), pd.DataFrame(opens).sort_index(), source_frame


def _source_summary_text(sources: pd.DataFrame) -> str:
    parts: list[str] = []
    for row in sources.itertuples(index=False):
        detail = str(getattr(row, "source_detail", "") or "").strip()
        adjustment = str(getattr(row, "adjustment", "") or "").strip()
        suffix = f"{adjustment}; {detail}" if detail else adjustment
        parts.append(f"{row.source} [{suffix}]")
        if getattr(row, "history_alignment", ""):
            parts.append(row.history_alignment)
    detail = ", ".join(dict.fromkeys(parts))
    if "cache_date" in sources.attrs:
        return f"历史行情刷新失败，复用完整确认缓存（截至 {sources.attrs['cache_date']}） · {detail}"
    return detail


def load_bars(config: RunConfig) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    codes = list(ASSETS)
    try:
        prices, opens, sources = _load_public_bars_with_per_code_fallback(codes, config.end_date)
    except RuntimeError as failure:
        try:
            prices, opens, sources = _cached_bars(config.end_date)
        except Exception as exc:
            raise RuntimeError(f"历史行情不可用，缓存校验未通过（{str(exc)[:90]}）。{str(failure)[:150]}") from failure
    diagnostic = sources["adjustment"].astype(str).str.lower() != ADJUSTMENT_QFQ
    if diagnostic.any():
        rejected = ", ".join(
            f"{row.code}:{row.adjustment}"
            for row in sources.loc[diagnostic].itertuples(index=False)
        )
        raise RuntimeError(
            "Raw/unadjusted history is diagnostic-only and cannot enter the formal V1.4 path: "
            + rejected
        )
    return prices, opens, sources


def _apply_live_quotes_to_prices(
    prices: pd.DataFrame,
    quotes: pd.DataFrame,
    now: datetime | None = None,
) -> tuple[pd.DataFrame, dict[str, dict[str, object]]]:
    out = prices.copy()
    metadata: dict[str, dict[str, object]] = {}
    if quotes is None or quotes.empty:
        return out, metadata
    ts = _as_bj_datetime(now)
    today = pd.Timestamp(ts.date()).normalize()
    normalized = _normalize_live_quote_frame(
        quotes,
        list(ASSETS),
        require_today=True,
        expected_quote_date=today,
    )
    _validate_live_quote_prices_against_history(prices, normalized, today)
    new_row = {str(row.code): float(row.price) for row in normalized.itertuples(index=False)}
    for row in normalized.itertuples(index=False):
        code = str(row.code)
        quote_ts = _parse_quote_time(getattr(row, "quote_time", None))
        source = str(getattr(row, "source", "") or "live quote")
        metadata[code] = {
            "quote_price": float(row.price),
            "quote_time": _format_quote_time(quote_ts),
            "quote_date": pd.Timestamp(quote_ts.date()).normalize(),
            "quote_source": source,
            "source_execution_eligible": bool(getattr(row, "source_execution_eligible", False)),
            "quote_prev_close": _optional_positive_float(getattr(row, "prev_close", math.nan)),
            "quote_limit_down": _optional_positive_float(getattr(row, "limit_down", math.nan)),
            "quote_limit_up": _optional_positive_float(getattr(row, "limit_up", math.nan)),
            "quote_volume": _optional_nonnegative_float(getattr(row, "volume", math.nan)),
            "quote_amount": _optional_nonnegative_float(getattr(row, "amount", math.nan)),
        }
    if today not in out.index:
        out.loc[today, list(ASSETS)] = np.nan
    out.loc[today, list(ASSETS)] = [new_row[code] for code in ASSETS]
    return out.sort_index(), metadata


def _attach_signal_prices(daily: pd.DataFrame, prices: pd.DataFrame) -> pd.DataFrame:
    out = daily.copy()
    price_lookup = prices.copy()
    price_lookup.index = pd.DatetimeIndex(price_lookup.index).normalize()
    dates = pd.to_datetime(out["date"]).dt.normalize()
    for code in ASSETS:
        if code in price_lookup.columns:
            mapper = price_lookup[code].to_dict()
            out[f"signal_price_{code}"] = dates.map(mapper)
    return out


def _price_forward_fill_flags(
    raw_prices: pd.DataFrame,
    aligned_prices: pd.DataFrame,
    asset_cols: list[str] | tuple[str, ...],
) -> pd.DataFrame:
    asset_cols = list(asset_cols)
    raw = raw_prices.copy()
    raw.index = pd.DatetimeIndex(raw.index).normalize()
    aligned = aligned_prices.copy()
    aligned.index = pd.DatetimeIndex(aligned.index).normalize()
    raw = raw.reindex(aligned.index)
    flags = pd.DataFrame(False, index=aligned.index, columns=asset_cols)
    for code in asset_cols:
        flags[code] = aligned[code].notna() & raw[code].isna()
    return flags


def _validate_price_ffill_flags(
    prices: pd.DataFrame,
    price_ffill_flags: pd.DataFrame | None,
) -> pd.DataFrame:
    price_index = pd.DatetimeIndex(prices.index).normalize()
    if not price_index.is_unique:
        raise ValueError("price ffill mask requires a normalized unique prices index")
    if price_ffill_flags is None:
        return pd.DataFrame(False, index=price_index, columns=list(ASSETS), dtype=bool)
    if not isinstance(price_ffill_flags, pd.DataFrame):
        raise ValueError("price ffill mask must be a DataFrame")
    flags = price_ffill_flags.copy()
    try:
        raw_flag_index = pd.DatetimeIndex(flags.index)
    except Exception as exc:
        raise ValueError("price ffill mask index must contain valid dates") from exc
    if not raw_flag_index.equals(raw_flag_index.normalize()):
        raise ValueError("price ffill mask index must contain normalized midnight dates")
    flags.index = raw_flag_index
    if not flags.index.is_unique:
        raise ValueError("price ffill mask index must be normalized and unique")
    if flags.columns.has_duplicates:
        raise ValueError("price ffill mask asset columns must be unique")
    missing_assets = [code for code in ASSETS if code not in flags.columns]
    if missing_assets:
        raise ValueError(f"price ffill mask is missing asset columns: {missing_assets}")
    if set(flags.index) != set(price_index) or len(flags.index) != len(price_index):
        raise ValueError("price ffill mask must exactly cover the prices index")
    selected = flags.loc[:, list(ASSETS)]
    if selected.isna().any().any():
        raise ValueError("price ffill mask must not contain NA values")
    bad_dtypes = [code for code in ASSETS if not pd.api.types.is_bool_dtype(selected[code].dtype)]
    if bad_dtypes:
        raise ValueError(f"price ffill mask columns must have boolean dtype: {bad_dtypes}")
    return selected.reindex(price_index).astype(bool)


def _attach_price_fill_metadata(daily: pd.DataFrame, price_ffill_flags: pd.DataFrame) -> pd.DataFrame:
    out = daily.copy()
    if out.empty or "date" not in out.columns:
        return out
    flags = price_ffill_flags.copy()
    flags.index = pd.DatetimeIndex(flags.index).normalize()
    dates = pd.to_datetime(out["date"]).dt.normalize()
    for code in ASSETS:
        values = [
            bool(flags.at[date, code]) if date in flags.index and code in flags.columns else False
            for date in dates
        ]
        out[f"price_ffill_{code}"] = pd.Series(values, index=out.index, dtype=object)
    return out


def _official_close_timestamp_for_date(date_value: object) -> pd.Timestamp:
    day = pd.Timestamp(date_value).normalize()
    return pd.Timestamp(
        datetime(
            day.year,
            day.month,
            day.day,
            OFFICIAL_CLOSE_TIME.hour,
            OFFICIAL_CLOSE_TIME.minute,
            OFFICIAL_CLOSE_TIME.second,
            tzinfo=CN_TZ,
        )
    )


def _attach_confirmed_final_close_metadata(
    daily: pd.DataFrame,
    last_by_asset: dict[str, pd.Timestamp] | None = None,
    now: datetime | None = None,
) -> pd.DataFrame:
    out = daily.copy()
    if out.empty or "date" not in out.columns:
        return out
    ts = _as_bj_datetime(now)
    if ts.time() < CONFIRMED_CLOSE_CUTOFF:
        return out
    today = pd.Timestamp(ts.date()).normalize()
    dates = pd.to_datetime(out["date"]).dt.normalize()
    mask = dates == today
    if not mask.any():
        return out
    final_ts = _official_close_timestamp_for_date(today)
    final_time = _format_quote_time(final_ts)
    for code in ASSETS:
        last_date = None if last_by_asset is None else last_by_asset.get(code)
        if last_date is None or pd.isna(last_date) or pd.Timestamp(last_date).normalize() != today:
            continue
        signal_col = f"signal_price_{code}"
        if signal_col not in out.columns:
            return out
        signal_prices = pd.to_numeric(out.loc[mask, signal_col], errors="coerce")
        if signal_prices.isna().any():
            return out
    for code in ASSETS:
        last_date = None if last_by_asset is None else last_by_asset.get(code)
        if last_date is None or pd.isna(last_date) or pd.Timestamp(last_date).normalize() != today:
            out.loc[mask, f"bar_final_{code}"] = False
            continue
        signal_col = f"signal_price_{code}"
        out.loc[mask, f"final_price_{code}"] = pd.to_numeric(out.loc[mask, signal_col], errors="coerce")
        out.loc[mask, f"final_time_{code}"] = final_time
        out.loc[mask, f"bar_final_{code}"] = True
        out.loc[mask, f"final_close_source_{code}"] = "historical_daily_bar"
        out.loc[mask, f"final_close_execution_verified_{code}"] = False
    all_final = True
    for code in ASSETS:
        all_final = all_final and _explicit_bool_value(out.loc[mask, f"bar_final_{code}"].iloc[0], False)
    out.loc[mask, "source_bar_is_final"] = all_final
    out.loc[mask, "source_final_close_execution_verified"] = False
    if all_final:
        out.loc[mask, "source_quote_time"] = final_time
    return out


# ════════════════════════════════════════════════════════════════
#  Scoring (weighted log-slope + R²)
# ════════════════════════════════════════════════════════════════

def weighted_slope_score_and_r2(window: pd.Series) -> tuple[float, float]:
    values = window.dropna().astype(float)
    if (
        len(values) != LOOKBACK
        or (values <= 0).any()
        or not np.isfinite(values.to_numpy(dtype=float)).all()
    ):
        return math.nan, math.nan
    y = np.log(values.to_numpy())
    if float(np.ptp(y)) <= 1e-12:
        return math.nan, math.nan
    y = y - y[0]
    x = np.arange(len(y), dtype=float)
    weights = np.arange(1, len(y) + 1, dtype=float)
    slope, intercept = np.polyfit(x, y, 1, w=np.sqrt(weights))
    fitted = slope * x + intercept
    y_bar = float(np.average(y, weights=weights))
    ss_tot = float(np.sum(weights * (y - y_bar) ** 2))
    if ss_tot <= 0:
        return math.nan, math.nan
    ss_res = float(np.sum(weights * (y - fitted) ** 2))
    r2 = max(0.0, 1.0 - ss_res / ss_tot)
    annual_log_return = float(slope) * TRADING_DAYS
    if not math.isfinite(annual_log_return) or annual_log_return > math.log(sys.float_info.max):
        return math.nan, r2
    score = math.exp(annual_log_return) - 1.0
    return score, r2


def calc_scores(
    prices: pd.DataFrame,
    idx: int,
    r2_threshold: Optional[float] = None,
) -> tuple[dict[str, float], dict[str, float], dict[str, float]]:
    scores: dict[str, float] = {}
    r2_values: dict[str, float] = {}
    raw_scores: dict[str, float] = {}
    for code in ASSETS:
        window = prices[code].iloc[idx - LOOKBACK + 1 : idx + 1]
        score, r2 = weighted_slope_score_and_r2(window)
        if not math.isnan(score):
            raw_scores[code] = score
        if not math.isnan(r2):
            r2_values[code] = r2
        passes_r2 = r2_threshold is None or (not math.isnan(r2) and r2 >= r2_threshold)
        if SCORE_MIN < score < SCORE_MAX and passes_r2:
            scores[code] = score
    return scores, r2_values, raw_scores


def max_drawdown(nav: pd.Series) -> float:
    values = nav.astype(float)
    peak = values.cummax()
    return float((values / peak - 1.0).min())


_CN_TRADING_DAY_CACHE: pd.DatetimeIndex | None = None
_CN_TRADING_DAY_CACHE_COVERAGE_END: pd.Timestamp | None = None
_CN_TRADING_DAY_CACHE_QUERIED_START: pd.Timestamp | None = None
_CN_TRADING_DAY_CACHE_QUERIED_END: pd.Timestamp | None = None
CNFIN_CALENDAR_SOURCE = "CNFin 000001.SS kline"
# SSE notice [2025] No. 45, published 2025-12-22; SZSE uses the same mainland closures.
# https://www.sse.com.cn/disclosure/announcement/general/c/c_20251222_10802507.shtml
OFFICIAL_CN_CALENDAR_2026_START = pd.Timestamp("2026-01-01")
OFFICIAL_CN_CALENDAR_2026_END = pd.Timestamp("2026-12-31")
OFFICIAL_CN_CALENDAR_2026_CLOSED_DATES = pd.DatetimeIndex(
    pd.to_datetime(
        [
            "2026-01-01",
            "2026-01-02",
            "2026-02-16",
            "2026-02-17",
            "2026-02-18",
            "2026-02-19",
            "2026-02-20",
            "2026-02-23",
            "2026-04-06",
            "2026-05-01",
            "2026-05-04",
            "2026-05-05",
            "2026-06-19",
            "2026-09-25",
            "2026-10-01",
            "2026-10-02",
            "2026-10-05",
            "2026-10-06",
            "2026-10-07",
        ]
    )
)
_CN_TRADING_DAY_FAILURE_REASON_VAR: ContextVar[str] = ContextVar(
    "_CN_TRADING_DAY_FAILURE_REASON",
    default="",
)


def _normalize_trading_calendar(raw: pd.DataFrame) -> pd.DatetimeIndex:
    if raw.empty:
        return pd.DatetimeIndex([])
    date_col = "trade_date" if "trade_date" in raw.columns else raw.columns[0]
    dates = pd.to_datetime(raw[date_col], errors="coerce")
    dates = pd.DatetimeIndex(pd.Series(dates).dropna()).normalize().unique().sort_values()
    return pd.DatetimeIndex(dates)


def _single_calendar_metadata_value(raw: pd.DataFrame, column: str) -> object | None:
    if column not in raw.columns:
        return None
    values = raw[column].dropna()
    values = values[values.astype(str).str.strip() != ""]
    if values.empty:
        return None
    if column in {
        "coverage_end",
        "generated_at",
        "first_trade_date",
        "last_trade_date",
        "queried_start",
        "queried_end",
    }:
        parsed = pd.to_datetime(values, errors="coerce")
        parsed = pd.Series(parsed).dropna()
        if parsed.empty:
            return None
        normalized = pd.DatetimeIndex(parsed).normalize().unique().sort_values()
        if len(normalized) > 1:
            raise RuntimeError(f"交易日历缓存元数据不一致: {column}")
        return pd.Timestamp(normalized[0]).normalize()
    unique = pd.Index(values.astype(str).str.strip().unique())
    if len(unique) > 1:
        raise RuntimeError(f"交易日历缓存元数据不一致: {column}")
    return str(unique[0])


def _calendar_cache_coverage_end(raw: pd.DataFrame, calendar: pd.DatetimeIndex) -> pd.Timestamp | None:
    if len(calendar) == 0:
        return None
    calendar_last = pd.Timestamp(calendar.max()).normalize()
    coverage_end = _single_calendar_metadata_value(raw, "coverage_end")
    if coverage_end is not None:
        coverage_end = pd.Timestamp(coverage_end).normalize()
        if coverage_end != calendar_last:
            raise RuntimeError(
                "交易日历缓存元数据不一致: "
                f"coverage_end={coverage_end.date().isoformat()}，"
                f"calendar.max={calendar_last.date().isoformat()}"
            )
        return coverage_end
    return calendar_last


def _calendar_is_usable(
    calendar: pd.DatetimeIndex | None,
    required_start: pd.Timestamp,
    required_end: pd.Timestamp,
    coverage_end: pd.Timestamp | None = None,
    queried_start: pd.Timestamp | None = None,
    queried_end: pd.Timestamp | None = None,
) -> bool:
    if calendar is None or len(calendar) == 0:
        return False
    calendar = pd.DatetimeIndex(calendar).normalize().unique().sort_values()
    required_start = pd.Timestamp(required_start).normalize()
    required_end = pd.Timestamp(required_end).normalize()
    first_session = pd.Timestamp(calendar.min()).normalize()
    calendar_last = pd.Timestamp(calendar.max()).normalize()
    if coverage_end is not None and pd.Timestamp(coverage_end).normalize() != calendar_last:
        return False
    normalized_queried_start = (
        pd.Timestamp(queried_start).normalize() if queried_start is not None else None
    )
    normalized_queried_end = pd.Timestamp(queried_end).normalize() if queried_end is not None else None
    if normalized_queried_start is not None and normalized_queried_start > first_session:
        return False
    if normalized_queried_end is not None and normalized_queried_end < calendar_last:
        return False
    if (
        normalized_queried_start is not None
        and normalized_queried_end is not None
        and normalized_queried_start > normalized_queried_end
    ):
        return False
    if first_session > required_start and (
        normalized_queried_start is None or normalized_queried_start > required_start
    ):
        return False
    if calendar_last < required_end and (
        normalized_queried_end is None or normalized_queried_end < required_end
    ):
        return False
    return True


def _load_cached_cn_trading_days() -> tuple[
    pd.DatetimeIndex,
    pd.Timestamp | None,
    pd.Timestamp | None,
    pd.Timestamp | None,
] | None:
    path = Path(TRADING_CALENDAR_CACHE_PATH)
    if not path.exists():
        return None
    raw = pd.read_csv(path)
    for column in (
        "coverage_end",
        "generated_at",
        "first_trade_date",
        "last_trade_date",
        "queried_start",
        "queried_end",
        "source",
    ):
        _single_calendar_metadata_value(raw, column)
    calendar = _normalize_trading_calendar(raw)
    if len(calendar) == 0:
        raise RuntimeError("本地交易日历缓存为空")
    first_meta = _single_calendar_metadata_value(raw, "first_trade_date")
    if first_meta is not None and pd.Timestamp(first_meta).normalize() != pd.Timestamp(calendar.min()).normalize():
        raise RuntimeError("交易日历缓存元数据不一致: first_trade_date")
    last_meta = _single_calendar_metadata_value(raw, "last_trade_date")
    if last_meta is not None and pd.Timestamp(last_meta).normalize() != pd.Timestamp(calendar.max()).normalize():
        raise RuntimeError("交易日历缓存元数据不一致: last_trade_date")
    source = _single_calendar_metadata_value(raw, "source")
    is_cnfin_cache = source == CNFIN_CALENDAR_SOURCE
    return (
        calendar,
        _calendar_cache_coverage_end(raw, calendar),
        _single_calendar_metadata_value(raw, "queried_start") if is_cnfin_cache else None,
        _single_calendar_metadata_value(raw, "queried_end") if is_cnfin_cache else None,
    )


def _load_cnfin_trading_calendar(
    required_start: pd.Timestamp,
    required_end: pd.Timestamp,
) -> tuple[pd.DatetimeIndex, pd.Timestamp | None, pd.Timestamp, pd.Timestamp]:
    url = "https://quotedata.cnfin.com/quote/v1/kline"
    code = "000001.SS"
    required_start = pd.Timestamp(required_start).normalize()
    required_end = pd.Timestamp(required_end).normalize()
    current_end = required_end
    rows: list[list[object]] = []
    last_error = None
    for _page in range(10):
        page_rows = None
        page_request_completed = False
        params = {
            "prod_code": code,
            "candle_period": "6",
            "get_type": "range",
            "start_date": required_start.strftime("%Y%m%d"),
            "end_date": current_end.strftime("%Y%m%d"),
            "fields": "open_px,high_px,low_px,close_px,business_amount,business_balance",
        }
        for attempt in range(1, 4):
            try:
                resp = _http_get(url, params=params, timeout=30, headers=HTTP_HEADERS)
                resp.raise_for_status()
                candle = (resp.json().get("data") or {}).get("candle") or {}
                page_rows = candle.get(code) or []
                page_request_completed = True
                break
            except Exception as exc:
                last_error = exc
            time.sleep(0.5 * attempt)
        if not page_request_completed:
            if rows:
                raise RuntimeError(
                    "CNFin trading calendar provider failure left partial calendar coverage; "
                    f"last_error={last_error}"
                ) from last_error
            raise RuntimeError(f"CNFin trading calendar returned no data; last_error={last_error}")
        if not page_rows:
            if not rows:
                raise RuntimeError(f"CNFin trading calendar returned no data; last_error={last_error}")
            break
        rows = page_rows + rows
        first_date = pd.Timestamp(str(page_rows[0][0])).normalize()
        # CNFin can return 2,000 rows even for a larger requested range.
        # Only the earliest observed session tells us when to stop paging.
        if first_date < required_start or first_date > current_end:
            raise RuntimeError("CNFin calendar page outside requested range")
        if first_date == required_start:
            break
        current_end = first_date - pd.Timedelta(days=1)
        if current_end < required_start:
            break
        time.sleep(0.2)
    calendar = pd.DatetimeIndex(
        pd.to_datetime([str(row[0]) for row in rows], errors="coerce")
    ).dropna().normalize().unique().sort_values()
    if len(calendar) == 0 or calendar.min() > required_start + pd.Timedelta(days=14):
        raise RuntimeError("CNFin trading calendar does not cover requested history")
    return (
        pd.DatetimeIndex(calendar),
        pd.Timestamp(calendar.max()).normalize(),
        required_start,
        required_end,
    )


def _write_cached_cn_trading_days(
    calendar: pd.DatetimeIndex,
    source: str = "akshare.tool_trade_date_hist_sina",
    queried_start: pd.Timestamp | None = None,
    queried_end: pd.Timestamp | None = None,
) -> None:
    calendar = pd.DatetimeIndex(calendar).normalize().unique().sort_values()
    if len(calendar) == 0:
        return
    try:
        path = Path(TRADING_CALENDAR_CACHE_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        generated_at = _now_bj().isoformat()
        coverage_end = pd.Timestamp(calendar.max()).normalize()
        cache_data: dict[str, object] = {
                "trade_date": [pd.Timestamp(day).date().isoformat() for day in calendar],
                "generated_at": generated_at,
                "first_trade_date": pd.Timestamp(calendar.min()).date().isoformat(),
                "last_trade_date": pd.Timestamp(calendar.max()).date().isoformat(),
                "coverage_end": coverage_end.date().isoformat(),
                "source": source,
        }
        if queried_start is not None:
            cache_data["queried_start"] = pd.Timestamp(queried_start).date().isoformat()
        if queried_end is not None:
            cache_data["queried_end"] = pd.Timestamp(queried_end).date().isoformat()
        pd.DataFrame(cache_data).to_csv(
            path,
            index=False,
            encoding="utf-8",
        )
    except Exception:
        return


def _set_calendar_failure(reason: str) -> None:
    _CN_TRADING_DAY_FAILURE_REASON_VAR.set(reason)


def _calendar_failure_reason() -> str:
    return _CN_TRADING_DAY_FAILURE_REASON_VAR.get()


def _load_official_cn_trading_calendar_2026(
    required_start: pd.Timestamp,
    required_end: pd.Timestamp,
) -> tuple[pd.DatetimeIndex, pd.Timestamp, pd.Timestamp, pd.Timestamp] | None:
    required_start = pd.Timestamp(required_start).normalize()
    required_end = pd.Timestamp(required_end).normalize()
    if (
        required_start < OFFICIAL_CN_CALENDAR_2026_START
        or required_end > OFFICIAL_CN_CALENDAR_2026_END
    ):
        return None
    calendar = pd.bdate_range(
        OFFICIAL_CN_CALENDAR_2026_START,
        OFFICIAL_CN_CALENDAR_2026_END,
    ).difference(OFFICIAL_CN_CALENDAR_2026_CLOSED_DATES)
    return (
        pd.DatetimeIndex(calendar),
        pd.Timestamp(calendar.max()).normalize(),
        OFFICIAL_CN_CALENDAR_2026_START,
        OFFICIAL_CN_CALENDAR_2026_END,
    )


_CN_TRADING_DAY_CACHE_LOCK = RLock()


def _load_cn_trading_calendar_unlocked(
    required_start: pd.Timestamp,
    required_end: pd.Timestamp,
    *, force_refresh: bool = False,
) -> tuple[
    pd.DatetimeIndex,
    pd.Timestamp | None,
    pd.Timestamp | None,
    pd.Timestamp | None,
] | None:
    global _CN_TRADING_DAY_CACHE, _CN_TRADING_DAY_CACHE_COVERAGE_END
    global _CN_TRADING_DAY_CACHE_QUERIED_START, _CN_TRADING_DAY_CACHE_QUERIED_END
    required_start = pd.Timestamp(required_start).normalize()
    required_end = pd.Timestamp(required_end).normalize()
    _set_calendar_failure("")
    if (
        not force_refresh and _CN_TRADING_DAY_CACHE is not None
        and _calendar_is_usable(
            _CN_TRADING_DAY_CACHE,
            required_start,
            required_end,
            _CN_TRADING_DAY_CACHE_COVERAGE_END,
            _CN_TRADING_DAY_CACHE_QUERIED_START,
            _CN_TRADING_DAY_CACHE_QUERIED_END,
        )
    ):
        return (
            _CN_TRADING_DAY_CACHE,
            _CN_TRADING_DAY_CACHE_COVERAGE_END,
            _CN_TRADING_DAY_CACHE_QUERIED_START,
            _CN_TRADING_DAY_CACHE_QUERIED_END,
        )

    _CN_TRADING_DAY_CACHE = None
    _CN_TRADING_DAY_CACHE_COVERAGE_END = None
    _CN_TRADING_DAY_CACHE_QUERIED_START = None
    _CN_TRADING_DAY_CACHE_QUERIED_END = None
    source_errors: list[str] = []
    candidates: list[
        tuple[str, pd.DatetimeIndex, pd.Timestamp | None, pd.Timestamp | None, pd.Timestamp | None]
    ] = []
    if _HAS_AKSHARE:
        try:
            fresh_calendar = _normalize_trading_calendar(ak.tool_trade_date_hist_sina())
            if len(fresh_calendar) == 0:
                raise RuntimeError("AkShare交易日历为空")
            fresh_coverage_end = pd.Timestamp(fresh_calendar.max()).normalize()
            candidates.append(("AkShare", fresh_calendar, fresh_coverage_end, None, None))
        except Exception as exc:
            source_errors.append(str(exc))

    try:
        cached = None if force_refresh else _load_cached_cn_trading_days()
        if cached is not None:
            cached_calendar, cached_coverage_end, cached_queried_start, cached_queried_end = cached
            candidates.append(
                ("本地缓存", cached_calendar, cached_coverage_end, cached_queried_start, cached_queried_end)
            )
    except Exception as exc:
        source_errors.append(str(exc))

    valid_candidates: list[
        tuple[str, pd.DatetimeIndex, pd.Timestamp | None, pd.Timestamp | None, pd.Timestamp | None]
    ] = []
    for source_name, calendar, coverage_end, queried_start, queried_end in candidates:
        if _calendar_is_usable(
            calendar, required_start, required_end, coverage_end, queried_start, queried_end
        ):
            valid_candidates.append((source_name, calendar, coverage_end, queried_start, queried_end))
        else:
            source_errors.append(
                f"{source_name}交易日历覆盖不足：需要 {required_start.date()} 至 {required_end.date()}，"
                f"实际 {calendar.min().date()} 至 "
                f"{(coverage_end or pd.Timestamp(calendar.max())).date()}"
            )

    if not valid_candidates:
        try:
            cnfin_calendar, cnfin_coverage_end, queried_start, queried_end = (
                _load_cnfin_trading_calendar(required_start, required_end)
            )
            if _calendar_is_usable(
                cnfin_calendar,
                required_start,
                required_end,
                cnfin_coverage_end,
                queried_start,
                queried_end,
            ):
                valid_candidates.append(
                    ("CNFin", cnfin_calendar, cnfin_coverage_end, queried_start, queried_end)
                )
            else:
                source_errors.append(
                    f"CNFin交易日历覆盖不足：需要 {required_start.date()} 至 {required_end.date()}，"
                    f"实际 {cnfin_calendar.min().date()} 至 "
                    f"{(cnfin_coverage_end or pd.Timestamp(cnfin_calendar.max())).date()}"
                )
        except Exception as exc:
            source_errors.append(str(exc))

    if valid_candidates:
        source_name, chosen_calendar, chosen_coverage_end, chosen_queried_start, chosen_queried_end = max(
            valid_candidates,
            key=lambda item: (
                pd.Timestamp(item[1].max()).normalize(),
                pd.Timestamp(item[2] or item[1].max()).normalize(),
            ),
        )
        if source_name in {"AkShare", "CNFin"}:
            _write_cached_cn_trading_days(
                chosen_calendar,
                source=(
                    "akshare.tool_trade_date_hist_sina"
                    if source_name == "AkShare"
                    else CNFIN_CALENDAR_SOURCE
                ),
                queried_start=chosen_queried_start,
                queried_end=chosen_queried_end,
            )
        _CN_TRADING_DAY_CACHE = chosen_calendar
        _CN_TRADING_DAY_CACHE_COVERAGE_END = chosen_coverage_end
        _CN_TRADING_DAY_CACHE_QUERIED_START = chosen_queried_start
        _CN_TRADING_DAY_CACHE_QUERIED_END = chosen_queried_end
        return chosen_calendar, chosen_coverage_end, chosen_queried_start, chosen_queried_end

    if source_errors:
        _set_calendar_failure(
            "交易日历落后于行情数据或当前日期，禁止生成可执行信号；" + " | ".join(source_errors[-3:])
        )
    else:
        _set_calendar_failure("交易日历不可用，禁止生成实盘动作")
    return None


def _load_cn_trading_calendar(
    required_start: pd.Timestamp,
    required_end: pd.Timestamp,
    *, force_refresh: bool = False,
) -> tuple[
    pd.DatetimeIndex,
    pd.Timestamp | None,
    pd.Timestamp | None,
    pd.Timestamp | None,
] | None:
    with _CN_TRADING_DAY_CACHE_LOCK:
        if force_refresh:
            return _load_cn_trading_calendar_unlocked(required_start, required_end, force_refresh=True)
        return _load_cn_trading_calendar_unlocked(required_start, required_end)


def _expected_cn_trading_days(start: pd.Timestamp, end: pd.Timestamp) -> pd.DatetimeIndex | None:
    start = pd.Timestamp(start).normalize()
    end = pd.Timestamp(end).normalize()
    if end < start:
        return pd.DatetimeIndex([])
    loaded = _load_cn_trading_calendar(start, end)
    if loaded is None:
        return None
    calendar, _, _, _ = loaded
    return pd.DatetimeIndex(calendar[(calendar >= start) & (calendar <= end)])


def _recover_calendar_price_conflict(
    start: pd.Timestamp,
    end: pd.Timestamp,
    observed: pd.Index,
    expected: pd.DatetimeIndex | None,
) -> pd.DatetimeIndex | None:
    """Reconcile official coverage; never infer sessions from price rows."""
    global _CN_TRADING_DAY_CACHE, _CN_TRADING_DAY_CACHE_COVERAGE_END
    global _CN_TRADING_DAY_CACHE_QUERIED_START, _CN_TRADING_DAY_CACHE_QUERIED_END
    if expected is None:
        return None
    unexpected = pd.DatetimeIndex(observed).difference(expected)
    official_start = max(pd.Timestamp(start), OFFICIAL_CN_CALENDAR_2026_START)
    official_end = min(pd.Timestamp(end), OFFICIAL_CN_CALENDAR_2026_END)
    official = (
        _load_official_cn_trading_calendar_2026(official_start, official_end)
        if official_start <= official_end else None
    )
    if official is None:
        return expected
    verified = official[0][(official[0] >= official_start) & (official[0] <= official_end)]
    provider_in_coverage = expected[(expected >= official_start) & (expected <= official_end)]
    if provider_in_coverage.equals(verified):
        return expected
    # Independently reconcile the whole covered interval, even when prices and
    # the provider calendar share a hole, or the calendar includes a closure.
    # A bad/unknown price date never triggers refresh or becomes a valid session.
    may_refresh = bool(len(unexpected)) and not len(unexpected.difference(verified))
    with _CN_TRADING_DAY_CACHE_LOCK:
        refreshed = None
        if may_refresh:
            try:
                refreshed = _load_cn_trading_calendar(start, end, force_refresh=True)
            except Exception:
                refreshed = None
        candidate = expected if refreshed is None else pd.DatetimeIndex(refreshed[0])
        # The independent published calendar resolves only its explicit coverage;
        # older dates retain the original/fresh provider calendar and all normal gates.
        outside = candidate[(candidate < official_start) | (candidate > official_end)]
        verified = official[0][(official[0] >= official_start) & (official[0] <= official_end)]
        result = pd.DatetimeIndex(outside).union(verified).sort_values()
        # Keep the verified composite in memory for the provider -> alignment
        # chain even if forced network refresh cleared the previous cache.
        # Do not persist it under a raw provider's disk-cache provenance.
        _CN_TRADING_DAY_CACHE = result.copy()
        _CN_TRADING_DAY_CACHE_COVERAGE_END = pd.Timestamp(result.max())
        _CN_TRADING_DAY_CACHE_QUERIED_START = min(pd.Timestamp(start), pd.Timestamp(result.min()))
        _CN_TRADING_DAY_CACHE_QUERIED_END = max(pd.Timestamp(end), pd.Timestamp(result.max()))
        _set_calendar_failure("")
    return result[(result >= start) & (result <= end)]


def align_prices_to_common_valid_date(
    prices: pd.DataFrame,
    asset_cols: list[str] | tuple[str, ...],
    calendar_validation_mode: Literal["required", "warning"] = "required",
) -> tuple[pd.DataFrame, pd.Timestamp, dict[str, pd.Timestamp]]:
    if calendar_validation_mode not in {"required", "warning"}:
        raise ValueError(f"Unknown calendar validation mode: {calendar_validation_mode}")
    asset_cols = list(asset_cols)
    missing = [col for col in asset_cols if col not in prices.columns]
    if missing:
        raise ValueError(f"Missing asset columns: {missing}")
    if not prices.index.is_unique:
        duplicates = pd.Index(prices.index[prices.index.duplicated()]).unique()
        first = pd.Timestamp(duplicates[0]).date().isoformat() if len(duplicates) else "unknown"
        raise ValueError(f"Price index must be unique; first duplicate={first}")
    if not prices.index.is_monotonic_increasing:
        raise ValueError("Price index must be strictly increasing")
    aligned_prices = prices.copy()
    rows_with_any_asset_price = prices[asset_cols].notna().any(axis=1)
    last_by_asset: dict[str, pd.Timestamp] = {}
    for col in asset_cols:
        series = pd.to_numeric(aligned_prices[col], errors="coerce")
        finite = np.isfinite(series.to_numpy(dtype=float))
        invalid = prices[col].notna() & (series.isna() | ~finite | (series <= 0))
        if invalid.any():
            first_bad = pd.Timestamp(series.index[invalid][0]).date().isoformat()
            raise ValueError(f"{col} has non-finite or non-positive close at {first_bad}")
        valid_dates = aligned_prices.index[series.notna()]
        if len(valid_dates):
            filled = series.ffill()
            aligned_prices.loc[rows_with_any_asset_price, col] = filled.loc[rows_with_any_asset_price]
        last_by_asset[col] = pd.Timestamp(valid_dates.max()) if len(valid_dates) else pd.NaT
    valid_all = aligned_prices[asset_cols].notna().all(axis=1)
    if not valid_all.any():
        raise ValueError("No date has valid close prices for all assets")
    common_last = pd.Timestamp(aligned_prices.index[valid_all].max())
    # Full history starts before all four ETFs have data. Validate every date
    # represented by any asset, preserving per-asset suspension/missing fills.
    market_price_dates = pd.DatetimeIndex(
        aligned_prices.index[rows_with_any_asset_price & (aligned_prices.index <= common_last)]
    ).normalize().unique().sort_values()
    first_observed = pd.Timestamp(market_price_dates.min())
    expected_sessions = _expected_cn_trading_days(first_observed, common_last)
    expected_sessions = _recover_calendar_price_conflict(
        first_observed, common_last, market_price_dates, expected_sessions,
    )
    if expected_sessions is None:
        reason = _calendar_failure_reason()
        if "交易日历落后于行情数据" in reason or "覆盖不足" in reason:
            raise RuntimeError(reason)
        if calendar_validation_mode == "required":
            raise RuntimeError(reason or "交易日历不可用，无法校验历史行情完整性")
        warnings.warn(
            reason or "交易日历不可用，未校验历史行情完整性",
            RuntimeWarning,
            stacklevel=2,
        )
    else:
        expected_sessions = pd.DatetimeIndex(expected_sessions).normalize().unique().sort_values()
        missing_common = pd.DatetimeIndex(expected_sessions).difference(market_price_dates)
        if len(missing_common):
            sample = ", ".join(pd.Timestamp(day).date().isoformat() for day in missing_common[:5])
            more = "..." if len(missing_common) > 5 else ""
            raise ValueError(f"Prices are missing common trading dates: {sample}{more}")
        unexpected_common = market_price_dates.difference(expected_sessions)
        if len(unexpected_common):
            sample = ", ".join(pd.Timestamp(day).date().isoformat() for day in unexpected_common[:5])
            more = "..." if len(unexpected_common) > 5 else ""
            raise ValueError(f"Prices contain unexpected non-trading dates: {sample}{more}")
    return aligned_prices.loc[:common_last].copy(), common_last, last_by_asset


def _build_config(end_date=None) -> RunConfig:
    end_date = _bj_today_naive() if end_date is None else pd.Timestamp(end_date).normalize()
    return RunConfig(
        source="akshare_em_qfq", one_way_cost=ONE_WAY_COST,
        start_date=START_DATE, end_date=end_date,
        output_tag="v1_4_live", target_vols=(),
        vol_window=DEFAULT_VOL_WINDOW, max_lev=DEFAULT_MAX_LEV,
    )


def _normalize_daily(daily: pd.DataFrame) -> pd.DataFrame:
    out = daily.copy()
    if "date" not in out.columns:
        out = out.reset_index().rename(columns={out.index.name or "index": "date"})
    out["date"] = pd.to_datetime(out["date"])
    out = out[out["version"].astype(str) == VERSION].copy()
    out = out[out["scenario"].astype(str) == V14_SCENARIO].copy()
    out = out.sort_values("date").reset_index(drop=True)
    if out.empty:
        raise poe.BotError("未找到 SubD four-ETF v1.4 日度输出。")
    return out


def _scores_at_close(prices: pd.DataFrame, i: int) -> dict:
    eligible, quality, raw = calc_scores(prices, i, R2_THRESHOLD) if i >= LOOKBACK - 1 else ({}, {}, {})
    result = {"next_target": max(eligible, key=eligible.get, default="CASH")}
    for code in ASSETS:
        result[f"score_{code}"] = eligible.get(code, math.nan)
        result[f"raw_score_{code}"] = raw.get(code, math.nan)
        result[f"r2_{code}"] = quality.get(code, math.nan)
    return result


def build_curves(
    prices: pd.DataFrame, config: RunConfig, *, opens: pd.DataFrame,
    price_ffill_flags: pd.DataFrame | None = None,
) -> list[pd.DataFrame]:
    """Close signals are pending until the next observed exchange open."""
    fee = config.one_way_cost
    if not 0 <= fee < 0.5 or config.max_lev != 1 or config.target_vols:
        raise ValueError("Invalid full-investment next-open configuration")
    dates = prices.index
    if (not isinstance(dates, pd.DatetimeIndex) or dates.empty or dates.hasnans
            or not dates.is_unique or not dates.is_monotonic_increasing
            or dates.tz is not None or not dates.equals(dates.normalize())
            or not opens.index.equals(dates)):
        raise ValueError("Open and close require identical ordered daily dates")
    flags = _validate_price_ffill_flags(prices, price_ffill_flags)
    for frame in (prices, opens):
        if frame.columns.has_duplicates or set(frame.columns) != set(ASSETS):
            raise ValueError("Expected the exact V1.4 ETF pool")
        if ((frame <= 0) | (frame.notna() & ~np.isfinite(frame))).any().any():
            raise ValueError("Prices must be finite and positive")
    if (not prices.notna().equals(prices.ffill().notna())
            or not opens[list(ASSETS)].notna().equals(prices[list(ASSETS)].notna() & ~flags)):
        raise ValueError("Missing or unmatched opening price, or unmarked close gap")
    if (flags & (prices.isna() | prices.ne(prices.shift()))).any().any():
        raise ValueError("Forward-filled marks must match the previous close")

    rows = []
    holding = pending = "CASH"
    nav = 1.0
    for i, day in enumerate(dates):
        old = holding
        blocked = sorted(c for c in {old, pending} - {"CASH"} if old != pending and flags.at[day, c])
        if not blocked:
            holding = pending
        sell = float(old != holding and old != "CASH")
        buy = float(old != holding and holding != "CASH")
        cost = fee * (sell + buy)
        # When a held ETF has no bar the prior mark carries; it cannot be sold.
        overnight = intraday = 1.0
        if old != "CASH" and not flags.at[day, old]:
            overnight = opens.at[day, old] / prices.at[dates[i-1], old]
        if holding != "CASH" and not flags.at[day, holding]:
            intraday = prices.at[day, holding] / opens.at[day, holding]
        growth = overnight * (1.0 - cost) * intraday
        nav *= growth
        if not math.isfinite(nav) or nav <= 0:
            raise ValueError(f"Invalid NAV on {day.date()}")
        signal = _scores_at_close(prices, i)
        rows.append({
            "date": day, "version": VERSION, "scenario": V14_SCENARIO,
            "signal_date": dates[i-1].date().isoformat() if i else "",
            "open_target": pending, "position_before": old, "position": holding,
            "blocked_assets": ",".join(blocked),
            "sell_open": opens.at[day, old] if sell else math.nan,
            "buy_open": opens.at[day, holding] if buy else math.nan,
            "fraction_before": float(old != "CASH"), "holding_fraction": float(holding != "CASH"),
            "exposure_effective": float(holding != "CASH"), "weight": 1.0, "overheat_on": False,
            "buy_delta": buy, "sell_delta": sell, "turnover": sell + buy, "cost": cost,
            "overnight_return": overnight - 1, "intraday_return": intraday - 1,
            "gross_return": overnight * intraday - 1, "return_net": growth - 1,
            "return": growth - 1, "nav": nav, **signal,
        })
        pending = signal["next_target"]
    return [pd.DataFrame(rows).set_index("date")]


def _preview(prices: pd.DataFrame, now: datetime) -> dict:
    today = pd.Timestamp(now.date())
    quotes = load_live_quotes(list(ASSETS), now=now, reference_prices=prices, expected_quote_date=today)
    # A cold history fetch can take longer than the future-quote tolerance.
    # Check staleness at receipt, not against the start of the daily backtest.
    now = _now_bj()
    if now.date() != today.date() or now.time() >= CONFIRMED_CLOSE_CUTOFF:
        raise IncompleteLiveSnapshot("已跨过确认时点，请刷新收盘结果")
    preview, metadata = _apply_live_quotes_to_prices(prices, quotes, now=now)
    times = [_parse_quote_time(metadata[c]["quote_time"]) for c in ASSETS]
    if (any(t is None or t.date() != now.date() for t in times)
            or max(times) - min(times) > LIVE_QUOTE_MAX_SKEW
            or max(times) > pd.Timestamp(now) + LIVE_QUOTE_FUTURE_TOLERANCE
            or pd.Timestamp(now) - min(times) > LIVE_QUOTE_MAX_AGE):
        raise IncompleteLiveSnapshot("盘中报价过期或不同步")
    return {"as_of": min(times), "sources": sorted({m["quote_source"] for m in metadata.values()}),
            **{f"signal_price_{c}": preview.at[today, c] for c in ASSETS},
            **_scores_at_close(preview, len(preview)-1)}


def _build_v14_daily(end_date=None, data_state="confirmed", now=None):
    ts = _as_bj_datetime(now)
    sessions = _status_calendar_sessions(ts)
    if not sessions["calendar_available"]:
        raise RuntimeError(_calendar_failure_reason() or "交易日历不可用")
    confirmed = sessions["expected_confirmed_session"]
    if end_date is not None and pd.Timestamp(end_date).normalize() < confirmed:
        end = pd.Timestamp(end_date).normalize()
        prior = _expected_cn_trading_days(end - pd.Timedelta(days=30), end)
        if prior is None or prior.empty:
            raise ValueError("历史截止日无法核实")
        confirmed = prior[-1]
    config = _build_config(confirmed)
    raw, opens, sources = load_bars(config)
    prices, last, last_by_asset = align_prices_to_common_valid_date(raw, list(ASSETS))
    if last != confirmed or any(last_by_asset[c] != last for c in ASSETS):
        raise RuntimeError(f"四只 ETF 尚未齐备至 {confirmed.date()}，暂停生成新信号")
    flags = _price_forward_fill_flags(raw, prices, list(ASSETS))
    # Also protect replays and cache reads which bypass per-provider selection.
    for code in ASSETS:
        _reject_unverified_gaps(code, flags.index[flags[code]])
    daily = build_curves(prices, config, opens=opens, price_ffill_flags=flags)[0].reset_index()
    daily = _attach_signal_prices(daily, prices)
    daily = _attach_price_fill_metadata(daily, flags)
    daily = _attach_confirmed_final_close_metadata(daily, last_by_asset=last_by_asset, now=ts)
    daily = _normalize_daily(daily)
    validated = sources.attrs.pop("bars_to_save", None)
    if validated and confirmed == sessions["expected_confirmed_session"]:
        _save_bars(validated, sources)
    note = _source_summary_text(sources)
    # A real-time estimate never creates a daily row, fill, trade, fee or NAV.
    if data_state == "live" and sessions["expected_today_session"] and ts.time() < CONFIRMED_CLOSE_CUTOFF:
        if confirmed != sessions["expected_confirmed_session"]:
            raise ValueError("盘中预览需要最近确认交易日")
        try:
            daily.attrs["preview"] = _preview(prices, ts)
        except Exception as exc:
            note += f"。盘中快照不可用，显示已确认日线（{str(exc)[:100]}）"
    return daily, note


_DAILY_CACHE: dict[str, tuple[datetime, pd.DataFrame, str]] = {}
_DAILY_CACHE_LOCK = RLock()


def _daily_cache_key(date_key: str, data_state: str) -> str:
    return f"{date_key}:{data_state}"


def _clear_daily_cache() -> None:
    with _DAILY_CACHE_LOCK:
        _DAILY_CACHE.clear()


def _crossed_close_boundary(cached_at: datetime, now: datetime) -> bool:
    return (
        cached_at.date() == now.date()
        and cached_at.time() < CONFIRMED_CLOSE_CUTOFF
        and now.time() >= CONFIRMED_CLOSE_CUTOFF
    )


def _with_cache_metadata(daily: pd.DataFrame, cached_at: datetime) -> pd.DataFrame:
    out = daily.copy()
    latest_text = ""
    bar_state = "unknown"
    if "date" in out.columns and not out.empty:
        parsed_dates = pd.to_datetime(out["date"], errors="coerce")
        latest = parsed_dates.max()
        if pd.notna(latest):
            latest_idx = parsed_dates.idxmax()
            latest_row = out.loc[latest_idx]
            latest_ts = pd.Timestamp(latest).normalize()
            latest_text = latest_ts.date().isoformat()
            bar_state = "intraday" if _row_uses_unconfirmed_bar(latest_row, cached_at) else "confirmed"
    out["cached_as_of_bj"] = cached_at.strftime("%Y-%m-%d %H:%M:%S")
    out["cached_latest_bar_date"] = latest_text
    out["cached_bar_state"] = bar_state
    return out


def _cached_daily(date_key: str, data_state: str = "confirmed") -> tuple[pd.DataFrame, str]:
    with _DAILY_CACHE_LOCK:
        key = _daily_cache_key(date_key, data_state)
        now = _now_bj()
        cached = _DAILY_CACHE.get(key)
        if cached is not None:
            cached_at, daily, source_name = cached
            if timedelta(0) <= now - cached_at <= DAILY_CACHE_TTL and not _crossed_close_boundary(cached_at, now):
                return daily, source_name
        daily, source_name = _build_v14_daily(pd.Timestamp(date_key), data_state, now)
        daily = _with_cache_metadata(daily, now)
        _DAILY_CACHE[key] = (now, daily, source_name)
        return daily, source_name


_cached_daily.cache_clear = _clear_daily_cache  # type: ignore[attr-defined]


def _refresh_failed_cache_note(source_name: str, cached_at: datetime, exc: Exception) -> str:
    return (
        f"{source_name}; refresh failed, reused cached daily as of "
        f"{cached_at.strftime('%Y-%m-%d %H:%M:%S')}: {str(exc)[:120]}"
    )


_PERFORMANCE_RESPONSE_RENDERED_VAR: ContextVar[bool] = ContextVar(
    "_PERFORMANCE_RESPONSE_RENDERED",
    default=False,
)


def _set_performance_response_rendered(rendered: bool):
    return _PERFORMANCE_RESPONSE_RENDERED_VAR.set(rendered)


def _performance_response_rendered() -> bool:
    return _PERFORMANCE_RESPONSE_RENDERED_VAR.get()


def _now_bj() -> datetime:
    return datetime.now(CN_TZ)


def _normalize_query_date(value: object) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    if ts.tzinfo is not None:
        ts = ts.tz_convert(CN_TZ).tz_localize(None)
    return ts.normalize()


def _bj_today_naive() -> pd.Timestamp:
    return pd.Timestamp(_now_bj().date())


def _as_bj_datetime(now: datetime | None = None) -> datetime:
    if now is None:
        return _now_bj()
    if now.tzinfo is None:
        return now.replace(tzinfo=CN_TZ)
    return now.astimezone(CN_TZ)


def _row_float_value(row: pd.Series, key: str, default: float = 0.0) -> float:
    try:
        value = float(row.get(key, default))
    except Exception:
        return default
    return value if math.isfinite(value) else default


def _row_bool_value(row: pd.Series, key: str, default: bool = False) -> bool:
    return _explicit_bool_value(row.get(key, default), default)


def _parse_quote_time(value: object) -> pd.Timestamp | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    try:
        ts = pd.Timestamp(value)
    except Exception:
        return None
    try:
        if pd.isna(ts):
            return None
    except (TypeError, ValueError):
        pass
    if ts.tzinfo is None:
        ts = ts.tz_localize(CN_TZ)
    else:
        ts = ts.tz_convert(CN_TZ)
    return ts


def _format_quote_time(ts: pd.Timestamp | None) -> str | None:
    if ts is None:
        return None
    return ts.strftime("%Y-%m-%d %H:%M:%S%z")


def _prices_close(left: float, right: float, *, rel_tol: float = 1e-8, abs_tol: float = 1e-8) -> bool:
    return math.isclose(float(left), float(right), rel_tol=rel_tol, abs_tol=abs_tol)


def _row_verified_final_close(row: pd.Series, now: datetime | None = None) -> bool:
    ts = _as_bj_datetime(now)
    row_date = pd.Timestamp(row.get("date")).normalize()
    if row_date != pd.Timestamp(ts.date()).normalize():
        return False
    now_ts = pd.Timestamp(ts)
    for code in ASSETS:
        final_ts = _parse_quote_time(row.get(f"final_time_{code}", None))
        final_price = _row_float_value(row, f"final_price_{code}", math.nan)
        signal_price = _row_float_value(row, f"signal_price_{code}", math.nan)
        if not _row_bool_value(row, f"bar_final_{code}", False):
            return False
        if final_ts is None or final_ts.date() != row_date.date():
            return False
        if final_ts > now_ts or final_ts.time() < OFFICIAL_CLOSE_TIME:
            return False
        if not (math.isfinite(final_price) and math.isfinite(signal_price)):
            return False
        if not _prices_close(final_price, signal_price):
            return False
    return True


def _row_uses_unconfirmed_bar(row: pd.Series, now: datetime | None = None) -> bool:
    ts = _as_bj_datetime(now)
    row_date = pd.Timestamp(row.get("date")).normalize()
    today = pd.Timestamp(ts.date()).normalize()
    return bool(row_date >= today and not _row_verified_final_close(row, ts))


def _fallback_previous_business_day(day: pd.Timestamp) -> pd.Timestamp:
    prev = pd.Timestamp(day).normalize() - pd.Timedelta(days=1)
    while prev.weekday() >= 5:
        prev -= pd.Timedelta(days=1)
    return prev.normalize()


def _status_calendar_sessions(ts: datetime, latest_market_date: pd.Timestamp | None = None) -> dict[str, object]:
    today = pd.Timestamp(ts.date()).normalize()
    required_start = today - pd.Timedelta(days=30)
    latest_market = None
    if latest_market_date is not None:
        latest_market = pd.Timestamp(latest_market_date).normalize()
        required_start = min(required_start, latest_market)
    required_end = today
    if latest_market is not None:
        required_end = max(required_end, latest_market)
    official = _load_official_cn_trading_calendar_2026(required_start, required_end)
    if official is not None:
        calendar = official[0][(official[0] >= required_start) & (official[0] <= required_end)]
    else:
        calendar = _expected_cn_trading_days(required_start, required_end)
    if calendar is None or not len(calendar) or pd.Timestamp(calendar.max()).normalize() < required_end:
        # A recent-status query may span December/January. Limit the independent
        # reference to its published coverage and retain earlier known sessions.
        official_start = max(required_start, OFFICIAL_CN_CALENDAR_2026_START)
        official_calendar = (
            _load_official_cn_trading_calendar_2026(official_start, required_end)
            if official_start <= required_end else None
        )
        if official_calendar is not None:
            _set_calendar_failure("")
            prior = pd.DatetimeIndex([]) if calendar is None else calendar[calendar < official_start]
            calendar = pd.DatetimeIndex(prior).union(pd.DatetimeIndex(
                official_calendar[0][
                    (official_calendar[0] >= official_start)
                    & (official_calendar[0] <= required_end)
                ]
            )).sort_values()
        elif calendar is not None and len(calendar):
            # A requested range is not proof that an absent last bar is a holiday.
            # A fully observed Friday suffices for a weekend; otherwise require
            # actual calendar coverage beyond the query boundary.
            known_weekend = (
                required_end.weekday() >= 5
                and pd.Timestamp(calendar.max()) == _fallback_previous_business_day(required_end)
            )
            with _CN_TRADING_DAY_CACHE_LOCK:
                known_coverage = (
                    _CN_TRADING_DAY_CACHE is not None
                    and len(_CN_TRADING_DAY_CACHE) > 0
                    and pd.Timestamp(_CN_TRADING_DAY_CACHE.max()).normalize() >= required_end
                )
            if not known_weekend and not known_coverage:
                _set_calendar_failure("交易日历覆盖不足，无法独立确认最近交易日，禁止生成实盘动作")
                calendar = None
    if calendar is not None and len(calendar):
        sessions = pd.DatetimeIndex(calendar).normalize().unique().sort_values()
        if latest_market is not None and latest_market not in set(sessions):
            _set_calendar_failure(
                "行情最新日期不在交易日历，禁止生成可执行信号："
                f"行情最新日期 {latest_market.date().isoformat()}"
            )
            return {
                "calendar_available": False,
                "expected_today_session": False,
                "expected_live_session": latest_market,
                "expected_confirmed_session": latest_market,
            }
        sessions = pd.DatetimeIndex(sessions[sessions <= today])
        if len(sessions):
            latest_session = pd.Timestamp(sessions.max()).normalize()
            if latest_market is not None and latest_market > latest_session:
                _set_calendar_failure(
                    "交易日历落后于行情数据，禁止生成可执行信号："
                    f"交易日历最后交易日 {latest_session.date().isoformat()}，"
                    f"行情最新日期 {latest_market.date().isoformat()}"
                )
                return {
                    "calendar_available": False,
                    "expected_today_session": False,
                    "expected_live_session": latest_session,
                    "expected_confirmed_session": latest_session,
                }
            today_is_session = latest_session == today
            prior_sessions = pd.DatetimeIndex(sessions[sessions < today])
            previous_session = (
                pd.Timestamp(prior_sessions.max()).normalize()
                if len(prior_sessions)
                else latest_session
            )
            expected_confirmed = today if today_is_session and ts.time() >= CONFIRMED_CLOSE_CUTOFF else previous_session
            if not today_is_session:
                expected_confirmed = latest_session
            return {
                "calendar_available": True,
                "expected_today_session": today_is_session,
                "expected_live_session": today if today_is_session else latest_session,
                "expected_confirmed_session": expected_confirmed,
            }
    previous_business_day = _fallback_previous_business_day(today)
    if ts.weekday() < 5:
        expected_confirmed = today if ts.time() >= CONFIRMED_CLOSE_CUTOFF else previous_business_day
        return {
            "calendar_available": False,
            "expected_today_session": True,
            "expected_live_session": today,
            "expected_confirmed_session": expected_confirmed,
        }
    return {
        "calendar_available": False,
        "expected_today_session": False,
        "expected_live_session": previous_business_day,
        "expected_confirmed_session": previous_business_day,
    }


def _cap_row_date_text(value: object, latest_confirmed: pd.Timestamp) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = pd.Timestamp(text).normalize()
    except Exception:
        return text
    if parsed > latest_confirmed:
        return latest_confirmed.date().isoformat()
    return parsed.date().isoformat()


def prepare_daily_for_signal(
    daily: pd.DataFrame,
    live: bool,
    now: datetime | None = None,
) -> pd.DataFrame:
    ordered = _validated_daily_frame(daily)
    original_rows = len(ordered)
    if not live:
        while not ordered.empty and _row_uses_unconfirmed_bar(ordered.iloc[-1], now):
            ordered = ordered.iloc[:-1].copy()
    if ordered.empty:
        raise poe.BotError("没有可用的已确认日线信号。")
    if len(ordered) != original_rows:
        latest_confirmed = pd.Timestamp(ordered["date"].iloc[-1]).normalize()
        if "common_last_date" in ordered.columns:
            ordered["common_last_date"] = latest_confirmed.date().isoformat()
        for code in ASSETS:
            col = f"last_date_{code}"
            if col in ordered.columns:
                ordered[col] = ordered[col].map(lambda value: _cap_row_date_text(value, latest_confirmed))
    return ordered


def prepare_daily_for_performance(
    daily: pd.DataFrame,
    now: datetime | None = None,
) -> pd.DataFrame:
    return prepare_daily_for_signal(daily, live=False, now=now)


def _get_daily_for_today(force_refresh: bool = False, data_state: str = "confirmed") -> tuple[pd.DataFrame, str]:
    date_key = _now_bj().date().isoformat()
    key = _daily_cache_key(date_key, data_state)
    if force_refresh:
        now = _now_bj()
        try:
            daily, source_name = _build_v14_daily(pd.Timestamp(date_key), data_state, now)
            daily = _with_cache_metadata(daily, now)
            with _DAILY_CACHE_LOCK:
                cached = _DAILY_CACHE.get(key)
                if cached is None or cached[0] <= now:
                    _DAILY_CACHE[key] = (now, daily, source_name)
        except Exception as exc:
            with _DAILY_CACHE_LOCK:
                cached = _DAILY_CACHE.get(key)
            if cached is None:
                raise
            cached_at, daily, source_name = cached
            if _crossed_close_boundary(cached_at, now):
                raise
            if data_state == "live":
                cache_age = now - cached_at
                if cache_age < timedelta(0) or cache_age > LIVE_CACHE_STALE_IF_ERROR_MAX_AGE:
                    raise
            source_name = _refresh_failed_cache_note(source_name, cached_at, exc)
    else:
        daily, source_name = _cached_daily(date_key, data_state=data_state)
    return daily.copy(), source_name


# ════════════════════════════════════════════════════════════════
#  Formatting utilities
# ════════════════════════════════════════════════════════════════

def _float(value, default: float = math.nan) -> float:
    try:
        if value is None or value == "":
            return default
        result = float(value)
        return result if math.isfinite(result) else default
    except Exception:
        return default


def _fmt_pct(value: float, digits: int = 2) -> str:
    return "\u2014" if pd.isna(value) else f"{value * 100:.{digits}f}%"


def _fmt_num(value: float, digits: int = 2) -> str:
    return "\u2014" if pd.isna(value) else f"{value:.{digits}f}"


def _asset_name(code: str) -> str:
    code = str(code)
    label = ASSET_NAMES.get(code) or ASSETS.get(code)
    return f"{label}({code})" if label and code != "CASH" else label or code


# ════════════════════════════════════════════════════════════════
#  Signal / performance extraction
# ════════════════════════════════════════════════════════════════

def _daily_returns_for_window(sub: pd.DataFrame, *, rebase_first: bool = True) -> pd.Series:
    if "return" in sub.columns:
        ret = pd.to_numeric(sub["return"], errors="coerce")
        if ret.isna().any():
            missing_dates = ", ".join(
                pd.Timestamp(value).date().isoformat()
                for value in sub.loc[ret.isna(), "date"].iloc[:6]
            )
            raise poe.BotError(
                f"missing return inside performance window: {missing_dates}; return must be finite"
            )
        finite = np.isfinite(ret.to_numpy(dtype=float))
        if not finite.all():
            bad_dates = ", ".join(
                pd.Timestamp(value).date().isoformat()
                for value in sub.loc[~finite, "date"].iloc[:6]
            )
            raise poe.BotError(f"return must be finite inside performance window: {bad_dates}")
        bankrupt = ret <= -1.0
        if bankrupt.any():
            bad_dates = ", ".join(
                pd.Timestamp(value).date().isoformat()
                for value in sub.loc[bankrupt, "date"].iloc[:6]
            )
            raise poe.BotError(f"return must be greater than -1 inside performance window: {bad_dates}")
        out = pd.Series(ret.to_numpy(dtype=float), index=sub.index, dtype=float)
        if rebase_first and not out.empty:
            out.iloc[0] = 0.0
        return out
    nav = pd.to_numeric(sub["nav"], errors="coerce").astype(float)
    if nav.isna().any():
        missing_dates = ", ".join(
            pd.Timestamp(value).date().isoformat()
            for value in sub.loc[nav.isna(), "date"].iloc[:6]
        )
        raise poe.BotError(
            f"missing nav inside performance window: {missing_dates}; nav must be finite"
        )
    finite = np.isfinite(nav.to_numpy(dtype=float))
    if not finite.all():
        bad_dates = ", ".join(
            pd.Timestamp(value).date().isoformat()
            for value in sub.loc[~finite, "date"].iloc[:6]
        )
        raise poe.BotError(f"nav must be finite inside performance window: {bad_dates}")
    nonpositive = nav <= 0.0
    if nonpositive.any():
        bad_dates = ", ".join(
            pd.Timestamp(value).date().isoformat()
            for value in sub.loc[nonpositive, "date"].iloc[:6]
        )
        raise poe.BotError(f"nav must be positive inside performance window: {bad_dates}")
    return nav.pct_change(fill_method=None).fillna(0.0)


def _wealth_from_returns(ret: pd.Series) -> pd.Series:
    values = ret.astype(float)
    if not np.isfinite(values.to_numpy(dtype=float)).all() or (values <= -1.0).any():
        raise poe.BotError("return must be finite and greater than -1")
    wealth = (1.0 + values).cumprod()
    if not np.isfinite(wealth.to_numpy(dtype=float)).all() or (wealth <= 0.0).any():
        raise poe.BotError("wealth must remain finite and positive")
    return wealth


def _drawdown_from_wealth(wealth: pd.Series) -> pd.Series:
    wealth = wealth.astype(float)
    peak = wealth.cummax()
    return wealth / peak - 1.0


def calc_performance(daily: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> dict[str, object]:
    daily = _validated_daily_frame(daily)
    start = pd.Timestamp(start).normalize()
    end = pd.Timestamp(end).normalize()
    sub = daily[(daily["date"] >= start) & (daily["date"] <= end)].copy()
    if sub.empty:
        raise poe.BotError(f"在 {start.date()} 到 {end.date()} 期间没有 v1.4 数据。")
    if len(sub) < 2:
        raise poe.BotError("绩效窗口至少需要两个已形成净值的交易日。")
    ret = _daily_returns_for_window(sub)
    wealth = _wealth_from_returns(ret)
    # The first NAV is the window's already-formed base, not a return observation.
    change_returns = ret.iloc[1:]
    years = len(change_returns) / TRADING_DAYS
    std = change_returns.std(ddof=0)
    drawdown = _drawdown_from_wealth(wealth)
    exposure_col = "exposure_effective" if "exposure_effective" in sub.columns else "final_exposure_after_overheat"
    final_exposure = sub[exposure_col].astype(float).fillna(0.0)
    overheat_col = "overheat_on_effective" if "overheat_on_effective" in sub.columns else "overheat_on"
    return {
        "start": pd.Timestamp(sub["date"].iloc[0]).date().isoformat(),
        "end": pd.Timestamp(sub["date"].iloc[-1]).date().isoformat(),
        "rows": int(len(sub)),
        "total": float(wealth.iloc[-1] - 1.0),
        "annual": float(wealth.iloc[-1] ** (1.0 / years) - 1.0),
        "maxdd": float(drawdown.min()),
        "vol": float(std * math.sqrt(TRADING_DAYS)),
        "sharpe": float(change_returns.mean() / std * math.sqrt(TRADING_DAYS)) if std > 0 else math.nan,
        "trades": int((sub["turnover"].astype(float) > 1e-12).sum()),
        "avg_scale": float(sub["weight"].astype(float).mean()),
        "avg_final_exposure": float(final_exposure.mean()),
        "cash_days": int((sub["position"].astype(str) == "CASH").sum()),
        "zero_exposure_days": int((final_exposure <= 1e-12).sum()),
        "overheat_days": int(sub[overheat_col].astype(str).str.lower().eq("true").sum()),
    }


def calc_yearly_performance(daily: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> list[dict[str, object]]:
    start = pd.Timestamp(start).normalize()
    end = pd.Timestamp(end).normalize()
    df = _validated_daily_frame(daily)
    # Calendar-year returns include the first session's move from the prior close.
    df["_report_return"] = _daily_returns_for_window(df, rebase_first=False).to_numpy(dtype=float)
    sub = df[(df["date"] >= start) & (df["date"] <= end)].copy()
    if sub.empty:
        return []
    rows: list[dict[str, object]] = []
    for year, part in sub.groupby(sub["date"].dt.year):
        if part.empty:
            continue
        ret = part["_report_return"].astype(float)
        wealth = _wealth_from_returns(ret)
        std = ret.std(ddof=0)
        dd = wealth / wealth.cummax().clip(lower=1.0) - 1.0
        trades = int((part["turnover"].astype(float) > 1e-12).sum()) if "turnover" in part.columns else 0
        exposure_col = "exposure_effective" if "exposure_effective" in part.columns else "final_exposure_after_overheat"
        avg_exposure = float(part[exposure_col].astype(float).fillna(0.0).mean()) if exposure_col in part.columns else math.nan
        rows.append(
            {
                "year": int(year),
                "start": pd.Timestamp(part["date"].iloc[0]).date().isoformat(),
                "end": pd.Timestamp(part["date"].iloc[-1]).date().isoformat(),
                "rows": int(len(part)),
                "return": float(wealth.iloc[-1] - 1.0),
                "maxdd": float(dd.min()),
                "vol": float(std * math.sqrt(TRADING_DAYS)),
                "trades": trades,
                "avg_exposure": avg_exposure,
            }
        )
    return rows


def format_yearly_performance_table(rows: list[dict[str, object]]) -> str:
    if not rows:
        return ""
    lines = [
        "### 年度收益",
        "",
        "| 年份 | 实际区间 | 天数 | 收益 | 最大回撤 | 波动率 | 交易数 | 平均敞口 |",
        "|:-:|:-|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        lines.append(
            f"| {row['year']} | {row['start']}~{row['end']} | {row['rows']} | "
            f"{_fmt_pct(row['return'])} | {_fmt_pct(row['maxdd'])} | "
            f"{_fmt_pct(row['vol'])} | {row['trades']} | {_fmt_pct(row['avg_exposure'])} |"
        )
    return "\n".join(lines) + "\n"


# ════════════════════════════════════════════════════════════════
#  Chinese date range parsing
# ════════════════════════════════════════════════════════════════

def _parse_cn_num(raw):
    text = str(raw).strip()
    if text in {"半", "0.5"}:
        return 0.5
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        val = float(text)
        return int(val) if val.is_integer() else val
    mapping = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    if text in mapping:
        return mapping[text]
    if "十" in text:
        left, right = text.split("十", 1)
        tens = mapping.get(left, 1) if left else 1
        ones = mapping.get(right, 0) if right else 0
        return tens * 10 + ones
    return None


def _checked_timestamp(year: int, month: int, day: int, raw: str) -> pd.Timestamp:
    if month < 1 or month > 12:
        raise ValueError(f"非法日期: {raw}")
    try:
        return pd.Timestamp(year=int(year), month=int(month), day=int(day))
    except ValueError as exc:
        raise ValueError(f"非法日期: {raw}") from exc


def _month_start(year: int, month: int, raw: str) -> pd.Timestamp:
    return _checked_timestamp(year, month, 1, raw)


def _month_end(year: int, month: int, raw: str) -> pd.Timestamp:
    return _month_start(year, month, raw) + pd.offsets.MonthEnd(0)


def _reject_invalid_explicit_date(text: str) -> None:
    raw_text = str(text or "")
    for match in re.finditer(r"(?<!\d)(\d{4})[-年/.](\d{1,2})[-月/.](\d{1,2})\s*[日号]?", raw_text):
        _checked_timestamp(int(match.group(1)), int(match.group(2)), int(match.group(3)), match.group(0))
    for match in re.finditer(r"(?<!\d)(\d{4})[-年/.](\d{1,2})(?:\s*月?份?)?(?!\d)", raw_text):
        month = int(match.group(2))
        if month < 1 or month > 12:
            raise ValueError(f"非法日期: {match.group(0)}")


def parse_date_range(text, now=None):
    _reject_invalid_explicit_date(str(text or ""))
    now = _bj_today_naive() if now is None else _normalize_query_date(now)
    day_suffix = r"[日号]?"

    def _explicit_range(start: pd.Timestamp, end: pd.Timestamp) -> tuple[pd.Timestamp, pd.Timestamp]:
        if end < start:
            raise ValueError("结束日期不能早于开始日期")
        return start, end

    def _build_explicit_year_date_range(m):
        start = _checked_timestamp(int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(0))
        end = _checked_timestamp(int(m.group(4)), int(m.group(5)), int(m.group(6)), m.group(0))
        return _explicit_range(start, end)

    def _build_year_to_month_day(m):
        year = int(m.group(1))
        start = _checked_timestamp(year, int(m.group(2)), int(m.group(3)), m.group(0))
        end = _checked_timestamp(year, int(m.group(4)), int(m.group(5)), m.group(0))
        if end < start:
            end = _checked_timestamp(year + 1, int(m.group(4)), int(m.group(5)), m.group(0))
        return start, end

    # YYYY-MM-DD ~ YYYY-MM-DD
    patterns = [
        (
            r"(\d{4})[-年/.](\d{1,2})[-月/.](\d{1,2})\s*"
            + day_suffix + r"\s*[到至—\-~]+\s*(\d{4})[-年/.](\d{1,2})[-月/.](\d{1,2})\s*" + day_suffix,
            _build_explicit_year_date_range,
        ),
        (
            r"(\d{4})[-年/.](\d{1,2})[-月/.](\d{1,2})\s*"
            + day_suffix + r"\s*[到至—\-~]+\s*(\d{1,2})[-月/.](\d{1,2})\s*" + day_suffix,
            _build_year_to_month_day,
        ),
    ]
    for pattern, build in patterns:
        match = re.search(pattern, text)
        if match:
            return build(match)

    # MM-DD ~ MM-DD
    match = re.search(
        r"(\d{1,2})[-月/.](\d{1,2})\s*" + day_suffix + r"\s*[到至—\-~]+\s*(\d{1,2})[-月/.](\d{1,2})\s*" + day_suffix,
        text,
    )
    if match:
        year = now.year
        start = _checked_timestamp(year, int(match.group(1)), int(match.group(2)), match.group(0))
        end = _checked_timestamp(year, int(match.group(3)), int(match.group(4)), match.group(0))
        if start > end:
            start = _checked_timestamp(year - 1, int(match.group(1)), int(match.group(2)), match.group(0))
            end = _checked_timestamp(year, int(match.group(3)), int(match.group(4)), match.group(0))
        return start, end

    # YYYY-MM-DD至今
    match = re.search(r"(\d{4})[-年/.](\d{1,2})[-月/.](\d{1,2})\s*" + day_suffix + r"\s*至今", text)
    if match:
        return _checked_timestamp(int(match.group(1)), int(match.group(2)), int(match.group(3)), match.group(0)), now
    # Standalone YYYY-MM-DD
    match = re.search(
        r"(?<!\d)(\d{4})[-年/.](\d{1,2})[-月/.](\d{1,2})\s*" + day_suffix,
        text,
    )
    if match:
        day = _checked_timestamp(
            int(match.group(1)), int(match.group(2)), int(match.group(3)), match.group(0)
        )
        return day, day
    # MM-DD至今
    match = re.search(r"(?<![\d年/.-])(\d{1,2})[-月/.](\d{1,2})\s*" + day_suffix + r"\s*至今", text)
    if match:
        start = _checked_timestamp(now.year, int(match.group(1)), int(match.group(2)), match.group(0))
        if start > now:
            start = _checked_timestamp(now.year - 1, int(match.group(1)), int(match.group(2)), match.group(0))
        return start, now
    # YYYY-MM至今
    match = re.search(r"(\d{4})[-年/.]?(\d{1,2})[-月]?\s*至今", text)
    if match:
        return _month_start(int(match.group(1)), int(match.group(2)), match.group(0)), now
    # YYYY至今
    match = re.search(r"(\d{4})\s*年?\s*至今", text)
    if match:
        return pd.Timestamp(f"{match.group(1)}-01-01"), now

    # YYYY-MM ~ YYYY-MM
    match = re.search(r"(\d{4})[-年/.](\d{1,2})[-月]?\s*[到至—\-~]+\s*(\d{4})[-年/.](\d{1,2})", text)
    if match:
        start = _month_start(int(match.group(1)), int(match.group(2)), match.group(0))
        end = _month_end(int(match.group(3)), int(match.group(4)), match.group(0))
        return _explicit_range(start, end)
    # YYYY-MM ~ MM (same year)
    match = re.search(r"(\d{4})[-年/.](\d{1,2})[-月]?\s*[到至—\-~]+\s*(\d{1,2})", text)
    if match:
        year = int(match.group(1))
        start_month = int(match.group(2))
        end_month = int(match.group(3))
        start = _month_start(year, start_month, match.group(0))
        end_year = year + 1 if end_month < start_month else year
        end = _month_end(end_year, end_month, match.group(0))
        return start, end
    # YYYYMM ~ YYYYMM
    match = re.search(r"(\d{4})(\d{2})\s*[-到至~]+\s*(\d{4})(\d{2})", text)
    if match:
        start = _month_start(int(match.group(1)), int(match.group(2)), match.group(0))
        end = _month_end(int(match.group(3)), int(match.group(4)), match.group(0))
        return _explicit_range(start, end)
    # YYYY ~ YYYY
    match = re.search(r"(\d{4})\s*年?\s*[到至—\-~]+\s*(\d{4})\s*年?", text)
    if match:
        start = pd.Timestamp(f"{match.group(1)}-01-01")
        end = pd.Timestamp(f"{match.group(2)}-12-31")
        return _explicit_range(start, end)

    # 最近/过去/近 N 年/月
    match = re.search(r"(?:最近|过去|近)\s*(\d+(?:\.\d+)?|[一二两三四五六七八九十半]+)\s*个?\s*年", text)
    if match:
        number = _parse_cn_num(match.group(1))
        if number is not None:
            return now - pd.DateOffset(months=int(number * 12)), now
    match = re.search(r"(?:最近|过去|近)\s*(\d+(?:\.\d+)?|[一二两三四五六七八九十半]+)\s*个?\s*月", text)
    if match:
        number = _parse_cn_num(match.group(1))
        if number is not None:
            return now - pd.DateOffset(months=max(1, int(number))), now

    # 今年 / 去年 / 前年
    if "今年" in text:
        return pd.Timestamp(f"{now.year}-01-01"), now
    if "去年" in text:
        year = now.year - 1
        return pd.Timestamp(f"{year}-01-01"), pd.Timestamp(f"{year}-12-31")
    if "前年" in text:
        year = now.year - 2
        return pd.Timestamp(f"{year}-01-01"), pd.Timestamp(f"{year}-12-31")

    # YYYY-MM (specific month)
    match = re.search(r"(\d{4})[-年/.](\d{1,2})\s*月?份?", text)
    if match:
        year = int(match.group(1))
        month = int(match.group(2))
        start = _month_start(year, month, match.group(0))
        return start, start + pd.offsets.MonthEnd(0)
    # YYYY年
    match = re.search(r"(\d{4})\s*年?\s*全?年?", text)
    if match:
        year = int(match.group(1))
        if 2000 <= year <= 2099:
            return pd.Timestamp(f"{year}-01-01"), pd.Timestamp(f"{year}-12-31")

    return None, None


def parse_all_date_ranges(text, now=None):
    parts = [
        subpart
        for part in re.split(r"以及|[、，,；;]\s*", text)
        for subpart in re.split(r"(?<=[年月日\d])\s*和\s*(?=[近最过今去前\d])", part)
    ]
    ranges: list[tuple[pd.Timestamp, pd.Timestamp]] = []
    seen: set[tuple] = set()
    for part in parts:
        start, end = parse_date_range(part.strip(), now=now)
        if start is None or end is None:
            continue
        key = (start.date(), end.date())
        if key not in seen:
            ranges.append((start, end))
            seen.add(key)
    if not ranges:
        start, end = parse_date_range(text, now=now)
        if start is not None and end is not None:
            ranges.append((start, end))
    ranges.sort(key=lambda item: (item[1] - item[0]).days)
    return ranges


# ════════════════════════════════════════════════════════════════
#  Query classification & performance range resolution
# ════════════════════════════════════════════════════════════════

def classify_query(text: str) -> str:
    query = str(text or "").strip()
    compact = re.sub(r"\s+", "", query)
    # Realtime signal/parameter requests intentionally take priority over chart words.
    if "实时信号" in compact or "信号实时" in compact:
        return "live_signal"
    if "实时参数" in compact or "参数实时" in compact:
        return "live_params"
    if re.search(r"交易记录|调仓记录|成交记录|换仓记录", query):
        return "performance"
    if re.search(r"净值曲线|收益曲线|走势", query):
        return "performance"
    if re.search(r"表现|收益(?!曲线)|回撤|年化|夏普|回报|绩效", query):
        return "performance"
    if "参数" in query:
        return "params"
    if "信号" in query:
        return "signal"
    return "signal"


MANDATORY_PERFORMANCE_LABELS = {"full_sample", "10Y", "5Y", "3Y", "1Y"}
MANDATORY_WINDOW_TRADING_DAYS = {
    "10Y": 10 * TRADING_DAYS,
    "5Y": 5 * TRADING_DAYS,
    "3Y": 3 * TRADING_DAYS,
    "1Y": TRADING_DAYS,
}


def _validated_daily_dates(daily: pd.DataFrame) -> pd.DataFrame:
    if "date" not in daily.columns:
        raise poe.BotError("daily data is missing date column")
    out = daily.copy()
    parsed = pd.to_datetime(out["date"], errors="coerce")
    if parsed.isna().any():
        raise poe.BotError("daily data contains invalid date")
    normalized = parsed.dt.normalize()
    duplicates = normalized.duplicated(keep=False)
    if duplicates.any():
        sample = ", ".join(
            pd.Timestamp(value).date().isoformat()
            for value in normalized.loc[duplicates].drop_duplicates().iloc[:6]
        )
        raise poe.BotError(f"duplicate normalized date in daily data: {sample}")
    out["date"] = normalized
    return out.sort_values("date").reset_index(drop=True)


def _validated_daily_frame(daily: pd.DataFrame) -> pd.DataFrame:
    out = _validated_daily_dates(daily)
    for column in ("return", "nav", "wealth"):
        if column not in out.columns:
            continue
        values = pd.to_numeric(out[column], errors="coerce")
        finite = np.isfinite(values.to_numpy(dtype=float))
        if not finite.all():
            bad_dates = ", ".join(
                pd.Timestamp(value).date().isoformat()
                for value in out.loc[~finite, "date"].iloc[:6]
            )
            missing_prefix = f"missing {column} inside daily data; " if values.isna().any() else ""
            raise poe.BotError(
                f"{missing_prefix}{column} must be finite in daily data: {bad_dates}"
            )
        if column == "return":
            valid_domain = values > -1.0
            requirement = "greater than -1"
        else:
            valid_domain = values > 0.0
            requirement = "positive"
        if not valid_domain.all():
            bad_dates = ", ".join(
                pd.Timestamp(value).date().isoformat()
                for value in out.loc[~valid_domain, "date"].iloc[:6]
            )
            raise poe.BotError(f"{column} must be {requirement} in daily data: {bad_dates}")
        out[column] = values.astype(float)
    return out


def _default_performance_ranges(
    latest: pd.Timestamp,
    earliest: pd.Timestamp | None = None,
) -> list[tuple[str, pd.Timestamp, pd.Timestamp]]:
    ranges: list[tuple[str, pd.Timestamp, pd.Timestamp]] = []
    if earliest is not None:
        ranges.append(("full_sample", earliest, latest))
    ranges.extend(
        [
            ("10Y", latest - pd.DateOffset(years=10), latest),
            ("5Y", latest - pd.DateOffset(years=5), latest),
            ("3Y", latest - pd.DateOffset(years=3), latest),
            ("1Y", latest - pd.DateOffset(years=1), latest),
            ("from_2020", EVAL_START, latest),
        ]
    )
    return ranges


def resolve_performance_ranges(
    query: str,
    now=None,
    latest_date=None,
    earliest_date=None,
) -> list[tuple[str, pd.Timestamp, pd.Timestamp]]:
    now = _bj_today_naive() if now is None else _normalize_query_date(now)
    latest = now if latest_date is None else _normalize_query_date(latest_date)
    earliest = None if earliest_date is None else _normalize_query_date(earliest_date)
    parsed = parse_all_date_ranges(query, now=now)
    ranges: list[tuple[str, pd.Timestamp, pd.Timestamp]] = []
    if parsed:
        ranges.extend((f"{s.date()}~{e.date()}", s, e) for s, e in parsed)
    seen = {(label, pd.Timestamp(start).normalize(), pd.Timestamp(end).normalize()) for label, start, end in ranges}
    for item in _default_performance_ranges(latest, earliest):
        key = (item[0], pd.Timestamp(item[1]).normalize(), pd.Timestamp(item[2]).normalize())
        if key not in seen:
            ranges.append(item)
            seen.add(key)
    return ranges


def trading_day_window_start(index: pd.Index, end: pd.Timestamp, trading_days: int) -> pd.Timestamp:
    if isinstance(trading_days, (bool, np.bool_)) or int(trading_days) <= 0:
        raise ValueError("trading_days must be a positive integer")
    sessions = pd.DatetimeIndex(pd.to_datetime(index)).normalize().unique().sort_values()
    sessions = sessions[sessions <= pd.Timestamp(end).normalize()]
    if len(sessions) < int(trading_days):
        return pd.NaT
    return pd.Timestamp(sessions[-int(trading_days)])


def _default_performance_ranges_for_daily(
    daily: pd.DataFrame,
    latest: pd.Timestamp,
    earliest: pd.Timestamp,
) -> list[tuple[str, pd.Timestamp, pd.Timestamp]]:
    dates = pd.DatetimeIndex(_validated_daily_dates(daily)["date"])
    ranges: list[tuple[str, pd.Timestamp, pd.Timestamp]] = [
        ("full_sample", pd.Timestamp(earliest).normalize(), pd.Timestamp(latest).normalize())
    ]
    for label in ("10Y", "5Y", "3Y", "1Y"):
        start = trading_day_window_start(dates, latest, MANDATORY_WINDOW_TRADING_DAYS[label])
        ranges.append((label, start, pd.Timestamp(latest).normalize()))
    ranges.append(("from_2020", EVAL_START, pd.Timestamp(latest).normalize()))
    return ranges


def resolve_performance_ranges_for_daily(
    query: str,
    daily: pd.DataFrame,
    now=None,
    latest_date=None,
    earliest_date=None,
) -> list[tuple[str, pd.Timestamp, pd.Timestamp]]:
    validated = _validated_daily_dates(daily)
    now = _bj_today_naive() if now is None else _normalize_query_date(now)
    latest = (
        pd.Timestamp(validated["date"].iloc[-1]).normalize()
        if latest_date is None
        else _normalize_query_date(latest_date)
    )
    earliest = (
        pd.Timestamp(validated["date"].iloc[0]).normalize()
        if earliest_date is None
        else _normalize_query_date(earliest_date)
    )
    parsed = parse_all_date_ranges(query, now=now)
    ranges = [(f"{s.date()}~{e.date()}", s, e) for s, e in parsed]
    seen = {
        (label, pd.Timestamp(start).normalize(), pd.Timestamp(end).normalize())
        for label, start, end in ranges
    }
    for item in _default_performance_ranges_for_daily(validated, latest, earliest):
        start_key = pd.NaT if pd.isna(item[1]) else pd.Timestamp(item[1]).normalize()
        key = (item[0], start_key, pd.Timestamp(item[2]).normalize())
        if key not in seen:
            ranges.append(item)
            seen.add(key)
    return ranges


def _exception_na_reason(exc: Exception) -> str:
    reason = str(exc).strip() or exc.__class__.__name__
    return reason.replace("|", "/")[:120]


def _mandatory_window_na_reason(
    label: str,
    start: pd.Timestamp,
    earliest: pd.Timestamp,
    available_rows: int | None = None,
) -> str | None:
    required_rows = MANDATORY_WINDOW_TRADING_DAYS.get(label)
    if required_rows is not None and (
        pd.isna(start) or (available_rows is not None and available_rows < required_rows)
    ):
        actual = 0 if available_rows is None else int(available_rows)
        return f"insufficient history: {actual} unique trading days available; {required_rows} required"
    if label in {"10Y", "5Y", "3Y", "1Y"} and earliest > pd.Timestamp(start).normalize():
        return (
            f"insufficient history: first available {earliest.date().isoformat()} "
            f"after required {pd.Timestamp(start).date().isoformat()}"
        )
    return None

def _momentum_status(score: float, r2: float) -> str:
    if pd.isna(score) or pd.isna(r2):
        return "数据不足"
    if r2 < R2_THRESHOLD:
        return f"R²未过{R2_THRESHOLD:.2f}"
    if score <= SCORE_MIN:
        return f"Score≤{SCORE_MIN:g}"
    if score >= SCORE_MAX:
        return f"Score≥{SCORE_MAX:g}"
    return "入选"


def _next_session(day: pd.Timestamp) -> pd.Timestamp | None:
    end = day + pd.Timedelta(days=21)
    if OFFICIAL_CN_CALENDAR_2026_START <= day < OFFICIAL_CN_CALENDAR_2026_END:
        official = _load_official_cn_trading_calendar_2026(day, min(end, OFFICIAL_CN_CALENDAR_2026_END))
        after = official[0][official[0] > day]
        if len(after):
            return after[0]
    sessions = _expected_cn_trading_days(day, end)
    if sessions is not None and day in sessions:
        after = sessions[sessions > day]
        if len(after):
            return after[0]
    return None


def latest_signal(daily: pd.DataFrame, now=None) -> dict:
    ts = _as_bj_datetime(now)
    history = prepare_daily_for_signal(daily, live=False, now=ts)
    row = history.iloc[-1]
    date = pd.Timestamp(row.date)
    status = _status_calendar_sessions(ts, date)
    stale = (not status["calendar_available"] or date != status["expected_confirmed_session"]
             or any(_row_bool_value(row, f"price_ffill_{c}") for c in ASSETS))
    session = None if stale else _next_session(date)
    # Once the opening auction has passed, yesterday's plan is never rolled forward.
    pending = False
    if stale:
        state = "数据或日历待核实，仅展示历史，暂停新计划"
    elif session is None:
        state = "下一交易日尚未核实，暂停新计划"
    elif row.position == row.next_target:
        state = "维持原仓位，无需调仓"
    elif session.date() < ts.date() or (session.date() == ts.date() and ts.time() >= dt_time(9, 25)):
        state = "开盘集合竞价已结束，不追单。待收盘日线核对开盘成交"
    else:
        state = "待下一交易日开盘模拟调仓"
        pending = True
    return {**row.to_dict(), "execution_date": session, "status": state,
            "pending": pending,
            "drawdown": row.nav / history.nav.max() - 1, "executable": False}


def _ranking(data: dict) -> list[str]:
    lines = ["| ETF | 价格 | Score | R² | 筛选 |", "|:--|--:|--:|--:|:--|"]
    def sort_key(code):
        val = data[f"raw_score_{code}"]
        return val if math.isfinite(val) else -math.inf
    for c in sorted(ASSETS, key=sort_key, reverse=True):
        score, quality = data[f"raw_score_{c}"], data[f"r2_{c}"]
        label = "第一名" if c == data["next_target"] else _momentum_status(score, quality)
        lines.append(f"| {_asset_name(c)} | {_fmt_num(data[f'signal_price_{c}'], 3)} | "
                     f"{_fmt_num(score, 4)} | {_fmt_num(quality, 4)} | {label} |")
    return lines


def format_signal_report(daily, source_note="", live=False, now=None):
    ts = _as_bj_datetime(now)
    sig = latest_signal(daily, ts)
    session = sig["execution_date"]
    date = sig["date"].date()
    lines = [f"## SubD 四 ETF V1.4 · {date} 收盘确认", "",
             f"**{sig['status']}**", "",
             f"- 已确认模型持仓（截至 {date} 收盘）　{_asset_name(sig['position'])}",
             f"- 收盘选出目标　{_asset_name(sig['next_target'])}",
             f"- 对应开盘日　{session.date() if session is not None else '待核实'}",
             f"- 模型净值　{sig['nav']:.4f}　　距历史高点　{sig['drawdown']:.2%}"]
    if sig["blocked_assets"]:
        lines.append(f"- 当日开盘缺价，整笔调仓未执行　{sig['blocked_assets']}")
    elif sig["turnover"]:
        lines.append(f"- {sig['signal_date']} 信号于 {date} 开盘模拟成交　"
                     f"{_asset_name(sig['position_before'])} → {_asset_name(sig['position'])}，成本 {sig['cost']:.2%}")
    if sig["pending"]:
        lines.append(f"- 计划变化　{_asset_name(sig['position'])} → {_asset_name(sig['next_target'])}")
    lines += ["", "### 已确认的动量排名", "", *_ranking(sig)]
    preview = daily.attrs.get("preview") if live else None
    if preview and ts.time() < CONFIRMED_CLOSE_CUTOFF and session is not None and session.date() == ts.date():
        age = pd.Timestamp(ts) - preview["as_of"]
        if -LIVE_QUOTE_FUTURE_TOLERANCE <= age <= LIVE_QUOTE_MAX_AGE:
            lines += ["", f"### 盘中假设 · {preview['as_of']:%Y-%m-%d %H:%M:%S} 北京时间",
                      f"若按当前价格收盘，目标为 **{_asset_name(preview['next_target'])}**。仅供观察，不更新持仓和净值。",
                      "行情来源　" + "、".join(preview["sources"]), "", *_ranking(preview)]
        else:
            lines += ["", "盘中报价已过期，仅展示确认结果。"]
    lines += ["", "25 日加权动量，0.5 < Score < 5.5 且 R² ≥ 0.25。收盘确认，次日开盘模拟，单边成本 0.10%。",
              "仅展示模型，不自动下单。实际持仓、可卖数量、停牌及涨跌停需另行确认。",
              "", f"行情　{source_note}"]
    return "\n".join(lines) + "\n"


def trade_records_frame(daily, start=None, end=None):
    d = _validated_daily_frame(daily)
    mask = d.turnover.gt(0) | d.blocked_assets.ne("")
    if start is not None:
        mask &= d.date >= pd.Timestamp(start).normalize()
    if end is not None:
        mask &= d.date <= pd.Timestamp(end).normalize()
    cols = ["signal_date", "date", "position_before", "open_target", "position", "sell_open",
            "buy_open", "turnover", "cost", "blocked_assets", "overnight_return", "intraday_return",
            "return_net", "nav", "version"]
    out = d.loc[mask, cols].sort_values("date", ascending=False).copy()
    out["date"] = out.date.dt.strftime("%Y-%m-%d")
    return out


def format_trade_records_table(daily, limit=20, start=None, end=None):
    dates = pd.to_datetime(daily["date"])
    first = dates.min() if start is None else pd.Timestamp(start).normalize()
    last = dates.max() if end is None else pd.Timestamp(end).normalize()
    if not dates.between(first, last).any():
        raise ValueError("该区间无已确认交易日，无法判断调仓情况")
    records = trade_records_frame(daily, start, end)
    lines = [f"### 开盘调仓记录（{len(records)} 条，前复权价格）", ""]
    if first < dates.min() or last > dates.max():
        covered = dates[dates.between(first, last)]
        lines += [f"仅覆盖已确认交易日 {covered.min().date()} 至 {covered.max().date()}，其余日期未核实。", ""]
    if records.empty:
        return "\n".join(lines + ["已确认区间无调仓记录。\n"])
    lines += ["| 信号日 | 开盘日 | 调仓前 | 开盘目标 | 卖价 | 买价 | 成本 | 结果 |",
              "|:--|:--|:--|:--|--:|--:|--:|:--|"]
    for r in records.head(limit).itertuples():
        state = f"缺价未成交 {r.blocked_assets}" if r.blocked_assets else "模拟成交"
        lines.append(f"| {r.signal_date} | {r.date} | {_asset_name(r.position_before)} | "
                     f"{_asset_name(r.open_target)} | {_fmt_num(r.sell_open, 3)} | "
                     f"{_fmt_num(r.buy_open, 3)} | {r.cost:.2%} | {state} |")
    if len(records) > limit:
        lines.append(f"仅显示最近 {limit} 条。")
    return "\n".join(lines) + "\n"


def trade_records_csv_bytes(
    daily: pd.DataFrame,
    start: pd.Timestamp | None = None,
    end: pd.Timestamp | None = None,
) -> bytes:
    records = trade_records_frame(daily, start=start, end=end)
    return records.to_csv(index=False).encode("utf-8-sig")


def _nav_window(daily: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    start = pd.Timestamp(start).normalize()
    end = pd.Timestamp(end).normalize()
    daily = _validated_daily_frame(daily)
    sub = daily[(daily["date"] >= start) & (daily["date"] <= end)].copy()
    if sub.empty:
        raise poe.BotError(f"在 {start.date()} 到 {end.date()} 期间没有净值数据。")
    if len(sub) < 2:
        raise poe.BotError("净值曲线至少需要两个已形成净值的交易日。")
    sub = sub.sort_values("date")
    ret = _daily_returns_for_window(sub)
    sub["nav_norm"] = _wealth_from_returns(ret).to_numpy(dtype=float)
    sub["drawdown"] = _drawdown_from_wealth(sub["nav_norm"])
    return sub


def nav_curve_csv_bytes(daily: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> bytes:
    sub = _nav_window(daily, start, end)
    points = sub[["date", "nav_norm", "drawdown"]].copy()
    points["date"] = pd.to_datetime(points["date"]).dt.date.astype(str)
    return points.to_csv(index=False).encode("utf-8-sig")


def render_nav_curve_png(
    daily: pd.DataFrame,
    label: str,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> bytes:
    import io
    import logging
    import matplotlib

    logging.getLogger("matplotlib").setLevel(logging.CRITICAL)
    logging.getLogger("matplotlib.font_manager").setLevel(logging.CRITICAL)
    matplotlib.use("Agg")
    matplotlib.rcParams["font.sans-serif"] = ["Microsoft YaHei", "Noto Sans CJK SC", "SimHei", "Arial Unicode MS", "DejaVu Sans"]
    matplotlib.rcParams["axes.unicode_minus"] = False
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    sub = _nav_window(daily, start, end)
    dates = pd.to_datetime(sub["date"])
    nav = sub["nav_norm"].astype(float)
    dd = sub["drawdown"].astype(float)
    period_start = pd.Timestamp(sub["date"].iloc[0]).date().isoformat()
    period_end = pd.Timestamp(sub["date"].iloc[-1]).date().isoformat()

    fig, (ax_nav, ax_dd) = plt.subplots(
        2,
        1,
        figsize=(11, 6.5),
        sharex=True,
        gridspec_kw={"height_ratios": [3, 1]},
    )
    ax_nav.plot(dates, nav.values, color="#2563EB", linewidth=2.0, label=f"SubD V1.4 NAV ({nav.iloc[-1]:.2f})")
    ax_nav.axhline(1.0, color="#9CA3AF", linestyle="--", linewidth=0.8)
    ax_nav.set_title(f"SubD Four ETF V1.4 NAV Curve | {label} | {period_start} to {period_end}", fontsize=13, fontweight="bold")
    ax_nav.set_ylabel("NAV")
    ax_nav.grid(True, alpha=0.25)
    ax_nav.legend(loc="best")

    ax_dd.fill_between(dates, dd.values * 100.0, 0, color="#DC2626", alpha=0.25)
    ax_dd.plot(dates, dd.values * 100.0, color="#DC2626", linewidth=1.0)
    ax_dd.set_ylabel("DD %")
    ax_dd.grid(True, alpha=0.25)
    ax_dd.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    fig.autofmt_xdate(rotation=30)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, bbox_inches="tight")
    plt.close(fig)
    return buf.getvalue()


def _write_nav_curve(msg, daily: pd.DataFrame, label: str, start: pd.Timestamp, end: pd.Timestamp):
    try:
        window = _nav_window(daily, start, end)
        actual_start = pd.Timestamp(window["date"].iloc[0]).date()
        actual_end = pd.Timestamp(window["date"].iloc[-1]).date()
        chart_bytes = render_nav_curve_png(daily, label, start, end)
        chart_name = f"subd_v14_nav_{actual_start}_{actual_end}.png"
        msg.attach_file(
            name=chart_name,
            contents=chart_bytes,
            content_type="image/png",
            is_inline=False,
        )
    except Exception as exc:
        msg.write(f"> 净值曲线图片生成失败: {str(exc)[:120]}\n")
        return
    csv_name = f"subd_v14_nav_{actual_start}_{actual_end}.csv"
    try:
        msg.attach_file(
            name=csv_name,
            contents=nav_curve_csv_bytes(daily, start, end),
            content_type="text/csv; charset=utf-8",
        )
        msg.write(f"📎 净值曲线逐日CSV: **{csv_name}**\n")
    except Exception as exc:
        msg.write(f"📎 净值曲线逐日CSV: N/A: {_exception_na_reason(exc)}\n")


class SubDFourEtfV14Bot:
    def run(self):
        query = poe.query.text.strip()
        kind = classify_query(query)
        try:
            if kind == "live_signal":
                self._handle_signal(live=True)
            elif kind == "signal":
                self._handle_signal(live=False)
            elif kind == "live_params":
                self._handle_params(live=True)
            elif kind == "params":
                self._handle_params(live=False)
            elif kind == "performance":
                performance_state_token = _set_performance_response_rendered(False)
                try:
                    try:
                        self._handle_performance(query)
                    except Exception:
                        if _performance_response_rendered():
                            return
                        raise
                finally:
                    _PERFORMANCE_RESPONSE_RENDERED_VAR.reset(performance_state_token)
            else:
                self._handle_signal(live=False)
        except poe.BotError:
            raise
        except Exception as exc:
            raise poe.BotError(f"查询失败: {str(exc)[:240]}")

    # ---- signal --------------------------------------------------------

    def _handle_signal(self, live: bool = False):
        with poe.start_message() as msg:
            if live:
                msg.write("正在实时刷新数据并计算盘中假设信号...\n")
            else:
                msg.write("正在刷新数据并计算收盘确认信号...\n")
            daily, source_note = _get_daily_for_today(
                force_refresh=live,
                data_state="live" if live else "confirmed",
            )
            msg.overwrite("")
            msg.write(format_signal_report(daily, source_note, live=live))

    # ---- params --------------------------------------------------------

    def _handle_params(self, live: bool = False):
        with poe.start_message() as msg:
            daily = None
            source_note = ""
            if live:
                msg.write("正在加载数据...\n")
                try:
                    daily, source_note = _get_daily_for_today(force_refresh=True, data_state="live")
                except Exception as exc:
                    source_note = f"加载失败: {str(exc)[:120]}"
                msg.overwrite("")

            title = "实时参数" if live else "参数"
            msg.write(f"## SubD四ETF V1.4 {title}\n\n")
            if source_note:
                msg.write(f"数据: {source_note}\n\n")
            msg.write("| 参数 | 当前值 | 说明 |\n|:-|:-|:-|\n")
            msg.write(f"| 版本 | **{VERSION}** | {V14_SCENARIO} |\n")
            msg.write(f"| 起始日期 | **{START_DATE.date()}** | 回测起点 |\n")
            msg.write(f"| 评估起点 | **{EVAL_START.date()}** | 正式统计窗口起点 |\n")
            msg.write(f"| 加权斜率窗口 | **{LOOKBACK}日** | 对数价格加权线性拟合 |\n")
            msg.write(f"| Score入选范围 | **{SCORE_MIN:g} < Score < {SCORE_MAX:g}** | 等于边界或超出范围均不入选 |\n")
            msg.write(f"| R\u00b2门槛 | **{R2_THRESHOLD:.2f}** | score入选过滤 |\n")
            msg.write("| 目标波动率 | **关闭** | 固定1倍，不调用波动率叠加层 |\n")
            msg.write("| 波动率窗口 | **不适用** | 目标波动率已关闭 |\n")
            msg.write(f"| 最大杠杆 | **{DEFAULT_MAX_LEV:.1f}x** | scale上限 |\n")
            msg.write("| Scale调整阈值 | **不适用** | 目标波动率已关闭 |\n")
            msg.write(f"| 切换buffer | **关闭（{SWITCH_BUFFER:.2f}x）** | 直接选择分数最高的合格候选 |\n")
            msg.write(f"| 新资产首笔 | **{INITIAL_ENTRY_FRACTION:.0%}** | 从现金或换新资产时先买入 |\n")
            msg.write("| 分批建仓 | **关闭** | 一次全额建仓，不等待下跌日 |\n")
            msg.write("| MA60过热防守 | **关闭** | 不参与信号或仓位计算 |\n")
            msg.write("| 现金收益 | **0%** | 无合格候选时持有现金 |\n")
            msg.write(f"| 单边成本 | **{ONE_WAY_COST:.1%}** | 调仓成本 |\n")
            msg.write("| 实盘边界 | **仅模型** | 未接入账户或可卖数量，不生成券商订单 |\n")
            msg.write(f"| 资产池 | **{len(ASSETS)}只ETF** | {', '.join(_asset_name(c) for c in ASSETS)} |\n")
            msg.write("| 行情 | 前复权开盘和收盘 | 同一标的同源。AkShare、腾讯、东方财富依次尝试 |\n")
            msg.write("| 成交 | 下一交易日开盘 | 北京时间 15:30 后确认收盘信号，按次日开盘模拟，不自动下单 |\n")
            msg.write("| 换仓 | 双边计费 | 旧仓承担隔夜涨跌，新仓承担日内涨跌，成交受阻不拆单 |\n")
            if daily is not None:
                msg.write("\n" + format_signal_report(daily, source_note, live=True))

    # ---- performance ---------------------------------------------------

    def _handle_performance(self, query: str):
        daily, source_note = _get_daily_for_today(data_state="confirmed")
        daily = prepare_daily_for_performance(daily)
        earliest = pd.Timestamp(daily["date"].iloc[0])
        latest = pd.Timestamp(daily["date"].iloc[-1])
        query_now = _bj_today_naive()
        ranges = resolve_performance_ranges_for_daily(
            query,
            daily,
            now=query_now,
            latest_date=latest,
            earliest_date=earliest,
        )
        available_rows = int(pd.to_datetime(daily["date"]).dt.normalize().nunique())
        chart_range = ranges[0] if ranges else None
        explicit_record_ranges = parse_all_date_ranges(query, now=query_now)
        record_ranges = [(f"{s.date()}~{e.date()}", s, e) for s, e in explicit_record_ranges]
        if not record_ranges and chart_range is not None:
            record_ranges = [chart_range]
        with poe.start_message() as msg:
            if chart_range is not None:
                label, start, end = chart_range
                _write_nav_curve(msg, daily, label, start, end)
                msg.write("\n")
            msg.write("## SubD四ETF V1.4 表现\n\n")
            msg.write(f"数据: {source_note}\n")
            msg.write("口径：上市后逐步加入的四ETF可用资产池；Full/10Y不等同于固定四ETF共同存续期。收盘确认，下一交易日开盘模拟成交，单边成本 0.10%。未模拟竞价冲击、限价排队或部分成交，不自动下单。\n")
            msg.write(f"最新日度数据: **{latest.date().isoformat()}**\n\n")
            msg.write("| 窗口 | 实际区间 | 天数 | 总收益 | 年化 | 最大回撤 | 波动率 | Sharpe | 交易数 | 平均敞口 | 零敞口天数 | 现金标签天数 |\n")
            msg.write("|:-|:-|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|\n")
            _set_performance_response_rendered(True)
            first_chart_range = None
            for label, start, end in ranges:
                try:
                    na_reason = _mandatory_window_na_reason(
                        label,
                        start,
                        earliest,
                        available_rows=available_rows,
                    )
                    if na_reason is not None:
                        raise poe.BotError(na_reason)
                    m = calc_performance(daily, start, end)
                    if first_chart_range is None:
                        first_chart_range = (label, pd.Timestamp(m["start"]), pd.Timestamp(m["end"]))
                    msg.write(
                        f"| {label} | {m['start']}~{m['end']} | {m['rows']} | "
                        f"{_fmt_pct(m['total'])} | {_fmt_pct(m['annual'])} | "
                        f"{_fmt_pct(m['maxdd'])} | {_fmt_pct(m['vol'])} | "
                        f"{_fmt_num(m['sharpe'], 2)} | {m['trades']} | "
                        f"{_fmt_pct(m['avg_final_exposure'])} | {m['zero_exposure_days']} | {m['cash_days']} |\n"
                    )
                except Exception as exc:
                    reason = _exception_na_reason(exc)
                    msg.write(
                        f"| {label} | N/A: {reason} | N/A | N/A | N/A | N/A | "
                        "N/A | N/A | N/A | N/A | N/A | N/A |\n"
                    )
            if first_chart_range is not None:
                try:
                    label, start, end = first_chart_range
                    msg.write("\n")
                    yearly = calc_yearly_performance(daily, EVAL_START, latest)
                    yearly_table = format_yearly_performance_table(yearly)
                    if yearly_table:
                        msg.write("年度收益包含每年首个交易日相对上一交易日的收益；回撤包含年初基点。\n\n")
                        msg.write(yearly_table)
                        msg.write("\n")
                except Exception as exc:
                    msg.write("\n### 年度收益\n\n")
                    msg.write(f"N/A: {_exception_na_reason(exc)}\n\n")
            for label, start, end in record_ranges:
                # Explicit record windows are independent of the primary chart
                # and of automatically appended mandatory performance windows.
                if len(record_ranges) > 1:
                    msg.write(f"\n### 请求区间调仓记录：{label}\n\n")
                try:
                    trade_table = format_trade_records_table(daily, limit=20, start=start, end=end)
                    msg.write(trade_table)
                except Exception as exc:
                    msg.write("\n### 调仓记录\n\n")
                    msg.write(f"N/A: {_exception_na_reason(exc)}\n\n")
                else:
                    record_window = daily[(daily["date"] >= start) & (daily["date"] <= end)]
                    file_start = record_window["date"].iloc[0]
                    file_end = record_window["date"].iloc[-1]
                    csv_name = f"subd_v14_trade_records_{pd.Timestamp(file_start).date()}_{pd.Timestamp(file_end).date()}.csv"
                    try:
                        msg.attach_file(
                            name=csv_name,
                            contents=trade_records_csv_bytes(daily, start=start, end=end),
                            content_type="text/csv; charset=utf-8",
                        )
                        msg.write(f"📎 完整调仓记录CSV: **{csv_name}**\n")
                    except Exception as exc:
                        msg.write(f"📎 完整调仓记录CSV: N/A: {_exception_na_reason(exc)}\n")
                    msg.write("\n")


# ════════════════════════════════════════════════════════════════
#  Settings & entry point
# ════════════════════════════════════════════════════════════════

poe.update_settings(SettingsResponse(
    allow_attachments=True,
    introduction_message=(
        "**SubD四ETF V1.4 信号查询**\n\n"
        "- 发送 **\"信号\"** -> 收盘确认信号与下一交易日开盘计划（最多复用5分钟缓存；收盘确认前不使用当天盘中bar）\n"
        "- 发送 **\"实时信号\"** -> 盘中/最新日线快照下的假设收盘信号\n"
        "- 发送 **\"参数\"** -> V1.4参数总览\n"
        "- 发送 **\"实时参数\"** -> 参数 + 实时数据快照\n"
        '- 发送 **"表现"** / **"表现 过去两年"** / **"今年收益"** -> 绩效表\n'
        '- 发送 **"交易记录 过去两个月"** -> 调仓记录表 + 完整CSV\n'
        '- 发送 **"净值曲线 过去两年"** / **"收益曲线 今年"** -> 绩效表 + 净值曲线\n'
    ),
))

if __name__ == "__main__":
    SubDFourEtfV14Bot().run()
