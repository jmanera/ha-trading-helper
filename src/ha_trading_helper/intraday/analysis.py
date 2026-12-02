"""On-demand analysis of one OKX USDC pair: trend on four timeframes and a long plan.

Pure functions over closed candles. The plan is a fixed recipe, not a measured rule:
the paper follow-up in ``plans.py`` is what says, over time, whether it is any good.

Recipe
------
- Trend per timeframe (15 min, 1 h, 4 h, 1 day) from five votes: close vs EMA 50,
  EMA 20 vs EMA 50, EMA 50 vs EMA 200, sign of the MACD histogram and +DI vs -DI.
  At least 75 % of the votes one way is a trend; ADX(14) under 20 is always "lateral".
- Direction from 4 h and 1 day, timing on 1 h. Spot only buys, so a bearish background
  means "wait", never a short.
- Entry on 1 h: at market if the trend is up and the price is not stretched; a limit at
  the EMA 20 if it is (more than 1 ATR above it, or RSI > 70); a stop above the high of
  the last 20 candles if 1 h has no trend yet.
- Stop: the lower of 1.5 ATR under the entry and 0.25 ATR under the low of the last
  10 candles, but never more than 3 ATR away. TP1 at 1.5 R (half), TP2 at 3 R, or a
  trailing stop 3 ATR under the high for the second half once TP1 is hit.
"""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

import pandas as pd

from ha_trading_helper import indicators as ind
from ha_trading_helper.strategy.explain import fmt

QUOTE = "USDC"
TIMEFRAMES = ("15m", "1H", "4H", "1D")
NAMES = {"15m": "15 min", "1H": "1 h", "4H": "4 h", "1D": "1 día"}
MIN_CANDLES = 60  # EMA 50 plus some room; fewer and the timeframe is "sin datos"

ADX_FLAT = 20.0
TREND_SHARE = 0.75
STRETCH_ATR = 1.0
RSI_HOT = 70.0
BREAKOUT_LOOKBACK = 20
SWING_LOOKBACK = 10
STOP_ATR = 1.5
SWING_PAD_ATR = 0.25
MAX_STOP_ATR = 3.0
TP1_R = 1.5
TP2_R = 3.0
TRAIL_ATR = 3.0
ORDER_VALID = timedelta(hours=12)  # a limit / stop entry not filled by then is dropped

ALCISTA, BAJISTA, LATERAL, SIN_DATOS = "alcista", "bajista", "lateral", "sin datos"
_PAIR = re.compile(r"^([A-Z0-9]{1,15})(?:[-/ ]?([A-Z]{3,5}))?$")


class AnalysisError(ValueError):
    """The request cannot be analysed (bad symbol, unknown pair, no data)."""


def normalize_pair(text: str) -> str:
    """'sol', 'SOL-USDC', 'sol/usdc' or 'SOLUSDC' -> 'SOL-USDC'."""
    raw = text.strip().upper()
    if raw.endswith(QUOTE) and len(raw) > len(QUOTE) and raw[-len(QUOTE) - 1] not in "-/ ":
        raw = f"{raw[: -len(QUOTE)]}-{QUOTE}"
    m = _PAIR.match(raw)
    if not m:
        raise AnalysisError(f"«{text.strip()}» no parece una moneda (ejemplo: SOL).")
    base, quote = m.group(1), m.group(2)
    if quote is not None and quote != QUOTE:
        raise AnalysisError(f"Solo se analizan pares en {QUOTE} (pedido: {base}-{quote}).")
    if base == QUOTE:
        raise AnalysisError(f"{QUOTE} es la moneda de cotización; indica otra moneda.")
    return f"{base}-{QUOTE}"


def _num(value: Any) -> float | None:
    v = float(value)
    return v if math.isfinite(v) else None


