"""The list of OKX crypto/USDC pairs with their price change over 15 min, 1 h, 4 h and 24 h,
their volume, the direction those changes point to and the sign of the 5-minute MACD.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pandas as pd
import structlog

from ha_trading_helper.data.universe import STABLE_BASES
from ha_trading_helper.indicators import macd
from ha_trading_helper.okx.client import OkxClient
from ha_trading_helper.okx.models import Candle

QUOTE = "USDC"
# Five-minute candles, the newest one still open: 3 = 15 min, 12 = 1 h, 48 = 4 h. One request
# brings the most OKX gives (300, 25 h), so the MACD (12, 26, 9) on them is well warmed up.
WINDOW_BAR = "5m"
WINDOW_BARS = 48
HOUR_BARS = 12
QUARTER_BARS = 3
CANDLES = 300
MACD_MIN_BARS = 26 + 9

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class Pair:
    inst_id: str
    last: float
    change_4h: float | None  # fraction
    volume_4h: float | None  # USDC
    volume_24h: float  # USDC
    change_24h: float | None = None  # fraction
    listed: int | None = None  # ms, first listing of the coin on OKX in any quote
    change_1h: float | None = None
    change_15m: float | None = None
    macd: float | None = None  # MACD line of the 5-minute closes, in price units

    @property
    def base(self) -> str:
        return self.inst_id.split("-", 1)[0]

    @property
    def trend(self) -> int | None:
        """1 up, -1 down: what most of the 24 h, 4 h, 1 h and 15 min changes do.

        A tie follows the shortest window, the most recent move. None without any change.
        """
        changes = [self.change_24h, self.change_4h, self.change_1h, self.change_15m]
        signs = [(c > 0) - (c < 0) for c in changes if c is not None and c != 0]
        if not signs:
            return None
        total = sum(signs)
        if total:
            return 1 if total > 0 else -1
        return signs[-1]


def window(candles: list[Candle]) -> tuple[float | None, float | None]:
    """(price change, quote volume) over the candles, oldest first."""
    if not candles or candles[0].open <= 0:
        return None, None
    change = candles[-1].close / candles[0].open - 1
    return change, sum(c.volume_quote for c in candles)


def macd_now(candles: list[Candle]) -> float | None:
    """The MACD line at the last candle, None with too little history."""
    if len(candles) < MACD_MIN_BARS:
        return None
    value = macd(pd.Series([c.close for c in candles]))["macd"].iloc[-1]
    return None if pd.isna(value) else float(value)


@dataclass(frozen=True)
class Recent:
    """What the five-minute candles of one pair say."""

    change_4h: float | None = None
    volume_4h: float | None = None
    change_1h: float | None = None
    change_15m: float | None = None
    macd: float | None = None


def recent(candles: list[Candle]) -> Recent:
    change_4h, volume_4h = window(candles[-WINDOW_BARS:])
    return Recent(
        change_4h,
        volume_4h,
        window(candles[-HOUR_BARS:])[0],
        window(candles[-QUARTER_BARS:])[0],
        macd_now(candles),
    )


async def load_pairs(okx: OkxClient) -> list[Pair]:
    """Live crypto pairs quoted in USDC (no stablecoins nor tokenised stocks), by 4h change."""
    instruments, tickers = await asyncio.gather(okx.instruments(), okx.tickers())
    live = {
        i.inst_id
        for i in instruments
        if i.is_crypto_live
        and i.inst_id.endswith(f"-{QUOTE}")
        and i.inst_id.split("-", 1)[0] not in STABLE_BASES
    }
    picked = [t for t in tickers if t.inst_id in live]
    listed: dict[str, int] = {}
    for i in instruments:
        base = i.inst_id.split("-", 1)[0]
        if i.list_time:
            listed[base] = min(listed.get(base, i.list_time), i.list_time)

    async def one(inst_id: str) -> Recent:
        try:
            return recent(await okx.recent_candles(inst_id, WINDOW_BAR, CANDLES))
        except Exception as exc:
            log.warning("pair_window_failed", inst_id=inst_id, error=str(exc))
            return Recent()

    windows = await asyncio.gather(*(one(t.inst_id) for t in picked))
    pairs = [
        Pair(
            t.inst_id,
            t.last,
            w.change_4h,
            w.volume_4h,
            t.volume_24h_quote,
            t.last / t.open_24h - 1 if t.open_24h and t.last else None,
            listed.get(t.inst_id.split("-", 1)[0]),
            w.change_1h,
            w.change_15m,
            w.macd,
        )
        for t, w in zip(picked, windows, strict=True)
    ]
    return sorted(
        pairs, key=lambda p: p.change_4h if p.change_4h is not None else -9.0, reverse=True
    )
