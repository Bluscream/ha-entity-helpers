"""Set up a failover entity, a difference sensor or an attribute sensor."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import probatio as vol
from homeassistant.components.climate.const import ATTR_TARGET_TEMP_STEP
from homeassistant.components.climate.const import DATA_COMPONENT as CLIMATE_COMPONENT
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_NAME, STATE_UNAVAILABLE, STATE_UNKNOWN, Platform
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector
from homeassistant.util.unit_conversion import TemperatureConverter

from . import combined_flow, pwm_flow, running_flow, sensor_flow
from .capabilities import climate_capabilities, light_capabilities
from .const import (
    CONF_ATTRIBUTE,
    CONF_CAPABILITIES,
    CONF_COMMAND_TIMEOUT,
    CONF_HELPER,
    CONF_HIDE_MEMBERS,
    CONF_HIDE_SWITCH,
    CONF_MEMBERS,
    CONF_MINUEND,
    CONF_OFFSETS,
    CONF_PLATFORM,
    CONF_POWER,
    CONF_POWER_ON_TIMEOUT,
    CONF_SOURCE,
    CONF_SOURCES,
    CONF_SUBTRAHEND,
    CONF_SWITCH,
    CONF_VERIFY_TIMEOUT,
    CONF_WEIGHTS,
    DEFAULT_COMMAND_TIMEOUT,
    DEFAULT_POWER_ON_TIMEOUT,
    DEFAULT_VERIFY_TIMEOUT,
    DOMAIN,
    HELPER_ATTRIBUTE,
    HELPER_COMBINED,
    HELPER_DIFFERENCE,
    HELPER_FAILOVER,
    HELPER_PWM,
    HELPER_RUNNING,
    ON_OFF_DOMAINS,
    PLATFORMS,
    POWER_DOMAINS,
    SOURCE_DOMAINS,
)
from .migrate import async_migrate, legacy_entries
from .sensor import resolve

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.core import HomeAssistant

_MIN_SOURCES = 2
BETTER_THERMOSTAT_URL = "https://better-thermostat.org/"
_ALL_SOURCE_DOMAINS = sorted(ON_OFF_DOMAINS | {"climate"})
#: Error keys, see strings.json.
_TOO_FEW_SOURCES = "too_few_sources"
_SAME_SOURCE = "same_source"
_FAILOVER_SOURCE = "failover_source"
_ALREADY_CONFIGURED = "already_configured"
_SOURCE_UNAVAILABLE = "source_unavailable"
_NO_COMMON_MODES = "no_common_modes"
_NO_NATIVE_SOURCE = "no_native_source"
_POWER_INVALID = "power_invalid"
_POWER_IS_SOURCE = "power_is_source"
_DISABLED_SOURCE = "disabled_source"
_EMPTY_NAME = "empty_name"


class SourceError(Exception):
    """The chosen sources cannot form a failover entity; the message is the error key."""


def platform_for(first_source: str) -> str:
    """Return the failover entity's type: that of the first source, or switch for other on/off types."""
    domain = first_source.split(".", 1)[0]
    return domain if domain in PLATFORMS else Platform.SWITCH


