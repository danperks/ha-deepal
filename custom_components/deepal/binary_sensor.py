"""Binary sensors for Deepal vehicles."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import time
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import POWER_READY, _as_float, _as_int, door_locked
from .const import CONF_LOW_TYRE_PRESSURE_KPA, DEFAULT_LOW_TYRE_PRESSURE_KPA
from .coordinator import DeepalDataUpdateCoordinator
from .entity import DeepalEntity

WARNING_SETTLE_SECONDS = 60.0
LAMP_START_SECONDS = 10.0

_WARNING_SETTLE_KEYS = frozenset(
    {
        "tire_left_front_warning",
        "tire_right_front_warning",
        "tire_left_rear_warning",
        "tire_right_rear_warning",
        "tire_low_pressure",
    }
)
_PHEV_SUPPRESSED_WARNINGS = frozenset({"warning_coolant_temperature"})


def _path_value(data: dict[str, Any], path: tuple[str | int, ...]) -> Any:
    value: Any = data
    for key in path:
        if isinstance(key, int):
            if not isinstance(value, list) or len(value) <= key:
                return None
            value = value[key]
            continue
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _door(data: dict[str, Any]) -> dict[str, Any]:
    return data.get("door") or {}


def _charge(data: dict[str, Any]) -> dict[str, Any]:
    return data.get("charge") or {}


def _any_open(items: Any) -> bool | None:
    """Return True if any non-None entry is non-zero, False if all known are 0, else None."""
    if not isinstance(items, list):
        return None
    known = [value for value in items if value is not None]
    if not known:
        return None
    return any(value != 0 for value in known)


def _lamp_on(data: dict[str, Any], key: str) -> bool | None:
    """Return lamp state, treating ``3`` (unknown sentinel) as ``None``."""
    value = _path_value(data, ("lamp", key))
    if value is None:
        return None
    parsed = _as_int(value)
    if parsed == 3:
        return None
    if parsed is not None:
        return parsed != 0
    return bool(value)


def _warning_light(data: dict[str, Any], key: str, *, phev: bool = False) -> bool | None:
    if phev and key in _PHEV_SUPPRESSED_WARNINGS:
        return None
    lights = data.get("warningLights")
    if not isinstance(lights, dict) or key not in lights:
        return None
    power = _as_int(_path_value(data, ("vehicleStatus", "powerStatus")))
    if power is not None and power != POWER_READY:
        return False
    value = lights.get(key)
    if value is None:
        return None
    return bool(value)


def _is_charging(data: dict[str, Any]) -> bool | None:
    """Return whether the car is actively charging.

    S05 MQTT (``rawS05`` present) already normalizes ``chargeStatus`` so any
    non-zero value is charging. S07 REST uses 0 for idle, 1 for standby, and
    6 for charging. A finite ``remainChargeTime`` strictly between 0 and 8000
    is also a live S07 charge.
    """
    charge = _charge(data)
    status = charge.get("chargeStatus")
    if "rawS05" in data:
        return (status != 0) if status is not None else None
    if status == 6:
        return True
    remain = _as_float(charge.get("remainChargeTime"))
    if remain is not None and 0 < remain < 8000:
        return True
    if (
        status is None
        and remain is None
        and charge.get("acChargeCurrent") is None
        and charge.get("dcChargeCurrent") is None
    ):
        return None
    return False


def _charge_cable_connected(data: dict[str, Any]) -> bool | None:
    """Return whether a charge cable is plugged in.

    Active charging implies a cable. S07 standby (``chargeStatus`` 1) does not,
    so an unplugged car is not reported as connected.
    """
    if _is_charging(data) is True:
        return True
    charge_connection = _charge(data).get("chargeConStatus")
    if charge_connection is None:
        return None
    return charge_connection not in (0, 1)


def _dc_charge_gun_connected(data: dict[str, Any]) -> bool | None:
    """Return whether the DC gun is connected.

    S05 MQTT uses 0 for connected. On S07 REST the field stays at 1 whether or
    not a cable is plugged, so only an explicit 0 is connected.
    """
    status = _charge(data).get("dcChargeGunConnectStatus")
    if "rawS05" in data:
        return (status == 0) if status is not None else None
    if status == 0:
        return True
    return None


def _tire_warning(data: dict[str, Any], wheel: str) -> bool | None:
    """Return whether one wheel's pressure warning is active."""
    warning = _path_value(data, ("tire", wheel, "warning"))
    if warning is None:
        return None
    parsed = _as_int(warning)
    if parsed is None:
        return None
    return parsed != 0


