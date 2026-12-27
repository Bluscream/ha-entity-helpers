"""Entity Helpers: entities made from other entities.

A failover entity shows the first of its sources that is available, and
sends each command to the first source that carries it out. A light can end
with the socket it is plugged into, a Wi-Fi bulb can fall back to its
Bluetooth twin.

A difference sensor shows one sensor minus another; an attribute sensor
shows one attribute of another entity as a sensor of its own. A running
sensor tells from an appliance's power whether it is running.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.const import Platform
from homeassistant.core import Event, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import (
    CONF_HELPER,
    CONF_HIDE_MEMBERS,
    CONF_HIDE_SWITCH,
    CONF_MEMBERS,
    CONF_MINUEND,
    CONF_PLATFORM,
    CONF_POWER,
    CONF_SOURCE,
    CONF_SOURCES,
    CONF_SUBTRAHEND,
    CONF_SWITCH,
    DOMAIN,
    HELPER_COMBINED,
    HELPER_FAILOVER,
    HELPER_PWM,
    HELPER_RUNNING,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


def _platform(entry: ConfigEntry) -> str:
    """Return the entity type the entry sets up."""
    helper = entry.data.get(CONF_HELPER, HELPER_FAILOVER)
    if helper == HELPER_FAILOVER:
        platform: str = entry.data[CONF_PLATFORM]
        return platform
    if helper == HELPER_PWM:
        return Platform.FAN
    if helper == HELPER_RUNNING:
        return Platform.BINARY_SENSOR
    return Platform.SENSOR


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the entry's entity, and for a failover entity its device."""
    if entry.data.get(CONF_HELPER, HELPER_FAILOVER) == HELPER_FAILOVER:
        _setup_failover_device(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, [_platform(entry)])
    loaded = (dict(entry.data), dict(entry.options))

    async def _async_entry_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
        # New settings need a reload; a rename only renames the device.
        if (dict(entry.data), dict(entry.options)) != loaded:
            hass.config_entries.async_schedule_reload(entry.entry_id)
            return
        if _platform(entry) in (Platform.SENSOR, Platform.FAN, Platform.BINARY_SENSOR):
            hass.config_entries.async_schedule_reload(entry.entry_id)
            return
        _rename_device(hass, entry)

    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    if entry.data.get(CONF_HELPER, HELPER_FAILOVER) != HELPER_FAILOVER:
        _follow_renames(hass, entry)
    return True


def _references(entry: ConfigEntry) -> list[str]:
    """Return the entities an entry other than a failover entity is made from."""
    data = entry.data
    singles = [data.get(key) for key in (CONF_MINUEND, CONF_SUBTRAHEND, CONF_SOURCE, CONF_SWITCH)]
    return [*data.get(CONF_MEMBERS, []), *filter(None, singles)]


def _follow_renames(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when one of its entities is renamed or removed.

    The entities follow their sources by entity ID, read once at setup; a reload
    reads the new one from the stored registry ID.
    """
    entities = er.async_get(hass)
    watched = {
        er.async_resolve_entity_id(entities, reference) or reference
        for reference in _references(entry)
    }

    @callback
    def _async_registry_updated(event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        data = event.data
        if (data["action"] == "update" and data.get("old_entity_id") in watched) or (
            data["action"] == "remove" and data["entity_id"] in watched
        ):
            hass.config_entries.async_schedule_reload(entry.entry_id)

    entry.async_on_unload(
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _async_registry_updated)
    )


def _setup_failover_device(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Create the failover entity's device, linked to its sources' devices."""
    devices = dr.async_get(hass)
    identifier = (DOMAIN, entry.entry_id)
    is_new = devices.async_get_device_by_identifier(identifier, entry.entry_id) is None
    device = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={identifier},
        name=entry.title,
        manufacturer="Entity Helpers",
        model=f"Failover {entry.data[CONF_PLATFORM]}",
    )
    # Start in the first source's area; afterwards the area is the user's to change.
    if is_new and (area_id := _first_source_area(hass, entry)) is not None:
        devices.async_update_device(device.id, area_id=area_id)
    # Home Assistant lists devices that share a connection (MAC, Bluetooth
    # address) or an identifier as "Linked devices"; sharing the sources' and
    # the power switch's makes their devices reachable from this one.
    connections, identifiers = _linked(hass, entry)
    identifiers.add(identifier)
    if connections != device.connections or identifiers != device.identifiers:
        devices.async_update_device(
            device.id, new_connections=connections, new_identifiers=identifiers
        )


def _rename_device(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Keep the device named after the entry when the entry is renamed."""
    devices = dr.async_get(hass)
    device = devices.async_get_device_by_identifier((DOMAIN, entry.entry_id), entry.entry_id)
    if device is not None and device.name != entry.title:
        devices.async_update_device(device.id, name=entry.title)


def _linked(
    hass: HomeAssistant, entry: ConfigEntry
) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """Return the connections and identifiers of the sources' and power switch's devices."""
    entities = er.async_get(hass)
    devices = dr.async_get(hass)
    connections: set[tuple[str, str]] = set()
    identifiers: set[tuple[str, str]] = set()
    references = [*entry.data[CONF_SOURCES], *filter(None, [entry.data.get(CONF_POWER)])]
    for reference in references:
        entity_id = er.async_resolve_entity_id(entities, reference)
        registered = entities.async_get(entity_id) if entity_id else None
        if registered is None or registered.device_id is None:
            continue
        # Sub-devices (the sockets of a strip) have nothing of their own to share.
        source_device = devices.async_get(registered.device_id)
        if isinstance(source_device, dr.DeviceEntry):
            connections |= source_device.connections
            identifiers |= {i for i in source_device.identifiers if i[0] != DOMAIN}
    return connections, identifiers


def _first_source_area(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    """Return the area of the first source, or of its device."""
    entities = er.async_get(hass)
    entity_id = er.async_resolve_entity_id(entities, entry.data[CONF_SOURCES][0])
    registered = entities.async_get(entity_id) if entity_id else None
    if registered is None:
        return None
    if registered.area_id is not None:
        return registered.area_id
    device = dr.async_get(hass).async_get(registered.device_id) if registered.device_id else None
    return device.area_id if device else None


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Show the entities a combined sensor or Slow PWM fan hid again; switch a fan's switch off."""
    from .combined_flow import apply_hidden  # noqa: PLC0415 - only needed here
    from .pwm_flow import switch_off  # noqa: PLC0415 - only needed here

    if entry.data.get(CONF_HELPER) == HELPER_COMBINED:
        apply_hidden(
            hass,
            entry.data[CONF_MEMBERS],
            [],
            hidden_before=bool(entry.options.get(CONF_HIDE_MEMBERS)),
            hide=False,
            entry_id=entry.entry_id,
        )
    elif entry.data.get(CONF_HELPER) == HELPER_PWM:
        apply_hidden(
            hass,
            [entry.data[CONF_SWITCH]],
            [],
            hidden_before=bool(entry.options.get(CONF_HIDE_SWITCH)),
            hide=False,
            entry_id=entry.entry_id,
        )
        # Without the fan nothing would ever switch it off again.
        await switch_off(hass, entry.data[CONF_SWITCH])


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the entity and its state subscriptions."""
    return await hass.config_entries.async_unload_platforms(entry, [_platform(entry)])
