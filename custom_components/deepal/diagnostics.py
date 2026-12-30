"""Diagnostics download for Changan Deepal Cloud.

Reports protocol detection, mapped telemetry, unmapped raw signal names/values,
live MQTT status, OTA metadata, and any captured API calls (only when API
logging is enabled). All credentials, IDs, VIN, licence plate, and location
coordinates are redacted.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration

from .api import _redact_for_log, _redact_signals, unmapped_signal_keys
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_CAC_TOKEN,
    CONF_CAC_USER_ID,
    CONF_CA_USER_ID,
    CONF_CONTROL_PIN,
    CONF_DEVICE_ID,
    CONF_ENABLE_LIVE_MQTT,
    CONF_PRIVATE_KEY,
    CONF_RC_TOKEN,
    CONF_REFRESH_TOKEN,
    CONF_USER_ID,
    CONF_VEHICLE_ID,
    DOMAIN,
    vehicle_protocol,
    vehicle_supports_mqtt_commands,
    vehicle_uses_mqtt,
    vehicle_uses_sda,
    vehicle_uses_tlv,
)

TO_REDACT = {
    CONF_ACCESS_TOKEN,
    CONF_CAC_TOKEN,
    CONF_CAC_USER_ID,
    CONF_CA_USER_ID,
    CONF_CONTROL_PIN,
    CONF_DEVICE_ID,
    CONF_PRIVATE_KEY,
    CONF_RC_TOKEN,
    CONF_REFRESH_TOKEN,
    CONF_USER_ID,
    CONF_VEHICLE_ID,
    "carId",
    "vin",
    "plateNumber",
    "plateno",
    "licensePlate",
    "imgUrl",
    "authId",
    "account",
    "email",
    "mobile",
    "phone",
    "lat",
    "lng",
    "alti",
    "heading",
    "gpsTime",
    "carLocationLatitude",
    "carLocationLongitude",
    "parkingNumberData",
    "tuid",
    "iccid",
    "imei",
    "locationGeo",
}

_RAW_KEYS = ("rawMqtt", "rawSda", "rawS05")


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> dict[str, Any]:
    """Return redacted diagnostics for one Deepal config entry."""
    coordinator = entry.runtime_data
    data = coordinator.data or {}
    vehicle = data.get("vehicle") or {}
    condition = data.get("condition") or {}
    integration = await async_get_integration(hass, DOMAIN)

    mapped_condition = {k: v for k, v in condition.items() if k not in _RAW_KEYS}
    is_sda = vehicle_uses_sda(vehicle)
    is_tlv = vehicle_uses_tlv(vehicle)
    is_mqtt = vehicle_uses_mqtt(vehicle)
    raw = (
        condition.get("rawSda")
        if is_sda
        else condition.get("rawMqtt")
        if is_tlv
        else condition.get("rawS05")
    )
    unmapped = (
        unmapped_signal_keys(raw, sda=is_sda, tlv=is_tlv)
        if isinstance(raw, dict)
        else []
    )
    session = getattr(coordinator, "_live_session", None)
    client = coordinator.client
    api_capture = [_redact_for_log(item) for item in getattr(client, "api_capture", ())]

    return {
        "integration_version": str(integration.version),
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
        "protocol": {
            "protocolType": vehicle_protocol(vehicle),
            "uses_mqtt": is_mqtt,
            "uses_sda": is_sda,
            "uses_tlv": is_tlv,
            "supports_mqtt_commands": vehicle_supports_mqtt_commands(vehicle),
            "live_mqtt_enabled": bool(entry.options.get(CONF_ENABLE_LIVE_MQTT, False)),
            "ca_token_kind": getattr(client, "ca_token_kind", None),
        },
        "vehicle": async_redact_data(dict(vehicle), TO_REDACT),
        "condition": async_redact_data(mapped_condition, TO_REDACT),
        "raw_signals": _redact_signals(raw) if isinstance(raw, dict) else None,
        "unmapped_signal_keys": unmapped,
        "live_mqtt": {
            "healthy": bool(getattr(session, "healthy", False)),
            "last_error": getattr(session, "last_error", None),
            "model_code": getattr(client, "last_mqtt_model_code", None),
        },
        "ota": {
            "status": async_redact_data(data.get("ota") or {}, TO_REDACT),
            "firmware_version": data.get("firmware_version"),
            "vota": async_redact_data(data.get("ota_vota") or {}, TO_REDACT),
        },
        "refresh_failure_count": coordinator.refresh_failure_count,
        "last_refresh_failure": coordinator.last_refresh_failure,
        "api_capture": async_redact_data(api_capture, TO_REDACT),
    }
