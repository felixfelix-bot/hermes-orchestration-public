"""Tests for the llama.cpp backend (2026-11-23).

Ollama v0.40.17 ships `inkling-2-mini` as MLX-only (Apple silicon) and refuses
on x86 with "requires MLX support". The working route is llama.cpp b12600+ with
the Unsloth Q4_K_M GGUF, built with Vulkan for the Intel Arc iGPU.

This pins: an inert default backend (so the `managers`/localhost play never
builds or downloads), the tag split that keeps `llm-fetch` from starting the
server, and the read-back surface.
"""
from __future__ import annotations

import pathlib
import re

import jinja2
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles/05-local-llm"
LLAMACPP = ROLE / "tasks/llamacpp.yml"
VERIFY = ROOT / "scripts/fleet/local_llm_verify.sh"

START = "Enable and start llama-server"


def _walk(tasks, inherited=()):
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        tags = set(inherited) | set(task.get("tags") or [])
        yield task, tags
        for key in ("block", "rescue", "always"):
            if key in task:
                yield from _walk(task[key], tags)


def test_backend_default_is_inert():
    d = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
    # `none` keeps a full playbook.yml converge on localhost from building 16 GB
    assert d["local_llm_backend"] == "none"


def test_ngl_defaults_to_auto():
    """Live 2026-11-23: -ngl 99 aborted GPU offload entirely
    (`failed to fit params to free device memory ... abort`); `auto` fits."""
    d = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
    assert d["local_llm_llamacpp_ngl"] == "auto"


def test_t14_runs_the_coder_profile():
    peer = yaml.safe_load((ROOT / "host_vars/t14.yml").read_text())
    assert peer["local_llm_llamacpp_gguf_repo"] == "unsloth/Qwen2.5-Coder-14B-Instruct-GGUF"
    assert peer["local_llm_llamacpp_gguf_file"] == "Qwen2.5-Coder-14B-Instruct-Q4_K_M.gguf"
    assert peer["local_llm_llamacpp_mmproj"] is False  # text-only
    assert peer["local_llm_llamacpp_ctx"] == 16384
    assert peer["local_llm_llamacpp_ngl"] == 0  # Vulkan never offloads here; don't probe
    assert peer["local_llm_requires_gpu"] is False
    assert peer["local_llm_min_available_gb"] == 12
    assert peer["local_llm_llamacpp_threads"] == 6  # thermal tuning; 12 throttled


def test_pinned_build_and_models():
    d = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
    assert d["local_llm_llamacpp_tag"] == "b12600"  # 0.40-era 'latest' predates support
    assert d["local_llm_llamacpp_gguf_file"] == "Inkling-2-Mini-UD-Q4_K_M.gguf"
    assert d["local_llm_llamacpp_mmproj"] is True  # vision, per operator
    assert d["local_llm_llamacpp_port"] == 8080


def test_llamacpp_tasks_cover_build_fetch_serve():
    text = LLAMACPP.read_text() + (ROLE / "tasks/llamacpp_fetch_file.yml").read_text()
    for needle in (
        "cmake -B build",
        "local_llm_llamacpp_cmake_flags",
        "cmake --build",
        "curl -fL",
        "-C -",
        "sha256",
        "llama-server.service",
        "/health",
        "/completion",
        "predicted_per_second",
    ):
        assert needle in text, f"llamacpp.yml missing: {needle}"


def test_service_start_is_residency_not_fetch():
    tasks = yaml.safe_load(LLAMACPP.read_text())
    started = [(t, tags) for t, tags in _walk(tasks) if t.get("name") == START]
    assert started, "start task not found"
    tags = started[0][1]
    assert "local-llm-residency" in tags
    assert "local-llm-fetch" not in tags, "a fetch must not load 16 GB into RAM"


