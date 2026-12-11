"""Sentimiento Cripto: parsers, Fed calendar, aggregate score and the service with fake APIs."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import respx

from ha_trading_helper.publish.payloads import Message
from ha_trading_helper.sentiment import calendar, payloads, score
from ha_trading_helper.sentiment.config import SentimentSettings
from ha_trading_helper.sentiment.service import SentimentService
from ha_trading_helper.sentiment.sources import (
    COINMARKETCAL_URL,
    CRYPTOPANIC_URL,
    DEFAULT_FEEDS,
    FNG_URL,
    FOREX_FACTORY_URL,
    OKX_URL,
    balance,
    displayed_es,
    fetch_feeds,
    headlines,
    parse_events,
    parse_feed,
    parse_fng,
    parse_funding,
    parse_long_short,
    parse_news,
)

MADRID = ZoneInfo("Europe/Madrid")
NOW = datetime(2026, 12, 9, 10, 30, tzinfo=UTC)

FNG = {
    "data": [
        {"value": "5", "value_classification": "Extreme Fear", "timestamp": "1796774400"},
        {"value": "7", "value_classification": "Extreme Fear", "timestamp": "1796688000"},
        {"value": "x", "value_classification": "Fear", "timestamp": "1796601600"},
    ]
}
FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<title>CoinDesk: Bitcoin, Ethereum, Crypto News and Price Data</title>
<item><title>Bitcoin ETFs draw $632M</title><link>https://example.com/a</link>
<pubDate>Wed, 09 Dec 2026 08:20:00 +0000</pubDate><category>Markets</category></item>
<item><title>Foundation enters war mode</title><link>https://example.com/b</link>
<pubDate>Wed, 09 Dec 2026 09:00:00 +0000</pubDate><category>Ethereum</category></item>
<item><title>Solana outage ends</title><pubDate>not a date</pubDate></item>
<item><title></title></item>
</channel></rss>"""
FEED_2 = """<rss version="2.0"><channel><title>Decrypt</title>
<item><title>bitcoin etfs draw $632m</title><pubDate>Wed, 09 Dec 2026 08:25:00 +0000</pubDate></item>
<item><title>Bitcoin dips as the Fed meets</title><pubDate>Wed, 09 Dec 2026 10:00:00 +0000</pubDate></item>
</channel></rss>"""

NEWS = {
    "results": [
        {
            "title": "ETF inflows surge",
            "published_at": "2026-12-09T09:00:00Z",
            "source": {"title": "CoinDesk"},
            "currencies": [{"code": "BTC"}],
            "votes": {"positive": 8, "negative": 1, "important": 3},
            "url": "https://cryptopanic.com/news/1",
        },
        {
            "title": "Exchange hacked",
            "published_at": "2026-12-09T10:00:00Z",
            "source": {"domain": "example.com"},
            "instruments": [{"code": "ETH"}],
            "votes": {"positive": 0, "negative": 5},
        },
        {"title": "Quiet day", "published_at": "2026-12-09T08:00:00Z", "votes": {"positive": 1}},
        {"title": "", "published_at": "2026-12-09T08:00:00Z"},
    ]
}
EVENTS = {
    "data": [
        {
            "title": "Mainnet upgrade",
            "coins": [{"slug": "ethereum", "symbol": "ETH", "name": "Ethereum"}],
            "date": "2026-12-12T00:00:00Z",
            "isEstimated": False,
            "displayedDate": "12 Dec 2026",
            "categories": ["Fork/Swap"],
            "impact": None,
            "url": "https://coinmarketcal.com/en/event/mainnet-upgrade",
        },
        {"title": "Old listing", "date": "2026-11-01T00:00:00Z"},
        {
            "title": "Token unlock",
            "coins": [{"slug": "solana", "symbol": "SOL"}],
            "date": "2026-12-31T00:00:00Z",
            "isEstimated": True,
            "displayedDate": "By 31 Dec 2026",
            "categories": [{"name": "Tokenomics"}],
            "impact": "High",
        },
        {"title": "No date"},
        {"title": ""},
    ],
    "meta": {"cursor": None},
}
FUNDING = {"code": "0", "data": [{"fundingRate": "0.0002", "fundingTime": "1796832000000"}]}
LONG_SHORT = {"code": "0", "data": [["1796806800000", "1.62"], ["1796810400000", "1.83"]]}
MACRO = [
    {"title": "FOMC Statement", "country": "USD", "date": "2026-12-09T14:00:00-05:00",
     "impact": "High", "forecast": "", "previous": ""},
    {"title": "CPI m/m", "country": "USD", "date": "2026-12-10T08:30:00-05:00",
     "impact": "High", "forecast": "-0.1%", "previous": "0.4%"},
    {"title": "Retail Sales", "country": "USD", "date": "2026-12-08T08:30:00-05:00",
     "impact": "High"},
    {"title": "German ZEW", "country": "EUR", "date": "2026-12-09T05:00:00-05:00",
     "impact": "High"},
    {"title": "Small thing", "country": "USD", "date": "2026-12-09T10:00:00-05:00",
     "impact": "Low"},
    {"title": "Broken", "country": "USD", "date": "not a date", "impact": "High"},
]  # fmt: skip


