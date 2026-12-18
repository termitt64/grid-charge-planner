# Grid Charge Planner

Plans when to charge a home battery from the grid, using spot prices, a load forecast and a PV forecast. It will become a Home Assistant custom integration (`grid_charge_planner`).

**Status:** the planning core works and is tested. There is no Home Assistant integration yet, so it can't be installed and it controls nothing.

## What's here

| Path | Purpose |
|---|---|
| `custom_components/grid_charge_planner/core/battery.py` | What one time slot costs and how it changes the battery |
| `custom_components/grid_charge_planner/core/planner.py` | Finds the cheapest plan (dynamic programming) |
| `custom_components/grid_charge_planner/core/load_model.py` | Forecasts hourly house load from outdoor temperature |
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
