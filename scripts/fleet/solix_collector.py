#!/usr/bin/env python3
"""solix_collector.py — Anker SOLIX C1000 BLE telemetry collector + relay control.

Runs on a host with a Bluetooth adapter in range of the power station (node-f).
Implements the Anker proprietary GATT protocol (ECDH P-256 + AES-128-CBC):

  * negotiates an encrypted session (static negotiation frames),
  * parses telemetry TLV notifications (fragmented, encrypted),
  * requests full status and polls to keep the device awake,
  * exposes Prometheus metrics on an HTTP port (default FIPS :9106),
  * exposes a localhost-only control API (default 127.0.0.1:9107).

Metrics are gauge values; relay/port states come from the device telemetry
(AC output = param bb, DC output = param b2 byte 1). Light / display states
are tracked from the last successfully commanded value (the C1000 telemetry
does not report them); they are persisted in a small JSON state file.

The module is importable without bleak so protocol helpers can be unit tested
on hosts without Bluetooth.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULT_MAC = os.environ.get("SOLIX_MAC", "7C:E9:13:93:7F:8C")
SERVICE_UUID = "8c850001-0302-41c5-b46e-cf057c562025"
TX_UUID = "8c850002-0302-41c5-b46e-cf057c562025"
RX_UUID = "8c850003-0302-41c5-b46e-cf057c562025"

DEFAULT_METRICS_PORT = int(os.environ.get("SOLIX_METRICS_PORT", "9106"))
DEFAULT_CONTROL_PORT = int(os.environ.get("SOLIX_CONTROL_PORT", "9107"))
DEFAULT_METRICS_BIND = os.environ.get("SOLIX_METRICS_BIND", "::")
DEFAULT_CONTROL_BIND = os.environ.get("SOLIX_CONTROL_BIND", "127.0.0.1")
DEFAULT_POLL_SECONDS = float(os.environ.get("SOLIX_POLL_SECONDS", "5"))
DEFAULT_STATE_FILE = os.environ.get(
    "SOLIX_STATE_FILE",
    str(Path.home() / ".local/state/solix-collector/state.json"),
)

# Static ECDH client private key used by the Anker app / recovered firmware.
ECDH_PRIVKEY = bytes.fromhex(
    "7dfbea61cd95cee49c458ad7419e817f1ade9a66136de3c7d5787af1458e39f4"
)

BASE_TIMESTAMP = 0x698CAD42

# Static negotiation packets (pattern 03 00 01), exactly as sent by the
# recovered SolixBLE-derived ESP32 firmware.
NEG_PACKETS = [
    bytes.fromhex(
        "ff0936000300010001a10442ad8c69a22462326463306231372d623735642d"
        "346162662d626136652d656337633939376332336537b9"
    ),
    bytes.fromhex(
        "ff093d000300010003a10442ad8c69a22462326463306231372d623735642d"
        "346162662d626136652d656337633939376332336537a30120a40200f064"
    ),
    bytes.fromhex(
        "ff0936000300010029a10442ad8c69a22462326463306231372d623735642d"
        "346162662d626136652d65633763393937633233653791"
    ),
    bytes.fromhex(
        "ff0940000300010005a10443ad8c69a22462326463306231372d623735642d"
        "346162662d626136652d656337633939376332336537a30120a40200f0a50140fa"
    ),
    bytes.fromhex(
        "ff094c000300010021a140060ea168f232aedb37fb2d120c49180329ac72ab"
        "5ec3eb8fd30a2f252dc5e151dabccd9b1dc1e288704ca760a0d8c918e5c94823a1"
        "f609a4bf07fb4c33ee219085"
    ),
    bytes.fromhex(
        "ff095a000300014022580bc0532a53c739adf3da7b994a7b5f221bcc16bab639"
        "2c215cb4faaf41d9d58e2c81c016e474c78eed5569147cb74a1f22ca2b3fad2e20"
        "9dbbcfbdaca352034a6c479f055f68581b5f1e22348809f526"
    ),
]

# Command IDs.
CMD_AC_OUTPUT = 0x404A
CMD_DC_OUTPUT = 0x404B
CMD_LIGHT_MODE = 0x404F
CMD_DISPLAY_MODE = 0x404C
CMD_DISPLAY_TIMEOUT = 0x4046
CMD_DISPLAY_ON_OFF = 0x4052
CMD_STATUS_REQUEST = 0x4040
CMD_RESPONSE_STATUS = 0xC840

CMD_IDS = {
    "ac": CMD_AC_OUTPUT,
    "dc": CMD_DC_OUTPUT,
    "light": CMD_LIGHT_MODE,
    "display": CMD_DISPLAY_ON_OFF,
    "display_brightness": CMD_DISPLAY_MODE,
    "display_timeout": CMD_DISPLAY_TIMEOUT,
    "status": CMD_STATUS_REQUEST,
}

# Telemetry parameter IDs -> (metric suffix, kind).
TELEMETRY_UINT = {
    "c1": "battery_percent",
    "c3": "battery_health_percent",
    "a5": "ac_in_watts",
    "a6": "ac_out_watts",
    "ae": "solar_watts",
    "af": "total_in_watts",
    "b0": "total_out_watts",
    "a7": "usbc1_watts",
    "a8": "usbc2_watts",
    "a9": "usba1_watts",
    "aa": "usba2_watts",
    "a2": "ac_timer_seconds",
    "c2": "expansion_battery_percent",
    "c4": "expansion_health_percent",
    "c5": "expansion_count",
}
TELEMETRY_SIGNED = {
    "bd": "temperature_celsius",
    "be": "expansion_temperature_celsius",
}
TELEMETRY_STRING = {
    "d0": "serial",
}


# --------------------------------------------------------------------------- #
# Protocol: pure helpers
# --------------------------------------------------------------------------- #
def checksum(data: bytes) -> int:
    value = 0
    for byte in data:
        value ^= byte
    return value


def build_frame(pattern: bytes, cmd: int, payload: bytes = b"") -> bytes:
    total = 10 + len(payload)
    buf = bytearray(total)
    buf[0] = 0xFF
    buf[1] = 0x09
    buf[2] = total & 0xFF
    buf[3] = (total >> 8) & 0xFF
    buf[4:7] = pattern
    buf[7] = (cmd >> 8) & 0xFF
    buf[8] = cmd & 0xFF
    buf[9 : 9 + len(payload)] = payload
    buf[total - 1] = checksum(buf[: total - 1])
    return bytes(buf)


def parse_frame(data: bytes):
    """Return (pattern, cmd, payload) or None when invalid."""
    if len(data) < 10 or data[0] != 0xFF or data[1] != 0x09:
        return None
    pkt_len = data[2] | (data[3] << 8)
    if pkt_len < 10 or pkt_len > len(data):
        return None
    if checksum(data[: pkt_len - 1]) != data[pkt_len - 1]:
        return None
    pattern = bytes(data[4:7])
    cmd = (data[7] << 8) | data[8]
    payload = bytes(data[9 : pkt_len - 1])
    return pattern, cmd, payload


def tlv_parse(data: bytes) -> list[tuple[int, bytes]]:
    out: list[tuple[int, bytes]] = []
    pos = 0
    while pos + 2 <= len(data):
        pid = data[pos]
        plen = data[pos + 1]
        if pos + 2 + plen > len(data):
            break
        out.append((pid, bytes(data[pos + 2 : pos + 2 + plen])))
        pos += 2 + plen
    return out


def tlv_item(pid: int, data: bytes) -> bytes:
    return bytes([pid, len(data)]) + data


def tlv_uint(pid: int, value: int, type_byte: int = 0x01, width: int | None = None) -> bytes:
    """TLV param with a type byte followed by a little-endian value."""
    if width is None:
        width = max(1, (value.bit_length() + 7) // 8)
    return tlv_item(pid, bytes([type_byte]) + int(value).to_bytes(width, "little"))


def _read_uint(param: bytes) -> int:
    return int.from_bytes(param[1:], "little") if len(param) > 1 else 0


def _read_int(param: bytes) -> int:
    return int.from_bytes(param[1:], "little", signed=True) if len(param) > 1 else 0


class SessionCrypto:
    """ECDH-derived AES-128-CBC key/IV (shared[0:16] / shared[16:32])."""

    def __init__(self, device_pubkey64: bytes):
        from cryptography.hazmat.primitives import padding
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        if len(device_pubkey64) != 64:
            raise ValueError("device public key must be 64 bytes")
        self._padding = padding
        self._cipher = Cipher
        self._algorithms = algorithms
        self._modes = modes

        priv = ec.derive_private_key(
            int.from_bytes(ECDH_PRIVKEY, "big"), ec.SECP256R1()
        )
        pub = ec.EllipticCurvePublicKey.from_encoded_point(
            ec.SECP256R1(), b"\x04" + device_pubkey64
        )
        shared = priv.exchange(ec.ECDH(), pub)
        self.key = shared[:16]
        self.iv = shared[16:32]

    def encrypt(self, plaintext: bytes) -> bytes:
        padder = self._padding.PKCS7(128).padder()
        padded = padder.update(plaintext) + padder.finalize()
        cipher = self._cipher(
            self._algorithms.AES(self.key), self._modes.CBC(self.iv)
        )
        enc = cipher.encryptor()
        return enc.update(padded) + enc.finalize()

    def decrypt(self, ciphertext: bytes) -> bytes:
        if len(ciphertext) == 0 or len(ciphertext) % 16 != 0:
            raise ValueError("ciphertext must be a multiple of 16 bytes")
        cipher = self._cipher(
            self._algorithms.AES(self.key), self._modes.CBC(self.iv)
        )
        dec = cipher.decryptor()
        padded = dec.update(ciphertext) + dec.finalize()
        unpadder = self._padding.PKCS7(128).unpadder()
        return unpadder.update(padded) + unpadder.finalize()


def build_command_packet(
    crypto: SessionCrypto, cmd_id: int, tlv: bytes, elapsed_sec: int
) -> bytes:
    """Build an encrypted session command frame (pattern 03 00 0f)."""
    # The `fe` parameter carries a 4-byte LE unix timestamp (SolixBLE sends
    # int(time.time())); the device rejects stale timestamps.
    ts = int(time.time()) & 0xFFFFFFFF
    inner = tlv + b"\xfe\x05\x03" + struct.pack("<I", ts)
    encrypted = crypto.encrypt(inner)
    return build_frame(b"\x03\x00\x0f", cmd_id, encrypted)


def parse_telemetry_params(params: list[tuple[int, bytes]]) -> dict:
    """Turn telemetry TLV params into a dict of named values."""
    raw = {f"{pid:02x}": data for pid, data in params}
    out: dict = {}
    for pid, data in params:
        key = f"{pid:02x}"
        if key in TELEMETRY_UINT:
            out[TELEMETRY_UINT[key]] = _read_uint(data)
        elif key in TELEMETRY_SIGNED:
            out[TELEMETRY_SIGNED[key]] = _read_int(data)
        elif key in TELEMETRY_STRING:
            out[TELEMETRY_STRING[key]] = data[1:].decode("ascii", "ignore").strip("\x00")
    if "a4" in raw:
        out["time_remaining_hours"] = round(_read_uint(raw["a4"]) / 10.0, 2)
    if "bb" in raw and len(raw["bb"]) > 1:
        out["ac_output_on"] = 1 if raw["bb"][1] else 0
    if "b2" in raw and len(raw["b2"]) > 1:
        out["dc_output_on"] = 1 if raw["b2"][1] else 0
        out["dc_out_watts"] = int.from_bytes(raw["b2"][2:], "little") if len(raw["b2"]) > 2 else 0
    # Software versions: the device returns an integer whose decimal digits are
    # the dotted version (e.g. 123 -> "1.2.3").
    for key, field in (("b3", "software_version"), ("b9", "sw_expansion"), ("ba", "sw_controller")):
        if key in raw:
            out[field] = ".".join(str(_read_uint(raw[key])))
    out["_raw"] = raw
    return out


def command_spec(output: str, state) -> tuple[int, bytes]:
    """Map a control request to (cmd_id, plaintext TLV)."""
    if output == "ac":
        val = 1 if state in ("on", "1", 1, True, "true") else 0
        return CMD_AC_OUTPUT, tlv_item(0xA1, b"\x21") + tlv_item(0xA2, bytes([1, val]))
    if output == "dc":
        val = 1 if state in ("on", "1", 1, True, "true") else 0
        return CMD_DC_OUTPUT, tlv_item(0xA1, b"\x21") + tlv_item(0xA2, bytes([1, val]))
    if output == "light":
        modes = {"off": 0, "low": 1, "medium": 2, "high": 3, "sos": 4}
        if state not in modes:
            raise ValueError("light state must be one of off/low/medium/high/sos")
        return CMD_LIGHT_MODE, tlv_item(0xA1, b"\x21") + tlv_item(0xA2, bytes([1, modes[state]]))
    if output == "display":
        val = 1 if state in ("on", "1", 1, True, "true") else 0
        return CMD_DISPLAY_ON_OFF, tlv_item(0xA1, b"\x21") + tlv_item(0xA2, bytes([1, val]))
    if output == "display_brightness":
        modes = {"off": 0, "low": 1, "medium": 2, "high": 3}
        if state not in modes:
            raise ValueError("display_brightness state must be off/low/medium/high")
        return CMD_DISPLAY_MODE, tlv_item(0xA1, b"\x21") + tlv_item(0xA2, bytes([1, modes[state]]))
    if output == "display_timeout":
        timeouts = {20, 30, 60, 300, 1800}
        try:
            secs = int(state)
        except (TypeError, ValueError):
            raise ValueError("display_timeout must be 20/30/60/300/1800 seconds")
        if secs not in timeouts:
            raise ValueError("display_timeout must be 20/30/60/300/1800 seconds")
        return CMD_DISPLAY_TIMEOUT, tlv_item(0xA1, b"\x21") + tlv_item(0xA2, b"\x02" + struct.pack("<H", secs))
    if output == "status":
        return CMD_STATUS_REQUEST, tlv_item(0xA1, b"\x21")
    raise ValueError(f"unknown output: {output}")


# --------------------------------------------------------------------------- #
# Shared state + metrics
# --------------------------------------------------------------------------- #
class SolixState:
    def __init__(self, mac: str = DEFAULT_MAC, state_file: str | None = DEFAULT_STATE_FILE):
        self.lock = threading.RLock()
        self.mac = mac
        self.state_file = state_file
        self.telemetry: dict = {}
        self.connected = False
        self.negotiated = False
        self.last_seen = 0.0
        self.error = ""
        self.info = {"mac": mac, "model": "Anker SOLIX C1000"}
        # States not reported by telemetry are tracked from successful commands.
        self.light_level: int | None = None
        self.display_on: int | None = None
        self.display_brightness: int | None = None
        self.display_timeout: int | None = None
        self.last_command: dict = {}
        self.commanded: dict = {}
        self.last_response: dict = {}
        self._load()

    def _load(self) -> None:
        if not self.state_file:
            return
        try:
            doc = json.loads(Path(self.state_file).read_text())
        except Exception:
            return
        for field in ("light_level", "display_on", "display_brightness", "display_timeout"):
            if field in doc:
                setattr(self, field, doc[field])
        if isinstance(doc.get("commanded"), dict):
            self.commanded = dict(doc["commanded"])

    def _save(self) -> None:
        if not self.state_file:
            return
        try:
            p = Path(self.state_file)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                json.dumps(
                    {
                        "light_level": self.light_level,
                        "display_on": self.display_on,
                        "display_brightness": self.display_brightness,
                        "display_timeout": self.display_timeout,
                        "commanded": self.commanded,
                    }
                )
            )
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass
        except Exception:
            pass

    def set_link(self, connected: bool, negotiated: bool, error: str = "") -> None:
        with self.lock:
            self.connected = connected
            self.negotiated = negotiated
            if error:
                self.error = error

    def update_telemetry(self, values: dict) -> None:
        with self.lock:
            raw = values.pop("_raw", {})
            for key, value in values.items():
                if value is not None:
                    self.telemetry[key] = value
            if "serial" in values:
                self.info["serial"] = values["serial"]
            if "software_version" in values:
                self.info["sw_version"] = values["software_version"]
            self.last_seen = time.time()
            self.error = ""
            self.telemetry["_raw"] = raw

    def record_command(self, output: str, state, ok: bool) -> None:
        with self.lock:
            self.last_command[output] = {"state": state, "ok": ok, "at": time.time()}
            if ok:
                if output == "ac":
                    self.commanded["ac"] = 1 if state in ("on", "1", 1, True, "true") else 0
                elif output == "dc":
                    self.commanded["dc"] = 1 if state in ("on", "1", 1, True, "true") else 0
                elif output == "light":
                    self.light_level = {"off": 0, "low": 1, "medium": 2, "high": 3, "sos": 4}[state]
                    self.commanded["light"] = self.light_level
                elif output == "display":
                    self.display_on = 1 if state in ("on", "1", 1, True, "true") else 0
                    self.commanded["display"] = self.display_on
                elif output == "display_brightness":
                    self.display_brightness = {"off": 0, "low": 1, "medium": 2, "high": 3}[state]
                elif output == "display_timeout":
                    self.display_timeout = int(state)
            self._save()

    def snapshot(self) -> dict:
        with self.lock:
            tele = dict(self.telemetry)
            tele.pop("_raw", None)
            return {
                "mac": self.mac,
                "connected": self.connected,
                "negotiated": self.negotiated,
                "last_seen": self.last_seen,
                "age_seconds": round(time.time() - self.last_seen, 2) if self.last_seen else None,
                "error": self.error,
                "info": dict(self.info),
                "telemetry": tele,
                "states": {
                    "ac": tele.get("ac_output_on"),
                    "dc": tele.get("dc_output_on"),
                    "light_level": self.light_level,
                    "display_on": self.display_on,
                    "display_brightness": self.display_brightness,
                    "display_timeout": self.display_timeout,
                },
                "last_command": dict(self.last_command),
                "commanded": dict(self.commanded),
                "last_response": dict(self.last_response),
            }

    def metrics(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        with self.lock:
            tele = dict(self.telemetry)
            lines: list[str] = []

            def gauge(name: str, value, labels: str = "") -> None:
                if value is None:
                    return
                lines.append(f"# HELP {name} Anker SOLIX C1000 telemetry")
                lines.append(f"# TYPE {name} gauge")
                lines.append(f"{name}{labels} {value}")

            def once(name: str, help_text: str, value) -> None:
                lines.append(f"# HELP {name} {help_text}")
                lines.append(f"# TYPE {name} gauge")
                lines.append(f"{name} {value}")

            once("solix_up", "Collector process is running", 1)
            once("solix_ble_connected", "BLE link to the C1000 is connected", 1 if self.connected else 0)
            once("solix_negotiated", "Encrypted session with the C1000 is active", 1 if self.negotiated else 0)
            once("solix_last_seen_timestamp_seconds", "Last telemetry timestamp", f"{self.last_seen:.0f}")
            age = max(0.0, now - self.last_seen) if self.last_seen else -1
            once("solix_last_seen_age_seconds", "Seconds since last telemetry", f"{age:.1f}")
            info_labels = {
                "mac": self.mac,
                "model": self.info.get("model", "Anker SOLIX C1000"),
                "serial": self.info.get("serial", ""),
                "sw_version": self.info.get("sw_version", ""),
            }
            esc = lambda v: str(v).replace("\\", "\\\\").replace('"', '\\"')
            label_text = ",".join(f'{k}="{esc(v)}"' for k, v in info_labels.items())
            lines.append("# HELP solix_info Device identity labels")
            lines.append("# TYPE solix_info gauge")
            lines.append(f"solix_info{{{label_text}}} 1")

            for key, value in sorted(tele.items()):
                if key.startswith("_") or value is None or isinstance(value, (dict, str)):
                    continue
                if key in ("ac_output_on", "dc_output_on"):
                    continue
                gauge(f"solix_{key}", value)
            if "ac_output_on" in tele:
                gauge("solix_output_state", tele["ac_output_on"], '{output="ac"}')
            if "dc_output_on" in tele:
                gauge("solix_output_state", tele["dc_output_on"], '{output="dc"}')
            if self.light_level is not None:
                gauge("solix_light_level", self.light_level)
            if self.display_on is not None:
                gauge("solix_display_on", self.display_on)
            if self.display_brightness is not None:
                gauge("solix_display_brightness", self.display_brightness)
            if self.display_timeout is not None:
                gauge("solix_display_timeout_seconds", self.display_timeout)
            for output, value in sorted(self.commanded.items()):
                if output in ("ac", "dc", "light", "display"):
                    gauge("solix_commanded_state", int(value), f'{{output="{esc(output)}"}}')
            raw = tele.get("_raw") or {}
            if raw:
                lines.append("# HELP solix_param_value Raw telemetry TLV numeric value, keyed by param id")
                lines.append("# TYPE solix_param_value gauge")
                for key, data in sorted(raw.items()):
                    if isinstance(data, (bytes, bytearray)) and len(data) > 1 and data[0] in (1, 2, 3):
                        value = int.from_bytes(data[1:], "little")
                        lines.append(f'solix_param_value{{param="0x{key}"}} {value}')
            for output, cmd in self.last_command.items():
                label = f'{{output="{esc(output)}"}}'
                lines.append(f"solix_command_ok{label} {1 if cmd.get('ok') else 0}")
                lines.append(f"solix_last_command_timestamp_seconds{label} {cmd.get('at', 0):.0f}")
            return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# BLE link (bleak imported lazily)
# --------------------------------------------------------------------------- #
class SolixLink:
    def __init__(self, state: SolixState, mac: str = DEFAULT_MAC, poll_seconds: float = DEFAULT_POLL_SECONDS):
        self.state = state
        self.mac = mac
        self.poll_seconds = poll_seconds
        self.client = None
        self.crypto: SessionCrypto | None = None
        self.elapsed_base = 0.0
        self.neg_done = asyncio.Event()
        self.neg_error = ""
        self._write_lock = asyncio.Lock()
        self._frag_cmd: int | None = None
        self._frag_expected = 0
        self._frag_store: dict[int, bytes] = {}
        self._status_packets: list[bytes] = []
        self._notify_count = 0
        self._status_event = asyncio.Event()
        self.log_lines: list[str] = []

    def log(self, msg: str) -> None:
        line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}"
        self.log_lines.append(line)
        self.log_lines = self.log_lines[-50:]
        print(line, file=sys.stderr, flush=True)

    async def _write(self, data: bytes) -> None:
        async with self._write_lock:
            try:
                await self.client.write_gatt_char(TX_UUID, data, response=True)
            except Exception:
                await self.client.write_gatt_char(TX_UUID, data, response=False)

    def _on_notify(self, _sender, data: bytearray) -> None:
        self._notify_count += 1
        try:
            asyncio.get_running_loop().create_task(self._handle_notify(bytes(data)))
        except RuntimeError:
            pass

    async def _handle_notify(self, data: bytes) -> None:
        frame = parse_frame(data)
        if not frame:
            return
        pattern, cmd, payload = frame
        if pattern == b"\x03\x00\x01":
            await self._handle_neg(cmd, payload)
            return
        if not self.crypto:
            return
        if cmd == CMD_RESPONSE_STATUS:
            self._status_packets.append(payload)
            if len(self._status_packets) >= 2:
                self._finish_status()
            return
        if cmd & 0x0800:
            # Encrypted command reply: payload is raw ciphertext (no fragment
            # header; flags in the command encode fragmentation/encryption).
            if len(payload) % 16 != 0:
                return
            try:
                plain = self.crypto.decrypt(payload)
            except Exception as exc:  # noqa: BLE001
                self.log(f"command response decrypt failed (0x{cmd:04x}): {exc}")
                return
            status = plain[0] if plain and plain[0] < 0xA1 else None
            if status is not None:
                plain = plain[1:]
            params = tlv_parse(plain)
            self.state.last_response = {
                "cmd": f"0x{cmd:04x}",
                "status": status,
                "params": {f"{pid:02x}": data.hex() for pid, data in params},
                "at": time.time(),
            }
            return
        await self._handle_telemetry(cmd, payload)

    async def _handle_neg(self, cmd: int, payload: bytes) -> None:
        send = {0x0801: 1, 0x0803: 2, 0x0829: 3, 0x0805: 4}
        if cmd in send:
            await self._write(NEG_PACKETS[send[cmd]])
            return
        if cmd == 0x0821:
            data = payload[1:] if payload[:1] == b"\x00" else payload
            params = tlv_parse(data)
            pub = next((d for pid, d in params if pid == 0xA1 and len(d) == 64), None)
            if not pub:
                self.neg_error = "device public key not found in 0x0821"
                self.log(self.neg_error)
                return
            try:
                self.crypto = SessionCrypto(pub)
            except Exception as exc:  # noqa: BLE001
                self.neg_error = f"ECDH failed: {exc}"
                self.log(self.neg_error)
                return
            await self._write(NEG_PACKETS[5])
            self.elapsed_base = time.monotonic()
            self.state.set_link(True, True)
            self.neg_done.set()
            return
        if cmd == 0x4822:
            self.state.set_link(True, True)
            self.neg_done.set()

    def _finish_status(self) -> None:
        packets, self._status_packets = self._status_packets, []
        combined = b"".join(p[1:] for p in packets if len(p) > 1)
        try:
            plain = self.crypto.decrypt(combined)
        except Exception as exc:  # noqa: BLE001
            self.log(f"status decrypt failed: {exc}")
            return
        self._apply_tlv(plain)

    async def _handle_telemetry(self, cmd: int, payload: bytes) -> None:
        if not payload:
            return
        frag_info = payload[0]
        frag_idx = (frag_info >> 4) & 0x0F
        frag_count = frag_info & 0x0F
        if frag_count <= 1:
            plain = self._decrypt_telemetry(cmd, payload[1:])
            if plain is not None:
                self._apply_tlv(plain)
            return
        if self._frag_cmd != cmd or self._frag_expected != frag_count:
            self._frag_cmd = cmd
            self._frag_expected = frag_count
            self._frag_store = {}
        if 1 <= frag_idx <= 4:
            self._frag_store[frag_idx] = payload[1:]
        if len(self._frag_store) >= frag_count:
            data = b"".join(self._frag_store.get(i, b"") for i in range(1, frag_count + 1))
            self._frag_store = {}
            self._frag_cmd = None
            plain = self._decrypt_telemetry(cmd, data)
            if plain is not None:
                self._apply_tlv(plain)

    def _decrypt_telemetry(self, cmd: int, payload: bytes):
        if not payload:
            return None
        if len(payload) % 16 == 15:
            payload = bytes([cmd & 0xFF]) + payload
        try:
            return self.crypto.decrypt(payload)
        except Exception as exc:  # noqa: BLE001
            self.log(f"telemetry decrypt failed (cmd=0x{cmd:04x} len={len(payload)}): {exc}")
            return None

    def _apply_tlv(self, plain: bytes) -> None:
        if plain[:1] == b"\x00":
            plain = plain[1:]
        params = tlv_parse(plain)
        if not params:
            return
        values = parse_telemetry_params(params)
        self.state.update_telemetry(values)
        self._status_event.set()
        if len(self.log_lines) < 3:
            self.log(f"telemetry received ({len(params)} params)")

    async def send_command(self, output: str, state_value=None, wait: float = 0.0) -> dict:
        if not (self.client and self.client.is_connected and self.crypto):
            raise RuntimeError("C1000 is not connected/negotiated")
        cmd_id, tlv = command_spec(output, state_value)
        elapsed = int(time.monotonic() - self.elapsed_base)
        packet = build_command_packet(self.crypto, cmd_id, tlv, elapsed)
        await self._write(packet)
        ok = True
        if output != "status":
            # The device does not report light/display state; record the command
            # as applied once it was written without a BLE error.
            self.state.record_command(output, state_value, True)
        if wait:
            await asyncio.sleep(wait)
        return {"ok": ok, "output": output, "state": state_value, "cmd": f"0x{cmd_id:04x}"}

    def reset_session(self) -> None:
        self.crypto = None
        self.elapsed_base = 0.0
        self.neg_done = asyncio.Event()
        self.neg_error = ""
        self._frag_store = {}
        self._frag_cmd = None
        self._frag_expected = 0
        self._status_packets = []

    async def run_forever(self) -> None:
        from bleak import BleakClient

        attempt = 0
        while True:
            try:
                self.state.set_link(False, False, self.neg_error or "connecting")
                self.reset_session()
                self.log(f"connecting to {self.mac}")
                client = BleakClient(self.mac, timeout=20.0)
                await client.connect()
                self.client = client
                self.state.set_link(True, False)
                await client.start_notify(RX_UUID, self._on_notify)
                self.log("connected; starting negotiation")
                await self._write(NEG_PACKETS[0])
                try:
                    await asyncio.wait_for(self.neg_done.wait(), timeout=30)
                except asyncio.TimeoutError:
                    raise RuntimeError(f"negotiation timed out ({self.neg_error or 'no response'})")
                if not self.crypto:
                    raise RuntimeError(self.neg_error or "negotiation failed")
                self.log("negotiated; encrypted session active")
                attempt = 0
                self.state.set_link(True, True)
                # Request status right away, then keep the session alive.
                await self._poll_once()
                last_poll = time.monotonic()
                while client.is_connected:
                    await asyncio.sleep(0.5)
                    if time.monotonic() - last_poll >= self.poll_seconds:
                        last_poll = time.monotonic()
                        await self._poll_once()
                raise RuntimeError("BLE disconnected")
            except Exception as exc:  # noqa: BLE001
                message = str(exc) or exc.__class__.__name__
                self.log(f"session error: {message}")
                self.state.set_link(False, False, message)
                try:
                    if self.client is not None:
                        await self.client.disconnect()
                except Exception:
                    pass
                self.client = None
                attempt += 1
                await asyncio.sleep(min(30, 2 + attempt * 2))

    async def _poll_once(self) -> None:
        try:
            await self.send_command("status")
        except Exception as exc:  # noqa: BLE001
            self.log(f"status poll failed: {exc}")


class SolixController:
    """Thread-safe bridge from the HTTP server thread to the asyncio BLE loop."""

    def __init__(self, state: SolixState, link: SolixLink, loop: asyncio.AbstractEventLoop):
        self.state = state
        self.link = link
        self.loop = loop

    async def _command(self, payload: dict) -> dict:
        output = str(payload.get("output", "")).strip()
        state_value = payload.get("state")
        if output not in CMD_IDS:
            raise ValueError(f"unknown output: {output}")
        result = await self.link.send_command(output, state_value, wait=0.4)
        if output != "status":
            # Give the device a moment and request fresh telemetry so the
            # metric state reflects the outcome.
            try:
                await self.link.send_command("status")
            except Exception:
                pass
            await asyncio.sleep(0.6)
        return {**result, "snapshot": self.state.snapshot()}

    def command(self, payload: dict) -> dict:
        fut = asyncio.run_coroutine_threadsafe(self._command(payload), self.loop)
        return fut.result(timeout=15)


# --------------------------------------------------------------------------- #
# HTTP servers
# --------------------------------------------------------------------------- #
class _MetricsHandler(BaseHTTPRequestHandler):
    state: SolixState = None  # type: ignore[assignment]

    def do_GET(self):  # noqa: N802
        if self.path not in ("/metrics", "/", "/healthz"):
            self.send_error(404)
            return
        if self.path == "/healthz":
            body = b"ok\n"
        else:
            body = self.state.metrics().encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


class _ControlHandler(BaseHTTPRequestHandler):
    controller: SolixController = None  # type: ignore[assignment]
    token: str = ""

    def _authorized(self) -> bool:
        if not self.token:
            return True
        value = self.headers.get("Authorization", "")
        if value.startswith("Bearer "):
            value = value[7:]
        if not value:
            value = self.headers.get("X-Solix-Token", "")
        return value == self.token

    def _json(self, code: int, doc: dict) -> None:
        body = json.dumps(doc).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.path != "/state":
            self.send_error(404)
            return
        if not self._authorized():
            self._json(401, {"ok": False, "error": "unauthorized"})
            return
        self._json(200, {"ok": True, "snapshot": self.controller.state.snapshot()})

    def do_POST(self):  # noqa: N802
        if self.path != "/control":
            self.send_error(404)
            return
        if not self._authorized():
            self._json(401, {"ok": False, "error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(payload, dict):
                raise ValueError("body must be a JSON object")
            result = self.controller.command(payload)
            self._json(200, {"ok": True, "result": result})
        except ValueError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
        except RuntimeError as exc:
            self._json(503, {"ok": False, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"ok": False, "error": str(exc)})

    def log_message(self, *_args):
        return


def _serve_http(handler_cls, bind: str, port: int, v6: bool = False) -> ThreadingHTTPServer:
    import socket

    if ":" in bind:
        class V6Server(ThreadingHTTPServer):
            address_family = socket.AF_INET6

            def server_bind(self) -> None:
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                super().server_bind()

        server = V6Server((bind, port), handler_cls)
    else:
        server = ThreadingHTTPServer((bind, port), handler_cls)
    return server


def start_http_servers(state: SolixState, controller: SolixController, metrics_bind: str, metrics_port: int,
                       control_bind: str, control_port: int, token: str):
    mh = type("MetricsHandlerBound", (_MetricsHandler,), {"state": state})
    metrics_server = _serve_http(mh, metrics_bind, metrics_port)
    threading.Thread(target=metrics_server.serve_forever, daemon=True).start()
    ch = type("ControlHandlerBound", (_ControlHandler,), {"controller": controller, "token": token})
    control_server = _serve_http(ch, control_bind, control_port)
    threading.Thread(target=control_server.serve_forever, daemon=True).start()
    return metrics_server, control_server


# --------------------------------------------------------------------------- #
# CLI entry points
# --------------------------------------------------------------------------- #
async def _probe(mac: str, seconds: float = 15.0) -> int:
    """Connect, negotiate, print telemetry frames for a few seconds."""
    from bleak import BleakClient

    state = SolixState(mac=mac)
    link = SolixLink(state, mac=mac)
    client = BleakClient(mac, timeout=20.0)
    await client.connect()
    link.client = client
    await client.start_notify(RX_UUID, link._on_notify)
    await link._write(NEG_PACKETS[0])
    try:
        await asyncio.wait_for(link.neg_done.wait(), timeout=20)
    except asyncio.TimeoutError:
        print(json.dumps({"ok": False, "error": link.neg_error or "negotiation timeout"}))
        await client.disconnect()
        return 1
    if not link.crypto:
        print(json.dumps({"ok": False, "error": link.neg_error or "no crypto"}))
        await client.disconnect()
        return 1
    await link.send_command("status")
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if state.last_seen:
            break
        await asyncio.sleep(0.25)
    snap = state.snapshot()
    print(json.dumps(snap, indent=2, sort_keys=True))
    await client.disconnect()
    return 0 if state.last_seen else 2


async def _run(args) -> int:
    state = SolixState(mac=args.mac, state_file=args.state_file)
    link = SolixLink(state, mac=args.mac, poll_seconds=args.poll_seconds)
    loop = asyncio.get_running_loop()
    controller = SolixController(state, link, loop)
    token = os.environ.get("SOLIX_CONTROL_TOKEN", "")
    servers = start_http_servers(
        state, controller, args.metrics_bind, args.metrics_port,
        args.control_bind, args.control_port, token,
    )
    print(
        f"solix collector: metrics {args.metrics_bind}:{args.metrics_port}, "
        f"control {args.control_bind}:{args.control_port}, mac {args.mac}",
        file=sys.stderr, flush=True,
    )
    task = asyncio.create_task(link.run_forever())
    import signal

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, task.cancel)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        await task
    except asyncio.CancelledError:
        pass
    finally:
        try:
            if link.client is not None and link.client.is_connected:
                await link.client.disconnect()
        except Exception:
            pass
        for srv in servers:
            srv.shutdown()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mac", default=DEFAULT_MAC)
    parser.add_argument("--probe", action="store_true", help="negotiate once and print telemetry")
    parser.add_argument("--probe-seconds", type=float, default=15.0)
    parser.add_argument("--metrics-bind", default=DEFAULT_METRICS_BIND)
    parser.add_argument("--metrics-port", type=int, default=DEFAULT_METRICS_PORT)
    parser.add_argument("--control-bind", default=DEFAULT_CONTROL_BIND)
    parser.add_argument("--control-port", type=int, default=DEFAULT_CONTROL_PORT)
    parser.add_argument("--poll-seconds", type=float, default=DEFAULT_POLL_SECONDS)
    parser.add_argument("--state-file", default=DEFAULT_STATE_FILE)
    parser.add_argument("--once", action="store_true", help="print one metrics scrape and exit")
    parser.add_argument("--snapshot", action="store_true", help="print the state snapshot JSON and exit")
    args = parser.parse_args(argv)

    if args.once:
        state = SolixState(mac=args.mac, state_file=args.state_file)
        sys.stdout.write(state.metrics())
        return 0
    if args.snapshot:
        state = SolixState(mac=args.mac, state_file=args.state_file)
        print(json.dumps(state.snapshot(), indent=2, sort_keys=True))
        return 0
    if args.probe:
        return asyncio.run(_probe(args.mac, args.probe_seconds))
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
