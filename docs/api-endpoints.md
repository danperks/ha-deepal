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

---

## Front defrost (implemented)

| Field | Value |
| --- | --- |
| Path | `/intl-app-gw/intl-app-car-control/api/control/defrost` |
| Mazda twin | `/cma-app-car-control/api/control/defrost` |
| Method | `POST` |
| Payload | `{"command": "defrost", "enabled": true\|false}` plus signed `vehicleId` / `seriralNo` / optional `rcToken` / `sign` |
| Response | `{ "commandId": "<id>" }` under `data` (envelope `success`/`code`/`msg`) |
| Sources | Sunek0/ha-deepal-alternative (`INTL_CONTROL_DEFROST`, `control_defrost`); fano0001/home-assistant-mazda-6e (`async_set_defrost`); ghostsailorgit/mazda6e_homeassistant (`set_defrost`) |
| Confidence | **High** for path and payload shape (recovered in multiple forks; Mazda uses the same body). **Medium** for S07 live effect: Deepal alternative marked it “recovered; the car did not act on it” on their probe car. |
| This integration | `DeepalClient.control_defrost` + `switch.defrost_control` (optimistic `is_done` on `hvac.defrostStatus`, then poll/refresh). REST for MQTT vehicles too (same pattern as flash/horn). |

Telemetry already exposes `hvac.defrostStatus` (S07 REST) / `frontDefrostStatus` (S05 MQTT → normalized `defrostStatus`).

---

## Cabin climate schedule / programmed AC (documented only)

MyChangan app V2.0 (iOS, mid-Dec 2026) and car update 2.6.0 advertise remote
air-conditioning scheduling. No clear, live-validated “air condition plan”
CRUD API was found for the international Deepal gateway. Closest leads:

### Condition criteria: `airConditionPlan`

| Field | Value |
| --- | --- |
| Path | Deepal: `/intl-app-gw/intl-app-car-condition/api/vehicle/condition` |
| | Mazda EU: `/cma-app-car-condition/api/vehicle/condition/v2` |
| Method | `POST` |
| Payload | Body includes typo’d `vechileCriteria` map. Mazda integrations explicitly set `"airConditionPlan": "0"` (and `"departurePlan": "0"`) so those sections are **not** returned. Setting `"1"` should request the section. |
| Response | Unknown when enabled. Expected to add an AC-plan block under condition `data` (shape not captured). |
| Sources | fano0001/home-assistant-mazda-6e `STATUS` criteria; ghostsailorgit/mazda6e_homeassistant `STATUS_CRITERIA` |
| Confidence | **High** that the flag exists. **Low** for response schema and whether S07 2.6.0 fills it. |
| This integration | Still requests only seat/door/hvac/charge/lamp/window/tire/vehicleStatus. **Not implemented.** |

### Departure / travel plans (possible preconditioning schedule)

Recovered from MyChangan 1.12.0-era DEX constants in Sunek0/ha-deepal-alternative.
These look like weekday departure schedules (`COMMAND_TRAVELPLAN_*`), which may
overlap cabin preconditioning, but that link is **not confirmed** against app
V2.0 “programmed cabin heating/cooling”.

| Path | Command | Payload (app fields) | Confidence |
| --- | --- | --- | --- |
| `/intl-app-gw/intl-app-car-control/api/departure-plans/add-plan` | `COMMAND_TRAVELPLAN_ADD` | `isValid`, `planType`, `startTime`, `type`, `weeks` | Medium (recovered, not live-validated) |
| `.../departure-plans/modify-plan` | `COMMAND_TRAVELPLAN_MODIFY_PLAN` | `planId`, `isValid`, `planType`, `startTime`, `type`, `weeks` | Medium |
| `.../departure-plans/delete` | `COMMAND_TRAVELPLAN_DELETE` | `planId` | Medium |
| `.../departure-plans/validity` | `COMMAND_TRAVELPLAN_MODIFY_VALIDITY` | `planId`, `enabled` | Medium |
| `.../departure-plans/enabled` | `COMMAND_TRAVELPLAN_STARTSTOPPINGPLANNOW` | `planId`, `enabled` | Medium |

No `departure-plans/query/list` (or similar) was found. Plans may only appear when
`departurePlan: "1"` is set on the condition request. **Not implemented** here.

### Climate run time

Already used by this integration on S07 REST AC:

- Path: `/intl-app-gw/intl-app-car-control/api/control/air-conditioner`
- Payload includes `runTime` (minutes; default **30** on S07 REST, **15** on S05 MQTT / Mazda).
- Confidence: **High** (live in this integration).

No separate “set default climate run time” endpoint was found.

---

## Battery preheating plans (Mazda / CMA; documented only)

Mazda 6e / CX-6e apps on the same Changan cloud family expose heating-plan APIs.
International Deepal (`intl-app-car-control`) listings in the Deepal alternative
**do not** include these paths; treat Deepal availability as unconfirmed.

