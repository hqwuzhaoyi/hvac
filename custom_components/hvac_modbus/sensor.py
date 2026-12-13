"""Sensor platform for HVAC Modbus integration."""

import logging
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfTemperature, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, ROOM_IDS, ROOM_NAMES
from .coordinator import HVACDataCoordinator
from .registers import DIAGNOSTICS, REGISTERS, ROOMS

try:
    from homeassistant.const import UnitOfDensity, UnitOfRatio
except ImportError:  # Core before the unit enums
    from homeassistant.const import (
        CONCENTRATION_MICROGRAMS_PER_CUBIC_METER as PM25_UNIT,
        CONCENTRATION_PARTS_PER_MILLION as CO2_UNIT,
    )
else:
    PM25_UNIT = UnitOfDensity.MICROGRAMS_PER_CUBIC_METER
    CO2_UNIT = UnitOfRatio.PARTS_PER_MILLION

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up HVAC sensor platform."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator = data["coordinator"]
    
    entities = []
    
    # Environment sensors
    entities.extend([
        HVACEnvironmentSensor(coordinator, "indoor_pm25", "室内 PM2.5", SensorDeviceClass.PM25, PM25_UNIT),
        HVACEnvironmentSensor(coordinator, "indoor_co2", "室内 CO2", SensorDeviceClass.CO2, CO2_UNIT),
        HVACEnvironmentSensor(coordinator, "outdoor_temp", "室外温度", SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS),
        HVACEnvironmentSensor(coordinator, "outdoor_humidity", "室外湿度", SensorDeviceClass.HUMIDITY, PERCENTAGE),
    ])
    
    # System threshold sensors (新增)
    entities.extend([
        HVACSystemSensor(coordinator, "heating_supply_temp_limit", "制热送风温度下限", SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS),
        HVACSystemSensor(coordinator, "cooling_supply_temp_set", "制冷送风温度设定", SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS),
        HVACSystemSensor(coordinator, "humidity_stop_limit", "加湿停止上限", SensorDeviceClass.HUMIDITY, PERCENTAGE),
    ])
    
    # Room sensors (扩展)
    for room_id in ROOM_IDS:
        room_name = ROOM_NAMES.get(room_id, room_id)
        entities.extend([
            HVACRoomSensor(coordinator, room_id, "temp", f"{room_name}温度", SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS),
            HVACRoomSensor(coordinator, room_id, "humidity", f"{room_name}湿度", SensorDeviceClass.HUMIDITY, PERCENTAGE),
            HVACRoomSensor(coordinator, room_id, "dew_point", f"{room_name}露点", SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS),
            # 新增房间传感器
            HVACRoomSensor(coordinator, room_id, "design_temp", f"{room_name}设计基准温", SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS),
        ])
    
    entities.extend(HVACDiagnosticSensor(coordinator, addr) for addr in DIAGNOSTICS)
    for room in ROOMS.values():
        group = room["temp"]
        for key, label in (("temp", "实温"), ("setpoint", "目标温度")):
            entities.append(HVACDiagnosticSensor(
                coordinator, room[key], f"{group} 组{label}"
            ))

    # Connection status sensor
    entities.append(HVACConnectionSensor(coordinator))
    
    async_add_entities(entities)


class HVACRoomSensor(SensorEntity):
    """Sensor entity for room data."""

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: HVACDataCoordinator,
        room_id: str,
        data_key: str,
        name: str,
        device_class: SensorDeviceClass | None,
        unit: str | None,
    ) -> None:
        """Initialize the sensor."""
        self.coordinator = coordinator
        self._room_id = room_id
        self._data_key = data_key
        self._attr_unique_id = f"hvac_{room_id}_{data_key}"
        self._attr_name = name
        self._attr_device_class = device_class
        self._attr_native_unit_of_measurement = unit

    @property
    def native_value(self) -> float | None:
        """Return the native value."""
        room_data = self.coordinator.get_room_data(self._room_id)
        if room_data:
            return room_data.get(self._data_key)
        return None

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self.coordinator.last_update_success and self.native_value is not None

    async def async_added_to_hass(self) -> None:
        """When entity is added to hass."""
        self.async_on_remove(
            self.coordinator.async_add_listener(self.async_write_ha_state)
        )


