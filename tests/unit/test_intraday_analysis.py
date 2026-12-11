"""On-demand analysis of a USDC pair: trends, plan, paper follow-up and MQTT wiring."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
import respx

from ha_trading_helper.intraday import payloads
from ha_trading_helper.intraday.analysis import (
    ALCISTA,
    BAJISTA,
    LATERAL,
    SIN_DATOS,
    AnalysisError,
    TrendView,
    _round,
    analyze,
    as_dict,
    headline,
    make_plan,
    normalize_pair,
    trend_view,
)
from ha_trading_helper.intraday.monitor import Monitor, floor_time
from ha_trading_helper.intraday.paper import FEE, SLIPPAGE
from ha_trading_helper.intraday.plans import (
    ABIERTA,
    CADUCADA,
    CERRADA,
    PENDIENTE,
    TrackedPlan,
    ci95,
    plan_row,
    plan_stats,
    replay,
)
from ha_trading_helper.intraday.store import MeasurementStore
from tests.unit.test_intraday import candles, settings
from tests.unit.test_service import mock_okx, no_sleep  # noqa: F401

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


# pair ---------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "pair"),
    [("sol", "SOL-USDC"), (" SOL-USDC ", "SOL-USDC"), ("sol/usdc", "SOL-USDC"),
     ("SOLUSDC", "SOL-USDC"), ("1inch", "1INCH-USDC"), ("btc usdc", "BTC-USDC")],
)  # fmt: skip
def test_normalize_pair(text: str, pair: str) -> None:
    assert normalize_pair(text) == pair


@pytest.mark.parametrize(
    ("text", "message"),
    [("doge-usdt", "Solo se analizan pares en USDC"), ("usdc", "moneda de cotización"),
     ("", "no parece una moneda"), ("bit coin!", "no parece una moneda")],
)  # fmt: skip
def test_normalize_pair_rejects(text: str, message: str) -> None:
    with pytest.raises(AnalysisError, match=message):
        normalize_pair(text)


# trend --------------------------------------------------------------------------------
def test_trend_view_up_down_flat_and_short() -> None:
    rng = np.random.default_rng(5)
    up = trend_view("1H", candles(100 * np.exp(np.linspace(0, 0.6, 300)), freq="1h"))
    assert up.trend == ALCISTA and up.ups == up.votes == 5
    assert up.close and up.ema20 and up.ema200 and up.adx and up.adx > 20
    assert "EMA 50 sobre EMA 200" in up.reasons and up.name == "1 h"
    down = trend_view("4H", candles(100 * np.exp(np.linspace(0, -0.6, 300)), freq="4h"))
    assert down.trend == BAJISTA and down.ups <= 1
    flat = trend_view("15m", candles(100 + rng.normal(0, 0.05, 300)))
    assert flat.trend == LATERAL and any("sin fuerza" in r for r in flat.reasons)
    short = trend_view("1D", candles(np.linspace(1, 2, 30), freq="1D"))
    assert short.trend == SIN_DATOS and short.atr is None
    # Without 200 candles the EMA 200 vote is left out instead of counted.
    young = trend_view("1D", candles(100 * np.exp(np.linspace(0, 0.4, 120)), freq="1D"))
    assert young.ema200 is None and young.votes == 4 and young.trend == ALCISTA


def test_trend_view_mixed_votes_is_lateral() -> None:
    # Long rise, then a short drop: slow EMAs still up, price and momentum down.
    closes = np.concatenate([np.linspace(100, 200, 290), np.linspace(200, 190, 10)])
    v = trend_view("1H", candles(closes, freq="1h"))
    assert 0 < v.ups < v.votes and v.trend == LATERAL


# plan ---------------------------------------------------------------------------------
def view(bar: str, trend: str, **kw: Any) -> TrendView:
    base: dict[str, Any] = dict(close=100.0, ema20=99.0, ema50=97.0, ema200=90.0, rsi=55.0,
                                adx=30.0, macd_hist=0.1, atr=2.0, high_20=104.0, swing_low=96.0)  # fmt: skip
    base.update(kw)
    return TrendView(bar, trend, **base)


def views(m15: str = ALCISTA, h1: str = ALCISTA, h4: str = ALCISTA, d1: str = ALCISTA,
          **h1_kw: Any) -> dict[str, TrendView]:  # fmt: skip
    return {"15m": view("15m", m15), "1H": view("1H", h1, **h1_kw), "4H": view("4H", h4),
            "1D": view("1D", d1)}  # fmt: skip


def test_plan_market_entry_levels() -> None:
    v = views()
    v["4H"].high_20 = 120.0  # no resistance before TP1
    p = make_plan(v, 100.0, NOW)
    assert p.kind == "mercado" and p.actionable and p.valid_until is None
    # Stop: min(100 - 1.5*2 = 97, swing 96 - 0.5 = 95.5) = 95.5, within 3 ATR (94).
    assert p.entry == 100.0 and p.stop == 95.5
    assert p.tp1 == pytest.approx(100 + 1.5 * 4.5) and p.tp2 == pytest.approx(100 + 3 * 4.5)
    assert p.trail == 6.0 and p.risk_pct == pytest.approx(4.5)
    assert p.warnings == []


def test_plan_stop_never_beyond_three_atr_and_warnings() -> None:
    v = views(m15=BAJISTA, d1=BAJISTA, h4=ALCISTA, swing_low=80.0, rsi=60.0)
    v["4H"].high_20 = 101.0
    p = make_plan(v, 100.0, NOW)
    assert p.kind == "mercado" and p.stop == 94.0  # 3 ATR, not the far swing low
    text = " ".join(p.warnings)
    assert "diaria es bajista" in text and "15 min" in text and "Máximo reciente de 4 h" in text


def test_plan_wide_stop_warning() -> None:
    p = make_plan(views(atr=4.0, swing_low=50.0), 100.0, NOW)
    assert p.stop == 88.0 and any("más del 8 %" in w for w in p.warnings)


def test_plan_pullback_when_stretched_or_overbought() -> None:
    p = make_plan(views(ema20=96.0), 100.0, NOW)  # 4 above the EMA 20 = 2 ATR
    assert p.kind == "retroceso" and p.entry == 96.0 and p.valid_until == NOW + timedelta(hours=12)
    assert "estirado" in p.reason
    hot = make_plan(views(rsi=75.0), 100.0, NOW)
    assert hot.kind == "retroceso" and "RSI" in hot.reason and hot.entry == 99.0
    assert not any("sobrecompra" in w for w in hot.warnings)


def test_plan_breakout_when_hourly_has_no_trend() -> None:
    p = make_plan(views(h1=LATERAL, rsi=72.0), 100.0, NOW)
    assert p.kind == "ruptura" and p.entry == 104.0 and "1 h lateral" in p.reason
    assert any("sobrecompra" in w for w in p.warnings)
    above = make_plan(views(h1=LATERAL, high_20=None), 100.0, NOW)
    assert above.entry == 100.0


@pytest.mark.parametrize(
    ("kw", "title"),
    [({"h4": BAJISTA}, "bajista"), ({"h4": LATERAL, "d1": BAJISTA}, "bajista"),
     ({"h4": LATERAL, "h1": LATERAL}, "sin tendencia"),
     ({"h1": SIN_DATOS}, "Sin datos"), ({"atr": None}, "Sin datos")],
)  # fmt: skip
def test_plan_waits(kw: dict[str, Any], title: str) -> None:
    p = make_plan(views(**kw), 100.0, NOW)
    assert p.kind == "esperar" and not p.actionable and title in p.title
    assert p.risk_pct is None
    if "bajista" in title:
        assert p.watch == 97.0
    elif "sin tendencia" in title:
        assert p.watch == 104.0


def test_plan_wait_without_levels_to_watch() -> None:
    v = views(h4=BAJISTA)
    v["4H"].ema50 = None
    assert make_plan(v, 100.0, NOW).watch is None
    w = views(h4=LATERAL, h1=LATERAL, high_20=None)
    assert make_plan(w, 100.0, NOW).watch is None


def test_round_keeps_six_significant_digits() -> None:
    assert _round(0.000123456789) == 0.000123457
    assert _round(98765.4321) == 98765.4
    assert _round(0.0) == 0.0 and np.isnan(_round(float("nan")))


def test_analyze_headline_and_attributes() -> None:
    up = candles(100 * np.exp(np.linspace(0, 0.6, 300)), freq="1h")
    frames = {"15m": up, "1H": up, "4H": up, "1D": up}
    a = analyze("SOL-USDC", frames, float(up["close"].iloc[-1]), NOW)
    assert a.plan.actionable and a.summary().startswith("SOL-USDC: Comprar")
    attrs = as_dict(a, 7)
    assert attrs["tendencias"] == "Alcista en 15 min, 1 h, 4 h y 1 día"
    assert attrs["plan"]["seguimiento_id"] == 7 and attrs["plan"]["riesgo_pct"] > 0
    assert [t["velas"] for t in attrs["temporalidades"]] == ["15m", "1H", "4H", "1D"]
    assert attrs["temporalidades"][0]["votos"] == "5/5"
    json.dumps(attrs)  # serialisable as MQTT attributes
    wait = analyze("SOL-USDC", {}, 1.0, NOW)
    assert wait.summary() == "SOL-USDC: Sin datos suficientes"
    assert "riesgo_pct" not in as_dict(wait)["plan"]
    with pytest.raises(AnalysisError, match="precio"):
        analyze("SOL-USDC", frames, 0.0, NOW)


def test_headline_groups_timeframes() -> None:
    v = views(m15=LATERAL, h1=ALCISTA, h4=BAJISTA, d1=SIN_DATOS)
    assert headline(v) == "Alcista en 1 h; bajista en 4 h; lateral en 15 min; sin datos en 1 día"


# paper follow-up ----------------------------------------------------------------------
def bars(rows: list[tuple[float, float, float, float]], start: datetime = NOW) -> pd.DataFrame:
    idx = pd.date_range(start, periods=len(rows), freq="15min", tz="UTC", name="ts")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)


def plan(kind: str = "mercado", **kw: Any) -> TrackedPlan:
    base: dict[str, Any] = dict(entry=100.0, stop=95.0, tp1=107.5, tp2=115.0, trail=6.0)
    base.update(kw)
    return TrackedPlan("SOL-USDC", NOW, kind, **base)


def net(fill: float, exit_price: float, slip: bool) -> float:
    out = exit_price * (1 - SLIPPAGE) if slip else exit_price
    return (out - fill - FEE * (fill + out)) / fill


def test_replay_market_tp1_then_tp2() -> None:
    c = bars([(100, 101, 99, 100), (100, 108, 100, 107), (107, 116, 106, 115)])
    p = replay(plan(), c, NOW + timedelta(hours=1))
    fill = 100 * (1 + SLIPPAGE)
    assert p.fill == pytest.approx(fill) and p.tp1_hit
    assert p.exits["tp1"] == "tp1" and p.exits["fijo"] == "tp2"
    # The trailing half is still open (3 ATR under 116 = 110 not touched yet).
    assert p.status == ABIERTA and "trailing" not in p.exits and p.pct_fixed == 0
    p = replay(plan(), bars([*c.itertuples(index=False, name=None), (115, 115, 109, 110)]), NOW)
    assert p.status == CERRADA and p.exits["trailing"] == "trailing"
    expected_fixed = (net(fill, 107.5, False) + net(fill, 115.0, False)) / 2
    assert p.pct_fixed == pytest.approx(expected_fixed * 100)
    assert p.r_fixed == pytest.approx(expected_fixed / ((fill - 95) / fill))
    assert p.end_time is not None


def test_replay_trailing_half_follows_the_high() -> None:
    c = bars([(100, 101, 99, 100), (100, 108, 100, 107), (107, 113, 106, 112),
              (112, 112, 106.5, 107)])  # fmt: skip
    p = replay(plan(), c, NOW + timedelta(hours=1))
    assert p.status == ABIERTA  # the fixed half still waits for TP2
    assert p.exits["trailing"] == "trailing" and "fijo" not in p.exits
    c2 = bars([*c.itertuples(index=False, name=None), (107, 107, 99, 100)])
    done = replay(plan(), c2, NOW + timedelta(hours=2))
    assert done.status == CERRADA and done.exits["fijo"] == "entrada"
    assert done.r_trailing > done.r_fixed


def test_replay_stop_is_checked_first() -> None:
    c = bars([(100, 120, 90, 110)])
    p = replay(plan(), c, NOW + timedelta(hours=1))
    assert p.status == CERRADA and set(p.exits.values()) == {"stop"} and not p.tp1_hit
    assert p.r_fixed == pytest.approx(p.r_trailing) and p.r_fixed < -1


def test_replay_gap_through_stop_on_later_candle() -> None:
    c = bars([(100, 101, 99, 100), (90, 91, 89, 90)])
    p = replay(plan(), c, NOW + timedelta(hours=1))
    assert p.status == CERRADA and p.pct_fixed == pytest.approx(net(p.fill, 90, True) * 100)


def test_replay_limit_order_fills_or_expires() -> None:
    lim = plan("retroceso", entry=98.0, stop=94.0, valid_until=NOW + timedelta(hours=1))
    waiting = replay(lim, bars([(100, 101, 99, 100)]), NOW + timedelta(minutes=30))
    assert waiting.status == PENDIENTE and waiting.fill == 0
    filled = replay(lim, bars([(100, 101, 99, 100), (99, 99, 97, 98)]), NOW + timedelta(hours=1))
    assert filled.status == ABIERTA and filled.fill == 98.0
    gapped = replay(lim, bars([(97, 99, 96, 98)]), NOW + timedelta(hours=1))
    assert gapped.fill == 97.0  # opened below the limit: filled at the open
    late = bars([(100, 101, 99, 100)] * 5)
    assert replay(lim, late, NOW + timedelta(hours=2)).status == CADUCADA
    # No candle reached the expiry yet, but the clock did.
    assert replay(lim, bars([(100, 101, 99, 100)]), NOW + timedelta(hours=3)).status == CADUCADA


def test_replay_breakout_order_and_gap_below_stop() -> None:
    stop_order = plan("ruptura", entry=104.0, stop=99.0, tp1=111.5, tp2=119.0)
    p = replay(stop_order, bars([(100, 103, 99.5, 102), (102, 105, 101, 104)]), NOW)
    assert p.status == ABIERTA and p.fill == pytest.approx(104 * (1 + SLIPPAGE))
    gap = replay(plan(stop=101.0), bars([(100, 100, 99, 100)]), NOW)
    assert gap.status == CERRADA and set(gap.exits.values()) == {"stop"}


def test_replay_time_exit_after_72_hours() -> None:
    n = 72 * 4
    c = bars([(100, 101, 99, 100)] * n)
    p = replay(plan(), c, NOW + timedelta(hours=73))
    assert p.status == CERRADA and set(p.exits.values()) == {"tiempo"}


def test_plan_stats_and_rows() -> None:
    win = replay(plan(), bars([(100, 101, 99, 100), (100, 116, 100, 115), (115, 115, 100, 101)]),
                 NOW)  # fmt: skip
    loss = replay(plan(), bars([(100, 101, 90, 92)]), NOW)
    pending = plan("retroceso", entry=90.0, valid_until=NOW + timedelta(hours=12))
    expired = replay(plan("retroceso", entry=90.0, valid_until=NOW), bars([(100, 101, 99, 100)]),
                     NOW)  # fmt: skip
    st = plan_stats([win, loss, pending, expired])
    assert (st.total, st.closed, st.pending, st.expired, st.open) == (4, 2, 1, 1, 0)
    assert st.win_fixed == 0.5 and st.ci_r_fixed[0] < st.mean_r_fixed < st.ci_r_fixed[1]
    assert plan_row(win)["r_fijo"] > 0 and "r_fijo" not in plan_row(pending)
    assert plan_stats([]).mean_r_fixed == 0.0
    assert ci95([1.0]) == (1.0, 1.0) and ci95([]) == (0.0, 0.0)


def test_store_round_trips_plans(tmp_path: Path) -> None:
    store = MeasurementStore(tmp_path / "i.db")
    p = plan("retroceso", valid_until=NOW + timedelta(hours=12))
    pid = store.save_plan(p)
    assert store.plans(live_only=True)[0].valid_until == p.valid_until
    done = replay(p, bars([(99, 101, 99, 100), (100, 101, 90, 92)]), NOW)
    done.id = pid
    store.save_plan(done)
    [back] = store.plans()
    assert back.id == pid and back.status == CERRADA and back.fill_time is not None
    assert store.plans(live_only=True) == []


# MQTT --------------------------------------------------------------------------------
def test_discovery_has_text_and_sensors() -> None:
    topics = {m.topic: json.loads(m.payload) for m in payloads.discovery_messages("im", "ha")}
    text = topics["ha/text/im/analizar/config"]
    assert text["command_topic"] == "im/analysis/set" and text["max"] == 20
    assert "ha/sensor/im/analisis/config" in topics and "ha/sensor/im/planes/config" in topics


def test_plans_messages_summary() -> None:
    empty = payloads.plans_messages(plan_stats([]), [], "im")
    assert json.loads(empty[1].payload)["resumen"] == "Ningún plan cerrado todavía."
    loss = replay(plan(), bars([(100, 101, 90, 92)]), NOW)
    msgs = payloads.plans_messages(plan_stats([loss]), [loss], "im")
    attrs = json.loads(msgs[1].payload)
    assert msgs[0].payload == "1" and "1 cerrados" in attrs["resumen"]
    assert attrs["ultimos"][0]["estado"] == CERRADA


class Capture:
    def __init__(self) -> None:
        self.sent: list[payloads.Message] = []

    async def send(self, msgs: list[payloads.Message]) -> None:
        self.sent += msgs


def topics(msgs: list[payloads.Message]) -> dict[str, str | bytes]:
    return {m.topic: m.payload for m in msgs}


@respx.mock
async def test_run_analysis_publishes_and_tracks_plan(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    start = floor_time(now, "15m") - 300 * timedelta(minutes=15)
    up = candles(100 * np.exp(np.linspace(0, 0.6, 301)), start=start)
    mock_okx({"SOL-USDC": up, "BTC-USDT": up})
    m = Monitor(settings(tmp_path, max_pairs=1))
    m.publisher = Capture()  # type: ignore[assignment]
    sent = topics(await m.run_analysis(" sol "))
    assert sent["intraday_monitor/analysis/input"] == "sol"
    assert str(sent["intraday_monitor/analysis/state"]).startswith("SOL-USDC: Comprar")
    attrs = json.loads(sent["intraday_monitor/analysis/attributes"])
    assert attrs["plan"]["seguimiento_id"] == 1
    assert sent["intraday_monitor/plans/state"] == "1"
    [tracked] = m.store.plans()
    assert tracked.pair == "SOL-USDC" and tracked.status == PENDIENTE

    # The next cycle replays the plan on the 15 min candles and publishes the follow-up.
    m.publisher = cap = Capture()  # type: ignore[assignment]
    await m.cycle(now)
    assert "intraday_monitor/plans/attributes" in topics(cap.sent)


@respx.mock
async def test_run_analysis_errors(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    up = candles(np.linspace(100, 110, 100), start=now - timedelta(days=2))
    mock_okx({"SOL-USDC": up, "EMPTY-USDC": up.iloc[:0]}, fail={"NOPE-USDC"})
    m = Monitor(settings(tmp_path))
    m.publisher = Capture()  # type: ignore[assignment]
    bad = topics(await m.run_analysis("nope"))
    assert bad["intraday_monitor/analysis/state"] == "Error: OKX no tiene el par NOPE-USDC."
    quote = topics(await m.run_analysis("sol-usdt"))
    assert "Solo se analizan pares en USDC" in str(quote["intraday_monitor/analysis/state"])
    empty = topics(await m.run_analysis("empty"))
    assert "no tiene velas" in str(empty["intraday_monitor/analysis/state"])
    assert m.store.plans() == []


async def test_handle_command_ignores_blank_and_survives_publish_errors(tmp_path: Path) -> None:
    m = Monitor(settings(tmp_path))

    class Broken:
        async def send(self, msgs: list[payloads.Message]) -> None:
            raise RuntimeError("broker down")

    m.publisher = Broken()  # type: ignore[assignment]
    await m.handle_command("   ")
    await m.handle_command("doge-usdt")  # error path, publish fails, nothing raised
