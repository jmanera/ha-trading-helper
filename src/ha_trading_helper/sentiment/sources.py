"""Public sources of market sentiment. Fetching is thin; the parsers are pure and tested.

- alternative.me ``/fng/`` (no key): Fear & Greed Index of crypto, one reading a day, with a
  free history. It is not CoinGecko's index shown in the Fundamentales app: another formula.
- CryptoPanic (free developer token): latest news with the community's votes.
- CoinMarketCal (free key): upcoming events of each coin (listings, unlocks, upgrades...).
- OKX public endpoints (no key): funding rate of the perpetual swaps and the ratio of accounts
  long to accounts short.
- Forex Factory's weekly JSON (no key): high-impact macro releases. It answers 429 when asked
  too often, so it is read every few hours and never retried at once.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ha_trading_helper.fundamentals.sources import JsonApi
from ha_trading_helper.okx.rate_limit import RateLimiter

FNG_URL = "https://api.alternative.me"
CRYPTOPANIC_URL = "https://cryptopanic.com/api"
COINMARKETCAL_URL = "https://developers.coinmarketcal.com/v1"
OKX_URL = "https://www.okx.com"
FOREX_FACTORY_URL = "https://nfs.faireconomy.media"

FNG_LEVELS_ES = {
    "Extreme Fear": "Miedo extremo",
    "Fear": "Miedo",
    "Neutral": "Neutral",
    "Greed": "Codicia",
    "Extreme Greed": "Codicia extrema",
}


def _ts(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        if isinstance(value, int | float) or str(value).isdigit():
            n = float(value)
            return datetime.fromtimestamp(n / 1000 if n > 1e11 else n, UTC)
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _float(value: Any) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


# --- Fear & Greed -----------------------------------------------------------------------


@dataclass(frozen=True)
class FngReading:
    day: datetime
    value: int
    label: str  # English, as the source gives it

    @property
    def label_es(self) -> str:
        return FNG_LEVELS_ES.get(self.label, self.label)


def parse_fng(payload: Any) -> list[FngReading]:
    """Readings newest first."""
    rows = payload.get("data") if isinstance(payload, dict) else None
    out: list[FngReading] = []
    for row in rows or []:
        day, value = _ts(row.get("timestamp")), _float(row.get("value"))
        if day is None or value is None:
            continue
        out.append(FngReading(day, int(value), str(row.get("value_classification", ""))))
    return sorted(out, key=lambda r: r.day, reverse=True)


# --- CryptoPanic ------------------------------------------------------------------------

MIN_VOTES = 2  # fewer votes than this on a headline is not a reading of anyone's mood


@dataclass(frozen=True)
class NewsItem:
    at: datetime | None
    title: str
    source: str
    url: str
    currencies: tuple[str, ...]
    positive: int
    negative: int
    important: int

    @property
    def vote(self) -> str:
        """alcista, bajista or neutral from the community's votes."""
        if self.positive + self.negative < MIN_VOTES or self.positive == self.negative:
            return "neutral"
        return "alcista" if self.positive > self.negative else "bajista"


def parse_news(payload: Any) -> list[NewsItem]:
    """Posts newest first. Works with the v1 and v2 shapes (``currencies``/``instruments``)."""
    rows = payload.get("results") if isinstance(payload, dict) else None
    out: list[NewsItem] = []
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("title"):
            continue
        votes = row.get("votes") or {}
        coins = row.get("currencies") or row.get("instruments") or []
        source = row.get("source") or {}
        out.append(
            NewsItem(
                at=_ts(row.get("published_at")),
                title=str(row["title"]).strip(),
                source=str(source.get("title") or source.get("domain") or ""),
                url=str(row.get("original_url") or row.get("url") or ""),
                currencies=tuple(str(c.get("code", "")) for c in coins if isinstance(c, dict)),
                positive=int(votes.get("positive") or 0),
                negative=int(votes.get("negative") or 0),
                important=int(votes.get("important") or 0),
            )
        )
    return sorted(out, key=lambda n: n.at or datetime.min.replace(tzinfo=UTC), reverse=True)


@dataclass(frozen=True)
class NewsBalance:
    bullish: int = 0
    bearish: int = 0
    neutral: int = 0

    @property
    def total(self) -> int:
        return self.bullish + self.bearish + self.neutral

    @property
    def balance(self) -> float | None:
        """-1 (all bearish) to +1 (all bullish) over the headlines with a clear vote."""
        voted = self.bullish + self.bearish
        return (self.bullish - self.bearish) / voted if voted else None


def balance(items: list[NewsItem]) -> NewsBalance:
    votes = [n.vote for n in items]
    return NewsBalance(votes.count("alcista"), votes.count("bajista"), votes.count("neutral"))


# --- CoinMarketCal ----------------------------------------------------------------------