# --- parsers ----------------------------------------------------------------------------


def test_fng_newest_first_skips_bad_rows_and_translates() -> None:
    rows = parse_fng(FNG)
    assert [r.value for r in rows] == [5, 7]
    assert rows[0].label_es == "Miedo extremo"
    assert parse_fng(None) == [] and parse_fng({"data": None}) == []


def test_news_votes_and_balance() -> None:
    items = parse_news(NEWS)
    assert [n.title for n in items] == ["Exchange hacked", "ETF inflows surge", "Quiet day"]
    assert [n.vote for n in items] == ["bajista", "alcista", "neutral"]
    assert items[0].currencies == ("ETH",) and items[0].source == "example.com"
    b = balance(items)
    assert (b.bullish, b.bearish, b.neutral, b.total, b.balance) == (1, 1, 1, 3, 0.0)
    assert balance([]).balance is None
    assert parse_news("garbage") == []


def test_events_sorted_with_undated_last() -> None:
    events = parse_events(EVENTS)
    assert [e.title for e in events] == [
        "Old listing",
        "Mainnet upgrade",
        "Token unlock",
        "No date",
    ]
    upgrade, unlock = events[1], events[2]
    assert upgrade.coins == ("ETH",) and upgrade.categories == ("Fork/Swap",)
    assert upgrade.impact is None and not upgrade.estimated
    assert unlock.estimated and unlock.impact == "High" and unlock.categories == ("Tokenomics",)
    assert displayed_es(unlock.displayed) == "Antes del 31 dic 2026"
    assert parse_events({"data": "garbage"}) == []


def test_okx_positioning_parsers() -> None:
    rate, when = parse_funding(FUNDING)
    assert rate == 0.0002 and when == datetime(2026, 12, 9, 16, tzinfo=UTC)
    assert parse_funding({"code": "51001", "data": []}) == (None, None)
    assert parse_long_short(LONG_SHORT) == 1.83
    assert parse_long_short({"data": [["x"]]}) is None
    assert parse_long_short(None) is None


# --- Fed and macro calendar -------------------------------------------------------------


def test_fed_today_in_spanish_time() -> None:
    state, attrs = calendar.fomc_attributes(NOW, MADRID)
    assert state == "2026-12-09T19:00:00+00:00"
    assert attrs["hoy"] and attrs["dias"] == 0 and attrs["proyecciones"] is True
    assert attrs["rueda_prensa_texto"] == "20:30"
    assert "miércoles 09/12 20:00" in attrs["texto"]
    assert attrs["reuniones"][0]["dias"] == "08/12-09/12/2026"


def test_fed_moves_on_after_the_press_conference_and_skips_strategy_meeting() -> None:
    after = datetime(2026, 12, 9, 21, tzinfo=UTC)
    m = calendar.next_meeting(after)
    assert m is not None and m.decision_day.isoformat() == "2027-01-27"
    oct_2027 = datetime(2027, 10, 1, tzinfo=UTC)
    m = calendar.next_meeting(oct_2027)
    assert m is not None and m.decision_day.isoformat() == "2027-11-17"
    assert calendar.next_meeting(datetime(2030, 1, 1, tzinfo=UTC)) is None
    state, attrs = calendar.fomc_attributes(datetime(2030, 1, 1, tzinfo=UTC), MADRID)
    assert state is None and "actualiza" in attrs["texto"]