@dataclass
class TrendView:
    bar: str
    trend: str
    ups: int = 0
    votes: int = 0
    close: float | None = None
    ema20: float | None = None
    ema50: float | None = None
    ema200: float | None = None
    rsi: float | None = None
    adx: float | None = None
    macd_hist: float | None = None
    atr: float | None = None
    high_20: float | None = None  # highest high of the 20 candles before the last
    swing_low: float | None = None  # lowest low of the last 10 candles
    reasons: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return NAMES[self.bar]


def trend_view(bar: str, frame: pd.DataFrame) -> TrendView:
    """Trend of the closed candles in ``frame`` as seen at its last candle."""
    if len(frame) < MIN_CANDLES:
        return TrendView(bar, SIN_DATOS, reasons=[f"solo {len(frame)} velas cerradas"])
    high, low = frame["high"].astype(float), frame["low"].astype(float)
    close = frame["close"].astype(float)
    e20, e50, e200 = ind.ema(close, 20), ind.ema(close, 50), ind.ema(close, 200)
    dmi = ind.adx(high, low, close)
    last = {
        "close": _num(close.iloc[-1]),
        "ema20": _num(e20.iloc[-1]),
        "ema50": _num(e50.iloc[-1]),
        "ema200": _num(e200.iloc[-1]),
        "rsi": _num(ind.rsi(close).iloc[-1]),
        "adx": _num(dmi["adx"].iloc[-1]),
        "macd_hist": _num(ind.macd(close)["hist"].iloc[-1]),
        "atr": _num(ind.atr(high, low, close).iloc[-1]),
        "high_20": _num(ind.donchian_high(high, BREAKOUT_LOOKBACK).iloc[-1]),
        "swing_low": _num(low.iloc[-SWING_LOOKBACK:].min()),
    }
    plus, minus = _num(dmi["plus_di"].iloc[-1]), _num(dmi["minus_di"].iloc[-1])
    c, a, b, d = last["close"], last["ema20"], last["ema50"], last["ema200"]
    checks: list[tuple[bool | None, str, str]] = [
        (None if c is None or b is None else c > b, "precio sobre EMA 50", "precio bajo EMA 50"),
        (None if a is None or b is None else a > b, "EMA 20 sobre EMA 50", "EMA 20 bajo EMA 50"),
        (None if b is None or d is None else b > d, "EMA 50 sobre EMA 200", "EMA 50 bajo EMA 200"),
        (None if last["macd_hist"] is None else last["macd_hist"] > 0,
         "MACD positivo", "MACD negativo"),
        (None if plus is None or minus is None else plus > minus, "+DI domina", "-DI domina"),
    ]  # fmt: skip
    votes = [(ok, yes if ok else no) for ok, yes, no in checks if ok is not None]
    ups = sum(1 for ok, _ in votes if ok)
    share = ups / len(votes) if votes else 0.5
    adx = last["adx"]
    if adx is not None and adx < ADX_FLAT:
        trend = LATERAL
    elif share >= TREND_SHARE:
        trend = ALCISTA
    elif share <= 1 - TREND_SHARE:
        trend = BAJISTA
    else:
        trend = LATERAL
    reasons = [text for _, text in votes]
    if adx is not None:
        reasons.append(f"ADX {fmt(adx, 0)}" + (" (sin fuerza)" if adx < ADX_FLAT else ""))
    return TrendView(bar, trend, ups, len(votes), reasons=reasons, **last)


@dataclass
class Plan:
    """What to do with the pair now. Prices in USDC; ``kind`` is 'esperar' or an entry."""

    kind: str  # mercado | retroceso | ruptura | esperar
    title: str
    reason: str
    entry: float | None = None
    stop: float | None = None
    tp1: float | None = None
    tp2: float | None = None
    trail: float | None = None  # trailing distance in USDC (3 ATR of 1 h)
    valid_until: datetime | None = None
    watch: float | None = None  # level that would change a "wait"
    warnings: list[str] = field(default_factory=list)

    @property
    def actionable(self) -> bool:
        return self.kind != "esperar"

    @property
    def risk_pct(self) -> float | None:
        if self.entry is None or self.stop is None:
            return None
        return (self.entry - self.stop) / self.entry * 100


