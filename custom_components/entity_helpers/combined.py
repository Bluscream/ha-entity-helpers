"""Combined sensor: one statistic over several sensors, leaving out bad readings."""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.core import Event, EventStateChangedData, State, callback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_state_report_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from .const import (
    CONF_MAX_DEVIATION,
    CONF_MEMBERS,
    CONF_MIN_MEMBERS,
    CONF_OFFSETS,
    CONF_PRECISION,
    CONF_STALE_MINUTES,
    CONF_STATISTIC,
    CONF_WEIGHTS,
)
from .sensor import _delta_class, _number, convert, resolve

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

#: How often staleness is checked when no member reports.
_STALE_CHECK = timedelta(minutes=1)
#: Outliers can only be told apart with at least this many readings.
_MIN_FOR_OUTLIERS = 3


@dataclass(frozen=True, slots=True)
class Reading:
    """One member's usable value, in the combined sensor's unit."""

    entity_id: str
    value: float
    weight: float
    changed: Any


def weighted_median(readings: list[Reading]) -> float:
    """Return the value below and above which half the total weight lies."""
    # A reading that weighs nothing takes no part, not even as a midpoint partner.
    ordered = sorted(
        (reading for reading in readings if reading.weight > 0), key=lambda reading: reading.value
    )
    total = sum(reading.weight for reading in ordered)
    running = 0.0
    for index, reading in enumerate(ordered):
        running += reading.weight
        if math.isclose(running * 2, total) and index + 1 < len(ordered):
            # Exactly half: the midpoint, as the plain median does for an even count.
            return (reading.value + ordered[index + 1].value) / 2
        if running * 2 > total:
            return reading.value
    return ordered[-1].value


def combine(statistic: str, readings: list[Reading]) -> float:
    """Return *statistic* over the readings; there is at least one."""
    if not any(reading.weight for reading in readings):
        # Every remaining reading weighs 0: count them equally rather than divide by 0.
        readings = [replace(reading, weight=1.0) for reading in readings]
    return _STATISTICS[statistic](readings)


def _mean(readings: list[Reading]) -> float:
    total = sum(reading.weight for reading in readings)
    return sum(reading.value * reading.weight for reading in readings) / total


def _values(readings: list[Reading]) -> list[float]:
    return [reading.value for reading in readings]


_STATISTICS: dict[str, Callable[[list[Reading]], float]] = {
    "mean": _mean,
    "median": weighted_median,
    "min": lambda readings: min(_values(readings)),
    "max": lambda readings: max(_values(readings)),
    "range": lambda readings: max(_values(readings)) - min(_values(readings)),
    "sum": lambda readings: sum(_values(readings)),
    "last": lambda readings: max(readings, key=lambda reading: reading.changed).value,
}