def build_data(
    hass: HomeAssistant,
    entity_ids: list[str],
    *,
    platform: str | None = None,
    exclude_entry: str | None = None,
    power: str | None = None,
) -> dict[str, Any]:
    """Validate the ordered sources and return the entry data; raise SourceError otherwise.

    *power* is an optional relay or socket that powers the device.
    """
    registry = er.async_get(hass)
    resolved = [er.async_resolve_entity_id(registry, entity_id) for entity_id in entity_ids]
    # An ID that is well-formed but names nothing resolves to itself; drop it.
    sources = [
        entity_id
        for entity_id in resolved
        if entity_id is not None
        and (hass.states.get(entity_id) is not None or registry.async_get(entity_id) is not None)
    ]
    if len(sources) != len(entity_ids) or len(sources) < _MIN_SOURCES:
        raise SourceError(_TOO_FEW_SOURCES)
    if len(set(sources)) != len(sources):
        raise SourceError(_SAME_SOURCE)
    platform = platform or platform_for(sources[0])
    if any(entity_id.split(".", 1)[0] not in SOURCE_DOMAINS[platform] for entity_id in sources):
        msg = f"wrong_type_{platform}"
        raise SourceError(msg)
    if platform != Platform.SWITCH and not any(e.split(".", 1)[0] == platform for e in sources):
        # Without one, a light would silently lose brightness and colour.
        raise SourceError(_NO_NATIVE_SOURCE)
    references = [_source_reference(registry, entity_id) for entity_id in sources]
    edited: ConfigEntry | None = None
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.entry_id == exclude_entry:
            edited = entry
        elif entry.data.get(CONF_SOURCES) == references:
            raise SourceError(_ALREADY_CONFIGURED)
    data: dict[str, Any] = {
        CONF_HELPER: HELPER_FAILOVER,
        CONF_SOURCES: references,
        CONF_PLATFORM: platform,
        CONF_CAPABILITIES: _capabilities_or_known(hass, platform, sources, edited),
    }
    if power:
        data[CONF_POWER] = _power_reference(hass, power, sources)
    return data


def _source_reference(registry: er.EntityRegistry, entity_id: str) -> str:
    """Check one source; return how to store it (its registry ID, which survives renames)."""
    registered = registry.async_get(entity_id)
    if registered is None:
        return entity_id
    if registered.platform == DOMAIN:
        raise SourceError(_FAILOVER_SOURCE)
    if registered.disabled_by is not None:
        raise SourceError(_DISABLED_SOURCE)
    return registered.id


def _capabilities_or_known(
    hass: HomeAssistant, platform: str, sources: list[str], edited: ConfigEntry | None
) -> dict[str, Any]:
    """Read the shared controls, or keep an edited entry's while its sources are unreachable.

    A device behind a relay that is off is unreachable; changing other
    settings meanwhile must not need it, as long as its sources stay the same.
    """
    try:
        return capabilities_for(hass, platform, sources)
    except SourceError as ex:
        if (
            str(ex) != _SOURCE_UNAVAILABLE
            or edited is None
            or _native(platform, current_sources(hass, edited)) != _native(platform, sources)
        ):
            raise
        known: dict[str, Any] = edited.data[CONF_CAPABILITIES]
        return known


def _native(platform: str, sources: list[str]) -> set[str]:
    """Return the sources of the entity's own type, the ones its controls come from."""
    return {entity_id for entity_id in sources if entity_id.split(".", 1)[0] == platform}


def _power_reference(hass: HomeAssistant, power: str, sources: list[str]) -> str:
    """Validate the power switch; return how to store it (its registry ID if it has one)."""
    registry = er.async_get(hass)
    entity_id = er.async_resolve_entity_id(registry, power)
    registered = registry.async_get(entity_id) if entity_id else None
    if (
        entity_id is None
        or (hass.states.get(entity_id) is None and registered is None)
        or entity_id.split(".", 1)[0] not in POWER_DOMAINS
        or (registered is not None and registered.platform == DOMAIN)
    ):
        raise SourceError(_POWER_INVALID)
    if entity_id in sources:
        raise SourceError(_POWER_IS_SOURCE)
    return registered.id if registered else entity_id


def capabilities_for(hass: HomeAssistant, platform: str, sources: list[str]) -> dict[str, Any]:
    """Read the shared controls from the sources of the entity's own type."""
    native = [entity_id for entity_id in sources if entity_id.split(".", 1)[0] == platform]
    states = [hass.states.get(entity_id) for entity_id in native]
    if platform == Platform.SWITCH:
        return {}
    # Their limits are only known while they report; on/off sources need nothing.
    if any(state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN) for state in states):
        raise SourceError(_SOURCE_UNAVAILABLE)
    attributes: list[Mapping[str, Any]] = [
        state.attributes for state in states if state is not None
    ]
    if platform == Platform.LIGHT:
        return light_capabilities(attributes)
    unit = hass.config.units.temperature_unit
    converted = [
        _step_in_unit(hass, entity_id, attrs, unit)
        for entity_id, attrs in zip(native, attributes, strict=True)
    ]
    capabilities = climate_capabilities(converted, unit)
    if capabilities is None:
        raise SourceError(_NO_COMMON_MODES)
    return capabilities


