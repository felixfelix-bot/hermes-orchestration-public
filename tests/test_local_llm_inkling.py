"""Tests for the capacity-gated local-LLM lane in role 05-local-llm (2026-11-22).

Pins the contract from docs/plans/PLAN-local-llm-inkling-2026-11-22.md:

* the fleet stays opted out by ROLE DEFAULT (the flag is set in group_vars),
* an explicit model pin selects the managed branch and the legacy tier branch
  is inert when it does,
* the capacity gate is evaluated BEFORE any install and fails closed,
* the runtime config is a drop-in (never an edit of the installer's unit),
* GPU residency is asserted rather than assumed,
* T14 stays an egress-only peer: it is in [fips_peers], never in [hermes].
"""
from __future__ import annotations

import pathlib

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles/05-local-llm"
TASKS = ROLE / "tasks/main.yml"


def _load(path: pathlib.Path):
    return yaml.safe_load(path.read_text())


def _blob(*paths: pathlib.Path) -> str:
    return "\n".join(p.read_text() for p in paths)


def _flatten(tasks):
    """Yield every task dict, descending into block/rescue/always."""
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        yield task
        for key in ("block", "rescue", "always"):
            if key in task:
                yield from _flatten(task[key])


def test_role_default_is_still_retired():
    d = _load(ROLE / "defaults/main.yml")
    assert d["ollama_local_enabled"] is False
    # the explicit pin must NOT live in role defaults (no accidental pull)
    assert d.get("local_llm_models", []) == []


def test_gate_thresholds_are_pinned():
    d = _load(ROLE / "defaults/main.yml")
    assert d["local_llm_min_ram_gb"] == 26
    assert d["local_llm_min_available_gb"] == 20
    assert d["local_llm_min_disk_gb"] == 40
    assert d["local_llm_ctx"] == 8192
    assert d["local_llm_kv_cache_type"] == "q8_0"


def test_no_ollama_tag_is_hardcoded_in_the_role():
    """The Ollama tag lives in group_vars/host_vars (Apple-silicon path only).

    The llama.cpp GGUF filename IS a role default now — it is the x86 artifact
    the backend deploys.
    """
    blob = _blob(ROLE / "defaults/main.yml", TASKS)
    assert "inkling-2-mini:26b" not in blob.lower()


def test_managed_branch_requires_a_pinned_model():
    tasks = list(_flatten(_load(TASKS)))
    managed = [t for t in tasks if "pinned local model" in str(t.get("name", "")).lower()]
    assert managed, "managed (model-pinned) branch is missing"
    cond = yaml.safe_dump(managed[0].get("when"))
    assert "ollama_local_enabled" in cond
    assert "local_llm_models" in cond


def test_legacy_tier_branch_is_inert_when_a_model_is_pinned():
    tasks = list(_flatten(_load(TASKS)))
    legacy = [t for t in tasks if "opt-in" in str(t.get("name", "")).lower()]
    assert legacy, "legacy tier branch is missing"
    cond = yaml.safe_dump(legacy[0].get("when"))
    assert "local_llm_models" in cond


def test_legacy_tiers_require_an_explicit_opt_in():
    """With the flag true fleet-wide, an empty pin must NOT install a
    deepseek-r1 tier on the `managers` play (host = localhost)."""
    d = _load(ROLE / "defaults/main.yml")
    assert d["local_llm_legacy_tiers"] is False
    tasks = list(_flatten(_load(TASKS)))
    legacy = [t for t in tasks if "opt-in" in str(t.get("name", "")).lower()][0]
    assert "local_llm_legacy_tiers" in yaml.safe_dump(legacy.get("when"))


def test_gate_runs_before_install():
    blob = TASKS.read_text()
    gate_at = blob.find("Evaluate the capacity gate")
    install_at = blob.find("Install Ollama")
    assert gate_at != -1, "capacity gate task is missing"
    assert install_at != -1, "install task is missing"
    assert gate_at < install_at, "gate must be evaluated before any install"


