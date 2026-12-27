"""Tests for an entity that shows whether the device is really on."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.components.light import ColorMode
from homeassistant.config_entries import SOURCE_RECONFIGURE
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.helpers import entity_registry as er

from custom_components.entity_helpers.const import (
    CONF_COMMAND_TIMEOUT,
    CONF_POWER_ON_TIMEOUT,
    CONF_STATE_ENTITY,
    CONF_VERIFY_TIMEOUT,
    DOMAIN,
)

from .conftest import SyntheticClimate, SyntheticLight, SyntheticSwitch, add, start_flow
from .test_failover import call

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

SOURCES = ["switch.tv_box", "switch.tv_socket"]
METER = "switch.tv_meter"


async def create(
    hass: HomeAssistant, name: str, sources: list[str], state_entity: str
) -> dict[str, Any]:
    """Run the setup flow with a state entity."""
    flow = await start_flow(hass, "failover")
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"name": name, "sources": sources, CONF_STATE_ENTITY: state_entity}
    )
    await hass.async_block_till_done()
    return dict(result)


async def configure(
    hass: HomeAssistant, verify: float = 0, state_entity: str | None = METER
) -> None:
    """Submit the settings form."""
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    data: dict[str, Any] = {
        "sources": SOURCES,
        CONF_POWER_ON_TIMEOUT: 30,
        CONF_COMMAND_TIMEOUT: 45,
        CONF_VERIFY_TIMEOUT: verify,
    }
    if state_entity:
        data[CONF_STATE_ENTITY] = state_entity
    result = await hass.config_entries.options.async_configure(flow["flow_id"], data)
    assert result["type"] == "create_entry", result
    await hass.async_block_till_done()


@pytest.fixture
async def tv(hass: HomeAssistant) -> tuple[SyntheticSwitch, SyntheticSwitch, SyntheticSwitch]:
    """Return a TV's box (off), its socket (on) and its power meter's sensor (off)."""
    box, socket = SyntheticSwitch("TV Box"), SyntheticSwitch("TV Socket")
    meter = SyntheticSwitch("TV Meter")
    socket._attr_is_on = True
    await add(hass, box, socket, meter)
    result = await create(hass, "TV", SOURCES, METER)
    assert result["type"] == "create_entry", result
    return box, socket, meter


type Tv = tuple[SyntheticSwitch, SyntheticSwitch, SyntheticSwitch]


async def show(hass: HomeAssistant, meter: SyntheticSwitch, *, on: bool) -> None:
    """Let the meter report."""
    meter._attr_is_on = on
    meter.async_write_ha_state()
    await hass.async_block_till_done()


async def test_state_entity_decides(hass: HomeAssistant, tv: Tv) -> None:
    """The TV is on while its box is off; the active source stays the box."""
    _box, _socket, meter = tv
    assert hass.states.get("switch.tv").state == STATE_OFF
    await show(hass, meter, on=True)
    state = hass.states.get("switch.tv")
    assert state.state == STATE_ON
    assert state.attributes["state_entity"] == METER
    assert state.attributes["active_entity_id"] == "switch.tv_box"


async def test_box_dropping_out_does_not_show_the_socket(hass: HomeAssistant, tv: Tv) -> None:
    """With the box gone the always-on socket is active, but the TV still shows off."""
    box, _socket, _meter = tv
    box.set_up(up=False)
    await hass.async_block_till_done()
    state = hass.states.get("switch.tv")
    assert state.attributes["active_entity_id"] == "switch.tv_socket"
    assert state.state == STATE_OFF


async def test_unknown_without_a_reading(hass: HomeAssistant, tv: Tv) -> None:
    """With no reading and only the always-on socket left, a toggle never cuts it."""
    box, socket, meter = tv
    box.set_up(up=False)
    meter.set_up(up=False)
    await hass.async_block_till_done()
    assert hass.states.get("switch.tv").state == STATE_UNKNOWN
    await call(hass, "toggle", "switch.tv")
    assert socket.calls == [("on", {})]


async def test_unavailable_with_every_source_down(hass: HomeAssistant, tv: Tv) -> None:
    """An entity that cannot be commanded is unavailable, whatever the meter says."""
    box, socket, meter = tv
    box.set_up(up=False)
    socket.set_up(up=False)
    await show(hass, meter, on=True)
    assert hass.states.get("switch.tv").state == STATE_UNAVAILABLE


async def test_toggle_goes_by_the_shown_state(hass: HomeAssistant, tv: Tv) -> None:
    """Toggling a TV that is on turns it off, although its box shows off."""
    box, socket, meter = tv
    await show(hass, meter, on=True)
    await call(hass, "toggle", "switch.tv")
    assert box.calls == [("off", {})]
    assert socket.calls == []


async def test_lagging_meter_never_cuts_the_socket(hass: HomeAssistant, tv: Tv) -> None:
    """Confirmation asks the source, not the slow meter, so the socket is not tried."""
    box, socket, meter = tv
    await configure(hass, verify=0.05)
    await call(hass, "turn_on", "switch.tv_box")
    await show(hass, meter, on=True)
    box.calls.clear()
    await call(hass, "turn_off", "switch.tv")
    assert box.calls == [("off", {})]
    assert socket.calls == []
    assert hass.states.get("switch.tv").state == STATE_ON


async def test_follows_a_rename_and_survives_removal(hass: HomeAssistant, tv: Tv) -> None:
    """A renamed state entity is followed; a removed one leaves the state unknown."""
    _box, _socket, meter = tv
    registry = er.async_get(hass)
    registry.async_update_entity(METER, new_entity_id="switch.tv_watts")
    await hass.async_block_till_done()
    await show(hass, meter, on=True)
    state = hass.states.get("switch.tv")
    assert (state.state, state.attributes["state_entity"]) == (STATE_ON, "switch.tv_watts")
    registry.async_remove("switch.tv_watts")
    await hass.async_block_till_done()
    state = hass.states.get("switch.tv")
    assert state.state == STATE_UNKNOWN
    assert "state_entity" not in state.attributes


async def test_can_be_cleared(hass: HomeAssistant, tv: Tv) -> None:
    """Leaving the field empty removes the state entity."""
    await show(hass, tv[2], on=True)
    await configure(hass, state_entity=None)
    state = hass.states.get("switch.tv")
    assert state.state == STATE_OFF
    assert "state_entity" not in state.attributes


async def test_light_keeps_its_brightness(hass: HomeAssistant) -> None:
    """A light is on by its state entity, with the active light's brightness."""
    await add(
        hass,
        SyntheticLight("L A", (ColorMode.BRIGHTNESS,)),
        SyntheticLight("L B", (ColorMode.BRIGHTNESS,)),
        meter := SyntheticSwitch("L Meter"),
    )
    result = await create(hass, "L", ["light.l_a", "light.l_b"], "switch.l_meter")
    assert result["type"] == "create_entry", result
    await call(hass, "turn_on", "light.l", brightness=90)
    assert hass.states.get("light.l").state == STATE_OFF
    await show(hass, meter, on=True)
    state = hass.states.get("light.l")
    assert (state.state, state.attributes["brightness"]) == (STATE_ON, 90)


