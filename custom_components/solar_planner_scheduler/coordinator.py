"""DataUpdateCoordinator — recomputes the best slot for each configured device on an interval."""

from __future__ import annotations

import logging
import math
import statistics
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from homeassistant.components.energy.data import async_get_manager as async_get_energy_manager
from homeassistant.components.recorder import get_instance as get_recorder_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify
from homeassistant.util.unit_conversion import EnergyConverter

from .base_load import (
    BASE_LOAD_HISTORY_DAYS,
    base_load_item,
    consumption_meters,
    consumption_w,
    learned_base_profile,
    mean_sum,
)
from .const import (
    CONF_AUTO_DAYS,
    CONF_BASE_LOAD_EXCLUDED,
    CONF_BASE_LOAD_LEARNING,
    CONF_DEVICES,
    CONF_DURATION_MIN,
    CONF_ENERGY_PRICE,
    CONF_FIXED_LOADS,
    CONF_IDLE_POWER_THRESHOLD,
    CONF_MAX_SIMULTANEOUS_POWER,
    CONF_MINUTES,
    CONF_NAME,
    CONF_PHASE_CALIBRATION_RUNS,
    CONF_POWER_PROFILE,
    CONF_POWER_SENSOR,
    CONF_POWER_W,
    CONF_PRICE_TRACKING_ENABLED,
    CONF_PROGRAMS,
    CONF_START_TIME,
    CONF_TARIFF_BANDS,
    DEFAULT_IDLE_POWER_THRESHOLD,
    DEFAULT_PHASE_CALIBRATION_RUNS,
    DEFAULT_UPDATE_INTERVAL_MINUTES,
    DOMAIN,
    NONE_PROGRAM,
    WEEKDAYS,
)
from .forecast_providers import (
    FORECAST_COMBINERS,
    _read_provider_points,
    resolve_forecast_sources,
)
from .savings import Price, energy_price_band, energy_sources
from .scheduling import (
    DRAG_SNAP_MS,
    Placement,
    aggregate_phase_history,
    average_forecast_points,
    coverage_percent,
    discover_power_levels,
    find_best_placement,
    instant_deficit_cost,
    instant_deficit_savings,
    interpolate,
    min_forecast_points,
    phase_segments,
    rescale_trace_to_energy,
    resegment_power_trace,
)
from .surplus import surplus_forecast

_LOGGER = logging.getLogger(__name__)

# Store schema, per device then per program (each program is independently schedulable; the
# device itself is only a mutual-exclusion group):
# {
#   "<device_name>": {
#     "<program_name>": {
#       "active": True,
#       "active_set_on": "2026-01-01",
#       "pending_forced_start": "2026-...",
#       "pending_power_detected_at": "2026-...",
#       "committed": {"start": "2026-...", "end": "2026-...", "coverage_pct": 95, "forced": False},
#     },
#   },
# }
#
# Kept in its own Store, not `self.data`: `self.data` is wiped on every coordinator recreation
# (HA restart, options change), which would drop the lock and selection. Writing here never
# reloads the entry, so picking a program or forcing a start doesn't flicker every entity.
STORAGE_VERSION = 1

# DataUpdateCoordinator's own async_request_refresh() default (10s, immediate=True) is tuned for
# coordinators guarding an expensive/rate-limited external call: ours only ever reads hass.states
# and a fast in-memory search (no network I/O), so a user action landing just inside that 10s
# window would otherwise wait for the trailing debounced call instead of getting a fresh result.
REQUEST_REFRESH_COOLDOWN_SECONDS = 1

# One failed_to_start unlock is normal (startup lag); this many in a row means it never started.
FAILED_TO_START_REPAIR_THRESHOLD = 3

# A slot is only judged "never started" this long after its start: the should_run automation needs
# time to switch on a device unpowered until then (0 W), else the slot slides away every cycle.
FAILED_TO_START_GRACE_MINUTES = 10

# How far today's search extends past midnight, e.g. to reach a cheap overnight tariff band.
NIGHT_EXTENSION_HOURS = 5

# How far from a program's planned start (before or after) a power reading is still trusted as
# belonging to that same run, for recalibrating the committed slot onto the real start time.
MANUAL_START_TOLERANCE_MINUTES = 30

# How many "known idle" standby readings to keep per device, taken right before a freshly
# searched slot is committed (the only moment a device is guaranteed not to be running yet) —
# a small count-based window, not a time-based one: these readings are already clean by
# construction, and far rarer than a per-cycle sample (roughly once per auto-day, not every
# DEFAULT_UPDATE_INTERVAL_MINUTES).
STANDBY_SAMPLE_COUNT = 10
# Below this many readings, the learned median isn't trusted yet (cold start after install/reset).
STANDBY_MIN_SAMPLES = 3
# Added above the learned median so normal standby noise doesn't sit right at the detection edge.
STANDBY_MARGIN_W = 5

# Energy meters on the power sensor's device skipped by name: they don't measure consumption.
ENERGY_SENSOR_EXCLUDED_KEYWORDS = ("returned", "today")

# Below this many samples, a run's trace is too short to trust for phase recalibration.
RUN_CALIBRATION_MIN_SAMPLES = 3
# A recalibrated phase is only written back if it differs from the declared one by more than this
# many minutes, or this fraction of the declared watts (floored, for low-power phases).
PHASE_CALIBRATION_MINUTES_TOLERANCE = 2
PHASE_CALIBRATION_WATTS_TOLERANCE_RATIO = 0.1
PHASE_CALIBRATION_WATTS_TOLERANCE_FLOOR_W = 20


STORE_GLOBAL_KEYS = ("forecast_source", "standby")


def _prune_removed_state(state: dict, devices: list[dict]) -> dict:
    """Drop stored state of devices/programs no longer configured, so re-adding one under the same
    name starts fresh instead of inheriting an old commitment or phase history."""
    programs = {d[CONF_NAME]: {p[CONF_NAME] for p in d.get(CONF_PROGRAMS, [])} for d in devices}
    pruned = {
        device_name: {name: s for name, s in device_state.items() if name in programs[device_name]}
        for device_name, device_state in state.items()
        if device_name not in STORE_GLOBAL_KEYS and device_name in programs
    }
    if "forecast_source" in state:
        pruned["forecast_source"] = state["forecast_source"]
    if "standby" in state:
        pruned["standby"] = {name: s for name, s in state["standby"].items() if name in programs}
    return pruned


def _migrate_legacy_state(raw: dict) -> dict:
    """Convert the legacy schema ({device: {selected, ...}}) to the current one
    ({device: {program: {active, ...}}}). A "selected" key marks a legacy entry; idempotent.
    """
    migrated: dict[str, dict] = {}
    for device_name, device_state in raw.items():
        if "selected" not in device_state:
            migrated[device_name] = device_state
            continue
        selected = device_state.get("selected", NONE_PROGRAM)
        migrated[device_name] = {}
        if selected != NONE_PROGRAM:
            program_state: dict = {"active": True}
            if "pending_forced_start" in device_state:
                program_state["pending_forced_start"] = device_state["pending_forced_start"]
            if "committed" in device_state:
                committed = {**device_state["committed"]}
                committed.pop("program", None)
                program_state["committed"] = committed
            migrated[device_name][selected] = program_state
    return migrated


# Per-device option keys from the pre-2026-08-31 scheduling mechanic (select.<device>_program +
# a single shared manual start); unread by any code since then, left behind in entry.options
# because no user action writes options outside an explicit config_flow submission.
LEGACY_DEVICE_OPTION_KEYS = ("accepted_date", "accepted_day", "manual", "manual_start", "selected_program")


