"""Forms and checks for the combined sensor."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

import probatio as vol
from homeassistant.const import CONF_NAME
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector

from .const import (
    CONF_HELPER,
    CONF_HIDE_MEMBERS,
    CONF_HIDE_SWITCH,
    CONF_MAX_DEVIATION,
    CONF_MEMBERS,
    CONF_MIN_MEMBERS,
    CONF_OFFSETS,
    CONF_PRECISION,
    CONF_STALE_MINUTES,
    CONF_STATISTIC,
    CONF_SWITCH,
    CONF_WEIGHTS,
    DOMAIN,
    HELPER_COMBINED,
    HELPER_PWM,
    NUMBER_DOMAINS,
    STATISTICS,
)
from .sensor import _number, convert, resolve
from .sensor_flow import SensorFlowError, reference

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from homeassistant.core import HomeAssistant

#: Whether to show the per-member weights and offsets next.
CONF_ADJUST = "adjust"
_TOO_FEW_MEMBERS = "too_few_members"
_SAME_MEMBER = "same_member"
_INCOMPATIBLE_UNITS = "incompatible_units"
_MIN_MEMBERS_TOO_HIGH = "min_members_too_high"
_MIN_COUNT = 2
_WEIGHT = "Weight · {}"
_OFFSET = "Offset · {}"


def _box(
    minimum: float, maximum: float, step: float | Literal["any"], unit: str | None = None
) -> selector.NumberSelector:
    config = selector.NumberSelectorConfig(
        min=minimum, max=maximum, step=step, mode=selector.NumberSelectorMode.BOX
    )
    if unit is not None:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


def combined_schema(*, with_name: bool) -> vol.Schema:
    """Return the combined sensor form."""
    fields: dict[Any, Any] = {}
    if with_name:
        fields[vol.Required(CONF_NAME)] = selector.TextSelector()
    fields[vol.Required(CONF_MEMBERS)] = selector.EntitySelector(
        selector.EntitySelectorConfig(domain=list(NUMBER_DOMAINS), multiple=True)
    )
    fields[vol.Required(CONF_STATISTIC, default="median")] = selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=list(STATISTICS),
            mode=selector.SelectSelectorMode.DROPDOWN,
            translation_key=CONF_STATISTIC,
        )
    )
    fields[vol.Optional(CONF_PRECISION)] = _box(0, 6, 1)
    fields[vol.Required(CONF_HIDE_MEMBERS, default=False)] = selector.BooleanSelector()
    fields[vol.Required(CONF_MIN_MEMBERS, default=1)] = _box(1, 100, 1)
    fields[vol.Required(CONF_STALE_MINUTES, default=0)] = _box(0, 10080, 1, "min")
    fields[vol.Required(CONF_MAX_DEVIATION, default=0)] = _box(0, 1_000_000, "any")
    fields[vol.Required(CONF_ADJUST, default=False)] = selector.BooleanSelector()
    return vol.Schema(fields)


def combined_entry(
    hass: HomeAssistant, user_input: Mapping[str, Any], previous: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate the members and settings; return the entry data and options.

    *previous* holds the options so far, whose weights and offsets are kept
    for members that stay.
    """
    members: list[str] = user_input[CONF_MEMBERS]
    if len(members) < _MIN_COUNT:
        raise SensorFlowError(_TOO_FEW_MEMBERS)
    if len(set(members)) != len(members):
        raise SensorFlowError(_SAME_MEMBER)
    references = [reference(hass, entity_id) for entity_id in members]
    _check_units(hass, members)
    min_members = int(user_input.get(CONF_MIN_MEMBERS, 1))
    if min_members > len(members):
        raise SensorFlowError(_MIN_MEMBERS_TOO_HIGH)
    options: dict[str, Any] = {
        CONF_STATISTIC: user_input[CONF_STATISTIC],
        CONF_HIDE_MEMBERS: bool(user_input.get(CONF_HIDE_MEMBERS)),
        CONF_MIN_MEMBERS: min_members,
        CONF_STALE_MINUTES: float(user_input.get(CONF_STALE_MINUTES, 0)),
        CONF_MAX_DEVIATION: float(user_input.get(CONF_MAX_DEVIATION, 0)),
        CONF_WEIGHTS: _kept(previous.get(CONF_WEIGHTS, {}), references),
        CONF_OFFSETS: _kept(previous.get(CONF_OFFSETS, {}), references),
    }
    if user_input.get(CONF_PRECISION) is not None:
        options[CONF_PRECISION] = int(user_input[CONF_PRECISION])
    return {CONF_MEMBERS: references}, options


def _kept(values: Mapping[str, float], references: list[str]) -> dict[str, float]:
    return {ref: value for ref, value in values.items() if ref in references}


