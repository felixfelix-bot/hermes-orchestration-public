#!/usr/bin/env python3
"""context_profiles — context-guarantee profiles for Fleet auto aliases.

The canonical per-(model, lane) effective-context metadata lives in
``state/fleet/model_context.yaml``.  A profile is a named minimum effective
context floor; the OpenCode/auto alias window is the minimum effective context
across every candidate/lane/fallback reachable from that profile.

Profiles:
  * ``tier/auto``     — default general pool, 262,144-token guarantee
  * ``tier/auto-1m``  — opt-in long-context pool, >= 1,000,000 guarantee

This module is read-only and pure; it never changes router state.
"""
from __future__ import annotations

import os
from pathlib import Path

try:
    import yaml
except Exception:  # pragma: no cover - PyYAML is present in the fleet venv
    yaml = None

DEFAULT_PROFILE = "tier/auto"
LONG_PROFILE = "tier/auto-1m"
PROFILE_ALIASES = (DEFAULT_PROFILE, LONG_PROFILE)
_CONFIG_CACHE: dict = {"mtime": 0.0, "path": None, "data": None}


def _repo_root() -> Path:
    here = Path(__file__).resolve()
    return here.parents[3] if len(here.parents) >= 4 else here.parents[1]


def config_paths() -> list[Path]:
    out = []
    env = os.environ.get("HERMES_MODEL_CONTEXT")
    if env:
        out.append(Path(os.path.expanduser(env)))
    home = Path(os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes"))
    bot = Path(os.environ.get("HERMES_BOT_DIR") or (home / "bot"))
    out += [bot / "model_context.yaml", _repo_root() / "state" / "fleet" / "model_context.yaml"]
    return out


def load_config(path: str | Path | None = None) -> dict:
    """Load the canonical context metadata (first readable copy, cached)."""
    candidates = [Path(path)] if path else config_paths()
    for p in candidates:
        try:
            if not p.is_file():
                continue
            mtime = p.stat().st_mtime
            if (not path and _CONFIG_CACHE.get("data") is not None
                    and _CONFIG_CACHE.get("mtime") == mtime
                    and _CONFIG_CACHE.get("path") == str(p)):
                return _CONFIG_CACHE["data"]
            if yaml is None:
                return {}
            data = yaml.safe_load(p.read_text()) or {}
            if not isinstance(data, dict):
                data = {}
            if not path:
                _CONFIG_CACHE.update({"mtime": mtime, "path": str(p), "data": data})
            return data
        except Exception:
            continue
    return {}


def normalize_profile(alias: str | None) -> str | None:
    if not isinstance(alias, str):
        return None
    a = alias.strip().lower()
    return a if a in PROFILE_ALIASES else None


def profile_names() -> tuple[str, ...]:
    return PROFILE_ALIASES


def profile_config(profile: str, cfg: dict | None = None) -> dict:
    cfg = cfg if cfg is not None else load_config()
    prof = (cfg.get("profiles") or {}).get(profile)
    return prof if isinstance(prof, dict) else {}


def floor_for_profile(profile: str, cfg: dict | None = None) -> int:
    prof = profile_config(profile, cfg)
    try:
        return int(prof.get("floor_context") or 0)
    except (TypeError, ValueError):
        return 0


def fallback_model_for_profile(profile: str, cfg: dict | None = None) -> str | None:
    fb = profile_config(profile, cfg).get("fallback_model")
    return str(fb) if fb else None


def _provider_lanes(model: str) -> set[str]:
    """Lanes that declare *model* in flat_router.PROVIDER_MODELS."""
    try:
        import flat_router as fr  # type: ignore
        return {str(lane) for lane, models in (fr.PROVIDER_MODELS or {}).items()
                if model in (models or set())}
    except Exception:
        return set()


def effective_context(model: str, cfg: dict | None = None,
                      lanes: set[str] | list[str] | None = None) -> int | None:
    """Minimum effective context across every lane the router can use.

    Unknown model/lane metadata fails closed (returns None).  If *lanes* is
    given, only those lanes are considered; otherwise lanes are discovered from
    flat_router.PROVIDER_MODELS (or, if unavailable in a pure test, all lanes
    listed in the metadata entry).
    """
    cfg = cfg if cfg is not None else load_config()
    entry = ((cfg.get("models") or {}).get(model))
    if not isinstance(entry, dict):
        return None
    meta_lanes = entry.get("lanes") or {}
    if not isinstance(meta_lanes, dict) or not meta_lanes:
        return None
    use_lanes = set(lanes) if lanes is not None else _provider_lanes(model)
    if not use_lanes:
        use_lanes = set(meta_lanes)
    vals: list[int] = []
    for lane in sorted(use_lanes):
        row = meta_lanes.get(lane)
        if not isinstance(row, dict):
            return None
        try:
            vals.append(int(row.get("effective_context")))
        except (TypeError, ValueError):
            return None
    return min(vals) if vals else None


def candidate_universe(tiers_cfg: dict) -> list[str]:
    out: list[str] = []
    for _name, tier in (tiers_cfg.get("tiers") or {}).items():
        if not isinstance(tier, dict):
            continue
        for m in list(tier.get("candidates") or []):
            if m and str(m) not in out:
                out.append(str(m))
        fb = tier.get("fallback_model")
        if fb and str(fb) not in out:
            out.append(str(fb))
    return out


def eligible_models_for_profile(profile: str, cfg: dict | None = None,
                                tiers_cfg: dict | None = None,
                                request_tokens: int = 0,
                                reserve_tokens: int = 0) -> list[str]:
    cfg = cfg if cfg is not None else load_config()
    if tiers_cfg is None:
        try:
            import yaml as _yaml
            from pathlib import Path as _P
            root = _repo_root()
            p = root / "state" / "fleet" / "model_tiers.yaml"
            tiers_cfg = _yaml.safe_load(p.read_text()) if p.is_file() else {}
        except Exception:
            tiers_cfg = {}
    floor = floor_for_profile(profile, cfg)
    need = max(floor, int(request_tokens or 0) + int(reserve_tokens or 0))
    out: list[str] = []
    for m in candidate_universe(tiers_cfg or {}):
        eff = effective_context(m, cfg)
        if eff is not None and eff >= need:
            out.append(m)
    return out


def computed_window(profile: str, cfg: dict | None = None,
                    tiers_cfg: dict | None = None) -> int | None:
    """Minimum effective context across every model reachable in *profile*."""
    cfg = cfg if cfg is not None else load_config()
    eligible = eligible_models_for_profile(profile, cfg, tiers_cfg)
    vals = [effective_context(m, cfg) for m in eligible]
    vals = [v for v in vals if v is not None]
    return min(vals) if vals else None


def validation_errors(cfg: dict | None = None, tiers_cfg: dict | None = None,
                      provider_models: dict | None = None,
                      registry: dict | None = None) -> list[str]:
    """Return a list of contract violations (empty = valid)."""
    cfg = cfg if cfg is not None else load_config()
    errs: list[str] = []
    if not isinstance(cfg, dict) or not cfg:
        return ["model_context.yaml missing or empty"]
    profiles = cfg.get("profiles") or {}
    for alias in PROFILE_ALIASES:
        prof = profiles.get(alias)
        if not isinstance(prof, dict):
            errs.append(f"missing profile {alias}")
            continue
        try:
            floor = int(prof.get("floor_context") or 0)
        except (TypeError, ValueError):
            errs.append(f"invalid floor_context for {alias}")
            continue
        if floor <= 0:
            errs.append(f"non-positive floor_context for {alias}")
        fb = prof.get("fallback_model")
        if fb:
            eff = effective_context(str(fb), cfg)
            if eff is None:
                errs.append(f"{alias} fallback_model {fb} lacks effective context")
            elif eff < floor:
                errs.append(f"{alias} fallback_model {fb} effective context {eff} < floor {floor}")

    models = cfg.get("models") or {}
    if not isinstance(models, dict) or not models:
        return errs + ["model_context.yaml has no models"]
    # provider_models is normally lane -> set(models); validate against that.
    declared_map: dict[str, set[str]] = {}
    if isinstance(provider_models, dict):
        for lane, lane_models in provider_models.items():
            if isinstance(lane_models, (set, list, tuple)):
                for mm in lane_models:
                    declared_map.setdefault(str(mm), set()).add(str(lane))
    for m, entry in models.items():
        if not isinstance(entry, dict):
            errs.append(f"model {m}: invalid entry")
            continue
        meta_lanes = entry.get("lanes") or {}
        if not isinstance(meta_lanes, dict) or not meta_lanes:
            errs.append(f"model {m}: no lanes metadata")
            continue
        try:
            vals = [int((row or {}).get("effective_context")) for row in meta_lanes.values()]
        except (TypeError, ValueError):
            errs.append(f"model {m}: invalid effective_context")
            continue
        if any(v <= 0 for v in vals):
            errs.append(f"model {m}: non-positive effective_context")
        declared = declared_map.get(m)
        if declared is not None:
            missing = sorted(set(declared) - set(meta_lanes))
            if missing:
                errs.append(f"model {m}: missing lane metadata for {missing}")
            extra = sorted(set(meta_lanes) - set(declared))
            if extra:
                errs.append(f"model {m}: metadata lanes not declared in router {extra}")
        meff = entry.get("min_effective_context")
        if meff is not None:
            try:
                if int(meff) != min(vals):
                    errs.append(f"model {m}: min_effective_context != min(lanes)")
            except (TypeError, ValueError):
                errs.append(f"model {m}: invalid min_effective_context")

    tiers_cfg = tiers_cfg or {}
    for m in candidate_universe(tiers_cfg):
        if m not in models:
            errs.append(f"tier candidate/fallback {m} missing from model_context.yaml")
    for alias in PROFILE_ALIASES:
        if alias not in profiles:
            continue
        eligible = eligible_models_for_profile(alias, cfg, tiers_cfg)
        if not eligible:
            errs.append(f"{alias}: no eligible models")
            continue
        win = computed_window(alias, cfg, tiers_cfg)
        floor = floor_for_profile(alias, cfg)
        if win is None or win < floor:
            errs.append(f"{alias}: computed window {win} < floor {floor}")
        if registry is not None:
            got = registry.get(alias)
            if got is None or int(got) != int(win):
                errs.append(f"{alias}: registry window {got} != computed {win}")
    return errs


def filter_candidates(candidates: list[dict], profile: str | None,
                      cfg: dict | None = None,
                      request_tokens: int = 0,
                      reserve_tokens: int = 0) -> list[dict]:
    """Filter priced candidates to those satisfying *profile*.

    ``profile=None`` or an unknown profile returns the candidates unchanged so
    non-auto callers/tests are not affected.  Requests larger than a model's
    effective context are also excluded (fail-closed runtime guard).
    """
    if not profile:
        return list(candidates or [])
    cfg = cfg if cfg is not None else load_config()
    floor = floor_for_profile(profile, cfg)
    need = max(floor, int(request_tokens or 0) + int(reserve_tokens or 0))
    out: list[dict] = []
    for c in candidates or []:
        m = str(c.get("model") or "")
        eff = effective_context(m, cfg)
        if eff is not None and eff >= need:
            out.append(c)
    return out
