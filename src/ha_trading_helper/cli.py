"""Command line: scan, backtest, validate, publish, serve."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated

import pandas as pd
import structlog
import typer

from ha_trading_helper.backtest.engine import CostModel, EngineParams, backtest_pair
from ha_trading_helper.backtest.metrics import Metrics, compute_metrics
from ha_trading_helper.backtest.walkforward import save_report, walk_forward
from ha_trading_helper.config import Settings
from ha_trading_helper.okx.client import OkxClient
from ha_trading_helper.service import (
    ValidationHistory,
    load_history,
    load_validation_history,
    scan,
    validation_path,
)

if TYPE_CHECKING:
    from ha_trading_helper.bot.backtest import BacktestResult, Stats

app = typer.Typer(no_args_is_help=True, add_completion=False, help=__doc__)


def setup_logging(level: str, *, json_logs: bool = False) -> None:
    logging.basicConfig(level=level.upper(), format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    renderer: structlog.typing.Processor = (
        structlog.processors.JSONRenderer() if json_logs else structlog.dev.ConsoleRenderer()
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.format_exc_info,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelNamesMapping()[level.upper()]
        ),
    )


def _settings() -> Settings:
    settings = Settings()
    setup_logging(settings.log_level)
    return settings


def _engine_params(s: Settings) -> EngineParams:
    return EngineParams(
        enter_threshold=s.enter_threshold,
        min_history=s.min_history,
        stop_atr_mult=s.stop_atr_mult,
        trailing_atr_mult=s.trailing_atr_mult,
        weights=s.weights,
    )


def _print_metrics(title: str, m: Metrics) -> None:
    pf = f"{m.profit_factor:.2f}" if m.profit_factor is not None else "n/d"
    typer.echo(
        f"{title}: n={m.trades} aciertos={m.win_rate:.0%} esperanza={m.expectancy_r:+.3f}R "
        f"total={m.total_r:+.1f}R PF={pf} maxDD={m.max_drawdown_r:.1f}R "
        f"velas/op={m.avg_bars_held:.1f}"
    )


@app.command("scan")
def scan_cmd(
    once: Annotated[bool, typer.Option("--once", help="Run a single cycle (default)")] = True,
    top: Annotated[int, typer.Option(help="Pairs to show in detail")] = 3,
    as_json: Annotated[bool, typer.Option("--json", help="Print signals as JSON")] = False,
) -> None:
    """Score the universe and print the ranking with the reasons of each signal."""
    settings = _settings()

    async def run() -> None:
        async with OkxClient() as client:
            result = await scan(settings, client)
        ranked = result.ranked()
        if as_json:
            typer.echo(json.dumps([s.model_dump(mode="json") for s in ranked], indent=2))
            return
        typer.echo(f"Ranking ({len(ranked)} pares):")
        for n, s in enumerate(ranked, 1):
            typer.echo(f"{n:>2}. {s.pair:<14} {s.action.value:<8} {s.score:>3}/100")
        for s in ranked[:top]:
            typer.echo("\n" + s.render())
        for err in result.errors:
            typer.echo(f"! {err}", err=True)

    asyncio.run(run())


async def _load_history(
    settings: Settings, pairs: list[str], years: float
) -> tuple[dict[str, pd.DataFrame], pd.DataFrame]:
    async with OkxClient() as client:
        return await load_history(
            settings,
            client,
            pairs,
            years,
            progress=lambda p: typer.echo(f"  datos {p} ...", err=True),
        )


async def _load_validation_history(
    settings: Settings, pairs: list[str], years: float
) -> ValidationHistory:
    async with OkxClient() as client:
        return await load_validation_history(
            settings,
            client,
            years,
            pairs=pairs,
            progress=lambda p: typer.echo(f"  datos {p} ...", err=True),
        )


@app.command()
def backtest(
    pair: Annotated[list[str] | None, typer.Option(help="Pair(s); default = universe")] = None,
    years: Annotated[float, typer.Option(help="Years of history")] = 2.0,
    trades: Annotated[bool, typer.Option(help="List every trade")] = False,
) -> None:
    """Run the backtest with the configured threshold, fees and slippage."""
    settings = _settings()
    data, benchmark = asyncio.run(_load_history(settings, pair or [], years))
    costs = CostModel(settings.fee_pct, settings.slippage_pct)
    params = _engine_params(settings)
    every = []
    for name, frame in data.items():
        result = backtest_pair(name, frame, benchmark, params, costs)
        every += result
        _print_metrics(f"{name:<14}", compute_metrics(result))
        if trades:
            for t in result:
                typer.echo(
                    f"    {t.entry_time:%Y-%m-%d %H:%M} -> {t.exit_time:%Y-%m-%d %H:%M} "
                    f"{t.r_multiple:+.2f}R {t.exit_reason} (score {t.score})"
                )
    _print_metrics("TOTAL", compute_metrics(every))


@app.command()
def validate(
    pair: Annotated[list[str] | None, typer.Option(help="Pair(s); default = universe")] = None,
    years: Annotated[float, typer.Option(help="Years of history")] = 2.0,
    folds: Annotated[int, typer.Option(help="Walk-forward test windows")] = 4,
) -> None:
    """Walk-forward validation; writes validation-<quote>-<bar>.json used by live signals."""
    settings = _settings()
    history = asyncio.run(_load_validation_history(settings, pair or [], years))
    typer.echo(f"Universo: {history.universe_text}")
    result = walk_forward(
        history.data,
        history.benchmark,
        _engine_params(settings),
        CostModel(settings.fee_pct, settings.slippage_pct),
        folds=folds,
        max_positions=settings.max_positions,
        members=history.members,
    )
    for th, m in result.full_sample.items():
        _print_metrics(f"Muestra completa umbral {th}", m)
    for f in result.folds:
        _print_metrics(f"Ventana hasta {f.test_end:%Y-%m-%d} (umbral {f.threshold})", f.test)
    _print_metrics("FUERA DE MUESTRA", result.oos)
    path = validation_path(settings)
    save_report(result, path)
    verdict = "POSITIVA" if result.to_validation().positive else "NO positiva (solo informativa)"
    typer.echo(f"Validación {verdict}. Informe: {path}")


@app.command()
def publish() -> None:
    """Run one cycle and publish it to Home Assistant over MQTT."""
    from ha_trading_helper.scheduler import Runner

    settings = _settings()

    async def run() -> None:
        runner = Runner(settings)
        await runner.cycle()
        await runner.publisher.close()

    asyncio.run(run())


@app.command()
def serve() -> None:
    """Run forever: one cycle now and one after every candle close."""
    from ha_trading_helper.ha_app import with_supervisor_mqtt
    from ha_trading_helper.scheduler import Runner

    settings = with_supervisor_mqtt(Settings())
    setup_logging(settings.log_level, json_logs=True)
    asyncio.run(Runner(settings).run_forever())


intraday_app = typer.Typer(no_args_is_help=True, help="Intraday monitor (5m / 15m candles).")
app.add_typer(intraday_app, name="intraday")


@intraday_app.command("serve")
def intraday_serve() -> None:
    """Run forever: one cycle now and one after every 5 min close."""
    from ha_trading_helper.ha_app import with_supervisor_mqtt
    from ha_trading_helper.intraday.config import IntradaySettings
    from ha_trading_helper.intraday.monitor import Monitor

    settings = with_supervisor_mqtt(IntradaySettings())
    setup_logging(settings.log_level, json_logs=True)
    asyncio.run(Monitor(settings).run_forever())


@intraday_app.command("status")
def intraday_status() -> None:
    """Print the measurement so far, read from the local database (no network)."""
    from ha_trading_helper.intraday.config import IntradaySettings
    from ha_trading_helper.intraday.monitor import CONTROLS
    from ha_trading_helper.intraday.paper import stats, verdict
    from ha_trading_helper.intraday.rules import RULES, RULES_VERSION
    from ha_trading_helper.intraday.store import MeasurementStore

    settings = IntradaySettings()
    store = MeasurementStore(settings.data_dir / "intraday.db")
    now = datetime.now(UTC)
    started = store.started_at(now)
    typer.echo(f"Reglas {RULES_VERSION} · midiendo desde {started:%Y-%m-%d %H:%M} UTC")
    all_stats = {r.key: stats(store.trades(r.key)) for r in RULES}
    for rule in RULES:
        st = all_stats[rule.key]
        typer.echo(
            f"{rule.name:<26} cerradas={st.closed} abiertas={st.open} "
            f"aciertos={st.win_rate:.0%} media={st.mean_pct:+.3f}% total={st.total_pct:+.2f}%"
        )
        if rule.control_of is None:
            typer.echo("  " + verdict(st, all_stats[CONTROLS[rule.key].key], started, now)[1])
    for start, end, note in store.gaps():
        typer.echo(f"Corte {start:%d/%m %H:%M} - {end:%d/%m %H:%M} UTC: {note}")


journal_app = typer.Typer(no_args_is_help=True, help="Bitácora OKX (read-only account journal).")
app.add_typer(journal_app, name="journal")


@journal_app.command("serve")
def journal_serve() -> None:
    """Run forever: web panel, a sync every few minutes and MQTT sensors."""
    from ha_trading_helper.ha_app import with_supervisor_mqtt
    from ha_trading_helper.journal.config import JournalSettings
    from ha_trading_helper.journal.service import JournalService

    settings = JournalSettings()
    if settings.mqtt_enabled:
        settings = with_supervisor_mqtt(settings)
    setup_logging(settings.log_level, json_logs=True)
    asyncio.run(JournalService(settings).run_forever())


@journal_app.command("sync")
def journal_sync() -> None:
    """Bring the database up to date with OKX once and print the summary."""
    from ha_trading_helper.journal.config import JournalSettings
    from ha_trading_helper.journal.service import JournalService

    settings = JournalSettings(mqtt_enabled=False)
    setup_logging(settings.log_level)
    result = asyncio.run(JournalService(settings).sync())
    if result is None:
        typer.echo("Faltan las claves de OKX (HTH_OKX_API_KEY, _SECRET, _PASSPHRASE).", err=True)
        raise typer.Exit(1)
    typer.echo(
        f"Valor {result.equity:.2f} USDC · fills nuevos {result.new_fills} · "
        f"movimientos {result.new_bills} · órdenes {result.new_orders} · "
        f"cierres diarios {result.prices}"
    )
    for err in result.errors:
        typer.echo(f"! {err}", err=True)


@journal_app.command("status")
def journal_status() -> None:
    """Print the journal summary from the database (no network)."""
    from ha_trading_helper.journal import payloads
    from ha_trading_helper.journal.config import JournalSettings
    from ha_trading_helper.journal.report import Data
    from ha_trading_helper.journal.store import Store

    settings = JournalSettings()
    data = Data.load(Store(settings.db_url()))
    for key, value in payloads.summary(data).items():
        typer.echo(f"{key:<22} {value}")


fundamentals_app = typer.Typer(
    no_args_is_help=True, help="Fundamental analysis of the OKX crypto/USDC pairs."
)
app.add_typer(fundamentals_app, name="fundamentals")


@fundamentals_app.command("serve")
def fundamentals_serve() -> None:
    """Run forever: the web panel and the 4h pair list refreshed every few minutes."""
    from ha_trading_helper.fundamentals.config import FundamentalsSettings
    from ha_trading_helper.fundamentals.service import FundamentalsService

    settings = FundamentalsSettings()
    setup_logging(settings.log_level, json_logs=True)
    asyncio.run(FundamentalsService(settings).run_forever())


@fundamentals_app.command("analyze")
def fundamentals_analyze(
    symbol: Annotated[str, typer.Argument(help="Base currency, e.g. SOL")],
    refresh: Annotated[bool, typer.Option(help="Ignore the cached analysis")] = False,
) -> None:
    """Analyse one coin with a USDC pair on OKX and print its scores."""
    from ha_trading_helper.fundamentals.config import FundamentalsSettings
    from ha_trading_helper.fundamentals.service import FundamentalsService

    settings = FundamentalsSettings()
    setup_logging(settings.log_level)

    async def run() -> None:
        service = FundamentalsService(settings)
        try:
            if service.pair(symbol) is None:
                await service.refresh()
            analysis = await service.analysis(symbol, refresh=refresh)
        finally:
            await service.aclose()
        if analysis is None:
            typer.echo(f"No hay par {symbol.upper()}-USDC en OKX.", err=True)
            raise typer.Exit(1)
        s = analysis.scores
        overall = f"{s.overall:.0f}" if s.overall is not None else "—"
        typer.echo(f"{analysis.name or analysis.symbol} ({analysis.coin_id or '?'})")
        typer.echo(f"Puntuación {overall}/100 · perspectiva {s.outlook} · datos {s.coverage:.0%}")
        for g in [*s.categories, s.dilution, s.liquidity]:
            value = f"{g.score:.0f}" if g.score is not None else "—"
            level = f" ({g.level})" if hasattr(g, "level") and g.level else ""
            typer.echo(f"  {g.label:<20} {value:>4}{level}")
        for reason in s.reasons:
            typer.echo(f"  · {reason}")
        for name, status in analysis.sources.items():
            typer.echo(f"  {name}: {status}")

    asyncio.run(run())


sentiment_app = typer.Typer(
    no_args_is_help=True, help="Sentimiento Cripto: fear & greed, news, events, Fed, funding."
)
app.add_typer(sentiment_app, name="sentiment")


@sentiment_app.command("serve")
def sentiment_serve() -> None:
    """Run forever: every source on its own clock, sensors over MQTT."""
    from ha_trading_helper.ha_app import with_supervisor_mqtt
    from ha_trading_helper.sentiment.config import SentimentSettings
    from ha_trading_helper.sentiment.service import SentimentService

    settings = with_supervisor_mqtt(SentimentSettings())
    setup_logging(settings.log_level, json_logs=True)
    asyncio.run(SentimentService(settings).run_forever())


@sentiment_app.command("status")
def sentiment_status() -> None:
    """Ask the sources that are due and print every sensor (no MQTT)."""
    from ha_trading_helper.sentiment.config import SentimentSettings
    from ha_trading_helper.sentiment.service import SentimentService

    settings = SentimentSettings()
    setup_logging(settings.log_level)

    async def run() -> None:
        service = SentimentService(settings)
        now = datetime.now(UTC)
        await service.refresh(now)
        prefix = f"{settings.base_topic}/"
        for msg in service.messages(now):
            if msg.topic.startswith(prefix) and msg.topic.endswith("/state"):
                typer.echo(
                    f"{msg.topic.removeprefix(prefix).removesuffix('/state'):<18} {msg.payload!s}"
                )
        attrs = {
            m.topic.split("/")[1]: json.loads(m.payload)
            for m in service.messages(now)
            if m.topic.startswith(prefix) and m.topic.endswith("/attributes")
        }
        for line in attrs["indice"]["explicacion"]:
            typer.echo(f"  · {line}")
        typer.echo(f"  {attrs['fed']['texto']}")

    asyncio.run(run())


bot_app = typer.Typer(
    no_args_is_help=True, help="Trading Bot: OKX EUR pairs, intraday rules, confirmed buys."
)
app.add_typer(bot_app, name="bot")


@bot_app.command("serve")
def bot_serve() -> None:
    """Run forever: the panel and a scan after every candle close."""
    from ha_trading_helper.bot.config import BotSettings
    from ha_trading_helper.bot.service import BotService

    settings = BotSettings()
    setup_logging(settings.log_level, json_logs=True)
    asyncio.run(BotService(settings).run_forever())


@bot_app.command("scan")
def bot_scan() -> None:
    """Scan every EUR pair once with the saved parameters and print the suggestions."""
    from ha_trading_helper.bot.config import BotSettings
    from ha_trading_helper.bot.service import BotService

    settings = BotSettings()
    setup_logging(settings.log_level)

    async def run() -> None:
        service = BotService(settings)
        try:
            result = await service.run_scan()
        finally:
            await service.aclose()
        if result is None:
            typer.echo(f"! {service.error}", err=True)
            raise typer.Exit(1)
        typer.echo(
            f"{result.scanned} pares evaluados de {result.universe} en velas de {result.bar}: "
            f"{len(result.suggestions)} sugerencias"
        )
        for s in result.suggestions:
            typer.echo(
                f"  {s.pair:<14} entrada {s.entry:.6g}  TP {s.take_profit:.6g}  "
                f"SL {s.stop_loss:.6g}  vol 24 h {s.volume_eur:,.0f} €"
            )
        for e in result.near[:10]:
            typer.echo(f"  (casi) {e.pair:<14} falla: {e.failed[0].label} — {e.failed[0].detail}")
        for err in result.errors:
            typer.echo(f"! {err}", err=True)

    asyncio.run(run())


TOP_PAIRS = 8


def _parse_overrides(items: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            raise typer.BadParameter(f"usa clave=valor, no {item!r}")
        out[key.strip()] = value.strip()
    return out


def _pct(value: float, digits: int = 2) -> str:
    return f"{value:+.{digits}f} %".replace(".", ",")


def _stats_line(label: str, s: Stats) -> str:
    """Per-trade results; the account result is added by whoever knows the sizing."""
    if not s.trades:
        return f"{label:<24} sin operaciones"
    pf = f"{s.profit_factor:.2f}".replace(".", ",") if s.profit_factor is not None else "—"
    line = (
        f"{label:<24} {s.trades:>4} op. · aciertos {s.win_rate:>4.0%} · media "
        f"{_pct(s.avg_return_pct)} · factor beneficio {pf} · "
        f"racha perdedora {s.max_losing_streak:>2} · {s.avg_bars_held:.0f} velas"
    )
    return line


@bot_app.command("backtest")
def bot_backtest(
    days: Annotated[float, typer.Option("--dias", help="Días de historia")] = 30,
    pair: Annotated[
        list[str] | None, typer.Option("--par", help="Par(es); por defecto, todos los EUR")
    ] = None,
    set_: Annotated[
        list[str] | None,
        typer.Option("--set", help="Cambia un parámetro, p. ej. --set use_rsi=false"),
    ] = None,
    fee: Annotated[float, typer.Option("--comision", help="Comisión por lado, %")] = 0.10,
    slippage: Annotated[float, typer.Option("--deslizamiento", help="Por lado, %")] = 0.05,
    positions: Annotated[
        list[int] | None,
        typer.Option(
            "--posiciones",
            min=1,
            help="Reparte la cuenta en N posiciones (1/N cada compra); repetible",
        ),
    ] = None,
    list_trades: Annotated[bool, typer.Option("--operaciones", help="Lista cada una")] = False,
    no_cache: Annotated[bool, typer.Option("--sin-cache", help="Descarga todo de nuevo")] = False,
) -> None:
    """Backtest of the saved rules (or changed with --set) on OKX history."""
    from pydantic import ValidationError

    from ha_trading_helper.bot.backtest import (
        Costs,
        by_pair,
        by_regime,
        portfolio,
        run_backtest,
        stats,
    )
    from ha_trading_helper.bot.config import BotSettings
    from ha_trading_helper.bot.params import QUOTE, BotParams, ParamsStore
    from ha_trading_helper.data.store import CandleStore

    settings = BotSettings()
    setup_logging(settings.log_level)
    saved = ParamsStore(settings.data_dir / "bot_params.json").load()
    try:
        params = BotParams.model_validate({**saved.model_dump(), **_parse_overrides(set_ or [])})
    except ValidationError as exc:
        raise typer.BadParameter(str(exc)) from exc
    store = None if no_cache else CandleStore(settings.data_dir / "bot")

    async def run() -> BacktestResult:
        async with OkxClient(base_url=settings.okx_base_url) as okx:
            return await run_backtest(
                okx,
                params,
                days=days,
                pairs=pair or None,
                costs=Costs(fee, slippage),
                store=store,
                concurrency=settings.concurrency,
                progress=lambda p: typer.echo(f"  velas {p} ...", err=True),
            )

    result = asyncio.run(run())
    every = result.trades

    def g(value: float) -> str:
        return f"{value:g}".replace(".", ",")

    typer.echo(
        f"\nBacktest velas de {result.bar} · {result.start:%Y-%m-%d} → {result.end:%Y-%m-%d} · "
        f"{len(result.pairs)} pares · TP +{g(params.take_profit_pct)} % / "
        f"SL −{g(params.stop_loss_pct)} % · comisión {g(fee)} % + deslizamiento "
        f"{g(slippage)} % por lado"
    )
    median = result.market_median_pct
    if median is not None:
        btc = result.market.get(f"BTC-{QUOTE}")
        btc_text = f" · BTC {_pct(btc, 1)}" if btc is not None else ""
        typer.echo(f"Mercado en el periodo: mediana de los pares {_pct(median, 1)}{btc_text}")
    typer.echo(_stats_line("Todas las señales", stats(every)))
    for slots in sorted(set(positions or [1])):
        book = portfolio(every, slots)
        label = "Una posición a la vez" if slots == 1 else f"Hasta {slots} posiciones"
        line = _stats_line(label, stats(book.taken))
        if book.taken:
            drawdown = f"{book.max_drawdown_pct:.1f}".replace(".", ",")
            line += f" · cuenta {_pct(book.result_pct, 1)} · caída máx {drawdown} %"
        typer.echo(line)
    typer.echo(f"Sin cerrar al final: {result.open_at_end}")
    typer.echo("\nPor régimen (ADX 14 en la vela de la señal; lateral < 20, tendencia ≥ 25):")
    for name, s in by_regime(every).items():
        typer.echo("  " + _stats_line(name, s))
    ranked = sorted(by_pair(every).items(), key=lambda kv: kv[1].avg_return_pct, reverse=True)
    shown = ranked if len(ranked) <= 2 * TOP_PAIRS else ranked[:TOP_PAIRS]
    typer.echo("\nPor par (todas las señales, de mejor a peor):")
    for name, s in shown:
        typer.echo("  " + _stats_line(name, s))
    if len(ranked) > 2 * TOP_PAIRS:
        typer.echo(f"  … {len(ranked) - 2 * TOP_PAIRS} pares más …")
        for name, s in ranked[-TOP_PAIRS:]:
            typer.echo("  " + _stats_line(name, s))
    if list_trades:
        typer.echo("\nOperaciones:")
        for t in every:
            typer.echo(
                f"  {t.pair:<12} {t.entry_time:%Y-%m-%d %H:%M} → {t.exit_time:%Y-%m-%d %H:%M} "
                f"{t.reason} {_pct(t.return_pct)} ADX {t.adx:.0f} ({t.regime})"
            )
    for err in result.errors:
        typer.echo(f"! {err}", err=True)
