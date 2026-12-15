"""Climate platform for HVAC Modbus integration."""

import logging
from typing import Any

from homeassistant.components.climate import ClimateEntity, ClimateEntityFeature
from homeassistant.components.climate.const import HVACMode, PRESET_HOME, PRESET_AWAY
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

try:
    from homeassistant.const import ATTR_TEMPERATURE as _HA_ATTR_TEMPERATURE
except ImportError:
    ATTR_TEMPERATURE = "temperature"
else:
    ATTR_TEMPERATURE = (
        _HA_ATTR_TEMPERATURE
        if isinstance(_HA_ATTR_TEMPERATURE, str)
        else "temperature"
    )

from .const import (
    DEFAULT_ROOM_MAX_TEMP,
    DEFAULT_ROOM_MIN_TEMP,
    DOMAIN,
    ROOM_IDS,
    TEMPERATURE_STEP,
)
from .registers import ROOMS, display_name
from .coordinator import HVACDataCoordinator
from .guardrails import (
    TemperatureBounds,
    get_entity_validation_error_type,
    resolve_temperature_limits,
    validate_temperature_value,
)

_VALIDATION_ERROR = get_entity_validation_error_type()

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up HVAC climate platform."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator = data["coordinator"]
    modbus = data["modbus"]
    options = getattr(entry, "options", None)
    limits = resolve_temperature_limits(options)
    if hasattr(modbus, "set_temperature_limits"):
        modbus.set_temperature_limits(limits)

    entities = []
    for room_id in ROOM_IDS:
        entities.append(
            HVACRoomClimate(
                coordinator,
                modbus,
                room_id,
                display_name(options or {}, room_id),
                limits.room,
            )
        )

    async_add_entities(entities)


class HVACRoomClimate(ClimateEntity):
    """Climate entity for a room."""

    _attr_has_entity_name = True
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = TEMPERATURE_STEP
    _attr_min_temp = DEFAULT_ROOM_MIN_TEMP
    _attr_max_temp = DEFAULT_ROOM_MAX_TEMP
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT, HVACMode.COOL]
    _attr_preset_modes = [PRESET_HOME, PRESET_AWAY]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.PRESET_MODE
    )

    def __init__(
        self,
        coordinator: HVACDataCoordinator,
        modbus,
        room_id: str,
        name: str,
        bounds: TemperatureBounds | None = None,
    ) -> None:
        """Initialize the climate entity."""
        self.coordinator = coordinator
        self._modbus = modbus
        self._room_id = room_id
        self._bounds = bounds or TemperatureBounds(
            DEFAULT_ROOM_MIN_TEMP, DEFAULT_ROOM_MAX_TEMP
        )
        self._attr_min_temp = self._bounds.min_temp
        self._attr_max_temp = self._bounds.max_temp
        self._attr_unique_id = f"hvac_{room_id}_climate"
        self._attr_translation_key = f"hvac_{room_id}"
        self._attr_name = f"{name} 恒温器"

    @property
    def room_data(self) -> dict[str, Any] | None:
        """Get room data from coordinator."""
        return self.coordinator.get_room_data(self._room_id)

    @property
    def native_current_temperature(self) -> float | None:
        """Return current temperature."""
        if self.room_data:
            return self.room_data.get("temp")
        return None

    @property
    def native_target_temperature(self) -> float | None:
        """Return target temperature."""
        if self.room_data:
            return self.room_data.get("setpoint")
        return None

    # Older Core releases read the legacy names directly.
    if not hasattr(ClimateEntity, "native_temperature_unit"):
        _attr_temperature_unit = _attr_native_temperature_unit
        current_temperature = native_current_temperature
        target_temperature = native_target_temperature

    @property
    def hvac_mode(self) -> HVACMode | None:
        """Return the mode only when system registers are present."""
        system = self.coordinator.get_system_data()
        power = system.get("power")
        mode = system.get("run_mode")
        if power is None or mode not in (1, 2, 3, 4):
            return None
        if not power:
            return HVACMode.OFF
        return {1: HVACMode.COOL, 2: HVACMode.HEAT}.get(mode, HVACMode.OFF)

    @property
    def preset_mode(self) -> str | None:
        """Return preset mode."""
        home_mode = self.coordinator.get_system_data().get("home_mode")
        if home_mode is None:
            return None
        return PRESET_HOME if home_mode else PRESET_AWAY

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature."""
        if ATTR_TEMPERATURE not in kwargs:
            return

        temperature = kwargs[ATTR_TEMPERATURE]

        address = ROOMS[self._room_id]["setpoint"]
        try:
            validated = validate_temperature_value(
                temperature,
                self._bounds,
                target=f"{self._attr_unique_id} (register {address})",
                logger=_LOGGER,
            )
            await self._modbus.set_room_setpoint(self._room_id, validated)
        except ValueError as err:
            raise _VALIDATION_ERROR(str(err)) from err
        await self.coordinator.async_request_refresh()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set hvac mode."""
        if hvac_mode == HVACMode.OFF:
            await self._modbus.set_system_power(False)
        else:
            # Turn on power first
            await self._modbus.set_system_power(True)
            # Map HVAC mode to run mode
            run_mode_map = {
                HVACMode.COOL: 1,
                HVACMode.HEAT: 2,
            }
            run_mode = run_mode_map.get(hvac_mode, 1)
            await self._modbus.set_run_mode(run_mode)
        
        await self.coordinator.async_request_refresh()

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set preset mode."""
        home_mode = preset_mode == PRESET_HOME
        await self._modbus.set_home_mode(home_mode)
        await self.coordinator.async_request_refresh()

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return (
            self.coordinator.last_update_success
            and self.hvac_mode is not None
            and self.preset_mode is not None
            and self.native_current_temperature is not None
            and self.native_target_temperature is not None
        )

    async def async_added_to_hass(self) -> None:
        """When entity is added to hass."""
        self.async_on_remove(
            self.coordinator.async_add_listener(self.async_write_ha_state)
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        attrs = {}
        if self.room_data:
            # Add humidity
            humidity = self.room_data.get("humidity")
            if humidity is not None:
                attrs["humidity"] = humidity
            
            # Add dew point
            dew_point = self.room_data.get("dew_point")
            if dew_point is not None:
                attrs["dew_point"] = dew_point
            
            # Add room ID
            attrs["room_id"] = self._room_id
        
        return attrs
