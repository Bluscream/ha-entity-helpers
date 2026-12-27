"""Form and checks for the running sensor."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import probatio as vol
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import CONF_NAME
from homeassistant.helpers import selector

from .const import (
    CONF_DROPOUT_MINUTES,
    CONF_OFF_BELOW,
    CONF_OFF_DELAY,
    CONF_ON_ABOVE,
    CONF_ON_DELAY,
    CONF_SOURCE,
    DEFAULT_DROPOUT_MINUTES,
    DEFAULT_OFF_DELAY,
)
from .sensor_flow import SensorFlowError, reference

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.core import HomeAssistant

_LIMITS_ORDER = "limits_order"
_LIMIT_ZERO = "limit_zero"
_NOT_POWER = "not_power"
_CLASSES = (SensorDeviceClass.POWER, SensorDeviceClass.CURRENT)
_SETTINGS = (CONF_ON_ABOVE, CONF_OFF_BELOW, CONF_ON_DELAY, CONF_OFF_DELAY, CONF_DROPOUT_MINUTES)


def _box(maximum: float, unit: str | None = None) -> selector.NumberSelector:
    config = selector.NumberSelectorConfig(
        min=0, max=maximum, step="any", mode=selector.NumberSelectorMode.BOX
    )
    if unit:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


def running_schema(*, with_name: bool) -> vol.Schema:
    """Return the running sensor form."""
    fields: dict[Any, Any] = {}
    if with_name:
        fields[vol.Required(CONF_NAME)] = selector.TextSelector()
    fields[vol.Required(CONF_SOURCE)] = selector.EntitySelector(
        selector.EntitySelectorConfig(domain="sensor", device_class=list(_CLASSES))
    )
    fields[vol.Required(CONF_ON_ABOVE)] = _box(1_000_000)
    fields[vol.Required(CONF_OFF_BELOW)] = _box(1_000_000)
    fields[vol.Required(CONF_ON_DELAY, default=0)] = _box(86_400, "s")
    fields[vol.Required(CONF_OFF_DELAY, default=DEFAULT_OFF_DELAY)] = _box(86_400, "s")
    fields[vol.Required(CONF_DROPOUT_MINUTES, default=DEFAULT_DROPOUT_MINUTES)] = _box(1_440, "min")
    return vol.Schema(fields)


def running_entry(
    hass: HomeAssistant, user_input: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate the source and the limits; return the entry data and options."""
    if user_input[CONF_OFF_BELOW] > user_input[CONF_ON_ABOVE]:
        raise SensorFlowError(_LIMITS_ORDER)
    if user_input[CONF_OFF_BELOW] <= 0:
        # Nothing is below 0 W: the appliance would run forever.
        raise SensorFlowError(_LIMIT_ZERO)
    state = hass.states.get(user_input[CONF_SOURCE])
    if state is not None and state.attributes.get("device_class", _CLASSES[0]) not in _CLASSES:
        raise SensorFlowError(_NOT_POWER)
    return (
        {CONF_SOURCE: reference(hass, user_input[CONF_SOURCE])},
        {key: float(user_input[key]) for key in _SETTINGS},
    )
