"""Running sensors: limits, delays, dropouts, restarts and the form."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.restore_state import RestoredExtraData
from homeassistant.util import dt as dt_util

from custom_components.entity_helpers import binary_sensor
from custom_components.entity_helpers.const import DOMAIN
from custom_components.entity_helpers.running import RunningMachine, RunningSettings

from .conftest import start_flow

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

T0 = datetime(2026, 12, 26, 12, tzinfo=UTC)
SECOND = timedelta(seconds=1)
ENTITY = "binary_sensor.washer"
POWER = "sensor.power"
FORM = {
    "source": POWER,
    "on_above": 15,
    "off_below": 5,
    "on_delay": 0,
    "off_delay": 180,
    "dropout_minutes": 5,
}


def machine(on: float = 15, off: float = 5, on_delay: int = 0, off_delay: int = 180) -> Any:
    """Return a machine with a washing machine's settings unless told otherwise."""
    return RunningMachine(
        RunningSettings(on, off, on_delay * SECOND, off_delay * SECOND, 300 * SECOND)
    )


def feed(tested: RunningMachine, *readings: tuple[float, float | None]) -> list[bool | None]:
    """Give (second, reading) pairs, honouring deadlines in between; return the states after each.

    Deadlines before the first pair are not honoured: its earlier reading is not known here.
    """
    states = []
    value: float | None = None
    for second, reading in readings:
        now = T0 + second * SECOND
        while states and (deadline := tested.deadline) is not None and deadline <= now:
            tested.update(value, deadline)
        value = reading
        tested.update(value, now)
        states.append(tested.state.is_on)
    return states


@pytest.mark.parametrize(("value", "expected"), [(20, True), (3, False), (10, None)])
def test_first_reading(value: float, expected: bool | None) -> None:  # noqa: FBT001 - parametrized
    """The first reading decides at once; between the limits nothing is known."""
    assert feed(machine(), (0, value)) == [expected]


def test_a_pause_is_not_the_end() -> None:
    """A low shorter than the delay is bridged; the end is when the reading fell."""
    tested = machine()
    assert feed(tested, (0, 0), (10, 2000), (100, 4), (220, 50), (300, 4)) == [False] + [True] * 4
    assert feed(tested, (479, 4), (480, 4)) == [True, False]
    assert (tested.state.started, tested.state.finished) == (T0 + 10 * SECOND, T0 + 300 * SECOND)


def test_between_the_limits_keeps_the_state() -> None:
    """A reading between the limits restarts the delay."""
    assert feed(machine(), (0, 20), (10, 4), (100, 10), (200, 4), (379, 4), (380, 4))[-2:] == [
        True,
        False,
    ]


def test_start_delay_skips_blips() -> None:
    """With a start delay a short blip is no run."""
    tested = machine(on_delay=30)
    assert feed(tested, (0, 0), (10, 35), (20, 3), (50, 35), (80, 35)) == [False] * 4 + [True]
    assert tested.state.started == T0 + 50 * SECOND


@pytest.mark.parametrize("gone", [None, float("nan")])
def test_dropout_never_ends_a_run(gone: float | None) -> None:
    """Without a reading the state stays, then becomes unavailable; the delay starts over."""
    tested = machine()
    feed(tested, (0, 20), (10, 0), (150, gone))
    feed(tested, (449, gone))
    assert (tested.state.is_on, tested.state.available) == (True, True)
    feed(tested, (450, gone))
    assert (tested.state.is_on, tested.state.available) == (True, False)
    assert feed(tested, (1000, 0), (1179, 0), (1180, 0)) == [True, True, False]
    assert tested.state.available
    assert tested.state.finished == T0 + 1000 * SECOND


