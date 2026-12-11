"""One monitor cycle after every 5 min close: candles -> paper trades -> alerts -> MQTT.

The measurement only moves forward: a pair seen for the first time starts at its
latest closed candle, never with trades on its past. After a restart or a network cut
the missed candles are downloaded from OKX and processed in order, so the paper
trades see exactly the candles they would have seen live; the cut is still recorded.
"""

from __future__ import annotations

import asyncio
import random
import signal
from datetime import UTC, datetime, timedelta

import pandas as pd
import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from ha_trading_helper.data.store import candles_to_frame
from ha_trading_helper.intraday import payloads
from ha_trading_helper.intraday.alerts import (
    Alert,
    Cooldown,
    btc_regime,
    fifteen_minute,
    five_minute,
)
from ha_trading_helper.intraday.analysis import (
    TIMEFRAMES,
    AnalysisError,
    analyze,
    as_dict,
    normalize_pair,
)
from ha_trading_helper.intraday.config import IntradaySettings
from ha_trading_helper.intraday.paper import Trade, stats, verdict
from ha_trading_helper.intraday.plans import TrackedPlan, plan_stats, replay
from ha_trading_helper.intraday.rules import (
    BAR_MINUTES,
    CONTROL_A,
    CONTROL_B,
    CONTROL_SEED,
    RULE_A,
    RULE_B,
    RULES,
    RULES_BY_KEY,
    RULES_VERSION,
    Rule,
    align,
    duration,
    features,
    hourly_trend,
    signal_a,
    signal_b,
)
from ha_trading_helper.intraday.store import MeasurementStore
from ha_trading_helper.okx.client import RECENT_LIMIT, OkxClient, OkxError
from ha_trading_helper.publish.mqtt import MqttPublisher, listen
from ha_trading_helper.publish.payloads import Message
from ha_trading_helper.publish.telegram import TelegramNotifier
from ha_trading_helper.service import CONCURRENCY, resolve_universe

log = structlog.get_logger(__name__)

BARS = ("5m", "15m", "1H")
HISTORY = RECENT_LIMIT  # candles kept per series: enough warm-up for every indicator
MAX_CATCH_UP = 3000  # candles fetched at most to cover a long outage
UNIVERSE_TTL = timedelta(hours=1)
FRESH_ALERT = timedelta(minutes=15)  # older candles (catch-up) never raise alerts
GAP_AFTER = timedelta(minutes=15)
CONTROLS = {RULE_A.key: CONTROL_A, RULE_B.key: CONTROL_B}


def floor_time(now: datetime, bar: str) -> datetime:
    minutes = BAR_MINUTES[bar]
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    step = (now - midnight) // timedelta(minutes=minutes)
    return midnight + step * timedelta(minutes=minutes)


def last_closed_open(now: datetime, bar: str) -> datetime:
    """Open time of the newest candle of ``bar`` that has closed at ``now``."""
    return floor_time(now, bar) - duration(bar)


def control_pick(rule: Rule, pair: str, when: datetime, candidates: list[str]) -> str | None:
    """Random pair for the control of ``rule``: reproducible from the rule, pair and time."""
    if not candidates:
        return None
    # A reproducible draw, not security: the same inputs always pick the same pair.
    seed = f"{CONTROL_SEED}-{rule.key}-{pair}-{when.isoformat()}"
    rng = random.Random(seed)  # noqa: S311  # nosec B311
    return rng.choice(sorted(candidates))