def test_backend_is_opted_in_by_group_and_host_vars():
    fleet = yaml.safe_load((ROOT / "group_vars/hermes.yml").read_text())
    peer = yaml.safe_load((ROOT / "host_vars/t14.yml").read_text())
    assert fleet["local_llm_backend"] == "llamacpp"
    assert peer["local_llm_backend"] == "llamacpp"
    assert peer["local_llm_llamacpp_gguf_file"].startswith("Qwen2.5-Coder-14B")


def test_main_includes_the_backend():
    text = (ROLE / "tasks/main.yml").read_text()
    assert "llamacpp.yml" in text
    assert "local_llm_backend" in text


def test_restart_handler_exists():
    handlers = yaml.safe_load((ROLE / "handlers/main.yml").read_text())
    assert "restart llama-server" in [h.get("name") for h in handlers]


def test_verifier_reads_the_llamacpp_surface():
    text = VERIFY.read_text()
    for needle in ("llama-server", "/health", "/completion", "predicted_per_second"):
        assert needle in text, f"verifier missing: {needle}"
    # the ollama path must survive
    for needle in ("systemctl is-active ollama", "/api/ps", "size_vram"):
        assert needle in text


def test_verifier_only_requires_gpu_when_asked():
    """A CPU-acceptable profile (requires_gpu: false) must WARN, not FAIL."""
    text = VERIFY.read_text()
    assert "REQUIRE_GPU" in text
    assert 'warn "CPU-only' in text
    body = (ROOT / "Makefile").read_text()
    verify = body.split("llm-verify:", 1)[1].split("\n\n", 1)[0]
    assert "REQUIRE_GPU=$(LLM_REQUIRE_GPU)" in verify


def test_verifier_labels_the_served_model():
    text = VERIFY.read_text()
    assert "basename" in text  # derive the GGUF name from the unit, not a stale tag


def test_model_is_pinned_in_ram():
    """Live 2026-11-24: RSS was 72 MB for a 9 GB model — the kernel reclaimed the
    weights and re-read them from disk every token. mmap+mlock prevents that."""
    d = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
    assert d["local_llm_llamacpp_load_mode"] == "mmap+mlock"
    peer = yaml.safe_load((ROOT / "host_vars/t14.yml").read_text())
    assert peer["local_llm_llamacpp_load_mode"] == "mmap+mlock"
    assert "local_llm_llamacpp_load_mode_arg" in LLAMACPP.read_text()


def test_platform_profile_is_optional_and_written_by_the_governor():
    d = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
    assert d["local_llm_platform_profile"] == ""
    peer = yaml.safe_load((ROOT / "host_vars/t14.yml").read_text())
    assert peer["local_llm_platform_profile"] == "performance"
    assert "platform_profile" in LLAMACPP.read_text()


def test_unit_raises_rlimit_memlock():
    """Live 2026-11-24: --load-mode mmap+mlock was set but VmLck stayed 0 because
    systemd capped RLIMIT_MEMLOCK at 8 MiB:
    'failed to mlock ... Try increasing RLIMIT_MEMLOCK'."""
    text = LLAMACPP.read_text()
    assert "LimitMEMLOCK=infinity" in text
    # it must be in the [Service] section, before [Install]
    assert text.index("LimitMEMLOCK=infinity") < text.index("[Install]")


def test_cuda_build_is_opt_in():
    """The eGPU path: CUDA replaces Vulkan when enabled, defaults off."""
    d = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
    assert d["local_llm_llamacpp_cuda"] is False
    flags = d["local_llm_llamacpp_cmake_flags"]
    assert "GGML_CUDA" in flags and "GGML_VULKAN" in flags
    assert "local_llm_llamacpp_cmake_flags" in LLAMACPP.read_text()
    peer = yaml.safe_load((ROOT / "host_vars/t14.yml").read_text())
    assert peer["local_llm_llamacpp_cuda"] is False


