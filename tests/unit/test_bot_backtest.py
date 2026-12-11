"""Trading Bot backtest: same rules as the scanner, TP/SL exits, stats and data loading."""

from __future__ import annotations

import math
from datetime import datetime, timedelta

import pandas as pd
import pytest
from typer.testing import CliRunner

from ha_trading_helper.bot import backtest as bt
from ha_trading_helper.bot.backtest import (
    BotBacktestTrade,
    Costs,
    by_pair,
    by_regime,
    history,
    one_at_a_time,
    regime,
    run_backtest,
    signals,
    simulate,
    stats,
)
from ha_trading_helper.bot.params import BotParams
from ha_trading_helper.bot.scanner import evaluate, trend
from ha_trading_helper.cli import app
from ha_trading_helper.data.store import CandleStore
from ha_trading_helper.okx.client import OkxError
from ha_trading_helper.okx.models import Candle
from tests.conftest import make_candles
from tests.unit.test_bot import FakeMarket, candles, frame, rising_closes

FREE = Costs(0.0, 0.0)


def with_tail(rows: list[tuple[float, float, float, float]]) -> pd.DataFrame:
    """The passing uptrend followed by candles given as (open, high, low, close)."""
    df = frame(rising_closes())
    step = df.index[-1] - df.index[-2]
    tail = pd.DataFrame(
        [
            {"open": o, "high": h, "low": lo, "close": c, "volume": 1000.0, "volume_quote": 1e6}
            for o, h, lo, c in rows
        ],
        index=pd.DatetimeIndex(
            [df.index[-1] + step * (i + 1) for i in range(len(rows))], name="ts"
        ),
    )
    return pd.concat([df, tail])


def signal_time() -> datetime:
    return frame(rising_closes()).index[-1].to_pydatetime()


def trade(
    pair: str = "SOL-EUR",
    day: int = 1,
    hours: int = 2,
    ret: float = 1.0,
    adx: float = 30.0,
    *,
    up: bool = True,
) -> BotBacktestTrade:
    entry = datetime(2026, 1, day, 10)
    return BotBacktestTrade(
        pair=pair,
        signal_time=entry - timedelta(minutes=15),
        entry_time=entry,
        entry=100.0,
        exit_time=entry + timedelta(hours=hours),
        exit_price=100.0 * (1 + ret / 100),
        reason="TP" if ret > 0 else "SL",
        return_pct=ret,
        bars_held=hours * 4,
        adx=adx,
        di_up=up,
    )


# --- rules ------------------------------------------------------------------------------


def test_signals_match_the_scanner_on_the_last_candle() -> None:
    df = frame(rising_closes())
    params = BotParams()
    sig = signals(df, params)
    assert bool(sig["enter"].iloc[-1]) == evaluate("X", df, params, 50_000).passed is True
    weak = rising_closes()
    weak[-1] = weak[-2] * 1.003
    weak_df = frame(weak)
    assert not signals(weak_df, params)["enter"].iloc[-1]
    assert not evaluate("X", weak_df, params, 50_000).passed
    # Never before the warm-up, and no rule enabled means no entry at all.
    assert not sig["enter"].iloc[: params.warmup - 1].any()
    off = BotParams(use_ema=False, use_rsi=False, use_stoch=False, use_macd=False, use_volume=False)
    assert not signals(df, off)["enter"].any()


def test_signals_honour_the_optional_conditions() -> None:
    df = frame(rising_closes())
    loose = BotParams(rsi_rising=False, stoch_k_above_d=False, min_volume_eur=1e12)
    sig = signals(df, loose)
    assert not sig["volume"].any()  # 24 h volume far below the minimum
    assert {"ema", "rsi", "stoch", "macd", "volume", "enter", "adx", "di_up"} <= set(sig.columns)


# --- exits ------------------------------------------------------------------------------


def test_take_profit_without_costs_is_exactly_the_target() -> None:
    df = with_tail([(200.0, 201.0, 199.0, 200.5), (200.5, 211.0, 200.0, 210.0)])
    trades, still_open = simulate("SOL-EUR", df, BotParams(), FREE, start=signal_time())
    assert not still_open and len(trades) == 1
    t = trades[0]
    assert t.reason == "TP" and t.entry == 200.0 and t.exit_price == pytest.approx(210.0)
    assert t.return_pct == pytest.approx(5.0) and t.bars_held == 2
    assert t.signal_time == signal_time() and t.regime in bt.REGIMES


