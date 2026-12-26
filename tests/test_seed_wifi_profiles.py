"""Hermetic tests for scripts/fleet/seed_wifi_profiles.py (ADR-020 / D-171)."""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fleet" / "seed_wifi_profiles.py"


def _load():
    spec = importlib.util.spec_from_file_location("seed_wifi", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


seed = _load()


class _State:
    body = None
    token = None


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        _State.body = self.rfile.read(n)
        _State.token = self.headers.get("X-Vault-Token")
        out = json.dumps({"data": {}}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class _R:
    def __init__(self, rc=0, stdout="", stderr=""):
        self.returncode = rc
        self.stdout = stdout
        self.stderr = stderr


def test_export_profiles_parses_list(monkeypatch):
    monkeypatch.setattr(seed, "_run", lambda *a, **k: _R(
        0, json.dumps([{"ssid": "A", "key_mgmt": "psk", "psk": "x"}])))
    assert seed.export_profiles("export.py") == [
        {"ssid": "A", "key_mgmt": "psk", "psk": "x"}]


def test_encrypt_to_sops_writes_and_cleans_temp(tmp_path, monkeypatch):
    calls = {}

    def fake_run(argv, **kw):
        calls["argv"] = argv
        return _R(0, "ciphertext\n")

    monkeypatch.setattr(seed, "_run", fake_run)
    out = tmp_path / "state/sops/wifi-profiles.enc.yaml"
    seed.encrypt_to_sops([{"ssid": "A"}], out, tmp_path, "/usr/local/bin/sops")
    assert out.read_text() == "ciphertext\n"
    assert "--filename-override" in calls["argv"]
    assert str(out) in calls["argv"]
    # no plaintext temp left behind
    leftover = [p.name for p in out.parent.iterdir() if p.suffix == ".json"]
    assert leftover == []


def test_put_openbao_posts_field_and_token():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    code = seed.put_openbao([{"ssid": "A"}], url, "tok", "fleet/wifi-profiles",
                            "profiles")
    srv.shutdown()
    assert code == 200
    assert _State.token == "tok"
    sent = json.loads(_State.body)["data"]["profiles"]
    assert json.loads(sent) == [{"ssid": "A"}]


def test_main_dry_run_is_safe(monkeypatch, capsys):
    monkeypatch.setattr(seed, "export_profiles", lambda *a, **k: [{"ssid": "A"}])
    rc = seed.main(["--dry-run", "--openbao"])
    assert rc == 0
    assert "written=False" in capsys.readouterr().out
