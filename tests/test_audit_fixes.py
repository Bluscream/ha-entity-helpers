"""Regression tests for the issues found by the pre-release audit of 0.7.0."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.helpers import entity_registry as er

from custom_components.entity_helpers.combined import Reading, weighted_median
from custom_components.entity_helpers.const import DOMAIN

from .conftest import SyntheticSwitch, add, start_flow
from .test_failover import call
from .test_pwm import MINUTE, Clock
from .test_pwm import create as create_fan

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

CELSIUS = {"unit_of_measurement": "°C", "device_class": "temperature"}
POWER = {"unit_of_measurement": "W", "device_class": "power"}


async def finish(hass: HomeAssistant, flow: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """Submit a flow step and let Home Assistant settle."""
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], data)
    await hass.async_block_till_done()
    return dict(result)


def readings(*pairs: tuple[float, float]) -> list[Reading]:
    """Return readings of (value, weight) pairs."""
    return [Reading(f"sensor.r{i}", value, weight, i) for i, (value, weight) in enumerate(pairs)]


# Slow PWM fan


async def test_repeated_turn_on_keeps_the_cycle(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An automation calling turn_on again and again does not restart the on phase."""
    clock = Clock(hass, monkeypatch)
    socket = await create_fan(hass)
    await call(hass, "turn_on", "fan.fan", percentage=25)  # 15 minutes on, 45 off
    for _ in range(5):
        await clock.advance(10 * MINUTE)
        await call(hass, "turn_on", "fan.fan", percentage=25)
    assert not socket.is_on
    await call(hass, "turn_on", "fan.fan")
    assert not socket.is_on


class FailingSwitch(SyntheticSwitch):
    """A switch whose turn_off can time out."""

    failing = False

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Time out while failing, else switch off."""
        if self.failing:
            msg = "device did not answer"
            raise TimeoutError(msg)
        await super().async_turn_off(**kwargs)


async def test_failing_switch_does_not_stop_the_cycle(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any error from the switch is logged; the next phase is still scheduled."""
    clock = Clock(hass, monkeypatch)
    socket = FailingSwitch("Socket")
    await add(hass, socket)
    flow = await start_flow(hass, "pwm")
    await finish(hass, flow, {"name": "Fan", "switch": "switch.socket", "cycle_minutes": 60})
    await call(hass, "turn_on", "fan.fan", percentage=25)
    socket.failing = True
    await clock.advance(15 * MINUTE)
    assert hass.states.get("fan.fan").attributes["next_change"] is not None
    socket.failing = False
    await clock.advance(45 * MINUTE)
    assert socket.is_on


async def test_switch_appearing_is_put_into_its_phase(hass: HomeAssistant) -> None:
    """A switch that loads after the fan is brought into the current phase."""
    socket = await create_fan(hass)
    await call(hass, "turn_on", "fan.fan", percentage=100)
    hass.states.async_remove("switch.socket")
    await hass.async_block_till_done()
    socket._attr_is_on = False
    socket.async_write_ha_state()
    await hass.async_block_till_done()
    assert socket.is_on


async def test_renamed_switch_is_followed(hass: HomeAssistant) -> None:
    """After the switch is renamed, the fan still switches it."""
    socket = await create_fan(hass)
    await call(hass, "turn_on", "fan.fan", percentage=100)
    er.async_get(hass).async_update_entity("switch.socket", new_entity_id="switch.heater")
    await hass.async_block_till_done()
    await call(hass, "turn_off", "fan.fan")
    assert not socket.is_on


async def test_removing_the_fan_switches_off(hass: HomeAssistant) -> None:
    """A deleted fan does not leave its switch on."""
    socket = await create_fan(hass)
    await call(hass, "turn_on", "fan.fan", percentage=100)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert not socket.is_on


async def test_off_fan_leaves_the_switch_to_others(hass: HomeAssistant) -> None:
    """While off, the fan does not switch off a switch someone else turned on."""
    socket = await create_fan(hass)
    await call(hass, "turn_on", "switch.socket")
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert socket.is_on
    await call(hass, "turn_off", "fan.fan")
    assert not socket.is_on


# Hiding


def _hidden_sensors(hass: HomeAssistant) -> list[str]:
    registry = er.async_get(hass)
    ids = [registry.async_get_or_create("sensor", "test", n).entity_id for n in ("one", "two")]
    for entity_id in ids:
        hass.states.async_set(entity_id, "20", CELSIUS)
        registry.async_update_entity(entity_id, hidden_by=er.RegistryEntryHider.INTEGRATION)
    return ids


async def test_create_leaves_foreign_hiding_alone(hass: HomeAssistant) -> None:
    """Members hidden by another integration stay hidden when hiding is off."""
    ids = _hidden_sensors(hass)
    flow = await start_flow(hass, "combined")
    await finish(
        hass, flow, {"name": "Room", "members": ids, "statistic": "mean", "hide_members": False}
    )
    registry = er.async_get(hass)
    assert all(registry.async_get(e).hidden_by is er.RegistryEntryHider.INTEGRATION for e in ids)
    await hass.config_entries.async_remove(hass.config_entries.async_entries(DOMAIN)[0].entry_id)
    await hass.async_block_till_done()
    assert all(registry.async_get(e).hidden_by is er.RegistryEntryHider.INTEGRATION for e in ids)


