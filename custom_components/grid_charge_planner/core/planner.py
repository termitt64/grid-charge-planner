"""Find the cheapest charging plan with dynamic programming over stored energy."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from .battery import HOLD, NORMAL, Action, Battery, Slot, simulate_slot

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime


@dataclass(frozen=True)
class PlannerOptions:
    """User-adjustable planning options. Money is in the currency of the prices."""

    charge_levels_kw: tuple[float, ...] = (2.5, 5.0, 7.4)
    allow_hold: bool = False
    wear_cost_per_kwh: float = 0.0
    switch_cost: float = 0.0
    min_saving: float = 0.0
    end_value_per_kwh: float | None = None
    soc_steps: int = 51


@dataclass(frozen=True)
class Step:
    """Planned action for one slot and its expected result."""

    start: datetime
    action: Action
    soc_after: float
    grid_kwh: float
    cost: float


@dataclass(frozen=True)
class ChargeBlock:
    """Uninterrupted grid charging at one power."""

    start: datetime
    hours: float
    charge_kw: float
    target_soc: float


@dataclass(frozen=True)
class Plan:
    """Planned steps, with the cost compared to not charging from the grid."""

    steps: tuple[Step, ...]
    cost: float
    cost_without: float
    blocks: tuple[ChargeBlock, ...]

    @property
    def saving(self) -> float:
        """Return the expected saving, with leftover battery energy included."""
        return self.cost_without - self.cost


class Planner:
    """
    Solved plan for a fixed set of slots.

    Solving is the slow part. While prices and forecasts stay the same, plan()
    can be called again for any later slot and the actual state of charge.
    """

    def __init__(
        self,
        battery: Battery,
        slots: Sequence[Slot],
        options: PlannerOptions | None = None,
    ) -> None:
        """Solve all slots for every state of charge."""
        self._options = options = options or PlannerOptions()
        if not slots:
            msg = "at least one slot is needed"
            raise ValueError(msg)
        if options.soc_steps < 2:  # noqa: PLR2004
            msg = "soc_steps must be at least 2"
            raise ValueError(msg)
        self._battery = battery
        self._slots = tuple(slots)
        self._end_value = options.end_value_per_kwh
        if self._end_value is None:
            # Below the average price: leftover energy is useful, not certain.
            self._end_value = 0.9 * sum(s.buy for s in slots) / len(slots)

        levels = {min(x, battery.max_charge_kw) for x in options.charge_levels_kw}
        self._actions = [
            NORMAL,
            *(Action(charge_kw=x) for x in sorted(levels) if x > 0),
        ]
        if options.allow_hold:
            self._actions.append(HOLD)
        self._tables = _value_tables(
            battery, self._slots, self._actions, options, self._end_value
        )

    @property
    def end_value(self) -> float:
        """Return the value per kWh of energy left after the last slot."""
        return self._end_value

    def plan(self, soc: float, first: int = 0, current: Action = NORMAL) -> Plan:
        """
        Return the cheapest plan from slot number first, starting at soc (0..1).

        current is the action already active, so that keeping it costs no switch.
        """
        if not 0 <= soc <= 1:
            msg = "soc must be between 0 and 1"
            raise ValueError(msg)
        if not 0 <= first < len(self._slots):
            msg = "first must be the number of a planned slot"
            raise ValueError(msg)
        stored = soc * self._battery.capacity_kwh
        before = self._actions.index(current) if current in self._actions else 0
        idle = self._follow(stored, first, before, optimize=False)
        best = self._follow(stored, first, before, optimize=True)
        steps, cost = best if idle[1] - best[1] > self._options.min_saving else idle
        return Plan(tuple(steps), cost, idle[1], _blocks(self._slots[first:], steps))

    def _follow(
        self, stored: float, first: int, before: int, *, optimize: bool
    ) -> tuple[list[Step], float]:
        """Walk forward with the exact stored energy. Return steps and total cost."""
        battery, options = self._battery, self._options
        actions = self._actions if optimize else self._actions[:1]
        steps: list[Step] = []
        total = 0.0
        for n in range(first, len(self._slots)):
            slot = self._slots[n]
            choice = None
            for a, action in enumerate(actions):
                after, cost, grid = simulate_slot(battery, slot, action, stored)
                extra = _extra(options, before, a, grid)
                value = cost + extra
                value += _lookup(battery, self._tables[n + 1][a], after)
                if choice is None or value < choice[0] - 1e-9:
                    choice = (value, a, after, cost, grid, extra)
            _, before, stored, cost, grid, extra = choice
            total += cost + extra
            soc_after = stored / battery.capacity_kwh
            steps.append(Step(slot.start, actions[before], soc_after, grid, cost))
        return steps, total - self._end_value * _usable(battery, stored)


def make_plan(
    battery: Battery,
    slots: Sequence[Slot],
    soc: float,
    options: PlannerOptions | None = None,
) -> Plan:
    """Solve once and return the plan from the first slot."""
    return Planner(battery, slots, options).plan(soc)


def _usable(battery: Battery, stored: float) -> float:
    return max(0.0, stored - battery.reserve_kwh) * battery.discharge_efficiency


def _extra(options: PlannerOptions, before: int, now: int, grid: float) -> float:
    """Costs that steer the plan but are not on the electricity bill."""
    switch = options.switch_cost if before != now else 0.0
    return switch + grid * options.wear_cost_per_kwh


def _value_tables(
    battery: Battery,
    slots: Sequence[Slot],
    actions: Sequence[Action],
    options: PlannerOptions,
    end_value: float,
) -> list[list[list[float]]]:
    """Return tables[slot][previous action][level]: the lowest cost still to come."""
    count = options.soc_steps
    levels = [battery.capacity_kwh * i / (count - 1) for i in range(count)]
    # Without a switch cost the previous action is irrelevant: share one row.
    rows = len(actions) if options.switch_cost else 1
    share = len(actions) // rows
    table = [[-end_value * _usable(battery, x) for x in levels] for _ in range(rows)]
    table = table * share
    tables = [table]
    for slot in reversed(slots):
        later = tables[-1]
        new = [[float("inf")] * count for _ in range(rows)]
        for i, level in enumerate(levels):
            for a, action in enumerate(actions):
                after, cost, grid = simulate_slot(battery, slot, action, level)
                total = cost + _lookup(battery, later[a], after)
                for before, row in enumerate(new):
                    value = total + _extra(options, before, a, grid)
                    row[i] = min(row[i], value)
        tables.append(new * share)
    tables.reverse()
    return tables


def _lookup(battery: Battery, row: Sequence[float], stored: float) -> float:
    """Interpolate between energy levels."""
    position = stored / battery.capacity_kwh * (len(row) - 1)
    i = min(len(row) - 2, max(0, int(position)))
    return row[i] + (row[i + 1] - row[i]) * (position - i)


def _blocks(slots: Sequence[Slot], steps: Sequence[Step]) -> tuple[ChargeBlock, ...]:
    """Join neighbouring slots that charge at the same power."""
    blocks: list[ChargeBlock] = []
    previous = None
    for slot, step in zip(slots, steps, strict=True):
        power = step.action.charge_kw
        if power > 0:
            start, hours = slot.start, slot.hours
            if previous == power:
                last = blocks.pop()
                start, hours = last.start, last.hours + slot.hours
            blocks.append(ChargeBlock(start, hours, power, step.soc_after))
        previous = power
    return tuple(blocks)
