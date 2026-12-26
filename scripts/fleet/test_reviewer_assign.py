"""Tests for reviewer_assign.choose (cheapest live cross-family reviewer)."""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import reviewer_assign as ra  # noqa: E402

P = [
    {"profile": "worker-reviewer-glm", "family": "zhipu", "cost_rank": 1},
    {"profile": "worker-reviewer-ds", "family": "deepseek", "cost_rank": 2},
    {"profile": "worker-reviewer-qwen", "family": "alibaba", "cost_rank": 3},
    {"profile": "worker-reviewer-kimi", "family": "moonshot", "cost_rank": 4},
]


def _prov(profiles):
    """Hermetic default: pretend every declared lane is provisioned.

    `choose`/`choose_markers` filter candidates to profiles that exist on the
    host when `provisioned` is not given, so unit tests that only exercise the
    ranking rules pin the full set explicitly (2026-09-25, card t_c76339fe).
    """
    return {p["profile"] for p in profiles}


def test_picks_cheapest_live_cross_family():
    live = {"worker-reviewer-glm", "worker-reviewer-kimi"}
    assert ra.choose(P, "deepseek", live, provisioned=_prov(P)) == "worker-reviewer-glm"


def test_excludes_author_family():
    live = {"worker-reviewer-glm", "worker-reviewer-ds"}
    # author is zhipu -> glm excluded -> next cheapest is deepseek
    assert ra.choose(P, "zhipu", live, provisioned=_prov(P)) == "worker-reviewer-ds"


def test_only_author_family_live_skips():
    assert ra.choose(P, "moonshot", {"worker-reviewer-kimi"},
                     provisioned=_prov(P)) == ""


def test_nothing_live_skips():
    assert ra.choose(P, "zhipu", set(), provisioned=_prov(P)) == ""


def test_family_of_model():
    assert ra.family_of_model("glm-5.3") == "zhipu"
    assert ra.family_of_model("kimi-k3") == "moonshot"
    assert ra.family_of_model("deepseek/deepseek-v4.1-flash") == "deepseek"


# --- R3.1: review-class (cost-aware) selection ---------------------------------
P2 = [
    {"profile": "worker-reviewer-glm", "family": "zhipu", "cost_rank": 1, "capability": "pro"},
    {"profile": "worker-reviewer-ds", "family": "deepseek", "cost_rank": 2, "capability": "solid"},
    {"profile": "worker-reviewer-kimi-code", "family": "moonshot", "cost_rank": 3, "capability": "solid"},
    {"profile": "worker-reviewer-qwen", "family": "alibaba", "cost_rank": 4, "capability": "pro"},
    {"profile": "worker-reviewer-kimi", "family": "moonshot", "cost_rank": 5, "capability": "pro"},
]
POL = {"classes": {"simple": {"min_capability": "solid"}, "risky": {"min_capability": "pro"}}}


def test_simple_prefers_cheap_kimi_code_over_kimi_k3():
    live = {"worker-reviewer-kimi-code", "worker-reviewer-kimi"}
    assert ra.choose(P2, "deepseek", live, "simple", POL,
                     provisioned=_prov(P2)) == "worker-reviewer-kimi-code"


def test_risky_requires_pro_and_picks_flagship():
    live = {"worker-reviewer-kimi-code", "worker-reviewer-kimi"}
    assert ra.choose(P2, "deepseek", live, "risky", POL,
                     provisioned=_prov(P2)) == "worker-reviewer-kimi"


def test_risky_skips_when_only_solid_live():
    # author deepseek -> ds excluded; only a solid non-author model is live.
    assert ra.choose(P2, "deepseek", {"worker-reviewer-kimi-code"}, "risky", POL,
                     provisioned=_prov(P2)) == ""


