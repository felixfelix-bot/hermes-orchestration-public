"""t_761e65be regression tests: the pricing health check must assert the env
gates the running router actually READS, and must stay in lockstep with the
deploy-time assertion list in roles/29-live-router.

Background: the check used to assert DEEPINFRA_QUOTA_PRESSURE_ENABLED /
OPENROUTER_QUOTA_PRESSURE_ENABLED, but live_router.py branches on the
*_CREDIT_PRESSURE_ENABLED spellings for those two providers — the QUOTA lines
in pricing-phase-d.conf were inert, so the check printed [OK] while the real
credit-pressure gates could be off (false green).

Delivery convention (fleet-wide, same as state/manager/scripts/kalman-retune.sh
and the fleet-load-imbalance / ngit-ci-work-watch jobs): a clean monitor is
SILENT and exits 0. The check used to print 14 "[OK] ..." lines and deliver
them to the operator's Signal group every 10 minutes (~144 identical green
pings/day). Silence is stdout-only: exit 0 on healthy and non-zero on failure
are load-bearing for the monitor-hygiene invariant
(scripts/governance/monitor_hygiene_check.py reads the executions DB status).

Dead-token guard: SPEND_CAP_METERED was asserted purely for "deploy-contract
parity" — no code reads it (the global metered cap was deactivated by operator
override 2026-09-08; _check_global_spend_cap in zai_proxy.py always allows).
The operator directive is that a market-based router never carries a spend
kill-switch, so the token is deleted end-to-end and must stay dead.
"""
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
HEALTH_CHECK = ROOT / "state" / "manager" / "scripts" / "pricing-health-check.py"
ROLE_DEFAULTS = ROOT / "roles" / "29-live-router" / "defaults" / "main.yml"
ROUTER_SRC = ROOT / "scripts" / "engine" / "src" / "live_router.py"
DROPIN_DIR = ROOT / "systemd" / "zai-proxy.service.d"
STATE_DROPIN = ROOT / "state" / "systemd" / "zai-proxy.service.d"


@pytest.fixture(autouse=True)
def _isolate_pricing_health_state(tmp_path, monkeypatch):
    """Keep the check's edge-trigger state out of the live ~/.hermes/bot dir.

    The script keeps state for its transition gate; without this every run of
    the in-process main() tests would read/write the operator's live state file
    (and leak state between tests). Emitted by t_e7c5d5534f00.
    """
    monkeypatch.setenv("PRICING_HEALTH_STATE_FILE",
                       str(tmp_path / "pricing-health.state"))

# Gate names with no reader anywhere in the fleet code (deleted by t_761e65be;
# these tests keep them dead). SPEND_CAP_METERED joins them: the global metered
# spend cap was deactivated 2026-09-08 and the value is not read by any code.
INERT_GATE_NAMES = (
    "OPENROUTER_QUOTA_PRESSURE_ENABLED",
    "DEEPINFRA_QUOTA_PRESSURE_ENABLED",
    "ROUTSTR_QUOTA_PRESSURE_ENABLED",
    "ROUTSTRD_QUOTA_PRESSURE_ENABLED",
    "SPEND_CAP_METERED",
)


def load_health_check():
    spec = importlib.util.spec_from_file_location("pricing_health_check", HEALTH_CHECK)
    assert spec and spec.loader, f"cannot load {HEALTH_CHECK}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def role_expected_env():
    """The authoritative gate list asserted on every role 29 converge."""
    text = ROLE_DEFAULTS.read_text()
    block = re.search(r"^router_proxy_expected_env:\n((?:[ \t]+- \S.*\n)+)", text, re.M)
    assert block, "router_proxy_expected_env list not found in role defaults"
    return [ln.strip()[2:].strip() for ln in block.group(1).strip().splitlines()]


def expected_gate_pairs():
    return dict(item.split("=", 1) for item in role_expected_env())


def test_gate_list_matches_role_expected_env():
    """Both directions: no gate that only one of the two lists asserts."""
    assert load_health_check().REQUIRED_GATES == expected_gate_pairs()


