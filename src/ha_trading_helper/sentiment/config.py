"""Options of the Sentimiento Cripto app (same sources as the other apps: env HTH_*, options.json).

Every source with a key is optional: without it its sensor says so and the rest still works.
"""

from __future__ import annotations

from pydantic import Field

from ha_trading_helper.config import Settings
from ha_trading_helper.sentiment.sources import DEFAULT_FEEDS


class SentimentSettings(Settings):
    base_topic: str = "crypto_sentiment"
    timezone: str = "Europe/Madrid"

    # News. Without a CryptoPanic token (paid plans only since 2026): RSS headlines of crypto
    # outlets, without sentiment. With one: CryptoPanic's news with the community's votes.
    news_currencies: list[str] = Field(default_factory=lambda: ["BTC", "ETH"])
    news_feeds: list[str] = Field(default_factory=lambda: list(DEFAULT_FEEDS))
    rss_refresh_minutes: int = 30
    cryptopanic_token: str = ""
    cryptopanic_plan: str = "growth"  # the plan's part of the API URL, as in your dashboard
    # Even paid plans have a monthly quota: one call every 3 h is 240 calls a month.
    news_refresh_minutes: int = 180

    # CoinMarketCal API v2: key of the Free plan from https://coinmarketcal.com/developer/signup
    coinmarketcal_key: str = ""
    events_coins: list[str] = Field(
        default_factory=list,
        description="CoinMarketCal coin slugs (bitcoin, ethereum...); empty = all",
    )
    events_refresh_minutes: int = 360

    # Public sources, no key
    fng_refresh_minutes: int = 60
    macro_countries: list[str] = Field(default_factory=lambda: ["USD"])
    macro_refresh_minutes: int = 240
    positioning_coins: list[str] = Field(default_factory=lambda: ["BTC", "ETH"])
    positioning_refresh_minutes: int = 15
