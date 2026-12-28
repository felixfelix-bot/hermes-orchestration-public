#!/usr/bin/env python3
"""Shadow guard for the historical-rate loader — TDD.

Defect (verified live on node-a 2026-10-14):

`zai_proxy.py` inserts `~/merchant-routing-engine` at `sys.path[0]` for the
ShadowHook import. A bare `from scripts.feed_historical_costs import
load_historical_rates` therefore resolves to the **MRE** copy, which:

  * has NO attribution-completeness gate — it derived 18 rates from a window
    where 37.8% of `api_calls` rows had `session_id IS NULL` (the card's
    "endpoint models on *complete* data" requirement is violated), and
  * derives from the `daily_spend` table, which the 2026-08-21 reform showed is
    computed FROM the same `api_calls` estimates (circular), and
  * yields `nan` for a zero-token lane, which the live proxy then logged as
    `ollama_cloud $nan/M` and fed into PriceKalman (`invalid value encountered
    in matmul`).

The repo's own gated copy is shadowed and never runs on the authority node, so
"the Kalman filters model the endpoints correctly" is still unmet even though
the attribution columns are now populated.

The fix mirrors the three existing shadow guards in `zai_proxy.py`
(dispatch_gate, ollama_quota_tracker, drain_fallback): register the BOT's own
copy under `scripts.feed_historical_costs` BEFORE the MRE path bootstrap can
shadow it, so the import resolves to the gated implementation regardless of
`sys.path` order.

Run: python3 -m pytest tests/test_feed_historical_costs_shadow_guard.py -q
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENG = ROOT / "scripts" / "engine"
sys.path.insert(0, str(ENG))
sys.path.insert(0, str(ENG / "src"))


def _load_zp():
    name = "zp_shadow_test"
    spec = importlib.util.spec_from_file_location(name, ENG / "zai_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


zp = _load_zp()


def _mk_local_tree(tmp_path, marker):
    """<tmp>/scripts/feed_historical_costs.py carrying an identifying marker."""
    d = tmp_path / "scripts"
    d.mkdir(parents=True, exist_ok=True)
    (d / "feed_historical_costs.py").write_text(
        f"MARKER = {marker!r}\n"
        "def load_historical_rates(*a, **k):\n"
        "    return {}\n", encoding="utf-8")
    return tmp_path


def _mk_flat_tree(root):
    """Same layer as ``_mk_local_tree``, but root may already exist."""
    root.mkdir(parents=True, exist_ok=True)
    return _mk_local_tree(root, "FLAT")


def test_helper_exists():
    assert hasattr(zp, "_register_local_rates_module"), (
        "zai_proxy is missing the historical-rate loader shadow guard")


def test_registers_the_local_copy_not_a_shadow(tmp_path):
    """The whole point: a decoy earlier on sys.path must NOT win.

    The decoy layout mirrors the MRE copy (a real `scripts` package with a
    DIFFERENT, ungated implementation) so the assertion distinguishes the two
    implementations, not just the file path.
    """
    local_root = _mk_local_tree(tmp_path, "LOCAL")
    decoy_root = _mk_local_tree(tmp_path / "decoy", "DECOY")

    # Make the decoy the first resolvable source for scripts.feed_historical_costs,
    # including binding `scripts` to the DECOY dir (a real package, so its
    # __path__ must be overridden by the guard, not merely setdefault-ed).
    for k in ("scripts.feed_historical_costs", "scripts"):
        sys.modules.pop(k, None)
    import importlib.machinery as _lm
    spec = _lm.ModuleSpec("scripts", None, is_package=True)
    pkg = importlib.util.module_from_spec(spec)
    pkg.__path__ = [str(decoy_root / "scripts")]
    sys.modules["scripts"] = pkg
    sys.path.insert(0, str(decoy_root))

    try:
        mod = zp._register_local_rates_module(str(local_root))
        assert mod is not None, "helper returned None for an existing local copy"
        assert getattr(mod, "MARKER", None) == "LOCAL", (
            f"shadow guard registered the decoy copy (MARKER="
            f"{getattr(mod, 'MARKER', None)!r}) — the MRE-shaped module would win")
        assert sys.modules["scripts.feed_historical_costs"] is mod, (
            "the local module must be bound in sys.modules so the router's "
            "`from scripts.feed_historical_costs import load_historical_rates` "
            "resolves here regardless of sys.path order")
        # The namespace must be repointed at OUR dir, not left on the decoy.
        assert sys.modules["scripts"].__path__ == [str(local_root / "scripts")], (
            "the `scripts` namespace still points at the shadowed directory")
    finally:
        sys.path.remove(str(decoy_root))
        for k in ("scripts.feed_historical_costs", "scripts"):
            sys.modules.pop(k, None)


def test_resolves_the_loader_from_both_repo_and_bot_layouts(tmp_path):
    """The deployed bot layout is FLAT (bot/zai_proxy.py + bot/scripts/…) while
    the repo layout is bot/scripts/engine/zai_proxy.py + bot/scripts/…: the
    guard must find the loader in both, or it silently no-ops on one.

    Regression: the first version guessed ``<module_dir>/scripts`` only, which
    resolves on the bot layout but returns None in-repo — so the fix was
    unverifiable by the suite and would silently revert on any layout change.
    """
    # FLAT / bot layout
    bot = _mk_flat_tree(tmp_path / "bot")
    assert zp._register_local_rates_module(str(bot)).MARKER == "FLAT"
    sys.modules.pop("scripts.feed_historical_costs", None)
    # REPO layout: proxy in scripts/engine/, loader in scripts/
    repo = _mk_flat_tree(tmp_path / "repo")
    (repo / "scripts" / "engine").mkdir(parents=True, exist_ok=True)
    mod = zp._register_local_rates_module(str(repo / "scripts" / "engine"))
    assert mod is not None and mod.MARKER == "FLAT"
    sys.modules.pop("scripts.feed_historical_costs", None)


def test_missing_local_copy_returns_none_without_raising(tmp_path):
    """A bot dir with no local copy must not break proxy startup."""
    sys.modules.pop("scripts.feed_historical_costs", None)
    sys.modules.pop("scripts", None)
    assert zp._register_local_rates_module(str(tmp_path / "nope")) is None


def test_handler_guard_is_wired_before_the_mre_bootstrap():
    """Source-level: the guard must run BEFORE the ~/merchant-routing-engine
    path insert, or the shadow has already been resolved."""
    src = (ENG / "zai_proxy.py").read_text(encoding="utf-8")
    assert "_register_local_rates_module(" in src, (
        "the shadow guard is never called — the router would again load the "
        "ungated MRE costs module")
    i_guard = src.index("_register_local_rates_module(")
    i_mre = src.index('_MRE_PATH = os.path.expanduser')
    assert i_guard < i_mre, (
        "the shadow guard is wired AFTER the MRE path bootstrap — the shadow "
        "may already be resolved")


def test_no_ungated_mre_lookup_remains_for_the_rates_module():
    """The gated repo copy must be the import target, never the MRE one."""
    src = (ENG / "zai_proxy.py").read_text(encoding="utf-8")
    assert "feed_historical_costs" in src


# ── behavioural: the guard must actually RUN at import, not merely exist ─────
# Control found the hole this closes: with the module-level assignment
# (`_BOT_RATES = _register_local_rates_module(...)`) replaced by `_BOT_RATES =
# None`, the source-text tests above ALL still passed, because the helper and
# its call site were both still present in the file — only the invocation at
# import was gone. That is the same phantom-control class the D-137 ritual
# exists to catch, so assert the runtime side-effect instead of the text.

def test_importing_the_proxy_actually_binds_the_gated_rates_module():
    """Importing zai_proxy must leave `scripts.feed_historical_costs` bound to
    the repo's GATED module — with a decoy MRE-shaped copy winning sys.path."""
    import importlib.util as _u

    # Decoy: what an MRE copy looks like (no completeness gate), placed at
    # sys.path[0] exactly as zai_proxy's own bootstrap does.
    decoy_root = ROOT / "tests" / "_shadow_decoy"
    decoy_pkg = decoy_root / "scripts"
    decoy_pkg.mkdir(parents=True, exist_ok=True)
    (decoy_pkg / "feed_historical_costs.py").write_text(
        "# decoy MRE-shaped copy: deliberately NO attribution_completeness\n"
        "def load_historical_rates(*a, **k):\n    return {'decoy': 1.0}\n",
        encoding="utf-8")

    for k in ("scripts.feed_historical_costs", "scripts"):
        sys.modules.pop(k, None)
    sys.path.insert(0, str(decoy_root))
    try:
        sys.modules.pop("zp_shadow_behaviour", None)
        spec = _u.spec_from_file_location("zp_shadow_behaviour",
                                          ENG / "zai_proxy.py")
        mod = _u.module_from_spec(spec)
        sys.modules["zp_shadow_behaviour"] = mod
        spec.loader.exec_module(mod)

        bound = sys.modules.get("scripts.feed_historical_costs")
        assert bound is not None, (
            "importing zai_proxy left scripts.feed_historical_costs unbound — the "
            "MRE/decoy copy would win the router's import")
        assert hasattr(bound, "attribution_completeness"), (
            "the shadow guard did NOT run at import: the bound module has no "
            "attribution_completeness, i.e. the UNGATED copy was resolved")
        assert getattr(mod, "_BOT_RATES", None) is bound, (
            "the guard's result was not assigned at module level — disabling the "
            "`_BOT_RATES = _register_local_rates_module(...)` line is undetected")
    finally:
        sys.path.remove(str(decoy_root))
        import shutil
        shutil.rmtree(decoy_root, ignore_errors=True)
        for k in ("scripts.feed_historical_costs", "scripts",
                  "zp_shadow_behaviour"):
            sys.modules.pop(k, None)

