"""Sensors for Deepal vehicles."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import math
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    MATCH_ALL,
    PERCENTAGE,
    UnitOfElectricPotential,
    UnitOfLength,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfVolume,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .api import _as_float, _as_int, cabin_humidity_percent, normalize_condition_fuel, remaining_charge_minutes
from .const import short_firmware_version
from .coordinator import DeepalDataUpdateCoordinator
from .entity import DeepalEntity

_FINISH_TIME_STEP_SECONDS = 180
_CHARGING_TYPES = ("none", "ac", "dc")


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


def _temp_value(data: dict[str, Any], path: tuple[str | int, ...]) -> float | None:
    value = _path_value(data, path)
    return (value / 10) if isinstance(value, int | float) else None


def _millis_to_datetime(value: Any) -> datetime | None:
    try:
        millis = int(value)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(millis / 1000, UTC)


def _charge_schedule(data: dict[str, Any]) -> dict[str, Any]:
    plans = _path_value(data, ("charge", "chargePlanList"))
    if not isinstance(plans, list) or not plans:
        return {}
    first_plan = plans[0]
    return first_plan if isinstance(first_plan, dict) else {}


def _format_hhmm(value: Any) -> str | None:
    if value is None:
        return None
    raw = str(value).zfill(4)
    if len(raw) != 4 or not raw.isdigit():
        return str(value)
    return f"{raw[:2]}:{raw[2:]}"


def _format_duration_hhmm(minutes: int | float | None) -> str | None:
    if minutes is None or minutes < 0:
        return None
    total = int(round(minutes))
    hours, mins = divmod(total, 60)
    return f"{hours}:{mins:02d}"


def _pack_power_watts(condition: dict[str, Any]) -> float | None:
    charge = condition.get("charge") or {}
    voltage = _as_float(charge.get("totalVoltage"))
    current = _as_float(charge.get("totalCurrent"))
    if voltage is None or current is None or voltage <= 0 or current == -400.0:
        return None
    return round(voltage * current, 1)


def _charging_power_watts(condition: dict[str, Any]) -> float | None:
    charge = condition.get("charge") or {}
    if _as_int(charge.get("chargeStatus")) not in (6,) and not (
        "rawS05" in condition and _as_int(charge.get("chargeStatus")) not in (None, 0)
    ):
        return None
    watts = _pack_power_watts(condition)
    if watts is None or watts <= 0:
        return None
    return watts


def _battery_power_kw(condition: dict[str, Any]) -> float | None:
    watts = _pack_power_watts(condition)
    if watts is None:
        return None
    return round(watts / 1000.0, 2)


def _charging_type(condition: dict[str, Any]) -> str | None:
    charge = condition.get("charge") or {}
    dc_gun = _as_int(charge.get("dcChargeGunConnectStatus"))
    ac_conn = _as_int(charge.get("chargeConStatus"))
    status = _as_int(charge.get("chargeStatus"))
    if dc_gun is None and ac_conn is None and status is None:
        return None
    if dc_gun == 0:
        return "dc"
    if ac_conn not in (None, 0, 1):
        return "ac"
    return "none"


def _lowest_tire_pressure(condition: dict[str, Any]) -> float | None:
    tire = condition.get("tire") or {}
    pressures: list[float] = []
    for wheel in ("leftFront", "rightFront", "leftBack", "rightBack"):
        value = _as_float(_path_value(tire, (wheel, "pressure")))
        if value is not None and value > 0:
            pressures.append(value)
    return min(pressures) if pressures else None


def _charge_minutes_from_condition(condition: dict[str, Any]) -> int | float | None:
    charge = condition.get("charge") or {}
    return remaining_charge_minutes(
        charge.get("remainChargeTime"),
        actively_charging=charge.get("chargeStatus") not in (None, 0),
    )


def _charge_finish_time(condition: dict[str, Any], *, now: datetime | None = None) -> datetime | None:
    minutes = _charge_minutes_from_condition(condition)
    if minutes is None or minutes <= 0:
        return None
    anchor = now if now is not None else datetime.now(UTC)
    target = anchor + timedelta(minutes=float(minutes))
    stepped = round(target.timestamp() / _FINISH_TIME_STEP_SECONDS) * _FINISH_TIME_STEP_SECONDS
    return datetime.fromtimestamp(stepped, UTC)


def _ota_status_summary(data: dict[str, Any]) -> str | None:
    vota = data.get("ota_vota") or {}
    upgrade = vota.get("upgrade_status") or {}
    state = upgrade.get("state")
    if isinstance(state, str) and state:
        return state
    ota = data.get("ota") or {}
    if isinstance(ota, dict) and ota:
        for key in ("statusName", "upgradeStatus", "state", "status"):
            val = ota.get(key)
            if val is not None and str(val).strip():
                return str(val).strip()
    fw = short_firmware_version(data.get("firmware_version"))
    return fw


@dataclass(frozen=True, kw_only=True)
class DeepalSensorDescription(SensorEntityDescription):
    path: tuple[str | int, ...] = ()
    divide_by: float | None = None
    timestamp_ms: bool = False
    options: list[str] | None = None
    value_fn: Callable[[dict[str, Any]], Any] | None = None


SENSOR_NAMES = {
    "soc": "Battery",
    "range": "Estimated range",
    "total_mileage": "Total mileage",
    "speed": "Speed",
    "last_updated": "Vehicle data timestamp",
    "inside_temperature": "Inside temperature",
    "outside_temperature": "Outside temperature",
    "cabin_climate_mode": "Cabin climate mode",
    "cabin_humidity": "Cabin humidity",
    "inside_pm25": "Cabin PM2.5",
    "inside_air_quality_level": "Cabin air quality level",
    "charge_status": "Charge status",
    "charge_current": "Reported charge current",
    "ac_charge_current": "AC input current",
    "dc_charge_current": "Battery current",
    "remaining_charge_time": "Remaining charge time",
    "charge_limit": "Charge limit",
    "charge_schedule_start_time": "Charge schedule start time",
    "charge_schedule_end_time": "Charge schedule end time",
    "tire_left_front_pressure": "Left front tire pressure",
    "tire_right_front_pressure": "Right front tire pressure",
    "tire_left_rear_pressure": "Left rear tire pressure",
    "tire_right_rear_pressure": "Right rear tire pressure",
    "fuel_level": "Fuel level",
    "fuel_volume": "Fuel volume",
    "fuel_range": "Fuel range",
    "driver_seat_heater_level": "Driver seat heater level",
    "front_passenger_seat_heater_level": "Front passenger seat heater level",
    "left_rear_seat_heater_level": "Left rear seat heater level",
    "right_rear_seat_heater_level": "Right rear seat heater level",
    "steering_wheel_heater": "Steering wheel heater",
    "vehicle_status": "Vehicle status",
    "power_status": "Power status",
    "gear_signal": "Gear signal",
    "epb_status": "Electronic parking brake status",
    "vehicle_image_url": "Vehicle image URL",
    "refresh_failure_count": "Refresh failure count",
    # Additive data-gated sensors
    "charging_power": "Charging power",
    "battery_power": "Battery power",
    "cabin_fan_level": "Cabin fan level",
    "charging_type": "Charging type",
    "tire_lowest_pressure": "Lowest tire pressure",
    "remaining_charge_time_hhmm": "Remaining charge time (HH:MM)",
    "charge_finish_time": "Estimated charge finish time",
    "ota_status": "OTA status",
    "trip_mileage": "Trip mileage",
    "mileage_yesterday": "Mileage yesterday",
    "insulate_resistance": "Insulation resistance",
    "sunroof_position": "Sunroof position",
    "battery_voltage": "Battery voltage",
}


SENSORS: tuple[DeepalSensorDescription, ...] = (
    DeepalSensorDescription(
        key="soc",
        translation_key="soc",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        path=("vehicleStatus", "soc"),
    ),
    DeepalSensorDescription(
        key="range",
        translation_key="range",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        path=("vehicleStatus", "drvMileage"),
    ),
    DeepalSensorDescription(
        key="total_mileage",
        translation_key="total_mileage",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        path=("vehicleStatus", "totalMileage"),
    ),
    DeepalSensorDescription(
        key="speed",
        translation_key="speed",
        native_unit_of_measurement="km/h",
        device_class=SensorDeviceClass.SPEED,
        state_class=SensorStateClass.MEASUREMENT,
        path=("vehicleStatus", "speed"),
    ),
    DeepalSensorDescription(
        key="last_updated",
        translation_key="last_updated",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        path=("lastUpdatedAt",),
        timestamp_ms=True,
    ),
    DeepalSensorDescription(
        key="inside_temperature",
        translation_key="inside_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        path=("hvac", "insideTemp"),
        divide_by=10,
    ),
    DeepalSensorDescription(
        key="outside_temperature",
        translation_key="outside_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        path=("hvac", "outsideTemp"),
        divide_by=10,
    ),
    DeepalSensorDescription(
        key="cabin_climate_mode",
        translation_key="cabin_climate_mode",
        device_class=SensorDeviceClass.ENUM,
        path=(),
        options=["off", "heat_cool"],
    ),
    DeepalSensorDescription(
        key="cabin_humidity",
        translation_key="cabin_humidity",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
        path=("hvac", "insideHumidity"),
    ),
    DeepalSensorDescription(
        key="inside_pm25",
        translation_key="inside_pm25",
        native_unit_of_measurement="ug/m3",
        state_class=SensorStateClass.MEASUREMENT,
        path=("hvac", "insidePm25"),
    ),
    DeepalSensorDescription(
        key="inside_air_quality_level",
        translation_key="inside_air_quality_level",
        entity_category=EntityCategory.DIAGNOSTIC,
        path=("hvac", "insideAirQualityLevel"),
    ),
    DeepalSensorDescription(
        key="charge_status",
        translation_key="charge_status",
        entity_category=EntityCategory.DIAGNOSTIC,
        path=("charge", "chargeStatus"),
    ),
    DeepalSensorDescription(
        key="charge_current",
        translation_key="charge_current",
        native_unit_of_measurement="A",
        device_class=SensorDeviceClass.CURRENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        path=("charge", "chargeCurrent"),
    ),
    DeepalSensorDescription(
        key="ac_charge_current",
        translation_key="ac_charge_current",
        native_unit_of_measurement="A",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        path=("charge", "acChargeCurrent"),
    ),
    DeepalSensorDescription(
        key="dc_charge_current",
        translation_key="dc_charge_current",
        native_unit_of_measurement="A",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        path=("charge", "dcChargeCurrent"),
    ),
    DeepalSensorDescription(
        key="remaining_charge_time",
        translation_key="remaining_charge_time",
        native_unit_of_measurement="min",
        state_class=SensorStateClass.MEASUREMENT,
        path=("charge", "remainChargeTime"),
    ),
    DeepalSensorDescription(
        key="charge_limit",
        translation_key="charge_limit",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        path=("charge", "maxSocPercent"),
    ),
    DeepalSensorDescription(
        key="charge_schedule_start_time",
        translation_key="charge_schedule_start_time",
        path=(),
    ),
    DeepalSensorDescription(
        key="charge_schedule_end_time",
        translation_key="charge_schedule_end_time",
        path=(),
    ),
    DeepalSensorDescription(
        key="tire_left_front_pressure",
        translation_key="tire_left_front_pressure",
        native_unit_of_measurement="kPa",
        device_class=SensorDeviceClass.PRESSURE,
        state_class=SensorStateClass.MEASUREMENT,
        path=("tire", "leftFront", "pressure"),
    ),
    DeepalSensorDescription(
        key="tire_right_front_pressure",
        translation_key="tire_right_front_pressure",
        native_unit_of_measurement="kPa",
        device_class=SensorDeviceClass.PRESSURE,
        state_class=SensorStateClass.MEASUREMENT,
        path=("tire", "rightFront", "pressure"),
    ),
    DeepalSensorDescription(
        key="tire_left_rear_pressure",
        translation_key="tire_left_rear_pressure",
        native_unit_of_measurement="kPa",
        device_class=SensorDeviceClass.PRESSURE,
        state_class=SensorStateClass.MEASUREMENT,
        path=("tire", "leftBack", "pressure"),
    ),
    DeepalSensorDescription(
        key="tire_right_rear_pressure",
        translation_key="tire_right_rear_pressure",
        native_unit_of_measurement="kPa",
        device_class=SensorDeviceClass.PRESSURE,
        state_class=SensorStateClass.MEASUREMENT,
        path=("tire", "rightBack", "pressure"),
    ),
    # S05 PHEV only. Created when the condition actually contains fuel readings,
    # so an S07 or S05 BEV does not keep three unknown fuel entities.
    DeepalSensorDescription(
        key="fuel_level",
        translation_key="fuel_level",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        path=("fuel", "levelPercent"),
    ),
    DeepalSensorDescription(
        key="fuel_volume",
        translation_key="fuel_volume",
        native_unit_of_measurement=UnitOfVolume.LITERS,
        device_class=SensorDeviceClass.VOLUME_STORAGE,
        state_class=SensorStateClass.MEASUREMENT,
        path=("fuel", "volumeL"),
    ),
    DeepalSensorDescription(
        key="fuel_range",
        translation_key="fuel_range",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        path=("fuel", "remainingRangeKm"),
    ),
    DeepalSensorDescription(
        key="driver_seat_heater_level",
        translation_key="driver_seat_heater_level",
        path=("seat", "rightFront", "level"),
    ),
    DeepalSensorDescription(
        key="front_passenger_seat_heater_level",
        translation_key="front_passenger_seat_heater_level",
        path=("seat", "leftFront", "level"),
    ),
    DeepalSensorDescription(
        key="left_rear_seat_heater_level",
        translation_key="left_rear_seat_heater_level",
        path=("seat", "leftBack", "level"),
    ),
    DeepalSensorDescription(
        key="right_rear_seat_heater_level",
        translation_key="right_rear_seat_heater_level",
        path=("seat", "rightBack", "level"),
    ),
    DeepalSensorDescription(
        key="steering_wheel_heater",
        translation_key="steering_wheel_heater",
        path=(),
    ),
    DeepalSensorDescription(
        key="vehicle_status",
        translation_key="vehicle_status",
        entity_category=EntityCategory.DIAGNOSTIC,
        path=("vehicleStatus", "status"),
    ),
    DeepalSensorDescription(
        key="power_status",
        translation_key="power_status",
        entity_category=EntityCategory.DIAGNOSTIC,
        path=("vehicleStatus", "powerStatus"),
    ),
    DeepalSensorDescription(
        key="gear_signal",
        translation_key="gear_signal",
        entity_category=EntityCategory.DIAGNOSTIC,
        path=("vehicleStatus", "gearSignal"),
    ),
    DeepalSensorDescription(
        key="epb_status",
        translation_key="epb_status",
        entity_category=EntityCategory.DIAGNOSTIC,
        path=("vehicleStatus", "epbSts"),
    ),
    DeepalSensorDescription(
        key="refresh_failure_count",
        translation_key="refresh_failure_count",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.TOTAL_INCREASING,
        path=(),
    ),
    DeepalSensorDescription(
        key="vehicle_image_url",
        translation_key="vehicle_image_url",
        entity_category=EntityCategory.DIAGNOSTIC,
        path=(),
    ),
)

# Additive sensors added only once the vehicle actually reports a value for them.
DATA_GATED_SENSORS: tuple[DeepalSensorDescription, ...] = (
    DeepalSensorDescription(
        key="charging_power",
        translation_key="charging_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_charging_power_watts,
    ),
    DeepalSensorDescription(
        key="battery_power",
        translation_key="battery_power",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_battery_power_kw,
    ),
    DeepalSensorDescription(
        key="battery_voltage",
        translation_key="battery_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        path=("charge", "totalVoltage"),
    ),
    DeepalSensorDescription(
        key="cabin_fan_level",
        translation_key="cabin_fan_level",
        entity_category=EntityCategory.DIAGNOSTIC,
        path=("hvac", "blowerLevel"),
    ),
    DeepalSensorDescription(
        key="charging_type",
        translation_key="charging_type",
        device_class=SensorDeviceClass.ENUM,
        options=list(_CHARGING_TYPES),
        value_fn=_charging_type,
    ),
    DeepalSensorDescription(
        key="tire_lowest_pressure",
        translation_key="tire_lowest_pressure",
        native_unit_of_measurement="kPa",
        device_class=SensorDeviceClass.PRESSURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_lowest_tire_pressure,
    ),
    DeepalSensorDescription(
        key="remaining_charge_time_hhmm",
        translation_key="remaining_charge_time_hhmm",
        value_fn=lambda data: _format_duration_hhmm(_charge_minutes_from_condition(data)),
    ),
    DeepalSensorDescription(
        key="charge_finish_time",
        translation_key="charge_finish_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_charge_finish_time,
    ),
    DeepalSensorDescription(
        key="trip_mileage",
        translation_key="trip_mileage",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        path=("vehicleStatus", "tripMileage"),
    ),
    DeepalSensorDescription(
        key="mileage_yesterday",
        translation_key="mileage_yesterday",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        path=("vehicleStatus", "mileageYesterday"),
    ),
    DeepalSensorDescription(
        key="insulate_resistance",
        translation_key="insulate_resistance",
        native_unit_of_measurement="kOhm",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        path=("charge", "insulateResistance"),
    ),
    DeepalSensorDescription(
        key="sunroof_position",
        translation_key="sunroof_position",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        path=("window", "sunroof"),
    ),
)

_FUEL_SENSOR_FIELDS = {
    "fuel_level": "levelPercent",
    "fuel_volume": "volumeL",
    "fuel_range": "remainingRangeKm",
}
_PERCENT_SENSOR_KEYS = frozenset({"soc", "charge_limit", "fuel_level"})
_DC_SENTINEL_SENSOR_KEYS = frozenset({"dc_charge_current", "charge_current"})


def _condition_from_coordinator(coordinator: DeepalDataUpdateCoordinator) -> dict[str, Any]:
    condition = (coordinator.data or {}).get("condition") or {}
    return condition if isinstance(condition, dict) else {}


def fuel_sensor_has_data(condition: dict[str, Any], key: str) -> bool:
    """Return whether this fuel sensor has a reading to show."""
    fuel = condition.get("fuel")
    if not isinstance(fuel, dict):
        return False
    return fuel.get(_FUEL_SENSOR_FIELDS[key]) is not None


def _finite_measurement(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _percent_measurement(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value < 0 or value > 100:
        return None
    return value


def _is_dc_current_sentinel(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return float(value) == -400.0


def _gated_sensor_has_data(condition: dict[str, Any], description: DeepalSensorDescription) -> bool:
    if description.value_fn is not None:
        return description.value_fn(condition) is not None
    value = _path_value(condition, description.path)
    return value is not None


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: DeepalDataUpdateCoordinator = entry.runtime_data
    added_dynamic: set[str] = set()

    def _new_dynamic_entities() -> list[DeepalSensor]:
        data = coordinator.data or {}
        condition = _condition_from_coordinator(coordinator)
        normalize_condition_fuel(condition)
        entities: list[DeepalSensor] = []
        for description in SENSORS:
            if description.key not in _FUEL_SENSOR_FIELDS or description.key in added_dynamic:
                continue
            if fuel_sensor_has_data(condition, description.key):
                added_dynamic.add(description.key)
                entities.append(DeepalSensor(coordinator, description))
        for description in DATA_GATED_SENSORS:
            if description.key in added_dynamic:
                continue
            if _gated_sensor_has_data(condition, description):
                added_dynamic.add(description.key)
                entities.append(DeepalSensor(coordinator, description))
        if "ota_status" not in added_dynamic and _ota_status_summary(data) is not None:
            added_dynamic.add("ota_status")
            entities.append(DeepalOtaStatusSensor(coordinator))
        return entities

    base_entities: list[SensorEntity] = [
        (
            DeepalOdometerSensor(coordinator, description)
            if description.key == "total_mileage"
            else DeepalSensor(coordinator, description)
        )
        for description in SENSORS
        if description.key not in _FUEL_SENSOR_FIELDS
    ]
    base_entities.append(DeepalRawConditionSensor(coordinator))
    if getattr(coordinator, "vehicle_uses_mqtt", False) or getattr(coordinator, "vehicle_uses_tlv", False):
        uses_tlv = getattr(coordinator, "vehicle_uses_tlv", False)
        base_entities.append(DeepalRawPayloadSensor(coordinator, "mqtt_data", "Raw MQTT data", "rawMqtt" if uses_tlv else "rawS05"))
    if getattr(coordinator, "vehicle_uses_sda", False):
        base_entities.append(DeepalRawPayloadSensor(coordinator, "sda_data", "Raw SDA data", "rawSda"))
    async_add_entities([*base_entities, *_new_dynamic_entities()])

    @callback
    def _async_add_dynamic_sensors() -> None:
        entities = _new_dynamic_entities()
        if entities:
            async_add_entities(entities)

    entry.async_on_unload(coordinator.async_add_listener(_async_add_dynamic_sensors))


class DeepalSensor(DeepalEntity, SensorEntity):
    """Deepal sensor."""

    entity_description: DeepalSensorDescription

    def __init__(self, coordinator: DeepalDataUpdateCoordinator, description: DeepalSensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description
        self._attr_name = SENSOR_NAMES.get(description.key)
        if description.options:
            self._attr_options = description.options

    @property
    def native_value(self) -> Any:
        if self.entity_description.value_fn is not None:
            return self.entity_description.value_fn(self.condition)
        if self.entity_description.key == "cabin_climate_mode":
            return _cabin_climate_mode_state(self.condition)
        if self.entity_description.key == "charge_schedule_start_time":
            return _format_hhmm(_charge_schedule(self.condition).get("startTime"))
        if self.entity_description.key == "charge_schedule_end_time":
            return _format_hhmm(_charge_schedule(self.condition).get("endTime"))
        if self.entity_description.key == "steering_wheel_heater":
            return _steering_wheel_heater_state(self.condition)
        if self.entity_description.key == "refresh_failure_count":
            return self.coordinator.refresh_failure_count
        if self.entity_description.key == "vehicle_image_url":
            return ((self.coordinator.data or {}).get("vehicle") or {}).get("imgUrl")
        if self.entity_description.timestamp_ms:
            return _millis_to_datetime(_path_value(self.condition, self.entity_description.path))
        value = _path_value(self.condition, self.entity_description.path)
        if self.entity_description.key == "cabin_humidity":
            return cabin_humidity_percent(value)
        if self.entity_description.key == "remaining_charge_time":
            charge = self.condition.get("charge") or {}
            return remaining_charge_minutes(
                value,
                actively_charging=charge.get("chargeStatus") not in (None, 0),
            )
        if self.entity_description.key in _DC_SENTINEL_SENSOR_KEYS and _is_dc_current_sentinel(value):
            return None
        if self.entity_description.key in _PERCENT_SENSOR_KEYS:
            return _percent_measurement(value)
        value = _finite_measurement(value)
        if (
            self.entity_description.divide_by
            and isinstance(value, int | float)
            and not isinstance(value, bool)
        ):
            return value / self.entity_description.divide_by
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.key == "refresh_failure_count":
            return {"last_failure": self.coordinator.last_refresh_failure}
        if self.entity_description.key == "vehicle_image_url":
            vehicle = ((self.coordinator.data or {}).get("vehicle") or {})
            return {
                "series": vehicle.get("seriesName") or vehicle.get("seriesCode"),
                "model": vehicle.get("modelName") or vehicle.get("modelCode"),
            }
        if self.entity_description.key == "cabin_climate_mode":
            hvac = self.condition.get("hvac") or {}
            return {
                "raw_ac_status": hvac.get("acStatus"),
                "target_temperature": _temp_value(self.condition, ("hvac", "remoteTemp")),
            }
        if self.entity_description.key in ("charge_schedule_start_time", "charge_schedule_end_time"):
            return _charge_schedule_attributes(self.condition)
        if self.entity_description.key == "steering_wheel_heater":
            vehicle_status = self.condition.get("vehicleStatus") or {}
            return {
                "raw_switch": vehicle_status.get("steeringWheelHeater"),
                "raw_level": vehicle_status.get("steeringWheelHeaterLevel"),
                "levels": {"0": "Off", "1": "Low", "2": "Medium", "3": "High"},
            }
        return None


class DeepalOdometerSensor(DeepalSensor, RestoreEntity):
    """Odometer sensor that retains the last recorded reading across restarts."""

    def __init__(self, coordinator: DeepalDataUpdateCoordinator, description: DeepalSensorDescription) -> None:
        super().__init__(coordinator, description)
        self._restored_value: float | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last_state := await self.async_get_last_state()) is not None:
            parsed = _as_float(last_state.state)
            if parsed is not None and parsed >= 0:
                self._restored_value = parsed

    @property
    def native_value(self) -> Any:
        current = super().native_value
        if current is not None:
            return current
        return self._restored_value


class DeepalOtaStatusSensor(DeepalEntity, SensorEntity):
    """Diagnostic summary of the vehicle's OTA firmware state."""

    _attr_translation_key = "ota_status"
    _attr_name = SENSOR_NAMES["ota_status"]
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: DeepalDataUpdateCoordinator) -> None:
        super().__init__(coordinator, "ota_status")

    @property
    def native_value(self) -> str | None:
        return _ota_status_summary(self.coordinator.data or {})

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        vota = data.get("ota_vota") or {}
        current = vota.get("current_version") or {}
        latest = (vota.get("latest_version") or {}).get("versionInfo") or {}
        return {
            "firmware_version": short_firmware_version(current.get("version") or data.get("firmware_version")),
            "latest_version": short_firmware_version(latest.get("version")),
            "upgrade_status": vota.get("upgrade_status"),
        }


