"""Constants for the Changan Deepal Cloud integration."""

from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "deepal"
PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.LOCK,
    Platform.COVER,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.SWITCH,
    Platform.TIME,
    Platform.DEVICE_TRACKER,
    Platform.IMAGE,
    Platform.UPDATE,
]

CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_VEHICLE_ID = "vehicle_id"
CONF_COUNTRY = "country"
CONF_LANGUAGE = "language"
CONF_APP_VERSION = "app_version"
CONF_DEVICE_ID = "device_id"
CONF_EMAIL = "email"
CONF_PRIVATE_KEY = "private_key_pem"
CONF_LOGIN_METHOD = "login_method"
CONF_ENABLE_COMMANDS = "enable_commands"
CONF_ENABLE_API_LOGGING = "enable_api_logging"
CONF_ENABLE_LIVE_MQTT = "enable_live_mqtt"
CONF_ACTIVE_REFRESH_INTERVAL = "active_refresh_interval"
CONF_RC_TOKEN = "rc_token"
CONF_CONTROL_PIN = "control_pin"
CONF_CAC_TOKEN = "cac_token"
CONF_CA_TOKEN_KIND = "ca_token_kind"
CONF_USER_ID = "user_id"
CONF_CA_USER_ID = "ca_user_id"
CONF_CAC_USER_ID = "cac_user_id"
CONF_REAUTHENTICATE = "reauthenticate"
CONF_QR_AUTH_URL = "qr_auth_url"
CONF_PARKED_REFRESH_MINUTES = "parked_refresh_minutes"
CONF_LOW_TYRE_PRESSURE_KPA = "low_tyre_pressure_kpa"
CONF_LONG_LIVE_SESSION = "long_live_session"

SERVICE_AUTHORIZE_QR = "authorize_qr"
EVENT_CAR = "deepal_car_event"
CAR_EVENT_REPEAT_WINDOW = 60

DEFAULT_COUNTRY = "GB"
DEFAULT_LANGUAGE = "en_US"
DEFAULT_APP_VERSION = "V1.12.0"
DEFAULT_SCAN_INTERVAL = 60
DEFAULT_ACTIVE_REFRESH_INTERVAL = 300
DEFAULT_PARKED_REFRESH_MINUTES = 30
DEFAULT_LOW_TYRE_PRESSURE_KPA = 230

# Slower REST poll while an S07 is parked, off, unplugged, and live MQTT is healthy.
PARKED_SCAN_INTERVAL = 900
# Live MQTT updates older than this stop overriding volatile values (speed, power, fan).
LIVE_VALUES_STALE_SECONDS = 300
LIVE_PUSH_FRESH_SECONDS = 300

# Supervised live MQTT (S05 and opt-in S07).
MQTT_LIVE_BACKOFF_SECONDS = (5, 15, 60, 300)
MQTT_LIVE_COALESCE_SECONDS = 0.35
MQTT_LIVE_KEEPALIVE_SECONDS = 60
MQTT_LIVE_SESSION_DURATION = 240
MQTT_LONG_LIVE_SESSION_DURATION = 1800
MQTT_LIVE_SILENCE_LIMIT = 100
MQTT_CONFIG_TTL = 660
MQTT_TOKEN_TTL = 300

RATE_LIMIT_MIN_BACKOFF = 60
RATE_LIMIT_MAX_BACKOFF = 3600
SESSION_REFRESH_MIN_INTERVAL = 3600
OTA_REFRESH_INTERVAL = 6 * 3600
OTA_PARTIAL_RETRY = 600
VEHICLE_LIST_REFRESH_INTERVAL = 3600

AC_MIN_TEMP_C = 18.0
AC_MAX_TEMP_C = 32.0

BASE_URL = "https://m.iov.changanauto.com.de"
CA_BASE_URL = "https://ca-m.iov.changanauto.com.de"
SDA_BASE_URL = "https://sda.changanauto.com.de"

DEFAULT_GATEWAY = "/intl-app-gw"

