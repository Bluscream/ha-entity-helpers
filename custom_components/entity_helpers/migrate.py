"""Move the entries of Entity Failover, this integration's former name, over here.

Each failover entity is recreated under Entity Helpers, then the old one is
removed and the new entity takes over its entity ID, name, icon, area,
aliases and labels, and the device its area, name and labels. Automations,
scripts and dashboards keep working because the entity ID stays.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import SOURCE_IMPORT
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import CONF_HELPER, DOMAIN, HELPER_FAILOVER, LEGACY_DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

#: Registry fields the user can set on an entity, copied to its replacement.
_ENTITY_FIELDS = ("name", "icon", "area_id", "aliases", "labels", "hidden_by", "disabled_by")
_DEVICE_FIELDS = ("name_by_user", "area_id", "labels", "disabled_by")


def legacy_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Return the Entity Failover entries still to move."""
    return hass.config_entries.async_entries(LEGACY_DOMAIN, include_ignore=False)


async def async_migrate(hass: HomeAssistant) -> list[str]:
    """Move every Entity Failover entry; return the titles of those moved."""
    # One after another: each move frees entity IDs the next may need.
    return [old.title for old in legacy_entries(hass) if await _async_move(hass, old)]


async def _async_move(hass: HomeAssistant, old: ConfigEntry) -> bool:
    """Recreate one entry here, then remove the old one and take over its IDs."""
    entities = er.async_get(hass)
    devices = dr.async_get(hass)
    old_entities = er.async_entries_for_config_entry(entities, old.entry_id)
    old_device = devices.async_get_device_by_identifier((LEGACY_DOMAIN, old.entry_id), old.entry_id)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_IMPORT},
        data={
            "title": old.title,
            "data": {**old.data, CONF_HELPER: HELPER_FAILOVER},
            "options": dict(old.options),
        },
    )
    if result["type"] is not FlowResultType.CREATE_ENTRY:
        _LOGGER.warning("Could not move %s: %s", old.title, result.get("reason"))
        return False
    new = result["result"]
    # Removing the old entry frees its entity ID for the new entity.
    await hass.config_entries.async_remove(old.entry_id)
    new_entities = er.async_entries_for_config_entry(entities, new.entry_id)
    for old_entity, new_entity in zip(old_entities, new_entities, strict=False):
        changes: dict[str, Any] = {field: getattr(old_entity, field) for field in _ENTITY_FIELDS}
        if (
            hass.states.get(old_entity.entity_id) is None
            and entities.async_get(old_entity.entity_id) is None
        ):
            changes["new_entity_id"] = old_entity.entity_id
        entities.async_update_entity(new_entity.entity_id, **changes)
    new_device = devices.async_get_device_by_identifier((DOMAIN, new.entry_id), new.entry_id)
    if old_device is not None and new_device is not None:
        devices.async_update_device(
            new_device.id, **{field: getattr(old_device, field) for field in _DEVICE_FIELDS}
        )
    _LOGGER.info("Moved %s from Entity Failover", old.title)
    return True
