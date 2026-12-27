"""Exercise the integration offline with only the standard library."""

import json
import sys
import unittest
from enum import Enum
from pathlib import Path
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


class _NumberMode(str, Enum):
    AUTO = "auto"
    BOX = "box"
    SLIDER = "slider"


class _ServiceValidationError(Exception):
    pass


class _VolKey:
    def __init__(self, key, default=None):
        self.schema = key
        self.default = default

    def __hash__(self):
        return hash((type(self), self.schema))

    def __eq__(self, other):
        return type(self) is type(other) and self.schema == other.schema


class _VolRequired(_VolKey):
    pass


class _VolOptional(_VolKey):
    pass


class _VolRange:
    def __init__(self, min=None, max=None):
        self.min = min
        self.max = max

    def __call__(self, value):
        if self.min is not None and value < self.min:
            raise ValueError(f"{value} < {self.min}")
        if self.max is not None and value > self.max:
            raise ValueError(f"{value} > {self.max}")
        return value


class _VolSchema:
    def __init__(self, schema):
        self.schema = schema

    def __call__(self, data):
        out = {}
        for marker, validator in self.schema.items():
            key = marker.schema if isinstance(marker, _VolKey) else marker
            if key in data:
                val = data[key]
            elif isinstance(marker, _VolKey) and marker.default is not None:
                val = marker.default
            elif isinstance(marker, _VolRequired):
                raise ValueError(f"Missing required key {key}")
            else:
                continue
            out[key] = validator(val)
        return out


def _vol_all(*validators):
    def _run(value):
        for fn in validators:
            value = fn(value)
        return value

    return _run


class _ConfigFlowBase:
    def __init_subclass__(cls, domain=None, **kwargs):
        super().__init_subclass__(**kwargs)
        cls.domain = domain


class _OptionsFlowBase:
    def async_show_form(self, *, step_id, data_schema=None, errors=None):
        return {
            "type": "form",
            "step_id": step_id,
            "data_schema": data_schema,
            "errors": dict(errors or {}),
        }

    def async_create_entry(self, *, title, data):
        return {"type": "create_entry", "title": title, "data": dict(data)}


class _NumberSelector:
    def __init__(self, config):
        self.config = config

    def __call__(self, value):
        if isinstance(value, bool):
            raise ValueError("bool not allowed")
        return float(value)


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
    sys.modules["homeassistant.components.number"].NumberMode = _NumberMode
    sys.modules["homeassistant.const"].ATTR_TEMPERATURE = "temperature"
    exceptions_mod = stub("homeassistant.exceptions", ServiceValidationError=_ServiceValidationError)
    sys.modules["homeassistant.exceptions"] = exceptions_mod
    config_entries_mod = stub(
        "homeassistant.config_entries",
        ConfigEntry=object,
        ConfigFlow=_ConfigFlowBase,
        OptionsFlow=_OptionsFlowBase,
    )
    sys.modules["homeassistant.config_entries"] = config_entries_mod
    core_mod = stub(
        "homeassistant.core",
        HomeAssistant=object,
        callback=lambda fn: fn,
    )
    sys.modules["homeassistant.core"] = core_mod
    data_entry_flow_mod = stub("homeassistant.data_entry_flow", FlowResult=dict)
    sys.modules["homeassistant.data_entry_flow"] = data_entry_flow_mod
    selector_mod = stub(
        "homeassistant.helpers.selector",
        NumberSelector=_NumberSelector,
        NumberSelectorConfig=lambda **kwargs: dict(kwargs),
        NumberSelectorMode=_NumberMode,
    )
    sys.modules["homeassistant.helpers.selector"] = selector_mod
    sys.modules["homeassistant.helpers.update_coordinator"] = stub(
        "update_coordinator", DataUpdateCoordinator=CoordinatorStub, UpdateFailed=Exception
    )
    sys.modules["voluptuous"] = stub(
        "voluptuous",
        Schema=_VolSchema,
        Required=_VolRequired,
        Optional=_VolOptional,
        All=_vol_all,
        Range=_VolRange,
        Coerce=lambda t: (lambda v: t(v)),
    )
    sys.modules["homeassistant"].config_entries = config_entries_mod
    sys.modules["homeassistant"].core = core_mod
    sys.modules["homeassistant"].exceptions = exceptions_mod
    sys.modules["homeassistant"].data_entry_flow = data_entry_flow_mod
    sys.modules["homeassistant.helpers"].selector = selector_mod
    sys.modules["pymodbus.exceptions"] = stub("exceptions", ModbusException=Exception)
    import custom_components.hvac_modbus as hvac_init
    from custom_components.hvac_modbus import (
        climate, config_flow, const, coordinator, guardrails,
        modbus, number, observations, registers, select, sensor, switch,
    )


class IntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = modbus.HVACModbusClient("offline.invalid")
        self.co = coordinator.HVACDataCoordinator.__new__(coordinator.HVACDataCoordinator)
        self.co.modbus = self.client
        self.co.async_request_refresh = AsyncMock()
        self.co.data = self.client._parse_data({})
        entry = SimpleNamespace(entry_id="test", options={}, pref_disable_new_entities=False)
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

        self.client._connected = True
        self.client._client = MagicMock(connected=True)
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
        failed.update((1085, 1133, 1161, *(a for a, _ in registers.OPTIONAL_RANGES)))
        with self.assertLogs(modbus.__name__, "WARNING"):
            self.co.data = await self.client.read_all_data()
        self.assertIsNone(self.co.data["rooms"][0]["radiant"])
        self.assertIsNone(self.co.data["fresh_air"]["humidifier"])
        self.assertIsNone(self.co.data["kitchen"]["radiant"])
        for key, entity in self.entities.items():
            self.assertEqual(entity.available, key in {
                "hvac_heating_setpoint", "hvac_cooling_setpoint", "hvac_connection_status", "hvac_diag_1069",
            }, key)
        failed.clear()
        self.client._retry_after.clear()
        self.co.data = await self.client.read_all_data()
        for key, entity in self.entities.items():
            if not isinstance(entity, sensor.ObservationSensor):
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
            self.assertTrue(any(start <= addr < start + n for start, n in (*registers.REGISTER_RANGES, *registers.OPTIONAL_RANGES)))
        for entity in self.entities.values():
            if isinstance(entity, sensor.HVACDiagnosticSensor):
                self.assertEqual(entity._attr_entity_registry_enabled_default, entity._address in registers.VERIFIED)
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
            self.assertNotIn(f"hvac_diag_{mirror}", self.entities)
            entity = self.entities[f"hvac_diag_{target}"]
            attrs = entity.extra_state_attributes
            self.assertEqual(attrs["mirror_address"], mirror)
            self.assertEqual(attrs["mirror_temperature_c"], 20)
            self.assertIs(attrs["mirror_matches"], False)
            self.co.data = self.client._parse_data({target: 45, mirror: 45})
            self.assertIs(entity.extra_state_attributes["mirror_matches"], True)
            self.assertEqual(entity.extra_state_attributes["mirror_temperature_c"], 22.5)
            for word, copy in ((45, None), (45, 65535), (0, 0), (65535, 45)):
                self.co.data = self.client._parse_data({target: word, mirror: copy})
                self.assertTrue(entity.available)
                self.assertIsNone(entity.extra_state_attributes["mirror_matches"])
                self.assertIsNone(entity.extra_state_attributes["mirror_temperature_c"])
            self.co.data = self.client._parse_data({mirror: 40})
            self.assertIsNone(entity.extra_state_attributes["mirror_matches"])
            self.assertFalse(self.entities[f"hvac_diag_{target}"].available)

    async def test_room_snapshot_and_average(self):
        average = self.entities["hvac_diag_1152"]
        self.assertFalse(average._attr_entity_registry_enabled_default)
        self.assertEqual(average._attr_native_unit_of_measurement, "%")
        self.assertEqual(average.suggested_object_id, "ping_jun_shi_du_hou_xuan_1152")
        words = {1152: 505, 1094: 43, 1090: 43}
        for i, group in enumerate((1085, 1095, 1105, 1117)):
            words.update({group: 201 + i, group + 2: 490 + 10 * i, group + 3: 65526 + i})
        missing = set()

        async def read(start, count):
            if start in missing:
                return []
            return [words.get(a, 0) for a in range(start, start + count)]

        self.client._connected = True
        self.client._client = MagicMock(connected=True)
        self.client.read_registers = read
        self.co.data = await self.client.read_all_data()
        for i, room in enumerate(registers.ROOMS):
            for key, expected in (("temp", 20.1 + i / 10), ("humidity", 49 + i),
                                  ("dew_point", -1 + i / 10)):
                self.assertAlmostEqual(self.entities[f"hvac_{room}_{key}"].native_value, expected)
        self.assertEqual(average.native_value, 50.5)
        target = self.entities["hvac_diag_1094"]
        self.assertIs(target.extra_state_attributes["mirror_matches"], True)
        self.co.last_update_success = False
        self.assertFalse(average.available)
        self.assertIsNone(target.extra_state_attributes["mirror_matches"])
        self.co.last_update_success = True
        missing.add(1085)
        self.co.data = await self.client.read_all_data()
        self.assertFalse(target.available)
        self.assertEqual(average.native_value, 50.5)
        missing.clear()
        missing.add(1152)
        self.co.data = await self.client.read_all_data()
        self.assertFalse(average.available)
        self.assertTrue(target.available)
        for raw, expected in ((0, 0), (1000, 100), (1001, None), (65535, None)):
            self.co.data = self.client._parse_data({1152: raw})
            self.assertEqual(average.native_value, expected)
            self.assertEqual(average.available, expected is not None)
        with self.assertLogs(modbus.__name__, "ERROR"):
            for address in (1090, 1101, 1110, 1123, 1152):
                self.assertEqual(registers.REGISTERS[address]["rw"], "RO")
                self.assertFalse(await self.client.write_register(address, 44))
        self.client._client.write_register.assert_not_called()

    async def test_controls(self):
        # Exercise every existing control with non-default presentation labels.
        entry = SimpleNamespace(entry_id="test", options={
            f"room_name_{group}": f"区域{index}"
            for index, group in enumerate((1085, 1095, 1105, 1117))
        })
        hass = SimpleNamespace(data={"hvac_modbus": {"test": {
            "modbus": self.client, "coordinator": self.co,
        }}})
        mapped = []
        for platform in (climate, switch):
            await platform.async_setup_entry(hass, entry, mapped.extend)
        for entity in mapped:
            self.assertIn(entity._attr_unique_id, self.entities)
            self.entities[entity._attr_unique_id] = entity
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


class ObservationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = modbus.HVACModbusClient("offline.invalid")
        self.client._connected = True
        self.client._client = MagicMock(connected=True)
        self.obs = observations.Observations(60)
        self.raw = {1033: 1, 1034: 1, 1041: 2, 1062: 350, 1048: 0,
                    1085: 200, 1094: 46, 1093: 1, 1095: 250, 1104: 44, 1103: 1}

    def tick(self, now):
        return self.obs.update(self.client._parse_data(self.raw), now)

    def test_session(self):
        self.raw[1048] = 5
        self.assertEqual(self.tick(86340)["starts"], 0)
        self.raw[1048] = 7
        self.assertEqual(self.tick(86400)["seconds"], 60)
        self.raw[1048] = 0
        self.assertEqual(self.tick(86460)["seconds"], 60)
        self.raw[1048] = 5
        self.assertEqual(self.tick(86520)["starts"], 1)
        del self.raw[1048]
        self.assertNotIn("starts", self.tick(86580))
        self.raw[1048] = 5
        self.assertEqual(self.tick(86640)["seconds"], 60)
        self.raw[1048] = 0
        self.tick(86700)
        self.raw[1048] = 5
        self.assertEqual(self.tick(88000)["starts"], 1)
        self.obs = observations.Observations(60)
        self.assertEqual(self.tick(88060)["starts"], 0)
        self.assertEqual(self.tick(88120)["seconds"], 60)

    def test_warming(self):
        self.raw.update({1163: 202, 1165: 151})
        for now in range(0, 7200, 60):
            result = self.tick(now)
            self.assertNotIn("warming_1085", result)
        self.assertEqual(result["pressure"], -5.1)
        self.assertEqual(result["delta_1085"], 3)
        self.assertEqual(result["delta_1095"], -3)
        del self.raw[1165]
        result = self.tick(7200)
        self.assertNotIn("pressure", result)
        self.assertNotIn("warming_1095", result)
        self.assertEqual(result["warming_1085"], "回温偏慢")
        self.raw[1085] = 203
        self.assertEqual(self.tick(7260)["warming_1085"], "已回升")
        self.assertNotIn("warming_1085", self.tick(8000))

    def test_breaks(self):
        for address, value in ((1033, 0), (1041, 1), (1034, 0), (1093, 0),
                               (1094, 45), (1062, 355), (1085, 225), (1085, 65535),
                               (1094, None), (1085, None), (1062, None), (1041, None)):
            with self.subTest(address=address, value=value):
                previous = self.raw[address]
                for now in range(0, 7200, 60):
                    self.tick(now)
                self.raw[address] = value
                self.assertNotIn("warming_1085", self.tick(7200))
                self.raw[address] = previous
                self.assertNotIn("warming_1085", self.tick(7260))

    def test_sparse_or_disconnected(self):
        self.obs = observations.Observations(600)
        for now in range(0, 7800, 600):
            self.assertNotIn("warming_1085", self.tick(now))
        self.client._connected = False
        self.assertEqual(self.tick(7260), {})
        self.client._connected = True
        self.raw[1048] = 1
        self.assertEqual(self.tick(7320)["starts"], 0)

    async def test_coordinator(self):
        co = coordinator.HVACDataCoordinator.__new__(coordinator.HVACDataCoordinator)
        co.modbus, co.observations = self.client, self.obs
        self.client.read_all_data = AsyncMock(side_effect=[
            self.client._parse_data(self.raw), TimeoutError(), self.client._parse_data({1048: 1}),
        ])
        with patch.object(observations, "monotonic", side_effect=[1, 61]):
            self.assertEqual((await co._async_update_data())["observations"]["starts"], 0)
            with self.assertLogs(coordinator.__name__, "ERROR"), self.assertRaises(Exception):
                await co._async_update_data()
            self.assertEqual((await co._async_update_data())["observations"]["starts"], 0)

    async def test_legacy_controller(self):
        async def legacy(address, count, device_id):
            if (address, count) in registers.OPTIONAL_RANGES:
                raise TimeoutError("unsupported")
            return SimpleNamespace(isError=lambda: False, registers=[210] * count)

        self.client._client.read_holding_registers = AsyncMock(side_effect=legacy)
        self.client._reconnect = AsyncMock(return_value=False)
        data = await self.client.read_all_data()
        self.assertTrue(data["connected"])
        self.assertEqual(data["rooms"][0]["temp"], 21)
        self.assertEqual(self.obs.update(data, 1)["pressure"], 0)
        self.client._reconnect.assert_not_awaited()

    async def test_optional_blocks(self):
        calls = []

        async def read(start, count):
            calls.append((start, count))
            if start == 1057:
                raise TimeoutError()
            if start == 1135:
                return [1]
            return [210] * count

        self.client.read_registers = read
        data = await self.client.read_all_data()
        self.assertEqual(calls, registers.REGISTER_RANGES + list(registers.OPTIONAL_RANGES))
        self.assertEqual(data["rooms"][0]["temp"], 21)
        diag = data["registers"]["diagnostics"]
        for addr in (1057, *range(1135, 1141)):
            self.assertNotIn(addr, diag)
        for addr in (1060, 1061, 1069, 1134, 1143, 1152, 1166):
            self.assertEqual(diag[addr]["raw"], 210)
            self.assertEqual(diag[addr]["value"], 210 if addr in (1134, 1143) else 21)
        calls.clear()
        await self.client.read_all_data()
        self.assertNotIn((1057, 1), calls)
        self.assertNotIn((1135, 6), calls)
        with self.assertLogs(modbus.__name__, "ERROR"):
            for addr in registers.CANDIDATES:
                self.assertFalse(await self.client.write_register(addr, 1))
        self.client._client.write_register.assert_not_called()


class TemperatureGuardrailsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = modbus.HVACModbusClient("offline.invalid")
        self.client._connected = True
        self.wire = self.client._client = MagicMock(connected=True)
        self.wire.write_register = AsyncMock(
            return_value=SimpleNamespace(isError=lambda: False)
        )
        self.client._reconnect = AsyncMock(return_value=False)

        self.co = coordinator.HVACDataCoordinator.__new__(
            coordinator.HVACDataCoordinator
        )
        self.co.modbus = self.client
        self.co.async_request_refresh = AsyncMock()
        self.co.data = self.client._parse_data({})

        await self._setup_entities(options={})

    async def _setup_entities(self, options):
        entry = SimpleNamespace(
            entry_id="test",
            data={"scan_interval": 30},
            options=dict(options),
            pref_disable_new_entities=False,
        )
        hass = SimpleNamespace(
            data={"hvac_modbus": {"test": {"modbus": self.client, "coordinator": self.co}}}
        )
        entities = []
        for platform in (climate, number, sensor):
            await platform.async_setup_entry(hass, entry, entities.extend)
        self.entities = {e._attr_unique_id: e for e in entities}

    def test_defaults_and_ui_mode(self):
        heating = self.entities["hvac_heating_setpoint"]
        self.assertEqual(heating._attr_native_min_value, 30.0)
        self.assertEqual(heating._attr_native_max_value, 40.0)
        self.assertEqual(heating._attr_native_step, 0.5)
        self.assertEqual(heating._attr_mode, "box")
        self.assertEqual(heating._attr_mode, _NumberMode.BOX)

        cooling = self.entities["hvac_cooling_setpoint"]
        self.assertEqual(cooling._attr_native_min_value, 15.0)
        self.assertEqual(cooling._attr_native_max_value, 25.0)
        self.assertEqual(cooling._attr_native_step, 0.5)
        self.assertEqual(cooling._attr_mode, "box")
        self.assertEqual(cooling._attr_mode, _NumberMode.BOX)

        for room_id in registers.ROOMS:
            room_climate = self.entities[f"hvac_{room_id}_climate"]
            self.assertEqual(room_climate._attr_min_temp, 16.0)
            self.assertEqual(room_climate._attr_max_temp, 28.0)
            self.assertEqual(room_climate._attr_target_temperature_step, 0.5)

        fan = self.entities["hvac_fan_speed"]
        self.assertEqual(fan._attr_native_min_value, 0.0)
        self.assertEqual(fan._attr_native_max_value, 100.0)
        self.assertEqual(fan._attr_native_step, 5.0)
        self.assertIsNone(getattr(fan, "_attr_mode", None))

    def test_validation_error_fallback_without_ha_exceptions(self):
        with patch.dict(sys.modules):
            sys.modules.pop("homeassistant.exceptions", None)
            sys.modules.pop("homeassistant", None)
            self.assertIs(guardrails.get_entity_validation_error_type(), ValueError)
        with patch.dict(sys.modules, {"homeassistant.exceptions": MagicMock()}):
            self.assertIs(guardrails.get_entity_validation_error_type(), ValueError)
        ha_exc = stub("homeassistant.exceptions", ServiceValidationError=_ServiceValidationError)
        with patch.dict(sys.modules, {"homeassistant.exceptions": ha_exc}):
            self.assertIs(
                guardrails.get_entity_validation_error_type(), _ServiceValidationError
            )

    async def test_hard_interception_blocks_all_invalid_writes(self):
        invalid_temps_heating = [29.9, 29.5, 40.1, 41.0, float("nan"), float("inf"), float("-inf"), True, False, None, 10**400, -10**400]
        for value in invalid_temps_heating:
            with self.subTest(target="heating_entity", value=value):
                with self.assertLogs(number.__name__, "WARNING"), self.assertRaises(_ServiceValidationError):
                    await self.entities["hvac_heating_setpoint"].async_set_native_value(value)
                self.wire.write_register.assert_not_called()
                self.co.async_request_refresh.assert_not_awaited()
            with self.subTest(target="heating_client", value=value):
                with self.assertLogs(modbus.__name__, "WARNING"), self.assertRaises(ValueError):
                    await self.client.set_heating_setpoint(value)
                self.wire.write_register.assert_not_called()

        for raw in (299, 401, 65500, -1, 70000, True, 10**400, -10**400):
            with self.subTest(target="heating_raw", raw=raw):
                with self.assertLogs(modbus.__name__, "WARNING"), self.assertRaises(ValueError):
                    await self.client.write_register(1062, raw)
                self.wire.write_register.assert_not_called()

        invalid_temps_cooling = [14.9, 13.0, 25.1, 26.0, float("nan"), float("inf"), float("-inf"), True, False, None, 10**400, -10**400]
        for value in invalid_temps_cooling:
            with self.subTest(target="cooling_entity", value=value):
                with self.assertLogs(number.__name__, "WARNING"), self.assertRaises(_ServiceValidationError):
                    await self.entities["hvac_cooling_setpoint"].async_set_native_value(value)
                self.wire.write_register.assert_not_called()
                self.co.async_request_refresh.assert_not_awaited()
            with self.subTest(target="cooling_client", value=value):
                with self.assertLogs(modbus.__name__, "WARNING"), self.assertRaises(ValueError):
                    await self.client.set_cooling_setpoint(value)
                self.wire.write_register.assert_not_called()

        for raw in (149, 251, 65500, -1, 70000, False, 10**400):
            with self.subTest(target="cooling_raw", raw=raw):
                with self.assertLogs(modbus.__name__, "WARNING"), self.assertRaises(ValueError):
                    await self.client.write_register(1066, raw)
                self.wire.write_register.assert_not_called()

        for room_id, room_cfg in registers.ROOMS.items():
            addr = room_cfg["setpoint"]
            room_entity = self.entities[f"hvac_{room_id}_climate"]
            # Missing temperature kwarg (e.g. mode-only call) is a benign no-op.
            await room_entity.async_set_temperature()
            await room_entity.async_set_temperature(hvac_mode="heat")
            self.wire.write_register.assert_not_called()
            self.co.async_request_refresh.assert_not_awaited()
            for value in (15.5, 10.0, 28.5, 30.0, float("nan"), float("inf"), float("-inf"), True, None, 10**400, -10**400):
                with self.subTest(target="room_entity", room_id=room_id, value=value):
                    with self.assertLogs(climate.__name__, "WARNING"), self.assertRaises(_ServiceValidationError):
                        await room_entity.async_set_temperature(temperature=value)
                    self.wire.write_register.assert_not_called()
                    self.co.async_request_refresh.assert_not_awaited()
                with self.subTest(target="room_client", room_id=room_id, value=value):
                    with self.assertLogs(modbus.__name__, "WARNING"), self.assertRaises(ValueError):
                        await self.client.set_room_setpoint(room_id, value)
                    self.wire.write_register.assert_not_called()
            for raw in (31, 57, 65500, -5, 10**400):
                with self.subTest(target="room_raw", addr=addr, raw=raw):
                    with self.assertLogs(modbus.__name__, "WARNING"), self.assertRaises(ValueError):
                        await self.client.write_register(addr, raw)
                    self.wire.write_register.assert_not_called()

        # Unknown 1063 and read-only 1048 stay rejected with 0 FC06 calls.
        for addr in (1048, 1063):
            with self.assertLogs(modbus.__name__, "ERROR"):
                self.assertFalse(await self.client.write_register(addr, 200))
        self.wire.write_register.assert_not_called()
        self.client._reconnect.assert_not_awaited()

    async def test_exact_boundary_writes_and_precision(self):
        def check(address, expected_raw):
            self.wire.write_register.assert_awaited_once_with(
                address=address, value=expected_raw, device_id=1
            )
            self.wire.write_register.reset_mock()

        # Direct unscale_value rounding checks (non-grid and negative inputs).
        self.assertEqual(registers.unscale_value(30.15, 1062), 301)
        self.assertEqual(registers.unscale_value(30.25, 1062), 302)
        self.assertEqual(registers.unscale_value(-1.2, 1062), -12)
        self.assertEqual(registers.unscale_value(22.25, 1094), 44)
        self.assertEqual(registers.unscale_value(22.75, 1094), 46)
        self.assertEqual(registers.unscale_value(-1.25, 1094), -2)

        for temp, expected_raw in ((30.0, 300), (30.1, 301), (30.15, 301), (40.0, 400)):
            await self.entities["hvac_heating_setpoint"].async_set_native_value(temp)
            check(1062, expected_raw)

        for temp, expected_raw in ((15.0, 150), (15.1, 151), (25.0, 250)):
            await self.entities["hvac_cooling_setpoint"].async_set_native_value(temp)
            check(1066, expected_raw)

        for room_id, room_cfg in registers.ROOMS.items():
            addr = room_cfg["setpoint"]
            entity = self.entities[f"hvac_{room_id}_climate"]
            for temp, expected_raw in ((16.0, 32), (28.0, 56)):
                await entity.async_set_temperature(temperature=temp)
                check(addr, expected_raw)

        await self.client.set_room_setpoint("living_room", 22.25)
        check(1094, 44)
        await self.client.set_room_setpoint("living_room", 22.75)
        check(1094, 46)
        with self.assertLogs(modbus.__name__, "WARNING"), self.assertRaises(ValueError):
            await self.client.set_heating_setpoint(-1.2)
        self.wire.write_register.assert_not_called()

        # Non-temperature fan speed remains untouched.
        await self.entities["hvac_fan_speed"].async_set_native_value(0)
        check(1047, 0)
        await self.entities["hvac_fan_speed"].async_set_native_value(100)
        check(1047, 100)
        with self.assertLogs(modbus.__name__, "ERROR"):
            self.assertFalse(await self.client.set_fan_speed(101))
        self.wire.write_register.assert_not_called()

    def test_out_of_range_device_readbacks_preserved(self):
        self.co.data = self.client._parse_data({
            1033: 1, 1034: 1, 1041: 2,
            1062: 420, 1066: 130,
            1085: 215, 1094: 60,
            1095: 210, 1104: 24,
            1105: 205, 1113: 32,
            1117: 220, 1115: 56,
        })
        heating = self.entities["hvac_heating_setpoint"]
        cooling = self.entities["hvac_cooling_setpoint"]
        living = self.entities["hvac_living_room_climate"]
        master = self.entities["hvac_master_bedroom_climate"]

        self.assertEqual(heating.native_value, 42.0)
        self.assertTrue(heating.available)
        self.assertEqual(cooling.native_value, 13.0)
        self.assertTrue(cooling.available)
        self.assertEqual(living.native_target_temperature, 30.0)
        self.assertTrue(living.available)
        self.assertEqual(master.native_target_temperature, 12.0)
        self.assertTrue(master.available)
        self.assertEqual(self.entities["hvac_diag_1094"].native_value, 30.0)
        self.assertEqual(self.entities["hvac_diag_1104"].native_value, 12.0)

    async def test_options_flow_and_custom_limits(self):
        legacy_entry = SimpleNamespace(
            entry_id="legacy_id",
            data={"scan_interval": 45},
            options={"legacy": True, "room_name_1085": "客厅东"},
        )
        flow = config_flow.OptionsFlowHandler(legacy_entry)
        init_form = await flow.async_step_init()
        self.assertEqual(init_form["type"], "form")
        defaults = init_form["data_schema"]({})
        self.assertEqual(defaults[const.CONF_SCAN_INTERVAL], 45)
        self.assertEqual(defaults["room_name_1085"], "客厅东")
        self.assertEqual(defaults[const.CONF_HEATING_MIN_TEMP], 30.0)
        self.assertEqual(defaults[const.CONF_HEATING_MAX_TEMP], 40.0)
        self.assertEqual(defaults[const.CONF_COOLING_MIN_TEMP], 15.0)
        self.assertEqual(defaults[const.CONF_COOLING_MAX_TEMP], 25.0)
        self.assertEqual(defaults[const.CONF_ROOM_MIN_TEMP], 16.0)
        self.assertEqual(defaults[const.CONF_ROOM_MAX_TEMP], 28.0)

        # Reject hard-boundary violations.
        bad_cases = [
            ({const.CONF_HEATING_MIN_TEMP: 24.5}, const.CONF_HEATING_MIN_TEMP, "heating_temp_out_of_range"),
            ({const.CONF_HEATING_MAX_TEMP: 46.0}, const.CONF_HEATING_MAX_TEMP, "heating_temp_out_of_range"),
            ({const.CONF_COOLING_MIN_TEMP: 10.0}, const.CONF_COOLING_MIN_TEMP, "cooling_temp_out_of_range"),
            ({const.CONF_COOLING_MAX_TEMP: 30.5}, const.CONF_COOLING_MAX_TEMP, "cooling_temp_out_of_range"),
            ({const.CONF_ROOM_MIN_TEMP: 9.5}, const.CONF_ROOM_MIN_TEMP, "room_temp_out_of_range"),
            ({const.CONF_ROOM_MAX_TEMP: 35.0}, const.CONF_ROOM_MAX_TEMP, "room_temp_out_of_range"),
            ({const.CONF_HEATING_MIN_TEMP: 38.0, const.CONF_HEATING_MAX_TEMP: 38.0}, const.CONF_HEATING_MAX_TEMP, "min_not_less_than_max"),
            ({const.CONF_COOLING_MIN_TEMP: 22.0, const.CONF_COOLING_MAX_TEMP: 20.0}, const.CONF_COOLING_MAX_TEMP, "min_not_less_than_max"),
            ({const.CONF_ROOM_MIN_TEMP: 24.0, const.CONF_ROOM_MAX_TEMP: 24.0}, const.CONF_ROOM_MAX_TEMP, "min_not_less_than_max"),
            ({const.CONF_HEATING_MIN_TEMP: float("nan")}, const.CONF_HEATING_MIN_TEMP, "invalid_temperature"),
            ({const.CONF_COOLING_MAX_TEMP: float("inf")}, const.CONF_COOLING_MAX_TEMP, "invalid_temperature"),
            ({const.CONF_ROOM_MIN_TEMP: True}, const.CONF_ROOM_MIN_TEMP, "invalid_temperature"),
            ({const.CONF_ROOM_MAX_TEMP: "not-a-number"}, const.CONF_ROOM_MAX_TEMP, "invalid_temperature"),
            ({const.CONF_HEATING_MIN_TEMP: 10**400}, const.CONF_HEATING_MIN_TEMP, "invalid_temperature"),
            ({const.CONF_HEATING_MAX_TEMP: str(10**400)}, const.CONF_HEATING_MAX_TEMP, "invalid_temperature"),
            ({const.CONF_COOLING_MIN_TEMP: 15.2}, const.CONF_COOLING_MIN_TEMP, "invalid_temperature_step"),
            ({const.CONF_HEATING_MIN_TEMP: 30.01}, const.CONF_HEATING_MIN_TEMP, "invalid_temperature_step"),
            ({const.CONF_HEATING_MAX_TEMP: 30.04}, const.CONF_HEATING_MAX_TEMP, "invalid_temperature_step"),
            ({const.CONF_ROOM_MIN_TEMP: 22.1}, const.CONF_ROOM_MIN_TEMP, "invalid_temperature_step"),
            ({const.CONF_ROOM_MAX_TEMP: 22.4}, const.CONF_ROOM_MAX_TEMP, "invalid_temperature_step"),
        ]
        for overrides, err_key, err_code in bad_cases:
            with self.subTest(overrides=overrides):
                payload = {**defaults, **overrides}
                res = await flow.async_step_init(payload)
                self.assertEqual(res["type"], "form")
                self.assertEqual(res["errors"].get(err_key), err_code)

        # Reject off-grid interval pairs on both endpoints at once.
        for bad_pair in (
            {const.CONF_ROOM_MIN_TEMP: 22.1, const.CONF_ROOM_MAX_TEMP: 22.4},
            {const.CONF_HEATING_MIN_TEMP: 30.01, const.CONF_HEATING_MAX_TEMP: 30.04},
        ):
            res = await flow.async_step_init({**defaults, **bad_pair})
            self.assertEqual(res["type"], "form")
            for k in bad_pair:
                self.assertEqual(res["errors"].get(k), "invalid_temperature_step")

        # Combined room name error and temperature error are both reported together.
        combined = await flow.async_step_init({
            **defaults,
            "room_name_1085": "  ",
            const.CONF_HEATING_MAX_TEMP: 46.0,
        })
        self.assertEqual(combined["type"], "form")
        self.assertEqual(combined["errors"]["room_name_1085"], "empty_name")
        self.assertEqual(combined["errors"][const.CONF_HEATING_MAX_TEMP], "heating_temp_out_of_range")

        # Accept valid 0.5°C-grid custom limits within hard boundaries (including float tolerance & numeric strings).
        custom = {
            **defaults,
            const.CONF_HEATING_MIN_TEMP: "26.5",
            const.CONF_HEATING_MAX_TEMP: 43.5 + 1e-7,
            const.CONF_COOLING_MIN_TEMP: 13.5,
            const.CONF_COOLING_MAX_TEMP: 28.5,
            const.CONF_ROOM_MIN_TEMP: 12.5,
            const.CONF_ROOM_MAX_TEMP: 30.5,
        }
        saved = await flow.async_step_init(custom)
        self.assertEqual(saved["type"], "create_entry")
        self.assertTrue(saved["data"]["legacy"])
        self.assertEqual(saved["data"]["room_name_1085"], "客厅东")
        self.assertEqual(saved["data"][const.CONF_HEATING_MIN_TEMP], 26.5)
        self.assertEqual(saved["data"][const.CONF_HEATING_MAX_TEMP], 43.5)

        # Verify async_setup_entry wires custom options into HVACModbusClient.
        setup_hass = SimpleNamespace(
            data={const.DOMAIN: {}},
            config_entries=SimpleNamespace(async_forward_entry_setups=AsyncMock()),
        )
        setup_entry = SimpleNamespace(
            entry_id="entry_custom",
            data={const.CONF_HOST: "offline.invalid", const.CONF_PORT: 502, const.CONF_SLAVE_ID: 1},
            options=saved["data"],
            async_on_unload=MagicMock(),
            add_update_listener=MagicMock(return_value=MagicMock()),
        )
        with patch.object(hvac_init.HVACModbusClient, "connect", AsyncMock(return_value=True)), \
             patch.object(hvac_init, "HVACDataCoordinator", MagicMock(return_value=SimpleNamespace(async_config_entry_first_refresh=AsyncMock()))):
            self.assertTrue(await hvac_init.async_setup_entry(setup_hass, setup_entry))
        wired_client = setup_hass.data[const.DOMAIN]["entry_custom"]["modbus"]
        self.assertEqual(wired_client.temperature_limits.heating, guardrails.TemperatureBounds(26.5, 43.5))
        self.assertEqual(wired_client.temperature_limits.cooling, guardrails.TemperatureBounds(13.5, 28.5))
        self.assertEqual(wired_client.temperature_limits.room, guardrails.TemperatureBounds(12.5, 30.5))

        # Reload entities and confirm entity + write layers use custom bounds.
        await self._setup_entities(options=saved["data"])
        self.assertEqual(self.entities["hvac_heating_setpoint"]._attr_native_min_value, 26.5)
        self.assertEqual(self.entities["hvac_heating_setpoint"]._attr_native_max_value, 43.5)
        self.assertEqual(self.entities["hvac_cooling_setpoint"]._attr_native_min_value, 13.5)
        self.assertEqual(self.entities["hvac_cooling_setpoint"]._attr_native_max_value, 28.5)
        for room_id in registers.ROOMS:
            self.assertEqual(self.entities[f"hvac_{room_id}_climate"]._attr_min_temp, 12.5)
            self.assertEqual(self.entities[f"hvac_{room_id}_climate"]._attr_max_temp, 30.5)

        await self.entities["hvac_heating_setpoint"].async_set_native_value(43.5)
        self.wire.write_register.assert_awaited_once_with(address=1062, value=435, device_id=1)
        self.wire.write_register.reset_mock()

        await self.entities["hvac_cooling_setpoint"].async_set_native_value(13.5)
        self.wire.write_register.assert_awaited_once_with(address=1066, value=135, device_id=1)
        self.wire.write_register.reset_mock()

        for room_id, room_cfg in registers.ROOMS.items():
            await self.entities[f"hvac_{room_id}_climate"].async_set_temperature(temperature=30.5)
            self.wire.write_register.assert_awaited_once_with(
                address=room_cfg["setpoint"], value=61, device_id=1
            )
            self.wire.write_register.reset_mock()

        for fn, arg in (
            (self.entities["hvac_heating_setpoint"].async_set_native_value, 44.0),
            (self.entities["hvac_cooling_setpoint"].async_set_native_value, 13.0),
        ):
            with self.assertLogs(number.__name__, "WARNING"), self.assertRaises(_ServiceValidationError):
                await fn(arg)
        for room_id in registers.ROOMS:
            with self.assertLogs(climate.__name__, "WARNING"), self.assertRaises(_ServiceValidationError):
                await self.entities[f"hvac_{room_id}_climate"].async_set_temperature(temperature=31.0)
        self.wire.write_register.assert_not_called()

        # Corrupted or off-grid stored options safely fall back to defaults with warning.
        with self.assertLogs(guardrails.__name__, "WARNING"):
            fallback = guardrails.resolve_temperature_limits({
                const.CONF_HEATING_MIN_TEMP: 50.0,
                const.CONF_COOLING_MIN_TEMP: 25.0,
                const.CONF_COOLING_MAX_TEMP: 20.0,
                const.CONF_ROOM_MAX_TEMP: "bad",
            })
        self.assertEqual(fallback, guardrails.TemperatureLimits())

        with self.assertLogs(guardrails.__name__, "WARNING"):
            off_grid_fallback = guardrails.resolve_temperature_limits({
                const.CONF_HEATING_MIN_TEMP: 30.01,
                const.CONF_HEATING_MAX_TEMP: 30.04,
                const.CONF_ROOM_MIN_TEMP: 22.1,
                const.CONF_ROOM_MAX_TEMP: 22.4,
            })
        self.assertEqual(off_grid_fallback, guardrails.TemperatureLimits())

    def test_manifest_and_translations_v221(self):
        pkg_dir = Path(__file__).resolve().parents[1] / "custom_components" / "hvac_modbus"
        manifest = json.loads((pkg_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "2.3.0")

        strings = json.loads((pkg_dir / "strings.json").read_text(encoding="utf-8"))
        en = json.loads((pkg_dir / "translations" / "en.json").read_text(encoding="utf-8"))
        zh = json.loads((pkg_dir / "translations" / "zh-Hans.json").read_text(encoding="utf-8"))
        self.assertEqual(strings, en)

        expected_config_keys = {"host", "port", "slave_id", "scan_interval"}
        expected_config_errors = {"cannot_connect", "unknown"}
        expected_data_keys = {
            "scan_interval",
            "room_name_1085", "room_name_1095", "room_name_1105", "room_name_1117",
            const.CONF_HEATING_MIN_TEMP, const.CONF_HEATING_MAX_TEMP,
            const.CONF_COOLING_MIN_TEMP, const.CONF_COOLING_MAX_TEMP,
            const.CONF_ROOM_MIN_TEMP, const.CONF_ROOM_MAX_TEMP,
        }
        expected_error_keys = {
            "empty_name", "duplicate_name",
            "invalid_temperature",
            "invalid_temperature_step",
            "heating_temp_out_of_range",
            "cooling_temp_out_of_range",
            "room_temp_out_of_range",
            "min_not_less_than_max",
        }
        for payload in (strings, en, zh):
            user_step = payload["config"]["step"]["user"]
            self.assertTrue(user_step["title"].strip())
            self.assertTrue(user_step["description"].strip())
            self.assertEqual(set(user_step["data"]), expected_config_keys)
            self.assertEqual(set(payload["config"]["error"]), expected_config_errors)
            self.assertEqual(set(payload["options"]["step"]["init"]["data"]), expected_data_keys)
            self.assertEqual(set(payload["options"]["error"]), expected_error_keys)
