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
        samples = {
            1029: (214, 21.4, "°C"), 1030: (360, 36, "%"), 1031: (4, 4, None),
            1045: (578, 5.78, "g/kg"), 1046: (631, 6.31, "g/kg"),
            1048: (33, 33, None), 1049: (0xA504, "0xA504", None),
            1050: (2, 2, None), 1051: (65535, 65535, None), 1052: (0, 0, None),
            1161: (420, 42, "°C"), 1162: (65504, -3.2, "°C"),
            1163: (65, 6.5, "bar(g)"), 1164: (275, 27.5, "°C"),
            1165: (225, 22.5, "bar(g)"),
        }
        self.co.data = self.client._parse_data({a: v[0] for a, v in samples.items()})
        for address, (raw, expected, unit) in samples.items():
            key = {1048: "register_1048", 1049: "fresh_air_status_code1"}.get(
                address, f"diag_{address}"
            )
            entity = self.entities["hvac_" + key]
            self.assertEqual(entity._attr_native_unit_of_measurement, unit)
            self.assertEqual(entity.extra_state_attributes["register_address"], address)
            self.assertEqual(entity.extra_state_attributes["raw_value"], raw)
            self.assertAlmostEqual(entity.native_value, expected)
        for address in (1029, 1161, 1162, 1164):
            for word, expected in ((65504, -3.2), (32, 3.2)):
                self.co.data = self.client._parse_data({address: word})
                self.assertAlmostEqual(self.entities[f"hvac_diag_{address}"].native_value, expected)
        for address in (1030, 1163, 1165):
            self.assertEqual(registers.scale_value(65535, address), 6553.5)

    def test_phase_bits(self):
        phase = self.entities["hvac_fresh_air_status_code1"]
        indicator = self.entities["hvac_diag_1050"]
        for word, flag, value in ((0xA504, 1, 0), (0x8104, 0, 33)):
            self.co.data = self.client._parse_data({1048: value, 1049: word, 1050: 2 + flag})
            attrs = phase.extra_state_attributes
            self.assertNotIn("status", attrs)
            self.assertEqual(attrs["binary"], f"0b{word:016b}")
            self.assertEqual(sum(attrs["bits"][f"bit_{i}"] << i for i in range(16)), word)
            self.assertEqual(attrs["window_bit13"], flag)
            self.assertEqual(indicator.extra_state_attributes["zero_1048_indicator_bit0"], flag)
        self.co.data = self.client._parse_data({1050: 1})
        self.assertFalse(self.entities["hvac_register_1048"].available)
        self.assertNotIn("window_bit13", phase.extra_state_attributes)
        self.co.data = self.client._parse_data({1048: 0})
        self.assertNotIn("zero_1048_indicator_bit0", indicator.extra_state_attributes)

    def test_diagnostic_isolation(self):
        for key in ("york_supply_temp", "york_return_temp", "york_run_mode_feedback",
                    "fresh_air_outlet_humidity", "fresh_air_compressor_freq",
                    "fresh_air_total_current", "fresh_air_compressor_current",
                    "fresh_air_supply_temp", "fresh_air_return_temp"):
            self.assertNotIn("hvac_" + key, self.entities)
        self.assertEqual(registers.REGISTER_RANGES, [
            (1024, 30), (1062, 10), (1085, 40), (1133, 2), (1161, 10),
        ])
        for addr, info in registers.DIAGNOSTICS.items():
            self.assertEqual(info["rw"], "RO")
            self.assertTrue(any(start <= addr < start + n for start, n in registers.REGISTER_RANGES))
        for entity in self.entities.values():
            if isinstance(entity, sensor.HVACDiagnosticSensor):
                self.assertFalse(entity._attr_entity_registry_enabled_default)
                self.assertFalse(entity._attr_should_poll)
                if not entity._attr_native_unit_of_measurement or entity._address == 1161:
                    self.assertIsNone(entity._attr_state_class)

    def test_group_targets(self):
        for group, target, candidate, mirror in (
            (1085, 1094, 1091, 1090), (1095, 1104, 1100, 1101),
            (1105, 1113, 1112, 1110), (1117, 1115, 1122, 1123),
        ):
            self.co.data = self.client._parse_data({group: 218, target: 45, candidate: 3, mirror: 40})
            for addr, expected in ((group, 21.8), (target, 22.5), (candidate, 3)):
                entity = self.entities[f"hvac_diag_{addr}"]
                self.assertIn(f"{group} 组", entity._attr_name)
                self.assertAlmostEqual(entity.native_value, expected)
            self.co.data = self.client._parse_data({mirror: 40})
            self.assertFalse(self.entities[f"hvac_diag_{target}"].available)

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
