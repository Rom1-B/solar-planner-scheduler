"""Tests for base_load.py and the coordinator's learned background consumption."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.solar_planner_scheduler.base_load import (
    ConsumptionMeters,
    base_load_item,
    base_load_phases,
    consumption_meters,
    consumption_w,
    learned_base_profile,
    mean_sum,
)
from custom_components.solar_planner_scheduler.const import (
    CONF_BASE_LOAD_EXCLUDED,
    CONF_BASE_LOAD_LEARNING,
    CONF_DEVICES,
    CONF_FORECAST_ENTITY,
    CONF_MAX_SIMULTANEOUS_POWER,
    CONF_NAME,
    CONF_POWER_SENSOR,
    CONF_PROGRAMS,
    DOMAIN,
)
from custom_components.solar_planner_scheduler.coordinator import SolarPlannerSchedulerCoordinator
from custom_components.solar_planner_scheduler.scheduling import phase_segments

TZ = ZoneInfo("Europe/Paris")
DAY = datetime(2026, 11, 28, tzinfo=TZ)

PREFS = {
    "energy_sources": [
        {"type": "grid", "stat_energy_from": "sensor.import", "stat_energy_to": "sensor.export"},
        {"type": "solar", "stat_energy_from": "sensor.solar"},
        {"type": "battery", "stat_energy_from": "sensor.bat_out", "stat_energy_to": "sensor.bat_in"},
    ]
}


def test_consumption_meters_adds_imports_solar_and_discharge_and_removes_exports_and_charge():
    meters = consumption_meters(PREFS)

    assert meters.added == ["sensor.import", "sensor.solar", "sensor.bat_out"]
    assert meters.removed == ["sensor.export", "sensor.bat_in"]


def test_consumption_skips_periods_a_meter_did_not_report():
    meters = ConsumptionMeters(added=["sensor.import", "sensor.solar"], removed=["sensor.export"])
    h1, h2 = DAY, DAY + timedelta(minutes=5)
    energy = {
        "sensor.import": [{"start": h1, "change": 0.02}, {"start": h2, "change": 0.01}],
        "sensor.solar": [{"start": h1, "change": 0.05}, {"start": h2, "change": None}],
        "sensor.export": [{"start": h1, "change": 0.03}, {"start": h2, "change": 0.0}],
    }

    # 0.04 kWh in 5 min is 480 W.
    assert consumption_w(energy, meters) == {h1: pytest.approx(480.0)}


def test_consumption_counts_a_meter_as_zero_before_its_first_statistic():
    meters = ConsumptionMeters(added=["sensor.import", "sensor.fee"])
    h1, h2, h3 = DAY, DAY + timedelta(minutes=5), DAY + timedelta(minutes=10)
    energy = {
        "sensor.import": [{"start": h, "change": 0.04} for h in (h1, h2, h3)],
        "sensor.fee": [{"start": h2, "change": 0.0}],
    }

    # Missing at h3 after its first statistic: still skipped.
    assert consumption_w(energy, meters) == {h1: pytest.approx(480.0), h2: pytest.approx(480.0)}


def test_mean_sum_adds_every_power_sensor():
    power = {"sensor.a": [{"start": DAY, "mean": 100.0}], "sensor.b": [{"start": DAY, "mean": 50.0}]}

    assert mean_sum(power) == {DAY: 150.0}


def _slot(day_offset, hour, minute, watts):
    """Six 5 min periods filling one 30 min slot at a flat `watts`."""
    start = DAY - timedelta(days=day_offset) + timedelta(hours=hour, minutes=minute)
    return {start + timedelta(minutes=5 * i): watts for i in range(6)}


def test_learned_profile_is_the_median_per_half_hour_minus_subtracted_devices():
    consumption = {}
    subtracted = {}
    for day, watts in enumerate([200, 250, 300, 2200]):  # one day with a one-off 2 kW load
        slot = _slot(day, 12, 30, watts + 400)
        consumption |= slot
        subtracted |= dict.fromkeys(slot, 400.0)  # a configured device running every day then

    profile = learned_base_profile(consumption, subtracted)

    assert len(profile) == 48
    assert profile[25] == 275
    # Slots without enough days fall back to the median of the learned slots, not to 0.
    assert profile[3] == 275


def test_a_slot_missing_a_period_that_day_is_left_out():
    consumption = _slot(0, 8, 0, 300) | _slot(1, 8, 0, 300) | _slot(2, 8, 0, 300) | _slot(3, 8, 0, 3000)
    del consumption[DAY - timedelta(days=3) + timedelta(hours=8, minutes=10)]

    assert learned_base_profile(consumption, {})[16] == 300


def test_learned_profile_is_none_without_enough_days():
    assert learned_base_profile(_slot(0, 8, 0, 300) | _slot(1, 8, 0, 300), {}) is None


def test_learned_profile_never_goes_negative():
    consumption = _slot(0, 0, 0, 100) | _slot(1, 0, 0, 100) | _slot(2, 0, 0, 100)

    assert learned_base_profile(consumption, dict.fromkeys(consumption, 500.0))[0] == 0


def test_base_load_phases_derive_their_length_from_the_profile_size():
    assert base_load_phases([100] * 48)[0] == {"minutes": 30, "power_w": 100}
    assert len(base_load_phases([100] * 48, days=2)) == 96


def test_base_load_item_repeats_the_profile_slot_by_slot():
    item = base_load_item(list(range(48)), DAY, days=2)
    segments = phase_segments(item)

    assert len(segments) == 96
    assert segments[49] == {
        "start": DAY + timedelta(hours=24, minutes=30),
        "end": DAY + timedelta(hours=25),
        "power": 1,
    }


def _learning_coordinator(hass, monkeypatch, energy, power, learning=True):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_FORECAST_ENTITY: "sensor.forecast",
            CONF_MAX_SIMULTANEOUS_POWER: 4000,
            CONF_BASE_LOAD_LEARNING: learning,
            CONF_BASE_LOAD_EXCLUDED: ["sensor.dryfix_power"],
        },
        options={CONF_DEVICES: [{CONF_NAME: "Lave-linge", CONF_POWER_SENSOR: "sensor.linge_power", CONF_PROGRAMS: []}]},
    )
    entry.add_to_hass(hass)
    coordinator = SolarPlannerSchedulerCoordinator(hass, entry)
    calls = []

    class _Manager:
        data = {"energy_sources": [{"type": "grid", "stat_energy_from": "sensor.import"}]}

    async def _manager(hass):
        return _Manager()

    async def _statistics(start, end, ids, units, types):
        calls.append(set(ids))
        return energy if "change" in types else power

    monkeypatch.setattr("custom_components.solar_planner_scheduler.coordinator.async_get_energy_manager", _manager)
    monkeypatch.setattr(coordinator, "_short_term_statistics", _statistics)
    return coordinator, calls


async def test_coordinator_learns_the_profile_once_a_day_subtracting_devices_and_exclusions(hass, monkeypatch):
    now = dt_util.now()
    day = dt_util.start_of_local_day(now)
    periods = [day - timedelta(days=d) + timedelta(hours=10, minutes=5 * i) for d in range(1, 4) for i in range(6)]
    energy = {"sensor.import": [{"start": p, "change": 0.075} for p in periods]}  # 900 W
    power = {"sensor.linge_power": [{"start": p, "mean": 500.0} for p in periods]}
    coordinator, calls = _learning_coordinator(hass, monkeypatch, energy, power)

    await coordinator._refresh_base_load(coordinator.entry.data, coordinator.entry.options, now)
    await coordinator._refresh_base_load(coordinator.entry.data, coordinator.entry.options, now)

    assert coordinator.base_load_profile()[20] == 400
    assert calls == [{"sensor.import"}, {"sensor.linge_power", "sensor.dryfix_power"}]


async def test_coordinator_uses_no_base_load_when_learning_is_off(hass, monkeypatch):
    coordinator, calls = _learning_coordinator(hass, monkeypatch, {}, {}, learning=False)

    await coordinator._refresh_base_load(coordinator.entry.data, coordinator.entry.options, dt_util.now())

    assert coordinator.base_load_profile() is None
    assert calls == []
