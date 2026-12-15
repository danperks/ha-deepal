# Changan / Deepal / Mazda cloud API endpoints

Research notes for endpoints that this integration does not yet call, or that
were verified while adding front defrost control. Paths below are relative to
the regional app gateway unless a full host is shown.

**Do not commit APKs, decompiled sources, or third-party binaries into this
repo.** Secrets/tokens recovered from apps are omitted; only signing mechanics
are described.

## Signing (all signed control commands)

International Deepal (`intl-app-gw`) and Mazda CMA (`cma-app-*`) remote commands
share the same pattern:

1. Optional PIN exchange: `POST .../security-code/get-status`, then
   `POST .../security-code/check-code` with RSA-encrypted `safeCode` → `rcToken`
   (doors / windows / trunk).
2. `POST .../serial-no/get` with `{"type": "<family>"}` → encrypted one-time
   serial; decrypt with the login private key into misspelled `seriralNo`.
3. Build the command body (`vehicleId`, command fields, `seriralNo`, and
   `rcToken` when required).
4. Sign: alphabetical `key=value` pairs joined by `&`, RSA PKCS#1 v1.5 + SHA-256,
   base64 MIME. Typical omit set for Deepal comfort commands:
   `command` and `rcToken` (empty `rcToken` is rejected).
5. Response `data.commandId`; poll `POST .../control/control-result` with
   `vehicleId` + `commandId` until `resultCode` leaves pending (`-100`).

Serial families observed: `"1"` comfort/locks, `"2"` charge plans/limit,
`"5"` battery heating plans (Mazda).

Some read endpoints accept `vehicleId` alone; others need `carId` as well (or
instead). Live AU S07 probes: five paths failed with `vehicleId` alone until
`carId` was also sent (`condition` v2 then worked; `charge/plans`,
`car/detail`, `car/get-vehicle-model`, and `car/setting` still failed).

---

## Front defrost (implemented, capability-gated)

| Field | Value |
| --- | --- |
| Path | `/intl-app-gw/intl-app-car-control/api/control/defrost` |
| Mazda twin | `/cma-app-car-control/api/control/defrost` |
| Method | `POST` |
| Payload | `{"command": "defrost", "enabled": true\|false}` plus signed `vehicleId` / `seriralNo` / optional `rcToken` / `sign` |
| Response | `{ "commandId": "<id>" }` under `data` (envelope `success`/`code`/`msg`) |
| Sources | Sunek0/ha-deepal-alternative; Mazda 6e clients; BeauGiles/ha-deepal-cloud live AU S07 probes |
| Confidence | **High** for path and payload shape. **Live AU S07:** cloud returns `HW_1_1_01_001` when the car’s `function-config` `confList` has **no** defrost entry (that car also has no defrost control in the official app). Physical defrost effect still unconfirmed on a car that *does* advertise the feature. |
| This integration | `DeepalClient.control_defrost` + `switch.defrost_control`. REST only. Created only when `get_function_config` returns a `confList` code containing `"defrost"` (case-insensitive; names vary, e.g. `FrontDefrostSW`, `#frontDefrost`). |

Telemetry already exposes `hvac.defrostStatus` (S07 REST) / `frontDefrostStatus` (S05 MQTT → normalized). Condition v2 on AU S07 also reports `frontDefrostStatus` / `frontDefrosterSwitch` and `AC_RearDefrosterSwitch` (rear heat; no control path confirmed).

### Feature list used for gating

| Field | Value |
| --- | --- |
| Path | `/intl-app-gw/intl-app-user/api/vehicle/function-config` |
| Method | `POST` |
| Payload | `{"vehicleId": "<id>"}` (sufficient on AU S07) |
| Response | `confList`: string feature codes |
| `.../function-config/v2` | **404** on AU S07 |
| Confidence | **High** (live AU S07) |
| This integration | `DeepalClient.get_function_config` |

---

## Cabin climate schedule / programmed AC (documented only)

MyChangan app V2.0 and car update 2.6.0 advertise remote air-conditioning
scheduling. No CRUD write path for a dedicated “air condition plan” has been
live-confirmed on intl Deepal. Closest leads:

### Condition criteria: `airConditionPlan`

