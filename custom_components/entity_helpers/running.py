"""Decides from a power or current reading whether an appliance is running."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime, timedelta


@dataclass(frozen=True, slots=True)
class RunningSettings:
    """The limits, how long each must last, and how long a missing reading is bridged."""

    on_above: float
    off_below: float
    on_delay: timedelta
    off_delay: timedelta
    dropout: timedelta


@dataclass(slots=True)
class RunningState:
    """Whether the appliance runs, and when the latest run began and ended."""

    is_on: bool | None = None
    started: datetime | None = None
    finished: datetime | None = None
    available: bool = True


class RunningMachine:
    """Turns readings into runs.

    A run begins and ends when the reading crosses its limit, not when the
    delay after that is over. A missing reading never ends a run.
    """

    def __init__(self, settings: RunningSettings, state: RunningState | None = None) -> None:
        """Start from *state*, such as the one before a restart."""
        self.settings = settings
        self.state = state or RunningState()
        #: The state the reading points to, and since when.
        self._pending: tuple[bool, datetime] | None = None
        self._missing_since: datetime | None = None

    @property
    def deadline(self) -> datetime | None:
        """Return when to look again even if no new reading arrives."""
        if self._pending is not None:
            target, since = self._pending
            return since + self._delay(on=target)
        if self._missing_since is not None and self.state.available:
            return self._missing_since + self.settings.dropout
        return None

    def update(self, value: float | None, now: datetime) -> None:
        """Take in the current reading, None when there is none."""
        if value is None or not math.isfinite(value):
            self._pending = None
            if not self.state.available:
                return  # also after a restart: only a reading makes it available again
            self._missing_since = self._missing_since or now
            self.state.available = now - self._missing_since < self.settings.dropout
            return
        self._missing_since = None
        self.state.available = True
        target = self._target(value)
        if target is None or target is self.state.is_on:
            self._pending = None
            return
        since = self._pending[1] if self._pending and self._pending[0] is target else now
        # The very first reading decides at once: there is no state to keep meanwhile.
        if self.state.is_on is not None and now - since < self._delay(on=target):
            self._pending = (target, since)
            return
        self._pending = None
        self._change(since, on=target)

    def _target(self, value: float) -> bool | None:
        """Return the state *value* points to, None between the limits."""
        if value > self.settings.on_above:
            return True
        return False if value < self.settings.off_below else None

    def _delay(self, *, on: bool) -> timedelta:
        return self.settings.on_delay if on else self.settings.off_delay

    def _change(self, at: datetime, *, on: bool) -> None:
        if on:
            self.state.started, self.state.finished = at, None
        elif self.state.is_on:
            self.state.finished = at
        self.state.is_on = on
