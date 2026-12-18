import itertools
import random
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from core.battery import HOLD, NORMAL, Action, Battery, Slot, simulate_slot
from core.load_model import DayLoad, fit_load_model
from core.planner import Planner, PlannerOptions, make_plan

T0 = datetime(2026, 12, 18, tzinfo=UTC)
IDEAL = Battery(10, reserve_soc=0.1, charge_efficiency=1, discharge_efficiency=1)


def slots(buy, load=1.0, pv=0.0, hours=1.0, sell=0.0):
    n = len(buy)
    load = load if isinstance(load, list) else [load] * n
    pv = pv if isinstance(pv, list) else [pv] * n
    return [
        Slot(T0 + timedelta(hours=i * hours), hours, load[i], pv[i], buy[i], sell)
        for i in range(n)
    ]


def test_core_does_not_import_home_assistant():
    root = Path(__file__).resolve().parents[1] / "custom_components"
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "import core.planner, core.load_model;"
        "sys.exit(any(m.split('.')[0] == 'homeassistant' for m in sys.modules))"
    )
    path = str(root / "grid_charge_planner")
    subprocess.run([sys.executable, "-c", code, path], check=True)  # noqa: S603


def test_discharge_covers_load_and_respects_reserve():
    slot = slots([5.0], load=3.0)[0]
    assert simulate_slot(IDEAL, slot, NORMAL, 5.0) == pytest.approx((2.0, 0.0, 0.0))
    assert simulate_slot(IDEAL, slot, NORMAL, 2.0) == pytest.approx((1.0, 10.0, 0.0))


def test_soc_below_reserve_is_not_discharged_or_raised():
    slot = slots([5.0], load=3.0)[0]
    assert simulate_slot(IDEAL, slot, NORMAL, 0.5) == pytest.approx((0.5, 15.0, 0.0))


def test_losses():
    battery = Battery(10, charge_efficiency=0.5, discharge_efficiency=0.5)
    slot = slots([2.0], load=0.0)[0]
    after, cost, grid = simulate_slot(battery, slot, Action(charge_kw=2), 1.0)
    assert (after, cost, grid) == pytest.approx((3.0, 8.0, 2.0))
    after, cost, _ = simulate_slot(battery, slots([2.0])[0], NORMAL, 5.0)
    assert (after, cost) == pytest.approx((3.0, 0.0))


def test_pv_surplus_charges_then_exports():
    slot = slots([5.0], load=1.0, pv=4.0, sell=2.0)[0]
    assert simulate_slot(IDEAL, slot, NORMAL, 9.0) == pytest.approx((10.0, -4.0, 0.0))


def test_full_battery_discharges_again_while_charging_is_on():
    slot = slots([5.0])[0]
    charge = Action(charge_kw=5)
    assert simulate_slot(IDEAL, slot, charge, 10.0) == simulate_slot(
        IDEAL, slot, NORMAL, 10.0
    )
    # Full after half of the slot: grid covers half the load, battery the rest.
    after, cost, grid = simulate_slot(IDEAL, slot, charge, 7.5)
    assert (after, cost, grid) == pytest.approx((9.5, 5 * 3.0, 2.5))


def test_hold_keeps_energy():
    assert simulate_slot(IDEAL, slots([5.0])[0], HOLD, 5.0) == pytest.approx(
        (5.0, 5.0, 0.0)
    )


def test_charges_in_cheapest_slot_only():
    plan = make_plan(
        IDEAL,
        slots([3, 1, 3, 10, 10], load=[0, 0, 0, 2, 2]),
        0.1,
        PlannerOptions(charge_levels_kw=(5,), end_value_per_kwh=0),
    )
    assert [b.start.hour for b in plan.blocks] == [1]
    assert plan.cost == pytest.approx(5.0)
    assert plan.saving == pytest.approx(35.0)


def test_no_charging_at_flat_price_or_when_pv_is_enough():
    lossy = Battery(10)
    assert not make_plan(lossy, slots([5.0] * 24), 0.1).blocks
    sunny = slots([1] * 4 + [5] * 8, load=0.5, pv=[0] * 4 + [3] * 8)
    options = PlannerOptions(end_value_per_kwh=0)
    assert not make_plan(lossy, sunny, 0.5, options).blocks


def test_min_saving_and_wear_cost_suppress_small_gains():
    s = slots([4.0, 5.0], load=[0.0, 1.0])
    small = {"charge_levels_kw": (1.0,), "end_value_per_kwh": 0}
    assert make_plan(IDEAL, s, 0.1, PlannerOptions(**small)).blocks
    for extra in ({"min_saving": 2.0}, {"wear_cost_per_kwh": 1.5}):
        plan = make_plan(IDEAL, s, 0.1, PlannerOptions(**small, **extra))
        assert not plan.blocks
        assert plan.saving == pytest.approx(0)


