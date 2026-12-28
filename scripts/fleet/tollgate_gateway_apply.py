#!/usr/bin/env python3
"""tollgate_gateway_apply.py — controller-side converge for a TollGate MPTCP gateway.

This is the Hermes side of the generic TollGate/OMR boundary:
- the router runs a pinned `tollgate-wrt` artifact (tollgate-module-basic-go);
- all router customization goes through TollGate's schema-backed config
  (`tollgate config save` / `apply`) plus standard OpenWrt UCI;
- site secrets are fetched from the trust-root OpenBao at apply time, held in
  memory and piped to the router over SSH stdin (never argv, repo or logs).

Usage:
  python3 scripts/fleet/tollgate_gateway_apply.py \
      --desired-file /tmp/tollgate-gateway-desired.yml [--check-only] [--dry-run]

The desired file is rendered by role 91-tollgate-gateway. It contains no
secret values: secret references are `{"secret": "<logical-name>", "field":
"<field>"}` resolved through the OpenBao helper configured in
`openbao_command` (default `~/hermes-trust-root/scripts/bao-t14`; a
`fleet_secret.py` helper is also accepted).
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import time

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None


class GatewayError(RuntimeError):
    pass


def load_desired(path: pathlib.Path) -> dict:
    text = path.read_text()
    if path.suffix in (".json",):
        return json.loads(text)
    if yaml is None:
        raise GatewayError("PyYAML is required to read a YAML desired file")
    doc = yaml.safe_load(text)
    if not isinstance(doc, dict):
        raise GatewayError(f"{path}: expected a mapping")
    return doc


class SSH:
    def __init__(self, host: str, user: str, key: str, known_hosts: str = "/tmp/tollgate-gateway-known"):
        self.host = host
        self.user = user
        self.key = str(pathlib.Path(key).expanduser())
        if not pathlib.Path(self.key).is_file():
            raise GatewayError(f"SSH key not found: {self.key}")
        self.known_hosts = known_hosts

    def _cmd(self) -> list[str]:
        return [
            "ssh", "-i", self.key,
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={self.known_hosts}",
            "-o", "IdentitiesOnly=yes",
            f"{self.user}@{self.host}",
        ]

    def run(self, script: str, *, check: bool = True, stdin: bytes | None = None) -> subprocess.CompletedProcess:
        data = stdin if stdin is not None else script.encode()
        proc = subprocess.run(self._cmd() + ["sh -s"], input=data, capture_output=True)
        if check and proc.returncode != 0:
            stderr = proc.stderr.decode(errors="replace").strip()
            raise GatewayError(
                f"remote command failed on {self.host} (rc={proc.returncode}): "
                f"{stderr[-800:]}")
        return proc

    def stdout(self, script: str, *, check: bool = True) -> str:
        return self.run(script, check=check).stdout.decode(errors="replace")

    def put_file(self, remote_path: str, local_path: pathlib.Path) -> None:
        data = local_path.read_bytes()
        proc = subprocess.run(
            self._cmd() + [f"cat > {shlex.quote(remote_path)}"],
            input=data, capture_output=True)
        if proc.returncode != 0:
            raise GatewayError(
                f"staging {local_path.name} failed: {proc.stderr.decode(errors='replace')[-400:]}")


def openbao_field(helper: str, secret_name: str, field: str) -> str:
    """Fetch one field from the trust-root OpenBao without writing it to disk."""
    helper_path = pathlib.Path(helper).expanduser()
    if not helper_path.is_file():
        raise GatewayError(f"OpenBao helper not found: {helper_path}")
    if helper_path.name.startswith("bao"):
        cmd = [str(helper_path), "kv", "get", f"-field={field}", f"secret/fleet/{secret_name}"]
    else:
        cmd = [str(helper_path), "get", secret_name, "--field", field]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise GatewayError(
            f"could not read secret/fleet/{secret_name} field {field} "
            f"via {helper_path.name}: {proc.stderr.strip()[-300:]}")
    return proc.stdout.strip()


class SecretStore:
    """Resolve logical secret labels/fields through the desired `secrets` map.

    A desired file names the actual OpenBao secret and field names, so role and
    script code never need the site secret names hardcoded:
      secrets:
        wifi: {name: <openbao-name>, ssid_field: <field>, psk_field: <field>}
    A reference {"secret": "wifi", "field": "ssid"} maps to the actual
    `<openbao-name>` + `ssid_field` value.
    """

    def __init__(self, helper: str, specs: dict | None = None):
        self.helper = helper
        self.specs = specs or {}
        self._cache: dict[tuple[str, str], str] = {}

    def get(self, secret_name: str, field: str) -> str:
        spec = self.specs.get(secret_name)
        actual_name = secret_name
        actual_field = field
        if isinstance(spec, dict):
            actual_name = spec.get("name", secret_name)
            actual_field = spec.get(f"{field}_field", field)
        key = (actual_name, actual_field)
        if key not in self._cache:
            self._cache[key] = openbao_field(self.helper, actual_name, actual_field)
        return self._cache[key]


def resolve_refs(value, secrets: SecretStore):
    """Replace {"secret": name, "field": field} references recursively."""
    if isinstance(value, dict):
        if set(value.keys()) == {"secret", "field"}:
            return secrets.get(str(value["secret"]), str(value["field"]))
        return {k: resolve_refs(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_refs(v, secrets) for v in value]
    return value


def build_router_config(current: dict, desired: dict, secrets: SecretStore) -> dict:
    """Merge the desired managed settings into the router's current config.

    Unmanaged keys (wallet, mints, identities, ...) are preserved verbatim.
    Secret fields are injected here (write-only on the router); the desired
    file only contains references.
    """
    out = copy.deepcopy(current)
    managed = desired.get("managed", {}) or {}
    for key, val in managed.items():
        if key in ("mptcp_bonding", "upstream_wifi", "upstream_detector", "mining"):
            continue
        out[key] = val

    if "upstream_wifi" in managed:
        uw = dict(out.get("upstream_wifi") or {})
        uw.update(resolve_refs(managed["upstream_wifi"], secrets))
        out["upstream_wifi"] = uw
    if "upstream_detector" in managed:
        ud = dict(out.get("upstream_detector") or {})
        ud.update(resolve_refs(managed["upstream_detector"], secrets))
        out["upstream_detector"] = ud

    # Opt-in mining / ehash block. Present only when the site sets
    # tollgate_gateway_mining_manage=true (the pinned artifact must support the
    # schema block); the pool password is fetched from OpenBao at apply time
    # and never stored in the desired file/repo. All other values are generic.
    mining_desired = managed.get("mining")
    if mining_desired is not None:
        spec = copy.deepcopy(mining_desired)
        ms = spec.pop("_mining_secret", None) or {}
        if ms.get("name"):
            spec["pool_password"] = secrets.get(
                ms["name"], ms.get("field", "pool_password"))
        spec = resolve_refs(spec, secrets)
        out["mining"] = spec

    mb_desired = managed.get("mptcp_bonding")
    if mb_desired is not None:
        spec = copy.deepcopy(mb_desired)
        omr = spec.pop("_omr_secret", None) or {}
        secret_name = omr.get("name", "omr-server")
        key = secrets.get(secret_name, omr.get("key_field", "shadowsocks_key"))
        method = secrets.get(secret_name, omr.get("method_field", "shadowsocks_encryption"))
        port = secrets.get(secret_name, omr.get("port_field", "shadowsocks_port"))
        host = spec.pop("server_host")
        uplinks = []
        for item in spec.get("uplinks", []):
            if isinstance(item, str):
                uplinks.append({"interface": item})
            else:
                uplinks.append(item)
        spec["uplinks"] = uplinks
        spec["server"] = f"{host}:{port}"
        spec["method"] = method
        spec["password"] = key
        out["mptcp_bonding"] = spec
    return out


def render_uci_script(desired_uci: dict, secrets: SecretStore) -> str:
    """Render an idempotent UCI compare-and-set script (sent over SSH stdin).

    Config sections are expected as:
      <config>:
        <section>:
          type: <uci section type>
          options: {option: value-or-secret-ref}
    """
    lines = ["set -u", "W=0", "N=0", "D=0", "C=0"]
    config_flags = {
        "wireless": "W",
        "network": "N",
        "nodogsplash": "D",
    }
    for cfg, sections in (desired_uci or {}).items():
        flag = config_flags.get(cfg, "C")
        for section, spec in (sections or {}).items():
            spec = spec or {}
            sec_type = spec.get("type")
            sec_key = f"{cfg}.{section}"
            if sec_type:
                lines.append(
                    f"if ! uci -q get {shlex.quote(sec_key)} >/dev/null 2>&1; then "
                    f"uci set {shlex.quote(sec_key + '=' + str(sec_type))}; {flag}=1; fi")
            options = spec.get("options", {})
            if not options and sec_type is None:
                # tolerate flat {section: {option: value}} form
                options = spec
            for opt, raw in (options or {}).items():
                value = resolve_refs(raw, secrets)
                if value is None:
                    continue
                value = str(value)
                full = f"{sec_key}.{opt}"
                quoted_key = shlex.quote(full)
                quoted_val = shlex.quote(value)
                lines.append(
                    f"if [ \"$(uci -q get {quoted_key} 2>/dev/null || true)\" != {quoted_val} ]; then "
                    f"uci set {shlex.quote(full + '=' + value)}; {flag}=1; fi")
    for cfg, flag in config_flags.items():
        lines.append(f"if [ \"${flag}\" = 1 ]; then uci commit {cfg}; fi")
    lines.append('echo "changed wireless=$W network=$N nodogsplash=$D other=$C"')
    return "\n".join(lines) + "\n"


def install_artifact(ssh: SSH, desired: dict, log) -> bool:
    art = desired.get("artifact") or {}
    if not art.get("install", True):
        return False
    path = art.get("path")
    expected_commit = art.get("expected_commit") or art.get("commit")
    if not path:
        raise GatewayError("artifact.path is required unless artifact.install=false")
    local = pathlib.Path(path).expanduser()
    if not local.is_file():
        raise GatewayError(f"pinned artifact missing: {local}")
    sha = hashlib.sha256(local.read_bytes()).hexdigest()
    want_sha = (art.get("sha256") or "").strip().lower()
    if want_sha and sha != want_sha:
        raise GatewayError(f"artifact sha256 mismatch: got {sha}, want {want_sha}")
    if expected_commit:
        version = ssh.stdout("/usr/bin/tollgate version 2>&1 | head -8 || true", check=False)
        if f"commit: {expected_commit}" in version:
            log(f"tollgate-wrt already at pinned commit {expected_commit}; skipping install")
            return False
    log(f"installing pinned tollgate-wrt artifact sha256={sha[:12]}…")
    remote = "/tmp/tollgate-wrt.apk"
    ssh.put_file(remote, local)
    out = ssh.stdout(
        f"apk add --allow-untrusted --force-overwrite {remote} >/tmp/tollgate-install.log 2>&1; "
        f"rc=$?; tail -4 /tmp/tollgate-install.log; rm -f {remote}; exit $rc")
    log(out.strip().splitlines()[-1] if out.strip() else "apk add completed")
    if expected_commit:
        version = ssh.stdout("/usr/bin/tollgate version 2>&1 | head -8 || true", check=False)
        if f"commit: {expected_commit}" not in version:
            raise GatewayError(
                f"installed tollgate-wrt does not report pinned commit {expected_commit}:\n{version.strip()}")
    return True


def wait_for_service(ssh: SSH, timeout: int = 45) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        out = ssh.stdout("/etc/init.d/tollgate-wrt status 2>&1 || true", check=False)
        if "API :2121 listening" in out and "tollgate.sock" in out:
            return
        time.sleep(2)
    raise GatewayError("tollgate-wrt did not become healthy before timeout")


def verify_router(ssh: SSH, desired: dict, log) -> dict:
    managed = desired.get("managed", {}) or {}
    mb = managed.get("mptcp_bonding", {}) or {}
    server_host = mb.get("server_host", "")
    expected_uplinks = []
    for item in mb.get("uplinks", []) or []:
        expected_uplinks.append(item if isinstance(item, str) else item.get("interface", ""))
    verify = desired.get("verify", {}) or {}
    endpoint_timeout = int(verify.get("endpoint_timeout_s", 60))
    deadline = time.time() + endpoint_timeout
    endpoints = ""
    chain_ok = False
    listeners = ""
    while time.time() < deadline:
        endpoints = ssh.stdout("ip mptcp endpoint show 2>&1 || true", check=False)
        chain_ok = ssh.run("nft list chain inet fw4 mptcp_steer", check=False).returncode == 0
        listeners = ssh.stdout(
            "netstat -lntp 2>/dev/null | grep -E ':(1081|1082) ' || true", check=False)
        endpoints_ok = all(f"dev {u}" in endpoints for u in expected_uplinks if u)
        if endpoints_ok and chain_ok and ":1081 " in listeners and ":1082 " in listeners:
            break
        time.sleep(2)
    if expected_uplinks:
        missing = [u for u in expected_uplinks if f"dev {u}" not in endpoints]
        if missing:
            raise GatewayError(
                f"MPTCP endpoints missing for uplinks {missing}; got:\n{endpoints.strip()}")

    limits = ssh.stdout("ip mptcp limits show 2>&1 || true", check=False).strip()
    subflows = int(mb.get("subflows", 0) or 0)
    if subflows:
        # ip mptcp limits prints "add_addr_accepted N subflows M"
        parts = limits.split()
        try:
            got = int(parts[parts.index("subflows") + 1])
        except (ValueError, IndexError):
            got = -1
        if got < subflows:
            raise GatewayError(f"MPTCP subflow limit {got} < configured {subflows}: {limits}")

    if not chain_ok:
        raise GatewayError("steering chain inet fw4 mptcp_steer is missing")
    if ":1081 " not in listeners or ":1082 " not in listeners:
        raise GatewayError(f"SOCKS/TPROXY listeners missing:\n{listeners.strip()}")

    # Stealth state: guest APs hidden per config, private management AP visible.
    stealth = bool(managed.get("stealth_mode", False))
    guest_sections = desired.get("stealth_guest_sections", ["wireless.default_radio0", "wireless.default_radio1"])
    private_sections = desired.get("stealth_private_sections", ["wireless.private_radio0"])
    for sec in guest_sections:
        val = ssh.stdout(f"uci -q get {shlex.quote(sec + '.hidden')} 2>/dev/null || true", check=False).strip()
        hidden = val in ("1", "true", "yes")
        if hidden != stealth:
            raise GatewayError(f"stealth mode mismatch on {sec}: hidden={val!r}, desired stealth_mode={stealth}")
    for sec in private_sections:
        val = ssh.stdout(f"uci -q get {shlex.quote(sec + '.hidden')} 2>/dev/null || true", check=False).strip()
        if val in ("1", "true", "yes"):
            raise GatewayError(f"private management AP {sec} is hidden; stealth must not hide it")

    mining = managed.get("mining")
    mining_enabled = None
    if isinstance(mining, dict):
        cfg_raw = ssh.stdout("cat /etc/tollgate/config.json 2>/dev/null || true", check=False)
        try:
            cfg = json.loads(cfg_raw) if cfg_raw.strip() else {}
        except json.JSONDecodeError:
            cfg = {}
        cur_mining = cfg.get("mining") or {}
        want_enabled = bool(mining.get("enabled", False))
        mining_enabled = bool(cur_mining.get("enabled", False))
        if mining_enabled != want_enabled:
            raise GatewayError(
                f"mining.enabled mismatch: router has {mining_enabled}, desired {want_enabled}")
        if want_enabled:
            want_port = int(mining.get("listen_port", 3333))
            allow = bool((mining.get("stratum_v1") or {}).get("allow_preauth_stratum", False))
            if allow:
                entries = ssh.stdout(
                    "uci -q get nodogsplash.@nodogsplash[0].users_to_router 2>/dev/null || true",
                    check=False)
                if f"allow tcp port {want_port}" not in entries:
                    raise GatewayError(
                        f"mining stratum_v1 pre-auth entry 'allow tcp port {want_port}' missing from NDS users_to_router")

    egress = ""
    if verify.get("check_socks_egress", True) and server_host:
        egress = ssh.stdout(
            "curl -4 -sS --max-time 15 --socks5-hostname 127.0.0.1:1081 https://api.ipify.org 2>&1 || true",
            check=False).strip()
        if server_host not in egress:
            raise GatewayError(
                f"bond SOCKS egress check failed: expected {server_host}, got {egress!r}")

    return {
        "endpoints": endpoints.strip().splitlines(),
        "limits": limits,
        "steering_chain": True,
        "listeners": bool(listeners),
        "stealth_mode": stealth,
        "mining_enabled": mining_enabled,
        "egress": egress,
    }


def apply(desired: dict, *, check_only: bool, dry_run: bool, log) -> dict:
    host = desired["host"]
    user = desired.get("user", "root")
    key = desired["ssh_key"]
    ssh = SSH(host, user, key)
    secrets = SecretStore(
        desired.get("openbao_command") or
        str(pathlib.Path.home() / "hermes-trust-root/scripts/bao-t14"),
        desired.get("secrets", {}) or {})
    changed = False

    if not check_only and not dry_run:
        if install_artifact(ssh, desired, log):
            changed = True
            wait_for_service(ssh)

    # 1. UCI convergence (wireless/network/nodogsplash)
    uci_script = render_uci_script(desired.get("uci", {}) or {}, secrets)
    if check_only or dry_run:
        uci_out = "changed wireless=0 network=0 nodogsplash=0 other=0"
    else:
        uci_out = ssh.stdout(uci_script)
    log("uci: " + uci_out.strip().splitlines()[-1])
    wireless_changed = "wireless=1" in uci_out
    network_changed = "network=1" in uci_out
    nds_changed = "nodogsplash=1" in uci_out
    if not check_only and not dry_run:
        if network_changed:
            ssh.stdout("/etc/init.d/network reload >/dev/null 2>&1 || true", check=False)
            time.sleep(2)
        if wireless_changed:
            ssh.stdout("wifi reload >/dev/null 2>&1 || true", check=False)
            time.sleep(10)
        if nds_changed:
            ssh.stdout(
                "/etc/init.d/nodogsplash restart >/dev/null 2>&1 || true; "
                "/etc/init.d/firewall reload >/dev/null 2>&1 || true; "
                "[ -x /usr/local/bin/tollgate-nds-preauth-render ] && "
                "/usr/local/bin/tollgate-nds-preauth-render --reload >/dev/null 2>&1 || true; "
                "[ -x /usr/local/bin/tollgate-nft-interfaces-render ] && "
                "/usr/local/bin/tollgate-nft-interfaces-render --reload >/dev/null 2>&1 || true",
                check=False)

    # 2. Schema-backed TollGate config convergence
    current = json.loads(ssh.stdout("cat /etc/tollgate/config.json"))
    wanted = build_router_config(current, desired, secrets)
    config_changed = wanted != current
    if config_changed and not check_only and not dry_run:
        payload = json.dumps(wanted, indent=2, sort_keys=True)
        script = (
            "cat > /tmp/tollgate-config.json <<'JSONEOF'\n"
            + payload
            + "\nJSONEOF\nchmod 600 /tmp/tollgate-config.json\n"
            "out=$(tollgate config save \"$(cat /tmp/tollgate-config.json)\" 2>&1); rc=$?; "
            "rm -f /tmp/tollgate-config.json; printf '%s\\n' \"$out\"; exit $rc\n"
        )
        ssh.stdout(script)
        log("schema config saved; restarting tollgate-wrt")
        ssh.stdout("/etc/init.d/tollgate-wrt restart >/dev/null 2>&1 || true", check=False)
        wait_for_service(ssh)
        time.sleep(2)
    elif config_changed:
        log("schema config differs (check/dry-run; not written)")
    else:
        log("schema config already matches desired")

    if not check_only and not dry_run:
        # Re-assert operator settings (e.g. stealth_mode UCI hidden) and wait
        # for the bond's initial scan + proxy listeners.
        ssh.stdout("tollgate config apply >/dev/null 2>&1 || true", check=False)
        time.sleep(2)

    result = verify_router(ssh, desired, log) if not dry_run else {"egress": "(dry-run)"}
    result["changed"] = bool(changed or wireless_changed or network_changed or nds_changed or config_changed)
    result["host"] = host
    result["check_only"] = check_only
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--desired-file", required=True)
    ap.add_argument("--check-only", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    def log(msg: str) -> None:
        if not args.quiet:
            print(f"[tollgate-gateway] {msg}", file=sys.stderr)

    desired = load_desired(pathlib.Path(args.desired_file))
    try:
        result = apply(desired, check_only=args.check_only, dry_run=args.dry_run, log=log)
    except GatewayError as exc:
        print(f"[tollgate-gateway] ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