def test_microwave_at_reduced_power() -> None:
    """A magnetron pulsing between reports every 32 s is one run."""
    pulses = [(32 * i, 1300 if i % 2 else 48) for i in range(1, 12)]
    tested = machine(500, 100, off_delay=90)
    states = feed(tested, (0, 0), *pulses, (384, 36), (473, 36), (474, 21))
    assert states == [False] + [True] * 13 + [False]
    assert tested.state.started == T0 + 32 * SECOND


def test_dishwasher_drying_is_part_of_the_run() -> None:
    """Drying at 3-9 W counts until the machine switches itself off."""
    tested = machine(5, 2, off_delay=30)
    readings = ((0, 0), (10, 2000), (3600, 3), (4000, 9), (4100, 3), (4200, 0), (4230, 0))
    assert feed(tested, *readings) == [False, *[True] * 5, False]
    assert tested.state.finished == T0 + 4200 * SECOND


class Clock:
    """Moves the sensor's clock and ends its delay when due."""

    def __init__(self, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
        """Freeze the clock at the current time."""
        self.hass, self.now = hass, dt_util.utcnow()
        monkeypatch.setattr(binary_sensor.dt_util, "utcnow", lambda: self.now)

    async def advance(self, seconds: float) -> None:
        """Move the clock forward without a new reading."""
        self.now += seconds * SECOND
        sensor = self.hass.data["binary_sensor"].get_entity(ENTITY)
        deadline = sensor._machine.deadline
        if deadline is not None and deadline <= self.now:
            assert sensor._cancel_timer is not None
            sensor._async_look(self.now)
        await self.hass.async_block_till_done()


async def report(hass: HomeAssistant, value: float | str) -> None:
    """Let the power sensor report."""
    hass.states.async_set(POWER, str(value), {"device_class": "power", "unit_of_measurement": "W"})
    await hass.async_block_till_done()


async def create(hass: HomeAssistant, **changes: Any) -> dict[str, Any]:
    """Run the setup flow."""
    flow = await start_flow(hass, "running")
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"name": "Washer", **FORM, **changes}
    )
    await hass.async_block_till_done()
    return dict(result)


