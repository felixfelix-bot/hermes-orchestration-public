"""Anker SOLIX C1000 collector protocol tests (captured live vectors + pure helpers)."""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/fleet/solix_collector.py"

spec = importlib.util.spec_from_file_location("solix_collector", SCRIPT)
assert spec and spec.loader
sc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sc)


def test_frame_roundtrip_and_checksum():
    frame = sc.build_frame(b"\x03\x00\x0f", 0x404A, b"\xa1\x02\x21\x01")
    parsed = sc.parse_frame(frame)
    assert parsed == (b"\x03\x00\x0f", 0x404A, b"\xa1\x02\x21\x01")
    assert sc.checksum(frame[:-1]) == frame[-1]
    # Corrupt checksum -> rejected
    bad = frame[:-1] + bytes([frame[-1] ^ 0xFF])
    assert sc.parse_frame(bad) is None


def test_negotiation_packets_are_valid_frames():
    for idx, packet in enumerate(sc.NEG_PACKETS):
        parsed = sc.parse_frame(packet)
        assert parsed is not None, idx
        pattern, cmd, payload = parsed
        assert pattern == b"\x03\x00\x01"
        assert sc.checksum(packet[:-1]) == packet[-1]


def test_command_specs_match_recovered_protocol():
    assert sc.command_spec("ac", "on") == (
        0x404A, bytes.fromhex("a10121a2020101")
    )
    assert sc.command_spec("ac", "off") == (
        0x404A, bytes.fromhex("a10121a2020100")
    )
    assert sc.command_spec("dc", "on") == (
        0x404B, bytes.fromhex("a10121a2020101")
    )
    assert sc.command_spec("light", "sos")[0] == 0x404F
    assert sc.command_spec("light", "sos")[1].hex() == "a10121a2020104"
    assert sc.command_spec("display", "off") == (
        0x4052, bytes.fromhex("a10121a2020100")
    )
    assert sc.command_spec("display_brightness", "high") == (
        0x404C, bytes.fromhex("a10121a2020103")
    )
    assert sc.command_spec("display_timeout", 300) == (
        0x4046, bytes.fromhex("a10121a203022c01")
    )
    assert sc.command_spec("status", None) == (
        0x4040, bytes.fromhex("a10121")
    )
    for bad in (("light", "bogus"), ("display_timeout", 7), ("nope", "on")):
        try:
            sc.command_spec(*bad)
            raise AssertionError(f"expected ValueError for {bad}")
        except ValueError:
            pass


def test_crypto_roundtrip_with_captured_device_pubkey():
    pub = bytes.fromhex(
        "be0d074bd42d54d77b747f452ffc73f6fb9c78bf933a5f059e7dfb8159dc8bfa"
        "61fde7a9ec0367c40bfd115c2b24774a15bca8d716bd6904b5df85d6498e2fd0"
    )
    crypto = sc.SessionCrypto(pub)
    assert len(crypto.key) == 16 and len(crypto.iv) == 16
    plain = b"hello solix"
    ct = crypto.encrypt(plain)
    assert len(ct) % 16 == 0
    assert crypto.decrypt(ct) == plain


# Captured live C1000 telemetry: negotiation 0x0821 device pubkey and two
# encrypted telemetry fragments (cmd 0xc402, frag 1/2 and 2/2).
DEVICE_PUB = bytes.fromhex(
    "be0d074bd42d54d77b747f452ffc73f6fb9c78bf933a5f059e7dfb8159dc8bfa"
    "61fde7a9ec0367c40bfd115c2b24774a15bca8d716bd6904b5df85d6498e2fd0"
)
TELEMETRY_FRAME_1 = bytes.fromhex(
    "ff09fd0003010fc402124bbb2b7d198662334fe19128bc64dd2bd22824936ae52b"
    "f642f1a1fe74d66884f423571f6dad584a318ca50a1554190861983e6990c0c664"
    "0367825119200a4b352b46f519e61845ac10a48d3afd392f96e14ca99837a9ed80"
    "422878026b019b0bc33d24aa6a901dcf057929ea6e859f02780b244422b12040b3"
    "bf3032c3f7f181e61761e17ae7fd094c06585779580c3995a69c936c6f8f7c34d8"
    "6b911ac193e3cd643fc764c1a0bb112865a2ca0456c71ba659ff96a64b48613e6e"
    "ef9fa5209896489484f6f1f00ec8a949a7ed611199facc8c172b8457130db5fe8a"
    "4557f2ea204745b467ee0636e0ba35cd9c9c7b13405a"
)
TELEMETRY_FRAME_2 = bytes.fromhex(
    "ff09390003010fc402223d31baf14be6535293d95a8318360bb4e66673b0c45e2d"
    "a8d8688d9545bc7591e8f482ee34fc0c05d8e26b407907f8"
)


def test_captured_telemetry_decodes_to_live_values():
    state = sc.SolixState(state_file=None)
    link = sc.SolixLink(state)
    link.crypto = sc.SessionCrypto(DEVICE_PUB)
    frames = [sc.parse_frame(TELEMETRY_FRAME_1), sc.parse_frame(TELEMETRY_FRAME_2)]
    for frame in frames:
        assert frame is not None
        pattern, cmd, payload = frame
        assert pattern == b"\x03\x01\x0f"
        assert cmd == 0xC402
        asyncio.run(link._handle_telemetry(cmd, payload))
    tele = state.telemetry
    assert tele["battery_percent"] == 97
    assert tele["battery_health_percent"] == 100
    assert tele["temperature_celsius"] == 8
    assert tele["ac_output_on"] == 1
    assert tele["dc_output_on"] == 0
    assert tele["ac_out_watts"] == 28
    assert tele["total_out_watts"] == 28
    assert tele["serial"] == "APC9FQ1G05200413"
    assert tele["software_version"] == "1.6.6"
    assert len(tele["_raw"]) >= 50

    metrics = state.metrics(now=state.last_seen + 3.5)
    assert "solix_last_seen_age_seconds 3.5" in metrics
    assert 'solix_output_state{output="ac"} 1' in metrics
    assert 'solix_output_state{output="dc"} 0' in metrics
    assert "solix_battery_percent 97" in metrics
    assert "solix_temperature_celsius 8" in metrics
    assert 'solix_info{' in metrics and 'serial="APC9FQ1G05200413"' in metrics
    assert 'solix_param_value{param="0xbb"} 1' in metrics
    snap = state.snapshot()
    assert snap["telemetry"]["battery_percent"] == 97
    assert snap["info"]["serial"] == "APC9FQ1G05200413"


def test_record_command_tracks_state_and_persists(tmp_path):
    state_file = tmp_path / "state.json"
    state = sc.SolixState(state_file=str(state_file))
    state.record_command("light", "high", True)
    state.record_command("display", "on", True)
    assert state.light_level == 3
    assert state.display_on == 1
    assert 'solix_light_level 3' in state.metrics()
    assert 'solix_display_on 1' in state.metrics()
    # Reload from disk: last commanded light/display survive a restart.
    again = sc.SolixState(state_file=str(state_file))
    assert again.light_level == 3
    assert again.display_on == 1
