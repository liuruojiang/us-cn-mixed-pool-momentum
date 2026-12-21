"""Regression checks on actual four-ETF bars and frozen V1.4 acceptance data."""
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

import poe_subd_four_etf_v1_4_bot as b

EVIDENCE = Path(__file__).resolve().parents[1] / "outputs/subd_four_etf_v1_4_20261221"


@pytest.fixture(scope="module")
def daily():
    return pd.read_csv(EVIDENCE / "daily.csv.gz", parse_dates=["date"], keep_default_na=False,
                       na_values=[""], float_precision="round_trip").fillna({"blocked_assets": ""})


@pytest.fixture()
def bars():
    data = pd.read_csv(EVIDENCE / "holiday_bars.csv", parse_dates=["date"])
    return tuple(data.pivot(index="date", columns="code", values=field) for field in ["close", "open"])


def curve(close, opens, flags=None):
    return b.build_curves(close, b._build_config(close.index[-1]), opens=opens, price_ffill_flags=flags)[0]


def test_switch_after_holiday_and_last_pending(bars, daily):
    close, opens = bars
    df = curve(close, opens)
    eve = df.loc["2024-09-30"]
    day = df.loc["2024-10-08"]
    assert eve.position == day.position_before == "159915.SZ"
    assert eve.next_target == day.position == "518880.SH"
    assert day.signal_date == "2024-09-30"
    assert day.cost == .002
    expected = (opens.at[day.name, eve.position] / close.at[eve.name, eve.position]
                * .998 * close.at[day.name, day.position] / opens.at[day.name, day.position])
    assert day.return_net == pytest.approx(expected - 1)
    assert day.return_net == pytest.approx(daily.loc[daily.date == day.name, "return_net"].item())
    prefix = curve(close.loc[:eve.name], opens.loc[:eve.name])
    pd.testing.assert_frame_equal(prefix, df.loc[:eve.name])
    assert prefix.iloc[-1].turnover == 0


@pytest.mark.parametrize("asset", ["159915.SZ", "518880.SH"])
def test_missing_leg_blocks_entire_switch(asset, bars):
    close, opens = bars
    date = pd.Timestamp("2024-10-08")
    opens.at[date, asset] = np.nan
    with pytest.raises(ValueError, match="opening price"):
        curve(close, opens)
    close.at[date, asset] = np.nan
    row = curve(close.ffill(), opens, close.isna()).loc[date]
    assert row.position_before == row.position == "159915.SZ"
    assert row.cost == row.turnover == 0 and row.blocked_assets == asset
    if asset == row.position:
        assert row.return_net == 0


def test_buy_sell_fees_and_model_dates(daily):
    entry, exit_ = daily.set_index("date").loc[["2026-09-28", "2026-10-23"]].itertuples()
    assert entry.position_before == exit_.position == "CASH"
    assert entry.position == exit_.position_before == "159941.SZ"
    assert entry.signal_date == "2026-09-24" and exit_.signal_date == "2026-10-22"
    assert entry.overnight_return == exit_.intraday_return == 0
    assert entry.cost == exit_.cost == .001
    assert b.trade_records_frame(daily, "2026-09-24", "2026-09-25").empty


def test_plan_expires_without_reissuing(daily):
    history = daily[daily.date <= "2026-09-24"]
    morning = b.datetime(2026, 9, 28, 9, 0, tzinfo=b.CN_TZ)
    signal = b.latest_signal(history, morning)
    assert signal["pending"] and not signal["executable"]
    assert signal["execution_date"] == pd.Timestamp("2026-09-28")
    assert not b.latest_signal(history, morning.replace(minute=25))["pending"]
    stale = b.latest_signal(history, morning.replace(day=29))
    assert stale["execution_date"] is None and not stale["pending"]


def test_confirmation_boundary_and_live_isolation(daily):
    t = b.datetime(2026, 12, 18, 15, 29, tzinfo=b.CN_TZ)
    assert b.prepare_daily_for_performance(daily, now=t).date.max() == pd.Timestamp("2026-12-17")
    ts = t.replace(minute=30)
    same_day = b._attach_confirmed_final_close_metadata(
        daily, {c: pd.Timestamp(ts.date()) for c in b.ASSETS}, now=ts)
    assert b.prepare_daily_for_performance(same_day, now=ts).date.max() == pd.Timestamp("2026-12-18")
    assert b._crossed_close_boundary(t, ts)
    assert b._next_session(pd.Timestamp("2026-09-30")) == pd.Timestamp("2026-10-08")


