"""Async client for the Changan Deepal cloud API."""

from __future__ import annotations

import ast
import asyncio
import base64
import binascii
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
import email.utils
import functools
import gzip
import hashlib
import inspect
import json
import logging
import math
import ssl
import struct
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from aiohttp import ClientError, ClientResponseError, ClientSession
from cryptography.hazmat.primitives import hashes, padding as symmetric_padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .const import (
    AC_MAX_TEMP_C,
    AC_MIN_TEMP_C,
    CA_BASE_URL,
    DEFAULT_GATEWAY,
    MQTT_CONFIG_TTL,
    MQTT_TOKEN_TTL,
    REGION_GATEWAYS,
    REQUEST_ENCRYPTION_PUBLIC_KEY,
    SDA_BASE_URL,
    region_for_country,
)
from .error_codes import command_result_detail
from .mqtt_packets import (
    _mqtt_connect_packet,
    _mqtt_model_code,
    _mqtt_parse_publish,
    _mqtt_publish_packet,
    _mqtt_read_packet,
    _mqtt_remaining_length,  # noqa: F401
    _mqtt_string,  # noqa: F401
    _mqtt_subscribe_packet,
    _mqtt_try_parse_publish,
)

_LOGGER = logging.getLogger(__name__)

# The S05 Door_Lock motor enum is lock=1, unlock=2, unlike the tailgate's
# open=1/close=2 request enum.
_S05_LOCK = 1
_S05_UNLOCK = 2
_S05_OPEN = 1
_S05_CLOSE = 2
_S05_POSITION_OPEN = 100
_S05_POSITION_CLOSED = 0
# EU app AUTOMATIC_TIME floor. The S07 REST climate command keeps its own 30 minute default.
_S05_REMOTE_RUN_MINUTES = 15
# S05 MQTT telemetry uses 2 for on and 1 for off (observed 2026-11-20), unlike the head-unit property enum.
_S05_STEERING_ON = 2
_S05_STEERING_OFF = 1
_S05_WAKE_SETTLE_SECONDS = 2
_S05_COMMAND_TIMEOUT = 45
_S05_SUCCESS_CODES = (None, "", 0, "0", "000000", 200, "200", "OK", "SUCCESS", "success")
_S05_VEHICLE_ERROR_MESSAGES = {
    "VVCC_-1_-1_02_023": "door status does not meet the command requirements",
}

_TRANSIENT_RETRY_ATTEMPTS = 3
_TRANSIENT_RETRY_DELAY = 2

_REDACTED = "[redacted]"
_MAX_LOG_STRING_LENGTH = 500
API_CAPTURE_MAX = 2000
_SAFE_LOG_HEADER_KEYS = ("selectcountry", "appversion", "language")
_SENSITIVE_EXACT_KEYS = {
    "access_token",
    "authcode",
    "authorization",
    "bcubatttracecoden",
    "bearer",
    "cactoken",
    "cacuserid",
    "cacuser_id",
    "cac_token",
    "causerid",
    "ca_user_id",
    "control_pin",
    "cookie",
    "deviceid",
    "did",
    "email",
    "hwi",
    "hwid",
    "hw_id",
    "iccid",
    "imei",
    "licenseplate",
    "mobile",
    "parkingnumberdata",
    "password",
    "phone",
    "plateno",
    "platenumber",
    "private_key_pem",
    "privatekey",
    "public_key",
    "pubkey",
    "publickey",
    "qrcode",
    "rctoken",
    "refresh_token",
    "refreshtoken",
    "safecode",
    "seriralno",
    "serial",
    "sign",
    "signature",
    "sms",
    "token",
    "tuid",
    "userid",
    "user_id",
    "vehicleid",
    "vin",
}
_PRIVATE_SIGNAL_EXACT_KEYS = _SENSITIVE_EXACT_KEYS | {
    "alti",
    "carlocationlatitude",
    "carlocationlongitude",
    "gpstime",
    "heading",
    "lat",
    "lng",
    "satnum",
}
_SENSITIVE_KEY_PARTS = (
    "authorization",
    "bearer",
    "cookie",
    "email",
    "key",
    "mobile",
    "password",
    "pem",
    "phone",
    "pin",
    "rctoken",
    "serial",
    "signature",
    "sms",
    "token",
    "vehicleid",
    "vin",
)


def _is_sensitive_log_key(key: Any) -> bool:
    """Return whether a JSON/header key should never be logged raw."""
    normalized = str(key).lower().replace("-", "_")
    compact = normalized.replace("_", "")
    return (
        normalized in _SENSITIVE_EXACT_KEYS
        or compact in _SENSITIVE_EXACT_KEYS
        or any(part in compact for part in _SENSITIVE_KEY_PARTS)
    )


def _is_private_signal(name: Any) -> bool:
    """Whether a raw signal name is exactly one that holds private data."""
    normalized = str(name).lower().replace("-", "_")
    return normalized in _PRIVATE_SIGNAL_EXACT_KEYS or normalized.replace("_", "") in _PRIVATE_SIGNAL_EXACT_KEYS


def _redact_topic(topic: str) -> str:
    """Replace device-id segments of a $vdp/<did>/<did>/... topic for logging."""
    parts = str(topic).split("/")
    if len(parts) > 2 and parts[0] == "$vdp":
        parts[1] = _REDACTED
        if len(parts) > 3 and parts[2] not in ("properties", "event", "commands", "loginout", "server"):
            parts[2] = _REDACTED
    return "/".join(parts)


def _redact_named_signal(item: dict[Any, Any]) -> dict[Any, Any] | None:
    """Redact a ``{"attrCode": name, "realTimeCarCondition": value}`` entry."""
    if "attrCode" not in item or not _is_private_signal(item["attrCode"]):
        return None
    return {key: value if key in ("attrCode", "attrName") or value == "" else _REDACTED for key, value in item.items()}