class HVACEnvironmentSensor(SensorEntity):
    """Sensor entity for environment data."""

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: HVACDataCoordinator,
        data_key: str,
        name: str,
        device_class: SensorDeviceClass | None,
        unit: str | None,
    ) -> None:
        """Initialize the sensor."""
        self.coordinator = coordinator
        self._data_key = data_key
        self._attr_unique_id = f"hvac_env_{data_key}"
        self._attr_name = name
        self._attr_device_class = device_class
        self._attr_native_unit_of_measurement = unit

    @property
    def native_value(self) -> float | None:
        """Return the native value."""
        env_data = self.coordinator.get_environment_data()
        return env_data.get(self._data_key)

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self.coordinator.last_update_success and self.native_value is not None

    async def async_added_to_hass(self) -> None:
        """When entity is added to hass."""
        self.async_on_remove(
            self.coordinator.async_add_listener(self.async_write_ha_state)
        )


class HVACSystemSensor(SensorEntity):
    """Sensor entity for system threshold data."""

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: HVACDataCoordinator,
        data_key: str,
        name: str,
        device_class: SensorDeviceClass | None,
        unit: str | None,
    ) -> None:
        """Initialize the sensor."""
        self.coordinator = coordinator
        self._data_key = data_key
        self._attr_unique_id = f"hvac_{data_key}"
        self._attr_name = name
        self._attr_device_class = device_class
        self._attr_native_unit_of_measurement = unit

    @property
    def native_value(self) -> float | None:
        """Return the native value."""
        system_data = self.coordinator.get_system_data()
        return system_data.get(self._data_key)

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self.coordinator.last_update_success and self.native_value is not None

    async def async_added_to_hass(self) -> None:
        """When entity is added to hass."""
        self.async_on_remove(
            self.coordinator.async_add_listener(self.async_write_ha_state)
        )


class HVACDiagnosticSensor(SensorEntity):
    """Expose existing register samples without any control or additional I/O."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_should_poll = False

    def __init__(self, coordinator: HVACDataCoordinator, address: int, label: str | None = None):
        self.coordinator = coordinator
        self._address = address
        info = REGISTERS[address]
        self._attr_unique_id = {
            1048: "hvac_register_1048",
            1049: "hvac_fresh_air_status_code1",
        }.get(address, f"hvac_diag_{address}")
        self._attr_name = f"{label or info['name']} ({address})"
        unit = info["unit"]
        self._attr_native_unit_of_measurement = unit or None
        self._attr_device_class = {
            "°C": SensorDeviceClass.TEMPERATURE,
            "%": SensorDeviceClass.HUMIDITY,
        }.get(unit)
        # Avoid recording codes and unverified candidates as measurements.
        self._attr_state_class = (
            SensorStateClass.MEASUREMENT if unit and address != 1161 else None
        )

    @property
    def native_value(self) -> float | str | None:
        register = self.coordinator.get_register_data(self._address)
        if register is None:
            return None
        if self._address == 1049:
            return f"0x{register['raw']:04X}"
        return register["value"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        register = self.coordinator.get_register_data(self._address)
        raw = register["raw"] if register else None
        attrs = {
            "register_address": self._address,
            "raw_value": raw,
            "verification": DIAGNOSTICS[self._address]["desc"]
            if self._address in DIAGNOSTICS else "按地址组显示，房间名称需现场核对",
        }
        if raw is not None and self._address == 1049:
            attrs["bits"] = {f"bit_{i}": (raw >> i) & 1 for i in range(16)}
            attrs["decimal"] = raw
            attrs["hex"] = f"0x{raw:04X}"
            attrs["binary"] = f"0b{raw:016b}"
            attrs["window_bit13"] = (raw >> 13) & 1
        if raw is not None and self._address == 1050:
            attrs["zero_1048_indicator_bit0"] = raw & 1
        return attrs

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success and self.native_value is not None

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            self.coordinator.async_add_listener(self.async_write_ha_state)
        )


class HVACConnectionSensor(SensorEntity):
    """Sensor for connection status."""

    _attr_has_entity_name = True
    _attr_name = "HVAC 连接状态"
    _attr_unique_id = "hvac_connection_status"
    _attr_icon = "mdi:connection"

    def __init__(self, coordinator: HVACDataCoordinator) -> None:
        """Initialize the sensor."""
        self.coordinator = coordinator

    @property
    def native_value(self) -> str:
        """Return the connection status."""
        return "connected" if self.coordinator.connected else "disconnected"

    @property
    def available(self) -> bool:
        """Always available."""
        return True

    async def async_added_to_hass(self) -> None:
        """When entity is added to hass."""
        self.async_on_remove(
            self.coordinator.async_add_listener(self.async_write_ha_state)
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        return {
            "host": self.coordinator.modbus.host,
            "port": self.coordinator.modbus.port,
        }
