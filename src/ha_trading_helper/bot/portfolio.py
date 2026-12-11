"""Every open spot position of the OKX account, not only the ones the bot opened.

A position is a currency other than EUR held in the trading account. It is valued with
its EUR pair when OKX lists one, else with OKX's USD valuation; the TP/SL shown are the
live OCO and stop orders on any of its pairs, and the bot's own record adds the entry.

The result is OKX's own: ``spotUpl`` and ``spotUplRatio`` against its average cost
(``openAvgPx``), all in USD, turned into EUR with the USDT/EUR (or USDC/EUR) price, as
the OKX app shows them. Only when OKX gives no figure is it worked out from the bot's buy.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ha_trading_helper.bot.executor import BotTrade
from ha_trading_helper.bot.params import QUOTE, STABLECOINS
from ha_trading_helper.okx.models import Ticker
from ha_trading_helper.okx.trade import AlgoOrder, Holding


@dataclass
class Position:
    ccy: str
    quantity: float
    available: float
    price_eur: float | None
    value_eur: float | None
    value_usd: float
    pnl_ratio: float | None  # OKX's unrealised P&L ratio, e.g. 0.05 = +5 %
    pnl_usd: float | None = None  # OKX's unrealised P&L in USD
    avg_cost_usd: float | None = None  # OKX's average cost price in USD
    eur_per_usd: float | None = None  # USDT-EUR (or USDC-EUR) last price
    protections: list[AlgoOrder] = field(default_factory=list)
    trade: BotTrade | None = None  # the bot's latest buy, when it opened it

    @property
    def pair(self) -> str:
        return f"{self.ccy}-{QUOTE}"

    @property
    def by_bot(self) -> bool:
        return self.trade is not None

    def _eur(self, usd: float | None) -> float | None:
        if usd is None:
            return None
        if self.eur_per_usd:
            return usd * self.eur_per_usd
        if self.value_eur is not None and self.value_usd > 0:
            return usd * self.value_eur / self.value_usd  # this holding's own EUR/USD
        return None

    @property
    def avg_cost_eur(self) -> float | None:
        """OKX's average cost price, in EUR."""
        return self._eur(self.avg_cost_usd)

    @property
    def from_okx(self) -> bool:
        return self.pnl_usd is not None

    @property
    def pnl_eur(self) -> float | None:
        """Unrealised result in EUR: OKX's figure, else worked out from the bot's buy."""
        if self.pnl_usd is not None:
            return self._eur(self.pnl_usd)
        if self.trade is not None and self.value_eur is not None and self.trade.entry > 0:
            return self.value_eur - self.trade.entry * self.quantity
        return None

    @property
    def pnl_pct(self) -> float | None:
        """Unrealised result in percent, on the same basis as :attr:`pnl_eur`."""
        if self.pnl_usd is not None and self.pnl_ratio is not None:
            return self.pnl_ratio * 100
        if self.entry_pnl_pct is not None:
            return self.entry_pnl_pct
        return self.pnl_ratio * 100 if self.pnl_ratio is not None else None

    @property
    def entry_pnl_pct(self) -> float | None:
        """Change since the bot's buy, in EUR terms."""
        if self.trade is None or not self.price_eur or self.trade.entry <= 0:
            return None
        return (self.price_eur / self.trade.entry - 1) * 100


@dataclass
class Portfolio:
    eur_available: float
    eur_total: float
    positions: list[Position]
    hidden: int  # positions below the dust threshold
    eur_per_usd: float | None = None

    @property
    def value_eur(self) -> float:
        return sum(p.value_eur or 0.0 for p in self.positions)

    @property
    def account_eur(self) -> float:
        """EUR (free and in orders) plus the value of every position shown."""
        return self.eur_total + self.value_eur

    @property
    def open_positions(self) -> int:
        """Positions that take a slot of ``max_positions``: stablecoins count as cash."""
        return sum(p.ccy not in STABLECOINS for p in self.positions)

    @property
    def pnl_eur(self) -> float | None:
        """Sum of the results in EUR that are known; None when none is."""
        known = [p.pnl_eur for p in self.positions if p.pnl_eur is not None]
        return sum(known) if known else None


def build(
    holdings: list[Holding],
    tickers: list[Ticker],
    algos: list[AlgoOrder],
    trades: list[BotTrade],
    *,
    min_value_eur: float = 1.0,
) -> Portfolio:
    prices = {t.inst_id: t.last for t in tickers if t.last > 0}
    eur_per_usd = prices.get(f"USDT-{QUOTE}") or prices.get(f"USDC-{QUOTE}")
    eur = next((h for h in holdings if h.ccy == QUOTE), None)
    positions: list[Position] = []
    hidden = 0
    for h in holdings:
        if h.ccy == QUOTE or h.equity <= 0:
            continue
        price = prices.get(f"{h.ccy}-{QUOTE}")
        value = h.equity * price if price else None
        # Without an EUR pair, judge the dust threshold on the USD value.
        if (value if value is not None else h.equity_usd) < min_value_eur:
            hidden += 1
            continue
        positions.append(
            Position(
                ccy=h.ccy,
                quantity=h.equity,
                available=h.available,
                price_eur=price,
                value_eur=value,
                value_usd=h.equity_usd,
                pnl_ratio=h.pnl_ratio,
                pnl_usd=h.pnl_usd,
                avg_cost_usd=h.avg_cost_usd,
                eur_per_usd=eur_per_usd,
                protections=[a for a in algos if a.inst_id.split("-")[0] == h.ccy],
                trade=next((t for t in trades if t.pair.split("-")[0] == h.ccy and t.open), None),
            )
        )
    positions.sort(key=lambda p: p.value_eur or p.value_usd, reverse=True)
    return Portfolio(
        eur_available=eur.available if eur else 0.0,
        eur_total=eur.equity if eur else 0.0,
        positions=positions,
        hidden=hidden,
        eur_per_usd=eur_per_usd,
    )
