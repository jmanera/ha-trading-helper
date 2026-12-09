"""Public sources of market sentiment. Fetching is thin; the parsers are pure and tested.

- alternative.me ``/fng/`` (no key): Fear & Greed Index of crypto, one reading a day, with a
  free history. It is not CoinGecko's index shown in the Fundamentales app: another formula.
- CryptoPanic (paid plans only since 2026): latest news with the community's votes.
- RSS feeds of crypto outlets (no key), used without a CryptoPanic token: headlines only,
  without any sentiment, so they never count in the aggregate score.
- CoinMarketCal API v2 (key; the Free plan has 3.000 calls a month and sees the next 7
  days): upcoming events of each coin (listings, unlocks, upgrades...).
- OKX public endpoints (no key): funding rate of the perpetual swaps and the ratio of accounts
  long to accounts short.
- Forex Factory's weekly JSON (no key): high-impact macro releases. It answers 429 when asked
  too often, so it is read every few hours and never retried at once.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from defusedxml import ElementTree

from ha_trading_helper.fundamentals.sources import JsonApi
from ha_trading_helper.okx.rate_limit import RateLimiter

FNG_URL = "https://api.alternative.me"
CRYPTOPANIC_URL = "https://cryptopanic.com/api"
COINMARKETCAL_URL = "https://api.coinmarketcal.com"
OKX_URL = "https://www.okx.com"
FOREX_FACTORY_URL = "https://nfs.faireconomy.media"
DEFAULT_FEEDS = (
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://cointelegraph.com/rss",
    "https://decrypt.co/feed",
)
# CoinDesk answers 429 to browser-like agents without cookies; an honest name works.
USER_AGENT = "ha-trading-helper (Home Assistant app; RSS reader)"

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
    voted: bool = True  # False: a headline from RSS, with no votes at all

    @property
    def vote(self) -> str:
        """alcista, bajista or neutral from the community's votes; "" without votes."""
        if not self.voted:
            return ""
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
    votes = [n.vote for n in items if n.voted]
    return NewsBalance(votes.count("alcista"), votes.count("bajista"), votes.count("neutral"))


# --- RSS headlines --------------------------------------------------------------------

# Words that name each coin in a headline; any other symbol is matched as itself.
COIN_WORDS = {
    "BTC": ("bitcoin", "btc"),
    "ETH": ("ethereum", "ether", "eth"),
    "SOL": ("solana", "sol"),
    "XRP": ("xrp", "ripple"),
    "BNB": ("bnb", "binance coin"),
    "DOGE": ("dogecoin", "doge"),
    "ADA": ("cardano", "ada"),
}


def parse_feed(text: str, url: str = "") -> list[dict[str, Any]]:
    """Items of an RSS 2.0 feed as plain dicts (stored as they are between restarts)."""
    root = ElementTree.fromstring(text)
    channel = root.find("channel")
    name = (channel.findtext("title") if channel is not None else None) or url
    # "CoinDesk: Bitcoin, Ethereum, Crypto News..." -> "CoinDesk"; "Decrypt" stays.
    name = re.split(r"\s*[:|–—]\s|\s-\s", name.strip())[0]
    out = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        if not title:
            continue
        try:
            at = parsedate_to_datetime(item.findtext("pubDate") or "").astimezone(UTC)
        except (TypeError, ValueError):
            at = None
        tags = [c.text.strip() for c in item.findall("category") if c.text and c.text.strip()]
        out.append(
            {
                "at": at.isoformat() if at else None,
                "title": title,
                "source": name,
                "url": (item.findtext("link") or "").strip(),
                "tags": tags[:10],
            }
        )
    return out


def mentions(text: str, coin: str) -> bool:
    words = COIN_WORDS.get(coin.upper(), (coin.lower(),))
    return any(re.search(rf"\b{re.escape(w)}\b", text, re.IGNORECASE) for w in words)


