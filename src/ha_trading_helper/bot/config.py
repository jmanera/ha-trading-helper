"""Options of the Trading Bot app (same sources as the other apps: env HTH_*, options.json).

The strategy parameters are not here: they are edited from the panel and saved in
``data_dir/bot_params.json`` (see :mod:`ha_trading_helper.bot.params`).
"""

from __future__ import annotations

from ha_trading_helper.config import Settings
from ha_trading_helper.journal.config import OkxDomain


class BotSettings(Settings):
    okx_domain: OkxDomain = "eea.okx.com"  # EUR pairs and Spanish accounts live on the EEA domain
    okx_demo: bool = True  # demo trading until switched off in the app options
    scan_delay_seconds: int = 20  # wait after a candle closes so OKX has it confirmed
    concurrency: int = 8  # candle requests in flight while scanning
    timezone: str = "Europe/Madrid"
    web_host: str = "0.0.0.0"  # noqa: S104  # nosec B104 - reached through HA ingress only
    web_port: int = 8099

    @property
    def okx_base_url(self) -> str:
        return f"https://{self.okx_domain}"

    @property
    def okx_ready(self) -> bool:
        return all((self.okx_api_key, self.okx_api_secret, self.okx_passphrase))
