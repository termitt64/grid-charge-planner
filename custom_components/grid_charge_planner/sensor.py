"""Sensors that show the load forecast and the charging plan."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfEnergy, UnitOfPower
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import CONF_SOLAR, DOMAIN, STATUSES
from .sources import PERCENT

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from datetime import datetime
    from typing import Any

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from .coordinator import PlannerConfigEntry, PlannerCoordinator, PlannerData
    from .core.planner import ChargeBlock
    from .core.records import Comparison

PARALLEL_UPDATES = 0

type Value = str | float | datetime | None


@dataclass(frozen=True, kw_only=True)
class PlannerSensorDescription(SensorEntityDescription):
    """A sensor and how to read it from the result."""

    value: Callable[[PlannerCoordinator], Value]
    attributes: Callable[[PlannerCoordinator], dict[str, Any]] | None = None
    needs_plan: bool = True
    money: bool = False
    requires: str | None = None


def _load(days: int) -> Callable[[PlannerCoordinator], Value]:
    def value(coordinator: PlannerCoordinator) -> Value:
        hours = _load_hours(coordinator.data, days)
        return None if hours is None else round(sum(hours), 2)

    return value


def _load_attributes(days: int) -> Callable[[PlannerCoordinator], dict[str, Any]]:
    def attributes(coordinator: PlannerCoordinator) -> dict[str, Any]:
        hours = _load_hours(coordinator.data, days)
        return {"hourly": [round(x, 3) for x in hours]} if hours else {}

    return attributes


def _load_hours(data: PlannerData, days: int) -> tuple[float, ...] | None:
    return data.load.get(dt_util.now().date() + timedelta(days=days))


def _yesterday(coordinator: PlannerCoordinator, name: str) -> Comparison | None:
    if coordinator.records is None:
        return None
    day = dt_util.now().date() - timedelta(days=1)
    return coordinator.records.comparison(day, name)


def _error(name: str) -> Callable[[PlannerCoordinator], Value]:
    def value(coordinator: PlannerCoordinator) -> Value:
        result = _yesterday(coordinator, name)
        if result is None or result.error is None:
            return None
        return round(result.error, 2)

    return value


def _error_attributes(name: str) -> Callable[[PlannerCoordinator], dict[str, Any]]:
    def attributes(coordinator: PlannerCoordinator) -> dict[str, Any]:
        result = _yesterday(coordinator, name)
        if result is None or result.error is None:
            return {}
        return {
            "forecast": round(sum(result.forecast), 2),
            "actual": round(sum(result.actual), 2),
            "hourly_forecast": result.forecast,
            "hourly_actual": result.actual,
        }

    return attributes


def _block(
    read: Callable[[ChargeBlock], Value], otherwise: Value = None
) -> Callable[[PlannerCoordinator], Value]:
    def value(coordinator: PlannerCoordinator) -> Value:
        blocks = coordinator.data.plan.blocks
        return read(blocks[0]) if blocks else otherwise

    return value


def _end(block: ChargeBlock) -> datetime:
    return block.start + timedelta(hours=block.hours)


def _action(coordinator: PlannerCoordinator) -> str:
    action = coordinator.data.plan.steps[0].action
    if action.charge_kw > 0:
        return "charge"
    return "hold" if action.hold else "normal"


def _grid_energy(coordinator: PlannerCoordinator) -> float:
    stored = sum(step.grid_kwh for step in coordinator.data.plan.steps)
    return round(stored / coordinator.battery.charge_efficiency, 2)


def _status_attributes(coordinator: PlannerCoordinator) -> dict[str, Any]:
    data = coordinator.data
    if data.plan is None:
        return {}
    return {
        "plan_until": (data.slots[-1].start + timedelta(minutes=15)).isoformat(),
        "limited_by": data.limited_by,
        "solar_delay_until": data.delay_until and data.delay_until.isoformat(),
        "blocks": [
            {
                "start": block.start.isoformat(),
                "end": _end(block).isoformat(),
                "power": block.charge_kw,
                "target_soc": round(block.target_soc * PERCENT),
            }
            for block in data.plan.blocks
        ],
    }


SENSORS = (
    PlannerSensorDescription(
        key="status",
        device_class=SensorDeviceClass.ENUM,
        options=STATUSES,
        value=lambda c: c.data.status,
        attributes=_status_attributes,
        needs_plan=False,
    ),
    PlannerSensorDescription(
        key="current_action",
        device_class=SensorDeviceClass.ENUM,
        options=["normal", "charge", "hold"],
        value=_action,
    ),
    PlannerSensorDescription(
        key="load_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        suggested_display_precision=1,
        value=_load(0),
        attributes=_load_attributes(0),
        needs_plan=False,
    ),
    PlannerSensorDescription(
        key="load_tomorrow",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        suggested_display_precision=1,
        value=_load(1),
        attributes=_load_attributes(1),
        needs_plan=False,
    ),
    PlannerSensorDescription(
        key="planned_grid_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        suggested_display_precision=1,
        value=_grid_energy,
    ),
    PlannerSensorDescription(
        key="next_charge_start",
        device_class=SensorDeviceClass.TIMESTAMP,
        value=_block(lambda block: block.start),
    ),
    PlannerSensorDescription(
        key="next_charge_end",
        device_class=SensorDeviceClass.TIMESTAMP,
        value=_block(_end),
    ),
    PlannerSensorDescription(
        key="next_charge_power",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER,
        value=_block(lambda block: block.charge_kw, otherwise=0),
    ),
    PlannerSensorDescription(
        key="next_charge_target",
        native_unit_of_measurement=PERCENTAGE,
        value=_block(lambda block: round(block.target_soc * PERCENT)),
    ),
    PlannerSensorDescription(
        key="expected_saving",
        suggested_display_precision=1,
        value=lambda c: round(c.data.plan.saving, 2),
        money=True,
    ),
    # No device class: an energy error can be negative and needs statistics.
    PlannerSensorDescription(
        key="load_error_yesterday",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value=_error("load"),
        attributes=_error_attributes("load"),
        needs_plan=False,
    ),
    PlannerSensorDescription(
        key="solar_error_yesterday",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value=_error("solar"),
        attributes=_error_attributes("solar"),
        needs_plan=False,
        requires=CONF_SOLAR,
    ),
)


async def async_setup_entry(
    _hass: HomeAssistant,
    entry: PlannerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Create the sensors."""
    async_add_entities(
        PlannerSensor(entry, item)
        for item in SENSORS
        if item.requires is None or entry.options.get(item.requires)
    )


class PlannerSensor(CoordinatorEntity["PlannerCoordinator"], SensorEntity):
    """One value of the forecast or the plan."""

    entity_description: PlannerSensorDescription
    _attr_has_entity_name = True
    _unrecorded_attributes = frozenset(
        {"blocks", "hourly", "hourly_forecast", "hourly_actual"}
    )

    def __init__(
        self, entry: PlannerConfigEntry, description: PlannerSensorDescription
    ) -> None:
        """Describe the sensor."""
        super().__init__(entry.runtime_data)
        self.entity_description = description
        self._attr_translation_key = description.key
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def available(self) -> bool:
        """Without a plan, its sensors are unavailable instead of outdated."""
        if self.entity_description.needs_plan and self.coordinator.data.plan is None:
            return False
        return super().available

    @property
    def native_value(self) -> Value:
        """Return the current value."""
        return self.entity_description.value(self.coordinator)

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit. Money uses the currency of the price sensor."""
        if self.entity_description.money:
            return self.coordinator.data.currency
        return super().native_unit_of_measurement

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """Return details for dashboards."""
        read = self.entity_description.attributes
        return read(self.coordinator) if read else None
