"""Config flow for Changan Deepal Cloud."""

from __future__ import annotations

import secrets
import logging
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import DeepalApiError, DeepalClient, DeepalRateLimitError
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_ACTIVE_REFRESH_INTERVAL,
    CONF_APP_VERSION,
    CONF_CAC_TOKEN,
    CONF_CAC_USER_ID,
    CONF_CA_USER_ID,
    CONF_CONTROL_PIN,
    CONF_COUNTRY,
    CONF_DEVICE_ID,
    CONF_EMAIL,
    CONF_ENABLE_API_LOGGING,
    CONF_ENABLE_COMMANDS,
    CONF_ENABLE_LIVE_MQTT,
    CONF_LANGUAGE,
    CONF_LOGIN_METHOD,
    CONF_LONG_LIVE_SESSION,
    CONF_LOW_TYRE_PRESSURE_KPA,
    CONF_PARKED_REFRESH_MINUTES,
    CONF_PRIVATE_KEY,
    CONF_QR_AUTH_URL,
    CONF_RC_TOKEN,
    CONF_REAUTHENTICATE,
    CONF_REFRESH_TOKEN,
    CONF_USER_ID,
    CONF_VEHICLE_ID,
    DEFAULT_APP_VERSION,
    DEFAULT_ACTIVE_REFRESH_INTERVAL,
    DEFAULT_COUNTRY,
    DEFAULT_LANGUAGE,
    DEFAULT_LOW_TYRE_PRESSURE_KPA,
    DEFAULT_PARKED_REFRESH_MINUTES,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .countries import COUNTRIES

_LOGGER = logging.getLogger(__name__)

COUNTRY_OPTIONS = {code: country.label for code, country in COUNTRIES.items()}

COUNTRY_DIAL_CODES = {code: country.dial_code for code, country in COUNTRIES.items()}

LOGIN_METHOD_EMAIL = "email"
LOGIN_METHOD_PHONE = "phone"
LOGIN_METHOD_OPTIONS = {
    LOGIN_METHOD_EMAIL: "Email code",
    LOGIN_METHOD_PHONE: "Phone/SMS code",
}


class DeepalConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Deepal."""

    VERSION = 1
    _email_login: dict[str, Any]
    _phone_login: dict[str, Any]
    _login_result: dict[str, Any]
    _reauth_entry: config_entries.ConfigEntry | None = None

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        """Choose the app-compatible login flow."""
        if user_input is not None:
            if user_input[CONF_LOGIN_METHOD] == LOGIN_METHOD_EMAIL:
                return await self.async_step_email()
            return await self.async_step_phone()

        schema = vol.Schema(
            {
                vol.Required(CONF_LOGIN_METHOD, default=LOGIN_METHOD_EMAIL): vol.In(LOGIN_METHOD_OPTIONS),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    async def async_step_reauth(self, entry_data: dict[str, Any]):
        """Repair an existing entry whose app session has been invalidated."""
        entry_id = self.context.get("entry_id")
        self._reauth_entry = self.hass.config_entries.async_get_entry(entry_id) if entry_id else None
        for name in ("_email_login", "_phone_login", "_login_result"):
            if hasattr(self, name):
                delattr(self, name)
        return await self.async_step_user()

    async def async_step_phone(self, user_input: dict[str, Any] | None = None):
        """Start the app-compatible phone/SMS login flow."""
        errors: dict[str, str] = {}
        if user_input is not None:
            selected_country = user_input.get(CONF_COUNTRY, DEFAULT_COUNTRY)
            country_code = COUNTRY_DIAL_CODES[selected_country]
            device_id = secrets.token_hex(16)
            private_key_pem, pub_key = DeepalClient.generate_login_keypair()
            client = DeepalClient(
                async_get_clientsession(self.hass),
                access_token="",
                refresh_token=None,
                country=selected_country,
                language=DEFAULT_LANGUAGE,
                app_version=DEFAULT_APP_VERSION,
                device_id=device_id,
                private_key_pem=private_key_pem,
            )
            try:
                await client.send_auth_code(
                    country_code=country_code,
                    mobile=user_input["mobile"],
                )
            except DeepalRateLimitError:
                errors["base"] = "too_many_codes"
            except DeepalApiError as err:
                _LOGGER.warning("Deepal SMS code request failed for country=%s: %s", selected_country, err)
                errors["base"] = (
                    "account_not_registered" if "CAC_1_1_01_024" in str(err) else "send_code_failed"
                )
            else:
                self._phone_login = {
                    **user_input,
                    "country_code": country_code,
                    CONF_COUNTRY: selected_country,
                    CONF_LANGUAGE: DEFAULT_LANGUAGE,
                    CONF_APP_VERSION: DEFAULT_APP_VERSION,
                    CONF_DEVICE_ID: device_id,
                    CONF_PRIVATE_KEY: private_key_pem,
                    "pub_key": pub_key,
                }
                return await self.async_step_sms()

        schema = vol.Schema(
            {
                vol.Required(CONF_COUNTRY, default=DEFAULT_COUNTRY): vol.In(COUNTRY_OPTIONS),
                vol.Required("mobile"): str,
            }
        )
        return self.async_show_form(
            step_id="phone",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_email(self, user_input: dict[str, Any] | None = None):
        """Start the app-compatible email-code login flow."""
        errors: dict[str, str] = {}
        if user_input is not None:
            email = str(user_input[CONF_EMAIL]).strip()
            selected_country = user_input.get(CONF_COUNTRY, DEFAULT_COUNTRY)
            device_id = secrets.token_hex(16)
            private_key_pem, pub_key = DeepalClient.generate_login_keypair()
            client = DeepalClient(
                async_get_clientsession(self.hass),
                access_token="",
                refresh_token=None,
                country=selected_country,
                language=DEFAULT_LANGUAGE,
                app_version=DEFAULT_APP_VERSION,
                device_id=device_id,
                private_key_pem=private_key_pem,
            )
            try:
                await client.send_email_auth_code(email=email)
            except DeepalRateLimitError:
                errors["base"] = "too_many_codes"
            except DeepalApiError as err:
                _LOGGER.warning("Deepal email code request failed for country=%s: %s", selected_country, err)
                errors["base"] = (
                    "account_not_registered" if "CAC_1_1_01_024" in str(err) else "send_email_code_failed"
                )
            else:
                self._email_login = {
                    **user_input,
                    CONF_EMAIL: email,
                    CONF_COUNTRY: selected_country,
                    CONF_LANGUAGE: DEFAULT_LANGUAGE,
                    CONF_APP_VERSION: DEFAULT_APP_VERSION,
                    CONF_DEVICE_ID: device_id,
                    CONF_PRIVATE_KEY: private_key_pem,
                    "pub_key": pub_key,
                }
                return await self.async_step_email_code()

        schema = vol.Schema(
            {
                vol.Required(CONF_COUNTRY, default=DEFAULT_COUNTRY): vol.In(COUNTRY_OPTIONS),
                vol.Required(CONF_EMAIL): str,
            }
        )
        return self.async_show_form(
            step_id="email",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_email_code(self, user_input: dict[str, Any] | None = None):
        """Complete email login with the verification code."""
        if not hasattr(self, "_email_login"):
            return await self.async_step_email()

        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get("start_over"):
                del self._email_login
                return await self.async_step_email()
            auth_code = str(user_input.get("auth_code") or "").strip()
            if not auth_code:
                errors["base"] = "bad_email_code"
            else:
                info = self._email_login
                client = DeepalClient(
                    async_get_clientsession(self.hass),
                    access_token="",
                    refresh_token=None,
                    country=info.get(CONF_COUNTRY, DEFAULT_COUNTRY),
                    language=info.get(CONF_LANGUAGE, DEFAULT_LANGUAGE),
                    app_version=info.get(CONF_APP_VERSION, DEFAULT_APP_VERSION),
                    device_id=info[CONF_DEVICE_ID],
                    private_key_pem=info[CONF_PRIVATE_KEY],
                )
                try:
                    login = await client.login_by_email_code(
                        email=info[CONF_EMAIL],
                        auth_code=auth_code,
                        sales_country=info.get(CONF_COUNTRY, DEFAULT_COUNTRY),
                        pub_key=info["pub_key"],
                    )
                    vehicles = await client.vehicles()
                except DeepalRateLimitError:
                    errors["base"] = "too_many_codes"
                except DeepalApiError as err:
                    if "APP_1_1_07_002" in str(err):
                        errors["base"] = "bad_email_code"
                    else:
                        errors["base"] = "login_failed"
                else:
                    if not vehicles:
                        errors["base"] = "no_vehicles"
                    else:
                        if self._reauth_entry is not None:
                            return await self._async_finish_reauth(login, vehicles, info, code_step="email_code")
                        self._login_result = {"login": login, "vehicles": vehicles, "info": info}
                        return await self.async_step_commands()

        schema = vol.Schema(
            {
                vol.Optional("auth_code", default=""): str,
                vol.Optional("start_over", default=False): bool,
            }
        )
        return self.async_show_form(step_id="email_code", data_schema=schema, errors=errors)

    async def async_step_sms(self, user_input: dict[str, Any] | None = None):
        """Complete phone login with the SMS code."""
        if not hasattr(self, "_phone_login"):
            return await self.async_step_phone()

        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get("start_over"):
                del self._phone_login
                return await self.async_step_phone()
            auth_code = str(user_input.get("auth_code") or "").strip()
            if not auth_code:
                errors["base"] = "bad_sms_code"
            else:
                info = self._phone_login
                client = DeepalClient(
                    async_get_clientsession(self.hass),
                    access_token="",
                    refresh_token=None,
                    country=info.get(CONF_COUNTRY, DEFAULT_COUNTRY),
                    language=info.get(CONF_LANGUAGE, DEFAULT_LANGUAGE),
                    app_version=info.get(CONF_APP_VERSION, DEFAULT_APP_VERSION),
                    device_id=info[CONF_DEVICE_ID],
                    private_key_pem=info[CONF_PRIVATE_KEY],
                )
                try:
                    login = await client.login_by_mobile_code(
                        country_code=info["country_code"],
                        mobile=info["mobile"],
                        auth_code=auth_code,
                        sales_country=info.get(CONF_COUNTRY, DEFAULT_COUNTRY),
                        pub_key=info["pub_key"],
                    )
                    vehicles = await client.vehicles()
                except DeepalRateLimitError:
                    errors["base"] = "too_many_codes"
                except DeepalApiError as err:
                    if "APP_1_1_07_002" in str(err):
                        errors["base"] = "bad_sms_code"
                    else:
                        errors["base"] = "login_failed"
                else:
                    if not vehicles:
                        errors["base"] = "no_vehicles"
                    else:
                        if self._reauth_entry is not None:
                            return await self._async_finish_reauth(login, vehicles, info)
                        self._login_result = {"login": login, "vehicles": vehicles, "info": info}
                        return await self.async_step_commands()

        schema = vol.Schema(
            {
                vol.Optional("auth_code", default=""): str,
                vol.Optional("start_over", default=False): bool,
            }
        )
        return self.async_show_form(step_id="sms", data_schema=schema, errors=errors)

    async def async_step_commands(self, user_input: dict[str, Any] | None = None):
        """Choose whether remote commands should be enabled during setup."""
        errors: dict[str, str] = {}
        if user_input is not None:
            enable_commands = bool(user_input.get(CONF_ENABLE_COMMANDS, False))
            control_pin = str(user_input.get(CONF_CONTROL_PIN) or "").strip()
            if enable_commands and not control_pin:
                errors[CONF_CONTROL_PIN] = "pin_required"
            else:
                login = self._login_result["login"]
                vehicles = self._login_result["vehicles"]
                info = self._login_result["info"]
                return await self._async_create_login_entry(
                    login,
                    vehicles,
                    info,
                    enable_commands=enable_commands,
                    control_pin=control_pin,
                )

        schema = vol.Schema(
            {
                vol.Optional(CONF_ENABLE_COMMANDS, default=False): bool,
                vol.Optional(CONF_CONTROL_PIN): str,
            }
        )
        return self.async_show_form(step_id="commands", data_schema=schema, errors=errors)

    async def _async_create_login_entry(
        self,
        login: dict[str, Any],
        vehicles: list[dict[str, Any]],
        info: dict[str, Any],
        *,
        enable_commands: bool,
        control_pin: str,
    ):
        """Create a config entry from a successful app login."""
        vehicle = vehicles[0]
        vehicle_id = str(vehicle["carId"])
        await self.async_set_unique_id(vehicle_id)
        self._abort_if_unique_id_configured()
        data = {
            CONF_VEHICLE_ID: vehicle_id,
            CONF_ACCESS_TOKEN: login["token"],
            CONF_REFRESH_TOKEN: login.get("refreshToken"),
            CONF_CAC_TOKEN: login.get("cacToken"),
            CONF_USER_ID: login.get("userId"),
            CONF_CA_USER_ID: login.get("caUserId"),
            CONF_CAC_USER_ID: login.get("cacUserId"),
            CONF_COUNTRY: info.get(CONF_COUNTRY, DEFAULT_COUNTRY),
            CONF_LANGUAGE: info.get(CONF_LANGUAGE, DEFAULT_LANGUAGE),
            CONF_APP_VERSION: info.get(CONF_APP_VERSION, DEFAULT_APP_VERSION),
            CONF_DEVICE_ID: info[CONF_DEVICE_ID],
            CONF_PRIVATE_KEY: info[CONF_PRIVATE_KEY],
            CONF_ENABLE_COMMANDS: enable_commands,
        }
        if control_pin:
            data[CONF_CONTROL_PIN] = control_pin
        title = vehicle.get("vin") or vehicle.get("modelName") or f"Deepal {vehicle_id}"
        return self.async_create_entry(title=title, data=data)

    async def _async_finish_reauth(
        self,
        login: dict[str, Any],
        vehicles: list[dict[str, Any]],
        info: dict[str, Any],
        *,
        code_step: str = "sms",
    ):
        """Update the existing entry with fresh app-login material."""
        assert self._reauth_entry is not None
        existing_vehicle_id = str(self._reauth_entry.data[CONF_VEHICLE_ID])
        vehicle = next((item for item in vehicles if str(item.get("carId")) == existing_vehicle_id), None)
        if vehicle is None:
            return self.async_show_form(
                step_id=code_step,
                data_schema=vol.Schema({vol.Required("auth_code"): str}),
                errors={"base": "wrong_account"},
            )

        new_data = dict(self._reauth_entry.data)
        new_data.update(
            {
                CONF_ACCESS_TOKEN: login["token"],
                CONF_REFRESH_TOKEN: login.get("refreshToken"),
                CONF_CAC_TOKEN: login.get("cacToken"),
                CONF_USER_ID: login.get("userId"),
                CONF_CA_USER_ID: login.get("caUserId"),
                CONF_CAC_USER_ID: login.get("cacUserId"),
                CONF_COUNTRY: info.get(CONF_COUNTRY, DEFAULT_COUNTRY),
                CONF_LANGUAGE: info.get(CONF_LANGUAGE, DEFAULT_LANGUAGE),
                CONF_APP_VERSION: info.get(CONF_APP_VERSION, DEFAULT_APP_VERSION),
                CONF_DEVICE_ID: info[CONF_DEVICE_ID],
                CONF_PRIVATE_KEY: info[CONF_PRIVATE_KEY],
            }
        )
        # rcToken is session-derived. A stored control PIN can mint a fresh rcToken later.
        new_data.pop(CONF_RC_TOKEN, None)
        return self.async_update_reload_and_abort(
            self._reauth_entry,
            data_updates=new_data,
            reason="reauth_successful",
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry):
        """Create the options flow."""
        return DeepalOptionsFlow(config_entry)


class DeepalOptionsFlow(config_entries.OptionsFlow):
    """Options flow for Deepal."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.pop(CONF_REAUTHENTICATE, False):
                self._config_entry.async_start_reauth(self.hass)
                return self.async_abort(reason="reauth_triggered")
            qr_auth_url = str(user_input.pop(CONF_QR_AUTH_URL, "") or "").strip()
            if user_input.get(CONF_ENABLE_COMMANDS) and not str(user_input.get(CONF_CONTROL_PIN) or "").strip():
                errors[CONF_CONTROL_PIN] = "pin_required"
            elif qr_auth_url:
                coordinator = getattr(self._config_entry, "runtime_data", None)
                try:
                    if coordinator is None:
                        raise DeepalApiError("Deepal entry is not loaded")
                    await coordinator.async_authorize_qr_code(qr_auth_url)
                except (DeepalApiError, HomeAssistantError):
                    errors[CONF_QR_AUTH_URL] = "qr_auth_failed"
                else:
                    return self.async_create_entry(title="", data=user_input)
            else:
                return self.async_create_entry(title="", data=user_input)

        data = self._config_entry.data | self._config_entry.options
        schema = vol.Schema(
            {
                vol.Optional(CONF_SCAN_INTERVAL, default=data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=30,
                        max=3600,
                        mode=selector.NumberSelectorMode.BOX,
                        step=1,
                        unit_of_measurement="s",
                    )
                ),
                vol.Optional(CONF_ACTIVE_REFRESH_INTERVAL, default=data.get(CONF_ACTIVE_REFRESH_INTERVAL, DEFAULT_ACTIVE_REFRESH_INTERVAL)): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=60,
                        max=3600,
                        mode=selector.NumberSelectorMode.BOX,
                        step=1,
                        unit_of_measurement="s",
                    )
                ),
                vol.Optional(CONF_CONTROL_PIN, default=data.get(CONF_CONTROL_PIN, "")): str,
                vol.Optional(CONF_ENABLE_COMMANDS, default=data.get(CONF_ENABLE_COMMANDS, False)): bool,
                vol.Optional(CONF_ENABLE_API_LOGGING, default=data.get(CONF_ENABLE_API_LOGGING, False)): bool,
                vol.Optional(CONF_ENABLE_LIVE_MQTT, default=data.get(CONF_ENABLE_LIVE_MQTT, False)): bool,
                vol.Optional(CONF_LONG_LIVE_SESSION, default=data.get(CONF_LONG_LIVE_SESSION, False)): bool,
                vol.Optional(
                    CONF_PARKED_REFRESH_MINUTES,
                    default=data.get(CONF_PARKED_REFRESH_MINUTES, DEFAULT_PARKED_REFRESH_MINUTES),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0,
                        max=120,
                        mode=selector.NumberSelectorMode.BOX,
                        step=1,
                        unit_of_measurement="min",
                    )
                ),
                vol.Optional(
                    CONF_LOW_TYRE_PRESSURE_KPA,
                    default=data.get(CONF_LOW_TYRE_PRESSURE_KPA, DEFAULT_LOW_TYRE_PRESSURE_KPA),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=150,
                        max=350,
                        mode=selector.NumberSelectorMode.BOX,
                        step=1,
                        unit_of_measurement="kPa",
                    )
                ),
                vol.Optional(CONF_QR_AUTH_URL, default=""): str,
                vol.Optional(CONF_REAUTHENTICATE, default=False): bool,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