def test_gate_fails_closed_with_a_reason():
    blob = TASKS.read_text()
    assert "local_llm_gate_ok" in blob
    assert "local_llm_gate_reason" in blob
    # the probe must still run under --check so a dry run evaluates the gate
    assert blob.count("check_mode: false") >= 2


def test_runtime_config_is_a_drop_in():
    blob = TASKS.read_text()
    assert "/etc/systemd/system/ollama.service.d" in blob
    assert "10-local-llm.conf" in blob
    assert "OLLAMA_VULKAN" in blob
    assert "OLLAMA_KV_CACHE_TYPE" in blob
    # never rewrite the unit owned by the installer
    assert "dest: /etc/systemd/system/ollama.service\n" not in blob


def test_gpu_residency_is_asserted_not_assumed():
    blob = TASKS.read_text()
    assert "size_vram" in blob
    assert "ansible.builtin.assert" in blob


def test_restart_handler_exists():
    h = _load(ROLE / "handlers/main.yml")
    names = [x.get("name") for x in h]
    assert "restart ollama" in names


def test_playbook_covers_fleet_and_peer_separately():
    pb = _load(ROOT / "playbook-local-llm.yml")
    hosts = [p.get("hosts") for p in pb]
    assert "hermes" in hosts
    assert "fips_peers" in hosts
    for play in pb:
        roles = [r if isinstance(r, str) else r.get("role") for r in play.get("roles", [])]
        assert "05-local-llm" in roles


def test_t14_is_opted_in_by_group_vars_but_never_a_fleet_member():
    gv = _load(ROOT / "group_vars/all.yml")
    assert gv["ollama_local_enabled"] is True
    # the pin must NOT be in `all`: [managers] is localhost
    assert "local_llm_models" not in gv

    fleet = _load(ROOT / "group_vars/hermes.yml")
    assert fleet["local_llm_models"] == ["inkling-2-mini:26b-a5b"]
    peer = _load(ROOT / "host_vars/t14.yml")
    assert peer["local_llm_llamacpp_gguf_file"].startswith("Qwen2.5-Coder-14B")

    inv = (ROOT / "inventory.ini").read_text()
    sections = {}
    current = None
    for line in inv.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            sections[current] = []
        elif current and line and not line.startswith("#"):
            sections[current].append(line.split()[0])
    assert "t14" in sections.get("fips_peers", [])
    assert "t14" not in sections.get("hermes", [])


def test_t14_coder_profile_does_not_require_gpu():
    """2026-11-24: the 14B coder is fine on CPU, so a missing GPU must not fail
    the converge (Inkling legitimately required one and correctly failed)."""
    hv = _load(ROOT / "host_vars/t14.yml")
    assert hv["local_llm_requires_gpu"] is False
    assert hv["local_llm_llamacpp_ngl"] == 0  # CPU-only: Vulkan never offloads here


def test_gate_is_evaluated_before_retire():
    """An opted-in-but-ineligible host must be retired, not left running."""
    blob = TASKS.read_text()
    gate_at = blob.index("Evaluate local-LLM eligibility")
    retire_at = blob.index("Retire on-box local LLM")
    assert gate_at < retire_at, "gate must be evaluated before the retire block"


def test_ineligible_hosts_are_retired():
    tasks = list(_flatten(_load(TASKS)))
    retire = [t for t in tasks if t.get("name") == "Retire on-box local LLM"]
    assert retire, "retire block is missing"
    cond = yaml.safe_dump(retire[0].get("when"))
    assert "local_llm_gate_ok" in cond, "retire must fire when the gate fails"


def test_available_memory_is_gib_not_mib():
    """Regression: live run 2026-11-22 reported `ram_avail=4014G`.

    /proc/meminfo is in kB, so the value must be divided by 1024 twice to be
    comparable to a `_gb` threshold. Comparing MiB against GB would let a 4 GB
    host pass a 20 GB gate."""
    blob = TASKS.read_text()
    assert "/1024/1024" in blob
    assert "local_llm_ram_avail_gb | float" in blob
