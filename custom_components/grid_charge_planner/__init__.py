"""
Grid Charge Planner: plans grid charging of a home battery.

Dry run only. The integration shows a forecast and a plan, and never controls
another device: it must not call a service that changes anything.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.const import Platform

from .coordinator import PlannerConfigEntry, PlannerCoordinator, records_store

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

PLATFORMS = [Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: PlannerConfigEntry) -> bool:
    """Set up the planner. History loads later, so startup does not wait for it."""
    coordinator = entry.runtime_data = PlannerCoordinator(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: PlannerConfigEntry) -> bool:
    """Unload the planner."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.async_save_records()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: PlannerConfigEntry) -> None:
    """Delete the records together with the planner."""
    await records_store(hass, entry.entry_id).async_remove()
