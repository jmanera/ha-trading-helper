"""MQTT Discovery and state payloads of Sentimiento Cripto (pure, no I/O).

Topics::

    <base>/status                         availability
    <base>/<key>/state|attributes         one pair per sensor below

Sensors (entity ids ``sensor.<base>_<key>``): ``indice`` (aggregate 0-100), ``miedo_codicia``,
``noticias``, ``eventos``, ``fed`` (timestamp of the next decision), ``macro``,
``funding_<coin>``, ``long_short_<coin>`` and the diagnostic ``estado``.
"""

from __future__ import annotations

import json
from typing import Any

from ha_trading_helper import __version__
from ha_trading_helper.publish.payloads import Message

# Home Assistant drops attributes above 16 KiB from the recorder; lists are cut well below.
MAX_ITEMS = 10


def device(base: str) -> dict[str, Any]:
    return {
        "identifiers": [base],
        "name": "Sentimiento Cripto",
        "manufacturer": "ha-trading-helper",
        "model": "Crypto market sentiment",
        "sw_version": __version__,
    }


def _config(key: str, name: str, base: str, prefix: str, **extra: Any) -> Message:
    unique = f"{base}_{key}"
    body = {
        "name": name,
        "unique_id": unique,
        "default_entity_id": f"sensor.{unique}",
        "availability_topic": f"{base}/status",
        "state_topic": f"{base}/{key}/state",
        "json_attributes_topic": f"{base}/{key}/attributes",
        "device": device(base),
        **extra,
    }
    return Message(f"{prefix}/sensor/{base}/{key}/config", json.dumps(body))


def discovery_messages(base: str, prefix: str, coins: list[str]) -> list[Message]:
    msgs = [
        _config("indice", "Sentimiento agregado", base, prefix,
                unit_of_measurement="pts", state_class="measurement", icon="mdi:gauge"),
        _config("miedo_codicia", "Miedo y codicia", base, prefix,
                unit_of_measurement="pts", state_class="measurement",
                icon="mdi:emoticon-neutral-outline"),
        _config("noticias", "Noticias", base, prefix, icon="mdi:newspaper-variant-outline"),
        _config("eventos", "Eventos cripto", base, prefix,
                unit_of_measurement="eventos", icon="mdi:calendar-star"),
        _config("fed", "Próxima decisión de la Fed", base, prefix,
                device_class="timestamp", icon="mdi:bank"),
        _config("macro", "Calendario macro", base, prefix,
                unit_of_measurement="eventos", icon="mdi:calendar-alert"),
        _config("estado", "Estado", base, prefix,
                icon="mdi:heart-pulse", entity_category="diagnostic"),
    ]  # fmt: skip
    for coin in coins:
        c = coin.lower()
        msgs += [
            _config(f"funding_{c}", f"Funding {coin.upper()}", base, prefix,
                    unit_of_measurement="%", state_class="measurement",
                    suggested_display_precision=4, icon="mdi:percent-outline"),
            _config(f"long_short_{c}", f"Long/short {coin.upper()}", base, prefix,
                    state_class="measurement", suggested_display_precision=2,
                    icon="mdi:scale-unbalanced"),
        ]  # fmt: skip
    return msgs


def sensor(key: str, state: Any, attrs: dict[str, Any], base: str) -> list[Message]:
    """State ``None`` publishes HA's ``None`` payload: the sensor shows as unknown."""
    return [
        Message(f"{base}/{key}/state", "None" if state is None else str(state)),
        Message(f"{base}/{key}/attributes", json.dumps(attrs, ensure_ascii=False)),
    ]
