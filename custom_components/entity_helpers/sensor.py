"""Difference and attribute sensors."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

import probatio as vol
from homeassistant.components.sensor import (
    DEVICE_CLASS_STATE_CLASSES,
    UNIT_CONVERTERS,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, EventStateChangedData, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device import async_entity_id_to_device
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ABSOLUTE,
    CONF_ATTRIBUTE,
    CONF_DEVICE_CLASS,
    CONF_HELPER,
    CONF_MINUEND,
    CONF_PRECISION,
    CONF_SOURCE,
    CONF_STATE_CLASS,
    CONF_SUBTRAHEND,
    CONF_UNIT,
    HELPER_COMBINED,
    HELPER_DIFFERENCE,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

#: The longest text a state can hold.
_MAX_STATE = 255
#: Device classes whose difference is a different kind of quantity.
_DELTA_CLASSES = {SensorDeviceClass.TEMPERATURE: SensorDeviceClass.TEMPERATURE_DELTA}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the entry's sensor."""
    if entry.data[CONF_HELPER] == HELPER_COMBINED:
        from .combined import CombinedSensor  # noqa: PLC0415 - it builds on this module

        async_add_entities([CombinedSensor(hass, entry)])
    elif entry.data[CONF_HELPER] == HELPER_DIFFERENCE:
        async_add_entities([DifferenceSensor(hass, entry)])
    else:
        async_add_entities([AttributeSensor(hass, entry)])


def resolve(hass: HomeAssistant, reference: str) -> str:
    """Return the entity ID a stored reference (registry ID or entity ID) names now."""
    return er.async_resolve_entity_id(er.async_get(hass), reference) or reference


def _number(state: State | None) -> float | None:
    """Return the state as a number, or None when it is not one."""
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    try:
        return float(state.state)
    except ValueError:
        return None


def convert(value: float, unit: str | None, to_unit: str | None, device_class: Any) -> float | None:  # noqa: ANN401 - any device class string
    """Return *value* in *to_unit*, or None when the units cannot be converted."""
    if unit == to_unit:
        return value
    converter = UNIT_CONVERTERS.get(device_class)
    if (
        converter is None
        or unit not in converter.VALID_UNITS
        or to_unit not in converter.VALID_UNITS
    ):
        return None
    return converter.convert(value, unit, to_unit)


class _SourcedSensor(SensorEntity):
    """A sensor computed from other entities, shown on the first one's device."""

    _attr_should_poll = False

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, sources: Sequence[str]) -> None:
        """Remember the sources, as entity IDs."""
        self._entry = entry
        self._attr_unique_id = entry.entry_id
        self._attr_name = entry.title
        self._sources = [resolve(hass, reference) for reference in sources]
        # Shown on the first source's device, like Home Assistant's own helpers.
        try:
            self.device_entry = async_entity_id_to_device(hass, self._sources[0])
        except vol.Invalid:
            # The source was deleted: show the sensor as unavailable, on no device.
            self.device_entry = None

    async def async_added_to_hass(self) -> None:
        """Follow the sources."""
        self.async_on_remove(
            async_track_state_change_event(self.hass, self._sources, self._async_source_changed)
        )
        self._compute()

    @callback
    def _async_source_changed(self, _event: Event[EventStateChangedData]) -> None:
        self._compute()
        self.async_write_ha_state()

    def _compute(self) -> None:
        raise NotImplementedError


