"""Exercise the integration offline with only the standard library."""

import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch


class CoordinatorStub:
    last_update_success = True

    def __class_getitem__(cls, item):
        return cls


def stub(name, **attributes):
    module = ModuleType(name)
    vars(module).update(attributes)
    return module


# Scope replacements to imports so other tests can use their own dependencies.
with patch.dict(sys.modules):
    for name in (
        "homeassistant", "homeassistant.components", "homeassistant.helpers",
        "homeassistant.config_entries", "homeassistant.core", "homeassistant.const",
        "homeassistant.helpers.typing", "homeassistant.helpers.entity_platform",
        "homeassistant.components.climate.const", "pymodbus", "pymodbus.client",
    ):
        sys.modules[name] = MagicMock()
    for platform in ("climate", "sensor", "switch", "number", "select"):
        module = MagicMock()
        setattr(module, platform.title() + "Entity", type("Entity", (), {}))
        sys.modules["homeassistant.components." + platform] = module
    sys.modules["homeassistant.components.climate"].ClimateEntity.native_temperature_unit = "°C"
    sys.modules["homeassistant.helpers.update_coordinator"] = stub(
        "update_coordinator", DataUpdateCoordinator=CoordinatorStub, UpdateFailed=Exception
    )
    sys.modules["pymodbus.exceptions"] = stub("exceptions", ModbusException=Exception)
    from custom_components.hvac_modbus import (
        climate, coordinator, modbus, number, registers, select, sensor, switch,
    )


class IntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = modbus.HVACModbusClient("offline.invalid")
        self.co = coordinator.HVACDataCoordinator.__new__(coordinator.HVACDataCoordinator)
        self.co.modbus = self.client
        self.co.async_request_refresh = AsyncMock()
        self.co.data = self.client._parse_data({})
        entry = SimpleNamespace(entry_id="test")
        hass = SimpleNamespace(data={"hvac_modbus": {"test": {
            "modbus": self.client, "coordinator": self.co,
        }}})
        entities = []
        for platform in (climate, number, select, sensor, switch):
            await platform.async_setup_entry(hass, entry, entities.extend)
        self.entities = {e._attr_unique_id: e for e in entities}
        self.assertEqual(len(entities), len(self.entities))

    def test_signed(self):
        scale = registers.scale_value
        self.assertEqual(scale(65504, 1162), -3.2)
        self.assertEqual(scale(0x7FFF, 1040), 32767)
        self.assertEqual(scale(0x8000, 1040), -32768)
        self.assertEqual(scale(65536 - 2732, 1040), -2732)
        self.assertEqual(scale(65411, 1027), -12.5)
        self.assertEqual(scale(215, 1027), 21.5)
        self.assertEqual(scale(0xFFFF, 1049), 65535)
        for address, info in registers.REGISTERS.items():
            if info["unit"] in ("°C", "A"):
                self.assertEqual(scale(65535, address), -info["scaling"], address)

    async def test_read_only(self):
        self.assertEqual(registers.REGISTERS[1048]["rw"], "RO")
        self.assertFalse(hasattr(self.client, "set_humidity_start_point"))
        self.assertFalse(hasattr(number, "HVACHumidityStartPointNumber"))
        self.assertNotIn("hvac_humidity_start_point", self.entities)
        self.assertFalse(self.entities["hvac_register_1048"]._attr_entity_registry_enabled_default)
        self.assertFalse(any("_panel_" in key for key in self.entities))
        self.client._reconnect = AsyncMock()
        with self.assertLogs(modbus.__name__, "ERROR"):
            self.assertFalse(await self.client.write_register(1048, 30))
        self.client._reconnect.assert_not_awaited()

    async def test_failed_blocks_and_recovery(self):
        failed = {1024}

        async def read(start, count):
            if start in failed:
                return None
            return [int(start + i == 1041) for i in range(count)]

        self.client.read_registers = read
        with self.assertLogs(modbus.__name__, "WARNING") as logs:
            self.co.data = await self.client.read_all_data()
        self.assertIn("FC03 1024-1053", logs.output[0])
        for key in ("power", "home_mode", "run_mode", "fan_speed"):
            self.assertIsNone(self.co.data["system"][key])
        for key in ("system_power", "home_mode", "run_mode", "fan_speed",
                    "env_outdoor_temp", "living_room_climate"):
            self.assertFalse(self.entities["hvac_" + key].available, key)
        self.assertIsNone(self.entities["hvac_living_room_climate"].hvac_mode)
        self.assertIsNone(self.entities["hvac_system_power"].is_on)
        self.assertTrue(self.entities["hvac_living_room_temp"].available)
        failed.update((1085, 1133, 1161))
        with self.assertLogs(modbus.__name__, "WARNING"):
            self.co.data = await self.client.read_all_data()
        self.assertIsNone(self.co.data["rooms"][0]["radiant"])
        self.assertIsNone(self.co.data["fresh_air"]["humidifier"])
        self.assertIsNone(self.co.data["kitchen"]["radiant"])
        for key, entity in self.entities.items():
            self.assertEqual(entity.available, key in {
                "hvac_heating_setpoint", "hvac_cooling_setpoint", "hvac_connection_status",
            }, key)
        failed.clear()
        self.co.data = await self.client.read_all_data()
        for key, entity in self.entities.items():
            self.assertTrue(entity.available, key)
        self.assertIs(self.entities["hvac_system_power"].is_on, False)

    async def test_fc03_timeout(self):
        wire = self.client._client = MagicMock(connected=True)
        self.client._connected = True
        wire.read_holding_registers = AsyncMock(side_effect=TimeoutError("no reply"))
        self.client._reconnect = AsyncMock(return_value=False)
        with self.assertLogs(modbus.__name__, "WARNING") as logs:
            self.co.data = await self.client.read_all_data()
        self.assertTrue(any("no reply" in line for line in logs.output))
        self.assertEqual(sum("FC03" in line for line in logs.output), 5)
        for key, entity in self.entities.items():
            if key != "hvac_connection_status":
                self.assertFalse(entity.available, key)

    async def test_short_response_and_missing_fields(self):
        self.client.read_registers = AsyncMock(return_value=[1])
        with self.assertLogs(modbus.__name__, "WARNING"):
            self.co.data = await self.client.read_all_data()
        self.assertFalse(self.entities["hvac_heating_setpoint"].available)
        self.assertIsNone(self.co.data["environment"]["indoor_pm25"])
        for address in (1033, 1034, 1041, 1085, 1094):
            raw = dict.fromkeys((1033, 1034, 1041, 1085, 1094), 1)
            del raw[address]
            self.co.data = self.client._parse_data(raw)
            self.assertFalse(self.entities["hvac_living_room_climate"].available, address)

    def test_diagnostics(self):
        raw = {1029: 214, 1030: 360, 1031: 4, 1048: 33, 1049: 0xA504,
               1161: 420, 1162: 65504, 1163: 65532, 1164: 275, 1165: 225}
        self.co.data = self.client._parse_data(raw)
        for address, key, expected in (
            (1029, "york_supply_temp", 21.4), (1030, "york_return_temp", 36),
            (1031, "york_run_mode_feedback", "未知(4)"), (1048, "register_1048", 33),
            (1049, "fresh_air_status_code1", "0xA504"),
            (1161, "fresh_air_compressor_freq", 420), (1162, "fresh_air_total_current", -3.2),
            (1163, "fresh_air_compressor_current", -0.4), (1164, "fresh_air_supply_temp", 27.5),
            (1165, "fresh_air_return_temp", 22.5),
        ):
            entity = self.entities["hvac_" + key]
            attrs = entity.extra_state_attributes
            self.assertEqual(attrs["register_address"], address)
            self.assertEqual(attrs["raw_value"], raw[address])
            if isinstance(expected, str):
                self.assertEqual(entity.native_value, expected)
            else:
                self.assertAlmostEqual(entity.native_value, expected)
            if address in (1029, 1030):
                self.assertEqual(entity._attr_name, registers.REGISTERS[address]["name"])
        attrs = self.entities["hvac_fresh_air_status_code1"].extra_state_attributes
        self.assertEqual(attrs["binary"], "0b1010010100000100")
        self.assertEqual(len(attrs["bits"]), 16)
        self.assertEqual(sum(attrs["bits"][f"bit_{i}"] << i for i in range(16)), 0xA504)

    async def test_controls(self):
        wire = self.client._client = MagicMock(connected=True)
        self.client._connected = True
        wire.write_register = AsyncMock(return_value=SimpleNamespace(isError=lambda: False))

        def check(address, value):
            wire.write_register.assert_awaited_once_with(address=address, value=value, device_id=1)
            wire.write_register.reset_mock()

        for key, address in (
            ("system_power", 1033), ("home_mode", 1034), ("kitchen_radiant", 1133),
            ("humidifier", 1168), ("living_room_radiant", 1093), ("master_bedroom_radiant", 1103),
            ("second_bedroom_radiant", 1114), ("study_room_radiant", 1116),
        ):
            entity = self.entities["hvac_" + key]
            for value, action in [(1, entity.async_turn_on), (0, entity.async_turn_off)]:
                await action()
                check(address, value)
                self.co.data = self.client._parse_data({address: value})
                self.assertIs(entity.is_on, bool(value))
        for room, address in zip(registers.ROOMS, (1094, 1104, 1113, 1115)):
            entity = self.entities[f"hvac_{room}_climate"]
            await entity.async_set_temperature(temperature=22.5)
            check(address, 45)
            self.co.data = self.client._parse_data({address: 45})
            self.assertEqual(entity.native_target_temperature, 22.5)
        for key, address, value, encoded in (
            ("fan_speed", 1047, 50, 50), ("heating_setpoint", 1062, 36.5, 365),
            ("cooling_setpoint", 1066, 20, 200),
        ):
            entity = self.entities["hvac_" + key]
            await entity.async_set_native_value(value)
            check(address, encoded)
            self.co.data = self.client._parse_data({address: encoded})
            self.assertEqual(entity.native_value, value)
        for value, label in enumerate(("制冷", "制热", "通风", "除湿"), 1):
            entity = self.entities["hvac_run_mode"]
            await entity.async_select_option(label)
            check(1041, value)
            self.co.data = self.client._parse_data({1041: value})
            self.assertEqual(entity.current_option, label)
