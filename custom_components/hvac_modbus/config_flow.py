"""Config flow for HVAC Modbus integration."""

import logging
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult

from .guardrails import (
    TEMPERATURE_OPTION_GROUPS,
    resolve_temperature_limits,
    validate_temperature_options,
)
from .registers import ROOMS, display_name, room_option
from .modbus import HVACModbusClient, HVACModbusError
from .const import (
    CONF_HOST,
    CONF_PORT,
    CONF_SLAVE_ID,
    CONF_SCAN_INTERVAL,
    DEFAULT_HOST,
    DEFAULT_PORT,
    DEFAULT_SLAVE_ID,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    TEMPERATURE_STEP,
)

try:
    from homeassistant.helpers.selector import (
        NumberSelector,
        NumberSelectorConfig,
        NumberSelectorMode,
    )
except ImportError:
    _TEMP_SELECTOR = None
else:
    if isinstance(NumberSelector, type) and isinstance(
        getattr(NumberSelectorMode, "BOX", None), str
    ):
        _TEMP_SELECTOR = NumberSelector(
            NumberSelectorConfig(
                step=TEMPERATURE_STEP,
                unit_of_measurement="°C",
                mode=NumberSelectorMode.BOX,
            )
        )
    else:
        _TEMP_SELECTOR = None

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST, default=DEFAULT_HOST): str,
        vol.Required(CONF_PORT, default=DEFAULT_PORT): int,
        vol.Required(CONF_SLAVE_ID, default=DEFAULT_SLAVE_ID): int,
        vol.Optional(CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL): int,
    }
)


async def validate_input(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    """Validate the user input allows us to connect."""
    client = HVACModbusClient(
        host=data[CONF_HOST],
        port=data[CONF_PORT],
        slave_id=data[CONF_SLAVE_ID],
    )
    
    try:
        connected = await client.test_connection()
    except Exception as err:
        await client.disconnect()
        raise ValueError(f"cannot_connect: {err}") from err
    finally:
        await client.disconnect()
    
    if not connected:
        raise ValueError("cannot_connect")
    
    return {"title": f"HVAC Modbus ({data[CONF_HOST]}:{data[CONF_PORT]})"}


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for HVAC Modbus."""

    VERSION = 2

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}
        
        if user_input is not None:
            try:
                info = await validate_input(self.hass, user_input)
            except ValueError as err:
                error_msg = str(err)
                if "cannot_connect" in error_msg:
                    errors["base"] = "cannot_connect"
                else:
                    errors["base"] = "unknown"
            except Exception:
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                return self.async_create_entry(title=info["title"], data=user_input)
        
        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Create the options flow."""
        return OptionsFlowHandler(config_entry)


class OptionsFlowHandler(config_entries.OptionsFlow):
    """Handle options flow for HVAC Modbus."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize options flow."""
        self._config_entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Keep options from other versions and validate the full effective map."""
        options = self._config_entry.options
        values = dict(options)
        errors = {}
        if user_input is not None:
            values.update(user_input)
            seen = set()
            for room_id in ROOMS:
                key = room_option(room_id)
                name = display_name(values, room_id).strip()
                if not name:
                    errors[key] = "empty_name"
                elif name.casefold() in seen:
                    errors[key] = "duplicate_name"
                seen.add(name.casefold())
                values[key] = name
            temp_values, temp_errors = validate_temperature_options(values)
            errors.update(temp_errors)
            values.update(temp_values)
            if not errors:
                return self.async_create_entry(title="", data=values)

        interval = self._config_entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        limits = resolve_temperature_limits(options)
        temp_validator = _TEMP_SELECTOR if _TEMP_SELECTOR is not None else vol.Coerce(float)
        fields = {
            vol.Optional(CONF_SCAN_INTERVAL, default=values.get(CONF_SCAN_INTERVAL, interval)):
                vol.All(int, vol.Range(min=1)),
        }
        for room_id in ROOMS:
            fields[vol.Required(room_option(room_id), default=display_name(values, room_id))] = str
        for spec in TEMPERATURE_OPTION_GROUPS:
            group_bounds = getattr(limits, spec.attr)
            for key, bound_default in (
                (spec.min_key, group_bounds.min_temp),
                (spec.max_key, group_bounds.max_temp),
            ):
                default_val = (
                    values[key]
                    if user_input is not None and key in values
                    else bound_default
                )
                fields[vol.Required(key, default=default_val)] = temp_validator
        return self.async_show_form(
            step_id="init", data_schema=vol.Schema(fields), errors=errors,
        )
