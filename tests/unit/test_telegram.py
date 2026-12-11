"""Notices to the Telegram channel: the Bot API client and what every app sends."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx
from structlog.testing import capture_logs

from ha_trading_helper.bot import notices
from ha_trading_helper.bot.executor import BotTrade
from ha_trading_helper.config import Settings
from ha_trading_helper.intraday.alerts import Alert
from ha_trading_helper.intraday.monitor import Monitor
from ha_trading_helper.journal.config import JournalSettings
from ha_trading_helper.journal.models import Fill
from ha_trading_helper.journal.service import JournalService, fills_text
from ha_trading_helper.journal.store import Store
from ha_trading_helper.okx.client import OkxError
from ha_trading_helper.publish.telegram import (
    CAPTION_LIMIT,
    TEXT_LIMIT,
    TelegramNotifier,
    clip,
    keyboard_markup,
)
from ha_trading_helper.scheduler import Runner, notice_text
from ha_trading_helper.strategy.actions import Action
from ha_trading_helper.strategy.plain import Point
from ha_trading_helper.strategy.signal import Signal
from tests.unit.journal_data import FILLS
from tests.unit.test_bot import FakeTrade, make_service
from tests.unit.test_intraday import settings as intraday_settings
from tests.unit.test_journal_app import FakeOkx

TOKEN = "123456:test-token"  # noqa: S105 - not a real token
API = f"https://api.telegram.org/bot{TOKEN}"
CHAT = "-1001234567890"


async def no_close() -> None:
    return None


class FakeNotifier:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.keyboards: list[list[str] | None] = []
        self.photos: list[tuple[bytes, str]] = []
        self.closed = False

    async def send(self, text: str, *, keyboard: list[str] | None = None) -> bool:
        self.texts.append(text)
        self.keyboards.append(keyboard)
        return True

    async def send_photo(self, png: bytes, caption: str = "") -> bool:
        self.photos.append((png, caption))
        return True

    async def aclose(self) -> None:
        self.closed = True


def notifier() -> TelegramNotifier:
    async def no_sleep(_: float) -> None:
        return None

    return TelegramNotifier(TOKEN, CHAT, sleep=no_sleep)


# --- Bot API client ------------------------------------------------------------------


def test_from_settings_needs_token_and_chat() -> None:
    assert TelegramNotifier.from_settings(Settings(_env_file=None)) is None  # type: ignore[call-arg]
    half = Settings(_env_file=None, telegram_bot_token=TOKEN)  # type: ignore[call-arg]
    assert not half.telegram_ready and TelegramNotifier.from_settings(half) is None
    full = Settings(_env_file=None, telegram_bot_token=TOKEN, telegram_chat_id=CHAT)  # type: ignore[call-arg]
    made = TelegramNotifier.from_settings(full)
    assert made is not None and made.chat_id == CHAT


def test_clip_and_keyboard() -> None:
    assert clip("abc", 5) == "abc"
    assert clip("abcdef", 4) == "abc…"
    assert keyboard_markup(["Comprar:/hth buy SOL-EUR, No:/hth no x"]) == {
        "inline_keyboard": [
            [
                {"text": "Comprar", "callback_data": "/hth buy SOL-EUR"},
                {"text": "No", "callback_data": "/hth no x"},
            ]
        ]
    }


@respx.mock
async def test_send_message_and_photo() -> None:
    msg = respx.post(f"{API}/sendMessage").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {}})
    )
    photo = respx.post(f"{API}/sendPhoto").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {}})
    )
    n = notifier()
    assert await n.send("x" * (TEXT_LIMIT + 10), keyboard=["Comprar:/hth buy SOL-EUR"])
    body = json.loads(msg.calls.last.request.content)
    assert body["chat_id"] == CHAT and len(body["text"]) == TEXT_LIMIT
    assert body["reply_markup"]["inline_keyboard"][0][0]["text"] == "Comprar"
    assert await n.send("hola")
    assert "reply_markup" not in json.loads(msg.calls.last.request.content)
    assert await n.send_photo(b"\x89PNG", "c" * (CAPTION_LIMIT + 1))
    sent = photo.calls.last.request.content
    assert b"\x89PNG" in sent and CHAT.encode() in sent
    await n.aclose()


@respx.mock
async def test_retries_once_after_flood_limit() -> None:
    route = respx.post(f"{API}/sendMessage").mock(
        side_effect=[
            httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 3}}),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    assert await notifier().send("hola")
    assert route.call_count == 2

    route.side_effect = [httpx.Response(429, text="slow down")] * 2
    assert not await notifier().send("hola")


@respx.mock
async def test_failures_are_logged_without_the_token() -> None:
    respx.post(f"{API}/sendMessage").mock(
        return_value=httpx.Response(
            400, json={"ok": False, "description": f"Bad Request: chat not found ({TOKEN})"}
        )
    )
    with capture_logs() as logs:
        assert not await notifier().send("hola")
    assert logs[0]["status"] == 400 and "chat not found" in logs[0]["error"]
    assert TOKEN not in json.dumps(logs)

    respx.post(f"{API}/sendMessage").mock(side_effect=httpx.ConnectError(f"no route {API}"))
    with capture_logs() as logs:
        assert not await notifier().send("hola")
    assert TOKEN not in json.dumps(logs) and "***" in logs[0]["error"]

    respx.post(f"{API}/sendMessage").mock(return_value=httpx.Response(502, text="<html>"))
    assert not await notifier().send("hola")
    respx.post(f"{API}/sendMessage").mock(return_value=httpx.Response(200, json=["?"]))
    assert not await notifier().send("hola")


# --- HA Trading Helper: ENTRAR / SALIR -----------------------------------------------


def signal(pair: str, action: Action) -> Signal:
    return Signal.model_construct(
        pair=pair,
        action=action,
        score=82,
        explanation=[
            Point(icon="📈", title="Tendencia", text="al alza"),
            Point(icon="•", title="x"),
        ],
    )


def test_notice_text() -> None:
    text = notice_text(signal("SOL-USDC", Action.ENTER), demo=True)
    assert text.splitlines() == ["[DEMO] SOL-USDC: ENTRAR (82/100)", "📈 Tendencia: al alza", "• x"]


async def test_runner_notifies_entries_and_exits(tmp_path: Path) -> None:
    r = Runner(Settings(_env_file=None, data_dir=tmp_path))  # type: ignore[call-arg]
    await r.notify([signal("SOL-USDC", Action.ENTER)])  # no channel configured: nothing
    fake = FakeNotifier()
    r.telegram = fake  # type: ignore[assignment]
    r._chart = ("SOL-USDC", b"png")
    await r.notify(
        [
            signal("SOL-USDC", Action.ENTER),
            signal("ETH-USDC", Action.WAIT),
            signal("BTC-USDC", Action.EXIT),
        ]
    )
    assert [t.splitlines()[0] for t in fake.texts] == [
        "SOL-USDC: ENTRAR (82/100)",
        "BTC-USDC: SALIR (82/100)",
    ]
    assert fake.photos == [(b"png", "SOL-USDC: ENTRAR")]
    assert fake.keyboards == [None, None]  # no buttons while trading is off


async def test_runner_adds_trade_buttons_when_trading(tmp_path: Path) -> None:
    s = Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=tmp_path,
        trading_enabled=True,
        okx_api_key="k",
        okx_api_secret="s",  # noqa: S106
        okx_passphrase="p",  # noqa: S106
    )
    r = Runner(s)
    fake = FakeNotifier()
    r.telegram = fake  # type: ignore[assignment]
    await r.notify([signal("SOL-USDC", Action.ENTER), signal("BTC-USDC", Action.EXIT)])
    assert fake.keyboards == [["Comprar:/hth buy SOL-USDC"], ["Vender:/hth sell BTC-USDC"]]
    assert fake.texts[0].startswith("[DEMO] ")
    assert r.trade_client is not None
    await r.trade_client.__aexit__(None, None, None)


# --- Monitor intradía ----------------------------------------------------------------


async def test_monitor_sends_the_alerts_of_a_cycle_together(tmp_path: Path) -> None:
    m = Monitor(intraday_settings(tmp_path))
    when = datetime(2026, 12, 1, 10, tzinfo=UTC)
    alerts = [
        Alert(when, "SOL-USDC", "volumen", "SOL-USDC: volumen 4 veces lo normal.", 100.0),
        Alert(when, "BTC-USDC", "maximo_24h", "BTC-USDC: máximo de 24 h.", 90000.0),
    ]
    await m.notify(alerts)  # no channel: nothing to do
    fake = FakeNotifier()
    m.telegram = fake  # type: ignore[assignment]
    await m.notify([])
    await m.notify(alerts)
    assert fake.texts == [
        "🔔 Monitor intradía\n• SOL-USDC: volumen 4 veces lo normal.\n• BTC-USDC: máximo de 24 h."
    ]
    m.store.close()


# --- Bitácora OKX --------------------------------------------------------------------


def test_fills_text_groups_by_order() -> None:
    part = Fill("2004", "t4", "o3", "SOL-USDC", "sell", 62.0, 0.5, 0, "USDC", 0, "T", FILLS[2].ts)
    text = fills_text([part, *FILLS])
    assert text.splitlines() == [
        "📒 Bitácora OKX: operaciones nuevas",
        "• Compra de 1,00 SOL (SOL-USDC) a 50,00 = 50,00 USDC",
        "• Compra de 1,00 SOL (SOL-USDC) a 40,00 = 40,00 USDC",
        "• Venta de 2,00 SOL (SOL-USDC) a 60,50 = 121,00 USDC",
    ]
    many = [
        Fill(str(3000 + i), "t", f"o{i}", "SOL-USDC", "buy", 1.0, 0.0, 0, "SOL", 0, "T", i)
        for i in range(12)
    ]
    lines = fills_text(many).splitlines()
    assert len(lines) == 12 and lines[1].endswith("= 0,00 USDC")
    assert lines[-1] == "… y 2 órdenes más (ver la Bitácora)."


async def test_journal_notifies_new_fills_but_not_the_first_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeOkx()

    class Client:
        async def __aenter__(self) -> FakeOkx:
            return fake

        async def __aexit__(self, *exc: object) -> None:
            return None

    keys = {"okx_api_key": "k", "okx_api_secret": "s", "okx_passphrase": "p", "mqtt_enabled": False}
    store = Store("sqlite://")
    service = JournalService(JournalSettings.model_validate(keys), store=store)
    telegram = FakeNotifier()
    service.telegram = telegram  # type: ignore[assignment]
    monkeypatch.setattr(service, "client", Client)

    await service.sync()  # whole history: no notice
    assert telegram.texts == []

    store2 = Store("sqlite://")
    store2.save_fills(FILLS[:1])
    service.store = store2
    result = await service.sync()
    assert result is not None and [f.bill_id for f in result.fills] == ["2002", "2003"]
    assert len(telegram.texts) == 1 and "Venta de 1,50 SOL" in telegram.texts[0]
    await service.sync()  # nothing new
    assert len(telegram.texts) == 1


# --- Trading Bot ---------------------------------------------------------------------


def bot_trade(**kw: object) -> BotTrade:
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
        algo_id="a",
    )
    return base.model_copy(update=kw)


def test_bot_notice_texts() -> None:
    bought = notices.bought_text(bot_trade(warning="Pon el TP/SL a mano."))
    assert bought.splitlines()[0] == "✅ Compra ejecutada [DEMO]: SOL-EUR"
    assert "(OCO en OKX)" in bought and bought.endswith("⚠️ Pon el TP/SL a mano.")
    assert "OCO" not in notices.bought_text(bot_trade(algo_id=None, demo=False))
    tp = notices.closed_text(bot_trade(closed_by="tp"))
    assert tp.startswith("🎯 Take profit ejecutado [DEMO]: SOL-EUR") and "+2,50 EUR (+5,00 %)" in tp
    sl = notices.closed_text(bot_trade(closed_by="sl", demo=False))
    assert sl.startswith("🛑 Stop loss ejecutado: SOL-EUR") and "-1,25 EUR (-2,50 %)" in sl
    assert "Mira el resultado en OKX" in notices.closed_text(bot_trade())
    assert "+0,00 %" in notices.closed_text(bot_trade(closed_by="tp", entry=0))
    assert notices.scan_error_text("down").endswith("el análisis falló: down")
    assert "[DEMO]: OKX no ejecutó la compra de SOL-EUR: x" in notices.order_error_text(
        "SOL-EUR", "x", True
    )


async def test_bot_notifies_new_suggestions_once(tmp_path: Path) -> None:
    service, _ = make_service(tmp_path)
    fake = FakeNotifier()
    service.telegram = fake  # type: ignore[assignment]
    await service.run_scan()
    assert len(fake.texts) == 1
    assert fake.texts[0].startswith("🤖 Trading Bot: sugerencias nuevas (velas de 15m)")
    assert "• SOL-EUR: entrada 170" in fake.texts[0]
    await service.run_scan()  # same suggestions: no repeat
    assert len(fake.texts) == 1


async def test_bot_notifies_scan_errors_once(tmp_path: Path) -> None:
    service, _ = make_service(tmp_path)
    fake = FakeNotifier()
    service.telegram = fake  # type: ignore[assignment]

    async def broken(*args: object, **kw: object) -> list[object]:
        raise OkxError("down")

    service.okx.instruments = broken  # type: ignore[method-assign]
    await service.run_scan()
    await service.run_scan()
    assert fake.texts == [notices.scan_error_text("down")]


async def test_bot_notifies_buys_rejections_and_closes(tmp_path: Path) -> None:
    trade = FakeTrade()
    service, _ = make_service(tmp_path, trade=trade)
    await service.refresh_trades()  # nothing to refresh yet
    await service.run_scan()
    fake = FakeNotifier()
    service.telegram = fake  # type: ignore[assignment]

    pending = service.prepare("SOL-EUR", 50)
    assert pending is not None
    await service.confirm(pending.token)
    assert fake.texts[-1].startswith("✅ Compra ejecutada [DEMO]: SOL-EUR")

    await service.refresh_trades()  # FakeTrade says the OCO fired on its TP
    assert fake.texts[-1].startswith("🎯 Take profit ejecutado [DEMO]: SOL-EUR")
    await service.refresh_trades()  # already known: no repeat
    assert len(fake.texts) == 2

    async def rejected(*args: object, **kw: object) -> str:
        raise OkxError("Insufficient balance")

    trade.market_order = rejected  # type: ignore[method-assign]
    again = service.prepare("SOL-EUR", 50)
    assert again is not None
    with pytest.raises(OkxError):
        await service.confirm(again.token)
    assert fake.texts[-1].endswith("OKX no ejecutó la compra de SOL-EUR: Insufficient balance")

    service.okx.aclose = no_close  # type: ignore[attr-defined]
    service.trade = None  # the fake has no HTTP session to close
    await service.aclose()
    assert fake.closed


async def test_bot_without_executor_skips_refresh(tmp_path: Path) -> None:
    service, _ = make_service(tmp_path)
    await service.refresh_trades()
    await service.notify("sin canal")  # no channel configured: nothing happens