# --- provisioning: a lane is only routable if the profile exists (t_c76339fe) ---
# The registry lists lanes; role 14 provisions the profile dirs. When a node has
# NOT (yet) converged, a registry+live lane can still be unprovisioned THERE —
# and fleet_queue.reviewer_profile would route a card to an assignee no
# dispatcher on that node can spawn: the card sits forever. The chooser must
# never emit a marker for a profile that is not provisioned on the host.


def test_unprovisioned_lane_is_never_chosen_even_when_live():
    """The t_c76339fe regression: kimi-code cheapest+live, but no profile dir."""
    live = {"worker-reviewer-kimi-code", "worker-reviewer-kimi"}
    prov = {"worker-reviewer-kimi"}  # kimi-code NOT provisioned on this node
    assert ra.choose(P2, "deepseek", live, "simple", POL, provisioned=prov) \
        == "worker-reviewer-kimi", "must fall through to the next provisioned lane"


def test_nothing_provisioned_skips():
    assert ra.choose(P2, "deepseek", {"worker-reviewer-kimi-code"}, "simple", POL,
                     provisioned=set()) == ""


def test_markers_skip_unprovisioned_lanes():
    live = {p["profile"] for p in P2}
    prov = _prov(P2) - {"worker-reviewer-ds"}  # ds lane not provisioned here
    m = ra.choose_markers(P2, "unknown", live, "simple", POL, provisioned=prov)
    assert m["reviewer"] == "glm"
    assert m["gate2"] == "kimi-code", "ds filtered -> next cheapest cross-family"


def test_provisioned_profiles_reads_the_profiles_root(monkeypatch, tmp_path):
    """A profile is provisioned iff <root>/worker-reviewer-*/config.yaml exists.

    Root resolution must survive cron's HERMES_HOME (a PROFILE dir, D-163):
    HERMES/profiles is wrong there, so the resolver falls back to the plain
    home root. A dir without config.yaml is half-provisioned, not routable.
    """
    home = tmp_path / "home"
    root = home / ".hermes" / "profiles"
    (root / "worker-reviewer-glm").mkdir(parents=True)
    (root / "worker-reviewer-glm" / "config.yaml").write_text("model:\n  default: glm-5.3\n")
    (root / "worker-reviewer-kimi-code").mkdir(parents=True)  # no config.yaml
    (root / "worker-node-b").mkdir(parents=True)  # not a reviewer profile
    monkeypatch.delenv("REVIEWER_PROFILES_DIR", raising=False)
    monkeypatch.setattr(ra, "HERMES", home / ".hermes" / "profiles" / "manager")
    monkeypatch.setattr(ra, "_HOME", home / ".hermes")
    assert ra.provisioned_profiles() == {"worker-reviewer-glm"}


def test_provisioned_profiles_env_override(monkeypatch, tmp_path):
    root = tmp_path / "provs"
    for n in ("worker-reviewer-qwen", "worker-reviewer-kimi"):
        (root / n).mkdir(parents=True)
        (root / n / "config.yaml").write_text("x: 1\n")
    monkeypatch.setenv("REVIEWER_PROFILES_DIR", str(root))
    assert ra.provisioned_profiles() == {"worker-reviewer-qwen", "worker-reviewer-kimi"}
    monkeypatch.setenv("REVIEWER_PROFILES_DIR", str(tmp_path / "missing"))
    assert ra.provisioned_profiles() == set(), "missing root -> nothing routable"


def test_provisioned_profiles_ignores_a_root_without_reviewer_dirs(monkeypatch, tmp_path):
    """A stale HERMES/profiles tree with no reviewer dirs never wins."""
    home = tmp_path / "h2"
    (home / ".hermes" / "profiles" / "manager" / "profiles").mkdir(parents=True)
    good = home / ".hermes" / "profiles" / "worker-reviewer-glm"
    good.mkdir(parents=True)
    (good / "config.yaml").write_text("x: 1\n")
    monkeypatch.delenv("REVIEWER_PROFILES_DIR", raising=False)
    monkeypatch.setattr(ra, "HERMES", home / ".hermes" / "profiles" / "manager")
    monkeypatch.setattr(ra, "_HOME", home / ".hermes")
    assert ra.provisioned_profiles() == {"worker-reviewer-glm"}