def test_fed_time_when_only_the_us_changed_clocks() -> None:
    # 18/03/2026: New York already on summer time, Spain not yet -> 19:00 in Spain.
    m = next(x for x in calendar.FOMC_MEETINGS if x.decision_day.month == 3)
    assert m.decision_at().astimezone(MADRID).hour == 19


def test_macro_filters_and_keeps_todays_past_events() -> None:
    events = calendar.parse_macro(MACRO, ["usd"])
    assert [e.title for e in events] == ["Retail Sales", "FOMC Statement", "CPI m/m"]
    pending, attrs = calendar.macro_attributes(
        events, datetime(2026, 12, 9, 20, tzinfo=UTC), MADRID
    )
    rows = attrs["eventos"]
    assert pending == 1 and [r["evento"] for r in rows] == ["FOMC Statement", "CPI m/m"]
    assert rows[0]["pasado"] and rows[0]["cuando"] == "mié 09/12 20:00"
    assert rows[1]["impacto"] == "alto"
    assert calendar.parse_macro({"not": "a list"}, ["USD"]) == []


# --- aggregate score --------------------------------------------------------------------


def test_score_components_and_labels() -> None:
    mood = score.aggregate(80, 6, 2, [0.0004])
    assert mood.components == {"miedo_codicia": 0.6, "noticias": 0.5, "funding": 1.0}
    # 0.5*0.6 + 0.3*0.5 + 0.2*1.0 = 0.65 -> 50 + 32.5
    assert mood.score == 82 and mood.label == "Alcista"
    assert score.aggregate(10, 0, 0, []).label == "Bajista"  # only F&G: -0.8 -> 10
    assert score.aggregate(50, 1, 1, []).components["noticias"] is None  # too few votes
    assert score.aggregate(None, 0, 0, []).score is None
    assert score.label(55) == "Neutral" and score.label(None) == "Sin datos"


def test_score_explains_missing_parts() -> None:
    lines = score.aggregate(None, 0, 0, []).explanation
    assert lines == [
        "Miedo y codicia: sin datos",
        "Noticias: menos de 3 titulares con voto claro",
        "Funding: sin datos",
    ]


# --- payloads ---------------------------------------------------------------------------


def test_discovery_has_one_pair_of_sensors_per_coin() -> None:
    msgs = payloads.discovery_messages("crypto_sentiment", "homeassistant", ["BTC", "ETH"])
    topics = [m.topic for m in msgs]
    assert "homeassistant/sensor/crypto_sentiment/funding_eth/config" in topics
    fed = json.loads(next(m.payload for m in msgs if "/fed/" in m.topic))
    assert fed["device_class"] == "timestamp"
    assert fed["default_entity_id"] == "sensor.crypto_sentiment_fed"
    assert payloads.sensor("x", None, {}, "b")[0].payload == "None"


# --- service ----------------------------------------------------------------------------


class FakePublisher:
    def __init__(self) -> None:
        self.sent: list[list[Message]] = []

    async def send(self, messages: list[Message]) -> None:
        self.sent.append(messages)

    async def close(self) -> None:
        return None


def by_topic(msgs: list[Message], base: str = "crypto_sentiment") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for m in msgs:
        if not m.topic.startswith(base + "/"):
            continue
        key, kind = m.topic.split("/")[1:3]
        out.setdefault(key, {})[kind] = json.loads(m.payload) if kind == "attributes" else m.payload
    return out


def mock_public(router: respx.MockRouter) -> None:
    router.get(f"{FNG_URL}/fng/").mock(return_value=httpx.Response(200, json=FNG))
    router.get(f"{FOREX_FACTORY_URL}/ff_calendar_thisweek.json").mock(
        return_value=httpx.Response(200, json=MACRO)
    )
    router.get(f"{OKX_URL}/api/v5/public/funding-rate").mock(
        return_value=httpx.Response(200, json=FUNDING)
    )
    router.get(f"{OKX_URL}/api/v5/rubik/stat/contracts/long-short-account-ratio").mock(
        return_value=httpx.Response(200, json=LONG_SHORT)
    )
    for url, text in zip(DEFAULT_FEEDS, (FEED, FEED_2, "<rss><channel/></rss>"), strict=True):
        router.get(url).mock(return_value=httpx.Response(200, text=text))


