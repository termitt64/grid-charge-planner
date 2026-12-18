"""Battery model: what one time slot costs and how it changes the charge."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime


@dataclass(frozen=True)
class Slot:
    """Forecast for one time slot. Energies in kWh, prices per kWh."""

    start: datetime
    hours: float
    load_kwh: float
    pv_kwh: float
    buy: float
    sell: float = 0.0
    # PV surplus is exported while the state of charge is at or above this level.
    pv_charge_below: float = 1.0


@dataclass(frozen=True)
class Battery:
    """Battery and inverter parameters. Stored energy is measured at the battery."""

    capacity_kwh: float
    reserve_soc: float = 0.10
    max_grid_soc: float = 1.0
    max_charge_kw: float = 7.4
    max_discharge_kw: float = 9.0
    charge_efficiency: float = 0.95
    discharge_efficiency: float = 0.90

    def __post_init__(self) -> None:
        """Reject values that would make the simulation meaningless."""
        if self.capacity_kwh <= 0:
            msg = "capacity_kwh must be positive"
            raise ValueError(msg)
        if not 0 <= self.reserve_soc < self.max_grid_soc <= 1:
            msg = "need 0 <= reserve_soc < max_grid_soc <= 1"
            raise ValueError(msg)
        if not (0 < self.charge_efficiency <= 1 and 0 < self.discharge_efficiency <= 1):
            msg = "efficiencies must be in (0, 1]"
            raise ValueError(msg)

    @property
    def reserve_kwh(self) -> float:
        """Energy that planning never uses."""
        return self.capacity_kwh * self.reserve_soc


@dataclass(frozen=True)
class Action:
    """What the inverter is told to do during a slot."""

    charge_kw: float = 0.0
    hold: bool = False


NORMAL = Action()
HOLD = Action(hold=True)


def simulate_slot(
    battery: Battery, slot: Slot, action: Action, stored: float
) -> tuple[float, float, float]:
    """
    Return (stored energy after the slot, cost, energy charged from the grid).

    Grid charging stops at max_grid_soc. For the rest of the slot the battery
    covers the house again, because the inverter does not hold its charge.
    """
    if action.charge_kw <= 0:
        after, cost = _self_use(battery, slot, stored, 1.0, hold=action.hold)
        return after, cost, 0.0

    wanted = min(action.charge_kw, battery.max_charge_kw) * slot.hours
    room = max(0.0, battery.capacity_kwh * battery.max_grid_soc - stored)
    charged = min(wanted, room)
    share = charged / wanted
    net = (slot.load_kwh - slot.pv_kwh) * share + charged / battery.charge_efficiency
    after, rest = _self_use(battery, slot, stored + charged, 1.0 - share, hold=False)
    return after, _bill(slot, net) + rest, charged


def _self_use(
    battery: Battery, slot: Slot, stored: float, share: float, *, hold: bool
) -> tuple[float, float]:
    """Cover the house from PV and battery for the given share of the slot."""
    net = (slot.load_kwh - slot.pv_kwh) * share
    hours = slot.hours * share
    if net <= 0:
        charged = min(
            -net, battery.capacity_kwh - stored, battery.max_charge_kw * hours
        )
        if stored >= slot.pv_charge_below * battery.capacity_kwh:
            charged = 0.0
        charged = max(0.0, charged)
        return stored + charged, _bill(slot, net + charged)
    if hold:
        return stored, _bill(slot, net)
    usable = max(0.0, stored - battery.reserve_kwh) * battery.discharge_efficiency
    delivered = min(net, usable, battery.max_discharge_kw * hours)
    return (
        stored - delivered / battery.discharge_efficiency,
        _bill(slot, net - delivered),
    )


def _bill(slot: Slot, net_kwh: float) -> float:
    return net_kwh * (slot.buy if net_kwh > 0 else slot.sell)