# --- internal kanban review-card markers (reviewer:/gate2:) ---------------------
# The internal review path routes cards by marker: fleet_queue.reviewer_profile
# maps `reviewer:<family>` -> `worker-reviewer-<family>`. The *creator* of a
# review card must therefore pick the family with choose() (glm default, the
# author's family excluded, kimi last) instead of hardcoding one, and pin gate 2
# to a *different* cross-family.


def test_suffix_strips_the_worker_prefix():
    assert ra.suffix("worker-reviewer-glm") == "glm"
    assert ra.suffix("worker-reviewer-kimi-code") == "kimi-code"
    assert ra.suffix("worker-plebeian") == "", "non-reviewer profiles have no marker suffix"
    assert ra.suffix("") == ""


def test_markers_default_to_glm_for_an_unknown_author():
    live = {"worker-reviewer-glm", "worker-reviewer-ds", "worker-reviewer-kimi"}
    m = ra.choose_markers(P, "unknown", live, provisioned=_prov(P))
    assert m["reviewer"] == "glm", "default cross-family reviewer of choice"
    assert m["gate2"] == "ds", "gate 2 must be a DIFFERENT cross-family (deepseek)"


def test_markers_exclude_the_author_family():
    live = {"worker-reviewer-glm", "worker-reviewer-ds", "worker-reviewer-kimi"}
    m = ra.choose_markers(P, "zhipu", live, provisioned=_prov(P))
    assert m["reviewer"] == "ds"


def test_gate2_never_repeats_author_or_gate1_family():
    live = {"worker-reviewer-glm", "worker-reviewer-ds", "worker-reviewer-qwen",
            "worker-reviewer-kimi"}
    m = ra.choose_markers(P, "deepseek", live, provisioned=_prov(P))
    assert m["reviewer"] == "glm"
    assert m["gate2"] == "qwen", "glm and deepseek are taken -> next cheapest cross-family"
    assert m["gate2"] not in ("glm", "ds")


def test_markers_kimi_last_when_a_cheaper_lane_is_live():
    live = {"worker-reviewer-kimi-code", "worker-reviewer-kimi"}
    m = ra.choose_markers(P2, "deepseek", live, "simple", POL, provisioned=_prov(P2))
    assert m["reviewer"] == "kimi-code", "cheap kimi beats kimi-k3"
    assert m["gate2"] == "", "no second family is live -> no gate 2"


def test_markers_empty_when_nothing_is_live():
    assert ra.choose_markers(P, "unknown", set(), provisioned=_prov(P)) \
        == {"reviewer": "", "gate2": ""}


def test_marker_text_is_the_fleet_routing_token():
    assert ra.marker_text({"reviewer": "glm", "gate2": "ds"}) == "reviewer:glm gate2:ds"
    assert ra.marker_text({"reviewer": "glm", "gate2": ""}) == "reviewer:glm"
    assert ra.marker_text({"reviewer": "", "gate2": ""}) == ""


