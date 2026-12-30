#!/usr/bin/env python3
"""
BLE discovery probe for the VoiceCaddie SC4 Pro launch monitor.

The SC4 Pro pushes shot data over a proprietary GATT service that has no
public documentation, so this tool captures *everything* the device says
while you hit balls, and writes it to a JSONL log for offline decoding.

Workflow (garage):
  1. Make sure the monitor is NOT connected to your phone / the Voice Caddie
     S app (turn phone Bluetooth off or close the app) -- the unit only
     allows one central connection at a time.
  2. On the Windows laptop:
         venv\\Scripts\\python lm_probe.py
     (first time only: venv\\Scripts\\pip install -r requirements.txt)
  3. If Windows shows a pairing dialog, accept it. The PIN may be shown on
     the monitor's screen (the manual lists 972354 as the default).
  4. Hit a few balls. Each shot should produce a notification or a changed
     characteristic value; both are logged with timestamps.
  5. Press Enter right after each hit to drop a timestamped "marker".
     Comparing marker time against the shot packet's time measures the
     monitor's report latency -- that latency sets how big the analyzer's
     pre-swing buffer must be to still contain the swing.
  6. Ctrl-C to stop. Send the lm_probe_*.jsonl file back for decoding.

Why both subscribe AND poll: some launch monitors push events via GATT
notifications, others only expose current state that must be polled. The
SC4 Pro turned out to speak an *active* proprietary protocol (fully
reverse-engineered in sc4pro_protocol.py), so by default this probe runs
that protocol: it performs the handshake + ShotReady arming, routes the
device's command acks + shot sub-packets, and pulls sub-packets 2..6 after
each ball hit. Pass --passive to skip all that and just capture raw
notifications/reads instead.

Log record types (JSON, one per line, fields as described):
  session_start    platform, python, args
  scan_result      address, name, rssi, metadata   (one per discovered device)
  connected        address, name, mtu
  connect_failed   address, error
  service          uuid, description
  characteristic   uuid, service_uuid, properties, description, handle
  descriptor       char_uuid, uuid, value_hex or read_failed
  read             uuid, source(initial|poll), value_hex, value_len, value_utf8
  notify           uuid, service_uuid, value_hex, value_len, value_utf8
  marker           text                      (Enter pressed in the console)
  disconnected     reason
  reconnecting     attempt
  error            where, message
  done             notifications, markers, disconnects
"""

import argparse
import asyncio
import contextlib
import json
import platform
import re
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import sc4pro_protocol as sc4

try:
    from bleak import BleakClient, BleakScanner
    from bleak.exc import BleakError
except ImportError:  # pragma: no cover - exercised via __main__ guard
    BleakClient = BleakScanner = None
    BleakError = Exception


# Device-name filter. The unit advertises as "SC4PRO <suffix>" (Windows
# cache shows "SC4PRO 2486"); the regex also catches generic Swing Caddie /
# Voice Caddie names in case firmware varies.
NAME_RE = re.compile(r"sc4|swing ?caddie|voice ?caddie", re.IGNORECASE)

# Fallback match on the custom service UUID seen in the Windows Bluetooth
# cache for a connected SC4 Pro (its 128-bit UUID encodes "swingingcaddie").
# Used only when the device advertises no name. Lowercase: UUID comparison
# is done case-insensitively against str(uuid).lower().
HINT_SERVICE_UUIDS = {
    "50340001-2065-6964-6461-63676e697773",
}


@dataclass
class ScannedDevice:
    """One discovered peripheral, normalized across bleak backends.

    bleak 3.x moved rssi and advertisement payloads off BLEDevice onto
    AdvertisementData, so the probe flattens both into this record instead
    of touching backend-specific attributes anywhere else."""

    address: str
    name: str | None
    rssi: int | None
    service_uuids: list
    manufacturer_data: dict  # company id -> bytes
    tx_power: int | None


class JsonlLog:
    """Append-only JSONL writer, flushed per record, safe for the marker
    thread (which logs from a different thread than the asyncio loop)."""

    def __init__(self, path):
        self.path = Path(path)
        self.f = open(self.path, "a", encoding="utf-8")
        self._lock = threading.Lock()
        self.counts = {}

    def write(self, type_, **fields):
        record = {"ts": time.time(), "type": type_}
        record.update(fields)
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self._lock:
            self.f.write(line)
            self.f.flush()  # survive Ctrl-C / crashes between records
            self.counts[type_] = self.counts.get(type_, 0) + 1

    def close(self):
        with self._lock:
            self.f.close()


