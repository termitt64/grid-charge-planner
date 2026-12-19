from datetime import timedelta

import pytest
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .test_planner import HOUR, move

NEXT = ("start", "end", "power", "target")


@pytest.fixture
def inverter(house):
    """Put the battery level on a device with a power sensor."""
    hass = house.hass
    entry = MockConfigEntry(domain="test_inverter")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("test_inverter", "1")}
    )

    def add(name, platform="test_inverter", config_entry=entry):
        registered = er.async_get(hass).async_get_or_create(
            "sensor",
            platform,
            name,
            suggested_object_id=name,
            device_id=device.id,
            config_entry=config_entry,
        )
        assert registered.entity_id == f"sensor.{name}"

    # A state without a registry entry would block its entity ID.
    hass.states.async_remove("sensor.soc")
    add("soc")
    house.set_soc("30")
    add("power")
    house.add_to_inverter = add
    hass.states.async_set("sensor.power", "100")
    return house


async def wait(house, freezer, steps, report=None):
    """Let two hours pass per step."""
    for n in range(steps):
        await move(house, freezer, 2 * HOUR - timedelta(minutes=15))
        if report:
            house.hass.states.async_set(report, str(n))
        await move(house, freezer, timedelta(minutes=15))


async def test_flat_level_is_valid_while_the_inverter_reports(inverter, freezer):
    await inverter.add_history()
    await inverter.set_up()
    await wait(inverter, freezer, 2, report="sensor.power")
    assert inverter.state("status").state in ("ok", "no_charge")
    # The level itself is still checked.
    inverter.hass.states.async_set("sensor.soc", "unavailable")
    await inverter.settle()
    await move(inverter, freezer, timedelta(minutes=15))
    assert inverter.state("status").state == "battery_soc"


@pytest.mark.parametrize("power", ["100", "unavailable"])
async def test_silent_inverter(inverter, freezer, power):
    await inverter.add_history()
    inverter.hass.states.async_set("sensor.power", power)
    await inverter.set_up()
    await wait(inverter, freezer, 1)
    assert inverter.state("status").state in ("ok", "no_charge")
    await wait(inverter, freezer, 1)
    assert inverter.state("status").state == "battery_soc"


async def test_other_integrations_on_the_device_do_not_count(inverter, freezer):
    other = MockConfigEntry(domain="test_helper")
    other.add_to_hass(inverter.hass)
    inverter.add_to_inverter("helper", "test_helper", other)
    await inverter.add_history()
    await inverter.set_up()
    await wait(inverter, freezer, 2, report="sensor.helper")
    assert inverter.state("status").state == "battery_soc"


async def test_level_without_a_device(house, freezer):
    await house.add_history()
    house.set_prices(days=2)
    await house.set_up()
    await move(house, freezer, 23 * HOUR)
    assert house.state("status").state in ("ok", "no_charge")
    await move(house, freezer, 2 * HOUR)
    assert house.state("status").state == "battery_soc"


@pytest.mark.parametrize("level", ["unknown", "101", "-1", "x", "nan"])
async def test_unusable_level(house, level):
    await house.add_history()
    house.set_soc(level)
    await house.set_up()
    assert house.state("status").state == "battery_soc"


async def test_no_charge_planned_differs_from_a_fault(house, freezer):
    await house.add_history()
    house.set_soc("100")
    flat = {(house.midnight + n * HOUR).isoformat(): 9 for n in range(24)}
    house.set_prices(**flat)
    entry = await house.set_up()
    assert entry.runtime_data.data.plan is not None
    assert house.state("status").state == "no_charge"
    assert house.state("planned_action").state == "normal"
    assert float(house.state("planned_grid_charging").state) == 0
    states = [house.state(f"next_charge_{name}").state for name in NEXT]
    assert states == ["unknown", "unknown", "0", "unknown"]

    house.set_soc("unavailable")
    await house.settle()
    await move(house, freezer, timedelta(minutes=15))
    states = {house.state(f"next_charge_{name}").state for name in NEXT}
    assert states == {"unavailable"}
