"""Every open spot position of the OKX account, not only the ones the bot opened.

A position is a currency other than EUR held in the trading account. It is valued with
its EUR pair when OKX lists one, else with OKX's USD valuation; the TP/SL shown are the
live OCO and stop orders on any of its pairs, and the bot's own record adds the entry.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ha_trading_helper.bot.executor import BotTrade
from ha_trading_helper.bot.params import QUOTE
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
    protections: list[AlgoOrder] = field(default_factory=list)
    trade: BotTrade | None = None  # the bot's latest buy, when it opened it

    @property
    def pair(self) -> str:
        return f"{self.ccy}-{QUOTE}"

    @property
    def by_bot(self) -> bool:
        return self.trade is not None

    @property
    def pnl_eur(self) -> float | None:
        """Unrealised result in EUR.

        From the bot's buy price when the bot opened it; otherwise OKX's USD figure,
        converted with this holding's own EUR/USD valuation.
        """
        if self.trade is not None and self.value_eur is not None and self.trade.entry > 0:
            return self.value_eur - self.trade.entry * self.quantity
        if self.pnl_usd is None or self.value_eur is None or self.value_usd <= 0:
            return None
        return self.pnl_usd * self.value_eur / self.value_usd

    @property
    def pnl_pct(self) -> float | None:
        """Unrealised result in percent, on the same basis as :attr:`pnl_eur`."""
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

    @property
    def value_eur(self) -> float:
        return sum(p.value_eur or 0.0 for p in self.positions)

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
    )