def test_thermal_tuning_is_reachable():
    """12 threads on 4P+8E hit 103 C and throttled to 1.75 GHz; 6 is the default
    now, and the experiment is one make variable away."""
    peer = yaml.safe_load((ROOT / "host_vars/t14.yml").read_text())
    assert peer["local_llm_llamacpp_threads"] == 6
    body = (ROOT / "Makefile").read_text()
    assert "LLM_THREADS_ARG" in body
    install = body.split("llm-install:", 1)[1].split("\n\n", 1)[0]
    assert "$(LLM_THREADS_ARG)" in install


def test_vulkan_toolchain_packages_are_complete():
    text = LLAMACPP.read_text()
    for pkg in ("libvulkan-dev", "glslc", "spirv-headers", "glslang-tools"):
        assert pkg in text, f"missing build dependency: {pkg}"


def test_partial_build_tree_is_cleared_before_reconfigure():
    text = LLAMACPP.read_text()
    assert "Clear a failed/partial build tree" in text
    # it must precede the configure step
    assert text.index("Clear a failed/partial build tree") < text.index(
        "Configure llama.cpp ("
    )


def _flat(tasks):
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        yield task
        for key in ("block", "rescue", "always"):
            if key in task:
                yield from _flat(task[key])


def test_download_outlives_the_global_task_timeout():
    """Live 2026-11-23: a 17 GB fetch was killed by ansible.cfg
    `task_timeout = 600` after 9.5 GB. The task needs its own budget."""
    tasks = list(_flat(yaml.safe_load((ROLE / "tasks/llamacpp_fetch_file.yml").read_text())))
    downloads = [t for t in tasks if str(t.get("name", "")).startswith("Download ")]
    assert downloads, "download task not found"
    assert (downloads[0].get("timeout") or 0) >= 3600


def test_build_outlives_the_global_task_timeout():
    tasks = list(_flat(yaml.safe_load(LLAMACPP.read_text())))
    build = [t for t in tasks if t.get("name") == "Build llama-server"]
    assert build, "build task not found"
    assert (build[0].get("timeout") or 0) >= 1800


def test_fact_access_is_not_deprecated():
    text = (ROLE / "defaults/main.yml").read_text()
    assert "ansible_processor_vcpus" not in text
    assert "ansible_facts['processor_vcpus']" in text


def test_make_targets_disable_the_task_timeout():
    body = (ROOT / "Makefile").read_text()
    for name in ("llm-fetch", "llm-install"):
        block = body.split(f"{name}:", 1)[1].split("\n\n", 1)[0]
        assert "ANSIBLE_TASK_TIMEOUT=0" in block, f"{name} must not inherit the 600s cap"


def test_checksum_comparison_matches_stat_format():
    """Live 2026-11-23: `ansible.builtin.stat` returns a BARE hex checksum, so
    comparing it to `'sha256:' ~ oid` rejected a byte-perfect 16.6 GB file."""
    text = (ROLE / "tasks/llamacpp_fetch_file.yml").read_text()
    assert "regex_replace('^sha256:', '')" in text
    assert "'sha256:' ~ _llm_meta.lfs.oid" not in text


def test_force_refetch_escape_hatch_exists():
    """A right-sized but corrupt blob would otherwise be skipped forever."""
    d = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
    assert d["local_llm_llamacpp_force_refetch"] is False
    text = (ROLE / "tasks/llamacpp_fetch_file.yml").read_text()
    assert "force_refetch" in text


