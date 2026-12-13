"""Difference sensors, attribute sensors and the move from Entity Failover."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.entity_helpers.capabilities import light_capabilities
from custom_components.entity_helpers.const import DOMAIN, LEGACY_DOMAIN

from .conftest import SyntheticLight, SyntheticSwitch, add, start_flow

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

CELSIUS = {"unit_of_measurement": "°C", "device_class": "temperature"}


async def finish(hass: HomeAssistant, flow: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """Submit a form and wait for the entry to set up."""
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], data)
    await hass.async_block_till_done()
    return dict(result)


async def test_difference(hass: HomeAssistant) -> None:
    """The difference is in the first sensor's unit, and unavailable with either sensor."""
    hass.states.async_set("sensor.room", "21.5", CELSIUS)
    hass.states.async_set("sensor.door", "20.0", CELSIUS)
    result = await finish(
        hass,
        await start_flow(hass, "difference"),
        {"name": "Room minus door", "minuend": "sensor.room", "subtrahend": "sensor.door"},
    )
    assert result["type"] == "create_entry", result
    state = hass.states.get("sensor.room_minus_door")
    assert state is not None
    assert float(state.state) == 1.5
    assert state.attributes["unit_of_measurement"] == "°C"
    assert state.attributes["device_class"] == "temperature_delta"
    assert state.attributes["state_class"] == "measurement"
    # A Fahrenheit sensor is converted: 77 °F is 25 °C.
    hass.states.async_set("sensor.door", "77", {**CELSIUS, "unit_of_measurement": "°F"})
    await hass.async_block_till_done()
    assert round(float(hass.states.get("sensor.room_minus_door").state), 3) == -3.5  # type: ignore[union-attr]
    hass.states.async_set("sensor.door", STATE_UNAVAILABLE)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.room_minus_door").state == STATE_UNAVAILABLE  # type: ignore[union-attr]


async def test_difference_options(hass: HomeAssistant) -> None:
    """Configure makes the difference positive and rounds it."""
    hass.states.async_set("sensor.a", "20.04", CELSIUS)
    hass.states.async_set("sensor.b", "21.5", CELSIUS)
    await finish(
        hass,
        await start_flow(hass, "difference"),
        {"name": "Diff", "minuend": "sensor.a", "subtrahend": "sensor.b"},
    )
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    assert flow["step_id"] == "difference"
    result = await hass.config_entries.options.async_configure(
        flow["flow_id"],
        {"minuend": "sensor.a", "subtrahend": "sensor.b", "absolute": True, "precision": 1},
    )
    await hass.async_block_till_done()
    assert result["type"] == "create_entry", result
    assert hass.states.get("sensor.diff").state == "1.5"  # type: ignore[union-attr]


async def test_difference_rejects_bad_sensors(hass: HomeAssistant) -> None:
    """Units that cannot be converted, or the same sensor twice, are refused."""
    hass.states.async_set("sensor.t", "20", CELSIUS)
    hass.states.async_set("sensor.h", "50", {"unit_of_measurement": "%"})
    flow = await start_flow(hass, "difference")
    result = await finish(
        hass, flow, {"name": "X", "minuend": "sensor.t", "subtrahend": "sensor.h"}
    )
    assert result["errors"] == {"base": "incompatible_units"}
    result = await finish(
        hass, flow, {"name": "X", "minuend": "sensor.t", "subtrahend": "sensor.t"}
    )
    assert result["errors"] == {"base": "same_sensor"}


async def test_attribute(hass: HomeAssistant) -> None:
    """A well-known attribute gets its unit and classes filled in."""
    hass.states.async_set(
        "climate.bedroom", "heat", {"current_temperature": 20.8, "hvac_action": "idle"}
    )
    flow = await start_flow(hass, "attribute")
    flow = await finish(hass, flow, {"name": "Bedroom now", "source": "climate.bedroom"})
    assert flow["step_id"] == "attribute_details", flow
    result = await finish(hass, flow, {"attribute": "current_temperature"})
    assert result["type"] == "create_entry", result
    state = hass.states.get("sensor.bedroom_now")
    assert state is not None
    assert float(state.state) == 20.8
    assert state.attributes["unit_of_measurement"] == "°C"
    assert state.attributes["device_class"] == "temperature"
    # A missing attribute makes the sensor unavailable.
    hass.states.async_set("climate.bedroom", "heat", {})
    await hass.async_block_till_done()
    assert hass.states.get("sensor.bedroom_now").state == STATE_UNAVAILABLE  # type: ignore[union-attr]


async def test_text_attribute(hass: HomeAssistant) -> None:
    """An attribute that is not a number is shown as text."""
    hass.states.async_set("climate.bedroom", "heat", {"hvac_action": "idle"})
    flow = await finish(
        hass, await start_flow(hass, "attribute"), {"name": "Action", "source": "climate.bedroom"}
    )
    await finish(hass, flow, {"attribute": "hvac_action"})
    assert hass.states.get("sensor.action").state == "idle"  # type: ignore[union-attr]
    flow = await finish(
        hass, await start_flow(hass, "attribute"), {"name": "Nope", "source": "climate.bedroom"}
    )
    result = await finish(hass, flow, {"attribute": "humidity"})
    assert result["errors"] == {"base": "missing_attribute"}


async def test_move_from_entity_failover(hass: HomeAssistant) -> None:
    """A failover entity made with Entity Failover keeps its entity ID, name and area."""
    await add(hass, SyntheticLight("Bulb", ("onoff",)), SyntheticSwitch("Plug"))  # type: ignore[arg-type]
    entities = er.async_get(hass)
    sources = [entities.async_get(e).id for e in ("light.bulb", "switch.plug")]  # type: ignore[union-attr]
    old = ConfigEntry(
        data={
            "sources": sources,
            "platform": "light",
            "capabilities": light_capabilities([hass.states.get("light.bulb").attributes]),  # type: ignore[union-attr]
        },
        discovery_keys=MappingProxyType({}),
        domain=LEGACY_DOMAIN,
        minor_version=1,
        options={"command_timeout": 10},
        source="user",
        subentries_data=None,
        title="Desk lamp",
        unique_id=None,
        version=1,
    )
    await hass.config_entries.async_add(old)
    await hass.async_block_till_done()
    old_entity = entities.async_get_or_create(
        "light", LEGACY_DOMAIN, old.entry_id, config_entry=old, suggested_object_id="desk_lamp"
    )
    entities.async_update_entity(old_entity.entity_id, name="My desk lamp", icon="mdi:lamp")
    devices = dr.async_get(hass)
    old_device = devices.async_get_or_create(
        config_entry_id=old.entry_id, identifiers={(LEGACY_DOMAIN, old.entry_id)}, name="Desk lamp"
    )
    devices.async_update_device(old_device.id, name_by_user="Lamp on the desk")

    flow = await start_flow(hass, "import_legacy")
    assert flow["step_id"] == "import_legacy", flow
    assert "Desk lamp" in flow["description_placeholders"]["entities"]
    result = await finish(hass, flow, {})
    assert result["reason"] == "legacy_imported", result

    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == []
    new_entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert new_entry.options["command_timeout"] == 10
    moved = entities.async_get(old_entity.entity_id)
    assert moved is not None
    assert moved.platform == DOMAIN
    assert (moved.name, moved.icon) == ("My desk lamp", "mdi:lamp")
    device = devices.async_get_device_by_identifier(
        (DOMAIN, new_entry.entry_id), new_entry.entry_id
    )
    assert device is not None
    assert device.name_by_user == "Lamp on the desk"
    assert hass.states.get(old_entity.entity_id) is not None
