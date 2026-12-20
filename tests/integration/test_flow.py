import json
from pathlib import Path

from homeassistant.data_entry_flow import FlowResultType

from custom_components.grid_charge_planner import const
from custom_components.grid_charge_planner.config_flow import (
    BATTERY_SCHEMA,
    EXTRAS_SCHEMA,
    PLANNING_SCHEMA,
    _inputs_schema,
)

from .conftest import OPTIONS

INPUTS = {k: v for k, v in OPTIONS.items() if k in list(OPTIONS)[:7]} | {
    "weather": ["weather.home"]
}
BATTERY = {k: v for k, v in OPTIONS.items() if k not in INPUTS}
TRANSLATIONS = Path(const.__file__).parent / "translations"


async def test_setup(house):
    flow = house.hass.config_entries.flow
    result = await flow.async_init(const.DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.FORM

    async def submit(values):
        return await flow.async_configure(result["flow_id"], values)

    answer = await submit(INPUTS | {"buy_price": "sensor.soc"})
    assert answer["errors"] == {"buy_price": "no_prices"}
    assert (await submit(INPUTS | {"pv_forecast": []}))["errors"]
    assert (await submit(INPUTS))["step_id"] == "battery"
    answer = await submit(BATTERY | {"reserve_soc": 90, "max_grid_soc": 50})
    assert answer["errors"] == {"base": "battery"}
    assert (await submit(BATTERY))["step_id"] == "extras"
    answer = await submit({"solar_delay": "input_boolean.delay"})
    assert answer["errors"] == {"solar_delay_end": "delay_end"}
    answer = await submit({})
    assert answer["type"] is FlowResultType.CREATE_ENTRY
    assert answer["options"].items() >= (OPTIONS | INPUTS).items()
    await house.settle()


async def test_options(house):
    await house.add_history()
    entry = await house.set_up(charger_power="sensor.charger")
    flow = house.hass.config_entries.options

    async def open_step(step):
        result = await flow.async_init(entry.entry_id)
        assert result["type"] is FlowResultType.MENU
        assert step in result["menu_options"]
        return await flow.async_configure(result["flow_id"], {"next_step_id": step})

    form = await open_step("planning")
    answer = await flow.async_configure(form["flow_id"], {"charge_levels": "2, x"})
    assert answer["errors"] == {"charge_levels": "levels"}
    answer = await flow.async_configure(form["flow_id"], {"charge_levels": "2, 4"})
    assert answer["type"] is FlowResultType.CREATE_ENTRY
    await house.settle()
    assert entry.runtime_data.planner_options.charge_levels_kw == (2, 4)
    assert entry.options["load_energy"] == "sensor.load"

    form = await open_step("extras")
    await flow.async_configure(form["flow_id"], {})
    await house.settle()
    assert "charger_power" not in entry.options


async def test_every_text_is_translated(house):
    schemas = {
        "inputs": await _inputs_schema(house.hass),
        "battery": BATTERY_SCHEMA,
        "extras": EXTRAS_SCHEMA,
        "planning": PLANNING_SCHEMA,
    }
    for language in ("en", "cs"):
        texts = json.loads((TRANSLATIONS / f"{language}.json").read_text("utf-8"))
        for step, schema in schemas.items():
            names = texts["options"]["step"][step]["data"]
            assert set(names) == {str(key) for key in schema.schema}
        states = texts["entity"]["sensor"]["status"]["state"]
        assert list(states) == const.STATUSES