@pytest.fixture
async def clock(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Return the clock of a washer that is off."""
    clock = Clock(hass, monkeypatch)
    await report(hass, 0)
    result = await create(hass)
    assert result["type"] == "create_entry", result
    return clock


def entry_of(hass: HomeAssistant) -> ConfigEntry:
    """Return the only entry."""
    return hass.config_entries.async_entries(DOMAIN)[0]


async def test_run_and_attributes(hass: HomeAssistant, clock: Clock) -> None:
    """The end comes from the clock, without a new report."""
    state = hass.states.get(ENTITY)
    assert (state.state, state.attributes["device_class"]) == ("off", "running")
    await report(hass, 2000)
    started = clock.now
    assert hass.states.get(ENTITY).state == "on"
    assert hass.states.get(ENTITY).attributes["duration"] is None
    await clock.advance(600)
    await report(hass, 0)
    await clock.advance(179)
    assert hass.states.get(ENTITY).state == "on"
    await clock.advance(1)
    state = hass.states.get(ENTITY)
    assert state.state == "off"
    assert (state.attributes["started"], state.attributes["duration"]) == (started, 600)


async def test_unavailable_after_the_dropout_time(hass: HomeAssistant, clock: Clock) -> None:
    """A dropout shows the last state first and unavailable later."""
    await report(hass, 2000)
    await report(hass, "unavailable")
    await clock.advance(299)
    assert hass.states.get(ENTITY).state == "on"
    await clock.advance(1)
    assert hass.states.get(ENTITY).state == "unavailable"
    await report(hass, 2000)
    assert hass.states.get(ENTITY).state == "on"


async def test_restart_keeps_the_run(hass: HomeAssistant, clock: Clock) -> None:
    """The run survives being unavailable before and a source that is not ready after."""
    await report(hass, 2000)
    started = clock.now
    await report(hass, "unavailable")
    await clock.advance(400)
    entry = entry_of(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.states.async_remove(POWER)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == "unavailable"
    await clock.advance(60)
    await report(hass, 0)
    await clock.advance(180)
    state = hass.states.get(ENTITY)
    assert (state.state, state.attributes["started"]) == ("off", started)
    assert state.attributes["duration"] == 460


async def test_settings_keep_the_run_and_another_source_drops_it(
    hass: HomeAssistant, clock: Clock
) -> None:
    """New limits keep the run going; the run of another sensor is not taken over."""
    await report(hass, 2000)
    started = clock.now
    entry = entry_of(hass)
    hass.states.async_set("sensor.other", "0", {"device_class": "power"})
    for changes, expected in (
        ({"on_above": 20}, ("on", started)),
        ({"source": "sensor.other"}, ("off", None)),
    ):
        flow = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            flow["flow_id"], {**FORM, **changes}
        )
        assert result["type"] == "create_entry", result
        await hass.async_block_till_done()
        state = hass.states.get(ENTITY)
        assert (state.state, state.attributes["started"]) == expected


async def test_follows_a_renamed_source(hass: HomeAssistant, clock: Clock) -> None:
    """The source is stored by its registry ID."""
    del clock
    registry = er.async_get(hass)
    registered = registry.async_get_or_create("sensor", "test", "p", suggested_object_id="plug")
    hass.states.async_set("sensor.plug", "0", {"device_class": "power"})
    result = await create(hass, name="Dryer", source="sensor.plug")
    assert result["type"] == "create_entry", result
    assert result["data"]["source"] == registered.id
    registry.async_update_entity("sensor.plug", new_entity_id="sensor.dryer_plug")
    hass.states.async_set("sensor.dryer_plug", "100", {"device_class": "power"})
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.dryer").attributes["source"] == "sensor.dryer_plug"


async def test_form_errors(hass: HomeAssistant) -> None:
    """Swapped limits, an empty name and a missing sensor are refused."""
    await report(hass, 0)
    assert (await create(hass, off_below=20))["errors"] == {"base": "limits_order"}
    assert (await create(hass, off_below=0))["errors"] == {"base": "limit_zero"}
    hass.states.async_set("sensor.heat", "20", {"device_class": "temperature"})
    assert (await create(hass, source="sensor.heat"))["errors"] == {"base": "not_power"}
    assert (await create(hass, name=" "))["errors"] == {"base": "empty_name"}
    assert (await create(hass, source="sensor.nope"))["errors"] == {"base": "missing_entity"}


GOOD = {
    "source": POWER,
    "is_on": True,
    "available": True,
    "started": "2026-12-26T12:00:00+00:00",
    "finished": None,
}


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, "on"),
        ({"started": "2026-12-26T12:00:00"}, "unknown"),
        ({"started": 5}, "unknown"),
        ({"is_on": "yes"}, "unknown"),
        ({"available": None}, "unknown"),
    ],
)
async def test_damaged_stored_run_is_ignored(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any], expected: str
) -> None:
    """Damaged stored data starts afresh instead of breaking the sensor."""
    await report(hass, 10)

    async def stored(_self: binary_sensor.RunningSensor) -> RestoredExtraData:
        reference = hass.config_entries.async_entries(DOMAIN)[0].data["source"]
        return RestoredExtraData({**GOOD, "source": reference, **changes})

    monkeypatch.setattr(binary_sensor.RunningSensor, "async_get_last_extra_data", stored)
    assert (await create(hass))["type"] == "create_entry"
    assert hass.states.get(ENTITY).state == expected


async def test_the_real_timer_ends_a_run(hass: HomeAssistant) -> None:
    """Without a patched clock or a new report the delay ends the run."""
    await report(hass, 2000)
    assert (await create(hass, off_delay=0.3))["type"] == "create_entry"
    await report(hass, 0)
    assert hass.states.get(ENTITY).state == "on"
    await asyncio.sleep(1)
    assert hass.states.get(ENTITY).state == "off"
