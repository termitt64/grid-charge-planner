from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from core.battery import NORMAL, Action, Battery, Slot, simulate_slot
from core.inputs import (
    HOUR,
    QUARTER,
    History,
    build_days,
    build_horizon,
    day_temperature,
    forecast_day,
    merge_forecasts,
    parse_prices,
    pv_lookup,
    remove_charger,
)
from core.load_model import LoadModel
from core.planner import PlannerOptions, make_plan

PRAGUE = ZoneInfo("Europe/Prague")
T0 = datetime(2026, 12, 17, 23, tzinfo=UTC)  # local midnight
DAY = date(2026, 12, 18)
FLAT = (0.4,) * 24


def hourly(start, values):
    return {start + i * HOUR: v for i, v in enumerate(values)}


def horizon(now=T0, hours=24, **changes):
    inputs = {
        "load": {DAY: FLAT, DAY + timedelta(days=1): FLAT},
        "pv": [lambda _: 0.1],
        "buy": {T0 + i * QUARTER: 5.0 for i in range(hours * 4)},
    }
    return build_horizon(now, PRAGUE, **(inputs | changes))


def test_prices_hourly_and_quarterly():
    hour = parse_prices(
        {
            "2026-12-18T00:00:00+01:00": 3000,
            "2026-12-18T01:00:00+01:00": 4000.0,
            "unit_of_measurement": "CZK/MWh",
            "2026-12-18T02:00:00+01:00": None,
            "friendly_name": "Price",
            "2026-12-18T03:00:00+01:00": True,
        },
        0.001,
    )
    assert len(hour) == 8
    assert hour[T0 + 3 * QUARTER] == pytest.approx(3)
    assert hour[T0 + 4 * QUARTER] == pytest.approx(4)
    quarter = parse_prices({(T0 + i * QUARTER).isoformat(): i for i in range(5)})
    assert quarter == {T0 + i * QUARTER: i for i in range(5)}
    assert parse_prices({"friendly_name": "x"}) == {}


def test_prices_ignore_naive_timestamps_and_keep_gaps():
    assert parse_prices({"2026-12-18T00:00:00": 1}) == {}
    prices = parse_prices({(T0 + i * HOUR).isoformat(): 1 for i in (0, 1, 3)})
    assert T0 + 2 * HOUR not in prices


def test_prices_on_the_autumn_clock_change():
    keys = ["2026-10-25T02:00:00+02:00", "2026-10-25T02:00:00+01:00"]
    prices = parse_prices(dict(zip(keys, (1, 2), strict=True)))
    assert len(prices) == 8
    assert sorted(set(prices.values())) == [1, 2]


def test_pv_daylight_only_source():
    pv = pv_lookup(
        {
            "2026-12-18T08:40:00+01:00": 100,
            "2026-12-18T09:00:00+01:00": 400,
            "2026-12-18T11:00:00+01:00": 800,
        },
        PRAGUE,
    )
    assert pv(T0) == 0
    assert pv(T0 + 8 * HOUR) == pytest.approx(0.025)
    assert pv(T0 + 9 * HOUR + QUARTER) == pytest.approx(0.1)
    assert pv(T0 + 10 * HOUR) is None
    assert pv(T0 + 20 * HOUR) == 0
    assert pv(T0 + 30 * HOUR) is None


def test_pv_source_that_lists_the_night_has_no_implied_zeros():
    values = {(T0 + i * HOUR).isoformat(): 0 for i in range(34)}
    pv = pv_lookup(values, PRAGUE)
    assert pv(T0 + 33 * HOUR) == 0
    assert pv(T0 + 34 * HOUR) is None


def test_remove_charger():
    assert remove_charger(5.3, 7.2, 1.7, outside=False) == 0
    assert remove_charger(4.3, 7.2, 1.7, outside=False) == 4.3
    assert remove_charger(5.9, 7.2, 1.7, outside=False) == pytest.approx(0.4)
    assert remove_charger(5.9, 7.2, 1.7, outside=True) == 5.9
    assert remove_charger(0.3, 1.6, 1.7, outside=False) == 0.3
    assert remove_charger(0.2, 9.6, 1.7, outside=False) == 0.2


