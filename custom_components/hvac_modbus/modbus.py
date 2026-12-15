"""Async Modbus TCP Client for HVAC integration."""

import asyncio
import logging
from time import monotonic
from typing import Any

from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ModbusException

from .guardrails import (
    TemperatureLimits,
    validate_temperature_register_write,
    validate_temperature_value,
)
from .registers import (
    REGISTERS, REGISTER_RANGES, OPTIONAL_RANGES, ROOMS,
    scale_value, unscale_value,
)

_LOGGER = logging.getLogger(__name__)


def _switch_state(value: int | None) -> bool | None:
    """Only interpret documented binary values."""
    return bool(value) if value in (0, 1) else None


class HVACModbusError(Exception):
    """Exception for HVAC Modbus errors."""
    pass


class HVACModbusClient:
    """Async Modbus TCP client for HVAC system."""

    def __init__(
        self,
        host: str,
        port: int = 502,
        slave_id: int = 1,
        timeout: float = 5.0,
        temperature_limits: TemperatureLimits | None = None,
    ):
        """Initialize the Modbus client."""
        self._host = host
        self._port = port
        self._slave_id = slave_id
        self._timeout = timeout
        self._temperature_limits = temperature_limits or TemperatureLimits()
        self._client: AsyncModbusTcpClient | None = None
        self._retry_after = {}
        self._lock = asyncio.Lock()
        self._connected = False

    @property
    def temperature_limits(self) -> TemperatureLimits:
        """Return active temperature guardrail limits."""
        return self._temperature_limits

    def set_temperature_limits(self, limits: TemperatureLimits) -> None:
        """Update active temperature guardrail limits."""
        self._temperature_limits = limits

    @property
    def host(self) -> str:
        """Return the host."""
        return self._host

    @property
    def port(self) -> int:
        """Return the port."""
        return self._port

    @property
    def is_connected(self) -> bool:
        """Return connection status."""
        return self._connected and self._client is not None and self._client.connected

    async def connect(self) -> bool:
        """Connect to the Modbus device."""
        try:
            self._client = AsyncModbusTcpClient(
                host=self._host,
                port=self._port,
                timeout=self._timeout,
            )
            self._connected = await self._client.connect()
            if self._connected:
                _LOGGER.info("Connected to Modbus device at %s:%s", self._host, self._port)
            else:
                _LOGGER.error("Failed to connect to Modbus device at %s:%s", self._host, self._port)
            return self._connected
        except Exception as err:
            _LOGGER.error("Error connecting to Modbus device: %s", err)
            self._connected = False
            return False

    async def disconnect(self) -> None:
        """Disconnect from the Modbus device."""
        if self._client:
            self._client.close()
            self._connected = False
            _LOGGER.info("Disconnected from Modbus device")

    async def _reconnect(self) -> bool:
        """Attempt to reconnect."""
        _LOGGER.info("Attempting to reconnect to Modbus device...")
        await self.disconnect()
        await asyncio.sleep(1)
        return await self.connect()

    async def read_registers(self, address: int, count: int) -> list[int] | None:
        """Read holding registers from the device."""
        optional = (address, count) in OPTIONAL_RANGES
        if not self.is_connected:
            if optional or not await self._reconnect():
                return None

        async with self._lock:
            try:
                result = await self._client.read_holding_registers(
                    address=address,
                    count=count,
                    device_id=self._slave_id,
                )
                if result.isError():
                    log = _LOGGER.debug if optional else _LOGGER.error
                    log("Modbus read error at address %s: %s", address, result)
                    return None
                return list(result.registers)
            except Exception as err:
                if optional:
                    # Let is_connected reflect the transport; an unsupported
                    # range alone does not invalidate a live connection.
                    _LOGGER.debug("Optional FC03 %s failed: %s", address, err)
                else:
                    _LOGGER.error("Modbus exception reading address %s: %s", address, err)
                    self._connected = False
                return None

    async def write_register(self, address: int, value: int) -> bool:
        """Write a single holding register."""
        if REGISTERS.get(address, {}).get("rw") != "RW":
            _LOGGER.error("Refusing write to read-only or unknown register %s", address)
            return False
        validate_temperature_register_write(
            address, value, self._temperature_limits, logger=_LOGGER
        )
        if not self.is_connected:
            if not await self._reconnect():
                return False

        async with self._lock:
            try:
                result = await self._client.write_register(
                    address=address,
                    value=value,
                    device_id=self._slave_id,
                )
                if result.isError():
                    _LOGGER.error("Modbus write error at address %s: %s", address, result)
                    return False
                _LOGGER.debug("Successfully wrote value %s to address %s", value, address)
                return True
            except ModbusException as err:
                _LOGGER.error("Modbus exception writing address %s: %s", address, err)
                self._connected = False
                return False
            except Exception as err:
                _LOGGER.error("Unexpected error writing address %s: %s", address, err)
                self._connected = False
                return False

    async def read_all_data(self) -> dict[str, Any]:
        """Read all register data and return structured data."""
        raw_data: dict[int, int] = {}
        
        # Read all register ranges
        for start_address, count in REGISTER_RANGES:
            registers = await self.read_registers(start_address, count)
            if registers is None or len(registers) != count:
                _LOGGER.warning(
                    "FC03 %s-%s unavailable (expected %s registers, received %s)",
                    start_address, start_address + count - 1, count, len(registers or []),
                )
                continue
            for i, value in enumerate(registers):
                raw_data[start_address + i] = value

        # A legacy controller may reject or ignore optional FC03 requests.
        # Do not reconnect for probes.
        deadline = monotonic() + 2
        for start, count in OPTIONAL_RANGES:
            remaining = deadline - monotonic()
            if not self.is_connected or remaining <= 0:
                break
            if monotonic() < self._retry_after.get(start, 0):
                continue
            try:
                words = await asyncio.wait_for(self.read_registers(start, count), remaining)
            except Exception as err:
                _LOGGER.debug("Optional FC03 %s failed: %s", start, err)
                words = None
            if words is None or len(words) != count:
                self._retry_after[start] = monotonic() + 900
                continue
            raw_data.update(enumerate(words, start))
        return self._parse_data(raw_data)

    def _parse_data(self, raw_data: dict[int, int]) -> dict[str, Any]:
        """Parse raw register data into structured format."""
        result = {
            "connected": self.is_connected,
            "rooms": [],
            "system": {},
            "environment": {},
            "york": {},
            "fresh_air": {},
            "registers": {},
        }

        # Parse room data
        for room_id, room_config in ROOMS.items():
            room_data = {
                "id": room_id,
                "name": room_config["name"],
                "temp": self._get_scaled_value(raw_data, room_config["temp"]),
                "humidity": self._get_scaled_value(raw_data, room_config["humidity"]),
                "dew_point": self._get_scaled_value(raw_data, room_config["dew_point"]),
                "setpoint": self._get_scaled_value(raw_data, room_config["setpoint"]),
                "radiant": _switch_state(raw_data.get(room_config["radiant"])),
                "design_temp": self._get_scaled_value(raw_data, room_config.get("design_temp")) if "design_temp" in room_config else None,
            }
            result["rooms"].append(room_data)

        # Parse system data
        result["system"] = {
            "power": _switch_state(raw_data.get(1033)),
            "home_mode": _switch_state(raw_data.get(1034)),
            "run_mode": raw_data.get(1041),
            "fan_speed": raw_data.get(1047),
            # 新增系统阈值
            "heating_supply_temp_limit": self._get_scaled_value(raw_data, 1035),
            "cooling_supply_temp_set": self._get_scaled_value(raw_data, 1036),
            "humidity_stop_limit": raw_data.get(1037),
            "register_1048": raw_data.get(1048),
        }

        # Parse environment data
        result["environment"] = {
            "indoor_pm25": self._get_scaled_value(raw_data, 1024),
            "indoor_co2": self._get_scaled_value(raw_data, 1026),
            "outdoor_temp": self._get_scaled_value(raw_data, 1027),
            "outdoor_humidity": self._get_scaled_value(raw_data, 1028),
        }

        # Parse york data
        result["york"] = {
            "heating_setpoint": self._get_scaled_value(raw_data, 1062),
            "cooling_setpoint": self._get_scaled_value(raw_data, 1066),
        }

        # Parse fresh air data
        result["fresh_air"] = {
            "humidifier": _switch_state(raw_data.get(1168)),
        }

        # Parse kitchen data
        result["kitchen"] = {
            "radiant": _switch_state(raw_data.get(1133)),
        }

        # Build grouped registers for compatibility
        for address, value in raw_data.items():
            if address in REGISTERS and value is not None:
                reg_info = REGISTERS[address]
                group = reg_info.get("group", "unknown")
                if group not in result["registers"]:
                    result["registers"][group] = {}
                result["registers"][group][address] = {
                    "address": address,
                    "name": reg_info["name"],
                    "value": scale_value(value, address),
                    "raw": value,
                    "unit": reg_info.get("unit", ""),
                    "desc": reg_info.get("desc", ""),
                }

        return result

    def _get_scaled_value(self, raw_data: dict[int, int], address: int) -> float | None:
        """Get scaled value from raw data."""
        if raw_data.get(address) is not None:
            return scale_value(raw_data[address], address)
        return None

    async def set_room_setpoint(self, room_id: str, temperature: float) -> bool:
        """Set room temperature setpoint."""
        if room_id not in ROOMS:
            _LOGGER.error("Invalid room_id: %s", room_id)
            return False

        address = ROOMS[room_id]["setpoint"]
        validated = validate_temperature_value(
            temperature,
            self._temperature_limits.room,
            target=f"room_setpoint:{room_id} (register {address})",
            logger=_LOGGER,
        )
        raw_value = unscale_value(validated, address)
        return await self.write_register(address, raw_value)

    async def set_system_power(self, power: bool) -> bool:
        """Set system power."""
        return await self.write_register(1033, 1 if power else 0)

    async def set_home_mode(self, home_mode: bool) -> bool:
        """Set home mode."""
        return await self.write_register(1034, 1 if home_mode else 0)

    async def set_run_mode(self, mode: int) -> bool:
        """Set run mode (1=cooling, 2=heating, 3=ventilation, 4=dehumidification)."""
        if mode not in [1, 2, 3, 4]:
            _LOGGER.error("Invalid run mode: %s", mode)
            return False
        return await self.write_register(1041, mode)

    async def set_fan_speed(self, speed: int) -> bool:
        """Set fan speed (0-100%)."""
        if not 0 <= speed <= 100:
            _LOGGER.error("Invalid fan speed: %s", speed)
            return False
        return await self.write_register(1047, speed)

    async def set_kitchen_radiant(self, on: bool) -> bool:
        """Set kitchen radiant."""
        return await self.write_register(1133, 1 if on else 0)

    async def set_humidifier(self, on: bool) -> bool:
        """Set humidifier."""
        return await self.write_register(1168, 1 if on else 0)

    async def set_heating_setpoint(self, temperature: float) -> bool:
        """Set heating supply water setpoint."""
        validated = validate_temperature_value(
            temperature,
            self._temperature_limits.heating,
            target="heating_setpoint (register 1062)",
            logger=_LOGGER,
        )
        raw_value = unscale_value(validated, 1062)
        return await self.write_register(1062, raw_value)

    async def set_cooling_setpoint(self, temperature: float) -> bool:
        """Set cooling supply water setpoint."""
        validated = validate_temperature_value(
            temperature,
            self._temperature_limits.cooling,
            target="cooling_setpoint (register 1066)",
            logger=_LOGGER,
        )
        raw_value = unscale_value(validated, 1066)
        return await self.write_register(1066, raw_value)

    async def set_room_radiant(self, room_id: str, on: bool) -> bool:
        """Set room radiant switch."""
        if room_id not in ROOMS:
            _LOGGER.error("Invalid room_id: %s", room_id)
            return False
        room_config = ROOMS[room_id]
        if "radiant" not in room_config:
            _LOGGER.error("Room %s does not have radiant control", room_id)
            return False
        address = room_config["radiant"]
        return await self.write_register(address, 1 if on else 0)

    async def test_connection(self) -> bool:
        """Test connection to the Modbus device."""
        if not await self.connect():
            return False
        # Try reading a register to verify communication
        registers = await self.read_registers(1024, 1)
        return registers is not None