def make(tmp_path: Path, **kw: Any) -> tuple[SentimentService, FakePublisher]:
    pub = FakePublisher()
    settings = SentimentSettings(data_dir=tmp_path, positioning_coins=["BTC"], **kw)
    service = SentimentService(settings, publisher=pub)  # type: ignore[arg-type]
    service.client_kwargs = {"sleep": no_sleep}
    return service, pub


async def no_sleep(_: float) -> None:
    return None


async def test_without_keys_public_sources_still_work(tmp_path: Path) -> None:
    service, pub = make(tmp_path)
    with respx.mock(assert_all_called=False) as router:
        mock_public(router)
        msgs = await service.cycle(NOW)
    s = by_topic(msgs)
    assert s["miedo_codicia"]["state"] == "5"
    assert s["miedo_codicia"]["attributes"]["ayer"] == 7
    news = s["noticias"]["attributes"]
    assert s["noticias"]["state"] == "Solo titulares" and news["modo"] == "rss"
    assert [n["titulo"] for n in news["titulares"]] == [
        "Bitcoin dips as the Fed meets",
        "Foundation enters war mode",
        "Bitcoin ETFs draw $632M",
    ]
    assert news["titulares"][0]["voto"] == "" and news["fuente"] == "CoinDesk, Decrypt"
    assert "news" not in s["estado"]["attributes"]["fuentes"]  # no CryptoPanic anywhere
    assert "solo titulares" in s["indice"]["attributes"]["explicacion"][1]
    assert s["eventos"]["state"] == "None"
    assert s["eventos"]["attributes"]["configurada"] is False
    assert s["fed"]["state"] == "2026-12-09T19:00:00+00:00"
    assert s["macro"]["state"] == "2"  # FOMC at 20:00 and CPI tomorrow are still ahead
    assert s["funding_btc"]["state"] == "0.02"
    assert s["long_short_btc"]["state"] == "1.83"
    # F&G -0.9 (w .5) and funding +0.333 (w .2) -> -0.548 -> 23
    assert s["indice"]["state"] == "23"
    assert s["indice"]["attributes"]["lectura"] == "Bajista"
    assert s["estado"]["state"] == "ok"
    assert any(m.topic.endswith("/config") for m in msgs)
    assert len(pub.sent) == 1


async def test_with_keys_news_and_events(tmp_path: Path) -> None:
    service, _ = make(tmp_path, cryptopanic_token="tok", coinmarketcal_key="key")  # noqa: S106
    with respx.mock(assert_all_called=False) as router:
        mock_public(router)
        news = router.get(f"{CRYPTOPANIC_URL}/growth/v2/posts/").mock(
            return_value=httpx.Response(200, json=NEWS)
        )
        events = router.get(f"{COINMARKETCAL_URL}/v2/events").mock(
            return_value=httpx.Response(200, json=EVENTS)
        )
        msgs = await service.cycle(NOW)
    assert news.calls.last.request.url.params["currencies"] == "BTC,ETH"
    assert events.calls.last.request.headers["x-api-key"] == "key"
    s = by_topic(msgs)
    assert s["noticias"]["state"] == "Neutral"
    assert s["noticias"]["attributes"]["modo"] == "cryptopanic"
    assert not service.sources["rss"].fetch  # RSS is only the fallback
    assert s["noticias"]["attributes"]["titulares"][0]["voto"] == "bajista"
    assert events.calls.last.request.url.path == "/v2/events"
    assert s["eventos"]["state"] == "3"  # the November listing is gone
    rows = s["eventos"]["attributes"]["eventos"]
    assert rows[0]["titulo"] == "Mainnet upgrade" and rows[0]["cuando"] == "sáb 12/12"
    assert rows[1]["cuando"] == "Antes del 31 dic 2026" and rows[1]["estimada"]