def format_value(value) -> dict:
    """Render a raw GATT value for the log: hex always, plus UTF-8 text when
    the bytes decode to printable text (shot packets may carry ASCII fields
    like club names or units; binary payloads get value_utf8=None)."""
    raw = bytes(value)
    try:
        text = raw.decode("utf-8", errors="strict")
        utf8 = text if text.isprintable() else None
    except UnicodeDecodeError:
        utf8 = None
    return {
        "value_hex": raw.hex(),
        "value_len": len(raw),
        "value_utf8": utf8,
    }


def matches_device(name, service_uuids=None) -> bool:
    """True if a device looks like the SC4 Pro: advertised name matches, or
    it advertises the cached custom service UUID. Pure values, no bleak
    types, so this stays unit-testable."""
    if name and NAME_RE.search(name):
        return True
    for uuid in service_uuids or []:
        if str(uuid).lower() in HINT_SERVICE_UUIDS:
            return True
    return False


async def scan_devices(timeout: float) -> list:
    """Discover BLE devices, returning ScannedDevice records.

    discover(return_adv=True) yields {address: (BLEDevice, AdvertisementData)};
    local_name from the advertisement wins over the cached name (some units
    only set one)."""
    pairs = await BleakScanner.discover(timeout=timeout, return_adv=True)
    return [
        ScannedDevice(
            address=address,
            name=adv.local_name or device.name,
            rssi=adv.rssi,
            service_uuids=[str(u) for u in (adv.service_uuids or [])],
            manufacturer_data=dict(adv.manufacturer_data or {}),
            tx_power=adv.tx_power,
        )
        for address, (device, adv) in pairs.items()
    ]


def scan_log_fields(dev) -> dict:
    """scan_result payload: identity + advertisement hints, JSON-safe
    (manufacturer_data bytes become hex keyed by company id)."""
    return {
        "address": dev.address,
        "name": dev.name,
        "rssi": dev.rssi,
        "service_uuids": dev.service_uuids,
        "manufacturer_data": {str(k): v.hex() for k, v
                              in dev.manufacturer_data.items()},
        "tx_power": dev.tx_power,
    }


async def select_device(args, log):
    """Scan, filter, and pick the target device.

    Returns a ScannedDevice, or None if nothing matched (in which case the
    log already holds every scan_result line for the user to inspect)."""
    print(f"Scanning for SC4 Pro-like devices ({args.scan_timeout:.0f}s)...")
    devices = await scan_devices(args.scan_timeout)
    for dev in devices:
        log.write("scan_result", **scan_log_fields(dev))
    if not devices:
        log.write("scan_empty")
        print("No BLE devices found at all -- check that Bluetooth is on.")
        return None

    if args.address:
        for dev in devices:
            if dev.address.lower() == args.address.lower():
                return dev
        print(f"--address {args.address} not found in scan results.")
        return None

    matches = [d for d in devices if matches_device(d.name, d.service_uuids)]
    if not matches:
        print("No SC4 Pro-like device matched. All devices seen:")
        for dev in _by_signal(devices):
            print(f"  {dev.address}  rssi={dev.rssi}  name={dev.name!r}")
        print("If the monitor is visible under another name, rerun with "
              "--address <its address>.")
        return None

    if len(matches) == 1:
        return matches[0]

    # Multiple candidates: sort by signal strength. Prompt only when a real
    # console is attached (the garage laptop has one); otherwise take the
    # strongest so headless runs stay deterministic.
    matches = _by_signal(matches)
    if sys.stdin.isatty():
        print("Multiple candidates:")
        for i, dev in enumerate(matches):
            print(f"  [{i}] {dev.address}  rssi={dev.rssi}  name={dev.name!r}")
        choice = input(f"Pick device [0-{len(matches) - 1}] (Enter=strongest): ")
        try:
            idx = int(choice) if choice.strip() else 0
        except ValueError:
            idx = 0
        idx = max(0, min(idx, len(matches) - 1))
        return matches[idx]
    return matches[0]


def _by_signal(devices):
    """Sort by RSSI, strongest first; None RSSI sorts last."""
    return sorted(devices,
                  key=lambda d: d.rssi if d.rssi is not None else -999,
                  reverse=True)


def marker_thread(log):
    """Log a timestamped record every time Enter is pressed in the console.
    Markers bracket the hit so the shot-packet latency can be measured."""
    while True:
        try:
            line = sys.stdin.readline()
        except (EOFError, ValueError):
            return  # stdin closed or already consumed by the picker
        if not line:
            return
        text = line.rstrip("\n")
        log.write("marker", text=text)
        print(f"MARKER  {text!r}")


