"""Scan every OKX spot EUR pair and keep the ones that pass every enabled rule.

Rules are evaluated on the last *closed* candle only: the open one would change the
answer until it closes. The suggested entry is the last traded price at scan time; the
order itself is a market buy, checked against this price when the user confirms.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

import pandas as pd
import structlog

from ha_trading_helper import indicators as ind
from ha_trading_helper.bot.params import BTC_PAIR, CANDLES, BotParams, tradable_pair
from ha_trading_helper.data.store import candles_to_frame
from ha_trading_helper.okx.models import Candle, Instrument, Ticker

log = structlog.get_logger(__name__)


class MarketData(Protocol):
    async def instruments(self, inst_type: str = "SPOT") -> list[Instrument]: ...
    async def tickers(self, inst_type: str = "SPOT") -> list[Ticker]: ...
    async def recent_candles(
        self, inst_id: str, bar: str = "4H", limit: int = 300
    ) -> list[Candle]: ...


@dataclass(frozen=True)
class Check:
    key: str
    label: str
    ok: bool
    detail: str


@dataclass
class Evaluation:
    pair: str
    candle: datetime | None
    close: float
    checks: list[Check]
    values: dict[str, float] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return bool(self.checks) and all(c.ok for c in self.checks)

    @property
    def score(self) -> int:
        return sum(c.ok for c in self.checks)

    @property
    def failed(self) -> list[Check]:
        return [c for c in self.checks if not c.ok]


@dataclass
class Suggestion:
    pair: str
    entry: float  # last price at scan time
    take_profit: float
    stop_loss: float
    volume_eur: float
    evaluation: Evaluation

    @property
    def base(self) -> str:
        return self.pair.split("-")[0]


@dataclass
class ScanResult:
    started: datetime
    finished: datetime
    bar: str
    scanned: int  # pairs with enough candles that were evaluated
    universe: int  # live EUR pairs before the volume filter
    suggestions: list[Suggestion]
    near: list[Evaluation]  # one rule short, for context
    errors: list[str]


def _fmt(value: float, digits: int = 1) -> str:
    return f"{value:.{digits}f}".replace(".", ",")


def trend(frame: pd.DataFrame, period: int, rising: bool) -> pd.DataFrame:
    """Higher-timeframe trend on every closed candle: ``close``, ``ema`` and ``ok`` (close
    above the EMA and, when ``rising``, the EMA above its previous value)."""
    close = frame["close"].astype(float)
    ema = ind.ema(close, period)
    ok = close > ema
    if rising:
        ok &= ema > ema.shift(1)
    return pd.DataFrame({"close": close, "ema": ema, "ok": ok}, index=frame.index)


def trend_check(key: str, who: str, frame: pd.DataFrame | None, params: BotParams) -> Check:
    rising = " y subiendo" if params.htf_rising else ""
    label = f"{who}{params.htf_bar}: precio > EMA {params.htf_ema_period}{rising}"
    count = 0 if frame is None else len(frame)
    if frame is None or count < params.htf_warmup:
        detail = f"{count} velas de {params.htf_bar}; hacen falta {params.htf_warmup}"
        return Check(key, label, False, detail)
    t = trend(frame, params.htf_ema_period, params.htf_rising)
    last, prev = t.iloc[-1], t.iloc[-2]
    slope = "sube" if last["ema"] > prev["ema"] else "baja"
    detail = f"{last['close']:.6g} frente a {last['ema']:.6g} (EMA {slope})"
    return Check(key, label, bool(last["ok"]), detail)


def evaluate(
    pair: str,
    frame: pd.DataFrame,
    params: BotParams,
    volume_eur: float,
    *,
    htf: pd.DataFrame | None = None,
    btc: pd.DataFrame | None = None,
) -> Evaluation:
    """Check the rules on the last row of ``frame`` (closed candles, oldest first).

    ``htf`` and ``btc`` are closed candles of the higher timeframe (``params.htf_bar``) of
    the pair and of BTC, used only when those rules are enabled.
    """
    checks: list[Check] = []
    values: dict[str, float] = {"volume_eur": volume_eur}
    if frame.empty:
        return Evaluation(pair, None, math.nan, [Check("data", "Datos", False, "sin velas")])
    close, high, low = frame["close"], frame["high"], frame["low"]
    last = float(close.iloc[-1])
    values["close"] = last

    if len(frame) < params.warmup:
        detail = f"{len(frame)} velas cerradas; hacen falta {params.warmup}"
        return Evaluation(pair, frame.index[-1], last, [Check("data", "Datos", False, detail)])

    if params.use_ema:
        ema = float(ind.ema(close, params.ema_period).iloc[-1])
        values["ema"] = ema
        checks.append(
            Check(
                "ema",
                f"Precio > EMA {params.ema_period}",
                last > ema,
                f"{last:.6g} frente a {ema:.6g}",
            )
        )

    if params.use_rsi:
        rsi = ind.rsi(close, params.rsi_period)
        now, prev = float(rsi.iloc[-1]), float(rsi.iloc[-2])
        values["rsi"], values["rsi_prev"] = now, prev
        ok = now >= params.rsi_min and (now > prev or not params.rsi_rising)
        rising = " y subiendo" if params.rsi_rising else ""
        checks.append(
            Check(
                "rsi",
                f"RSI {params.rsi_period} ≥ {_fmt(params.rsi_min, 0)}{rising}",
                ok,
                f"{_fmt(now)} (antes {_fmt(prev)})",
            )
        )

    if params.use_stoch:
        st = ind.stochastic(high, low, close, params.stoch_k, params.stoch_smooth_k, params.stoch_d)
        k, d = float(st["k"].iloc[-1]), float(st["d"].iloc[-1])
        values["stoch_k"], values["stoch_d"] = k, d
        ok = k > params.stoch_min and (k > d or not params.stoch_k_above_d)
        above = " y %K > %D" if params.stoch_k_above_d else ""
        checks.append(
            Check(
                "stoch",
                f"Estocástico %K > {_fmt(params.stoch_min, 0)}{above}",
                ok,
                f"%K {_fmt(k)} · %D {_fmt(d)}",
            )
        )

    if params.use_macd:
        m = ind.macd(close, params.macd_fast, params.macd_slow, params.macd_signal)
        line, signal = float(m["macd"].iloc[-1]), float(m["signal"].iloc[-1])
        values["macd"], values["macd_signal"] = line, signal
        checks.append(
            Check(
                "macd",
                f"MACD ({params.macd_fast}, {params.macd_slow}) > señal",
                line > signal,
                f"{line:.4g} frente a {signal:.4g}",
            )
        )

    if params.use_volume:
        checks.append(
            Check(
                "volume",
                f"Volumen 24 h ≥ {params.min_volume_eur:,.0f} €".replace(",", "."),
                volume_eur >= params.min_volume_eur,
                f"{volume_eur:,.0f} €".replace(",", "."),
            )
        )

    if params.use_htf:
        checks.append(trend_check("htf", "", htf, params))
    if params.use_btc:
        checks.append(trend_check("btc", "BTC ", btc, params))

    # Any NaN means an indicator had no value: never pass on missing data.
    checks = [
        c
        if not any(math.isnan(v) for v in values.values())
        else Check(c.key, c.label, False, c.detail)
        for c in checks
    ]
    return Evaluation(pair, frame.index[-1], last, checks, values)


def suggestion(evaluation: Evaluation, ticker: Ticker, params: BotParams) -> Suggestion:
    entry = ticker.last or evaluation.close
    return Suggestion(
        pair=evaluation.pair,
        entry=entry,
        take_profit=entry * (1 + params.take_profit_pct / 100),
        stop_loss=entry * (1 - params.stop_loss_pct / 100),
        volume_eur=ticker.volume_24h_quote,
        evaluation=evaluation,
    )


def closed_frame(candles: list[Candle]) -> pd.DataFrame:
    return candles_to_frame([c for c in candles if c.confirmed])


async def scan(
    okx: MarketData,
    params: BotParams,
    *,
    concurrency: int = 8,
    now: datetime | None = None,
) -> ScanResult:
    started = now or datetime.now(UTC)
    instruments = await okx.instruments("SPOT")
    live = {i.inst_id for i in instruments if tradable_pair(i.inst_id, i.state, i.category)}
    tickers = {t.inst_id: t for t in await okx.tickers("SPOT") if t.inst_id in live}
    # The volume rule is cheap to apply before downloading candles.
    candidates = [
        t
        for t in tickers.values()
        if t.last > 0 and (not params.use_volume or t.volume_24h_quote >= params.min_volume_eur)
    ]

    semaphore = asyncio.Semaphore(max(1, concurrency))
    errors: list[str] = []
    btc: pd.DataFrame | None = None
    if params.use_btc:  # one request for every pair
        try:
            btc = closed_frame(await okx.recent_candles(BTC_PAIR, params.htf_bar, CANDLES))
        except Exception as exc:
            errors.append(f"{BTC_PAIR} {params.htf_bar}: {exc}")

    async def one(ticker: Ticker) -> Evaluation | None:
        htf: pd.DataFrame | None = None
        async with semaphore:
            try:
                candles = await okx.recent_candles(ticker.inst_id, params.bar, CANDLES)
                if params.use_htf:
                    htf = closed_frame(
                        await okx.recent_candles(ticker.inst_id, params.htf_bar, CANDLES)
                    )
            except Exception as exc:
                errors.append(f"{ticker.inst_id}: {exc}")
                return None
        return evaluate(
            ticker.inst_id,
            closed_frame(candles),
            params,
            ticker.volume_24h_quote,
            htf=htf,
            btc=btc,
        )

    results = [e for e in await asyncio.gather(*(one(t) for t in candidates)) if e]
    evaluated = [e for e in results if not any(c.key == "data" for c in e.checks)]
    suggestions = sorted(
        (suggestion(e, tickers[e.pair], params) for e in evaluated if e.passed),
        key=lambda s: s.volume_eur,
        reverse=True,
    )
    near = sorted(
        (e for e in evaluated if not e.passed and len(e.failed) == 1),
        key=lambda e: e.values.get("volume_eur", 0.0),
        reverse=True,
    )
    log.info(
        "bot_scan",
        universe=len(live),
        candidates=len(candidates),
        evaluated=len(evaluated),
        suggestions=len(suggestions),
        errors=len(errors),
    )
    return ScanResult(
        started=started,
        finished=datetime.now(UTC),
        bar=params.bar,
        scanned=len(evaluated),
        universe=len(live),
        suggestions=suggestions,
        near=near,
        errors=errors,
    )