def test_reports_with_csv_and_chart(daily, monkeypatch, tmp_path):
    monkeypatch.setenv("MPLCONFIGDIR", str(tmp_path))
    monkeypatch.setattr(b, "_get_daily_for_today", lambda **kw: (daily, "frozen"))
    monkeypatch.setattr(b, "_now_bj", lambda: b.datetime(2026, 12, 21, 8, tzinfo=b.CN_TZ))
    msg = MagicMock()
    msg.__enter__.return_value = msg
    monkeypatch.setattr(b.poe, "start_message", lambda: msg, raising=False)
    b.SubDFourEtfV14Bot()._handle_performance("表现 过去两年")
    text = "".join(call.args[0] for call in msg.write.call_args_list)
    assert "V1.4" in text and "V1.3" not in text
    assert all(f"| {label} |" in text for label in b.MANDATORY_PERFORMANCE_LABELS)
    assert "年化" in text and "27.97%" in text and "-17.51%" in text
    files = {call.kwargs["name"]: call.kwargs["contents"] for call in msg.attach_file.call_args_list}
    assert any(name.endswith(".png") and buf.startswith(b"\x89PNG") for name, buf in files.items())
    assert any("v14_nav" in name and name.endswith(".csv") for name in files)
    assert any("v14_trade" in name and b"signal_date,date" in buf for name, buf in files.items())


def test_paginate_short_calendar_pages(monkeypatch, daily):
    dates = daily.date
    seen = []
    def page(url, params, **kw):
        end = pd.Timestamp(params["end_date"])
        session_dates = dates[dates <= end].tail(2000)
        seen.append(end)
        result = MagicMock()
        history = [[d.strftime("%Y%m%d")] for d in session_dates]
        result.json.return_value = {"data": {"candle": {"000001.SS": history}}}
        return result
    monkeypatch.setattr(b, "_http_get", page)
    sessions = b._load_cnfin_trading_calendar(dates.iloc[0], dates.iloc[-1])[0]
    assert len(seen) == 2 and sessions.equals(pd.DatetimeIndex(dates))


def test_provider_failure_requires_exact_session_and_intact_cache(tmp_path, monkeypatch):
    target = tmp_path / "bars.json"
    monkeypatch.setattr(b, "BAR_CACHE_PATH", target)
    frame = pd.read_csv(EVIDENCE / "holiday_bars.csv", parse_dates=["date"])
    end = frame.date.max()
    data = {code: frame.loc[frame.code == code].drop(columns="code").set_index("date") for code in b.ASSETS}
    monkeypatch.setattr(b, "VERIFIED_HISTORY_FIRST", {c: df.index.min() for c, df in data.items()})
    sources = pd.DataFrame([
        b._source_record(c, "Tencent fqkline", b.ADJUSTMENT_QFQ, df.close,
                         b.SOURCE_DETAIL_TENCENT_VERIFIED_DAY_QFQ if c == "513520.SH" else b.SOURCE_DETAIL_TENCENT_QFQ)
        for c, df in data.items()
    ])
    b._save_bars(data, sources)
    monkeypatch.setattr(b, "_load_public_bars_with_per_code_fallback",
                        MagicMock(side_effect=RuntimeError("provider unavailable")))
    prices, opens, sources = b.load_bars(b._build_config(end))
    assert "缓存" in b._source_summary_text(sources)
    assert prices.index[-1] == opens.index[-1] == end
    assert len(prices) == frame.date.nunique()
    with pytest.raises(RuntimeError, match="未覆盖"):
        b.load_bars(b._build_config(end + pd.Timedelta(days=1)))
    target.write_bytes(target.read_bytes()[:-10])
    with pytest.raises(RuntimeError, match="完整性"):
        b.load_bars(b._build_config(end))