def test_build_days():
    load = hourly(T0 - 2 * 24 * HOUR, [1.0] * 60)
    load[T0 - 30 * HOUR] = 400.0
    load[T0 - 5 * HOUR] = 6.0
    history = History(
        load,
        hourly(T0 - 24 * HOUR, [3.0] * 24),
        {T0 - 5 * HOUR: 6.7},
    )
    first, second = build_days(history, PRAGUE, DAY, idle_kw=1.7)
    assert first.load_kwh[18] is None
    assert first.temperature is None
    assert not first.complete
    assert second.complete
    assert second.load_kwh[19] == pytest.approx(1)


def test_day_temperature_prefers_measurements():
    measured = hourly(T0, [0.0] * 12)
    forecast = hourly(T0 + 6 * HOUR, [10.0] * 18)
    assert day_temperature(DAY, PRAGUE, measured, forecast) == pytest.approx(5)
    assert day_temperature(DAY, PRAGUE, measured, {}) is None


def test_merge_forecasts_averages_the_sources_that_know_the_hour():
    first = hourly(T0, [0.0, 2.0])
    second = hourly(T0 + HOUR, [4.0, 6.0])
    assert merge_forecasts([first, second]) == hourly(T0, [0.0, 3.0, 6.0])
    assert merge_forecasts([first]) == first
    assert merge_forecasts([]) == {}


def test_forecast_day_adds_margin():
    model = LoadModel(24, 10, 1, 16, (1 / 24,) * 24)
    assert sum(forecast_day(model, 6)) == pytest.approx(24)
    assert sum(forecast_day(model, 6, 2)) == pytest.approx(26)
    assert forecast_day(model, None) is None


def test_horizon_ends_at_the_last_known_input():
    result = horizon(T0 + timedelta(minutes=20), hours=24)
    assert result.slots[0].start == T0 + QUARTER
    assert len(result.slots) == 95
    assert result.limited_by == "buy_price"
    slot = result.slots[0]
    assert (slot.hours, slot.load_kwh, slot.pv_kwh) == pytest.approx((0.25, 0.1, 0.1))


@pytest.mark.parametrize(
    ("changes", "name"),
    [
        ({"load": {DAY: None}}, "temperature"),
        ({"pv": [lambda _: 1.0, lambda _: None]}, "pv_forecast"),
        ({"buy": {}}, "buy_price"),
        ({"sell": {}}, "sell_price"),
    ],
)
def test_horizon_names_the_missing_input(changes, name):
    result = horizon(**changes)
    assert result.slots == ()
    assert result.limited_by == name


def test_horizon_stops_after_tomorrow():
    result = horizon(hours=96)
    assert len(result.slots) == 48 * 4
    assert result.limited_by is None


def test_horizon_delay():
    result = horizon(delay_until=T0 + 10 * HOUR, delay_below=0.21)
    assert result.slots[39].pv_charge_below == 0.21
    assert result.slots[40].pv_charge_below == 1.0


def test_delayed_solar_charging_exports():
    battery = Battery(10, charge_efficiency=1, discharge_efficiency=1)
    slot = Slot(T0, 1.0, 1.0, 4.0, 5.0, 2.0, pv_charge_below=0.21)
    assert simulate_slot(battery, slot, NORMAL, 5.0) == pytest.approx((5.0, -6.0, 0.0))
    assert simulate_slot(battery, slot, NORMAL, 2.0) == pytest.approx((5.0, 0.0, 0.0))
    # The battery still covers the house while the delay is active.
    dark = Slot(T0, 1.0, 1.0, 0.0, 5.0, 2.0, pv_charge_below=0.21)
    assert simulate_slot(battery, dark, NORMAL, 5.0) == pytest.approx((4.0, 0.0, 0.0))
    assert simulate_slot(battery, dark, Action(charge_kw=2), 5.0)[2] == 2


def test_plan_charges_when_the_delay_removes_solar_energy():
    def plan(below):
        slots = [
            Slot(T0 + i * HOUR, 1.0, load, pv, buy, 0.0, below)
            for i, (load, pv, buy) in enumerate([(0, 0, 1), (0, 4, 5), (4, 0, 10)])
        ]
        options = PlannerOptions(charge_levels_kw=(4,), end_value_per_kwh=0)
        return make_plan(Battery(10), slots, 0.1, options)

    assert not plan(1.0).blocks
    assert plan(0.1).blocks
