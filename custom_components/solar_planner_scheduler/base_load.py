"""Background house consumption learned from the recorder: pure functions, no homeassistant import.

Whole-house consumption per hour comes from the Energy dashboard's meters; the power sensors of
configured devices, plus any user-excluded flexible load, are subtracted so neither is counted twice.
The per-hour-of-day median over recent days ignores one-off loads and follows the seasons.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta

BASE_LOAD_HISTORY_DAYS = 14
# An hour of the day needs this many usable days before its median is trusted.
BASE_LOAD_MIN_DAYS = 3
# Today plus the night-extension search window and tomorrow's display.
BASE_LOAD_SEGMENT_DAYS = 3


@dataclass
class ConsumptionMeters:
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    def ids(self) -> set[str]:
        return {*self.added, *self.removed}


def consumption_meters(prefs: dict | None) -> ConsumptionMeters:
    """House consumption = grid import + solar + battery discharge - grid export - battery charge."""
    meters = ConsumptionMeters()
    for source in (prefs or {}).get("energy_sources", []):
        kind = source.get("type")
        if kind in ("grid", "solar", "battery") and source.get("stat_energy_from"):
            meters.added.append(source["stat_energy_from"])
        if kind in ("grid", "battery") and source.get("stat_energy_to"):
            meters.removed.append(source["stat_energy_to"])
    return meters


def hourly_consumption_w(energy: dict[str, list[dict]], meters: ConsumptionMeters) -> dict[datetime, float]:
    """Average house power (W) per hour, only for hours where every grid/solar meter reported."""
    rows = {
        statistic_id: {r["start"]: r.get("change") for r in energy.get(statistic_id, [])}
        for statistic_id in meters.ids()
    }
    hours = set.intersection(*(set(r) for r in rows.values())) if rows else set()
    result = {}
    for hour in hours:
        values = [rows[i][hour] for i in meters.ids()]
        if any(v is None for v in values):
            continue
        kwh = sum(rows[i][hour] for i in meters.added) - sum(rows[i][hour] for i in meters.removed)
        result[hour] = kwh * 1000
    return result


def hourly_mean_sum(power: dict[str, list[dict]]) -> dict[datetime, float]:
    """Per-hour sum of `mean` (W) across power statistics; a sensor without data that hour counts 0."""
    total: dict[datetime, float] = {}
    for rows in power.values():
        for row in rows:
            total[row["start"]] = total.get(row["start"], 0.0) + (row.get("mean") or 0.0)
    return total


def learned_base_profile(
    consumption_w: dict[datetime, float], subtracted_w: dict[datetime, float], min_days: int = BASE_LOAD_MIN_DAYS
) -> list[float] | None:
    """24 values (W), one per local hour of the day, None when no hour has enough data.

    `consumption_w` keys must be local datetimes. An hour short of `min_days` falls back to the
    median of the hours that have enough, rather than to 0.
    """
    by_hour: dict[int, list[float]] = {h: [] for h in range(24)}
    for hour, watts in consumption_w.items():
        by_hour[hour.hour].append(max(0.0, watts - subtracted_w.get(hour, 0.0)))
    medians = {h: statistics.median(v) for h, v in by_hour.items() if len(v) >= min_days}
    if not medians:
        return None
    fallback = statistics.median(medians.values())
    return [round(medians.get(h, fallback)) for h in range(24)]


def base_load_item(profile: list[float], day_start: datetime, days: int = BASE_LOAD_SEGMENT_DAYS) -> dict:
    """The profile as a fixed-load-shaped item (hourly phases from `day_start`), for scheduling."""
    phases = [{"minutes": 60, "power_w": profile[h % 24]} for h in range(24 * days)]
    return {"name": "base_load", "start": day_start, "end": day_start + timedelta(days=days), "profile": phases}
