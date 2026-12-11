"""Backtest of the Trading Bot rules on OKX history.

It answers "what would have happened if I had bought every suggestion", with the same
rules, TP and SL as the bot:

- The rules are read at the close of candle ``t`` (as the scanner does), and the buy
  fills at the open of ``t+1`` plus slippage.
- TP and SL are percentages of that fill, like the OCO the bot places.
- Inside a candle the SL is checked before the TP (worst case). A gap through the SL
  fills at the open; the TP fills at its price.
- Fees and slippage are charged on both sides.
- The 24 h volume rule uses the sum of the last 24 h of candles.
- The higher-timeframe rules (pair and BTC) are built by grouping the candles into
  UTC-aligned 1H/4H/1D candles; a candle only counts once it has closed, so a 15m
  signal at 10:15 sees the 4H candle of 04:00-08:00, not the one still open.

Every signal also records the ADX at its close, so the results can be split by market
regime: sideways (ADX < 20), unclear, or trending (ADX >= 25) up or down (+DI vs -DI).

Known limits: the universe is today's EUR pairs (pairs that died are missing), and the
indicators are computed over the whole history instead of the 300-candle window of the
live scan (the EMA seed differs slightly in the first candles).
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

import numpy as np
import pandas as pd

from ha_trading_helper import indicators as ind
from ha_trading_helper.bot.params import BAR_MINUTES, BTC_PAIR, BotParams, tradable_pair
from ha_trading_helper.bot.scanner import trend
from ha_trading_helper.data.store import CandleStore, candles_to_frame
from ha_trading_helper.okx.models import Candle, Instrument, Ticker

ADX_PERIOD = 14
SIDEWAYS_ADX = 20.0
TREND_ADX = 25.0
REGIMES = ("lateral", "dudoso", "tendencia alcista", "tendencia bajista")


class HistoryData(Protocol):
    async def instruments(self, inst_type: str = "SPOT") -> list[Instrument]: ...
    async def tickers(self, inst_type: str = "SPOT") -> list[Ticker]: ...
    async def candles(
        self,
        inst_id: str,
        bar: str = "4H",
        *,
        count: int = 300,
        since: datetime | None = None,
    ) -> list[Candle]: ...


@dataclass(frozen=True)
class Costs:
    fee_pct: float = 0.10  # OKX spot taker, per side
    slippage_pct: float = 0.05  # per side


@dataclass(frozen=True)
class BotBacktestTrade:
    pair: str
    signal_time: datetime
    entry_time: datetime
    entry: float  # fill, slippage included
    exit_time: datetime
    exit_price: float  # fill, slippage included
    reason: str  # "TP" or "SL"
    return_pct: float  # net of fees
    bars_held: int
    adx: float  # at the signal candle
    di_up: bool  # +DI above -DI at the signal candle

    @property
    def regime(self) -> str:
        return regime(self.adx, up=self.di_up)


def regime(adx: float, *, up: bool) -> str:
    if math.isnan(adx) or adx < SIDEWAYS_ADX:
        return "lateral"
    if adx < TREND_ADX:
        return "dudoso"
    return "tendencia alcista" if up else "tendencia bajista"


@dataclass(frozen=True)
class Stats:
    trades: int
    wins: int
    avg_return_pct: float
    profit_factor: float | None
    compounded_pct: float  # trades one after another, all the money in each
    max_drawdown_pct: float
    max_losing_streak: int
    avg_bars_held: float

    @property
    def win_rate(self) -> float:
        return self.wins / self.trades if self.trades else 0.0


@dataclass
class BacktestResult:
    bar: str
    start: datetime
    end: datetime
    pairs: list[str]
    trades: list[BotBacktestTrade]  # every signal, overlapping across pairs
    open_at_end: int  # trades with no TP nor SL by the end of the data
    errors: list[str]
    market: dict[str, float]  # price change of each pair over the period, %

    @property
    def market_median_pct(self) -> float | None:
        values = sorted(self.market.values())
        return float(np.median(values)) if values else None

    @property
    def single_slot(self) -> list[BotBacktestTrade]:
        return one_at_a_time(self.trades)


def bars_per_day(bar: str) -> int:
    return 24 * 60 // BAR_MINUTES[bar]


def higher(frame: pd.DataFrame, bar: str, htf_bar: str) -> pd.DataFrame:
    """Complete ``htf_bar`` candles built from ``frame`` (``bar`` candles), by open time."""
    grouped = frame.resample(
        f"{BAR_MINUTES[htf_bar]}min", origin="epoch", label="left", closed="left"
    )
    out = grouped.agg({"open": "first", "high": "max", "low": "min", "close": "last"})
    complete = grouped["close"].count() == BAR_MINUTES[htf_bar] // BAR_MINUTES[bar]
    return out[complete]


def trend_on(frame: pd.DataFrame, source: pd.DataFrame | None, params: BotParams) -> pd.Series:
    """For every candle of ``frame``: was the higher-timeframe trend of ``source`` up on the
    last higher candle already closed when that candle closed?"""
    if source is None or source.empty:
        return pd.Series(False, index=frame.index)
    big = higher(source, params.bar, params.htf_bar)
    ok = trend(big, params.htf_ema_period, params.htf_rising)["ok"].astype(float)
    ok.index = pd.DatetimeIndex(ok.index) + timedelta(minutes=BAR_MINUTES[params.htf_bar])
    closes = pd.DatetimeIndex(frame.index) + timedelta(minutes=BAR_MINUTES[params.bar])
    aligned = ok.reindex(closes, method="ffill").to_numpy(float)
    return pd.Series(aligned == 1.0, index=frame.index)


def signals(
    frame: pd.DataFrame, params: BotParams, *, btc: pd.DataFrame | None = None
) -> pd.DataFrame:
    """Every rule on every closed candle, plus ``enter`` (all enabled rules pass), ``adx``
    and ``di_up`` (+DI above -DI).

    The same conditions as :func:`ha_trading_helper.bot.scanner.evaluate`, vectorised.
    """
    close, high, low = frame["close"], frame["high"], frame["low"]
    out = pd.DataFrame(index=frame.index)
    if params.use_ema:
        out["ema"] = close > ind.ema(close, params.ema_period)
    if params.use_rsi:
        rsi = ind.rsi(close, params.rsi_period)
        rising = (rsi > rsi.shift(1)) if params.rsi_rising else rsi.notna()
        out["rsi"] = (rsi >= params.rsi_min) & rising
    if params.use_stoch:
        st = ind.stochastic(high, low, close, params.stoch_k, params.stoch_smooth_k, params.stoch_d)
        above = (st["k"] > st["d"]) if params.stoch_k_above_d else st["d"].notna()
        out["stoch"] = (st["k"] > params.stoch_min) & above
    if params.use_macd:
        m = ind.macd(close, params.macd_fast, params.macd_slow, params.macd_signal)
        out["macd"] = m["macd"] > m["signal"]
    if params.use_volume:
        day = bars_per_day(params.bar)
        volume = frame["volume_quote"].rolling(day, min_periods=day).sum()
        out["volume"] = volume >= params.min_volume_eur
    if params.use_htf:
        out["htf"] = trend_on(frame, frame, params)
    if params.use_btc:
        out["btc"] = trend_on(frame, btc, params)
    rules = list(out.columns)
    warm = pd.Series(np.arange(len(frame)) >= params.warmup - 1, index=frame.index)
    out["enter"] = out[rules].all(axis=1) & warm if rules else False
    directional = ind.adx(high, low, close, ADX_PERIOD)
    out["adx"] = directional["adx"]
    out["di_up"] = directional["plus_di"] > directional["minus_di"]
    return out


def simulate(
    pair: str,
    frame: pd.DataFrame,
    params: BotParams,
    costs: Costs,
    *,
    start: datetime | None = None,
    btc: pd.DataFrame | None = None,
) -> tuple[list[BotBacktestTrade], bool]:
    """Trades of one pair, one at a time; also whether one was still open at the end.

    ``start`` ignores signals before it: the candles before it only warm up indicators.
    ``btc`` holds the BTC candles of the same ``bar`` for the BTC rule.
    """
    sig = signals(frame, params, btc=btc)
    enter = sig["enter"].to_numpy(bool, copy=True)
    if start is not None:
        enter &= frame.index >= pd.Timestamp(start)
    adx = sig["adx"].to_numpy(float)
    di_up = sig["di_up"].to_numpy(bool)
    o = frame["open"].to_numpy(float)
    h = frame["high"].to_numpy(float)
    lo = frame["low"].to_numpy(float)
    idx = frame.index
    n = len(frame)
    slip, fee = costs.slippage_pct / 100, costs.fee_pct / 100
    trades: list[BotBacktestTrade] = []

    i = 0
    while i < n - 1:
        if not enter[i]:
            i += 1
            continue
        j = i + 1
        entry = o[j] * (1 + slip)
        tp = entry * (1 + params.take_profit_pct / 100)
        sl = entry * (1 - params.stop_loss_pct / 100)
        exit_price, reason, k = 0.0, "", j
        while k < n:
            if lo[k] <= sl:
                exit_price, reason = min(o[k], sl), "SL"
                break
            if h[k] >= tp:
                exit_price, reason = tp, "TP"
                break
            k += 1
        if not reason:
            return trades, True
        exit_fill = exit_price * (1 - slip)
        net = (exit_fill * (1 - fee)) / (entry * (1 + fee)) - 1
        trades.append(
            BotBacktestTrade(
                pair=pair,
                signal_time=idx[i].to_pydatetime(),
                entry_time=idx[j].to_pydatetime(),
                entry=entry,
                exit_time=idx[k].to_pydatetime(),
                exit_price=exit_fill,
                reason=reason,
                return_pct=net * 100,
                bars_held=k - j + 1,
                adx=float(adx[i]),
                di_up=bool(di_up[i]),
            )
        )
        i = k + 1  # a new signal only after the exit candle
    return trades, False


def one_at_a_time(trades: Iterable[BotBacktestTrade]) -> list[BotBacktestTrade]:
    """The trades the bot could really take: all the money in one position, so a new
    buy only after the previous one closed (earliest signal first)."""
    taken: list[BotBacktestTrade] = []
    free_from: datetime | None = None
    for t in sorted(trades, key=lambda t: (t.entry_time, t.pair)):
        if free_from is None or t.entry_time > free_from:
            taken.append(t)
            free_from = t.exit_time
    return taken


@dataclass(frozen=True)
class Portfolio:
    """The account split into ``slots`` equal parts: at most that many positions at once."""

    slots: int
    taken: list[BotBacktestTrade]
    result_pct: float  # account at the end against the start
    max_drawdown_pct: float  # open positions valued at cost, checked at every exit


def portfolio(trades: Iterable[BotBacktestTrade], slots: int) -> Portfolio:
    """Replay the signals in order with the account split into ``slots`` positions.

    Each buy takes 1/``slots`` of the account (free EUR plus the cost of the open positions)
    or the free EUR left, whichever is smaller; a signal is skipped while every slot is in
    use. With one slot it is :func:`one_at_a_time`, compounded.
    """
    if slots < 1:
        raise ValueError("slots must be >= 1")
    cash, peak, drawdown = 1.0, 1.0, 0.0
    taken: list[BotBacktestTrade] = []
    held: list[tuple[BotBacktestTrade, float]] = []  # (trade, EUR put in)

    def close_until(moment: datetime | None) -> None:
        nonlocal cash, peak, drawdown
        for item in sorted(held, key=lambda h: (h[0].exit_time, h[0].pair)):
            t, amount = item
            if moment is not None and t.exit_time >= moment:
                continue
            held.remove(item)
            cash += amount * (1 + t.return_pct / 100)
            equity = cash + sum(a for _, a in held)
            peak = max(peak, equity)
            drawdown = max(drawdown, 1 - equity / peak)

    for t in sorted(trades, key=lambda t: (t.entry_time, t.pair)):
        close_until(t.entry_time)
        if len(held) >= slots:
            continue
        amount = min(cash, (cash + sum(a for _, a in held)) / slots)
        if amount <= 0:
            continue
        cash -= amount
        held.append((t, amount))
        taken.append(t)
    close_until(None)
    return Portfolio(slots, taken, (cash - 1) * 100, drawdown * 100)


def stats(trades: Iterable[BotBacktestTrade]) -> Stats:
    ordered = sorted(trades, key=lambda t: (t.exit_time, t.pair))
    if not ordered:
        return Stats(0, 0, 0.0, None, 0.0, 0.0, 0, 0.0)
    returns = [t.return_pct for t in ordered]
    gains = sum(r for r in returns if r > 0)
    losses = -sum(r for r in returns if r <= 0)
    equity = peak = 1.0
    drawdown = 0.0
    streak = worst = 0
    for r in returns:
        equity *= 1 + r / 100
        peak = max(peak, equity)
        drawdown = max(drawdown, 1 - equity / peak)
        streak = streak + 1 if r <= 0 else 0
        worst = max(worst, streak)
    return Stats(
        trades=len(ordered),
        wins=sum(r > 0 for r in returns),
        avg_return_pct=sum(returns) / len(returns),
        profit_factor=gains / losses if losses > 0 else None,
        compounded_pct=(equity - 1) * 100,
        max_drawdown_pct=drawdown * 100,
        max_losing_streak=worst,
        avg_bars_held=sum(t.bars_held for t in ordered) / len(ordered),
    )


def by_regime(trades: Iterable[BotBacktestTrade]) -> dict[str, Stats]:
    groups: dict[str, list[BotBacktestTrade]] = {r: [] for r in REGIMES}
    for t in trades:
        groups[t.regime].append(t)
    return {r: stats(ts) for r, ts in groups.items()}


def by_pair(trades: Iterable[BotBacktestTrade]) -> dict[str, Stats]:
    groups: dict[str, list[BotBacktestTrade]] = {}
    for t in trades:
        groups.setdefault(t.pair, []).append(t)
    return {p: stats(ts) for p, ts in groups.items()}


# --- data -----------------------------------------------------------------------------


async def universe(okx: HistoryData, params: BotParams) -> list[str]:
    """Live EUR pairs that pass today's 24 h volume rule, most traded first."""
    live = {
        i.inst_id
        for i in await okx.instruments("SPOT")
        if tradable_pair(i.inst_id, i.state, i.category)
    }
    tickers = [
        t
        for t in await okx.tickers("SPOT")
        if t.inst_id in live
        and t.last > 0
        and (not params.use_volume or t.volume_24h_quote >= params.min_volume_eur)
    ]
    return [t.inst_id for t in sorted(tickers, key=lambda t: t.volume_24h_quote, reverse=True)]