def headlines(items: list[dict[str, Any]], currencies: list[str]) -> list[NewsItem]:
    """Newest first, one per title, only those naming one of the coins (all if none given)."""
    seen: set[str] = set()
    out: list[NewsItem] = []
    for row in items:
        title = str(row.get("title") or "")
        key = title.casefold()
        if not title or key in seen:
            continue
        text = " ".join([title, *map(str, row.get("tags") or [])])
        coins = tuple(c.upper() for c in currencies if mentions(text, c))
        if currencies and not coins:
            continue
        seen.add(key)
        out.append(
            NewsItem(
                at=_ts(row.get("at")),
                title=title,
                source=str(row.get("source") or ""),
                url=str(row.get("url") or ""),
                currencies=coins,
                positive=0,
                negative=0,
                important=0,
                voted=False,
            )
        )
    return sorted(out, key=lambda n: n.at or datetime.min.replace(tzinfo=UTC), reverse=True)


async def fetch_feeds(urls: list[str], http: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """Every feed at once; a feed that fails is reported and the others are kept."""
    client = http or httpx.AsyncClient(
        timeout=20.0, follow_redirects=True, headers={"User-Agent": USER_AGENT}
    )

    async def one(url: str) -> list[dict[str, Any]]:
        response = await client.get(url)
        response.raise_for_status()
        return parse_feed(response.text, url)

    try:
        results = await asyncio.gather(*(one(u) for u in urls), return_exceptions=True)
    finally:
        if http is None:
            await client.aclose()
    items: list[dict[str, Any]] = []
    errors: list[str] = []
    for url, result in zip(urls, results, strict=True):
        if isinstance(result, BaseException):
            errors.append(f"{url}: {str(result)[:120] or type(result).__name__}")
        else:
            items += result
    if urls and len(errors) == len(urls):
        raise RuntimeError("ningún feed RSS responde: " + "; ".join(errors))
    return {"items": items, "errors": errors}


# --- CoinMarketCal ----------------------------------------------------------------------


@dataclass(frozen=True)
class CryptoEvent:
    at: datetime | None
    title: str
    coins: tuple[str, ...]
    categories: tuple[str, ...]
    impact: str | None  # Low / Mid / High...: Pro plans only, None on Free
    estimated: bool  # the date is a deadline or the end of a window, not the day itself
    displayed: str  # the source's own wording of the date, e.g. "By 30 May 2026"
    url: str


MONTHS_ES = {
    "Jan": "ene", "Feb": "feb", "Mar": "mar", "Apr": "abr", "May": "may", "Jun": "jun",
    "Jul": "jul", "Aug": "ago", "Sep": "sep", "Oct": "oct", "Nov": "nov", "Dec": "dic",
}  # fmt: skip


def displayed_es(text: str) -> str:
    """CoinMarketCal's "By 30 May 2026" / "Q1 2027" wording, in Spanish."""
    out = re.sub(r"^By\b", "Antes del", text.strip())
    return re.sub(r"\b(" + "|".join(MONTHS_ES) + r")\b", lambda m: MONTHS_ES[m[1]], out)


def parse_events(payload: Any) -> list[CryptoEvent]:
    """Events of the v2 API (``{"data": [...]}``), soonest first, undated last."""
    rows = payload.get("data") if isinstance(payload, dict) else payload
    out: list[CryptoEvent] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or "").strip()
        if not title:
            continue
        impact = row.get("impact")
        if isinstance(impact, dict):
            impact = impact.get("label") or impact.get("level")
        out.append(
            CryptoEvent(
                at=_ts(row.get("date")),
                title=title,
                coins=tuple(
                    str(c.get("symbol") or c.get("name") or "")
                    for c in row.get("coins") or []
                    if isinstance(c, dict)
                ),
                categories=tuple(
                    str(c.get("name", "") if isinstance(c, dict) else c)
                    for c in row.get("categories") or []
                ),
                impact=str(impact) if impact not in (None, "") else None,
                estimated=bool(row.get("isEstimated")),
                displayed=str(row.get("displayedDate") or ""),
                url=str(row.get("url") or ""),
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
        """Upcoming events, soonest first (the Free plan sees the next 7 days)."""
        params = {"limit": str(max_events)}
        if coins:
            params["coins"] = ",".join(coins)
        return await self.get("/v2/events", params)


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