def test_pressure_gates_are_read_by_the_router():
    """Every *_PRESSURE_ENABLED gate the check asserts must have a reader in
    live_router.py — otherwise the check can be green while the gate is off."""
    src = ROUTER_SRC.read_text()
    for name in load_health_check().REQUIRED_GATES:
        if name.endswith("_PRESSURE_ENABLED"):
            assert f'os.environ.get("{name}"' in src, (
                f"{name} is asserted by the health check but live_router.py "
                "never reads it (false-green risk)")


def test_inert_gate_names_stay_out_of_the_dropins():
    for conf in sorted(DROPIN_DIR.glob("*.conf")):
        for line in conf.read_text().splitlines():
            if line.strip().startswith("Environment="):
                for name in INERT_GATE_NAMES:
                    assert name not in line, (
                        f"{conf.name} sets inert {name} (no reader anywhere)")


def test_health_check_file_has_no_inert_names():
    for name in INERT_GATE_NAMES:
        assert name not in HEALTH_CHECK.read_text()


# ── dead-token guard: SPEND_CAP_METERED is deleted end-to-end ──────────────

def test_spend_cap_metered_is_not_asserted_for_parity():
    """Nothing is asserted that no code reads: the operator directive is that a
    market-based router never carries a spend kill-switch."""
    assert "SPEND_CAP_METERED" not in load_health_check().REQUIRED_GATES


def test_spend_cap_metered_deleted_end_to_end():
    """The dead token used to surface in four asserted places: the health
    check's REQUIRED_GATES, the role-29 gate list, and both mirrored drop-ins
    (as an Environment= line). Check the ASSERTED lists, not raw text —
    explanatory comments naming the removed token are intentional remnants."""
    assert "SPEND_CAP_METERED=" not in role_expected_env()
    assert "SPEND_CAP_METERED" not in load_health_check().REQUIRED_GATES
    for conf in (DROPIN_DIR / "spend-cap.conf", STATE_DROPIN / "spend-cap.conf"):
        for line in conf.read_text().splitlines():
            if line.strip().startswith("Environment="):
                assert "SPEND_CAP_METERED" not in line, (
                    f"{conf.name} still sets SPEND_CAP_METERED (no reader)")


DROPIN_MIRRORS = {
    "systemd": DROPIN_DIR / "spend-cap.conf",
    "state": STATE_DROPIN / "spend-cap.conf",
}


def declared_env(conf):
    """Environment= entries a drop-in actually DECLARES, as {name: value}.

    Parses the systemd directives and ignores comments: the earlier raw-text
    form of this test passed on the comment spelling "SPEND_CAP_MANAGER/WORKER"
    alone, so it did not pin that a real Environment= line exists (NIT-5).
    """
    declared = {}
    for line in conf.read_text().splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or not stripped.startswith("Environment="):
            continue
        for entry in stripped[len("Environment="):].split():
            name, _, value = entry.partition("=")
            if name:
                declared[name] = value
    return declared


def test_display_tier_caps_survive_the_dropin_cleanup():
    """SPEND_CAP_MANAGER/WORKER are read by zai_proxy.py for the /spend echo —
    only the dead METERED line may be removed from the drop-in.

    Pins the DECLARED Environment= lines (comments ignored) in BOTH mirrored
    drop-ins; the raw-text form this replaces was satisfied by the comment
    alone and never looked at systemd/zai-proxy.service.d (NIT-5).
    """
    for label, conf in DROPIN_MIRRORS.items():
        declared = declared_env(conf)
        for name in ("SPEND_CAP_MANAGER", "SPEND_CAP_WORKER"):
            assert declared.get(name), (
                f"{label} drop-in {conf.name} no longer declares a non-empty "
                f"Environment={name}= line (read by zai_proxy.py for the "
                "/spend caps echo)")


# ── behavior: check_env_vars must FAIL when a gate is missing ─────────────


