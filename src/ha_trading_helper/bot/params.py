"""Strategy parameters, editable from the panel and kept in a JSON file."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, Field, ValidationError, model_validator

QUOTE = "EUR"  # every pair the bot looks at, and the currency of the amounts

Bar = Literal["15m", "30m", "1H"]
BAR_MINUTES: dict[str, int] = {"15m": 15, "30m": 30, "1H": 60}
CANDLES = 300  # one OKX request; enough to warm up an EMA 100 and the MACD


class BotParams(BaseModel):
    bar: Bar = "15m"

    # Trend: close above the EMA
    use_ema: bool = True
    ema_period: int = Field(100, ge=2, le=250)

    # RSI at or above a level and rising against the previous candle
    use_rsi: bool = True
    rsi_period: int = Field(14, ge=2, le=100)
    rsi_min: float = Field(60.0, ge=0, le=100)
    rsi_rising: bool = True

    # Stochastic %K above a level and above %D
    use_stoch: bool = True
    stoch_k: int = Field(14, ge=1, le=100)
    stoch_smooth_k: int = Field(1, ge=1, le=20)
    stoch_d: int = Field(3, ge=1, le=20)
    stoch_min: float = Field(65.0, ge=0, le=100)
    stoch_k_above_d: bool = True

    # MACD line above its signal line
    use_macd: bool = True
    macd_fast: int = Field(12, ge=1, le=100)
    macd_slow: int = Field(26, ge=2, le=200)
    macd_signal: int = Field(9, ge=1, le=50)

    # Liquidity: 24 h volume in EUR
    use_volume: bool = True
    min_volume_eur: float = Field(10_000.0, ge=0)

    # Exit, from the fill price
    take_profit_pct: float = Field(5.0, gt=0, le=100)
    stop_loss_pct: float = Field(2.5, gt=0, lt=100)

    # Orders
    # Amount of each buy: this share of the EUR available on OKX, optionally capped
    amount_pct: float = Field(100.0, gt=0, le=100)
    max_amount: float = Field(0.0, ge=0)  # 0 = no cap per order
    max_drift_pct: float = Field(1.0, gt=0, le=20)  # price move tolerated before buying

    # Operaciones: hide holdings worth less than this (dust)
    min_position_eur: float = Field(1.0, ge=0)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.macd_fast >= self.macd_slow:
            raise ValueError("la EMA rápida del MACD debe ser menor que la lenta")
        return self

    def amount_for(self, available: float) -> float:
        """Suggested amount of a buy, in EUR, rounded down to the cent."""
        amount = available * self.amount_pct / 100
        if self.max_amount > 0:
            amount = min(amount, self.max_amount)
        return max(int(amount * 100) / 100, 0.0)

    @property
    def warmup(self) -> int:
        """Closed candles needed before every enabled indicator has a value."""
        needs = [self.rsi_period + 2]
        if self.use_ema:
            needs.append(self.ema_period)
        if self.use_stoch:
            needs.append(self.stoch_k + self.stoch_smooth_k + self.stoch_d)
        if self.use_macd:
            needs.append(self.macd_slow + self.macd_signal)
        return max(needs) + 1


class ParamsStore:
    """``bot_params.json`` in the data directory; defaults when missing or unreadable."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> BotParams:
        if not self.path.is_file():
            return BotParams()
        try:
            return BotParams.model_validate(json.loads(self.path.read_text(encoding="utf-8")))
        except (ValueError, ValidationError):
            return BotParams()

    def save(self, params: BotParams) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(params.model_dump_json(indent=2), encoding="utf-8")
        tmp.replace(self.path)
