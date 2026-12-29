"""Constants for Entity Helpers."""

from __future__ import annotations

from typing import Final

from homeassistant.const import Platform

DOMAIN: Final = "entity_helpers"
#: The integration this one was called before; its entries are imported once.
LEGACY_DOMAIN: Final = "entity_failover"
#: Entity types a failover entity can be.
PLATFORMS: Final = (Platform.LIGHT, Platform.SWITCH, Platform.CLIMATE)

#: Which helper an entry is; entries without it are failover entities.
CONF_HELPER: Final = "helper"
HELPER_FAILOVER: Final = "failover"
HELPER_DIFFERENCE: Final = "difference"
HELPER_ATTRIBUTE: Final = "attribute"

CONF_SOURCES: Final = "sources"
CONF_PLATFORM: Final = "platform"
CONF_CAPABILITIES: Final = "capabilities"
CONF_COMMAND_TIMEOUT: Final = "command_timeout"
CONF_VERIFY_TIMEOUT: Final = "verify_timeout"
#: A relay or socket that powers the device; off means the device is off.
CONF_POWER: Final = "power_switch"
CONF_POWER_ON_TIMEOUT: Final = "power_on_timeout"
#: Seconds a powered-up device gets to boot and become reachable.
DEFAULT_POWER_ON_TIMEOUT: Final = 30
#: Entity types that can be a power switch.
POWER_DOMAINS: Final = ("switch", "input_boolean", "light")

#: Seconds a source gets to accept a command before the next one is tried.
#: Bluetooth devices can take tens of seconds to connect.
DEFAULT_COMMAND_TIMEOUT: Final = 45
#: Seconds to wait for a source to show the commanded on/off state; 0 skips the check.
DEFAULT_VERIFY_TIMEOUT: Final = 0

#: Entity types that can only be switched on and off, usable as the last
#: resort of a light or switch, e.g. the socket a lamp or radio is plugged into.
ON_OFF_DOMAINS: Final = frozenset(
    {"light", "switch", "input_boolean", "fan", "media_player", "siren", "humidifier"}
)
#: Source entity types each failover entity type accepts.
SOURCE_DOMAINS: Final[dict[str, frozenset[str]]] = {
    Platform.LIGHT: ON_OFF_DOMAINS,
    Platform.SWITCH: ON_OFF_DOMAINS,
    Platform.CLIMATE: frozenset({"climate"}),
}

# Difference sensor: minuend minus subtrahend.
CONF_MINUEND: Final = "minuend"
CONF_SUBTRAHEND: Final = "subtrahend"
CONF_ABSOLUTE: Final = "absolute"
CONF_PRECISION: Final = "precision"
#: Entity types whose state can be a number.
NUMBER_DOMAINS: Final = ("sensor", "number", "input_number")

# Attribute sensor: one attribute of another entity.
CONF_SOURCE: Final = "source"
CONF_ATTRIBUTE: Final = "attribute"
CONF_UNIT: Final = "unit_of_measurement"
CONF_DEVICE_CLASS: Final = "device_class"
CONF_STATE_CLASS: Final = "state_class"

# Slow PWM fan: a fan whose speed is the share of time a switch is on.
HELPER_PWM: Final = "pwm"
CONF_SWITCH: Final = "switch"
#: Minutes of one on/off cycle; 50 % speed is half of it on, half off.
CONF_CYCLE_MINUTES: Final = "cycle_minutes"
#: Shortest on or off phase in minutes; shorter ones are skipped to spare the relay.
CONF_MIN_SWITCH_MINUTES: Final = "min_switch_minutes"
#: Longest run and shortest pause between runs in minutes, at any speed; 0 turns both off.
CONF_LONGEST_RUN_MINUTES: Final = "longest_run_minutes"
CONF_SHORTEST_PAUSE_MINUTES: Final = "shortest_pause_minutes"
#: Minutes after which the fan turns itself off for good; 0 turns it off.
CONF_STOP_AFTER_MINUTES: Final = "stop_after_minutes"
CONF_HIDE_SWITCH: Final = "hide_switch"
DEFAULT_CYCLE_MINUTES: Final = 60
#: Entity types a Slow PWM fan can pulse.
PWM_DOMAINS: Final = ("switch", "light", "input_boolean", "fan")

# Combined sensor: one statistic over several sensors.
HELPER_COMBINED: Final = "combined"
CONF_MEMBERS: Final = "members"
CONF_STATISTIC: Final = "statistic"
CONF_HIDE_MEMBERS: Final = "hide_members"
CONF_MIN_MEMBERS: Final = "min_members"
#: Minutes without a report after which a member is left out; 0 turns it off.
CONF_STALE_MINUTES: Final = "stale_minutes"
#: Largest distance from the median a member may have; 0 turns it off.
CONF_MAX_DEVIATION: Final = "max_deviation"
#: Per-member weight and offset, keyed by the member's stored reference.
CONF_WEIGHTS: Final = "weights"
CONF_OFFSETS: Final = "offsets"
STATISTICS: Final = ("mean", "median", "min", "max", "range", "sum", "last")

HELPER_RUNNING: Final = "running"
#: Limits in the source's unit; between them the state stays as it is.
CONF_ON_ABOVE: Final = "on_above"
CONF_OFF_BELOW: Final = "off_below"
#: Seconds the reading must stay beyond a limit.
CONF_ON_DELAY: Final = "on_delay"
CONF_OFF_DELAY: Final = "off_delay"
DEFAULT_OFF_DELAY: Final = 30
#: Minutes the last state is kept without a reading.
CONF_DROPOUT_MINUTES: Final = "dropout_minutes"
DEFAULT_DROPOUT_MINUTES: Final = 5