class FakeRun:
    """subprocess.run double: scripted responses keyed by argv prefix."""

    def __init__(self, responses):
        self.responses = [(list(p), out) for p, out in responses]
        self.calls = []

    def __call__(self, cmd, **kwargs):
        cmd = list(cmd)
        self.calls.append(cmd)
        for prefix, out in self.responses:
            if cmd[: len(prefix)] == prefix:
                return SimpleNamespace(returncode=0, stdout=out, stderr="")
        raise AssertionError(f"unexpected subprocess.run({cmd})")


def _run_check_env_vars(monkeypatch, environ_entries):
    """Run check_env_vars against a fake proxy pid whose /proc environ is
    built from ``environ_entries`` (pre-formatted ``KEY=value`` strings)."""
    phc = load_health_check()
    environ = "\x00".join(environ_entries) + "\x00"
    fake = FakeRun([
        (["systemctl", "--user", "show", "zai-proxy.service"], "0\n"),  # no MainPID
        (["pgrep", "-f", "zai_proxy.py"], "4242\n"),
        (["cat", "/proc/4242/environ"], environ),
    ])
    monkeypatch.setattr(phc.subprocess, "run", fake)
    ok, lines = phc.check_env_vars()
    return ok, "\n".join(lines)


# Names the router reads that are deliberately NOT asserted yet — pinned so
# the blindness is explicit, not accidental (review round 1, finding 5).
ROLLOUT_PENDING = {"TELNYX_CREDIT_PRESSURE_ENABLED"}

# Names the router reads that are deliberately NOT asserted, ever: opt-in kill
# switches whose shipped/live default is FALSE, so asserting =true would be
# wrong. Declared (name -> one-line reason) so a router-read gate can never be
# silently unclassified (MINOR-4, review round 1 of pr/monitor-silent-on-green).
OPT_IN_GATES = {
    "OLLAMA_EXTRA_USAGE_ENABLED": (
        "opt-in extra-usage multiplier: live_router.py:101 defaults it to "
        "false (regime always 'included'); asserting =true would flip routing"
    ),
    "OLLAMA_THROTTLE_ENABLED": (
        "opt-in RP-5 proactive throttling: live_router.py:178 defaults it to "
        "false and no drop-in or role sets it (superseded by RP-PRICING)"
    ),
}


def router_read_env_names():
    """Every env name live_router.py reads at import time."""
    return set(re.findall(r'os\.environ\.get\("([A-Z0-9_]+)"', ROUTER_SRC.read_text()))


def router_read_gate_names():
    """The subset of router-read env names that are GATES (kill switches).

    Gate-shaped = the env var name ends in ``_ENABLED`` (``*_PRESSURE_ENABLED``,
    ``*_PRICING_ENABLED``, ``LIVE_ROUTER_DYNAMIC_RATES_ENABLED``, ...) or
    contains ``DYNAMIC_RATES``. Suffix-matching on the three historical spellings
    was the original blind spot: a gate named any other way (e.g.
    OLLAMA_EXTRA_USAGE_ENABLED) fell through unnoticed, so the match is now on
    the SHAPE of a kill switch, not on a hard-coded list of suffixes.
    """
    return {n for n in router_read_env_names()
            if n.endswith("_ENABLED") or "DYNAMIC_RATES" in n}


def test_every_router_read_pricing_gate_is_asserted_or_declared():
    """No silent blindness: every gate the router reads lands in EXACTLY ONE of
    REQUIRED_GATES / ROLLOUT_PENDING / OPT_IN_GATES."""
    phc = load_health_check()
    for name in router_read_gate_names():
        assert name in phc.REQUIRED_GATES or name in ROLLOUT_PENDING or name in OPT_IN_GATES, (
            f"live_router.py reads {name} but the health check neither "
            "asserts it nor declares it rollout-pending/opt-in")