def _any_tire_below_threshold(data: dict[str, Any], threshold_kpa: float) -> bool | None:
    tire = data.get("tire") or {}
    pressures: list[float] = []
    for wheel in ("leftFront", "rightFront", "leftBack", "rightBack"):
        value = _as_float(_path_value(tire, (wheel, "pressure")))
        if value is not None and value > 0:
            pressures.append(value)
    if not pressures:
        return None
    return any(pressure < threshold_kpa for pressure in pressures)


def _charge_schedule(data: dict[str, Any]) -> dict[str, Any]:
    plans = _path_value(data, ("charge", "chargePlanList"))
    if not isinstance(plans, list) or not plans:
        return {}
    first_plan = plans[0]
    return first_plan if isinstance(first_plan, dict) else {}


def _charge_schedule_enabled(data: dict[str, Any]) -> bool | None:
    plan = _charge_schedule(data)
    if not plan:
        return None
    return bool(plan.get("startSwitch") or plan.get("endSwitch"))


@dataclass(frozen=True, kw_only=True)
class DeepalBinarySensorDescription(BinarySensorEntityDescription):
    value_fn: Callable[[dict[str, Any]], bool | None]


BINARY_SENSOR_NAMES = {
    "any_door_open": "Any door open",
    "front_left_door_open": "Front left door open",
    "front_right_door_open": "Front right door open",
    "rear_left_door_open": "Rear left door open",
    "rear_right_door_open": "Rear right door open",
    "trunk_open": "Trunk open",
    "driver_door_locked": "Driver door locked",
    "passenger_door_locked": "Passenger door locked",
    "front_left_window_open": "Front left window open",
    "front_right_window_open": "Front right window open",
    "rear_left_window_open": "Rear left window open",
    "rear_right_window_open": "Rear right window open",
    "charge_cable_connected": "Charge cable connected",
    "dc_charge_gun_connected": "DC charge gun connected",
    "charging": "Charging",
    "charge_schedule_enabled": "Charge schedule enabled",
    "defrost_on": "Defrost on",
    "connected": "Vehicle connected",
    "engine_on": "Engine on",
    "high_beam_on": "High beam on",
    "low_beam_on": "Low beam on",
    "position_lamp_on": "Position lamp on",
    "left_turn_signal_on": "Left turn signal on",
    "right_turn_signal_on": "Right turn signal on",
    "driver_seat_heater_on": "Driver seat heater on",
    "front_passenger_seat_heater_on": "Front passenger seat heater on",
    "driver_seat_ventilation_on": "Driver seat ventilation on",
    "front_passenger_seat_ventilation_on": "Front passenger seat ventilation on",
    "tire_left_front_warning": "Left front tire pressure warning",
    "tire_right_front_warning": "Right front tire pressure warning",
    "tire_left_rear_warning": "Left rear tire pressure warning",
    "tire_right_rear_warning": "Right rear tire pressure warning",
    # Additive data-gated binary sensors
    "any_window_open": "Any window open",
    "hood": "Hood open",
    "front_fog_lamp": "Front fog lamp on",
    "rear_fog_lamp": "Rear fog lamp on",
    "air_recirculation": "Air recirculation",
    "charge_flap": "Charge flap open",
    "key_battery_low": "Key battery low",
    "tire_low_pressure": "Low tire pressure",
    "awake": "Vehicle awake",
    "warning_12v_battery": "12V battery warning",
    "warning_tpms": "TPMS warning",
    "warning_brake_fluid": "Brake fluid warning",
    "warning_brake": "Brake warning",
    "warning_power_limit": "Power limit warning",
    "warning_power_system": "Power system warning",
    "warning_traction_battery_low": "Traction battery low warning",
    "warning_coolant_temperature": "Coolant temperature warning",
    "warning_airbag": "Airbag warning",
    "warning_abs": "ABS warning",
    "warning_eps": "EPS warning",
}

_WARNING_LIGHT_KEYS = (
    "warning_12v_battery",
    "warning_tpms",
    "warning_brake_fluid",
    "warning_brake",
    "warning_power_limit",
    "warning_power_system",
    "warning_traction_battery_low",
    "warning_coolant_temperature",
    "warning_airbag",
    "warning_abs",
    "warning_eps",
)


