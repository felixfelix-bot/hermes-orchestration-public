import json
import os
from pathlib import Path
import stat
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def rendered_script():
    play = yaml.safe_load((ROOT / "playbook-router-wan.yml").read_text())[0]
    assert play["hosts"] == "router_wan"
    assert play["vars"]["router_wan_network"] == "wwan2"
    assert play["gather_facts"] is False
    script = play["tasks"][0]["ansible.builtin.raw"]
    return script.replace("net={{ router_wan_network | quote }}", "net='wwan2'")


@pytest.fixture
def router(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    config = tmp_path / "firewall"
    config.write_text("original\n")
    state_path = tmp_path / "state.json"
    log_path = tmp_path / "commands.log"
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    double = tmp_path / "double.py"
    double.write_text(r'''#! /usr/bin/env python3
import json, os, pathlib, sys
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
if os.environ.get("DOUBLE_DEBUG"):
    print("DOUBLE " + name + " " + repr(args), file=sys.stderr)
state_file = pathlib.Path(os.environ["DOUBLE_STATE"])
state = json.loads(state_file.read_text())
with open(os.environ["DOUBLE_LOG"], "a") as log:
    log.write(name + " " + " ".join(args) + "\n")
def save():
    state_file.write_text(json.dumps(state))
def fail_when(command):
    return state.get("fail") == command
if name == "ubus":
    if args == ["call", "network.interface.wwan2", "status"]:
        print(json.dumps({"l3_device": state["device"]}))
        sys.exit(0)
    sys.exit(1)
if name == "uci":
    if args[:2] == ["-q", "get"]:
        key = args[2]
        if key == "network.wwan2":
            if state.get("valid_network", True): print("interface")
            else: sys.exit(1)
        elif key.endswith(".name"):
            print(state["sections"].get(key.split(".")[1], ""))
        elif key.endswith(".network"):
            print(" ".join(state["members"]))
        else: sys.exit(1)
    elif args[:2] == ["changes", "firewall"]:
        if state.get("pending"): print("firewall.dirty=1")
    elif args == ["show", "firewall"]:
        for section in state["sections"]: print(f"firewall.{section}=zone")
    elif args[:1] == ["add_list"]:
        value = args[1].split("=", 1)[1]
        if value not in state["members"]: state["members"].append(value)
        state["pending"] = True
        save()
    elif args == ["commit", "firewall"]:
        state["pending"] = False
        save()
    elif args == ["revert", "firewall"]:
        state["members"] = state["original_members"][:]
        state["pending"] = False
        save()
    else: sys.exit(2)
    sys.exit(0)
if name == "fw4":
    if fail_when("check"): sys.exit(1)
    sys.exit(0)
if name == "cp":
    if args[-1] == os.environ["DOUBLE_CONFIG"] and args[0] == "-p":
        if state.get("fail") == "cp-restore": sys.exit(1)
        state["members"] = state["original_members"][:]
        state["pending"] = False
        save()
    sys.exit(0)
if name == "nft":
    chain = args[4]
    if chain not in ("accept_to_wan", "srcnat"): sys.exit(2)
    print("chain " + chain + " {")
    if state["device"] in state["live_devices"]:
        if state.get("nft_shape") == "set":
            print('  oifname { "eth0", "' + state["device"] + '" } counter accept')
        elif state.get("nft_shape") == "wrong-device":
            print('  oifname { "eth0", "' + state["device"] + '-other" } accept')
        else:
            print('  oifname "' + state["device"] + '" accept')
    print("}")
    sys.exit(0)
if name == "firewall-reload":
    count = state.get("reload_count", 0) + 1
    state["reload_count"] = count
    if state.get("fail") == "second-reload" and count == 2:
        save()
        sys.exit(1)
    if state.get("reload_effect") == "converge":
        state["live_devices"] = [state["device"]] if "wwan2" in state["members"] else []
        state["nft_shape"] = "set"
    save()
    if state.get("fail") == "reload" and count == 1:
        sys.exit(1)
    sys.exit(0)
sys.exit(2)
''')
    double.chmod(0o755)
    for name in ("uci", "fw4", "nft", "ubus", "firewall-reload", "cp"):
        path = bin_dir / name
        path.symlink_to(double)
    date_mock = bin_dir / "date"
    date_mock.write_text("#!/bin/sh\nprintf 'fixed\\n'\n")
    date_mock.chmod(0o755)
    script = rendered_script().replace("/etc/init.d/firewall", "firewall-reload")
    script = script.replace("/etc/config/firewall", str(config))
    script = script.replace(str(config) + ".before-wwan2-", str(backup_dir / "firewall.before-wwan2-"))
    script_path = tmp_path / "task.sh"
    script_path.write_text(script)
    script_path.chmod(script_path.stat().st_mode | stat.S_IXUSR)

    def run(*, members=None, live=None, fail=None, pending=False,
            valid_network=True, sections=None, reload_effect="converge", nft_shape=None):
        state = {
            "members": members if members is not None else ["wan", "wan6", "wwan"],
            "original_members": members if members is not None else ["wan", "wan6", "wwan"],
            "live_devices": live or [], "device": "phy1-sta0", "fail": fail,
            "pending": pending, "valid_network": valid_network,
            "sections": sections or {"cfg02": "lan", "cfg03": "wan"},
            "reload_count": 0,
            "reload_effect": reload_effect, "nft_shape": nft_shape,
        }
        state_path.write_text(json.dumps(state))
        log_path.write_text("")
        env = os.environ.copy()
        env.update(PATH=str(bin_dir) + ":" + env["PATH"], DOUBLE_STATE=str(state_path),
                   DOUBLE_LOG=str(log_path), DOUBLE_CONFIG=str(config))
        result = subprocess.run(["sh", str(script_path)], env=env, text=True,
                                capture_output=True, timeout=10)
        commands = log_path.read_text().splitlines()
        result.commands = commands  # type: ignore[attr-defined]
        return result, json.loads(state_path.read_text()), commands

    return run


def test_success_checks_before_commit_and_verifies_both_live_chains(router):
    result, state, commands = router(members=["wan", "wwan"], live=[])
    assert result.returncode == 0, result.stderr
    assert "wwan2" in state["members"]
    assert "phy1-sta0" in state["live_devices"]
    assert commands.index("fw4 check") < commands.index("uci commit firewall")
    assert commands.index("uci commit firewall") < commands.index("firewall-reload reload")
    assert sum(c.startswith("nft list chain inet fw4 accept_to_wan") for c in commands) >= 1
    assert sum(c.startswith("nft list chain inet fw4 srcnat") for c in commands) >= 1
    assert "WAN_MEMBERSHIP_CHANGED" in result.stdout


def test_existing_membership_repairs_live_drift(router):
    result, state, commands = router(members=["wan", "wwan2"], live=[])
    assert result.returncode == 0, result.stderr
    assert state["members"].count("wwan2") == 1
    assert "phy1-sta0" in state["live_devices"]
    assert not any(c.startswith("uci add_list") for c in commands)
    assert "firewall-reload reload" in commands
    assert "WAN_LIVE_CONVERGED" in result.stdout


def test_already_converged_is_idempotent_and_still_checks_live_rules(router):
    result, state, commands = router(members=["wan", "wwan2"], live=["phy1-sta0"])
    assert result.returncode == 0, result.stderr
    assert not any(c.startswith("uci add_list") for c in commands)
    assert not any(c == "uci commit firewall" for c in commands)
    assert not any(c.startswith("firewall-reload") for c in commands)
    assert sum(c.startswith("nft list chain") for c in commands) == 2
    assert "WAN_MEMBERSHIP_UNCHANGED" in result.stdout


def test_invalid_network_is_rejected_before_firewall_changes(router):
    result, _, commands = router(valid_network=False)
    assert result.returncode != 0
    assert not any(c.startswith(("uci add_list", "uci commit", "firewall-reload")) for c in commands)


def test_duplicate_wan_zone_is_rejected(router):
    result, _, commands = router(sections={"cfg01": "wan", "cfg02": "wan"})
    assert result.returncode != 0
    assert not any(c.startswith(("uci add_list", "uci commit", "firewall-reload")) for c in commands)


def test_fw4_check_failure_does_not_commit(router):
    result, state, commands = router(fail="check")
    assert result.returncode != 0
    assert "wwan2" not in state["members"]
    assert "uci commit firewall" not in commands
    assert not any(c.startswith("firewall-reload") for c in commands)


def test_reload_failure_rolls_back_and_verifies_old_live_state(router):
    result, state, commands = router(fail="reload")
    assert result.returncode != 0
    assert "wwan2" not in state["members"]
    assert state["live_devices"] == []
    assert sum(c.startswith("firewall-reload reload") for c in commands) == 2
    assert "WAN_ROLLBACK_VERIFIED" in result.stdout, "\n".join(commands)


def test_rollback_reload_failure_has_explicit_recovery_diagnostic(router):
    result, state, commands = router(reload_effect="none", fail="second-reload")
    assert result.returncode != 0
    assert "wwan2" not in state["members"]
    assert "WAN_RECOVERY_FAILED" in result.stdout
    assert "WAN_ROLLBACK_VERIFIED" not in result.stdout


def test_rollback_copy_failure_has_explicit_recovery_diagnostic(router):
    result, state, commands = router(reload_effect="none", fail="cp-restore")
    assert result.returncode != 0
    assert "wwan2" in state["members"]
    assert sum(c.startswith("firewall-reload reload") for c in commands) == 1
    assert "WAN_RECOVERY_FAILED" in result.stdout
    assert "WAN_ROLLBACK_VERIFIED" not in result.stdout


def test_nft_interface_set_is_recognized(router):
    result, _, _ = router(members=["wan", "wwan2"], live=["phy1-sta0"], nft_shape="set")
    assert result.returncode == 0
    assert "WAN_MEMBERSHIP_UNCHANGED" in result.stdout


def test_nft_different_device_is_not_accepted(router):
    result, _, commands = router(members=["wan", "wwan2"], live=["phy1-sta0"], nft_shape="wrong-device")
    assert result.returncode == 0
    assert "WAN_LIVE_CONVERGED" in result.stdout
    assert "firewall-reload reload" in commands


def test_dirty_firewall_changes_are_rejected(router):
    result, _, commands = router(pending=True)
    assert result.returncode != 0
    assert not any(c.startswith(("uci add_list", "firewall-reload")) for c in commands)


def test_successful_reload_with_missing_live_rule_also_rolls_back(router):
    result, state, commands = router(reload_effect="none")
    assert result.returncode != 0
    assert "wwan2" not in state["members"]
    assert sum(c.startswith("firewall-reload reload") for c in commands) == 2
    assert "WAN_ROLLBACK_VERIFIED" in result.stdout