def _check_units(hass: HomeAssistant, members: list[str]) -> None:
    """Refuse members whose units cannot be converted into the first one's."""
    # Only members with a number now: an unavailable one carries no unit to compare.
    states = [
        state
        for entity_id in members
        if (state := hass.states.get(entity_id)) is not None and _number(state) is not None
    ]
    with_unit = [state for state in states if "unit_of_measurement" in state.attributes]
    if not with_unit:
        return
    if len(with_unit) != len(states):
        # A member without a unit could never be put into the others' unit.
        raise SensorFlowError(_INCOMPATIBLE_UNITS)
    first = with_unit[0].attributes
    for state in with_unit[1:]:
        if (
            convert(
                1.0,
                state.attributes["unit_of_measurement"],
                first["unit_of_measurement"],
                first.get("device_class"),
            )
            is None
        ):
            raise SensorFlowError(_INCOMPATIBLE_UNITS)


def adjust_schema(hass: HomeAssistant, references: Iterable[str]) -> vol.Schema:
    """Return the form with a weight and an offset for each member."""
    fields: dict[Any, Any] = {}
    for ref in references:
        entity_id = resolve(hass, ref)
        fields[vol.Required(_WEIGHT.format(entity_id), default=1)] = _box(0, 1000, "any")
        fields[vol.Required(_OFFSET.format(entity_id), default=0)] = _box(
            -1_000_000, 1_000_000, "any"
        )
    return vol.Schema(fields)


def adjust_suggested(hass: HomeAssistant, options: Mapping[str, Any]) -> dict[str, Any]:
    """Return the current weights and offsets as the form shows them."""
    suggested: dict[str, Any] = {}
    for ref, weight in options.get(CONF_WEIGHTS, {}).items():
        suggested[_WEIGHT.format(resolve(hass, ref))] = weight
    for ref, offset in options.get(CONF_OFFSETS, {}).items():
        suggested[_OFFSET.format(resolve(hass, ref))] = offset
    return suggested


def adjust_options(
    hass: HomeAssistant, references: Iterable[str], user_input: Mapping[str, Any]
) -> tuple[dict[str, float], dict[str, float]]:
    """Return the weights and offsets that differ from 1 and 0."""
    weights: dict[str, float] = {}
    offsets: dict[str, float] = {}
    for ref in references:
        entity_id = resolve(hass, ref)
        weight = float(user_input.get(_WEIGHT.format(entity_id), 1))
        offset = float(user_input.get(_OFFSET.format(entity_id), 0))
        if weight != 1:
            weights[ref] = weight
        if offset:
            offsets[ref] = offset
    return weights, offsets


def apply_hidden(  # noqa: PLR0913 - each argument is needed to tell whose hiding it is
    hass: HomeAssistant,
    before: Iterable[str],
    after: Iterable[str],
    *,
    hidden_before: bool,
    hide: bool,
    entry_id: str | None = None,
) -> None:
    """Hide the entities in *after*, and show again those this entry hid that it no longer hides.

    Only entities this entry hid itself (*hidden_before*) are shown again, and
    not while another Entity Helpers entry still hides them; entities hidden by
    the user or by another integration are left alone.
    """
    registry = er.async_get(hass)
    after_ids = {resolve(hass, ref) for ref in after} if hide else set()
    for entity_id in after_ids:
        registered = registry.async_get(entity_id)
        if registered is not None and registered.hidden_by is None:
            registry.async_update_entity(entity_id, hidden_by=er.RegistryEntryHider.INTEGRATION)
    if not hidden_before:
        return
    for entity_id in {resolve(hass, ref) for ref in before} - after_ids:
        registered = registry.async_get(entity_id)
        if (
            registered is not None
            and registered.hidden_by is er.RegistryEntryHider.INTEGRATION
            and entity_id not in hidden_by_entries(hass, exclude=entry_id)
        ):
            registry.async_update_entity(entity_id, hidden_by=None)


def hidden_by_entries(hass: HomeAssistant, *, exclude: str | None) -> set[str]:
    """Return the entities Entity Helpers entries other than *exclude* keep hidden."""
    hidden: set[str] = set()
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.entry_id == exclude:
            continue
        helper = entry.data.get(CONF_HELPER)
        if helper == HELPER_COMBINED and entry.options.get(CONF_HIDE_MEMBERS):
            hidden |= {resolve(hass, ref) for ref in entry.data[CONF_MEMBERS]}
        elif helper == HELPER_PWM and entry.options.get(CONF_HIDE_SWITCH):
            hidden.add(resolve(hass, entry.data[CONF_SWITCH]))
    return hidden
