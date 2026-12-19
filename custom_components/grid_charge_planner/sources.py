"""Read the planner inputs from Home Assistant. Nothing here changes anything."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import state_changes_during_period
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.loader import IntegrationNotFound, async_get_integration
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    CONF_CHARGER,
    CONF_CHARGER_INSIDE,
    CONF_DELAY,
    CONF_DELAY_END,
    CONF_LOAD,
    CONF_SOC,
    CONF_SOLAR,
    CONF_TEMPERATURE,
    LOGGER,
)
from .core.inputs import HOUR, History, floor_hour, parse_prices, pv_lookup

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping
    from typing import Any

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant, State

    from .core.inputs import Lookup

HISTORY_DAYS = 100
# How long the source of the battery level may be silent.
MAX_SOC_AGE = timedelta(hours=3)
# The same without other entities to tell silence from an unchanged level.
MAX_SOC_AGE_ALONE = timedelta(hours=24)
# The delay is usually switched off at its end time, so allow a short overlap.
DELAY_GRACE = timedelta(minutes=15)
PERCENT = 100
PRICE_SCALES = {"Wh": 1000.0, "kWh": 1.0, "MWh": 0.001}
UNUSABLE = {STATE_UNAVAILABLE, STATE_UNKNOWN}


class InputError(Exception):
    """An input is missing or stale. The argument names the planner status."""


def usable(state: State | None) -> bool:
    """Return whether a state has a value."""
    return state is not None and state.state not in UNUSABLE


def price_unit(state: State | None) -> tuple[str | None, float]:
    """Return the currency and the factor that converts a price to per kWh."""
    unit = state and state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    if not unit:
        return None, 1.0
    currency, _, energy = unit.partition("/")
    return currency.strip() or None, PRICE_SCALES.get(energy.strip(), 1.0)


def read_prices(hass: HomeAssistant, entity_id: str) -> dict[datetime, float]:
    """Return the price per kWh for each known quarter hour."""
    state = hass.states.get(entity_id)
    if state is None or state.state == STATE_UNAVAILABLE:
        return {}
    return parse_prices(state.attributes, price_unit(state)[1])


def read_soc(hass: HomeAssistant, entity_id: str) -> float:
    """Return the state of charge as a fraction."""
    state = hass.states.get(entity_id)
    try:
        soc = float(state.state) / PERCENT
    except (AttributeError, ValueError) as err:
        raise InputError(CONF_SOC) from err
    if not (0 <= soc <= 1 and _source_alive(hass, state)):
        raise InputError(CONF_SOC)
    return soc


def _source_alive(hass: HomeAssistant, state: State) -> bool:
    """
    Return whether the source of a state still reports.

    Some integrations do not report an unchanged value again. Then other entities
    of the same device and integration show that the connection works.
    """
    registry = er.async_get(hass)
    entry = registry.async_get(state.entity_id)
    siblings = []
    if entry is not None and entry.device_id is not None:
        siblings = [
            sibling
            for other in er.async_entries_for_device(registry, entry.device_id)
            if other.entity_id != entry.entity_id
            and other.config_entry_id == entry.config_entry_id
            and other.platform == entry.platform
            and (sibling := hass.states.get(other.entity_id)) is not None
        ]
    reported = [state, *filter(usable, siblings)]
    age = dt_util.utcnow() - max(item.last_reported for item in reported)
    return age <= (MAX_SOC_AGE if siblings else MAX_SOC_AGE_ALONE)


def read_delay_end(
    hass: HomeAssistant, switch_id: str | None, end_id: str | None
) -> datetime | None:
    """Return when delayed solar charging ends, or None if it is not active."""
    if not switch_id:
        return None
    switch = hass.states.get(switch_id)
    if switch is None or switch.state not in (STATE_ON, STATE_OFF):
        raise InputError(CONF_DELAY)
    if switch.state == STATE_OFF:
        return None

    now = dt_util.utcnow()
    state = hass.states.get(end_id) if end_id else None
    end = _parse_end(state.state, now) if usable(state) else None
    if end is None or end < now - DELAY_GRACE:
        raise InputError(CONF_DELAY_END)
    return end


def _parse_end(value: str, now: datetime) -> datetime | None:
    """Read a date and time, or a time of day: then its next occurrence."""
    if (end := dt_util.parse_datetime(value)) is not None:
        return dt_util.as_utc(end)
    if (clock := dt_util.parse_time(value)) is None:
        return None
    today = dt_util.as_local(now).date()
    for day in (today, today + timedelta(days=1)):
        end = datetime.combine(day, clock, dt_util.get_default_time_zone())
        if end >= now - DELAY_GRACE:
            return end.astimezone(UTC)
    return None


async def async_read_weather(
    hass: HomeAssistant, entity_id: str
) -> dict[datetime, float]:
    """Return the hourly temperature forecast in °C."""
    state = hass.states.get(entity_id)
    if state is None or state.state == STATE_UNAVAILABLE:
        return {}
    try:
        response = await hass.services.async_call(
            "weather",
            "get_forecasts",
            {"entity_id": entity_id, "type": "hourly"},
            blocking=True,
            return_response=True,
        )
    except HomeAssistantError as err:
        LOGGER.debug("No forecast from %s: %s", entity_id, err)
        return {}
    unit = state.attributes.get("temperature_unit", UnitOfTemperature.CELSIUS)
    result = {}
    for item in (response or {}).get(entity_id, {}).get("forecast") or []:
        start = dt_util.parse_datetime(str(item.get("datetime")))
        value = item.get("temperature")
        if start is not None and value is not None:
            result[floor_hour(dt_util.as_utc(start))] = TemperatureConverter.convert(
                value, unit, UnitOfTemperature.CELSIUS
            )
    return result


async def _async_solar_platform(
    hass: HomeAssistant, domain: str
) -> Callable[[HomeAssistant, str], Awaitable[Mapping[str, Any] | None]] | None:
    """Return the solar forecast function of an integration, if it has one."""
    try:
        integration = await async_get_integration(hass, domain)
        if not integration.platforms_exists(("energy",)):
            return None
        platform = await integration.async_get_platform("energy")
    except IntegrationNotFound, ImportError:
        return None
    return getattr(platform, "async_get_solar_forecast", None)


async def async_pv_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Return the config entries that offer a solar forecast."""
    entries = hass.config_entries.async_entries(
        include_ignore=False, include_disabled=False
    )
    with_solar = {
        domain
        for domain in {entry.domain for entry in entries}
        if await _async_solar_platform(hass, domain)
    }
    return [entry for entry in entries if entry.domain in with_solar]