def test_gate_classification_sets_are_disjoint():
    """A gate has ONE classification. Overlap would let a name sit in
    OPT_IN_GATES (never asserted) while looking asserted elsewhere."""
    phc = load_health_check()
    assert not set(phc.REQUIRED_GATES) & ROLLOUT_PENDING
    assert not set(phc.REQUIRED_GATES) & set(OPT_IN_GATES)
    assert not ROLLOUT_PENDING & set(OPT_IN_GATES)


def test_ollama_extra_usage_enabled_is_declared_opt_in():
    """MINOR-4: OLLAMA_EXTRA_USAGE_ENABLED is read by live_router.py:101
    (default false) and set in state/systemd/zai-proxy.service.d/env-features.conf
    yet matched none of the asserted gate spellings. It must be DECLARED as an
    opt-in gate, not silently skipped — its polarity is the inverse of the
    asserted gates, so asserting =true would be wrong."""
    assert "OLLAMA_EXTRA_USAGE_ENABLED" in router_read_gate_names()
    assert "OLLAMA_EXTRA_USAGE_ENABLED" in OPT_IN_GATES
    assert OPT_IN_GATES["OLLAMA_EXTRA_USAGE_ENABLED"].strip()


def test_asserted_gates_all_have_readers():
    """Every asserted gate must be read by the router. The deploy-contract
    exemption list is gone: an asserted-but-unread gate is a false green."""
    phc = load_health_check()
    readers = router_read_env_names()
    for name in phc.REQUIRED_GATES:
        assert name in readers, (
            f"{name} is asserted by the health check but nothing in "
            "live_router.py reads it (false-green risk)")


def test_check_env_vars_exact_match_not_prefix(monkeypatch):
    """A longer value must NOT satisfy a shorter expectation (review round 1,
    finding 6): PER_MODEL_PRICING_ENABLED=truex must not match ...=true."""
    entries = [f"{k}={v}" for k, v in expected_gate_pairs().items()
               if k != "PER_MODEL_PRICING_ENABLED"] + ["PER_MODEL_PRICING_ENABLED=truex"]
    ok, out = _run_check_env_vars(monkeypatch, entries)
    assert ok is False
    assert "[MISSING] PER_MODEL_PRICING_ENABLED=true" in out


def test_check_env_vars_fails_when_credit_gates_missing(monkeypatch):
    """The t_761e65be scenario: old QUOTA spellings present, CREDIT gates
    absent — the check MUST fail here (the old one printed [OK])."""
    env = [
        "PER_MODEL_PRICING_ENABLED=true",
        "LIVE_ROUTER_DYNAMIC_RATES_ENABLED=true",
        "OLLAMA_QUOTA_PRESSURE_ENABLED=true",
        "ZAI_QUOTA_PRESSURE_ENABLED=true",
        "PPQ_QUOTA_PRESSURE_ENABLED=true",
        # the two inert spellings the old check asserted instead:
        "OPENROUTER_QUOTA_PRESSURE_ENABLED=true",
        "DEEPINFRA_QUOTA_PRESSURE_ENABLED=true",
    ]
    ok, out = _run_check_env_vars(monkeypatch, env)
    assert ok is False
    assert "[MISSING] OPENROUTER_CREDIT_PRESSURE_ENABLED=true" in out
    assert "[MISSING] DEEPINFRA_CREDIT_PRESSURE_ENABLED=true" in out
    assert out.count("[OK]") == 5  # everything else really is present


def test_check_env_vars_passes_when_all_gates_present(monkeypatch):
    ok, out = _run_check_env_vars(
        monkeypatch, [f"{k}={v}" for k, v in expected_gate_pairs().items()])
    assert ok is True
    assert "[MISSING]" not in out
    assert out.count("[OK]") == len(role_expected_env())


def test_pid_resolution_prefers_systemd_mainpid(monkeypatch):
    """pgrep -f substring-matches any cmdline mentioning zai_proxy.py (an
    operator grep, the wrapper that launched this check); MainPID must win."""
    phc = load_health_check()
    environ = "\x00".join(f"{k}={v}" for k, v in expected_gate_pairs().items()) + "\x00"
    fake = FakeRun([
        (["systemctl", "--user", "show", "zai-proxy.service"], "31337\n"),
        (["cat", "/proc/31337/environ"], environ),
    ])
    monkeypatch.setattr(phc.subprocess, "run", fake)
    assert phc.check_env_vars()[0] is True
    assert not [c for c in fake.calls if c[:1] == ["pgrep"]], (
        "pgrep must not be consulted when a live MainPID exists")