def test_costs_are_charged_on_both_sides() -> None:
    df = with_tail([(200.0, 211.0, 199.0, 210.0)])
    trades, _ = simulate("SOL-EUR", df, BotParams(), Costs(0.1, 0.05), start=signal_time())
    entry = 200.0 * 1.0005
    expected = (entry * 1.05 * 0.9995 * 0.999) / (entry * 1.001) - 1
    assert trades[0].return_pct == pytest.approx(expected * 100)


def test_stop_is_checked_before_the_target_and_gaps_fill_at_the_open() -> None:
    both = with_tail([(200.0, 220.0, 190.0, 205.0)])
    t = simulate("SOL-EUR", both, BotParams(), FREE, start=signal_time())[0][0]
    assert t.reason == "SL" and t.return_pct == pytest.approx(-2.5)
    gap = with_tail([(200.0, 201.0, 199.0, 200.0), (180.0, 182.0, 179.0, 181.0)])
    t = simulate("SOL-EUR", gap, BotParams(), FREE, start=signal_time())[0][0]
    assert t.reason == "SL" and t.exit_price == 180.0 and t.return_pct == pytest.approx(-10.0)


def test_a_trade_still_open_at_the_end_is_not_counted() -> None:
    df = with_tail([(200.0, 201.0, 199.0, 200.5)])
    trades, still_open = simulate("SOL-EUR", df, BotParams(), FREE, start=signal_time())
    assert trades == [] and still_open


def test_signals_before_start_are_ignored() -> None:
    df = with_tail([(200.0, 211.0, 199.0, 210.0)])
    later = df.index[-1].to_pydatetime()
    assert simulate("SOL-EUR", df, BotParams(), FREE, start=later) == ([], False)


# --- stats ------------------------------------------------------------------------------


def test_regimes() -> None:
    assert regime(math.nan, up=True) == "lateral"
    assert regime(15, up=True) == "lateral"
    assert regime(22, up=False) == "dudoso"
    assert regime(30, up=True) == "tendencia alcista"
    assert regime(30, up=False) == "tendencia bajista"


def test_one_position_at_a_time_skips_overlapping_signals() -> None:
    a = trade("A", day=1, hours=5)
    b = trade("B", day=1, hours=1)  # same entry: taken in pair order, so A wins
    c = trade("C", day=2)
    assert one_at_a_time([c, b, a]) == [a, c]


def test_stats_and_groups() -> None:
    trades = [
        trade("A", 1, ret=5.0),
        trade("A", 2, ret=-2.5, adx=10),
        trade("B", 3, ret=-2.5, adx=22),
        trade("B", 4, ret=5.0, adx=40, up=False),
    ]
    s = stats(trades)
    assert s.trades == 4 and s.wins == 2 and s.win_rate == 0.5
    assert s.avg_return_pct == pytest.approx(1.25)
    assert s.profit_factor == pytest.approx(2.0)
    assert s.compounded_pct == pytest.approx((1.05 * 0.975 * 0.975 * 1.05 - 1) * 100)
    assert s.max_drawdown_pct == pytest.approx((1 - 0.975**2) * 100)
    assert s.max_losing_streak == 2 and s.avg_bars_held == 8
    empty = stats([])
    assert empty.trades == 0 and empty.win_rate == 0.0 and empty.profit_factor is None
    assert stats([trade(ret=3.0)]).profit_factor is None  # no losses
    groups = by_regime(trades)
    assert list(groups) == list(bt.REGIMES)
    assert [g.trades for g in groups.values()] == [1, 1, 1, 1]
    assert {p: g.trades for p, g in by_pair(trades).items()} == {"A": 2, "B": 2}


# --- data -------------------------------------------------------------------------------


class FakeHistory(FakeMarket):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, datetime | None]] = []

    async def candles(
        self, inst_id: str, bar: str = "4H", *, count: int = 300, since: datetime | None = None
    ) -> list[Candle]:
        self.calls.append((inst_id, since))
        if inst_id == "BAD-EUR":
            raise OkxError("boom")
        rows = candles(rising_closes(), open_last=False)
        if inst_id == "DOGE-EUR":
            rows = rows[:50]  # too short to warm up
        return [c for c in rows if since is None or c.ts >= since][-count:]


def end_of_data() -> datetime:
    return signal_time() + timedelta(hours=4)


