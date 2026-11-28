"""Tests for base_load.py and the coordinator's learned background consumption."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.solar_planner_scheduler.base_load import (
    ConsumptionMeters,
    base_load_item,
    consumption_meters,
    hourly_consumption_w,
    hourly_mean_sum,
    learned_base_profile,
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


def test_hourly_consumption_skips_hours_a_meter_did_not_report():
    meters = ConsumptionMeters(added=["sensor.import", "sensor.solar"], removed=["sensor.export"])
    h1, h2 = DAY, DAY + timedelta(hours=1)
    energy = {
        "sensor.import": [{"start": h1, "change": 0.2}, {"start": h2, "change": 0.1}],
        "sensor.solar": [{"start": h1, "change": 0.5}, {"start": h2, "change": None}],
        "sensor.export": [{"start": h1, "change": 0.3}, {"start": h2, "change": 0.0}],
    }

    assert hourly_consumption_w(energy, meters) == {h1: pytest.approx(400.0)}


def test_hourly_mean_sum_adds_every_power_sensor():
    power = {"sensor.a": [{"start": DAY, "mean": 100.0}], "sensor.b": [{"start": DAY, "mean": 50.0}]}

    assert hourly_mean_sum(power) == {DAY: 150.0}


def test_learned_profile_is_the_median_per_hour_minus_subtracted_devices():
    consumption = {}
    subtracted = {}
    for day, watts in enumerate([200, 250, 300, 2200]):  # one day with a one-off 2 kW load
        hour = DAY - timedelta(days=day) + timedelta(hours=12)
        consumption[hour] = watts + 400
        subtracted[hour] = 400  # a configured device running every day at noon

    profile = learned_base_profile(consumption, subtracted)

    assert profile[12] == 275
    # Hours without enough days fall back to the median of the learned hours, not to 0.
    assert profile[3] == 275


def test_learned_profile_is_none_without_enough_days():
    assert learned_base_profile({DAY: 300.0, DAY + timedelta(days=1): 300.0}, {}) is None


def test_learned_profile_never_goes_negative():
    hours = {DAY - timedelta(days=d): 100.0 for d in range(3)}

    assert learned_base_profile(hours, dict.fromkeys(hours, 500.0))[0] == 0


def test_base_load_item_repeats_the_profile_hour_by_hour():
    item = base_load_item(list(range(24)), DAY, days=2)
    segments = phase_segments(item)

    assert len(segments) == 48
    assert segments[25] == {"start": DAY + timedelta(hours=25), "end": DAY + timedelta(hours=26), "power": 1}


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
    monkeypatch.setattr(coordinator, "_hourly_statistics", _statistics)
    return coordinator, calls


async def test_coordinator_learns_the_profile_once_a_day_subtracting_devices_and_exclusions(hass, monkeypatch):
    now = dt_util.now()
    hours = [dt_util.start_of_local_day(now) - timedelta(days=d) + timedelta(hours=10) for d in range(1, 4)]
    energy = {"sensor.import": [{"start": h, "change": 0.9} for h in hours]}
    power = {"sensor.linge_power": [{"start": h, "mean": 500.0} for h in hours]}
    coordinator, calls = _learning_coordinator(hass, monkeypatch, energy, power)

    await coordinator._refresh_base_load(coordinator.entry.data, coordinator.entry.options, now)
    await coordinator._refresh_base_load(coordinator.entry.data, coordinator.entry.options, now)

    assert coordinator.base_load_profile()[10] == 400
    assert calls == [{"sensor.import"}, {"sensor.linge_power", "sensor.dryfix_power"}]


async def test_coordinator_uses_no_base_load_when_learning_is_off(hass, monkeypatch):
    coordinator, calls = _learning_coordinator(hass, monkeypatch, {}, {}, learning=False)

    await coordinator._refresh_base_load(coordinator.entry.data, coordinator.entry.options, dt_util.now())

    assert coordinator.base_load_profile() is None
    assert calls == []
