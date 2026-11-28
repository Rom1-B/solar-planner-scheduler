"""Forecast solar surplus left once every planned program and fixed load is served.

Python-only (no card counterpart), so kept out of scheduling.py, which mirrors the card's JS.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from .scheduling import interpolate

SURPLUS_STEP = timedelta(minutes=5)
SURPLUS_HORIZON = timedelta(hours=4)


def _step_start(now: datetime) -> datetime:
    return now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)


def surplus_forecast(
    points: Sequence[dict],
    segments: Sequence[dict],
    now: datetime,
    horizon: timedelta = SURPLUS_HORIZON,
    step: timedelta = SURPLUS_STEP,
) -> list[dict]:
    """One entry per step from the step holding `now`, each pessimistic over its whole step:
    lowest solar and highest planned load reached inside it, so a short peak is never averaged away.
    """
    start = _step_start(now)
    entries = []
    t = start
    while t < now + horizon:
        end = t + step
        # Load is piecewise constant: its maximum is reached at the step start or a segment start.
        instants = [t, *(s["start"] for s in segments if t < s["start"] < end)]
        load = max(sum(s["power"] for s in segments if s["start"] <= i < s["end"]) for i in instants)
        # Solar is piecewise linear between forecast points: its minimum is at an edge or a point inside.
        solar_instants = [t, end, *(p["time"] for p in points if t < p["time"] < end)]
        solar = min(interpolate(points, i) for i in solar_instants)
        entries.append({"time": t, "solar_w": round(solar), "load_w": round(load), "surplus_w": round(solar - load)})
        t = end
    return entries