async def test_shared_member_stays_hidden(hass: HomeAssistant) -> None:
    """Removing one of two hiding sensors keeps a shared member hidden."""
    registry = er.async_get(hass)
    ids = [registry.async_get_or_create("sensor", "test", n).entity_id for n in ("a", "b", "c")]
    for entity_id in ids:
        hass.states.async_set(entity_id, "20", CELSIUS)
    for name, members in (("One", ids[:2]), ("Two", ids[1:])):
        flow = await start_flow(hass, "combined")
        await finish(
            hass,
            flow,
            {"name": name, "members": members, "statistic": "mean", "hide_members": True},
        )
    first = hass.config_entries.async_entries(DOMAIN)[0]
    await hass.config_entries.async_remove(first.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(ids[0]).hidden_by is None
    assert registry.async_get(ids[1]).hidden_by is er.RegistryEntryHider.INTEGRATION


# Sensors


@pytest.mark.parametrize(
    ("device_class", "value"),
    [("timestamp", "2026-12-13T10:00:00+00:00"), ("date", "2026-12-13"), ("enum", "idle")],
)
async def test_attribute_with_time_classes(
    hass: HomeAssistant, device_class: str, value: str
) -> None:
    """Timestamp and date attributes become proper sensors."""
    hass.states.async_set("sensor.src", "x", {"thing": value})
    flow = await finish(
        hass, await start_flow(hass, "attribute"), {"name": "Thing", "source": "sensor.src"}
    )
    await finish(hass, flow, {"attribute": "thing", "device_class": device_class})
    state = hass.states.get("sensor.thing")
    assert state is not None
    assert state.state not in ("unknown", "unavailable")


async def test_difference_while_one_is_unavailable(hass: HomeAssistant) -> None:
    """A difference sensor can be made while one source is offline."""
    hass.states.async_set("sensor.a", "20", CELSIUS)
    hass.states.async_set("sensor.b", "unavailable", {})
    result = await finish(
        hass,
        await start_flow(hass, "difference"),
        {"name": "Diff", "minuend": "sensor.a", "subtrahend": "sensor.b"},
    )
    assert result["type"] == "create_entry"


async def test_deleted_source_leaves_sensor_unavailable(hass: HomeAssistant) -> None:
    """Setup survives a deleted source; the sensor is unavailable."""
    registry = er.async_get(hass)
    ids = [registry.async_get_or_create("sensor", "test", n).entity_id for n in ("one", "two")]
    for entity_id in ids:
        hass.states.async_set(entity_id, "20", CELSIUS)
    await finish(
        hass,
        await start_flow(hass, "difference"),
        {"name": "Diff", "minuend": ids[0], "subtrahend": ids[1]},
    )
    registry.async_remove(ids[0])
    hass.states.async_remove(ids[0])
    await hass.async_block_till_done()
    assert hass.states.get("sensor.diff").state == "unavailable"


async def test_energy_difference_has_no_impossible_class(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A difference of energy totals drops the class instead of an impossible pairing."""
    energy = {"unit_of_measurement": "kWh", "device_class": "energy", "state_class": "total"}
    hass.states.async_set("sensor.total", "100", energy)
    hass.states.async_set("sensor.sub", "40", energy)
    caplog.set_level(logging.WARNING)
    await finish(
        hass,
        await start_flow(hass, "difference"),
        {"name": "Rest", "minuend": "sensor.total", "subtrahend": "sensor.sub"},
    )
    assert float(hass.states.get("sensor.rest").state) == 60
    assert "state class" not in caplog.text


# Combined


def test_weighted_median_edge_cases() -> None:
    """Zero weights take no part; fractional halves give the midpoint."""
    assert weighted_median(readings((1, 1), (2, 0), (10, 1))) == 5.5
    assert weighted_median(readings((1, 0.1), (2, 0.2), (3, 0.3), (4, 0.6))) == 3.5


async def test_last_counts_repeated_values(hass: HomeAssistant) -> None:
    """A member reporting the same value again is the latest reading."""
    hass.states.async_set("sensor.a", "20", CELSIUS)
    hass.states.async_set("sensor.b", "22", CELSIUS)
    flow = await start_flow(hass, "combined")
    await finish(
        hass, flow, {"name": "Room", "members": ["sensor.a", "sensor.b"], "statistic": "last"}
    )
    hass.states.async_set("sensor.a", "20", CELSIUS)
    await hass.async_block_till_done()
    assert float(hass.states.get("sensor.room").state) == 20


async def test_unit_stays_when_first_member_drops_out(hass: HomeAssistant) -> None:
    """W and kW summed stay in W while the W member is unavailable."""
    hass.states.async_set("sensor.a", "5", POWER)
    hass.states.async_set("sensor.b", "2", {**POWER, "unit_of_measurement": "kW"})
    flow = await start_flow(hass, "combined")
    await finish(
        hass, flow, {"name": "Room", "members": ["sensor.a", "sensor.b"], "statistic": "sum"}
    )
    hass.states.async_set("sensor.a", "unavailable")
    await hass.async_block_till_done()
    state = hass.states.get("sensor.room")
    assert (float(state.state), state.attributes["unit_of_measurement"]) == (2000.0, "W")


async def test_unitless_member_is_refused(hass: HomeAssistant) -> None:
    """A member without a unit next to ones with a unit is refused in the form."""
    hass.states.async_set("sensor.a", "20", CELSIUS)
    hass.states.async_set("input_number.b", "21", {})
    flow = await start_flow(hass, "combined")
    result = await finish(
        hass, flow, {"name": "Room", "members": ["sensor.a", "input_number.b"], "statistic": "mean"}
    )
    assert result["errors"] == {"base": "incompatible_units"}
