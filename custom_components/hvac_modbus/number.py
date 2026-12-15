"""Number platform for HVAC Modbus integration."""

import logging
from typing import Any

from homeassistant.components.number import NumberEntity, NumberDeviceClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    DEFAULT_COOLING_MAX_TEMP,
    DEFAULT_COOLING_MIN_TEMP,
    DEFAULT_HEATING_MAX_TEMP,
    DEFAULT_HEATING_MIN_TEMP,
    DOMAIN,
    TEMPERATURE_STEP,
)
from .coordinator import HVACDataCoordinator
from .guardrails import (
    COOLING_SETPOINT_ADDRESS,
    HEATING_SETPOINT_ADDRESS,
    TemperatureBounds,
    get_entity_validation_error_type,
    resolve_temperature_limits,
    validate_temperature_value,
)

try:
    from homeassistant.components.number import NumberMode
except ImportError:
    NUMBER_MODE_BOX: Any = "box"
else:
    _box = getattr(NumberMode, "BOX", "box")
    if isinstance(_box, str) or (isinstance(NumberMode, type) and hasattr(_box, "value")):
        NUMBER_MODE_BOX = _box
    else:
        NUMBER_MODE_BOX = "box"

_VALIDATION_ERROR = get_entity_validation_error_type()

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up HVAC number platform."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator = data["coordinator"]
    modbus = data["modbus"]
    limits = resolve_temperature_limits(getattr(entry, "options", None))
    if hasattr(modbus, "set_temperature_limits"):
        modbus.set_temperature_limits(limits)

    entities = [
        HVACFanSpeedNumber(coordinator, modbus),
        HVACHeatingSetpointNumber(coordinator, modbus, limits.heating),
        HVACCoolingSetpointNumber(coordinator, modbus, limits.cooling),
    ]

    async_add_entities(entities)


class HVACFanSpeedNumber(NumberEntity):
    """Number entity for fan speed control."""

    _attr_has_entity_name = True
    _attr_name = "新风风速"
    _attr_unique_id = "hvac_fan_speed"
    _attr_device_class = NumberDeviceClass.POWER_FACTOR
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_native_min_value = 0.0
    _attr_native_max_value = 100.0
    _attr_native_step = 5.0
    _attr_icon = "mdi:fan"

    def __init__(self, coordinator: HVACDataCoordinator, modbus) -> None:
        """Initialize the number."""
        self.coordinator = coordinator
        self._modbus = modbus

    @property
    def native_value(self) -> float | None:
        """Return the current value."""
        system_data = self.coordinator.get_system_data()
        return system_data.get("fan_speed")

    async def async_set_native_value(self, value: float) -> None:
        """Set the value."""
        await self._modbus.set_fan_speed(int(value))
        await self.coordinator.async_request_refresh()

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self.coordinator.last_update_success and self.native_value is not None

    async def async_added_to_hass(self) -> None:
        """When entity is added to hass."""
        self.async_on_remove(
            self.coordinator.async_add_listener(self.async_write_ha_state)
        )


class _HVACTemperatureSetpointNumber(NumberEntity):
    """Shared base entity for supply water temperature setpoints with guardrails."""

    _attr_has_entity_name = True
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_native_step = TEMPERATURE_STEP
    _attr_mode = NUMBER_MODE_BOX
    _attr_icon = "mdi:thermometer"

    _data_key: str
    _setter_name: str
    _register_address: int
    _default_min: float
    _default_max: float

    def __init__(
        self,
        coordinator: HVACDataCoordinator,
        modbus,
        bounds: TemperatureBounds | None = None,
    ) -> None:
        """Initialize the temperature setpoint number entity."""
        self.coordinator = coordinator
        self._modbus = modbus
        self._bounds = bounds or TemperatureBounds(self._default_min, self._default_max)
        self._attr_native_min_value = self._bounds.min_temp
        self._attr_native_max_value = self._bounds.max_temp

    @property
    def native_value(self) -> float | None:
        """Return the current value without clamping device readbacks."""
        york_data = self.coordinator.get_york_data()
        return york_data.get(self._data_key)

    async def async_set_native_value(self, value: float) -> None:
        """Validate against active temperature bounds and write to Modbus."""
        try:
            validated = validate_temperature_value(
                value,
                self._bounds,
                target=f"{self._attr_unique_id} (register {self._register_address})",
                logger=_LOGGER,
            )
            await getattr(self._modbus, self._setter_name)(validated)
        except ValueError as err:
            raise _VALIDATION_ERROR(str(err)) from err
        await self.coordinator.async_request_refresh()

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self.coordinator.last_update_success and self.native_value is not None

    async def async_added_to_hass(self) -> None:
        """When entity is added to hass."""
        self.async_on_remove(
            self.coordinator.async_add_listener(self.async_write_ha_state)
        )


class HVACHeatingSetpointNumber(_HVACTemperatureSetpointNumber):
    """Number entity for heating setpoint."""

    _attr_name = "制热供水设定点"
    _attr_unique_id = "hvac_heating_setpoint"
    _attr_native_min_value = DEFAULT_HEATING_MIN_TEMP
    _attr_native_max_value = DEFAULT_HEATING_MAX_TEMP
    _data_key = "heating_setpoint"
    _setter_name = "set_heating_setpoint"
    _register_address = HEATING_SETPOINT_ADDRESS
    _default_min = DEFAULT_HEATING_MIN_TEMP
    _default_max = DEFAULT_HEATING_MAX_TEMP


class HVACCoolingSetpointNumber(_HVACTemperatureSetpointNumber):
    """Number entity for cooling setpoint."""

    _attr_name = "制冷供水设定点"
    _attr_unique_id = "hvac_cooling_setpoint"
    _attr_native_min_value = DEFAULT_COOLING_MIN_TEMP
    _attr_native_max_value = DEFAULT_COOLING_MAX_TEMP
    _data_key = "cooling_setpoint"
    _setter_name = "set_cooling_setpoint"
    _register_address = COOLING_SETPOINT_ADDRESS
    _default_min = DEFAULT_COOLING_MIN_TEMP
    _default_max = DEFAULT_COOLING_MAX_TEMP
