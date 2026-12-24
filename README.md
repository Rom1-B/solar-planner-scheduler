# 🔆 Solar Planner Scheduler

[![HACS Default](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://github.com/hacs/integration)
[![Release](https://img.shields.io/github/v/release/Rom1-B/solar-planner-scheduler)](https://github.com/Rom1-B/solar-planner-scheduler/releases)
[![CI](https://github.com/Rom1-B/solar-planner-scheduler/actions/workflows/ci.yml/badge.svg)](https://github.com/Rom1-B/solar-planner-scheduler/actions/workflows/ci.yml)
[![Python coverage](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/Rom1-B/solar-planner-scheduler/badges/coverage-python.json)](https://github.com/Rom1-B/solar-planner-scheduler/actions/workflows/ci.yml)
[![JS coverage](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/Rom1-B/solar-planner-scheduler/badges/coverage-js.json)](https://github.com/Rom1-B/solar-planner-scheduler/actions/workflows/ci.yml)
[![License](https://img.shields.io/github/license/Rom1-B/solar-planner-scheduler)](LICENSE)

**Run your appliances on sunshine, not on the grid.**
Your washing machine, dishwasher or water heater runs when your panels produce, instead of whenever you happen to press start.

![Solar Planner card](https://raw.githubusercontent.com/Rom1-B/solar-planner-scheduler/main/docs/card.png)

## 🌞 How it works

1. **Describe an appliance** once: its programs and roughly how long and how much they draw.
2. **Pick a program**: Solar Planner finds today's window where your solar forecast covers it best, and keeps adjusting it as the forecast changes.
3. **At the right time**, a sensor turns on: an automation switches the appliance on, or simply reminds you to start it.

## ✨ Features

- **Best slot from your solar forecast** (Solcast, Forecast.Solar, Helios), recomputed as the forecast updates.
- **Realistic power profiles**: describe a program as phases (`20min@150W`, then `1.5h@800W`), so a short heating peak is placed under the sun, not just the average draw.
- **Learns from real runs**: with a power sensor, it detects real starts and refines each program's phases (corrected against the energy meter when the plug has one).
- **Shares the sunshine**: several devices never go beyond your maximum simultaneous power, and two programs of the same machine never overlap.
- **Bundled card**: forecast curve with confidence band, a gantt of planned runs, drag a bar to force a time.
- **Optional extras**: off-peak tariff bands (cheapest window, estimated cost or savings), payback tracking of your panels, and two Energy cards ([energy split](#-the-energy-split-card), [stats graph](#-the-energy-stats-graph-card)).

## 📋 Requirements

A solar forecast already set up in Home Assistant, from at least one of these:

- [Solcast](https://github.com/BJReplay/ha-solcast-solar)
- [Helios Forecast](https://github.com/ReikanYsora/Helios-Forecast)
- the built-in [Forecast.Solar](https://www.home-assistant.io/integrations/forecast_solar/)

With several providers, you can switch between them from the card, or blend them ("Average", "Min").

Optional: a power sensor per device (start detection and phase learning), and an Energy dashboard with a solar source and a grid import price (payback tracking).

## 📦 Installation

[![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Rom1-B&repository=solar-planner-scheduler&category=integration)

1. In HACS, search for "Solar Planner Scheduler" and install it.
2. Restart Home Assistant.
3. Add the integration:

[![Add integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=solar_planner_scheduler)

## ⚙️ Configuration

Initial setup asks for the forecast entities and the maximum simultaneous power.
Everything else is managed from Settings > Devices & services > Solar Planner Scheduler > Configure, a menu that stays open so several changes can be made in one go.

| Item | What it is |
|------|------------|
| **Device** | A physical appliance: a name and an optional power sensor, used to detect when a program actually starts and to refine its phases over time. "Manage a device" edits it and its programs. Device order is scheduling priority: devices higher in the list pick their window first, the others fit around them ("Reorder devices"). A forced or about-to-start window is respected by every device, whatever the order. |
| **Program** | One cycle of a device, as phases, one per line: `<duration>min@<watts>W` or `<duration>h@<watts>W` (e.g. `20min@150W` then `1.5h@800W` for heat then spin). Rough values are fine: with a power sensor, real runs correct them. Optionally pick the days it should auto-run on. |
| **Fixed load** | Something drawing power that you don't control (pool pump, heat pump on a timer), with the same phases format. It's subtracted from available solar when scheduling everything else. |
| **Background consumption** (optional, base settings) | Learns what the house draws besides your devices, so slots and the forecast surplus account for it: per 30 min of the day, the median over recent days (up to 14, limited in practice by the recorder's 5 minute statistics retention, 10 days by default) of the Energy dashboard's consumption (grid import + solar + battery discharge - export - battery charge), minus the configured devices' power sensors and any loads you list as excluded (e.g. a dehumidifier driven by the forecast surplus). Relearned daily, so it follows the seasons. Shown on the card as a grey fixed load. Replaces a fixed load declared for the same purpose: remove that one. |
| **Tariffs** (optional) | Price bands, `HH:MM@price`, one per line. Once enabled, scheduling picks the cheapest window instead of just the sunniest one. For a single price, **Fixed price from the Energy dashboard** uses the grid import price set there (its entity's current value or its number) at every hour instead; a price varying during the day is not followed, so keep the bands for peak/off-peak. The bands remain the fallback when that price has no value. |
| **Solar savings** (optional) | Installation date and net cost. Meters, prices and export income come from your Energy dashboard, which needs a solar source and a grid import price. |

### Scheduling behavior

- Turning a program on searches today's best slot immediately.
- It repeats on later days only for the days checked in its auto-run schedule; without any, it turns itself off after that one run.
- Until a slot is about to start, the search keeps chasing a better window as the forecast updates; once imminent or running, the slot is locked.
- Drag a bar on the card, or edit the `datetime` entity, to force a start time. "Auto" cancels it and searches again.
- A device can have several programs active the same day: they're placed one after the other, never in parallel.

## 🔌 Entities

Per (device, program) pair:

| Entity | Description |
|--------|-------------|
| `switch.<device>_<program>_active` | Whether this program is scheduled. |
| `datetime.<device>_<program>_start` | Next start time, computed or forced. Attributes include `coverage_pct` (share covered by solar), `profile`, `locked`, `started` (the device was really seen drawing power, only with a power sensor; the card shows a to-start icon until then), and with tariffs, the estimated cost and savings. |
| `binary_sensor.<device>_<program>_should_run` | On during the scheduled window: trigger your automations from it. |

Integration-wide:

| Entity | Description |
|--------|-------------|
| `select.solar_planner_scheduler_forecast_source` | Which forecast drives scheduling, including "Average"/"Min" blends with several providers. |
| `sensor.solar_planner_scheduler_current_price` | Live €/kWh price (tariff tracking on), usable as the Energy dashboard's grid cost entity with price bands (with the Energy dashboard price option, it is ignored as a source and the bands apply). |
| `sensor.solar_planner_scheduler_savings` | Money earned by solar since installation (solar tracking on). See below. |
| `sensor.solar_planner_scheduler_forecast_surplus` | Forecast solar left once planned programs and fixed loads are served, in W. Attribute `forecast`: 5 min steps over the next 4 hours (`time`, `solar_w`, `load_w`, `surplus_w`), each the worst value inside its step, to run an unplanned load (e.g. a dehumidifier) between program peaks. `load_w` includes the learned background consumption, shown per 30 min in `base_load_profile`. |

<details>
<summary>How savings and payback are computed</summary>

Recomputed every hour from Home Assistant's long-term statistics and the Energy dashboard's configuration.
For each hour: (solar minus grid export) at the import price (`self_consumption_savings`), plus the export income Home Assistant records once an export price is set (`resale_revenue`, never retroactive, so export before a resale contract earns nothing). Hours before a price entity's first recorded value use that first value.
Payback attributes: `investment`, `remaining`, `progress` (%), `payback_date` and `estimate_reliable`, false until a full year of data. `payback_date` projects the self-consumed and exported kWh measured over the last 365 days at most, weighted by the clear-sky sunshine of each day at your latitude (a winter week is not extrapolated as if the whole year were winter), at the import price and export income per kWh realized over the last 30 days.

</details>

## 🤖 Automations

The integration never turns a device on or off itself: pair each program with an automation.

### Blueprint (recommended)

Pick the program's `should_run` sensor, then what to do when the window starts and, optionally, when it ends: turn a plug on and off, send a notification, run a script.

Optionally set a running entity (the plug the start actions switch on): the blueprint then checks every minute and at Home Assistant start, runs the start actions again while the window is on and the entity is off, and the end actions while it is still on up to 10 minutes after the window ended. A start missed after a restart or by a plug that didn't answer is caught up within a minute.

[![Import blueprint](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2FRom1-B%2Fsolar-planner-scheduler%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fsolar_planner_scheduler%2Frun_on_schedule.yaml)

### Notify before a manual start

For a device you start by hand (not controlled by Home Assistant), get notified ahead of time, so there's time to load the washing machine and press its own start button.

<details>
<summary>Example: notify 15 minutes before</summary>

```yaml
automation:
  - alias: "Washing machine - notify 15 min before start"
    trigger:
      - platform: template
        value_template: >
          {% set start_ts = as_timestamp(states('datetime.washing_machine_start'), 0) %}
          {% set remaining_s = start_ts - as_timestamp(now()) %}
          {{ 0 <= remaining_s < 900 }}
    action:
      - service: notify.mobile_app_my_phone
        data:
          message: >
            {% set start_ts = as_timestamp(states('datetime.washing_machine_start')) %}
            {% set eta_min = ((start_ts - as_timestamp(now())) / 60) | round(0) %}
            Washing machine starts at {{ start_ts | timestamp_custom('%H:%M') }} (in {{ eta_min }} min)
```

Change `900` (15 minutes, in seconds) to whatever lead time you want.

</details>

## 📊 The card

Minimal example:

```yaml
type: custom:solar-planner-card
devices: "*"
```

| Option | Default | Description |
|--------|---------|-------------|
| `devices` | none | Device slugs to show, in order (e.g. `[lave_linge, lave_vaisselle]`), or `"*"` (a plain string) for every device in config order. Omit for a forecast-only card. |
| `production_entity` | none | Real production sensor, drawn on the chart. |
| `consumption_entity` | none | Real consumption sensor, drawn on the chart. |
| `chart_expanded` | `true` | Starting state of the chart section. |
| `table_expanded` | `false` | Starting state of the summary table. |
| `table_show_energy` | `true` | Energy column in the table. |
| `table_show_cost` | `true` | Cost and/or Savings column in the table, per `cost_display`. |
| `table_show_total` | `false` | Totals row summing Cost/Savings. |
| `cost_display` | `cost` | `cost`, `savings`, or `both`, for the program badge and the table. |
| `chart_hours_past` | `6` | Hours shown before now. |
| `chart_hours_future` | `24` | Hours shown after now. |
| `chart_visible_hours` | past + future | Hours that fit on screen before the chart scrolls. |

## 🔌 The energy split card

![Energy split card](https://raw.githubusercontent.com/Rom1-B/solar-planner-scheduler/main/docs/energy-split-card.png)

Ranks the devices declared in the Energy dashboard by grid cost over a period, with what solar saved on each, its solar share and its base load.
A "(rest)" line shows what a circuit consumes beyond its declared sub-devices; clicking a line opens its hourly average power curve.
Devices and their hierarchy come from the Energy dashboard settings: nothing to configure in the card.

For every hour, the grid share is grid import divided by house consumption (solar + import - export, plus battery discharge - charge); each device's hourly consumption is split with that share.
It is a proportional allocation, not a measurement.
Cost is priced at the Energy dashboard's grid price for that hour; savings are self-consumed solar at the same price, export income excluded.

```yaml
type: custom:energy-split-card
```

| Option | Default | Description |
|--------|---------|-------------|
| `collection_key` | none | Same value as the `energy-date-selection` card's `collection_key`, if it sets one. |
| `period` | `7d` | `today`, `yesterday`, `7d`, `30d` or `month`, used only without an `energy-date-selection` card. |
| `min_kwh` | `0.1` | Hides devices consuming less over the period. |
| `price` | Energy dashboard price | Fixed price per kWh, overriding the Energy dashboard's. |
| `title` | translated | Card title. |
| `devices` | all | Device statistic ids (as in the Energy dashboard) to show; the total line then sums only these devices, without circuit remainders. |
| `extra` | none | Extra cost lines counted in the total, each with `name`, `cost` (a cumulative cost statistic in your currency) and an optional `energy` statistic shown in its tooltip. |

With an `energy-date-selection` card on the same dashboard, the card follows its period; otherwise it shows its own period buttons.

For example, the heating cost of a heat pump and a pellet stove, pellets included:

```yaml
type: custom:energy-split-card
collection_key: energy_maison
devices:
  - sensor.heat_pump_energy
  - sensor.stove_energy
extra:
  - name: Pellets
    cost: sensor.stove_pellets_energy_cost
    energy: sensor.stove_pellets_energy
```

## 📈 The energy stats graph card

![Energy stats graph card](https://raw.githubusercontent.com/Rom1-B/solar-planner-scheduler/main/docs/energy-stats-graph-card.png)

Home Assistant's own "Individual devices detail" Energy card, restricted to the meters you choose, with measurement lines on top: for example heating consumption against outdoor and indoor temperatures.
It follows the dashboard's `energy-date-selection` card exactly like the Energy cards: same steps, axis, colors, tooltip and legend, and the same compare modes (previous period, previous year).
Energy meters are drawn as native stacked bars, even when they are not declared in the Energy dashboard; other statistics (temperature, humidity, gas, water) as lines on their own hidden scale, read in the tooltip, compare included.

With `mode: cost`, the meters are summed into two stacked series in currency: what solar saved on them at the bottom, what they cost on the grid above, in the Energy dashboard's grid and solar colors.
Each hour of its consumption is split by that hour's grid share (grid import / house consumption, as in the energy split card) and priced at the Energy dashboard's grid price for that hour, then summed per step of the period.
Statistics already in your currency (a cost sensor with a sum, such as a pellet stove's Energy dashboard cost) are stacked as they are, one bar each after grid and solar, so costs from different sources can be compared year over year:

```yaml
type: custom:energy-stats-graph-card
title: Heating cost
mode: cost
series:
  - entity: sensor.heat_pump_heating_cost
    name: Heat pump
  - entity: sensor.stove_energy_cost
    name: Pellets
```

```yaml
type: custom:energy-stats-graph-card
title: Heating
series:
  - entity: sensor.heat_pump_energy
  - entity: sensor.stove_energy
  - entity: sensor.outdoor_temperature
  - entity: sensor.indoor_temperature
    dashed: true
```

| Option | Default | Description |
|--------|---------|-------------|
| `series` | required | Statistics to plot, see below. |
| `collection_key` | none | Same value as the `energy-date-selection` card's `collection_key`, if it sets one. |
| `title` | none | Card title. |
| `mode` | `energy` | `energy` (kWh per meter) or `cost` (all meters' grid cost and solar savings, plus currency statistics as they are). In `energy` mode, currency statistics are lines. |
| `export` | `false` | Cost mode: adds the whole house's grid export income below the axis, as Home Assistant records it once an export price is set (never retroactive), with a dashed net bill line per period (grid cost minus income). |
| `mode_toggle` | `false` | Shows a `kWh / €` switch in the card corner, starting from `mode`. |
| `expand_legend` | `false` | Native option: legend always expanded. |

| Series option | Default | Description |
|---------------|---------|-------------|
| `entity` | required | Statistic id. |
| `name` | Energy dashboard name, else entity name | Legend and tooltip label. |
| `type` | `bar` for energy meters, `line` otherwise | `line` turns an energy meter into a line, out of the stack. |
| `stat` | `change` for meters, `mean` otherwise | Lines only: `change`, `mean`, `min` or `max`. |
| `color` | palette | Lines only: bars take the native Energy colors. |
| `dashed` | `false` | Dashed line. |

The card extends Home Assistant's internal Energy card, not a public API: a frontend update may require a card update.

## 🛠️ Troubleshooting

- **A device never seems to start**: if its power sensor never shows it running, the integration reschedules it and, after repeated misses, raises a warning in Settings > System > Repairs. Check the automation reacting to `should_run`.
- **Diagnostics**: Settings > Devices & services > Solar Planner Scheduler > Download diagnostics, for the configuration and the scheduler's internal state.
- Found a bug? [Open an issue](https://github.com/Rom1-B/solar-planner-scheduler/issues) with the diagnostics attached.
