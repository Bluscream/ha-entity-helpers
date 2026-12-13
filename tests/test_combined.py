"""Combined sensors: statistics, weights, offsets and left-out readings."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.entity_helpers import combined
from custom_components.entity_helpers.combined import Reading, weighted_median
from custom_components.entity_helpers.const import DOMAIN

from .conftest import start_flow

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

CELSIUS = {"unit_of_measurement": "°C", "device_class": "temperature"}


def value(hass: HomeAssistant, entity_id: str = "sensor.room") -> float | str:
    """Return a sensor's state, as a number when it is one."""
    state = hass.states.get(entity_id)
    assert state is not None
    try:
        return float(state.state)
    except ValueError:
        return state.state


async def create(hass: HomeAssistant, **settings: Any) -> dict[str, Any]:
    """Create a combined sensor called Room from the given settings."""
    flow = await start_flow(hass, "combined")
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"name": "Room", "statistic": "median", **settings}
    )
    await hass.async_block_till_done()
    return dict(result)


def readings(*pairs: tuple[float, float]) -> list[Reading]:
    """Build readings from (value, weight) pairs."""
    return [Reading(f"sensor.{i}", v, w, i) for i, (v, w) in enumerate(pairs)]


def test_weighted_median() -> None:
    """Equal weights give the plain median; a heavy reading pulls it over."""
    assert weighted_median(readings((1, 1), (2, 1), (10, 1))) == 2
    assert weighted_median(readings((1, 1), (3, 1))) == 2
    assert weighted_median(readings((1, 1), (2, 1), (10, 3))) == 10


@pytest.mark.parametrize(
    ("statistic", "expected"),
    [("mean", 22.0), ("median", 21.0), ("min", 20.0), ("max", 25.0), ("range", 5.0), ("sum", 66.0)],
)
async def test_statistics(hass: HomeAssistant, statistic: str, expected: float) -> None:
    """Each statistic over three sensors, in the first one's unit."""
    hass.states.async_set("sensor.a", "20", CELSIUS)
    hass.states.async_set("sensor.b", "21", CELSIUS)
    # 77 °F is 25 °C.
    hass.states.async_set("sensor.c", "77", {**CELSIUS, "unit_of_measurement": "°F"})
    result = await create(hass, members=["sensor.a", "sensor.b", "sensor.c"], statistic=statistic)
    assert result["type"] == "create_entry", result
    assert round(value(hass), 6) == expected  # type: ignore[arg-type]
    state = hass.states.get("sensor.room")
    assert state is not None
    assert state.attributes["unit_of_measurement"] == "°C"
    expected_class = "temperature_delta" if statistic == "range" else "temperature"
    assert state.attributes["device_class"] == expected_class


async def test_outlier_and_minimum(hass: HomeAssistant) -> None:
    """A reading far from the others is left out; too few readings make it unavailable."""
    for entity_id, reading in (("sensor.a", "20"), ("sensor.b", "21"), ("sensor.c", "35")):
        hass.states.async_set(entity_id, reading, CELSIUS)
    await create(
        hass,
        members=["sensor.a", "sensor.b", "sensor.c"],
        statistic="mean",
        max_deviation=3,
        min_members=2,
    )
    assert value(hass) == 20.5
    state = hass.states.get("sensor.room")
    assert state is not None
    assert state.attributes["excluded"] == {"sensor.c": "outlier"}
    hass.states.async_set("sensor.b", STATE_UNAVAILABLE)
    await hass.async_block_till_done()
    # Two readings cannot show which is the outlier, so both count; that is enough.
    assert value(hass) == 27.5
    hass.states.async_set("sensor.c", STATE_UNAVAILABLE)
    await hass.async_block_till_done()
    assert value(hass) == STATE_UNAVAILABLE


async def test_stale(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """A sensor that stopped reporting is left out."""
    hass.states.async_set("sensor.a", "20", CELSIUS)
    hass.states.async_set("sensor.b", "24", CELSIUS)
    await create(hass, members=["sensor.a", "sensor.b"], statistic="mean", stale_minutes=10)
    assert value(hass) == 22
    later = dt_util.utcnow() + timedelta(minutes=11)
    monkeypatch.setattr(combined.dt_util, "utcnow", lambda: later)
    # sensor.a reports again (with a new value); sensor.b has been quiet for 11 minutes.
    hass.states.async_set("sensor.a", "21", CELSIUS)
    state = hass.states.get("sensor.a")
    assert state is not None
    hass.states.async_set("sensor.a", "21", CELSIUS, force_update=True, timestamp=later.timestamp())
    await hass.async_block_till_done()
    assert value(hass) == 21
    assert hass.states.get("sensor.room").attributes["excluded"] == {"sensor.b": "stale"}  # type: ignore[union-attr]


async def test_weights_and_offsets(hass: HomeAssistant) -> None:
    """Weights pull the mean; offsets correct a sensor."""
    hass.states.async_set("sensor.a", "20", CELSIUS)
    hass.states.async_set("sensor.b", "23", CELSIUS)
    flow = await start_flow(hass, "combined")
    flow = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {"name": "Room", "members": ["sensor.a", "sensor.b"], "statistic": "mean", "adjust": True},
    )
    assert flow["step_id"] == "combined_adjust", flow
    await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {
            "Weight · sensor.a": 2,
            "Weight · sensor.b": 1,
            "Offset · sensor.a": 0,
            "Offset · sensor.b": -0.5,
        },
    )
    await hass.async_block_till_done()
    # sensor.a counts twice; sensor.b is corrected to 22.5.
    assert round(value(hass), 6) == round(62.5 / 3, 6)  # type: ignore[arg-type]
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    # Configure keeps the weights while the members stay.
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    assert flow["step_id"] == "combined"
    await hass.config_entries.options.async_configure(
        flow["flow_id"], {"members": ["sensor.a", "sensor.b"], "statistic": "max"}
    )
    await hass.async_block_till_done()
    assert value(hass) == 22.5
    assert entry.options["offsets"]


async def test_hide_members(hass: HomeAssistant) -> None:
    """Members are hidden, and shown again when the sensor is deleted."""
    registry = er.async_get(hass)
    ids = [registry.async_get_or_create("sensor", "test", n).entity_id for n in ("one", "two")]
    for entity_id in ids:
        hass.states.async_set(entity_id, "20", CELSIUS)
    await create(hass, members=ids, hide_members=True)
    assert all(registry.async_get(e).hidden_by is er.RegistryEntryHider.INTEGRATION for e in ids)  # type: ignore[union-attr]
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert all(registry.async_get(e).hidden_by is None for e in ids)  # type: ignore[union-attr]


async def test_rejects(hass: HomeAssistant) -> None:
    """One sensor, a repeated sensor, mixed units or a minimum above the count are refused."""
    hass.states.async_set("sensor.t", "20", CELSIUS)
    hass.states.async_set("sensor.h", "50", {"unit_of_measurement": "%"})
    hass.states.async_set("sensor.u", "21", CELSIUS)
    cases = [
        ({"members": ["sensor.t"]}, "too_few_members"),
        ({"members": ["sensor.t", "sensor.t"]}, "same_member"),
        ({"members": ["sensor.t", "sensor.h"]}, "incompatible_units"),
        ({"members": ["sensor.t", "sensor.u"], "min_members": 3}, "min_members_too_high"),
    ]
    for settings, error in cases:
        result = await create(hass, **settings)
        assert result["errors"] == {"base": error}, settings