async def async_read_pv(hass: HomeAssistant, entry_ids: list[str]) -> list[Lookup]:
    """Return one forecast per config entry. The planner adds them up."""
    result = []
    for entry_id in entry_ids:
        entry = hass.config_entries.async_get_entry(entry_id)
        data = None
        if entry is not None and entry.state is ConfigEntryState.LOADED:
            forecast = await _async_solar_platform(hass, entry.domain)
            try:
                data = await forecast(hass, entry_id) if forecast else None
            except Exception:  # noqa: BLE001 (code of another integration)
                LOGGER.warning("Solar forecast of %s failed", entry.title)
                LOGGER.debug("Solar forecast error", exc_info=True)
        hours = (data or {}).get("wh_hours") or {}
        result.append(pv_lookup(hours, dt_util.get_default_time_zone()))
    return result


async def async_read_history(
    hass: HomeAssistant, options: Mapping[str, Any]
) -> History:
    """Read hourly history in the recorder's own thread."""
    return await get_instance(hass).async_add_executor_job(_read_history, hass, options)


def _read_history(hass: HomeAssistant, options: Mapping[str, Any]) -> History:
    first = datetime.combine(
        dt_util.now().date() - timedelta(days=HISTORY_DAYS),
        time(),
        dt_util.get_default_time_zone(),
    ).astimezone(UTC)
    load, temperature = options[CONF_LOAD], options[CONF_TEMPERATURE]
    charger, solar = options.get(CONF_CHARGER), options.get(CONF_SOLAR)
    rows = statistics_during_period(
        hass,
        first - HOUR,
        None,
        {load, temperature, charger, solar} - {None},
        "hour",
        {"energy": "kWh", "power": "kW", "temperature": "°C"},
        {"change", "mean"},
    )

    def series(entity_id: str | None, kind: str) -> dict[datetime, float]:
        return {
            datetime.fromtimestamp(row["start"], UTC): row[kind]
            for row in rows.get(entity_id, [])
            if row.get(kind) is not None
        }

    def energy(entity_id: str | None) -> dict[datetime, float]:
        # After a gap, the first change also contains the missing hours.
        rows = series(entity_id, "change")
        return {start: kwh for start, kwh in rows.items() if start - HOUR in rows}

    inside = options.get(CONF_CHARGER_INSIDE)
    return History(
        energy(load),
        series(temperature, "mean"),
        series(charger, "mean"),
        _hours_off(hass, inside, first) if charger and inside else frozenset(),
        energy(solar),
    )


def _hours_off(
    hass: HomeAssistant, entity_id: str, first: datetime
) -> frozenset[datetime]:
    """Return the full hours in which a switch was off, as far back as recorded."""
    states = state_changes_during_period(
        hass, first, None, entity_id, no_attributes=True
    ).get(entity_id, [])
    result = set()
    now = dt_util.utcnow()
    for n, state in enumerate(states):
        if state.state != STATE_OFF:
            continue
        end = states[n + 1].last_changed if n + 1 < len(states) else now
        hour = floor_hour(state.last_changed)
        if hour < state.last_changed:
            hour += HOUR
        while hour + HOUR <= end:
            result.add(hour)
            hour += HOUR
    return frozenset(result)