async def test_history_uses_and_extends_the_cache(tmp_path) -> None:  # type: ignore[no-untyped-def]
    okx, store = FakeHistory(), CandleStore(tmp_path)
    first = signal_time() - timedelta(days=20)
    full = await history(okx, "SOL-EUR", "15m", first, store, now=end_of_data())
    assert full.index[0] >= pd.Timestamp(first) and okx.calls[-1][1] == first
    assert store.path("SOL-EUR", "15m").is_file()
    again = await history(okx, "SOL-EUR", "15m", first, store, now=end_of_data())
    assert okx.calls[-1][1] == full.index[-1].to_pydatetime()  # only the new candles
    assert len(again) == len(full)
    # Asking for older data than cached downloads everything again.
    await history(okx, "SOL-EUR", "15m", first - timedelta(days=5), store, now=end_of_data())
    assert okx.calls[-1][1] == first - timedelta(days=5)
    # Without a store nothing is written.
    plain = await history(okx, "SOL-EUR", "15m", first, None, now=end_of_data())
    assert len(plain) == len(full)


async def test_run_backtest_over_the_universe(tmp_path) -> None:  # type: ignore[no-untyped-def]
    okx = FakeHistory()
    seen: list[str] = []
    result = await run_backtest(
        okx,
        BotParams(),
        days=40,
        store=CandleStore(tmp_path),
        now=end_of_data(),
        progress=seen.append,
    )
    # Volume filter: THIN out; the USDC pair and the suspended one never enter.
    assert result.pairs == ["SOL-EUR", "DOGE-EUR", "BAD-EUR"]
    assert sorted(seen) == sorted(result.pairs)
    assert result.errors == ["BAD-EUR: boom"]
    assert set(result.market) == {"SOL-EUR"}  # DOGE has too few candles
    assert result.market_median_pct == pytest.approx(result.market["SOL-EUR"])
    assert result.bar == "15m" and result.start < result.end
    assert result.single_slot == one_at_a_time(result.trades)
    picked = await run_backtest(okx, BotParams(), days=40, pairs=["SOL-EUR"], now=end_of_data())
    assert picked.pairs == ["SOL-EUR"]
    empty = await run_backtest(okx, BotParams(), days=40, pairs=["DOGE-EUR"], now=end_of_data())
    assert empty.market_median_pct is None


# --- command line ------------------------------------------------------------------------