def test_deployed_copy_finds_its_assets_under_a_profile_hermes_home(tmp_path):
    """Regression (2026-09-23, card t_7e34bae1): the DEPLOYED copy lives at
    ~/.hermes/profiles/<p>/scripts/reviewer_assign.py and cron sets HERMES_HOME to
    that *profile* dir — not to ~/.hermes. The old resolver fell through to the
    repo-relative path (<HERMES>/state/fleet/...) -> FileNotFoundError, which the
    review-card creator's chooser wrapper swallows: reviewer choice silently
    never engaged in production (only in the repo tests).
    """
    import json
    import os
    import shutil
    import subprocess

    prof = tmp_path / "profiles" / "manager"
    (prof / "scripts").mkdir(parents=True)
    dep = prof / "scripts" / "reviewer_assign.py"
    shutil.copy2(HERE / "reviewer_assign.py", dep)
    prov_root = tmp_path / "provisioned"
    (prov_root / "worker-reviewer-glm").mkdir(parents=True)
    (prov_root / "worker-reviewer-glm" / "config.yaml").write_text("x: 1\n")
    env = dict(os.environ, HERMES_HOME=str(prof), REVIEWER_PROFILES_DIR=str(prov_root))
    r = subprocess.run(
        [sys.executable, str(dep), "--json", "--author-family", "unknown",
         "--live", "worker-reviewer-glm"],
        capture_output=True, text=True, env=env)
    assert r.returncode == 0, f"the deployed copy must resolve its assets: {r.stderr}"
    out = json.loads(r.stdout)
    assert out["reviewer"] == "worker-reviewer-glm"
    assert out["provisioned"] == ["worker-reviewer-glm"]


