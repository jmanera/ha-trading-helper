"""Paper follow-up of the plans the analysis hands out, replayed on 15 min candles.

Each plan is replayed from scratch on the closed 15 min candles after it was made, so
nothing but the plan itself needs storing until it ends. Same conservative fills as the
measured rules: the stop is checked before any target inside a candle, market and stop
orders pay slippage, and every fill pays the fee.

Management: half the position leaves at TP1 and the stop of the other half moves to the
entry. That half then leaves either at TP2 (``fijo``) or on a trailing stop 3 ATR under
the highest high (``trailing``). Both variants are followed on the same candles, so the
two ways of closing can be compared. A plan ends at the latest 72 h after it was made.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import pandas as pd

from ha_trading_helper.intraday.paper import FEE, SLIPPAGE

MAX_LIFE = timedelta(hours=72)
BAR = "15m"

PENDIENTE, ABIERTA, CERRADA, CADUCADA = "pendiente", "abierta", "cerrada", "caducada"


@dataclass
class TrackedPlan:
    pair: str
    created: datetime
    kind: str  # mercado | retroceso | ruptura
    entry: float
    stop: float
    tp1: float
    tp2: float
    trail: float
    valid_until: datetime | None = None
    id: int | None = None
    # outcome, recomputed on every replay
    status: str = PENDIENTE
    fill: float = 0.0
    fill_time: datetime | None = None
    tp1_hit: bool = False
    exits: dict[str, str] = field(default_factory=dict)  # leg -> reason
    r_fixed: float = 0.0
    r_trailing: float = 0.0
    pct_fixed: float = 0.0
    pct_trailing: float = 0.0
    end_time: datetime | None = None


def ci95(xs: list[float]) -> tuple[float, float]:
    """95 % interval of the mean (normal approximation); a point with fewer than 2 values."""
    n = len(xs)
    mean = sum(xs) / n if n else 0.0
    if n < 2:
        return mean, mean
    half = 1.96 * math.sqrt(sum((x - mean) ** 2 for x in xs) / (n - 1)) / math.sqrt(n)
    return mean - half, mean + half


def _leg(fill: float, price: float, *, slip: bool) -> float:
    """Net result of one leg as a fraction of the fill."""
    exit_price = price * (1 - SLIPPAGE) if slip else price
    return (exit_price - fill - FEE * (fill + exit_price)) / fill


def replay(plan: TrackedPlan, candles: pd.DataFrame, now: datetime) -> TrackedPlan:
    """Outcome of ``plan`` after the closed 15 min ``candles`` (open time index)."""
    p = TrackedPlan(**{k: getattr(plan, k) for k in (
        "pair", "created", "kind", "entry", "stop", "tp1", "tp2", "trail", "valid_until", "id",
    )})  # fmt: skip
    end_at = p.created + MAX_LIFE
    rows = candles[candles.index >= pd.Timestamp(p.created)]
    stop = p.stop
    highest = 0.0
    legs: dict[str, float] = {}  # tp1 | fijo | trailing -> net fraction
    for ts, bar in zip(rows.index, rows.to_dict("records"), strict=True):
        when = ts.to_pydatetime()
        o, h, lo, c = (float(bar[k]) for k in ("open", "high", "low", "close"))
        first = False
        if p.status == PENDIENTE:
            if p.valid_until is not None and when >= p.valid_until:
                p.status, p.end_time = CADUCADA, when
                break
            if p.kind == "mercado":
                p.fill = o * (1 + SLIPPAGE)
            elif p.kind == "retroceso" and lo <= p.entry:
                p.fill = min(o, p.entry)  # a limit buy fills at its price or better
            elif p.kind == "ruptura" and h >= p.entry:
                p.fill = max(o, p.entry) * (1 + SLIPPAGE)
            else:
                continue
            p.status, p.fill_time, first, highest = ABIERTA, when, True, p.fill
            if p.fill <= stop:  # gapped through the stop on the way in
                for leg in ("tp1", "fijo", "trailing"):
                    legs[leg] = _leg(p.fill, p.fill, slip=True)
                    p.exits[leg] = "stop"
                p.end_time = when
                break
        trail_stop = max(stop, highest - p.trail) if p.tp1_hit else stop
        stops = {"tp1": stop, "fijo": stop, "trailing": trail_stop}
        for leg, level in stops.items():
            if leg not in legs and lo <= level:
                legs[leg] = _leg(p.fill, level if first else min(o, level), slip=True)
                p.exits[leg] = "trailing" if leg == "trailing" and level > stop else (
                    "entrada" if p.tp1_hit else "stop"
                )  # fmt: skip
        if "tp1" not in legs and h >= p.tp1:
            legs["tp1"] = _leg(p.fill, p.tp1, slip=False)
            p.exits["tp1"], p.tp1_hit = "tp1", True
            stop = max(stop, p.fill)  # the rest is now risk free
        if p.tp1_hit and "fijo" not in legs and h >= p.tp2:
            legs["fijo"] = _leg(p.fill, p.tp2, slip=False)
            p.exits["fijo"] = "tp2"
        highest = max(highest, h)
        if len(legs) == 3:
            p.end_time = when
            break
        if when + timedelta(minutes=15) >= end_at:
            for leg in ("tp1", "fijo", "trailing"):
                if leg not in legs:
                    legs[leg] = _leg(p.fill, c, slip=True)
                    p.exits[leg] = "tiempo"
            p.end_time = when
            break
    else:
        if p.status == PENDIENTE and now >= (p.valid_until or end_at):
            p.status, p.end_time = CADUCADA, now
    if p.status == ABIERTA and len(legs) == 3:
        p.status = CERRADA
    if p.fill > 0 and "tp1" in legs:
        risk = (p.fill - p.stop) / p.fill
        fixed = (legs["tp1"] + legs.get("fijo", 0.0)) / 2
        trailing = (legs["tp1"] + legs.get("trailing", 0.0)) / 2
        if p.status == CERRADA:
            p.pct_fixed, p.pct_trailing = fixed * 100, trailing * 100
            if risk > 0:
                p.r_fixed, p.r_trailing = fixed / risk, trailing / risk
    return p


@dataclass(frozen=True)
class PlanStats:
    total: int
    pending: int
    open: int
    expired: int
    closed: int
    win_fixed: float
    win_trailing: float
    mean_r_fixed: float
    mean_r_trailing: float
    ci_r_fixed: tuple[float, float]
    ci_r_trailing: tuple[float, float]


def plan_stats(plans: list[TrackedPlan]) -> PlanStats:
    closed = [p for p in plans if p.status == CERRADA]
    fixed = [p.r_fixed for p in closed]
    trailing = [p.r_trailing for p in closed]

    def mean(xs: list[float]) -> float:
        return sum(xs) / len(xs) if xs else 0.0

    def win(xs: list[float]) -> float:
        return sum(1 for x in xs if x > 0) / len(xs) if xs else 0.0

    return PlanStats(
        total=len(plans),
        pending=sum(1 for p in plans if p.status == PENDIENTE),
        open=sum(1 for p in plans if p.status == ABIERTA),
        expired=sum(1 for p in plans if p.status == CADUCADA),
        closed=len(closed),
        win_fixed=win(fixed), win_trailing=win(trailing),
        mean_r_fixed=mean(fixed), mean_r_trailing=mean(trailing),
        ci_r_fixed=ci95(fixed), ci_r_trailing=ci95(trailing),
    )  # fmt: skip


def plan_row(p: TrackedPlan) -> dict[str, Any]:
    def r(v: float) -> float | None:
        return round(v, 3) if math.isfinite(v) else None

    row: dict[str, Any] = {
        "par": p.pair, "hora": p.created.isoformat(), "tipo": p.kind, "estado": p.status,
        "entrada": p.entry, "stop": p.stop, "tp1": p.tp1, "tp2": p.tp2,
    }  # fmt: skip
    if p.status == CERRADA:
        row.update(r_fijo=r(p.r_fixed), r_trailing=r(p.r_trailing),
                   pct_fijo=r(p.pct_fixed), pct_trailing=r(p.pct_trailing),
                   salidas=p.exits)  # fmt: skip
    return row
