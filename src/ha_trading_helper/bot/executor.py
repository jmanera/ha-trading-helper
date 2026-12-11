"""Open a confirmed suggestion: market buy in EUR, then one OCO (TP + SL) on OKX.

Orders are never retried (a retry after a timeout could buy twice). The TP and SL are
computed from the real fill price, not from the suggestion, and sized on the quantity
actually held (spot buys pay the fee in the base currency).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import structlog
from pydantic import BaseModel

from ha_trading_helper.bot.params import QUOTE, BotParams
from ha_trading_helper.okx.client import OkxError
from ha_trading_helper.okx.trade import AlgoOrder, Holding, LotRules, OrderFill

log = structlog.get_logger(__name__)

FILL_POLLS = 10
FILL_POLL_SECONDS = 0.5


class TradeClient(Protocol):
    demo: bool

    async def lot_rules(self, inst_id: str) -> LotRules: ...
    async def market_order(self, inst_id: str, side: str, size: str, *, quote: bool) -> str: ...
    async def order(self, inst_id: str, order_id: str) -> OrderFill: ...
    async def oco(self, inst_id: str, size: str, take_profit: str, stop_loss: str) -> str: ...
    async def algo_status(self, algo_id: str) -> tuple[str, str]: ...
    async def available(self, ccy: str) -> float: ...
    async def holdings(self) -> list[Holding]: ...
    async def pending_algos(self) -> list[AlgoOrder]: ...


class BotTrade(BaseModel):
    """A position the bot opened, as recorded at the time."""

    pair: str
    opened: datetime
    demo: bool
    amount: float  # EUR spent, fees in base currency aside
    quantity: float  # base currency held after fees
    entry: float  # average fill price
    suggested: float  # price shown when the user confirmed
    take_profit: float
    stop_loss: float
    order_id: str
    algo_id: str | None = None
    algo_state: str = ""  # last OCO state read from OKX
    closed_by: str = ""  # tp | sl once the OCO fired
    warning: str = ""

    @property
    def open(self) -> bool:
        """Not closed by its TP/SL nor cancelled, as far as the last read of OKX goes."""
        return self.algo_state not in ("effective", "canceled", "order_failed")


class TradeLog:
    """``bot_trades.json``: newest first."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def all(self) -> list[BotTrade]:
        if not self.path.is_file():
            return []
        rows = json.loads(self.path.read_text(encoding="utf-8"))
        return [BotTrade.model_validate(r) for r in rows]

    def save(self, trades: list[BotTrade]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps([t.model_dump(mode="json") for t in trades], indent=2), encoding="utf-8"
        )
        tmp.replace(self.path)

    def add(self, trade: BotTrade) -> None:
        self.save([trade, *self.all()])


class OrderRejected(ValueError):
    """The order was not sent: the message says why, in Spanish, for the panel."""


@dataclass
class OpenRequest:
    pair: str
    amount: float
    suggested: float  # entry price the user saw
    current: float  # last price just before buying


def check_request(req: OpenRequest, params: BotParams, available_eur: float) -> None:
    if not req.pair.endswith(f"-{QUOTE}"):
        raise OrderRejected(f"Solo opero pares en {QUOTE}.")
    if req.amount <= 0:
        raise OrderRejected("El importe debe ser mayor que cero.")
    if params.max_amount > 0 and req.amount > params.max_amount:
        raise OrderRejected(
            f"El importe supera el máximo por orden ({params.max_amount:.2f} {QUOTE})."
        )
    if req.amount > available_eur:
        raise OrderRejected(f"Saldo insuficiente: tienes {available_eur:.2f} {QUOTE} disponibles.")
    if req.suggested > 0 and req.current > 0:
        drift = (req.current / req.suggested - 1) * 100
        if abs(drift) > params.max_drift_pct:
            raise OrderRejected(
                f"El precio se ha movido un {drift:+.2f} % desde la sugerencia "
                f"(máximo {params.max_drift_pct:.2f} %). Vuelve a analizar."
            )


class BotExecutor:
    def __init__(
        self,
        client: TradeClient,
        log_store: TradeLog,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.client = client
        self.trades = log_store
        self._sleep = sleep
        self._clock = clock

    async def _wait_fill(self, pair: str, order_id: str) -> OrderFill:
        fill = await self.client.order(pair, order_id)
        for _ in range(FILL_POLLS):
            if fill.done:
                break
            await self._sleep(FILL_POLL_SECONDS)
            fill = await self.client.order(pair, order_id)
        if fill.filled <= 0:
            raise OkxError(f"la orden {order_id} no se ejecutó (estado {fill.state})")
        return fill

    async def open(self, req: OpenRequest, params: BotParams) -> BotTrade:
        check_request(req, params, await self.client.available(QUOTE))
        base = req.pair.split("-")[0]
        rules = await self.client.lot_rules(req.pair)

        order_id = await self.client.market_order(req.pair, "buy", f"{req.amount:.2f}", quote=True)
        fill = await self._wait_fill(req.pair, order_id)
        held = fill.filled + (fill.fee if fill.fee_ccy == base else 0.0)
        take_profit = fill.avg_price * (1 + params.take_profit_pct / 100)
        stop_loss = fill.avg_price * (1 - params.stop_loss_pct / 100)
        trade = BotTrade(
            pair=req.pair,
            opened=self._clock(),
            demo=self.client.demo,
            amount=fill.filled * fill.avg_price,
            quantity=held,
            entry=fill.avg_price,
            suggested=req.suggested,
            take_profit=take_profit,
            stop_loss=stop_loss,
            order_id=order_id,
        )
        log.info("bot_buy_filled", pair=req.pair, order_id=order_id, qty=held, price=fill.avg_price)

        size = rules.floor(held)
        if size < rules.min_size:
            trade.warning = (
                f"La cantidad comprada ({held:.8g} {base}) es menor que el mínimo de OKX "
                "para una orden de venta: pon el TP/SL a mano."
            )
        else:
            try:
                trade.algo_id = await self.client.oco(
                    req.pair, str(size), rules.price(take_profit), rules.price(stop_loss)
                )
                trade.algo_state = "live"
            except OkxError as exc:
                log.warning("bot_oco_failed", pair=req.pair, error=str(exc))
                trade.warning = f"Compra hecha pero OKX rechazó el TP/SL: {exc}. Ponlo a mano."
        self.trades.add(trade)
        return trade

    async def refresh_states(self) -> list[BotTrade]:
        """Re-read the OCO state of every trade whose protection may still be live."""
        trades = self.trades.all()
        for trade in trades:
            if trade.algo_id and trade.algo_state in ("", "live", "pause", "partially_effective"):
                try:
                    trade.algo_state, trade.closed_by = await self.client.algo_status(trade.algo_id)
                except OkxError as exc:
                    log.warning("bot_algo_state_failed", pair=trade.pair, error=str(exc))
        self.trades.save(trades)
        return trades
