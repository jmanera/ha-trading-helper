"""Trading Bot: rules, scan, order flow, service and panel."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import pytest
import respx
from fastapi.testclient import TestClient

from ha_trading_helper.bot.config import BotSettings
from ha_trading_helper.bot.executor import (
    BotExecutor,
    BotTrade,
    OpenRequest,
    OrderRejected,
    TradeLog,
    check_request,
)
from ha_trading_helper.bot.params import BotParams, ParamsStore, tradable_pair
from ha_trading_helper.bot.scanner import evaluate, scan
from ha_trading_helper.bot.service import BotService, next_close
from ha_trading_helper.bot.web import create_app, num, params_from_form, price
from ha_trading_helper.okx.client import BASE_URL, OkxError
from ha_trading_helper.okx.models import Candle, Instrument, Ticker
from ha_trading_helper.okx.trade import AlgoOrder, Holding, LotRules, OkxTradeClient, OrderFill
from tests.conftest import make_candles


def rising_closes() -> list[float]:
    """A steady uptrend, a small dip and a strong bounce: passes every default rule."""
    closes = [100 * 1.002**i for i in range(250)]
    last = closes[-1]
    return [*closes, last * 0.99, last * 0.98, last * 0.985, last * 1.0, last * 1.02]


def frame(closes: list[float]) -> pd.DataFrame:
    return make_candles(closes, spread=0.002)


def candles(closes: list[float], *, open_last: bool = True) -> list[Candle]:
    df = frame(closes)
    out = [
        Candle(
            ts=ts.to_pydatetime(),
            open=r.open,
            high=r.high,
            low=r.low,
            close=r.close,
            volume=r.volume,
            volume_quote=r.volume_quote,
            confirmed=True,
        )
        for ts, r in df.iterrows()
    ]
    if open_last:  # the candle in progress must be ignored
        out.append(
            out[-1].model_copy(
                update={"ts": out[-1].ts + timedelta(hours=4), "close": 1.0, "confirmed": False}
            )
        )
    return out


# --- rules ---------------------------------------------------------------------------


def test_evaluate_passes_every_default_rule() -> None:
    e = evaluate("SOL-EUR", frame(rising_closes()), BotParams(), 50_000)
    assert e.passed and e.score == 5 and not e.failed
    assert {c.key for c in e.checks} == {"ema", "rsi", "stoch", "macd", "volume"}
    assert e.values["stoch_k"] > e.values["stoch_d"] > 0


def test_evaluate_fails_a_downtrend_and_low_volume() -> None:
    closes = [200 * 0.998**i for i in range(260)]
    e = evaluate("X-EUR", frame(closes), BotParams(), 5_000)
    failed = {c.key for c in e.failed}
    assert {"ema", "rsi", "stoch", "volume"} <= failed and not e.passed


def test_disabled_rules_are_skipped_and_options_relax_them() -> None:
    params = BotParams(
        use_ema=False, use_macd=False, use_volume=False, rsi_rising=False, stoch_k_above_d=False
    )
    e = evaluate("SOL-EUR", frame(rising_closes()), params, 0)
    assert [c.key for c in e.checks] == ["rsi", "stoch"] and e.passed
    assert "subiendo" not in e.checks[0].label and "%D" not in e.checks[1].label


def test_evaluate_needs_enough_candles() -> None:
    e = evaluate("NEW-EUR", frame(rising_closes()[:50]), BotParams(), 1e9)
    assert not e.passed and e.checks[0].key == "data" and "hacen falta" in e.checks[0].detail
    empty = evaluate("NEW-EUR", frame([1.0])[0:0], BotParams(), 1e9)
    assert not empty.passed and empty.candle is None


def test_missing_indicator_value_never_passes() -> None:
    df = frame(rising_closes())
    df.iloc[-1, df.columns.get_loc("high")] = float("nan")
    e = evaluate("SOL-EUR", df, BotParams(), 50_000)
    assert not e.passed


def test_params_validation_and_warmup() -> None:
    assert BotParams().warmup == 101
    assert BotParams(use_ema=False, use_macd=False, use_stoch=False).warmup == 17
    with pytest.raises(ValueError, match="rápida"):
        BotParams(macd_fast=26, macd_slow=12)


def test_amount_for_uses_share_of_available_and_cap() -> None:
    assert BotParams().amount_for(1234.567) == 1234.56
    assert BotParams(amount_pct=50).amount_for(1000) == 500
    assert BotParams(amount_pct=50, max_amount=200).amount_for(1000) == 200
    assert BotParams().amount_for(-5) == 0.0


def test_params_store_roundtrip_and_bad_file(tmp_path: Path) -> None:
    store = ParamsStore(tmp_path / "p.json")
    assert store.load() == BotParams()
    store.save(BotParams(bar="1H", rsi_min=55))
    assert store.load().bar == "1H" and store.load().rsi_min == 55
    store.path.write_text("{not json", encoding="utf-8")
    assert store.load() == BotParams()


# --- scan ----------------------------------------------------------------------------


class FakeMarket:
    def __init__(self) -> None:
        self.requested: list[tuple[str, str]] = []

    async def instruments(self, inst_type: str = "SPOT") -> list[Instrument]:
        return [
            Instrument(inst_id=i, category="1", state="live")
            for i in ("SOL-EUR", "DOGE-EUR", "THIN-EUR", "BAD-EUR", "SOL-USDC", "USDT-EUR")
        ] + [Instrument(inst_id="OLD-EUR", category="1", state="suspend")]

    async def tickers(self, inst_type: str = "SPOT") -> list[Ticker]:
        def t(inst: str, last: float, vol: float) -> Ticker:
            return Ticker(inst_id=inst, last=last, bid=None, ask=None, volume_24h_quote=vol)

        return [
            t("SOL-EUR", 170.0, 90_000),
            t("DOGE-EUR", 0.3, 40_000),
            t("THIN-EUR", 1.0, 900),  # below the volume filter: no candles requested
            t("BAD-EUR", 2.0, 20_000),
            t("SOL-USDC", 170.0, 9e9),
            t("USDT-EUR", 0.86, 9e9),  # stablecoin: never scanned
            t("OLD-EUR", 1.0, 9e9),
        ]

    async def recent_candles(self, inst_id: str, bar: str = "4H", limit: int = 300) -> list[Candle]:
        self.requested.append((inst_id, bar))
        if inst_id == "BAD-EUR":
            raise OkxError("boom")
        if inst_id == "SOL-EUR":
            return candles(rising_closes())
        closes = rising_closes()
        closes[-1] = closes[-2] * 1.003  # a weak bounce: only the MACD is still below
        return candles(closes)


async def test_scan_filters_universe_and_suggests() -> None:
    market = FakeMarket()
    result = await scan(market, BotParams(), concurrency=2)
    assert result.universe == 4  # live EUR pairs
    assert {p for p, _ in market.requested} == {"SOL-EUR", "DOGE-EUR", "BAD-EUR"}
    assert all(bar == "15m" for _, bar in market.requested)
    assert [s.pair for s in result.suggestions] == ["SOL-EUR"]
    s = result.suggestions[0]
    assert s.entry == 170.0 and s.base == "SOL"
    assert s.take_profit == pytest.approx(178.5) and s.stop_loss == pytest.approx(165.75)
    assert result.scanned == 2 and result.errors == ["BAD-EUR: boom"]
    assert [e.pair for e in result.near] == ["DOGE-EUR"]


# --- OKX trade client ----------------------------------------------------------------


def test_lot_rules_price_rounds_to_tick() -> None:
    rules = LotRules(lot_size=Decimal("0.001"), min_size=Decimal("0.01"), tick_size=Decimal("0.01"))
    assert rules.price(178.4999) == "178.50" and rules.price(165.754) == "165.75"
    assert LotRules(lot_size=Decimal(1), min_size=Decimal(1)).price(1.23456789012) == "1.23456789"


@respx.mock
async def test_oco_and_algo_state_requests() -> None:
    route = respx.post(f"{BASE_URL}/api/v5/trade/order-algo").mock(
        return_value=httpx.Response(200, json={"code": "0", "data": [{"algoId": "77"}]})
    )
    respx.get(f"{BASE_URL}/api/v5/trade/order-algo").mock(
        return_value=httpx.Response(
            200, json={"code": "0", "data": [{"state": "effective", "actualSide": "tp"}]}
        )
    )
    respx.get(f"{BASE_URL}/api/v5/public/instruments").mock(
        return_value=httpx.Response(
            200, json={"code": "0", "data": [{"lotSz": "0.001", "minSz": "0.01", "tickSz": "0.01"}]}
        )
    )
    async with OkxTradeClient("k", "s", "p") as c:
        assert await c.oco("SOL-EUR", "0.5", "178.50", "165.75") == "77"
        assert await c.algo_state("77") == "effective"
        assert await c.algo_status("77") == ("effective", "tp")
        assert (await c.lot_rules("SOL-EUR")).tick_size == Decimal("0.01")
    body = json.loads(route.calls.last.request.content)
    assert body["ordType"] == "oco" and body["side"] == "sell" and body["tdMode"] == "cash"
    assert body["tpTriggerPx"] == "178.50" and body["slTriggerPx"] == "165.75"
    assert body["tpOrdPx"] == body["slOrdPx"] == "-1"


@respx.mock
async def test_algo_state_empty() -> None:
    respx.get(f"{BASE_URL}/api/v5/trade/order-algo").mock(
        return_value=httpx.Response(200, json={"code": "0", "data": []})
    )
    async with OkxTradeClient("k", "s", "p") as c:
        assert await c.algo_state("1") == ""
        assert await c.algo_status("1") == ("", "")


# --- order flow ----------------------------------------------------------------------


class FakeTrade:
    demo = True

    def __init__(self, *, eur: float = 1000.0, oco_error: str = "", fill_qty: float = 0.5) -> None:
        self.eur = eur
        self.oco_error = oco_error
        self.fill_qty = fill_qty
        self.calls: list[tuple[Any, ...]] = []
        self.polls = 0

    async def lot_rules(self, inst_id: str) -> LotRules:
        return LotRules(
            lot_size=Decimal("0.001"), min_size=Decimal("0.01"), tick_size=Decimal("0.01")
        )

    async def market_order(self, inst_id: str, side: str, size: str, *, quote: bool) -> str:
        self.calls.append(("market", inst_id, side, size, quote))
        return "ord1"

    async def order(self, inst_id: str, order_id: str) -> OrderFill:
        self.polls += 1
        state = "filled" if self.polls > 1 else "live"
        return OrderFill(
            order_id=order_id,
            state=state,
            avg_price=100.0,
            filled=self.fill_qty if state == "filled" else 0.0,
            fee=-0.0005,
            fee_ccy="SOL",
        )

    async def oco(self, inst_id: str, size: str, take_profit: str, stop_loss: str) -> str:
        if self.oco_error:
            raise OkxError(self.oco_error)
        self.calls.append(("oco", inst_id, size, take_profit, stop_loss))
        return "algo1"

    async def algo_status(self, algo_id: str) -> tuple[str, str]:
        if algo_id == "broken":
            raise OkxError("nope")
        return "effective", "tp"

    async def available(self, ccy: str) -> float:
        if self.eur < 0:
            raise OkxError("sin saldo")
        return self.eur

    async def holdings(self) -> list[Holding]:
        def h(ccy: str, eq: float, avail: float, usd: float, ratio: str = "") -> Holding:
            return Holding.from_api(
                {
                    "ccy": ccy,
                    "eq": str(eq),
                    "availBal": str(avail),
                    "frozenBal": "0",
                    "eqUsd": str(usd),
                    "spotUplRatio": ratio,
                }
            )

        return [
            h("EUR", self.eur + 20, self.eur, self.eur),
            h("SOL", 0.4995, 0.0, 90, "0.03"),  # the bot's buy, locked by its OCO
            h("DOGE", 100, 100, 32, "-0.1"),  # bought elsewhere
            h("XYZ", 5, 5, 40),  # no EUR pair: valued in USD
            h("DUST", 0.0001, 0.0001, 0.01),
            h("ZERO", 0, 0, 0),
        ]

    async def pending_algos(self) -> list[AlgoOrder]:
        return [
            AlgoOrder.from_api(
                {
                    "algoId": "algo1",
                    "instId": "SOL-EUR",
                    "ordType": "oco",
                    "sz": "0.499",
                    "tpTriggerPx": "105",
                    "slTriggerPx": "97.5",
                }
            )
        ]


async def no_sleep(_: float) -> None:
    return None


def request(**kw: Any) -> OpenRequest:
    return OpenRequest(
        **({"pair": "SOL-EUR", "amount": 50.0, "suggested": 100.0, "current": 100.2} | kw)
    )


def test_check_request_rejections() -> None:
    p = BotParams()
    check_request(request(), p, 100)
    cases = [
        (request(pair="SOL-USDC"), "EUR"),
        (request(amount=0), "mayor que cero"),
        (request(amount=200), "Saldo insuficiente"),
        (request(current=102), "se ha movido"),
    ]
    for req, msg in cases:
        with pytest.raises(OrderRejected, match=msg):
            check_request(req, p, 100)
    check_request(request(amount=90), p, 100)  # no cap by default
    with pytest.raises(OrderRejected, match="máximo"):
        check_request(request(amount=90), BotParams(max_amount=80), 100)


async def test_open_buys_then_places_oco_from_fill(tmp_path: Path) -> None:
    client = FakeTrade()
    log = TradeLog(tmp_path / "t.json")
    trade = await BotExecutor(client, log, sleep=no_sleep).open(request(), BotParams())
    assert client.calls[0] == ("market", "SOL-EUR", "buy", "50.00", True)
    assert client.calls[1] == ("oco", "SOL-EUR", "0.499", "105.00", "97.50")
    assert trade.algo_id == "algo1" and trade.algo_state == "live" and not trade.warning
    assert trade.quantity == pytest.approx(0.4995) and trade.entry == 100.0
    assert log.all()[0].pair == "SOL-EUR"


async def test_open_reports_oco_failure_and_tiny_fills(tmp_path: Path) -> None:
    log = TradeLog(tmp_path / "t.json")
    failed = await BotExecutor(FakeTrade(oco_error="51000"), log, sleep=no_sleep).open(
        request(), BotParams()
    )
    assert failed.algo_id is None and "rechazó el TP/SL" in failed.warning
    tiny = await BotExecutor(FakeTrade(fill_qty=0.005), log, sleep=no_sleep).open(
        request(), BotParams()
    )
    assert "mínimo de OKX" in tiny.warning
    assert len(log.all()) == 2


async def test_open_rejects_before_any_order(tmp_path: Path) -> None:
    client = FakeTrade(eur=10)
    with pytest.raises(OrderRejected):
        await BotExecutor(client, TradeLog(tmp_path / "t.json")).open(request(), BotParams())
    assert client.calls == []


async def test_unfilled_order_raises(tmp_path: Path) -> None:
    class Never(FakeTrade):
        async def order(self, inst_id: str, order_id: str) -> OrderFill:
            return OrderFill(
                order_id=order_id, state="canceled", avg_price=0, filled=0, fee=0, fee_ccy=""
            )

    with pytest.raises(OkxError, match="no se ejecutó"):
        await BotExecutor(Never(), TradeLog(tmp_path / "t.json"), sleep=no_sleep).open(
            request(), BotParams()
        )


async def test_refresh_states(tmp_path: Path) -> None:
    log = TradeLog(tmp_path / "t.json")
    base = BotTrade(
        pair="SOL-EUR",
        opened=datetime(2026, 12, 1, tzinfo=UTC),
        demo=True,
        amount=50,
        quantity=0.5,
        entry=100,
        suggested=100,
        take_profit=105,
        stop_loss=97.5,
        order_id="o",
    )
    log.save(
        [
            base.model_copy(update={"algo_id": "a", "algo_state": "live"}),
            base.model_copy(update={"algo_id": "broken", "algo_state": "live"}),
            base.model_copy(update={"algo_id": "c", "algo_state": "canceled"}),
        ]
    )
    trades = await BotExecutor(FakeTrade(), log).refresh_states()
    assert [t.algo_state for t in trades] == ["effective", "live", "canceled"]
    assert log.all()[0].algo_state == "effective"


# --- service -------------------------------------------------------------------------


def test_next_close() -> None:
    t = datetime(2026, 12, 9, 10, 7, 30, tzinfo=UTC)
    assert next_close(t, 15) == datetime(2026, 12, 9, 10, 15, tzinfo=UTC)
    assert next_close(t, 30) == datetime(2026, 12, 9, 10, 30, tzinfo=UTC)
    assert next_close(t, 60) == datetime(2026, 12, 9, 11, 0, tzinfo=UTC)
    assert next_close(datetime(2026, 12, 9, 10, 45, tzinfo=UTC), 15).minute == 0


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make_service(tmp_path: Path, *, trade: FakeTrade | None = None) -> tuple[BotService, Clock]:
    clock = Clock()
    service = BotService(
        BotSettings(data_dir=tmp_path, okx_demo=True),
        okx=FakeMarket(),
        clock=clock,  # type: ignore[arg-type]
    )
    if trade is not None:
        service.trade = trade  # type: ignore[assignment]
        service.executor = BotExecutor(trade, service.trade_log, sleep=no_sleep)
    return service, clock


async def test_service_scan_prepare_and_confirm(tmp_path: Path) -> None:
    service, clock = make_service(tmp_path, trade=FakeTrade())
    assert service.can_trade and service.demo
    assert service.prepare("SOL-EUR", 50) is None  # nothing scanned yet
    await service.run_scan()
    assert service.suggestion("SOL-EUR") is not None and service.suggestion("X-EUR") is None

    pending = service.prepare("SOL-EUR", 50)
    assert pending is not None and pending.suggested == 170.0
    # current price comes from tickers: 170 == suggested, no drift
    trade = await service.confirm(pending.token)
    assert trade.pair == "SOL-EUR"
    with pytest.raises(OrderRejected, match="caducado"):
        await service.confirm(pending.token)  # one use only

    late = service.prepare("SOL-EUR", 50)
    assert late is not None
    clock.now += 301
    with pytest.raises(OrderRejected, match="caducado"):
        await service.confirm(late.token)


async def test_service_without_keys_and_failed_scan(tmp_path: Path) -> None:
    service, _ = make_service(tmp_path)
    assert not service.can_trade
    with pytest.raises(OrderRejected, match="claves"):
        await service.confirm("x")

    class Broken(FakeMarket):
        async def instruments(self, inst_type: str = "SPOT") -> list[Instrument]:
            raise OkxError("down")

    service.okx = Broken()  # type: ignore[assignment]
    assert await service.run_scan() is None and service.error == "down"


async def test_changing_bar_drops_old_suggestions(tmp_path: Path) -> None:
    service, _ = make_service(tmp_path)
    await service.run_scan()
    service.update_params(service.params.model_copy(update={"rsi_min": 50}))
    assert service.result is not None
    service.update_params(service.params.model_copy(update={"bar": "1H"}))
    assert service.result is None
    assert ParamsStore(tmp_path / "bot_params.json").load().bar == "1H"


def test_settings_build_trade_client_with_keys(tmp_path: Path) -> None:
    s = BotSettings(
        data_dir=tmp_path,
        okx_api_key="k",
        okx_api_secret="s",  # noqa: S106
        okx_passphrase="p",  # noqa: S106
        okx_demo=False,
    )
    service = BotService(s)
    assert s.okx_ready and s.okx_base_url == "https://eea.okx.com"
    assert service.can_trade and service.trade is not None and not service.trade.demo


# --- panel ---------------------------------------------------------------------------


def test_formatters_and_form_parsing() -> None:
    assert (
        price(None) == "—" and price(64321.5) == "64.321,50" and price(0.000123456) == "0,000123456"
    )
    assert num(None) == "—" and num(12345.678, 2) == "12.345,68"
    p = params_from_form({"bar": "30m", "rsi_min": "55,5", "use_ema": "on", "junk": "x"})
    assert p.bar == "30m" and p.rsi_min == 55.5 and p.use_ema and not p.use_macd


async def test_panel_end_to_end(tmp_path: Path) -> None:
    service, _ = make_service(tmp_path, trade=FakeTrade())
    client = TestClient(create_app(service), headers={"X-Ingress-Path": "/api/hassio_ingress/abc"})

    home = client.get("/")
    assert (
        home.status_code == 200 and "Todavía no hay análisis" in home.text and "DEMO" in home.text
    )

    scanned = client.post("/analizar", follow_redirects=False)
    assert scanned.status_code == 303 and scanned.headers["location"] == "/api/hassio_ingress/abc/"
    home = client.get("/")
    assert "SOL-EUR" in home.text and "Revisar" in home.text and "A una regla" in home.text

    assert "Disponible para operar" in home.text and 'value="1000.00"' in home.text
    bad = client.post("/revisar", data={"pair": "SOL-EUR", "amount": "0"})
    assert bad.status_code == 400 and "mayor que cero" in bad.text
    service.params = BotParams(max_amount=100)
    capped = client.post("/revisar", data={"pair": "SOL-EUR", "amount": "500"})
    assert capped.status_code == 400 and "máximo por orden" in capped.text
    service.params = BotParams()
    gone = client.post("/revisar", data={"pair": "ZZZ-EUR", "amount": "10"})
    assert gone.status_code == 400 and "ya no está" in gone.text
    nan = client.post("/revisar", data={"pair": "SOL-EUR", "amount": "abc"})
    assert nan.status_code == 400

    review = client.post("/revisar", data={"pair": "SOL-EUR", "amount": "50"})
    assert review.status_code == 200 and "Confirmar compra" in review.text
    token = review.text.split('name="token" value="')[1].split('"')[0]
    done = client.post("/confirmar", data={"token": token})
    assert done.status_code == 200 and "Posición abierta" in done.text
    again = client.post("/confirmar", data={"token": token})
    assert again.status_code == 400 and "caducado" in again.text

    trades = client.get("/operaciones")
    text = trades.text
    assert "SOL-EUR" in text and "live" in text and "Posiciones abiertas" in text
    assert "DOGE" in text and "Externa" in text and "Bot" in text and "XYZ" in text
    assert "DUST" not in text and "1 ocultas" in text and "TP 105" in text
    assert "Sin protección" in text and "-10,00 %" in text
    assert "Resultado abierto" in text and "cada 60 s" in text and 'id="live"' in text
    assert client.post("/operaciones/actualizar", follow_redirects=False).status_code == 303
    assert "effective" in client.get("/operaciones").text
    assert client.get("/salud").text == "ok"


def test_panel_params_and_no_keys(tmp_path: Path) -> None:
    service, _ = make_service(tmp_path)
    client = TestClient(create_app(service))
    page = client.get("/parametros")
    assert page.status_code == 200 and 'name="ema_period" value="100"' in page.text

    form = {k: str(v) for k, v in BotParams().model_dump().items() if not isinstance(v, bool)}
    form |= {"rsi_min": "55", "use_rsi": "on"}
    saved = client.post("/parametros", data=form, follow_redirects=False)
    assert saved.status_code == 303 and saved.headers["location"].endswith("guardado=1")
    assert service.params.rsi_min == 55 and not service.params.use_ema
    assert "Parámetros guardados" in client.get("/parametros?guardado=1").text

    wrong = client.post("/parametros", data=form | {"macd_fast": "40"})
    assert wrong.status_code == 400 and "rápida" in wrong.text
    assert client.post("/parametros/restablecer", follow_redirects=False).status_code == 303
    assert service.params == BotParams()

    assert "Sin claves de OKX" in client.get("/").text
    client.post("/analizar")
    review = client.post("/revisar", data={"pair": "SOL-EUR", "amount": "10"})
    assert review.status_code == 400 and "claves" in review.text
    assert client.post("/operaciones/actualizar", follow_redirects=False).status_code == 303
    assert "Todavía no has abierto" in client.get("/operaciones").text
    assert "no puedo leer tus posiciones" in client.get("/operaciones").text


async def test_balance_cache_errors_and_portfolio_failure(tmp_path: Path) -> None:
    trade = FakeTrade()
    service, clock = make_service(tmp_path, trade=trade)
    assert await service.available_eur() == 1000
    trade.eur = 10
    assert await service.available_eur() == 1000  # cached
    clock.now += 31
    assert await service.available_eur() == 10
    trade.eur = -1
    clock.now += 31
    assert await service.available_eur() is None and service.balance_error == "sin saldo"
    client = TestClient(create_app(service))
    assert "No he podido leer tu saldo" in client.get("/").text

    class Down(FakeTrade):
        async def holdings(self) -> list[Holding]:
            raise OkxError("caída")

    service.trade = Down()  # type: ignore[assignment]
    assert "No he podido leer tu cuenta de OKX: caída" in client.get("/operaciones").text
    no_keys, _ = make_service(tmp_path)
    assert await no_keys.available_eur() is None and await no_keys.portfolio() is None


def test_portfolio_matches_only_open_bot_trades() -> None:
    from ha_trading_helper.bot.portfolio import build

    trade = BotTrade(
        pair="SOL-EUR",
        opened=datetime(2026, 12, 1, tzinfo=UTC),
        demo=True,
        amount=50,
        quantity=0.5,
        entry=100,
        suggested=100,
        take_profit=105,
        stop_loss=97.5,
        order_id="o",
        algo_state="effective",
    )
    sol = Holding(ccy="SOL", equity=1, available=1, frozen=0, equity_usd=120)
    tickers = [Ticker(inst_id="SOL-EUR", last=110, bid=None, ask=None, volume_24h_quote=1)]
    book = build([sol], tickers, [], [trade])
    assert not book.positions[0].by_bot and book.positions[0].entry_pnl_pct is None
    assert book.eur_available == 0 and book.value_eur == 110
    live = build([sol], tickers, [], [trade.model_copy(update={"algo_state": "live"})])
    assert live.positions[0].entry_pnl_pct == pytest.approx(10)
    pos = live.positions[0]
    assert pos.pnl_eur == pytest.approx(10) and pos.pnl_pct == pytest.approx(10)
    assert live.pnl_eur == pytest.approx(10)


def test_external_result_converted_from_usd() -> None:
    from ha_trading_helper.bot.portfolio import build

    held = [
        Holding(
            ccy="ETH", equity=1, available=1, frozen=0, equity_usd=2000, pnl_usd=100, pnl_ratio=0.05
        ),
        Holding(ccy="XYZ", equity=1, available=1, frozen=0, equity_usd=50, pnl_usd=5),
        Holding(ccy="ADA", equity=10, available=10, frozen=0, equity_usd=5),
    ]
    tickers = [
        Ticker(inst_id="ETH-EUR", last=1800, bid=None, ask=None, volume_24h_quote=1),
        Ticker(inst_id="ADA-EUR", last=0.45, bid=None, ask=None, volume_24h_quote=1),
    ]
    book = build(held, tickers, [], [])
    eth, xyz, ada = (next(p for p in book.positions if p.ccy == c) for c in ("ETH", "XYZ", "ADA"))
    assert eth.pnl_eur == pytest.approx(90) and eth.pnl_pct == pytest.approx(5)
    assert xyz.pnl_eur is None  # no EUR pair to convert with
    assert ada.pnl_eur is None and ada.pnl_pct is None
    assert book.pnl_eur == pytest.approx(90)
    assert build(held[2:], tickers, [], []).pnl_eur is None


@respx.mock
async def test_holdings_and_pending_algos_requests() -> None:
    respx.get(f"{BASE_URL}/api/v5/account/balance").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "0",
                "data": [
                    {
                        "details": [
                            {
                                "ccy": "EUR",
                                "eq": "120.5",
                                "availBal": "100",
                                "frozenBal": "20.5",
                                "eqUsd": "130",
                            },
                            {
                                "ccy": "SOL",
                                "eq": "2",
                                "availBal": "",
                                "frozenBal": "2",
                                "eqUsd": "300",
                                "spotUpl": "12",
                                "spotUplRatio": "0.04",
                            },
                        ]
                    }
                ],
            },
        )
    )
    route = respx.get(f"{BASE_URL}/api/v5/trade/orders-algo-pending").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "0",
                "data": [
                    {
                        "algoId": "9",
                        "instId": "SOL-EUR",
                        "ordType": "conditional",
                        "sz": "2",
                        "tpTriggerPx": "",
                        "slTriggerPx": "90",
                    }
                ],
            },
        )
    )
    async with OkxTradeClient("k", "s", "p") as c:
        eur, sol = await c.holdings()
        algos = await c.pending_algos()
    assert eur.available == 100 and eur.frozen == 20.5 and eur.pnl_ratio is None
    assert sol.available == 0 and sol.pnl_usd == 12 and sol.pnl_ratio == 0.04
    assert algos[0].take_profit is None and algos[0].stop_loss == 90
    assert route.calls.last.request.url.params["ordType"] == "conditional,oco"


@respx.mock
async def test_holdings_empty_account() -> None:
    respx.get(f"{BASE_URL}/api/v5/account/balance").mock(
        return_value=httpx.Response(200, json={"code": "0", "data": []})
    )
    async with OkxTradeClient("k", "s", "p") as c:
        assert await c.holdings() == []


def test_result_uses_okx_figures_at_usdt_eur_rate() -> None:
    from ha_trading_helper.bot.portfolio import build

    trade = BotTrade(
        pair="SOL-EUR",
        opened=datetime(2026, 12, 1, tzinfo=UTC),
        demo=False,
        amount=50,
        quantity=1,
        entry=100,
        suggested=100,
        take_profit=105,
        stop_loss=97.5,
        order_id="o",
    )
    sol = Holding(
        ccy="SOL",
        equity=1,
        available=0,
        frozen=1,
        equity_usd=125,
        pnl_usd=20,
        pnl_ratio=0.19,
        avg_cost_usd=105,
    )
    tickers = [
        Ticker(inst_id="SOL-EUR", last=110, bid=None, ask=None, volume_24h_quote=1),
        Ticker(inst_id="USDT-EUR", last=0.9, bid=None, ask=None, volume_24h_quote=1),
    ]
    book = build([sol], tickers, [], [trade])
    pos = book.positions[0]
    # OKX's figures win over the bot's own entry, converted at USDT-EUR.
    assert pos.from_okx and pos.by_bot and book.eur_per_usd == 0.9
    assert pos.pnl_eur == pytest.approx(18) and pos.pnl_pct == pytest.approx(19)
    assert pos.avg_cost_eur == pytest.approx(94.5)
    assert Holding.from_api({"ccy": "X", "openAvgPx": "1.5"}).avg_cost_usd == 1.5


def test_okx_chart_links(tmp_path: Path) -> None:
    from ha_trading_helper.bot.web import okx_url

    assert okx_url("SOL-EUR") == "https://www.okx.com/trade-spot/sol-eur"
    service, _ = make_service(tmp_path, trade=FakeTrade())
    client = TestClient(create_app(service))
    client.post("/analizar")
    assert 'href="https://www.okx.com/trade-spot/sol-eur" target="_blank"' in client.get("/").text
    assert "https://www.okx.com/trade-spot/doge-eur" in client.get("/operaciones").text


# --- higher timeframe ------------------------------------------------------------------


def test_higher_timeframe_checks_pair_and_btc() -> None:
    params = BotParams(use_htf=True, use_btc=True)
    up = frame(rising_closes())
    down = frame([200 * 0.995**i for i in range(120)])
    e = evaluate("SOL-EUR", up, params, 50_000, htf=up, btc=up)
    assert e.passed and {"htf", "btc"} <= {c.key for c in e.checks}
    htf = next(c for c in e.checks if c.key == "htf")
    assert htf.label == "4H: precio > EMA 50 y subiendo" and "EMA sube" in htf.detail
    failed = evaluate("SOL-EUR", up, params, 50_000, htf=up, btc=down)
    assert [c.key for c in failed.failed] == ["btc"]
    assert "EMA baja" in failed.failed[0].detail and failed.failed[0].label.startswith("BTC 4H")
    missing = evaluate("SOL-EUR", up, params, 50_000, htf=up.iloc[:20], btc=None)
    assert {c.key for c in missing.failed} == {"htf", "btc"}
    assert "20 velas de 4H; hacen falta 51" in missing.failed[0].detail
    # Without the slope only the close counts.
    flat = BotParams(use_htf=True, htf_rising=False)
    assert (
        "subiendo"
        not in next(
            c for c in evaluate("X", up, flat, 50_000, htf=up).checks if c.key == "htf"
        ).label
    )


def test_higher_timeframe_must_be_longer_than_the_bar() -> None:
    with pytest.raises(ValueError, match="temporalidad superior"):
        BotParams(bar="1H", htf_bar="1H")
    assert BotParams(bar="1H", htf_bar="4H").htf_warmup == 51


async def test_scan_downloads_higher_candles_only_when_needed() -> None:
    market = FakeMarket()
    result = await scan(market, BotParams(use_htf=True, use_btc=True), concurrency=2)
    assert ("BTC-EUR", "4H") in market.requested and ("SOL-EUR", "4H") in market.requested
    assert [s.pair for s in result.suggestions] == ["SOL-EUR"]

    class NoBtc(FakeMarket):
        async def recent_candles(
            self, inst_id: str, bar: str = "4H", limit: int = 300
        ) -> list[Candle]:
            if inst_id == "BTC-EUR":
                raise OkxError("down")
            return await super().recent_candles(inst_id, bar, limit)

    broken = await scan(NoBtc(), BotParams(use_btc=True), concurrency=2)
    assert "BTC-EUR 4H: down" in broken.errors and not broken.suggestions
    assert any(f.key == "btc" for e in broken.near for f in e.failed)


def test_params_form_reads_the_higher_timeframe() -> None:
    p = params_from_form({"use_btc": "on", "htf_bar": "1D", "htf_ema_period": "20"})
    assert p.use_btc and not p.use_htf and not p.htf_rising
    assert p.htf_bar == "1D" and p.htf_ema_period == 20


def test_stablecoins_and_other_quotes_are_not_tradable() -> None:
    assert tradable_pair("SOL-EUR")
    assert not tradable_pair("USDT-EUR") and not tradable_pair("EURC-EUR")
    assert not tradable_pair("SOL-USDC") and not tradable_pair("SOL-EUR", "suspend")
    assert not tradable_pair("SOL-EUR", category="2")


# --- maximum of positions ----------------------------------------------------------------


def test_amount_is_a_share_of_the_account_with_max_positions() -> None:
    p = BotParams(max_positions=4)
    assert p.amount_for(1000, account=2000) == 500
    assert p.amount_for(300, account=2000) == 300  # never more than the EUR available
    assert p.amount_for(1000) == 1000  # account unknown: amount_pct of the available
    assert BotParams(max_positions=4, max_amount=100).amount_for(1000, account=2000) == 100
    assert BotParams(max_positions=0, amount_pct=10).amount_for(1000, account=9e9) == 100


def test_stablecoins_do_not_take_a_slot() -> None:
    from ha_trading_helper.bot.portfolio import build

    def h(ccy: str, eq: float, usd: float) -> Holding:
        return Holding.from_api(
            {"ccy": ccy, "eq": str(eq), "availBal": str(eq), "frozenBal": "0", "eqUsd": str(usd)}
        )

    tickers = [
        Ticker(inst_id="SOL-EUR", last=100.0, bid=None, ask=None, volume_24h_quote=1),
        Ticker(inst_id="USDC-EUR", last=0.9, bid=None, ask=None, volume_24h_quote=1),
    ]
    book = build([h("EUR", 100, 115), h("SOL", 1, 115), h("USDC", 50, 50)], tickers, [], [])
    assert book.open_positions == 1
    assert book.account_eur == pytest.approx(100 + 100 + 45)


async def test_max_positions_in_the_panel_and_on_confirm(tmp_path: Path) -> None:
    service, _ = make_service(tmp_path, trade=FakeTrade())
    client = TestClient(create_app(service))
    client.post("/analizar")
    service.update_params(BotParams(max_positions=5))
    home = client.get("/").text
    assert "1/5 de la cuenta" in home and "3 / 5" in home and "el máximo de" not in home
    service.update_params(BotParams(max_positions=3))
    full = client.get("/").text
    assert "el máximo de 3" in full and "disabled>Revisar" in full
    pending = service.prepare("SOL-EUR", 50)
    assert pending is not None
    with pytest.raises(OrderRejected, match="Ya tienes 3 posiciones abiertas"):
        await service.confirm(pending.token)

    class Broken(FakeTrade):
        async def holdings(self) -> list[Holding]:
            raise OkxError("caído")

    service.trade = Broken()  # type: ignore[assignment]
    service._balance = None
    broken = client.get("/").text
    assert "caído" in broken
