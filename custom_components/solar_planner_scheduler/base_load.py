"""Background house consumption learned from the recorder: pure functions, no homeassistant import.

Whole-house consumption comes from the Energy dashboard's meters; the power sensors of configured
devices, plus any user-excluded flexible load, are subtracted so neither is counted twice.
The per-slot-of-day median over recent days ignores one-off loads and follows the seasons.
Read from 5 minute statistics, kept only as long as the recorder's purge_keep_days (10 by default),
so in practice the history is shorter than BASE_LOAD_HISTORY_DAYS.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta

BASE_LOAD_HISTORY_DAYS = 14
# 30 min shows real daily patterns (heat pump peaks); 15 min was mostly noise over ~10 days.
BASE_LOAD_SLOT_MINUTES = 30
STATISTICS_STEP_MINUTES = 5
# A slot of the day needs this many usable days before its median is trusted.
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


def consumption_w(
    energy: dict[str, list[dict]], meters: ConsumptionMeters, step_minutes: int = STATISTICS_STEP_MINUTES
) -> dict[datetime, float]:
    """Average house power (W) per statistics period, only where every meter reported.

    A meter counts 0 before its first statistic: it did not exist yet (e.g. a grid source added later).
    """
    rows = {
        statistic_id: {r["start"]: r.get("change") for r in energy.get(statistic_id, [])}
        for statistic_id in meters.ids()
    }
    first = {i: min(r) for i, r in rows.items() if r}
    result = {}
    for start in set().union(*rows.values()):
        changes = {i: 0.0 if i not in first or start < first[i] else rows[i].get(start) for i in rows}
        if any(c is None for c in changes.values()):
            continue
        kwh = sum(changes[i] for i in meters.added) - sum(changes[i] for i in meters.removed)
        result[start] = kwh * 1000 * 60 / step_minutes
    return result


def mean_sum(power: dict[str, list[dict]]) -> dict[datetime, float]:
    """Per-period sum of `mean` (W) across power statistics; a sensor without data then counts 0."""
    total: dict[datetime, float] = {}
    for rows in power.values():
        for row in rows:
            total[row["start"]] = total.get(row["start"], 0.0) + (row.get("mean") or 0.0)
    return total


def learned_base_profile(
    consumption: dict[datetime, float],
    subtracted: dict[datetime, float],
    slot_minutes: int = BASE_LOAD_SLOT_MINUTES,
    step_minutes: int = STATISTICS_STEP_MINUTES,
    min_days: int = BASE_LOAD_MIN_DAYS,
) -> list[float] | None:
    """One value (W) per slot of the local day, None when no slot has enough data.

    `consumption` keys must be local datetimes. Each day's slot is the average of its periods,
    only when all of them reported; a slot short of `min_days` falls back to the median of the
    slots that have enough, rather than to 0.
    """
    per_day: dict[tuple, list[float]] = {}
    for start, watts in consumption.items():
        slot = (start.hour * 60 + start.minute) // slot_minutes
        per_day.setdefault((start.date(), slot), []).append(watts - subtracted.get(start, 0.0))
    slots = 24 * 60 // slot_minutes
    by_slot: dict[int, list[float]] = {s: [] for s in range(slots)}
    for (_day, slot), values in per_day.items():
        if len(values) == slot_minutes // step_minutes:
            by_slot[slot].append(max(0.0, statistics.fmean(values)))
    medians = {s: statistics.median(v) for s, v in by_slot.items() if len(v) >= min_days}
    if not medians:
        return None
    fallback = statistics.median(medians.values())
    return [round(medians.get(s, fallback)) for s in range(slots)]


def base_load_phases(profile: list[float], days: int = 1) -> list[dict]:
    """The profile as consecutive phases from midnight, its slot length derived from its size."""
    minutes = 24 * 60 // len(profile)
    return [{"minutes": minutes, "power_w": profile[i % len(profile)]} for i in range(len(profile) * days)]


def base_load_item(profile: list[float], day_start: datetime, days: int = BASE_LOAD_SEGMENT_DAYS) -> dict:
    """The profile as a fixed-load-shaped item from `day_start`, for scheduling."""
    return {
        "name": "base_load",
        "start": day_start,
        "end": day_start + timedelta(days=days),
        "profile": base_load_phases(profile, days),
    }
