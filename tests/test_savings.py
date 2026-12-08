"""Tests for savings.py (pure math) and SolarSavingsSensor's Energy-dashboard and statistics wiring."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.solar_planner_scheduler import sensor as sensor_module
from custom_components.solar_planner_scheduler.const import (
    CONF_SAVINGS_ENABLED,
    CONF_SAVINGS_INVESTMENT,
    CONF_SAVINGS_START_DATE,
    DOMAIN,
)
from custom_components.solar_planner_scheduler.savings import (
    DayGains,
    Price,
    clear_sky_weight,
    daily_gains,
    energy_price_band,
    energy_sources,
    gain_totals,
    hourly_sum,
    payback,
    price_lookup,
)
from custom_components.solar_planner_scheduler.sensor import SolarSavingsSensor

_H0 = datetime(2026, 7, 29, 10, tzinfo=UTC)


def _hour(n: int) -> datetime:
    return _H0 + timedelta(hours=n)


def _flat(price: float):
    return lambda _t: price


# Shape of a real Energy dashboard config (unified grid format), taken from the live instance.
_PREFS = {
    "energy_sources": [
        {"type": "solar", "stat_energy_from": "sensor.solar_old"},
        {"type": "solar", "stat_energy_from": "sensor.solar_new"},
        {
            "type": "grid",
            "stat_energy_from": "sensor.grid_import",
            "stat_energy_to": "sensor.grid_export",
            "entity_energy_price": "sensor.import_price",
            "number_energy_price": None,
            "entity_energy_price_export": None,
            "number_energy_price_export": 0.09,
        },
    ]
}


# --- energy_sources() ---


def test_energy_sources_collects_every_solar_source_export_meter_and_prices():
    sources = energy_sources(_PREFS)
    assert sources.solar == ["sensor.solar_old", "sensor.solar_new"]
    assert sources.export == ["sensor.grid_export"]
    assert sources.compensation == ["sensor.grid_export_compensation"]
    assert sources.import_price == Price(entity="sensor.import_price")
    assert sources.energy_ids() == {"sensor.solar_old", "sensor.solar_new", "sensor.grid_export"}
    assert sources.price_entities() == {"sensor.import_price"}


def test_energy_sources_without_prefs_or_prices_is_empty():
    assert energy_sources(None).solar == []
    sources = energy_sources({"energy_sources": [{"type": "grid", "stat_energy_from": "sensor.grid_import"}]})
    assert sources.export == []
    assert sources.compensation == []
    assert sources.import_price is None


def test_energy_sources_prefers_a_configured_compensation_statistic():
    grid = {"type": "grid", "stat_energy_to": "sensor.grid_export", "stat_compensation": "sensor.export_income"}
    assert energy_sources({"energy_sources": [grid]}).compensation == ["sensor.export_income"]


# --- hourly_sum() / price_lookup() ---


def test_hourly_sum_adds_meters_per_hour_and_treats_none_as_zero():
    rows = {
        "a": [{"start": _hour(0), "change": 1.0}, {"start": _hour(1), "change": None}],
        "b": [{"start": _hour(0), "change": 2.0}],
        "ignored": [{"start": _hour(0), "change": 99.0}],
    }
    assert hourly_sum(rows, ["a", "b"]) == {_hour(0): 3.0, _hour(1): 0.0}


def test_price_lookup_uses_the_hourly_mean_and_carries_it_over_gaps():
    means = [{"start": _hour(1), "mean": 0.2}, {"start": _hour(5), "mean": 0.3}, {"start": _hour(6), "mean": None}]
    at = price_lookup(Price(entity="sensor.import_price"), means)
    # A price entity created after the installation: its first mean backfills earlier hours.
    assert at(_hour(0)) == 0.2
    assert at(_hour(1)) == 0.2
    assert at(_hour(3)) == 0.2
    assert at(_hour(6)) == 0.3


def test_price_lookup_fixed_number_and_missing_price():
    assert price_lookup(Price(number=0.15), [])(_hour(0)) == 0.15
    assert price_lookup(None, [])(_hour(0)) == 0.0
    assert price_lookup(Price(entity="sensor.import_price"), [])(_hour(0)) == 0.0


# --- daily_gains() ---


def test_daily_gains_values_self_consumption_at_import_price_and_takes_has_export_income():
    solar = {_hour(0): 2.0, _hour(1): 3.0}
    exported = {_hour(0): 0.5, _hour(1): 1.0}
    daily = daily_gains(solar, exported, _flat(0.2), {_hour(0): 0.05, _hour(1): 0.1})
    assert daily[_H0.date()].self_kwh == 3.5
    assert daily[_H0.date()].export_kwh == 1.5
    assert gain_totals(daily) == pytest.approx(((1.5 + 2.0) * 0.2, 0.15))


def test_daily_gains_never_counts_an_hour_negative():
    """Export exceeding solar within an hour (meter skew) must not subtract from savings."""
    daily = daily_gains({_hour(0): 1.0, _hour(1): 1.0}, {_hour(0): 2.0}, _flat(1.0), {})
    assert gain_totals(daily) == (1.0, 0.0)


def test_daily_gains_subtracts_export_that_earned_nothing_yet():
    """Export before HA's income statistic starts (no resale yet) still isn't self-consumed."""
    solar = {_hour(0): 2.0, _hour(1): 2.0}
    exported = {_hour(0): 1.0, _hour(1): 1.0}
    daily = daily_gains(solar, exported, _flat(0.2), {_hour(1): 0.1})
    assert gain_totals(daily) == ((1.0 + 1.0) * 0.2, 0.1)
    assert daily[_H0.date()].export_kwh == 2.0


def test_daily_gains_prices_each_hour_at_its_own_price():
    daily = daily_gains({_hour(0): 1.0, _hour(12): 1.0}, {}, lambda t: 0.3 if t == _hour(0) else 0.1, {})
    assert gain_totals(daily)[0] == 0.4


# --- clear_sky_weight() ---


def test_clear_sky_weight_follows_the_seasons_of_each_hemisphere():
    june, december = date(2026, 6, 21), date(2026, 12, 21)
    # Mid France: a clear June day brings about 4 times a December one.
    assert 3.0 < clear_sky_weight(june, 47.0) / clear_sky_weight(december, 47.0) < 5.0
    assert clear_sky_weight(december, -35.0) > clear_sky_weight(june, -35.0)
    # Polar night: no sun, no crash.
    assert clear_sky_weight(december, 80.0) == 0.0
    assert clear_sky_weight(june, 90.0) > 0.0


# --- payback() ---


def _daily(first: date, days: int, self_kwh: float, export_kwh: float = 0.0, sold: float = 0.0) -> dict:
    """Self-consumption valued at 1 €/kWh."""
    return {first + timedelta(days=i): DayGains(self_kwh, export_kwh, self_kwh, sold) for i in range(days)}


def test_payback_projects_linearly_from_the_daily_average():
    attrs = payback(_daily(date(2026, 7, 29), 10, 10.0), 1000.0, date(2026, 7, 29), date(2026, 8, 8))
    assert attrs["remaining"] == 900.0
    assert attrs["progress"] == 10.0
    # 10 €/day over 10 days, 900 € left: 90 more days.
    assert attrs["payback_date"] == "2026-11-06"
    assert attrs["days_of_data"] == 10
    assert attrs["estimate_reliable"] is False


def test_payback_is_reliable_only_after_a_full_year():
    attrs = payback(_daily(date(2026, 7, 29), 365, 1.0), 1000.0, date(2026, 7, 29), date(2027, 7, 29))
    assert attrs["estimate_reliable"] is True


def test_payback_without_gains_yet_has_no_date():
    attrs = payback({}, 1000.0, date(2026, 7, 29), date(2026, 7, 29))
    assert attrs["payback_date"] is None
    assert attrs["progress"] == 0.0
    assert attrs["days_of_data"] == 1


def test_payback_once_paid_off_clamps_and_dates_today():
    attrs = payback({date(2026, 8, 1): DayGains(saved=1200.0)}, 1000.0, date(2026, 7, 29), date(2036, 1, 1))
    assert attrs["remaining"] == 0.0
    assert attrs["progress"] == 100.0
    assert attrs["payback_date"] == "2036-01-01"


def test_payback_projects_export_since_installation_at_the_realized_export_price():
    # 10 kWh/day exported since installation, paid only the last 2 days at 0.5 €/kWh.
    daily = _daily(date(2026, 7, 29), 8, 10.0, 10.0)
    daily.update(_daily(date(2026, 8, 6), 2, 10.0, 10.0, 5.0))
    attrs = payback(daily, 1000.0, date(2026, 7, 29), date(2026, 8, 8))
    assert attrs["remaining"] == 890.0
    # 10 € saved + 10 kWh x 0.5 € sold per day: 60 more days.
    assert attrs["payback_date"] == "2026-10-07"


def test_payback_does_not_value_export_before_any_income():
    attrs = payback(_daily(date(2026, 7, 29), 10, 10.0, 10.0), 1000.0, date(2026, 7, 29), date(2026, 8, 8))
    assert attrs["payback_date"] == "2026-11-06"


def test_payback_values_self_consumption_at_the_recent_import_price():
    # 1 €/kWh the first 30 days, 2 €/kWh the last 30.
    daily = _daily(date(2026, 1, 1), 30, 10.0)
    daily.update({day: gains._replace(saved=20.0) for day, gains in _daily(date(2026, 1, 31), 30, 10.0).items()})
    attrs = payback(daily, 2100.0, date(2026, 1, 1), date(2026, 3, 2))
    assert attrs["remaining"] == 1200.0
    # 20 €/day, not the 15 €/day average.
    assert attrs["payback_date"] == "2026-05-01"


def test_payback_measures_its_rate_over_the_last_year_only():
    # 10 kWh/day the first year, 20 kWh/day the second: projected at 20 €/day, not 15.
    daily = _daily(date(2026, 1, 1), 365, 10.0)
    daily.update(_daily(date(2027, 1, 1), 365, 20.0))
    attrs = payback(daily, 12950.0, date(2026, 1, 1), date(2028, 1, 1))
    assert attrs["remaining"] == 2000.0
    assert attrs["payback_date"] == "2028-04-10"


def test_payback_scales_its_rate_by_the_expected_production_of_past_and_future_days():
    # Past days expected to produce twice as much as future ones: 10 €/day observed, 5 €/day ahead.
    today = date(2026, 8, 8)
    attrs = payback(
        _daily(date(2026, 7, 29), 10, 10.0),
        1000.0,
        date(2026, 7, 29),
        today,
        weight=lambda day: 2.0 if day < today else 1.0,
    )
    assert attrs["payback_date"] == "2027-02-04"


# --- SolarSavingsSensor ---


def _entry_data(**overrides) -> dict:
    return {
        CONF_SAVINGS_ENABLED: True,
        CONF_SAVINGS_START_DATE: "2026-07-29",
        CONF_SAVINGS_INVESTMENT: 10900,
        **overrides,
    }


async def _refreshed_sensor(
    hass, monkeypatch, data: dict, prefs: dict | None, stats: dict
) -> tuple[SolarSavingsSensor, list]:
    """Run async_refresh_savings() against canned Energy prefs and recorder rows (the real
    recorder's shape: `start` as a UTC timestamp float), returning the sensor and the
    statistics_during_period() calls made."""
    calls = []

    def fake_statistics_during_period(_hass, start, end, ids, period, units, types):
        calls.append((start, end, ids, period, units, types))
        return {statistic_id: rows for statistic_id, rows in stats.items() if statistic_id in ids}

    class _FakeRecorder:
        async def async_add_executor_job(self, func, *args):
            return func(*args)

    class _FakeEnergyManager:
        def __init__(self):
            self.data = prefs

    async def fake_energy_manager(_hass):
        return _FakeEnergyManager()

    monkeypatch.setattr(sensor_module, "statistics_during_period", fake_statistics_during_period)
    monkeypatch.setattr(sensor_module, "get_instance", lambda _hass: _FakeRecorder())
    monkeypatch.setattr(sensor_module, "async_get_energy_manager", fake_energy_manager)
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.add_to_hass(hass)
    sensor = SolarSavingsSensor(hass, entry)
    sensor.hass = hass
    sensor.entity_id = "sensor.solar_planner_scheduler_savings"
    await sensor.async_refresh_savings()
    return sensor, calls


async def test_savings_sensor_sums_self_consumption_and_resale_from_energy_prefs(hass, monkeypatch):
    stats = {
        "sensor.solar_old": [{"start": _hour(0).timestamp(), "change": 2.0}],
        "sensor.solar_new": [{"start": _hour(1).timestamp(), "change": 3.0}],
        "sensor.grid_export": [{"start": _hour(1).timestamp(), "change": 1.0}],
        "sensor.grid_export_compensation": [{"start": _hour(1).timestamp(), "change": 0.09}],
        "sensor.import_price": [{"start": _hour(0).timestamp(), "mean": 0.2}],
    }
    sensor, calls = await _refreshed_sensor(hass, monkeypatch, _entry_data(), _PREFS, stats)

    savings = (2.0 + 2.0) * 0.2
    resale = 1.0 * 0.09
    attrs = sensor.extra_state_attributes
    assert sensor.native_value == round(savings + resale, 2)
    assert attrs["self_consumption_savings"] == round(savings, 2)
    assert attrs["resale_revenue"] == round(resale, 2)
    assert attrs["investment"] == 10900.0
    energy_call, income_call, price_call = calls
    assert energy_call[0].date() == date(2026, 7, 29)
    assert energy_call[2:] == (
        {"sensor.solar_old", "sensor.solar_new", "sensor.grid_export"},
        "hour",
        {"energy": "kWh"},
        {"change"},
    )
    assert income_call[2:] == ({"sensor.grid_export_compensation"}, "hour", None, {"change"})
    assert price_call[2:] == ({"sensor.import_price"}, "hour", None, {"mean"})


async def test_savings_sensor_is_none_when_disabled_or_energy_dashboard_incomplete(hass, monkeypatch):
    no_price = {"energy_sources": [{"type": "solar", "stat_energy_from": "sensor.solar_new"}]}
    cases = [
        (_entry_data(**{CONF_SAVINGS_ENABLED: False}), _PREFS),
        (_entry_data(), None),
        (_entry_data(), no_price),
    ]
    for data, prefs in cases:
        sensor, calls = await _refreshed_sensor(hass, monkeypatch, data, prefs, {})
        assert sensor.native_value is None
        assert sensor.extra_state_attributes == {}
        assert calls == []


def test_energy_price_band_is_one_all_day_band_at_the_fixed_number():
    assert energy_price_band(Price(number=0.25), lambda _entity: None) == [{"start": "00:00", "price": 0.25}]


def test_energy_price_band_reads_the_price_entity():
    values = {"sensor.grid_price": 0.232}
    assert energy_price_band(Price(entity="sensor.grid_price"), values.get) == [{"start": "00:00", "price": 0.232}]


def test_energy_price_band_is_none_without_a_usable_price():
    assert energy_price_band(None, lambda _entity: 0.2) is None
    assert energy_price_band(Price(entity="sensor.grid_price"), lambda _entity: None) is None