def test_deployed_copy_never_routes_to_an_unprovisioned_lane(tmp_path):
    """END-TO-END regression (2026-09-25, card t_c76339fe).

    The live chooser returned `worker-reviewer-kimi-code` whenever only moonshot
    lanes were advertised, although NO profile dir existed on the node — a
    review card routed to an assignee no dispatcher can spawn. The deployed
    entrypoint must skip lanes that are not provisioned on the host and fall
    through to the next provisioned cross-family lane.
    """
    import json
    import os
    import shutil
    import subprocess

    prof = tmp_path / "profiles" / "manager"
    (prof / "scripts").mkdir(parents=True)
    dep = prof / "scripts" / "reviewer_assign.py"
    shutil.copy2(HERE / "reviewer_assign.py", dep)
    prov_root = tmp_path / "provisioned"
    (prov_root / "worker-reviewer-kimi").mkdir(parents=True)
    (prov_root / "worker-reviewer-kimi" / "config.yaml").write_text("x: 1\n")
    env = dict(os.environ, HERMES_HOME=str(prof), REVIEWER_PROFILES_DIR=str(prov_root))
    r = subprocess.run(
        [sys.executable, str(dep), "--markers", "--json",
         "--author-family", "zhipu",
         "--live", "worker-reviewer-kimi-code,worker-reviewer-kimi"],
        capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["reviewer"] == "worker-reviewer-kimi", \
        "kimi-code is live-but-unprovisioned -> the next provisioned lane wins"
    assert out["marker"] == "reviewer:kimi"
    assert "worker-reviewer-kimi-code" not in (out["reviewer"], out["gate2"])


# --- pr/hy4-reviewer: Tencent Hy4-preview joins the cross-family review pool ----
# Ground truth read from the repo map (source of truth): the pool had
# zhipu/deepseek/moonshot/alibaba and NO Tencent family, so a zhipu-authored
# `risky` card (capability=pro required, author family excluded) fell past the
# GLM reviewer to qwen3.5:397b ($3.5/M) or kimi-k3 ($9/M). Hy4 is pro-class at
# ~$0.20/M blended in a new lineage.


def _map_path():
    return HERE.parent.parent / "state" / "fleet" / "review_family_priority.json"


def test_hy4_row_is_registered_in_the_review_family_priority_map():
    import json

    data = json.loads(_map_path().read_text())
    rows = {r["profile"]: r for r in data["profiles"]}
    assert "worker-reviewer-hy4" in rows, sorted(rows)
    row = rows["worker-reviewer-hy4"]
    assert row["family"] == "tencent"
    assert row["model"] == "tencent/hy4-preview"
    assert row["capability"] == "pro"
    assert row["cost_per_m"] == 0.20


def test_cost_rank_stays_cheapest_first_and_unique_with_hy4():
    import json

    data = json.loads(_map_path().read_text())
    ranks = [r["cost_rank"] for r in data["profiles"]]
    assert ranks == sorted(ranks), ranks
    assert len(set(ranks)) == len(ranks), f"cost_rank must be unique: {ranks}"
    by_profile = {r["profile"]: r["cost_rank"] for r in data["profiles"]}
    assert by_profile["worker-reviewer-glm"] == 1
    assert by_profile["worker-reviewer-ds"] == 2


def test_risky_zhipu_author_picks_hy4_over_pricier_pro_lanes():
    """A zhipu-authored `risky` card must reach the Tencent family.

    2026-10-16 (pr/xfamily-openai-fallback): the alibaba/qwen row was retired, so
    without hy4 the fallback is now the moonshot (kimi) pro lane.
    """
    import json

    real = json.loads(_map_path().read_text())["profiles"]
    live = {"worker-reviewer-ds", "worker-reviewer-hy4",
            "worker-reviewer-kimi"}
    with_hy4 = ra.choose(real, "zhipu", live, "risky", POL)
    assert with_hy4 == "worker-reviewer-hy4", with_hy4
    # Without the Tencent row it falls to the moonshot pro lane.
    without = ra.choose([p for p in real if p["profile"] != "worker-reviewer-hy4"],
                        "zhipu", live, "risky", POL)
    assert without == "worker-reviewer-kimi", without


# --- pr/reviewer-liveness: liveness must be PROBED, not inferred from guessing ---
# Measured 2026-09-28: the pool claimed "cross-family review is structurally
# unavailable" and workers asked for operator waivers. Probes showed glm-5.3 and
# tencent/hy4-preview answering HTTP 200 while NOT being advertised in
# /v1/models, and only qwen3.5:397b genuinely dead (503 with every candidate list
# empty). The old predicate could not tell "served but unadvertised" from "no live
# lane", and it returned the EMPTY SET whenever dispatch_gate dipped - one bad
# reading collapsed the whole pool.

_LIVE_MAP = [
    {"profile": "worker-reviewer-glm", "family": "zhipu", "cost_rank": 1,
     "model": "glm-5.3"},                       # served but NOT advertised
    {"profile": "worker-reviewer-kimi-code", "family": "moonshot", "cost_rank": 2,
     "model": "kimi-k2.7-code"},                # advertised
    {"profile": "worker-reviewer-qwen", "family": "alibaba", "cost_rank": 3,
     "model": "qwen3.5:397b"},                  # no lane at all
]


def test_proxy_default_is_ipv4_not_localhost():
    """`localhost` resolves to IPv6 ::1 first and hits an SSH reverse tunnel
    instead of the proxy, so the default must be explicit IPv4."""
    assert ra.PROXY_DEFAULT == "http://127.0.0.1:9099"
    assert "localhost" not in ra.PROXY_DEFAULT


def test_live_is_decided_by_probe_not_advertisement(monkeypatch):
    monkeypatch.setattr(ra, "_advertised_models", lambda **k: {"kimi-k2.7-code"})
    live = ra._live_profiles(_LIVE_MAP, use_cache=False,
                             probe=lambda m, **k: m in {"glm-5.3", "kimi-k2.7-code"})
    assert live == {"worker-reviewer-glm", "worker-reviewer-kimi-code"}, live


def test_no_probe_reproduces_the_old_advertised_only_behaviour(monkeypatch):
    monkeypatch.setattr(ra, "_advertised_models", lambda **k: {"kimi-k2.7-code"})
    live = ra._live_profiles(_LIVE_MAP, no_probe=True, use_cache=False)
    assert live == {"worker-reviewer-kimi-code"}, live


def test_dispatch_gate_false_must_not_empty_the_pool(monkeypatch):
    """A momentary can_dispatch=false is a capacity signal, NOT the verdict
    'no cross-family reviewer exists' - which is the false claim that produced
    the operator waivers."""
    monkeypatch.setattr(ra, "_dispatch_gate_can_dispatch", lambda **k: False)
    live = ra._live_profiles(_LIVE_MAP, use_cache=False, probe=lambda m, **k: True)
    assert live, "can_dispatch=false must never collapse the pool to empty"


def test_live_profiles_never_fabricates_a_lane_it_cannot_probe():
    live = ra._live_profiles(_LIVE_MAP, use_cache=False, probe=lambda m, **k: False)
    assert live == set()


# --- probe semantics: a burst is not an outage, an empty candidate list is ---

def _opener_seq(*responses):
    """Fake HTTP opener yielding a scripted (status, body) per call."""
    calls = {"n": 0}

    def _open(url, payload, timeout):
        i = min(calls["n"], len(responses) - 1)
        calls["n"] += 1
        return responses[i]

    return _open, calls


def test_probe_treats_503_with_empty_candidates_as_structurally_dead():
    opener, calls = _opener_seq((503, {"candidates_considered": [],
                                       "candidates_tried": []}))
    assert ra._probe_model("qwen3.5:397b", opener=opener, sleep=lambda s: None) is False
    assert calls["n"] == 1, "a deterministic no-lane verdict must not be retried"


def test_probe_retries_a_transient_503_burst_then_reports_live():
    """candidates_considered NON-empty means the lanes were tried and were busy -
    a burst. glm-5.3 measured exactly this shape and answered 200 minutes later."""
    busy = (503, {"candidates_considered": ["ours", "friend"], "candidates_tried": ["ours"]})
    opener, calls = _opener_seq(busy, busy, (200, {"choices": []}))
    assert ra._probe_model("glm-5.3", opener=opener, sleep=lambda s: None) is True
    assert calls["n"] == 3


def test_probe_gives_up_after_retries_if_the_lane_stays_busy():
    busy = (503, {"candidates_considered": ["ours"], "candidates_tried": ["ours"]})
    opener, calls = _opener_seq(busy)
    assert ra._probe_model("glm-5.3", opener=opener, retries=2, sleep=lambda s: None) is False
    assert calls["n"] == 3, calls


def test_live_flag_bypasses_probing_entirely(monkeypatch, capsys):
    def _boom(*a, **k):
        raise AssertionError("--live must not probe")

    monkeypatch.setattr(ra, "_live_profiles", _boom)
    monkeypatch.setattr(sys, "argv", ["reviewer_assign.py", "--json",
                                      "--author-family", "unknown",
                                      "--live", "worker-reviewer-glm"])
    assert ra.main() == 0
    import json as _json
    assert _json.loads(capsys.readouterr().out)["reviewer"] == "worker-reviewer-glm"


def test_cli_plain_path_passes_task_to_choose(monkeypatch, capsys):
    """The non-markers CLI path must thread `--task` into choose().

    Regression (2026-10-16): `--task spatial_review` was silently dropped on the
    plain path (only the --markers path passed it), so a spatial review query
    returned the cheap general lane instead of the OpenAI spatial reviewer.
    """
    seen = {}

    def _fake_choose(profiles, author_fam, live, review_class="simple", policy=None,
                     *, task=None, **kw):
        seen["task"] = task
        return "worker-reviewer-openai"

    monkeypatch.setattr(ra, "choose", _fake_choose)
    monkeypatch.setattr(ra, "load_config", lambda *a, **k: (P, None))
    monkeypatch.setattr(ra, "_live_profiles", lambda *a, **k: {p["profile"] for p in P})
    monkeypatch.setattr(ra, "provisioned_profiles", lambda *a, **k: {p["profile"] for p in P})
    monkeypatch.setattr(sys, "argv", [
        "reviewer_assign.py", "--json", "--author-family", "deepseek",
        "--review-class", "risky", "--task", "spatial_review",
        "--live", "worker-reviewer-openai"])
    assert ra.main() == 0
    assert seen.get("task") == "spatial_review", seen
    import json as _json
    assert _json.loads(capsys.readouterr().out)["reviewer"] == "worker-reviewer-openai"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn(); print("PASS", name)