class DeepalRawConditionSensor(DeepalEntity, SensorEntity):
    """Diagnostic sensor exposing the complete condition payload."""

    _attr_translation_key = "raw_condition"
    _attr_name = "Raw condition data"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_registry_enabled_default = False
    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, coordinator: DeepalDataUpdateCoordinator) -> None:
        super().__init__(coordinator, "raw_condition")

    @property
    def native_value(self) -> datetime | None:
        return _millis_to_datetime(self.condition.get("lastUpdatedAt"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"condition": self.condition}


class DeepalRawPayloadSensor(DeepalEntity, SensorEntity):
    """Disabled-by-default diagnostic sensor exposing raw MQTT or SDA signals."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_registry_enabled_default = False
    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, coordinator: DeepalDataUpdateCoordinator, key: str, name: str, raw_key: str) -> None:
        super().__init__(coordinator, key)
        self._attr_translation_key = key
        self._attr_name = name
        self._raw_key = raw_key

    @property
    def native_value(self) -> datetime | None:
        return _millis_to_datetime(self.condition.get("lastUpdatedAt"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        raw = self.condition.get(self._raw_key)
        return {"signals": raw if isinstance(raw, dict) else {}}


def _steering_wheel_heater_state(data: dict[str, Any]) -> str | None:
    vehicle_status = data.get("vehicleStatus") or {}
    heater_on = vehicle_status.get("steeringWheelHeater")
    level = vehicle_status.get("steeringWheelHeaterLevel")
    if heater_on is None and level is None:
        return None
    if not heater_on or not level:
        return "Off"
    if level == 1:
        return "Low"
    if level == 2:
        return "Medium"
    if level == 3:
        return "High"
    return None


def _cabin_climate_mode_state(data: dict[str, Any]) -> str | None:
    ac_status = (data.get("hvac") or {}).get("acStatus")
    if ac_status is None:
        return None
    return "off" if ac_status == 0 else "heat_cool"


def _charge_schedule_attributes(data: dict[str, Any]) -> dict[str, Any]:
    plan = _charge_schedule(data)
    return {
        "plan_id": plan.get("planId"),
        "start_switch": plan.get("startSwitch"),
        "end_switch": plan.get("endSwitch"),
        "is_valid": plan.get("isValid"),
        "weeks": plan.get("weeks"),
        "time_zone": plan.get("timeZone"),
        "time_format": plan.get("timeFormat"),
        "plan_type": plan.get("planType"),
        "send_time": plan.get("sendTime"),
    }