class DifferenceSensor(_SourcedSensor):
    """The first sensor minus the second, in the first one's unit."""

    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Read the two sensors and the settings."""
        super().__init__(hass, entry, [entry.data[CONF_MINUEND], entry.data[CONF_SUBTRAHEND]])
        self._absolute: bool = entry.options.get(CONF_ABSOLUTE, False)
        self._precision: int | None = entry.options.get(CONF_PRECISION)
        if self._precision is not None:
            self._precision = int(self._precision)
            self._attr_suggested_display_precision = self._precision

    def _compute(self) -> None:
        minuend, subtrahend = (self.hass.states.get(entity_id) for entity_id in self._sources)
        first, second = _number(minuend), _number(subtrahend)
        if minuend is None or subtrahend is None or first is None or second is None:
            self._attr_available = False
            return
        unit = minuend.attributes.get("unit_of_measurement")
        device_class = minuend.attributes.get("device_class")
        second = convert(
            second, subtrahend.attributes.get("unit_of_measurement"), unit, device_class
        )
        if second is None:
            self._attr_available = False
            return
        value = first - second
        if self._absolute:
            value = abs(value)
        if self._precision is not None:
            value = round(value, self._precision)
        self._attr_available = True
        self._attr_native_value = value
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = _delta_class(device_class)


def _delta_class(device_class: Any) -> SensorDeviceClass | None:  # noqa: ANN401 - attribute value
    """Return the device class of a difference between two sensors of *device_class*."""
    try:
        known = SensorDeviceClass(device_class)
    except ValueError:
        return None
    delta = _DELTA_CLASSES.get(known, known)
    # These sensors are measurements; classes that are only totals (energy,
    # gas, money) would make Home Assistant reject them.
    if SensorStateClass.MEASUREMENT not in DEVICE_CLASS_STATE_CLASSES.get(
        delta, {SensorStateClass.MEASUREMENT}
    ):
        return None
    return delta


class AttributeSensor(_SourcedSensor):
    """One attribute of another entity, as a sensor of its own."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Read the source, the attribute and how to present it."""
        super().__init__(hass, entry, [entry.data[CONF_SOURCE]])
        self._attribute: str = entry.data[CONF_ATTRIBUTE]
        options = entry.options
        self._attr_native_unit_of_measurement = options.get(CONF_UNIT) or None
        device_class = options.get(CONF_DEVICE_CLASS)
        self._attr_device_class = SensorDeviceClass(device_class) if device_class else None
        state_class = options.get(CONF_STATE_CLASS)
        self._attr_state_class = SensorStateClass(state_class) if state_class else None
        #: A unit or state class makes the sensor numeric: other values are unknown.
        self._numeric = bool(
            self._attr_native_unit_of_measurement or self._attr_state_class or device_class
        ) and device_class not in (
            SensorDeviceClass.ENUM,
            SensorDeviceClass.TIMESTAMP,
            SensorDeviceClass.DATE,
        )

    def _compute(self) -> None:
        state = self.hass.states.get(self._sources[0])
        if (
            state is None
            or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            or self._attribute not in state.attributes
        ):
            self._attr_available = False
            return
        self._attr_available = True
        self._attr_native_value = self._value(state.attributes[self._attribute])

    def _value(self, raw: Any) -> Any:  # noqa: ANN401, PLR0911 - untyped values; one return per kind
        """Return the attribute as a state."""
        if raw is None:
            return None
        if self.device_class in (SensorDeviceClass.TIMESTAMP, SensorDeviceClass.DATE):
            return _moment(raw, self.device_class)
        if self._numeric:
            if isinstance(raw, bool):
                return None
            try:
                return float(raw)
            except TypeError, ValueError:
                return None
        if isinstance(raw, bool | int | float):
            return raw
        if isinstance(raw, Mapping | list | tuple | set):
            raw = ", ".join(str(item) for item in raw)
        return str(raw)[:_MAX_STATE]


def _moment(raw: Any, device_class: SensorDeviceClass) -> datetime | date | None:  # noqa: ANN401 - attribute value
    """Return an attribute as the datetime or date a timestamp or date sensor needs."""
    if device_class == SensorDeviceClass.TIMESTAMP:
        moment = raw if isinstance(raw, datetime) else dt_util.parse_datetime(str(raw))
        # Home Assistant needs the time zone of a timestamp.
        return moment if moment is not None and moment.tzinfo is not None else None
    if isinstance(raw, datetime):
        return raw.date()
    return raw if isinstance(raw, date) else dt_util.parse_date(str(raw)[:10])
