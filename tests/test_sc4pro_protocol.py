# tests/test_sc4pro_protocol.py
"""Unit tests for the SC4 Pro wire protocol (sc4pro_protocol).

These pin the exact byte layout reverse-engineered from Shinobi.Sc4Pro:
packet framing + checksum, every command builder's field offsets, shot
parsing, and the six sub-packet decoders. Both the BLE probe and the
launch-monitor client build on this module, so a wrong offset here would
silently corrupt every shot -- worth pinning precisely.

Float fields use values that are exactly representable in IEEE-754
single precision (integers and .5 steps) so pack/unpack round-trips are
bit-exact and the assertions stay simple equality checks.
"""
import struct

import pytest

import sc4pro_protocol as sc4


def _shot_packet(index, seq, payload):
    """Build a well-formed 20-byte shot sub-packet for parse/decode tests."""
    pkt = bytearray(20)
    pkt[0] = 0x53
    pkt[1] = sc4.CMD_SHOT
    struct.pack_into("<H", pkt, 2, index)
    pkt[4] = seq
    pkt[5:18] = payload
    pkt[18] = 0x45
    pkt[19] = sc4.checksum(pkt)
    return bytes(pkt)


class TestFraming:
    def test_checksum_is_two_complement_over_first_19_bytes(self):
        pkt = bytearray(20)
        pkt[0] = 0x53
        pkt[18] = 0x45
        expected = (-sum(pkt[:19])) & 0xFF
        assert sc4.checksum(bytes(pkt)) == expected

    def test_build_packet_layout(self):
        pkt = sc4.build_packet(sc4.CMD_SHOT_READY)
        assert len(pkt) == 20
        assert pkt[0] == 0x53
        assert pkt[1] == sc4.CMD_SHOT_READY
        assert pkt[2:18] == b"\x00" * 16   # empty content is zero-padded
        assert pkt[18] == 0x45
        assert pkt[19] == sc4.checksum(pkt)

    def test_build_packet_truncates_long_content(self):
        pkt = sc4.build_packet(sc4.CMD_SYNC, b"\x01" * 20)
        assert pkt[2:18] == b"\x01" * 16   # content capped at 16 bytes


class TestCommandBuilders:
    def test_sync_packet_field_offsets(self):
        pkt = sc4.sync_packet(2026, 12, 30, 14, 5, 9)
        assert pkt[1] == sc4.CMD_SYNC
        assert struct.unpack("<H", pkt[2:4])[0] == 2026  # year u16 LE
        assert (pkt[4], pkt[5], pkt[6], pkt[7], pkt[8]) == (12, 30, 14, 5, 9)

    def test_device_setting1_field_offsets(self):
        # content[0]=flags -> byte 2, content[2]=mode -> byte 4,
        # content[13]=club -> byte 15.
        pkt = sc4.device_setting1(flags=sc4.DS1_CLUB, mode=sc4.MODE_NORMAL,
                                  club=int(sc4.ClubType.W5))
        assert pkt[1] == sc4.CMD_DS1
        assert pkt[2] == sc4.DS1_CLUB            # 0x20
        assert pkt[4] == sc4.MODE_NORMAL         # 0
        assert pkt[15] == int(sc4.ClubType.W5)   # 3

    def test_device_setting2_field_offsets(self):
        # content[0]=flags -> byte 2, content[2]=volume -> byte 4,
        # content[11]=appIndex -> byte 13, content[12]=onoff -> byte 14.
        pkt = sc4.device_setting2(flags=sc4.DS2_APP_INDEX, volume=3,
                                  app_index=sc4.APP_INDEX_ACTIVE,
                                  app_index_onoff=1)
        assert pkt[1] == sc4.CMD_DS2
        assert pkt[2] == sc4.DS2_APP_INDEX       # 0x10
        assert pkt[4] == 3
        assert pkt[13] == sc4.APP_INDEX_ACTIVE   # 2
        assert pkt[14] == 1

    def test_eq_and_shot_ready_are_zero_content(self):
        for pkt, cmd in [(sc4.eq_setting_packet(), sc4.CMD_EQ),
                         (sc4.shot_ready_packet(), sc4.CMD_SHOT_READY)]:
            assert pkt[1] == cmd
            assert pkt[2:18] == b"\x00" * 16

    def test_shot_data_request_carries_index_and_seq(self):
        pkt = sc4.shot_data_request(0x1234, 3)
        assert pkt[1] == sc4.CMD_SHOT
        assert struct.unpack("<H", pkt[2:4])[0] == 0x1234  # index u16 LE
        assert pkt[4] == 3                                 # seq
        assert pkt[18] == 0x45