def test_cli_prints_the_report(monkeypatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    many = [trade(f"P{i}-EUR", day=1 + i % 9, ret=5.0 if i % 3 else -2.5) for i in range(20)]
    result = bt.BacktestResult(
        bar="15m",
        start=datetime(2026, 1, 1),
        end=datetime(2026, 1, 31),
        pairs=[t.pair for t in many] + ["BTC-EUR"],
        trades=many,
        open_at_end=2,
        errors=["X-EUR: boom"],
        market={"BTC-EUR": -10.0, "P0-EUR": 4.0},
    )
    captured: dict[str, object] = {}

    async def fake_run(okx, params, **kwargs):  # type: ignore[no-untyped-def]
        captured["params"], captured["kwargs"] = params, kwargs
        return result

    monkeypatch.setattr(bt, "run_backtest", fake_run)
    monkeypatch.setenv("HTH_DATA_DIR", str(tmp_path))
    runner = CliRunner()
    out = runner.invoke(
        app,
        [
            "bot",
            "backtest",
            "--dias",
            "30",
            "--set",
            "take_profit_pct=3",
            "--operaciones",
            "--posiciones",
            "1",
            "--posiciones",
            "3",
        ],
    )
    assert out.exit_code == 0, out.output
    assert "Hasta 3 posiciones" in out.output and "cuenta " in out.output
    assert "Todas las señales" in out.output and "Una posición a la vez" in out.output
    assert "BTC -10,0 %" in out.output and "TP +3 %" in out.output
    assert "pares más" in out.output and "Operaciones:" in out.output
    assert (
        "tendencia bajista" in out.output
        and "sin operaciones" not in out.output.split("Por par")[1]
    )
    assert captured["params"].take_profit_pct == 3  # type: ignore[attr-defined]
    nocache = runner.invoke(app, ["bot", "backtest", "--sin-cache", "--par", "SOL-EUR"])
    assert nocache.exit_code == 0 and captured["kwargs"]["store"] is None  # type: ignore[index]
    assert captured["kwargs"]["pairs"] == ["SOL-EUR"]  # type: ignore[index]
    bad = runner.invoke(app, ["bot", "backtest", "--set", "nada"])
    assert bad.exit_code != 0
    invalid = runner.invoke(app, ["bot", "backtest", "--set", "stop_loss_pct=-1"])
    assert invalid.exit_code != 0


# --- higher timeframe ------------------------------------------------------------------


def quarter_hours(closes: list[float], start: str = "2026-01-01") -> pd.DataFrame:
    df = make_candles(closes, spread=0.002)
    df.index = pd.date_range(start, periods=len(df), freq="15min", tz="UTC", name="ts")
    return df


def test_higher_candles_are_complete_and_utc_aligned() -> None:
    df = quarter_hours([float(i) for i in range(1, 40)], start="2026-01-01 01:00")
    big = bt.higher(df, "15m", "4H")
    # 01:00-04:00 is incomplete; 04:00-08:00 is the only full 4H candle.
    assert list(big.index) == [pd.Timestamp("2026-01-01 04:00", tz="UTC")]
    row = big.iloc[0]
    assert row["open"] == df["open"].iloc[12] and row["close"] == df["close"].iloc[27]
    assert row["high"] == df["high"].iloc[12:28].max()


def test_trend_only_uses_higher_candles_already_closed() -> None:
    # Up for 20 days, then down: the 4H trend turns off at some point.
    closes = [100 * 1.001**i for i in range(1920)]
    closes += [closes[-1] * 0.999**i for i in range(1, 961)]
    df = quarter_hours(closes)
    params = BotParams(use_htf=True)
    on = bt.trend_on(df, df, params)
    ok = trend(bt.higher(df, "15m", "4H"), 50, True)["ok"]
    for t in df.index[900::37]:
        closed = ok[ok.index + timedelta(hours=4) <= t + timedelta(minutes=15)]
        assert bool(on[t]) == (bool(closed.iloc[-1]) if len(closed) else False)
    assert on.iloc[:900].sum() > 0 and not on.iloc[-200:].any()
    assert not bt.trend_on(df, None, params).any()
    sig = signals(df, BotParams(use_htf=True, use_btc=True), btc=df)
    assert sig["htf"].equals(sig["btc"])


async def test_run_backtest_loads_btc_once(tmp_path) -> None:  # type: ignore[no-untyped-def]
    okx = FakeHistory()
    params = BotParams(use_btc=True, use_htf=True)
    result = await run_backtest(okx, params, days=40, pairs=["SOL-EUR"], now=end_of_data())
    assert [p for p, _ in okx.calls] == ["BTC-EUR", "SOL-EUR"]
    assert result.trades == []  # 4h test candles never make a full 4H candle from 15m ones


# --- several positions ---------------------------------------------------------------------


def test_one_slot_portfolio_is_one_at_a_time() -> None:
    trades = [trade("A", 1, hours=5, ret=5.0), trade("B", 1, ret=-2.5), trade("C", 2, ret=-2.5)]
    book = bt.portfolio(trades, 1)
    assert book.taken == one_at_a_time(trades)
    assert book.result_pct == pytest.approx(stats(book.taken).compounded_pct)
    assert book.max_drawdown_pct == pytest.approx(2.5)


def test_portfolio_splits_the_account() -> None:
    a = trade("A", 1, hours=5, ret=5.0)
    b = trade("B", 1, hours=1, ret=-2.5)
    c = trade("C", 1, hours=1, ret=5.0)  # both slots busy: skipped
    d = trade("D", 2, ret=5.0)
    book = bt.portfolio([d, c, b, a], 2)
    assert book.slots == 2 and book.taken == [a, b, d]
    after_day_one = 0.5 * 1.05 + 0.5 * 0.975
    expected = after_day_one - after_day_one / 2 + after_day_one / 2 * 1.05
    assert book.result_pct == pytest.approx((expected - 1) * 100)
    # Equity at cost dips when B closes at a loss while A is still open.
    assert book.max_drawdown_pct == pytest.approx(1.25)
    assert bt.portfolio([], 3).taken == []
    with pytest.raises(ValueError):
        bt.portfolio([a], 0)


def test_portfolio_skips_signals_with_no_money_left() -> None:
    wiped = trade("A", 1, ret=-100.0)
    assert bt.portfolio([wiped, trade("B", 2)], 1).taken == [wiped]
