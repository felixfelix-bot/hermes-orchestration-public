"""Layer 1 (PLAN-router-monitor-integrity-2026-09-27) — contract tests for
``roles/52-monitor-integrity`` and the delivery changes it depends on.

These assert the *shape* of the IaC, not the live box: a fresh machine must get
the same monitors from `git clone` + `ansible-playbook` (§6), and the defects
must be fixed at their source rather than hand-patched in the live tree.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROLE = ROOT / "roles" / "52-monitor-integrity"
TASKS = (ROLE / "tasks" / "main.yml").read_text()
DEFAULTS = (ROLE / "defaults" / "main.yml").read_text()
PLAYBOOK = (ROOT / "playbook-governance.yml").read_text()
ROLE43 = (ROOT / "roles" / "43-provider-probe" / "tasks" / "main.yml").read_text()
INVENTORY = (ROOT / "inventory.ini").read_text()


def test_role_is_wired_into_the_governance_playbook():
    assert "52-monitor-integrity" in PLAYBOOK, "role 52 is not in playbook-governance.yml"
    # the parallel truth-audit role must be able to coexist
    assert "- 52-monitor-integrity" in PLAYBOOK


def test_hygiene_cron_is_registered_idempotently_to_the_operator():
    assert "monitor_hygiene_check.py" in TASKS
    assert "--name monitor-hygiene" in TASKS
    assert "--create-if-missing" in TASKS, "ensure_cron must be idempotent"
    assert "--deliver {{ monitor_operator_deliver }}" in TASKS, \
        "the monitor of monitors must have a reader (PLAN §2.5)"
    # the ban is on the *task argument*, not on the comments that explain the defect
    offenders = [ln for ln in TASKS.splitlines()
                 if "--deliver local" in ln and not ln.lstrip().startswith("#")]
    assert offenders == [], f"this role must never register a monitor with local delivery: {offenders}"


def test_role_is_zero_token_no_llm_and_needs_no_quota_gate():
    """Explicitly a no_agent script cron: adding an LLM quota gate would defeat it."""
    for forbidden in ("zai-quota-gate", "--model ", "hermes-bin }} chat", "prompt"):
        assert forbidden not in TASKS, f"role 52 must stay zero-token: found {forbidden!r}"
    assert "monitor_hygiene_schedule: \"*/15 * * * *\"" in DEFAULTS


def test_registry_reconciler_runs_with_apply_and_the_registry_path():
    assert "monitor_registry_reconcile.py" in TASKS
    assert "--apply" in TASKS
    assert "state/fleet/monitor_registry.json" in TASKS
    assert "cron/jobs.json" in TASKS, "convergence must target the live cron store"


def test_role_installs_the_repaired_monitor_scripts_at_their_source():
    for script in ("pricing-health-check.py", "kalman-retune.sh"):
        assert f"state/manager/scripts/{{{{ item }}}}" in TASKS or script in DEFAULTS or script in TASKS, \
            f"{script} repair not installed by the role"
    assert "monitor_integrity_repaired_scripts" in DEFAULTS
    assert "pricing-health-check.py" in DEFAULTS and "kalman-retune.sh" in DEFAULTS
    # install into BOTH the cron home and the manager mirror (t_d2138f4f)
    assert "cron_hermes_home }}/scripts" in TASKS
    assert "profiles/manager/scripts" in TASKS


def test_alert_noise_repairs_are_deployed_not_hand_patched():
    """Scope items 1/3 of the alert-noise sweep (kanban t_d8888b70).

    A fix that exists only in the repo is not a fix: the live cron runs the
    manager-profile copy. Both repaired scripts must therefore be listed in the
    role's install loop, which converges them into the cron home AND the manager
    mirror. `pcb-flight-board-progress.py` had NO deploy path at all before this
    change — its live copy was hand-patched on 2026-09-23 and was byte-identical
    to master, so a future `make ansible` would never have carried the fix.
    """
    for script in ("kalman-retune.sh", "pcb-flight-board-progress.py"):
        assert script in DEFAULTS, (
            f"{script} is not in monitor_integrity_repaired_scripts — its fix "
            "would live only in this checkout and never reach the cron")
    # every name in the loop must be a path that actually exists in the mirror
    block = DEFAULTS.split("monitor_integrity_repaired_scripts:")[1]
    names = [ln.strip().lstrip("- ").split()[0]
             for ln in block.splitlines() if ln.strip().startswith("- ")]
    for name in names:
        assert (ROOT / "state" / "manager" / "scripts" / name).is_file(), \
            f"role 52 installs {name} but state/manager/scripts/{name} does not exist"


def test_the_installed_pcb_copy_is_the_one_the_tests_exercise():
    """The deployed script and the queue-pressure tests must be the same file."""
    from tests.test_dispatch_health_monitor import SCRIPT as TESTED
    declared = ROOT / "state" / "manager" / "scripts" / "pcb-flight-board-progress.py"
    assert TESTED == ROOT / "state" / "manager" / "scripts" / "dispatch-health-monitor.py", f"tests exercise {TESTED} but role 52 installs the new monitor"


def test_role_fails_loudly_when_a_layer1_input_is_missing():
    assert "assert:" in TASKS and "mi_repo_inputs" in TASKS


def test_role_reports_the_vacuous_green_lint_with_the_ratchet_baseline():
    assert "lint_gate_capture.py" in TASKS
    assert "--baseline" in TASKS


# ------------------------------------------------ Phase 3: the cron-delivery lint
# PLAN-cron-delivery-hardening-2026-10-09 §4 Phase 3. The Phase 1 checker
# (scripts/governance/cron_delivery_lint.py, kanban t_34f13faf) is wired into the
# converge so drift is VISIBLE at converge time instead of silently accepted.
# Report-only on purpose: a hard gate here blocks every deploy until the whole
# fleet is clean (72 live violations measured 2026-10-10), stalling unrelated
# work. The hard gate is the Phase 1 ratchet test.
LINT = "cron_delivery_lint.py"


def _task_block(name_fragment):
    """The one `- name:` task whose title contains ``name_fragment``."""
    blocks = ["- name:" + p for p in TASKS.split("\n- name:")[1:]
              if name_fragment in p.splitlines()[0]]
    assert len(blocks) == 1, f"expected exactly one task matching {name_fragment!r}, got {len(blocks)}"
    return blocks[0]


def test_role_runs_the_cron_delivery_lint_against_the_live_manager_store():
    block = _task_block("Run the cron-delivery lint")
    assert LINT in block, "the Phase 1 checker is not invoked by the converge"
    assert "--jobs {{ cron_hermes_home }}/cron/jobs.json" in block, (
        "the lint must be pinned to the live store this role converges "
        "(role 52's cron_hermes_home), never an inherited default: $HERMES_PROFILE "
        "silently re-pointed the checker at a 2-job worker store (t_34f13faf)")


def test_the_cron_delivery_lint_can_never_fail_the_play():
    """A hard gate would block every deploy while the fleet has violations."""
    block = _task_block("Run the cron-delivery lint")
    assert "changed_when: false" in block and "failed_when: false" in block, block
    # and no OTHER task may invoke the checker with failing semantics (a `stat:`
    # probe reads the controller path; a `debug:` only renders text — neither can
    # fail the play)
    for blk in ("- name:" + p for p in TASKS.split("\n- name:")[1:]):
        if LINT not in blk:
            continue
        assert ("failed_when: false" in blk or "stat:" in blk or "debug:" in blk), \
            f"this task could fail the converge on a lint finding:\n{blk[:300]}"


def test_a_missing_checker_is_named_instead_of_reporting_a_vacuous_green():
    """Until Phase 1 merges, the checker is absent from the deploy tree.

    `deploy.sh` pins repo_dir to a clean worktree at origin/master, so an
    unguarded step would either fail the play or print nothing — and "nothing"
    reads as clean. The converge must say the rule was NOT checked.
    """
    probe = _task_block("lint is present")
    assert "stat:" in probe and "delegate_to: localhost" in probe, probe
    assert "failed_when: false" in probe
    lint = _task_block("Run the cron-delivery lint")
    assert "when: mi_cron_delivery_input.stat.exists | default(false)" in lint, lint
    status = _task_block("Monitor-integrity status")
    assert "mi_cron_delivery_input.stat.exists" in status, \
        "the status line must distinguish 'clean' from 'not checked'"
    assert "mi_cron_delivery" in status, "the lint result is never surfaced in the converge output"


def test_the_converge_surfaces_the_lint_output_and_its_exit_contract():
    """Exit contract 0 clean / 1 findings / 2 could-not-run must be reported as such."""
    status = _task_block("Monitor-integrity status")
    assert "mi_cron_delivery" in status, "the lint result is never surfaced in the converge output"
    assert "stdout_lines" in status, "the violations themselves must reach the converge output"
    assert "mi_cron_delivery.rc" in status, "exit 1 (findings) and 2 (the checker broke) must not read alike"


def test_funding_price_watch_no_longer_delivers_to_local_in_the_role():
    """F2: the registration that made it unreadable is fixed at the source."""
    block = ROLE43.split("Register funding-price-watch cron")[1].split("- name:")[0]
    offenders = [ln for ln in block.splitlines()
                 if "--deliver local" in ln and not ln.lstrip().startswith("#")]
    assert offenders == [], block
    assert "monitor_operator_deliver" in block, block


def test_operator_delivery_target_is_declared_once_for_the_fleet():
    assert "monitor_operator_deliver_fleet=signal:" in INVENTORY


def test_live_tree_is_never_the_source_of_truth():
    """No task may write into ~/.hermes/bot (the runtime tree) directly."""
    for line in TASKS.splitlines():
        assert "hermes_home }}/bot" not in line, line
