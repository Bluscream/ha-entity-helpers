"""Slow PWM fan: a fan whose speed is the share of each cycle a switch is on."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.const import (
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import Event, EventStateChangedData, callback
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
)
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CYCLE_MINUTES,
    CONF_MIN_SWITCH_MINUTES,
    CONF_SWITCH,
    DEFAULT_CYCLE_MINUTES,
)
from .sensor import resolve

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

_LOGGER = logging.getLogger(__name__)
_PHASE_ON = "on"
_PHASE_OFF = "off"
_FULL = 100


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the entry's fan."""
    async_add_entities([SlowPwmFan(hass, entry)])


def phase_lengths(
    percentage: int, cycle: timedelta, minimum: timedelta
) -> tuple[timedelta, timedelta]:
    """Return the on and off time of one cycle at *percentage*.

    A phase shorter than *minimum* is dropped: the switch then stays off (or on)
    for the whole cycle instead of flicking briefly.
    """
    on = cycle * percentage / _FULL
    off = cycle - on
    if on < minimum:
        return timedelta(0), cycle
    if off < minimum:
        return cycle, timedelta(0)
    return on, off


class SlowPwmFan(FanEntity, RestoreEntity):
    """Pulses a switch: on for a share of each cycle given by the speed."""

    _attr_should_poll = False
    _attr_speed_count = _FULL
    _attr_supported_features = (
        FanEntityFeature.SET_SPEED | FanEntityFeature.TURN_ON | FanEntityFeature.TURN_OFF
    )

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Read the switch and the cycle."""
        self._attr_unique_id = entry.entry_id
        self._attr_name = entry.title
        self._switch = resolve(hass, entry.data[CONF_SWITCH])
        options = entry.options
        self._cycle = timedelta(
            minutes=float(options.get(CONF_CYCLE_MINUTES, DEFAULT_CYCLE_MINUTES))
        )
        self._minimum = timedelta(minutes=float(options.get(CONF_MIN_SWITCH_MINUTES, 0)))
        self._on = False
        #: The speed; kept while off, so turning on resumes it.
        self._speed = _FULL
        self._phase = _PHASE_OFF
        self._phase_started = dt_util.utcnow()
        self._next_change: datetime | None = None
        self._cancel_timer: Any = None
        self._lock = asyncio.Lock()
        self._removed = False

    # State

    @property
    def is_on(self) -> bool:
        """Return whether the fan is running (pulsing or fully on)."""
        return self._on

    @property
    def percentage(self) -> int:
        """Return the speed, 0 while off."""
        return self._speed if self._on else 0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the switch, the current phase and when it changes."""
        on, off = phase_lengths(self._speed, self._cycle, self._minimum)
        return {
            "switch": self._switch,
            "phase": self._phase if self._on else _PHASE_OFF,
            "next_change": self._next_change.isoformat() if self._next_change else None,
            "speed": self._speed,
            "on_minutes": round(on.total_seconds() / 60, 1),
            "off_minutes": round(off.total_seconds() / 60, 1),
            "phase_started": self._phase_started.isoformat(),
        }

    # Lifecycle

    async def async_added_to_hass(self) -> None:
        """Restore the speed and the running cycle, then follow the switch."""
        last = await self.async_get_last_state()
        if last is not None:
            self._on = last.state == STATE_ON
            self._speed = int(last.attributes.get("speed") or _FULL)
            self._phase = last.attributes.get("phase", _PHASE_OFF)
            started = dt_util.parse_datetime(str(last.attributes.get("phase_started", "")))
            if started is not None:
                self._phase_started = started
        self.async_on_remove(
            async_track_state_change_event(self.hass, [self._switch], self._async_switch_changed)
        )
        self.async_on_remove(self._cancel)
        # Not awaited: a slow switch must not hold up Home Assistant's start.
        self.hass.async_create_task(self._async_apply(), eager_start=False)

    async def async_will_remove_from_hass(self) -> None:
        """Stop for good: a pending apply must not schedule a new timer."""
        self._removed = True
        self._cancel()

    @callback
    def _cancel(self) -> None:
        if self._cancel_timer is not None:
            self._cancel_timer()
            self._cancel_timer = None
        self._next_change = None

    @callback
    def _async_switch_changed(self, event: Event[EventStateChangedData]) -> None:
        """Put the switch into its phase when it appears or comes back from being unavailable."""
        old, new = event.data["old_state"], event.data["new_state"]
        if new is None or new.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return
        if old is None or old.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            self.hass.async_create_task(self._async_apply())

    # Commands

    async def async_turn_on(
        self,
        percentage: int | None = None,
        preset_mode: str | None = None,  # noqa: ARG002 - HA signature
        **kwargs: Any,  # noqa: ARG002, ANN401 - HA signature
    ) -> None:
        """Start the cycle, at *percentage* if given; a running cycle carries on."""
        if percentage == 0:
            await self.async_turn_off()
            return
        if percentage is not None:
            self._speed = percentage
        if not self._on:
            self._on = True
            self._start_cycle()
        await self._async_apply()

    async def async_turn_off(self, **kwargs: Any) -> None:  # noqa: ARG002, ANN401 - HA signature
        """Stop the cycle and switch off."""
        self._on = False
        await self._async_apply(release=True)

    async def async_set_percentage(self, percentage: int) -> None:
        """Change the speed; 0 turns off. The running phase is shortened or lengthened."""
        if percentage == 0:
            await self.async_turn_off()
            return
        self._speed = percentage
        if not self._on:
            self._on = True
            self._start_cycle()
        await self._async_apply()

    def _start_cycle(self) -> None:
        self._phase = _PHASE_ON
        self._phase_started = dt_util.utcnow()

    # The cycle

    async def _async_apply(self, *, release: bool = False) -> None:
        """Bring the switch into the current phase and schedule the next change.

        While the fan is off the switch is left to whoever else uses it; only
        turning the fan off (*release*) switches it off.

        One at a time: the timer, commands and the switch coming back can all
        ask for it, and their switching must not interleave.
        """
        async with self._lock:
            if self._removed:
                return
            wanted = self._plan()
            # The next change is scheduled before switching, so a failing or
            # hanging switch cannot stop the cycle.
            self.async_write_ha_state()
            if self._on or release:
                await self._async_switch(on=wanted)

    def _plan(self) -> bool:
        """Work out the current phase, schedule its end; return whether the switch is on."""
        self._cancel()
        if not self._on:
            return False
        on, off = phase_lengths(self._speed, self._cycle, self._minimum)
        if not on or not off:
            # Always off or always on: nothing to schedule.
            self._phase = _PHASE_ON if on else _PHASE_OFF
            return bool(on)
        now = dt_util.utcnow()
        # Skip over phases that ended meanwhile (after a restart or a speed change).
        while True:
            length = on if self._phase == _PHASE_ON else off
            end = self._phase_started + length
            if end > now:
                break
            self._phase = _PHASE_OFF if self._phase == _PHASE_ON else _PHASE_ON
            self._phase_started = end
            if now - end > on + off:
                # Long gone (days of downtime): start a fresh cycle now.
                self._phase, self._phase_started = _PHASE_ON, now
        self._next_change = end
        self._cancel_timer = async_track_point_in_utc_time(self.hass, self._async_phase_ended, end)
        return self._phase == _PHASE_ON

    async def _async_phase_ended(self, _now: datetime) -> None:
        self._cancel_timer = None
        await self._async_apply()

    async def _async_switch(self, *, on: bool) -> None:
        """Switch the target, unless it already is in that state."""
        state = self.hass.states.get(self._switch)
        wanted = STATE_ON if on else STATE_OFF
        if state is not None and state.state == wanted:
            return
        if state is None or state.state == STATE_UNAVAILABLE:
            # It is put into its phase when it comes back.
            return
        domain = self._switch.split(".", 1)[0]
        try:
            await self.hass.services.async_call(
                domain,
                SERVICE_TURN_ON if on else SERVICE_TURN_OFF,
                {"entity_id": self._switch},
                blocking=True,
            )
        except Exception as ex:  # noqa: BLE001 - whatever the switch raises, the cycle goes on
            # The next phase change, or the switch coming back, tries again.
            _LOGGER.warning("%s could not switch %s: %r", self.entity_id, self._switch, ex)
