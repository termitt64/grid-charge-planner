"""Constants for the Grid Charge Planner integration."""

from __future__ import annotations

import logging
from typing import Final

DOMAIN: Final = "grid_charge_planner"
LOGGER = logging.getLogger(__package__)

# Input entities
CONF_LOAD: Final = "load_energy"
CONF_SOC: Final = "battery_soc"
CONF_TEMPERATURE: Final = "outdoor_temperature"
CONF_WEATHER: Final = "weather"
CONF_BUY: Final = "buy_price"
CONF_SELL: Final = "sell_price"
CONF_PV: Final = "pv_forecast"

# Battery. Levels and efficiencies are percentages.
CONF_CAPACITY: Final = "capacity"
CONF_RESERVE: Final = "reserve_soc"
CONF_MAX_GRID_SOC: Final = "max_grid_soc"
CONF_MAX_CHARGE: Final = "max_charge_power"
CONF_MAX_DISCHARGE: Final = "max_discharge_power"
CONF_CHARGE_EFFICIENCY: Final = "charge_efficiency"
CONF_DISCHARGE_EFFICIENCY: Final = "discharge_efficiency"

# Optional inputs
CONF_DELAY: Final = "solar_delay"
CONF_DELAY_END: Final = "solar_delay_end"
CONF_DELAY_SOC: Final = "solar_delay_soc"
CONF_CHARGER: Final = "charger_power"
CONF_CHARGER_INSIDE: Final = "charger_behind_meter"
CONF_CHARGER_IDLE: Final = "charger_idle_power"
CONF_SOLAR: Final = "solar_energy"

# Planning
CONF_LEVELS: Final = "charge_levels"
CONF_HOLD: Final = "allow_hold"
CONF_MARGIN: Final = "load_margin"
CONF_MIN_SAVING: Final = "min_saving"
CONF_SWITCH_COST: Final = "switch_cost"
CONF_WEAR_COST: Final = "wear_cost"
CONF_BASE_TEMPERATURE: Final = "base_temperature"
CONF_MAX_LOAD: Final = "max_load"

DEFAULTS: Final = {
    CONF_RESERVE: 10,
    CONF_MAX_GRID_SOC: 100,
    CONF_CHARGE_EFFICIENCY: 95,
    CONF_DISCHARGE_EFFICIENCY: 90,
    CONF_DELAY_SOC: 21,
    CONF_CHARGER_IDLE: 0.0,
    CONF_LEVELS: "2.5, 5, 7.4",
    CONF_HOLD: False,
    CONF_MARGIN: 0.0,
    CONF_MIN_SAVING: 0.0,
    CONF_SWITCH_COST: 0.0,
    CONF_WEAR_COST: 0.0,
    CONF_BASE_TEMPERATURE: 16.0,
    CONF_MAX_LOAD: 20.0,
}

# Repair issue
ISSUE_NO_WEATHER: Final = "no_weather_forecast"

# Planner status. Except for the first two, there is no plan.
STATUS_OK: Final = "ok"
STATUS_NO_CHARGE: Final = "no_charge"
STATUS_LOADING: Final = "loading"
STATUS_ERROR: Final = "error"
STATUSES: Final = [
    STATUS_OK,
    STATUS_NO_CHARGE,
    STATUS_LOADING,
    "load_history",
    "temperature",
    "pv_forecast",
    "buy_price",
    "sell_price",
    "battery_soc",
    "solar_delay",
    "solar_delay_end",
    STATUS_ERROR,
]
