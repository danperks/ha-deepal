"""Tests for improvements ported from BeauGiles/ha-deepal-cloud."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from custom_components.deepal import (
    api as api_mod,
    binary_sensor as binary_sensor_mod,
    device_tracker as tracker_mod,
    diagnostics as diagnostics_mod,
    image as image_mod,
    last_values,
    mqtt_packets,
    sensor as sensor_mod,
    update as update_mod,
)
from custom_components.deepal.const import (
    CONF_CA_TOKEN_KIND,
    CONF_ENABLE_LIVE_MQTT,
    REGIONS,
    region_for_country,
    vehicle_protocol,
    vehicle_reports_location,
    vehicle_uses_mqtt,
    vehicle_uses_sda,
    vehicle_uses_tlv,
)
from custom_components.deepal.coordinator import DeepalDataUpdateCoordinator
from custom_components.deepal.countries import COUNTRIES

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "deepal"


class CountriesAndRegionsTests(unittest.TestCase):
    def test_countries_match_hacs_json(self) -> None:
        hacs = json.loads((ROOT.parents[1] / "hacs.json").read_text())
        self.assertEqual(hacs["country"], sorted(COUNTRIES))
        self.assertEqual(len(COUNTRIES), 79)
        self.assertEqual(hacs["homeassistant"], "2025.1.0")

    def test_clusters_and_country_lookup(self) -> None:
        self.assertEqual(set(REGIONS), {"eu", "apac", "latam", "mideast", "saudi", "cis"})
        self.assertEqual(region_for_country("GB"), REGIONS["eu"])
        self.assertEqual(region_for_country("IL"), REGIONS["eu"])
        self.assertEqual(region_for_country("BE"), REGIONS["eu"])
        self.assertEqual(region_for_country("AU"), REGIONS["apac"])

    def test_protocol_helpers(self) -> None:
        self.assertEqual(vehicle_protocol({"protocolType": "tlv"}), "TLV")
        self.assertTrue(vehicle_uses_tlv({"protocolType": "TLV"}))
        self.assertFalse(vehicle_uses_mqtt({"protocolType": "TLV"}))
        self.assertTrue(vehicle_uses_mqtt({"protocolType": "MQTT"}))
        self.assertTrue(vehicle_uses_sda({"protocolType": "SDA-MQTT"}))
        self.assertFalse(vehicle_reports_location({"protocolType": "SDA-MQTT"}))
        self.assertTrue(vehicle_reports_location({"protocolType": "TLV"}))


class LastValuesTests(unittest.TestCase):
    def test_round_trip_and_skips_negative_seat_and_875(self) -> None:
        condition = {
            "vehicleStatus": {"soc": 78, "totalMileage": 1234.5},
            "hvac": {"insideTemp": 215, "outsideTemp": 140},
            "door": {"trunk": 1},  # live state, must not persist
            "seat": {"rightFront": {"level": -1, "heatStatus": 0}, "leftFront": {"level": 2}},
            "tire": {"leftFront": {"pressure": 240}},
        }
        saved = last_values.readings(condition)
        self.assertEqual(saved["vehicleStatus.soc"], 78)
        self.assertEqual(saved["seat.leftFront.level"], 2)
        self.assertNotIn("seat.rightFront.level", saved)
        self.assertNotIn("door.trunk", saved)

        # Stored 87.5 C S05 sentinel must be scrubbed when filling
        saved["hvac.insideTemp"] = 875
        fresh = {"vehicleStatus": {"soc": 80}, "hvac": {}}
        filled = last_values.fill(fresh, saved)
        self.assertEqual(filled["vehicleStatus"]["soc"], 80)
        self.assertEqual(filled["vehicleStatus"]["totalMileage"], 1234.5)
        self.assertNotIn("insideTemp", filled["hvac"])
        self.assertNotIn("vehicleStatus.soc", saved)
        self.assertNotIn("hvac.insideTemp", saved)


class MqttPacketTests(unittest.TestCase):
    def test_packet_reader_handles_partial_and_malformed_publish(self) -> None:
        raw = mqtt_packets._mqtt_publish_packet("$vdp/a/b/properties/report", {"e": 0, "d": []})
        # Insert a malformed publish frame first (truncated body), then valid
        self.assertIsNone(mqtt_packets._mqtt_try_parse_publish(0x30, b"\x00"))
        parsed = mqtt_packets._mqtt_try_parse_publish(raw[0], raw[2:])
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed[0], "$vdp/a/b/properties/report")
        self.assertEqual(parsed[1], {"e": 0, "d": []})
        self.assertEqual(mqtt_packets._mqtt_model_code({"b": {"mc": "S202"}}), "S202")


class RedactionAndRetryTests(unittest.TestCase):
    def test_retry_after_and_rate_limit_codes(self) -> None:
        self.assertEqual(api_mod.parse_retry_after("120"), 120.0)
        self.assertIsNone(api_mod.parse_retry_after("invalid"))
        now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
        future = (now + timedelta(seconds=90)).strftime("%a, %d %b %Y %H:%M:%S GMT")
        self.assertEqual(api_mod.parse_retry_after(future, now=now), 90.0)
        self.assertIn("CAC_1_1_01_033", api_mod.RATE_LIMIT_CODES)
        self.assertIn("CAC_1_1_01_051", api_mod.RATE_LIMIT_CODES)

    def test_signal_topic_command_and_serial_redaction(self) -> None:
        self.assertNotIn("DEVICE123", api_mod._redact_topic("$vdp/DEVICE123/DEVICE123/properties/report"))
        self.assertEqual(api_mod._redact_command_id("cmd-secret-123456"), "[redacted]")
        redacted = api_mod._redact_signals({"lat": 51.5, "soc": 82, "vin": "LS6A1234"})
        self.assertEqual(redacted["soc"], 82)
        self.assertEqual(redacted["lat"], "[redacted]")
        self.assertEqual(redacted["vin"], "[redacted]")
        no_serial = api_mod._without_serial("/intl-app-car-control/api/serial-no/get", {"data": "ENC_SERIAL", "code": 200})
        self.assertEqual(no_serial["data"], "[redacted]")


class S07TlvAndS05OverlayTests(unittest.TestCase):
    def test_tlv_overlay_preserves_origin_main_dc_polarity(self) -> None:
        # AC plugged & charging
        ac = api_mod._tlv_condition_overlay(
            {
                "acChargeGunConnectionState": 1,
                "dcDhargeGunConnectionState": 0,
                "batteryChargeStatus": 1,
                "obcChrgInpAcI": 16,
                "totalVoltage": 400,
                "totalCurrent": -15.5,
                "chargDeltMins": 45,
            }
        )
        self.assertEqual(ac["charge"]["chargeConStatus"], 3)
        self.assertEqual(ac["charge"]["dcChargeGunConnectStatus"], 1)  # 1 = unplugged on origin/main
        self.assertEqual(ac["charge"]["chargeStatus"], 6)
        self.assertEqual(ac["charge"]["remainChargeTime"], 45)
        self.assertIs(binary_sensor_mod._charge_cable_connected(ac), True)
        self.assertIs(binary_sensor_mod._is_charging(ac), True)
        self.assertIsNone(binary_sensor_mod._dc_charge_gun_connected(ac))

        # DC gun plugged
        dc = api_mod._tlv_condition_overlay(
            {
                "acChargeGunConnectionState": 0,
                "dcDhargeGunConnectionState": 1,
                "batteryChargeStatus": 0,
            }
        )
        self.assertEqual(dc["charge"]["dcChargeGunConnectStatus"], 0)  # 0 = DC plugged on origin/main
        self.assertIs(binary_sensor_mod._dc_charge_gun_connected(dc), True)

    def test_merge_condition_and_drop_parked_current(self) -> None:
        merged = api_mod.merge_condition(
            {"vehicleStatus": {"soc": 50, "drvMileage": 200}, "charge": {"maxSocPercent": 80}},
            {"vehicleStatus": {"soc": 51}},
        )
        self.assertEqual(merged["vehicleStatus"], {"soc": 51, "drvMileage": 200})
        self.assertEqual(merged["charge"], {"maxSocPercent": 80})

        acc = {"powerStatusFeedBack": 0, "totalCurrent": -12.0}
        api_mod.drop_parked_current(acc, {"powerStatusFeedBack": 0, "totalVoltage": 395})
        self.assertNotIn("totalCurrent", acc)

    def test_end_of_ac_charge_clears_stale_battery_current_9aca372(self) -> None:
        coordinator = object.__new__(DeepalDataUpdateCoordinator)
        coordinator._live_overlay = {}
        coordinator._parked_current_cleared = False
        coordinator._rest_current_when_cleared = None
        coordinator._rest_condition = {"charge": {"dcChargeCurrent": -8.2}}

        push = {
            "charge": {"dcChargeCurrent": -8.2},
            "rawMqtt": {
                "batteryChargeStatus": 2,
                "obcChrgInpAcI": 0,
                "powerStatusFeedBack": 0,
                "dcDhargeGunConnectionState": 0,
                "totalCurrent": -8.2,
            },
        }
        cleaned = coordinator._clear_parked_current(push)
        self.assertEqual(cleaned["charge"]["dcChargeCurrent"], 0.0)
        self.assertTrue(coordinator._parked_current_cleared)
        # Held across subsequent REST polls carrying the same stale reading
        held = coordinator._keep_parked_current({"charge": {"dcChargeCurrent": -8.2}})
        self.assertEqual(held["charge"]["dcChargeCurrent"], 0.0)
        # Released once REST reports a new current
        released = coordinator._keep_parked_current({"charge": {"dcChargeCurrent": -5.0}})
        self.assertEqual(released["charge"]["dcChargeCurrent"], -5.0)
        self.assertFalse(coordinator._parked_current_cleared)

    def test_s05_875_scrub_and_clamp_and_warning_registers(self) -> None:
        self.assertIsNone(api_mod._s05_cabin_temp_c(87.5))
        self.assertEqual(api_mod._s05_cabin_temp_c(21.5), 21.5)
        self.assertEqual(api_mod.clamp_ac_temperature(15.0), 18.0)
        self.assertEqual(api_mod.clamp_ac_temperature(35.0), 32.0)
        self.assertEqual(api_mod.clamp_ac_temperature(22.5), 22.5)
        self.assertIsNone(api_mod.door_locked(3))
        self.assertIs(api_mod.door_locked(0), True)
        self.assertIs(api_mod.door_locked(1), False)
        regs = api_mod.s05_warning_registers(
            {
                "vehicleStatus": {
                    "airBagSysStatus": 1,
                    "absAntiLockBrakingSysStatus": 0,
                    "powerSteeringSysStatus": 2,
                }
            }
        )
        self.assertEqual(regs["airBagSysStatus"], 1)
        self.assertIn("absAntiLockBrakingSysStatus", regs)
        self.assertEqual(regs["powerSteeringSysStatus"], 2)


class E07SdaTests(unittest.TestCase):
    def test_sda_mapping_and_unmapped(self) -> None:
        cond = api_mod._sda_condition_from_params(
            {
                "VIUSocDisp": 64,
                "VcuResiMilg": 310,
                "CdcTotMilg": 4567.8,
                "DrvrDoorSts": 2,
                "PassDoorSts": 1,
                "DrvrDoorLockLogicSts": 1,
                "unexpectedSignalX": 99,
            }
        )
        self.assertEqual(cond["vehicleStatus"]["soc"], 64)
        self.assertEqual(cond["door"]["doors"][0], 0)
        self.assertEqual(cond["door"]["doors"][1], 1)
        unmapped = api_mod.sda_unmapped_attributes(cond["rawSda"])
        self.assertEqual(unmapped, {"unexpectedSignalX": 99})


class CaTokenFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_ca_token_fallback_persists_working_kind(self) -> None:
        saved: list[str] = []
        client = api_mod.DeepalClient(
            session=SimpleNamespace(),
            access_token="access-tok",
            cac_token="cac-tok",
            refresh_token="ref-tok",
            user_id="u1",
            device_id="d1",
            country="IL",
            language="en-GB",
            app_version="2.0.0",
            on_ca_token_kind=saved.append,
        )
        tried: list[str] = []

        async def fake_post(path, payload=None, **kwargs):
            tok = kwargs["header_overrides"]["X-Tsp-User-Token"]
            tried.append(tok)
            if tok == "cac-tok":
                return {"ok": True}
            raise api_mod.DeepalSessionInvalidated("APIGW_-1_7_01_004 invalided token")

        with patch.object(client, "_post", side_effect=fake_post):
            result = await client._post_ca("/user-apigw/test", {"a": 1})
        self.assertEqual(result, {"ok": True})
        self.assertEqual(tried, ["access-tok", "cac-tok"])
        self.assertEqual(client.ca_token_kind, "cac")
        self.assertEqual(saved, ["cac"])
        self.assertEqual(CONF_CA_TOKEN_KIND, "ca_token_kind")


class EntitiesAndTrackersTests(unittest.TestCase):
    def test_any_door_open_and_lamp_and_warning_light_rules(self) -> None:
        self.assertIsNone(binary_sensor_mod._any_open([None, None]))
        self.assertIs(binary_sensor_mod._any_open([None, 0]), False)
        self.assertIs(binary_sensor_mod._any_open([None, 1]), True)
        self.assertIsNone(binary_sensor_mod._lamp_on({"lamp": {"highBeam": 3}}, "highBeam"))
        self.assertIs(binary_sensor_mod._lamp_on({"lamp": {"highBeam": 1}}, "highBeam"), True)
        self.assertIs(binary_sensor_mod._lamp_on({"lamp": {"highBeam": 0}}, "highBeam"), False)

        # Warning light gated on POWER_READY and PHEV coolant suppression
        self.assertIs(
            binary_sensor_mod._warning_light(
                {"vehicleStatus": {"powerStatus": 0}, "warningLights": {"warning_abs": True}},
                "warning_abs",
            ),
            False,
        )
        self.assertIs(
            binary_sensor_mod._warning_light(
                {"vehicleStatus": {"powerStatus": 2}, "warningLights": {"warning_abs": True}},
                "warning_abs",
            ),
            True,
        )
        self.assertIsNone(
            binary_sensor_mod._warning_light(
                {"vehicleStatus": {"powerStatus": 2}, "warningLights": {"warning_coolant_temperature": True}},
                "warning_coolant_temperature",
                phev=True,
            )
        )

    def test_new_sensor_helpers(self) -> None:
        cond = {
            "charge": {
                "chargeStatus": 6,
                "chargeConStatus": 3,
                "dcChargeGunConnectStatus": 1,
                "totalVoltage": 400.0,
                "totalCurrent": 16.0,
                "remainChargeTime": 75,
            },
            "tire": {
                "leftFront": {"pressure": 250},
                "rightFront": {"pressure": 240},
                "leftBack": {"pressure": 255},
                "rightBack": {"pressure": 0},
            },
        }
        self.assertEqual(sensor_mod._charging_power_watts(cond), 6400.0)
        self.assertEqual(sensor_mod._battery_power_kw(cond), 6.4)
        self.assertEqual(sensor_mod._charging_type(cond), "ac")
        self.assertEqual(sensor_mod._lowest_tire_pressure(cond), 240.0)
        self.assertEqual(sensor_mod._format_duration_hhmm(75), "1:15")
        anchor = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
        self.assertEqual(sensor_mod._charge_finish_time(cond, now=anchor), datetime(2026, 12, 30, 13, 15, tzinfo=UTC))

    def test_gps_jump_filter_rejects_parked_latitude_slip(self) -> None:
        jumps = tracker_mod._JumpFilter()
        base = (51.5000, -0.1200)
        slip = (51.5000 + 40 / 60, -0.1200)
        self.assertEqual(jumps.update(base, "2026-12-30T10:00:00+00:00", parked=True), base)
        self.assertEqual(jumps.update(slip, "2026-12-30T10:01:00+00:00", parked=True), base)

    def test_update_and_image_helpers(self) -> None:
        entity = object.__new__(update_mod.DeepalFirmwareUpdate)
        self.assertEqual(
            entity.supported_features,
            update_mod.UpdateEntityFeature.RELEASE_NOTES | update_mod.UpdateEntityFeature.PROGRESS,
        )
        self.assertEqual(
            update_mod._pick_release_note(
                [{"lang": "zh-CN", "releaseNote": "cn"}, {"lang": "en-GB", "releaseNote": "uk"}]
            ),
            "uk",
        )
        self.assertEqual(image_mod._sniff_content_type(b"\x89PNG\r\n\x1a\nrest"), "image/png")
        self.assertEqual(image_mod._sniff_content_type(b"\xff\xd8\xffrest"), "image/jpeg")
        self.assertIsNone(image_mod._sniff_content_type(b"<html>not an image</html>"))


class DiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_diagnostics_redacts_secrets_and_coordinates(self) -> None:
        fake_client = SimpleNamespace(ca_token_kind="access", last_mqtt_model_code="S202", api_capture=[])
        fake_coordinator = SimpleNamespace(
            data={
                "vehicle": {"carId": "c1", "vin": "LS6VIN123", "protocolType": "TLV", "imgUrl": "https://img"},
                "condition": {
                    "vehicleStatus": {"soc": 70},
                    "locationGeo": {"lat": 51.5, "lng": -0.12, "gpsTime": "2026-12-30T10:00:00"},
                    "rawMqtt": {"soc": 70, "lat": 51.5, "mysteryKey": 1},
                },
                "ota": {},
                "ota_vota": {},
                "firmware_version": "1.2.3",
            },
            client=fake_client,
            _live_session=SimpleNamespace(healthy=True, last_error=None),
            refresh_failure_count=0,
            last_refresh_failure=None,
        )
        entry = SimpleNamespace(
            data={"access_token": "SECRET", "vin": "LS6VIN123", "country": "GB"},
            options={CONF_ENABLE_LIVE_MQTT: True},
            runtime_data=fake_coordinator,
        )
        fake_integration = SimpleNamespace(version="0.6.0")
        with patch.object(diagnostics_mod, "async_get_integration", return_value=fake_integration):
            diag = await diagnostics_mod.async_get_config_entry_diagnostics(SimpleNamespace(), entry)
        self.assertEqual(diag["integration_version"], "0.6.0")
        self.assertEqual(diag["entry"]["data"]["access_token"], "**REDACTED**")
        self.assertEqual(diag["vehicle"]["vin"], "**REDACTED**")
        self.assertEqual(diag["condition"]["locationGeo"], "**REDACTED**")
        self.assertEqual(diag["raw_signals"]["lat"], "[redacted]")
        self.assertIn("mysteryKey", diag["unmapped_signal_keys"])
        self.assertTrue(diag["protocol"]["uses_tlv"])
        self.assertTrue(diag["live_mqtt"]["healthy"])


if __name__ == "__main__":
    unittest.main()
