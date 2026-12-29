"""Slow PWM fan: a fan whose speed is the share of each cycle a switch is on.

The fan stands for the device: switching the switch directly turns the fan on or off too.
A switch often reports late, briefly wrong or not at all, so its state only counts once it
has been quiet for ``SETTLE``. Until the switch has confirmed the last command, a state
that doesn't fit means the command got lost, and it is sent again.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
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
    async_call_later,
    async_track_point_in_utc_time,
    async_track_state_change_event,
)
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CYCLE_MINUTES,
    CONF_LONGEST_RUN_MINUTES,
    CONF_MIN_SWITCH_MINUTES,
    CONF_SHORTEST_PAUSE_MINUTES,
    CONF_STOP_AFTER_MINUTES,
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
_NONE = timedelta(0)
#: How long the switch must be quiet before its state counts.
SETTLE = timedelta(seconds=10)
#: The wait doubles with each attempt at a command the switch doesn't follow, up to this often.
_DOUBLINGS = 5
#: A run by hand up to this long, corrected right away, doesn't count against the pause it was in.
_BRIEF = timedelta(seconds=30)
#: Seconds a switch may take to answer; a hanging one must not block the fan.
_COMMAND_TIMEOUT = 30


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the entry's fan."""
    async_add_entities([SlowPwmFan(hass, entry)])


def phase_lengths(
    percentage: int,
    cycle: timedelta,
    minimum: timedelta,
    longest_run: timedelta = _NONE,
    shortest_pause: timedelta = _NONE,
) -> tuple[timedelta, timedelta]:
    """Return the on and off time of one cycle at *percentage*.

    A phase shorter than *minimum* is dropped: the switch then stays off (or on)
    for the whole cycle instead of flicking briefly.

    With *longest_run* and *shortest_pause* there is always a pause, even at 100 %.
    A cycle whose on time is too long is shortened as a whole, so the speed stays
    the on share as long as the pause allows it.
    """
    on = cycle * percentage / _FULL
    off = cycle - on
    if on < minimum:
        return _NONE, cycle
    if off < minimum:
        on, off = cycle, _NONE
    if longest_run and on > longest_run:
        on, off = longest_run, off * (longest_run / on)
    return on, max(off, shortest_pause)


@dataclass(frozen=True, slots=True)
class _Stored(ExtraStoredData):
    """What a restart must not lose besides the state."""

    on_since: datetime | None
    off_since: datetime | None
    was_on: bool
    confirmed: bool

    def as_dict(self) -> dict[str, Any]:
        """Return it as JSON-compatible values."""
        return {
            "on_since": self.on_since.isoformat() if self.on_since else None,
            "off_since": self.off_since.isoformat() if self.off_since else None,
            "was_on": self.was_on,
            "confirmed": self.confirmed,
        }


