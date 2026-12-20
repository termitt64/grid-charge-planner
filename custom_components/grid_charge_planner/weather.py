"""Read temperature forecasts from one or more weather entities."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from homeassistant.components.weather import WeatherEntityFeature
from homeassistant.const import ATTR_SUPPORTED_FEATURES, UnitOfTemperature
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import CONF_WEATHER, DOMAIN, ISSUE_NO_WEATHER, LOGGER
from .core.inputs import floor_hour, merge_forecasts

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from datetime import datetime
    from typing import Any

    from homeassistant.core import HomeAssistant

WEATHER = "weather"
# Seconds that one source may take. The others do not wait longer either.
FETCH_TIMEOUT = 10
# How long the last forecast of a failing source is still used.
MAX_AGE = timedelta(hours=12)
# Short failures are normal and need no action by the user.
WARN_AFTER = timedelta(hours=1)


@dataclass(frozen=True)
class Forecast:
    """Hourly temperatures in °C and when they were received."""

    received: datetime
    hours: dict[datetime, float]


def selected_weather(options: Mapping[str, Any]) -> list[str]:
    """
    Return the selected entities. An empty list means all.

    Version 0.1.0 stored a single entity ID. It stays valid without a migration,
    so going back to the old version works until the setting is saved again.
    """
    value = options.get(CONF_WEATHER) or []
    return [value] if isinstance(value, str) else list(value)


def weather_entities(hass: HomeAssistant, options: Mapping[str, Any]) -> list[str]:
    """Return the entities to read. Looked up each time, as new ones can appear."""
    return selected_weather(options) or sorted(
        state.entity_id
        for state in hass.states.async_all(WEATHER)
        if state.attributes.get(ATTR_SUPPORTED_FEATURES, 0)
        & WeatherEntityFeature.FORECAST_HOURLY
    )


async def async_fetch_weather(
    hass: HomeAssistant, entity_ids: Iterable[str]
) -> dict[str, dict[datetime, float]]:
    """Read all sources at the same time. Those that fail are left out."""
    ids = list(entity_ids)
    results = await asyncio.gather(*(_async_fetch(hass, item) for item in ids))
    return {item: hours for item, hours in zip(ids, results, strict=True) if hours}


async def _async_fetch(hass: HomeAssistant, entity_id: str) -> dict[datetime, float]:
    """Return the forecast in °C, or nothing if it fails or is over."""
    try:
        async with asyncio.timeout(FETCH_TIMEOUT):
            response = await hass.services.async_call(
                WEATHER,
                "get_forecasts",
                {"entity_id": entity_id, "type": "hourly"},
                blocking=True,
                return_response=True,
            )
        state = hass.states.get(entity_id)
        unit = UnitOfTemperature.CELSIUS
        if state is not None:
            unit = state.attributes.get("temperature_unit", unit)
        result = {}
        for item in (response or {}).get(entity_id, {}).get("forecast") or []:
            start = dt_util.parse_datetime(str(item.get("datetime")))
            value = item.get("temperature")
            if start is not None and value is not None:
                hour = floor_hour(dt_util.as_utc(start))
                result[hour] = TemperatureConverter.convert(
                    float(value), unit, UnitOfTemperature.CELSIUS
                )
    except Exception as err:  # noqa: BLE001 (code of another integration)
        LOGGER.debug("No forecast from %s: %r", entity_id, err)
        return {}
    if not result or max(result) < floor_hour(dt_util.utcnow()):
        return {}
    return result


class WeatherForecasts:
    """Merged forecast that survives failures of its sources for some time."""

    def __init__(self, hass: HomeAssistant, options: Mapping[str, Any]) -> None:
        """Start without any forecast."""
        self._hass = hass
        self._options = options
        self._last: dict[str, Forecast] = {}
        self._used: list[str] = []
        self._failing_since: datetime | None = None

    async def async_update(self) -> dict[datetime, float]:
        """Return the mean temperature per hour over all usable sources."""
        entity_ids = weather_entities(self._hass, self._options)
        fetched = await async_fetch_weather(self._hass, entity_ids)
        now = dt_util.utcnow()
        for entity_id, hours in fetched.items():
            self._last[entity_id] = Forecast(now, hours)
        self._update_issue(now, delivered=bool(fetched))
        self._used = [
            entity_id
            for entity_id in entity_ids
            if entity_id in self._last
            and now - self._last[entity_id].received <= MAX_AGE
        ]
        return merge_forecasts(self._last[item].hours for item in self._used)

    def diagnostics(self) -> dict[str, Any]:
        """Return which sources exist, and which were used with what age."""
        now = dt_util.utcnow()
        sources = {}
        for entity_id in sorted(
            {*weather_entities(self._hass, self._options), *self._last}
        ):
            last = self._last.get(entity_id)
            sources[entity_id] = {
                "used": entity_id in self._used,
                "received": last and last.received.isoformat(),
                "age_minutes": last
                and round((now - last.received).total_seconds() / 60),
                "last_hour": last and max(last.hours).isoformat(),
            }
        return {
            "selected": selected_weather(self._options) or "all",
            "failing_since": self._failing_since and self._failing_since.isoformat(),
            "sources": sources,
        }

    def clear_issue(self) -> None:
        """Remove the warning."""
        ir.async_delete_issue(self._hass, DOMAIN, ISSUE_NO_WEATHER)

    def _update_issue(self, now: datetime, *, delivered: bool) -> None:
        if delivered:
            self._failing_since = None
            self.clear_issue()
            return
        if self._failing_since is None:
            self._failing_since = now
        if now - self._failing_since >= WARN_AFTER:
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                ISSUE_NO_WEATHER,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_NO_WEATHER,
            )