# ── delivery convention: silent + exit 0 when clean, loud + exit 1 on fail ──

def _healthy_responses(environ_entries, journal_err="", journal_all="INFO ok\n"):
    """Scripted subprocess responses for one all-green health check run."""
    return [
        (["systemctl", "--user", "is-active", "zai-proxy.service"], "active\n"),
        (["curl"], '{"data":[{"id":"m1"},{"id":"m2"},{"id":"m3"}]}'),
        (["systemctl", "--user", "show", "zai-proxy.service"], "0\n"),
        (["pgrep", "-f", "zai_proxy.py"], "4242\n"),
        (["cat", "/proc/4242/environ"], "\x00".join(environ_entries) + "\x00"),
        (["journalctl", "--user", "-u", "zai-proxy.service",
          "--since", "5 min ago", "--no-pager", "-p", "err"], journal_err),
        (["journalctl", "--user", "-u", "zai-proxy.service",
          "--since", "5 min ago", "--no-pager"], journal_all),
    ]


def _run_main(monkeypatch, responses):
    phc = load_health_check()
    monkeypatch.setattr(phc.subprocess, "run", FakeRun(responses))
    return phc.main()


def test_main_is_silent_and_zero_when_healthy(monkeypatch, capsys):
    """The whole point: a clean run must print NOTHING (the job delivers stdout
    verbatim) while still exiting 0 for the monitor-hygiene invariant."""
    entries = [f"{k}={v}" for k, v in expected_gate_pairs().items()]
    rc = _run_main(monkeypatch, _healthy_responses(entries))
    out = capsys.readouterr().out
    assert rc == 0
    assert out == "", f"a healthy run must be silent, got: {out!r}"


def test_main_is_loud_and_one_when_a_gate_is_missing(monkeypatch, capsys):
    """A real failure still delivers: full detail on stdout and exit 1."""
    entries = [f"{k}={v}" for k, v in expected_gate_pairs().items()
               if k != "OPENROUTER_CREDIT_PRESSURE_ENABLED"]
    rc = _run_main(monkeypatch, _healthy_responses(entries))
    out = capsys.readouterr().out
    assert rc == 1
    assert "[MISSING] OPENROUTER_CREDIT_PRESSURE_ENABLED=true" in out
    assert "VERDICT: 1 CHECK(S) FAILED" in out
    # full detail — the green lines are delivered too, not just the failure
    assert out.count("[OK]") >= 5


def test_main_is_loud_and_one_when_journal_errors_spike(monkeypatch, capsys):
    """>2 error lines in the last 5 min is still a failure (behaviour kept)."""
    entries = [f"{k}={v}" for k, v in expected_gate_pairs().items()]
    spike = "boom one\nboom two\nboom three\nboom four\n"
    rc = _run_main(monkeypatch, _healthy_responses(entries, journal_err=spike))
    out = capsys.readouterr().out
    assert rc == 1
    assert "[WARN] 4 error lines in last 5 min:" in out