def _moment(raw: object) -> datetime | None:
    moment = dt_util.parse_datetime(raw) if isinstance(raw, str) else None
    return moment if moment is not None and moment.tzinfo is not None else None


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
        self._longest_run = timedelta(minutes=float(options.get(CONF_LONGEST_RUN_MINUTES, 0)))
        self._shortest_pause = timedelta(minutes=float(options.get(CONF_SHORTEST_PAUSE_MINUTES, 0)))
        self._stop_after = timedelta(minutes=float(options.get(CONF_STOP_AFTER_MINUTES, 0)))
        self._on = False
        #: When the fan was turned on, and when the switch last went off.
        self._on_since: datetime | None = None
        self._off_since: datetime | None = None
        #: The switch as last seen, and since when it was on.
        self._was_on = False
        self._run_since: datetime | None = None
        #: The speed; kept while off, so turning on resumes it.
        self._speed = _FULL
        self._phase = _PHASE_OFF
        self._phase_started = dt_util.utcnow()
        self._next_change: datetime | None = None
        self._cancel_timer: Any = None
        self._cancel_stop: Any = None
        #: What the switch should be, and whether it has confirmed that.
        self._wanted = False
        self._confirmed = True
        self._attempts = 0
        self._cancel_check: Any = None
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
        on, off = self._lengths()
        stop_at = self._stop_at
        return {
            "switch": self._switch,
            "phase": self._phase if self._on else _PHASE_OFF,
            "next_change": self._next_change.isoformat() if self._next_change else None,
            "speed": self._speed,
            "on_minutes": round(on.total_seconds() / 60, 1),
            "off_minutes": round(off.total_seconds() / 60, 1),
            "phase_started": self._phase_started.isoformat(),
            "stop_at": stop_at.isoformat() if stop_at else None,
        }

    @property
    def extra_restore_state_data(self) -> _Stored:
        """Return what to keep across a restart besides the state."""
        return _Stored(self._on_since, self._off_since, self._was_on, self._confirmed)

    @property
    def _stop_at(self) -> datetime | None:
        """Return when the fan turns itself off for good."""
        if not self._on or not self._stop_after or self._on_since is None:
            return None
        return self._on_since + self._stop_after

    def _lengths(self) -> tuple[timedelta, timedelta]:
        return phase_lengths(
            self._speed, self._cycle, self._minimum, self._longest_run, self._shortest_pause
        )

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
            extra = await self.async_get_last_extra_data()
            stored = extra.as_dict() if extra is not None else {}
            self._off_since = _moment(stored.get("off_since"))
            self._was_on = stored.get("was_on") is True
            self._confirmed = stored.get("confirmed") is not False
            if self._on:
                self._on_since = _moment(stored.get("on_since")) or dt_util.utcnow()
        self.async_on_remove(
            async_track_state_change_event(self.hass, [self._switch], self._async_switch_changed)
        )
        self.async_on_remove(self._cancel)
        self.async_on_remove(self._cancel_checking)
        self._check_later(SETTLE)
        current = self.hass.states.get(self._switch)
        if current is not None and current.state in (STATE_ON, STATE_OFF):
            self._note_run_end(is_on=current.state == STATE_ON)
        # Not awaited: a slow switch must not hold up Home Assistant's start.
        self.hass.async_create_task(self._async_apply(), eager_start=False)

    async def async_will_remove_from_hass(self) -> None:
        """Stop for good: a pending apply must not schedule a new timer."""
        self._removed = True
        self._cancel()
        self._cancel_checking()

    @callback
    def _cancel(self) -> None:
        if self._cancel_timer is not None:
            self._cancel_timer()
            self._cancel_timer = None
        if self._cancel_stop is not None:
            self._cancel_stop()
            self._cancel_stop = None
        self._next_change = None

    @callback
    def _cancel_checking(self) -> None:
        if self._cancel_check is not None:
            self._cancel_check()
            self._cancel_check = None

    @callback
    def _check_later(self, delay: timedelta) -> None:
        self._cancel_checking()
        if not self._removed:
            self._cancel_check = async_call_later(self.hass, delay, self._async_check)

    @callback
    def _async_switch_changed(self, event: Event[EventStateChangedData]) -> None:
        """Put a returning switch into its phase; look at any other change once it has settled."""
        old, new = event.data["old_state"], event.data["new_state"]
        if new is None or new.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return
        returned = old is None or old.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
        if old is not None and old.state == new.state:
            return
        self._note_run_end(is_on=new.state == STATE_ON)
        if returned:
            self.hass.async_create_task(self._async_apply())
        self._check_later(SETTLE)

    @callback
    def _note_run_end(self, *, is_on: bool) -> None:
        """Remember when the switch went off, also when that was seen only afterwards."""
        now = dt_util.utcnow()
        if is_on and not self._was_on:
            self._run_since = now
        elif self._was_on and not is_on:
            paused_until = self._paused_until()
            brief = self._run_since is not None and now - self._run_since <= _BRIEF
            # Switched on by hand for a moment during a pause: that pause goes on as it was.
            if not brief or paused_until is None or paused_until <= now:
                self._off_since = now
        self._was_on = is_on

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
        self._run_at(self._speed if percentage is None else percentage)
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
        self._run_at(percentage)
        await self._async_apply()

    def _run_at(self, speed: int) -> None:
        """Take over *speed* and turn on; a running cycle carries on."""
        # Without phases there is no running cycle to carry on: it would count from long ago.
        steady = not all(self._lengths())
        changed = speed != self._speed
        self._speed = speed
        if not self._on:
            self._on = True
            self._on_since = dt_util.utcnow()
            self._start_cycle()
        elif steady and changed:
            self._start_cycle()

    def _start_cycle(self) -> None:
        """Begin with the on phase, or with what is left of the pause after the last run."""
        now = dt_util.utcnow()
        paused_until = self._paused_until()
        if paused_until is not None and paused_until > now:
            self._phase = _PHASE_OFF
            self._phase_started = now - self._lengths()[1]
        else:
            self._phase = _PHASE_ON
            self._phase_started = now

    def _paused_until(self) -> datetime | None:
        if not self._shortest_pause or self._off_since is None:
            return None
        return self._off_since + self._shortest_pause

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
            stop_at = self._stop_at
            if stop_at is not None and stop_at <= dt_util.utcnow():
                self._on = False
                release = True
            wanted = self._plan()
            # The next change is scheduled before switching, so a failing or
            # hanging switch cannot stop the cycle.
            self.async_write_ha_state()
            # An unconfirmed command is still owed, also when the fan is off by now.
            if self._on or release or not self._confirmed:
                self._attempts = 0
                await self._async_switch(on=wanted)

    def _plan(self) -> bool:
        """Work out the current phase, schedule its end; return whether the switch is on."""
        self._cancel()
        if not self._on:
            return False
        if (stop_at := self._stop_at) is not None:
            self._cancel_stop = async_track_point_in_utc_time(
                self.hass, self._async_stop_reached, stop_at
            )
        on, off = self._lengths()
        if not on or not off:
            # Always off or always on: nothing to schedule.
            self._phase = _PHASE_ON if on else _PHASE_OFF
            return bool(on)
        now = dt_util.utcnow()
        paused_until = self._paused_until()
        if (
            self._phase == _PHASE_ON
            and not self._was_on
            and paused_until is not None
            and paused_until > now
        ):
            # The run ended early, e.g. while the switch was unreachable: pause first.
            self._start_cycle()
        # Skip over phases that ended meanwhile (after a restart or a speed change).
        while True:
            length = on if self._phase == _PHASE_ON else off
            end = self._phase_started + length
            if self._phase == _PHASE_OFF and paused_until is not None:
                end = max(end, paused_until)
            if end > now:
                break
            if self._phase == _PHASE_ON and self._was_on and self._shortest_pause:
                # It ran on past the end, e.g. while Home Assistant was down: pause from now.
                end = now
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

    async def _async_stop_reached(self, _now: datetime) -> None:
        self._cancel_stop = None
        await self._async_apply()

    # The switch

    async def _async_check(self, _now: datetime) -> None:
        """Compare the settled switch with the plan: confirmed, command lost, or switched by hand."""
        self._cancel_check = None
        async with self._lock:
            state = self.hass.states.get(self._switch)
            if self._removed or state is None or state.state not in (STATE_ON, STATE_OFF):
                # It is looked at again when it comes back.
                return
            is_on = state.state == STATE_ON
            if is_on == self._wanted:
                self._confirmed = True
                return
            if not self._confirmed:
                self._attempts += 1
                await self._async_switch(on=self._wanted)
                return
        await self._async_follow(is_on=is_on)

    async def _async_follow(self, *, is_on: bool) -> None:
        """Take over what someone else did with the switch."""
        self._wanted = is_on
        if not is_on:
            self._on = False
        else:
            if not self._on:
                self._on = True
                self._on_since = dt_util.utcnow()
            self._start_cycle()
        await self._async_apply()

    async def _async_switch(self, *, on: bool) -> None:
        """Switch the target, unless it is known to be in that state."""
        self._wanted = on
        state = self.hass.states.get(self._switch)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            # It is switched when it comes back.
            self._confirmed = False
            return
        if self._confirmed and state.state == (STATE_ON if on else STATE_OFF):
            return
        self._confirmed = False
        self._check_later(SETTLE * 2 ** min(self._attempts, _DOUBLINGS))
        domain = self._switch.split(".", 1)[0]
        try:
            async with asyncio.timeout(_COMMAND_TIMEOUT):
                await self.hass.services.async_call(
                    domain,
                    SERVICE_TURN_ON if on else SERVICE_TURN_OFF,
                    {"entity_id": self._switch},
                    blocking=True,
                )
        except Exception as ex:  # noqa: BLE001 - whatever the switch raises, the cycle goes on
            # The check, the next phase change or the switch coming back tries again.
            _LOGGER.warning("%s could not switch %s: %r", self.entity_id, self._switch, ex)
