"""Slow PWM fans: phases, speed changes, restarts and the hidden switch."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.entity_helpers import fan as pwm
from custom_components.entity_helpers.const import DOMAIN
from custom_components.entity_helpers.fan import phase_lengths

from .conftest import SyntheticSwitch, add, start_flow
from .test_failover import call

if TYPE_CHECKING:
    import pytest
    from homeassistant.core import HomeAssistant

MINUTE = timedelta(minutes=1)


def test_phase_lengths() -> None:
    """Speed is the on share; phases below the minimum are dropped."""
    assert phase_lengths(25, 60 * MINUTE, timedelta(0)) == (15 * MINUTE, 45 * MINUTE)
    assert phase_lengths(5, 60 * MINUTE, 5 * MINUTE) == (timedelta(0), 60 * MINUTE)
    assert phase_lengths(95, 60 * MINUTE, 5 * MINUTE) == (60 * MINUTE, timedelta(0))


async def create(hass: HomeAssistant, **settings: Any) -> SyntheticSwitch:
    """Add a socket and a Slow PWM fan pulsing it."""
    socket = SyntheticSwitch("Socket")
    await add(hass, socket)
    flow = await start_flow(hass, "pwm")
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {"name": "Fan", "switch": "switch.socket", "cycle_minutes": 60, **settings},
    )
    await hass.async_block_till_done()
    assert result["type"] == "create_entry", result
    return socket


class Clock:
    """Moves Home Assistant's clock forward and fires the timers due."""

    def __init__(self, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
        """Freeze the fan's clock at the current time."""
        self.hass, self.now = hass, dt_util.utcnow()
        monkeypatch.setattr(pwm.dt_util, "utcnow", lambda: self.now)

    async def advance(self, delta: timedelta) -> None:
        """Move the clock forward and end the fan's phase if it is due."""
        self.now += delta
        fan = self.hass.data["fan"].get_entity("fan.fan")
        if fan._next_change is not None and fan._next_change <= self.now:
            await fan._async_phase_ended(self.now)
        await self.hass.async_block_till_done()


async def test_cycle(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """At 25 % of a 60-minute cycle the socket is on 15 minutes, then off 45."""
    clock = Clock(hass, monkeypatch)
    socket = await create(hass)
    await call(hass, "turn_on", "fan.fan", percentage=25)
    assert socket.is_on
    state = hass.states.get("fan.fan")
    assert state is not None
    assert (state.state, state.attributes["percentage"], state.attributes["phase"]) == (
        "on",
        25,
        "on",
    )
    await clock.advance(15 * MINUTE)
    assert not socket.is_on
    assert hass.states.get("fan.fan").state == "on"  # type: ignore[union-attr]
    await clock.advance(45 * MINUTE)
    assert socket.is_on
    # A higher speed lengthens the running on phase instead of restarting the cycle.
    await call(hass, "set_percentage", "fan.fan", percentage=50)
    await clock.advance(20 * MINUTE)
    assert socket.is_on
    await clock.advance(10 * MINUTE)
    assert not socket.is_on


async def test_full_and_off(hass: HomeAssistant) -> None:
    """100 % keeps the socket on; off switches it off; on resumes the last speed."""
    socket = await create(hass)
    await call(hass, "turn_on", "fan.fan", percentage=100)
    assert socket.is_on
    assert hass.states.get("fan.fan").attributes["next_change"] is None  # type: ignore[union-attr]
    await call(hass, "turn_off", "fan.fan")
    assert not socket.is_on
    assert hass.states.get("fan.fan").attributes["percentage"] == 0  # type: ignore[union-attr]
    await call(hass, "turn_on", "fan.fan")
    assert hass.states.get("fan.fan").attributes["percentage"] == 100  # type: ignore[union-attr]


async def test_switch_back_from_unavailable(hass: HomeAssistant) -> None:
    """A socket that was unreachable is put back into the current phase."""
    socket = await create(hass)
    await call(hass, "turn_on", "fan.fan", percentage=100)
    socket.set_up(up=False)
    socket._attr_is_on = False
    await hass.async_block_till_done()
    socket.set_up(up=True)
    await hass.async_block_till_done()
    assert socket.is_on


async def test_hidden_switch(hass: HomeAssistant) -> None:
    """The switch is hidden, and shown again when the fan is deleted."""
    await create(hass, hide_switch=True)
    registry = er.async_get(hass)
    assert registry.async_get("switch.socket").hidden_by is er.RegistryEntryHider.INTEGRATION  # type: ignore[union-attr]
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get("switch.socket").hidden_by is None  # type: ignore[union-attr]


async def test_rejects(hass: HomeAssistant) -> None:
    """A minimum longer than half the cycle is refused."""
    await add(hass, SyntheticSwitch("Socket"))
    flow = await start_flow(hass, "pwm")
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {"name": "Fan", "switch": "switch.socket", "cycle_minutes": 10, "min_switch_minutes": 6},
    )
    assert result["errors"] == {"base": "min_switch_too_long"}