UNIT_VARS = {
    "local_llm_llamacpp_user": "llamacpp",
    "local_llm_llamacpp_groups": ["render", "video"],
    "local_llm_llamacpp_dir": "/opt/llama.cpp",
    "local_llm_llamacpp_model_dir": "/var/lib/llamacpp/models",
    "local_llm_llamacpp_gguf_file": "Inkling-2-Mini-UD-Q4_K_M.gguf",
    "local_llm_llamacpp_mmproj_file": "mmproj-F16.gguf",
    "local_llm_llamacpp_mmproj": True,
    "local_llm_llamacpp_mmproj_arg": "--mmproj /var/lib/llamacpp/models/mmproj-F16.gguf",
    "local_llm_llamacpp_extra_args": "",
    "local_llm_llamacpp_extra_arg": "",
    "local_llm_llamacpp_load_mode_arg": "--load-mode mmap+mlock",
    "local_llm_llamacpp_host": "127.0.0.1",
    "local_llm_llamacpp_port": 8080,
    "local_llm_llamacpp_ngl": 99,
    "local_llm_llamacpp_ctx": 8192,
    "local_llm_llamacpp_threads": 8,
    "local_llm_llamacpp_parallel": 1,
}


def _unit_content() -> str:
    for task, _ in _walk(yaml.safe_load(LLAMACPP.read_text())):
        if task.get("name") == "Render the llama-server unit (not started here)":
            return task["ansible.builtin.copy"]["content"]
    raise AssertionError("unit render task not found")


def test_rendered_unit_keeps_restart_on_its_own_line():
    """Live 2026-11-23: Ansible enables Jinja trim_blocks, so a line ending in
    `{% endif %}` swallowed the newline and produced
    `--threads 14Restart=on-failure` — the server could never start."""
    env = jinja2.Environment(trim_blocks=True, undefined=jinja2.StrictUndefined)
    rendered = env.from_string(_unit_content()).render(**UNIT_VARS)
    lines = rendered.splitlines()
    assert "Restart=on-failure" in lines, f"merged line: {rendered}"
    assert "RestartSec=5" in lines
    assert "14Restart" not in rendered
    exec_line = next(l for l in lines if l.startswith("ExecStart"))
    assert "--mmproj /var/lib/llamacpp/models/mmproj-F16.gguf" in exec_line
    assert "--threads 8" in exec_line
    assert "--parallel 1" in exec_line
    assert "--load-mode mmap+mlock" in exec_line


def test_single_slot_and_home_for_shader_cache():
    """Live 2026-11-23: n_slots=4 meant 4 x 8192 KV for a single-user server,
    and the shader cache was disabled because /home/llamacpp did not exist."""
    d = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
    assert d["local_llm_llamacpp_parallel"] == 1
    assert d["local_llm_llamacpp_threads"] == 8
    text = LLAMACPP.read_text()
    assert "create_home: true" in text


def test_fetch_does_not_start_the_service():
    """The unit render must not notify a restart: a fetch run started the server
    and loaded 14 GB on 2026-11-23."""
    tasks = list(_flat(yaml.safe_load(LLAMACPP.read_text())))
    render = [t for t in tasks if t.get("name") == "Render the llama-server unit (not started here)"]
    assert render, "unit render task not found"
    assert "notify" not in render[0], "unit render must not notify a restart"
    restart = [t for t in tasks if t.get("name") == "Restart llama-server to apply a unit change"]
    assert restart, "conditional restart task missing"


def test_make_install_can_bypass_the_ram_gate():
    body = (ROOT / "Makefile").read_text()
    assert "LLM_LOW_RAM" in body
    install = body.split("llm-install:", 1)[1].split("\n\n", 1)[0]
    assert "$(LLM_LOW_RAM_ARG)" in install


def test_make_targets_select_the_backend_and_optional_gguf():
    body = (ROOT / "Makefile").read_text()
    assert re.search(r"^LLM_BACKEND\s*\?=\s*llamacpp\s*$", body, re.M)
    assert "LLM_GGUF_ARG" in body
    verify = body.split("llm-verify:", 1)[1].split("\n\n", 1)[0]
    assert "BACKEND=$(LLM_BACKEND)" in verify
    for target in ("llm-fetch", "llm-install"):
        block = body.split(f"{target}:", 1)[1].split("\n\n", 1)[0]
        assert "$(LLM_GGUF_ARG)" in block, f"{target} must accept LLM_GGUF"
