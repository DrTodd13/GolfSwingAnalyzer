# tests/test_lm_probe.py
"""Tests for the SC4 Pro discovery probe's pure helpers.

The probe's I/O (scan/connect/notify) can't be unit-tested without the
hardware, but its three decoding-critical pieces can: the value formatter
(hex + best-effort UTF-8 for shot packets), the device matcher (name
regex + cached-service-UUID fallback), and the JSONL writer's schema and
durability. These are what the offline decoder and the final client will
build on, so they get the coverage.
"""
import json

from lm_probe import (JsonlLog, ScannedDevice, format_value, matches_device,
                      scan_log_fields)


class TestFormatValue:
    def test_ascii_payload_gets_utf8_field(self):
        # Shot packets may carry ASCII fields (club codes, units); the
        # decoder relies on value_utf8 being populated for printable data.
        out = format_value(b"W1")
        assert out["value_hex"] == "5731"
        assert out["value_len"] == 2
        assert out["value_utf8"] == "W1"

    def test_nul_padded_text_is_not_printable(self):
        # Strict policy: any control character (including NUL padding)
        # voids the utf8 field, so the decoder can tell text from binary.
        out = format_value(b"W1\x00")
        assert out["value_hex"] == "573100"
        assert out["value_utf8"] is None

    def test_binary_payload_has_no_utf8(self):
        out = format_value(b"\x0a\xff\xfe")
        assert out["value_hex"] == "0afffe"
        assert out["value_len"] == 3
        assert out["value_utf8"] is None

    def test_bytearray_accepted(self):
        # bleak hands notification data as bytearray; bytes(value) must
        # normalize it without the caller thinking about it.
        out = format_value(bytearray(b"abc"))
        assert out["value_hex"] == "616263"
        assert out["value_utf8"] == "abc"

    def test_empty_value(self):
        out = format_value(b"")
        assert out == {"value_hex": "", "value_len": 0, "value_utf8": ""}


class TestMatchesDevice:
    def test_sc4pro_name_matches(self):
        # The Windows cache shows the unit advertising as "SC4PRO 2486".
        assert matches_device("SC4PRO 2486")

    def test_swing_caddie_variants_match(self):
        for name in ("Swing Caddie SC4", "voicecaddie sc4", "SC4"):
            assert matches_device(name), name

    def test_unrelated_device_rejected(self):
        assert not matches_device("AirPods Pro")
        assert not matches_device("Garmin R10")

    def test_no_name_no_match(self):
        assert not matches_device(None)
        assert not matches_device("")

    def test_service_uuid_hint_matches_without_name(self):
        # Case-insensitive: advertisements may report the UUID either way.
        assert matches_device(None, ["50340001-2065-6964-6461-63676E697773"])
        assert matches_device(None, ["50340001-2065-6964-6461-63676e697773"])

    def test_other_service_uuid_rejected(self):
        assert not matches_device(None, [
            "00001800-0000-1000-8000-00805f9b34fb"])


class TestScanLogFields:
    def test_manufacturer_data_becomes_hex_keyed_by_company(self):
        dev = ScannedDevice(address="AA:BB", name="SC4PRO", rssi=-40,
                            service_uuids=["abc"],
                            manufacturer_data={76: b"\x01\x02"},
                            tx_power=4)
        out = scan_log_fields(dev)
        assert out == {
            "address": "AA:BB",
            "name": "SC4PRO",
            "rssi": -40,
            "service_uuids": ["abc"],
            "manufacturer_data": {"76": "0102"},
            "tx_power": 4,
        }


class TestJsonlLog:
    def test_records_are_json_with_ts_and_type(self, tmp_path):
        path = tmp_path / "log.jsonl"
        log = JsonlLog(path)
        log.write("notify", uuid="X", value_hex="0a")
        log.write("marker", text="hit")
        log.close()
        records = [json.loads(line) for line in path.read_text().splitlines()]
        assert [r["type"] for r in records] == ["notify", "marker"]
        assert all("ts" in r for r in records)
        assert records[0]["value_hex"] == "0a"
        assert log.counts == {"notify": 1, "marker": 1}

    def test_appends_to_existing_file(self, tmp_path):
        path = tmp_path / "log.jsonl"
        log = JsonlLog(path)
        log.write("marker", text="a")
        log.close()
        log2 = JsonlLog(path)
        log2.write("marker", text="b")
        log2.close()
        assert len(path.read_text().splitlines()) == 2