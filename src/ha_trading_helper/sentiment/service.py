"""Long-running Sentimiento Cripto app: each source on its own clock, sensors over MQTT.

Every source is asked only when its last answer is older than its interval, and the raw
answers are kept in ``<data_dir>/sentiment.json``: a restart does not spend quota again. A
failing source keeps its last good answer (the sensors say how old it is) and never stops
the others.
"""

from __future__ import annotations

import asyncio
import json
import signal
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import structlog

from ha_trading_helper.fundamentals.sources import RATE_LIMITED, SourceError
from ha_trading_helper.publish.mqtt import MqttPublisher
from ha_trading_helper.publish.payloads import Message
from ha_trading_helper.sentiment import calendar, payloads, score
from ha_trading_helper.sentiment.config import SentimentSettings
from ha_trading_helper.sentiment.sources import (
    AlternativeMe,
    CoinMarketCal,
    CryptoEvent,
    CryptoPanic,
    ForexFactory,
    NewsItem,
    OkxPublic,
    balance,
    displayed_es,
    fetch_feeds,
    headlines,
    parse_events,
    parse_fng,
    parse_funding,
    parse_long_short,
    parse_news,
)

log = structlog.get_logger(__name__)

TICK_SECONDS = 60
REPUBLISH = timedelta(minutes=15)  # the Fed countdown and "past" flags move with the clock
RETRY_AFTER_ERROR = 30  # minutes: a failed source is asked again sooner than its interval


@dataclass
class Entry:
    at: datetime | None = None  # last good answer
    data: Any = None
    error: str | None = None
    tried: datetime | None = None  # last attempt, good or not

    def to_json(self) -> dict[str, Any]:
        return {
            "at": self.at.isoformat() if self.at else None,
            "data": self.data,
            "error": self.error,
            "tried": self.tried.isoformat() if self.tried else None,
        }

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> Entry:
        def ts(v: Any) -> datetime | None:
            return datetime.fromisoformat(v) if v else None

        return cls(ts(raw.get("at")), raw.get("data"), raw.get("error"), ts(raw.get("tried")))


@dataclass
class Source:
    key: str
    minutes: int
    fetch: Callable[[], Awaitable[Any]] | None  # None: not configured (no key)
    entry: Entry = field(default_factory=Entry)

    def due(self, now: datetime) -> bool:
        if self.fetch is None:
            return False
        if self.entry.tried is None:
            return True
        minutes = min(self.minutes, RETRY_AFTER_ERROR) if self.entry.error else self.minutes
        return now - self.entry.tried >= timedelta(minutes=minutes)


