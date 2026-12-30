"""Data coordinator for Deepal vehicles."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import timedelta
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from . import last_values
from .api import (
    DeepalApiError,
    DeepalAuthError,
    DeepalClient,
    DeepalRateLimitError,
    DeepalSessionInvalidated,
    _as_float,
    _as_int,
    _first,
    is_transient_error,
    merge_condition,
    normalize_condition_fuel,
    s05_warning_registers,
)
from .const import (
    CAR_EVENT_REPEAT_WINDOW,
    CONF_ACCESS_TOKEN,
    CONF_ACTIVE_REFRESH_INTERVAL,
    CONF_CAC_TOKEN,
    CONF_CA_TOKEN_KIND,
    CONF_ENABLE_LIVE_MQTT,
    CONF_LONG_LIVE_SESSION,
    CONF_PARKED_REFRESH_MINUTES,
    CONF_REFRESH_TOKEN,
    DEFAULT_ACTIVE_REFRESH_INTERVAL,
    DEFAULT_PARKED_REFRESH_MINUTES,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    EVENT_CAR,
    LIVE_PUSH_FRESH_SECONDS,
    LIVE_VALUES_STALE_SECONDS,
    MQTT_LIVE_SESSION_DURATION,
    MQTT_LONG_LIVE_SESSION_DURATION,
    OTA_PARTIAL_RETRY,
    OTA_REFRESH_INTERVAL,
    PARKED_SCAN_INTERVAL,
    RATE_LIMIT_MAX_BACKOFF,
    RATE_LIMIT_MIN_BACKOFF,
    SESSION_REFRESH_MIN_INTERVAL,
    VEHICLE_LIST_REFRESH_INTERVAL,
    vehicle_protocol,
    vehicle_reports_location,
    vehicle_uses_mqtt,
    vehicle_uses_sda,
    vehicle_uses_tlv,
)
from .error_codes import command_failure_message
from .live_mqtt import S05LiveMqttSession

# After an S05 MQTT bootstrap failure, wait 5, then 15, then 30 minutes before
# calling getConnConf again. REST condition covers telemetry in the meantime.
_MQTT_BACKOFF_SECONDS = (5 * 60, 15 * 60, 30 * 60)

UNPLUG_SETTLE_SECONDS = 30.0
CHARGING_SETTLE_SECONDS = 30.0
COMMAND_SUCCESS_GRACE = 8.0
MAX_QUEUED_COMMANDS = 8
_LAST_VALUES_VERSION = 1
_UNPLUG_STORE_VERSION = 1
_TYRE_KEYS = ("leftFront", "rightFront", "leftBack", "rightBack")
_SEAT_KEYS = ("rightFront", "leftFront", "leftBack", "rightBack")
_SAVE_INTERVAL_SECONDS = 60.0

_LOGGER = logging.getLogger(__name__)


def should_start_live_mqtt(options: Mapping[str, Any], vehicle: dict[str, Any]) -> bool:
    """Return whether this entry should run the supervised live MQTT session.

    The option defaults to off. Both ``MQTT`` (S05) and ``TLV`` (S07) qualify
    when opted in. ``SDA-MQTT`` (E07) does not.
    """
    if not options.get(CONF_ENABLE_LIVE_MQTT, False):
        return False
    return vehicle_protocol(vehicle) in ("MQTT", "TLV")


def _charge_fingerprint(condition: dict[str, Any]) -> tuple[Any, ...]:
    charge = condition.get("charge") or {}
    return (
        charge.get("chargeStatus"),
        charge.get("chargeConStatus"),
        charge.get("dcChargeGunConnectStatus"),
        charge.get("remainChargeTime"),
    )


def _is_parked_and_off(condition: dict[str, Any]) -> bool:
    status = condition.get("vehicleStatus") or {}
    return _as_int(status.get("status")) == 2 and _as_int(status.get("powerStatus")) == 0


def _is_unplugged(condition: dict[str, Any]) -> bool:
    charge = condition.get("charge") or {}
    return charge.get("chargeConStatus") != 3 and charge.get("dcChargeGunConnectStatus") != 0


class DeepalDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Fetch vehicle list, condition, OTA metadata, and apply live MQTT overlays."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: DeepalClient, vehicle_id: str) -> None:
        base_interval = int(entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(seconds=base_interval),
        )
        self.entry = entry
        self.client = client
        self.vehicle_id = vehicle_id
        self._base_scan_interval = base_interval
        self.refresh_failure_count = 0
        self.last_refresh_failure: str | None = None
        self._command_in_progress = False
        self._command_lock = asyncio.Lock()
        self._command_queue_depth = 0
        self._next_active_refresh_at = 0.0
        self._mqtt_failures = 0
        self._mqtt_retry_after = 0.0
        self._last_img_url: str | None = None
        self._live_mqtt_task: asyncio.Task[None] | None = None
        self._live_session: S05LiveMqttSession | None = None
        self._rate_limited_until = 0.0
        self._last_session_refresh = 0.0

        # Vehicle list caching (hourly).
        self._cached_vehicles: list[dict[str, Any]] = []
        self._vehicles_fetched_at: float | None = None

        # OTA caching (6h success, 10m partial retry).
        self._ota_status: dict[str, Any] = {}
        self._firmware_version: str | None = None
        self._ota_vota: dict[str, Any] = {}
        self._ota_fetched_at: float | None = None
        self._ota_partial = False

        # S07 live MQTT overlay & settle state.
        self._rest_condition: dict[str, Any] | None = None
        self._live_overlay: dict[str, Any] | None = None
        self._last_live_push_at: float | None = None
        self._live_push_stamp: int = 0
        self._live_unplugged = False
        self._rest_charge_at_unplug: tuple[Any, ...] | None = None
        self._unplug_handle: asyncio.TimerHandle | None = None
        self._pending_unplug_overlay: dict[str, Any] | None = None
        self._charge_handle: asyncio.TimerHandle | None = None
        self._pending_charge_overlay: dict[str, Any] | None = None
        self._parked_current_cleared = False
        self._rest_current_when_cleared: float | None = None
        self._last_odometer: float | None = None
        self._last_tyre_pressures: dict[str, float] = {}
        self._last_seat_state: dict[str, dict[str, int]] = {}
        self._live_fan_level: int | None = None
        self._live_fan_at: float | None = None
        self._last_warning_registers_at = 0.0
        self._last_warning_registers: dict[str, Any] = {}
        self._seen_events: dict[str, float] = {}
        self._last_values_restored: dict[str, Any] = {}
        self._last_values_saved_at = 0.0
        self._last_values_loaded = False
        self._last_values_store: Store[dict[str, Any]] | None = None
        self._unplug_store: Store[dict[str, Any]] | None = None
        self._stopped = False

    def _ensure_stores(self) -> None:
        if self._last_values_store is not None:
            return
        try:
            self._last_values_store = Store(
                self.hass, _LAST_VALUES_VERSION, f"{DOMAIN}.{self.entry.entry_id}.last_values"
            )
            self._unplug_store = Store(
                self.hass, _UNPLUG_STORE_VERSION, f"{DOMAIN}.{self.entry.entry_id}.unplug"
            )
        except Exception:
            self._last_values_store = None
            self._unplug_store = None

    async def async_load_persisted(self) -> None:
        """Load persisted slow-changing values and unplugged state once at startup."""
        if self._last_values_loaded:
            return
        self._last_values_loaded = True
        self._ensure_stores()
        if self._last_values_store is not None:
            try:
                saved = await self._last_values_store.async_load()
                if isinstance(saved, dict):
                    self._last_values_restored = dict(saved)
            except Exception:
                self._last_values_restored = {}
        if self._unplug_store is not None:
            try:
                unplug = await self._unplug_store.async_load()
                if isinstance(unplug, dict) and unplug.get("unplugged"):
                    self._live_unplugged = True
                    fp = unplug.get("rest_fingerprint")
                    self._rest_charge_at_unplug = tuple(fp) if isinstance(fp, list) else None
            except Exception:
                pass

    def _schedule_save_last_values(self, condition: dict[str, Any]) -> None:
        now = time.monotonic()
        if self._last_values_store is None or now - self._last_values_saved_at < _SAVE_INTERVAL_SECONDS:
            return
        found = last_values.readings(condition)
        if not found:
            return
        self._last_values_saved_at = now
        try:
            self._last_values_store.async_delay_save(lambda: found, 10)
        except Exception:
            pass

    def _persist_unplug_state(self) -> None:
        if self._unplug_store is None:
            return
        payload = {
            "unplugged": self._live_unplugged,
            "rest_fingerprint": list(self._rest_charge_at_unplug) if self._rest_charge_at_unplug is not None else None,
        }
        try:
            self._unplug_store.async_delay_save(lambda: payload, 2)
        except Exception:
            pass

    def save_ca_token_kind(self, kind: str) -> None:
        """Persist which CA user token form the gateway accepted."""
        if self.entry.data.get(CONF_CA_TOKEN_KIND) == kind:
            return
        new_data = dict(self.entry.data)
        new_data[CONF_CA_TOKEN_KIND] = kind
        self.hass.config_entries.async_update_entry(self.entry, data=new_data)

    def save_refreshed_tokens(self) -> None:
        """Persist tokens after an in-flight ``_post`` auto-refresh."""
        new_data = dict(self.entry.data)
        new_data[CONF_ACCESS_TOKEN] = self.client.tokens.access_token
        if self.client.tokens.refresh_token:
            new_data[CONF_REFRESH_TOKEN] = self.client.tokens.refresh_token
        if getattr(self.client, "cac_token", None):
            new_data[CONF_CAC_TOKEN] = self.client.cac_token
        self.hass.config_entries.async_update_entry(self.entry, data=new_data)

    def _start_rate_limit_backoff(self, err: DeepalRateLimitError) -> float:
        requested = err.retry_after if err.retry_after is not None else RATE_LIMIT_MIN_BACKOFF
        delay = max(RATE_LIMIT_MIN_BACKOFF, min(RATE_LIMIT_MAX_BACKOFF, float(requested)))
        self._rate_limited_until = time.monotonic() + delay
        return delay

    async def _async_refresh_session_once(self) -> bool:
        """Refresh tokens at most once per hour when the CA gateway rejects a session."""
        now = time.monotonic()
        if self._last_session_refresh and now - self._last_session_refresh < SESSION_REFRESH_MIN_INTERVAL:
            return False
        self._last_session_refresh = now
        try:
            tokens = await self.client.refresh_tokens()
        except (DeepalApiError, DeepalAuthError) as err:
            _LOGGER.warning("Deepal session refresh failed (%s)", type(err).__name__)
            return False
        new_data = dict(self.entry.data)
        new_data[CONF_ACCESS_TOKEN] = tokens.access_token
        if tokens.refresh_token:
            new_data[CONF_REFRESH_TOKEN] = tokens.refresh_token
        if getattr(self.client, "cac_token", None):
            new_data[CONF_CAC_TOKEN] = self.client.cac_token
        self.hass.config_entries.async_update_entry(self.entry, data=new_data)
        return True

    async def _async_update_data(self) -> dict[str, Any]:
        now = time.monotonic()
        if now < self._rate_limited_until:
            remaining = int(self._rate_limited_until - now)
            raise UpdateFailed(f"Deepal API rate-limited; backing off for {remaining}s")
        try:
            vehicles, condition = await self._async_fetch()
        except DeepalRateLimitError as err:
            delay = self._start_rate_limit_backoff(err)
            self._record_refresh_failure(err)
            raise UpdateFailed(f"{err}; retrying in {int(delay)}s") from err
        except DeepalAuthError:
            vehicles, condition = await self._async_retry_after_refresh(self._async_fetch)
        except DeepalApiError as err:
            self._record_refresh_failure(err)
            raise UpdateFailed(str(err)) from err

        self.last_refresh_failure = None
        vehicle = self._vehicle_from_list(vehicles) or {}
        if isinstance(condition, dict):
            normalize_condition_fuel(condition)
            if self._last_values_restored:
                condition = last_values.fill(condition, self._last_values_restored)
            if vehicle_uses_tlv(vehicle):
                self._rest_condition = dict(condition)
                condition = self._apply_tlv_guards_on_poll(condition)
            self._hold_odometer(condition)
            self._hold_tyre_pressures(condition)
            self._hold_seat_gears(condition)
            self._schedule_save_last_values(condition)

        if not vehicle_uses_sda(vehicle):
            self._async_sync_location_permission_issue(condition)
        if vehicle_uses_tlv(vehicle):
            self._slow_polling_while_parked(condition)
        await self._async_ota_info(vehicle)
        return {
            "vehicles": vehicles,
            "vehicle": vehicle,
            "condition": condition,
            "ota": self._ota_status,
            "firmware_version": self._firmware_version,
            "ota_vota": self._ota_vota,
        }

    async def _async_ota_info(self, vehicle: dict[str, Any]) -> None:
        """Fetch read-only OTA status/version/vota on REST (S07) vehicles."""
        if vehicle_uses_mqtt(vehicle) or vehicle_uses_sda(vehicle):
            return
        if not hasattr(self.client, "ota_status") or not hasattr(self.client, "ota_current_version"):
            return
        now = time.monotonic()
        wait = OTA_PARTIAL_RETRY if self._ota_partial else OTA_REFRESH_INTERVAL
        if self._ota_fetched_at is not None and now - self._ota_fetched_at < wait:
            return
        self._ota_fetched_at = now
        vin = vehicle.get("vin")
        tasks: list[Awaitable[Any]] = [
            self.client.ota_status(self.vehicle_id),
            self.client.ota_current_version(self.vehicle_id),
        ]
        has_vota = hasattr(self.client, "ota_vota") and bool(vin)
        if has_vota:
            tasks.append(self.client.ota_vota(vin))
        results = await asyncio.gather(*tasks, return_exceptions=True)
        failures = 0
        if isinstance(results[0], dict):
            self._ota_status = results[0]
        elif isinstance(results[0], BaseException):
            failures += 1
        if isinstance(results[1], str) and results[1]:
            self._firmware_version = results[1]
        elif isinstance(results[1], BaseException):
            failures += 1
        if has_vota:
            if isinstance(results[2], dict) and results[2]:
                self._ota_vota = results[2]
            elif isinstance(results[2], BaseException):
                failures += 1
        self._ota_partial = failures > 0

    async def async_authorize_qr_code(self, qr_code_or_url: str) -> dict[str, Any]:
        """Authorise a head-unit location QR code, then refresh vehicle data."""
        try:
            result = await self.client.authorize_qr_code(qr_code_or_url)
        except DeepalAuthError:
            result = await self._async_retry_after_refresh(
                lambda: self.client.authorize_qr_code(qr_code_or_url)
            )
        ir.async_delete_issue(self.hass, DOMAIN, f"{self.entry.entry_id}_location_permission")
        await self.async_request_refresh()
        return result

    async def _async_refresh_entry_tokens(self) -> None:
        """Refresh tokens once and store them on the config entry."""
        try:
            tokens = await self.client.refresh_tokens()
        except DeepalRateLimitError as refresh_err:
            delay = self._start_rate_limit_backoff(refresh_err)
            self._record_refresh_failure(refresh_err)
            raise UpdateFailed(f"{refresh_err}; retrying in {int(delay)}s") from refresh_err
        except (TimeoutError, ConnectionError, OSError) as refresh_err:
            self._record_refresh_failure(refresh_err)
            raise UpdateFailed(f"Token refresh interrupted: {refresh_err}") from refresh_err
        except (DeepalApiError, DeepalAuthError) as refresh_err:
            self._record_refresh_failure(refresh_err)
            raise ConfigEntryAuthFailed(f"Authentication failed: {refresh_err}") from refresh_err
        new_data = dict(self.entry.data)
        new_data[CONF_ACCESS_TOKEN] = tokens.access_token
        if tokens.refresh_token:
            new_data[CONF_REFRESH_TOKEN] = tokens.refresh_token
        if getattr(self.client, "cac_token", None):
            new_data[CONF_CAC_TOKEN] = self.client.cac_token
        self.hass.config_entries.async_update_entry(self.entry, data=new_data)

    async def _async_retry_after_refresh(self, operation: Callable[[], Awaitable[Any]]) -> Any:
        """Refresh tokens, then run ``operation`` outside the refresh error handler."""
        await self._async_refresh_entry_tokens()
        try:
            return await operation()
        except DeepalAuthError as retry_err:
            self._record_refresh_failure(retry_err)
            raise ConfigEntryAuthFailed(f"Authentication failed: {retry_err}") from retry_err
        except DeepalApiError as retry_err:
            self._record_refresh_failure(retry_err)
            raise UpdateFailed(str(retry_err)) from retry_err

    def _async_sync_location_permission_issue(self, condition: dict[str, Any]) -> None:
        """Warn while the head unit is not sharing location, and clear it when it is."""
        loc = condition.get("locationGeo") if isinstance(condition, dict) else None
        if not isinstance(loc, dict):
            return
        issue_id = f"{self.entry.entry_id}_location_permission"
        switch = _as_int(loc.get("locationSwitch"))
        if switch == 0:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=True,
                is_persistent=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key="location_permission",
            )
        elif switch == 1:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def start_live_mqtt(self) -> None:
        """Start the supervised MQTT listener as a config-entry background task."""
        if self._live_mqtt_task is not None and not self._live_mqtt_task.done():
            return
        self._stopped = False
        self._live_mqtt_task = self.entry.async_create_background_task(
            self.hass,
            self._async_live_mqtt_loop(),
            name=f"deepal_live_mqtt_{self.entry.entry_id}",
        )

    async def async_stop_live_mqtt(self) -> None:
        """Cancel the live listener, settle timers, and wait until its socket closes."""
        self._stopped = True
        self._cancel_settle_timers()
        session = self._live_session
        if session is not None:
            session.request_stop()
        task = self._live_mqtt_task
        self._live_mqtt_task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return

    def _cancel_settle_timers(self) -> None:
        for attr in ("_unplug_handle", "_charge_handle"):
            handle = getattr(self, attr, None)
            setattr(self, attr, None)
            if handle is not None:
                handle.cancel()

    async def _async_live_mqtt_loop(self) -> None:
        vehicle = (self.data or {}).get("vehicle") or {}
        is_tlv = vehicle_uses_tlv(vehicle)
        duration: float | None = None
        if is_tlv:
            duration = (
                MQTT_LONG_LIVE_SESSION_DURATION
                if self.entry.options.get(CONF_LONG_LIVE_SESSION, False)
                else MQTT_LIVE_SESSION_DURATION
            )
        session = S05LiveMqttSession(
            self.client,
            self.vehicle_id,
            on_condition=self._on_live_condition,
            refresh_auth=self._async_refresh_live_mqtt_auth,
            tlv=is_tlv,
            on_event=self._on_car_event if is_tlv else None,
            session_duration=duration,
        )
        self._live_session = session
        try:
            await session.run()
        finally:
            if self._live_session is session:
                self._live_session = None
            if is_tlv:
                self._restore_scan_interval()

    def _on_car_event(self, payload: dict[str, Any]) -> None:
        """Fire a Home Assistant bus event for S07 server push events."""
        now = time.monotonic()
        self._seen_events = {
            k: v for k, v in self._seen_events.items() if now - v < CAR_EVENT_REPEAT_WINDOW
        }
        event_id = str(payload.get("r") or payload.get("dt") or "")
        if event_id and event_id in self._seen_events:
            return
        if event_id:
            self._seen_events[event_id] = now
        self.hass.bus.async_fire(
            EVENT_CAR,
            {"vehicle_id": self.vehicle_id, "event": payload},
        )

    def _on_live_condition(self, condition: dict[str, Any]) -> None:
        """Apply a coalesced live push without resetting the REST poll timer."""
        if not self.data or self._stopped:
            return
        vehicle = self.data.get("vehicle") or {}
        if vehicle_uses_tlv(vehicle):
            self._apply_tlv_push(condition)
            return
        self._async_set_live_data({**self.data, "condition": condition})
        self._async_sync_location_permission_issue(condition)

    def _async_set_live_data(self, data: dict[str, Any]) -> None:
        """Publish live data to listeners without cancelling the REST poll schedule."""
        condition = data.get("condition")
        if isinstance(condition, dict):
            normalize_condition_fuel(condition)
        self.data = data
        self.last_update_success = True
        self.async_update_listeners()

    def _apply_tlv_push(self, overlay: dict[str, Any]) -> None:
        """Handle one live S07 push overlay with settle guards and precision holds."""
        self._last_live_push_at = time.monotonic()
        self._live_push_stamp += 1
        raw = overlay.get("rawMqtt") if isinstance(overlay.get("rawMqtt"), dict) else {}
        self._track_live_fan(raw)

        # Debounce cable unplug blips.
        overlay = self._wait_to_unplug(overlay)
        if overlay is None:
            return
        # Debounce transient charging starts.
        overlay = self._wait_to_charge(overlay)
        if overlay is None:
            return

        self._commit_tlv_overlay(overlay)

    def _commit_tlv_overlay(self, overlay: dict[str, Any]) -> None:
        self._forget_unplugged_state(overlay)
        overlay = self._clear_parked_current(overlay)
        self._live_overlay = overlay
        base = dict(self._rest_condition or (self.data or {}).get("condition") or {})
        merged = self._merge_tlv_overlay(base, overlay)
        self._hold_odometer(merged)
        self._hold_tyre_pressures(merged)
        self._hold_seat_gears(merged)
        self._hold_windows_at_open_doors(merged)
        self._schedule_save_last_values(merged)
        if self.data:
            self._async_set_live_data({**self.data, "condition": merged})
        self._slow_polling_while_parked(merged)

    def _merge_tlv_overlay(self, base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
        merged = merge_condition(base, overlay)
        self._keep_precise_odometer(merged, overlay)
        self._keep_precise_tyres(merged, overlay)
        self._keep_live_car_status(merged, overlay)
        self._keep_live_seats(merged, overlay)
        self._apply_live_climate(merged)
        return merged

    def _apply_tlv_guards_on_poll(self, condition: dict[str, Any]) -> dict[str, Any]:
        """Overlay fresh live values over a REST poll without losing precision or state."""
        overlay = self._live_overlay
        if overlay:
            overlay = self._expire_volatile_live_values(overlay)
            self._live_overlay = overlay
            if overlay:
                condition = self._merge_tlv_overlay(condition, overlay)
        condition = self._keep_live_plug_state(condition)
        condition = self._keep_parked_current(condition)
        return condition

    def _expire_volatile_live_values(self, overlay: dict[str, Any]) -> dict[str, Any]:
        if self._last_live_push_at is None:
            return overlay
        if time.monotonic() - self._last_live_push_at < LIVE_VALUES_STALE_SECONDS:
            return overlay
        cleaned = dict(overlay)
        status = cleaned.get("vehicleStatus")
        if isinstance(status, dict):
            speed = _as_float(status.get("speed"))
            if speed is not None and speed != 0:
                status = {k: v for k, v in status.items() if k != "speed"}
                cleaned["vehicleStatus"] = status
        raw = cleaned.get("rawMqtt")
        if isinstance(raw, dict):
            cleaned["rawMqtt"] = {
                k: v for k, v in raw.items() if k not in ("totalVoltage", "totalCurrent", "frontReqWindLevel")
            }
        self._live_fan_level = None
        self._live_fan_at = None
        return cleaned

    def _track_live_fan(self, raw: dict[str, Any]) -> None:
        if "frontReqWindLevel" in raw:
            level = _as_int(raw.get("frontReqWindLevel"))
            if level is not None:
                self._live_fan_level = level
                self._live_fan_at = time.monotonic()

    def _apply_live_climate(self, condition: dict[str, Any]) -> None:
        if self._live_fan_level is None or self._live_fan_at is None:
            return
        if time.monotonic() - self._live_fan_at >= LIVE_VALUES_STALE_SECONDS:
            return
        hvac = condition.get("hvac")
        if not isinstance(hvac, dict):
            hvac = {}
            condition["hvac"] = hvac
        hvac["fanLevel"] = self._live_fan_level
        if self._live_fan_level > 0:
            hvac["acStatus"] = 1

    def _wait_to_unplug(self, overlay: dict[str, Any]) -> dict[str, Any] | None:
        charge = overlay.get("charge") or {}
        reports_unplugged = (
            charge.get("chargeConStatus") == 0
            and charge.get("dcChargeGunConnectStatus") == 1
        )
        if not reports_unplugged:
            if self._unplug_handle is not None:
                self._unplug_handle.cancel()
                self._unplug_handle = None
                self._pending_unplug_overlay = None
            return overlay
        current = (self.data or {}).get("condition") or {}
        currently_plugged = not _is_unplugged(current)
        if not currently_plugged or self._live_unplugged:
            return overlay
        if self._unplug_handle is not None:
            self._pending_unplug_overlay = overlay
            return None
        self._pending_unplug_overlay = overlay
        try:
            loop = asyncio.get_running_loop()
            self._unplug_handle = loop.call_later(UNPLUG_SETTLE_SECONDS, self._finish_unplug)
        except RuntimeError:
            return overlay
        return None

    def _finish_unplug(self) -> None:
        self._unplug_handle = None
        overlay, self._pending_unplug_overlay = self._pending_unplug_overlay, None
        if overlay is None or self._stopped:
            return
        self._live_unplugged = True
        self._rest_charge_at_unplug = _charge_fingerprint(self._rest_condition or {})
        self._persist_unplug_state()
        self._commit_tlv_overlay(overlay)

    def _wait_to_charge(self, overlay: dict[str, Any]) -> dict[str, Any] | None:
        charge = overlay.get("charge") or {}
        if charge.get("chargeStatus") != 6:
            if self._charge_handle is not None:
                self._charge_handle.cancel()
                self._charge_handle = None
                self._pending_charge_overlay = None
            return overlay
        current = (self.data or {}).get("condition") or {}
        if (current.get("charge") or {}).get("chargeStatus") == 6:
            return overlay
        if self._charge_handle is not None:
            self._pending_charge_overlay = overlay
            return None
        self._pending_charge_overlay = overlay
        try:
            loop = asyncio.get_running_loop()
            self._charge_handle = loop.call_later(CHARGING_SETTLE_SECONDS, self._finish_charge_start)
        except RuntimeError:
            return overlay
        return None

    def _finish_charge_start(self) -> None:
        self._charge_handle = None
        overlay, self._pending_charge_overlay = self._pending_charge_overlay, None
        if overlay is None or self._stopped:
            return
        self._commit_tlv_overlay(overlay)

    def _forget_unplugged_state(self, overlay: dict[str, Any]) -> None:
        charge = overlay.get("charge") or {}
        if charge.get("chargeConStatus") == 3 or charge.get("dcChargeGunConnectStatus") == 0:
            if self._live_unplugged:
                self._live_unplugged = False
                self._rest_charge_at_unplug = None
                self._persist_unplug_state()

    def _keep_live_plug_state(self, condition: dict[str, Any]) -> dict[str, Any]:
        if not self._live_unplugged:
            return condition
        fp = _charge_fingerprint(condition)
        if self._rest_charge_at_unplug is not None and fp != self._rest_charge_at_unplug:
            self._live_unplugged = False
            self._rest_charge_at_unplug = None
            self._persist_unplug_state()
            return condition
        charge = dict(condition.get("charge") or {})
        charge.update(
            {
                "chargeConStatus": 0,
                "dcChargeGunConnectStatus": 1,
                "chargeStatus": 1,
                "remainChargeTime": 0,
            }
        )
        return {**condition, "charge": charge}

    def _clear_parked_current(self, push: dict[str, Any]) -> dict[str, Any]:
        """Clear stale battery current when parked or when an AC charge finishes.

        Includes the fix from BeauGiles/ha-deepal-cloud (9aca372): at the end of
        an AC charge, the full push reports complete with 0 A AC input while
        still carrying the charge's last negative ``totalCurrent``.
        """
        raw = push.get("rawMqtt")
        raw = raw if isinstance(raw, dict) else {}
        if self._charge_current_is_old(raw):
            return self._with_no_battery_current(push, raw)
        if "totalCurrent" in raw:
            self._parked_current_cleared = False
            return push
        if "totalVoltage" not in raw or _as_int(raw.get("powerStatusFeedBack")) != 0:
            return push
        overlay = self._live_overlay or {}
        charge = {**(overlay.get("charge") or {}), **(push.get("charge") or {})}
        if charge.get("chargeConStatus") == 3 or charge.get("dcChargeGunConnectStatus") == 0:
            return push
        return self._with_no_battery_current(push, raw)

    def _charge_current_is_old(self, raw: dict[str, Any]) -> bool:
        """Return whether a push carries the stale current of a finished AC charge."""
        current = _as_float(raw.get("totalCurrent"))
        if current is None or current >= 0:
            return False
        known = {**((self._live_overlay or {}).get("rawMqtt") or {}), **raw}
        dc_gun = _first(known, "dcDhargeGunConnectionState", "dcChargeGunConnectionState")
        return (
            _as_int(known.get("batteryChargeStatus")) in (0, 2, 3, 4)
            and _as_float(known.get("obcChrgInpAcI")) == 0
            and _as_int(known.get("powerStatusFeedBack")) == 0
            and _as_int(dc_gun) != 1
        )

    def _with_no_battery_current(self, push: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
        """Return the push with battery current forced to 0 and held across polls."""
        if not self._parked_current_cleared:
            self._parked_current_cleared = True
            self._rest_current_when_cleared = _as_float(
                ((self._rest_condition or {}).get("charge") or {}).get("dcChargeCurrent")
            )
        charge = {**(push.get("charge") or {}), "dcChargeCurrent": 0.0}
        return {**push, "charge": charge, "rawMqtt": {**raw, "totalCurrent": 0.0}}

    def _keep_parked_current(self, condition: dict[str, Any]) -> dict[str, Any]:
        if not self._parked_current_cleared:
            return condition
        charge = condition.get("charge")
        if not isinstance(charge, dict):
            return condition
        rest_current = _as_float(charge.get("dcChargeCurrent"))
        if (
            self._rest_current_when_cleared is not None
            and rest_current is not None
            and rest_current != self._rest_current_when_cleared
        ):
            self._parked_current_cleared = False
            self._rest_current_when_cleared = None
            return condition
        return {**condition, "charge": {**charge, "dcChargeCurrent": 0.0}}

    def _keep_live_car_status(self, merged: dict[str, Any], overlay: dict[str, Any]) -> None:
        if self._last_live_push_at is None:
            return
        if time.monotonic() - self._last_live_push_at >= LIVE_VALUES_STALE_SECONDS:
            return
        live_status = (overlay.get("vehicleStatus") or {}).get("status")
        if live_status in (1, 2):
            status = dict(merged.get("vehicleStatus") or {})
            status["status"] = live_status
            merged["vehicleStatus"] = status

    def _keep_live_seats(self, merged: dict[str, Any], overlay: dict[str, Any]) -> None:
        live_seat = overlay.get("seat")
        if not isinstance(live_seat, dict):
            return
        seat = dict(merged.get("seat") or {})
        for key, values in live_seat.items():
            if not isinstance(values, dict):
                continue
            target = dict(seat.get(key) or {})
            for field in ("heatStatus", "ventStatus"):
                if values.get(field) in (0, 1, 2, 3):
                    target[field] = values[field]
            seat[key] = target
        merged["seat"] = seat

    def _keep_precise_odometer(self, merged: dict[str, Any], overlay: dict[str, Any]) -> None:
        live_odo = _as_float((overlay.get("vehicleStatus") or {}).get("totalMileage"))
        rest_odo = _as_float((merged.get("vehicleStatus") or {}).get("totalMileage"))
        if live_odo is not None and rest_odo is not None and int(live_odo) == int(rest_odo):
            status = dict(merged.get("vehicleStatus") or {})
            status["totalMileage"] = max(live_odo, rest_odo)
            merged["vehicleStatus"] = status

    def _keep_precise_tyres(self, merged: dict[str, Any], overlay: dict[str, Any]) -> None:
        live_tires = overlay.get("tire")
        rest_tires = merged.get("tire")
        if not isinstance(live_tires, dict) or not isinstance(rest_tires, dict):
            return
        tires = dict(rest_tires)
        for wheel in _TYRE_KEYS:
            live_p = _as_float((live_tires.get(wheel) or {}).get("pressure"))
            rest_p = _as_float((tires.get(wheel) or {}).get("pressure"))
            if live_p is not None and live_p > 0 and rest_p is not None and int(round(live_p)) == int(round(rest_p)):
                tires[wheel] = {**(tires.get(wheel) or {}), "pressure": live_p}
        merged["tire"] = tires

    def _hold_odometer(self, condition: dict[str, Any]) -> None:
        status = condition.get("vehicleStatus")
        if not isinstance(status, dict):
            return
        odo = _as_float(status.get("totalMileage"))
        if odo is None or odo <= 0:
            if self._last_odometer is not None:
                status["totalMileage"] = self._last_odometer
            return
        if self._last_odometer is not None and odo < self._last_odometer and int(odo) == int(self._last_odometer):
            status["totalMileage"] = self._last_odometer
            return
        self._last_odometer = odo

    def _hold_tyre_pressures(self, condition: dict[str, Any]) -> None:
        tires = condition.get("tire")
        if not isinstance(tires, dict):
            return
        values = {wheel: _as_float((tires.get(wheel) or {}).get("pressure")) for wheel in _TYRE_KEYS}
        if any(v is not None and v > 0 for v in values.values()):
            for wheel, value in values.items():
                if value is not None and value > 0:
                    self._last_tyre_pressures[wheel] = value
            return
        if self._last_tyre_pressures and all(v in (None, 0.0) for v in values.values()):
            for wheel, saved in self._last_tyre_pressures.items():
                entry = dict(tires.get(wheel) or {})
                entry["pressure"] = saved
                tires[wheel] = entry

    def _hold_seat_gears(self, condition: dict[str, Any]) -> None:
        seat = condition.get("seat")
        if not isinstance(seat, dict):
            return
        for pos in _SEAT_KEYS:
            block = seat.get(pos)
            if not isinstance(block, dict):
                continue
            saved = self._last_seat_state.setdefault(pos, {})
            for field in ("heatStatus", "ventStatus", "level"):
                value = _as_int(block.get(field))
                if value is None or value < 0:
                    if field in saved:
                        block[field] = saved[field]
                else:
                    saved[field] = value

    def _hold_windows_at_open_doors(self, condition: dict[str, Any]) -> None:
        """Keep frameless windows closed in HA when a door opens slightly (<= 5% dip)."""
        doors = (condition.get("door") or {}).get("doors")
        window = condition.get("window")
        if not isinstance(doors, list) or not isinstance(window, dict):
            return
        degrees = window.get("openDegree")
        windows = window.get("windows")
        if not isinstance(degrees, list) or not isinstance(windows, list):
            return
        for idx in range(min(len(doors), len(degrees), len(windows))):
            if doors[idx] == 1 and isinstance(degrees[idx], (int, float)) and 0 < degrees[idx] <= 5:
                windows[idx] = 0

    def _slow_polling_while_parked(self, condition: dict[str, Any]) -> None:
        session = self._live_session
        healthy_and_live = bool(session is not None and session.healthy and self._last_live_push_at is not None)
        target = (
            PARKED_SCAN_INTERVAL
            if healthy_and_live and _is_parked_and_off(condition) and _is_unplugged(condition)
            else self._base_scan_interval
        )
        if self.update_interval != timedelta(seconds=target):
            self.update_interval = timedelta(seconds=target)

    def _restore_scan_interval(self) -> None:
        if self.update_interval != timedelta(seconds=self._base_scan_interval):
            self.update_interval = timedelta(seconds=self._base_scan_interval)

    @property
    def car_awake(self) -> bool | None:
        """Return whether an S07 with live MQTT enabled pushed recently."""
        vehicle = (self.data or {}).get("vehicle") or {}
        if not vehicle_uses_tlv(vehicle) or not self.entry.options.get(CONF_ENABLE_LIVE_MQTT, False):
            return None
        if self._last_live_push_at is None:
            return False if (self._live_session is not None and self._live_session.healthy) else None
        return (time.monotonic() - self._last_live_push_at) < LIVE_PUSH_FRESH_SECONDS

    async def _async_refresh_live_mqtt_auth(self) -> bool:
        """Refresh tokens after ``getConnConf`` or the MQTT token call rejects them."""
        try:
            tokens = await self.client.refresh_tokens()
        except (DeepalApiError, DeepalAuthError) as err:
            _LOGGER.warning("Deepal live MQTT token refresh failed (%s)", type(err).__name__)
            return False
        new_data = dict(self.entry.data)
        new_data[CONF_ACCESS_TOKEN] = tokens.access_token
        if tokens.refresh_token:
            new_data[CONF_REFRESH_TOKEN] = tokens.refresh_token
        if getattr(self.client, "cac_token", None):
            new_data[CONF_CAC_TOKEN] = self.client.cac_token
        self.hass.config_entries.async_update_entry(self.entry, data=new_data)
        return True

    async def _async_vehicle_list(self) -> list[dict[str, Any]]:
        """Fetch vehicle list at most hourly, keeping the last good list if omitted."""
        now = time.monotonic()
        if (
            self._cached_vehicles
            and self._vehicles_fetched_at is not None
            and now - self._vehicles_fetched_at < VEHICLE_LIST_REFRESH_INTERVAL
        ):
            return self._cached_vehicles
        vehicles = await self.client.vehicles()
        if vehicles:
            vehicle = self._vehicle_from_list(vehicles)
            if vehicle is not None:
                self._cached_vehicles = vehicles
                self._vehicles_fetched_at = now
                return vehicles
            if self._cached_vehicles:
                return self._cached_vehicles
        return vehicles

    async def _async_fetch(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Fetch vehicle metadata and condition."""
        vehicles = await self._async_vehicle_list()
        vehicle = self._vehicle_from_list(vehicles)
        if vehicle is not None:
            self._remember_vehicle_image(vehicle)
        if vehicle_uses_sda(vehicle or {}):
            condition = await self.client.sda_condition(self.vehicle_id)
        elif self._vehicle_uses_mqtt(vehicle or {}):
            condition = await self._async_s05_condition()
        else:
            await self._async_maybe_active_condition_refresh()
            condition = await self.client.condition(self.vehicle_id)
        return vehicles, condition

    async def _async_s05_condition(self) -> dict[str, Any]:
        """Read S05 telemetry from a live session, one-shot MQTT, or REST."""
        live = getattr(self.client, "live_mqtt", None)
        if live is not None and live.healthy:
            latest = live.latest_condition()
            if isinstance(latest, dict) and latest:
                self._mqtt_failures = 0
                self._mqtt_retry_after = 0.0
                if _as_int((latest.get("vehicleStatus") or {}).get("powerStatus")) == 2:
                    await self._async_poll_s05_warning_registers()
                return self._attach_s05_warning_registers(latest)
        now = asyncio.get_running_loop().time()
        if self._mqtt_failures and now < self._mqtt_retry_after:
            return await self.client.condition(self.vehicle_id)
        try:
            condition = await self.client.s05_mqtt_condition(self.vehicle_id)
        except DeepalAuthError:
            raise
        except DeepalApiError as err:
            self._note_mqtt_failure(err, now)
            return await self.client.condition(self.vehicle_id)
        if self._mqtt_failures:
            _LOGGER.info(
                "S05 MQTT telemetry is working again after %s failed attempt(s)",
                self._mqtt_failures,
            )
        self._mqtt_failures = 0
        self._mqtt_retry_after = 0.0
        return condition

    def _attach_s05_warning_registers(self, condition: dict[str, Any]) -> dict[str, Any]:
        if not self._last_warning_registers:
            return condition
        status = {**(condition.get("vehicleStatus") or {}), **self._last_warning_registers}
        return {**condition, "vehicleStatus": status}

    async def _async_poll_s05_warning_registers(self) -> None:
        now = time.monotonic()
        if now - self._last_warning_registers_at < 300:
            return
        self._last_warning_registers_at = now
        try:
            rest = await self.client.condition(self.vehicle_id)
        except (DeepalApiError, DeepalAuthError):
            return
        regs = s05_warning_registers(rest)
        if regs:
            self._last_warning_registers = regs

    def _note_mqtt_failure(self, err: DeepalApiError, now: float) -> None:
        """Record the next MQTT attempt. The warning has no traceback."""
        self._mqtt_failures += 1
        delay = _MQTT_BACKOFF_SECONDS[min(self._mqtt_failures, len(_MQTT_BACKOFF_SECONDS)) - 1]
        self._mqtt_retry_after = now + delay
        _LOGGER.warning(
            "S05 MQTT telemetry unavailable (%s); using the REST condition and retrying MQTT in %s s",
            err,
            delay,
        )

    def _remember_vehicle_image(self, vehicle: dict[str, Any]) -> None:
        """Keep the last non-empty ``imgUrl`` when a vehicle poll omits it."""
        url = vehicle.get("imgUrl")
        if isinstance(url, str) and url.strip():
            self._last_img_url = url.strip()
            return
        if self._last_img_url:
            vehicle["imgUrl"] = self._last_img_url

    def _vehicle_from_list(self, vehicles: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Return the configured vehicle metadata from a vehicle list response."""
        return next((item for item in vehicles if str(item.get("carId")) == self.vehicle_id), None)

    @staticmethod
    def _vehicle_uses_mqtt(vehicle: dict[str, Any]) -> bool:
        """Return whether the app backend declares this vehicle as MQTT-backed."""
        return vehicle_uses_mqtt(vehicle)

    @property
    def vehicle_uses_mqtt(self) -> bool:
        """Return whether the configured vehicle uses S05 MQTT telemetry."""
        vehicle = (self.data or {}).get("vehicle") or {}
        return self._vehicle_uses_mqtt(vehicle)

    @property
    def vehicle_uses_sda(self) -> bool:
        """Return whether the configured vehicle uses E07 SDA-MQTT (read-only)."""
        vehicle = (self.data or {}).get("vehicle") or {}
        return vehicle_uses_sda(vehicle)

    @property
    def vehicle_uses_tlv(self) -> bool:
        """Return whether the configured vehicle uses S07 TLV telemetry."""
        vehicle = (self.data or {}).get("vehicle") or {}
        return vehicle_uses_tlv(vehicle)

    @property
    def vehicle_reports_location(self) -> bool:
        """Return whether the configured vehicle reports GPS coordinates."""
        vehicle = (self.data or {}).get("vehicle") or {}
        return vehicle_reports_location(vehicle)

    async def _async_maybe_active_condition_refresh(self) -> None:
        """Periodically ask the car/cloud for fresh condition data."""
        if not self.client.commands_enabled:
            return
        if self._last_live_push_at is not None and (time.monotonic() - self._last_live_push_at) < LIVE_PUSH_FRESH_SECONDS:
            return
        if self._command_lock.locked():
            return

        loop = asyncio.get_running_loop()
        now = loop.time()
        if now < self._next_active_refresh_at:
            return

        current = (self.data or {}).get("condition") or {}
        if _is_parked_and_off(current):
            parked_minutes = int(self.entry.options.get(CONF_PARKED_REFRESH_MINUTES, DEFAULT_PARKED_REFRESH_MINUTES))
            if parked_minutes <= 0:
                return
            interval = parked_minutes * 60
        else:
            interval = self.entry.options.get(CONF_ACTIVE_REFRESH_INTERVAL, DEFAULT_ACTIVE_REFRESH_INTERVAL)
        self._next_active_refresh_at = now + interval
        try:
            await self.async_execute_command(
                lambda: self.client.control_condition_inquiry(vehicle_id=self.vehicle_id),
                raise_if_busy=False,
                timeout=30,
            )
        except (DeepalApiError, DeepalAuthError, HomeAssistantError) as err:
            _LOGGER.warning("Deepal active condition refresh failed: %s", err)

    async def async_execute_command(
        self,
        send_command: Callable[[], Awaitable[str]],
        *,
        is_done: Callable[[], bool] | None = None,
        raise_if_busy: bool = True,
        timeout: float = 30,
        interval: float = 2,
    ) -> None:
        """Run one command, queueing user commands up to MAX_QUEUED_COMMANDS."""
        if not raise_if_busy and (self._command_in_progress or self._command_lock.locked()):
            return
        if self._command_queue_depth >= MAX_QUEUED_COMMANDS:
            raise HomeAssistantError("Too many Deepal commands are queued; try again in a moment")

        self._command_queue_depth += 1
        try:
            async with self._command_lock:
                self._command_in_progress = True
                try:
                    previous_last_updated = self._condition_last_updated()
                    command_id = await send_command()
                    if self.vehicle_uses_mqtt:
                        await self.async_request_refresh()
                        return
                    await self.async_poll_command_update(
                        command_id,
                        previous_last_updated=previous_last_updated,
                        is_done=is_done,
                        timeout=timeout,
                        interval=interval,
                    )
                finally:
                    self._command_in_progress = False
        finally:
            self._command_queue_depth -= 1

    async def async_poll_command_update(
        self,
        command_id: str,
        *,
        previous_last_updated: str | None,
        is_done: Callable[[], bool] | None = None,
        timeout: float = 30,
        interval: float = 2,
    ) -> None:
        """Poll command result and condition until the cloud reports fresh data."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        condition_changed = False
        accepted_at: float | None = None

        while True:
            try:
                result = await self.client.control_result(vehicle_id=self.vehicle_id, command_id=command_id)
                condition = await self.client.condition(self.vehicle_id)
                self._async_set_condition(condition)
            except DeepalAuthError:
                raise
            except Exception as err:
                if is_transient_error(err) and loop.time() < deadline:
                    await asyncio.sleep(interval)
                    continue
                raise

            last_updated = self._condition_last_updated(condition)
            condition_changed = bool(last_updated) and last_updated != previous_last_updated
            state_done = is_done() if is_done is not None else True
            if condition_changed and state_done:
                return

            result_code = result.get("resultCode")
            if result_code == 0 and accepted_at is None:
                accepted_at = loop.time()
            if accepted_at is not None and (loop.time() - accepted_at) >= COMMAND_SUCCESS_GRACE:
                return
            if result_code not in (None, -100, 0, 1015):
                raise HomeAssistantError(command_failure_message(result_code, result.get("errorMsg")))

            if loop.time() >= deadline:
                if not condition_changed:
                    _LOGGER.warning(
                        "Deepal command %s timed out before lastUpdatedAt changed from %s",
                        command_id,
                        previous_last_updated,
                    )
                return

            await asyncio.sleep(interval)

    def _async_set_condition(self, condition: dict[str, Any]) -> None:
        """Update coordinator data with a freshly fetched condition payload."""
        if isinstance(condition, dict):
            normalize_condition_fuel(condition)
        data = dict(self.data or {})
        data["condition"] = condition
        self.async_set_updated_data(data)

    def _condition_last_updated(self, condition: dict[str, Any] | None = None) -> str | None:
        """Return the condition last-updated marker as a stable string."""
        if condition is None:
            condition = (self.data or {}).get("condition") or {}
        value = condition.get("lastUpdatedAt")
        if value is None:
            value = (condition.get("vehicleStatus") or {}).get("lastUpdatedAt")
        return str(value) if value is not None else None

    def _record_refresh_failure(self, err: Exception) -> None:
        """Track and log failed API refreshes for rate-limit observation."""
        self.refresh_failure_count += 1
        self.last_refresh_failure = str(err)
        _LOGGER.warning(
            "Deepal refresh failed for vehicle %s; failure_count=%s; error=%s",
            self.vehicle_id,
            self.refresh_failure_count,
            err,
        )