class Sc4ProDriver:
    """Drive the SC4 Pro's active command protocol over a connected client.

    The device will not emit shot data until the host handshakes + arms it
    with ShotReady, and it pushes only the seq=1 sub-packet on a ball hit;
    the rest (seq 2..6) must be pulled with ShotDataRequest, after which the
    device must be re-armed for the next shot. See sc4pro_protocol for the
    wire format and the exact handshake ordering.

    Inbound notifications are routed here from enumerate_and_subscribe's
    on_notify (active mode only). bleak may invoke that callback from a
    non-loop thread, so every asyncio state change is marshalled through
    loop.call_soon_threadsafe -- futures are only ever touched from the loop.
    """

    def __init__(self, client, log, club=None, *, ack_timeout=5.0,
                 shot_timeout=2.0):
        self._client = client
        self._log = log
        # Default club mirrors the reference client (Shinobi.Sc4Pro W5). The
        # per-shot metadata (seq=1) carries the club actually used, so this
        # is just a handshake default.
        self._club = int(club) if club is not None else int(sc4.ClubType.W5)
        self._ack_timeout = ack_timeout
        self._shot_timeout = shot_timeout
        self._tx = None            # writable characteristic (host -> device)
        self._use_response = True  # does the TX char support write-with-response
        self._pending_acks = {}    # cmd byte -> Future[bytes]
        self._pull_future = None   # Future[(seq, payload)] while pulling a shot
        self._loop = None

    # ── setup ──────────────────────────────────────────────────────────────

    def find_tx_char(self):
        """Return the characteristic the device accepts commands on, or None.

        Prefers the documented TX characteristic; falls back to any writable
        characteristic inside the SC4 service in case firmware varies."""
        for service in self._client.services:
            for char in service.characteristics:
                if str(char.uuid).lower() == sc4.TX_UUID.lower():
                    return char
        for service in self._client.services:
            if str(service.uuid).lower() == sc4.SERVICE_UUID.lower():
                for char in service.characteristics:
                    props = {str(p).lower() for p in char.properties}
                    if props & {"write", "write-no-response"}:
                        return char
        return None

    def bind(self, loop):
        self._loop = loop

    async def start(self):
        """Locate the TX characteristic, then run the handshake (arming)."""
        self._tx = self.find_tx_char()
        if self._tx is None:
            raise RuntimeError("SC4 Pro: no writable TX characteristic found")
        # write-with-response only if the characteristic advertises it;
        # otherwise the device accepts write-no-response.
        self._use_response = "write" in {str(p).lower()
                                         for p in self._tx.properties}
        await self._handshake()

    # ── inbound routing (from the BLE notify callback) ──────────────────────

    def on_notify(self, char, data):
        """Route an inbound packet. Only the RX characteristic carries the
        command acks + shot sub-packets; everything else is ignored here
        (the probe already logs it)."""
        if str(char.uuid).lower() != sc4.RX_UUID.lower():
            return
        self._loop.call_soon_threadsafe(self._dispatch, bytes(data))

    def _dispatch(self, data: bytes):
        """Route one inbound packet. Always runs on the event loop thread."""
        shot = sc4.parse_shot(data)
        if shot is not None:
            index, seq, payload = shot
            if seq == 1:
                # First sub-packet of a fresh shot: pull the rest + re-arm.
                asyncio.create_task(self._handle_shot(index))
            elif (self._pull_future is not None
                    and not self._pull_future.done()):
                self._pull_future.set_result((seq, payload))
            else:
                self._log.write("sc4_shot_unsolicited", index=index, seq=seq)
            return
        # Not a shot packet: an ack for a command we sent (byte[1] == cmd).
        fut = self._pending_acks.get(data[1])
        if fut is not None and not fut.done():
            fut.set_result(data)

    # ── outbound ────────────────────────────────────────────────────────────

    async def _write(self, packet: bytes):
        await self._client.write_gatt_char(self._tx, packet,
                                           response=self._use_response)

    async def _send(self, cmd: int, packet: bytes):
        """Send a config command and await the device ack (matched by cmd).

        Returns the ack packet, or None on timeout -- a single dropped write
        must not abort the whole handshake, so timeouts are tolerated."""
        fut = self._loop.create_future()
        self._pending_acks[cmd] = fut
        self._log.write("sc4_cmd_tx", cmd=cmd, hex=packet.hex())
        try:
            await self._write(packet)
        except Exception as exc:
            self._pending_acks.pop(cmd, None)
            self._log.write("sc4_cmd_tx_failed", cmd=cmd, error=str(exc))
            raise
        try:
            ack = await asyncio.wait_for(fut, self._ack_timeout)
            self._log.write("sc4_cmd_ack", cmd=cmd, hex=bytes(ack).hex())
            return ack
        except asyncio.TimeoutError:
            self._log.write("sc4_cmd_ack_timeout", cmd=cmd)
            return None
        finally:
            self._pending_acks.pop(cmd, None)

    async def _handshake(self):
        """Sync -> DS2 -> DS1 -> Eq -> DS2(active) -> DS2(idle) -> DS1(club)
        -> ShotReady x2. Mirrors Shinobi.Sc4Pro ConnectAsync ordering."""
        now = time.localtime()
        await self._send(sc4.CMD_SYNC, sc4.sync_packet(
            now.tm_year, now.tm_mon, now.tm_mday,
            now.tm_hour, now.tm_min, now.tm_sec))
        ds2_all = (sc4.DS2_LANGUAGE | sc4.DS2_VOLUME
                   | sc4.DS2_APP_INDEX | sc4.DS2_APP_INDEX_ONOFF)
        await self._send(sc4.CMD_DS2, sc4.device_setting2(
            ds2_all, volume=3, app_index=sc4.APP_INDEX_IDLE,
            app_index_onoff=1))
        await self._send(sc4.CMD_DS1, sc4.device_setting1(
            sc4.DS1_MODE | sc4.DS1_UNIT | sc4.DS1_CLUB | sc4.DS1_CARRY_TOTAL,
            mode=sc4.MODE_NORMAL, club=self._club))
        await self._send(sc4.CMD_EQ, sc4.eq_setting_packet())
        await self._send(sc4.CMD_DS2, sc4.device_setting2(
            ds2_all, volume=3, app_index=sc4.APP_INDEX_ACTIVE,
            app_index_onoff=1))
        await self._send(sc4.CMD_DS2, sc4.device_setting2(
            ds2_all, volume=3, app_index=sc4.APP_INDEX_IDLE,
            app_index_onoff=1))
        await self._send(sc4.CMD_DS1, sc4.device_setting1(
            sc4.DS1_CLUB, club=self._club))
        await self._send(sc4.CMD_SHOT_READY, sc4.shot_ready_packet())
        await self._send(sc4.CMD_SHOT_READY, sc4.shot_ready_packet())
        self._log.write("sc4_armed", club=self._club)

    async def _handle_shot(self, index: int):
        """Pull sub-packets 2..6 for one shot, log them decoded, re-arm."""
        self._log.write("sc4_shot_seq1", index=index)
        subpackets = []
        for req_seq in range(1, 7):
            # ShotDataRequest(N) makes the device send sub-packet N+1; the
            # request for N=6 is a no-op terminator with no response.
            self._pull_future = (self._loop.create_future()
                                 if req_seq < 6 else None)
            self._log.write("sc4_shot_request", index=index, seq=req_seq)
            try:
                await self._write(sc4.shot_data_request(index, req_seq))
            except Exception as exc:
                self._log.write("sc4_shot_request_failed", index=index,
                                seq=req_seq, error=str(exc))
                break
            if self._pull_future is None:
                continue  # terminator: nothing to await
            try:
                seq, payload = await asyncio.wait_for(
                    self._pull_future, self._shot_timeout)
            except asyncio.TimeoutError:
                self._log.write("sc4_shot_pull_timeout", index=index,
                                seq=req_seq)
                break
            self._pull_future = None
            subpackets.append(seq)
            try:
                fields = sc4.decode_shot(seq, payload)
            except Exception as exc:  # defensive: a malformed payload
                fields = {"decode_error": str(exc)}
            self._log.write("sc4_shot_subpacket", index=index, seq=seq,
                            **fields)
        # The device disarms after each shot; re-arm for the next one.
        try:
            await self._send(sc4.CMD_SHOT_READY, sc4.shot_ready_packet())
        except Exception as exc:
            self._log.write("sc4_rearm_failed", error=str(exc))
        self._log.write("sc4_shot_complete", index=index,
                        subpackets=subpackets)