def strip_legacy_device_options(devices: list[dict]) -> tuple[list[dict], bool]:
    """Drop LEGACY_DEVICE_OPTION_KEYS from each device dict. Returns (cleaned, changed) so the
    caller only writes entry.options back when something actually needed dropping."""
    changed = False
    cleaned = []
    for device in devices:
        if any(key in device for key in LEGACY_DEVICE_OPTION_KEYS):
            changed = True
            device = {k: v for k, v in device.items() if k not in LEGACY_DEVICE_OPTION_KEYS}
        cleaned.append(device)
    return cleaned, changed


# production_entity/consumption_entity (2026-09-10): moved from the integration's own config to the
# card's own YAML config, since coordinator.py never read either for scheduling, only sensor.py
# exposed them for the card to plot the actual/consumption curves: pure display, no reason to
# centralize them here once the "avoid redeclaring per card instance" tradeoff was reconsidered.
# subscription_price_monthly (2026-09-10): collected since the tariff feature shipped, never read
# by any code (scheduling ranks by €/kWh deficit cost, never touches a flat monthly fee); dropped
# outright, no replacement field anywhere, nothing in this project computes a real monthly bill.
# savings_*_entity: 0.7.0's savings meters, superseded by the Energy dashboard's configuration.
# savings_resale_start_date: superseded by HA's own export income statistic, which starts with the price.
LEGACY_ENTRY_DATA_KEYS = (
    "production_entity",
    "consumption_entity",
    "subscription_price_monthly",
    "savings_consumption_entity",
    "savings_import_entity",
    "savings_resale_start_date",
)


def strip_legacy_entry_data_keys(data: dict) -> tuple[dict, bool]:
    """Drop LEGACY_ENTRY_DATA_KEYS from entry.data. Returns (cleaned, changed) so the caller only
    writes entry.data back when something actually needed dropping."""
    if not any(key in data for key in LEGACY_ENTRY_DATA_KEYS):
        return data, False
    return {k: v for k, v in data.items() if k not in LEGACY_ENTRY_DATA_KEYS}, True


@dataclass
class DeviceSchedule:
    name: str
    start: datetime | None
    end: datetime | None
    coverage_pct: int | None
    forced: bool = False
    power_w: float | None = None
    profile: list | None = None
    estimated_cost: float | None = None
    estimated_savings: float | None = None


def compute_locked(schedule: DeviceSchedule, now: datetime) -> bool:
    """True if forced or the departure is imminent/under way. Stays true after the window elapses
    until the calendar day changes, so the entity keeps showing "what ran today".
    """
    if schedule.start is None or schedule.end is None:
        return False
    if schedule.forced:
        return True
    if now >= schedule.end:
        return now.date() == schedule.end.date()
    if now >= schedule.start:
        return True
    return schedule.start - now <= timedelta(minutes=DEFAULT_UPDATE_INTERVAL_MINUTES)


def _is_relevant_today(committed: dict | None, now: datetime) -> bool:
    """Whether a committed slot should still block a sibling program's search: started today, or
    still running (covers an overnight slot started yesterday, not just stale multi-day-old ones).
    """
    if committed is None:
        return False
    return committed["start"].date() == now.date() or now < committed["end"]


def _program_item(program: dict) -> tuple[dict, float]:
    """A program's scheduling item and its duration (declared, or the sum of its phases)."""
    profile = program[CONF_POWER_PROFILE]
    duration_min = program.get(CONF_DURATION_MIN)
    if duration_min is None:
        duration_min = sum(phase[CONF_MINUTES] for phase in profile)
    return {"profile": profile, "duration_min": duration_min}, duration_min


def _phases_differ_significantly(old_profile: list[dict], new_profile: list[dict]) -> bool:
    """Whether a recalibrated profile is worth rewriting into config — see
    PHASE_CALIBRATION_MINUTES_TOLERANCE/PHASE_CALIBRATION_WATTS_TOLERANCE_RATIO.
    """
    if len(old_profile) != len(new_profile):
        return True
    for old, new in zip(old_profile, new_profile):
        if abs(old[CONF_MINUTES] - new[CONF_MINUTES]) > PHASE_CALIBRATION_MINUTES_TOLERANCE:
            return True
        watts_tolerance = max(
            PHASE_CALIBRATION_WATTS_TOLERANCE_FLOOR_W, old[CONF_POWER_W] * PHASE_CALIBRATION_WATTS_TOLERANCE_RATIO
        )
        if abs(old[CONF_POWER_W] - new[CONF_POWER_W]) > watts_tolerance:
            return True
    return False


def _ceil_to_five_minutes(dt: datetime) -> datetime:
    """Round dt up to the next 5-minute clock mark (never into the past relative to dt)."""
    day_start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    minutes_since_midnight = (dt - day_start).total_seconds() / 60
    ceiled_minutes = math.ceil(minutes_since_midnight / 5) * 5
    return day_start + timedelta(minutes=ceiled_minutes)


def _day_buckets(now: datetime, day_offset: int) -> list[dict]:
    """5-minute-grid buckets: today (day_offset=0) from the next 5-min mark to 23:55 plus
    NIGHT_EXTENSION_HOURS into tomorrow morning (covers an overnight cheap-tariff window), or a
    future day (day_offset>=1) from midnight to 23:55 — aligned to the card's drag grid.
    """
    if day_offset == 0:
        start = _ceil_to_five_minutes(now)
        day_end = now.replace(hour=23, minute=55, second=0, microsecond=0) + timedelta(hours=NIGHT_EXTENSION_HOURS)
    else:
        day_start = (now + timedelta(days=day_offset)).replace(hour=0, minute=0, second=0, microsecond=0)
        start = day_start
        day_end = day_start.replace(hour=23, minute=55, second=0, microsecond=0)
    buckets = []
    bucket_time = start
    while bucket_time < day_end:
        buckets.append({"start": bucket_time})
        bucket_time += timedelta(milliseconds=DRAG_SNAP_MS)
    return buckets


def _fixed_load_windows(fixed_loads: list[dict], now: datetime) -> list[dict]:
    """One occurrence per fixed load, anchored on today."""
    windows = []
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for load in fixed_loads:
        # TimeSelector returns "HH:MM:SS"; seconds are ignored.
        hour, minute = (int(x) for x in load[CONF_START_TIME].split(":")[:2])
        start = day_start.replace(hour=hour, minute=minute)
        profile = load[CONF_POWER_PROFILE]
        end = start + timedelta(minutes=sum(p[CONF_MINUTES] for p in profile))
        windows.append({"name": load[CONF_NAME], "start": start, "end": end, "profile": profile})
    return windows


