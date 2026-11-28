"""Config flow for Solar Planner Scheduler.

Base settings (forecast/production/etc entities) are set once at initial setup; devices and fixed
loads are managed afterwards through the options flow so they can be added/removed without
recreating the whole config entry.
"""

from __future__ import annotations

import re
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_AUTO_DAYS,
    CONF_BASE_LOAD_EXCLUDED,
    CONF_BASE_LOAD_LEARNING,
    CONF_DEVICES,
    CONF_FIXED_LOADS,
    CONF_FORECAST_PROVIDERS_ENABLED,
    CONF_MAX_SIMULTANEOUS_POWER,
    CONF_MINUTES,
    CONF_NAME,
    CONF_PHASE_CALIBRATION_RUNS,
    CONF_POWER_PROFILE,
    CONF_POWER_SENSOR,
    CONF_POWER_W,
    CONF_PRICE_TRACKING_ENABLED,
    CONF_PROGRAMS,
    CONF_SAVINGS_ENABLED,
    CONF_SAVINGS_INVESTMENT,
    CONF_SAVINGS_RESALE_START_DATE,
    CONF_SAVINGS_START_DATE,
    CONF_START_TIME,
    CONF_TARIFF_BANDS,
    DEFAULT_MAX_SIMULTANEOUS_POWER,
    DEFAULT_PHASE_CALIBRATION_RUNS,
    DOMAIN,
    FORECAST_PROVIDER_CONFIG_ENTRY_FIELDS,
    FORECAST_PROVIDER_DOMAINS,
    FORECAST_PROVIDER_LABELS,
    WEEKDAYS,
)


def _resolve_provider_selection(hass, user_input: dict[str, Any]) -> None:
    """Mutate user_input in place: replace the UI-only multi-select of provider keys with the
    concrete config_entry_id fields resolve_forecast_sources() actually reads, looking up "the"
    config entry for each ticked provider's real HA domain (there is realistically only ever one).
    Always sets all three fields (to an id or to None), so un-ticking a previously-enabled
    provider explicitly clears it instead of leaving a stale value behind after the dict merge in
    async_step_edit_base().
    """
    enabled = set(user_input.pop(CONF_FORECAST_PROVIDERS_ENABLED, []))
    for provider, field in FORECAST_PROVIDER_CONFIG_ENTRY_FIELDS.items():
        entry_id = None
        if provider in enabled:
            entries = hass.config_entries.async_entries(FORECAST_PROVIDER_DOMAINS[provider])
            entry_id = entries[0].entry_id if entries else None
        user_input[field] = entry_id


def _base_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    # suggested_value, not default=: a plain default="" fails the selector's own validation
    # (neither a valid entity ID nor UUID) whenever the field is left blank.
    defaults = defaults or {}
    # A single multi-select of provider keys, not a config_entry/entity picker per provider: the
    # user just ticks which of Solcast/Helios Forecast/Forecast.Solar to use.
    # _resolve_provider_selection() (called from async_step_user/async_step_edit_base) translates
    # this into the concrete per-provider fields once, at submission time, rather than
    # resolve_forecast_sources() re-looking up "the" config entry for a domain on every
    # coordinator read — this field itself is never stored, so its prefill here is derived back
    # from whichever of those concrete fields are currently set.
    forecast_providers = selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[{"value": key, "label": label} for key, label in FORECAST_PROVIDER_LABELS.items()],
            multiple=True,
        )
    )
    enabled_providers = [p for p, field in FORECAST_PROVIDER_CONFIG_ENTRY_FIELDS.items() if defaults.get(field)]
    return vol.Schema(
        {
            vol.Optional(
                CONF_FORECAST_PROVIDERS_ENABLED,
                description={"suggested_value": enabled_providers or None},
            ): forecast_providers,
            vol.Required(
                CONF_MAX_SIMULTANEOUS_POWER,
                default=defaults.get(CONF_MAX_SIMULTANEOUS_POWER, DEFAULT_MAX_SIMULTANEOUS_POWER),
            ): vol.Coerce(int),
            vol.Optional(CONF_BASE_LOAD_LEARNING, default=defaults.get(CONF_BASE_LOAD_LEARNING, False)): bool,
            vol.Optional(
                CONF_BASE_LOAD_EXCLUDED,
                description={"suggested_value": defaults.get(CONF_BASE_LOAD_EXCLUDED) or None},
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="power", multiple=True)
            ),
        }
    )


