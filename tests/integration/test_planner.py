from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.grid_charge_planner import coordinator as module
from custom_components.grid_charge_planner.diagnostics import (
    async_get_config_entry_diagnostics,
)

HOUR = timedelta(hours=1)


async def move(house, freezer, delta):
    freezer.tick(delta)
    async_fire_time_changed(house.hass, dt_util.utcnow())
    await house.settle()


async def test_plan(house):
    await house.add_history()
    entry = await house.set_up()
    assert house.state("status").state == "ok"
    assert float(house.state("expected_load_today").state) == pytest.approx(24, abs=0.1)
    start = dt_util.parse_datetime(house.state("next_charge_start").state)
    end = dt_util.parse_datetime(house.state("next_charge_end").state)
    assert start >= house.midnight + 2 * HOUR
    assert end <= house.midnight + 5 * HOUR
    assert float(house.state("expected_saving").state) > 10
    assert house.state("expected_saving").attributes["unit_of_measurement"] == "Kč"
    assert float(house.state("planned_grid_charging").state) > 5
    assert house.state("planned_action").state == "normal"
    attributes = house.state("status").attributes
    assert attributes["limited_by"] == "buy_price"
    assert (
        attributes["plan_until"]
        == (house.midnight + 24 * HOUR).astimezone(dt_util.UTC).isoformat()
    )
    # Two forecasts of 100 Wh are added up.
    slot = entry.runtime_data.data.slots[9 * 4]
    assert slot.pv_kwh == pytest.approx(0.05)
    assert slot.sell == 8
    diagnostics = await async_get_config_entry_diagnostics(house.hass, entry)
    assert len(diagnostics["plan"]["steps"]) == 96


async def test_never_calls_a_service_that_changes_something(house):
    await house.add_history()
    calls = []
    house.hass.bus.async_listen("call_service", lambda e: calls.append(e.data))
    await house.set_up()
    assert {(c["domain"], c["service"]) for c in calls} == {
        ("weather", "get_forecasts")
    }


async def test_follows_the_plan_without_solving_again(house, freezer):
    await house.add_history()
    with patch.object(module, "Planner", wraps=module.Planner) as planner:
        await house.set_up()
        assert planner.call_count == 1
        await move(house, freezer, timedelta(minutes=15))
        assert planner.call_count == 1
        house.set_prices(days=2)
        await house.settle()
        # Home Assistant joins updates that follow within a few seconds.
        await move(house, freezer, timedelta(seconds=30))
        assert planner.call_count == 2
    assert house.state("status").attributes["limited_by"] is None


@pytest.mark.parametrize(
    ("entity_id", "status"),
    [
        ("sensor.buy", "buy_price"),
        ("sensor.sell", "sell_price"),
        ("sensor.soc", "battery_soc"),
        ("weather.home", "temperature"),
    ],
)
async def test_missing_input_removes_the_plan(house, freezer, entity_id, status):
    await house.add_history()
    await house.set_up()
    assert house.state("status").state == "ok"
    house.hass.states.async_set(entity_id, "unavailable")
    await house.settle()
    await move(house, freezer, timedelta(minutes=15))
    assert house.state("status").state == status
    assert house.state("planned_action").state == "unavailable"
    assert house.state("expected_saving").state == "unavailable"


async def test_old_values_are_not_used(house, freezer):
    await house.add_history()
    await house.set_up()
    await move(house, freezer, 4 * HOUR)
    assert house.state("status").state == "battery_soc"
    await move(house, freezer, 21 * HOUR)
    house.set_soc("40")
    await move(house, freezer, timedelta(minutes=15))
    assert house.state("status").state == "buy_price"


async def test_pv_forecast_missing(house):
    house.pv = {}
    await house.add_history()
    await house.set_up()
    assert house.state("status").state == "pv_forecast"


async def test_too_little_history(house):
    await house.add_history(days=5)
    await house.set_up()
    assert house.state("status").state == "load_history"
    assert house.state("expected_load_today").state == "unknown"


async def test_delayed_solar_charging(house, freezer):
    states = house.hass.states
    await house.add_history()
    states.async_set("input_boolean.delay", "off")
    states.async_set("input_datetime.end", "2026-12-18 12:00:00")
    entry = await house.set_up(
        solar_delay="input_boolean.delay", solar_delay_end="input_datetime.end"
    )

    def blocked():
        slots = entry.runtime_data.data.slots
        return sum(slot.pv_charge_below == pytest.approx(0.21) for slot in slots)

    assert blocked() == 0
    states.async_set("input_boolean.delay", "on")
    await house.settle()
    assert blocked() == 12 * 4
    freezer.tick(60)
    # The script moves the end. A time of day works too.
    states.async_set("input_datetime.end", "10:30:00")
    await house.settle()
    await move(house, freezer, timedelta(minutes=14))
    assert blocked() == 10 * 4 + 2 - 1
    states.async_set("input_datetime.end", "2026-12-17 12:00:00")
    await house.settle()
    await move(house, freezer, timedelta(minutes=15))
    assert house.state("status").state == "solar_delay_end"
    states.async_set("input_boolean.delay", "unavailable")
    await move(house, freezer, timedelta(minutes=15))
    assert house.state("status").state == "solar_delay"


async def test_car_charging_is_removed_from_history(house):
    evenings = {day * 24 + 20: 4.0 for day in range(0, 20, 2)}
    await house.add_history(charger=evenings)
    options = {"charger_power": "sensor.charger", "charger_idle_power": 1.5}
    entry = await house.set_up(**options)
    assert entry.runtime_data.model.mean_kwh == pytest.approx(24)


async def test_unload(house):
    await house.add_history()
    entry = await house.set_up()
    assert await house.hass.config_entries.async_unload(entry.entry_id)
    assert house.state("status").state == "unavailable"