@dataclass(frozen=True)
class CryptoEvent:
    at: datetime | None
    title: str
    coins: tuple[str, ...]
    categories: tuple[str, ...]
    confidence: int | None  # % of positive votes
    may_be_earlier: bool
    url: str


def _text(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("en") or next(iter(value.values()), ""))
    return str(value or "")


def parse_events(payload: Any) -> list[CryptoEvent]:
    rows = payload.get("body") if isinstance(payload, dict) else payload
    out: list[CryptoEvent] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        title = _text(row.get("title")).strip()
        if not title:
            continue
        pct = _float(row.get("percentage"))
        out.append(
            CryptoEvent(
                at=_ts(row.get("date_event")),
                title=title,
                coins=tuple(
                    str(c.get("symbol") or c.get("name") or "")
                    for c in row.get("coins") or []
                    if isinstance(c, dict)
                ),
                categories=tuple(
                    str(c.get("name", ""))
                    for c in row.get("categories") or []
                    if isinstance(c, dict)
                ),
                confidence=round(pct) if pct is not None else None,
                may_be_earlier=bool(row.get("can_occur_before")),
                url=str(row.get("source") or row.get("proof") or ""),
            )
        )
    return sorted(out, key=lambda e: e.at or datetime.max.replace(tzinfo=UTC))


# --- OKX positioning --------------------------------------------------------------------


def parse_funding(payload: Any) -> tuple[float | None, datetime | None]:
    """Current funding rate (fraction per 8 h period) and when it is charged."""
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not rows:
        return None, None
    row = rows[0]
    return _float(row.get("fundingRate")), _ts(row.get("fundingTime"))


def parse_long_short(payload: Any) -> float | None:
    """Accounts long / accounts short over the last hour."""
    rows = payload.get("data") if isinstance(payload, dict) else None
    try:
        newest = max(rows or [], key=lambda r: int(r[0]))
    except (ValueError, TypeError, IndexError):
        return None
    return _float(newest[1])


# --- clients ----------------------------------------------------------------------------


class AlternativeMe(JsonApi):
    name = "alternative.me"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(FNG_URL, **kwargs)

    async def fng(self, days: int = 31) -> Any:
        return await self.get("/fng/", {"limit": str(days)})


class CryptoPanic(JsonApi):
    name = "CryptoPanic"

    def __init__(self, token: str, plan: str = "developer", **kwargs: Any) -> None:
        kwargs.setdefault("max_retries", 1)  # every call counts against a monthly quota
        super().__init__(CRYPTOPANIC_URL, **kwargs)
        self._token, self._plan = token, plan.strip("/")

    async def posts(self, currencies: list[str]) -> Any:
        params = {"auth_token": self._token, "public": "true", "kind": "news"}
        if currencies:
            params["currencies"] = ",".join(c.upper() for c in currencies)
        return await self.get(f"/{self._plan}/v2/posts/", params)


class CoinMarketCal(JsonApi):
    name = "CoinMarketCal"

    def __init__(self, key: str, **kwargs: Any) -> None:
        kwargs.setdefault("max_retries", 1)
        headers = {"x-api-key": key, "Accept": "application/json"}
        super().__init__(COINMARKETCAL_URL, headers=headers, **kwargs)

    async def events(self, coins: list[str], max_events: int = 15) -> Any:
        params = {"max": str(max_events), "sortBy": "hot_events"}
        if coins:
            params["coins"] = ",".join(coins)
        return await self.get("/events", params)


class OkxPublic(JsonApi):
    name = "OKX"

    def __init__(self, **kwargs: Any) -> None:
        # The rubik statistics endpoints allow 5 calls every 2 s.
        kwargs.setdefault("limiter", RateLimiter(4, 2.0))
        super().__init__(OKX_URL, **kwargs)

    async def positioning(self, coin: str) -> dict[str, Any]:
        """Raw answers of both endpoints; one failing leaves its part empty."""
        out: dict[str, Any] = {"funding": None, "long_short": None, "errors": []}
        try:
            out["funding"] = await self.get(
                "/api/v5/public/funding-rate", {"instId": f"{coin.upper()}-USDT-SWAP"}
            )
        except Exception as exc:
            out["errors"].append(f"funding {coin}: {exc}")
        try:
            out["long_short"] = await self.get(
                "/api/v5/rubik/stat/contracts/long-short-account-ratio",
                {"ccy": coin.upper(), "period": "1H"},
            )
        except Exception as exc:
            out["errors"].append(f"long/short {coin}: {exc}")
        return out


class ForexFactory(JsonApi):
    name = "Forex Factory"

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("max_retries", 0)  # a 429 asks for 5 min: wait for the next turn
        super().__init__(FOREX_FACTORY_URL, **kwargs)

    async def this_week(self) -> Any:
        return await self.get("/ff_calendar_thisweek.json")