| Field | Value |
| --- | --- |
| Path | Deepal: `/intl-app-gw/intl-app-car-condition/api/vehicle/condition` |
| | Mazda EU: `/cma-app-car-condition/api/vehicle/condition/v2` |
| Method | `POST` |
| Payload | Typo’d `vechileCriteria` map. Mazda clients set `"airConditionPlan": "0"` (and `"departurePlan": "0"`). Setting `"1"` should request the section. |
| Response | Unknown when enabled. |
| Confidence | **High** flag exists / **Low** schema on S07 2.6.0 |
| This integration | Still omits those criteria. **Not implemented.** |

### Departure / travel plans (likely cabin pre-conditioning schedule)

| Path | Notes | Live AU S07 | Confidence |
| --- | --- | --- | --- |
| `.../departure-plans/plan-list` | List; body `{"vehicleId"}` | ✅ empty when no plan set | **High** (read works) |
| `.../v2/departure-plans/plan-list` | App 2.0 variant | ⚠️ `COMMON_1_1_01_005` | Medium path / unused on that car |
| `.../departure-plans/add-plan` | `COMMAND_TRAVELPLAN_ADD`: `isValid`, `planType`, `startTime`, `type`, `weeks` | not write-tested | Medium (recovered) |
| `.../departure-plans/modify-plan` | `COMMAND_TRAVELPLAN_MODIFY_PLAN` + `planId` | not write-tested | Medium |
| `.../departure-plans/delete` | `COMMAND_TRAVELPLAN_DELETE` | not write-tested | Medium |
| `.../departure-plans/validity` | `COMMAND_TRAVELPLAN_MODIFY_VALIDITY` | not write-tested | Medium |
| `.../departure-plans/enabled` | `COMMAND_TRAVELPLAN_STARTSTOPPINGPLANNOW` | not write-tested | Medium |

Sources: Sunek0/ha-deepal-alternative (write constants); BeauGiles/ha-deepal-cloud (live `plan-list`). **Not implemented** as HA entities/services here.

Condition v2 also names reservation telemetry that may relate once a plan exists:
`acReservationStatus`, `reservePlan`, `orderStartTime` / `orderEndTime`,
`reservationBatteryHeatingStatus` (all unpopulated on the AU S07 snapshot with no
plan set).

### Climate run time

Already used by this integration on S07 REST AC:

- Path: `/intl-app-gw/intl-app-car-control/api/control/air-conditioner`
- Payload includes `runTime` (minutes; default **30** on S07 REST, **15** on S05 MQTT / Mazda).
- Confidence: **High**.

---

## Condition v2 (documented only)

| Field | Value |
| --- | --- |
| Path | `/intl-app-gw/intl-app-car-condition/api/vehicle/condition/v2` (app/`getCarConditionByCarId` family) |
| Method | `POST` |
| Payload | Needs `carId` as well as `vehicleId` on AU S07 (vehicleId alone failed) |
| Response | Hundreds of attributes across service blocks (`car_condition`, `AC_Service`, `THU_Service`, `BDC_Service`, `BMS_Service`, …); encodings match **live MQTT**, not classic REST poll |
| Live AU S07 | ✅ |
| Confidence | **High** for read usefulness; mapping still needs known-state captures |
| This integration | Still uses classic `condition` (v1). **Not implemented.** |

Placeholder / sentinel values observed on AU S07 (do not treat as real readings):

| Field | Sentinel | Notes |
| --- | --- | --- |
| `environmentalTemp` | constant `155` | Not usable outside temperature |
| `chargDeltMins` | `8191` | Same “no estimate” marker as REST |
| `airConditioningSetTime` | `31` | Looks like a placeholder |
| Door locks | `3` | “No reading” in MQTT-style encoding |

Climate / schedule–related field names seen in the inventory (decode unconfirmed):

- `frontDefrostStatus`, `frontDefrosterSwitch`, `AC_RearDefrosterSwitch`
- `airConditioningSetTemperature`, `airConditioningSetTime`, `airConditioningHairDirection`, `airConditioningHairRatings`
- `acReservationStatus` (空调预约状态), `reservePlan` (是否有预约计划), `chargeReservationStatus`, `constantTempCabinStatus`

