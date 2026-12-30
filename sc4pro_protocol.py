"""SC4 Pro (VoiceCaddie) BLE command + shot protocol.

The VoiceCaddie SC4 Pro is a 24 GHz Doppler radar launch monitor that speaks a
proprietary GATT protocol with no public documentation. This module reverse-
engineers that protocol from the third-party client at
https://github.com/hempe/Shinobi.Sc4Pro ("Shinobi.Sc4Pro", a working .NET BLE
client). It is the single source of truth for the wire format; the BLE probe
(lm_probe.py) and the launch-monitor client (voicecaddie_lm.py) both build on
it so the two never drift apart.

GATT layout
-----------
    service   50340001-2065-6964-6461-63676e697773
    TX char   50340002-2065-6964-6461-63676e697773   host -> device (write)
    RX char   50340003-2065-6964-6461-63676e697773   device -> host (notify)

Packet framing
--------------
Every packet is exactly 20 bytes::

    [0x53][cmd][16 content bytes][0x45][checksum]
    checksum = (-sum(bytes 0..18)) & 0xFF

The device acks every command with a notification whose byte[1] equals the
command byte that was sent. Shot sub-packets (cmd 0x73) are routed by the
session instead of the ack table.

Active, not push-only
---------------------
The device does not stream shots on its own. The host must handshake, arm with
ShotReady, pull each shot's sub-packets, and re-arm after every shot::

    handshake   Sync -> DeviceSetting2 -> DeviceSetting1 -> EqSetting
    arm         ShotReady x2
    ball hit    device pushes ONLY seq=1
    pull        ShotDataRequest(index, N) returns sub-packet N+1 (N = 1..5)
    re-arm      ShotReady after each shot

Each shot yields six 20-byte sub-packets sharing one ``index`` (u16 LE at
bytes 2..3), tagged by ``seq`` (1..6) at byte 4, with a 13-byte payload at
bytes 5..17. ``decode_shot`` turns a payload into named fields.

Field units are whatever the device is configured to report (imperial/metric,
set via the DeviceSetting1 Unit flag); sanity-check against the device's own
display before trusting a value. ``decode_shot`` returns raw device units.
"""

from __future__ import annotations

import struct
from enum import IntEnum

# ── GATT identifiers ────────────────────────────────────────────────────────
SERVICE_UUID = "50340001-2065-6964-6461-63676e697773"
TX_UUID = "50340002-2065-6964-6461-63676e697773"   # host -> device (write)
RX_UUID = "50340003-2065-6964-6461-63676e697773"   # device -> host (notify)

# ── Command bytes (byte[1] of every packet) ─────────────────────────────────
CMD_SYNC = 0x74          # set device clock; its ack carries the serial
CMD_SHOT = 0x73          # shot sub-packet (rx) AND ShotDataRequest (tx)
CMD_EQ = 0x76            # equalizer preset; zero content
CMD_DS1 = 0x6F           # device setting 1 (mode / unit / club / carry)
CMD_DS2 = 0x6E           # device setting 2 (language / volume / app index)
CMD_SHOT_READY = 0x77    # arm the device for the next shot

# ── DeviceSetting1 flag bitmask (only flagged fields are acted on) ──────────
DS1_MODE = 1 << 0
DS1_UNIT = 1 << 1
DS1_TEE_HEIGHT = 1 << 2
DS1_DISTANCE_TO_BALL = 1 << 3
DS1_TARGET_DISTANCE = 1 << 4
DS1_CLUB = 1 << 5
DS1_LOFT_ANGLE = 1 << 6
DS1_CARRY_TOTAL = 1 << 7

# ── DeviceSetting2 flag bitmask ─────────────────────────────────────────────
DS2_LANGUAGE = 1 << 0
DS2_VOLUME = 1 << 1
DS2_VERTICAL_OFFSET = 1 << 2
DS2_HORIZONTAL_OFFSET = 1 << 3
DS2_APP_INDEX = 1 << 4
DS2_APP_INDEX_ONOFF = 1 << 5

# DeviceSetting2 appIndex values: 1 = idle/home screen, 2 = game/active.
APP_INDEX_IDLE = 1
APP_INDEX_ACTIVE = 2

# DeviceSetting1 mode values: 0 = normal/practice, 2 = swing-speed.
MODE_NORMAL = 0
MODE_SWING_SPEED = 2


class ClubType(IntEnum):
    """Club byte carried in DeviceSetting1 and in shot seq=1 metadata."""
    W1 = 0    # driver
    W3 = 1
    W4 = 2
    W5 = 3
    W6 = 4
    W7 = 5
    U3 = 6    # hybrid
    U4 = 7
    U5 = 8
    U6 = 9
    U7 = 10
    I3 = 11   # iron
    I4 = 12
    I5 = 13
    I6 = 14
    I7 = 15
    I8 = 16
    I9 = 17
    PW = 18   # wedge
    GW = 19
    SW = 20
    LW = 21
    PT = 22   # putter


# ── Framing helpers ─────────────────────────────────────────────────────────

def checksum(packet: bytes) -> int:
    """Two's-complement checksum over bytes 0..18 (byte 19 is the checksum)."""
    return (-sum(packet[:19])) & 0xFF


def build_packet(cmd: int, content: bytes = b"") -> bytes:
    """Assemble a 20-byte command packet: [0x53][cmd][content][0x45][cs].

    ``content`` is zero-padded / truncated to the 16-byte content field.
    """
    pkt = bytearray(20)
    pkt[0] = 0x53
    pkt[1] = cmd
    n = min(len(content), 16)
    pkt[2:2 + n] = content[:n]
    pkt[18] = 0x45
    pkt[19] = checksum(pkt)
    return bytes(pkt)


