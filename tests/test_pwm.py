"""Slow PWM fans: phases, speed changes, restarts and the hidden switch."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.entity_helpers import fan as pwm
from custom_components.entity_helpers.const import DOMAIN
from custom_components.entity_helpers.fan import phase_lengths

from .conftest import SyntheticSwitch, add, start_flow
from .test_failover import call

if TYPE_CHECKING:
    from collections.abc import Callable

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


def test_limited_phases() -> None:
    """Run and pause limits hold at every speed and keep the on share where they can."""

    def limited(speed: int, cycle: int = 60, minimum: int = 0) -> tuple[timedelta, timedelta]:
        return phase_lengths(speed, cycle * MINUTE, minimum * MINUTE, 10 * MINUTE, 5 * MINUTE)

    assert limited(100) == (10 * MINUTE, 5 * MINUTE)
    assert limited(80) == (10 * MINUTE, 5 * MINUTE)
    assert limited(50) == (10 * MINUTE, 10 * MINUTE)
    assert limited(10) == (6 * MINUTE, 54 * MINUTE)
    assert limited(100, cycle=8) == (8 * MINUTE, 5 * MINUTE)
    assert limited(97, minimum=5) == (10 * MINUTE, 5 * MINUTE)
    assert limited(5, minimum=5) == (timedelta(0), 60 * MINUTE)


def entity(hass: HomeAssistant) -> Any:
    """Return the fan itself."""
    return hass.data["fan"].get_entity("fan.fan")


def shown(hass: HomeAssistant) -> tuple[str, str]:
    """Return the fan's state and phase."""
    state = hass.states.get("fan.fan")
    assert state is not None
    return state.state, state.attributes["phase"]


async def settle(hass: HomeAssistant) -> None:
    """Let the switch count as settled."""
    assert entity(hass)._cancel_check is not None
    entity(hass)._cancel_checking()
    await entity(hass)._async_check(dt_util.utcnow())
    await hass.async_block_till_done()


async def by_hand(hass: HomeAssistant, socket: SyntheticSwitch, *, on: bool) -> None:
    """Switch the socket without the fan."""
    socket._attr_is_on = on
    socket.async_write_ha_state()
    await hass.async_block_till_done()


