"""Forecast the hourly house load of a day from its outdoor temperature."""

from __future__ import annotations

from dataclasses import dataclass
from statistics import fmean
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

HOURS = 24


@dataclass(frozen=True)
class DayLoad:
    """One past day: load per local hour (None = missing) and mean temperature."""

    load_kwh: tuple[float | None, ...]
    temperature: float | None

    @property
    def complete(self) -> bool:
        """Gaps must not be read as zero load, so such days are not used."""
        return (
            self.temperature is not None
            and len(self.load_kwh) == HOURS
            and None not in self.load_kwh
        )


@dataclass(frozen=True)
class LoadModel:
    """Daily energy that rises linearly below a base temperature."""

    mean_kwh: float
    mean_heating: float
    kwh_per_degree: float
    base_temperature: float
    shape: tuple[float, ...]

    def predict(self, temperature: float | None) -> tuple[float, ...]:
        """Return 24 hourly loads. Without a temperature, assume an average day."""
        heating = self.mean_heating
        if temperature is not None:
            heating = max(0.0, self.base_temperature - temperature)
        day = self.mean_kwh + self.kwh_per_degree * (heating - self.mean_heating)
        return tuple(max(0.0, day) * part for part in self.shape)


def fit_load_model(
    days: Sequence[DayLoad],
    *,
    base_temperature: float = 16.0,
    energy_days: int = 60,
    shape_days: int = 28,
    min_days: int = 14,
) -> LoadModel:
    """Fit the model to past days, given oldest first."""
    used = [d for d in days[-energy_days:] if d.complete]
    if len(used) < min_days:
        msg = f"need at least {min_days} complete days, got {len(used)}"
        raise ValueError(msg)

    heating = [max(0.0, base_temperature - d.temperature) for d in used]
    energy = [sum(d.load_kwh) for d in used]
    mean_heating, mean_energy = fmean(heating), fmean(energy)
    spread = sum((h - mean_heating) ** 2 for h in heating)
    joint = sum(
        (h - mean_heating) * (e - mean_energy)
        for h, e in zip(heating, energy, strict=True)
    )
    slope = max(0.0, joint / spread) if spread > 1 else 0.0

    recent = used[-shape_days:]
    hourly = [fmean(d.load_kwh[h] for d in recent) for h in range(HOURS)]
    total = sum(hourly)
    shape = tuple(x / total if total else 1 / HOURS for x in hourly)
    return LoadModel(mean_energy, mean_heating, slope, base_temperature, shape)
