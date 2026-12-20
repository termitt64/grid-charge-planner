import asyncio
from datetime import timedelta

import pytest
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from custom_components.grid_charge_planner import weather as module
from custom_components.grid_charge_planner.const import DOMAIN, ISSUE_NO_WEATHER
from custom_components.grid_charge_planner.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .conftest import OPTIONS
from .test_flow import INPUTS
from .test_planner import HOUR, move

QUARTER = timedelta(minutes=15)
PLANNED = ("ok", "no_charge")
NO_WEATHER = {k: v for k, v in INPUTS.items() if k != "weather"}


def issue(house):
    return ir.async_get(house.hass).async_get_issue(DOMAIN, ISSUE_NO_WEATHER)


async def merged(house, *selection):
    forecasts = module.WeatherForecasts(house.hass, {"weather": list(selection)})
    return forecasts, await forecasts.async_update()


async def test_merges_overlapping_sources_and_units(house):
    house.add_weather("home", 10.0, range(30))
    house.add_weather("other", 68.0, range(20, 48), "°F")
    _, result = await merged(house)
    values = [round(value, 3) for value in result.values()]
    assert values == [10.0] * 20 + [15.0] * 10 + [20.0] * 18


@pytest.mark.parametrize("failure", [HomeAssistantError("x"), RuntimeError("x"), {}])
async def test_one_failing_source_does_not_affect_the_others(house, failure):
    house.add_weather("other", 20.0)
    house.weather["weather.other"] = failure
    _, result = await merged(house)
    assert set(result.values()) == {6.0}


async def test_hanging_source_does_not_block_the_others(house, freezer):
    house.add_weather("other", 20.0)
    house.weather["weather.other"] = "hang"
    task = house.hass.async_create_task(merged(house))
    for _ in range(10):
        await asyncio.sleep(0)
    assert not task.done()
    # The event loop uses the frozen clock, so the timeout needs a push.
    freezer.tick(module.FETCH_TIMEOUT + 1)
    _, result = await task
    assert set(result.values()) == {6.0}


async def test_selection(house):
    house.add_weather("other", 20.0)
    house.hass.states.async_set("weather.daily", "sunny", {"supported_features": 1})
    _, every = await merged(house)
    _, one = await merged(house, "weather.other")
    assert set(every.values()) == {13.0}
    assert set(one.values()) == {20.0}
    assert module.selected_weather({"weather": "weather.home"}) == ["weather.home"]
    for empty in ({}, {"weather": []}, {"weather": None}):
        assert module.weather_entities(house.hass, empty) == [
            "weather.home",
            "weather.other",
        ]


async def test_forecast_that_is_over_counts_as_failed(house):
    house.add_weather("old", 20.0, range(-24, -1))
    _, result = await merged(house, "weather.old")
    assert result == {}


async def test_last_forecast_is_used_for_twelve_hours(house, freezer):
    forecasts, first = await merged(house)
    house.weather["weather.home"] = HomeAssistantError("x")
    freezer.tick(12 * HOUR)
    assert await forecasts.async_update() == first
    source = forecasts.diagnostics()["sources"]["weather.home"]
    assert source["used"]
    assert source["age_minutes"] == 720
    freezer.tick(60)
    assert await forecasts.async_update() == {}
    assert not forecasts.diagnostics()["sources"]["weather.home"]["used"]
    house.add_weather("home", 3.0)
    assert set((await forecasts.async_update()).values()) == {3.0}


async def test_plan_survives_an_outage(house, freezer):
    """An old entry stored one entity ID."""
    assert OPTIONS["weather"] == "weather.home"
    await house.add_history()
    entry = await house.set_up()
    assert house.state("status").state in PLANNED
    house.hass.states.async_set("weather.home", "unavailable")
    house.weather["weather.home"] = HomeAssistantError("x")
    await house.settle()
    await move(house, freezer, QUARTER)
    assert house.state("status").state in PLANNED
    assert entry.options["weather"] == "weather.home"
    result = await async_get_config_entry_diagnostics(house.hass, entry)
    assert result["weather"]["selected"] == ["weather.home"]
    assert result["weather"]["sources"]["weather.home"]["age_minutes"] == 15
    assert result["weather"]["failing_since"]


async def test_warning_after_an_hour_until_recovery(house, freezer):
    await house.add_history()
    house.weather["weather.home"] = HomeAssistantError("x")
    entry = await house.set_up()
    assert house.state("status").state == "temperature"
    await move(house, freezer, 3 * QUARTER)
    assert issue(house) is None
    await move(house, freezer, QUARTER)
    assert issue(house).translation_key == ISSUE_NO_WEATHER
    house.add_weather("home")
    await move(house, freezer, QUARTER)
    assert issue(house) is None
    assert house.state("status").state in PLANNED

    house.weather["weather.home"] = HomeAssistantError("x")
    await move(house, freezer, QUARTER)
    await move(house, freezer, HOUR)
    assert issue(house)
    # The last forecast still gives a plan.
    assert house.state("status").state in PLANNED
    assert await house.hass.config_entries.async_unload(entry.entry_id)
    assert issue(house) is None


async def test_without_a_selection_a_new_entity_is_used_at_once(house):
    await house.add_history()
    house.hass.states.async_remove("weather.home")
    entry = await house.set_up(weather=[])
    assert house.state("status").state == "temperature"
    house.add_weather("new")
    await house.settle()
    result = entry.runtime_data.weather.diagnostics()
    assert result["selected"] == "all"
    assert result["sources"]["weather.new"]["used"]


async def test_setup_needs_a_forecast(house):
    flow = house.hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": "user"})

    async def submit(values):
        return await flow.async_configure(result["flow_id"], values)

    error = {"weather": "no_weather_forecast"}
    house.weather["weather.home"] = HomeAssistantError("x")
    assert (await submit(INPUTS))["errors"] == error
    assert (await submit(NO_WEATHER))["errors"] == error
    house.hass.states.async_remove("weather.home")
    assert (await submit(NO_WEATHER))["errors"] == error
    house.add_weather("other")
    house.weather["weather.broken"] = HomeAssistantError("x")
    both = NO_WEATHER | {"weather": ["weather.broken", "weather.other"]}
    assert (await submit(both))["step_id"] == "battery"


async def test_clearing_the_selection_stores_all(house):
    await house.add_history()
    entry = await house.set_up()
    flow = house.hass.config_entries.options
    menu = await flow.async_init(entry.entry_id)
    form = await flow.async_configure(menu["flow_id"], {"next_step_id": "inputs"})
    (field,) = [key for key in form["data_schema"].schema if key == "weather"]
    assert field.description["suggested_value"] == ["weather.home"]
    answer = await flow.async_configure(form["flow_id"], NO_WEATHER)
    assert answer["type"] is FlowResultType.CREATE_ENTRY
    await house.settle()
    assert "weather" not in entry.options
    assert entry.runtime_data.weather.diagnostics()["selected"] == "all"
    assert house.state("status").state in PLANNED
