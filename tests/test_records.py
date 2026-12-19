import json
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from core.battery import Battery, Slot
from core.inputs import HOUR, QUARTER, History
from core.planner import PlannerOptions, make_plan
from core.records import MAX_DAYS, Records, day_start, day_times

PRAGUE = ZoneInfo("Europe/Prague")
DAY = date(2026, 12, 18)
NEXT = DAY + timedelta(days=1)
NOON = datetime(2026, 12, 18, 11, tzinfo=UTC)
LOAD = tuple(float(h) for h in range(24))
CLEAN = {"idle_kw": 1.5, "max_load_kw": 20.0}


def hours(day, value):
    return dict.fromkeys(day_times(day, PRAGUE, HOUR), value)


def forecast(records, now=NOON, day=NEXT, load=LOAD, solar=0.25):
    records.add_forecast(now, {day: load}, [lambda _: solar])


def test_forecast_is_frozen_at_midnight():
    records = Records(PRAGUE)
    forecast(records, load=(1.0,) * 24)
    forecast(records, NOON + HOUR, load=(2.0,) * 24)
    # The next day the same date is today: its record must not change.
    records.add_forecast(
        NOON + 24 * HOUR, {NEXT: (9.0,) * 24}, [lambda _: 9.0, lambda _: None]
    )
    kept = records.days[NEXT.isoformat()]
    assert kept["load_forecast"]["values"] == [2.0] * 24
    assert kept["load_forecast"]["made"] == (NOON + HOUR).isoformat()
    assert kept["solar_forecast"]["values"] == [1.0] * 24


def test_unknown_forecast_does_not_replace_a_known_one():
    records = Records(PRAGUE)
    forecast(records)
    forecast(records, NOON + HOUR, load=None, solar=None)
    assert records.days[NEXT.isoformat()]["load_forecast"]["values"] == list(LOAD)
    assert records.days[NEXT.isoformat()]["solar_forecast"]["values"] == [1.0] * 24


def test_error_uses_the_load_without_car_charging():
    records = Records(PRAGUE)
    forecast(records, load=(2.0,) * 24)
    load = hours(NEXT, 1.0)
    evening = day_start(NEXT, PRAGUE) + 20 * HOUR
    load[evening] = 6.0
    history = History(load, {}, {evening: 6.5}, solar_kwh=hours(NEXT, 0.5))
    records.add_actual(NEXT + timedelta(days=1), history, **CLEAN)
    assert records.comparison(NEXT, "load").error == pytest.approx(24)
    assert records.comparison(NEXT, "solar").error == pytest.approx(12)


def test_missing_and_implausible_hours_are_unknown():
    records = Records(PRAGUE)
    forecast(records)
    load, solar = hours(NEXT, 1.0), hours(NEXT, 0.0)
    first = day_start(NEXT, PRAGUE)
    del load[first + 3 * HOUR]
    load[first + 4 * HOUR] = 400.0
    solar[first + 5 * HOUR] = -363.0
    history = History(load, {}, solar_kwh=solar)
    records.add_actual(NEXT + timedelta(days=1), history, **CLEAN)
    comparison = records.comparison(NEXT, "load")
    assert comparison.actual[2:6] == (1.0, None, None, 1.0)
    assert comparison.error is None
    assert records.comparison(NEXT, "solar").error is None
    # Late statistics still complete the day, later changes do not.
    late = History(hours(NEXT, 1.0), {}, solar_kwh=hours(NEXT, 0.0))
    records.add_actual(NEXT + timedelta(days=2), late, **CLEAN)
    assert records.comparison(NEXT, "load").error is not None
    changed = History(hours(NEXT, 5.0), {})
    records.add_actual(NEXT + timedelta(days=3), changed, **CLEAN)
    assert records.comparison(NEXT, "load").actual == (1.0,) * 24


def test_no_comparison_without_both_sides():
    records = Records(PRAGUE)
    assert records.comparison(NEXT, "load") is None
    forecast(records)
    assert records.comparison(NEXT, "load") is None
    records.add_actual(NEXT + timedelta(days=1), History({}, {}), **CLEAN)
    assert records.comparison(NEXT, "load") is None


@pytest.mark.parametrize(
    ("day", "count", "at_three"),
    [(date(2026, 3, 29), 23, 4.0), (date(2026, 10, 25), 25, 2.0)],
)
def test_clock_changes(day, count, at_three):
    records = Records(PRAGUE)
    forecast(records, day_start(day, PRAGUE) - 6 * HOUR, day)
    history = History(hours(day, 1.0), {})
    records.add_actual(day + timedelta(days=1), history, **CLEAN)
    comparison = records.comparison(day, "load")
    assert len(comparison.forecast) == len(comparison.actual) == count
    assert comparison.forecast[3] == at_three
    assert comparison.error == pytest.approx(sum(comparison.forecast) - count)
    prices = dict.fromkeys(day_times(day, PRAGUE, QUARTER), 1.0)
    records.observe(day_start(day, PRAGUE) + 22 * HOUR, 0.5, prices, None)
    record = records.days[day.isoformat()]
    assert record["buy"] == [1.0] * count * 4
    assert record["soc"][22 * 4] == 0.5
    assert "sell" not in record


