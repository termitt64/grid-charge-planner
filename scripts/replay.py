"""
Replay charging strategies on exported Home Assistant history.

Usage: python scripts/replay.py path/to/hourly.json
The file maps entity IDs to [[start in ms, value], ...] hourly statistics.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import fmean
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "custom_components" / "grid_charge_planner"))

from core.battery import NORMAL, Action, Battery, Slot, simulate_slot  # noqa: E402
from core.load_model import DayLoad, fit_load_model  # noqa: E402
from core.planner import Planner, PlannerOptions, make_plan  # noqa: E402

BATTERY = Battery(11.44)
PRICES_PUBLISHED = 14
LOWEST_VALID = -100
NIGHT = range(1, 5)
HISTORY_DAYS = 100
STRATEGIES = {
    "none": "No grid charging",
    "night": "Every night 01-05 at 2.5 kW",
    "plan": "Planner, actual temperature",
    "plan_naive": "Planner, yesterday's temperature",
    "plan_hold": "Planner + hold, actual temperature",
    "perfect": "Perfect foresight",
    "perfect_hold": "Perfect foresight + hold",
}


def load(path: str, tz: ZoneInfo) -> tuple[list[Slot], list[dict[str, Slot]], float]:
    """Return actual slots, forecast slots per temperature source, and start SoC."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))

    def series(name: str, top: float = 1e9) -> dict[datetime, float]:
        return {
            datetime.fromtimestamp(t / 1000, UTC): v
            for t, v in raw["sensor." + name]
            if v is not None and LOWEST_VALID <= v < top
        }

    house, pv = series("total_load", 20), series("total_pv_generation", 15)
    buy = series("current_buy_electricity_price")
    sell = series("current_sell_electricity_price")
    outdoor = series("kotel_outdoor_temperature_2")
    first, last = min(buy), max(buy)

    actual, previous = [], 0.5
    time = first
    while time <= last:
        previous = house.get(time, previous)
        price = buy.get(time, actual[-1].buy if actual else None)
        value = sell.get(time, actual[-1].sell if actual else 0.0)
        actual.append(
            Slot(time, 1.0, max(0.0, previous), max(0.0, pv.get(time, 0)), price, value)
        )
        time += timedelta(hours=1)

    days: dict = {}
    time = first - timedelta(days=HISTORY_DAYS)
    while time <= last:
        local = time.astimezone(tz)
        day = days.setdefault(local.date(), ([None] * 24, [0.0] * 24, []))
        day[0][local.hour] = house.get(time)
        day[1][local.hour] = max(0.0, pv.get(time, 0.0))
        if time in outdoor:
            day[2].append(outdoor[time])
        time += timedelta(hours=1)
    dates = sorted(days)
    history = [
        DayLoad(tuple(days[d][0]), fmean(days[d][2]) if days[d][2] else None)
        for d in dates
    ]

    forecasts: list[dict] = [{}, {}]
    for slot in actual:
        local = slot.start.astimezone(tz)
        n = dates.index(local.date())
        pv_mean = fmean(days[d][1][local.hour] for d in dates[n - 7 : n])
        for shift, forecast in enumerate(forecasts):
            key = (shift, n)
            if key not in _CACHE:
                model = fit_load_model(history[:n])
                _CACHE[key] = model.predict(history[n - shift].temperature)
            forecast[slot.start] = Slot(
                slot.start, 1.0, _CACHE[key][local.hour], pv_mean, slot.buy, slot.sell
            )
    soc = series("battery_state_of_charge").get(first, 50) / 100
    return actual, forecasts, soc


_CACHE: dict = {}


def run(job: tuple[str, str, str]) -> tuple[str, float, float]:
    """Return the strategy, its cost and the energy charged from the grid."""
    name, path, zone = job
    tz = ZoneInfo(zone)
    actual, forecasts, soc = load(path, tz)
    mean = fmean(s.buy for s in actual)
    options = PlannerOptions(allow_hold=name.endswith("hold"))
    stored = start = max(BATTERY.reserve_kwh, soc * BATTERY.capacity_kwh)
    total = charged = 0.0
    fixed = planner = None
    solved_at = solved_end = 0
    if name.startswith("perfect"):
        options = PlannerOptions(
            allow_hold=options.allow_hold, end_value_per_kwh=mean, soc_steps=201
        )
        soc = start / BATTERY.capacity_kwh
        fixed = [s.action for s in make_plan(BATTERY, actual, soc, options).steps]
    for n, slot in enumerate(actual):
        local = slot.start.astimezone(tz)
        action = NORMAL
        if fixed:
            action = fixed[n]
        elif name == "night" and local.hour in NIGHT:
            action = Action(charge_kw=2.5)
        elif name.startswith("plan"):
            end = n + 24 - local.hour + (24 if local.hour >= PRICES_PUBLISHED else 0)
            if planner is None or end != solved_end:
                forecast = forecasts[name == "plan_naive"]
                horizon = [forecast[s.start] for s in actual[n:end]]
                planner = Planner(BATTERY, horizon, options)
                solved_at, solved_end = n, end
            soc = stored / BATTERY.capacity_kwh
            action = planner.plan(soc, n - solved_at).steps[0].action
        stored, cost, grid = simulate_slot(BATTERY, slot, action, stored)
        total += cost
        charged += grid
    total -= (stored - start) * BATTERY.discharge_efficiency * mean
    return name, total, charged


def main() -> None:
    """Run all strategies in parallel and print a table."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data")
    parser.add_argument("--timezone", default="Europe/Prague")
    args = parser.parse_args()
    jobs = [(name, args.data, args.timezone) for name in STRATEGIES]
    workers = max(1, min(len(jobs), (os.cpu_count() or 2) // 2))
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for name, cost, grid in pool.map(run, jobs):
            print(f"{STRATEGIES[name]:38}{cost:8.0f}  grid {grid:5.0f} kWh")  # noqa: T201


if __name__ == "__main__":
    main()
