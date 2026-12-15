"""Constants for the HVAC Modbus integration."""

DOMAIN = "hvac_modbus"

# Configuration keys
CONF_HOST = "host"
CONF_PORT = "port"
CONF_SLAVE_ID = "slave_id"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_HEATING_MIN_TEMP = "heating_setpoint_min"
CONF_HEATING_MAX_TEMP = "heating_setpoint_max"
CONF_COOLING_MIN_TEMP = "cooling_setpoint_min"
CONF_COOLING_MAX_TEMP = "cooling_setpoint_max"
CONF_ROOM_MIN_TEMP = "room_target_min"
CONF_ROOM_MAX_TEMP = "room_target_max"

# Default values
DEFAULT_HOST = "192.168.110.200"
DEFAULT_PORT = 502
DEFAULT_SLAVE_ID = 1
DEFAULT_SCAN_INTERVAL = 30

# Temperature guardrail defaults and hard boundaries (°C)
DEFAULT_HEATING_MIN_TEMP = 30.0
DEFAULT_HEATING_MAX_TEMP = 40.0
DEFAULT_COOLING_MIN_TEMP = 15.0
DEFAULT_COOLING_MAX_TEMP = 25.0
DEFAULT_ROOM_MIN_TEMP = 16.0
DEFAULT_ROOM_MAX_TEMP = 28.0

HARD_HEATING_MIN_TEMP = 25.0
HARD_HEATING_MAX_TEMP = 45.0
HARD_COOLING_MIN_TEMP = 12.0
HARD_COOLING_MAX_TEMP = 30.0
HARD_ROOM_MIN_TEMP = 10.0
HARD_ROOM_MAX_TEMP = 32.0

TEMPERATURE_STEP = 0.5

# Room IDs
ROOM_IDS = ["living_room", "master_bedroom", "second_bedroom", "study_room"]

# Room names (Chinese to English mapping)
ROOM_NAMES = {
    "living_room": "客厅",
    "master_bedroom": "主卧",
    "second_bedroom": "次卧",
    "study_room": "书房",
}

# Run mode mapping
RUN_MODES = {
    1: "制冷",
    2: "制热",
    3: "通风",
    4: "除湿",
}

RUN_MODE_REVERSE = {v: k for k, v in RUN_MODES.items()}

# Register addresses for direct access
REGISTER_ADDRESSES = {
    "system_power": 1033,
    "home_mode": 1034,
    "run_mode": 1041,
    "fan_speed": 1047,
    "kitchen_radiant": 1133,
    "humidifier": 1168,
    "heating_setpoint": 1062,
    "cooling_setpoint": 1066,
}