@dataclass
class Analysis:
    pair: str
    time: datetime
    price: float
    views: dict[str, TrendView]
    plan: Plan

    def summary(self) -> str:
        p = self.plan
        if not p.actionable:
            return f"{self.pair}: {p.title}"
        return f"{self.pair}: {p.title} en {fmt(p.entry or 0)}"


def _round(value: float) -> float:
    """Six significant digits: enough for any OKX tick without float noise."""
    if value == 0 or not math.isfinite(value):
        return value
    return round(value, 5 - math.floor(math.log10(abs(value))))


def _levels(entry: float, h1: TrendView) -> tuple[float, float, float, float]:
    atr = h1.atr or 0.0
    stop = entry - STOP_ATR * atr
    if h1.swing_low is not None:
        stop = min(stop, h1.swing_low - SWING_PAD_ATR * atr)
    stop = max(stop, entry - MAX_STOP_ATR * atr)
    risk = entry - stop
    return stop, entry + TP1_R * risk, entry + TP2_R * risk, TRAIL_ATR * atr


def make_plan(views: dict[str, TrendView], price: float, now: datetime) -> Plan:
    m15, h1, h4, d1 = (views[b] for b in TIMEFRAMES)
    if h1.trend == SIN_DATOS or h1.atr is None or h1.atr <= 0:
        why = "Hacen falta al menos 60 velas cerradas de 1 h para calcular los niveles."
        return Plan("esperar", "Sin datos suficientes", why)
    if h4.trend == BAJISTA or (d1.trend == BAJISTA and h4.trend != ALCISTA):
        where = "4 h" if h4.trend == BAJISTA else "1 día"
        return Plan(
            "esperar", "Esperar: tendencia de fondo bajista",
            f"La tendencia de {where} es bajista y en spot solo se puede comprar. "
            "Vuelve a analizar si el precio recupera la EMA 50 de 4 h.",
            watch=_round(h4.ema50) if h4.ema50 is not None else None,
        )  # fmt: skip
    if ALCISTA not in (h4.trend, h1.trend):
        return Plan(
            "esperar", "Esperar: sin tendencia clara",
            f"Ni 4 h ({h4.trend}) ni 1 h ({h1.trend}) marcan subida. "
            "Una ruptura del máximo de 1 h cambiaría el panorama.",
            watch=_round(h1.high_20) if h1.high_20 is not None else None,
        )  # fmt: skip

    atr = h1.atr
    hot = h1.rsi is not None and h1.rsi > RSI_HOT
    if h1.trend == ALCISTA and h1.ema20 is not None:
        stretched = price - h1.ema20 > STRETCH_ATR * atr
        if stretched or hot:
            kind, entry = "retroceso", min(h1.ema20, price)
            title = "Comprar en retroceso (orden limitada)"
            why = "precio estirado sobre la EMA 20" if stretched else "RSI de 1 h sobre 70"
            reason = f"1 h alcista pero con {why}: mejor esperar a que vuelva a la EMA 20 de 1 h."
        else:
            kind, entry = "mercado", price
            title = "Comprar a mercado"
            reason = "1 h alcista y el precio cerca de su EMA 20: entrada al precio actual."
    else:
        kind, entry = "ruptura", max(h1.high_20 or price, price)
        title = "Comprar en ruptura (orden stop)"
        reason = (
            f"4 h alcista pero 1 h {h1.trend}: entrar solo si supera el máximo de las "
            "últimas 20 velas de 1 h."
        )
    stop, tp1, tp2, trail = _levels(entry, h1)

    warnings = []
    if d1.trend == BAJISTA:
        warnings.append("La diaria es bajista: la operación va contra la tendencia mayor.")
    if m15.trend == BAJISTA and kind == "mercado":
        warnings.append("En 15 min todavía baja: puede convenir esperar a que gire.")
    if hot and kind != "retroceso":
        warnings.append("RSI de 1 h sobre 70: sobrecompra.")
    if h4.high_20 is not None and entry < h4.high_20 < tp1:
        warnings.append(f"Máximo reciente de 4 h en {fmt(h4.high_20)}, antes del TP1.")
    if (entry - stop) / entry > 0.08:
        warnings.append("Stop a más del 8 %: volatilidad alta, ajusta el tamaño de la posición.")

    return Plan(
        kind, title, reason,
        entry=_round(entry), stop=_round(stop), tp1=_round(tp1), tp2=_round(tp2),
        trail=_round(trail), valid_until=None if kind == "mercado" else now + ORDER_VALID,
        warnings=warnings,
    )  # fmt: skip


