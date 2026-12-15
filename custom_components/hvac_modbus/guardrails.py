"""Temperature guardrail definitions and validation helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import logging
import math
from typing import Any

from .const import (
    CONF_COOLING_MAX_TEMP,
    CONF_COOLING_MIN_TEMP,
    CONF_HEATING_MAX_TEMP,
    CONF_HEATING_MIN_TEMP,
    CONF_ROOM_MAX_TEMP,
    CONF_ROOM_MIN_TEMP,
    DEFAULT_COOLING_MAX_TEMP,
    DEFAULT_COOLING_MIN_TEMP,
    DEFAULT_HEATING_MAX_TEMP,
    DEFAULT_HEATING_MIN_TEMP,
    DEFAULT_ROOM_MAX_TEMP,
    DEFAULT_ROOM_MIN_TEMP,
    HARD_COOLING_MAX_TEMP,
    HARD_COOLING_MIN_TEMP,
    HARD_HEATING_MAX_TEMP,
    HARD_HEATING_MIN_TEMP,
    HARD_ROOM_MAX_TEMP,
    HARD_ROOM_MIN_TEMP,
    TEMPERATURE_STEP,
)
from .registers import ROOMS, scale_value

_LOGGER = logging.getLogger(__name__)

HEATING_SETPOINT_ADDRESS = 1062
COOLING_SETPOINT_ADDRESS = 1066
ROOM_SETPOINT_ADDRESSES = frozenset(room["setpoint"] for room in ROOMS.values())
TEMPERATURE_WRITE_ADDRESSES = (
    frozenset({HEATING_SETPOINT_ADDRESS, COOLING_SETPOINT_ADDRESS})
    | ROOM_SETPOINT_ADDRESSES
)


@dataclass(frozen=True)
class TemperatureBounds:
    """Closed temperature interval [min_temp, max_temp] in °C."""

    min_temp: float
    max_temp: float


@dataclass(frozen=True)
class TemperatureLimits:
    """Resolved temperature guardrail bounds for all writable temperature targets."""

    heating: TemperatureBounds = TemperatureBounds(
        DEFAULT_HEATING_MIN_TEMP, DEFAULT_HEATING_MAX_TEMP
    )
    cooling: TemperatureBounds = TemperatureBounds(
        DEFAULT_COOLING_MIN_TEMP, DEFAULT_COOLING_MAX_TEMP
    )
    room: TemperatureBounds = TemperatureBounds(
        DEFAULT_ROOM_MIN_TEMP, DEFAULT_ROOM_MAX_TEMP
    )

    def bounds_for_register(self, address: int) -> TemperatureBounds | None:
        """Return active temperature bounds for a writable temperature register."""
        if address == HEATING_SETPOINT_ADDRESS:
            return self.heating
        if address == COOLING_SETPOINT_ADDRESS:
            return self.cooling
        if address in ROOM_SETPOINT_ADDRESSES:
            return self.room
        return None


@dataclass(frozen=True)
class _TemperatureOptionGroup:
    """Specification for one configurable temperature guardrail group."""

    attr: str
    min_key: str
    max_key: str
    default_min: float
    default_max: float
    hard_min: float
    hard_max: float
    range_error_key: str


TEMPERATURE_OPTION_GROUPS: tuple[_TemperatureOptionGroup, ...] = (
    _TemperatureOptionGroup(
        attr="heating",
        min_key=CONF_HEATING_MIN_TEMP,
        max_key=CONF_HEATING_MAX_TEMP,
        default_min=DEFAULT_HEATING_MIN_TEMP,
        default_max=DEFAULT_HEATING_MAX_TEMP,
        hard_min=HARD_HEATING_MIN_TEMP,
        hard_max=HARD_HEATING_MAX_TEMP,
        range_error_key="heating_temp_out_of_range",
    ),
    _TemperatureOptionGroup(
        attr="cooling",
        min_key=CONF_COOLING_MIN_TEMP,
        max_key=CONF_COOLING_MAX_TEMP,
        default_min=DEFAULT_COOLING_MIN_TEMP,
        default_max=DEFAULT_COOLING_MAX_TEMP,
        hard_min=HARD_COOLING_MIN_TEMP,
        hard_max=HARD_COOLING_MAX_TEMP,
        range_error_key="cooling_temp_out_of_range",
    ),
    _TemperatureOptionGroup(
        attr="room",
        min_key=CONF_ROOM_MIN_TEMP,
        max_key=CONF_ROOM_MAX_TEMP,
        default_min=DEFAULT_ROOM_MIN_TEMP,
        default_max=DEFAULT_ROOM_MAX_TEMP,
        hard_min=HARD_ROOM_MIN_TEMP,
        hard_max=HARD_ROOM_MAX_TEMP,
        range_error_key="room_temp_out_of_range",
    ),
)


def _parse_finite_float(value: Any, *, allow_str: bool = False) -> float | None:
    """Parse value as a finite float, rejecting booleans, None, NaN, inf, and overflows."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            parsed = float(value)
        except OverflowError:
            return None
    elif allow_str and isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            parsed = float(stripped)
        except (ValueError, OverflowError):
            return None
    else:
        return None
    return parsed if math.isfinite(parsed) else None


def _snap_temperature_step(value: float) -> float | None:
    """Return value snapped to the 0.5°C grid if aligned within float tolerance."""
    steps = value / TEMPERATURE_STEP
    nearest = round(steps)
    if not math.isclose(steps, nearest, rel_tol=0.0, abs_tol=1e-6):
        return None
    return nearest * TEMPERATURE_STEP


