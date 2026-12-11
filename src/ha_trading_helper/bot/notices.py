"""Texts the Trading Bot sends to the Telegram channel."""

from __future__ import annotations

from ha_trading_helper.bot.executor import BotTrade
from ha_trading_helper.bot.params import QUOTE
from ha_trading_helper.bot.scanner import Suggestion
from ha_trading_helper.strategy.explain import fmt

TITLE = "🤖 Trading Bot"


def _demo(demo: bool) -> str:
    return " [DEMO]" if demo else ""


def suggestions_text(new: list[Suggestion], bar: str) -> str:
    lines = [f"{TITLE}: sugerencias nuevas (velas de {bar})"]
    for s in new:
        lines.append(
            f"• {s.pair}: entrada {fmt(s.entry)} · TP {fmt(s.take_profit)} · SL {fmt(s.stop_loss)}"
        )
    lines.append("Revísalas en el panel antes de comprar: el bot solo compra si confirmas.")
    return "\n".join(lines)


def bought_text(t: BotTrade) -> str:
    lines = [
        f"✅ Compra ejecutada{_demo(t.demo)}: {t.pair}",
        f"{fmt(t.quantity)} {t.pair.split('-')[0]} a {fmt(t.entry)} = {fmt(t.amount, 2)} {QUOTE}",
        f"TP {fmt(t.take_profit)} · SL {fmt(t.stop_loss)}" + (" (OCO en OKX)" if t.algo_id else ""),
    ]
    if t.warning:
        lines.append(f"⚠️ {t.warning}")
    return "\n".join(lines)


def closed_text(t: BotTrade) -> str:
    """The OCO of ``t`` fired; the result is estimated at the trigger price, before fees."""
    if t.closed_by == "tp":
        head, exit_price = f"🎯 Take profit ejecutado{_demo(t.demo)}", t.take_profit
    elif t.closed_by == "sl":
        head, exit_price = f"🛑 Stop loss ejecutado{_demo(t.demo)}", t.stop_loss
    else:
        return f"🔔 TP/SL ejecutado{_demo(t.demo)}: {t.pair}. Mira el resultado en OKX."
    pnl = (exit_price - t.entry) * t.quantity
    pct = (exit_price / t.entry - 1) * 100 if t.entry else 0.0
    sign = "+" if pnl >= 0 else ""
    return (
        f"{head}: {t.pair}\n"
        f"Entrada {fmt(t.entry)} → salida ≈ {fmt(exit_price)}\n"
        f"Resultado aprox.: {sign}{fmt(pnl, 2)} {QUOTE} ({sign}{fmt(pct, 2)} %), sin comisiones"
    )


def scan_error_text(error: str) -> str:
    return f"⚠️ {TITLE}: el análisis falló: {error}"


def order_error_text(pair: str, error: str, demo: bool) -> str:
    return f"❌ {TITLE}{_demo(demo)}: OKX no ejecutó la compra de {pair}: {error}"