| Path (Mazda) | Method | Payload | Notes | Confidence |
| --- | --- | --- | --- | --- |
| `/cma-app-car-control/api/heating-plans/query/list` | POST | `{"vehicleId": "<id>"}` | Returns plan list; battery preheat is `planType == 0` | High (Mazda, live on CX-6e in ghostsailor notes) |
| `.../heating-plans/add-plan` | POST signed | `command=COMMAND_HEATING_PLANS_ADD`, `endData` (`YYYYmmddHHMMSS`), `planType` | serial type `5` | High |
| `.../heating-plans/update-plan` | POST signed | `command=COMMAND_HEATING_PLANS_UPDATE`, `endData`, `planId`, `planType` | serial type `5` | High |
| `.../heating-plans/plan-availability` | POST signed | `command=COMMAND_HEATING_PLANS_AVAILABILITY`, `enabled`, `planId` | Disable with `enabled: false` | High |
| `.../heating-plans/remove` (or delete) | — | Mentioned in research briefs | Not present in the Mazda clients inspected; confirm before use | Low |

Likely Deepal twin (unverified): replace `cma-app-car-control` with
`intl-app-gw/intl-app-car-control`. **Not implemented.**

---

## Extra charge-plan endpoints (documented only)

This integration already uses `.../charge/modify-plan` and reads
`charge.chargePlanList` from condition. Additional recovered endpoints:

| Path | Command | Payload | Confidence |
| --- | --- | --- | --- |
| `/intl-app-gw/intl-app-car-control/api/charge/add-plan` | `add_charge_plan` | `startTime`, `endTime` (omit for “charge to full”), `endSwitch`, `planType`, `timeFormat`, `timeZone` | Medium–High (S05 PHEV full-charge add verified in Deepal alternative) |
| `.../charge/delete-plan` | `delete_charge_plan` | `planId` | Medium |
| `.../charge/validity` | `COMMAND_VALID_CHARGE_PLAN` | `planId`, `enabled` | Medium |

Serial type `2`. **Not implemented** beyond existing modify-plan schedule switch.

---

## Other recovered control endpoints (documented only)

| Path | Command / notes | Confidence |
| --- | --- | --- |
| `/intl-app-gw/intl-app-car-control/api/control/fota-plan` | `COMMAND_APPOINT_UPGRADE`, `appointment`, `timestamp` | Medium (recovered) |
| `/intl-app-gw/intl-app-user/api/vehicle/function-config` | `{"vehicleId"}` → `confList` of capability codes (e.g. `#frontDefrost`) | High |
| `/intl-app-gw/intl-app-user/api/car/get-vehicle-model` | Per-vehicle model pack | Medium |
| CA `/user-apigw/vot-connect-conf-center/api/device/appGetCarConfFunc` | Function tree; Asia Mazda maps `#frontDefrost` → `ACFrontDefrosterSW` | High for Mazda Asia |

### Mirror / rear-screen heating

No dedicated REST paths named for mirror heat or rear-window heat were found in
the Deepal alternative endpoint list or the Mazda clients inspected. If the car
exposes them, they may be MQTT-only service codes inside the function tree.
Confidence: **Low** (absence of evidence).

---

## MyChangan Android APK note

Public APK mirrors (APKPure / APKCombo) still served **1.12.0** for
`com.changan.auto.deepal.euro` when this research was done. That build is
heavily packed (`assets/alauncher.dat` / IJM); the stub `classes.dex` does not
contain Retrofit path strings in cleartext. App Store **V2.0.0** was available
for iOS; an Android V2.0 APK was not found on those mirrors.

Endpoint recovery therefore relies on:

- Sunek0/ha-deepal-alternative (DEX-era constants + live probes)
- Mazda 6e integrations (same Changan cloud family, `cma-app-*` prefix)
- This repo’s existing captured S07 REST commands

---

## What needs live testing on the car

1. **Front defrost switch** on an S07 with remote commands enabled: on/off should
   change `hvac.defrostStatus` and the physical windscreen defrost. Confirm
   `control-result` codes and whether PIN/`rcToken` is ever required.
2. **Condition criteria**: temporarily set `airConditionPlan` and `departurePlan`
   to `"1"` in the condition body; capture the response shape after creating a
   schedule in MyChangan V2.0 / car 2.6.0.
3. **Departure-plan commands**: if a travel/AC schedule appears in the app,
   mitm or log whether the app hits `departure-plans/*` or a new path not listed
   above.
4. **Heating-plans**: call `.../heating-plans/query/list` on the intl gateway; see
   if S07 returns plans or a not-found / unsupported code.
5. **S05 MQTT defrost**: REST defrost may be a no-op; check function-config for
   `ACFrontDefrosterSW` / `#frontDefrost` and capture the VDP command if the app
   uses MQTT.
6. **Mirror / rear heat**: exercise those controls in the official app with API
   logging and record any new paths.
