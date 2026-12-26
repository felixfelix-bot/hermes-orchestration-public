"""Tests for scripts/fleet/provider_lane_guard.py (gateway-model serviceability).

History of the noise this guard produced, and what each regression cost:

2026-10-10 #1: the guard paged with

    primary 'tier/manager-min' returned HTTP 0 via http://127.0.0.1:9099

on a router that was SERVING — the same probe answered HTTP 200, just slowly
(14s/19s/30s/72s observed). `probe()` collapsed every failure into the integer
0, so a *timeout* was reported as a refusal, with the wrong remedy attached.

2026-10-10 #2: the guard re-sent an unchanged condition every 15 minutes for as
long as the router stayed degraded (96x/day trains the operator to ignore it).

2026-10-11 #3 (this change) — the exit-code framing bug. The cron job is
`no_agent`, so the scheduler reads the script's exit status:

    exit != 0                    -> framed and delivered as
                                    "Cron provider-lane-guard failed: Script
                                     exited with code 1 stdout: ..."
    exit 0 + non-empty stdout    -> stdout delivered verbatim, as a normal msg
    exit 0 + empty stdout        -> silent

The guard returned 1 for a legitimate *status bulletin* ("nothing serviceable,
here is the tried chain"), and the scheduler therefore dressed a normal status
report up as a script failure. A status bulletin must go out as stdout on
exit 0; only genuine internal breakage (unreadable config, unexpected
exception) may exit non-zero.

The same change fixes the second half of the dedup defect: `_signature()` keyed
on the full tried/fallback list, which varies run to run (the router shuffles
its last-resort lanes), so a stored signature never matched the next one and
suppression never engaged. The signature now keys on the PRIMARY model's
condition (kind+code) plus whether anything served.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location(
    "provider_lane_guard", HERE.parent / "scripts" / "fleet" / "provider_lane_guard.py")
plg = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = plg
SPEC.loader.exec_module(plg)

CFG = """\
model:
  default: deepseek/deepseek-flash
fallback_providers:
  - model: glm-5.3
  - model: kimi-k2.7-code
  - model: deepseek/deepseek-flash
"""

# A DIFFERENT fallback chain for the SAME primary. Used to prove that the
# signature no longer keys on the tried/fallback list, which varies run to run.
CFG_ALT = """\
model:
  default: deepseek/deepseek-flash
fallback_providers:
  - model: tencent/hy4-preview
  - model: kimi-k2.7-code
"""

CFG_NO_PRIMARY = """\
fallback_providers:
  - model: glm-5.3
"""


def _write_cfg(tmp_path, text=CFG, name="config.yaml"):
    p = tmp_path / name
    p.write_text(text)
    return str(p)


def _cfg(tmp_path):
    return _write_cfg(tmp_path)


def _state(tmp_path):
    return str(tmp_path / "state.json")


def _argv(tmp_path, *extra):
    return ["--config", _cfg(tmp_path), "--state", _state(tmp_path), *extra]


def _argv_for(tmp_path, *extra, config=None):
    return ["--config", config or _cfg(tmp_path), "--state", _state(tmp_path), *extra]


def _served():
    return plg.Probe(plg.SERVED, code=200, elapsed=0.4)


def _timeout():
    return plg.Probe(plg.TIMEOUT, elapsed=20.0)


def _http(code):
    return plg.Probe(plg.HTTP_ERROR, code=code, elapsed=0.2)


# --------------------------------------------------------------------- basics
def test_load_chain(tmp_path):
    primary, fbs = plg.load_chain(_cfg(tmp_path))
    assert primary == "deepseek/deepseek-flash"
    assert fbs == ["glm-5.3", "kimi-k2.7-code"]  # dedup drops the duplicate primary


def test_dry_run(capsys, tmp_path):
    rc = plg.main(["--dry-run", "--config", _cfg(tmp_path)])
    assert rc == 0
    assert "primary=deepseek/deepseek-flash" in capsys.readouterr().out


# --------------------------------------------- a slow serve is not a breakage
def test_default_timeout_tolerates_the_last_resort_cascade():
    """The router legitimately answers in 70s+ when its pool is priced out.

    A 20s timeout turned that into a page (2026-10-10). The gateway itself
    tolerates `gateway_timeout: 600`, so the guard must be far more patient
    than 20s before it calls a served model unserviceable.
    """
    ns = plg.build_parser().parse_args([])
    assert ns.timeout >= 90, f"default timeout {ns.timeout}s is too tight"
    assert ns.deadline >= ns.timeout, "deadline must at least allow one probe"


def test_timeout_is_reported_as_a_timeout_not_http_0(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(plg, "probe", lambda router, model, timeout: _timeout())
    rc = plg.main(_argv(tmp_path))
    out = capsys.readouterr().out
    assert "timed out" in out
    assert "HTTP 0" not in out          # the misleading 2026-10-10 wording
    assert rc == 0                      # a bulletin, not a script failure


def test_unreachable_is_distinguished_from_timeout(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(
        plg, "probe",
        lambda router, model, timeout: plg.Probe(plg.UNREACHABLE, detail="Connection refused"))
    rc = plg.main(_argv(tmp_path))
    out = capsys.readouterr().out
    assert "unreachable" in out
    assert "timed out" not in out
    assert rc == 0


# ---------------------------------------- exit-code framing (2026-10-11 #3)
# The no_agent scheduler frames ANY non-zero exit as "Cron <name> failed".
# A status bulletin must therefore ride stdout on exit 0.
def test_primary_ok_is_silent(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(plg, "probe", lambda router, model, timeout: _served())
    assert plg.main(_argv(tmp_path)) == 0
    assert capsys.readouterr().out.strip() == ""


def test_healthy_primary_costs_exactly_one_probe(monkeypatch, tmp_path):
    """Don't burn the deadline on fallbacks the primary made unnecessary."""
    calls = []

    def counting(router, model, timeout):
        calls.append(model)
        return _served()

    monkeypatch.setattr(plg, "probe", counting)
    assert plg.main(_argv(tmp_path)) == 0
    assert calls == ["deepseek/deepseek-flash"]