async def enumerate_and_subscribe(client, log, on_extra_notify=None):
    """Log the full GATT table, then subscribe to everything pushable and
    take one initial read of everything readable.

    ``on_extra_notify`` (optional) is called as (char, data) for every
    notification, after the probe logs it; active mode uses it to route SC4
    Pro command acks + shot sub-packets to the driver.

    Returns (readables, n_notify) where readables is the list of
    (char, last_value) pairs the poll loop re-reads each interval."""
    readables = []
    n_notify = 0
    n_chars = 0

    def on_notify(char, data):
        # Called from the BLE event loop; logging is fast and lock-guarded.
        log.write("notify",
                  uuid=str(char.uuid),
                  service_uuid=str(getattr(char, "service_uuid", "")),
                  **format_value(data))
        hex_str = bytes(data).hex()
        print(f"NOTIFY  {str(char.uuid)[:36]:<36} len={len(data):<4} "
              f"{hex_str[:64]}")
        if on_extra_notify is not None:
            try:
                on_extra_notify(char, bytes(data))
            except Exception as exc:
                log.write("error", where="extra_notify", message=str(exc))

    for service in client.services:
        log.write("service", uuid=str(service.uuid),
                  description=service.description)
        for char in service.characteristics:
            n_chars += 1
            props = sorted(str(p) for p in char.properties)
            log.write("characteristic",
                      uuid=str(char.uuid),
                      service_uuid=str(getattr(char, "service_uuid", "")),
                      properties=props,
                      description=char.description,
                      handle=getattr(char, "handle", None))
            # Descriptors can reveal custom enable/config points beyond the
            # standard CCC (2902) that start_notify manages for us.
            for desc in getattr(char, "descriptors", []) or []:
                entry = {"char_uuid": str(char.uuid), "uuid": str(desc.uuid)}
                try:
                    entry["value_hex"] = bytes(
                        await client.read_gatt_descriptor(desc.handle)
                    ).hex()
                except Exception as exc:
                    entry["read_failed"] = str(exc)
                log.write("descriptor", **entry)
            if "read" in char.properties:
                readables.append((char, None))
            if "notify" in char.properties or "indicate" in char.properties:
                try:
                    await client.start_notify(char, on_notify)
                    n_notify += 1
                except Exception as exc:
                    log.write("error", where="start_notify",
                              uuid=str(char.uuid), message=str(exc))

    # Initial read pass: establishes the poll loop's "previous value"
    # baseline so later changes are visible as deltas.
    for char, _ in readables:
        try:
            value = bytes(await client.read_gatt_char(char))
        except Exception as exc:
            log.write("error", where="read", uuid=str(char.uuid),
                      message=str(exc))
            continue
        log.write("read", uuid=str(char.uuid), source="initial",
                  **format_value(value))
        # Replace the placeholder so the poll loop starts from this value.
        readables[readables.index((char, None))] = (char, value)

    return readables, n_notify