# ── Command builders ───────────────────────────────────────────────────────

def sync_packet(year: int, month: int, day: int, hour: int, minute: int, second: int) -> bytes:
    """Sync (0x74): set the device clock. Year is u16 LE at content[0:2]."""
    c = bytearray(16)
    struct.pack_into("<H", c, 0, year)   # -> packet bytes 2..3
    c[2] = month                          # -> packet byte 4
    c[3] = day                            # -> packet byte 5
    c[4] = hour                           # -> packet byte 6
    c[5] = minute                         # -> packet byte 7
    c[6] = second                         # -> packet byte 8
    return build_packet(CMD_SYNC, bytes(c))


def device_setting1(flags: int = 0, mode: int = MODE_NORMAL, club: int = int(ClubType.W1)) -> bytes:
    """DeviceSetting1 (0x6F): setFlag=content[0], mode=content[2], club=content[13]."""
    c = bytearray(16)
    c[0] = flags
    c[2] = mode
    c[13] = club
    return build_packet(CMD_DS1, bytes(c))


def device_setting2(flags: int = 0, volume: int = 0, app_index: int = 0,
                    app_index_onoff: int = 0) -> bytes:
    """DeviceSetting2 (0x6E): setFlag=content[0], volume=content[2],
    appIndex=content[11], appIndexOnOff=content[12]."""
    c = bytearray(16)
    c[0] = flags
    c[2] = volume
    c[11] = app_index
    c[12] = app_index_onoff
    return build_packet(CMD_DS2, bytes(c))


def eq_setting_packet() -> bytes:
    """EqSetting (0x76): zero content."""
    return build_packet(CMD_EQ)


def shot_ready_packet() -> bytes:
    """ShotReady (0x77): arm the device for the next shot; zero content."""
    return build_packet(CMD_SHOT_READY)


def shot_data_request(shot_index: int, seq: int) -> bytes:
    """ShotDataRequest (0x73): app -> device ack that pulls one shot sub-packet.

    Carries the shot ``index`` (u16 LE at bytes 2..3) and the ``seq`` (byte 4);
    the content field is zero. The device responds with the sub-packet for
    ``seq + 1`` (so requests 1..5 fetch sub-packets 2..6).
    """
    pkt = bytearray(20)
    pkt[0] = 0x53
    pkt[1] = CMD_SHOT
    struct.pack_into("<H", pkt, 2, shot_index)
    pkt[4] = seq
    pkt[18] = 0x45
    pkt[19] = checksum(pkt)
    return bytes(pkt)


# ── Parsing / decoding ─────────────────────────────────────────────────────

def parse_shot(data: bytes):
    """Parse a 20-byte shot notification into ``(index, seq, payload)``.

    Returns None if ``data`` is not a well-formed shot packet. ``payload`` is
    the 13-byte body at bytes 5..17; ``seq`` is 1..6.
    """
    if len(data) != 20 or data[0] != 0x53 or data[1] != CMD_SHOT:
        return None
    index = struct.unpack("<H", data[2:4])[0]
    seq = data[4]
    if seq not in (1, 2, 3, 4, 5, 6):
        return None
    return index, seq, data[5:18]


def decode_shot(seq: int, payload: bytes) -> dict:
    """Decode a 13-byte shot sub-packet payload into named fields.

    All multi-byte values are little-endian. Fields suffixed ``_cd`` are raw
    centidegrees (divide by 100 for degrees). Distance/speed units are whatever
    the device is configured to report; see the module docstring.
    """
    p = payload
    if len(p) != 13:
        raise ValueError(f"shot payload must be 13 bytes, got {len(p)}")

    if seq == 1:  # ShotMetadata: timestamp + club + loft
        return {
            "year": p[0] + 2000,
            "month": p[1],
            "day": p[2],
            "hour": p[3],
            "minute": p[4],
            "second": p[5],
            "unknown1": p[6],
            "club": p[7],
            "loft_angle": struct.unpack_from("<f", p, 8)[0],
            "is_metric": p[12] != 0,
        }
    if seq == 2:  # ShotBallSpeed
        return {
            "pressure_hpa": struct.unpack_from("<f", p, 0)[0],
            "temperature_c": struct.unpack_from("<f", p, 4)[0],
            "ball_speed": struct.unpack_from("<f", p, 8)[0],
        }
    if seq == 3:  # ShotClubCarry
        return {
            "club_speed": struct.unpack_from("<f", p, 0)[0],
            "launch_angle": struct.unpack_from("<f", p, 4)[0],
            "carry": struct.unpack_from("<f", p, 8)[0],
        }
    if seq == 4:  # ShotDistanceApex
        return {
            "total_distance": struct.unpack_from("<f", p, 0)[0],
            "apex": struct.unpack_from("<f", p, 4)[0],
            "total_spin": struct.unpack_from("<f", p, 8)[0],
        }
    if seq == 5:  # ShotDirection: launch_direction (neg=left, pos=right), tilt
        return {
            "launch_direction": struct.unpack_from("<f", p, 0)[0],
            "tilt": struct.unpack_from("<f", p, 4)[0],
            "tail": p[8:].hex(),
        }
    if seq == 6:  # ShotSpinDetails
        return {
            "back_spin": struct.unpack_from("<H", p, 0)[0],
            "side_spin": struct.unpack_from("<h", p, 2)[0],
            "spin_axis_cd": struct.unpack_from("<h", p, 4)[0],
            "attack_angle_cd": struct.unpack_from("<h", p, 6)[0],
            "club_path_cd": struct.unpack_from("<h", p, 8)[0],
            "tail": p[10:].hex(),
        }
    raise ValueError(f"unknown shot seq: {seq}")