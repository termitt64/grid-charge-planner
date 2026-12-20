"""Collect the inputs, keep the plan up to date and say why there is none."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback
from homeassistant.helpers.event import (
    TrackStates,
    async_track_state_change_filtered,
    async_track_time_change,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    CONF_BASE_TEMPERATURE,
    CONF_BUY,
    CONF_CAPACITY,
    CONF_CHARGE_EFFICIENCY,
    CONF_CHARGER_IDLE,
    CONF_DELAY,
    CONF_DELAY_END,
    CONF_DELAY_SOC,
    CONF_DISCHARGE_EFFICIENCY,
    CONF_HOLD,
    CONF_LEVELS,
    CONF_MARGIN,
    CONF_MAX_CHARGE,
    CONF_MAX_DISCHARGE,
    CONF_MAX_GRID_SOC,
    CONF_MAX_LOAD,
    CONF_MIN_SAVING,
    CONF_PV,
    CONF_RESERVE,
    CONF_SELL,
    CONF_SOC,
    CONF_SWITCH_COST,
    CONF_WEAR_COST,
    DEFAULTS,
    DOMAIN,
    LOGGER,
    STATUS_ERROR,
    STATUS_LOADING,
    STATUS_NO_CHARGE,
    STATUS_OK,
)
from .core.battery import NORMAL, Battery
from .core.inputs import QUARTER, build_days, build_horizon, day_temperature
from .core.inputs import forecast_day as predict_day
from .core.load_model import fit_load_model
from .core.planner import Planner, PlannerOptions
from .core.records import Records
from .sources import (
    PERCENT,
    InputError,
    async_read_history,
    async_read_pv,
    price_unit,
    read_delay_end,
    read_prices,
    read_soc,
    usable,
)
from .weather import WEATHER, WeatherForecasts, selected_weather

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import date, datetime
    from typing import Any

    from homeassistant.core import Event, EventStateChangedData, HomeAssistant

    from .core.battery import Slot
    from .core.inputs import History, Lookup
    from .core.load_model import LoadModel
    from .core.planner import Plan

type PlannerConfigEntry = ConfigEntry[PlannerCoordinator]

# Statistics of an hour are ready a few minutes after it ends.
HISTORY_MINUTE = 12
# Longer than the hourly save: this one only matters when Home Assistant stops.
SAVE_ON_STOP_DELAY = 2 * 3600


def records_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """Return the file that keeps the records."""
    return Store(hass, 1, f"{DOMAIN}.{entry_id}")


@dataclass(frozen=True)
class PlannerData:
    """Result of one update. Without a plan, status says which input is missing."""

    status: str = STATUS_LOADING
    plan: Plan | None = None
    slots: tuple[Slot, ...] = ()
    limited_by: str | None = None
    load: dict[date, tuple[float, ...] | None] = field(default_factory=dict)
    soc: float | None = None
    delay_until: datetime | None = None
    currency: str | None = None


def parse_levels(text: str) -> tuple[float, ...]:
    """Read charging powers such as "2.5, 5". Raise ValueError if not usable."""
    levels = tuple(float(part) for part in text.split(","))
    if not all(0 < level < float("inf") for level in levels):
        msg = "charging powers must be positive"
        raise ValueError(msg)
    return levels


def battery_from(options: dict[str, Any]) -> Battery:
    """Create the battery model. Raise ValueError if the settings conflict."""
    return Battery(
        capacity_kwh=options[CONF_CAPACITY],
        reserve_soc=options[CONF_RESERVE] / PERCENT,
        max_grid_soc=options[CONF_MAX_GRID_SOC] / PERCENT,
        max_charge_kw=options[CONF_MAX_CHARGE],
        max_discharge_kw=options[CONF_MAX_DISCHARGE],
        charge_efficiency=options[CONF_CHARGE_EFFICIENCY] / PERCENT,
        discharge_efficiency=options[CONF_DISCHARGE_EFFICIENCY] / PERCENT,
    )


class PlannerCoordinator(DataUpdateCoordinator[PlannerData]):
    """Plan again every quarter hour and whenever an input changes."""

    config_entry: PlannerConfigEntry

    def __init__(self, hass: HomeAssistant, entry: PlannerConfigEntry) -> None:
        """Read the settings."""
        super().__init__(hass, LOGGER, config_entry=entry, name=DOMAIN)
        self.options = options = DEFAULTS | dict(entry.options)
        self.battery = battery_from(options)
        self.planner_options = PlannerOptions(
            charge_levels_kw=parse_levels(options[CONF_LEVELS]),
            allow_hold=options[CONF_HOLD],
            wear_cost_per_kwh=options[CONF_WEAR_COST],
            switch_cost=options[CONF_SWITCH_COST],
            min_saving=options[CONF_MIN_SAVING],
        )
        self.data = PlannerData()
        self.model: LoadModel | None = None
        # None until loaded, and if loading failed: then the file stays untouched.
        self.records: Records | None = None
        self._store = records_store(hass, entry.entry_id)
        self.weather = WeatherForecasts(hass, options)
        self._history: History | None = None
        self._planner: Planner | None = None
        self._solved: tuple[Slot, ...] = ()

    @callback
    def async_start(self) -> None:
        """Start planning once Home Assistant is running."""

        async def start(_hass: HomeAssistant) -> None:
            self.config_entry.async_create_background_task(
                self.hass, self._async_first_update(), f"{DOMAIN} history"
            )

        self.config_entry.async_on_unload(async_at_started(self.hass, start))

    async def _async_first_update(self) -> None:
        await self._async_load_records()
        await self._async_load_history()
        add = self.config_entry.async_on_unload
        weather = selected_weather(self.options)
        watched = {
            self.options[key]
            for key in (
                CONF_BUY,
                CONF_SELL,
                CONF_SOC,
                CONF_DELAY,
                CONF_DELAY_END,
            )
            if self.options.get(key)
        }
        # Without a selection, weather entities that appear later count too.
        states = TrackStates(
            all_states=False,
            entities=watched | set(weather),
            domains=set() if weather else {WEATHER},
        )
        add(
            async_track_state_change_filtered(
                self.hass, states, self._input_changed
            ).async_remove
        )
        add(self.weather.clear_issue)
        add(
            async_track_time_change(
                self.hass, self._async_tick, minute=range(0, 60, 15), second=5
            )
        )
        add(
            async_track_time_change(
                self.hass, self._async_new_hour, minute=HISTORY_MINUTE, second=0
            )
        )
        await self.async_refresh()

    async def _async_tick(self, _now: datetime) -> None:
        await self.async_refresh()

    async def _async_new_hour(self, _now: datetime) -> None:
        await self._async_load_history()
        await self.async_refresh()
        await self.async_save_records()

    async def _async_load_records(self) -> None:
        try:
            days = await self._store.async_load()
            self.records = Records(dt_util.get_default_time_zone(), days)
        except Exception:  # noqa: BLE001 (planning works without records)
            LOGGER.exception("Reading the records failed. Nothing will be recorded")

    async def async_save_records(self) -> None:
        """Write the records to disk."""
        if self.records is None:
            return
        try:
            await self._store.async_save(self.records.days)
        except Exception:  # noqa: BLE001 (planning works without records)
            LOGGER.exception("Saving the records failed")

    @callback
    def _record(self, write: Callable[[Records], None]) -> None:
        """Change the records. A failure must not stop planning."""
        if self.records is None:
            return
        try:
            write(self.records)
            self.records.prune()
            self._store.async_delay_save(lambda: self.records.days, SAVE_ON_STOP_DELAY)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Recording failed")

    @callback
    def _input_changed(self, event: Event[EventStateChangedData]) -> None:
        """Plan again at once if an input has new content, not just a new value."""
        old, new = event.data["old_state"], event.data["new_state"]
        entity_id = event.data["entity_id"]
        changed = usable(old) != usable(new)
        if entity_id in (self.options[CONF_BUY], self.options.get(CONF_SELL)):
            changed |= (old and old.attributes) != (new and new.attributes)
        elif entity_id in (
            self.options.get(CONF_DELAY),
            self.options.get(CONF_DELAY_END),
        ):
            changed |= (old and old.state) != (new and new.state)
        if changed:
            self.config_entry.async_create_task(
                self.hass, self.async_request_refresh(), f"{DOMAIN} input"
            )

    async def _async_load_history(self) -> None:
        """Read history and fit the load model. Keep no model if that fails."""
        try:
            self._history = await async_read_history(self.hass, self.options)
            self.model = await self.hass.async_add_executor_job(self._fit)
        except ValueError as err:
            LOGGER.debug("No load model: %s", err)
            self.model = None
        except Exception:  # noqa: BLE001 (database errors of any kind)
            LOGGER.exception("Reading the history failed")
            self.model = None
            return
        if self._history is not None:
            self._record(
                lambda records: records.add_actual(
                    dt_util.now().date(),
                    self._history,
                    idle_kw=self.options[CONF_CHARGER_IDLE],
                    max_load_kw=self.options[CONF_MAX_LOAD],
                )
            )

    def _fit(self) -> LoadModel:
        days = build_days(
            self._history,
            dt_util.get_default_time_zone(),
            dt_util.now().date(),
            idle_kw=self.options[CONF_CHARGER_IDLE],
            max_load_kw=self.options[CONF_MAX_LOAD],
        )
        return fit_load_model(
            days, base_temperature=self.options[CONF_BASE_TEMPERATURE]
        )

    async def _async_update_data(self) -> PlannerData:
        """Return a plan, or the reason why there is none."""
        data = PlannerData(
            currency=price_unit(self.hass.states.get(self.options[CONF_BUY]))[0]
            or self.data.currency
        )
        try:
            self._record(self._observe)
            if self.model is None:
                return replace(data, status="load_history")
            data = replace(data, load=await self._async_forecast_load())
            solar = await async_read_pv(self.hass, self.options[CONF_PV])
            self._record(
                lambda records: records.add_forecast(dt_util.utcnow(), data.load, solar)
            )
            return await self._async_plan(data, solar)
        except InputError as err:
            return replace(data, status=str(err))
        except Exception:  # noqa: BLE001 (show no plan instead of an old one)
            LOGGER.exception("Planning failed")
            return replace(data, status=STATUS_ERROR)

    def _observe(self, records: Records) -> None:
        try:
            soc = read_soc(self.hass, self.options[CONF_SOC])
        except InputError:
            soc = None
        sell = self.options.get(CONF_SELL)
        records.observe(
            dt_util.utcnow(),
            soc,
            read_prices(self.hass, self.options[CONF_BUY]),
            read_prices(self.hass, sell) if sell else None,
        )

    async def _async_forecast_load(self) -> dict[date, tuple[float, ...] | None]:
        tz = dt_util.get_default_time_zone()
        weather = await self.weather.async_update()
        today = dt_util.now().date()
        return {
            day: predict_day(
                self.model,
                day_temperature(day, tz, self._history.temperature, weather),
                self.options[CONF_MARGIN],
            )
            for day in (today, today + timedelta(days=1))
        }

    async def _async_plan(self, data: PlannerData, solar: list[Lookup]) -> PlannerData:
        options = self.options
        soc = read_soc(self.hass, options[CONF_SOC])
        delay_until = read_delay_end(
            self.hass, options.get(CONF_DELAY), options.get(CONF_DELAY_END)
        )
        sell = options.get(CONF_SELL)
        horizon = build_horizon(
            dt_util.utcnow(),
            dt_util.get_default_time_zone(),
            load=data.load,
            pv=solar,
            buy=read_prices(self.hass, options[CONF_BUY]),
            sell=read_prices(self.hass, sell) if sell else None,
            delay_until=delay_until,
            delay_below=options[CONF_DELAY_SOC] / PERCENT,
        )
        if not horizon.slots:
            raise InputError(horizon.limited_by)

        slots = horizon.slots
        # While the rest of the solved slots is unchanged, only follow the plan.
        done = (
            (slots[0].start - self._solved[0].start) // QUARTER if self._solved else 0
        )
        solved = self._planner is not None and 0 <= done < len(self._solved)
        if not solved or self._solved[done:] != slots:
            self._planner = await self.hass.async_add_executor_job(
                Planner, self.battery, slots, self.planner_options
            )
            self._solved, done = slots, 0
        previous = self.data.plan
        plan = await self.hass.async_add_executor_job(
            self._planner.plan,
            soc,
            done,
            previous.steps[0].action if previous else NORMAL,
        )
        self._record(
            lambda records: records.add_plan(
                dt_util.utcnow(),
                plan,
                self.battery,
                soc=soc,
                end_value=self._planner.end_value,
                delay_until=delay_until,
                delay_below=options[CONF_DELAY_SOC] / PERCENT,
                uses_sell_price=bool(sell),
            )
        )
        return replace(
            data,
            status=STATUS_OK if plan.blocks else STATUS_NO_CHARGE,
            plan=plan,
            slots=slots,
            limited_by=horizon.limited_by,
            soc=soc,
            delay_until=delay_until,
        )
