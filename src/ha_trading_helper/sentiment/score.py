"""Aggregate mood of the market, 0-100 (50 = neutral). A reading, never a trading signal.

Three components, each turned into a number from -1 (bearish) to +1 (bullish):

- Fear & Greed (weight 50 %): ``(index - 50) / 50``.
- News balance (30 %): ``(bullish - bearish) / (bullish + bearish)`` over CryptoPanic's
  headlines with a clear vote; it counts only with at least 3 such headlines. RSS headlines
  have no votes and never count.
- Funding (20 %): the mean funding rate of the coins' perpetual swaps. OKX's neutral rate is
  0.01 % per 8 h; each 0.03 % above it is +1 (longs paying a lot), below it towards -1.

The weights of the missing components are shared out among the others. The score is
``50 + 50 x weighted mean``: from 60 up it reads "Alcista", up to 40 "Bajista", "Neutral" in
between. Without any component there is no score. The long/short ratio of accounts is shown
but left out: on OKX it is above 1 almost always, so it says little on its own.

It describes the mood, it does not predict: extreme readings have often come before turns.
"""

from __future__ import annotations

from dataclasses import dataclass

WEIGHTS = {"miedo_codicia": 0.5, "noticias": 0.3, "funding": 0.2}
FUNDING_NEUTRAL = 0.0001
FUNDING_SPAN = 0.0003
MIN_VOTED_NEWS = 3
BULLISH_FROM, BEARISH_UPTO = 60, 40
DISCLAIMER = "Orientativo: describe el ánimo del mercado, no es una recomendación de inversión."


def clamp(x: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def fng_component(value: int | None) -> float | None:
    return None if value is None else clamp((value - 50) / 50)


def news_component(bullish: int, bearish: int) -> float | None:
    voted = bullish + bearish
    return (bullish - bearish) / voted if voted >= MIN_VOTED_NEWS else None


def funding_component(rates: list[float]) -> float | None:
    if not rates:
        return None
    mean = sum(rates) / len(rates)
    return clamp((mean - FUNDING_NEUTRAL) / FUNDING_SPAN)


@dataclass(frozen=True)
class Mood:
    score: int | None
    label: str
    components: dict[str, float | None]
    explanation: list[str]


def label(score: int | None) -> str:
    if score is None:
        return "Sin datos"
    if score >= BULLISH_FROM:
        return "Alcista"
    return "Bajista" if score <= BEARISH_UPTO else "Neutral"


def aggregate(
    fng: int | None,
    bullish: int,
    bearish: int,
    funding_rates: list[float],
    *,
    headlines_only: bool = False,
) -> Mood:
    """``headlines_only``: the news are RSS headlines, which have no votes at all."""
    parts = {
        "miedo_codicia": fng_component(fng),
        "noticias": news_component(bullish, bearish),
        "funding": funding_component(funding_rates),
    }
    present = {k: v for k, v in parts.items() if v is not None}
    weight = sum(WEIGHTS[k] for k in present)
    score = None
    if present and weight > 0:
        mean = sum(WEIGHTS[k] * v for k, v in present.items()) / weight
        score = round(50 + 50 * mean)
    lines = []
    if parts["miedo_codicia"] is not None:
        lines.append(f"Miedo y codicia {fng}/100 → {parts['miedo_codicia']:+.2f}")
    else:
        lines.append("Miedo y codicia: sin datos")
    if parts["noticias"] is not None:
        lines.append(f"Noticias {bullish} alcistas / {bearish} bajistas → {parts['noticias']:+.2f}")
    else:
        lines.append(
            "Noticias: solo titulares, sin sentimiento (no cuentan)"
            if headlines_only
            else "Noticias: menos de 3 titulares con voto claro"
        )
    if parts["funding"] is not None:
        mean_rate = sum(funding_rates) / len(funding_rates)
        lines.append(f"Funding medio {mean_rate * 100:+.4f} % → {parts['funding']:+.2f}")
    else:
        lines.append("Funding: sin datos")
    return Mood(score, label(score), {k: _round(v) for k, v in parts.items()}, lines)


def _round(v: float | None) -> float | None:
    return None if v is None else round(v, 3)
