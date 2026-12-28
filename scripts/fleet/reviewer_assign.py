#!/usr/bin/env python3
"""reviewer_assign.py — pick the CHEAPEST live reviewer that is NOT the author's family.

Policy (operator, 2026-09-17): reviews go to the cheapest review LLM whose family
differs from the worker that produced the work, and which has a live lane. This
replaces the old hard-pin to `worker-reviewer-kimi` (kimi-k3), which drained the
scarce neuralwatt lane and 503'd whenever kimi-k3's lanes were empty.

Operator policy (2026-09-22), internal kanban review path: the *creator* of a
review card must CHOOSE the reviewer family with this module — glm by default,
the author's family excluded, kimi only when no cheaper cross-family lane is
live — and pin gate 2 to a different cross-family (deepseek) where applicable.
`choose_markers()` returns exactly the `reviewer:<family>` / `gate2:<family>`
tokens such a card carries; `fleet_queue.reviewer_profile` maps the reviewer
token to `worker-reviewer-<family>` on whichever node claims the card.

Pure selection (`choose`, `choose_markers`) is separated from the live probe for
testability.

Usage:
  reviewer_assign.py --author-profile worker-heavy [--live p1,p2] [--json]
  reviewer_assign.py --markers [--author-family deepseek] [--live p1,p2] --json
  # prints the chosen profile name, or "skip"
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
_HOME = Path(os.path.expanduser("~/.hermes"))
_SCRIPTS = Path(__file__).resolve().parent


def _first_existing(*cands: Path) -> Path | None:
    for c in cands:
        try:
            if Path(c).is_file():
                return Path(c)
        except OSError:
            continue
    return None


def _asset(name: str) -> Path:
    """Deployed-or-repo location of a fleet review asset (map / cost policy).

    Resolution is layout-sensitive, and getting it wrong is silent: cron sets
    HERMES_HOME to a *profile* dir (`~/.hermes/profiles/manager`), so the old
    `HERMES/bot/<name>`-else-repo-relative lookup resolved
    `~/.hermes/profiles/state/fleet/...` and raised FileNotFoundError, which the
    review-card creator's chooser wrapper swallows — reviewer choice never
    engaged in production while every repo test passed (2026-09-23, t_7e34bae1).

    Try, in order: the HERMES bot dir (role install target), plain
    `~/.hermes/bot`, the module's own dir, then every ancestor's `state/fleet`
    (the repo/worktree layout).
    """
    cands = [HERMES / "bot" / name, _HOME / "bot" / name, _SCRIPTS / name]
    for base in (_SCRIPTS, *_SCRIPTS.parents[:6]):
        cands.append(base / "state" / "fleet" / name)
    return _first_existing(*cands) or (_SCRIPTS.parents[1] / "state" / "fleet" / name)


DEFAULT_MAP = _asset("review_family_priority.json")
DEFAULT_POLICY = _asset("review_cost_policy.json")

#: IPv4, explicitly. `localhost` resolves to `::1` first on this fleet, which
#: hits an SSH reverse tunnel rather than the proxy — every curl in the runbooks
#: says `127.0.0.1` for exactly this reason.
PROXY_DEFAULT = "http://127.0.0.1:9099"
PROXY = os.environ.get("ZAI_PROXY_URL", PROXY_DEFAULT)

#: The fleet_queue.reviewer_profile / reviewer-profile naming convention.
REVIEWER_PREFIX = "worker-reviewer-"

# Fallback family detection from a model id (used to map the author's profile).
_FAMILY_HINTS = {
    "glm": "zhipu", "zhipu": "zhipu", "kimi": "moonshot", "moonshot": "moonshot",
    "qwen": "alibaba", "alibaba": "alibaba", "deepseek": "deepseek",
    "gpt": "openai", "claude": "anthropic", "gemini": "google",
}


def family_of_model(model: str) -> str:
    m = (model or "").lower()
    for k, v in _FAMILY_HINTS.items():
        if k in m:
            return v
    return "unknown"


#: Capability ordinals (from each profile's benchmark class). A 'risky' review
#: requires capability >= pro, so a simple/cheap model can't take a risky review.
_CAP_RANK = {"solid": 1, "pro": 2}


def provisioned_profiles() -> set[str]:
    """Reviewer profile names that exist on THIS node (dispatchable there).

    A lane is only routable if the node that creates the card could also run
    it: `<root>/worker-reviewer-<f>/config.yaml` must exist. Root resolution
    mirrors `_asset()`: cron sets HERMES_HOME to a PROFILE dir (D-163), so
    `HERMES/profiles` can be wrong — a root only counts when it actually holds
    at least one reviewer profile, else we fall through to the plain home root.
    `REVIEWER_PROFILES_DIR` (os.pathsep-separated) overrides outright, for
    tests and for pointing at a foreign profiles tree.
    """
    cands: list[Path] = []
    env = os.environ.get("REVIEWER_PROFILES_DIR", "")
    if env:
        # An explicit override is honored STRICTLY (missing root -> nothing
        # routable): silently falling through to the host tree would make
        # overrides non-hermetic on a machine that happens to have profiles.
        cands = [Path(p) for p in env.split(os.pathsep) if p]
    else:
        cands = [HERMES / "profiles", _HOME / "profiles"]
    for root in cands:
        try:
            if not root.is_dir():
                continue
            names = {d.name for d in root.iterdir()
                     if d.is_dir() and d.name.startswith(REVIEWER_PREFIX)
                     and (d / "config.yaml").is_file()}
            if names:
                return names
        except OSError:
            continue
    return set()


def task_ok(profile: dict, task: str | None) -> bool:
    """A profile with a `tasks` restriction is eligible only for those tasks.

    A profile with no `tasks` field is a general reviewer (eligible always). This
    is how the OpenAI Codex reviewer (spatial_review only) stays out of ordinary
    code reviews while remaining pickable when a spatial review asks for it.

    `fallback_tasks` (2026-10-16) adds eligibility WITHOUT designation: a task in
    `fallback_tasks` makes the profile a pickable (price-ranked) candidate but
    never designated-first (see `_review_sort_key`). The OpenAI reviewer uses it
    to be the general code-review FALLBACK.
    """
    tasks = profile.get("tasks")
    fallback = profile.get("fallback_tasks")
    if not tasks and not fallback:
        return True  # unrestricted general reviewer
    if task is not None and (
            (tasks and task in tasks) or (fallback and task in fallback)):
        return True
    return False


# ── OpenAI Codex reviewer: quota-based price signal (2026-10-10) ────────────
#
# The OpenAI reviewer is a small subscription window. Rather than a hardcoded
# headroom switch, its review-selectability is driven by PRICE: the same
# quota-scarcity curve the router prices the lane with (allocation_policy.json
# -> openai_codex.quota_backoff). Cheap while the window is plentiful, backing
# off smoothly as it fills, and excluded (fail-CLOSED) when the window is
# exhausted or its quota file is unreadable.
_CODEX_FLOOR = 0.001  # the router's MIN_EFFECTIVE_PRICE floor for an included lane
# 2026-10-16: assumed weekly-used fraction when the quota bridge is unreadable but
# the lane shows live traffic. Equals the backoff START, so the multiplier is 1.0
# (available) without pretending the window is empty. See _codex_quota_used_frac.
_CODEX_DEGRADED_USED_FRAC = 0.30
# General-path (non-designated) ranking key for the OpenAI reviewer: a large
# finite sentinel so it is a true FALLBACK — a genuine cross-family lane always
# wins when one is live, and OpenAI is chosen only when none other is. Operator
# decision 2026-10-16 (fallback, not price-competing).
_OPENAI_FALLBACK_KEY = 1.0e6


def _nonneg_int(x) -> int | None:
    """A non-negative int from a JSON scalar, or None (fail closed).

    Rejects bool (a subclass of int), non-finite floats (inf/nan — `int(inf)`
    raises OverflowError), fractional/negative values, and non-numerics. Used to
    validate quota counters so a malformed snapshot fails CLOSED, never raises
    (cold review R2/R3, 2026-10-16)."""
    if isinstance(x, bool):
        return None
    if isinstance(x, int):
        return x if x >= 0 else None
    if isinstance(x, float):
        if not math.isfinite(x) or x < 0 or x != int(x):
            return None
        return int(x)
    return None


def _pct01(x) -> float | None:
    """A used-fraction in [0,1] from a percent value, or None (fail closed).

    Rejects bool, non-finite (inf/nan), and NEGATIVE percentages (an invalid
    domain — not silently clamped to 0). Values above 100 clamp to 1.0. Catches
    OverflowError too (`float(10**400)`), so a huge JSON integer fails closed."""
    if isinstance(x, bool):
        return None
    try:
        f = float(x)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(f) or f < 0:
        return None
    return min(1.0, f / 100.0)


def _codex_quota_used_frac() -> float | None:
    """Live Codex weekly used fraction (0..1), or None when unreadable.

    2026-10-16 (pr/xfamily-openai-fallback): an ERRORED snapshot that still shows
    live traffic means the quota *bridge* could not read /wham/usage, NOT that
    the lane is exhausted (the lane serves; the bridge is the broken part). The
    old code read the missing ``used_pct`` as 100% and fail-closed the OpenAI
    reviewer out of every general review — the "all-deepseek lane" defect. We
    instead return a conservative backoff-START fraction, so the reviewer is
    available (mult 1.0) but not treated as "empty". A snapshot with neither
    ``used_pct`` nor a traffic signal still returns None (fail closed). All
    inputs are validated through ``_pct01``/``_nonneg_int`` so a malformed value
    (non-finite, negative, bool, non-numeric) fails CLOSED rather than raising.
    """
    for path in (HERMES / "bot" / "codex_quota.json", _HOME / "bot" / "codex_quota.json"):
        try:
            q = json.loads(Path(path).read_text())
        except Exception:
            continue
        if not isinstance(q, dict):
            return None
        if "used_pct" in q:
            # An EXPLICITLY PRESENT percentage must be valid; if it is not, the
            # snapshot is malformed -> fail CLOSED (do NOT fall through to the
            # traffic-based path, which would wrongly enable the lane). Only an
            # ABSENT used_pct may use the documented degraded path. (review R4)
            frac = _pct01(q.get("used_pct"))
            if frac is None:
                return None
            return frac
        # Errored-but-demonstrably-serving: bridge unreadable, lane alive.
        tok7 = _nonneg_int(q.get("tokens_7d"))
        calls7 = _nonneg_int(q.get("calls_7d"))
        if q.get("error") and ((tok7 or 0) > 0 or (calls7 or 0) > 0):
            return _CODEX_DEGRADED_USED_FRAC
        return None
    return None


def _codex_review_mult() -> float:
    """Quota-based price multiplier for the OpenAI reviewer (single curve).

    Reuses allocation_policy.json -> openai_codex.quota_backoff +
    hard_cap. 1.0 while ``used <= start``; rises as the window fills; ``+inf``
    at/above ``hard_cap``. Fail-CLOSED (``+inf``) when the quota file or policy
    is unreadable, so the general path can never strangle the lane.
    """
    used = _codex_quota_used_frac()
    if used is None:
        return math.inf
    k: dict = {}
    try:
        pol = json.loads(_asset("allocation_policy.json").read_text())
        k = pol.get("openai_codex") or {}
    except Exception:
        return math.inf
    hard = float(k.get("hard_cap", 0.95))
    if used >= hard:
        return math.inf
    b = k.get("quota_backoff") or {}
    start = float(b.get("start", 0.30))
    if used <= start:
        return 1.0
    gain = float(b.get("gain", 40.0))
    exponent = float(b.get("exponent", 2.0))
    ceiling = float(b.get("ceiling", 1.0e6))
    frac = (used - start) / (1.0 - start)
    return min(ceiling, 1.0 + gain * (frac ** exponent))


def _review_sort_key(p: dict, task: str | None, codex_mult: float) -> tuple:
    """Cheapest-first key.

    The OpenAI reviewer is DESIGNATED-first (-1.0) only for a task in its
    ``tasks`` list (spatial/visual). On the general/fallback path it sorts LAST
    among cross-family candidates (``_OPENAI_FALLBACK_KEY``) so a genuine live
    lane always wins and OpenAI is chosen only when none other is — a true
    fallback, no longer price-competing against real lanes.
    """
    fam = p.get("family")
    cr = p.get("cost_rank", 999)
    if fam == "openai":
        tasks = p.get("tasks") or []
        if task is not None and task in tasks:
            return (-1.0, cr, p.get("profile", ""))  # spatial/visual: designated
        # Fallback: finite only when there is headroom, else inf (excluded).
        key = _OPENAI_FALLBACK_KEY if math.isfinite(codex_mult) else math.inf
        return (key, cr, p.get("profile", ""))
    return (float(p.get("cost_per_m", 0.0) or 0.0), cr, p.get("profile", ""))


def choose(profiles: list[dict], author_fam: str, live: set[str],
           review_class: str = "simple", policy: dict | None = None, *,
           task: str | None = None,
           provisioned: set[str] | None = None,
           codex_mult: float | None = None) -> str:
    """Cheapest live profile whose family != author_fam and capability meets the
    review class floor. Returns "" if none.

    simple (default): cheapest floor-meeting model (e.g. kimi-k2.7-code over
    kimi-k3). risky: capability >= pro (a stronger model is worth the cost).
    `task` gates profiles that declare a `tasks` restriction (e.g. spatial_review).
    `provisioned` (default: derived from this node's profile dirs) filters
    candidates to profiles a dispatcher here can actually spawn — a live model
    lane without a profile dir is an aspirational lane, never a routing target.
    """
    if provisioned is None:
        provisioned = provisioned_profiles()
    if codex_mult is None:
        codex_mult = _codex_review_mult()
    classes = (policy or {}).get("classes", {})
    min_rank = _CAP_RANK.get(classes.get(review_class, {}).get("min_capability", "solid"), 1)

    def _eligible(p: dict) -> bool:
        fam = p.get("family")
        if fam == author_fam or fam == "unknown":
            return False
        if p.get("profile") not in live or p.get("profile") not in provisioned:
            return False
        if _CAP_RANK.get(p.get("capability", "solid"), 1) < min_rank:
            return False
        tasks = p.get("tasks") or []
        fallback = p.get("fallback_tasks") or []
        # A DESIGNATED task (spatial/visual) is unconditional.
        if task is not None and task in tasks:
            return True
        # An unrestricted general reviewer (no task restrictions at all).
        if not tasks and not fallback:
            return True
        # FALLBACK path: a `fallback_tasks` match is ELIGIBLE (not designated).
        # The OpenAI reviewer is additionally price/QUOTA-gated on this path
        # (finite multiplier); its two fallbacks (a fallback_tasks match and the
        # general code-review path) both require live headroom. Other families'
        # fallback_tasks carry no quota curve. 2026-10-16.
        if task is not None and task in fallback:
            return fam != "openai" or math.isfinite(codex_mult)
        # OpenAI on the general path (no explicit fallback match): quota-gated.
        return fam == "openai" and math.isfinite(codex_mult)

    cands = [p for p in profiles if _eligible(p)]
    if not cands:
        return ""
    cands.sort(key=lambda p: _review_sort_key(p, task, codex_mult))
    return cands[0]["profile"]


def suffix(profile: str) -> str:
    """`worker-reviewer-glm` -> `glm` — the token a `reviewer:` marker carries.

    `fleet_queue.reviewer_profile` reverses this mapping
    (`reviewer:glm` -> `worker-reviewer-glm`), so a marker is only meaningful for
    profiles that follow the convention; anything else has no suffix.
    """
    p = (profile or "").strip()
    return p[len(REVIEWER_PREFIX):] if p.startswith(REVIEWER_PREFIX) else ""


def family_of_profile(profiles: list[dict], profile: str) -> str:
    for p in profiles:
        if p.get("profile") == profile:
            return str(p.get("family") or "unknown")
    return "unknown"


def choose_markers(profiles: list[dict], author_fam: str, live: set[str],
                   review_class: str = "simple",
                   policy: dict | None = None, *,
                   task: str | None = None,
                   provisioned: set[str] | None = None) -> dict[str, str]:
    """The `reviewer`/`gate2` marker families for one internal review card.

    gate 1 (`reviewer`) is the cheapest live cross-family model (`choose`).
    gate 2 (`gate2`) is the cheapest live model whose family differs from BOTH
    the author and gate 1 — a *second*, independent cross-family audit. Either
    value is "" when no such lane is live (the card creator then falls back to
    its static default rather than inventing a reviewer).

    `provisioned` (default: derived here) filters every candidate to profiles
    this node can spawn, so a marker is never emitted for a lane that is live
    but unprovisioned (card t_c76339fe).
    """
    if provisioned is None:
        provisioned = provisioned_profiles()
    codex_mult = _codex_review_mult()
    rev = choose(profiles, author_fam, live, review_class, policy, task=task,
                 provisioned=provisioned, codex_mult=codex_mult)
    if not rev:
        return {"reviewer": "", "gate2": ""}
    rev_fam = family_of_profile(profiles, rev)
    others = [p for p in profiles if str(p.get("family") or "") != rev_fam]
    gate2 = choose(others, author_fam, live, review_class, policy, task=task,
                   provisioned=provisioned, codex_mult=codex_mult)
    return {"reviewer": suffix(rev), "gate2": suffix(gate2)}


def marker_text(markers: dict | None) -> str:
    """`reviewer:glm gate2:ds` — the tokens a review card carries for the fleet.

    Empty parts are dropped, so a single-lane day yields `reviewer:glm` only.
    """
    parts = []
    for key in ("reviewer", "gate2"):
        value = (markers or {}).get(key) or ""
        if value:
            parts.append(f"{key}:{value}")
    return " ".join(parts)


def author_family(profile: str) -> str:
    """Family of the model an author profile is pinned to ("" profile -> unknown)."""
    if not profile:
        return "unknown"
    pin = ""
    try:
        cfg = (HERMES / "profiles" / profile / "config.yaml").read_text()
        for line in cfg.splitlines():
            if line.strip().startswith("default:"):
                pin = line.split(":", 1)[1].strip()
                break
    except Exception:
        pass
    return family_of_model(pin) or "unknown"


# ── liveness: PROBE the model, do not infer it from the catalog ──────────────
#
# Measured 2026-09-28 (tollgate-module-basic-go): the fleet kept reporting
# "cross-family review is structurally unavailable" and asking the operator for
# waivers, excusing the mandatory D-128 §4 gate. Direct probes at 127.0.0.1:9099
# showed every lane the witnesses called dead was ALIVE — glm-5.2/glm-5.3 ->
# 200, tencent/hy4-preview -> 200 (SiliconFlow), kimi-k3/kimi-k2.7-code -> 200.
# Only qwen3.5:397b was genuinely dead, and its 503 carried an EMPTY candidate
# list (`candidates_considered: []`), i.e. no provider declares that model.
#
# The old predicate had two independent bugs:
#   (a) it required the model to be ADVERTISED in /v1/models, but the router
#       serves ids it does not list — so a healthy lane looked missing;
#   (b) it returned the EMPTY SET whenever dispatch_gate dipped, so ONE bad
#       capacity reading became the verdict "no cross-family reviewer exists".
#
# Both are the same failure mode: a momentary observation promoted to a
# structural conclusion. Hence: probe, bound the probe, and never veto on gate.

#: Six reviewer models are probed per review-card creation, so every dimension is
#: bounded — concurrency, per-request timeout, retries, and a hard wall-clock.
PROBE_TIMEOUT = 6.0
PROBE_RETRIES = 2
PROBE_BACKOFF = 1.5
PROBE_BUDGET = 15.0
PROBE_CACHE_TTL = 60.0
_PROBE_CACHE = Path(tempfile.gettempdir()) / "reviewer_assign_live.json"


def _advertised_models(**_) -> set[str]:
    """Ids the router ADVERTISES in /v1/models.

    Advertisement is NOT liveness (see the block comment above). This exists only
    as the `--no-probe` fallback and as cache context.
    """
    try:
        with urllib.request.urlopen(f"{PROXY}/v1/models", timeout=8) as r:
            return {m.get("id") for m in json.loads(r.read()).get("data", [])}
    except Exception:
        return set()


def _dispatch_gate_can_dispatch(**_) -> bool:
    """Advisory capacity reading. NEVER a veto — see `_live_profiles`."""
    try:
        with urllib.request.urlopen(
                f"{PROXY}/v1/dispatch_gate?estimated_tokens=200000&task_type=coding",
                timeout=8) as r:
            return bool(json.loads(r.read()).get("can_dispatch", True))
    except Exception:
        return True


def _http_post_json(url: str, payload: dict, timeout: float) -> tuple[int, dict]:
    """POST JSON -> (status, body). Never raises on an HTTP error.

    Separated out so `_probe_model` can be driven by a scripted opener in tests.
    """
    import urllib.error

    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return getattr(r, "status", 200), json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}
    except Exception:
        return 0, {}


def _probe_model(model: str, *, opener=None, retries: int = PROBE_RETRIES,
                 timeout: float = PROBE_TIMEOUT, sleep=time.sleep) -> bool:
    """Can the router serve `model` RIGHT NOW? True iff it answers 2xx.

    Two DIFFERENT 503 shapes, and conflating them is the bug this fixes:
      * `candidates_considered == []` -> NO LANE DECLARES THIS MODEL. That is a
        config fact, not load, so it is deterministic and NOT retried.
      * a non-empty candidate list -> the lanes were dialled and were busy. That
        is a BURST, not an outage (glm-5.3 measured exactly this shape and answered
        200 minutes later), so it IS retried with a short backoff.
    """
    post = opener or _http_post_json
    payload = {"model": model, "max_tokens": 1,
               "messages": [{"role": "user", "content": "ok"}]}
    attempts = max(0, retries) + 1
    for attempt in range(attempts):
        status, body = post(f"{PROXY}/v1/chat/completions", payload, timeout)
        if 200 <= int(status or 0) < 300:
            return True
        if status == 503 and not body.get("candidates_considered"):
            return False            # structural no-lane; retrying cannot help
        if status and status != 503:
            return False            # a definitive non-503 rejection
        if attempt < attempts - 1:
            try:
                sleep(PROBE_BACKOFF * (attempt + 1))
            except Exception:
                pass
    return False


def _probe_profiles(profiles: list[dict], probe=None,
                    budget: float = PROBE_BUDGET) -> set[str]:
    """Concurrently probe every profile's model, bounded by `budget` seconds."""
    fn = probe or _probe_model
    wanted: list[tuple[str, str]] = [
        (str(p.get("profile")), str(p.get("model")))
        for p in profiles if p.get("model") and p.get("profile")]
    if not wanted:
        return set()
    live: set[str] = set()
    try:
        from concurrent.futures import ThreadPoolExecutor, wait

        with ThreadPoolExecutor(max_workers=min(6, len(wanted))) as ex:
            futs = {ex.submit(fn, model): prof for prof, model in wanted}
            done, _ = wait(list(futs), timeout=budget)
            for fut in done:
                try:
                    if fut.result():
                        live.add(futs[fut])
                except Exception:
                    pass
    except Exception:
        pass                        # probing must never break selection
    return live


def _cache_key(profiles: list[dict]) -> str:
    return "|".join(f"{p.get('profile')}:{p.get('model')}" for p in profiles)


def _cache_read(profiles: list[dict]) -> set[str] | None:
    try:
        data = json.loads(_PROBE_CACHE.read_text())
        if (data.get("key") == _cache_key(profiles)
                and time.time() - float(data.get("ts", 0)) < PROBE_CACHE_TTL):
            return set(data.get("live", []))
    except Exception:
        pass
    return None


def _cache_write(profiles: list[dict], live: set[str]) -> None:
    try:
        _PROBE_CACHE.write_text(json.dumps(
            {"key": _cache_key(profiles), "ts": time.time(), "live": sorted(live)}))
    except Exception:
        pass


def _live_profiles(profiles: list[dict], *, probe=None, no_probe: bool = False,
                   use_cache: bool = True) -> set[str]:
    """Profiles the router can actually serve right now.

    Liveness is PROBED per model. Two things must never happen here, both of which
    previously produced a false "structurally unavailable" verdict:
      * treating "not advertised in /v1/models" as dead;
      * letting a single `dispatch_gate` dip collapse the pool to EMPTY.
    """
    if no_probe:
        advertised = _advertised_models()
        return {p["profile"] for p in profiles
                if p.get("model") and (p["model"] in advertised
                                       or any(p["model"].split("/")[-1] in x
                                              for x in advertised))}
    if use_cache:
        cached = _cache_read(profiles)
        if cached is not None:
            return cached
    live = _probe_profiles(profiles, probe=probe)
    if use_cache:
        _cache_write(profiles, live)
    if live and not _dispatch_gate_can_dispatch():
        # Advisory ONLY. A capacity dip says nothing about which reviewer families
        # exist; reporting it as "no reviewer" is how the false waivers were born.
        print("reviewer_assign: dispatch_gate reports no dispatchable capacity; "
              "keeping probed live lanes (advisory only)", file=sys.stderr)
    return live


def load_config(map_path: str | None = None, policy_path: str | None = None
                ) -> tuple[list[dict], dict]:
    """(profiles, policy) from the deployed-or-repo default locations."""
    data = json.loads(Path(map_path or DEFAULT_MAP).read_text())
    profiles = data.get("profiles", []) if isinstance(data, dict) else data
    policy: dict = {}
    try:
        policy = json.loads(Path(policy_path or DEFAULT_POLICY).read_text())
    except Exception:
        pass
    return profiles, policy


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--author-profile", default="")
    ap.add_argument("--author-family", default="")
    ap.add_argument("--live", default="")
    ap.add_argument("--map", default=str(DEFAULT_MAP))
    ap.add_argument("--policy", default=str(DEFAULT_POLICY))
    ap.add_argument("--review-class", default="simple", choices=["simple", "risky"])
    ap.add_argument("--task", default="",
                    help="gate profiles with a `tasks` restriction (e.g. spatial_review)")
    ap.add_argument("--no-probe", action="store_true",
                    help="offline/air-gapped: fall back to /v1/models advertisement "
                         "instead of probing each reviewer model (less accurate)")
    ap.add_argument("--ignore-provisioning", action="store_true",
                    help="assume every lane is provisioned (aspirational queries); "
                         "default filters to profiles this node can actually spawn")
    ap.add_argument("--markers", action="store_true",
                    help="emit reviewer:/gate2: marker families (internal review cards)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    profiles, policy = load_config(args.map, args.policy)

    author_fam = args.author_family or author_family(args.author_profile)
    author_fam = author_fam or "unknown"

    live = (set(p.strip() for p in args.live.split(",") if p.strip())
            or _live_profiles(profiles, no_probe=args.no_probe))
    provisioned = ({p["profile"] for p in profiles} if args.ignore_provisioning
                   else provisioned_profiles())

    if args.markers:
        markers = choose_markers(profiles, author_fam, live, args.review_class, policy,
                                 task=(args.task or None), provisioned=provisioned)
        out = {
            "author_family": author_fam,
            "review_class": args.review_class,
            "live": sorted(live),
            "provisioned": sorted(provisioned),
            "reviewer": f"{REVIEWER_PREFIX}{markers['reviewer']}" if markers["reviewer"] else "skip",
            "gate2": f"{REVIEWER_PREFIX}{markers['gate2']}" if markers["gate2"] else "skip",
            "marker": marker_text(markers),
        }
        print(json.dumps(out) if args.json else (out["marker"] or "skip"))
        return 0

    picked = choose(profiles, author_fam, live, args.review_class, policy,
                    task=(args.task or None), provisioned=provisioned)
    out = {"author_family": author_fam, "review_class": args.review_class,
           "live": sorted(live), "provisioned": sorted(provisioned),
           "reviewer": picked or "skip"}
    if args.json:
        print(json.dumps(out))
    else:
        print(picked or "skip")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