async def test_invalid_state_entities(hass: HomeAssistant, tv: Tv) -> None:
    """Missing, failover and unfit entities are refused, and thermostats altogether."""
    del tv
    for chosen in ("binary_sensor.missing", "switch.tv"):
        result = await create(hass, "Other", SOURCES[::-1], chosen)
        assert result["errors"] == {"base": "state_invalid"}
    result = await create(hass, "Other", SOURCES[::-1], "switch.tv_box")
    assert result["errors"] == {"base": "state_is_source"}
    modes = [HVACMode.HEAT, HVACMode.OFF]
    await add(
        hass, SyntheticClimate("C A", modes, (5, 30)), SyntheticClimate("C B", modes, (5, 30))
    )
    result = await create(hass, "C", ["climate.c_a", "climate.c_b"], METER)
    assert result["errors"] == {"base": "state_climate"}


async def test_forms_keep_it(hass: HomeAssistant, tv: Tv) -> None:
    """Both forms are filled in with the state entity; saving sends no command."""
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    schema = flow["data_schema"]
    assert schema is not None
    suggested = {str(key): key.description for key in schema.schema}
    assert suggested[CONF_STATE_ENTITY] == {"suggested_value": METER}
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"sources": SOURCES, CONF_STATE_ENTITY: METER}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert hass.states.get("switch.tv").attributes["state_entity"] == METER
    assert [device.calls for device in tv] == [[], [], []]
