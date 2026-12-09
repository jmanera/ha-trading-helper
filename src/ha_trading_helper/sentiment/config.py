"""Options of the Sentimiento Cripto app (same sources as the other apps: env HTH_*, options.json).

Every source with a key is optional: without it its sensor says so and the rest still works.
"""

from __future__ import annotations

from pydantic import Field

from ha_trading_helper.config import Settings


class SentimentSettings(Settings):
    base_topic: str = "crypto_sentiment"
    timezone: str = "Europe/Madrid"

    # CryptoPanic: free developer token from https://cryptopanic.com/developers/api/
    cryptopanic_token: str = ""
    cryptopanic_plan: str = "developer"  # the plan's part of the URL: developer, growth...
    news_currencies: list[str] = Field(default_factory=lambda: ["BTC", "ETH"])
    # The free plan has a small monthly quota: one call every 3 h is 240 calls a month.
    news_refresh_minutes: int = 180

    # CoinMarketCal: free key from https://coinmarketcal.com/en/developer/register
    coinmarketcal_key: str = ""
    events_coins: list[str] = Field(
        default_factory=list,
        description="CoinMarketCal coin ids (bitcoin, ethereum...); empty = all",
    )
    events_refresh_minutes: int = 360

    # Public sources, no key
    fng_refresh_minutes: int = 60
    macro_countries: list[str] = Field(default_factory=lambda: ["USD"])
    macro_refresh_minutes: int = 240
    positioning_coins: list[str] = Field(default_factory=lambda: ["BTC", "ETH"])
    positioning_refresh_minutes: int = 15