def test_switch_cost_joins_blocks():
    s = slots([1, 1.1, 1, 1.1, 1, 9, 9, 9], load=[0] * 5 + [1] * 3)
    common = {"charge_levels_kw": (1.0,), "end_value_per_kwh": 0}
    split = make_plan(IDEAL, s, 0.1, PlannerOptions(**common)).blocks
    joined = make_plan(IDEAL, s, 0.1, PlannerOptions(**common, switch_cost=1)).blocks
    assert len(split) == 3
    assert len(joined) == 1


def test_planner_can_continue_from_a_later_slot():
    s = slots([1, 2, 1, 9, 9, 9])
    options = PlannerOptions(end_value_per_kwh=0)
    planner = Planner(IDEAL, s, options)
    whole = planner.plan(0.3)
    later = planner.plan(whole.steps[1].soc_after, first=2)
    assert later.steps == whole.steps[2:]
    again = make_plan(IDEAL, s[2:], whole.steps[1].soc_after, options)
    assert later.cost == pytest.approx(again.cost)
    with pytest.raises(ValueError, match="first"):
        planner.plan(0.3, first=6)


def test_continuing_the_active_charge_costs_no_switch():
    options = PlannerOptions(
        charge_levels_kw=(1.0,), switch_cost=3, end_value_per_kwh=0
    )
    planner = Planner(IDEAL, slots([1, 4], load=[0, 1]), options)
    assert not planner.plan(0.1).blocks
    assert planner.plan(0.1, current=Action(charge_kw=1.0)).blocks


def test_max_grid_soc_is_respected():
    battery = Battery(10, max_grid_soc=0.6)
    plan = make_plan(battery, slots([0.1] * 6 + [20] * 10), 0.1)
    assert plan.blocks
    assert max(step.soc_after for step in plan.steps) <= 0.6 + 1e-9


def test_quarter_hour_slots():
    s = slots([1] * 8 + [10] * 8, load=0.25, hours=0.25)
    plan = make_plan(IDEAL, s, 0.1, PlannerOptions(charge_levels_kw=(4,)))
    assert sum(step.grid_kwh for step in plan.steps) == pytest.approx(
        sum(b.hours * b.charge_kw for b in plan.blocks), abs=1
    )
    assert all(s.grid_kwh <= 1 + 1e-9 for s in plan.steps)


@pytest.mark.parametrize("seed", range(6))
def test_matches_brute_force(seed):
    rng = random.Random(seed)  # noqa: S311
    s = slots(
        [rng.uniform(1, 12) for _ in range(7)],
        load=[rng.uniform(0, 2) for _ in range(7)],
        pv=[rng.choice([0, 0, 2]) for _ in range(7)],
        sell=0.5,
    )
    battery = Battery(6)
    options = PlannerOptions(
        charge_levels_kw=(2.5,), allow_hold=True, end_value_per_kwh=3, soc_steps=201
    )
    best = float("inf")
    for actions in itertools.product((NORMAL, HOLD, Action(charge_kw=2.5)), repeat=7):
        stored, total = 1.5, 0.0
        for slot, action in zip(s, actions, strict=True):
            stored, cost, _ = simulate_slot(battery, slot, action, stored)
            total += cost
        usable = max(0, stored - battery.reserve_kwh) * battery.discharge_efficiency
        best = min(best, total - 3 * usable)
    cost = make_plan(battery, s, 0.25, options).cost
    assert best - 1e-9 <= cost <= best + 0.1


def test_invalid_input():
    with pytest.raises(ValueError, match="capacity"):
        Battery(0)
    with pytest.raises(ValueError, match="reserve_soc"):
        Battery(10, reserve_soc=0.9, max_grid_soc=0.5)
    with pytest.raises(ValueError, match="slot"):
        make_plan(IDEAL, [], 0.5)
    with pytest.raises(ValueError, match="soc"):
        make_plan(IDEAL, slots([1]), 50)


def test_load_model_learns_temperature():
    days = [DayLoad(((10 + 2 * (16 - t)) / 24,) * 24, t) for t in range(-5, 16)]
    model = fit_load_model(days)
    assert sum(model.predict(-10)) == pytest.approx(62)
    assert sum(model.predict(25)) == pytest.approx(10)
    assert sum(model.predict(None)) == pytest.approx(32)


def test_load_model_skips_gaps():
    good = [DayLoad((1.0,) * 24, 5.0)] * 14
    gap = DayLoad((None, *(0.0,) * 23), 5.0)
    assert sum(fit_load_model([*good, gap]).predict(5)) == pytest.approx(24)
    with pytest.raises(ValueError, match="complete days"):
        fit_load_model(good[:-1])


def test_load_model_shape():
    day = DayLoad((0.0,) * 18 + (2.0,) + (0.0,) * 5, 10.0)
    assert fit_load_model([day] * 14).predict(10)[18] == pytest.approx(2)
