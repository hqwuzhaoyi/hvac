"""Run directly with HA Core 2026.12.2. Use a temporary, network-free registry."""

import asyncio
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import pymodbus.client
from homeassistant import bootstrap, config_entries, core, loader
from homeassistant.helpers import entity_registry as er

DOMAIN = "hvac_modbus"


def block_network(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto", "socket.bind"):
        raise AssertionError(event)


class FakeClient:
    connected = False

    def __init__(self, host, port, timeout):
        assert host == "offline.invalid"

    async def connect(self):
        self.connected = True
        return True

    def close(self):
        self.connected = False

    async def read_holding_registers(self, address, count, device_id):
        values = {1033: 1, 1034: 1, 1041: 2, 1047: 50, 1062: 350, 1094: 44, 1090: 44, 1152: 532}
        return SimpleNamespace(
            isError=lambda: False,
            registers=[values.get(i, 210) for i in range(address, address + count)],
        )


async def run(path):
    hass = core.HomeAssistant(path)
    hass.config.skip_pip = True
    loader.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    await loader.async_get_custom_components(hass)
    assert await bootstrap.async_load_base_functionality(hass)
    registry = er.async_get(hass)
    entry = config_entries.ConfigEntry(
        version=2, minor_version=1, domain=DOMAIN, title="test", source="user",
        unique_id="test", subentries_data=None, discovery_keys={},
        data=dict(host="offline.invalid", port=1502, scan_interval=77, slave_id=7),
        options={"legacy": True},
    )
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()
    assert entry.state == config_entries.ConfigEntryState.LOADED

    def snapshot():
        return {item.unique_id: item for item in er.async_entries_for_config_entry(
            registry, entry.entry_id
        )}

    before = snapshot()
    assert len(before) == 92, len(before)
    assert sum(not item.disabled for item in before.values()) == 67
    average = before["hvac_diag_1152"]
    assert average.disabled_by == er.RegistryEntryDisabler.INTEGRATION
    assert average.entity_id == "sensor.ping_jun_shi_du_hou_xuan_1152"
    assert average.original_name == "四区平均相对湿度 (1152)"
    registry.async_update_entity(before["hvac_living_room_temp"].entity_id, name="保留")
    # Simulate old integration defaults, explicit user opt-out and opt-in.
    for address, reason in ((1029, er.RegistryEntryDisabler.INTEGRATION),
                            (1030, er.RegistryEntryDisabler.USER), (1161, None)):
        registry.async_update_entity(before[f"hvac_diag_{address}"].entity_id, disabled_by=reason)
    # Mix verified registers with optional raw words, including both legacy IDs.
    selected = ["hvac_register_1048", "hvac_fresh_air_status_code1"] + [
        f"hvac_diag_{a}" for a in (1045, 1046, 1162, 1163, 1164, 1165, 1161, 1050, 1051, 1052, 1152)
    ]
    for key in selected:
        registry.async_update_entity(before[key].entity_id, disabled_by=None)
    # Simulate the old 1152 registry name with a user override before reload.
    registry.async_update_entity(
        average.entity_id, original_name="平均湿度候选 (1152)", name="区域湿度"
    )
    flow = hass.config_entries.options
    form = await flow.async_init(entry.entry_id)
    values = form["data_schema"]({})
    assert values["scan_interval"] == 77 and values["room_name_1085"] == "客厅"
    values.update(room_name_1085="  ", room_name_1095="次卧")
    form = await flow.async_configure(form["flow_id"], user_input=values)
    assert form["errors"] == {"room_name_1085": "empty_name", "room_name_1105": "duplicate_name"}
    values.update(room_name_1085=" 东区 ", room_name_1095="西区",
                  room_name_1105="北区", room_name_1117="南区", scan_interval=90)
    await flow.async_configure(form["flow_id"], user_input=values)
    await hass.async_block_till_done()
    assert entry.options["legacy"] and entry.options["room_name_1085"] == "东区"
    assert hass.data[DOMAIN][entry.entry_id]["coordinator"].update_interval.total_seconds() == 90
    after = snapshot()
    assert {key: (e.id, e.entity_id) for key, e in before.items()} == {
        key: (e.id, e.entity_id) for key, e in after.items()
    }
    assert not after["hvac_diag_1029"].disabled
    assert after["hvac_diag_1030"].disabled_by == er.RegistryEntryDisabler.USER
    assert all(not after[key].disabled for key in selected)
    assert after["hvac_diag_1152"].original_name == "四区平均相对湿度 (1152)"
    assert after["hvac_diag_1152"].name == "区域湿度"
    assert float(hass.states.get(average.entity_id).state) == 53.2
    attrs = hass.states.get(after["hvac_diag_1094"].entity_id).attributes
    assert attrs["mirror_temperature_c"] == 22 and attrs["mirror_matches"] is True
    assert "东区" in after["hvac_diag_1091"].original_name
    assert "东区" in after["hvac_diag_1094"].original_name
    assert "东区" in after["hvac_observation_delta_1085"].original_name
    for room, label in zip(("living_room", "master_bedroom", "second_bedroom", "study_room"),
                           ("东区", "西区", "北区", "南区"), strict=True):
        for key in ("temp", "humidity", "dew_point", "design_temp", "climate", "radiant"):
            item = after[f"hvac_{room}_{key}"]
            assert item.original_name.startswith(label), item.original_name
            friendly = hass.states.get(item.entity_id).attributes["friendly_name"]
            assert friendly == ("保留" if item.unique_id == "hvac_living_room_temp"
                                else item.original_name), friendly

    # Verify v2.2.1 temperature guardrail defaults, NumberMode.BOX, and Options Flow limits.
    heating_state = hass.states.get(after["hvac_heating_setpoint"].entity_id)
    cooling_state = hass.states.get(after["hvac_cooling_setpoint"].entity_id)
    fan_state = hass.states.get(after["hvac_fan_speed"].entity_id)
    climate_state = hass.states.get(after["hvac_living_room_climate"].entity_id)
    assert heating_state.attributes["min"] == 30.0 and heating_state.attributes["max"] == 40.0
    assert heating_state.attributes["mode"] == "box"
    assert cooling_state.attributes["min"] == 15.0 and cooling_state.attributes["max"] == 25.0
    assert cooling_state.attributes["mode"] == "box"
    assert fan_state.attributes["min"] == 0.0 and fan_state.attributes["max"] == 100.0
    assert climate_state.attributes["min_temp"] == 16.0 and climate_state.attributes["max_temp"] == 28.0

    form = await flow.async_init(entry.entry_id)
    values = form["data_schema"]({})
    assert values["heating_setpoint_min"] == 30.0 and values["heating_setpoint_max"] == 40.0
    assert values["cooling_setpoint_min"] == 15.0 and values["cooling_setpoint_max"] == 25.0
    assert values["room_target_min"] == 16.0 and values["room_target_max"] == 28.0

    bad = await flow.async_configure(form["flow_id"], user_input={**values, "heating_setpoint_max": 46.0})
    assert bad["errors"] == {"heating_setpoint_max": "heating_temp_out_of_range"}
    bad = await flow.async_configure(bad["flow_id"], user_input={**values, "room_target_min": 25.0, "room_target_max": 20.0})
    assert bad["errors"] == {"room_target_max": "min_not_less_than_max"}
    bad = await flow.async_configure(bad["flow_id"], user_input={**values, "room_target_min": 22.1, "room_target_max": 22.4})
    assert bad["errors"] == {
        "room_target_min": "invalid_temperature_step",
        "room_target_max": "invalid_temperature_step",
    }
    bad = await flow.async_configure(bad["flow_id"], user_input={**values, "heating_setpoint_min": 30.01, "heating_setpoint_max": 30.04})
    assert bad["errors"] == {
        "heating_setpoint_min": "invalid_temperature_step",
        "heating_setpoint_max": "invalid_temperature_step",
    }

    await flow.async_configure(bad["flow_id"], user_input={
        **values,
        "heating_setpoint_min": 26.5, "heating_setpoint_max": 43.5,
        "cooling_setpoint_min": 13.5, "cooling_setpoint_max": 28.5,
        "room_target_min": 12.5, "room_target_max": 30.5,
    })
    await hass.async_block_till_done()
    assert hass.states.get(after["hvac_heating_setpoint"].entity_id).attributes["min"] == 26.5
    assert hass.states.get(after["hvac_heating_setpoint"].entity_id).attributes["max"] == 43.5
    assert hass.states.get(after["hvac_cooling_setpoint"].entity_id).attributes["min"] == 13.5
    assert hass.states.get(after["hvac_cooling_setpoint"].entity_id).attributes["max"] == 28.5
    assert hass.states.get(after["hvac_living_room_climate"].entity_id).attributes["min_temp"] == 12.5
    assert hass.states.get(after["hvac_living_room_climate"].entity_id).attributes["max_temp"] == 30.5
    await hass.async_stop()
    print("HA registry, options reload, names, guardrails and user overrides passed")


if __name__ == "__main__":
    sys.addaudithook(block_network)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with TemporaryDirectory() as path, patch.object(pymodbus.client, "AsyncModbusTcpClient", FakeClient):
        asyncio.run(run(path))
