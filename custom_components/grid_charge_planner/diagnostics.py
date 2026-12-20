"""Diagnostics: settings, load model and the complete plan."""

from __future__ import annotations

from dataclasses import asdict
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Any

    from homeassistant.core import HomeAssistant

    from .coordinator import PlannerConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: PlannerConfigEntry
) -> dict[str, Any]:
    """Return everything needed to understand a plan and to judge past ones."""
    coordinator = entry.runtime_data
    data = coordinator.data
    records = coordinator.records
    return {
        "options": dict(entry.options),
        "status": data.status,
        "limited_by": data.limited_by,
        "soc": data.soc,
        "solar_delay_until": data.delay_until,
        "weather": coordinator.weather.diagnostics(),
        "model": coordinator.model and asdict(coordinator.model),
        "load": {day.isoformat(): hours for day, hours in data.load.items()},
        "slots": [asdict(slot) for slot in data.slots],
        "plan": data.plan and asdict(data.plan),
        # Costs in "simulation" are calculated. They are not the actual bill.
        "records": records and await hass.async_add_executor_job(records.export),
    }