Full name inventory: [s07-condition-v2-fields.md](https://github.com/BeauGiles/ha-deepal-cloud/blob/main/docs/s07-condition-v2-fields.md).  
Why values decode like MQTT: [mqtt-app-findings.md](https://github.com/BeauGiles/ha-deepal-cloud/blob/main/docs/mqtt-app-findings.md).

---

## Battery preheating plans (Mazda / CMA; documented only)

| Path (Mazda) | Method | Payload | Notes | Confidence |
| --- | --- | --- | --- | --- |
| `/cma-app-car-control/api/heating-plans/query/list` | POST | `{"vehicleId"}` | `planType == 0` = battery preheat | High (Mazda) |
| `.../heating-plans/add-plan` | POST signed | `COMMAND_HEATING_PLANS_ADD`, `endData`, `planType` | serial `5` | High |
| `.../heating-plans/update-plan` | POST signed | `COMMAND_HEATING_PLANS_UPDATE`, … | serial `5` | High |
| `.../heating-plans/plan-availability` | POST signed | `COMMAND_HEATING_PLANS_AVAILABILITY`, `enabled`, `planId` | | High |

Intl Deepal twin under `intl-app-car-control` is **unverified**. **Not implemented.**

---

## Extra charge-plan endpoints (documented only)

| Path | Live AU S07 | Notes | Confidence |
| --- | --- | --- | --- |
| `.../charge/modify-plan` | used by this integration | | High |
| `.../charge/add-plan` | — | recovered; S05 PHEV full-charge add verified elsewhere | Medium–High |
| `.../charge/delete-plan` | — | recovered | Medium |
| `.../charge/validity` | — | recovered | Medium |
| `.../charge/plans` | ⚠️ `COMMON_1_1_01_001` | list probe | Medium path / rejected on that car |

---

## Other live AU S07 probes (BeauGiles/ha-deepal-cloud)

| Path / probe | Result | Confidence |
| --- | --- | --- |
| `ota/check-latest-version` | ✅ installed version | High |
| OTA vota firmware (by VIN) | ✅ | High |
| `shares/vehicle-permissions` | ✅ empty when unshared | High |
| `car/detail`, `car/get-vehicle-model`, `car/setting` | ⚠️ `COMMON_1_1_01_005` | High (fail) |
| `user/personalization/app-func-config` | ⚠️ `COMMON_1_1_01_005` | Medium |
| cloud `profile_v4` | ✅ field names (sometimes busy) | Medium |
| Mirror heat REST | none found | Low |
| Rear defrost control | telemetry `AC_RearDefrosterSwitch` only | Low |

Full probe tables: [BeauGiles diagnostics.md](https://github.com/BeauGiles/ha-deepal-cloud/blob/main/docs/diagnostics.md).

---

## MyChangan Android APK note

Public APK mirrors still served **1.12.0** for `com.changan.auto.deepal.euro`
during the original research; that build is heavily packed and does not expose
Retrofit paths in cleartext. App Store **V2.0.0** was available for iOS.
BeauGiles’ fork also probes endpoints recovered from the overseas 2.0 app build.

---

## What needs live testing on the car

1. **Front defrost** on a vehicle whose `confList` contains a defrost code:
   toggle the switch, confirm `hvac.defrostStatus` / physical effect, and
   `control-result` codes. Cars without the feature should never get the entity.
2. Create a cabin schedule in MyChangan V2.0 / car 2.6.0, then read
   `departure-plans/plan-list` and retry condition with `airConditionPlan` /
   `departurePlan` = `"1"`. Check whether condition v2 then populates
   `acReservationStatus` / `reservePlan` / `orderStartTime` / `orderEndTime`.
3. Capture whether schedule writes use `departure-plans/*` or a newer path.
4. Try intl `heating-plans/query/list` on S07 (and watch
   `reservationBatteryHeatingStatus` in condition v2).
5. Capture mirror / rear-heat app traffic if those controls exist in the UI.
6. Map condition v2 climate fields (`AC_RearDefrosterSwitch`, air direction/level)
   after known-state captures; keep the sentinel table above in mind.