def _redact_signals(value: Any) -> Any:
    """Redact only exactly-sensitive keys (VIN, plate, location, ids) in raw signals."""
    if isinstance(value, dict):
        named = _redact_named_signal(value)
        if named is not None:
            return named
        return {
            key: _REDACTED if _is_private_signal(key) else _redact_signals(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_signals(item) for item in value]
    return value


def _redact_command_id(value: Any) -> Any:
    """Hide the vehicle ID that starts a command ID ("<vehicle id>_<time>_<n>")."""
    text = str(value)
    head, sep, tail = text.partition("_")
    return f"{_REDACTED}{sep}{tail}" if sep and head.isdigit() else _REDACTED


def _without_serial(path: str, body: Any) -> Any:
    """Hide the encrypted command serial that /serial-no/get returns."""
    if path.endswith("/serial-no/get") and isinstance(body, dict) and "data" in body:
        return {**body, "data": _REDACTED}
    return body


def _redact_for_log(value: Any) -> Any:
    """Return a redacted, log-safe copy of an API payload."""
    if isinstance(value, dict):
        named = _redact_named_signal(value)
        if named is not None and str(value.get("attrCode", "")).lower().replace("-", "_") in _SENSITIVE_EXACT_KEYS:
            return named
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            if _is_sensitive_log_key(key):
                redacted[key] = _REDACTED
            elif str(key).lower() == "commandid":
                redacted[key] = _redact_command_id(item)
            else:
                redacted[key] = _redact_for_log(item)
        return redacted
    if isinstance(value, list):
        return [_redact_for_log(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_for_log(item) for item in value)
    if isinstance(value, str):
        if value.startswith("$vdp/"):
            return _redact_topic(value)
        if len(value) > _MAX_LOG_STRING_LENGTH:
            return f"{value[:_MAX_LOG_STRING_LENGTH]}...[truncated {len(value) - _MAX_LOG_STRING_LENGTH} chars]"
        return value
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    return value


def _safe_log_headers(headers: dict[str, str]) -> dict[str, str]:
    """Return only non-sensitive headers useful for debugging country/region behavior."""
    return {key: headers[key] for key in _SAFE_LOG_HEADER_KEYS if key in headers}


def _qr_code_from_query(query: str) -> str | None:
    """Return the first non-empty qrCode query value."""
    if not query:
        return None
    values = parse_qs(query, keep_blank_values=False).get("qrCode")
    if not values:
        return None
    code = values[0].strip()
    return code or None


def extract_qr_code(value: str) -> str:
    """Return a tmp-auth qrCode from a pasted URL or a bare token.

    Head-unit QR codes encode
    ``.../api/qr-code/tmp-auth/scan?qrCode=<uuid>``. Some app links put that
    query in a ``#/...?qrCode=`` fragment instead.
    """
    raw = value.strip()
    if not raw:
        raise ValueError("QR code is empty")
    if "://" in raw or "qrCode=" in raw:
        split = urlsplit(raw)
        code = _qr_code_from_query(split.query)
        if not code and split.fragment:
            fragment = split.fragment
            if "?" in fragment:
                fragment_query = fragment.split("?", 1)[1]
            elif "qrCode=" in fragment:
                fragment_query = fragment
            else:
                fragment_query = ""
            code = _qr_code_from_query(fragment_query)
        if not code and "qrCode=" in raw and not split.query:
            _, _, tail = raw.partition("qrCode=")
            code = unquote(tail.split("&", 1)[0]).strip() or None
        if not code:
            raise ValueError("QR URL did not include a qrCode")
        return code
    if any(char.isspace() for char in raw):
        raise ValueError("QR code must be a single token")
    return raw


_SSL_CONTEXT: ssl.SSLContext | None = None


async def _open_mqtt_connection(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Open the vehicle broker TLS socket. Tests replace this with a local server."""
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        _SSL_CONTEXT = await asyncio.to_thread(ssl.create_default_context)
    return await asyncio.wait_for(
        asyncio.open_connection(host, port, ssl=_SSL_CONTEXT, server_hostname=host),
        timeout=15,
    )


def _b64decode(value: str) -> bytes:
    return base64.b64decode(value + "=" * ((4 - len(value) % 4) % 4))


def _s05_aes_decrypt(encrypted: str, secret_key: str, req_id: str) -> list[dict[str, Any]]:
    decryptor = Cipher(
        algorithms.AES(secret_key.encode()),
        modes.CBC(hashlib.md5(req_id.encode()).digest()),
    ).decryptor()
    padded = decryptor.update(_b64decode(encrypted)) + decryptor.finalize()
    unpadder = symmetric_padding.PKCS7(128).unpadder()
    plaintext = unpadder.update(padded) + unpadder.finalize()
    compressed = _b64decode(plaintext.decode().strip())
    decoded = json.loads(gzip.decompress(compressed).decode())
    return decoded if isinstance(decoded, list) else []


def _s05_aes_encrypt(data: list[dict[str, Any]], secret_key: str, req_id: str) -> str:
    compressed_b64 = base64.b64encode(
        gzip.compress(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode())
    )
    padder = symmetric_padding.PKCS7(128).padder()
    padded = padder.update(compressed_b64) + padder.finalize()
    encryptor = Cipher(
        algorithms.AES(secret_key.encode()),
        modes.CBC(hashlib.md5(req_id.encode()).digest()),
    ).encryptor()
    return base64.b64encode(encryptor.update(padded) + encryptor.finalize()).decode()


def _s05_payload_req_id(payload: dict[str, Any]) -> str | None:
    """Return the request id from either S05 response envelope."""
    req_id = payload.get("r")
    if isinstance(req_id, str):
        return req_id
    for key in ("h", "header"):
        header = payload.get(key)
        if isinstance(header, dict) and isinstance(header.get("r"), str):
            return header["r"]
    return None


def _s05_command_response_items(payload: dict[str, Any], secret_key: str, req_id: str) -> list[dict[str, Any]]:
    """Decrypt the result items in an S05 command response."""
    items: list[dict[str, Any]] = []
    for field in ("rs", "sers"):
        value = payload.get(field)
        if isinstance(value, str) and value:
            try:
                items.extend(_s05_aes_decrypt(value, secret_key, req_id))
            except (ValueError, binascii.Error, json.JSONDecodeError, gzip.BadGzipFile) as err:
                raise DeepalApiError(f"Could not decrypt S05 command response: {err}") from err
        elif isinstance(value, list):
            items.extend(item for item in value if isinstance(item, dict))
    return items


def _format_s05_command_failure(code: Any, message: str) -> str:
    """Describe an S05 command rejection. The numeric code is always included.

    A non-empty vehicle sentence wins over the lookup tables. Known machine
    codes such as ``VVCC_-1_-1_02_023`` still expand when that sentence is absent.
    """
    text = message.strip()
    code_text = str(code).strip()
    for error_code, detail in _S05_VEHICLE_ERROR_MESSAGES.items():
        if error_code == code_text or (text and error_code in text):
            if text and error_code not in text and text != code_text:
                return f"{text} ({code})"
            return f"{detail} ({error_code})"
    detail = command_result_detail(code, text or None)
    if detail:
        return f"{detail} ({code})"
    return f"result code {code}"


def _s05_command_failure_from_item(item: dict[str, Any]) -> str:
    """Format a ``success: false`` item, including its result code when present."""
    message = str(item.get("msg") or item.get("message") or "")
    code = None
    for key in ("resultCode", "result_code", "code"):
        if key in item and item.get(key) not in (None, ""):
            code = item.get(key)
            break
    if code is None or code in _S05_SUCCESS_CODES:
        return message.strip() or "vehicle rejected the command"
    return _format_s05_command_failure(code, message)


def _s05_command_result_error(items: list[dict[str, Any]], payload: dict[str, Any]) -> str | None:
    """Return an explicit vehicle error from a correlated S05 command response."""
    candidates: list[dict[str, Any]] = [payload, *items]
    index = 0
    while index < len(candidates):
        for key in ("h", "header", "d", "data", "p", "params"):
            nested = candidates[index].get(key)
            if isinstance(nested, dict):
                candidates.append(nested)
        index += 1

    for item in candidates:
        if item.get("success") is False:
            return _s05_command_failure_from_item(item)
        if item.get("success") is True:
            continue
        for key in ("resultCode", "result_code", "code"):
            if key not in item:
                continue
            code = item.get(key)
            if code in _S05_SUCCESS_CODES:
                continue
            return _format_s05_command_failure(code, str(item.get("msg") or item.get("message") or ""))
    return None


def _as_int(value: Any) -> int | None:
    """Return an int, or None for a missing, non-numeric, or non-finite value."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    number = _as_float(value)
    if number is None:
        return None
    try:
        return int(number)
    except (OverflowError, ValueError):
        return None


def _as_float(value: Any) -> float | None:
    """Return a finite float, or None for anything else, including NaN and Infinity."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


# The app reports 8191 (0x1FFF) when it has no remaining-charge estimate.
_CHARGE_TIME_SENTINEL = 8191
# No live S05 charging current approaches this. 2538 A was a parked-car glitch.
_MAX_CHARGE_CURRENT_A = 600.0
# Wake bursts publish -400.0 A with no charging state. A real ~400 A draw only
# happens while DC charging (state 4), and it is positive.
_WAKE_DC_CURRENT_SENTINEL_A = 400.0
# S05 ChrgSts, observed live (Sunek0/ha-deepal-alternative, MIT): 0 not charging,
# 1 AC plugged, 2 DC plugged, 3 AC charging, 4 DC charging, 5 charge stopped,
# 8 waiting for an AC schedule. Anything else must not be translated into a state.
_CHARGE_STATES = frozenset({0, 1, 2, 3, 4, 5, 8})
_CHARGING_STATES = frozenset({3, 4})
_AC_GUN_STATES = frozenset({1, 3, 8})
_DC_GUN_STATES = frozenset({2, 4})
_FUEL_LEVEL_KEYS = ("levelPercent", "leftPercent", "remainingFuel")
_FUEL_VOLUME_KEYS = ("volumeL", "leftVolume", "fuelLeftover")
_FUEL_RANGE_KEYS = (
    "remainingRangeKm",
    "remainingRange",
    "remainedOilMile",
    "fuelWltcRemainingMileage",
    "fuelNedcRemainingMileage",
    "fuelCltcRemainingMileage",
    "fuelSumRemainingMileage",
)


def _percent_or_none(value: int | None) -> int | None:
    """Return a percentage only inside 0..100. Markers such as SOC 255 are unknown."""
    if value is None or value < 0 or value > 100:
        return None
    return value


def remaining_charge_minutes(value: Any, *, actively_charging: bool) -> int | None:
    """Return remaining charge minutes, dropping sentinels.

    8191 means the car has no estimate. 0 is only a real reading while the car
    is actively charging; a parked car publishes 0 as a module default.
    """
    minutes = _as_int(value)
    if minutes is None or minutes == _CHARGE_TIME_SENTINEL or minutes < 0:
        return None
    if minutes == 0 and not actively_charging:
        return None
    return minutes


def cabin_humidity_percent(value: Any) -> float | None:
    """Return relative humidity in percent.

    S07 REST already reports 0..100 %. Zero is the body module's offline
    placeholder, and a value above 100 is not a percentage. S05 MQTT absolute
    humidity is converted before it is stored here.
    """
    humidity = _as_float(value)
    if humidity is None or humidity <= 0 or humidity > 100:
        return None
    return humidity


def _absolute_humidity_gm3(value: Any) -> float | None:
    """Return S05 cabin absolute humidity in g/m³.

    ``innerHumidity`` is g/m³ with one implied decimal (153 means 15.3). 0 is
    the offline placeholder, not dry air.
    """
    raw = _as_float(value)
    if raw is None or not 0 < raw <= 1000:
        return None
    return round(raw / 10, 1)


def _relative_humidity_percent(absolute_gm3: float | None, temperature_c: float | None) -> float | None:
    """Derive relative humidity with the Magnus saturation formula over water.

    ``e_s(T) = 6.112·exp(17.62·T/(243.12+T))`` hPa and
    ``e = AH·(T+273.15)/216.7`` hPa. Both inputs are required. The result is
    capped at 100 and rounded to one decimal, matching a live S05 PHEV
    (15.3 g/m³ at 19 °C → 94.1 %).
    """
    if absolute_gm3 is None or temperature_c is None:
        return None
    if absolute_gm3 <= 0 or temperature_c <= -243.12:
        return None
    saturation = 6.112 * math.exp(17.62 * temperature_c / (243.12 + temperature_c))
    if saturation <= 0:
        return None
    vapour_pressure = absolute_gm3 * (temperature_c + 273.15) / 216.7
    return round(min(100.0, 100.0 * vapour_pressure / saturation), 1)


# S05 cabin temperature placeholder sent when the sensor has no reading.
S05_NO_CABIN_TEMP_C = 87.5
POWER_READY = 2
SDA_CONDITION_PATH = "/app-apigw/sda-app-control/api/v1/sda-app/car-ctrl/getCarConditionByCarId"
_SDA_SIGNAL_KEYS = ("BcuSocDisp", "VIUSocDisp", "VcuResiMilg", "CdcTotMilg", "DrvrDoorSts")
VOTA_READS: dict[str, str] = {
    "current_version": "current-version",
    "latest_version": "latest-version",
    "upgrade_status": "get-upgrade-status",
}
_KEEPALIVE_KEYS = frozenset({"latestDate", "connectStatus"})
LIVE_CHARGE_STATES = {0: "Not Charging", 1: "Charging", 2: "Charge Complete", 3: "Paused", 4: "Waiting"}
RATE_LIMIT_CODES = frozenset({"CAC_1_1_01_033", "CAC_1_1_01_051"})
_RESERVED_ATTRIBUTES = frozenset(
    {"friendly_name", "icon", "entity_picture", "unit_of_measurement", "device_class", "state_class", "supported_features", "attribution"}
)

S05_WARNING_LIGHT_SIGNALS = frozenset(
    {
        "batt12VLightStatus",
        "tpmsLightStatus",
        "absLightStatus",
        "airBagLightStatus",
        "brakeFluidLightStatus",
        "brakeLightStatus",
        "epsLightStatus",
        "powerLimitLightStatus",
        "powerSystemLightStatus",
        "bcuBattSocLightStatus",
        "coolanTemperatureLightStatus",
    }
)
S05_WARNING_REGISTERS = (
    "airBagSysStatus",
    "absAntiLockBrakingSysStatus",
    "powerSteeringSysStatus",
)

_TLV_MAPPED_KEYS = frozenset(
    {
        "driverDoor",
        "passengerDoor",
        "leftRearDoor",
        "rightRearDoor",
        "driverDoorLock",
        "passengerDoorLock",
        "leftAnteriorWindowDegree",
        "rightAnteriorWindowDegree",
        "leftRearWindowDegree",
        "rightRearWindowDegree",
        "highBeam",
        "lowBeam",
        "positionLamp",
        "turnLndicatorLeft",
        "turnLndicatorRight",
        "lfTyrePressure",
        "rfTyrePressure",
        "lrTyrePressure",
        "rrTyrePressure",
        "remainedPowerMile",
        "totalOdometer",
        "vehicleSpeed",
        "soc",
        "socDsp",
        "chargeSoc",
        "chargDeltMins",
        "obcChrgInpAcI",
        "totalCurrent",
        "vehicleTemperature",
        "innerHumidity",
        "airConditioningSetTemperature",
        "lfPressureWarning",
        "rfPressureWarning",
        "lrPressureWarning",
        "rrPressureWarning",
        "hood",
        "energytrunk",
        "frontFoglamp",
        "rearFoglamp",
        "lat",
        "lng",
        "alti",
        "heading",
        "satNum",
        "gpsTime",
        "powerStatusFeedBack",
        "insulateResistance",
        "carStatus",
        "acChargeGunConnectionState",
        "dcDhargeGunConnectionState",
        "dcChargeGunConnectionState",
        "totalVoltage",
        "frontReqWindLevel",
        "steeringWheelHeating",
        "driverSeatHeatStatus",
        "driverSeatAirStatus",
        "passengerSeatHeatStatus",
        "passengerSeatAirStatus",
    }
)


def _s05_cabin_temp_c(value: Any) -> float | None:
    """S05 cabin temperature in C, or None for the car's 87.5 C placeholder."""
    temp = _as_float(value)
    return None if temp == S05_NO_CABIN_TEMP_C else temp


def _s05_humidity_percent(params: dict[str, Any]) -> float | None:
    """Convert S05 MQTT ``innerHumidity`` into a relative humidity percentage."""
    return _relative_humidity_percent(
        _absolute_humidity_gm3(params.get("innerHumidity")),
        _s05_cabin_temp_c(params.get("vehicleTemperature")),
    )


def _charge_state(value: Any) -> int | None:
    parsed = _as_int(value)
    if parsed in _CHARGE_STATES:
        return parsed
    return None


def _gun_connected(value: Any) -> bool | None:
    """Return whether a raw gun field says connected. Only 0 means unplugged."""
    code = _as_int(value)
    if code is None:
        return None
    return code != 0


def _charge_gun_flags(
    state: int | None, ac_raw: Any, dc_raw: Any
) -> tuple[bool | None, bool | None, bool | None]:
    """Return (cable plugged, AC gun, DC gun).

    States 1-4 and 8 identify the gun. State 0 means unplugged on every S05:
    the raw AC field can stay at 1 for a long time after the cable is removed.
    State 5 means the charge stopped with the cable still connected.
    """
    if state in _AC_GUN_STATES | _DC_GUN_STATES:
        return True, state in _AC_GUN_STATES, state in _DC_GUN_STATES
    if state == 5:
        if _gun_connected(dc_raw):
            return True, False, True
        return True, True, False
    if state == 0:
        return False, False, False
    ac_gun = _gun_connected(ac_raw)
    dc_gun = _gun_connected(dc_raw)
    if ac_gun or dc_gun:
        plugged: bool | None = True
    elif ac_gun is False or dc_gun is False:
        plugged = False
    else:
        plugged = None
    return plugged, ac_gun, dc_gun


def _clean_charge_magnitude(value: Any) -> float | None:
    """Return a believable charging current as a positive magnitude, in amps."""
    current = _as_float(value)
    if current is None or abs(current) > _MAX_CHARGE_CURRENT_A:
        return None
    return abs(current)


def _s05_charge_currents(
    ac_value: Any, dc_value: Any, state: int | None
) -> tuple[float | None, float | None, float | None]:
    """Return (AC amps, DC amps, active amps) for one S05 report.

    Negative readings use the battery sign and are published as magnitudes.
    -400 A is the DC module-init sentinel and is unknown, not 400 A. Known
    states that are not actively charging publish 0 instead of a stale current.
    """
    ac_raw = _as_float(ac_value)
    dc_raw = _as_float(dc_value)
    dc_is_sentinel = dc_raw is not None and (
        dc_raw == -_WAKE_DC_CURRENT_SENTINEL_A
        or (state != 4 and abs(dc_raw) >= _WAKE_DC_CURRENT_SENTINEL_A)
    )
    ac_reported = ac_raw is not None
    dc_reported = dc_raw is not None and not dc_is_sentinel
    ac_amps = _clean_charge_magnitude(ac_value)
    dc_amps = None if dc_is_sentinel else _clean_charge_magnitude(dc_value)
    if state == 4:
        return (0.0 if ac_reported else None), dc_amps, dc_amps
    if state == 3:
        return ac_amps, (0.0 if dc_reported else None), ac_amps
    if state is not None:
        return (
            0.0 if ac_reported else None,
            0.0 if dc_reported else None,
            0.0 if ac_reported or dc_reported else None,
        )
    active = ac_amps if ac_amps not in (None, 0) else dc_amps
    if active is None and ac_amps is not None:
        active = 0.0
    return ac_amps, dc_amps, active


def _connection_code(connected: bool | None) -> int | None:
    """Map a cable flag onto ``chargeConStatus``.

    The cable entity treats 0 and 1 as unplugged and any other value as plugged.
    """
    if connected is None:
        return None
    return 3 if connected else 0


def _dc_gun_code(connected: bool | None) -> int | None:
    """Map a DC gun flag onto ``dcChargeGunConnectStatus``.

    The binary sensor treats 0 as connected, which is the S07 REST polarity.
    """
    if connected is None:
        return None
    return 0 if connected else 1


def _shared_charge_status(state: int | None) -> int | None:
    """Map S05 ``ChrgSts`` onto the charging entity.

    A non-zero ``chargeStatus`` means actively charging. States 3 and 4 are
    kept so AC and DC stay distinct. Stopped, plugged-idle, schedule-wait and
    unplugged are 0.
    """
    if state in _CHARGING_STATES:
        return state
    if state is None:
        return None
    return 0


def _pick_present(sources: list[dict[str, Any]], keys: tuple[str, ...]) -> Any:
    for source in sources:
        for key in keys:
            if key in source and source[key] is not None:
                return source[key]
    return None


def _sources_have(sources: list[dict[str, Any]], keys: tuple[str, ...]) -> bool:
    return any(key in source for source in sources for key in keys)


def normalize_condition_fuel(condition: dict[str, Any]) -> None:
    """Copy REST or MQTT fuel readings into ``condition["fuel"]`` when present.

    Canonical keys are ``levelPercent``, ``volumeL`` and ``remainingRangeKm``.
    No tank-capacity field is kept: the car does not report one. A payload with
    no fuel keys, including an S07 or S05 BEV, is left unchanged.
    """
    if not isinstance(condition, dict):
        return
    sources: list[dict[str, Any]] = []
    fuel = condition.get("fuel")
    status = condition.get("vehicleStatus")
    if isinstance(fuel, dict):
        sources.append(fuel)
    if isinstance(status, dict):
        sources.append(status)
    has_level = _sources_have(sources, _FUEL_LEVEL_KEYS)
    has_volume = _sources_have(sources, _FUEL_VOLUME_KEYS)
    has_range = _sources_have(sources, _FUEL_RANGE_KEYS)
    if not (has_level or has_volume or has_range):
        return
    level = _percent_or_none(_as_int(_pick_present(sources, _FUEL_LEVEL_KEYS))) if has_level else None
    volume = _as_float(_pick_present(sources, _FUEL_VOLUME_KEYS)) if has_volume else None
    remaining_km = _as_int(_pick_present(sources, _FUEL_RANGE_KEYS)) if has_range else None
    if level is None and volume is None and remaining_km is None:
        if isinstance(fuel, dict):
            condition.pop("fuel", None)
        return
    condition["fuel"] = {
        "levelPercent": level,
        "volumeL": volume,
        "remainingRangeKm": remaining_km,
    }


def _iso_to_millis(value: Any) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return int(parsed.timestamp() * 1000)


def _first(params: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = params.get(key)
        if value is not None:
            return value
    return None


def _s05_condition_from_params(params: dict[str, Any]) -> dict[str, Any]:
    latest = _first(params, "latestDate", "lastUpdatedAt")
    inside_c = _s05_cabin_temp_c(params.get("vehicleTemperature"))
    outside_c = _as_float(_first(params, "outsideTemperature", "externalTemperature"))
    target_c = _as_float(params.get("airConditioningSetTemperature"))
    charge_state = _charge_state(params.get("ChrgSts"))
    ac_current, dc_current, active_current = _s05_charge_currents(
        _first(params, "BattACChrgInCurr", "battACChrgInCurr"),
        _first(params, "BattDCChrgInCurr", "battDCChrgInCurr"),
        charge_state,
    )
    plugged, _ac_gun, dc_gun = _charge_gun_flags(
        charge_state,
        params.get("acChargeGunConnectionState"),
        _first(params, "dcChargeGunConnectionState", "dcDhargeGunConnectionState"),
    )
    condition: dict[str, Any] = {
        "lastUpdatedAt": _iso_to_millis(latest) or int(time.time() * 1000),
        "vehicleStatus": {
            "soc": _percent_or_none(_as_int(_first(params, "soc", "socDsp", "remainPower"))),
            "drvMileage": _as_int(_first(params, "remainedPowerMile", "totalResidualMileage")),
            "totalMileage": _as_float(params.get("totalOdometer")),
            "engineSts": _as_int(params.get("engineStatus")),
            "connectStatus": 1,
            "powerStatus": _as_int(params.get("powerStatusFeedBack")),
            "epbSts": _as_int(params.get("electronichandbrakeStatus")),
            "steeringWheelHeater": _as_int(params.get("steeringWheelHeating")),
            "steeringWheelHeaterLevel": _as_int(params.get("steeringWheelHeating")),
            "mileageYesterday": _as_float(params.get("totalMeterYesterday")),
            "tripMileage": _as_float(params.get("igniteCumulativeMileage")),
            "insulateResistance": _as_float(params.get("insulateResistance")),
            "keyLowPower": _as_int(params.get("keyLowPower")),
        },
        "hvac": {
            "insideTemp": inside_c * 10 if inside_c is not None else None,
            "outsideTemp": outside_c * 10 if outside_c is not None else None,
            "insideHumidity": _s05_humidity_percent(params),
            "insideHumidityRaw": _as_float(params.get("innerHumidity")),
            "remoteTemp": target_c * 10 if target_c is not None else None,
            "acStatus": _as_int(params.get("airStatus")),
            "defrostStatus": _as_int(params.get("frontDefrostStatus")),
            "insideAirQualityLevel": _as_int(params.get("airPurifierStatus")),
            "airRecycleStatus": _as_int(params.get("airRecycleStatus")),
            "fanLevel": _as_int(params.get("airConditioningHairRatings")),
        },
        "warningLights": {
            "battery12v": _as_int(params.get("batt12VLightStatus")),
            "tpms": _as_int(params.get("tpmsLightStatus")),
            "brakeFluid": _as_int(params.get("brakeFluidLightStatus")),
            "brake": _as_int(params.get("brakeLightStatus")),
            "powerLimit": _as_int(params.get("powerLimitLightStatus")),
            "powerSystem": _as_int(params.get("powerSystemLightStatus")),
            "tractionBatteryLow": _as_int(params.get("bcuBattSocLightStatus")),
            "coolantTemperature": _as_int(params.get("coolanTemperatureLightStatus")),
        },
        "charge": {
            "chargeStatus": _shared_charge_status(charge_state),
            "chargeConStatus": _connection_code(plugged),
            "acChargeCurrent": ac_current,
            "dcChargeCurrent": dc_current,
            "chargeCurrent": active_current,
            "remainChargeTime": remaining_charge_minutes(
                params.get("chargDeltMins"),
                actively_charging=charge_state in _CHARGING_STATES,
            ),
            "dcChargeGunConnectStatus": _dc_gun_code(dc_gun),
            "chargeCoverStatus": _as_int(params.get("chargeCoverStatus")),
        },
        "door": {
            "doors": [
                _as_int(params.get("driverDoor")),
                _as_int(params.get("passengerDoor")),
                _as_int(params.get("leftRearDoor")),
                _as_int(params.get("rightRearDoor")),
            ],
            "trunk": _as_int(params.get("trunk")),
            "hood": _as_int(params.get("hoodStatus")),
            "driverLock": _as_int(params.get("driverDoorLock")),
            "passengerLock": _as_int(params.get("passengerDoorLock")),
        },
        "window": {
            "windows": [
                _as_int(params.get("diverWindow")),
                _as_int(params.get("passengerWindow")),
                _as_int(params.get("leftRearWindow")),
                _as_int(params.get("rightRearWindow")),
            ],
            "degrees": [
                _as_int(params.get("leftAnteriorWindowDegree")),
                _as_int(params.get("rightAnteriorWindowDegree")),
                _as_int(params.get("leftRearWindowDegree")),
                _as_int(params.get("rightRearWindowDegree")),
            ],
            "sunroofDegree": _as_int(params.get("skyWindowDegree")),
        },
        "lamp": {
            "highBeam": _as_int(params.get("highBeam")),
            "lowBeam": _as_int(params.get("lowBeam")),
            "positionLamp": _as_int(params.get("positionLamp")),
            "frontFoglamp": _as_int(params.get("frontFoglamp")),
            "rearFoglamp": _as_int(params.get("rearFoglamp")),
            "leftTurn": _as_int(params.get("turnLndicatorLeft")),
            "rightTurn": _as_int(params.get("turnLndicatorRight")),
        },
        "tire": {
            "leftFront": {"pressure": _as_float(params.get("lfTyrePressure")), "warning": _as_int(params.get("lfPressureWarning"))},
            "rightFront": {"pressure": _as_float(params.get("rfTyrePressure")), "warning": _as_int(params.get("rfPressureWarning"))},
            "leftBack": {"pressure": _as_float(params.get("lrTyrePressure")), "warning": _as_int(params.get("lrPressureWarning"))},
            "rightBack": {"pressure": _as_float(params.get("rrTyrePressure")), "warning": _as_int(params.get("rrPressureWarning"))},
        },
        "seat": {
            "rightFront": {
                "level": _as_int(params.get("driverSeatHeatStatus")),
                "heatStatus": _as_int(params.get("driverSeatHeatStatus")),
                "ventStatus": _as_int(params.get("driverSeatAirStatus")),
            },
            "leftFront": {
                "level": _as_int(params.get("passengerSeatHeatStatus")),
                "heatStatus": _as_int(params.get("passengerSeatHeatStatus")),
                "ventStatus": _as_int(params.get("passengerSeatAirStatus")),
            },
        },
        "rawS05": params,
    }
    if any(key in params for key in ("remainingFuel", "fuelLeftover", "remainedOilMile")):
        condition["fuel"] = {
            "levelPercent": _percent_or_none(_as_int(params.get("remainingFuel")))
            if "remainingFuel" in params
            else None,
            "volumeL": _as_float(params.get("fuelLeftover")) if "fuelLeftover" in params else None,
            "remainingRangeKm": _as_int(params.get("remainedOilMile")) if "remainedOilMile" in params else None,
        }
    normalize_condition_fuel(condition)
    if any(
        key in params
        for key in (
            "lat",
            "lng",
            "carLocationLatitude",
            "carLocationLongitude",
            "locationSwitch",
            "gpsTime",
        )
    ):
        condition["locationGeo"] = {
            "lat": _first(params, "lat", "carLocationLatitude"),
            "lng": _first(params, "lng", "carLocationLongitude"),
            "alti": params.get("alti"),
            "heading": params.get("heading"),
            "satNum": params.get("satNum"),
            "gpsTime": params.get("gpsTime"),
            "locationSwitch": params.get("locationSwitch"),
        }
    return condition


def _drop_none(value: Any) -> Any:
    """Return a copy of a nested dict without None leaves or emptied dicts."""
    if not isinstance(value, dict):
        return value
    out = {}
    for key, item in value.items():
        item = _drop_none(item)
        if item is None or item == {}:
            continue
        out[key] = item
    return out


def _tenths(value: Any) -> float | None:
    """Celsius as tenths of a degree for the shared condition shape."""
    parsed = _as_float(value)
    return parsed * 10 if parsed is not None else None


def _max_known(*values: int | None) -> int | None:
    """Return the highest known int value, or None if none are present."""
    return max((value for value in values if value is not None), default=None)


def _lit(value: Any) -> int | None:
    """1 for a lit S07 light, 0 for off, None for anything else (such as 3)."""
    number = _as_int(value)
    return number if number in (0, 1) else None


def _open_or_closed(value: Any) -> int | None:
    """1 for open, 0 for closed, None for anything else (such as 3)."""
    number = _as_int(value)
    return number if number in (0, 1) else None


def _live_charge_minutes(value: Any) -> int | None:
    """Minutes to full, or None for 0 and the 8191 placeholder."""
    minutes = _as_int(value)
    return minutes if minutes is not None and 0 < minutes < _CHARGE_TIME_SENTINEL else None


def _live_car_status(value: Any) -> int | None:
    """Return the live carStatus when it is 1 (in use) or 2 (parked)."""
    status = _as_int(value)
    return status if status in (1, 2) else None


def _live_seat_level(value: Any) -> int | None:
    """S07 live seat gear over MQTT: 0-3, with 6 meaning off."""
    level = _as_int(value)
    if level == 6:
        return 0
    return level if level in (0, 1, 2, 3) else None


def clamp_ac_temperature(target_c: float) -> float:
    """Clamp an air-conditioning target to what the gateway accepts."""
    return min(AC_MAX_TEMP_C, max(AC_MIN_TEMP_C, float(target_c)))


def door_locked(value: Any) -> bool | None:
    """Whether a door lock reads locked (0); None when missing or 3 (no reading)."""
    parsed = _as_int(value)
    return None if parsed is None or parsed == 3 else parsed == 0


def _rest_fuel(raw: Any) -> dict[str, Any]:
    """Map the REST fuel block onto canonical keys, or {} when no positive reading exists."""
    if not isinstance(raw, dict):
        return {}
    range_km = next((_as_int(raw.get(key)) for key in _FUEL_RANGE_KEYS if _as_int(raw.get(key))), None)
    fuel = {
        "levelPercent": _percent_or_none(_as_int(_first(raw, "leftPercent", "levelPercent"))),
        "volumeL": _as_float(_first(raw, "leftVolume", "volumeL")),
        "remainingRangeKm": range_km,
    }
    if not any(isinstance(value, int | float) and value > 0 for value in fuel.values()):
        return {}
    return {key: value for key, value in fuel.items() if value is not None}


def _s05_rest_waiting_for_schedule(condition: dict[str, Any]) -> None:
    """Normalize S05 REST chargeStatus 8 (waiting for schedule) to plugged, not charging."""
    charge = condition.get("charge")
    if isinstance(charge, dict) and _as_int(charge.get("chargeStatus")) == 8:
        charge["chargeStatus"] = 0
        charge["chargeConStatus"] = 3


def s05_warning_registers(rest_condition: dict[str, Any]) -> dict[str, Any]:
    """Return warning registers from an S05 REST condition when the car is not off."""
    status = rest_condition.get("vehicleStatus")
    if not isinstance(status, dict) or _as_int(status.get("powerStatus")) == 0:
        return {}
    return {key: status[key] for key in S05_WARNING_REGISTERS if status.get(key) is not None}


def drop_stale_warning_lights(accumulated: dict[str, Any], params: dict[str, Any]) -> None:
    """Drop stale wake self-test light bits when power transitions into ready."""
    incoming = _as_int(params.get("powerStatusFeedBack"))
    if incoming != POWER_READY:
        return
    if _as_int(accumulated.get("powerStatusFeedBack")) == POWER_READY:
        return
    for key in S05_WARNING_LIGHT_SIGNALS - params.keys():
        accumulated.pop(key, None)


def drop_parked_current(accumulated: dict[str, Any], params: dict[str, Any]) -> None:
    """Forget pack current once a switched-off S07 reports voltage without it."""
    if "totalVoltage" not in params or "totalCurrent" in params or _as_int(params.get("powerStatusFeedBack")) != 0:
        return
    accumulated.pop("totalCurrent", None)
    accumulated.pop("battDCChrgInCurr", None)


def _live_plug_state(params: dict[str, Any]) -> dict[str, Any]:
    """Translate S07 live gun states onto danperks/ha-deepal's charge fields.

    Preserves this integration's polarity: ``chargeConStatus == 3`` means AC
    plugged (0 unplugged), and ``dcChargeGunConnectStatus == 0`` means DC
    plugged (1 unplugged).
    """
    ac = _as_int(params.get("acChargeGunConnectionState"))
    dc = _as_int(_first(params, "dcDhargeGunConnectionState", "dcChargeGunConnectionState"))
    if ac == 0 and dc == 0:
        return {"chargeConStatus": 0, "dcChargeGunConnectStatus": 1, "chargeStatus": 1, "remainChargeTime": 0}
    state: dict[str, Any] = {}
    if ac == 1:
        state["chargeConStatus"] = 3
    if dc == 1:
        state["dcChargeGunConnectStatus"] = 0
        state["chargeConStatus"] = 3
    elif dc == 0 and ac == 1:
        state["dcChargeGunConnectStatus"] = 1
    charging = _as_int(params.get("batteryChargeStatus"))
    if state and charging in LIVE_CHARGE_STATES:
        state["chargeStatus"] = 6 if charging == 1 else 1
        if charging != 1:
            state["remainChargeTime"] = 0
    return state


def _tlv_condition_overlay(params: dict[str, Any]) -> dict[str, Any]:
    """Map S07 (TLV) live MQTT signals onto the shared REST condition shape.

    Keeps danperks/ha-deepal's existing front door/window order and seat
    positions (``rightFront`` = driver, ``leftFront`` = passenger) so live
    pushes agree with existing entities and history.
    """
    degrees = [
        _as_int(params.get("leftAnteriorWindowDegree")),
        _as_int(params.get("rightAnteriorWindowDegree")),
        _as_int(params.get("leftRearWindowDegree")),
        _as_int(params.get("rightRearWindowDegree")),
    ]
    window: dict[str, Any] = {}
    if all(degree is not None and 0 <= degree <= 100 for degree in degrees):
        window = {"openDegree": degrees, "windows": [1 if degree else 0 for degree in degrees]}
    doors = [
        _as_int(params.get("driverDoor")),
        _as_int(params.get("passengerDoor")),
        _as_int(params.get("leftRearDoor")),
        _as_int(params.get("rightRearDoor")),
    ]
    push_lat = _as_float(params.get("lat"))
    push_lng = _as_float(params.get("lng"))
    location_geo: dict[str, Any] | None = {
        "lat": push_lat,
        "lng": push_lng,
        "alti": _as_float(params.get("alti")),
        "heading": _as_float(params.get("heading")),
        "satNum": _as_int(params.get("satNum")),
        "gpsTime": params.get("gpsTime"),
    }
    if push_lat in (None, 0.0) and push_lng in (None, 0.0):
        location_geo = None
    overlay = {
        "vehicleStatus": {
            "drvMileage": _as_int(params.get("remainedPowerMile")),
            "totalMileage": _as_float(params.get("totalOdometer")),
            "powerStatus": _as_int(params.get("powerStatusFeedBack")),
            "steeringWheelHeater": (
                {1: 0, 2: 1}.get(sw)
                if (sw := _as_int(params.get("steeringWheelHeating"))) is not None
                else None
            ),
            "status": _live_car_status(params.get("carStatus")),
            "speed": _as_float(params.get("vehicleSpeed")),
            "soc": _percent_or_none(_as_int(_first(params, "socDsp", "soc"))),
            "insulateResistance": _as_float(params.get("insulateResistance")),
        },
        "charge": {
            "soc": _percent_or_none(_as_int(_first(params, "socDsp", "soc"))),
            "maxSocPercent": _percent_or_none(_as_int(params.get("chargeSoc"))),
            "remainChargeTime": _live_charge_minutes(params.get("chargDeltMins")),
            "acChargeCurrent": _as_float(params.get("obcChrgInpAcI")),
            "dcChargeCurrent": _as_float(params.get("totalCurrent")),
            **_live_plug_state(params),
        },
        "door": {
            "doors": doors if None not in doors else None,
            "driverLock": _as_int(params.get("driverDoorLock")),
            "passengerLock": _as_int(params.get("passengerDoorLock")),
            "hood": _as_int(params.get("hood")),
            "trunk": _open_or_closed(params.get("energytrunk")),
        },
        "window": window,
        "seat": {
            "rightFront": {
                "heatStatus": _live_seat_level(params.get("driverSeatHeatStatus")),
                "ventStatus": _live_seat_level(params.get("driverSeatAirStatus")),
            },
            "leftFront": {
                "heatStatus": _live_seat_level(params.get("passengerSeatHeatStatus")),
                "ventStatus": _live_seat_level(params.get("passengerSeatAirStatus")),
            },
        },
        "lamp": {
            "highBeam": _as_int(params.get("highBeam")),
            "lowBeam": _as_int(params.get("lowBeam")),
            "positionLamp": _as_int(params.get("positionLamp")),
            "leftTurn": _as_int(params.get("turnLndicatorLeft")),
            "rightTurn": _as_int(params.get("turnLndicatorRight")),
            "frontFoglamp": _as_int(params.get("frontFoglamp")),
            "rearFoglamp": _as_int(params.get("rearFoglamp")),
        },
        "tire": {
            position: {"pressure": _as_float(params.get(key)), "warning": _as_int(params.get(warning))}
            for position, key, warning in (
                ("leftFront", "lfTyrePressure", "lfPressureWarning"),
                ("rightFront", "rfTyrePressure", "rfPressureWarning"),
                ("leftBack", "lrTyrePressure", "lrPressureWarning"),
                ("rightBack", "rrTyrePressure", "rrPressureWarning"),
            )
        },
        "hvac": {
            "insideTemp": _tenths(params.get("vehicleTemperature")),
            "insideHumidity": cabin_humidity_percent(params.get("innerHumidity")),
            "remoteTemp": _tenths(params.get("airConditioningSetTemperature")),
        },
        "warningLights": {
            "battery12v": _lit(params.get("batt12VLightStatus")),
            "tpms": _lit(params.get("tpmsLightStatus")),
            "brakeFluid": _lit(params.get("brakeFluidLightStatus")),
            "brake": _lit(params.get("brakeLightStatus")),
            "powerLimit": _lit(params.get("powerLimitLightStatus")),
            "powerSystem": _lit(params.get("powerSystemLightStatus")),
            "tractionBatteryLow": _lit(params.get("bcuBattSocLightStatus")),
            "coolantTemperature": _lit(params.get("coolanTemperatureLightStatus")),
        },
        "locationGeo": location_geo,
        "rawMqtt": dict(params),
    }
    return _drop_none(overlay)


def merge_condition(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Return ``base`` with ``overlay`` deep-merged on top."""
    merged = dict(base)
    for key, value in overlay.items():
        current = merged.get(key)
        merged[key] = merge_condition(current, value) if isinstance(current, dict) and isinstance(value, dict) else value
    return merged


def _sda_params_from_body(body: Any) -> dict[str, Any]:
    """Extract the flat signal dict from an E07 SDA condition response."""
    if not isinstance(body, dict):
        return {}
    candidates: list[Any] = [body]
    for key in ("data", "result", "condition"):
        nested = body.get(key)
        if isinstance(nested, dict):
            candidates.append(nested)
            for inner_key in ("data", "params", "carCondition"):
                inner = nested.get(inner_key)
                if isinstance(inner, dict):
                    candidates.append(inner)
    for candidate in candidates:
        if any(key in candidate for key in _SDA_SIGNAL_KEYS):
            return candidate
    return {}


def _sda_status(value: Any, closed_value: int = 2) -> int | None:
    """Map an SDA status signal to 1 (open) or 0 (closed), or None if absent."""
    parsed = _as_int(value)
    if parsed is None:
        return None
    return 0 if parsed == closed_value else 1


def _sda_lock(value: Any) -> int | None:
    """Map an SDA lock signal to REST convention (0 = locked, 2 means locked on E07)."""
    parsed = _as_int(value)
    if parsed is None:
        return None
    return 0 if parsed == 2 else 1


def _sda_gun_connected(value: int | None) -> bool | None:
    """Whether an E07 connector signal says plugged in (0 and 1 mean unplugged)."""
    return None if value is None else value not in (0, 1)


def _sda_charge_status(
    raw_status: int | None,
    ac_amps: float | None,
    dc_amps: float | None,
    battery_amps: float | None,
) -> int | None:
    """Map E07 BcuChrgSts onto REST charge status (6 = charging, 1 = not)."""
    if raw_status in (1, 2, 3, 4):
        return 6
    if raw_status == 0:
        return 1
    if (ac_amps and ac_amps > 0.5) or (dc_amps and dc_amps > 0.5) or (battery_amps and battery_amps < -0.5):
        return 6
    return None if raw_status is None else 1


def _sda_condition_from_params(params: dict[str, Any]) -> dict[str, Any]:
    """Map flat E07 SDA condition signals into the shared nested condition shape."""
    soc = _percent_or_none(_as_int(params.get("VIUSocDisp")))
    if soc is None:
        raw_soc = _as_float(params.get("BcuSocDisp"))
        soc = _percent_or_none(round(raw_soc)) if raw_soc is not None else None
    ac_connected = _sda_gun_connected(_as_int(params.get("AcChrgCnctrSts")))
    dc_connected = _sda_gun_connected(_as_int(params.get("DcChrgCnctrSts")))
    battery_amps = _as_float(params.get("BcuBattI"))
    ac_amps = _as_float(params.get("ObcChrgInpAcIL1"))
    dc_amps = _as_float(params.get("ObcChrgDcI"))
    charge_status = _sda_charge_status(_as_int(params.get("BcuChrgSts")), ac_amps, dc_amps, battery_amps)
    cable_connected = True if charge_status == 6 or dc_connected else ac_connected
    charge_minutes = remaining_charge_minutes(
        params.get("BcuChrgTiDisp"),
        actively_charging=charge_status == 6,
    )
    return {
        "lastUpdatedAt": int(time.time() * 1000),
        "vehicleStatus": {
            "soc": soc,
            "drvMileage": _as_int(params.get("VcuResiMilg")),
            "totalMileage": _as_float(params.get("CdcTotMilg")),
            "speed": _as_float(params.get("EspVehSpd")),
            "engineSts": _as_int(params.get("VcuRdySts")),
            "connectStatus": 1,
            "powerStatus": _as_int(params.get("BcmPwrStsFb")),
            "steeringWheelHeater": _as_int(params.get("SteeringHeat")),
        },
        "charge": {
            "chargeStatus": charge_status,
            "chargeConStatus": _connection_code(cable_connected),
            "dcChargeGunConnectStatus": _dc_gun_code(dc_connected),
            "chargeCurrent": max(0.0, -battery_amps) if battery_amps is not None else None,
            "acChargeCurrent": ac_amps,
            "dcChargeCurrent": dc_amps,
            "remainChargeTime": charge_minutes,
            "maxSocPercent": _percent_or_none(_as_int(params.get("TboxSocChrgTarSet"))),
        },
        "door": {
            "doors": [
                _sda_status(params.get("DrvrDoorSts")),
                _sda_status(params.get("PassDoorSts")),
                _sda_status(params.get("LeReDoorSts")),
                _sda_status(params.get("RiReDoorSts")),
            ],
            "trunk": _sda_status(params.get("ObjStTypePLGDoorSt")),
            "hood": _sda_status(params.get("FrtGateSts")),
            "driverLock": _sda_lock(params.get("DrvrDoorLockLogicSts")),
            "passengerLock": _sda_lock(params.get("PassDoorLockLogicSts")),
        },
        "window": {
            "windows": [
                _as_int(params.get("DrvrWinPos")),
                _as_int(params.get("PassWinPos")),
                _as_int(params.get("LeReWinPos")),
                _as_int(params.get("RiReWinPos")),
            ],
        },
        "hvac": {
            "insideTemp": _tenths(params.get("ITMSAcIntT")),
            "remoteTemp": _tenths(params.get("ITMSDrvrAutT")),
            "acStatus": _as_int(params.get("ITMSACOnOff")),
            "insidePm25": _as_float(params.get("ITMSPm25InCarDens")),
            "insideAirQualityLevel": _as_int(params.get("ITMSAirQlyInCarLvl")),
            "defrostStatus": _as_int(params.get("ITMSFrntDefroster")),
        },
        "seat": {
            "rightFront": {
                "heatStatus": _as_int(params.get("DrHeatGear")),
                "ventStatus": _as_int(params.get("DrVentGear")),
            },
            "leftFront": {
                "heatStatus": _as_int(params.get("PsgHeatGear")),
                "ventStatus": _as_int(params.get("PsgVentGear")),
            },
            "leftBack": {
                "heatStatus": _as_int(params.get("RearLeHeatGear")),
                "ventStatus": _as_int(params.get("RearLeVentGear")),
            },
            "rightBack": {
                "heatStatus": _as_int(params.get("RearRiHeatGear")),
                "ventStatus": _as_int(params.get("RearRiVentGear")),
            },
        },
        "lamp": {
            "highBeam": _max_known(
                _as_int(params.get("HCM_LeHiBeSt")),
                _as_int(params.get("HCM_RiHiBeSt")),
            ),
            "lowBeam": _max_known(
                _as_int(params.get("HCM_LeLoBeSt")),
                _as_int(params.get("HCM_RiLoBeSt")),
            ),
        },
        "rawSda": params,
    }


def _signal_keys_used(function: Any) -> frozenset[str]:
    tree = ast.parse(inspect.getsource(function))
    keys: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "get":
            args = node.args[:1]
        elif isinstance(func, ast.Name) and func.id == "_first":
            args = node.args[1:]
        else:
            continue
        keys.update(a.value for a in args if isinstance(a, ast.Constant) and isinstance(a.value, str))
    return frozenset(keys)


@functools.cache
def _sda_mapped_keys() -> frozenset[str]:
    return _signal_keys_used(_sda_condition_from_params)


@functools.cache
def _s05_mapped_keys() -> frozenset[str]:
    return _signal_keys_used(_s05_condition_from_params)


def _unmapped_attributes(raw: Any, mapped_keys: frozenset[str]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    redacted = _redact_signals(raw)
    return {
        str(key): redacted[key]
        for key in sorted(set(raw) - mapped_keys, key=str)
        if str(key) not in _RESERVED_ATTRIBUTES
    }


def sda_unmapped_attributes(raw: Any) -> dict[str, Any]:
    """Return unmapped E07 SDA signals with private fields redacted."""
    return _unmapped_attributes(raw, _sda_mapped_keys())


def mqtt_unmapped_attributes(raw: Any) -> dict[str, Any]:
    """Return unmapped S05 MQTT signals with private fields redacted."""
    return _unmapped_attributes(raw, _s05_mapped_keys())


def tlv_unmapped_attributes(raw: Any) -> dict[str, Any]:
    """Return unmapped S07 TLV live MQTT signals with private fields redacted."""
    return _unmapped_attributes(raw, _TLV_MAPPED_KEYS)


def unmapped_signal_keys(raw: dict[str, Any], *, sda: bool, tlv: bool = False) -> list[str]:
    """Return raw signal names in ``raw`` that the condition mapper ignores."""
    if tlv:
        return sorted(set(raw) - _TLV_MAPPED_KEYS)
    mapper = _sda_condition_from_params if sda else _s05_condition_from_params
    return sorted(set(raw) - _signal_keys_used(mapper))


def parse_retry_after(value: Any, now: datetime | None = None) -> float | None:
    """Parse an HTTP Retry-After header (delta seconds or HTTP date)."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - (now or datetime.now(UTC))).total_seconds()
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def _session_invalid_message(msg: Any) -> bool:
    text = str(msg or "").lower()
    return "invalided token" in text or "invalid token" in text or "token expired" in text


def is_transient_error(err: BaseException) -> bool:
    """Return whether an error is likely a temporary network/server outage."""
    if isinstance(err, (DeepalAuthError, DeepalCommandNotReady, DeepalRateLimitError, DeepalSessionInvalidated)):
        return False
    return isinstance(err, (TimeoutError, ConnectionError, OSError, ClientError, DeepalApiError))


class DeepalApiError(Exception):
    """Base API error."""


class DeepalAuthError(DeepalApiError):
    """Authentication failed or token expired."""


class DeepalCommandAuthError(DeepalAuthError):
    """Remote command key/session authentication failed."""


class DeepalCommandNotReady(DeepalApiError):
    """Remote command prerequisites are missing."""


class DeepalRateLimitError(DeepalApiError):
    """The API rate-limited the request."""

    def __init__(self, message: str = "", *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class DeepalSessionInvalidated(DeepalApiError):
    """The CA gateway rejected the session token as invalid or expired."""


def _exception_for_http_error(status: int, headers: Any, path: str) -> DeepalApiError:
    """Map an HTTP error status to the appropriate exception."""
    if status in (401, 403):
        return DeepalAuthError(f"Deepal auth failed: HTTP {status}")
    if status == 429:
        retry_after = parse_retry_after(headers.get("Retry-After") if headers is not None else None)
        return DeepalRateLimitError(f"Deepal rate limit: HTTP 429 for {path}", retry_after=retry_after)
    return DeepalApiError(f"Deepal HTTP error {status} for {path}")


@dataclass(slots=True)
class DeepalTokens:
    """Token bundle returned by the app login flow."""

    access_token: str
    refresh_token: str | None = None


class DeepalClient:
    """Minimal client for captured Deepal cloud endpoints."""

    def __init__(
        self,
        session: ClientSession,
        *,
        access_token: str,
        refresh_token: str | None,
        country: str,
        language: str,
        app_version: str,
        device_id: str,
        private_key_pem: str | None = None,
        enable_commands: bool = False,
        enable_api_logging: bool = False,
        rc_token: str | None = None,
        control_pin: str | None = None,
        cac_token: str | None = None,
        user_id: str | None = None,
        ca_token_kind: str | None = None,
        on_ca_token_kind: Callable[[str], None] | None = None,
        on_tokens_refreshed: Callable[[], None] | None = None,
    ) -> None:
        self._session = session
        self.tokens = DeepalTokens(access_token, refresh_token)
        self.country = country
        region = REGION_GATEWAYS.get((country or "").upper())
        cluster = region_for_country(country)
        self.base_url = region["base_url"] if region else cluster["base_url"]
        self.gateway_prefix = region["gateway"] if region else cluster["gateway"]
        self.ca_base_url = cluster.get("ca_base_url", CA_BASE_URL)
        self.sda_base_url = cluster.get("sda_base_url", SDA_BASE_URL)
        self.language = language
        self.app_version = app_version
        self.device_id = device_id
        self.enable_commands = enable_commands
        self.enable_api_logging = enable_api_logging
        self.rc_token = rc_token
        self.control_pin = control_pin
        self.cac_token = cac_token
        self.user_id = user_id
        self.ca_token_kind = ca_token_kind
        self.on_ca_token_kind = on_ca_token_kind
        self.on_tokens_refreshed = on_tokens_refreshed
        self._ca_tsp_token: str | None = None
        self._token_refresh_lock = asyncio.Lock()
        self._mqtt_config_cache: dict[str, tuple[dict[str, Any], float]] = {}
        self._mqtt_token_cache: tuple[str, float] | None = None
        self._sda_last_change: tuple[dict[str, Any], int] | None = None
        self.api_capture: deque[dict[str, Any]] = deque(maxlen=API_CAPTURE_MAX)
        self.last_mqtt_model_code: str | None = None
        self._private_key = self._load_private_key(private_key_pem) if private_key_pem else None
        # One broker client id (login_did) per account. The live session, the
        # one-shot poll, and S05 commands all take this lock before connecting.
        self._live_mqtt: Any = None
        self.mqtt_socket_active = False
        self.mqtt_socket_idle = asyncio.Event()
        self.mqtt_socket_idle.set()
        self.mqtt_transport_lock = asyncio.Lock()

    @property
    def live_mqtt(self) -> Any:
        """Return the supervised session while it is running, if any."""
        return self._live_mqtt

    def attach_live_mqtt(self, session: Any) -> None:
        """Register the session that currently owns live updates for this client."""
        self._live_mqtt = session

    def detach_live_mqtt(self, session: Any) -> None:
        """Drop the session registration when its task exits."""
        if self._live_mqtt is session:
            self._live_mqtt = None

    async def open_mqtt_connection(self, host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Open the MQTT broker socket used by telemetry and commands."""
        return await _open_mqtt_connection(host, port)

    def _live_mqtt_snapshot(self) -> dict[str, Any] | None:
        """Return the live session's merged condition while that socket is healthy."""
        live = self._live_mqtt
        if live is None or not live.healthy:
            return None
        latest = live.latest_condition()
        if isinstance(latest, dict) and latest:
            return latest
        return None

    async def _wait_for_live_snapshot(self, timeout: float = 18) -> dict[str, Any] | None:
        """Wait while a live socket is up so a poll does not open a second client id."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            snapshot = self._live_mqtt_snapshot()
            if snapshot is not None:
                return snapshot
            live = self._live_mqtt
            busy = self.mqtt_socket_active or (live is not None and live.healthy)
            if not busy or loop.time() >= deadline:
                return self._live_mqtt_snapshot()
            await asyncio.sleep(0.05)

    @property
    def commands_available(self) -> bool:
        """Return whether this client has enough material to call control endpoints."""
        return bool(self.enable_commands and self._private_key and (self.rc_token or self.control_pin))

    @property
    def commands_enabled(self) -> bool:
        """Return whether signed non-PIN remote commands can be sent."""
        return bool(self.enable_commands and self._private_key)

    @staticmethod
    def generate_login_keypair() -> tuple[str, str]:
        """Generate the RSA keypair used by the app login/signing flow."""
        key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        private_pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()
        public_pem = key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()
        pub_body = "\n".join(
            line for line in public_pem.splitlines() if "BEGIN" not in line and "END" not in line
        ) + "\n"
        return private_pem, pub_body

    @staticmethod
    def _load_private_key(private_key_pem: str):
        return serialization.load_pem_private_key(private_key_pem.encode(), password=None)

    @staticmethod
    def encrypt_request_value(value: str) -> str:
        """Encrypt mobile/password/control-PIN values like the Android app."""
        public_key = serialization.load_der_public_key(base64.b64decode(REQUEST_ENCRYPTION_PUBLIC_KEY))
        ciphertext = public_key.encrypt(value.encode(), padding.PKCS1v15())
        return base64.b64encode(ciphertext).decode()

    def _headers(
        self,
        *,
        include_auth: bool = True,
        tsp_token: str | None = None,
        header_overrides: dict[str, str] | None = None,
    ) -> dict[str, str]:
        headers = {
            "authorization": "",
            "appid": "ca",
            "language": self.language,
            "appversion": self.app_version,
            "apptype": "Android",
            "devicetype": "samsung",
            "deviceid": self.device_id,
            "selectcountry": self.country,
            "x-os-version": "9",
            "accept-language": self.language,
            "content-type": "application/json; charset=UTF-8",
            "user-agent": "okhttp/4.12.0",
        }
        if include_auth and self.tokens.access_token:
            headers["authorization"] = (
                f"{self.tokens.access_token}|{self.cac_token}"
                if self.cac_token and "|" not in self.tokens.access_token
                else self.tokens.access_token
            )
            # CA/VOT endpoints such as getConnConf reject requests with
            # "X-Tsp-User-Token is empty" unless a user token is also sent here.
            user_token = tsp_token or self.tokens.access_token.partition("|")[0]
            headers["X-Tsp-User-Token"] = user_token
            headers["X-VCS-User-Token"] = user_token
        if header_overrides:
            headers.update(header_overrides)
        return headers

    def _capture(self, kind: str, **fields: Any) -> None:
        if not self.enable_api_logging:
            return
        self.api_capture.append({"ts": datetime.now(UTC).isoformat(), "kind": kind, **fields})

    def _invalidate_mqtt_caches(self) -> None:
        self._mqtt_config_cache.clear()
        self._mqtt_token_cache = None

    async def _post(
        self,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        include_auth: bool = True,
        base_url: str | None = None,
        tsp_token: str | None = None,
        retry: bool = True,
        method: str = "POST",
        query: dict[str, Any] | None = None,
        header_overrides: dict[str, str] | None = None,
        return_body: bool = False,
        allow_token_refresh: bool = True,
    ) -> Any:
        """Send one API request, retrying transient network failures when ``retry`` is set.

        Physical vehicle commands must pass ``retry=False``: a request that timed
        out may still have reached the car, and resending it repeats the action.
        """
        if base_url is None:
            base_url = self.base_url
        if self.gateway_prefix != DEFAULT_GATEWAY and path.startswith(DEFAULT_GATEWAY + "/"):
            path = self.gateway_prefix + path[len(DEFAULT_GATEWAY):]
        url = f"{base_url}{path}"
        headers = self._headers(
            include_auth=include_auth,
            tsp_token=tsp_token,
            header_overrides=header_overrides,
        )
        stale_access_token = self.tokens.access_token
        started_at = time.monotonic()
        request_payload = payload or {}
        if self.enable_api_logging:
            redacted_req = _redact_for_log(request_payload)
            _LOGGER.warning(
                "Deepal API debug request path=%s headers=%s payload=%s",
                path,
                _safe_log_headers(headers),
                redacted_req,
            )
            self._capture(
                "request",
                method=method,
                path=path,
                headers=_safe_log_headers(headers),
                payload=redacted_req,
            )
        request_body = json.dumps(request_payload, separators=(",", ":"), ensure_ascii=False)
        attempts = _TRANSIENT_RETRY_ATTEMPTS if retry else 1
        body: Any = None
        status = 0
        for attempt in range(1, attempts + 1):
            try:
                if method.upper() == "GET":
                    ctx = (
                        self._session.get(url, params=query, headers=headers, timeout=30)
                        if query is not None
                        else self._session.get(url, headers=headers, timeout=30)
                    )
                elif query is not None:
                    ctx = self._session.post(url, data=request_body, params=query, headers=headers, timeout=30)
                else:
                    ctx = self._session.post(url, data=request_body, headers=headers, timeout=30)
                async with ctx as resp:
                    status = resp.status
                    resp.raise_for_status()
                    try:
                        body = await resp.json(content_type=None)
                    except (ValueError, TypeError) as err:
                        raise DeepalApiError(f"Non-JSON response for {path}: {type(err).__name__}") from err
                break
            except ClientResponseError as err:
                if self.enable_api_logging:
                    _LOGGER.warning(
                        "Deepal API debug HTTP error path=%s status=%s elapsed=%.3fs error=%s",
                        path,
                        err.status,
                        time.monotonic() - started_at,
                        type(err).__name__,
                    )
                    self._capture("http_error", path=path, status=err.status, error=type(err).__name__)
                raise _exception_for_http_error(err.status, err.headers, path) from err
            except (ClientError, TimeoutError) as err:
                if self.enable_api_logging:
                    _LOGGER.warning(
                        "Deepal API debug request error path=%s attempt=%s elapsed=%.3fs error=%s",
                        path,
                        attempt,
                        time.monotonic() - started_at,
                        type(err).__name__,
                    )
                    self._capture("request_error", path=path, attempt=attempt, error=type(err).__name__)
                if attempt >= attempts:
                    raise DeepalApiError(f"Deepal request failed for {path}: {err}") from err
                await asyncio.sleep(_TRANSIENT_RETRY_DELAY)

        if self.enable_api_logging:
            redacted_body = _redact_for_log(_without_serial(path, body))
            _LOGGER.warning(
                "Deepal API debug response path=%s status=%s elapsed=%.3fs body=%s",
                path,
                status,
                time.monotonic() - started_at,
                redacted_body,
            )
            self._capture("response", path=path, status=status, body=redacted_body)

        if not isinstance(body, dict):
            raise DeepalApiError(f"Unexpected Deepal response for {path}: {type(body).__name__}")
        if body.get("success") is False:
            code = body.get("code")
            msg = body.get("msg")
            if str(code) in RATE_LIMIT_CODES:
                raise DeepalRateLimitError(f"Deepal rate limit: {code} {msg}")
            if path.endswith("/serial-no/get") and str(code) == "COMMON_1_1_01_001":
                raise DeepalCommandAuthError(
                    "Deepal remote command signing was rejected. Reauthenticate the integration to register a new command key."
                )
            if code and (
                "AUTH" in str(code).upper()
                or str(code).startswith("401")
                or str(code) == "APP_1_1_02_004"
                or str(code) == "APP_1_1_02_005"
            ):
                if (
                    allow_token_refresh
                    and include_auth
                    and str(code) in ("APP_1_1_02_004", "APP_1_1_02_005")
                    and self.tokens.refresh_token
                    and await self._refresh_bearer_token(stale_access_token)
                ):
                    return await self._post(
                        path,
                        payload,
                        include_auth=include_auth,
                        base_url=base_url,
                        tsp_token=tsp_token,
                        retry=retry,
                        method=method,
                        query=query,
                        header_overrides=header_overrides,
                        return_body=return_body,
                        allow_token_refresh=False,
                    )
                raise DeepalAuthError(f"Deepal auth failed: {code} {msg}")
            if _session_invalid_message(msg) and base_url == self.ca_base_url:
                raise DeepalSessionInvalidated(f"Deepal API error for {path}: {code} {msg}")
            raise DeepalApiError(f"Deepal API error for {path}: {code} {msg}")
        return body if return_body else body.get("data")

    def _ca_tsp_tokens(self) -> dict[str, str]:
        """Candidate tokens for the CA gateway's X-Tsp-User-Token header.

        Accounts differ: some accept ``cacToken``, others the access-token half,
        and some (e.g. AU) require the full login token as stored.
        """
        full = (self.tokens.access_token or "").strip()
        access = full.removeprefix("Bearer ").partition("|")[0].strip()
        tokens: dict[str, str] = {}
        for kind, token in (("cac", self.cac_token), ("access", access), ("full", full)):
            if token and token not in tokens.values():
                tokens[kind] = token
        return tokens

    async def _post_ca(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        """POST to the regional CA gateway, trying candidate user tokens on APIGW_ errors."""
        tokens = self._ca_tsp_tokens()
        ordered = sorted(tokens.items(), key=lambda item: item[0] != (self.ca_token_kind or "access"))
        if not ordered:
            return await self._post(path, payload, base_url=self.ca_base_url)
        for index, (kind, token) in enumerate(ordered):
            try:
                data = await self._post(
                    path,
                    payload,
                    base_url=self.ca_base_url,
                    header_overrides={"X-Tsp-User-Token": token, "X-VCS-User-Token": token},
                )
            except DeepalAuthError:
                raise
            except DeepalApiError as err:
                if "APIGW_" not in str(err) or index == len(ordered) - 1:
                    raise
                continue
            self._ca_tsp_token = token
            if kind != self.ca_token_kind:
                self.ca_token_kind = kind
                if self.on_ca_token_kind is not None:
                    self.on_ca_token_kind(kind)
            return data
        raise DeepalApiError("No token is available for the CA gateway")

    async def _refresh_bearer_token(self, stale_access_token: str | None) -> bool:
        """Refresh the bearer token once outside the coordinator poll."""
        if (self.tokens.access_token or "") != (stale_access_token or ""):
            return True
        try:
            await self.refresh_tokens()
        except DeepalApiError:
            return False
        if self.on_tokens_refreshed is not None:
            self.on_tokens_refreshed()
        return True

    async def refresh_tokens(self) -> DeepalTokens:
        """Refresh the bearer token using a single-flight lock."""
        before = self.tokens.access_token
        async with self._token_refresh_lock:
            if self.tokens.access_token != before:
                return self.tokens
            return await self._refresh_tokens_locked()

    async def _refresh_tokens_locked(self) -> DeepalTokens:
        if not self.tokens.refresh_token:
            raise DeepalAuthError("No refresh token is available")
        data = await self._post(
            "/intl-app-gw/intl-app-auth/api/auth/refresh-token",
            {"refreshToken": self.tokens.refresh_token},
            allow_token_refresh=False,
        )
        if not isinstance(data, dict) or not data.get("token"):
            raise DeepalAuthError("Refresh response did not include a token")
        self.tokens = DeepalTokens(str(data["token"]), data.get("refreshToken") or self.tokens.refresh_token)
        if data.get("cacToken"):
            self.cac_token = data.get("cacToken")
        self._ca_tsp_token = None
        return self.tokens

    async def authorize_qr_code(self, qr_code_or_url: str) -> dict[str, Any]:
        """Authorise a head-unit location-permission QR code.

        The car shows a QR from Privacy → Location permission. Scanning it in the
        official app is two signed posts and does not use the control PIN.
        ``_post`` rewrites ``/intl-app-gw/`` for regional accounts such as AU.
        """
        try:
            qr_code = extract_qr_code(qr_code_or_url)
        except ValueError as err:
            raise DeepalApiError(str(err)) from err
        scan_data = await self._post(
            "/intl-app-gw/intl-app-user/api/qr-code/tmp-auth/scan",
            {"qrCode": qr_code},
            retry=False,
        )
        confirm_data = await self._post(
            "/intl-app-gw/intl-app-user/api/qr-code/tmp-auth/confirm",
            {"qrCode": qr_code},
            retry=False,
        )
        return {"qr_code": qr_code, "scan": scan_data, "confirm": confirm_data}

    async def send_auth_code(self, *, country_code: str, mobile: str) -> None:
        """Request an SMS login code."""
        await self._post(
            "/intl-app-gw/intl-app-auth/api/login/send-auth-code",
            {
                "countryCode": country_code,
                "mobile": self.encrypt_request_value(mobile),
            },
            include_auth=False,
        )

    async def send_email_auth_code(self, *, email: str) -> None:
        """Request an email login code."""
        await self._post(
            "/intl-app-gw/intl-app-auth/api/login/email-send-auth-code",
            {
                "type": "0",
                "email": self.encrypt_request_value(email),
            },
            include_auth=False,
        )

    async def login_by_mobile_code(
        self,
        *,
        country_code: str,
        mobile: str,
        auth_code: str,
        sales_country: str,
        pub_key: str,
    ) -> dict[str, Any]:
        """Login using SMS code and a generated command-signing public key."""
        data = await self._post(
            "/intl-app-gw/intl-app-auth/api/login/login-by-mobile-code",
            {
                "authCode": auth_code,
                "countryCode": country_code,
                "mobile": self.encrypt_request_value(mobile),
                "salesCountry": sales_country,
                "pubKey": pub_key,
            },
            include_auth=False,
        )
        if not isinstance(data, dict) or not data.get("token"):
            raise DeepalAuthError("Login response did not include a token")
        self.tokens = DeepalTokens(str(data["token"]), data.get("refreshToken"))
        self.cac_token = data.get("cacToken")
        return data

    async def login_by_email_code(
        self,
        *,
        email: str,
        auth_code: str,
        sales_country: str,
        pub_key: str,
    ) -> dict[str, Any]:
        """Login using an email verification code and a generated command-signing public key."""
        data = await self._post(
            "/intl-app-gw/intl-app-auth/api/login/email-code-in",
            {
                "authCode": auth_code,
                "salesCountry": sales_country,
                "email": self.encrypt_request_value(email),
                "pubKey": pub_key,
            },
            include_auth=False,
        )
        if not isinstance(data, dict) or not data.get("token"):
            raise DeepalAuthError("Login response did not include a token")
        self.tokens = DeepalTokens(str(data["token"]), data.get("refreshToken"))
        self.cac_token = data.get("cacToken")
        return data

    async def vehicles(self) -> list[dict[str, Any]]:
        data = await self._post("/intl-app-gw/intl-app-user/api/car/vehicles")
        return data if isinstance(data, list) else []

    async def get_function_config(self, vehicle_id: str) -> dict[str, Any]:
        """Return the app's per-vehicle feature list (``confList``).

        Live on an Australian S07: v1 accepts ``{"vehicleId"}``; ``/v2`` is a
        404. Feature code names vary by car/region (for example
        ``FrontDefrostSW`` or ``#frontDefrost``).
        """
        data = await self._post(
            "/intl-app-gw/intl-app-user/api/vehicle/function-config",
            {"vehicleId": vehicle_id},
        )
        return data if isinstance(data, dict) else {}

    async def condition(self, vehicle_id: str) -> dict[str, Any]:
        payload = {
            "vechileCriteria": {
                "seat": "1",
                "door": "1",
                "hvac": "1",
                "charge": "1",
                "lamp": "1",
                "window": "1",
                "tire": "1",
                "vehicleStatus": "1",
                "fuel": "1",
            },
            "vehicleId": vehicle_id,
        }
        data = await self._post("/intl-app-gw/intl-app-car-condition/api/vehicle/condition", payload)
        data = data if isinstance(data, dict) else {}
        fuel = _rest_fuel(data.get("fuel"))
        if fuel:
            data["fuel"] = fuel
        _s05_rest_waiting_for_schedule(data)
        hvac = data.get("hvac")
        if isinstance(hvac, dict) and _as_float(hvac.get("insideTemp")) == S05_NO_CABIN_TEMP_C * 10:
            hvac["insideTemp"] = None
        return data

    async def _probe_app_apigw(
        self,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        method: str = "POST",
        query: dict[str, Any] | None = None,
    ) -> Any:
        """Call a read-only ``/app-apigw`` user service on the regional SDA host."""
        base = getattr(self, "sda_base_url", None)
        if not base:
            raise DeepalApiError("No SDA host configured for the app-apigw user services")
        token = (self._headers().get("authorization") or "").removeprefix("Bearer ").strip()
        overrides = {"Accept-Encoding": "identity"}
        if token:
            overrides["X-Tsp-User-Token"] = token
        return await self._post(
            path,
            payload,
            base_url=base,
            method=method,
            query=query,
            header_overrides=overrides,
        )

    async def ota_current_version(self, vehicle_id: str) -> str | None:
        """Fetch the car's currently installed firmware version string."""
        data = await self._post(
            "/intl-app-gw/intl-app-user/api/ota/current-version",
            {"vehicleId": int(vehicle_id)},
        )
        return data.get("prettyVersion") if isinstance(data, dict) else None

    async def ota_status(self, vehicle_id: str) -> dict[str, Any]:
        """Fetch OTA firmware upgrade status."""
        data = await self._post(
            "/intl-app-gw/intl-app-user/api/ota/get-upgrade-status",
            {"vehicleId": int(vehicle_id)},
        )
        return data if isinstance(data, dict) else {}

    async def ota_vota(self, vin: str | None) -> dict[str, Any]:
        """Fetch read-only 2.0 vota OTA firmware details by VIN."""
        if not vin:
            raise DeepalApiError("No VIN available for the vota OTA service")
        base = "/app-apigw/ota-service/api/vota/v1/firmware/changan"
        out: dict[str, Any] = {}
        failures = 0
        answers = await asyncio.gather(
            *(self._probe_app_apigw(f"{base}/{leaf}", method="GET", query={"vin": vin}) for leaf in VOTA_READS.values()),
            return_exceptions=True,
        )
        for name, answer in zip(VOTA_READS, answers, strict=True):
            if isinstance(answer, DeepalApiError):
                failures += 1
            elif isinstance(answer, BaseException):
                raise answer
            else:
                out[name] = answer
        if failures == len(VOTA_READS):
            raise DeepalApiError("vota OTA service returned no data")
        return out

    async def sda_condition(self, vehicle_id: str) -> dict[str, Any]:
        """Fetch the condition of an E07 SDA-MQTT vehicle over REST (read-only)."""
        token = (self._headers().get("authorization") or "").removeprefix("Bearer ").strip()
        overrides = {"Accept-Encoding": "identity"}
        if token:
            overrides["X-Tsp-User-Token"] = token
        last_error: DeepalApiError | None = None
        for key in ("car_id", "carId", "vehicleId"):
            try:
                body = await self._post(
                    SDA_CONDITION_PATH,
                    base_url=self.sda_base_url,
                    method="GET",
                    query={key: vehicle_id},
                    header_overrides=overrides,
                    return_body=True,
                )
            except DeepalAuthError:
                raise
            except DeepalApiError as err:
                last_error = err
                continue
            params = _sda_params_from_body(body)
            if params:
                condition = _sda_condition_from_params(params)
                last = self._sda_last_change
                if last is not None and last[0] == params:
                    condition["lastUpdatedAt"] = last[1]
                else:
                    self._sda_last_change = (dict(params), condition["lastUpdatedAt"])
                return condition
            last_error = DeepalApiError(
                "SDA condition response had no recognised signals; "
                f"top-level keys: {sorted(body) if isinstance(body, dict) else type(body).__name__}"
            )
        raise last_error or DeepalApiError("SDA condition did not return vehicle condition")

    async def s05_mqtt_condition(self, vehicle_id: str) -> dict[str, Any]:
        """Fetch and decrypt S05 condition data from the MQTT telemetry path.

        A healthy live session already holds ``login_did``. Reuse its merged
        snapshot. Opening another connection would kick that session.
        """
        if not self.user_id:
            raise DeepalApiError("S05 MQTT telemetry requires user id; reauthenticate the integration")

        snapshot = await self._wait_for_live_snapshot()
        if snapshot is not None:
            return snapshot
        live = self._live_mqtt
        if self.mqtt_socket_active or (live is not None and live.healthy):
            raise DeepalApiError("S05 live MQTT session did not return vehicle condition")

        config = await self._s05_mqtt_config(vehicle_id)
        token = await self._s05_mqtt_token()
        async with self.mqtt_transport_lock:
            snapshot = self._live_mqtt_snapshot()
            if snapshot is not None:
                return snapshot
            if self.mqtt_socket_active:
                raise DeepalApiError("S05 MQTT broker identity is already in use")
            self.mqtt_socket_active = True
            self.mqtt_socket_idle.clear()
            try:
                condition = await self._s05_mqtt_read_condition(config, token)
            finally:
                self.mqtt_socket_active = False
                self.mqtt_socket_idle.set()
        if not condition:
            raise DeepalApiError("S05 MQTT telemetry did not return vehicle condition")
        return condition

    async def _s05_mqtt_config(self, vehicle_id: str, *, force: bool = False) -> dict[str, Any]:
        cached = self._mqtt_config_cache.get(vehicle_id)
        if not force and cached is not None and time.monotonic() < cached[1]:
            return cached[0]
        self._mqtt_config_cache.pop(vehicle_id, None)
        payload = {
            "deviceId": self.device_id,
            "carId": vehicle_id,
            "deviceType": 1,
            "confTimestamp": 0,
            "deviceTimestamp": str(int(time.time() * 1000)),
        }
        try:
            data = await self._post_ca(
                "/user-apigw/vot-connect-conf-center/api/device/getConnConf",
                payload,
            )
        except (DeepalRateLimitError, DeepalAuthError):
            raise
        except DeepalApiError as err:
            data = await self._mqtt_config_alternate(payload, err)
        if not isinstance(data, dict):
            raise DeepalApiError("Unexpected S05 MQTT config response")
        self._mqtt_config_cache[vehicle_id] = (data, time.monotonic() + MQTT_CONFIG_TTL)
        return data

    async def _mqtt_config_alternate(self, payload: dict[str, Any], original: DeepalApiError) -> Any:
        """Try the app's alternate connection-config route; re-raise original on failure."""
        try:
            data = await self._post_ca(
                "/user-apigw/vot-connect-conf-center/api/device/appGetCarConfFunc",
                payload,
            )
        except (DeepalRateLimitError, DeepalAuthError):
            raise
        except DeepalApiError:
            raise original from None
        if not isinstance(data, dict) or "mqttConnectionInfos" not in data:
            raise original
        _LOGGER.warning("getConnConf failed (%s); using the app's alternate configuration route", original)
        return data

    async def _s05_mqtt_token(self, *, force: bool = False) -> str:
        cached = self._mqtt_token_cache
        if not force and cached is not None and time.monotonic() < cached[1]:
            return cached[0]
        self._mqtt_token_cache = None
        payload = {"userId": self.user_id}
        try:
            data = await self._post_ca(
                "/user-apigw/vot-connect-auth-center/api/auth/getAuthTokenByUserId",
                payload,
            )
        except (DeepalRateLimitError, DeepalAuthError):
            raise
        except DeepalApiError as err:
            data = await self._mqtt_token_alternate(payload, err)
        if not isinstance(data, dict) or not data.get("authToken"):
            raise DeepalApiError("S05 MQTT auth response did not include authToken")
        token = str(data["authToken"])
        self._mqtt_token_cache = (token, time.monotonic() + MQTT_TOKEN_TTL)
        return token

    async def _mqtt_token_alternate(self, payload: dict[str, Any], original: DeepalApiError) -> Any:
        """Try the app's alternate MQTT token route; re-raise original on failure."""
        try:
            data = await self._post_ca(
                "/app-apigw/vot-auth/api/token/getAuthTokenByUserId",
                payload,
            )
        except (DeepalRateLimitError, DeepalAuthError):
            raise
        except DeepalApiError:
            raise original from None
        if not isinstance(data, dict) or not data.get("authToken"):
            raise original
        _LOGGER.warning("getAuthTokenByUserId failed (%s); using the app's alternate token route", original)
        return data

    async def s05_control_doors(self, *, vehicle_id: str, open_value: bool) -> str:
        """Lock or unlock an MQTT-backed vehicle."""
        return await self._s05_mqtt_command(
            vehicle_id,
            service_code="Door_Lock",
            method="Cnr_RR_ObjDrv",
            params={"MotCtrl": _S05_UNLOCK if open_value else _S05_LOCK},
        )

    async def s05_control_windows(self, *, vehicle_id: str, open_value: bool) -> str:
        """Open or close all windows on an MQTT-backed vehicle."""
        return await self._s05_mqtt_command(
            vehicle_id,
            service_code="CarWin",
            method="Cnr_WinAllCtrl",
            params={"MotCtrlPos": _S05_POSITION_OPEN if open_value else _S05_POSITION_CLOSED},
        )

    async def s05_control_trunk(self, *, vehicle_id: str, open_value: bool) -> str:
        """Open or close the boot on an MQTT-backed vehicle."""
        return await self._s05_mqtt_command(
            vehicle_id,
            service_code="TailGateDrv",
            method="Cnr_TailGateDrv_ReqSt",
            params={
                "ReqTypeDoor": _S05_OPEN if open_value else _S05_CLOSE,
                "TarPosnPerc": _S05_POSITION_OPEN if open_value else _S05_POSITION_CLOSED,
            },
        )

    async def s05_control_air_conditioner(
        self,
        *,
        vehicle_id: str,
        enabled: bool,
        target_temp_c: float,
    ) -> str:
        """Start or stop cabin climate on an MQTT-backed vehicle.

        One user action publishes one command. Turning the cabin on sends the
        driver-zone setpoint in degrees plus the remote run timer. Turning it
        off sends ``Cnr_AllAcOff`` with no parameters.
        """
        if enabled:
            return await self._s05_mqtt_command(
                vehicle_id,
                service_code="AC",
                method="Cnr_DrACTemp",
                params={
                    "ACTempSet": clamp_ac_temperature(target_temp_c),
                    "SetTime": _S05_REMOTE_RUN_MINUTES,
                },
            )
        return await self._s05_mqtt_command(
            vehicle_id,
            service_code="AC",
            method="Cnr_AllAcOff",
            params={},
        )

    async def s05_control_seats_heat(self, *, vehicle_id: str, driver: bool, level: int) -> str:
        """Set a front seat heater on an MQTT-backed vehicle. Level 0 is off."""
        return await self._s05_mqtt_command(
            vehicle_id,
            service_code="Seat",
            method="Cnr_DrSeatHeat" if driver else "Cnr_PsgSeatHeat",
            params={"SeatHeat": int(level), "SetTime": _S05_REMOTE_RUN_MINUTES},
        )

    async def s05_control_seats_wind(self, *, vehicle_id: str, driver: bool, level: int) -> str:
        """Set front seat ventilation on an MQTT-backed vehicle. Level 0 is off."""
        return await self._s05_mqtt_command(
            vehicle_id,
            service_code="Seat",
            method="Cnr_DrSeatVent" if driver else "Cnr_PsgSeatVent",
            params={"SeatVent": int(level), "SetTime": _S05_REMOTE_RUN_MINUTES},
        )

    async def s05_control_steering_wheel_heat(self, *, vehicle_id: str, open_value: bool) -> str:
        """Turn steering-wheel heat on or off on an MQTT-backed vehicle."""
        return await self._s05_mqtt_command(
            vehicle_id,
            service_code="TxSteering",
            method="Cnr_TxSteeringHeat",
            params={"SteeringHeat": _S05_STEERING_ON if open_value else _S05_STEERING_OFF},
        )

    async def _s05_mqtt_command(
        self,
        vehicle_id: str,
        *,
        service_code: str,
        method: str,
        params: dict[str, Any],
    ) -> str:
        """Wake the S05, publish one command, and wait for its correlated response.

        The physical command is published exactly once: a lost acknowledgement
        must never cause a second physical action.
        """
        if not self.commands_available:
            raise DeepalCommandNotReady("Remote commands require explicit enablement and a control PIN")
        if self.control_pin:
            await self.check_control_code(self.control_pin)

        config = await self._s05_mqtt_config(vehicle_id)
        token = await self._s05_mqtt_token()
        info = ((config.get("mqttConnectionInfos") or [None])[0]) or {}
        cluster = ((info.get("clusterInfos") or [None])[0]) or {}
        host = str(cluster.get("brokerUrl", "")).replace("ssl://", "")
        port = int(cluster.get("brokerPort") or 8883)
        topics: list[str] = []
        login_pub_topic: str | None = None
        login_did: str | None = None
        command_pub_topic: str | None = None
        command_res_topic: str | None = None
        device_did: str | None = None

        for topic_info in info.get("topicInfos") or []:
            msg_type = topic_info.get("msgType")
            for topic in topic_info.get("pubTopics") or []:
                if msg_type == "loginout" and "/loginout/req" in topic:
                    login_pub_topic = topic
                    login_did = self._s05_topic_did(topic)
                elif msg_type == "commands" and "/commands/req" in topic:
                    command_pub_topic = topic
                    device_did = self._s05_topic_did(topic)
            for topic in topic_info.get("subTopics") or []:
                if msg_type in ("loginout", "commands"):
                    topics.append(topic)
                if msg_type == "commands" and "/commands/res" in topic:
                    command_res_topic = topic
                    if device_did is None:
                        device_did = self._s05_topic_did(topic)

        if not all((host, login_pub_topic, login_did, command_pub_topic, command_res_topic, device_did)):
            raise DeepalApiError("S05 MQTT config did not include command topics")

        # The live listener uses the same login_did client id. Pause it and
        # hold the transport lock for the whole command socket so the broker
        # never sees two clients.
        live = self._live_mqtt
        if live is not None:
            await live.yield_for_exclusive_connect()
        holding = False
        try:
            await self.mqtt_transport_lock.acquire()
            holding = True
            self.mqtt_socket_active = True
            self.mqtt_socket_idle.clear()
            reader, writer = await _open_mqtt_connection(host, port)
            try:
                writer.write(_mqtt_connect_packet(login_did, login_did, token))
                await writer.drain()
                first, body = await asyncio.wait_for(_mqtt_read_packet(reader), timeout=15)
                rc = body[1] if first == 0x20 and len(body) >= 2 else None
                if rc != 0:
                    raise DeepalApiError(f"S05 MQTT broker rejected connection: rc={rc}")

                writer.write(_mqtt_subscribe_packet(1, sorted(set(topics))))
                await writer.drain()
                await asyncio.wait_for(_mqtt_read_packet(reader), timeout=15)

                writer.write(_mqtt_publish_packet(login_pub_topic, self._s05_login_payload(login_did)))
                await writer.drain()

                wake_req_id: str | None = None
                command_req_id: str | None = None
                secret_key: str | None = None
                deadline = time.monotonic() + _S05_COMMAND_TIMEOUT
                while time.monotonic() < deadline:
                    first, body = await asyncio.wait_for(
                        _mqtt_read_packet(reader), timeout=max(1, deadline - time.monotonic())
                    )
                    if first >> 4 != 3:
                        continue
                    topic, payload, packet_id = _mqtt_parse_publish(first, body)
                    if packet_id is not None:
                        writer.write(bytes([0x40, 0x02]) + struct.pack("!H", packet_id))
                        await writer.drain()

                    if secret_key is None:
                        secret_key = self._s05_secret_from_payload(payload)
                        if secret_key:
                            wake_req_id = self._s05_req_id(device_did)
                            writer.write(
                                _mqtt_publish_packet(
                                    command_pub_topic,
                                    self._s05_command_request_payload(
                                        device_did,
                                        login_did,
                                        secret_key,
                                        wake_req_id,
                                        service_code="TxWakeup",
                                        method="Cnr_ReWakeup",
                                        params={},
                                    ),
                                )
                            )
                            await writer.drain()
                        continue

                    if topic != command_res_topic:
                        continue
                    response_req_id = _s05_payload_req_id(payload)
                    if response_req_id == wake_req_id and command_req_id is None:
                        # An already-awake car may reject the redundant wake; either
                        # response proves it was processed, so send the command once.
                        await asyncio.sleep(_S05_WAKE_SETTLE_SECONDS)
                        command_req_id = self._s05_req_id(device_did)
                        writer.write(
                            _mqtt_publish_packet(
                                command_pub_topic,
                                self._s05_command_request_payload(
                                    device_did,
                                    login_did,
                                    secret_key,
                                    command_req_id,
                                    service_code=service_code,
                                    method=method,
                                    params=params,
                                ),
                            )
                        )
                        await writer.drain()
                        continue

                    if command_req_id is None or response_req_id != command_req_id:
                        continue
                    items = _s05_command_response_items(payload, secret_key, command_req_id)
                    if self.enable_api_logging:
                        _LOGGER.warning(
                            "Deepal MQTT debug command service=%s method=%s params=%s response=%s",
                            service_code,
                            method,
                            _redact_for_log(params),
                            _redact_for_log(items),
                        )
                    error = _s05_command_result_error(items, payload)
                    if error:
                        raise DeepalApiError(f"S05 command failed: {error}")
                    return command_req_id

                raise DeepalApiError("S05 MQTT command timed out without a correlated response")
            except TimeoutError as err:
                raise DeepalApiError("S05 MQTT command timed out without a correlated response") from err
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except (ConnectionError, TimeoutError, ssl.SSLError):
                    pass
        finally:
            if holding:
                self.mqtt_socket_active = False
                self.mqtt_socket_idle.set()
                if live is not None:
                    live.resume_after_exclusive_connect()
                self.mqtt_transport_lock.release()

    async def _s05_mqtt_read_condition(self, config: dict[str, Any], token: str) -> dict[str, Any]:
        info = ((config.get("mqttConnectionInfos") or [None])[0]) or {}
        cluster = ((info.get("clusterInfos") or [None])[0]) or {}
        host = str(cluster.get("brokerUrl", "")).replace("ssl://", "")
        port = int(cluster.get("brokerPort") or 8883)
        topics: list[str] = []
        login_pub_topic: str | None = None
        login_did: str | None = None
        properties_get_topic: str | None = None
        device_did: str | None = None

        for topic_info in info.get("topicInfos") or []:
            msg_type = topic_info.get("msgType")
            for topic in topic_info.get("pubTopics") or []:
                if msg_type == "loginout" and "/loginout/req" in topic:
                    login_pub_topic = topic
                    login_did = self._s05_topic_did(topic)
                if msg_type == "properties" and "/properties/get/req" in topic:
                    properties_get_topic = topic
                    device_did = self._s05_topic_did(topic)
            for topic in topic_info.get("subTopics") or []:
                if "/commands/" not in topic and "/set/" not in topic:
                    topics.append(topic)
                if device_did is None and "/properties/" in topic:
                    device_did = self._s05_topic_did(topic)

        if not host or not login_pub_topic or not login_did or not properties_get_topic or not device_did:
            raise DeepalApiError("S05 MQTT config did not include required topics")

        reader, writer = await _open_mqtt_connection(host, port)
        try:
            writer.write(_mqtt_connect_packet(login_did, login_did, token))
            await writer.drain()
            first, body = await asyncio.wait_for(_mqtt_read_packet(reader), timeout=15)
            rc = body[1] if first == 0x20 and len(body) >= 2 else None
            if rc != 0:
                raise DeepalApiError(f"S05 MQTT broker rejected connection: rc={rc}")

            writer.write(_mqtt_subscribe_packet(1, sorted(set(topics))))
            await writer.drain()
            await asyncio.wait_for(_mqtt_read_packet(reader), timeout=15)

            writer.write(_mqtt_publish_packet(login_pub_topic, self._s05_login_payload(login_did)))
            await writer.drain()

            secret_key: str | None = None
            partial_params: dict[str, Any] = {}
            deadline = time.monotonic() + 18
            requested_condition = False

            while time.monotonic() < deadline:
                first, body = await asyncio.wait_for(_mqtt_read_packet(reader), timeout=max(1, deadline - time.monotonic()))
                if first >> 4 != 3:
                    continue
                topic, payload, packet_id = _mqtt_try_parse_publish(first, body) or (None, None, None)
                if topic is None or payload is None:
                    continue
                if packet_id is not None:
                    writer.write(bytes([0x40, 0x02]) + struct.pack("!H", packet_id))
                    await writer.drain()
                model_code = _mqtt_model_code(payload)
                if model_code:
                    self.last_mqtt_model_code = model_code

                if not secret_key:
                    secret_key = self._s05_secret_from_payload(payload)
                    if secret_key:
                        condition_req_id = self._s05_req_id(device_did)
                        writer.write(
                            _mqtt_publish_packet(
                                properties_get_topic,
                                self._s05_condition_request_payload(device_did, login_did, secret_key, condition_req_id),
                            )
                        )
                        await writer.drain()
                        requested_condition = True
                    continue

                params = self._s05_condition_params_from_payload(payload, secret_key)
                if not params:
                    continue
                if topic.endswith("/properties/get/res") and len(params) > 10:
                    return _s05_condition_from_params(params)
                partial_params.update(params)
                if requested_condition and len(partial_params) > 30:
                    return _s05_condition_from_params(partial_params)

            return _s05_condition_from_params(partial_params) if partial_params else {}
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, TimeoutError, ssl.SSLError):
                pass

    @staticmethod
    def _s05_topic_did(topic: str) -> str | None:
        parts = topic.split("/")
        return parts[1] if len(parts) > 2 and parts[0] == "$vdp" else None

    @staticmethod
    def _s05_req_id(device_id: str) -> str:
        return f"{device_id}_{int(time.time() * 1000000)}"

    @classmethod
    def _s05_login_payload(cls, login_did: str) -> dict[str, Any]:
        return {
            "did": login_did,
            "r": cls._s05_req_id(login_did),
            "v": "v1.0.0",
            "mt": "loginout",
            "z": "unzip",
            "a": 0,
            "e": 0,
            "tf": 0,
            "dt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "pl": True,
            "sers": [
                {
                    "service_code": "login",
                    "params": {
                        "encryptEnable": 1,
                        "zipType": "gzip",
                        "ts": int(time.time() * 1000),
                    },
                }
            ],
        }

    @staticmethod
    def _s05_command_request_payload(
        device_did: str,
        login_did: str,
        secret_key: str,
        req_id: str,
        *,
        service_code: str,
        method: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Build the encrypted VDP command envelope used by MQTT vehicles."""
        sers = [{"service_code": service_code, "command_code": method, "params": params}]
        return {
            "did": device_did,
            "r": req_id,
            "v": "v1.0.0",
            "mt": "commands",
            "e": 1,
            "z": "gzip",
            "tf": 0,
            "dt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "b": {"ruid": login_did},
            "sers": _s05_aes_encrypt(sers, secret_key, req_id),
            "rt": "",
        }

    @staticmethod
    def _s05_secret_from_payload(payload: dict[str, Any]) -> str | None:
        for item in payload.get("rs") or []:
            if not isinstance(item, dict):
                continue
            for key in ("params", "data"):
                value = item.get(key)
                if isinstance(value, dict) and value.get("secretKey"):
                    return str(value["secretKey"])
        return None

    @staticmethod
    def _s05_condition_request_payload(device_did: str, login_did: str, secret_key: str, req_id: str) -> dict[str, Any]:
        sers = [
            {
                "service_code": "car_condition",
                "params": {"fetchPropertyType": 0},
            }
        ]
        return {
            "did": device_did,
            "r": req_id,
            "v": "v1.0.0",
            "mt": "properties",
            "e": 1,
            "z": "gzip",
            "tf": 0,
            "dt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "b": {"ruid": login_did},
            "sers": _s05_aes_encrypt(sers, secret_key, req_id),
            "rt": "",
        }

    @staticmethod
    def _s05_condition_params_from_payload(payload: dict[str, Any], secret_key: str | None) -> dict[str, Any]:
        req_id = payload.get("r")
        if not isinstance(req_id, str):
            return {}
        params: dict[str, Any] = {}
        accepted = (
            None,
            "car_condition",
            "BDC_Service",
            "BMS_Service",
            "OBC_Service",
            "THU_Service",
            "troubleDiagonotics",
        )
        for field in ("rs", "sers"):
            raw = payload.get(field)
            if isinstance(raw, list):
                items = raw
            elif isinstance(raw, str) and raw and secret_key:
                try:
                    items = _s05_aes_decrypt(raw, secret_key, req_id)
                except (ValueError, json.JSONDecodeError, gzip.BadGzipFile) as err:
                    _LOGGER.debug("Failed to decrypt S05 MQTT %s payload (%s)", field, type(err).__name__)
                    continue
            else:
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                service_code = item.get("service_code")
                item_params = item.get("params")
                if service_code in accepted and isinstance(item_params, dict):
                    params.update(item_params)
        return params

    def decrypt_seriral_no(self, serial_data: str) -> str:
        """Decrypt /serial-no/get response into the misspelled seriralNo field."""
        if self._private_key is None:
            raise DeepalCommandNotReady("Private key is required to decrypt serial number")
        ciphertext = base64.b64decode("".join(serial_data.split()))
        plaintext = self._private_key.decrypt(ciphertext, padding.PKCS1v15())
        return plaintext.decode().strip()

    def sign_payload(self, payload: dict[str, Any], *, omit_keys: set[str] | None = None) -> str:
        """Create the app-compatible RSA signature for a signed command payload."""
        if self._private_key is None:
            raise DeepalCommandNotReady("Private key is required to sign command request")
        omit_keys = omit_keys or set()
        parts = []
        for key in sorted(payload):
            if key == "sign" or key in omit_keys:
                continue
            value = payload[key]
            if isinstance(value, bool):
                value = str(value).lower()
            parts.append(f"{key}={value}")
        canonical = "&".join(parts)
        signature = self._private_key.sign(canonical.encode(), padding.PKCS1v15(), hashes.SHA256())
        return base64.encodebytes(signature).decode()

    async def get_serial_data(self, serial_type: str = "1") -> str:
        data = await self._post("/intl-app-gw/intl-app-car-control/api/serial-no/get", {"type": serial_type})
        if not isinstance(data, str):
            raise DeepalApiError("Unexpected serial-no response")
        return data

    async def get_security_code_status(self) -> dict[str, Any]:
        """Return the control-PIN status; the app always calls this before check-code."""
        data = await self._post("/intl-app-gw/intl-app-car-control/api/security-code/get-status")
        return data if isinstance(data, dict) else {}

    async def check_control_code(self, safe_code: str) -> str:
        """Exchange the remote-control PIN for an rcToken."""
        status = await self.get_security_code_status()
        remaining = _as_int(status.get("retryQuantity"))
        if remaining is not None and remaining <= 0:
            raise DeepalRateLimitError(
                "No control PIN attempts left; wait for the lockout to expire or reset the PIN in the Deepal app"
            )
        data = await self._post(
            "/intl-app-gw/intl-app-car-control/api/security-code/check-code",
            {"safeCode": self.encrypt_request_value(safe_code)},
        )
        if not isinstance(data, dict) or not data.get("rcToken"):
            raise DeepalAuthError("Control-code check did not return rcToken")
        self.rc_token = str(data["rcToken"])
        return self.rc_token

    async def _signed_command(
        self,
        *,
        path: str,
        vehicle_id: str,
        payload: dict[str, Any],
        serial_type: str = "1",
        require_rc_token: bool = False,
        sign_omit_keys: set[str] | None = None,
    ) -> str:
        """Send one app-style signed command and return its command id."""
        if not self.commands_enabled:
            raise DeepalCommandNotReady("Remote commands are not enabled or command signing is incomplete")
        reused_rc_token = False
        if require_rc_token:
            if self.rc_token:
                reused_rc_token = True
            elif self.control_pin:
                await self.check_control_code(self.control_pin)
            else:
                raise DeepalCommandNotReady("Control PIN or rcToken is required")
        serial_data = await self.get_serial_data(serial_type)
        seriral_no = self.decrypt_seriral_no(serial_data)
        signed_payload = {
            **payload,
            "rcToken": self.rc_token or "",
            "seriralNo": seriral_no,
            "vehicleId": vehicle_id,
        }
        signed_payload["sign"] = self.sign_payload(signed_payload, omit_keys=sign_omit_keys)
        try:
            data = await self._post(path, signed_payload, retry=False)
        except DeepalRateLimitError:
            raise
        except DeepalApiError:
            # A cached rcToken expires (the app asks for the PIN again roughly
            # weekly), and the server only reveals that by rejecting the command.
            if not (reused_rc_token and self.control_pin):
                raise
            self.rc_token = None
            await self.check_control_code(self.control_pin)
            signed_payload["rcToken"] = self.rc_token or ""
            signed_payload["sign"] = self.sign_payload(signed_payload, omit_keys=sign_omit_keys)
            data = await self._post(path, signed_payload, retry=False)
        if not isinstance(data, dict) or not data.get("commandId"):
            raise DeepalApiError("Control command did not return commandId")
        return str(data["commandId"])

    async def control_doors(self, *, vehicle_id: str, open_value: bool) -> str:
        """Send a lock/unlock command; never available unless explicitly enabled."""
        return await self._signed_command(
            path="/intl-app-gw/intl-app-car-control/api/control/doors",
            vehicle_id=vehicle_id,
            payload={"command": "lock", "open": open_value},
            require_rc_token=True,
            sign_omit_keys={"command"},
        )

    async def control_air_conditioner(
        self,
        *,
        vehicle_id: str,
        enabled: bool,
        target_temp_c: float,
        run_time: int = 30,
        wind_mode: int = 1,
    ) -> str:
        """Send the captured car-wide HVAC command."""
        return await self._signed_command(
            path="/intl-app-gw/intl-app-car-control/api/control/air-conditioner",
            vehicle_id=vehicle_id,
            payload={
                "command": "air",
                "enabled": enabled,
                "runTime": run_time,
                "targetTemp": int(round(clamp_ac_temperature(target_temp_c) * 10)),
                "windMode": wind_mode,
            },
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_charge_limit(self, *, vehicle_id: str, percentage: int) -> str:
        """Set the maximum charge percentage."""
        return await self._signed_command(
            path="/intl-app-gw/intl-app-car-control/api/charge/percentage",
            vehicle_id=vehicle_id,
            payload={"chargePercentageMax": int(percentage), "command": "charge_max"},
            serial_type="2",
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_charge_schedule(
        self,
        *,
        vehicle_id: str,
        plan_id: str,
        start_time: str,
        end_time: str,
        enabled: bool | None = None,
        start_enabled: bool | None = None,
        end_enabled: bool | None = None,
        plan_type: int = 1,
        time_format: int = 1,
        time_zone: str = "GMT+08:00",
    ) -> str:
        """Update the captured charging schedule plan.

        ``enabled`` still sets both switches, which is what the schedule switch
        and time entities pass. ``start_enabled`` and ``end_enabled`` override
        that default when a caller needs them independently.
        """
        if start_enabled is None:
            start_enabled = bool(enabled)
        if end_enabled is None:
            end_enabled = bool(enabled)
        return await self._signed_command(
            path="/intl-app-gw/intl-app-car-control/api/charge/modify-plan",
            vehicle_id=vehicle_id,
            payload={
                "command": "modify-plan",
                "endSwitch": 1 if end_enabled else 0,
                "endTime": end_time,
                "planId": str(plan_id),
                "planType": plan_type,
                "startSwitch": 1 if start_enabled else 0,
                "startTime": start_time,
                "timeFormat": time_format,
                "timeZone": time_zone,
            },
            serial_type="2",
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_windows(self, *, vehicle_id: str, open_value: bool, open_type: int = 10) -> str:
        """Open or close the windows using the captured all-window command."""
        return await self._signed_command(
            path="/intl-app-gw/intl-app-car-control/api/control/windows",
            vehicle_id=vehicle_id,
            payload={"command": "window", "open": open_value, "openType": open_type},
            require_rc_token=True,
            sign_omit_keys={"command"},
        )

    async def control_trunk(self, *, vehicle_id: str, open_value: bool) -> str:
        """Open or close the boot/trunk using the captured command."""
        return await self._signed_command(
            path="/intl-app-gw/intl-app-car-control/api/control/trunk",
            vehicle_id=vehicle_id,
            payload={"command": "trunk", "open": open_value},
            require_rc_token=True,
            sign_omit_keys={"command"},
        )

    async def control_flashing_honking(self, *, vehicle_id: str, action_type: int) -> str:
        """Trigger the captured flash/honk command.

        Captured action types: 1 flashes lights, 3 sounds the horn.
        """
        return await self._signed_command(
            path="/intl-app-gw/intl-app-car-control/api/control/flashing-honking",
            vehicle_id=vehicle_id,
            payload={"command": "flash_bee", "type": action_type},
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_seats_heat(self, *, vehicle_id: str, driver: bool, level: int) -> str:
        """Set the driver or front-passenger seat heating level (0 turns it off)."""
        return await self._signed_command(
            path="/intl-app-gw/intl-app-car-control/api/control/seats/heat",
            vehicle_id=vehicle_id,
            payload=self._seat_payload("seats_heat", driver=driver, level=level),
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_seats_wind(self, *, vehicle_id: str, driver: bool, level: int) -> str:
        """Set the driver or front-passenger seat ventilation level (0 turns it off)."""
        return await self._signed_command(
            path="/intl-app-gw/intl-app-car-control/api/control/seats/wind",
            vehicle_id=vehicle_id,
            payload=self._seat_payload("seats_wind", driver=driver, level=level),
            sign_omit_keys={"command", "rcToken"},
        )

    @staticmethod
    def _seat_payload(command: str, *, driver: bool, level: int) -> dict[str, Any]:
        # The endpoint rejects explicit nulls and a zero level, so only the
        # requested seat is sent and "off" is a zero switch without a level.
        prefix = "master" if driver else "copilot"
        payload: dict[str, Any] = {"command": command, f"{prefix}Switch": 1 if level > 0 else 0}
        if level > 0:
            payload[f"{prefix}Level"] = level
        return payload

    async def control_steering_wheel_heat(self, *, vehicle_id: str, open_value: bool) -> str:
        """Turn the steering wheel heating on or off."""
        return await self._signed_command(
            path="/intl-app-gw/intl-app-car-control/api/control/steering-wheel/heat",
            vehicle_id=vehicle_id,
            payload={"command": "steering_wheel_heating", "open": open_value},
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_defrost(self, *, vehicle_id: str, enabled: bool) -> str:
        """Turn the front windscreen defrost on or off."""
        return await self._signed_command(
            path="/intl-app-gw/intl-app-car-control/api/control/defrost",
            vehicle_id=vehicle_id,
            payload={"command": "defrost", "enabled": enabled},
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_condition_inquiry(self, *, vehicle_id: str) -> str:
        """Ask the vehicle/cloud to fetch fresh condition data."""
        return await self._signed_command(
            path="/intl-app-gw/intl-app-car-control/api/control/condition-inquiry",
            vehicle_id=vehicle_id,
            payload={"command": "COMMAND_GET_NEW_CONDITION"},
            sign_omit_keys={"command", "rcToken"},
        )

    async def control_result(self, *, vehicle_id: str, command_id: str) -> dict[str, Any]:
        data = await self._post(
            "/intl-app-gw/intl-app-car-control/api/control/control-result",
            {"vehicleId": vehicle_id, "commandId": command_id},
        )
        return data if isinstance(data, dict) else {}
