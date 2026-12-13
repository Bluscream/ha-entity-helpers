"""Forms and checks for the difference and attribute sensors."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import probatio as vol
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import CONF_NAME
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector

from .const import (
    CONF_ABSOLUTE,
    CONF_ATTRIBUTE,
    CONF_DEVICE_CLASS,
    CONF_MINUEND,
    CONF_PRECISION,
    CONF_SOURCE,
    CONF_STATE_CLASS,
    CONF_SUBTRAHEND,
    CONF_UNIT,
    NUMBER_DOMAINS,
)
from .sensor import convert

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

#: Error keys, see strings.json.
_MISSING_ENTITY = "missing_entity"
_SAME_SENSOR = "same_sensor"
_INCOMPATIBLE_UNITS = "incompatible_units"
_MISSING_ATTRIBUTE = "missing_attribute"
_INVALID_UNIT = "invalid_unit"

#: Guesses for well-known attributes: (device class, state class), unit from the source.
_KNOWN_ATTRIBUTES: dict[str, tuple[SensorDeviceClass, SensorStateClass]] = {
    "current_temperature": (SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT),
    "temperature": (SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT),
    "target_temp_low": (SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT),
    "target_temp_high": (SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT),
    "dew_point": (SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT),
    "apparent_temperature": (SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT),
    "current_humidity": (SensorDeviceClass.HUMIDITY, SensorStateClass.MEASUREMENT),
    "humidity": (SensorDeviceClass.HUMIDITY, SensorStateClass.MEASUREMENT),
    "battery_level": (SensorDeviceClass.BATTERY, SensorStateClass.MEASUREMENT),
    "battery": (SensorDeviceClass.BATTERY, SensorStateClass.MEASUREMENT),
    "pressure": (SensorDeviceClass.PRESSURE, SensorStateClass.MEASUREMENT),
    "wind_speed": (SensorDeviceClass.WIND_SPEED, SensorStateClass.MEASUREMENT),
    "brightness": (SensorDeviceClass.ILLUMINANCE, SensorStateClass.MEASUREMENT),
}
_PERCENT_CLASSES = (SensorDeviceClass.HUMIDITY, SensorDeviceClass.BATTERY)


class SensorFlowError(Exception):
    """The input cannot form the sensor; the message is the error key."""


def reference(hass: HomeAssistant, entity_id: str) -> str:
    """Return how to store an entity: its registry ID, which survives renames."""
    registered = er.async_get(hass).async_get(entity_id)
    if registered is None and hass.states.get(entity_id) is None:
        raise SensorFlowError(_MISSING_ENTITY)
    return registered.id if registered else entity_id


# Difference sensor


def difference_schema(*, with_name: bool) -> vol.Schema:
    """Return the difference sensor form."""
    number_entity = selector.EntitySelector(
        selector.EntitySelectorConfig(domain=list(NUMBER_DOMAINS))
    )
    fields: dict[Any, Any] = {}
    if with_name:
        fields[vol.Required(CONF_NAME)] = selector.TextSelector()
    fields[vol.Required(CONF_MINUEND)] = number_entity
    fields[vol.Required(CONF_SUBTRAHEND)] = number_entity
    fields[vol.Required(CONF_ABSOLUTE, default=False)] = selector.BooleanSelector()
    fields[vol.Optional(CONF_PRECISION)] = selector.NumberSelector(
        selector.NumberSelectorConfig(min=0, max=6, step=1, mode=selector.NumberSelectorMode.BOX)
    )
    return vol.Schema(fields)


def difference_entry(
    hass: HomeAssistant, user_input: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate the two sensors; return the entry data and options."""
    first, second = user_input[CONF_MINUEND], user_input[CONF_SUBTRAHEND]
    if first == second:
        raise SensorFlowError(_SAME_SENSOR)
    data = {CONF_MINUEND: reference(hass, first), CONF_SUBTRAHEND: reference(hass, second)}
    minuend, subtrahend = hass.states.get(first), hass.states.get(second)
    # Units can only be compared while both report them (an unavailable sensor has none).
    if (
        minuend is not None
        and subtrahend is not None
        and "unit_of_measurement" in minuend.attributes
        and "unit_of_measurement" in subtrahend.attributes
    ):
        unit = minuend.attributes.get("unit_of_measurement")
        other = subtrahend.attributes.get("unit_of_measurement")
        if convert(1.0, other, unit, minuend.attributes.get("device_class")) is None:
            raise SensorFlowError(_INCOMPATIBLE_UNITS)
    options: dict[str, Any] = {CONF_ABSOLUTE: user_input.get(CONF_ABSOLUTE, False)}
    if user_input.get(CONF_PRECISION) is not None:
        options[CONF_PRECISION] = int(user_input[CONF_PRECISION])
    return data, options