def test_live_preview_is_separate_and_expires(daily):
    history = daily[daily.date <= "2026-09-24"].copy()
    now = b.datetime(2026, 9, 28, 10, tzinfo=b.CN_TZ)
    # Replay a different real closing ranking as a hypothetical live observation.
    history.attrs["preview"] = dict(daily.iloc[-1], as_of=pd.Timestamp(now), sources=["replay"])
    before = history.copy()
    report = b.format_signal_report(history, live=True, now=now)
    assert "盘中假设" in report and "纳指ETF(159941.SZ)" in report and "目标为 **现金**" in report
    assert "盘中假设" not in b.format_signal_report(history, live=False, now=now)
    assert "盘中报价已过期" in b.format_signal_report(history, live=True, now=now.replace(minute=3))
    pd.testing.assert_frame_equal(history, before)

def test_nasdaq_verified_cross_provider_rounding(monkeypatch):
    dates = pd.bdate_range("2020-08-20", "2020-08-28")
    c = "159941.SZ"
    monkeypatch.setattr(b, "VERIFIED_HISTORY_FIRST", {c: dates[0]})
    bars = pd.DataFrame(dict(date=dates, open=[.611,.617,.627,.645,.664,.660,.668],
                             close=[.611,.624,.640,.660,.648,.672,.678],
                             high=[.612,.625,.647,.661,.667,.673,.690],
                             low=[.607,.617,.627,.641,.637,.655,.646],
                             volume=[185444,219792,276930,333445,613566,327392,470905]))
    def parse():
        return b._daily_bars(bars, c, dates[-1], "Eastmoney push2his kline")
    correct = parse()
    assert correct.close.tolist() == [.611,.623,.640,.659,.648,.671,.678]
    assert "history_alignment" in correct.attrs
    bars.loc[1, "high"] += .005
    with pytest.raises(ValueError, match="rounding"):
        parse()
    bars.loc[0, "close"] = .610
    bars.loc[1, "high"] -= .005
    with pytest.raises(ValueError, match="signature"):
        parse()
    bars["close"] = correct.close.to_numpy()
    for provider in ("Tencent fqkline", "Eastmoney push2his kline", "akshare.fund_etf_hist_em daily close"):
        for i in range(len(bars)):
            changed = bars.copy()
            changed.loc[i, "close"] += .001
            with pytest.raises(ValueError, match="signature"):
                b._daily_bars(changed, c, dates[-1], provider)
    bars.loc[:, ["open", "close", "high", "low"]] *= .8
    assert "history_alignment" not in parse().attrs


def test_unknown_history_gap_is_rejected_before_scoring(daily):
    c = "159915.SZ"
    close = daily.set_index("date")["signal_price_" + c]
    missing = pd.Timestamp("2026-04-29")
    known = pd.Timestamp("2021-02-08")
    def validate(series):
        b._validate_historical_close(c, series, close.index[-1], "frozen", close.index)
    validate(close.drop(known))
    with pytest.raises(RuntimeError, match="2026-04-29"):
        validate(close.drop([known, missing]))
    with pytest.raises(RuntimeError, match="2021-02-08"):
        b._reject_unverified_gaps("159941.SZ", pd.DatetimeIndex([known]))


def test_unconfirmed_history_is_not_reported_as_no_trades(daily, monkeypatch):
    monkeypatch.setattr(b, "_get_daily_for_today", lambda **kw: (daily, "frozen"))
    monkeypatch.setattr(b, "_now_bj", lambda: b.datetime(2026, 12, 21, 10, tzinfo=b.CN_TZ))
    msg = MagicMock()
    msg.__enter__.return_value = msg
    monkeypatch.setattr(b.poe, "start_message", lambda: msg, raising=False)
    b.SubDFourEtfV14Bot()._handle_performance("表现 2026-12-19 至 2026-12-21")
    text = "".join(call.args[0] for call in msg.write.call_args_list)
    assert "无已确认交易日" in text and "无调仓记录" not in text
    assert not any("v14_trade" in c.kwargs["name"] for c in msg.attach_file.call_args_list)
    partial = b.format_trade_records_table(daily, start="2026-12-17", end="2026-12-21")
    assert "仅覆盖已确认交易日 2026-12-17 至 2026-12-18" in partial