async def history(
    okx: HistoryData,
    pair: str,
    bar: str,
    first: datetime,
    store: CandleStore | None = None,
    *,
    now: datetime | None = None,
) -> pd.DataFrame:
    """Closed candles of ``pair`` from ``first`` on, cached in ``store`` when given."""
    cached = store.load(pair, bar) if store else candles_to_frame([])
    step = timedelta(minutes=BAR_MINUTES[bar])
    end = now or datetime.now(UTC)
    if not cached.empty and cached.index[0] <= pd.Timestamp(first):
        since = cached.index[-1].to_pydatetime()
    else:
        since, cached = first, candles_to_frame([])
    count = int((end - since) / step) + 2
    fresh = candles_to_frame(await okx.candles(pair, bar, count=count, since=since))
    frame = pd.concat([cached, fresh])
    frame = frame[~frame.index.duplicated(keep="last")].sort_index()
    if store and not frame.empty:
        store.save(pair, bar, frame)
    return frame[frame.index >= pd.Timestamp(first)]


async def run_backtest(
    okx: HistoryData,
    params: BotParams,
    *,
    days: float = 30,
    pairs: list[str] | None = None,
    costs: Costs | None = None,
    store: CandleStore | None = None,
    concurrency: int = 4,
    now: datetime | None = None,
    progress: Callable[[str], None] | None = None,
) -> BacktestResult:
    end = now or datetime.now(UTC)
    start = end - timedelta(days=days)
    # Extra candles before the start so every indicator is warm on the first day.
    warm = BAR_MINUTES[params.bar] * (params.warmup + 10)
    if params.use_htf or params.use_btc:
        warm = max(warm, BAR_MINUTES[params.htf_bar] * (params.htf_warmup + 2))
    first = start - timedelta(minutes=warm)
    names = pairs or await universe(okx, params)
    semaphore = asyncio.Semaphore(max(1, concurrency))
    errors: list[str] = []
    every: list[BotBacktestTrade] = []
    still_open = 0
    market: dict[str, float] = {}

    async def one(pair: str) -> tuple[str, pd.DataFrame | None]:
        async with semaphore:
            if progress:
                progress(pair)
            try:
                return pair, await history(okx, pair, params.bar, first, store, now=end)
            except Exception as exc:
                errors.append(f"{pair}: {exc}")
                return pair, None

    btc: pd.DataFrame | None = None
    if params.use_btc:
        _, btc = await one(BTC_PAIR)
    for pair, frame in await asyncio.gather(*(one(p) for p in names)):
        if frame is None or len(frame) < params.warmup:
            continue
        trades, is_open = simulate(pair, frame, params, costs or Costs(), start=start, btc=btc)
        period = frame[frame.index >= pd.Timestamp(start)]["close"]
        if len(period) > 1:
            market[pair] = (float(period.iloc[-1]) / float(period.iloc[0]) - 1) * 100
        every += trades
        still_open += is_open
    return BacktestResult(
        bar=params.bar,
        start=start,
        end=end,
        pairs=names,
        trades=sorted(every, key=lambda t: t.entry_time),
        open_at_end=still_open,
        errors=errors,
        market=market,
    )