class SentimentService:
    def __init__(self, settings: SentimentSettings, publisher: MqttPublisher | None = None) -> None:
        self.settings = s = settings
        self.tz = ZoneInfo(s.timezone)
        self.path = s.data_dir / "sentiment.json"
        self.publisher = publisher or MqttPublisher(s)
        self.coins = [c.upper() for c in s.positioning_coins]
        self.sources = {
            "fng": Source("fng", s.fng_refresh_minutes, self._fng),
            "news": Source(
                "news", s.news_refresh_minutes, self._news if s.cryptopanic_token else None
            ),
            # Without a (paid) CryptoPanic token, headlines from RSS feeds, without sentiment.
            "rss": Source("rss", s.rss_refresh_minutes, None if s.cryptopanic_token else self._rss),
            "events": Source(
                "events", s.events_refresh_minutes, self._events if s.coinmarketcal_key else None
            ),
            "macro": Source("macro", s.macro_refresh_minutes, self._macro),
            "positioning": Source("positioning", s.positioning_refresh_minutes, self._positioning),
        }
        self.client_kwargs: dict[str, Any] = {}  # e.g. a fake sleep in tests
        self._discovered = False
        self._published: datetime | None = None
        self.load()

    # persistence ------------------------------------------------------------------------
    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for key, src in self.sources.items():
            if isinstance(raw.get(key), dict):
                src.entry = Entry.from_json(raw[key])

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {k: s.entry.to_json() for k, s in self.sources.items()}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(self.path)

    # fetchers -----------------------------------------------------------------------------
    async def _fng(self) -> Any:
        async with AlternativeMe(**self.client_kwargs) as api:
            return await api.fng()

    async def _news(self) -> Any:
        s = self.settings
        async with CryptoPanic(
            s.cryptopanic_token, s.cryptopanic_plan, **self.client_kwargs
        ) as api:
            return await api.posts(s.news_currencies)

    async def _rss(self) -> Any:
        return await fetch_feeds(self.settings.news_feeds)

    async def _events(self) -> Any:
        async with CoinMarketCal(self.settings.coinmarketcal_key, **self.client_kwargs) as api:
            return await api.events(self.settings.events_coins)

    async def _macro(self) -> Any:
        async with ForexFactory(**self.client_kwargs) as api:
            try:
                return await api.this_week()
            except SourceError as exc:
                if RATE_LIMITED in str(exc):  # it has no key: just wait for the next turn
                    raise SourceError(
                        "Forex Factory: demasiadas consultas, se reintentará"
                    ) from exc
                raise

    async def _positioning(self) -> Any:
        async with OkxPublic(**self.client_kwargs) as api:
            return {c: await api.positioning(c) for c in self.coins}

    async def refresh(self, now: datetime) -> bool:
        """Ask every source that is due; True when any answered."""
        due = [s for s in self.sources.values() if s.due(now)]

        async def one(src: Source) -> bool:
            if src.fetch is None:
                return False
            src.entry.tried = now
            try:
                data = await src.fetch()
            except Exception as exc:
                log.warning("sentiment_source_failed", source=src.key, error=str(exc))
                src.entry.error = str(exc)[:300]
                return False
            src.entry.at, src.entry.data, src.entry.error = now, data, None
            return True

        results = await asyncio.gather(*(one(s) for s in due))
        if due:
            self.save()
        return any(results)

    # sensors ------------------------------------------------------------------------------
    def _age(self, key: str) -> dict[str, Any]:
        e = self.sources[key].entry
        return {
            "actualizado": e.at.astimezone(self.tz).isoformat() if e.at else None,
            "error": e.error,
        }

    def fng_sensor(self) -> tuple[int | None, dict[str, Any]]:
        rows = parse_fng(self.sources["fng"].entry.data)
        if not rows:
            return None, {**self._age("fng"), "fuente": "alternative.me"}
        now = rows[0]

        def ago(days: int) -> int | None:
            return rows[days].value if len(rows) > days else None

        attrs = {
            "clasificacion": now.label_es,
            "ayer": ago(1),
            "hace_7_dias": ago(7),
            "hace_30_dias": ago(30),
            "historico": [
                {"fecha": r.day.date().isoformat(), "valor": r.value} for r in reversed(rows[:31])
            ],
            "fuente": "alternative.me",
            **self._age("fng"),
        }
        return now.value, attrs

    def _rows(self, items: list[NewsItem]) -> list[dict[str, Any]]:
        return [
            {
                "hora": n.at.astimezone(self.tz).isoformat() if n.at else None,
                "titulo": n.title[:160],
                "fuente": n.source,
                "monedas": list(n.currencies[:4]),
                "voto": n.vote,
                "positivos": n.positive,
                "negativos": n.negative,
                "url": n.url[:200],
            }
            for n in items[: payloads.MAX_ITEMS]
        ]

    def news_sensor(self) -> tuple[str, dict[str, Any], tuple[int, int]]:
        src = self.sources["news"]
        if src.fetch is None:
            return self.rss_sensor()
        items = parse_news(src.entry.data)
        b = balance(items)
        state = (
            "Sin datos" if not items
            else "Alcista" if (b.balance or 0) > 0.2
            else "Bajista" if (b.balance or 0) < -0.2
            else "Neutral"
        )  # fmt: skip
        attrs = {
            "alcistas": b.bullish,
            "bajistas": b.bearish,
            "neutrales": b.neutral,
            "balance": None if b.balance is None else round(b.balance, 2),
            "titulares": self._rows(items),
            "modo": "cryptopanic",
            "configurada": True,
            "fuente": "CryptoPanic",
            **self._age("news"),
        }
        return state, attrs, (b.bullish, b.bearish)

    def rss_sensor(self) -> tuple[str, dict[str, Any], tuple[int, int]]:
        """Headlines only: no votes, so the news never count in the aggregate score."""
        data = self.sources["rss"].entry.data or {}
        items = headlines(data.get("items") or [], self.settings.news_currencies)
        attrs = {
            "modo": "rss",
            "configurada": True,
            "alcistas": None,
            "bajistas": None,
            "neutrales": None,
            "balance": None,
            "titulares": self._rows(items),
            "fuente": ", ".join(sorted({n.source for n in items if n.source})) or "RSS",
            "errores_feeds": data.get("errors") or [],
            "texto": "Titulares de medios cripto, sin sentimiento: no cuentan en el indicador.",
            **self._age("rss"),
        }
        return ("Solo titulares" if items else "Sin datos"), attrs, (0, 0)

    def _when(self, e: CryptoEvent) -> str:
        """An estimated date is a deadline: show the source's wording, never the bare day."""
        if e.estimated and e.displayed:
            return displayed_es(e.displayed)
        return calendar.spanish(e.at, self.tz)[:-6] if e.at else ""

    def events_sensor(self, now: datetime) -> tuple[int | None, dict[str, Any]]:
        src = self.sources["events"]
        if src.fetch is None:  # a sensor with a unit cannot show a text: unknown + why
            return None, {
                "configurada": False,
                "texto": "Añade una clave de CoinMarketCal (plan Free) en las opciones.",
            }
        if src.entry.at is None:
            return None, {"configurada": True, "eventos": [], **self._age("events")}
        start = now - timedelta(days=1)
        items = [e for e in parse_events(src.entry.data) if e.at is None or e.at >= start]
        attrs = {
            "eventos": [
                {
                    "fecha": e.at.astimezone(self.tz).date().isoformat() if e.at else None,
                    "cuando": self._when(e),
                    "estimada": e.estimated,
                    "titulo": e.title[:140],
                    "monedas": list(e.coins[:4]),
                    "categorias": list(e.categories[:3]),
                    "impacto": e.impact,
                    "url": e.url[:200],
                }
                for e in items[: payloads.MAX_ITEMS]
            ],
            "configurada": True,
            "fuente": "CoinMarketCal",
            **self._age("events"),
        }
        return len(items), attrs

    def positioning(self) -> dict[str, dict[str, Any]]:
        data = self.sources["positioning"].entry.data or {}
        out: dict[str, dict[str, Any]] = {}
        for coin in self.coins:
            raw = data.get(coin) or {}
            rate, nxt = parse_funding(raw.get("funding"))
            out[coin] = {
                "funding": rate,
                "proximo_cobro": nxt.astimezone(self.tz).isoformat() if nxt else None,
                "long_short": parse_long_short(raw.get("long_short")),
                "errores": raw.get("errors") or [],
            }
        return out

    def messages(self, now: datetime) -> list[Message]:
        base, prefix = self.settings.base_topic, self.settings.discovery_prefix
        msgs: list[Message] = []
        if not self._discovered:
            msgs += payloads.discovery_messages(base, prefix, self.coins)

        fng, fng_attrs = self.fng_sensor()
        msgs += payloads.sensor("miedo_codicia", fng, fng_attrs, base)

        news_state, news_attrs, (bull, bear) = self.news_sensor()
        msgs += payloads.sensor("noticias", news_state, news_attrs, base)

        count, ev_attrs = self.events_sensor(now)
        msgs += payloads.sensor("eventos", count, ev_attrs, base)

        fed, fed_attrs = calendar.fomc_attributes(now, self.tz)
        msgs += payloads.sensor("fed", fed, fed_attrs, base)

        macro_events = calendar.parse_macro(
            self.sources["macro"].entry.data, self.settings.macro_countries
        )
        pending, macro_attrs = calendar.macro_attributes(macro_events, now, self.tz)
        macro_attrs.update(self._age("macro"))
        state_macro = pending if self.sources["macro"].entry.at else None
        msgs += payloads.sensor("macro", state_macro, macro_attrs, base)

        pos = self.positioning()
        rates = [p["funding"] for p in pos.values() if p["funding"] is not None]
        for coin, p in pos.items():
            c = coin.lower()
            rate = p["funding"]
            msgs += payloads.sensor(
                f"funding_{c}",
                None if rate is None else round(rate * 100, 5),
                {"proximo_cobro": p["proximo_cobro"], "periodo": "8 h", "fuente": "OKX",
                 **self._age("positioning")},
                base,
            )  # fmt: skip
            ratio = p["long_short"]
            msgs += payloads.sensor(
                f"long_short_{c}",
                None if ratio is None else round(ratio, 3),
                {"descripcion": "Cuentas en largo / cuentas en corto, última hora",
                 "fuente": "OKX", **self._age("positioning")},
                base,
            )  # fmt: skip

        rss = self.sources["news"].fetch is None
        mood = score.aggregate(fng, bull, bear, rates, headlines_only=rss)
        msgs += payloads.sensor(
            "indice",
            mood.score,
            {
                "lectura": mood.label,
                "componentes": mood.components,
                "pesos": score.WEIGHTS,
                "explicacion": mood.explanation,
                "aviso": score.DISCLAIMER,
            },
            base,
        )

        status = {
            k: {
                "configurada": s.fetch is not None,
                "cada_minutos": s.minutes,
                **self._age(k),
            }
            for k, s in self.sources.items()
            # Only the news source in use: RSS without a CryptoPanic token, CryptoPanic with one.
            if s.fetch is not None or k not in ("news", "rss")
        }
        failing = [k for k, s in self.sources.items() if s.fetch is not None and s.entry.error]
        health = "ok" if not failing else "degradada"
        msgs += payloads.sensor(
            "estado", health, {"fuentes": status, "fallan": failing,
                               "ultima_publicacion": now.isoformat()}, base
        )  # fmt: skip
        return msgs

    # loop ---------------------------------------------------------------------------------
    async def cycle(self, now: datetime | None = None) -> list[Message]:
        now = now or datetime.now(UTC)
        changed = await self.refresh(now)
        stale = self._published is None or now - self._published >= REPUBLISH
        if not (changed or stale or not self._discovered):
            return []
        msgs = self.messages(now)
        try:
            await self.publisher.send(msgs)
            self._discovered = True
            self._published = now
        except Exception:
            log.exception("publish_failed")
        return msgs

    async def safe_cycle(self) -> None:
        try:
            await self.cycle()
        except Exception:
            log.exception("sentiment_cycle_failed")

    async def run_forever(self) -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        log.info("sentiment_started", sources=[k for k, s in self.sources.items() if s.fetch])
        while not stop.is_set():
            await self.safe_cycle()
            try:
                await asyncio.wait_for(stop.wait(), TICK_SECONDS)
            except TimeoutError:
                pass
        await self.publisher.close()