# Attribute sensor


def source_schema() -> vol.Schema:
    """Return the first attribute sensor form: the name and the entity."""
    return vol.Schema(
        {
            vol.Required(CONF_NAME): selector.TextSelector(),
            vol.Required(CONF_SOURCE): selector.EntitySelector(),
        }
    )


def attribute_schema(source: str) -> vol.Schema:
    """Return the second attribute sensor form: the attribute and how to present it."""
    return vol.Schema(
        {
            vol.Required(CONF_ATTRIBUTE): selector.AttributeSelector(
                selector.AttributeSelectorConfig(entity_id=source)
            ),
            vol.Optional(CONF_UNIT): selector.TextSelector(),
            vol.Optional(CONF_DEVICE_CLASS): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[cls.value for cls in SensorDeviceClass],
                    mode=selector.SelectSelectorMode.DROPDOWN,
                    sort=True,
                )
            ),
            vol.Optional(CONF_STATE_CLASS): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[cls.value for cls in SensorStateClass],
                    mode=selector.SelectSelectorMode.DROPDOWN,
                    translation_key=CONF_STATE_CLASS,
                )
            ),
        }
    )


def attribute_guess(hass: HomeAssistant, source: str, attribute: str | None) -> dict[str, Any]:
    """Suggest a unit, device class and state class for a well-known attribute."""
    if attribute is None or attribute not in _KNOWN_ATTRIBUTES:
        return {}
    device_class, state_class = _KNOWN_ATTRIBUTES[attribute]
    guess: dict[str, Any] = {CONF_DEVICE_CLASS: device_class, CONF_STATE_CLASS: state_class}
    state = hass.states.get(source)
    if device_class == SensorDeviceClass.TEMPERATURE:
        guess[CONF_UNIT] = (state and state.attributes.get("temperature_unit")) or (
            hass.config.units.temperature_unit
        )
    elif device_class in _PERCENT_CLASSES:
        guess[CONF_UNIT] = "%"
    elif device_class == SensorDeviceClass.ILLUMINANCE:
        # A light's brightness is 0-255, not lux.
        return {CONF_STATE_CLASS: state_class}
    return guess


def attribute_options(
    hass: HomeAssistant, source: str, user_input: dict[str, Any]
) -> dict[str, Any]:
    """Validate the attribute and its presentation; return the entry options."""
    state = hass.states.get(source)
    if state is not None and user_input[CONF_ATTRIBUTE] not in state.attributes:
        raise SensorFlowError(_MISSING_ATTRIBUTE)
    if not any(user_input.get(key) for key in (CONF_UNIT, CONF_DEVICE_CLASS, CONF_STATE_CLASS)):
        # Nothing chosen: fill in what a well-known attribute is.
        user_input = {**user_input, **attribute_guess(hass, source, user_input[CONF_ATTRIBUTE])}
    unit = (user_input.get(CONF_UNIT) or "").strip()
    device_class = user_input.get(CONF_DEVICE_CLASS) or None
    if device_class in (
        SensorDeviceClass.ENUM,
        SensorDeviceClass.DATE,
        SensorDeviceClass.TIMESTAMP,
    ) and (unit or user_input.get(CONF_STATE_CLASS)):
        raise SensorFlowError(_INVALID_UNIT)
    return {
        CONF_UNIT: unit,
        CONF_DEVICE_CLASS: device_class or "",
        CONF_STATE_CLASS: user_input.get(CONF_STATE_CLASS) or "",
    }