def _validate_group_bounds(
    options: Mapping[str, Any],
    spec: _TemperatureOptionGroup,
    *,
    allow_str: bool,
) -> tuple[TemperatureBounds | None, dict[str, str]]:
    """Validate one guardrail group against hard limits, 0.5°C grid, and min < max."""
    errors: dict[str, str] = {}
    raw_min = options.get(spec.min_key, spec.default_min)
    raw_max = options.get(spec.max_key, spec.default_max)

    parsed_values: dict[str, float] = {}
    for key, raw_val in ((spec.min_key, raw_min), (spec.max_key, raw_max)):
        parsed = _parse_finite_float(raw_val, allow_str=allow_str)
        if parsed is None:
            errors[key] = "invalid_temperature"
        elif parsed < spec.hard_min or parsed > spec.hard_max:
            errors[key] = spec.range_error_key
        else:
            snapped = _snap_temperature_step(parsed)
            if snapped is None:
                errors[key] = "invalid_temperature_step"
            else:
                parsed_values[key] = snapped

    if errors:
        return None, errors

    min_val = parsed_values[spec.min_key]
    max_val = parsed_values[spec.max_key]
    if min_val >= max_val:
        errors[spec.max_key] = "min_not_less_than_max"
        return None, errors

    return TemperatureBounds(min_val, max_val), {}


def validate_temperature_options(
    options: Mapping[str, Any],
) -> tuple[dict[str, float], dict[str, str]]:
    """Validate temperature guardrail options for Options Flow submission."""
    normalized: dict[str, float] = {}
    errors: dict[str, str] = {}
    for spec in TEMPERATURE_OPTION_GROUPS:
        bounds, group_errors = _validate_group_bounds(options, spec, allow_str=True)
        if group_errors:
            errors.update(group_errors)
        elif bounds is not None:
            normalized[spec.min_key] = bounds.min_temp
            normalized[spec.max_key] = bounds.max_temp
    return normalized, errors


def resolve_temperature_limits(
    options: Mapping[str, Any] | None,
) -> TemperatureLimits:
    """Resolve effective temperature limits from config entry options with safe fallbacks."""
    if not options:
        return TemperatureLimits()

    resolved: dict[str, TemperatureBounds] = {}
    for spec in TEMPERATURE_OPTION_GROUPS:
        bounds, group_errors = _validate_group_bounds(options, spec, allow_str=False)
        if bounds is not None:
            resolved[spec.attr] = bounds
        else:
            _LOGGER.warning(
                "Invalid stored %s temperature bounds (%s); falling back to defaults %.1f–%.1f°C",
                spec.attr,
                ", ".join(f"{k}={v}" for k, v in group_errors.items()),
                spec.default_min,
                spec.default_max,
            )
            resolved[spec.attr] = TemperatureBounds(spec.default_min, spec.default_max)

    return TemperatureLimits(**resolved)


def validate_temperature_value(
    value: Any,
    bounds: TemperatureBounds,
    *,
    target: str,
    logger: logging.Logger | None = None,
) -> float:
    """Validate a temperature setpoint in °C before sending Modbus writes."""
    log = logger or _LOGGER
    parsed = _parse_finite_float(value, allow_str=False)
    if parsed is None:
        log.warning(
            "Rejected invalid temperature %r for %s (allowed %.1f–%.1f°C)",
            value,
            target,
            bounds.min_temp,
            bounds.max_temp,
        )
        raise ValueError(
            f"Invalid temperature {value!r} for {target}; "
            f"expected finite °C within {bounds.min_temp:.1f}–{bounds.max_temp:.1f}°C"
        )
    if parsed < bounds.min_temp or parsed > bounds.max_temp:
        log.warning(
            "Rejected out-of-range temperature %.2f°C for %s (allowed %.1f–%.1f°C)",
            parsed,
            target,
            bounds.min_temp,
            bounds.max_temp,
        )
        raise ValueError(
            f"Temperature {parsed:.1f}°C for {target} is outside allowed range "
            f"{bounds.min_temp:.1f}–{bounds.max_temp:.1f}°C"
        )
    return parsed


def validate_temperature_register_write(
    address: int,
    raw_value: Any,
    limits: TemperatureLimits,
    *,
    logger: logging.Logger | None = None,
) -> None:
    """Validate raw uint16 register writes targeting temperature setpoints."""
    bounds = limits.bounds_for_register(address)
    if bounds is None:
        return

    log = logger or _LOGGER
    if isinstance(raw_value, bool) or not isinstance(raw_value, int) or not 0 <= raw_value <= 0xFFFF:
        log.warning(
            "Rejected invalid raw register value %r for temperature address %s (allowed %.1f–%.1f°C)",
            raw_value,
            address,
            bounds.min_temp,
            bounds.max_temp,
        )
        raise ValueError(
            f"Invalid raw value {raw_value!r} for temperature register {address}; "
            f"expected uint16 within {bounds.min_temp:.1f}–{bounds.max_temp:.1f}°C"
        )

    decoded = round(scale_value(raw_value, address), 4)
    if not math.isfinite(decoded) or decoded < bounds.min_temp or decoded > bounds.max_temp:
        log.warning(
            "Rejected out-of-range write to register %s: raw=%s (%.2f°C), allowed %.1f–%.1f°C",
            address,
            raw_value,
            decoded,
            bounds.min_temp,
            bounds.max_temp,
        )
        raise ValueError(
            f"Register {address} value {decoded:.1f}°C (raw {raw_value}) is outside allowed range "
            f"{bounds.min_temp:.1f}–{bounds.max_temp:.1f}°C"
        )


def get_entity_validation_error_type() -> type[Exception]:
    """Return ServiceValidationError when Home Assistant is available, else ValueError."""
    try:
        from homeassistant.exceptions import ServiceValidationError
    except ImportError:
        return ValueError
    if isinstance(ServiceValidationError, type) and issubclass(
        ServiceValidationError, Exception
    ):
        return ServiceValidationError
    return ValueError
