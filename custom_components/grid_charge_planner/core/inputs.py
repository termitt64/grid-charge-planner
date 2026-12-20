"""Turn raw input data into planner slots. Unknown values stay None, never zero."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from itertools import pairwise
from statistics import fmean
from typing import TYPE_CHECKING

from .battery import Slot
from .load_model import HOURS, DayLoad, LoadModel

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from datetime import tzinfo

HOUR = timedelta(hours=1)
QUARTER = timedelta(minutes=15)
QUARTERS_PER_HOUR = 4
# A daily mean temperature may miss a few hours, but not a part of the day.
MIN_TEMPERATURE_HOURS = 20
# A forecast with this many values from 00:00 to 03:59 also lists the night.
NIGHT_HOURS = 4
MIN_NIGHT_VALUES = 3
# The charger and the house meter disagree a little, also within the hour.
CHARGER_TOLERANCE = 0.8

type Lookup = Callable[[datetime], float | None]


@dataclass(frozen=True)
class History:
    """Hourly history, keyed by the UTC start of the hour."""

    load_kwh: Mapping[datetime, float]
    temperature: Mapping[datetime, float]
    charger_kw: Mapping[datetime, float] = field(default_factory=dict)
    # Hours in which the car charger was certainly not behind the house meter.
    charger_outside: frozenset[datetime] = frozenset()
    solar_kwh: Mapping[datetime, float] = field(default_factory=dict)


@dataclass(frozen=True)
class Horizon:
    """Slots for which every input is known, and the input that ends them."""

    slots: tuple[Slot, ...]
    limited_by: str | None


def floor_quarter(moment: datetime) -> datetime:
    """Return the UTC start of the quarter hour."""
    moment = moment.astimezone(UTC)
    return moment.replace(minute=moment.minute // 15 * 15, second=0, microsecond=0)


def floor_hour(moment: datetime) -> datetime:
    """Return the UTC start of the hour."""
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def parse_prices(
    attributes: Mapping[str, object], scale: float = 1.0
) -> dict[datetime, float]:
    """
    Read attributes that map an ISO timestamp to a price.

    Return the price of every quarter hour. Other attributes are ignored. The
    slot length is the shortest distance between two timestamps, at most 1 hour.
    """
    prices: dict[datetime, float] = {}
    for key, value in attributes.items():
        if isinstance(value, bool) or not isinstance(value, int | float):
            continue
        try:
            start = datetime.fromisoformat(key)
        except ValueError:
            continue
        if start.tzinfo is not None and value == value:  # noqa: PLR0124 (NaN)
            prices[start.astimezone(UTC)] = value * scale
    starts = sorted(prices)
    gaps = [b - a for a, b in pairwise(starts)]
    parts = max(1, min([HOUR, *gaps]) // QUARTER)
    return {
        start + n * QUARTER: price
        for start, price in prices.items()
        for n in range(parts)
    }


def pv_lookup(wh_hours: Mapping[str, float], tz: tzinfo) -> Lookup:
    """
    Return the forecast PV energy in kWh for the quarter starting at a time.

    Many sources list daylight hours only. For those, the hours before the first
    and after the last value of a listed day are zero. All other gaps are unknown.
    """
    hours: dict[datetime, float] = {}
    for key, value in wh_hours.items():
        start = datetime.fromisoformat(key)
        if start.tzinfo is None:
            start = start.replace(tzinfo=tz)
        hour = floor_hour(start)
        hours[hour] = hours.get(hour, 0.0) + max(0.0, value) / 1000
    days: dict[date, list[datetime]] = {}
    for hour in sorted(hours):
        days.setdefault(hour.astimezone(tz).date(), []).append(hour)
    lists_night = any(
        sum(h.astimezone(tz).hour < NIGHT_HOURS for h in day) >= MIN_NIGHT_VALUES
        for day in days.values()
    )

    def lookup(start: datetime) -> float | None:
        hour = floor_hour(start)
        if hour in hours:
            return hours[hour] / QUARTERS_PER_HOUR
        day = days.get(hour.astimezone(tz).date())
        if day and not lists_night and not day[0] < hour < day[-1]:
            return 0.0
        return None

    return lookup


def remove_charger(
    load_kwh: float, charger_kw: float, idle_kw: float, *, outside: bool
) -> float:
    """
    Remove car charging from one hour of house load.

    Some chargers report an idle power although nothing is charging. If the load
    is too low to contain the charging, the charger was not behind the meter.
    """
    energy = max(0.0, charger_kw - idle_kw)
    if outside or energy * CHARGER_TOLERANCE > load_kwh:
        return load_kwh
    return max(0.0, load_kwh - energy)


def clean_load(
    history: History, start: datetime, *, idle_kw: float, max_load_kw: float
) -> float | None:
    """Return the load of an hour without car charging, None if implausible."""
    load = history.load_kwh.get(start)
    if load is None or not 0 <= load < max_load_kw:
        return None
    return remove_charger(
        load,
        history.charger_kw.get(start, 0.0),
        idle_kw,
        outside=start in history.charger_outside,
    )


def build_days(
    history: History,
    tz: tzinfo,
    today: date,
    *,
    idle_kw: float = 0.0,
    max_load_kw: float = 20.0,
) -> list[DayLoad]:
    """Return all past days, oldest first. Implausible loads count as missing."""
    days: dict[date, tuple[list[float | None], list[float]]] = {}
    for start in history.load_kwh:
        local = start.astimezone(tz)
        if local.date() >= today:
            continue
        loads, temperatures = days.setdefault(local.date(), ([None] * HOURS, []))
        load = clean_load(history, start, idle_kw=idle_kw, max_load_kw=max_load_kw)
        if load is not None:
            loads[local.hour] = load
        if start in history.temperature:
            temperatures.append(history.temperature[start])
    return [
        DayLoad(
            tuple(loads),
            fmean(values) if len(values) >= MIN_TEMPERATURE_HOURS else None,
        )
        for _, (loads, values) in sorted(days.items())
    ]


def merge_forecasts(
    sources: Iterable[Mapping[datetime, float]],
) -> dict[datetime, float]:
    """Return the mean per hour over the sources that know the hour."""
    values: dict[datetime, list[float]] = {}
    for source in sources:
        for hour, value in source.items():
            values.setdefault(hour, []).append(value)
    return {hour: fmean(items) for hour, items in sorted(values.items())}


def day_temperature(
    day: date,
    tz: tzinfo,
    measured: Mapping[datetime, float],
    forecast: Mapping[datetime, float],
) -> float | None:
    """Return the mean temperature of a day: measured hours first, then forecast."""
    hour = datetime.combine(day, time(), tz).astimezone(UTC)
    end = datetime.combine(day + timedelta(days=1), time(), tz).astimezone(UTC)
    values = []
    while hour < end:
        value = measured.get(hour, forecast.get(hour))
        if value is not None:
            values.append(value)
        hour += HOUR
    return fmean(values) if len(values) >= MIN_TEMPERATURE_HOURS else None


def forecast_day(
    model: LoadModel, temperature: float | None, margin_kwh: float = 0.0
) -> tuple[float, ...] | None:
    """Return 24 hourly loads with the safety margin, or None if unknown."""
    if temperature is None:
        return None
    hours = model.predict(temperature)
    return tuple(
        load + margin_kwh * part for load, part in zip(hours, model.shape, strict=True)
    )


def build_horizon(  # noqa: PLR0913
    now: datetime,
    tz: tzinfo,
    *,
    load: Mapping[date, tuple[float, ...] | None],
    pv: Iterable[Lookup],
    buy: Mapping[datetime, float],
    sell: Mapping[datetime, float] | None = None,
    delay_until: datetime | None = None,
    delay_below: float = 0.0,
) -> Horizon:
    """
    Build quarter-hour slots from now until an input ends, at most tomorrow.

    Until delay_until, PV charges the battery only below the delay_below level.
    """
    sources = list(pv)
    last_day = now.astimezone(tz).date() + timedelta(days=1)
    slots: list[Slot] = []
    start = floor_quarter(now)
    while (local := start.astimezone(tz)).date() <= last_day:
        hours = load.get(local.date())
        energies = [lookup(start) for lookup in sources]
        values = {
            "temperature": None if hours is None else hours[local.hour],
            "pv_forecast": None if None in energies else sum(energies),
            "buy_price": buy.get(start),
            "sell_price": 0.0 if sell is None else sell.get(start),
        }
        for name, value in values.items():
            if value is None:
                return Horizon(tuple(slots), name)
        delayed = delay_until is not None and start < delay_until
        slots.append(
            Slot(
                start,
                QUARTER / HOUR,
                values["temperature"] / QUARTERS_PER_HOUR,
                values["pv_forecast"],
                values["buy_price"],
                values["sell_price"],
                delay_below if delayed else 1.0,
            )
        )
        start += QUARTER
    return Horizon(tuple(slots), None)