def test_nothing_serviceable_prints_a_bulletin_and_exits_zero(monkeypatch, tmp_path, capsys):
    """(a) The whole point: a real outage is NEWS, not a script FAILURE.

    Exit 0 with non-empty stdout is the only shape the no_agent scheduler
    delivers verbatim. A non-zero exit would be reframed as
    "Cron provider-lane-guard failed: Script exited with code 1".
    """
    monkeypatch.setattr(plg, "probe", lambda router, model, timeout: _http(503))
    rc = plg.main(_argv(tmp_path))
    out = capsys.readouterr().out
    assert rc == 0, "a status bulletin must not masquerade as a script failure"
    assert out.strip(), "and it must still say something"
    assert "NO configured model is serviceable" in out


def test_degraded_but_serving_is_silent_and_exits_zero(monkeypatch, tmp_path, capsys):
    """(c) The router's last-resort cascade is DESIGNED behaviour.

    When the primary is degraded but a fallback still answers, the gateway can
    still serve. Paging on that is the noise the operator is removing: stay
    silent, exit 0, deliver nothing.
    """
    def fake(router, model, timeout):
        return _served() if model == "glm-5.3" else _http(503)

    monkeypatch.setattr(plg, "probe", fake)
    rc = plg.main(_argv(tmp_path))
    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip() == "", f"degraded-but-serving must be silent, got: {out!r}"


def test_degraded_but_serving_does_not_write_a_breakage_signature(monkeypatch, tmp_path, capsys):
    """A silent serve must not look like a delivered outage afterwards."""
    import json

    def fake(router, model, timeout):
        return _served() if model == "glm-5.3" else _http(503)

    monkeypatch.setattr(plg, "probe", fake)
    assert plg.main(_argv(tmp_path)) == 0
    capsys.readouterr()
    # Nothing was paged, so nothing was suppressed either: a real outage next
    # must still page.
    monkeypatch.setattr(plg, "probe", lambda router, model, timeout: _http(503))
    assert plg.main(_argv(tmp_path)) == 0
    assert "NO configured model is serviceable" in capsys.readouterr().out
    state = json.load(open(_state(tmp_path)))
    assert state["signature"] == "primary=deepseek/deepseek-flash:http_error503 served=false"


def test_unprobed_models_are_never_declared_unserviceable(monkeypatch, tmp_path, capsys):
    """A model we ran out of budget for was not shown to be broken.

    Claiming "NO configured model is serviceable" from models we never probed
    is how the guard talks itself into a false outage. Still a bulletin (exit
    0), still honest about the budget.
    """
    monkeypatch.setattr(plg, "probe", lambda router, model, timeout: _http(503))
    rc = plg.main(_argv(tmp_path, "--deadline", "0"))
    out = capsys.readouterr().out
    assert rc == 0
    assert "not probed" in out
    assert "NO configured model is serviceable" not in out


# -------------------------------------------- internal errors stay loud (e)
def test_missing_primary_model_is_a_loud_error(monkeypatch, tmp_path, capsys):
    """A config we cannot make sense of is breakage, not a status bulletin.

    Only genuine internal errors may exit non-zero (which the scheduler will
    then frame as "Cron ... failed" — correctly).
    """
    rc = plg.main(["--config", _write_cfg(tmp_path, CFG_NO_PRIMARY, "bad.yaml"),
                   "--state", _state(tmp_path)])
    out = capsys.readouterr().out
    assert rc != 0
    assert "no primary model" in out


def test_unexpected_exception_is_not_swallowed(monkeypatch, tmp_path, capsys):
    """Errors must surface, not be coerced to exit 0 to keep the pager quiet."""
    def boom(path):
        raise RuntimeError("config subsystem exploded")

    monkeypatch.setattr(plg, "load_chain", boom)
    with pytest.raises(RuntimeError):
        plg.main(_argv(tmp_path))


