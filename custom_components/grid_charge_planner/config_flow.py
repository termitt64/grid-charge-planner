"""Setup and options screens."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import probatio as vol
from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import callback
from homeassistant.helpers import selector as sel

from . import const as c
from .coordinator import battery_from, parse_levels
from .sources import async_pv_entries, read_prices
from .weather import (
    WEATHER,
    async_fetch_weather,
    selected_weather,
    weather_entities,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

TITLE = "Grid Charge Planner"


def _entity(domain: str | list[str], **conditions: Any) -> sel.EntitySelector:
    return sel.EntitySelector(
        sel.EntitySelectorConfig(filter={"domain": domain, **conditions})
    )


def _number(low: float, high: float, unit: str | None = None) -> sel.NumberSelector:
    config = sel.NumberSelectorConfig(
        min=low, max=high, step="any", mode=sel.NumberSelectorMode.BOX
    )
    if unit:
        config["unit_of_measurement"] = unit
    return sel.NumberSelector(config)


def _default(key: str) -> vol.Required:
    return vol.Required(key, default=c.DEFAULTS[key])


async def _inputs_schema(hass: HomeAssistant) -> vol.Schema:
    solar = [
        sel.SelectOptionDict(value=entry.entry_id, label=entry.title)
        for entry in await async_pv_entries(hass)
    ]
    return vol.Schema(
        {
            vol.Required(c.CONF_LOAD): _entity("sensor", device_class="energy"),
            vol.Required(c.CONF_SOC): _entity("sensor", unit_of_measurement="%"),
            vol.Required(c.CONF_TEMPERATURE): _entity(
                "sensor", device_class="temperature"
            ),
            vol.Optional(c.CONF_WEATHER): sel.EntitySelector(
                sel.EntitySelectorConfig(
                    multiple=True,
                    filter={
                        "domain": WEATHER,
                        "supported_features": [
                            "weather.WeatherEntityFeature.FORECAST_HOURLY"
                        ],
                    },
                )
            ),
            vol.Required(c.CONF_BUY): _entity("sensor"),
            vol.Optional(c.CONF_SELL): _entity("sensor"),
            vol.Required(c.CONF_PV): sel.SelectSelector(
                sel.SelectSelectorConfig(options=solar, multiple=True)
            ),
        }
    )


BATTERY_SCHEMA = vol.Schema(
    {
        vol.Required(c.CONF_CAPACITY): _number(0.1, 1000, "kWh"),
        _default(c.CONF_RESERVE): _number(0, 99, "%"),
        _default(c.CONF_MAX_GRID_SOC): _number(1, 100, "%"),
        vol.Required(c.CONF_MAX_CHARGE): _number(0.1, 1000, "kW"),
        vol.Required(c.CONF_MAX_DISCHARGE): _number(0.1, 1000, "kW"),
        _default(c.CONF_CHARGE_EFFICIENCY): _number(1, 100, "%"),
        _default(c.CONF_DISCHARGE_EFFICIENCY): _number(1, 100, "%"),
    }
)
EXTRAS_SCHEMA = vol.Schema(
    {
        vol.Optional(c.CONF_DELAY): _entity(
            ["input_boolean", "switch", "binary_sensor"]
        ),
        vol.Optional(c.CONF_DELAY_END): _entity(["input_datetime", "sensor"]),
        _default(c.CONF_DELAY_SOC): _number(0, 100, "%"),
        vol.Optional(c.CONF_CHARGER): _entity("sensor", device_class="power"),
        vol.Optional(c.CONF_CHARGER_INSIDE): _entity(
            ["input_boolean", "switch", "binary_sensor"]
        ),
        _default(c.CONF_CHARGER_IDLE): _number(0, 10, "kW"),
        vol.Optional(c.CONF_SOLAR): _entity("sensor", device_class="energy"),
    }
)
PLANNING_SCHEMA = vol.Schema(
    {
        _default(c.CONF_LEVELS): sel.TextSelector(),
        _default(c.CONF_HOLD): sel.BooleanSelector(),
        _default(c.CONF_MARGIN): _number(0, 1000, "kWh"),
        _default(c.CONF_MIN_SAVING): _number(0, 1_000_000),
        _default(c.CONF_SWITCH_COST): _number(0, 1_000_000),
        _default(c.CONF_WEAR_COST): _number(0, 1_000_000),
        _default(c.CONF_BASE_TEMPERATURE): _number(-20, 40, "°C"),
        _default(c.CONF_MAX_LOAD): _number(0.1, 1000, "kW"),
    }
)


async def _check_inputs(hass: HomeAssistant, values: dict[str, Any]) -> dict[str, str]:
    errors = {
        key: "no_prices"
        for key in (c.CONF_BUY, c.CONF_SELL)
        if values.get(key) and not read_prices(hass, values[key])
    }
    if not values[c.CONF_PV]:
        errors[c.CONF_PV] = "no_pv"
    if not await async_fetch_weather(hass, weather_entities(hass, values)):
        errors[c.CONF_WEATHER] = "no_weather_forecast"
    return errors


async def _check_battery(
    _hass: HomeAssistant, values: dict[str, Any]
) -> dict[str, str]:
    try:
        battery_from(values)
    except ValueError:
        return {"base": "battery"}
    return {}


async def _check_extras(_hass: HomeAssistant, values: dict[str, Any]) -> dict[str, str]:
    if values.get(c.CONF_DELAY) and not values.get(c.CONF_DELAY_END):
        return {c.CONF_DELAY_END: "delay_end"}
    return {}


async def _check_planning(
    _hass: HomeAssistant, values: dict[str, Any]
) -> dict[str, str]:
    try:
        parse_levels(values[c.CONF_LEVELS])
    except ValueError:
        return {c.CONF_LEVELS: "levels"}
    return {}


CHECKS = {
    "inputs": _check_inputs,
    "battery": _check_battery,
    "extras": _check_extras,
    "planning": _check_planning,
}


async def _schema(hass: HomeAssistant, step: str) -> vol.Schema:
    if step == "inputs":
        return await _inputs_schema(hass)
    return {
        "battery": BATTERY_SCHEMA,
        "extras": EXTRAS_SCHEMA,
        "planning": PLANNING_SCHEMA,
    }[step]


class PlannerConfigFlow(ConfigFlow, domain=c.DOMAIN):
    """Ask for the inputs, the battery and the optional inputs."""

    VERSION = 1

    def __init__(self) -> None:
        """Start with no answers."""
        self._options: dict[str, Any] = {}

    @staticmethod
    @callback
    def async_get_options_flow(_config_entry: ConfigEntry) -> PlannerOptionsFlow:
        """Return the options flow."""
        return PlannerOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the input entities."""
        return await self._async_step("user", "inputs", user_input)

    async def async_step_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the battery."""
        return await self._async_step("battery", "battery", user_input)

    async def async_step_extras(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the optional inputs."""
        return await self._async_step("extras", "extras", user_input)

    async def _async_step(
        self, step: str, part: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = await CHECKS[part](self.hass, user_input)
            if not errors:
                self._options |= user_input
                if step == "user":
                    return await self.async_step_battery()
                if step == "battery":
                    return await self.async_step_extras()
                return self.async_create_entry(
                    title=TITLE, data={}, options=self._options
                )
        schema = await _schema(self.hass, part)
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
        )


class PlannerOptionsFlow(OptionsFlowWithReload):
    """Change any setting later."""

    async def async_step_init(
        self, _user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose what to change."""
        return self.async_show_menu(step_id="init", menu_options=list(CHECKS))

    async def async_step_inputs(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the input entities."""
        return await self._async_step("inputs", user_input)

    async def async_step_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the battery."""
        return await self._async_step("battery", user_input)

    async def async_step_extras(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the optional inputs."""
        return await self._async_step("extras", user_input)

    async def async_step_planning(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change how the plan is made."""
        return await self._async_step("planning", user_input)

    async def _async_step(
        self, step: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        schema = await _schema(self.hass, step)
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = await CHECKS[step](self.hass, user_input)
            if not errors:
                # An optional field that was cleared is missing from user_input.
                kept = {
                    key: value
                    for key, value in self.config_entry.options.items()
                    if key not in schema.schema
                }
                return self.async_create_entry(data=kept | user_input)
        values = user_input
        if values is None:
            options = self.config_entry.options
            # An older version stored one entity ID instead of a list.
            values = options | {c.CONF_WEATHER: selected_weather(options)}
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(schema, values),
            errors=errors,
        )