def _step_in_unit(
    hass: HomeAssistant, entity_id: str, attributes: Mapping[str, Any], unit: str
) -> Mapping[str, Any]:
    """Return *attributes* with the target temperature step in Home Assistant's unit.

    A thermostat's limits appear in Home Assistant's unit, but its step in the
    thermostat's own: a 1 °F step on a Celsius system is about 0.56 °C.
    """
    step = attributes.get(ATTR_TARGET_TEMP_STEP)
    entity = hass.data[CLIMATE_COMPONENT].get_entity(entity_id) if step else None
    native = getattr(entity, "native_temperature_unit", None) if entity else None
    if not step or native is None or native == unit:
        return attributes
    converted = TemperatureConverter.convert(
        float(step), native, unit
    ) - TemperatureConverter.convert(0.0, native, unit)
    return {**attributes, ATTR_TARGET_TEMP_STEP: round(abs(converted), 3)}


def _sources_selector() -> selector.EntitySelector:
    return selector.EntitySelector(
        selector.EntitySelectorConfig(domain=_ALL_SOURCE_DOMAINS, multiple=True, reorder=True)
    )


def helper_of(entry: ConfigEntry) -> str:
    """Return which helper an entry is."""
    helper: str = entry.data.get(CONF_HELPER, HELPER_FAILOVER)
    return helper