async def poll_loop(client, readables, log, interval):
    """Re-read every readable characteristic once per interval; log any value
    that changed since the last poll. Returns when the client disconnects."""
    while client.is_connected:
        await asyncio.sleep(interval)
        if not client.is_connected:
            break
        for i, (char, previous) in enumerate(readables):
            try:
                value = bytes(await client.read_gatt_char(char))
            except Exception:
                # Characteristic went away or the link dropped; the outer
                # reconnect logic handles the drop, so just skip this round.
                break
            if value != previous:
                log.write("read", uuid=str(char.uuid), source="poll",
                          **format_value(value))
                readables[i] = (char, value)


async def run_session(client, args, log):
    """One connection lifetime: enumerate, subscribe, poll, mark.

    Returns normally when the device disconnects (the caller decides
    whether to reconnect)."""
    print(f"Connected. MTU={getattr(client, 'mtu_size', None)}")
    log.write("connected", address=client.address,
              name=getattr(client, "alias", None) or client.address,
              mtu=getattr(client, "mtu_size", None))

    # Unless --passive, drive the SC4 Pro's active protocol. Create + bind
    # the driver BEFORE subscribing so its ack/shot notifications are routed,
    # then run the handshake that arms the device once notifications flow.
    driver = None
    if not args.passive:
        driver = Sc4ProDriver(client, log)
        driver.bind(asyncio.get_running_loop())

    readables, n_notify = await enumerate_and_subscribe(
        client, log,
        on_extra_notify=driver.on_notify if driver else None)

    if driver is not None:
        try:
            await driver.start()
            print("SC4 Pro armed (handshake + ShotReady done). Hitting a ball "
                  "will now produce shot sub-packets.")
        except Exception as exc:
            log.write("error", where="sc4_arm", message=str(exc))
            print(f"SC4 Pro arming failed: {exc}")
            print("Continuing in passive mode -- shot data may not decode.")
            driver = None

    print(f"GATT: {n_chars_count(client)} characteristics, "
          f"{n_notify} subscribed, {len(readables)} readable (polling "
          f"every {args.poll_interval:.1f}s).")
    print("Hit balls now. Press Enter after each hit to mark the time. "
          "Ctrl-C to stop.")

    tasks = [
        asyncio.create_task(poll_loop(client, readables, log,
                                      args.poll_interval)),
    ]
    try:
        await tasks[0]
    except asyncio.CancelledError:
        pass
    finally:
        for task in tasks:
            task.cancel()
        with contextlib.suppress(Exception):
            await client.disconnect()
        log.write("disconnected", reason="session_end")


