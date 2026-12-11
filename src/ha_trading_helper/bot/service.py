"""Long-running Trading Bot app: a scan after every candle close and the panel."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog
import uvicorn

from ha_trading_helper.bot import notices
from ha_trading_helper.bot.config import BotSettings
from ha_trading_helper.bot.executor import (
    BotExecutor,
    BotTrade,
    OpenRequest,
    OrderRejected,
    TradeLog,
)
from ha_trading_helper.bot.params import BAR_MINUTES, QUOTE, BotParams, ParamsStore
from ha_trading_helper.bot.portfolio import Portfolio, build
from ha_trading_helper.bot.scanner import ScanResult, Suggestion, scan
from ha_trading_helper.okx.client import OkxClient, OkxError
from ha_trading_helper.okx.trade import OkxTradeClient
from ha_trading_helper.publish.telegram import TelegramNotifier

log = structlog.get_logger(__name__)

CONFIRM_SECONDS = 300  # a confirmation page is valid this long
BALANCE_SECONDS = 30  # the EUR balance shown with the signals is reused this long


@dataclass
class Pending:
    """A buy the user is looking at on the confirmation page."""

    token: str
    pair: str
    amount: float
    suggested: float
    expires: float


def next_close(now: datetime, minutes: int) -> datetime:
    """The next UTC time at which a candle of ``minutes`` closes."""
    start = now.replace(second=0, microsecond=0)
    step = minutes - start.minute % minutes if minutes < 60 else 60 - start.minute
    return start + timedelta(minutes=step)


class BotService:
    def __init__(
        self,
        settings: BotSettings,
        *,
        okx: OkxClient | None = None,
        trade: OkxTradeClient | None = None,
        telegram: TelegramNotifier | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.params_store = ParamsStore(settings.data_dir / "bot_params.json")
        self.params = self.params_store.load()
        self.okx = okx or OkxClient(base_url=settings.okx_base_url)
        self.trade = trade
        if trade is None and settings.okx_ready:
            self.trade = OkxTradeClient(
                settings.okx_api_key or "",
                settings.okx_api_secret or "",
                settings.okx_passphrase or "",
                demo=settings.okx_demo,
                base_url=settings.okx_base_url,
            )
        self.trade_log = TradeLog(settings.data_dir / "bot_trades.json")
        self.executor = BotExecutor(self.trade, self.trade_log) if self.trade else None
        self.telegram = telegram or TelegramNotifier.from_settings(settings)
        self.result: ScanResult | None = None
        self.error = ""
        self.scanning = False
        self._clock = clock
        self._lock = asyncio.Lock()
        self._pending: dict[str, Pending] = {}
        self._balance: tuple[float, float] | None = None  # (read at, EUR available)
        self.balance_error = ""

    @property
    def can_trade(self) -> bool:
        return self.executor is not None

    @property
    def demo(self) -> bool:
        return self.settings.okx_demo

    def update_params(self, params: BotParams) -> None:
        changed_bar = params.bar != self.params.bar
        self.params_store.save(params)
        self.params = params
        if changed_bar:
            self.result = None  # suggestions of another timeframe no longer apply

    def suggestion(self, pair: str) -> Suggestion | None:
        if self.result is None:
            return None
        return next((s for s in self.result.suggestions if s.pair == pair), None)

    async def run_scan(self) -> ScanResult | None:
        if self._lock.locked():
            return self.result
        async with self._lock:
            self.scanning = True
            before = self.result
            previous_error = self.error
            try:
                self.result = await scan(
                    self.okx, self.params, concurrency=self.settings.concurrency
                )
                self.error = ""
            except Exception as exc:
                log.warning("bot_scan_failed", error=str(exc))
                self.error = str(exc)
            finally:
                self.scanning = False
            if self.error and self.error != previous_error:
                await self.notify(notices.scan_error_text(self.error))
            elif not self.error and self.result is not None:
                seen = {s.pair for s in before.suggestions} if before is not None else set()
                new = [s for s in self.result.suggestions if s.pair not in seen]
                if new:
                    await self.notify(notices.suggestions_text(new, self.result.bar))
            return self.result

    async def notify(self, text: str) -> None:
        if self.telegram is not None:
            await self.telegram.send(text)

    async def refresh_trades(self) -> None:
        """Re-read the OCO of the open trades and tell the channel which ones fired."""
        if self.executor is None:
            return
        before = {t.order_id: t.algo_state for t in self.trade_log.all()}
        for trade in await self.executor.refresh_states():
            if trade.algo_state == "effective" and before.get(trade.order_id) != "effective":
                await self.notify(notices.closed_text(trade))

    def prepare(self, pair: str, amount: float) -> Pending | None:
        """Hold a one-time token for buying ``pair``; None if it is not suggested now."""
        found = self.suggestion(pair)
        if found is None:
            return None
        now = self._clock()
        self._pending = {k: p for k, p in self._pending.items() if p.expires > now}
        pending = Pending(
            token=secrets.token_urlsafe(16),
            pair=pair,
            amount=amount,
            suggested=found.entry,
            expires=now + CONFIRM_SECONDS,
        )
        self._pending[pending.token] = pending
        return pending

    def take(self, token: str) -> Pending | None:
        pending = self._pending.pop(token, None)
        if pending is None or pending.expires <= self._clock():
            return None
        return pending

    async def current_price(self, pair: str) -> float:
        tickers = await self.okx.tickers("SPOT")
        return next((t.last for t in tickers if t.inst_id == pair), 0.0)

    async def available_eur(self, max_age: float = BALANCE_SECONDS) -> float | None:
        """EUR available to trade on OKX; None without keys or when OKX fails."""
        if self.trade is None:
            return None
        now = self._clock()
        if self._balance is not None and now - self._balance[0] < max_age:
            return self._balance[1]
        try:
            value = await self.trade.available(QUOTE)
        except OkxError as exc:
            log.warning("bot_balance_failed", error=str(exc))
            self.balance_error = str(exc)
            return None
        self.balance_error = ""
        self._balance = (now, value)
        return value

    async def portfolio(self) -> Portfolio | None:
        """Every open position of the account; None without keys."""
        if self.trade is None:
            return None
        holdings, tickers, algos = await asyncio.gather(
            self.trade.holdings(), self.okx.tickers("SPOT"), self.trade.pending_algos()
        )
        book = build(
            holdings,
            tickers,
            algos,
            self.trade_log.all(),
            min_value_eur=self.params.min_position_eur,
        )
        self._balance = (self._clock(), book.eur_available)
        return book

    async def confirm(self, token: str) -> BotTrade:
        if self.executor is None:
            raise OrderRejected("Faltan las claves de OKX en las opciones de la app.")
        pending = self.take(token)
        if pending is None:
            raise OrderRejected("La confirmación ha caducado o ya se usó. Vuelve a empezar.")
        limit = self.params.max_positions
        if limit > 0:
            book = await self.portfolio()
            if book is not None and book.open_positions >= limit:
                raise OrderRejected(
                    f"Ya tienes {book.open_positions} posiciones abiertas (máximo {limit}). "
                    "Espera a que se cierre alguna o sube el máximo en Parámetros."
                )
        request = OpenRequest(
            pair=pending.pair,
            amount=pending.amount,
            suggested=pending.suggested,
            current=await self.current_price(pending.pair),
        )
        self._balance = None  # the buy spends it
        try:
            trade = await self.executor.open(request, self.params)
        except OkxError as exc:
            await self.notify(notices.order_error_text(pending.pair, str(exc), self.demo))
            raise
        await self.notify(notices.bought_text(trade))
        return trade

    async def scan_loop(self) -> None:
        while True:
            now = datetime.now(UTC)
            due = next_close(now, BAR_MINUTES[self.params.bar])
            wait = (due - now).total_seconds() + self.settings.scan_delay_seconds
            await asyncio.sleep(max(wait, 1.0))
            await self.run_scan()
            try:
                await self.refresh_trades()
            except Exception as exc:
                log.warning("bot_refresh_trades_failed", error=str(exc))

    async def aclose(self) -> None:
        await self.okx.aclose()
        if self.telegram is not None:
            await self.telegram.aclose()
        if self.trade is not None:
            await self.trade.__aexit__(None, None, None)

    async def run_forever(self) -> None:
        from ha_trading_helper.bot.web import create_app

        s = self.settings
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(self, timezone=s.timezone),
                host=s.web_host,
                port=s.web_port,
                log_level="warning",
                proxy_headers=False,
                access_log=False,
            )
        )
        first = asyncio.create_task(self.run_scan())
        loop_task = asyncio.create_task(self.scan_loop())
        log.info("bot_started", port=s.web_port, demo=s.okx_demo, trading=self.can_trade)
        try:
            await server.serve()
        finally:
            for task in (first, loop_task):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await self.aclose()