class EntityHelpersConfigFlow(ConfigFlow, domain=DOMAIN):
    """Choose a helper, then its name and entities."""

    VERSION = 1

    _title: str
    _data: dict[str, Any]
    _options: dict[str, Any]

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> EntityHelpersOptionsFlow:  # noqa: ARG004 - HA signature
        """Return the settings flow."""
        return EntityHelpersOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:  # noqa: ARG002 - HA signature
        """Choose the helper to create."""
        options = [
            HELPER_FAILOVER,
            HELPER_COMBINED,
            HELPER_DIFFERENCE,
            HELPER_ATTRIBUTE,
            HELPER_PWM,
            HELPER_RUNNING,
        ]
        if legacy_entries(self.hass):
            options.append("import_legacy")
        return self.async_show_menu(step_id="user", menu_options=options)

    async def async_step_import_legacy(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Move the entities made with Entity Failover, this integration's former name."""
        if user_input is None:
            return self.async_show_form(
                step_id="import_legacy",
                description_placeholders={
                    "entities": ", ".join(entry.title for entry in legacy_entries(self.hass))
                },
            )
        moved = await async_migrate(self.hass)
        return self.async_abort(
            reason="legacy_imported", description_placeholders={"moved": ", ".join(moved) or "-"}
        )

    async def async_step_import(self, import_data: dict[str, Any]) -> ConfigFlowResult:
        """Create an entry moved from Entity Failover, as it was."""
        return self.async_create_entry(
            title=import_data["title"], data=import_data["data"], options=import_data["options"]
        )

    async def async_step_pwm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Create a fan that pulses a switch, on for a share of each cycle."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                if not user_input[CONF_NAME].strip():
                    raise sensor_flow.SensorFlowError(_EMPTY_NAME)  # noqa: TRY301 - same handling as the others
                data, options = pwm_flow.pwm_entry(self.hass, user_input)
            except sensor_flow.SensorFlowError as ex:
                errors["base"] = str(ex)
            else:
                combined_flow.apply_hidden(
                    self.hass,
                    [],
                    [data[CONF_SWITCH]],
                    hidden_before=False,
                    hide=options[CONF_HIDE_SWITCH],
                )
                return self.async_create_entry(
                    title=user_input[CONF_NAME].strip(),
                    data={CONF_HELPER: HELPER_PWM, **data},
                    options=options,
                )
        return self.async_show_form(
            step_id="pwm",
            data_schema=self.add_suggested_values_to_schema(
                pwm_flow.pwm_schema(with_name=True), user_input or {}
            ),
            errors=errors,
        )

    async def async_step_combined(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create a sensor showing one statistic over several sensors."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                if not user_input[CONF_NAME].strip():
                    raise sensor_flow.SensorFlowError(_EMPTY_NAME)  # noqa: TRY301 - same handling as the others
                data, options = combined_flow.combined_entry(self.hass, user_input, {})
            except sensor_flow.SensorFlowError as ex:
                errors["base"] = str(ex)
            else:
                self._title = user_input[CONF_NAME].strip()
                self._data = {CONF_HELPER: HELPER_COMBINED, **data}
                self._options = options
                if user_input.get(combined_flow.CONF_ADJUST):
                    return await self.async_step_combined_adjust()
                return self._async_create_combined()
        return self.async_show_form(
            step_id="combined",
            data_schema=self.add_suggested_values_to_schema(
                combined_flow.combined_schema(with_name=True), user_input or {}
            ),
            errors=errors,
        )

    async def async_step_combined_adjust(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set a weight and an offset per member."""
        members = self._data[CONF_MEMBERS]
        if user_input is not None:
            weights, offsets = combined_flow.adjust_options(self.hass, members, user_input)
            self._options = {**self._options, CONF_WEIGHTS: weights, CONF_OFFSETS: offsets}
            return self._async_create_combined()
        return self.async_show_form(
            step_id="combined_adjust", data_schema=combined_flow.adjust_schema(self.hass, members)
        )

    def _async_create_combined(self) -> ConfigFlowResult:
        combined_flow.apply_hidden(
            self.hass,
            [],
            self._data[CONF_MEMBERS],
            hidden_before=False,
            hide=self._options[CONF_HIDE_MEMBERS],
        )
        return self.async_create_entry(title=self._title, data=self._data, options=self._options)

    async def async_step_running(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create a binary sensor telling whether an appliance is running."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                if not user_input[CONF_NAME].strip():
                    raise sensor_flow.SensorFlowError(_EMPTY_NAME)  # noqa: TRY301 - same handling as the others
                data, options = running_flow.running_entry(self.hass, user_input)
            except sensor_flow.SensorFlowError as ex:
                errors["base"] = str(ex)
            else:
                return self.async_create_entry(
                    title=user_input[CONF_NAME].strip(),
                    data={CONF_HELPER: HELPER_RUNNING, **data},
                    options=options,
                )
        return self.async_show_form(
            step_id="running",
            data_schema=self.add_suggested_values_to_schema(
                running_flow.running_schema(with_name=True), user_input or {}
            ),
            errors=errors,
        )

    async def async_step_difference(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create a sensor showing one sensor minus another."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                if not user_input[CONF_NAME].strip():
                    raise sensor_flow.SensorFlowError(_EMPTY_NAME)  # noqa: TRY301 - same handling as the others
                data, options = sensor_flow.difference_entry(self.hass, user_input)
            except sensor_flow.SensorFlowError as ex:
                errors["base"] = str(ex)
            else:
                return self.async_create_entry(
                    title=user_input[CONF_NAME].strip(),
                    data={CONF_HELPER: HELPER_DIFFERENCE, **data},
                    options=options,
                )
        schema = sensor_flow.difference_schema(with_name=True)
        return self.async_show_form(
            step_id="difference",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
        )

    async def async_step_attribute(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create a sensor showing one attribute of an entity: first the entity."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                if not user_input[CONF_NAME].strip():
                    raise sensor_flow.SensorFlowError(_EMPTY_NAME)  # noqa: TRY301 - same handling as the others
                source = sensor_flow.reference(self.hass, user_input[CONF_SOURCE])
            except sensor_flow.SensorFlowError as ex:
                errors["base"] = str(ex)
            else:
                self._title = user_input[CONF_NAME].strip()
                self._data = {CONF_HELPER: HELPER_ATTRIBUTE, CONF_SOURCE: source}
                return await self.async_step_attribute_details()
        return self.async_show_form(
            step_id="attribute",
            data_schema=self.add_suggested_values_to_schema(
                sensor_flow.source_schema(), user_input or {}
            ),
            errors=errors,
        )

    async def async_step_attribute_details(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the attribute and how to show it."""
        source = resolve(self.hass, self._data[CONF_SOURCE])
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                options = sensor_flow.attribute_options(self.hass, source, user_input)
            except sensor_flow.SensorFlowError as ex:
                errors["base"] = str(ex)
            else:
                return self.async_create_entry(
                    title=self._title,
                    data={**self._data, CONF_ATTRIBUTE: user_input[CONF_ATTRIBUTE]},
                    options=options,
                )
        return self.async_show_form(
            step_id="attribute_details",
            data_schema=self.add_suggested_values_to_schema(
                sensor_flow.attribute_schema(source), user_input or {}
            ),
            errors=errors,
        )

    async def async_step_failover(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create a failover entity."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                if not user_input[CONF_NAME].strip():
                    raise SourceError(_EMPTY_NAME)  # noqa: TRY301 - same handling as the others
                data = build_data(
                    self.hass, user_input[CONF_SOURCES], power=user_input.get(CONF_POWER)
                )
            except SourceError as ex:
                errors["base"] = str(ex)
            else:
                self._title = user_input[CONF_NAME].strip()
                self._data = data
                if data[CONF_PLATFORM] == Platform.CLIMATE:
                    return await self.async_step_thermostat()
                return self.async_create_entry(title=self._title, data=data)
        schema = vol.Schema(
            {
                vol.Required(CONF_NAME): selector.TextSelector(),
                vol.Required(CONF_SOURCES): _sources_selector(),
                vol.Optional(CONF_POWER): _power_selector(),
            }
        )
        return self.async_show_form(
            step_id="failover",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
        )

    async def async_step_thermostat(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Point to Better Thermostat, which suits most thermostat setups better."""
        if user_input is not None:
            return self.async_create_entry(title=self._title, data=self._data)
        return self.async_show_form(
            step_id="thermostat",
            description_placeholders={"better_thermostat": BETTER_THERMOSTAT_URL},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the sources; the entity and its type stay."""
        entry = self._get_reconfigure_entry()
        if helper_of(entry) != HELPER_FAILOVER:
            # Sensors change everything through Configure.
            return self.async_abort(reason="use_configure")
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                data = build_data(
                    self.hass,
                    user_input[CONF_SOURCES],
                    platform=entry.data[CONF_PLATFORM],
                    exclude_entry=entry.entry_id,
                    power=user_input.get(CONF_POWER),
                )
            except SourceError as ex:
                errors["base"] = str(ex)
            else:
                return self.async_update_reload_and_abort(entry, data=data)
        schema = vol.Schema(
            {
                vol.Required(CONF_SOURCES): _sources_selector(),
                vol.Optional(CONF_POWER): _power_selector(),
            }
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                schema, user_input or _current(self.hass, entry)
            ),
            errors=errors,
        )


def current_sources(hass: HomeAssistant, entry: ConfigEntry) -> list[str]:
    """Return the entry's sources as entity IDs, in order."""
    registry = er.async_get(hass)
    resolved = (er.async_resolve_entity_id(registry, ref) for ref in entry.data[CONF_SOURCES])
    return [entity_id for entity_id in resolved if entity_id]


def _current(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """Return the entry's sources and power switch, as the forms show them."""
    values: dict[str, Any] = {CONF_SOURCES: current_sources(hass, entry)}
    if (reference := entry.data.get(CONF_POWER)) and (
        power := er.async_resolve_entity_id(er.async_get(hass), reference)
    ):
        values[CONF_POWER] = power
    return values


def _power_selector() -> selector.EntitySelector:
    return selector.EntitySelector(selector.EntitySelectorConfig(domain=list(POWER_DOMAINS)))


class EntityHelpersOptionsFlow(OptionsFlow):
    """Change a helper's entities and settings."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the form for the entry's helper."""
        helper = helper_of(self.config_entry)
        if helper == HELPER_PWM:
            return await self.async_step_pwm(user_input)
        if helper == HELPER_RUNNING:
            return await self.async_step_running(user_input)
        if helper == HELPER_COMBINED:
            return await self.async_step_combined(user_input)
        if helper == HELPER_DIFFERENCE:
            return await self.async_step_difference(user_input)
        if helper == HELPER_ATTRIBUTE:
            return await self.async_step_attribute(user_input)
        return await self.async_step_failover(user_input)

    _combined_data: dict[str, Any]
    _combined_options: dict[str, Any]

    async def async_step_pwm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Change the switch, the cycle and whether the switch is hidden."""
        entry = self.config_entry
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                data, options = pwm_flow.pwm_entry(self.hass, user_input)
            except sensor_flow.SensorFlowError as ex:
                errors["base"] = str(ex)
            else:
                combined_flow.apply_hidden(
                    self.hass,
                    [entry.data[CONF_SWITCH]],
                    [data[CONF_SWITCH]],
                    hidden_before=bool(entry.options.get(CONF_HIDE_SWITCH)),
                    hide=options[CONF_HIDE_SWITCH],
                    entry_id=entry.entry_id,
                )
                if resolve(self.hass, entry.data[CONF_SWITCH]) != resolve(
                    self.hass, data[CONF_SWITCH]
                ):
                    # The fan lets go of the old switch: leave it off, not stuck on.
                    await pwm_flow.switch_off(self.hass, entry.data[CONF_SWITCH])
                self.hass.config_entries.async_update_entry(
                    entry, data={CONF_HELPER: HELPER_PWM, **data}, options=options
                )
                return self.async_create_entry(data=options)
        current = {CONF_SWITCH: resolve(self.hass, entry.data[CONF_SWITCH]), **entry.options}
        return self.async_show_form(
            step_id="pwm",
            data_schema=self.add_suggested_values_to_schema(
                pwm_flow.pwm_schema(with_name=False), user_input or current
            ),
            errors=errors,
        )

    async def async_step_combined(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the members and the settings."""
        entry = self.config_entry
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                data, options = combined_flow.combined_entry(self.hass, user_input, entry.options)
            except sensor_flow.SensorFlowError as ex:
                errors["base"] = str(ex)
            else:
                self._combined_data = {CONF_HELPER: HELPER_COMBINED, **data}
                self._combined_options = options
                if user_input.get(combined_flow.CONF_ADJUST):
                    return await self.async_step_combined_adjust()
                return self._async_save_combined()
        current = {
            CONF_MEMBERS: [resolve(self.hass, ref) for ref in entry.data[CONF_MEMBERS]],
            **entry.options,
        }
        return self.async_show_form(
            step_id="combined",
            data_schema=self.add_suggested_values_to_schema(
                combined_flow.combined_schema(with_name=False), user_input or current
            ),
            errors=errors,
        )

    async def async_step_combined_adjust(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the weight and offset of each member."""
        members = self._combined_data[CONF_MEMBERS]
        if user_input is not None:
            weights, offsets = combined_flow.adjust_options(self.hass, members, user_input)
            self._combined_options = {
                **self._combined_options,
                CONF_WEIGHTS: weights,
                CONF_OFFSETS: offsets,
            }
            return self._async_save_combined()
        return self.async_show_form(
            step_id="combined_adjust",
            data_schema=self.add_suggested_values_to_schema(
                combined_flow.adjust_schema(self.hass, members),
                combined_flow.adjust_suggested(self.hass, self._combined_options),
            ),
        )

    def _async_save_combined(self) -> ConfigFlowResult:
        entry = self.config_entry
        combined_flow.apply_hidden(
            self.hass,
            entry.data[CONF_MEMBERS],
            self._combined_data[CONF_MEMBERS],
            hidden_before=bool(entry.options.get(CONF_HIDE_MEMBERS)),
            hide=self._combined_options[CONF_HIDE_MEMBERS],
            entry_id=entry.entry_id,
        )
        # One update, so the entry reloads once.
        self.hass.config_entries.async_update_entry(
            entry, data=self._combined_data, options=self._combined_options
        )
        return self.async_create_entry(data=self._combined_options)

    async def async_step_running(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the source, the limits and the delays."""
        entry = self.config_entry
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                data, options = running_flow.running_entry(self.hass, user_input)
            except sensor_flow.SensorFlowError as ex:
                errors["base"] = str(ex)
            else:
                # One update, so the entry reloads once.
                self.hass.config_entries.async_update_entry(
                    entry, data={CONF_HELPER: HELPER_RUNNING, **data}, options=options
                )
                return self.async_create_entry(data=options)
        current = {CONF_SOURCE: resolve(self.hass, entry.data[CONF_SOURCE]), **entry.options}
        return self.async_show_form(
            step_id="running",
            data_schema=self.add_suggested_values_to_schema(
                running_flow.running_schema(with_name=False), user_input or current
            ),
            errors=errors,
        )

    async def async_step_difference(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the two sensors and how the difference is shown."""
        entry = self.config_entry
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                data, options = sensor_flow.difference_entry(self.hass, user_input)
            except sensor_flow.SensorFlowError as ex:
                errors["base"] = str(ex)
            else:
                # One update, so the entry reloads once.
                self.hass.config_entries.async_update_entry(
                    entry, data={CONF_HELPER: HELPER_DIFFERENCE, **data}, options=options
                )
                return self.async_create_entry(data=options)
        current = {
            CONF_MINUEND: resolve(self.hass, entry.data[CONF_MINUEND]),
            CONF_SUBTRAHEND: resolve(self.hass, entry.data[CONF_SUBTRAHEND]),
            **entry.options,
        }
        return self.async_show_form(
            step_id="difference",
            data_schema=self.add_suggested_values_to_schema(
                sensor_flow.difference_schema(with_name=False), user_input or current
            ),
            errors=errors,
        )

    async def async_step_attribute(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the attribute and how it is shown; the entity stays."""
        entry = self.config_entry
        source = resolve(self.hass, entry.data[CONF_SOURCE])
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                options = sensor_flow.attribute_options(self.hass, source, user_input)
            except sensor_flow.SensorFlowError as ex:
                errors["base"] = str(ex)
            else:
                self.hass.config_entries.async_update_entry(
                    entry,
                    data={**entry.data, CONF_ATTRIBUTE: user_input[CONF_ATTRIBUTE]},
                    options=options,
                )
                return self.async_create_entry(data=options)
        current = {CONF_ATTRIBUTE: entry.data[CONF_ATTRIBUTE], **entry.options}
        return self.async_show_form(
            step_id="attribute",
            data_schema=self.add_suggested_values_to_schema(
                sensor_flow.attribute_schema(source),
                user_input or {key: value for key, value in current.items() if value},
            ),
            errors=errors,
        )

    async def async_step_failover(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the sources and the timeouts."""
        entry = self.config_entry
        errors: dict[str, str] = {}
        if user_input is not None:
            options = dict(user_input)
            sources = options.pop(CONF_SOURCES)
            power = options.pop(CONF_POWER, None)
            try:
                data = build_data(
                    self.hass,
                    sources,
                    platform=entry.data[CONF_PLATFORM],
                    exclude_entry=entry.entry_id,
                    power=power,
                )
            except SourceError as ex:
                errors["base"] = str(ex)
            else:
                # Sources (entry data) and timeouts change in one update, so the
                # entry's update listener reloads it once.
                self.hass.config_entries.async_update_entry(entry, data=data, options=options)
                return self.async_create_entry(data=options)
        schema = vol.Schema(
            {
                vol.Required(CONF_SOURCES): _sources_selector(),
                vol.Optional(CONF_POWER): _power_selector(),
                vol.Required(
                    CONF_POWER_ON_TIMEOUT, default=DEFAULT_POWER_ON_TIMEOUT
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=1,
                        max=300,
                        step=1,
                        unit_of_measurement="s",
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_COMMAND_TIMEOUT, default=DEFAULT_COMMAND_TIMEOUT
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=1,
                        max=300,
                        step=1,
                        unit_of_measurement="s",
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_VERIFY_TIMEOUT, default=DEFAULT_VERIFY_TIMEOUT
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0,
                        max=300,
                        step=1,
                        unit_of_measurement="s",
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
            }
        )
        suggested = user_input or {**entry.options, **_current(self.hass, entry)}
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
        )