# Per-cluster hosts and gateway prefixes.
REGIONS: dict[str, dict[str, str]] = {
    "eu": {
        "base_url": BASE_URL,
        "gateway": DEFAULT_GATEWAY,
        "ca_base_url": CA_BASE_URL,
        "sda_base_url": SDA_BASE_URL,
    },
    "apac": {
        "base_url": "https://m.iov.changanauto.sg",
        "gateway": "/appgw",
        "ca_base_url": "https://ca-m.iov.changanauto.sg",
        "sda_base_url": "https://prod-m.sda.changanauto.sg",
    },
    "latam": {
        "base_url": "https://m.iov.mx.changanauto.link",
        "gateway": DEFAULT_GATEWAY,
        "ca_base_url": "https://ca-m.iov.mx.changanauto.link",
        "sda_base_url": "https://sda.mx.changanauto.link",
    },
    "mideast": {
        "base_url": "https://m.iov.ae.changanauto.link",
        "gateway": DEFAULT_GATEWAY,
        "ca_base_url": "https://ca-m.iov.ae.changanauto.link",
        "sda_base_url": "https://sda.ae.changanauto.link",
    },
    "saudi": {
        "base_url": "https://m.iov.sa.changanauto.link",
        "gateway": DEFAULT_GATEWAY,
        "ca_base_url": "https://ca-m.iov.sa.changanauto.link",
        "sda_base_url": "https://sda.sa.changanauto.link",
    },
    "cis": {
        "base_url": "https://m.iov.changanauto.ru",
        "gateway": DEFAULT_GATEWAY,
        "ca_base_url": "https://ca-m.iov.changanauto.ru",
        "sda_base_url": "https://sda.changanauto.ru",
    },
}

# APAC accounts are homed on the Singapore cluster behind "/appgw"; logging in
# against the European cluster returns CAC_1_1_01_024 "Account not registered".
# Kept for backwards compatibility with non-EU gateway lookups.
REGION_GATEWAYS = {
    "AU": {"base_url": "https://m.iov.changanauto.sg", "gateway": "/appgw"},
}


def region_for_country(country: str | None) -> dict[str, str]:
    """Return the cluster endpoints for a country code, defaulting to Europe."""
    from .countries import COUNTRIES, REGION_EUROPE

    entry = COUNTRIES.get((country or "").upper())
    cluster = entry.region if entry is not None else REGION_EUROPE
    return REGIONS.get(cluster, REGIONS[REGION_EUROPE])


def vehicle_protocol(vehicle: dict | None) -> str:
    """Return the upper-cased protocolType declared for a vehicle."""
    if not isinstance(vehicle, dict):
        return ""
    return str(vehicle.get("protocolType") or "").upper()


def vehicle_uses_mqtt(vehicle: dict | None) -> bool:
    """Return whether the vehicle uses the S05 MQTT protocol."""
    return vehicle_protocol(vehicle) == "MQTT"


def vehicle_uses_sda(vehicle: dict | None) -> bool:
    """Return whether the vehicle uses the E07 SDA-MQTT protocol (read-only)."""
    return vehicle_protocol(vehicle) == "SDA-MQTT"


def vehicle_uses_tlv(vehicle: dict | None) -> bool:
    """Return whether the vehicle uses the S07 TLV protocol."""
    return vehicle_protocol(vehicle) == "TLV"


def vehicle_supports_mqtt_commands(vehicle: dict | None) -> bool:
    """Return whether remote commands go over MQTT (S05)."""
    return vehicle_uses_mqtt(vehicle)


def vehicle_supports_commands(vehicle: dict | None) -> bool:
    """Return whether remote commands are supported for this vehicle."""
    return not vehicle_uses_sda(vehicle)


def vehicle_reports_location(vehicle: dict | None) -> bool:
    """Return whether this vehicle reports GPS coordinates (E07 SDA does not)."""
    return not vehicle_uses_sda(vehicle)


def vehicle_needs_location_qr(vehicle: dict | None) -> bool:
    """Return whether the head-unit QR location permission flow applies."""
    return vehicle_uses_mqtt(vehicle)


def short_firmware_version(version: object) -> str | None:
    """Shorten a long vota/OTA version string to a clean display value."""
    if not isinstance(version, str):
        return None
    text = version.strip()
    if not text:
        return None
    for marker in ("Deepal OS ", "DEEPAL OS "):
        if text.startswith(marker):
            return text
    return text

# 2048-bit RSA public key used by the app to encrypt mobile/password/control PIN fields.
# Extracted from the live app's Dalvik heap and validated against send-auth-code:
# RSA/ECB/PKCS1Padding succeeds; OAEP variants fail.
REQUEST_ENCRYPTION_PUBLIC_KEY = (
    "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAkyhr43cBPTJ3jLiYsmbUwUp74cMJIOju5vqVzgtuK63Q99qV6iVT8wN5cXlyMtWI2mfOmhIao/fUN821im69MfOHsWXdqQEo5e9v654GPw+bju0pCphEPtD1I0VcyS34QkAu04urSun2U1q3Dr2OICLVWSnLa+01ioKxkaB0D209zXcls2eFQpvRAWm7xxVsoqzSwqp+neu5quOpn+eO/bW0TxcSQ8VZcDEUvadRTLSR0eOWgRuHIBiD2RGqPIPzKCm5A14q1qhxUZ8U0pmYe0Sx7eMy4RVe2iW7fnjc6pxTUMBkercSL26mevYouuCKqyie+LVQAtGa29RMl/lyiwIDAQAB"
)
