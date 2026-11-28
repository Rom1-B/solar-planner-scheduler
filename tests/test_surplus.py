"""Tests for surplus.py's forecast surplus series."""

from datetime import UTC, datetime, timedelta

from custom_components.solar_planner_scheduler.surplus import surplus_forecast

DAY = datetime(2026, 11, 28, tzinfo=UTC)


def t(h, m=0):
    return DAY + timedelta(hours=h, minutes=m)


FLAT_1500 = [{"time": t(8), "w": 1500.0}, {"time": t(16), "w": 1500.0}]


def test_steps_start_on_the_five_minute_grid_holding_now():
    entries = surplus_forecast(FLAT_1500, [], t(10, 7), horizon=timedelta(minutes=20))

    assert [e["time"] for e in entries] == [t(10, 5), t(10, 10), t(10, 15), t(10, 20), t(10, 25)]
    assert all(e["surplus_w"] == 1500 for e in entries)


def test_a_peak_between_two_low_phases_only_hits_its_own_steps():
    # Dishwasher-like profile: low, 2 kW peak, low again.
    segments = [
        {"start": t(10), "end": t(10, 10), "power": 40},
        {"start": t(10, 10), "end": t(10, 20), "power": 2000},
        {"start": t(10, 20), "end": t(11), "power": 40},
    ]
    entries = surplus_forecast(FLAT_1500, segments, t(10), horizon=timedelta(minutes=30))

    assert [e["surplus_w"] for e in entries] == [1460, 1460, -500, -500, 1460, 1460]


def test_a_peak_starting_mid_step_counts_for_the_whole_step():
    segments = [{"start": t(10, 7), "end": t(10, 9), "power": 2000}]
    entries = surplus_forecast(FLAT_1500, segments, t(10), horizon=timedelta(minutes=10))

    assert [e["load_w"] for e in entries] == [0, 2000]


def test_overlapping_loads_add_up():
    segments = [
        {"start": t(10), "end": t(11), "power": 110},
        {"start": t(10), "end": t(10, 30), "power": 300},
    ]
    entries = surplus_forecast(FLAT_1500, segments, t(10), horizon=timedelta(minutes=5))

    assert entries[0]["load_w"] == 410


def test_solar_is_the_lowest_value_inside_the_step():
    ramp = [{"time": t(10), "w": 1000.0}, {"time": t(10, 5), "w": 500.0}]
    entries = surplus_forecast(ramp, [], t(10), horizon=timedelta(minutes=5))

    assert entries[0]["solar_w"] == 500