def analyze(pair: str, frames: dict[str, pd.DataFrame], price: float, now: datetime) -> Analysis:
    """``frames``: closed candles per timeframe; ``price``: the latest traded price."""
    if not price > 0:
        raise AnalysisError(f"{pair}: OKX no devuelve precio.")
    views = {b: trend_view(b, frames.get(b, pd.DataFrame())) for b in TIMEFRAMES}
    return Analysis(pair, now, price, views, make_plan(views, price, now))


def headline(views: dict[str, TrendView]) -> str:
    """'Alcista en 4 h y 1 día; lateral en 15 min y 1 h'."""
    groups: dict[str, list[str]] = {}
    for b in TIMEFRAMES:
        groups.setdefault(views[b].trend, []).append(NAMES[b])
    parts = []
    for trend in (ALCISTA, BAJISTA, LATERAL, SIN_DATOS):
        if trend in groups:
            names = groups[trend]
            joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " y " + names[-1]
            parts.append(f"{trend} en {joined}")
    text = "; ".join(parts)
    return text[:1].upper() + text[1:]


def as_dict(a: Analysis, tracked_id: int | None = None) -> dict[str, Any]:
    """Attributes for Home Assistant (Spanish keys, rounded numbers)."""

    def r(v: float | None, n: int = 2) -> float | None:
        return None if v is None else round(v, n)

    p = a.plan
    plan: dict[str, Any] = {
        "accion": p.kind, "titulo": p.title, "motivo": p.reason, "avisos": p.warnings,
        "entrada": p.entry, "stop": p.stop, "tp1": p.tp1, "tp2": p.tp2,
        "trailing": p.trail, "nivel_a_vigilar": p.watch,
        "valida_hasta": p.valid_until.isoformat() if p.valid_until else None,
        "seguimiento_id": tracked_id,
    }  # fmt: skip
    if p.actionable and p.entry and p.stop and p.tp1 and p.tp2:
        plan.update(
            riesgo_pct=r(p.risk_pct),
            tp1_pct=r((p.tp1 / p.entry - 1) * 100),
            tp2_pct=r((p.tp2 / p.entry - 1) * 100),
            trailing_pct=r((p.trail or 0) / p.entry * 100),
        )
    views = []
    for b in TIMEFRAMES:
        v = asdict(a.views[b])
        views.append(
            {
                "velas": b, "nombre": NAMES[b], "tendencia": v["trend"],
                "votos": f"{v['ups']}/{v['votes']}", "rsi": r(v["rsi"], 1),
                "adx": r(v["adx"], 1), "atr": v["atr"], "ema20": v["ema20"],
                "ema50": v["ema50"], "ema200": v["ema200"], "motivos": v["reasons"],
            }
        )  # fmt: skip
    return {
        "par": a.pair, "hora": a.time.isoformat(), "precio": a.price,
        "resumen": a.summary(), "tendencias": headline(a.views),
        "temporalidades": views, "plan": plan,
        "aviso_legal": "Niveles calculados con una receta fija; no es asesoramiento financiero.",
    }  # fmt: skip