# ----------------------------------------------- repeat suppression (the pager)
def test_coarse_signature_keys_on_the_primary_condition():
    """The signature names the CONDITION, in one stable, coarse shape."""
    sig = plg._signature("tier/manager-min", _http(503), served=False)
    assert sig == "primary=tier/manager-min:http_error503 served=false"
    # A different primary condition is a different signature ...
    assert plg._signature("tier/manager-min", _timeout(), served=False) != sig
    assert plg._signature("tier/manager-min", _http(504), served=False) != sig
    assert plg._signature("tier/manager-min", _http(503), served=True) != sig


def test_signature_ignores_elapsed_seconds():
    """The message carries a live duration; that must not defeat suppression.

    Same failure at 20.0s then 21.0s is one condition, not two.
    """
    a = plg._signature("m", _http(503), served=False)
    b = plg._signature("m", plg.Probe(plg.HTTP_ERROR, code=503, elapsed=99.9), served=False)
    assert a == b


def test_repeated_unchanged_failure_is_suppressed(monkeypatch, tmp_path, capsys):
    """Second run of the SAME condition delivers nothing.

    This is the 2026-10-10 complaint: the router stayed degraded/cascading for
    hours and the guard re-sent the identical alarm every 15 minutes.
    """
    monkeypatch.setattr(plg, "probe", lambda router, model, timeout: _http(503))
    assert plg.main(_argv(tmp_path)) == 0
    first = capsys.readouterr().out
    assert "NO configured model is serviceable" in first

    assert plg.main(_argv(tmp_path)) == 0        # same condition -> silent
    assert capsys.readouterr().out.strip() == ""


def test_different_fallback_lists_same_primary_condition_are_suppressed(
        monkeypatch, tmp_path, capsys):
    """(b) The 2026-10-11 dedup defect, stated exactly.

    The stored signature was

        glm-5.2=503|kimi-k2.7-code=503|tencent/hy4-preview=503|tier/manager-min=503

    while the next run's tried-list differed, so the signature differed and the
    repeat paged. Two runs with different fallback sets but the same primary
    condition MUST hash the same and the second MUST be silenced.
    """
    monkeypatch.setattr(plg, "probe", lambda router, model, timeout: _http(503))
    st = _state(tmp_path)
    cfg_a = _write_cfg(tmp_path, CFG, "a.yaml")
    cfg_b = _write_cfg(tmp_path, CFG_ALT, "b.yaml")

    assert plg.main(["--config", cfg_a, "--state", st]) == 0
    assert "NO configured model is serviceable" in capsys.readouterr().out

    assert plg.main(["--config", cfg_b, "--state", st]) == 0
    assert capsys.readouterr().out.strip() == "", "a moved fallback list is not news"


def test_changed_failure_signature_re_alerts(monkeypatch, tmp_path, capsys):
    """A DIFFERENT failure is new information and must page again."""
    monkeypatch.setattr(plg, "probe", lambda router, model, timeout: _http(503))
    assert plg.main(_argv(tmp_path)) == 0
    capsys.readouterr()

    # Now the primary is merely timing out — a different condition.
    monkeypatch.setattr(plg, "probe", lambda router, model, timeout: _timeout())
    assert plg.main(_argv(tmp_path)) == 0
    assert "timed out" in capsys.readouterr().out


def test_re_alert_after_window(monkeypatch, tmp_path, capsys):
    """Suppression is not silence forever: re-page once the window lapses."""
    monkeypatch.setattr(plg, "probe", lambda router, model, timeout: _http(503))
    assert plg.main(_argv(tmp_path, "--re-alert-s", "0")) == 0
    capsys.readouterr()
    assert plg.main(_argv(tmp_path, "--re-alert-s", "0")) == 0   # window 0 -> always page
    assert "NO configured model is serviceable" in capsys.readouterr().out


def test_healthy_run_keeps_state_so_a_flap_does_not_re_page(monkeypatch, tmp_path, capsys):
    """Recovery must NOT wipe the signature (the fleet-visibility flap bug).

    A router that oscillates healthy/degraded would otherwise re-page as if the
    condition were brand new on every oscillation.
    """
    monkeypatch.setattr(plg, "probe", lambda router, model, timeout: _http(503))
    assert plg.main(_argv(tmp_path)) == 0
    capsys.readouterr()

    monkeypatch.setattr(plg, "probe", lambda router, model, timeout: _served())
    assert plg.main(_argv(tmp_path)) == 0
    capsys.readouterr()

    # Same condition as the first page, inside the window -> still suppressed.
    monkeypatch.setattr(plg, "probe", lambda router, model, timeout: _http(503))
    assert plg.main(_argv(tmp_path)) == 0
    assert capsys.readouterr().out.strip() == ""