async def test_failures_keep_old_data_and_answers_survive_restarts(tmp_path: Path) -> None:
    service, _ = make(tmp_path)
    with respx.mock(assert_all_called=False) as router:
        mock_public(router)
        await service.cycle(NOW)
    later = NOW + timedelta(hours=5)
    with respx.mock(assert_all_called=False) as router:
        mock_public(router)
        router.get(f"{FNG_URL}/fng/").mock(side_effect=httpx.ConnectError("down"))
        router.get(f"{FOREX_FACTORY_URL}/ff_calendar_thisweek.json").mock(
            return_value=httpx.Response(429)
        )
        service.sources["fng"].fetch = service._fng
        msgs = await service.cycle(later)
    s = by_topic(msgs)
    assert s["miedo_codicia"]["state"] == "5"  # last good answer
    assert s["miedo_codicia"]["attributes"]["error"]
    assert s["estado"]["state"] == "degradada"
    assert set(s["estado"]["attributes"]["fallan"]) == {"fng", "macro"}
    assert "se reintentará" in s["macro"]["attributes"]["error"]

    # A new process reads the saved answers and does not ask again before its time.
    again, pub = make(tmp_path)
    assert again.sources["positioning"].entry.data
    assert not again.sources["macro"].due(later + timedelta(minutes=5))
    assert again.sources["fng"].due(later + timedelta(minutes=31))  # failed: retried sooner
    with respx.mock(assert_all_called=False) as router:
        mock_public(router)
        await again.cycle(later + timedelta(minutes=1))
    assert pub.sent  # discovery is always sent by a new process
    assert await again.cycle(later + timedelta(minutes=2)) == []  # nothing new, not stale


async def test_okx_failure_is_reported_per_endpoint(tmp_path: Path) -> None:
    service, _ = make(tmp_path)
    with respx.mock(assert_all_called=False) as router:
        mock_public(router)
        router.get(f"{OKX_URL}/api/v5/public/funding-rate").mock(return_value=httpx.Response(400))
        msgs = await service.cycle(NOW)
    s = by_topic(msgs)
    assert s["funding_btc"]["state"] == "None" and s["long_short_btc"]["state"] == "1.83"
    assert service.positioning()["BTC"]["errores"][0].startswith("funding BTC")


def test_corrupt_saved_file_is_ignored(tmp_path: Path) -> None:
    (tmp_path / "sentiment.json").write_text("{not json", encoding="utf-8")
    service, _ = make(tmp_path)
    assert service.sources["fng"].entry.at is None


# --- RSS --------------------------------------------------------------------------------


def test_feed_items_and_coin_filter() -> None:
    items = parse_feed(FEED, "https://example.com/rss")
    assert [i["source"] for i in items] == ["CoinDesk"] * 3
    assert items[0]["at"] == "2026-12-09T08:20:00+00:00" and items[2]["at"] is None
    found = headlines(items, ["BTC", "ETH"])
    assert [(n.title, n.currencies) for n in found] == [
        ("Foundation enters war mode", ("ETH",)),  # named in the category
        ("Bitcoin ETFs draw $632M", ("BTC",)),
    ]
    assert not found[0].voted and found[0].vote == ""
    assert len(headlines(items, [])) == 3  # no coins: every headline
    assert headlines(items, ["SOL"])[0].title == "Solana outage ends"
    assert headlines(items, ["XYZ"]) == []
    assert balance(found).total == 0  # headlines without votes never count


@respx.mock
async def test_fetch_feeds_keeps_the_ones_that_answer() -> None:
    respx.get("https://a.test/rss").mock(return_value=httpx.Response(200, text=FEED_2))
    respx.get("https://b.test/rss").mock(return_value=httpx.Response(429))
    respx.get("https://c.test/rss").mock(return_value=httpx.Response(200, text="<not xml"))
    out = await fetch_feeds(["https://a.test/rss", "https://b.test/rss", "https://c.test/rss"])
    assert len(out["items"]) == 2 and len(out["errors"]) == 2
    try:
        await fetch_feeds(["https://b.test/rss"])
    except RuntimeError as exc:
        assert "ningún feed" in str(exc)
    else:
        raise AssertionError("all feeds failing must raise")
