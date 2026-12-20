"""A simulated Home Assistant with made-up data."""

import asyncio
from datetime import timedelta

import pytest
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    mock_integration,
    mock_platform,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.grid_charge_planner.const import DOMAIN

NOW = "2026-12-18 00:00:10+01:00"
HOUR = timedelta(hours=1)
CHEAP = range(2, 5)
OPTIONS = {
    "load_energy": "sensor.load",
    "battery_soc": "sensor.soc",
    "outdoor_temperature": "sensor.outdoor",
    "weather": "weather.home",
    "buy_price": "sensor.buy",
    "sell_price": "sensor.sell",
    "pv_forecast": ["solar1", "solar2"],
    "capacity": 10.0,
    "reserve_soc": 10,
    "max_grid_soc": 100,
    "max_charge_power": 5.0,
    "max_discharge_power": 5.0,
    "charge_efficiency": 95,
    "discharge_efficiency": 90,
}


class House:
    """The inputs of the planner."""

    def __init__(self, hass):
        self.hass = hass
        self.midnight = dt_util.start_of_local_day()
        self.weather = {}
        self.pv = {
            (self.midnight + timedelta(days=d, hours=h)).isoformat(): 100
            for d in (0, 1)
            for h in range(8, 16)
        }

    def set_prices(self, days=1, **changes):
        for name, sell in (("buy", 0), ("sell", 4)):
            attributes = {
                (self.midnight + i * HOUR).isoformat(): (2 if i % 24 in CHEAP else 9)
                - (sell and 1)
                for i in range(days * 24)
            }
            attributes["unit_of_measurement"] = "Kč/kWh"
            self.hass.states.async_set(f"sensor.{name}", "9", attributes | changes)

    def set_soc(self, value):
        self.hass.states.async_set("sensor.soc", value, {"unit_of_measurement": "%"})

    def state(self, name):
        return self.hass.states.get(f"sensor.grid_charge_planner_{name}")

    def add_weather(self, name, temperature=6.0, hours=range(48), unit="°C"):
        """Add a source. Its behaviour can be changed later in self.weather."""
        entity_id = f"weather.{name}"
        self.weather[entity_id] = {
            (self.midnight + i * HOUR).isoformat(): temperature for i in hours
        }
        attributes = {"temperature_unit": unit, "supported_features": 2}
        self.hass.states.async_set(entity_id, "sunny", attributes)
        return entity_id

    async def forecasts(self, call):
        (entity_id,) = call.data["entity_id"]
        source = self.weather[entity_id]
        if isinstance(source, Exception):
            raise source
        if source == "hang":
            await asyncio.sleep(3600)
        items = [{"datetime": t, "temperature": v} for t, v in source.items()]
        return {entity_id: {"forecast": items}}

    async def add_history(self, days=20, charger=None, last_day=1.0):
        start = dt_util.as_utc(self.midnight) - timedelta(days=days)
        total = 0.0
        solar = 0.0
        series = {"load": [], "outdoor": [], "charger": [], "solar": []}
        for i in range(days * 24):
            hour = start + i * HOUR
            extra = (charger or {}).get(i, 0.0)
            total += (last_day if i >= (days - 1) * 24 else 1.0) + extra
            solar += 0.05
            series["load"].append({"start": hour, "state": total, "sum": total})
            series["solar"].append({"start": hour, "state": solar, "sum": solar})
            series["outdoor"].append({"start": hour, "mean": 5.0 + i // 24 % 3})
            series["charger"].append({"start": hour, "mean": 1500 + 1000 * extra})
        for name, unit, unit_class in (
            ("load", "kWh", "energy"),
            ("outdoor", "°C", "temperature"),
            ("charger", "W", "power"),
            ("solar", "kWh", "energy"),
        ):
            is_sum = unit_class == "energy"
            mean = StatisticMeanType.NONE if is_sum else StatisticMeanType.ARITHMETIC
            async_import_statistics(
                self.hass,
                {
                    "has_sum": is_sum,
                    "mean_type": mean,
                    "name": None,
                    "source": "recorder",
                    "statistic_id": f"sensor.{name}",
                    "unit_class": unit_class,
                    "unit_of_measurement": unit,
                },
                series[name],
            )
        await async_wait_recording_done(self.hass)

    async def set_up(self, **options):
        entry = MockConfigEntry(
            domain=DOMAIN, title="Grid Charge Planner", options=OPTIONS | options
        )
        entry.add_to_hass(self.hass)
        assert await self.hass.config_entries.async_setup(entry.entry_id)
        await self.settle()
        return entry

    async def settle(self):
        await self.hass.async_block_till_done(wait_background_tasks=True)


@pytest.fixture
async def house(
    recorder_mock,  # noqa: ARG001 (must come before hass)
    enable_custom_integrations,  # noqa: ARG001
    hass,
    freezer,
):
    await hass.config.async_set_time_zone("Europe/Prague")
    freezer.move_to(NOW)
    result = House(hass)

    class Energy:
        @staticmethod
        async def async_get_solar_forecast(_hass, _entry_id):
            return {"wh_hours": result.pv}

    mock_integration(hass, MockModule("test_solar"))
    mock_platform(hass, "test_solar.energy", Energy)
    for entry_id in OPTIONS["pv_forecast"]:
        MockConfigEntry(
            domain="test_solar",
            entry_id=entry_id,
            title=entry_id,
            state=ConfigEntryState.LOADED,
        ).add_to_hass(hass)
    hass.services.async_register(
        "weather",
        "get_forecasts",
        result.forecasts,
        schema=cv.make_entity_service_schema({"type": str}),
        supports_response=SupportsResponse.ONLY,
    )
    result.add_weather("home")
    result.set_prices()
    result.set_soc("30")
    return result