async def test_switched_off_by_hand(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Switching the socket off turns the fan off for good."""
    clock = Clock(hass, monkeypatch)
    socket = await create(hass)
    await call(hass, "turn_on", "fan.fan", percentage=50)
    await settle(hass)
    await by_hand(hass, socket, on=False)
    assert shown(hass)[0] == "on"
    await settle(hass)
    assert shown(hass)[0] == "off"
    await clock.advance(120 * MINUTE)
    assert not socket.is_on


async def test_switched_on_by_hand(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Switching the socket on turns the fan on, and in an off phase starts a new cycle."""
    clock = Clock(hass, monkeypatch)
    socket = await create(hass)
    await call(hass, "turn_on", "fan.fan", percentage=50)
    await call(hass, "turn_off", "fan.fan")
    await settle(hass)
    await by_hand(hass, socket, on=True)
    await settle(hass)
    assert shown(hass) == ("on", "on")
    await clock.advance(30 * MINUTE)
    await settle(hass)
    assert shown(hass) == ("on", "off")
    await clock.advance(10 * MINUTE)
    await by_hand(hass, socket, on=True)
    await settle(hass)
    assert shown(hass) == ("on", "on")
    await clock.advance(29 * MINUTE)
    assert socket.is_on
    await clock.advance(1 * MINUTE)
    assert not socket.is_on


async def test_blip(hass: HomeAssistant) -> None:
    """A socket that goes off and on again by itself changes nothing."""
    socket = await create(hass)
    await call(hass, "turn_on", "fan.fan", percentage=100)
    await settle(hass)
    calls = len(socket.calls)
    await by_hand(hass, socket, on=False)
    await by_hand(hass, socket, on=True)
    await settle(hass)
    assert shown(hass)[0] == "on"
    assert len(socket.calls) == calls


@pytest.mark.parametrize("mode", ["ignore", "fail"])
@pytest.mark.parametrize("turned", ["on", "off"])
async def test_lost_command(hass: HomeAssistant, mode: str, turned: str) -> None:
    """A command the socket doesn't follow is repeated, not taken for switching by hand."""
    socket = await create(hass)
    if turned == "off":
        await call(hass, "turn_on", "fan.fan", percentage=100)
        await settle(hass)
    socket.mode = mode
    await call(hass, f"turn_{turned}", "fan.fan")
    await settle(hass)
    assert socket.is_on is (turned == "off")
    assert shown(hass)[0] == turned
    socket.mode = None
    await settle(hass)
    assert socket.is_on is (turned == "on")
    await settle(hass)
    assert entity(hass)._cancel_check is None
    assert shown(hass)[0] == turned


async def test_turned_off_while_unavailable(hass: HomeAssistant) -> None:
    """Turning the fan off while the socket is unreachable is made up for."""
    socket = await create(hass)
    await call(hass, "turn_on", "fan.fan", percentage=100)
    await settle(hass)
    socket.set_up(up=False)
    await hass.async_block_till_done()
    await call(hass, "turn_off", "fan.fan")
    assert socket.is_on
    socket.set_up(up=True)
    await hass.async_block_till_done()
    assert not socket.is_on
    await settle(hass)
    assert shown(hass)[0] == "off"


async def test_slower_after_full(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """From 100 % a lower speed starts a cycle instead of an off phase counted from long ago."""
    clock = Clock(hass, monkeypatch)
    socket = await create(hass)
    await call(hass, "turn_on", "fan.fan", percentage=100)
    await clock.advance(45 * MINUTE)
    await call(hass, "set_percentage", "fan.fan", percentage=50)
    assert socket.is_on
    await clock.advance(30 * MINUTE)
    assert not socket.is_on


async def test_run_and_pause(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """At 100 % the limits still pause, and off and on again does not skip the pause."""
    clock = Clock(hass, monkeypatch)
    socket = await create(hass, longest_run_minutes=10, shortest_pause_minutes=5)
    await call(hass, "turn_on", "fan.fan", percentage=100)
    await clock.advance(10 * MINUTE)
    assert not socket.is_on
    await clock.advance(2 * MINUTE)
    await call(hass, "turn_off", "fan.fan")
    await call(hass, "turn_on", "fan.fan")
    assert not socket.is_on
    assert shown(hass) == ("on", "off")
    await clock.advance(3 * MINUTE)
    assert socket.is_on
    await clock.advance(10 * MINUTE)
    assert not socket.is_on
    await settle(hass)
    await by_hand(hass, socket, on=True)
    await settle(hass)
    assert not socket.is_on


async def test_stop_after(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """The fan stops for good; a speed change does not extend it."""
    clock = Clock(hass, monkeypatch)
    socket = await create(hass, stop_after_minutes=90)
    await call(hass, "turn_on", "fan.fan", percentage=50)
    await clock.advance(80 * MINUTE)
    assert socket.is_on
    await call(hass, "set_percentage", "fan.fan", percentage=100)
    clock.now += 10 * MINUTE
    await entity(hass)._async_stop_reached(clock.now)
    await hass.async_block_till_done()
    assert not socket.is_on
    assert shown(hass)[0] == "off"
    assert hass.states.get("fan.fan").attributes["stop_at"] is None  # type: ignore[union-attr]


async def reload(hass: HomeAssistant) -> None:
    """Unload the fan and load it again, as a restart does."""
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


async def test_restart(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """The cycle, the pause and the time to stop continue after a restart."""
    clock = Clock(hass, monkeypatch)
    socket = await create(
        hass, longest_run_minutes=10, shortest_pause_minutes=5, stop_after_minutes=30
    )
    await call(hass, "turn_on", "fan.fan", percentage=100)
    await clock.advance(6 * MINUTE)
    await reload(hass)
    assert socket.is_on
    await clock.advance(4 * MINUTE)
    assert not socket.is_on
    await reload(hass)
    assert not socket.is_on
    await clock.advance(5 * MINUTE)
    assert socket.is_on
    clock.now += 60 * MINUTE
    await reload(hass)
    assert not socket.is_on
    assert shown(hass)[0] == "off"


async def test_state_of_older_version(hass: HomeAssistant) -> None:
    """What 0.8 stored has no extra data: the fan carries on and confirms its switch."""
    await create(hass)
    fan = entity(hass)

    async def nothing() -> None:
        return None

    async def last_state() -> Any:
        return SimpleNamespace(state="on", attributes={"speed": 100, "phase": "on"})

    fan.async_get_last_extra_data, fan.async_get_last_state = nothing, last_state
    await fan.async_added_to_hass()
    await hass.async_block_till_done()
    assert shown(hass)[0] == "on"
    assert hass.states.get("switch.socket").state == "on"  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("settings", "error"),
    [
        ({"longest_run_minutes": 10}, "run_needs_pause"),
        ({"shortest_pause_minutes": 10}, "run_needs_pause"),
        ({"longest_run_minutes": 10, "shortest_pause_minutes": 0.5}, "limit_too_short"),
        (
            {"longest_run_minutes": 10, "shortest_pause_minutes": 2, "min_switch_minutes": 3},
            "limit_too_short",
        ),
    ],
)
async def test_rejects_limits(hass: HomeAssistant, settings: dict[str, float], error: str) -> None:
    """Limits only work as a pair and not below the shortest switching time."""
    await add(hass, SyntheticSwitch("Socket"))
    flow = await start_flow(hass, "pwm")
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"name": "Fan", "switch": "switch.socket", "cycle_minutes": 60, **settings}
    )
    assert result["errors"] == {"base": error}


async def eventually(met: Callable[[], bool]) -> None:
    """Wait for something the fan's own timers do."""
    async with asyncio.timeout(5):
        while not met():  # noqa: ASYNC110 - polls states set by several timers
            await asyncio.sleep(0.01)


async def test_timers_repeat_and_follow(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without help from the test: a lost command is repeated, then switching by hand counts."""
    monkeypatch.setattr(pwm, "SETTLE", timedelta(milliseconds=50))
    socket = await create(hass)
    socket.mode = "ignore"
    await call(hass, "turn_on", "fan.fan", percentage=100)
    await eventually(lambda: len(socket.calls) >= 3)
    socket.mode = None
    await eventually(lambda: bool(socket.is_on) and entity(hass)._confirmed)
    await by_hand(hass, socket, on=False)
    await eventually(lambda: shown(hass)[0] == "off")


async def test_timers_run_the_cycle(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without help from the test: the phases change and the fan stops for good."""
    monkeypatch.setattr(pwm, "SETTLE", timedelta(milliseconds=20))
    socket = await create(hass)
    fan = entity(hass)
    fan._cycle, fan._stop_after = timedelta(seconds=0.6), timedelta(seconds=1.5)
    await call(hass, "turn_on", "fan.fan", percentage=50)
    await eventually(lambda: shown(hass)[0] == "off")
    await hass.async_block_till_done()
    assert [name for name, _ in socket.calls][:4] == ["on", "off", "on", "off"]
    assert not socket.is_on


async def test_repeats_slow_down_and_never_end(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait doubles up to about 5 minutes and stays there; a new command starts over."""
    waits: list[float] = []
    socket = await create(hass)
    fan = entity(hass)
    fan._cancel_checking()
    monkeypatch.setattr(fan, "_check_later", lambda delay: waits.append(delay.total_seconds()))
    socket.mode = "ignore"
    await call(hass, "turn_on", "fan.fan", percentage=100)
    for _ in range(1100):
        await fan._async_check(dt_util.utcnow())
    assert waits[:7] == [10, 20, 40, 80, 160, 320, 320]
    assert waits[-1] == 320
    await call(hass, "turn_off", "fan.fan")
    await call(hass, "turn_on", "fan.fan")
    assert waits[-1] == 10


async def test_hanging_switch(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """A socket that never answers does not keep the fan from being turned off."""
    monkeypatch.setattr(pwm, "_COMMAND_TIMEOUT", 0.05)
    socket = await create(hass)
    socket.mode = "hang"
    async with asyncio.timeout(5):
        await call(hass, "turn_on", "fan.fan")
        await call(hass, "turn_off", "fan.fan")
    assert shown(hass)[0] == "off"


async def test_pause_is_not_extended(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Switching on by hand during a pause neither skips nor extends it."""
    clock = Clock(hass, monkeypatch)
    socket = await create(hass, longest_run_minutes=10, shortest_pause_minutes=5)
    await call(hass, "turn_on", "fan.fan", percentage=100)
    await clock.advance(10 * MINUTE)
    await settle(hass)
    await clock.advance(3 * MINUTE)
    await by_hand(hass, socket, on=True)
    await settle(hass)
    assert not socket.is_on
    await clock.advance(2 * MINUTE)
    assert socket.is_on


async def test_pause_after_unseen_end(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """A run that ended while the socket was unreachable is followed by a pause too."""
    clock = Clock(hass, monkeypatch)
    socket = await create(hass, longest_run_minutes=10, shortest_pause_minutes=5)
    await call(hass, "turn_on", "fan.fan", percentage=100)
    await settle(hass)
    await clock.advance(2 * MINUTE)
    socket.set_up(up=False)
    await hass.async_block_till_done()
    await call(hass, "turn_off", "fan.fan")
    socket._attr_is_on = False
    socket.set_up(up=True)
    await hass.async_block_till_done()
    await call(hass, "turn_on", "fan.fan")
    assert not socket.is_on
    await clock.advance(5 * MINUTE)
    assert socket.is_on


async def test_restart_keeps_what_is_owed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a restart an owed switch-off is made up for and the pause still counts."""
    clock = Clock(hass, monkeypatch)
    socket = await create(hass, longest_run_minutes=10, shortest_pause_minutes=5)
    await call(hass, "turn_on", "fan.fan", percentage=100)
    await settle(hass)
    socket.mode = "ignore"
    await call(hass, "turn_off", "fan.fan")
    socket.mode = None
    assert socket.is_on
    await reload(hass)
    assert not socket.is_on
    await clock.advance(1 * MINUTE)
    await reload(hass)
    await call(hass, "turn_on", "fan.fan")
    assert not socket.is_on
    await clock.advance(4 * MINUTE)
    assert socket.is_on


async def test_socket_on_at_start(hass: HomeAssistant) -> None:
    """A socket found on while the fan is off turns the fan on; an attribute update does nothing."""
    socket = await create(hass)
    await by_hand(hass, socket, on=True)
    await reload(hass)
    assert shown(hass)[0] == "off"
    await settle(hass)
    assert shown(hass)[0] == "on"
    socket._attr_extra_state_attributes = {"power": 5}
    socket.async_write_ha_state()
    await hass.async_block_till_done()
    assert entity(hass)._cancel_check is None


async def test_removed_while_waiting(hass: HomeAssistant) -> None:
    """A deleted fan leaves no timer behind."""
    socket = await create(hass)
    socket.mode = "ignore"
    await call(hass, "turn_on", "fan.fan", percentage=50)
    fan = entity(hass)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert (fan._cancel_check, fan._cancel_timer, fan._cancel_stop) == (None, None, None)


def test_settle_time() -> None:
    """Zigbee sockets report late and blink for about a second."""
    assert timedelta(seconds=5) <= pwm.SETTLE <= timedelta(seconds=30)


LIMITS = {"longest_run_minutes": 10, "shortest_pause_minutes": 5}


async def test_run_cut_short(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """A socket that comes back off in the middle of a run gets its pause first."""
    clock = Clock(hass, monkeypatch)
    socket = await create(hass, **LIMITS)
    await call(hass, "turn_on", "fan.fan", percentage=100)
    await settle(hass)
    await clock.advance(3 * MINUTE)
    socket.set_up(up=False)
    await hass.async_block_till_done()
    socket._attr_is_on = False
    socket.set_up(up=True)
    await hass.async_block_till_done()
    assert not socket.is_on
    assert shown(hass) == ("on", "off")
    await clock.advance(5 * MINUTE)
    assert socket.is_on


async def test_run_ended_during_restart(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A socket that went off while Home Assistant was down gets its pause too."""
    clock = Clock(hass, monkeypatch)
    socket = await create(hass, **LIMITS)
    await call(hass, "turn_on", "fan.fan", percentage=100)
    await settle(hass)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await hass.config_entries.async_unload(entry.entry_id)
    await by_hand(hass, socket, on=False)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not socket.is_on
    await clock.advance(5 * MINUTE)
    assert socket.is_on


@pytest.mark.parametrize("down", [12, 300])
async def test_ran_on_during_downtime(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, down: int
) -> None:
    """A socket that stayed on too long while Home Assistant was down pauses from now."""
    clock = Clock(hass, monkeypatch)
    socket = await create(hass, **LIMITS)
    await call(hass, "turn_on", "fan.fan", percentage=100)
    await settle(hass)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await hass.config_entries.async_unload(entry.entry_id)
    clock.now += down * MINUTE
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not socket.is_on
    await clock.advance(4 * MINUTE)
    assert not socket.is_on
    await clock.advance(1 * MINUTE)
    assert socket.is_on


async def test_long_run_in_pause(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pause in which the socket was on for minutes starts again."""
    clock = Clock(hass, monkeypatch)
    socket = await create(hass, **LIMITS)
    await call(hass, "turn_on", "fan.fan", percentage=100)
    await clock.advance(10 * MINUTE)
    await settle(hass)
    await by_hand(hass, socket, on=True)
    clock.now += 4 * MINUTE
    await by_hand(hass, socket, on=False)
    await settle(hass)
    await clock.advance(2 * MINUTE)
    assert not socket.is_on
    await clock.advance(3 * MINUTE)
    assert socket.is_on
