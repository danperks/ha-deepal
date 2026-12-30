# Changelog

## 0.6.0

Brings in community improvements from [BeauGiles/ha-deepal-cloud](https://github.com/BeauGiles/ha-deepal-cloud) while keeping the existing `deepal` domain, entity IDs, unique IDs, authentication flow, and UK S07 defaults unchanged.

### Added

- **Opt-in live MQTT updates for S07 (`TLV`)**: Listen-only MQTT session that overlays live pushes onto the REST baseline (no `properties/get/req` sent). Remains off by default under **Live MQTT updates (S05/S07)** (`enable_live_mqtt`), with optional **Long live MQTT session** (`long_live_session`, 30 min rollover instead of 4 min).
- **S07 live overlay smoothing & persistence**: Non-timer-resetting live state updates, unplug and charge-start settle windows, parked battery current clearing (including the end-of-AC-charge fix from `9aca372`), odometer/tyre precision holds, seat `-1` and frameless-window dip holds, configurable parked polling interval (`parked_refresh_minutes`), persisted `last_values`/unplug state, `RestoreEntity` odometer, and `deepal_car_event` bus events.
- **E07 (`SDA-MQTT`) read-only support**: Telemetry mapping, timestamp-based caching, unmapped signal diagnostics, and skipping of unsupported remote command entities (keeping only the Refresh button).
- **Additive data-gated sensors & binary sensors**: Charging power, battery power, battery voltage, cabin fan level, charging type, lowest tyre pressure, remaining charge time (HH:MM), estimated charge finish time, OTA status, trip mileage, mileage yesterday, insulation resistance, sunroof position, disabled-by-default `mqtt_data`/`sda_data` raw signal sensors, `any_window_open`, `hood`, fog lamps, `air_recirculation`, `charge_flap`, `key_battery_low`, configurable `tire_low_pressure` (`low_tyre_pressure_kpa`, default 230 kPa), `awake`, and 11 S05 warning light binary sensors (coolant warning suppressed on PHEV).
- **Read-only firmware update entity (`update.py`)**: Sourced from the 2.0 `vota` OTA backend with release notes and progress (`RELEASE_NOTES | PROGRESS`, no remote install action).
- **Vehicle image entity (`image.py`)**: Downloads the Changan CDN vehicle image with magic-byte content-type sniffing, background refresh, last-good cache, and bundled `icon.png` fallback.
- **Diagnostics download (`diagnostics.py`)**: Redacted config entry, protocol detection, telemetry, unmapped signal keys, live MQTT health, OTA metadata, and optional API capture. Location coordinates, VIN, tokens, and identifiers are redacted.
- **Expanded region table (`countries.py`)**: 79 countries across 6 regional clusters (`eu`, `apac`, `latam`, `mideast`, `saudi`, `cis`), synced with `hacs.json`.
- **Icons (`icons.json`)**: Default Material Design icons mapped to entity keys.
- **GPS jump filter (`device_tracker.py`)**: Rejects implausible jumps and ~40-arc-minute latitude slips while parked; skips tracker creation on E07 (`SDA-MQTT`) vehicles that do not report location.
- **Device metadata (`entity.py`)**: Populates `sw_version` and `serial_number` (VIN) on `DeviceInfo`.
- **API resilience & auth fallback**: HTTP 429 `Retry-After` and gateway rate-limit backoff (`CAC_1_1_01_033`, `CAC_1_1_01_051`), non-JSON response guards, single-flight session refresh preserving `cac_token`, `DeepalSessionInvalidated`, hourly vehicle-list cache, 6h/10m OTA cache, serialized command queue with transient retry and success grace, 3-candidate CA token fallback (`access` -> `cac` -> `full` with persisted `ca_token_kind`), and alternate MQTT bootstrap routes.
- **S05 fixes**: Scrubs `87.5 °C` (`875`) no-cabin-temp sentinel, requests `fuel: "1"` on REST fallback, polls S05 warning registers when live and `POWER_READY`, and clamps AC target temperatures to 18–32 °C.

### Fixed

- `any_door_open` now ignores `None` door slots instead of reporting open.
- Lamp sensors and door-lock binary sensors now treat sentinel `3` ("unknown") as `unknown` instead of `on`/`unlocked`.
- Added settle windows for tyre/warning lights (60 s) and `position_lamp_on` (10 s) to suppress transient wakes.
- Marked `DeepalRawConditionSensor` with `_unrecorded_attributes = frozenset({MATCH_ALL})` to avoid bloating the Home Assistant recorder database.
- Fixed `api.py` `_post` and `live_mqtt.py` `_fetch_material` compatibility with lightweight test doubles.

### Excluded from upstream fork

- Integration domain/name rename (`deepal_cloud`) and fork-specific branding/links.
- Third-party reverse geocoding (`parked_address.py` / OpenStreetMap Nominatim).
- RHD/LHD front door, window, and seat-role swap (existing `origin/main` mapping preserved).
- Removed or replaced entities (`cover.py` replacement, `defrost_control` removal), password login flow, and standalone `probes.py`.
