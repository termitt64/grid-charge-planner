from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from custom_components.grid_charge_planner.core.records import Records
from custom_components.grid_charge_planner.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .test_planner import HOUR, move


async def next_day(house, freezer, **history):
    """Go to 00:12 of the next day, with statistics for the day before."""
    await move(house, freezer, timedelta(hours=23, minutes=50))
    house.set_soc("30")
    house.midnight += 24 * HOUR
    await house.add_history(days=21, **history)
    await move(house, freezer, timedelta(minutes=22))


async def test_error_sensors(house, freezer):
    await house.add_history()
    entry = await house.set_up(solar_energy="sensor.solar")
    assert house.state("load_forecast_error_yesterday").state == "unknown"
    assert house.state("solar_forecast_error_yesterday").state == "unknown"
    await next_day(house, freezer, last_day=1.5)
    load = house.state("load_forecast_error_yesterday")
    # The forecast for the first day was never made on the day before.
    assert load.state == "unknown"
    house.set_prices(days=2)
    await next_day(house, freezer, last_day=1.5)
    load = house.state("load_forecast_error_yesterday")
    assert load.attributes["actual"] == pytest.approx(36)
    assert float(load.state) == pytest.approx(
        load.attributes["forecast"] - 36, abs=0.02
    )
    assert len(load.attributes["hourly_actual"]) == 24
    solar = house.state("solar_forecast_error_yesterday")
    # 8 hours of 2 x 100 Wh were forecast, 24 hours of 50 Wh were measured.
    assert float(solar.state) == pytest.approx(1.6 - 1.2)
    result = await async_get_config_entry_diagnostics(house.hass, entry)
    days = sorted(result["records"])
    assert result["records"][days[1]]["load_error"] == pytest.approx(
        float(load.state), abs=0.01
    )
    assert result["records"][days[0]]["plan"]["blocks"]


async def test_no_solar_sensor_without_the_input(house):
    await house.add_history()
    await house.set_up()
    assert house.state("solar_forecast_error_yesterday") is None
    assert house.state("load_forecast_error_yesterday").state == "unknown"


async def test_records_survive_a_reload_and_are_removed_with_the_planner(
    house, hass_storage
):
    await house.add_history()
    entry = await house.set_up()
    before = entry.runtime_data.records.days
    assert len(before) == 2
    assert await house.hass.config_entries.async_reload(entry.entry_id)
    await house.settle()
    key = f"grid_charge_planner.{entry.entry_id}"
    assert hass_storage[key]["data"] == before
    assert entry.runtime_data.records.days == before
    await house.hass.config_entries.async_remove(entry.entry_id)
    assert key not in hass_storage


async def test_records_are_saved_every_hour_and_at_shutdown(
    house, freezer, hass_storage
):
    await house.add_history()
    entry = await house.set_up()
    key = f"grid_charge_planner.{entry.entry_id}"
    assert key not in hass_storage
    await move(house, freezer, timedelta(minutes=13))
    assert hass_storage[key]["data"]
    house.set_soc("77")
    await move(house, freezer, timedelta(minutes=4))
    await house.hass.async_stop()
    today = dt_util.now().date().isoformat()
    assert 0.77 in hass_storage[key]["data"][today]["soc"]


async def test_planning_continues_if_recording_fails(house, freezer):
    await house.add_history()
    with (
        patch.object(Records, "add_plan", side_effect=RuntimeError),
        patch.object(Records, "observe", side_effect=RuntimeError),
        patch.object(Store, "async_save", side_effect=OSError),
    ):
        await house.set_up()
        assert house.state("status").state == "ok"
        await move(house, freezer, timedelta(minutes=15))
        assert house.state("status").state == "ok"


async def test_unreadable_records_are_not_overwritten(house, freezer):
    await house.add_history()
    with (
        patch.object(Store, "async_load", side_effect=OSError),
        patch.object(Store, "async_save", autospec=True) as save,
        patch.object(Store, "async_delay_save", autospec=True) as delay_save,
    ):
        entry = await house.set_up()
        await move(house, freezer, timedelta(minutes=15))
        assert house.state("status").state == "ok"
        assert house.state("load_forecast_error_yesterday").state == "unknown"
        result = await async_get_config_entry_diagnostics(house.hass, entry)
        assert result["records"] is None
        assert await house.hass.config_entries.async_unload(entry.entry_id)
    # Other parts of Home Assistant save their own files.
    saved = {call.args[0].key for call in save.mock_calls + delay_save.mock_calls}
    assert not any(key.startswith("grid_charge_planner") for key in saved)