def _device_schema() -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_NAME): str,
            vol.Optional(CONF_POWER_SENSOR): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="power")
            ),
        }
    )


def _edit_device_schema(device: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Optional(
                CONF_POWER_SENSOR, description={"suggested_value": device.get(CONF_POWER_SENSOR)}
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class="power")),
        }
    )


_PHASE_LINE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(min|h)\s*@\s*(\d+(?:\.\d+)?)\s*w\s*$", re.IGNORECASE)


class _PhaseParseError(Exception):
    """A line in the phases text field doesn't match `<duration>min@<watts>W` or `<duration>h@<watts>W`."""

    def __init__(self, error_key: str) -> None:
        self.error_key = error_key
        super().__init__(error_key)


def _parse_phases(text: str) -> list[dict[str, Any]]:
    phases: list[dict[str, Any]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _PHASE_LINE_RE.match(line)
        if match is None:
            raise _PhaseParseError("invalid_phase_line")
        amount, unit, power_w = match.groups()
        minutes = float(amount) * 60 if unit.lower() == "h" else float(amount)
        phases.append({CONF_MINUTES: round(minutes), CONF_POWER_W: float(power_w)})
    if not phases:
        raise _PhaseParseError("empty_phases")
    return phases


def _phases_to_text(phases: list[dict[str, Any]]) -> str:
    return "\n".join(f"{p[CONF_MINUTES]}min@{p[CONF_POWER_W]:g}W" for p in phases)


def _program_phases_schema(
    default_text: str = "",
    default_days: list[str] | None = None,
    default_calibration_runs: int = DEFAULT_PHASE_CALIBRATION_RUNS,
) -> vol.Schema:
    # Unchecked by default means on-demand (runs when picked), not "never runs".
    return vol.Schema(
        {
            vol.Required("phases", default=default_text): selector.TextSelector(
                selector.TextSelectorConfig(multiline=True)
            ),
            vol.Optional(CONF_AUTO_DAYS, default=default_days or []): selector.SelectSelector(
                selector.SelectSelectorConfig(options=WEEKDAYS, multiple=True, mode=selector.SelectSelectorMode.LIST)
            ),
            vol.Optional(CONF_PHASE_CALIBRATION_RUNS, default=default_calibration_runs): vol.All(
                vol.Coerce(int), vol.Range(min=0)
            ),
        }
    )


_TARIFF_LINE_RE = re.compile(r"^\s*([01]\d|2[0-3]):([0-5]\d)\s*@\s*(\d+(?:\.\d+)?)\s*$")


class _TariffParseError(Exception):
    """A line in the tariff bands text field doesn't match `<HH:MM>@<price>`."""

    def __init__(self, error_key: str) -> None:
        self.error_key = error_key
        super().__init__(error_key)


def _parse_tariff_bands(text: str) -> list[dict[str, Any]]:
    bands: list[dict[str, Any]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _TARIFF_LINE_RE.match(line)
        if match is None:
            raise _TariffParseError("invalid_tariff_line")
        hour, minute, price = match.groups()
        bands.append({"start": f"{hour}:{minute}", "price": float(price)})
    if not bands:
        raise _TariffParseError("empty_tariff_bands")
    return sorted(bands, key=lambda b: b["start"])


def _tariff_bands_to_text(bands: list[dict[str, Any]]) -> str:
    return "\n".join(f"{b['start']}@{b['price']:g}" for b in bands)


def _tariff_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    defaults = defaults or {}
    return vol.Schema(
        {
            vol.Required(
                CONF_PRICE_TRACKING_ENABLED, default=defaults.get(CONF_PRICE_TRACKING_ENABLED, False)
            ): selector.BooleanSelector(),
            vol.Required(
                "tariff_bands_text", default=defaults.get("tariff_bands_text", "00:00@0.22")
            ): selector.TextSelector(selector.TextSelectorConfig(multiline=True)),
        }
    )


def _savings_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    defaults = defaults or {}

    # suggested_value, not default: an omitted optional field must stay absent, not become "".
    def _suggested(key: str) -> dict[str, Any]:
        return {"suggested_value": defaults[key]} if defaults.get(key) is not None else {}

    return vol.Schema(
        {
            vol.Required(
                CONF_SAVINGS_ENABLED, default=defaults.get(CONF_SAVINGS_ENABLED, False)
            ): selector.BooleanSelector(),
            vol.Optional(
                CONF_SAVINGS_START_DATE, description=_suggested(CONF_SAVINGS_START_DATE)
            ): selector.DateSelector(),
            vol.Optional(
                CONF_SAVINGS_INVESTMENT, description=_suggested(CONF_SAVINGS_INVESTMENT)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(min=0, step=0.01, mode=selector.NumberSelectorMode.BOX)
            ),
            vol.Optional(
                CONF_SAVINGS_RESALE_START_DATE, description=_suggested(CONF_SAVINGS_RESALE_START_DATE)
            ): selector.DateSelector(),
        }
    )


def _fixed_load_meta_schema() -> vol.Schema:
    return vol.Schema({vol.Required(CONF_NAME): str})


_FIXED_LOAD_LINE_RE = re.compile(r"^\s*([01]\d|2[0-3]):([0-5]\d)\s*@\s*(\d+(?:\.\d+)?)\s*w\s*$", re.IGNORECASE)


class _FixedLoadParseError(Exception):
    """A line in the fixed load schedule text field doesn't match `<HH:MM>@<watts>W`."""

    def __init__(self, error_key: str) -> None:
        self.error_key = error_key
        super().__init__(error_key)


def _parse_fixed_load_schedule(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Parse `HH:MM@WATTSW` breakpoints into a (start_time, power_profile) pair.

    Each breakpoint's power holds until the next one; the first breakpoint becomes the fixed
    load's start_time, so it must have power > 0. The last breakpoint either closes the day at
    midnight (power > 0: one more phase runs until 24:00) or simply ends the schedule there
    (power == 0: it's a pure end marker, not stored as its own phase). A breakpoint in between can
    be 0W too, to model a gap in an otherwise-active day.
    """
    breakpoints: list[tuple[int, float]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _FIXED_LOAD_LINE_RE.match(line)
        if match is None:
            raise _FixedLoadParseError("invalid_fixed_load_line")
        hour, minute, power_w = match.groups()
        breakpoints.append((int(hour) * 60 + int(minute), float(power_w)))
    if not breakpoints:
        raise _FixedLoadParseError("empty_fixed_load_schedule")
    breakpoints.sort(key=lambda b: b[0])
    if any(a[0] == b[0] for a, b in zip(breakpoints, breakpoints[1:])):
        raise _FixedLoadParseError("duplicate_fixed_load_time")
    if breakpoints[0][1] <= 0:
        raise _FixedLoadParseError("fixed_load_must_start_with_power")
    phases = [
        {CONF_MINUTES: next_min - start_min, CONF_POWER_W: power_w}
        for (start_min, power_w), (next_min, _) in zip(breakpoints, breakpoints[1:])
    ]
    last_min, last_power = breakpoints[-1]
    if last_power > 0:
        phases.append({CONF_MINUTES: 1440 - last_min, CONF_POWER_W: last_power})
    start_hour, start_minute = divmod(breakpoints[0][0], 60)
    return f"{start_hour:02d}:{start_minute:02d}", phases


def _fixed_load_schedule_to_text(start_time: str, phases: list[dict[str, Any]]) -> str:
    hour, minute = (int(x) for x in start_time.split(":")[:2])
    t = hour * 60 + minute
    lines = []
    for phase in phases:
        h, m = divmod(t % 1440, 60)
        lines.append(f"{h:02d}:{m:02d}@{phase[CONF_POWER_W]:g}W")
        t += phase[CONF_MINUTES]
    if t % 1440 != 0:
        h, m = divmod(t % 1440, 60)
        lines.append(f"{h:02d}:{m:02d}@0W")
    return "\n".join(lines)


def _fixed_load_schedule_schema(default_text: str = "") -> vol.Schema:
    return vol.Schema(
        {
            vol.Required("schedule", default=default_text): selector.TextSelector(
                selector.TextSelectorConfig(multiline=True)
            ),
        }
    )


class SolarPlannerSchedulerConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Initial setup — base entities only."""

    VERSION = 4

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            _resolve_provider_selection(self.hass, user_input)
            return self.async_create_entry(
                title="Solar Planner Scheduler",
                data=dict(user_input),
                options={CONF_DEVICES: [], CONF_FIXED_LOADS: []},
            )
        return self.async_show_form(step_id="user", data_schema=_base_schema())

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> SolarPlannerSchedulerOptionsFlow:
        return SolarPlannerSchedulerOptionsFlow(config_entry)


class SolarPlannerSchedulerOptionsFlow(config_entries.OptionsFlow):
    """Add/remove devices and fixed loads, or edit the base entities.

    Each action persists its change immediately and returns to the menu (`_finish_step`), so
    several actions can be done in the same "Configure" session instead of reopening it each time.
    """

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._devices: list[dict[str, Any]] = list(config_entry.options.get(CONF_DEVICES, []))
        self._fixed_loads: list[dict[str, Any]] = list(config_entry.options.get(CONF_FIXED_LOADS, []))

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        return self.async_show_menu(
            step_id="init",
            menu_options=["edit_base", "edit_tariff", "edit_savings", "devices_menu", "fixed_loads_menu"],
        )

    async def async_step_devices_menu(self, user_input: dict[str, Any] | None = None):
        return self.async_show_menu(
            step_id="devices_menu", menu_options=["add_device", "manage_device", "reorder_devices", "remove_device"]
        )

    async def async_step_fixed_loads_menu(self, user_input: dict[str, Any] | None = None):
        return self.async_show_menu(
            step_id="fixed_loads_menu", menu_options=["add_fixed_load", "edit_fixed_load", "remove_fixed_load"]
        )

    async def async_step_edit_base(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            _resolve_provider_selection(self.hass, user_input)
            # Merged, not replaced: entry.data also holds the tariff fields from async_step_edit_tariff,
            # which aren't part of this form and would otherwise be silently wiped on every base
            # settings resubmission.
            # A cleared multi-select is omitted from user_input: the merge would keep the old list.
            user_input.setdefault(CONF_BASE_LOAD_EXCLUDED, [])
            new_data = {**self.config_entry.data, **user_input}
            self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)
            return await self.async_step_init()
        return self.async_show_form(step_id="edit_base", data_schema=_base_schema(self.config_entry.data))

    async def async_step_edit_tariff(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            try:
                tariff_bands = _parse_tariff_bands(user_input["tariff_bands_text"])
            except _TariffParseError as err:
                return self.async_show_form(
                    step_id="edit_tariff",
                    data_schema=_tariff_schema(user_input),
                    errors={"tariff_bands_text": err.error_key},
                )
            new_data = {
                **self.config_entry.data,
                CONF_PRICE_TRACKING_ENABLED: user_input[CONF_PRICE_TRACKING_ENABLED],
                CONF_TARIFF_BANDS: tariff_bands,
            }
            self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)
            return await self.async_step_init()
        current = self.config_entry.data
        defaults = {
            **current,
            "tariff_bands_text": _tariff_bands_to_text(
                current.get(CONF_TARIFF_BANDS) or [{"start": "00:00", "price": 0.22}]
            ),
        }
        return self.async_show_form(step_id="edit_tariff", data_schema=_tariff_schema(defaults))

    async def async_step_edit_savings(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            required = (CONF_SAVINGS_START_DATE, CONF_SAVINGS_INVESTMENT)
            if user_input[CONF_SAVINGS_ENABLED]:
                missing = {key: "required_for_savings" for key in required if user_input.get(key) in (None, "")}
                if missing:
                    return self.async_show_form(
                        step_id="edit_savings", data_schema=_savings_schema(user_input), errors=missing
                    )
            # Every savings key is rewritten, so a cleared optional field really goes away.
            new_data = {**self.config_entry.data}
            for key in (CONF_SAVINGS_ENABLED, *required, CONF_SAVINGS_RESALE_START_DATE):
                new_data.pop(key, None)
            new_data.update({key: value for key, value in user_input.items() if value not in (None, "")})
            self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)
            return await self.async_step_init()
        return self.async_show_form(step_id="edit_savings", data_schema=_savings_schema(self.config_entry.data))

    async def async_step_add_device(self, user_input: dict[str, Any] | None = None):
        # Starts with no programs; add one via "Add a program".
        if user_input is not None:
            if user_input[CONF_NAME] in [d[CONF_NAME] for d in self._devices]:
                return self.async_show_form(
                    step_id="add_device", data_schema=_device_schema(), errors={CONF_NAME: "duplicate_device"}
                )
            self._devices.append(
                {
                    CONF_NAME: user_input[CONF_NAME],
                    CONF_POWER_SENSOR: user_input.get(CONF_POWER_SENSOR, ""),
                    CONF_PROGRAMS: [],
                }
            )
            return await self._finish_step("devices_menu")
        return self.async_show_form(step_id="add_device", data_schema=_device_schema())

    async def async_step_manage_device(self, user_input: dict[str, Any] | None = None):
        """Pick which device to manage (step 1 of 2: pick -> that device's own menu).

        The name isn't editable from device_detail: it's the key the coordinator's Store and every
        entity's unique_id are built from, so renaming here would orphan already-committed state.
        """
        if not self._devices:
            return self.async_abort(reason="no_devices")
        if user_input is not None:
            self._editing_device_name = user_input[CONF_NAME]
            return await self.async_step_device_detail()
        names = [d[CONF_NAME] for d in self._devices]
        return self.async_show_form(
            step_id="manage_device", data_schema=vol.Schema({vol.Required(CONF_NAME): vol.In(names)})
        )

    async def async_step_device_detail(self, user_input: dict[str, Any] | None = None):
        """This device's own menu: its power sensor, and its programs (no more re-picking the
        device, unlike the old flat top-level "Programs" menu).

        The title can't show the device name: HA's menu step doesn't substitute
        description_placeholders into its title (confirmed live — the raw "{device}" template
        rendered with a formatjs MISSING_VALUE error), unlike a form step's description, which
        does (used below in add_program/edit_program/remove_program/edit_device_power_sensor).
        """
        return self.async_show_menu(
            step_id="device_detail",
            menu_options=["edit_device_power_sensor", "add_program", "edit_program", "remove_program"],
        )

    async def async_step_edit_device_power_sensor(self, user_input: dict[str, Any] | None = None):
        device_name = self._editing_device_name
        device = next(d for d in self._devices if d[CONF_NAME] == device_name)
        if user_input is not None:
            self._devices = [
                {**d, CONF_POWER_SENSOR: user_input.get(CONF_POWER_SENSOR, "")} if d[CONF_NAME] == device_name else d
                for d in self._devices
            ]
            return await self._finish_step("device_detail")
        return self.async_show_form(
            step_id="edit_device_power_sensor",
            data_schema=_edit_device_schema(device),
            description_placeholders={"device": device_name},
        )

    async def async_step_remove_device(self, user_input: dict[str, Any] | None = None):
        if not self._devices:
            return self.async_abort(reason="no_devices")
        if user_input is not None:
            self._devices = [d for d in self._devices if d[CONF_NAME] != user_input[CONF_NAME]]
            return await self._finish_step("devices_menu")
        names = [d[CONF_NAME] for d in self._devices]
        return self.async_show_form(
            step_id="remove_device", data_schema=vol.Schema({vol.Required(CONF_NAME): vol.In(names)})
        )

    async def async_step_reorder_devices(self, user_input: dict[str, Any] | None = None):
        """Device order is scheduling priority: earlier devices pick their slot first."""
        if len(self._devices) < 2:
            return self.async_abort(reason="nothing_to_reorder")
        names = [d[CONF_NAME] for d in self._devices]
        text = "\n".join(names)
        errors = {}
        if user_input is not None:
            text = user_input["order"]
            order = [line.strip() for line in text.splitlines() if line.strip()]
            if sorted(order) == sorted(names):
                by_name = {d[CONF_NAME]: d for d in self._devices}
                self._devices = [by_name[name] for name in order]
                return await self._finish_step("devices_menu")
            errors["order"] = "reorder_incomplete"
        schema = vol.Schema(
            {vol.Required("order", default=text): selector.TextSelector(selector.TextSelectorConfig(multiline=True))}
        )
        return self.async_show_form(step_id="reorder_devices", data_schema=schema, errors=errors)

    async def async_step_add_program(self, user_input: dict[str, Any] | None = None):
        """Add a new named, multi-phase program to the device being managed (device_detail)."""
        device_name = self._editing_device_name
        device = next(d for d in self._devices if d[CONF_NAME] == device_name)
        schema = vol.Schema({vol.Required("program_name"): str})
        if user_input is not None:
            existing_names = [p[CONF_NAME] for p in device.get(CONF_PROGRAMS, [])]
            if user_input["program_name"] in existing_names:
                return self.async_show_form(
                    step_id="add_program", data_schema=schema, errors={"program_name": "duplicate_program"}
                )
            self._new_program_name = user_input["program_name"]
            return await self.async_step_add_program_phases()
        return self.async_show_form(
            step_id="add_program", data_schema=schema, description_placeholders={"device": device_name}
        )

    async def async_step_add_program_phases(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            try:
                phases = _parse_phases(user_input["phases"])
            except _PhaseParseError as err:
                return self.async_show_form(
                    step_id="add_program_phases",
                    data_schema=_program_phases_schema(
                        user_input["phases"],
                        user_input.get(CONF_AUTO_DAYS),
                        user_input.get(CONF_PHASE_CALIBRATION_RUNS, DEFAULT_PHASE_CALIBRATION_RUNS),
                    ),
                    errors={"phases": err.error_key},
                )
            device_name = self._editing_device_name
            new_program = {
                CONF_NAME: self._new_program_name,
                CONF_POWER_PROFILE: phases,
                CONF_AUTO_DAYS: user_input.get(CONF_AUTO_DAYS, []),
                CONF_PHASE_CALIBRATION_RUNS: user_input.get(
                    CONF_PHASE_CALIBRATION_RUNS, DEFAULT_PHASE_CALIBRATION_RUNS
                ),
            }
            self._devices = [
                {**d, CONF_PROGRAMS: [*d.get(CONF_PROGRAMS, []), new_program]} if d[CONF_NAME] == device_name else d
                for d in self._devices
            ]
            return await self._finish_step("device_detail")
        return self.async_show_form(step_id="add_program_phases", data_schema=_program_phases_schema())

    async def async_step_edit_program(self, user_input: dict[str, Any] | None = None):
        """Pick which of the managed device's programs to edit (device already known: device_detail)."""
        device_name = self._editing_device_name
        device = next(d for d in self._devices if d[CONF_NAME] == device_name)
        if not device.get(CONF_PROGRAMS):
            return self.async_abort(reason="no_programs")
        if user_input is not None:
            self._editing_program_name = user_input["program_name"]
            return await self.async_step_edit_program_phases()
        program_names = [p[CONF_NAME] for p in device[CONF_PROGRAMS]]
        return self.async_show_form(
            step_id="edit_program",
            data_schema=vol.Schema({vol.Required("program_name"): vol.In(program_names)}),
            description_placeholders={"device": device_name},
        )

    async def async_step_edit_program_phases(self, user_input: dict[str, Any] | None = None):
        device = next(d for d in self._devices if d[CONF_NAME] == self._editing_device_name)
        program = next(p for p in device[CONF_PROGRAMS] if p[CONF_NAME] == self._editing_program_name)
        if user_input is not None:
            try:
                phases = _parse_phases(user_input["phases"])
            except _PhaseParseError as err:
                return self.async_show_form(
                    step_id="edit_program_phases",
                    data_schema=_program_phases_schema(
                        user_input["phases"],
                        user_input.get(CONF_AUTO_DAYS),
                        user_input.get(CONF_PHASE_CALIBRATION_RUNS, DEFAULT_PHASE_CALIBRATION_RUNS),
                    ),
                    errors={"phases": err.error_key},
                )
            device_name = self._editing_device_name
            program_name = self._editing_program_name
            auto_days = user_input.get(CONF_AUTO_DAYS, [])
            calibration_runs = user_input.get(CONF_PHASE_CALIBRATION_RUNS, DEFAULT_PHASE_CALIBRATION_RUNS)
            self._devices = [
                {
                    **d,
                    CONF_PROGRAMS: [
                        {
                            **p,
                            CONF_POWER_PROFILE: phases,
                            CONF_AUTO_DAYS: auto_days,
                            CONF_PHASE_CALIBRATION_RUNS: calibration_runs,
                        }
                        if p[CONF_NAME] == program_name
                        else p
                        for p in d[CONF_PROGRAMS]
                    ],
                }
                if d[CONF_NAME] == device_name
                else d
                for d in self._devices
            ]
            return await self._finish_step("device_detail")
        return self.async_show_form(
            step_id="edit_program_phases",
            data_schema=_program_phases_schema(
                _phases_to_text(program[CONF_POWER_PROFILE]),
                program.get(CONF_AUTO_DAYS, []),
                program.get(CONF_PHASE_CALIBRATION_RUNS, DEFAULT_PHASE_CALIBRATION_RUNS),
            ),
        )

    async def async_step_remove_program(self, user_input: dict[str, Any] | None = None):
        """Pick which of the managed device's programs to remove (device already known: device_detail)."""
        device_name = self._editing_device_name
        device = next(d for d in self._devices if d[CONF_NAME] == device_name)
        if not device.get(CONF_PROGRAMS):
            return self.async_abort(reason="no_removable_programs")
        if user_input is not None:
            removed_name = user_input["program_name"]
            self._devices = [
                {**d, CONF_PROGRAMS: [p for p in d[CONF_PROGRAMS] if p[CONF_NAME] != removed_name]}
                if d[CONF_NAME] == device_name
                else d
                for d in self._devices
            ]
            # Forget the removed program in the coordinator's own store too.
            coordinator = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
            if coordinator is not None:
                await coordinator.async_forget_program(device_name, removed_name)
            return await self._finish_step("device_detail")
        program_names = [p[CONF_NAME] for p in device[CONF_PROGRAMS]]
        return self.async_show_form(
            step_id="remove_program",
            data_schema=vol.Schema({vol.Required("program_name"): vol.In(program_names)}),
            description_placeholders={"device": device_name},
        )

    async def async_step_add_fixed_load(self, user_input: dict[str, Any] | None = None):
        """Name of the new fixed load (step 1 of 2: name -> schedule)."""
        if user_input is not None:
            self._editing_fixed_load_name = user_input[CONF_NAME]
            return await self.async_step_add_fixed_load_schedule()
        return self.async_show_form(step_id="add_fixed_load", data_schema=_fixed_load_meta_schema())

    async def async_step_add_fixed_load_schedule(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            try:
                start_time, phases = _parse_fixed_load_schedule(user_input["schedule"])
            except _FixedLoadParseError as err:
                return self.async_show_form(
                    step_id="add_fixed_load_schedule",
                    data_schema=_fixed_load_schedule_schema(user_input["schedule"]),
                    errors={"schedule": err.error_key},
                )
            self._fixed_loads.append(
                {
                    CONF_NAME: self._editing_fixed_load_name,
                    CONF_START_TIME: start_time,
                    CONF_POWER_PROFILE: phases,
                }
            )
            return await self._finish_step("fixed_loads_menu")
        return self.async_show_form(step_id="add_fixed_load_schedule", data_schema=_fixed_load_schedule_schema())

    async def async_step_edit_fixed_load(self, user_input: dict[str, Any] | None = None):
        """Pick which fixed load's schedule to edit (step 1 of 2: pick -> schedule)."""
        if not self._fixed_loads:
            return self.async_abort(reason="no_fixed_loads")
        if user_input is not None:
            self._editing_fixed_load_name = user_input[CONF_NAME]
            return await self.async_step_edit_fixed_load_schedule()
        names = [f[CONF_NAME] for f in self._fixed_loads]
        return self.async_show_form(
            step_id="edit_fixed_load", data_schema=vol.Schema({vol.Required(CONF_NAME): vol.In(names)})
        )

    async def async_step_edit_fixed_load_schedule(self, user_input: dict[str, Any] | None = None):
        load_name = self._editing_fixed_load_name
        load = next(f for f in self._fixed_loads if f[CONF_NAME] == load_name)
        if user_input is not None:
            try:
                start_time, phases = _parse_fixed_load_schedule(user_input["schedule"])
            except _FixedLoadParseError as err:
                return self.async_show_form(
                    step_id="edit_fixed_load_schedule",
                    data_schema=_fixed_load_schedule_schema(user_input["schedule"]),
                    errors={"schedule": err.error_key},
                )
            self._fixed_loads = [
                {**f, CONF_START_TIME: start_time, CONF_POWER_PROFILE: phases} if f[CONF_NAME] == load_name else f
                for f in self._fixed_loads
            ]
            return await self._finish_step("fixed_loads_menu")
        default_text = _fixed_load_schedule_to_text(load[CONF_START_TIME], load[CONF_POWER_PROFILE])
        return self.async_show_form(
            step_id="edit_fixed_load_schedule", data_schema=_fixed_load_schedule_schema(default_text)
        )

    async def async_step_remove_fixed_load(self, user_input: dict[str, Any] | None = None):
        if not self._fixed_loads:
            return self.async_abort(reason="no_fixed_loads")
        if user_input is not None:
            self._fixed_loads = [f for f in self._fixed_loads if f[CONF_NAME] != user_input[CONF_NAME]]
            return await self._finish_step("fixed_loads_menu")
        names = [f[CONF_NAME] for f in self._fixed_loads]
        return self.async_show_form(
            step_id="remove_fixed_load", data_schema=vol.Schema({vol.Required(CONF_NAME): vol.In(names)})
        )

    async def _finish_step(self, return_to: str = "init"):
        """Persist the pending change and return to the menu instead of closing the flow.

        Returns to the submenu the action started from (e.g. "devices_menu"), not the top-level
        menu, so a run of several actions on the same category doesn't need renavigating each time.
        """
        self.hass.config_entries.async_update_entry(self.config_entry, options=self._current_options())
        return await getattr(self, f"async_step_{return_to}")()

    def _current_options(self) -> dict[str, Any]:
        return {CONF_DEVICES: self._devices, CONF_FIXED_LOADS: self._fixed_loads}