class Monitor:
    def __init__(self, settings: IntradaySettings, store: MeasurementStore | None = None) -> None:
        self.settings = settings
        self.store = store or MeasurementStore(settings.data_dir / "intraday.db")
        self.publisher = MqttPublisher(settings)
        self.telegram = TelegramNotifier.from_settings(settings)
        self.alert_settings = settings.alert_settings()
        self.cooldown = Cooldown(self.alert_settings.cooldown)
        self.open: dict[tuple[str, str], Trade] = {
            (t.rule, t.pair): t for t in self.store.trades(open_only=True)
        }
        # Latest 1H candles per pair: the hourly trend is needed in every 5 min cycle.
        self.hourly: dict[str, pd.DataFrame] = {}
        self.universe: list[str] = []
        self.universe_at: datetime | None = None
        self.last_cycle: datetime | None = None
        self.errors: list[str] = []
        self._discovered = False
        self._lock = asyncio.Lock()
        for a in self.store.alerts(datetime.now(UTC) - self.alert_settings.cooldown, 1000):
            self.cooldown.allow(a)

    # data -----------------------------------------------------------------------------
    async def refresh_universe(self, client: OkxClient, now: datetime) -> None:
        if self.universe_at is not None and now - self.universe_at < UNIVERSE_TTL:
            return
        try:
            self.universe = await resolve_universe(self.settings, client)
            self.universe_at = now
        except OkxError as exc:
            log.warning("universe_failed", error=str(exc))
            self.errors.append(f"universo: {exc}")

    def pairs(self) -> list[str]:
        """Universe, plus pairs with open trades, plus the benchmark."""
        held = {pair for _, pair in self.open}
        return list(dict.fromkeys([self.settings.benchmark, *self.universe, *sorted(held)]))

    async def fetch(
        self, client: OkxClient, pair: str, bar: str, now: datetime
    ) -> pd.DataFrame | None:
        last = self.store.last_open(pair, bar)
        newest = last_closed_open(now, bar)
        cached = bar != "1H" or pair in self.hourly
        if last is not None and last >= newest and cached:
            return None  # nothing new for this series
        missing = 0 if last is None else int((newest - last) / duration(bar))
        count = min(HISTORY + missing, MAX_CATCH_UP)
        try:
            if count <= RECENT_LIMIT:
                candles = await client.recent_candles(pair, bar, count)
            else:
                candles = await client.candles(pair, bar, count=count)
        except OkxError as exc:
            log.warning("candles_failed", pair=pair, bar=bar, error=str(exc))
            self.errors.append(f"{pair} {bar}: {exc}")
            return None
        frame = candles_to_frame(candles)
        return frame[frame.index <= newest]

    # measurement ----------------------------------------------------------------------
    def _step_series(
        self, rule: Rule, feats: dict[str, pd.DataFrame], signals: dict[str, pd.Series]
    ) -> None:
        """Advance ``rule`` and its control over the new candles of every pair, in time order."""
        control = CONTROLS[rule.key]
        new: dict[str, pd.DataFrame] = {}
        for pair, f in feats.items():
            last = self.store.last_open(pair, rule.bar)
            if last is None:  # first sight: the measurement starts after this candle
                if not f.empty:
                    self.store.set_last_open(pair, rule.bar, f.index[-1])
                continue
            new[pair] = f[f.index > last]
        cols = ["open", "high", "low", "close", "atr", "bb_mid"]
        rows = {p: f[cols].astype(float).to_dict("index") for p, f in new.items()}
        fired = {p: signals[p].reindex(f.index, fill_value=False).to_dict() for p, f in new.items()}
        for ts in sorted({t for f in new.values() for t in f.index}):
            when = ts.to_pydatetime()
            here = [p for p in new if ts in rows[p]]
            for pair in here:
                bar = {str(k): float(v) for k, v in rows[pair][ts].items()}
                for key in (rule.key, control.key):
                    trade = self.open.get((key, pair))
                    if trade is not None:
                        trade.step(RULES_BY_KEY[key], when, bar)
                        self._persist(trade)
            for pair in here:
                atr = float(rows[pair][ts]["atr"])
                if not fired[pair][ts] or not atr > 0 or (rule.key, pair) in self.open:
                    continue
                self._open(Trade(rule.key, pair, when, atr))
                candidates = [
                    p for p in here
                    if (control.key, p) not in self.open and float(rows[p][ts]["atr"]) > 0
                ]  # fmt: skip
                picked = control_pick(rule, pair, when, candidates)
                if picked is not None:
                    atr_c = float(rows[picked][ts]["atr"])
                    self._open(Trade(control.key, picked, when, atr_c))
        for pair, f in new.items():
            if not f.empty:
                self.store.set_last_open(pair, rule.bar, f.index[-1])

    def _open(self, trade: Trade) -> None:
        self.open[(trade.rule, trade.pair)] = trade
        self.store.save_trade(trade)

    def _persist(self, trade: Trade) -> None:
        self.store.save_trade(trade)
        if trade.closed:
            self.open.pop((trade.rule, trade.pair), None)

    def measure(self, frames: dict[tuple[str, str], pd.DataFrame]) -> None:
        bench = self.settings.benchmark
        for (pair, bar), frame in frames.items():
            if bar == "1H":
                self.hourly[pair] = frame
        hourly = self.hourly
        btc_up = hourly_trend(hourly[bench]) if bench in hourly else pd.Series(dtype=bool)
        for rule in (RULE_A, RULE_B):
            feats, signals = {}, {}
            for (pair, bar), frame in frames.items():
                if bar != rule.bar or frame.empty:
                    continue
                f = features(frame)
                if rule is RULE_A:
                    sig = signal_a(f, align(btc_up, frame, bar))
                else:
                    trend = hourly_trend(hourly[pair]) if pair in hourly else pd.Series(dtype=bool)
                    sig = signal_b(f, align(trend, frame, bar))
                feats[pair], signals[pair] = f, sig
            self._step_series(rule, feats, signals)

    # alerts ---------------------------------------------------------------------------
    def alerts(self, frames: dict[tuple[str, str], pd.DataFrame], now: datetime) -> list[Alert]:
        found: list[Alert] = []
        s = self.alert_settings
        for (pair, bar), frame in frames.items():
            if frame.empty or now - (frame.index[-1] + duration(bar)) > FRESH_ALERT:
                continue
            if bar == "5m":
                found += five_minute(pair, frame, s)
            elif bar == "15m":
                found += fifteen_minute(pair, frame, s)
            elif pair == self.settings.benchmark:
                found += btc_regime(pair, frame, s)
        fresh = [a for a in found if self.cooldown.allow(a)]
        for a in fresh:
            self.store.add_alert(a)
        return fresh

    # on-demand analysis ---------------------------------------------------------------
    async def run_analysis(self, text: str, now: datetime | None = None) -> list[Message]:
        """Analyse the coin in ``text`` and publish the result; returns what was sent."""
        now = now or datetime.now(UTC)
        base = self.settings.base_topic
        asked = text.strip()[:20]
        pair = asked
        try:
            pair = normalize_pair(text)
            async with OkxClient() as client:
                raw = await asyncio.gather(
                    *(client.recent_candles(pair, bar, HISTORY) for bar in TIMEFRAMES)
                )
            if not raw[0]:
                raise AnalysisError(f"OKX no tiene velas de {pair}.")
            frames = dict(zip(TIMEFRAMES, map(candles_to_frame, raw), strict=True))
            result = analyze(pair, frames, raw[0][-1].close, now)
        except (AnalysisError, OkxError) as exc:
            text_error = str(exc)
            if isinstance(exc, OkxError):
                text_error = (
                    f"OKX no tiene el par {pair}." if "51001" in text_error
                    else f"OKX no responde: {exc}"
                )  # fmt: skip
            log.info("analysis_failed", asked=asked, error=text_error)
            attrs = {"hora": now.isoformat(), "error": text_error, "pedido": asked}
            msgs = payloads.analysis_messages(f"Error: {text_error}", attrs, base, asked)
        else:
            plan = result.plan
            tracked_id = None
            if plan.actionable:
                tracked = TrackedPlan(
                    pair, now, plan.kind, plan.entry or 0.0, plan.stop or 0.0,
                    plan.tp1 or 0.0, plan.tp2 or 0.0, plan.trail or 0.0, plan.valid_until,
                )  # fmt: skip
                tracked_id = self.store.save_plan(tracked)
            attrs = as_dict(result, tracked_id)
            log.info("analysis_done", pair=pair, plan=plan.kind)
            msgs = payloads.analysis_messages(result.summary(), attrs, base, asked)
            msgs += self.plans_messages()
        try:
            await self.publisher.send(msgs)
        except Exception:
            log.exception("publish_failed")
        return msgs

    async def follow_plans(self, client: OkxClient, now: datetime) -> None:
        """Replay every live plan on its pair's closed 15 min candles."""
        live = self.store.plans(live_only=True)
        for pair in sorted({p.pair for p in live}):
            try:
                frame = candles_to_frame(await client.recent_candles(pair, "15m", HISTORY))
            except OkxError as exc:
                log.warning("plan_candles_failed", pair=pair, error=str(exc))
                continue
            for plan in (p for p in live if p.pair == pair):
                self.store.save_plan(replay(plan, frame, now))

    def plans_messages(self) -> list[Message]:
        tracked = self.store.plans()
        return payloads.plans_messages(plan_stats(tracked), tracked, self.settings.base_topic)

    # publishing -----------------------------------------------------------------------
    def state_messages(self, now: datetime, new_alerts: list[Alert]) -> list[Message]:
        base = self.settings.base_topic
        started = self.store.started_at(now)
        msgs: list[Message] = []
        if not self._discovered:
            msgs += payloads.discovery_messages(base, self.settings.discovery_prefix)
        msgs += [payloads.alert_event(a, base) for a in new_alerts]
        msgs += payloads.alerts_messages(
            self.store.alerts(now - timedelta(days=1)),
            self.store.count_alerts(now - timedelta(days=1)),
            base,
        )
        by_rule = {r.key: self.store.trades(r.key) for r in RULES}
        all_stats = {k: stats(v) for k, v in by_rule.items()}
        for rule in RULES:
            v = None
            if rule.control_of is None:
                v = verdict(all_stats[rule.key], all_stats[CONTROLS[rule.key].key], started, now)
            closed = [t for t in by_rule[rule.key] if t.closed]
            attrs = payloads.rule_attributes(rule, all_stats[rule.key], v, started, closed)
            msgs += payloads.rule_messages(rule, attrs, base)
        newest = self.store.last_open(self.settings.benchmark, "5m")
        gaps = self.store.gaps()
        system = {
            "ultima_ejecucion": now.isoformat(),
            "ultima_vela": (newest + duration("5m")).isoformat() if newest else None,
            "pares": self.universe,
            "errores": self.errors[:5],
            "reglas_version": RULES_VERSION,
            "midiendo_desde": started.isoformat(),
            "cortes": len(gaps),
            "ultimo_corte": (
                f"{gaps[-1][0]:%d/%m %H:%M}-{gaps[-1][1]:%d/%m %H:%M} UTC" if gaps else None
            ),
        }
        health = "error" if self.errors and not self.universe else (
            "degradada" if self.errors else "ok"
        )  # fmt: skip
        msgs += payloads.system_messages(health, system, base)
        msgs += self.plans_messages()
        return msgs

    async def notify(self, new_alerts: list[Alert]) -> None:
        """All the alerts of a cycle in one channel message (Telegram limits bursts)."""
        if self.telegram is None or not new_alerts:
            return
        lines = ["🔔 Monitor intradía", *(f"• {a.text}" for a in new_alerts)]
        await self.telegram.send("\n".join(lines))

    # cycle ----------------------------------------------------------------------------
    def _record_gap(self, now: datetime) -> None:
        prev = self.last_cycle
        if prev is None:
            newest = self.store.last_open(self.settings.benchmark, "5m")
            prev = newest + 2 * duration("5m") if newest is not None else None
        if prev is not None and now - prev > GAP_AFTER:
            self.store.add_gap(prev, now, "app parada o sin conexión; velas recuperadas de OKX")

    async def cycle(self, now: datetime | None = None) -> list[Alert]:
        async with self._lock:
            now = now or datetime.now(UTC)
            self.errors = []
            self._record_gap(now)
            async with OkxClient() as client:
                await self.refresh_universe(client, now)
                wanted = [(p, b) for p in self.pairs() for b in BARS]
                gate = asyncio.Semaphore(CONCURRENCY)

                async def one(pair: str, bar: str) -> pd.DataFrame | None:
                    async with gate:
                        return await self.fetch(client, pair, bar, now)

                fetched = await asyncio.gather(*(one(p, b) for p, b in wanted))
                await self.follow_plans(client, now)
            frames = {k: f for k, f in zip(wanted, fetched, strict=True) if f is not None}
            self.measure(frames)
            new_alerts = self.alerts(frames, now)
            for (pair, bar), frame in frames.items():
                if bar == "1H" and not frame.empty:
                    self.store.set_last_open(pair, bar, frame.index[-1])
            self.store.started_at(now)
            self.store.commit()
            self.last_cycle = now
            try:
                await self.publisher.send(self.state_messages(now, new_alerts))
                self._discovered = True
            except Exception:
                log.exception("publish_failed")
            await self.notify(new_alerts)
            log.info(
                "intraday_cycle", pairs=len(self.universe), alerts=len(new_alerts),
                open=len(self.open), errors=len(self.errors),
            )  # fmt: skip
            return new_alerts

    async def safe_cycle(self) -> None:
        try:
            await self.cycle()
        except Exception:
            log.exception("intraday_cycle_failed")

    async def handle_command(self, text: str) -> None:
        if text.strip():
            await self.run_analysis(text)

    async def run_forever(self) -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        scheduler = AsyncIOScheduler(timezone=UTC)
        scheduler.add_job(
            self.safe_cycle,
            CronTrigger(minute="*/5", second=self.settings.poll_delay_seconds, timezone=UTC),
            max_instances=1,
            coalesce=True,
            misfire_grace_time=120,
        )
        scheduler.start()
        log.info("intraday_started", rules=RULES_VERSION)
        await self.safe_cycle()
        commands = asyncio.create_task(
            listen(self.settings, f"{self.settings.base_topic}/analysis/set",
                   self.handle_command, name="analysis")
        )  # fmt: skip
        await stop.wait()
        commands.cancel()
        scheduler.shutdown(wait=False)
        await self.publisher.close()
        if self.telegram is not None:
            await self.telegram.aclose()
        self.store.close()