class CombinedSensor(SensorEntity):
    """A statistic over several sensors, leaving out stale and outlying ones."""

    _attr_should_poll = False
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Read the members and the settings."""
        self._attr_unique_id = entry.entry_id
        self._attr_name = entry.title
        options = entry.options
        references: list[str] = entry.data[CONF_MEMBERS]
        self._members = [resolve(hass, reference) for reference in references]
        weights = options.get(CONF_WEIGHTS, {})
        offsets = options.get(CONF_OFFSETS, {})
        self._weights = {
            entity_id: float(weights.get(reference, 1))
            for entity_id, reference in zip(self._members, references, strict=True)
        }
        self._offsets = {
            entity_id: float(offsets.get(reference, 0))
            for entity_id, reference in zip(self._members, references, strict=True)
        }
        self._statistic: str = options.get(CONF_STATISTIC, "mean")
        precision = options.get(CONF_PRECISION)
        self._precision = None if precision is None else int(precision)
        if self._precision is not None:
            self._attr_suggested_display_precision = self._precision
        self._min_members = int(options.get(CONF_MIN_MEMBERS, 1))
        self._stale = timedelta(minutes=float(options.get(CONF_STALE_MINUTES, 0)))
        self._max_deviation = float(options.get(CONF_MAX_DEVIATION, 0))
        #: The unit and device class shown, see _reference_unit.
        self._unit: tuple[str | None, Any] | None = None

    async def async_added_to_hass(self) -> None:
        """Follow the members, and the clock when stale members are left out."""
        self.async_on_remove(
            async_track_state_change_event(self.hass, self._members, self._async_changed)
        )
        if self._statistic == "last":
            # A member repeating its value is the latest reading too.
            self.async_on_remove(
                async_track_state_report_event(self.hass, self._members, self._async_changed)
            )
        if self._stale:
            self.async_on_remove(
                async_track_time_interval(self.hass, self._async_tick, _STALE_CHECK)
            )
        self._compute()

    @callback
    def _async_changed(self, _event: Event[EventStateChangedData] | Event[Any]) -> None:
        self._compute()
        self.async_write_ha_state()

    @callback
    def _async_tick(self, _now: Any) -> None:  # noqa: ANN401 - HA passes a datetime
        self._compute()
        self.async_write_ha_state()

    def _compute(self) -> None:
        """Gather the usable readings and work out the statistic."""
        states = {entity_id: self.hass.states.get(entity_id) for entity_id in self._members}
        unit, device_class = self._reference_unit(states)
        excluded: dict[str, str] = {}
        readings: list[Reading] = []
        now = dt_util.utcnow()
        for entity_id, state in states.items():
            reading, reason = self._reading(entity_id, state, unit, device_class, now)
            if reading is None:
                excluded[entity_id] = reason
            else:
                readings.append(reading)
        readings = self._without_outliers(readings, excluded)
        self._attr_extra_state_attributes = {
            "used": [reading.entity_id for reading in readings],
            "excluded": excluded,
        }
        if len(readings) < max(self._min_members, 1):
            self._attr_available = False
            return
        value = combine(self._statistic, readings)
        if self._precision is not None:
            value = round(value, self._precision)
        self._attr_available = True
        self._attr_native_value = value
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = (
            _delta_class(device_class) if self._statistic == "range" else _known(device_class)
        )

    def _reading(
        self,
        entity_id: str,
        state: State | None,
        unit: str | None,
        device_class: Any,  # noqa: ANN401 - attribute value
        now: Any,  # noqa: ANN401 - datetime
    ) -> tuple[Reading | None, str]:
        """Return a member's reading, or None and why it is left out."""
        value = _number(state)
        if state is None or value is None:
            return None, "unavailable"
        if self._stale and now - state.last_reported > self._stale:
            return None, "stale"
        converted = convert(value, state.attributes.get("unit_of_measurement"), unit, device_class)
        if converted is None:
            return None, "unit"
        return (
            Reading(
                entity_id,
                converted + self._offsets[entity_id],
                self._weights[entity_id],
                state.last_reported,
            ),
            "",
        )

    def _without_outliers(self, readings: list[Reading], excluded: dict[str, str]) -> list[Reading]:
        """Leave out readings too far from the median of all of them."""
        if not self._max_deviation or len(readings) < _MIN_FOR_OUTLIERS:
            return readings
        middle = statistics.median(reading.value for reading in readings)
        kept = []
        for reading in readings:
            if abs(reading.value - middle) > self._max_deviation:
                excluded[reading.entity_id] = "outlier"
            else:
                kept.append(reading)
        return kept

    def _reference_unit(self, states: dict[str, State | None]) -> tuple[str | None, Any]:
        """Return the unit and device class to show, kept while members come and go.

        The first member's unit, as long as it reports one; otherwise the unit
        used before, so one member dropping out does not switch W to kW.
        """
        first = states[self._members[0]]
        if first is not None and "unit_of_measurement" in first.attributes:
            self._unit = (
                first.attributes["unit_of_measurement"],
                first.attributes.get("device_class"),
            )
        elif self._unit is None:
            for state in states.values():
                if state is not None and _number(state) is not None:
                    self._unit = (
                        state.attributes.get("unit_of_measurement"),
                        state.attributes.get("device_class"),
                    )
                    break
        return self._unit if self._unit is not None else (None, None)


def _known(device_class: Any) -> Any:  # noqa: ANN401 - attribute value
    """Return the device class if Home Assistant knows it as a sensor class."""
    delta = _delta_class(device_class)
    # _delta_class maps a known class to itself, except temperature.
    return device_class if delta is not None else None