BINARY_SENSORS: tuple[DeepalBinarySensorDescription, ...] = (
    DeepalBinarySensorDescription(
        key="any_door_open",
        translation_key="any_door_open",
        device_class=BinarySensorDeviceClass.DOOR,
        value_fn=lambda data: _any_open(_door(data).get("doors")),
    ),
    DeepalBinarySensorDescription(
        key="front_left_door_open",
        translation_key="front_left_door_open",
        device_class=BinarySensorDeviceClass.DOOR,
        value_fn=lambda data: _path_value(data, ("door", "doors", 0)) != 0 if _path_value(data, ("door", "doors", 0)) is not None else None,
    ),
    DeepalBinarySensorDescription(
        key="front_right_door_open",
        translation_key="front_right_door_open",
        device_class=BinarySensorDeviceClass.DOOR,
        value_fn=lambda data: _path_value(data, ("door", "doors", 1)) != 0 if _path_value(data, ("door", "doors", 1)) is not None else None,
    ),
    DeepalBinarySensorDescription(
        key="rear_left_door_open",
        translation_key="rear_left_door_open",
        device_class=BinarySensorDeviceClass.DOOR,
        value_fn=lambda data: _path_value(data, ("door", "doors", 2)) != 0 if _path_value(data, ("door", "doors", 2)) is not None else None,
    ),
    DeepalBinarySensorDescription(
        key="rear_right_door_open",
        translation_key="rear_right_door_open",
        device_class=BinarySensorDeviceClass.DOOR,
        value_fn=lambda data: _path_value(data, ("door", "doors", 3)) != 0 if _path_value(data, ("door", "doors", 3)) is not None else None,
    ),
    DeepalBinarySensorDescription(
        key="trunk_open",
        translation_key="trunk_open",
        device_class=BinarySensorDeviceClass.DOOR,
        value_fn=lambda data: (_door(data).get("trunk") != 0) if _door(data).get("trunk") is not None else None,
    ),
    DeepalBinarySensorDescription(
        key="driver_door_locked",
        translation_key="driver_door_locked",
        value_fn=lambda data: door_locked(_door(data).get("driverLock")),
    ),
    DeepalBinarySensorDescription(
        key="passenger_door_locked",
        translation_key="passenger_door_locked",
        value_fn=lambda data: door_locked(_door(data).get("passengerLock")),
    ),
    DeepalBinarySensorDescription(
        key="front_left_window_open",
        translation_key="front_left_window_open",
        device_class=BinarySensorDeviceClass.WINDOW,
        value_fn=lambda data: _path_value(data, ("window", "windows", 0)) != 0 if _path_value(data, ("window", "windows", 0)) is not None else None,
    ),
    DeepalBinarySensorDescription(
        key="front_right_window_open",
        translation_key="front_right_window_open",
        device_class=BinarySensorDeviceClass.WINDOW,
        value_fn=lambda data: _path_value(data, ("window", "windows", 1)) != 0 if _path_value(data, ("window", "windows", 1)) is not None else None,
    ),
    DeepalBinarySensorDescription(
        key="rear_left_window_open",
        translation_key="rear_left_window_open",
        device_class=BinarySensorDeviceClass.WINDOW,
        value_fn=lambda data: _path_value(data, ("window", "windows", 2)) != 0 if _path_value(data, ("window", "windows", 2)) is not None else None,
    ),
    DeepalBinarySensorDescription(
        key="rear_right_window_open",
        translation_key="rear_right_window_open",
        device_class=BinarySensorDeviceClass.WINDOW,
        value_fn=lambda data: _path_value(data, ("window", "windows", 3)) != 0 if _path_value(data, ("window", "windows", 3)) is not None else None,
    ),
    DeepalBinarySensorDescription(
        key="charge_cable_connected",
        translation_key="charge_cable_connected",
        device_class=BinarySensorDeviceClass.PLUG,
        value_fn=_charge_cable_connected,
    ),
    DeepalBinarySensorDescription(
        key="dc_charge_gun_connected",
        translation_key="dc_charge_gun_connected",
        device_class=BinarySensorDeviceClass.PLUG,
        value_fn=_dc_charge_gun_connected,
    ),
    DeepalBinarySensorDescription(
        key="charging",
        translation_key="charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        value_fn=_is_charging,
    ),
    DeepalBinarySensorDescription(
        key="charge_schedule_enabled",
        translation_key="charge_schedule_enabled",
        value_fn=_charge_schedule_enabled,
    ),
    DeepalBinarySensorDescription(
        key="defrost_on",
        translation_key="defrost_on",
        value_fn=lambda data: _path_value(data, ("hvac", "defrostStatus")) != 0 if _path_value(data, ("hvac", "defrostStatus")) is not None else None,
    ),
    DeepalBinarySensorDescription(
        key="connected",
        translation_key="connected",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _path_value(data, ("vehicleStatus", "connectStatus")) == 1 if _path_value(data, ("vehicleStatus", "connectStatus")) is not None else None,
    ),
    DeepalBinarySensorDescription(
        key="engine_on",
        translation_key="engine_on",
        value_fn=lambda data: _path_value(data, ("vehicleStatus", "engineSts")) != 0 if _path_value(data, ("vehicleStatus", "engineSts")) is not None else None,
    ),
    DeepalBinarySensorDescription(
        key="high_beam_on",
        translation_key="high_beam_on",
        device_class=BinarySensorDeviceClass.LIGHT,
        value_fn=lambda data: _lamp_on(data, "highBeam"),
    ),
    DeepalBinarySensorDescription(
        key="low_beam_on",
        translation_key="low_beam_on",
        device_class=BinarySensorDeviceClass.LIGHT,
        value_fn=lambda data: _lamp_on(data, "lowBeam"),
    ),
    DeepalBinarySensorDescription(
        key="position_lamp_on",
        translation_key="position_lamp_on",
        device_class=BinarySensorDeviceClass.LIGHT,
        value_fn=lambda data: _lamp_on(data, "positionLamp"),
    ),
    DeepalBinarySensorDescription(
        key="left_turn_signal_on",
        translation_key="left_turn_signal_on",
        device_class=BinarySensorDeviceClass.LIGHT,
        value_fn=lambda data: _lamp_on(data, "leftTurn"),
    ),
    DeepalBinarySensorDescription(
        key="right_turn_signal_on",
        translation_key="right_turn_signal_on",
        device_class=BinarySensorDeviceClass.LIGHT,
        value_fn=lambda data: _lamp_on(data, "rightTurn"),
    ),
    DeepalBinarySensorDescription(
        key="driver_seat_heater_on",
        translation_key="driver_seat_heater_on",
        value_fn=lambda data: _path_value(data, ("seat", "rightFront", "heatStatus")) != 0 if _path_value(data, ("seat", "rightFront", "heatStatus")) is not None else None,
    ),
    DeepalBinarySensorDescription(
        key="front_passenger_seat_heater_on",
        translation_key="front_passenger_seat_heater_on",
        value_fn=lambda data: _path_value(data, ("seat", "leftFront", "heatStatus")) != 0 if _path_value(data, ("seat", "leftFront", "heatStatus")) is not None else None,
    ),
    DeepalBinarySensorDescription(
        key="driver_seat_ventilation_on",
        translation_key="driver_seat_ventilation_on",
        value_fn=lambda data: _path_value(data, ("seat", "rightFront", "ventStatus")) != 0 if _path_value(data, ("seat", "rightFront", "ventStatus")) is not None else None,
    ),
    DeepalBinarySensorDescription(
        key="front_passenger_seat_ventilation_on",
        translation_key="front_passenger_seat_ventilation_on",
        value_fn=lambda data: _path_value(data, ("seat", "leftFront", "ventStatus")) != 0 if _path_value(data, ("seat", "leftFront", "ventStatus")) is not None else None,
    ),
    DeepalBinarySensorDescription(
        key="tire_left_front_warning",
        translation_key="tire_left_front_warning",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda data: _tire_warning(data, "leftFront"),
    ),
    DeepalBinarySensorDescription(
        key="tire_right_front_warning",
        translation_key="tire_right_front_warning",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda data: _tire_warning(data, "rightFront"),
    ),
    DeepalBinarySensorDescription(
        key="tire_left_rear_warning",
        translation_key="tire_left_rear_warning",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda data: _tire_warning(data, "leftBack"),
    ),
    DeepalBinarySensorDescription(
        key="tire_right_rear_warning",
        translation_key="tire_right_rear_warning",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda data: _tire_warning(data, "rightBack"),
    ),
)

