"""Forms and checks for the Slow PWM fan."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import probatio as vol
from homeassistant.const import CONF_NAME, SERVICE_TURN_OFF, STATE_ON
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector

from .const import (
    CONF_CYCLE_MINUTES,
    CONF_HIDE_SWITCH,
    CONF_LONGEST_RUN_MINUTES,
    CONF_MIN_SWITCH_MINUTES,
    CONF_SHORTEST_PAUSE_MINUTES,
    CONF_STOP_AFTER_MINUTES,
    CONF_SWITCH,
    DEFAULT_CYCLE_MINUTES,
    DOMAIN,
    PWM_DOMAINS,
)
from .sensor import resolve
from .sensor_flow import SensorFlowError, reference

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)
_OWN_ENTITY = "own_entity"
_MIN_TOO_LONG = "min_switch_too_long"
_RUN_NEEDS_PAUSE = "run_needs_pause"
_LIMIT_TOO_SHORT = "limit_too_short"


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
    for key in (CONF_LONGEST_RUN_MINUTES, CONF_SHORTEST_PAUSE_MINUTES, CONF_STOP_AFTER_MINUTES):
        fields[vol.Required(key, default=0)] = _minutes(0, 100_000)
    fields[vol.Required(CONF_HIDE_SWITCH, default=True)] = selector.BooleanSelector()
    return vol.Schema(fields)


async def switch_off(hass: HomeAssistant, switch_reference: str) -> None:
    """Switch a fan's (former) switch off, logging instead of failing when it cannot be."""
    entity_id = resolve(hass, switch_reference)
    state = hass.states.get(entity_id)
    if state is None or state.state != STATE_ON:
        return
    try:
        await hass.services.async_call(
            entity_id.split(".", 1)[0], SERVICE_TURN_OFF, {"entity_id": entity_id}, blocking=True
        )
    except Exception:
        _LOGGER.warning("Could not switch off %s", entity_id, exc_info=True)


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
    longest_run = float(user_input.get(CONF_LONGEST_RUN_MINUTES, 0))
    shortest_pause = float(user_input.get(CONF_SHORTEST_PAUSE_MINUTES, 0))
    if bool(longest_run) != bool(shortest_pause):
        raise SensorFlowError(_RUN_NEEDS_PAUSE)
    if longest_run and min(longest_run, shortest_pause) < max(minimum, 1):
        raise SensorFlowError(_LIMIT_TOO_SHORT)
    return (
        {CONF_SWITCH: reference(hass, switch)},
        {
            CONF_CYCLE_MINUTES: cycle,
            CONF_MIN_SWITCH_MINUTES: minimum,
            CONF_LONGEST_RUN_MINUTES: longest_run,
            CONF_SHORTEST_PAUSE_MINUTES: shortest_pause,
            CONF_STOP_AFTER_MINUTES: float(user_input.get(CONF_STOP_AFTER_MINUTES, 0)),
            CONF_HIDE_SWITCH: bool(user_input.get(CONF_HIDE_SWITCH, True)),
        },
    )
