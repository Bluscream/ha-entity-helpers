"""Running sensor: whether an appliance is running, from its power or current."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import probatio as vol
from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, callback
from homeassistant.helpers.device import async_entity_id_to_device
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
)
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.util import dt as dt_util

from .const import (
    CONF_DROPOUT_MINUTES,
    CONF_OFF_BELOW,
    CONF_OFF_DELAY,
    CONF_ON_ABOVE,
    CONF_ON_DELAY,
    CONF_SOURCE,
)
from .running import RunningMachine, RunningSettings, RunningState
from .sensor import _number, resolve

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the entry's binary sensor."""
    async_add_entities([RunningSensor(hass, entry)])


@dataclass(frozen=True, slots=True)
class _Stored(ExtraStoredData):
    """What a restart must not lose, also when the sensor was unavailable before it."""

    source: str
    state: RunningState

    def as_dict(self) -> dict[str, Any]:
        """Return it as JSON-compatible values."""
        return {
            "source": self.source,
            "is_on": self.state.is_on,
            "available": self.state.available,
            "started": self.state.started.isoformat() if self.state.started else None,
            "finished": self.state.finished.isoformat() if self.state.finished else None,
        }


def _moment(raw: object) -> datetime | None:
    """Return a stored time; raise ValueError if it is none."""
    if raw is None:
        return None
    moment = dt_util.parse_datetime(raw) if isinstance(raw, str) else None
    if moment is None or moment.tzinfo is None:
        msg = f"not a time with a time zone: {raw!r}"
        raise ValueError(msg)
    return moment


def _restored(stored: dict[str, Any]) -> RunningState:
    """Return the stored state; raise KeyError or ValueError if it is damaged."""
    is_on, available = stored["is_on"], stored["available"]
    if not isinstance(is_on, bool | None) or not isinstance(available, bool):
        msg = "is_on or available is not a boolean"
        raise ValueError(msg)  # noqa: TRY004 - one kind of error for all damage
    return RunningState(
        is_on=is_on,
        started=_moment(stored["started"]),
        finished=_moment(stored["finished"]),
        available=available,
    )


class RunningSensor(BinarySensorEntity, RestoreEntity):
    """On while the source's reading says that the appliance is running."""

    _attr_should_poll = False
    _attr_device_class = BinarySensorDeviceClass.RUNNING

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Read the source and the limits."""
        self._attr_unique_id = entry.entry_id
        self._attr_name = entry.title
        self._reference: str = entry.data[CONF_SOURCE]
        self._source = resolve(hass, self._reference)
        options = entry.options
        self._machine = RunningMachine(
            RunningSettings(
                on_above=float(options[CONF_ON_ABOVE]),
                off_below=float(options[CONF_OFF_BELOW]),
                on_delay=timedelta(seconds=float(options[CONF_ON_DELAY])),
                off_delay=timedelta(seconds=float(options[CONF_OFF_DELAY])),
                dropout=timedelta(minutes=float(options[CONF_DROPOUT_MINUTES])),
            )
        )
        self._cancel_timer: CALLBACK_TYPE | None = None
        try:
            self.device_entry = async_entity_id_to_device(hass, self._source)
        except vol.Invalid:
            # The source was deleted: show the sensor on no device.
            self.device_entry = None

    @property
    def is_on(self) -> bool | None:
        """Return whether the appliance is running."""
        return self._machine.state.is_on

    @property
    def available(self) -> bool:
        """Return whether there is a reading, or was one recently."""
        return self._machine.state.available

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the source and the latest run; its duration once it is over, in seconds."""
        state = self._machine.state
        duration = (
            round((state.finished - state.started).total_seconds())
            if state.started and state.finished
            else None
        )
        return {
            "source": self._source,
            "started": state.started,
            "finished": state.finished,
            "duration": duration,
        }

    @property
    def extra_restore_state_data(self) -> _Stored:
        """Return what to keep across a restart."""
        return _Stored(self._reference, self._machine.state)

    async def async_added_to_hass(self) -> None:
        """Restore the latest run, then follow the source."""
        await super().async_added_to_hass()
        last = await self.async_get_last_extra_data()
        stored = last.as_dict() if last is not None else None
        # The run of another appliance says nothing about this one.
        if isinstance(stored, dict) and stored.get("source") == self._reference:
            try:
                self._machine.state = _restored(stored)
            except (KeyError, ValueError) as ex:
                _LOGGER.warning("%s: stored run ignored: %r", self.entity_id, ex)
        self.async_on_remove(
            async_track_state_change_event(self.hass, [self._source], self._async_look)
        )
        self.async_on_remove(self._cancel)
        self._update()

    @callback
    def _cancel(self) -> None:
        if self._cancel_timer is not None:
            self._cancel_timer()
            self._cancel_timer = None

    @callback
    def _async_look(self, _event: Event[EventStateChangedData] | datetime) -> None:
        """Take in a new reading or the end of a delay; write only what changed."""
        before = replace(self._machine.state)
        self._update()
        if self._machine.state != before:
            self.async_write_ha_state()

    def _update(self) -> None:
        self._cancel()
        self._machine.update(_number(self.hass.states.get(self._source)), dt_util.utcnow())
        if (deadline := self._machine.deadline) is not None:
            self._cancel_timer = async_track_point_in_utc_time(
                self.hass, self._async_look, deadline
            )
