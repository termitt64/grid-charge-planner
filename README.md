# Grid Charge Planner

A Home Assistant custom integration (`grid_charge_planner`) that plans when to charge a home battery from the grid, using spot prices, a load forecast and a solar forecast.

**Status: dry run.** It shows the forecast and the plan. It never controls the inverter. Needs Home Assistant 2026.10 or later.

## Inputs

You choose every entity in the setup screens, and can change all settings later under *Configure*.

| Input | Needs |
|---|---|
| House load | Energy sensor with long-term statistics, at least 14 complete days |
| Outdoor temperature | Sensor with long-term statistics |
| Weather forecasts (optional) | Weather entities with an hourly forecast. Leave empty to use all of them. |
| Battery state of charge | Sensor in %. It may stay unchanged as long as other entities of the same device keep reporting. After 3 hours of silence from all of them, or 24 hours for a sensor without such entities, it counts as stale. |
| Buy price, sell price (optional) | Sensor whose attributes map ISO timestamps to prices, as `cz_energy_spot_prices` does. Hourly or 15 minutes. |
| Solar forecast | One or more integrations that offer a forecast to the Energy dashboard. They are added up. |
| Delayed solar charging (optional) | A switch and an entity with the end time. Until then, solar surplus is planned as export, unless the battery is below a set level. |
| Car charger (optional) | Power sensor, and a switch that says whether the charger is behind the house meter. Car charging is removed from the load history. Future charging is not predicted. |
| Measured solar energy (optional) | Energy sensor with long-term statistics. Only used to check the solar forecast. |

### Weather forecasts

The planner averages the temperature per hour over all weather entities it uses. If one fails, the others continue, and its last forecast is still used for up to 12 hours. Home Assistant can't tell which place a weather entity is for, so select the entities by hand if some are for another place.

If no weather entity delivers a forecast for an hour, a repair message appears in Home Assistant. The diagnostics download shows which entities were used and how old their forecasts are.

## Sensors

Status, planned action, expected load today and tomorrow, planned grid charging, next charge (start, end, power, target), expected saving, and yesterday's forecast errors.

*Status* tells you whether there is a plan:

| Status | Next charge sensors |
|---|---|
| Charge planned | Start, end, power and target |
| No charge planned: the plan is valid, charging just isn't worth it | Power is 0 kW, the others are *unknown* |
| Anything else: no plan, for the reason shown | *Unavailable* |

If an input is missing or stale, there is no plan: the plan sensors are unavailable and *Status* names the input. The plan ends where the first input ends, usually at the last known price. The complete plan is in the diagnostics download.

## Judging the dry run

The planner keeps a record of the last 90 days:

- the load and solar forecast per hour, as last made on the day before
- the measured load (without car charging) and solar energy per hour
- the prices and the battery level per quarter hour
- one plan per day: the first that looks furthest ahead, normally the one made when tomorrow's prices arrive

*Load forecast error yesterday* and *Solar forecast error yesterday* show forecast minus measured energy. A negative load error means that the house used more than expected. The forecast includes the safety margin. The sensors are unknown if an hour is missing.

The diagnostics download contains all records. For each kept plan, `simulation` holds the cost of following it and the cost without grid charging, calculated with the real prices, load and solar energy. Both are simulated from the battery level at the time of the plan. Neither is your actual bill, because a dry run does not charge the battery. This needs the measured solar energy. Plans of consecutive days overlap, so don't add up their savings.

## Short charge blocks

If the plan has many short charge blocks, raise *Cost per change* under *Planning*.

## What's here

| Path | Purpose |
|---|---|
| `custom_components/grid_charge_planner/core/battery.py` | What one time slot costs and how it changes the battery |
| `custom_components/grid_charge_planner/core/planner.py` | Finds the cheapest plan (dynamic programming) |
| `custom_components/grid_charge_planner/core/load_model.py` | Forecasts hourly house load from outdoor temperature |
| `custom_components/grid_charge_planner/core/inputs.py` | Turns prices, forecasts and history into planner slots |
| `custom_components/grid_charge_planner/core/records.py` | Keeps forecasts and plans to compare them with reality |
| `custom_components/grid_charge_planner/sources.py` | Reads the inputs from Home Assistant |
| `custom_components/grid_charge_planner/weather.py` | Reads and merges the weather forecasts |
| `custom_components/grid_charge_planner/coordinator.py` | Keeps the plan up to date |
| `scripts/replay.py` | Replays strategies on exported Home Assistant history |
| `tests/` | Tests, including a comparison with every possible plan |

The core uses only the Python standard library and must never import Home Assistant.

## How it plans

- Each slot can be normal operation, grid charging at one of several powers, or (optional) hold, where the battery is kept for later.
- When grid charging reaches its target, the battery covers the house again. This matches GoodWe fast charging.
- Options: charging powers, hold, battery wear cost, cost per switch (joins short blocks), and minimum saving.
- `Planner` solves once per price or forecast update. `plan()` can then be called for each later slot with the actual state of charge.

## Development

Open the folder in the dev container, or use Python 3.14:

```
python -m pip install -r requirements.txt
python -m pytest
ruff check .
python scripts/replay.py path/to/hourly.json
```

Exported history is private household data. Keep it out of the repository (`data/` is ignored).