class TestParseShot:
    def test_valid_shot_round_trips(self):
        payload = bytes(range(13))
        index, seq, out = sc4.parse_shot(_shot_packet(0x0042, 3, payload))
        assert (index, seq, out) == (0x0042, 3, payload)

    def test_non_shot_packet_returns_none(self):
        assert sc4.parse_shot(sc4.shot_ready_packet()) is None
        assert sc4.parse_shot(sc4.sync_packet(2026, 1, 1, 0, 0, 0)) is None

    def test_wrong_length_returns_none(self):
        assert sc4.parse_shot(b"\x53\x73" + b"\x00" * 6) is None  # 8 bytes

    def test_wrong_magic_returns_none(self):
        pkt = bytearray(_shot_packet(1, 1, b"\x00" * 13))
        pkt[0] = 0x54
        assert sc4.parse_shot(bytes(pkt)) is None

    def test_out_of_range_seq_returns_none(self):
        pkt = bytearray(_shot_packet(1, 6, b"\x00" * 13))
        pkt[4] = 7
        assert sc4.parse_shot(bytes(pkt)) is None


class TestDecodeShot:
    def test_seq1_metadata(self):
        p = bytearray(13)
        p[0] = 26          # year 2026 (p[0] + 2000)
        p[1:6] = bytes([12, 30, 14, 5, 9])
        p[6] = 0           # unknown1
        p[7] = int(sc4.ClubType.W5)
        struct.pack_into("<f", p, 8, 45.5)   # loft_angle
        p[12] = 1          # is_metric
        d = sc4.decode_shot(1, bytes(p))
        assert d == {
            "year": 2026, "month": 12, "day": 30, "hour": 14, "minute": 5,
            "second": 9, "unknown1": 0, "club": 3, "loft_angle": 45.5,
            "is_metric": True,
        }

    def test_seq2_ball_speed(self):
        p = bytearray(13)
        struct.pack_into("<f", p, 0, 1013.5)  # pressure_hPa
        struct.pack_into("<f", p, 4, 20.0)    # temperature_c
        struct.pack_into("<f", p, 8, 142.5)   # ball_speed
        d = sc4.decode_shot(2, bytes(p))
        assert d == {
            "pressure_hpa": 1013.5, "temperature_c": 20.0, "ball_speed": 142.5,
        }

    def test_seq3_club_carry(self):
        p = bytearray(13)
        struct.pack_into("<f", p, 0, 100.5)   # club_speed
        struct.pack_into("<f", p, 4, 12.5)    # launch_angle
        struct.pack_into("<f", p, 8, 250.0)   # carry
        d = sc4.decode_shot(3, bytes(p))
        assert d == {
            "club_speed": 100.5, "launch_angle": 12.5, "carry": 250.0,
        }

    def test_seq4_distance_apex_spin(self):
        p = bytearray(13)
        struct.pack_into("<f", p, 0, 240.5)   # total_distance
        struct.pack_into("<f", p, 4, 30.5)    # apex
        struct.pack_into("<f", p, 8, 2500.0)  # total_spin
        d = sc4.decode_shot(4, bytes(p))
        assert d == {
            "total_distance": 240.5, "apex": 30.5, "total_spin": 2500.0,
        }

    def test_seq5_direction(self):
        p = bytearray(13)
        struct.pack_into("<f", p, 0, -3.5)    # launch_direction (neg=left)
        struct.pack_into("<f", p, 4, 1.5)     # tilt
        p[8:13] = b"\xaa\xbb\xcc\xdd\xee"      # tail
        d = sc4.decode_shot(5, bytes(p))
        assert d["launch_direction"] == -3.5
        assert d["tilt"] == 1.5
        assert d["tail"] == "aabbccddee"

    def test_seq6_spin_details(self):
        p = bytearray(13)
        struct.pack_into("<H", p, 0, 2900)     # back_spin u16
        struct.pack_into("<h", p, 2, -150)     # side_spin i16 (neg=draw)
        struct.pack_into("<h", p, 4, 4550)     # spin_axis_cd
        struct.pack_into("<h", p, 6, 1200)     # attack_angle_cd
        struct.pack_into("<h", p, 8, -800)     # club_path_cd
        p[10:13] = b"\x11\x22\x33"             # tail
        d = sc4.decode_shot(6, bytes(p))
        assert d == {
            "back_spin": 2900, "side_spin": -150, "spin_axis_cd": 4550,
            "attack_angle_cd": 1200, "club_path_cd": -800, "tail": "112233",
        }

    def test_short_payload_raises(self):
        with pytest.raises(ValueError):
            sc4.decode_shot(1, b"\x00" * 12)

    def test_unknown_seq_raises(self):
        with pytest.raises(ValueError):
            sc4.decode_shot(7, b"\x00" * 13)