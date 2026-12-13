"""Forms and checks for the Slow PWM fan."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import probatio as vol
from homeassistant.const import CONF_NAME
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector

from .const import (
    CONF_CYCLE_MINUTES,
    CONF_HIDE_SWITCH,
    CONF_MIN_SWITCH_MINUTES,
    CONF_SWITCH,
    DEFAULT_CYCLE_MINUTES,
    DOMAIN,
    PWM_DOMAINS,
)
from .sensor_flow import SensorFlowError, reference

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.core import HomeAssistant

_OWN_ENTITY = "own_entity"
_MIN_TOO_LONG = "min_switch_too_long"


def _minutes(minimum: float, maximum: float) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=minimum,
            max=maximum,
            step="any",
            unit_of_measurement="min",
            mode=selector.NumberSelectorMode.BOX,
        )
    )


def pwm_schema(*, with_name: bool) -> vol.Schema:
    """Return the Slow PWM fan form."""
    fields: dict[Any, Any] = {}
    if with_name:
        fields[vol.Required(CONF_NAME)] = selector.TextSelector()
    fields[vol.Required(CONF_SWITCH)] = selector.EntitySelector(
        selector.EntitySelectorConfig(domain=list(PWM_DOMAINS))
    )
    fields[vol.Required(CONF_CYCLE_MINUTES, default=DEFAULT_CYCLE_MINUTES)] = _minutes(1, 100_000)
    fields[vol.Required(CONF_MIN_SWITCH_MINUTES, default=0)] = _minutes(0, 10_000)
    fields[vol.Required(CONF_HIDE_SWITCH, default=True)] = selector.BooleanSelector()
    return vol.Schema(fields)


def pwm_entry(
    hass: HomeAssistant, user_input: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate the switch and the cycle; return the entry data and options."""
    switch = user_input[CONF_SWITCH]
    registered = er.async_get(hass).async_get(switch)
    if registered is not None and registered.platform == DOMAIN:
        # One of our own entities, e.g. another Slow PWM fan: pulses would interfere.
        raise SensorFlowError(_OWN_ENTITY)
    cycle = float(user_input[CONF_CYCLE_MINUTES])
    minimum = float(user_input.get(CONF_MIN_SWITCH_MINUTES, 0))
    if minimum * 2 > cycle:
        raise SensorFlowError(_MIN_TOO_LONG)
    return (
        {CONF_SWITCH: reference(hass, switch)},
        {
            CONF_CYCLE_MINUTES: cycle,
            CONF_MIN_SWITCH_MINUTES: minimum,
            CONF_HIDE_SWITCH: bool(user_input.get(CONF_HIDE_SWITCH, True)),
        },
    )