BATTERY = Battery(10)


def planned(
    start, count, records, price=lambda i: 1.0 if i < 8 else 10.0, steps=51, **changes
):
    slots = [
        Slot(start + i * QUARTER, 0.25, 0.25, 0.0, price(i), 0.0) for i in range(count)
    ]
    options = PlannerOptions(
        charge_levels_kw=(5,), end_value_per_kwh=1, soc_steps=steps
    )
    plan = make_plan(BATTERY, slots, 0.1, options)
    values = {"soc": 0.1, "end_value": 1} | changes
    records.add_plan(start, plan, BATTERY, **values)
    return plan


def test_first_plan_with_the_furthest_end_is_kept():
    records = Records(PRAGUE)
    planned(NOON, 48, records)
    planned(NOON + HOUR, 44, records)
    kept = records.days[DAY.isoformat()]
    assert kept["plan"]["made"] == NOON.isoformat()
    plan = planned(NOON + 3 * HOUR, 132, records)
    planned(NOON + 4 * HOUR, 128, records)
    kept = kept["plan"]
    assert kept["made"] == (NOON + 3 * HOUR).isoformat()
    assert kept["until"] == (NOON + 36 * HOUR).isoformat()
    assert kept["expected_saving"] == pytest.approx(plan.saving, abs=1e-3)
    block = plan.blocks[0]
    assert kept["blocks"][0] == {
        "start": block.start.isoformat(),
        "end": (block.start + timedelta(hours=block.hours)).isoformat(),
        "power": 5,
        "target_soc": pytest.approx(block.target_soc, abs=1e-3),
    }


def fill(records, load=1.0):
    """Add real values for both days. Prices are those the plan expected."""
    prices = {NOON + i * QUARTER: 1.0 if i < 8 else 10.0 for i in range(-48, 144)}
    for day in (DAY, NEXT):
        records.observe(day_start(day, PRAGUE), 0.3, prices, None)
    history = History(
        hours(DAY, load) | hours(NEXT, load),
        {},
        solar_kwh=hours(DAY, 0.0) | hours(NEXT, 0.0),
    )
    records.add_actual(NEXT + timedelta(days=1), history, **CLEAN)


def test_simulation_matches_the_plan_if_everything_comes_true():
    records = Records(PRAGUE)
    plan = planned(NOON, 144, records)
    assert plan.blocks
    assert records.simulate(DAY) is None
    fill(records)
    result = records.simulate(DAY)
    assert result["cost_with_plan"] == pytest.approx(plan.cost, abs=0.01)
    assert result["cost_without_grid_charging"] == pytest.approx(
        plan.cost_without, abs=0.01
    )
    assert result["saving"] == pytest.approx(plan.saving, abs=0.01)


def test_simulation_uses_the_real_load():
    records = Records(PRAGUE)
    plan = planned(NOON, 144, records)
    fill(records, load=0.0)
    assert records.simulate(DAY)["saving"] < plan.saving - 1
    records.days[NEXT.isoformat()]["load"][5] = None
    assert records.simulate(DAY) is None


def test_simulation_needs_the_sell_price_only_if_the_plan_used_it():
    records = Records(PRAGUE)
    planned(NOON, 144, records, uses_sell_price=True)
    fill(records)
    assert records.simulate(DAY) is None


def test_size_limit_and_export():
    records = Records(PRAGUE)
    for n in range(MAX_DAYS + 30):
        now = NOON + n * 24 * HOUR
        day = now.date()
        prices = dict.fromkeys(day_times(day, PRAGUE, QUARTER), 12.3456)
        for quarter in range(96):
            moment = day_start(day, PRAGUE) + quarter * QUARTER
            records.observe(moment, 0.123, prices, prices)
        forecast(records, now, day + timedelta(days=1), (1.2345,) * 24)
        planned(now, 132, records, price=lambda i: 1 + i % 2, steps=5)
        records.add_actual(day, History(hours(day - HOUR * 24, 1.2345), {}), **CLEAN)
        records.prune()
    assert len(records.days) == MAX_DAYS
    assert len(json.dumps(records.days)) < 1_000_000
    restored = Records(PRAGUE, json.loads(json.dumps(records.days)))
    assert restored.export() == records.export()
    day = sorted(records.days)[10]
    assert records.export()[day]["load_error"] == pytest.approx(0)
