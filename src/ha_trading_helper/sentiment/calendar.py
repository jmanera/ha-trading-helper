"""Macro calendar: the Fed's meetings (a fixed list) and high-impact releases (Forex Factory).

FOMC dates checked on federalreserve.gov on 2026-12-09: the 2026 calendar and the revised
2027 one published on 2026-11-12 (no December meeting, and October 26-27 only discusses
strategy, without a decision). The decision is announced at 14:00 New York time on the second
day and the press conference starts at 14:30. Times in Spain come from the time zones, so the
weeks when only one side has moved its clocks (March and late October) come out right.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
DECISION_TIME = time(14, 0)
PRESS_TIME = time(14, 30)

WEEKDAYS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
WEEKDAYS_SHORT = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")


@dataclass(frozen=True)
class FomcMeeting:
    first_day: date
    decision_day: date
    projections: bool | None  # Summary of Economic Projections; None = not announced yet
    decision: bool = True  # False: a meeting without a rate decision

    def decision_at(self) -> datetime:
        return datetime.combine(self.decision_day, DECISION_TIME, NEW_YORK)

    def press_at(self) -> datetime:
        return datetime.combine(self.decision_day, PRESS_TIME, NEW_YORK)


def _m(y: int, mo: int, d1: int, d2: int, sep: bool | None, decision: bool = True) -> FomcMeeting:
    return FomcMeeting(date(y, mo, d1), date(y, mo, d2), sep, decision)


FOMC_MEETINGS: tuple[FomcMeeting, ...] = (
    _m(2026, 1, 27, 28, False),
    _m(2026, 3, 17, 18, True),
    _m(2026, 4, 28, 29, False),
    _m(2026, 6, 16, 17, True),
    _m(2026, 7, 28, 29, False),
    _m(2026, 9, 15, 16, True),
    _m(2026, 10, 27, 28, False),
    _m(2026, 12, 8, 9, True),
    _m(2027, 1, 26, 27, None),
    _m(2027, 3, 16, 17, None),
    _m(2027, 4, 27, 28, None),
    _m(2027, 6, 8, 9, None),
    _m(2027, 7, 27, 28, None),
    _m(2027, 9, 14, 15, None),
    _m(2027, 10, 26, 27, None, decision=False),
    _m(2027, 11, 16, 17, None),
    _m(2028, 1, 25, 26, None),
)
FOMC_LAST_CHECKED = date(2026, 12, 9)


def next_meeting(
    now: datetime, meetings: tuple[FomcMeeting, ...] = FOMC_MEETINGS
) -> FomcMeeting | None:
    """The next meeting with a decision, still current until its press conference ends (~1 h)."""
    for m in meetings:
        if m.decision and m.press_at() + timedelta(hours=1) > now:
            return m
    return None


def spanish(dt: datetime, tz: ZoneInfo, *, weekday: bool = True, long: bool = False) -> str:
    local = dt.astimezone(tz)
    day = (WEEKDAYS if long else WEEKDAYS_SHORT)[local.weekday()]
    text = f"{local:%d/%m} {local:%H:%M}"
    return f"{day} {text}" if weekday else text


def fomc_attributes(now: datetime, tz: ZoneInfo) -> tuple[str | None, dict[str, Any]]:
    """State (ISO time of the next decision) and attributes of the Fed sensor."""
    m = next_meeting(now)
    upcoming = [x for x in FOMC_MEETINGS if x.press_at() + timedelta(hours=1) > now][:6]
    attrs: dict[str, Any] = {
        "reuniones": [
            {
                "dias": f"{x.first_day:%d/%m}-{x.decision_day:%d/%m/%Y}",
                "decision": spanish(x.decision_at(), tz) if x.decision else None,
                "proyecciones": x.projections,
                "nota": None if x.decision else "Solo estrategia, sin decisión de tipos",
            }
            for x in upcoming
        ],
        "fuente": "federalreserve.gov",
        "revisado": FOMC_LAST_CHECKED.isoformat(),
    }
    if m is None:
        attrs["texto"] = "Sin reuniones conocidas: actualiza la lista de la app."
        return None, attrs
    decision, press = m.decision_at(), m.press_at()
    local_today = now.astimezone(tz).date()
    days = (decision.astimezone(tz).date() - local_today).days
    when = "hoy" if days == 0 else "mañana" if days == 1 else f"en {days} días"
    attrs.update(
        {
            "decision": decision.astimezone(tz).isoformat(),
            "rueda_prensa": press.astimezone(tz).isoformat(),
            "decision_texto": spanish(decision, tz, long=True),
            "rueda_prensa_texto": spanish(press, tz, weekday=False)[-5:],
            "proyecciones": m.projections,
            "dias": days,
            "hoy": days == 0,
            "en_curso": decision <= now,
            "texto": (
                f"Fed {when}: decisión de tipos el {spanish(decision, tz, long=True)} "
                f"y rueda de prensa a las {press.astimezone(tz):%H:%M} (hora de España)"
                + (", con proyecciones económicas." if m.projections else ".")
            ),
        }
    )
    return decision.astimezone(UTC).isoformat(), attrs


# --- Forex Factory weekly calendar ------------------------------------------------------

IMPACT_ES = {"High": "alto", "Medium": "medio", "Low": "bajo", "Holiday": "festivo"}


@dataclass(frozen=True)
class MacroEvent:
    at: datetime
    title: str
    country: str
    impact: str
    forecast: str
    previous: str


def parse_macro(
    payload: Any, countries: list[str], impacts: tuple[str, ...] = ("High",)
) -> list[MacroEvent]:
    """High-impact events of the chosen currencies, oldest first; malformed rows are skipped."""
    wanted = {c.upper() for c in countries}
    out: list[MacroEvent] = []
    for row in payload if isinstance(payload, list) else []:
        if not isinstance(row, dict):
            continue
        if row.get("impact") not in impacts or str(row.get("country", "")).upper() not in wanted:
            continue
        try:
            at = datetime.fromisoformat(str(row["date"]))
        except (KeyError, ValueError):
            continue
        out.append(
            MacroEvent(
                at if at.tzinfo else at.replace(tzinfo=NEW_YORK),
                str(row.get("title", "")),
                str(row.get("country", "")),
                str(row.get("impact", "")),
                str(row.get("forecast") or ""),
                str(row.get("previous") or ""),
            )
        )
    return sorted(out, key=lambda e: e.at)


def macro_attributes(
    events: list[MacroEvent], now: datetime, tz: ZoneInfo
) -> tuple[int, dict[str, Any]]:
    """Releases from the start of today (Spain) on: today's past ones still matter."""
    start = datetime.combine(now.astimezone(tz).date(), time(0), tz)
    shown = [e for e in events if e.at >= start]
    rows = [
        {
            "hora": e.at.astimezone(tz).isoformat(),
            "cuando": spanish(e.at, tz),
            "evento": e.title,
            "pais": e.country,
            "impacto": IMPACT_ES.get(e.impact, e.impact),
            "prevision": e.forecast,
            "anterior": e.previous,
            "pasado": e.at <= now,
        }
        for e in shown[:15]
    ]
    pending = sum(1 for e in shown if e.at > now)
    return pending, {"eventos": rows, "fuente": "Forex Factory (semana en curso)"}