def test_main_survives_a_raising_check_and_still_prints_detail(monkeypatch, capsys):
    """reviewer MINOR-2 — a raising check must not swallow accumulated detail.

    check_service_active / check_journal_errors / check_429_rate have no
    try/except, so a missing systemctl/journalctl binary raises
    FileNotFoundError. The pre-accumulation code printed each line as it went;
    the accumulating rewrite must not let that exception discard every
    diagnostic gathered so far. Expected: the crash becomes an explicit
    failure line, earlier detail is still delivered, exit code stays non-zero.
    """
    phc = load_health_check()

    def ok_service():
        return True, ["[OK] systemd service active"]

    def ok_proxy():
        return True, ["[OK] proxy up"]

    def check_env_vars():  # named like the real check: main() reports __name__
        raise RuntimeError("boom-env")

    def ok_journal():
        return True, ["[OK] 0 errors in last 5 min"]

    def ok_429():
        return True, ["[OK] 0 429s in last 5 min"]

    monkeypatch.setattr(phc, "check_service_active", ok_service)
    monkeypatch.setattr(phc, "check_proxy_up", ok_proxy)
    monkeypatch.setattr(phc, "check_env_vars", check_env_vars)
    monkeypatch.setattr(phc, "check_journal_errors", ok_journal)
    monkeypatch.setattr(phc, "check_429_rate", ok_429)

    rc = phc.main()
    out = capsys.readouterr().out

    assert rc == 1, "a crashing check is a failure, never a healthy exit"
    # detail gathered BEFORE the raising check is still delivered
    assert "[OK] proxy up" in out, f"accumulated detail was swallowed: {out!r}"
    # the crash is reported as an explicit failure line
    assert "[FAIL] check_env_vars raised: boom-env" in out
    assert "VERDICT: 1 CHECK(S) FAILED" in out
    # checks after the raising one still run and contribute
    assert "[OK] 0 429s in last 5 min" in out


def test_main_is_loud_and_one_when_proxy_is_down(monkeypatch, capsys):
    """A dead proxy is loud, not silent."""
    entries = [f"{k}={v}" for k, v in expected_gate_pairs().items()]
    responses = _healthy_responses(entries)
    responses[0] = (["systemctl", "--user", "is-active", "zai-proxy.service"], "inactive\n")
    responses[1] = (["pgrep", "-f", "zai_proxy.py"], "")
    rc = _run_main(monkeypatch, responses)
    out = capsys.readouterr().out
    assert rc == 1
    assert "[FAIL] No zai_proxy process found (systemd or raw)" in out


# ── exit-code contract: the module tail must convert main()'s value into the
#    PROCESS exit code ───────────────────────────────────────────────────────
#
# Review rounds 1 and 2 of pr/monitor-silent-on-green both raised the same gap:
# `if __name__ == "__main__": sys.exit(main())` — the tail that actually turns
# main()'s 0/1 into the process exit status — was pinned by NO test. Every other
# test in this file calls phc.main() in-process, so a tail rewritten to a bare
# `main()` (no sys.exit) still showed a completely green suite.
#
# Why that is the false-green class AGENTS.md calls out ("Void != green"): the
# cron runner reads EMPTY stdout + exit 0 as success, and the monitors-of-
# monitors invariant (scripts/governance/monitor_hygiene_check.py) reads the
# executions DB status. With a bare `main()` tail a failing run would print its
# failure text, exit 0, and still record `completed` — the operator gets noise
# while the monitor is believed healthy.
#
# These tests therefore execute the module AS __MAIN__ in a subprocess, so the
# tail is on the hook. A fake-bin PATH shim makes the run hermetic (no live
# proxy, no systemd, no journalctl needed) and injects failure through a broken
# `curl` — the same injector the branch's own hand-run evidence used, so the
# script itself needs no test seam.

_SHIM_DISPATCH = r'''#!{python}
"""Hermetic stand-ins for every external command pricing-health-check.py shells out to."""
import json
import os
import sys

cfg = json.load(open(os.environ["PHC_SHIM_CONFIG"]))
name = os.path.basename(sys.argv[0])
args = sys.argv[1:]

if name == "systemctl":
    # is-active -> active ; show -p MainPID --value -> 4242
    sys.stdout.write("active\n" if "is-active" in args else "4242\n")
elif name == "pgrep":
    sys.stdout.write("4242\n")
elif name == "cat":
    # /proc/<pid>/environ: NUL-joined, exactly like the real file
    sys.stdout.write("\0".join(cfg["environ"]) + "\0")
elif name == "curl":
    if cfg["curl_rc"] != 0:
        sys.exit(cfg["curl_rc"])
    sys.stdout.write(cfg["models"])
elif name == "journalctl":
    sys.stdout.write(cfg["journal_err"] if ("-p" in args and "err" in args)
                     else cfg["journal_all"])
else:
    raise SystemExit("unexpected shim invoked as " + name)
'''


