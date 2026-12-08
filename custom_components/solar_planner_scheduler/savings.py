"""Solar gains and payback math from the Energy dashboard's configuration: pure functions, no
homeassistant import.

Gains are recomputed in full from the recorder's hourly long-term statistics rather than
accumulated live: the recorder already handles meter resets in its `change` values, and the
installation date backfill then needs no separate code path.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from math import acos, cos, pi, radians, sin, tan
from typing import NamedTuple

# Below one year of data, a payback projection is biased by the seasons covered so far.
FULL_YEAR_DAYS = 365
# Payback rates are measured over the last year at most, so every season counts once.
ROLLING_DAYS = 365
MAX_PAYBACK_DAYS = 100 * 365
# Self-consumption is projected at the import price realized over these last days.
RECENT_PRICE_DAYS = 30


@dataclass
class Price:
    """A price from the Energy dashboard: a recorded entity (hourly mean) or a fixed number."""

    entity: str | None = None
    number: float | None = None


@dataclass
class EnergySources:
    solar: list[str] = field(default_factory=list)
    export: list[str] = field(default_factory=list)
    compensation: list[str] = field(default_factory=list)
    import_price: Price | None = None

    def energy_ids(self) -> set[str]:
        return {*self.solar, *self.export}

    def price_entities(self) -> set[str]:
        return {self.import_price.entity} if self.import_price and self.import_price.entity else set()


def _price(entity: str | None, number: float | None) -> Price | None:
    if entity:
        return Price(entity=entity)
    if number is not None:
        return Price(number=number)
    return None


def energy_sources(prefs: dict | None) -> EnergySources:
    """Solar meters, grid export meters, their export income and the import price from the Energy
    dashboard preferences.

    Every solar source and every grid's export meter is summed; export income is HA's own statistic
    (the configured stat_compensation, else the "<export meter>_compensation" sensor it creates once
    an export price is set, never retroactive); the import price comes from the first grid source
    that defines one.
    """
    sources = EnergySources()
    for source in (prefs or {}).get("energy_sources", []):
        if source.get("type") == "solar" and source.get("stat_energy_from"):
            sources.solar.append(source["stat_energy_from"])
        elif source.get("type") == "grid":
            if source.get("stat_energy_to"):
                sources.export.append(source["stat_energy_to"])
                sources.compensation.append(
                    source.get("stat_compensation") or f"{source['stat_energy_to']}_compensation"
                )
            sources.import_price = sources.import_price or _price(
                source.get("entity_energy_price"), source.get("number_energy_price")
            )
    return sources


def energy_price_band(price: Price | None, entity_value: Callable[[str], float | None]) -> list[dict] | None:
    """One all-day tariff band at the Energy dashboard import price (its entity's current value or its
    fixed number), or None when it has no usable value. A price varying during the day (HP/HC) is not
    followed: only its current value is applied to the whole horizon."""
    if price is None:
        return None
    value = price.number if price.entity is None else entity_value(price.entity)
    return None if value is None else [{"start": "00:00", "price": value}]


def hourly_sum(rows_by_id: dict[str, list[dict]], ids: list[str]) -> dict[datetime, float]:
    """Per-hour sum of `change` across the given statistics. Rows: `start` (datetime), `change`."""
    total: dict[datetime, float] = {}
    for statistic_id in ids:
        for row in rows_by_id.get(statistic_id, []):
            total[row["start"]] = total.get(row["start"], 0.0) + (row.get("change") or 0.0)
    return total


def price_lookup(price: Price | None, means: list[dict]) -> Callable[[datetime], float]:
    """Price at an hour: a fixed number, or that hour's recorded mean, carrying the last known mean
    over hours the price entity has no statistics for, and the first known mean back over hours
    before its first statistic. 0 when no price is configured or recorded."""
    if price is None:
        return lambda _hour: 0.0
    if price.entity is None:
        return lambda _hour: price.number
    known = sorted((row["start"], row["mean"]) for row in means if row.get("mean") is not None)
    starts = [start for start, _ in known]

    def at(hour: datetime) -> float:
        index = bisect_right(starts, hour)
        return known[max(index, 1) - 1][1] if known else 0.0

    return at


class DayGains(NamedTuple):
    self_kwh: float = 0.0
    export_kwh: float = 0.0
    saved: float = 0.0
    sold: float = 0.0


def daily_gains(
    solar: dict[datetime, float],
    exported: dict[datetime, float],
    import_price: Callable[[datetime], float],
    income: dict[datetime, float],
) -> dict[date, DayGains]:
    """Per day, self-consumed and exported kWh and their value: per hour, max(0, solar - export) at
    the import price, and HA's export income (zero before a resale contract started)."""
    days: dict[date, DayGains] = {}
    for hour, kwh in solar.items():
        day = days.get(hour.date(), DayGains())
        self_kwh = max(0.0, kwh - exported.get(hour, 0.0))
        days[hour.date()] = day._replace(
            self_kwh=day.self_kwh + self_kwh, saved=day.saved + self_kwh * import_price(hour)
        )
    for hour, kwh in exported.items():
        if kwh > 0:
            day = days.get(hour.date(), DayGains())
            days[hour.date()] = day._replace(export_kwh=day.export_kwh + kwh)
    for hour, euros in income.items():
        day = days.get(hour.date(), DayGains())
        days[hour.date()] = day._replace(sold=day.sold + euros)
    return days


