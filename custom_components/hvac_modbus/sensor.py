"""Sensor platform for HVAC Modbus integration."""

import logging
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfTemperature, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, HARD_ROOM_MAX_TEMP, HARD_ROOM_MIN_TEMP, ROOM_IDS
from .coordinator import HVACDataCoordinator
from .registers import DIAGNOSTICS, REGISTERS, ROOMS, SETPOINT_MIRRORS, VERIFIED, display_name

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


def _enable_verified(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Upgrade only integration-disabled defaults owned by this config entry."""
    if entry.pref_disable_new_entities:
        return
    registry = er.async_get(hass)
    for address in VERIFIED:
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"hvac_diag_{address}")
        if not entity_id:
            continue
        current = registry.async_get(entity_id)
        if (current.config_entry_id == entry.entry_id
                and current.disabled_by == er.RegistryEntryDisabler.INTEGRATION):
            registry.async_update_entity(entity_id, disabled_by=None)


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
        room_name = display_name(entry.options, room_id)
        entities.extend([
            HVACRoomSensor(coordinator, room_id, "temp", f"{room_name}温度", SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS),
            HVACRoomSensor(coordinator, room_id, "humidity", f"{room_name}湿度", SensorDeviceClass.HUMIDITY, PERCENTAGE),
            HVACRoomSensor(coordinator, room_id, "dew_point", f"{room_name}露点", SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS),
            # 新增房间传感器
            HVACRoomSensor(coordinator, room_id, "design_temp", f"{room_name}设计基准温", SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS),
        ])
    
    _enable_verified(hass, entry)
    labels = {}
    for room_id, room in ROOMS.items():
        group = room["temp"]
        prefix = f"{group} 组"
        if (name := display_name(entry.options, room_id)) != room["name"]:
            prefix += name
        for key, label in (("temp", "实温"), ("setpoint", "目标温度")):
            entities.append(HVACDiagnosticSensor(coordinator, room[key], prefix + label))
        labels[room["demand_candidate"]] = prefix + "需求候选"
        entities.extend([
            ObservationSensor(coordinator, f"delta_{group}", prefix + "目标减实温", "°C"),
            ObservationSensor(coordinator, f"warming_{group}", prefix + "两小时回温提示"),
        ])

    for addr in DIAGNOSTICS:
        entities.append(HVACDiagnosticSensor(coordinator, addr, labels.get(addr)))
    entities.extend([
        ObservationSensor(coordinator, "pressure", "冷媒压差（高侧减低侧）", "bar"),
        ObservationSensor(coordinator, "seconds", "1048 本次加载非零时长", "s"),
        ObservationSensor(coordinator, "starts", "1048 本次加载非零启动次数", "次"),
    ])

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
    _attr_should_poll = False

    def __init__(self, coordinator: HVACDataCoordinator, address: int, label: str | None = None):
        self.coordinator = coordinator
        self._address = address
        self._attr_entity_registry_enabled_default = address in VERIFIED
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
            SensorStateClass.MEASUREMENT if unit and address in VERIFIED else None
        )

    @property
    def suggested_object_id(self) -> str | None:
        """Keep the AFDD object ID on new installations as well as upgrades."""
        if self._address == 1152:
            return "ping_jun_shi_du_hou_xuan_1152"
        return super().suggested_object_id

    @property
    def native_value(self) -> float | str | None:
        register = self.coordinator.get_register_data(self._address)
        if register is None:
            return None
        if self._address == 1152 and not 0 <= register["raw"] <= 1000:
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
        if self._address in SETPOINT_MIRRORS:
            address = SETPOINT_MIRRORS[self._address]
            mirror = self.coordinator.get_register_data(address)
            attrs.update(mirror_address=address, mirror_temperature_c=None, mirror_matches=None)
            # Limit comparisons only. Preserve the original target even outside write limits.
            if (self.available and mirror is not None
                    and HARD_ROOM_MIN_TEMP <= register["value"] <= HARD_ROOM_MAX_TEMP
                    and HARD_ROOM_MIN_TEMP <= mirror["value"] <= HARD_ROOM_MAX_TEMP):
                attrs.update(mirror_temperature_c=mirror["value"], mirror_matches=raw == mirror["raw"])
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


class ObservationSensor(SensorEntity):
    """Expose a computed value from one coordinator snapshot."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False
    _attr_entity_registry_enabled_default = True

    def __init__(self, coordinator, key: str, name: str, unit: str | None = None):
        self.coordinator = coordinator
        self._key = key
        self._attr_unique_id = f"hvac_observation_{key}"
        self._attr_name = name
        self._attr_native_unit_of_measurement = unit
        if key.startswith("delta_") or key == "pressure":
            self._attr_state_class = SensorStateClass.MEASUREMENT
        if key.startswith("warming_"):
            self._attr_extra_state_attributes = {"verification": "条件性趋势提示，不能判定故障"}
        elif key in ("seconds", "starts"):
            self._attr_extra_state_attributes = {"verification": "仅统计原字，不能确认设备启停"}

    @property
    def native_value(self):
        return (self.coordinator.data or {}).get("observations", {}).get(self._key)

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