def _make_shim_bin(tmp_path, environ_entries, curl_rc=0,
                   models='{"data":[{"id":"m1"},{"id":"m2"},{"id":"m3"}]}',
                   journal_err="", journal_all="INFO ok\n"):
    """Build a fake-bin PATH shim + return the env for one hermetic run.

    Nothing real is consulted: systemctl / pgrep / cat / curl / journalctl all
    resolve inside ``fakebin``, so the run cannot depend on this box's live
    proxy, systemd unit, or journal. ``curl_rc != 0`` is the failure injector
    (broken curl) and needs no change to the script under test.
    """
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    shim = bindir / "_shim"
    shim.write_text(_SHIM_DISPATCH.format(python=sys.executable))
    shim.chmod(0o755)
    for name in ("systemctl", "pgrep", "cat", "curl", "journalctl"):
        (bindir / name).symlink_to(shim.name)   # argv[0] keeps the fake name

    cfg = tmp_path / "shim.json"
    cfg.write_text(json.dumps({
        "environ": list(environ_entries),
        "curl_rc": curl_rc,
        "models": models,
        "journal_err": journal_err,
        "journal_all": journal_all,
    }))

    env = dict(os.environ)
    env["PATH"] = str(bindir)      # ONLY the shim: nothing real can leak in
    env["PHC_SHIM_CONFIG"] = str(cfg)
    return env


def _run_module_as_main(tmp_path, **kwargs):
    """Execute pricing-health-check.py as __main__; return the CompletedProcess."""
    return subprocess.run(
        [sys.executable, str(HEALTH_CHECK)],
        capture_output=True, text=True, timeout=60,
        env=_make_shim_bin(tmp_path, **kwargs),
    )


def test_module_as_main_is_silent_and_exits_zero_when_healthy(tmp_path):
    """Run as __main__ on a healthy fixture: stdout EMPTY and process rc == 0.

    Pins the GREEN half of the delivery contract (empty stdout + exit 0 ==
    success in the executions DB), i.e. a clean tick still records `completed`.

    Careful with what this case is sensitive to: on its own it does NOT catch a
    bare-`main()` tail, because a healthy run prints nothing and exits 0 either
    way. The discriminating assertion for the tail is the `returncode != 0` in
    the failing-fixture case below (proven by mutation m1). Both halves are
    needed — this one would catch the opposite break (a tail that fails a
    healthy run), which mutation m2 demonstrates.
    """
    entries = [f"{k}={v}" for k, v in expected_gate_pairs().items()]
    proc = _run_module_as_main(tmp_path, environ_entries=entries)
    assert proc.returncode == 0, f"rc={proc.returncode}\n{proc.stdout}{proc.stderr}"
    assert proc.stdout == "", f"a healthy run must be silent, got: {proc.stdout!r}"


def test_module_as_main_is_loud_and_exits_nonzero_when_failing(tmp_path):
    """Run as __main__ with a broken curl: NON-EMPTY stdout and process rc != 0.

    This is the half that a bare-`main()` tail silently breaks: the detail would
    still be printed, but the process would exit 0 and the cron runner would
    record the failing tick as `completed`.
    """
    entries = [f"{k}={v}" for k, v in expected_gate_pairs().items()]
    proc = _run_module_as_main(tmp_path, environ_entries=entries, curl_rc=7)
    assert proc.returncode != 0, (
        f"a failing run MUST exit non-zero (else the cron status is a false "
        f"green); got rc={proc.returncode} with stdout {proc.stdout!r}")
    assert proc.stdout.strip(), "a failing run must deliver its detail on stdout"
    assert "[FAIL] Proxy unreachable: curl exit 7" in proc.stdout
    assert "VERDICT: 1 CHECK(S) FAILED" in proc.stdout