class SolarPlannerSchedulerCoordinator(DataUpdateCoordinator[dict[tuple[str, str], DeviceSchedule]]):
    """Polls the configured entities and recomputes each active program's best slot for today."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(minutes=DEFAULT_UPDATE_INTERVAL_MINUTES),
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=REQUEST_REFRESH_COOLDOWN_SECONDS, immediate=True
            ),
        )
        self.entry = entry
        self._store = Store(hass, STORAGE_VERSION, f"{DOMAIN}_{entry.entry_id}")
        self._state: dict[str, dict] = {}
        # Set by any per-program mutation made *inside* a _async_update_data() cycle
        # (_set_committed/_record_standby_sample/_note_failed_to_start/the dormant-deactivation
        # branch), flushed to the Store exactly once at the end of that cycle instead of once per
        # call: Store.async_save() always serializes the *entire* state dict regardless of how much
        # changed, and _schedule_devices() recomputes every active program on every cycle, so
        # without batching a single user action could trigger several redundant full-state disk
        # writes in a row. Actions outside a cycle (async_set_program_active and friends, called
        # directly by services before requesting a refresh) still save immediately: each is already
        # a single write on its own.
        self._store_dirty = False
        # Recomputed every _async_update_data() cycle, never persisted — same "always derived,
        # never stale-cached across restarts" choice as `results` itself.
        self._fixed_load_costs: dict[str, float] = {}
        self._fixed_load_savings: dict[str, float] = {}
        # Active forecast curve and every planned phase (programs + fixed loads) of the last cycle,
        # for the forecast surplus sensor.
        self._surplus_points: list[dict] = []
        self._surplus_segments: list[dict] = []
        # Learned background consumption (one W value per 30 min of the day), recomputed once a day.
        self._base_load_profile: list[float] | None = None
        self._base_load_day: date | None = None
        # Energy dashboard grid import price, read each cycle when CONF_ENERGY_PRICE is set.
        self._energy_import_price: Price | None = None
        # Today+tomorrow forecast curve, normalized regardless of provider, for the card's
        # confidence band. Initialized empty so theoretical_forecast_points() is safe to call
        # before the first successful _async_update_data().
        self._theoretical_points: list[dict] = []
        # Instantaneous Average/Min across every *configured* provider, recomputed every cycle
        # regardless of which one is actually selected in select.*_forecast_source — unlike
        # theoretical_forecast_points() above (display-only, never recorded), these back
        # AverageForecastPowerNowSensor/MinForecastPowerNowSensor so the recorder builds real,
        # comparable history for them, the same way it already does for a raw provider's own
        # "power now" sensor. None until 2+ providers are configured (see FORECAST_COMBINERS).
        self._average_power_now: float | None = None
        self._min_power_now: float | None = None

    def fixed_load_cost(self, name: str) -> float | None:
        """€ cost of a fixed load's daily window, or None if tariff tracking is off."""
        return self._fixed_load_costs.get(name)

    def fixed_load_savings(self, name: str) -> float | None:
        """€ saved by solar coverage of a fixed load's daily window, or None if tariff tracking is off."""
        return self._fixed_load_savings.get(name)

    def theoretical_forecast_points(self) -> list[dict]:
        """Today+tomorrow forecast curve (time/w/w10/w90), normalized regardless of provider."""
        return [
            {"time": pt["time"].isoformat(), "w": pt["w"], "w10": pt["w10"], "w90": pt["w90"]}
            for pt in self._theoretical_points
        ]

    def average_forecast_power_now(self) -> float | None:
        return self._average_power_now

    def min_forecast_power_now(self) -> float | None:
        return self._min_power_now

    def base_load_profile(self) -> list[float] | None:
        return self._base_load_profile

    async def _refresh_base_load(self, data: dict, options: dict, now: datetime) -> None:
        """Relearn the background consumption once a day; off or without usable data, none is used."""
        if not data.get(CONF_BASE_LOAD_LEARNING):
            self._base_load_profile = None
            self._base_load_day = None
            return
        if self._base_load_day == now.date():
            return
        self._base_load_day = now.date()
        meters = consumption_meters((await async_get_energy_manager(self.hass)).data)
        if not meters.added:
            self._base_load_profile = None
            return
        subtracted = {d[CONF_POWER_SENSOR] for d in options.get(CONF_DEVICES, []) if d.get(CONF_POWER_SENSOR)}
        subtracted |= set(data.get(CONF_BASE_LOAD_EXCLUDED) or [])
        end = dt_util.start_of_local_day(now)
        start = end - timedelta(days=BASE_LOAD_HISTORY_DAYS)
        energy = await self._short_term_statistics(start, end, meters.ids(), {"energy": "kWh"}, {"change"})
        power = await self._short_term_statistics(start, end, subtracted, {"power": "W"}, {"mean"})
        self._base_load_profile = learned_base_profile(consumption_w(energy, meters), mean_sum(power))

    async def _short_term_statistics(
        self, start: datetime, end: datetime, ids: set[str], units: dict, types: set[str]
    ) -> dict[str, list[dict]]:
        if not ids:
            return {}
        stats = await get_recorder_instance(self.hass).async_add_executor_job(
            statistics_during_period, self.hass, start, end, ids, "5minute", units, types
        )
        return {
            statistic_id: [{**row, "start": dt_util.as_local(dt_util.utc_from_timestamp(row["start"]))} for row in rows]
            for statistic_id, rows in stats.items()
        }

    def forecast_surplus(self, now: datetime) -> list[dict]:
        """Empty until the first cycle has a forecast: no curve means no meaningful surplus."""
        if not self._surplus_points:
            return []
        return surplus_forecast(self._surplus_points, self._surplus_segments, now)

    def active_forecast_source(self) -> str | None:
        """Provider chosen via select.<entry>_forecast_source, or None if never chosen — the
        caller then falls back to the first provider resolve_forecast_sources() finds. A global
        choice for the entry, not nested under a device/program, hence a top-level Store key."""
        return self._state.get("forecast_source")

    async def async_set_forecast_source(self, provider: str) -> None:
        """Stored in the coordinator's own Store, not entry.data: switching source must never
        trigger the full entry reload an options/data change causes (same reasoning already
        documented for switch.<device>_<program>_active)."""
        self._state["forecast_source"] = provider
        await self._store.async_save(self._state)
        await self.async_request_refresh()

    def diagnostics_snapshot(self) -> dict:
        """Everything diagnostics.py exposes: the persisted Store plus the last update's outcome."""
        return {
            "store": self._state,
            "base_load_profile": self._base_load_profile,
            "last_update_success": self.last_update_success,
            "last_exception": repr(self.last_exception) if self.last_exception else None,
        }

    async def async_load_state(self) -> None:
        """Load persisted per-device-per-program state. Call once before the first refresh."""
        raw = await self._store.async_load() or {}
        self._state = _prune_removed_state(_migrate_legacy_state(raw), self.entry.options.get(CONF_DEVICES, []))
        if self._state != raw:
            await self._store.async_save(self._state)

    def _program_state(self, device_name: str, program_name: str) -> dict:
        return self._state.get(device_name, {}).get(program_name, {})

    def is_program_active(self, device_name: str, program_name: str, program: dict) -> bool:
        """Stored activation, or True if never stored and auto_days is non-empty.

        A manual deactivation only holds for the day it was set: an auto_days program is meant to
        run every one of those days, so switching it off "just for today" must not silence its next
        actual auto_day. The stale-False reset only fires on that next auto_day itself, not on any
        day rollover: a program with auto_days=["fri"] turned off on Monday must stay off Tuesday
        through Thursday, reactivating only once Friday actually comes around.
        """
        state = self._program_state(device_name, program_name)
        stored = state.get("active")
        auto_days = program.get(CONF_AUTO_DAYS)
        if stored is None:
            return bool(auto_days)
        if (
            not stored
            and auto_days
            and WEEKDAYS[dt_util.now().weekday()] in auto_days
            and state.get("active_set_on") != dt_util.now().date().isoformat()
        ):
            return True
        return stored

    async def async_set_program_active(self, device_name: str, program_name: str, active: bool) -> None:
        state = {
            **self._program_state(device_name, program_name),
            "active": active,
            "active_set_on": dt_util.now().date().isoformat(),
        }
        if not active:
            state.pop("committed", None)
            state.pop("pending_forced_start", None)
        self._state.setdefault(device_name, {})[program_name] = state
        await self._store.async_save(self._state)
        await self.async_request_refresh()

    async def async_forget_program(self, device_name: str, program_name: str) -> None:
        """Drop this program's stored state entirely (called when it's removed from config)."""
        device_state = self._state.get(device_name)
        if device_state is None or program_name not in device_state:
            return
        del device_state[program_name]
        await self._store.async_save(self._state)

    async def async_set_forced_start(self, device_name: str, program_name: str, start: datetime) -> None:
        state = {**self._program_state(device_name, program_name), "pending_forced_start": start.isoformat()}
        self._state.setdefault(device_name, {})[program_name] = state
        await self._store.async_save(self._state)
        await self.async_request_refresh()

    async def async_clear_forced_start(self, device_name: str, program_name: str) -> None:
        state = {**self._program_state(device_name, program_name)}
        state.pop("pending_forced_start", None)
        state.pop("committed", None)
        self._state.setdefault(device_name, {})[program_name] = state
        await self._store.async_save(self._state)
        await self.async_request_refresh()

    def _pending_forced_start(self, device_name: str, program_name: str) -> datetime | None:
        raw = self._program_state(device_name, program_name).get("pending_forced_start")
        return dt_util.parse_datetime(raw) if raw else None

    def _get_committed(self, device_name: str, program_name: str) -> dict | None:
        raw = self._program_state(device_name, program_name).get("committed")
        if raw is None:
            return None
        start = dt_util.parse_datetime(raw["start"])
        end = dt_util.parse_datetime(raw["end"])
        if start is None or end is None:
            return None
        return {
            "start": start,
            "end": end,
            "coverage_pct": raw["coverage_pct"],
            "forced": raw.get("forced", False),
            "cost": raw.get("cost"),
            "savings": raw.get("savings"),
            "seen_running": raw.get("seen_running", False),
        }

    def program_started(self, device_name: str, program_name: str) -> bool | None:
        """Whether the committed slot's device was really seen running, None without a power sensor.

        Reads the per-minute detection too, so the answer doesn't wait for the next full cycle.
        """
        device = next((d for d in self.entry.options.get(CONF_DEVICES, []) if d[CONF_NAME] == device_name), None)
        if device is None or not device.get(CONF_POWER_SENSOR):
            return None
        state = self._program_state(device_name, program_name)
        committed = state.get("committed")
        if committed is None:
            return False
        return bool(committed.get("seen_running") or state.get("pending_power_detected_at"))

    async def _set_committed(
        self,
        device_name: str,
        program_name: str,
        start: datetime,
        end: datetime,
        coverage_pct: int | None,
        forced: bool,
        cost: float | None = None,
        savings: float | None = None,
        seen_running: bool = False,
    ) -> None:
        state = {**self._program_state(device_name, program_name)}
        state["committed"] = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "coverage_pct": coverage_pct,
            "forced": forced,
            "cost": cost,
            "savings": savings,
            "seen_running": seen_running,
        }
        state.pop("pending_forced_start", None)
        state.pop("pending_power_detected_at", None)
        state["run_trace"] = []
        state["phases_calibrated"] = False
        self._state.setdefault(device_name, {})[program_name] = state
        self._store_dirty = True

    async def _update_committed_metrics(
        self, device_name: str, program_name: str, coverage_pct: int | None, cost: float | None, savings: float | None
    ) -> None:
        """Refresh a reused/forced slot's displayed coverage/cost/savings in place, without
        touching start/end or any run-tracking state: the committed time stays authoritative
        (see `_reusable_committed()`), but a sibling device moving out of the way, or a forecast
        update, should still update what this slot's numbers show.
        """
        state = {**self._program_state(device_name, program_name)}
        state["committed"] = {**state["committed"], "coverage_pct": coverage_pct, "cost": cost, "savings": savings}
        self._state.setdefault(device_name, {})[program_name] = state
        self._store_dirty = True

    def _current_power(self, power_sensor: str | None) -> float | None:
        if not power_sensor:
            return None
        state = self.hass.states.get(power_sensor)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        try:
            return float(state.state)
        except ValueError:
            return None

    def _resolve_energy_sensor(self, power_sensor: str | None) -> str | None:
        """The single energy meter on power_sensor's device, or None if absent or ambiguous."""
        if not power_sensor:
            return None
        registry = er.async_get(self.hass)
        entry = registry.async_get(power_sensor)
        if entry is None or entry.device_id is None:
            return None
        candidates = [
            sibling.entity_id
            for sibling in er.async_entries_for_device(registry, entry.device_id)
            if sibling.domain == "sensor"
            and (sibling.device_class or sibling.original_device_class) == "energy"
            and (sibling.capabilities or {}).get("state_class") == "total_increasing"
            and not any(
                k in f"{sibling.entity_id} {sibling.original_name or ''}".lower()
                for k in ENERGY_SENSOR_EXCLUDED_KEYWORDS
            )
        ]
        return candidates[0] if len(candidates) == 1 else None

    def _current_energy_wh(self, energy_sensor: str | None) -> tuple[float, datetime] | None:
        if not energy_sensor:
            return None
        state = self.hass.states.get(energy_sensor)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        unit = state.attributes.get("unit_of_measurement")
        if unit not in EnergyConverter.VALID_UNITS:
            return None
        try:
            value = float(state.state)
        except ValueError:
            return None
        return EnergyConverter.convert(value, unit, UnitOfEnergy.WATT_HOUR), state.last_changed

    def _standby_samples(self, device_name: str) -> list[float]:
        return self._state.get("standby", {}).get(device_name, [])

    async def _record_standby_sample(self, device_name: str, power: float) -> None:
        """Append one "known idle" power reading, taken right before a freshly searched slot gets
        committed — the only moment a device is guaranteed not to be running yet, so a single
        reading there is already clean, unlike a per-cycle sample that would need to be filtered
        for the device sometimes actually running. Keeps only the last STANDBY_SAMPLE_COUNT
        readings; no time window needed since these are inherently rare and already trustworthy.
        """
        samples = [*self._standby_samples(device_name), power][-STANDBY_SAMPLE_COUNT:]
        self._state.setdefault("standby", {})[device_name] = samples
        self._store_dirty = True

    def _learned_standby(self, device_name: str) -> float | None:
        """Median of the last STANDBY_SAMPLE_COUNT known-idle readings, or None until
        STANDBY_MIN_SAMPLES have accumulated (cold start after install/reset)."""
        samples = self._standby_samples(device_name)
        if len(samples) < STANDBY_MIN_SAMPLES:
            return None
        return statistics.median(samples)

    def _idle_threshold_for(self, profile: list[dict], device_name: str) -> float:
        """max(configured floor, half the program's first phase power, learned standby + margin).

        The first two terms are the original profile-derived guess: a slow-starting program (low
        first phase) stays at the floor, a program that jumps straight to a peak gets a stricter
        threshold. The learned term (see _record_standby_sample/_learned_standby) overrides both
        once enough real readings of this device's own idle draw exist — a measured standby is a
        far more reliable signal than a guess derived from the declared profile, especially when
        that profile's first phase is itself low-power (e.g. a wash cycle's water fill).
        """
        floor = self.entry.data.get(CONF_IDLE_POWER_THRESHOLD, DEFAULT_IDLE_POWER_THRESHOLD)
        if profile:
            floor = max(floor, profile[0][CONF_POWER_W] * 0.5)
        learned = self._learned_standby(device_name)
        if learned is not None:
            floor = max(floor, learned + STANDBY_MARGIN_W)
        return floor

    def _failed_to_start(self, device: dict, committed: dict, now: datetime, idle_threshold: float) -> bool:
        """True only if power has never reached the idle threshold since this slot's committed start.

        Checking the instant reading alone breaks once the real appliance finishes its actual cycle
        faster than the configured power_profile: a later poll would see it back at idle and wrongly
        conclude it never ran. `committed["seen_running"]` (set by `_update_seen_running`) latches the
        first observed run so a later dip is never mistaken for a failed start.
        """
        if committed.get("seen_running"):
            return False
        if now - committed["start"] < timedelta(minutes=FAILED_TO_START_GRACE_MINUTES):
            return False
        power = self._current_power(device.get(CONF_POWER_SENSOR))
        if power is None:
            return False
        return power < idle_threshold

    async def _update_seen_running(
        self,
        device_name: str,
        program_name: str,
        device: dict,
        item: dict,
        duration_min: float,
        points: list[dict],
        base_load: float,
        committed: list[dict],
        idle_threshold: float,
        now: datetime,
    ) -> None:
        """Latch committed["seen_running"] the first time power reaches idle threshold, and
        recalibrate the committed start/end to that real detection time.

        A program started by hand rarely begins at the exact planned minute; a stale start/end
        otherwise keeps other auto-scheduled programs' power-budget checks blind to the real
        overlap, and the gantt keeps showing a time that never actually happened. Detection is
        trusted from MANUAL_START_TOLERANCE_MINUTES before the planned start onward, up to the
        planned end: earlier than that, a power reading is assumed unrelated to this program.

        `async_check_power_detection()`, a lighter per-minute pass, may have already recorded the
        precise minute a crossing happened in `pending_power_detected_at`; when present and still
        within the trusted window, it's used instead of this cycle's own `now`, for better than
        DEFAULT_UPDATE_INTERVAL_MINUTES precision without running the full cycle more often. Falls
        back to a live check at `now` otherwise (the very first cycle to see it, or a missed beat).

        Recalibrating sets forced=True for a genuinely early detection (more than
        DEFAULT_UPDATE_INTERVAL_MINUTES before the planned start) or once in progress (now >=
        start): in both cases "was this auto or manual" stops mattering, only "it's running, leave
        it alone" does. Within DEFAULT_UPDATE_INTERVAL_MINUTES right before the planned start,
        forced is left as it already was: the existing imminent-window logic in
        `_reusable_committed()` and `compute_locked()` already freezes the slot there regardless of
        forced, so marking it forced would change nothing but the stored value's honesty.
        """
        existing = self._program_state(device_name, program_name)
        committed_raw = existing.get("committed")
        if committed_raw is None or committed_raw.get("seen_running"):
            return
        start = dt_util.parse_datetime(committed_raw["start"])
        end = dt_util.parse_datetime(committed_raw["end"])
        if start is None or end is None:
            return
        window_start = start - timedelta(minutes=MANUAL_START_TOLERANCE_MINUTES)

        detected_raw = existing.get("pending_power_detected_at")
        detected_at = dt_util.parse_datetime(detected_raw) if detected_raw else None
        if detected_at is not None and window_start <= detected_at < end:
            effective_now = detected_at
        else:
            if not (window_start <= now < end):
                return
            power = self._current_power(device.get(CONF_POWER_SENSOR))
            if power is None or power < idle_threshold:
                return
            effective_now = now

        imminent_start = start - timedelta(minutes=DEFAULT_UPDATE_INTERVAL_MINUTES)
        forced = (
            True if effective_now < imminent_start or effective_now >= start else committed_raw.get("forced", False)
        )
        slot = self._compute_slot_from_start(item, duration_min, effective_now, points, base_load, committed)
        await self._set_committed(
            device_name,
            program_name,
            slot["start"],
            slot["end"],
            slot["coverage_pct"],
            forced,
            slot["cost"],
            slot["savings"],
            seen_running=True,
        )

    async def async_check_power_detection(self, now: datetime) -> None:
        """Lightweight per-minute pass: record the exact minute a program's power first crosses its
        idle threshold, without the full per-cycle work (search, tariffs, Repair tracking).

        Only ever writes one Store field, `pending_power_detected_at`, consumed by
        `_update_seen_running()` on the next normal coordinator cycle to do the actual
        recalibration — this keeps DEFAULT_UPDATE_INTERVAL_MINUTES free to control search/tariff/
        Repair cadence while still catching a real start within about a minute, not up to a full
        cycle late.
        """
        for device in self.entry.options.get(CONF_DEVICES, []):
            device_name = device[CONF_NAME]
            for program in device.get(CONF_PROGRAMS, []):
                program_name = program[CONF_NAME]
                if not self.is_program_active(device_name, program_name, program):
                    continue
                existing = self._program_state(device_name, program_name)
                committed_raw = existing.get("committed")
                if (
                    committed_raw is None
                    or committed_raw.get("seen_running")
                    or existing.get("pending_power_detected_at")
                ):
                    continue
                start = dt_util.parse_datetime(committed_raw["start"])
                end = dt_util.parse_datetime(committed_raw["end"])
                if start is None or end is None:
                    continue
                window_start = start - timedelta(minutes=MANUAL_START_TOLERANCE_MINUTES)
                if not (window_start <= now < end):
                    continue
                power = self._current_power(device.get(CONF_POWER_SENSOR))
                if power is None:
                    continue
                idle_threshold = self._idle_threshold_for(program.get(CONF_POWER_PROFILE, []), device_name)
                if power < idle_threshold:
                    continue
                self._state.setdefault(device_name, {})[program_name] = {
                    **existing,
                    "pending_power_detected_at": now.isoformat(),
                }
                await self._store.async_save(self._state)

    async def async_track_run_progress(self, now: datetime) -> None:
        """Per-minute pass: records power while a slot is in progress, recalibrates its phases
        the moment should_run flips back to False (now >= end)."""
        for device in self.entry.options.get(CONF_DEVICES, []):
            device_name = device[CONF_NAME]
            power_sensor = device.get(CONF_POWER_SENSOR)
            energy_sensor = self._resolve_energy_sensor(power_sensor)
            for program in device.get(CONF_PROGRAMS, []):
                program_name = program[CONF_NAME]
                if not self.is_program_active(device_name, program_name, program):
                    continue
                if program.get(CONF_PHASE_CALIBRATION_RUNS, DEFAULT_PHASE_CALIBRATION_RUNS) == 0:
                    continue
                state = self._program_state(device_name, program_name)
                committed_raw = state.get("committed")
                if committed_raw is None:
                    continue
                start = dt_util.parse_datetime(committed_raw["start"])
                end = dt_util.parse_datetime(committed_raw["end"])
                if start is None or end is None:
                    continue
                if start <= now < end:
                    power = self._current_power(power_sensor)
                    if power is None:
                        continue
                    sample = {"t": now.isoformat(), "w": power}
                    energy = self._current_energy_wh(energy_sensor)
                    if energy is not None:
                        sample["e"], sample["e_at"] = energy[0], energy[1].isoformat()
                    trace = [*state.get("run_trace", []), sample]
                    self._state.setdefault(device_name, {})[program_name] = {**state, "run_trace": trace}
                    await self._store.async_save(self._state)
                elif now >= end and not state.get("phases_calibrated"):
                    await self._finalize_run_calibration(device_name, program_name, program, state)

    async def _finalize_run_calibration(self, device_name: str, program_name: str, program: dict, state: dict) -> None:
        """Resegment this run, fold it into phase_history, write the aggregate back if it differs
        enough from config. Always marks phases_calibrated, even if too short/no trace to use."""
        reference_profile = program.get(CONF_POWER_PROFILE, [])
        trace_raw = state.get("run_trace", [])
        history = state.get("phase_history", [])
        if len(trace_raw) >= RUN_CALIBRATION_MIN_SAMPLES and reference_profile:
            trace = [(dt_util.parse_datetime(s["t"]), s["w"]) for s in trace_raw if dt_util.parse_datetime(s["t"])]
            marks: list[tuple[datetime, float]] = []
            for sample in trace_raw:
                at = dt_util.parse_datetime(sample["e_at"]) if "e" in sample else None
                if at is not None and (not marks or at != marks[-1][0]):
                    marks.append((at, sample["e"]))
            trace = rescale_trace_to_energy(trace, marks)
            # A single declared phase means the real shape isn't known yet (placeholder entry).
            levels = (
                discover_power_levels(trace)
                if len(reference_profile) <= 1
                else [phase[CONF_POWER_W] for phase in reference_profile]
            )
            run_profile = resegment_power_trace(trace, levels)
            if run_profile:
                max_runs = program.get(CONF_PHASE_CALIBRATION_RUNS, DEFAULT_PHASE_CALIBRATION_RUNS)
                history = [*history, run_profile][-max_runs:]
        self._state.setdefault(device_name, {})[program_name] = {
            **state,
            "phases_calibrated": True,
            "run_trace": [],
            "phase_history": history,
        }
        await self._store.async_save(self._state)
        aggregated = aggregate_phase_history(history)
        if aggregated and _phases_differ_significantly(reference_profile, aggregated):
            self._apply_phase_calibration(device_name, program_name, aggregated)

    def _apply_phase_calibration(self, device_name: str, program_name: str, new_profile: list[dict]) -> None:
        """Rewrites one program's power_profile/duration_min in entry.options.

        Deliberate exception to "the coordinator never writes to config" (reload-storm incident,
        see switch.<device>_<program>_active): a stale profile risks a real power-budget overlap,
        and this write is rare (once per completed run that differs).
        """
        devices = []
        for device in self.entry.options.get(CONF_DEVICES, []):
            device = dict(device)
            if device[CONF_NAME] == device_name:
                programs = []
                for program in device.get(CONF_PROGRAMS, []):
                    program = dict(program)
                    if program[CONF_NAME] == program_name:
                        program[CONF_POWER_PROFILE] = new_profile
                        program[CONF_DURATION_MIN] = sum(phase[CONF_MINUTES] for phase in new_profile)
                    programs.append(program)
                device[CONF_PROGRAMS] = programs
            devices.append(device)
        new_options = {**self.entry.options, CONF_DEVICES: devices}
        self.hass.config_entries.async_update_entry(self.entry, options=new_options)

    @staticmethod
    def _failed_to_start_issue_id(device_name: str, program_name: str) -> str:
        return f"failed_to_start_{slugify(f'{device_name} {program_name}')}"

    async def _note_failed_to_start(self, device_name: str, program_name: str, failed: bool) -> None:
        """Track consecutive failed_to_start unlocks and raise a Repair past the threshold; clears
        on any cycle that doesn't fail.
        """
        existing = self._program_state(device_name, program_name)
        streak = existing.get("failed_start_streak", 0)
        issue_id = self._failed_to_start_issue_id(device_name, program_name)
        if failed:
            streak += 1
            self._state.setdefault(device_name, {})[program_name] = {**existing, "failed_start_streak": streak}
            self._store_dirty = True
            if streak >= FAILED_TO_START_REPAIR_THRESHOLD:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="failed_to_start",
                    translation_placeholders={"device": device_name, "program": program_name},
                )
        elif streak:
            self._state.setdefault(device_name, {})[program_name] = {**existing, "failed_start_streak": 0}
            self._store_dirty = True
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def _reusable_committed(
        self,
        device_name: str,
        program_name: str,
        device: dict,
        duration_min: float,
        now: datetime,
        auto_days: list[str],
        idle_threshold: float = DEFAULT_IDLE_POWER_THRESHOLD,
    ) -> tuple[dict | None, bool, bool, bool, bool]:
        """Decide whether to reuse the already-committed slot instead of searching fresh.

        Returns (slot, forced, should_search, dormant, failed_to_start). should_search=True means
        run a fresh search; dormant=True means no schedule this cycle (not an auto_day);
        failed_to_start=True only for the "power sensor never showed it running" unlock, to track
        a repair-worthy streak.

        A changed duration forces should_search for a slot that hasn't fully elapsed yet — but
        never for one that already has (same-day or a dormant non-auto-day after rollover): a
        post-run phase calibration (_apply_phase_calibration) commonly rewrites duration_min right
        after a run finishes, and the run already happened, so there's nothing left to redo. A
        rolled-over day re-searches only if today is an auto_day, else goes dormant — but only
        once the slot has actually elapsed, so an overnight slot crossing midnight (see
        NIGHT_EXTENSION_HOURS) isn't cut off mid-run. Reusing an imminent/in-progress slot instead
        of re-searching every cycle avoids the "best start" sliding forward and never arriving.
        """
        committed = self._get_committed(device_name, program_name)
        if committed is None:
            return None, False, True, False, False
        locked_duration = (committed["end"] - committed["start"]).total_seconds() / 60
        duration_changed = abs(locked_duration - duration_min) > 0.01
        if now >= committed["start"]:
            if now < committed["end"]:
                # In progress — even overnight, this is never a day rollover.
                if not committed["forced"] and self._failed_to_start(device, committed, now, idle_threshold):
                    return None, False, True, False, True  # unlock: recompute instead of waiting forever
                if duration_changed:
                    return None, False, True, False, False  # the program's own definition changed — fresh choice
                return committed, committed["forced"], False, False, False
            if committed["start"].date() != now.date():
                if WEEKDAYS[now.weekday()] in auto_days:
                    return None, False, True, False, False  # an auto-day: keep the recurring schedule going
                return None, False, False, True, False  # not an auto-day: dormant until the selection changes
            # Elapsed but still the day it started: keep showing it until the calendar day rolls
            # over, even if a post-run calibration changed duration_min in the meantime.
            return committed, committed["forced"], False, False, False
        if duration_changed:
            return None, False, True, False, False  # the program's own definition changed — fresh choice
        if committed["forced"] or committed["start"] - now <= timedelta(minutes=DEFAULT_UPDATE_INTERVAL_MINUTES):
            return committed, committed["forced"], False, False, False
        return None, False, True, False, False

    async def _refresh_energy_price(self, data: dict) -> None:
        """Read the Energy dashboard grid import price, used by tariff_bands() with CONF_ENERGY_PRICE."""
        if data.get(CONF_PRICE_TRACKING_ENABLED) and data.get(CONF_ENERGY_PRICE):
            self._energy_import_price = energy_sources((await async_get_energy_manager(self.hass)).data).import_price

    def tariff_bands(self) -> list[dict]:
        """Tariff bands, or [] (neutral price) when tracking is disabled. With CONF_ENERGY_PRICE, one
        all-day band at the Energy dashboard import price; the configured bands when it has no value."""
        data = self.entry.data
        if not data.get(CONF_PRICE_TRACKING_ENABLED, False):
            return []
        if data.get(CONF_ENERGY_PRICE):
            band = energy_price_band(self._energy_import_price, self._entity_price)
            if band:
                return band
        return data.get(CONF_TARIFF_BANDS, [])

    def _entity_price(self, entity_id: str) -> float | None:
        """Current numeric state of a price entity; None for this integration's own price sensor,
        which would otherwise read itself when the Energy dashboard uses it as the import price."""
        own = er.async_get(self.hass).async_get_entity_id("sensor", DOMAIN, f"{self.entry.entry_id}_current_price")
        state = self.hass.states.get(entity_id)
        if entity_id == own or state is None:
            return None
        try:
            return float(state.state)
        except ValueError:
            return None

    def _find_slot_for_day(
        self,
        item: dict,
        duration_min: float,
        points: list[dict],
        base_load: float,
        committed: list[dict],
        max_power: float,
        day_offset: int,
        blocked: list[dict] | None = None,
    ) -> dict | None:
        buckets = _day_buckets(dt_util.now(), day_offset)
        if not buckets:
            return None
        placement: Placement | None = find_best_placement(
            buckets, item, max_power, points, base_load, committed, blocked or (), self.tariff_bands()
        )
        if placement is None:
            return None
        start = buckets[placement.index]["start"]
        end = start + timedelta(minutes=duration_min)
        item_segments = phase_segments({**item, "start": start, "end": end})
        other_segments = [seg for o in committed if o.get("start") and o.get("end") for seg in phase_segments(o)]
        savings = instant_deficit_savings(
            item_segments, other_segments, points, base_load, start, end, self.tariff_bands()
        )
        return {
            "start": start,
            "end": end,
            "coverage_pct": placement.coverage_pct,
            "cost": placement.cost,
            "savings": savings,
        }

    def _compute_slot_from_start(
        self,
        item: dict,
        duration_min: float,
        start: datetime,
        points: list[dict],
        base_load: float,
        committed: list[dict],
    ) -> dict:
        end = start + timedelta(minutes=duration_min)
        item_segments = phase_segments({**item, "start": start, "end": end})
        other_segments = [seg for o in committed if o.get("start") and o.get("end") for seg in phase_segments(o)]
        coverage_pct = coverage_percent(item_segments, other_segments, points, base_load, start, end)
        cost = instant_deficit_cost(item_segments, other_segments, points, base_load, start, end, self.tariff_bands())
        savings = instant_deficit_savings(
            item_segments, other_segments, points, base_load, start, end, self.tariff_bands()
        )
        return {"start": start, "end": end, "coverage_pct": coverage_pct, "cost": cost, "savings": savings}

    def _schedule_from_slot(self, name: str, slot: dict | None, item: dict | None, forced: bool) -> DeviceSchedule:
        if slot is None:
            return DeviceSchedule(name, None, None, None)
        price_tracking_enabled = self.entry.data.get(CONF_PRICE_TRACKING_ENABLED, False)
        return DeviceSchedule(
            name,
            slot["start"],
            slot["end"],
            slot["coverage_pct"],
            forced,
            power_w=item.get("power_w") if item else None,
            profile=item.get("profile") if item else None,
            estimated_cost=slot.get("cost") if price_tracking_enabled else None,
            estimated_savings=slot.get("savings") if price_tracking_enabled else None,
        )

    async def _resolve_active_points(self, data: dict, now: datetime) -> list[dict]:
        """Resolve the active forecast curve for this cycle, and refresh the always-on
        Average/Min comparison sensors regardless of which source is actually active.
        """
        resolved_sources = resolve_forecast_sources(data)
        active_source = self.active_forecast_source()
        average_available = len(resolved_sources) >= 2
        valid_sources = set(resolved_sources) | (set(FORECAST_COMBINERS) if average_available else set())
        if active_source not in valid_sources:
            active_source = next(iter(resolved_sources), None)
        # Fetched for every resolved provider regardless of which one is actually selected: cheap,
        # since a provider's points come from hass.states (already cached) or a config_entry-keyed
        # energy-platform hook, never a network call: and needed unconditionally for
        # average_forecast_power_now()/min_forecast_power_now() below, not just the combiner branch.
        provider_points = {p: await _read_provider_points(self.hass, resolved_sources, p) for p in resolved_sources}
        combiner = FORECAST_COMBINERS.get(active_source)
        if combiner:
            points = combiner(list(provider_points.values()))
        elif active_source:
            points = provider_points.get(active_source, [])
        else:
            points = []
        if points:
            # A transient empty result (e.g. a provider not up yet right after an HA restart, or a
            # momentary state hiccup) must not blank a chart that already had a real curve: keep
            # showing the last known-good one instead. Only ever empty on a genuinely fresh
            # coordinator (self._theoretical_points still at its __init__ default) or once nothing
            # is configured at all, both already correctly represented by an untouched [].
            self._theoretical_points = points

        if average_available:
            curves = list(provider_points.values())
            self._average_power_now = interpolate(average_forecast_points(curves), now)
            self._min_power_now = interpolate(min_forecast_points(curves), now)
        else:
            self._average_power_now = None
            self._min_power_now = None
        return points

    def _anchored_slots(self, options: dict, now: datetime) -> list[dict]:
        """Active programs' slots that won't move this cycle: a pending forced start, a forced
        slot, or one imminent or in progress (same reuse rules as _reusable_committed)."""
        anchored = []
        for device in options.get(CONF_DEVICES, []):
            device_name = device[CONF_NAME]
            for program in device.get(CONF_PROGRAMS, []):
                program_name = program[CONF_NAME]
                if not self.is_program_active(device_name, program_name, program):
                    continue
                item, duration_min = _program_item(program)
                start = self._pending_forced_start(device_name, program_name)
                if start is not None:
                    end = start + timedelta(minutes=duration_min)
                else:
                    existing = self._get_committed(device_name, program_name)
                    if existing is None or now >= existing["end"]:
                        continue
                    imminent = existing["start"] - now <= timedelta(minutes=DEFAULT_UPDATE_INTERVAL_MINUTES)
                    if not (existing["forced"] or imminent):
                        continue
                    start, end = existing["start"], existing["end"]
                anchored.append({**item, "start": start, "end": end, "key": (device_name, program_name)})
        return anchored

    async def _schedule_devices(
        self,
        options: dict,
        now: datetime,
        points: list[dict],
        base_load: float,
        max_power: float,
        fixed_loads: list[dict],
    ) -> tuple[dict[tuple[str, str], DeviceSchedule], list[dict]]:
        """Search or reuse a slot for every active (device, program), returning the display results
        plus the final `committed` list (fixed loads + every resolved slot) fixed-load cost
        computation needs to see the whole picture.
        """
        results: dict[tuple[str, str], DeviceSchedule] = {}
        # Slots that won't move this cycle are visible to every device from the start, not only
        # to devices later in config order; each program excludes its own entry (matched by "key").
        committed = list(fixed_loads) + self._anchored_slots(options, now)
        for device in options.get(CONF_DEVICES, []):
            device_name = device[CONF_NAME]
            programs = device.get(CONF_PROGRAMS, [])
            # Sibling programs' today-relevant slots, pre-seeded from the Store so an earlier-order
            # program still avoids a sibling committed in an earlier cycle, not just this pass.
            device_slots: dict[str, dict | None] = {}
            for p in programs:
                existing = self._get_committed(device_name, p[CONF_NAME])
                device_slots[p[CONF_NAME]] = existing if _is_relevant_today(existing, now) else None

            for program in programs:
                program_name = program[CONF_NAME]
                key = (device_name, program_name)
                if not self.is_program_active(device_name, program_name, program):
                    await self._note_failed_to_start(device_name, program_name, False)
                    device_slots[program_name] = None
                    results[key] = DeviceSchedule(device_name, None, None, None)
                    continue

                item, duration_min = _program_item(program)
                profile = item["profile"]
                idle_threshold = self._idle_threshold_for(profile, device_name)
                others = [c for c in committed if c.get("key") != key]
                blocked = [
                    {"start": slot["start"], "end": slot["end"]}
                    for name, slot in device_slots.items()
                    if name != program_name and slot is not None
                ]

                def _finalize(slot: dict | None) -> None:
                    device_slots[program_name] = slot
                    committed[:] = others
                    if slot is not None:
                        committed.append({**item, "start": slot["start"], "end": slot["end"], "key": key})

                pending_start = self._pending_forced_start(device_name, program_name)
                if pending_start is not None:
                    slot = self._compute_slot_from_start(item, duration_min, pending_start, points, base_load, others)
                    # If the device is already drawing power right now, it's already running (e.g.
                    # the user is forcing the time to match a start that already happened) — commit
                    # it as seen_running immediately, or the next cycle's still-live power reading
                    # would look like a fresh detection and recalibrate straight past this forced
                    # time, chasing "now" forever every time it gets forced again.
                    power = self._current_power(device.get(CONF_POWER_SENSOR))
                    already_running = power is not None and power >= idle_threshold
                    if power is not None and not already_running:
                        # Same standby-learning opportunity as the fresh-search branch below: a
                        # forced start is also a moment the device is confirmed idle just before
                        # running, which an on-demand program driven only by forced starts (never
                        # by an accepted auto-search proposal) would otherwise never get.
                        await self._record_standby_sample(device_name, power)
                    await self._set_committed(
                        device_name,
                        program_name,
                        slot["start"],
                        slot["end"],
                        slot["coverage_pct"],
                        True,
                        slot["cost"],
                        slot["savings"],
                        seen_running=already_running,
                    )
                    await self._note_failed_to_start(device_name, program_name, False)
                    _finalize(slot)
                    results[key] = self._schedule_from_slot(device_name, slot, item, True)
                    continue

                auto_days = program.get(CONF_AUTO_DAYS, [])
                await self._update_seen_running(
                    device_name,
                    program_name,
                    device,
                    item,
                    duration_min,
                    points,
                    base_load,
                    others,
                    idle_threshold,
                    now,
                )
                slot, forced, should_search, dormant, failed_to_start = self._reusable_committed(
                    device_name, program_name, device, duration_min, now, auto_days, idle_threshold
                )
                await self._note_failed_to_start(device_name, program_name, failed_to_start)
                if dormant:
                    _finalize(None)
                    results[key] = DeviceSchedule(device_name, None, None, None)
                    if not auto_days:
                        # An on-demand program's one-off run is over: nothing will ever reactivate
                        # it on its own (no auto_days to wait for), so leaving the switch "on"
                        # would just be a stale display, unlike a recurring auto_days program which
                        # must stay active to come back on its next auto_day. Also drop the elapsed
                        # `committed`/`pending_forced_start`: otherwise the next manual reactivation
                        # still sees this same stale slot, is judged dormant again next cycle, and
                        # gets its `active` forced back to False before a fresh search ever runs.
                        state = {**self._program_state(device_name, program_name)}
                        state.pop("committed", None)
                        state.pop("pending_forced_start", None)
                        state["active"] = False
                        state["active_set_on"] = now.date().isoformat()
                        self._state.setdefault(device_name, {})[program_name] = state
                        self._store_dirty = True
                    continue
                if should_search:
                    if points:
                        slot = self._find_slot_for_day(
                            item, duration_min, points, base_load, others, max_power, 0, blocked=blocked
                        )
                        forced = False
                        if slot is not None:
                            # A fresh search only runs when this program isn't already in progress
                            # (see _reusable_committed), so the device should be idle here — except
                            # the failed_to_start unlock, whose whole premise is "it never started",
                            # which could be wrong (e.g. it did start and the real time is being
                            # adjusted by hand). This live check guards against exactly that: only
                            # a reading that itself still looks idle is trusted as a standby sample.
                            power = self._current_power(device.get(CONF_POWER_SENSOR))
                            if power is not None and power < idle_threshold:
                                await self._record_standby_sample(device_name, power)
                            await self._set_committed(
                                device_name,
                                program_name,
                                slot["start"],
                                slot["end"],
                                slot["coverage_pct"],
                                False,
                                slot["cost"],
                                slot["savings"],
                            )
                    else:
                        # No forecast data yet (e.g. the forecast integration isn't up yet right
                        # after an HA restart): don't commit a guessed slot, but keep displaying
                        # whatever was already committed instead of blanking the card — should_search
                        # stays True next cycle regardless, and the Store itself is left untouched
                        # either way, so this only affects this cycle's display/blocked-list, never
                        # what gets searched or persisted.
                        slot = self._get_committed(device_name, program_name)
                        if slot is not None:
                            forced = slot["forced"]
                elif slot is not None and points:
                    # Reused (forced or imminent) slot: start/end stay authoritative, but its
                    # displayed metrics were frozen at commit time — refresh them so a sibling
                    # moving out of the way, or an updated forecast, is reflected without needing
                    # a manual re-force.
                    refreshed = self._compute_slot_from_start(
                        item, duration_min, slot["start"], points, base_load, others
                    )
                    if (
                        refreshed["coverage_pct"] != slot["coverage_pct"]
                        or refreshed["cost"] != slot["cost"]
                        or refreshed["savings"] != slot["savings"]
                    ):
                        await self._update_committed_metrics(
                            device_name,
                            program_name,
                            refreshed["coverage_pct"],
                            refreshed["cost"],
                            refreshed["savings"],
                        )
                        slot = {
                            **slot,
                            "coverage_pct": refreshed["coverage_pct"],
                            "cost": refreshed["cost"],
                            "savings": refreshed["savings"],
                        }

                _finalize(slot)
                results[key] = self._schedule_from_slot(device_name, slot, item, forced)

        return results, committed

    def _compute_fixed_load_costs(
        self, data: dict, fixed_loads: list[dict], committed: list[dict], points: list[dict], base_load: float
    ) -> None:
        """Fixed loads are never scheduled (their window is fixed), but still draw from the grid
        when solar can't cover them, same as a scheduled device. `committed` must already hold
        every other device/fixed-load's final window here, so "others" reflects the whole picture.
        """
        self._fixed_load_costs = {}
        self._fixed_load_savings = {}
        if not data.get(CONF_PRICE_TRACKING_ENABLED, False):
            return
        tariff_bands = self.tariff_bands()
        for load in fixed_loads:
            item_segments = phase_segments(load)
            other_segments = [
                seg for o in committed if o is not load and o.get("start") and o.get("end") for seg in phase_segments(o)
            ]
            self._fixed_load_costs[load["name"]] = instant_deficit_cost(
                item_segments, other_segments, points, base_load, load["start"], load["end"], tariff_bands
            )
            self._fixed_load_savings[load["name"]] = instant_deficit_savings(
                item_segments, other_segments, points, base_load, load["start"], load["end"], tariff_bands
            )

    async def _async_update_data(self) -> dict[tuple[str, str], DeviceSchedule]:
        data = self.entry.data
        options = self.entry.options
        now = dt_util.now()

        points = await self._resolve_active_points(data, now)
        # No live background-consumption estimate: only declared consumers are deducted.
        base_load = 0.0
        max_power = data.get(CONF_MAX_SIMULTANEOUS_POWER)
        fixed_loads = _fixed_load_windows(options.get(CONF_FIXED_LOADS, []), now)
        await self._refresh_base_load(data, options, now)
        await self._refresh_energy_price(data)
        # Seen by every program like a fixed load, but not listed or costed as one.
        planned_loads = list(fixed_loads)
        if self._base_load_profile:
            planned_loads.append(base_load_item(self._base_load_profile, dt_util.start_of_local_day(now)))

        results, committed = await self._schedule_devices(options, now, points, base_load, max_power, planned_loads)
        self._compute_fixed_load_costs(data, fixed_loads, committed, points, base_load)
        self._surplus_points = points
        self._surplus_segments = [
            seg for c in committed if c.get("start") and c.get("end") for seg in phase_segments(c)
        ]
        if self._store_dirty:
            await self._store.async_save(self._state)
            self._store_dirty = False
        return results