def n_chars_count(client):
    return sum(len(s.characteristics) for s in client.services)


async def run_probe(args, log):
    """Scan -> connect -> enumerate/subscribe/poll/mark. Returns an exit
    code; 1 means the device could not be reached."""
    dev = await select_device(args, log)
    if dev is None:
        return 1

    print(f"Connecting to {dev.name!r} ({dev.address})...")
    # BleakClient accepts the ScannedDevice's address; passing the address
    # string keeps the client construction backend-agnostic.
    client = BleakClient(dev.address, timeout=args.connect_timeout)
    try:
        await client.connect()
    except Exception as exc:
        log.write("connect_failed", address=dev.address, error=str(exc))
        print(f"Connect failed: {exc}")
        print("If the monitor is paired with your phone or the Voice Caddie "
              "S app, that locks the single Bluetooth connection -- turn "
              "phone Bluetooth off / close the app and retry.")
        return 1

    if not args.no_markers and sys.stdin.isatty():
        threading.Thread(target=marker_thread, args=(log,), daemon=True).start()

    await run_session(client, args, log)
    return 0


def parse_args():
    parser = argparse.ArgumentParser(
        description="Capture everything the SC4 Pro says over BLE while "
                    "you hit balls (JSONL log for protocol decoding).")
    parser.add_argument("--log", metavar="PATH",
                        help="JSONL output (default lm_probe_<timestamp>)")
    parser.add_argument("--address", metavar="ADDR",
                        help="connect directly to this MAC, skipping the scan")
    parser.add_argument("--scan-timeout", type=float, default=10.0,
                        metavar="SEC")
    parser.add_argument("--connect-timeout", type=float, default=20.0,
                        metavar="SEC")
    parser.add_argument("--poll-interval", type=float, default=1.0,
                        metavar="SEC")
    parser.add_argument("--no-markers", action="store_true",
                        help="do not log Enter presses as markers")
    parser.add_argument("--passive", action="store_true",
                        help="capture notifications/reads only; skip the SC4 "
                             "Pro handshake + shot-arming (active is the "
                             "default and is required to decode shots)")
    parser.add_argument("--list", action="store_true",
                        help="scan and list devices, then exit (no connect)")
    return parser.parse_args()


async def _list_devices(args, log):
    """--list mode: scan, log, print, exit. '*' marks SC4 Pro matches."""
    devices = await scan_devices(args.scan_timeout)
    for dev in _by_signal(devices):
        log.write("scan_result", **scan_log_fields(dev))
        mark = "*" if matches_device(dev.name, dev.service_uuids) else " "
        print(f"{mark} {dev.address}  rssi={dev.rssi}  name={dev.name!r}")
    return 0


def main():
    if BleakScanner is None:
        print("bleak is required: pip install bleak")
        return 2
    args = parse_args()
    log_path = args.log or (
        f"lm_probe_{time.strftime('%Y%m%d_%H%M%S')}.jsonl")
    log = JsonlLog(log_path)
    log.write("session_start",
              platform=f"{platform.system()} {platform.release()}",
              python=platform.python_version(),
              bleak=__import__("bleak").__dict__.get("__version__", "?"),
              log=str(log_path))
    exit_code = 0
    try:
        exit_code = (asyncio.run(_list_devices(args, log)) if args.list
                     else asyncio.run(run_probe(args, log)))
    except KeyboardInterrupt:
        print("\nStopped by user.")
    except Exception as exc:  # backend failures must still leave a log
        log.write("error", where="main", message=str(exc))
        print(f"Probe failed: {exc}")
        exit_code = 1
    finally:
        log.write("done", **log.counts)
        log.close()
        print(f"Log written: {log_path}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())