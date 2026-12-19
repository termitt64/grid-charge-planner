"""
Keep forecasts and plans as they were made, to compare them with reality later.

Records are plain JSON data, one per local day. Lists start at local midnight
and have one value per elapsed hour or quarter hour, so a day with a clock
change has 23 or 25 hours. Unknown values are None, never zero.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING

from .battery import HOLD, NORMAL, Action, Battery, Slot, simulate_slot
from .inputs import HOUR, QUARTER, QUARTERS_PER_HOUR, clean_load

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from datetime import tzinfo
    from typing import Any

    from .inputs import History, Lookup
    from .planner import Plan

MAX_DAYS = 90
# Statistics can arrive late. After this many days, measured values are final.
OPEN_DAYS = 2
# More than this in one hour is a counter error, not solar energy.
MAX_SOLAR_KWH = 100.0
DIGITS = 4


@dataclass(frozen=True)
class Comparison:
    """Forecast made the day before, and what was measured."""

    forecast: tuple[float | None, ...]
    actual: tuple[float | None, ...]

    @property
    def error(self) -> float | None:
        """Forecast minus actual in kWh, or None if an hour is missing."""
        if None in self.forecast or None in self.actual:
            return None
        return sum(self.forecast) - sum(self.actual)


def day_start(day: date, tz: tzinfo) -> datetime:
    """Return local midnight in UTC."""
    return datetime.combine(day, time(), tz).astimezone(UTC)


def day_times(day: date, tz: tzinfo, step: timedelta) -> list[datetime]:
    """Return the UTC start of every step of a local day."""
    start = day_start(day, tz)
    count = (day_start(day + timedelta(days=1), tz) - start) // step
    return [start + n * step for n in range(count)]


class Records:
    """Records of the last days."""

    def __init__(
        self, tz: tzinfo, days: dict[str, dict[str, Any]] | None = None
    ) -> None:
        """Continue with stored days."""
        self._tz = tz
        self.days = days or {}

    def add_forecast(
        self,
        now: datetime,
        load: Mapping[date, Sequence[float] | None],
        solar: Sequence[Lookup],
    ) -> None:
        """Keep tomorrow's forecast. The last one made today stays."""
        day = now.astimezone(self._tz).date() + timedelta(days=1)
        hours = day_times(day, self._tz, HOUR)
        if loads := load.get(day):
            values = [loads[hour.astimezone(self._tz).hour] for hour in hours]
            self._set_forecast(day, "load", now, values)
        values = [_solar_hour(solar, hour) for hour in hours]
        if None not in values:
            self._set_forecast(day, "solar", now, values)

    def add_plan(  # noqa: PLR0913
        self,
        now: datetime,
        plan: Plan,
        battery: Battery,
        *,
        soc: float,
        end_value: float,
        delay_until: datetime | None = None,
        delay_below: float = 0.0,
        uses_sell_price: bool = False,
    ) -> None:
        """
        Keep the first plan of today that looks furthest ahead.

        That is the plan made when the prices of tomorrow arrive.
        """
        record = self._day(now.astimezone(self._tz).date())
        until = plan.steps[-1].start + QUARTER
        kept = record.get("plan")
        if kept and datetime.fromisoformat(kept["until"]) >= until:
            return
        record["plan"] = {
            "made": _iso(now),
            "start": _iso(plan.steps[0].start),
            "until": _iso(until),
            "soc": soc,
            "blocks": [
                {
                    "start": _iso(block.start),
                    "end": _iso(block.start + timedelta(hours=block.hours)),
                    "power": block.charge_kw,
                    "target_soc": round(block.target_soc, DIGITS),
                }
                for block in plan.blocks
            ],
            "hold": [_iso(s.start) for s in plan.steps if s.action.hold],
            "expected_cost": round(plan.cost, DIGITS),
            "expected_cost_without": round(plan.cost_without, DIGITS),
            "expected_saving": round(plan.saving, DIGITS),
            "end_value_per_kwh": end_value,
            "solar_delay_until": delay_until and _iso(delay_until),
            "solar_delay_soc": delay_below,
            "uses_sell_price": uses_sell_price,
            "battery": asdict(battery),
        }

    def observe(
        self,
        now: datetime,
        soc: float | None,
        buy: Mapping[datetime, float],
        sell: Mapping[datetime, float] | None,
    ) -> None:
        """Keep today's prices, and the state of charge at this quarter hour."""
        day = now.astimezone(self._tz).date()
        times = day_times(day, self._tz, QUARTER)
        record = self._day(day)
        for name, prices in (("buy", buy), ("sell", sell or {})):
            _merge(record, name, [prices.get(moment) for moment in times])
        position = (now - times[0]) // QUARTER
        levels = [None] * len(times)
        levels[position] = soc
        _merge(record, "soc", levels)

    def add_actual(
        self, today: date, history: History, *, idle_kw: float, max_load_kw: float
    ) -> None:
        """Add what was measured on past days, cleaned like the model's input."""

        def load(hour: datetime) -> float | None:
            return clean_load(history, hour, idle_kw=idle_kw, max_load_kw=max_load_kw)

        def solar(hour: datetime) -> float | None:
            value = history.solar_kwh.get(hour)
            return value if value is not None and 0 <= value < MAX_SOLAR_KWH else None

        sources: dict[str, Callable[[datetime], float | None]] = {
            "load": load,
            "solar": solar,
        }
        for key, record in self.days.items():
            day = date.fromisoformat(key)
            if day >= today:
                continue
            for name, read in sources.items():
                if name in record and (today - day).days > OPEN_DAYS:
                    continue
                values = [read(hour) for hour in day_times(day, self._tz, HOUR)]
                _merge(record, name, values)

    def comparison(self, day: date, name: str) -> Comparison | None:
        """Compare "load" or "solar" of a day. None if a side is missing."""
        record = self.days.get(day.isoformat(), {})
        forecast, actual = record.get(f"{name}_forecast"), record.get(name)
        if not forecast or not actual:
            return None
        return Comparison(tuple(forecast["values"]), tuple(actual))

    def prune(self) -> None:
        """Keep the newest days. This also limits the size."""
        for key in sorted(self.days)[:-MAX_DAYS]:
            del self.days[key]

    def export(self) -> dict[str, dict[str, Any]]:
        """Return all days with daily errors and the simulated result of plans."""
        result = {}
        for key, record in sorted(self.days.items()):
            day = date.fromisoformat(key)
            result[key] = record | {"simulation": self.simulate(day)}
            for name in ("load", "solar"):
                comparison = self.comparison(day, name)
                result[key][f"{name}_error"] = comparison and comparison.error
        return result

    def simulate(self, day: date) -> dict[str, float] | None:
        """
        Calculate the cost of a kept plan with real prices, load and solar energy.

        Both costs are simulated from the state of charge when the plan was made.
        Neither is the actual bill. None while a real value is missing.
        """
        plan = self.days.get(day.isoformat(), {}).get("plan")
        if not plan:
            return None
        battery = Battery(**plan["battery"])
        slots = self._real_slots(plan)
        if slots is None:
            return None
        blocks = [
            (_time(b["start"]), _time(b["end"]), Action(charge_kw=b["power"]))
            for b in plan["blocks"]
        ]
        holds = {_time(value) for value in plan["hold"]}

        def action(start: datetime) -> Action:
            if start in holds:
                return HOLD
            return next((a for s, e, a in blocks if s <= start < e), NORMAL)

        costs = []
        for follow in (True, False):
            stored, total = plan["soc"] * battery.capacity_kwh, 0.0
            for slot in slots:
                chosen = action(slot.start) if follow else NORMAL
                stored, cost, _ = simulate_slot(battery, slot, chosen, stored)
                total += cost
            usable = max(0.0, stored - battery.reserve_kwh)
            usable *= battery.discharge_efficiency
            costs.append(total - usable * plan["end_value_per_kwh"])
        return {
            "cost_with_plan": round(costs[0], DIGITS),
            "cost_without_grid_charging": round(costs[1], DIGITS),
            "saving": round(costs[1] - costs[0], DIGITS),
        }

    def _real_slots(self, plan: dict[str, Any]) -> list[Slot] | None:
        delay = plan["solar_delay_until"] and _time(plan["solar_delay_until"])
        moment, until = _time(plan["start"]), _time(plan["until"])
        slots = []
        while moment < until:
            day = moment.astimezone(self._tz).date()
            record = self.days.get(day.isoformat(), {})
            passed = moment - day_start(day, self._tz)

            def read(
                name: str,
                step: timedelta,
                record: dict[str, Any] = record,
                passed: timedelta = passed,
            ) -> float | None:
                values = record.get(name) or []
                position = passed // step
                return values[position] if position < len(values) else None

            load, solar = read("load", HOUR), read("solar", HOUR)
            buy = read("buy", QUARTER)
            sell = read("sell", QUARTER) if plan["uses_sell_price"] else 0.0
            if None in (load, solar, buy, sell):
                return None
            delayed = delay is not None and moment < delay
            slots.append(
                Slot(
                    moment,
                    QUARTER / HOUR,
                    load / QUARTERS_PER_HOUR,
                    solar / QUARTERS_PER_HOUR,
                    buy,
                    sell,
                    plan["solar_delay_soc"] if delayed else 1.0,
                )
            )
            moment += QUARTER
        return slots

    def _day(self, day: date) -> dict[str, Any]:
        return self.days.setdefault(day.isoformat(), {})

    def _set_forecast(
        self, day: date, name: str, now: datetime, values: list[float]
    ) -> None:
        self._day(day)[f"{name}_forecast"] = {
            "made": _iso(now),
            "values": [round(value, DIGITS) for value in values],
        }


def _merge(record: dict[str, Any], name: str, values: list[float | None]) -> None:
    """Store new values. A value that is now unknown does not erase an old one."""
    old = record.get(name) or [None] * len(values)
    merged = [
        before if value is None else round(value, DIGITS)
        for before, value in zip(old, values, strict=True)
    ]
    if any(value is not None for value in merged):
        record[name] = merged


def _solar_hour(sources: Sequence[Lookup], hour: datetime) -> float | None:
    values = [
        lookup(hour + n * QUARTER)
        for lookup in sources
        for n in range(QUARTERS_PER_HOUR)
    ]
    return None if None in values else sum(values)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _time(text: str) -> datetime:
    return datetime.fromisoformat(text)