DATA_GATED_BINARY_SENSORS: tuple[DeepalBinarySensorDescription, ...] = (
    DeepalBinarySensorDescription(
        key="any_window_open",
        translation_key="any_window_open",
        device_class=BinarySensorDeviceClass.WINDOW,
        value_fn=lambda data: _any_open((data.get("window") or {}).get("windows")),
    ),
    DeepalBinarySensorDescription(
        key="hood",
        translation_key="hood",
        device_class=BinarySensorDeviceClass.DOOR,
        value_fn=lambda data: (_door(data).get("hood") != 0) if _door(data).get("hood") is not None else None,
    ),
    DeepalBinarySensorDescription(
        key="front_fog_lamp",
        translation_key="front_fog_lamp",
        device_class=BinarySensorDeviceClass.LIGHT,
        value_fn=lambda data: _lamp_on(data, "frontFogLamp"),
    ),
    DeepalBinarySensorDescription(
        key="rear_fog_lamp",
        translation_key="rear_fog_lamp",
        device_class=BinarySensorDeviceClass.LIGHT,
        value_fn=lambda data: _lamp_on(data, "rearFogLamp"),
    ),
    DeepalBinarySensorDescription(
        key="air_recirculation",
        translation_key="air_recirculation",
        value_fn=lambda data: (
            bool(_path_value(data, ("hvac", "recirculation")))
            if _path_value(data, ("hvac", "recirculation")) is not None
            else None
        ),
    ),
    DeepalBinarySensorDescription(
        key="charge_flap",
        translation_key="charge_flap",
        device_class=BinarySensorDeviceClass.OPENING,
        value_fn=lambda data: (
            (_charge(data).get("chargeFlap") != 0)
            if _charge(data).get("chargeFlap") is not None
            else None
        ),
    ),
    DeepalBinarySensorDescription(
        key="key_battery_low",
        translation_key="key_battery_low",
        device_class=BinarySensorDeviceClass.BATTERY,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: (
            bool(_path_value(data, ("vehicleStatus", "keyLowPower")))
            if _path_value(data, ("vehicleStatus", "keyLowPower")) is not None
            else None
        ),
    ),
)