def gain_totals(daily: dict[date, DayGains]) -> tuple[float, float]:
    """(self-consumption savings, resale revenue) summed over every day."""
    return sum(day.saved for day in daily.values()), sum(day.sold for day in daily.values())


def clear_sky_weight(day: date, latitude: float) -> float:
    """Daily extraterrestrial irradiation on a horizontal surface, relative: the seasonal shape of
    solar production at this latitude, used to weight days in the payback projection."""
    n = day.timetuple().tm_yday
    phi = radians(max(-89.0, min(89.0, latitude)))
    declination = radians(23.45) * sin(2 * pi * (284 + n) / 365)
    sunset = acos(max(-1.0, min(1.0, -tan(phi) * tan(declination))))
    return (1 + 0.033 * cos(2 * pi * n / 365)) * (
        sunset * sin(phi) * sin(declination) + cos(phi) * cos(declination) * sin(sunset)
    )


def _days(first: date, today: date) -> list[date]:
    return [first + timedelta(days=i) for i in range((today - first).days)]


def _realized(days: list[DayGains], kwh: str, value: str) -> float:
    """Price per kWh realized over these days, 0 without energy."""
    energy = sum(getattr(day, kwh) for day in days)
    return sum(getattr(day, value) for day in days) / energy if energy > 0 else 0.0


def payback(
    daily: dict[date, DayGains],
    investment: float,
    start: date,
    today: date,
    weight: Callable[[date], float] = lambda _day: 1.0,
) -> dict:
    """Payback attributes. Self-consumed and exported kWh over the complete days since start (last
    year at most), divided by those days' expected production (weight), are projected day by day
    with each future day's weight, valued at the prices realized over the last RECENT_PRICE_DAYS:
    import price for self-consumption, export income per exported kWh since resale first paid."""
    days = max((today - start).days, 1)
    savings, resale = gain_totals(daily)
    gains = savings + resale
    window_days = _days(max(start, today - timedelta(days=ROLLING_DAYS)), today)
    window = [daily.get(day, DayGains()) for day in window_days]
    expected = sum(weight(day) for day in window_days)
    self_rate = sum(day.self_kwh for day in window) / expected if expected > 0 else 0.0
    export_rate = sum(day.export_kwh for day in window) / expected if expected > 0 else 0.0
    resale_start = min((day for day, gains_ in daily.items() if gains_.sold > 0), default=None)
    import_price = _realized(window[-RECENT_PRICE_DAYS:], "self_kwh", "saved")
    resold = [daily.get(day, DayGains()) for day in window_days if resale_start and day >= resale_start]
    export_price = _realized(resold[-RECENT_PRICE_DAYS:], "export_kwh", "sold")
    daily_value = self_rate * import_price + export_rate * export_price
    remaining = max(investment - gains, 0.0)
    payback_date = None
    if remaining == 0:
        payback_date = today
    elif daily_value > 0:
        covered, day = 0.0, today
        for _ in range(MAX_PAYBACK_DAYS):
            day += timedelta(days=1)
            covered += daily_value * weight(day)
            if covered >= remaining:
                payback_date = day
                break
    return {
        "investment": investment,
        "remaining": round(remaining, 2),
        "progress": round(min(gains / investment, 1.0) * 100, 1) if investment > 0 else None,
        "payback_date": payback_date.isoformat() if payback_date else None,
        "days_of_data": days,
        "estimate_reliable": days >= FULL_YEAR_DAYS,
    }