def _is_phev(coordinator: DeepalDataUpdateCoordinator) -> bool:
    condition = (coordinator.data or {}).get("condition") or {}
    return isinstance(condition.get("fuel"), dict) and any(
        value is not None for value in condition["fuel"].values()
    )


def _warning_description(key: str, *, phev: bool) -> DeepalBinarySensorDescription:
    def _value(data: dict[str, Any]) -> bool | None:
        return _warning_light(data, key, phev=phev)

    return DeepalBinarySensorDescription(
        key=key,
        translation_key=key,
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_value,
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: DeepalDataUpdateCoordinator = entry.runtime_data
    added_dynamic: set[str] = set()

    def _new_dynamic_entities() -> list[BinarySensorEntity]:
        condition = (coordinator.data or {}).get("condition") or {}
        if not isinstance(condition, dict):
            condition = {}
        entities: list[BinarySensorEntity] = []
        for description in DATA_GATED_BINARY_SENSORS:
            if description.key in added_dynamic:
                continue
            if description.value_fn(condition) is not None:
                added_dynamic.add(description.key)
                entities.append(DeepalBinarySensor(coordinator, description))
        if "tire_low_pressure" not in added_dynamic and _any_tire_below_threshold(condition, DEFAULT_LOW_TYRE_PRESSURE_KPA) is not None:
            added_dynamic.add("tire_low_pressure")
            entities.append(DeepalLowTirePressureSensor(coordinator))
        if "awake" not in added_dynamic and getattr(coordinator, "car_awake", None) is not None:
            added_dynamic.add("awake")
            entities.append(DeepalAwakeBinarySensor(coordinator))
        phev = _is_phev(coordinator)
        lights = condition.get("warningLights")
        if isinstance(lights, dict):
            for key in _WARNING_LIGHT_KEYS:
                if key in added_dynamic:
                    continue
                if phev and key in _PHEV_SUPPRESSED_WARNINGS:
                    continue
                if key in lights:
                    added_dynamic.add(key)
                    entities.append(DeepalBinarySensor(coordinator, _warning_description(key, phev=phev)))
        return entities

    async_add_entities(
        [
            *(DeepalBinarySensor(coordinator, description) for description in BINARY_SENSORS),
            *_new_dynamic_entities(),
        ]
    )

    @callback
    def _async_add_dynamic() -> None:
        entities = _new_dynamic_entities()
        if entities:
            async_add_entities(entities)

    entry.async_on_unload(coordinator.async_add_listener(_async_add_dynamic))


class DeepalBinarySensor(DeepalEntity, BinarySensorEntity):
    """Deepal binary sensor."""

    entity_description: DeepalBinarySensorDescription

    def __init__(self, coordinator: DeepalDataUpdateCoordinator, description: DeepalBinarySensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description
        self._attr_name = BINARY_SENSOR_NAMES.get(description.key)
        self._settle_since: float | None = None
        self._settled_on = False

    def _settle_window(self) -> float:
        key = self.entity_description.key
        if key in _WARNING_SETTLE_KEYS or key.startswith("warning_"):
            return WARNING_SETTLE_SECONDS
        if key == "position_lamp_on":
            return LAMP_START_SECONDS
        return 0.0

    def _apply_settle(self, raw: bool | None) -> bool | None:
        window = self._settle_window()
        if window <= 0 or raw is None:
            if raw is not None:
                self._settled_on = raw
                self._settle_since = None
            return raw
        now = time.monotonic()
        if not raw:
            self._settle_since = None
            self._settled_on = False
            return False
        if self._settled_on:
            return True
        if self._settle_since is None:
            self._settle_since = now
            return False
        if now - self._settle_since >= window:
            self._settled_on = True
            return True
        return False

    @property
    def is_on(self) -> bool | None:
        return self._apply_settle(self.entity_description.value_fn(self.condition))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.key != "charge_schedule_enabled":
            return None
        plan = _charge_schedule(self.condition)
        return {
            "plan_id": plan.get("planId"),
            "start_time": plan.get("startTime"),
            "end_time": plan.get("endTime"),
            "start_switch": plan.get("startSwitch"),
            "end_switch": plan.get("endSwitch"),
            "is_valid": plan.get("isValid"),
            "weeks": plan.get("weeks"),
            "time_zone": plan.get("timeZone"),
            "time_format": plan.get("timeFormat"),
            "plan_type": plan.get("planType"),
            "send_time": plan.get("sendTime"),
        }


class DeepalLowTirePressureSensor(DeepalEntity, BinarySensorEntity):
    """True when any tire reports a pressure below the configured threshold."""

    _attr_translation_key = "tire_low_pressure"
    _attr_name = BINARY_SENSOR_NAMES["tire_low_pressure"]
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: DeepalDataUpdateCoordinator) -> None:
        super().__init__(coordinator, "tire_low_pressure")
        self._settle_since: float | None = None
        self._settled_on = False

    def _threshold(self) -> float:
        entry = getattr(self.coordinator, "config_entry", None)
        options = getattr(entry, "options", None) or {}
        value = _as_float(options.get(CONF_LOW_TYRE_PRESSURE_KPA))
        return value if value is not None and value > 0 else float(DEFAULT_LOW_TYRE_PRESSURE_KPA)

    @property
    def is_on(self) -> bool | None:
        raw = _any_tire_below_threshold(self.condition, self._threshold())
        if raw is None:
            return None
        now = time.monotonic()
        if not raw:
            self._settle_since = None
            self._settled_on = False
            return False
        if self._settled_on:
            return True
        if self._settle_since is None:
            self._settle_since = now
            return False
        if now - self._settle_since >= WARNING_SETTLE_SECONDS:
            self._settled_on = True
            return True
        return False

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"threshold_kpa": self._threshold()}


class DeepalAwakeBinarySensor(DeepalEntity, BinarySensorEntity):
    """Diagnostic sensor showing whether the vehicle is currently awake."""

    _attr_translation_key = "awake"
    _attr_name = BINARY_SENSOR_NAMES["awake"]
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: DeepalDataUpdateCoordinator) -> None:
        super().__init__(coordinator, "awake")

    @property
    def is_on(self) -> bool | None:
        return getattr(self.coordinator, "car_awake", None)
