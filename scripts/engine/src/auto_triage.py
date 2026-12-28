#!/usr/bin/env python3
"""auto_triage — inline Fleet auto (tier/auto) task triage.

This module reuses the exact Hermes/Kev pipeline rather than introducing a
parallel router or scoring system:

    task_capabilities.classify_task
      -> kev_model_policy.choose_tier
      -> kev_model_policy.build_band_candidates
           (quality_bands + flat_router live prices + snapshot dominance)
      -> kev_backends deterministic-first / Kev fallback selection
      -> flat_router.select_provider lane market (by the proxy, on the chosen
         concrete model)

Design constraints (see docs/plans/fleet-auto-tier-2026-12-15.md):
  * deterministic-first; the LLM decision backend is only called when the
    shared kev_backends.should_use_llm policy says the decision is ambiguous
    or premium;
  * Kev calls have a bounded wall-clock timeout and fail open to the shared
    deterministic band choice;
  * decisions are cached via the existing Kev decision cache (task hash, never
    raw prompt text);
  * the resolved model is sticky per conversation (X-Hermes-Session, or a hash
    of system prompt + first user message when the client sends no header);
  * ``.disable_auto_tier`` in ~/.hermes/bot is the kill switch: the proxy
    routes tier/auto like tier/fleet-3 instead.

Secrets/privacy: callers only send the trimmed latest user message to the Kev
backend; logs store a task hash and length, never the prompt text.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any

# Defaults are resolved dynamically from the environment so tests can point
# HERMES_HOME / HERMES_BOT_DIR at a temporary fleet directory.
BOT_DIR: str | None = None
TASK_TEXT_MAX_CHARS = 2000
SESSION_KEY_MAX_LEN = 120
DEFAULT_PRIORITY = 2
DEFAULT_TIMEOUT_S = 1.5

# Lazily imported shared pipeline modules. Tests may inject fakes here.
kp = None        # kev_model_policy
kb = None        # kev_backends
fr = None        # flat_router
tc = None        # task_capabilities
qb = None        # quality_bands
cp = None        # context_profiles

# Per-process conversation stickiness. Keyed by conversation session key.
_STICKY: dict[str, dict] = {}
_STICKY_LOCK = threading.Lock()


def _hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes"))


def _bot_dir() -> Path:
    if BOT_DIR:
        return Path(os.path.expanduser(str(BOT_DIR)))
    env = os.environ.get("HERMES_BOT_DIR")
    if env:
        return Path(os.path.expanduser(env))
    return _hermes_home() / "bot"


def auto_killswitch_path(bot_dir: str | Path | None = None) -> Path:
    return Path(bot_dir) / ".disable_auto_tier" if bot_dir else _bot_dir() / ".disable_auto_tier"


def auto_killswitch_active(bot_dir: str | Path | None = None) -> bool:
    """True when the operator kill switch exists (fail-open, never raises)."""
    try:
        return auto_killswitch_path(bot_dir).exists()
    except Exception:
        return False


def _candidate_paths() -> list[Path]:
    here = Path(__file__).resolve()
    repo = here.parents[3] if len(here.parents) >= 4 else here.parents[1]
    bot = _bot_dir()
    home = _hermes_home()
    return [
        bot,
        bot / "src",
        home / "scripts",
        repo / "scripts" / "engine",
        repo / "scripts" / "engine" / "src",
        repo / "scripts" / "fleet",
    ]


def _ensure_paths() -> None:
    for p in _candidate_paths():
        try:
            if p.is_dir() and str(p) not in sys.path:
                sys.path.insert(0, str(p))
        except Exception:
            continue


def _load_deps() -> None:
    """Import the shared modules lazily; tests can pre-inject globals."""
    global kp, kb, fr, tc, qb, cp
    _ensure_paths()
    if kp is None:
        try:
            import kev_model_policy as _kp  # type: ignore
            kp = _kp
        except Exception:
            pass
    if kb is None:
        try:
            import kev_backends as _kb  # type: ignore
            kb = _kb
        except Exception:
            pass
    if fr is None:
        try:
            import flat_router as _fr  # type: ignore
            fr = _fr
        except Exception:
            pass
    if tc is None:
        try:
            import task_capabilities as _tc  # type: ignore
            tc = _tc
        except Exception:
            pass
    if qb is None:
        try:
            import quality_bands as _qb  # type: ignore
            qb = _qb
        except Exception:
            pass
    if cp is None:
        try:
            import context_profiles as _cp  # type: ignore
            cp = _cp
        except Exception:
            pass


# ── request / conversation extraction ───────────────────────────────────────
def _header(headers: Any, name: str) -> str:
    if not headers:
        return ""
    try:
        val = headers.get(name)
        if val is None:
            lname = name.lower()
            for key in headers:
                if str(key).lower() == lname:
                    val = headers.get(key)
                    break
        return str(val or "").strip()
    except Exception:
        return ""


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif isinstance(part.get("content"), str):
                    parts.append(part["content"])
        return "\n".join(p for p in parts if p)
    if isinstance(content, dict):
        text = content.get("text")
        return text if isinstance(text, str) else ""
    return ""


def _body_dict(body: Any) -> dict:
    if isinstance(body, dict):
        return body
    if isinstance(body, (bytes, bytearray)):
        try:
            obj = json.loads(bytes(body).decode("utf-8", "replace"))
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}
    if isinstance(body, str):
        try:
            obj = json.loads(body)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}
    return {}


def _is_relay_attribution_session(value: str) -> bool:
    """True for the mesh relay's generic attribution header.

    router_mesh_relay.py injects ``X-Hermes-Session: meshrelay:<peer-ip>`` so
    api_calls ledger rows are attributable to the relay host. It is not a
    conversation identifier; using it as the sticky key would collapse every
    conversation from that peer into one sticky decision.
    """
    return str(value or "").strip().lower().startswith("meshrelay:")


def extract_context(body: Any, headers: Any = None,
                    explicit_session: str | None = None) -> dict:
    """Extract task text and a stable conversation key from a chat request.

    Preferred session key: ``X-Hermes-Session``. Otherwise hash the system
    prompt + FIRST user message (stable across tool loops and later turns).
    Only the latest user message is exposed as ``task_text`` (trimmed).
    """
    obj = _body_dict(body)
    messages = obj.get("messages") if isinstance(obj, dict) else []
    if not isinstance(messages, list):
        messages = []
    system_parts: list[str] = []
    first_user = ""
    latest_user = ""
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").lower()
        text = _content_text(msg.get("content"))
        if role in ("system", "developer"):
            if text:
                system_parts.append(text)
        elif role == "user":
            if not first_user and text:
                first_user = text
            if text:
                latest_user = text
        elif role == "tool" and not latest_user:
            # A malformed/converted request may start at a tool result.
            continue
    system_text = "\n".join(system_parts)
    if not first_user:
        first_user = latest_user
    task_text = (latest_user or "").strip()
    if len(task_text) > TASK_TEXT_MAX_CHARS:
        task_text = task_text[:TASK_TEXT_MAX_CHARS]

    explicit = (explicit_session or _header(headers, "X-Hermes-Session")
                or "").strip()
    # meshrelay.py injects X-Hermes-Session: meshrelay:<peer-ip> for attribution;
    # that identifies the relay host, not a conversation. Treat it like an
    # absent header so OpenCode turns still get per-conversation stickiness via
    # the system+first-user hash.
    if explicit and not _is_relay_attribution_session(explicit):
        key = explicit[:SESSION_KEY_MAX_LEN]
        source = "header"
    else:
        basis = (system_text + "\x00" + first_user).encode("utf-8", "replace")
        digest = hashlib.sha256(basis).hexdigest()[:24] if basis.strip(b"\x00") \
            else hashlib.sha256(b"empty-conversation").hexdigest()[:24]
        key = f"auto:conv-{digest}"
        source = "conversation_hash"
    task_hash = hashlib.sha256(task_text.encode("utf-8", "replace")).hexdigest()[:16]
    return {
        "session_key": key,
        "session_source": source,
        "task_text": task_text,
        "task_hash": task_hash,
        "task_chars": len(task_text),
    }


# ── conversation stickiness ─────────────────────────────────────────────────
def reset_sticky() -> None:
    """Clear the in-process stickiness table (tests / operator reset)."""
    with _STICKY_LOCK:
        _STICKY.clear()


def _sticky_params() -> tuple[float, int]:
    ttl_h = 24.0
    max_sessions = 10000
    try:
        _load_deps()
        if fr is not None:
            cfg, _bench = fr._tier_registry()
            if isinstance(cfg, dict):
                ttl_h = float(cfg.get("stickiness_ttl_hours") or ttl_h)
                max_sessions = int(cfg.get("stickiness_max_sessions") or max_sessions)
    except Exception:
        pass
    return max(60.0, ttl_h * 3600.0), max(1, max_sessions)


def _model_deliverable(model: str) -> bool:
    try:
        _load_deps()
        if not model or fr is None:
            return False
        cands = fr.select_provider(model, caller_class="internal")
        for c in cands or []:
            if getattr(c, "name", "fallback") == "fallback":
                continue
            try:
                cost = float(getattr(c, "effective_cost", float("inf")))
            except (TypeError, ValueError):
                cost = float("inf")
            if cost == cost and cost != float("inf"):
                return True
    except Exception:
        return False
    return False


def _sticky_get(session_key: str, now: float) -> dict | None:
    if not session_key:
        return None
    with _STICKY_LOCK:
        rec = _STICKY.get(session_key)
        if not rec:
            return None
        try:
            expires = float(rec.get("expires") or 0.0)
        except (TypeError, ValueError):
            expires = 0.0
        if now >= expires:
            _STICKY.pop(session_key, None)
            return None
        model = str(rec.get("chosen_model") or "")
    if not _model_deliverable(model):
        with _STICKY_LOCK:
            _STICKY.pop(session_key, None)
        return None
    out = dict(rec.get("decision") or {})
    out.update({
        "decision_source": "sticky",
        "original_source": rec.get("original_source"),
        "sticky": True,
        "cache_hit": False,
        "kev_used": False,
        "kev_attempted": False,
        "latency_ms": 0,
        "fallback": bool(out.get("fallback_reason")),
    })
    return out


def _sticky_put(session_key: str, decision: dict, now: float) -> None:
    if not session_key or not decision.get("ok") or not decision.get("chosen_model"):
        return
    ttl_s, max_sessions = _sticky_params()
    snapshot = {k: v for k, v in decision.items()
                if k not in ("sticky", "original_source")}
    rec = {
        "chosen_model": decision["chosen_model"],
        "chosen_cost_per_m": decision.get("chosen_cost_per_m"),
        "expires": now + ttl_s,
        "stored_at": now,
        "original_source": decision.get("decision_source"),
        "decision": snapshot,
    }
    with _STICKY_LOCK:
        if len(_STICKY) >= max_sessions:
            for k in list(_STICKY)[:max(1, max_sessions // 10)]:
                _STICKY.pop(k, None)
        _STICKY[session_key] = rec


# ── helpers ──────────────────────────────────────────────────────────────────
def _clamp_priority(priority: Any) -> int:
    try:
        p = int(priority)
    except (TypeError, ValueError):
        p = DEFAULT_PRIORITY
    return max(0, min(4, p))


_PRIORITY_URGENCY = {
    4: "urgent",
    3: "now",
    2: "normal",
    1: "low",
    0: "batch",
}


def _choice_from_answers(answers: Any) -> str:
    if not isinstance(answers, dict):
        return ""
    choice = ((answers.get("best_model") or {}).get("choice")
              if isinstance(answers.get("best_model"), dict) else "")
    return str(choice or "")


def _first_line(text: str, limit: int = 200) -> str:
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line[:limit]
    return ""


def _model_of(candidate: dict | None) -> str:
    return str((candidate or {}).get("model") or "")


def _decision_base(task_class: str, priority: int, risk: Any,
                   review_required: Any, tier: str, band_info: dict,
                   candidates: list[dict], started: float) -> dict:
    band_info = band_info or {}
    return {
        "ok": False,
        "fallback": True,
        "ts": time.time(),
        "task_class": task_class,
        "priority": priority,
        "risk": risk,
        "review_required": bool(review_required),
        "tier": tier,
        "band": band_info.get("band"),
        "requested_band": band_info.get("requested_band"),
        "band_source": band_info.get("source"),
        "eligible": [_model_of(c) for c in candidates],
        "considered": [
            {
                "model": c.get("model"),
                "provider": c.get("provider"),
                "cost_per_m": c.get("cost_per_m"),
                "score": c.get("score"),
                "quality_score": c.get("quality_score"),
                "bang_for_buck": c.get("bang_for_buck") or {},
                "headroom_per_dollar": c.get("headroom_per_dollar") or {},
                "composite_efficiency": c.get("composite_efficiency"),
                "band": c.get("band"),
                "tier_order": c.get("tier_order"),
            }
            for c in candidates
        ],
        "chosen_model": None,
        "chosen_provider": None,
        "chosen_cost_per_m": None,
        "decision_source": "none",
        "fallback_reason": None,
        "kev_used": False,
        "kev_attempted": False,
        "kev_backend": None,
        "cache_hit": False,
        "sticky": False,
        "latency_ms": int((time.time() - started) * 1000),
    }


def _choose_dict(candidates: list[dict], band_info: dict,
                 cfg: dict) -> dict | None:
    try:
        if kb is not None:
            chosen = kb.choose_candidate(candidates, band_info, cfg)
            if chosen:
                return chosen
    except Exception:
        pass
    try:
        if kp is not None:
            model = kp._preferred_fallback(candidates, band_info)
            if model:
                return next((c for c in candidates if c.get("model") == model), None)
    except Exception:
        pass
    return candidates[0] if candidates else None


def _bounded_cfg(cfg: dict, timeout_s: float) -> dict:
    out = copy.deepcopy(cfg or {})
    cap = max(0.05, min(float(timeout_s), 300.0))
    for name in ("ollama_cloud", "deepseek", "kev_local", "openrouter"):
        block = out.get(name)
        if isinstance(block, dict):
            try:
                cur = float(block.get("timeout_s") or cap)
            except (TypeError, ValueError):
                cur = cap
            block["timeout_s"] = max(0.05, min(cur, cap))
    return out


def _call_with_timeout(fn, timeout_s: float):
    """Run *fn* in a daemon thread and wait at most timeout_s seconds."""
    result: dict[str, Any] = {}
    done = threading.Event()

    def _worker() -> None:
        try:
            result["value"] = fn()
        except BaseException as exc:  # propagate to caller
            result["error"] = exc
        finally:
            done.set()

    t = threading.Thread(target=_worker, name="auto-triage-kev", daemon=True)
    t.start()
    if not done.wait(max(0.01, float(timeout_s))):
        raise TimeoutError("kev decision timed out")
    if "error" in result:
        raise result["error"]
    return result.get("value")


def estimate_request_tokens(body: Any) -> int:
    """Conservative text-only prompt token estimate (chars/4 + 512 reserve)."""
    try:
        obj = body
        if isinstance(body, (bytes, bytearray)):
            obj = json.loads(body.decode("utf-8", "replace"))
        if not isinstance(obj, dict):
            return 0
        chars = 0
        for m in obj.get("messages") or []:
            if isinstance(m, dict):
                chars += len(_content_text(m.get("content")))
        for key in ("tools", "functions", "tool_choice", "response_format"):
            val = obj.get(key)
            if val is not None:
                try:
                    chars += len(json.dumps(val, separators=(",", ":"), default=str))
                except Exception:
                    pass
        return (chars // 4) + 512 if chars else 0
    except Exception:
        return 0


def _triage_failure(reason: str, *, task_class: str = "general",
                    priority: int = DEFAULT_PRIORITY, tier: str = "tier/fleet-3",
                    band_info: dict | None = None, started: float | None = None,
                    risk: Any = None, review_required: Any = False) -> dict:
    out = _decision_base(task_class, priority, risk, review_required, tier,
                         band_info or {}, [], started or time.time())
    out["decision_source"] = "fallback"
    out["fallback_reason"] = reason
    return out


# ── core triage ──────────────────────────────────────────────────────────────
def triage_task(task_text: str, *, title: str | None = None,
                priority: int = DEFAULT_PRIORITY, urgency: str | None = None,
                risk: Any = None, review_required: Any = None,
                retry: bool = False, allow_llm: bool = True,
                timeout_s: float = DEFAULT_TIMEOUT_S,
                cfg: dict | None = None, decide_fn=None,
                candidates_fn=None, now: float | None = None,
                context_profile: str | None = None,
                request_tokens: int = 0, reserve_tokens: int = 0) -> dict:
    """Classify one task and choose an eligible model via the shared pipeline.

    No proxy/HTTP side effects: the returned decision names a concrete model
    that the caller routes through ``flat_router.select_provider``.
    """
    started = time.time()
    task_text = (task_text or "").strip()[:TASK_TEXT_MAX_CHARS]
    if not task_text:
        return _triage_failure("empty_task", started=started)
    _load_deps()
    if kp is None or kb is None or tc is None:
        return _triage_failure("triage_dependencies_unavailable", started=started)

    op_priority = _clamp_priority(priority)
    if urgency:
        try:
            op_priority = _clamp_priority(tc.operator_priority(urgency, op_priority))
        except Exception:
            pass
    band_urgency = urgency or _PRIORITY_URGENCY.get(op_priority, "normal")

    try:
        head_title = title if title is not None else _first_line(task_text)
        cls = tc.classify_task(head_title, task_text)
    except Exception:
        return _triage_failure("classifier_error", priority=op_priority,
                               started=started)
    task_class = str(cls.get("task_class") or "general")
    risk_val = cls.get("risk") if risk is None else risk
    review_val = (cls.get("review_required") if review_required is None
                  else review_required)
    try:
        tier = kp.choose_tier(task_class, op_priority)
    except Exception:
        return _triage_failure("tier_selection_error", task_class=task_class,
                               priority=op_priority, started=started,
                               risk=risk_val, review_required=review_val)
    band_info: dict = {}
    try:
        if candidates_fn is not None:
            candidates = candidates_fn(tier, op_priority, task_class) or []
        else:
            candidates, band_info = kp.build_band_candidates(
                tier, op_priority, task_class, urgency=band_urgency,
                risk=risk_val, review_required=bool(review_val),
                retry=bool(retry))
            candidates = candidates or []
    except Exception:
        return _triage_failure("candidate_build_error", task_class=task_class,
                               priority=op_priority, tier=tier,
                               started=started, risk=risk_val,
                               review_required=review_val)
    if isinstance(band_info, dict) and band_info.get("tier"):
        tier = str(band_info["tier"])
    profile = cp.normalize_profile(context_profile) if cp is not None else None
    raw_candidates = list(candidates or [])
    if profile and cp is not None:
        try:
            candidates = cp.filter_candidates(
                raw_candidates, profile, request_tokens=request_tokens,
                reserve_tokens=reserve_tokens)
        except Exception:
            candidates = []
    if not candidates:
        reason = ("no_eligible_candidates_for_context_profile"
                  if raw_candidates and profile else "no_eligible_candidates")
        out = _triage_failure(reason, task_class=task_class,
                              priority=op_priority, tier=tier,
                              band_info=band_info, started=started,
                              risk=risk_val, review_required=review_val)
        try:
            out["confidence"] = cls.get("confidence")
        except Exception:
            pass
        out.update({
            "context_profile": profile,
            "context_floor": (cp.floor_for_profile(profile) if profile and cp is not None else None),
            "chosen_effective_context": None,
        })
        return out

    try:
        if cfg is None:
            cfg = kb.load_config()
    except Exception:
        cfg = {}

    det = _choose_dict(candidates, band_info, cfg)
    det_model = _model_of(det)
    eligible = [_model_of(c) for c in candidates]
    dominated_models = (band_info or {}).get("dominated_models") or {}
    det_reason = None
    if det_model and kb is not None and hasattr(kb, "select_candidate"):
        try:
            _dc, det_reason = kb.select_candidate(candidates, band_info, cfg)
        except Exception:
            det_reason = None
    band = str((band_info or {}).get("band") or "")
    source = "deterministic_single" if len(candidates) == 1 else \
        f"deterministic_{band or 'quality'}"
    chosen_model = det_model
    fallback_reason = None
    kev_used = False
    kev_attempted = False
    kev_backend = None
    cache_hit = False
    ok = True

    use_llm = False
    if len(candidates) > 1 and allow_llm:
        try:
            use_llm = bool(kb.should_use_llm(candidates, band_info, cfg))
        except Exception:
            use_llm = False

    if use_llm:
        # Cache key reuses the Kev decision cache format. card_content_hash is
        # derived from the trimmed task text, never stored as raw text.
        content_hash = hashlib.sha256(
            ((title or "") + "\n" + task_text).encode("utf-8", "replace")
        ).hexdigest()[:16]
        row = {
            "card_content_hash": content_hash,
            "task_class": task_class,
            "priority": op_priority,
            "urgency": band_urgency,
            "risk": risk_val,
            "review_required": bool(review_val),
            "axes": cls.get("axes") or {},
            "confidence": cls.get("confidence"),
            "classifier": "deterministic",
            "context_profile": profile,
        }
        try:
            cache_key = kb.decision_cache_key(row, candidates, band_info, cfg)
        except Exception:
            cache_key = ""
        hit = None
        if cache_key and not cfg.get("no_cache"):
            try:
                hit = kp._cache_get(cache_key, float(cfg.get("cache_ttl_hours") or 24))
            except Exception:
                hit = None
        hit_choice = _choice_from_answers((hit or {}).get("answers"))
        if hit and hit_choice in eligible and hit_choice not in dominated_models:
            chosen_model = hit_choice
            source = "cache"
            cache_hit = True
        else:
            try:
                state = kp._state(row, tier, candidates, band_info)
                questions = kp._model_questions(candidates)
                bounded = _bounded_cfg(cfg, timeout_s)
                if decide_fn is not None:
                    resp = _call_with_timeout(
                        lambda: decide_fn(state, questions), timeout_s)
                else:
                    resp = _call_with_timeout(
                        lambda: kb.decide_with_fallback(
                            state, questions, candidates, band_info, bounded),
                        timeout_s)
                kev_attempted = True
                resp_choice = _choice_from_answers((resp or {}).get("answers"))
                resp_fallback = (resp or {}).get("_fallback_reason")
                if not isinstance(resp, dict):
                    source = "fallback"
                    fallback_reason = "kev_no_response"
                    chosen_model = det_model
                    ok = bool(det_model)
                elif resp_fallback:
                    # decide_with_fallback already returned the shared
                    # deterministic band choice when all backends failed.
                    source = "fallback"
                    fallback_reason = str(resp_fallback)
                    chosen_model = resp_choice if resp_choice in eligible else det_model
                    ok = bool(chosen_model)
                elif resp_choice in eligible and resp_choice not in dominated_models:
                    chosen_model = resp_choice
                    source = "kev"
                    kev_used = True
                    kev_backend = str((resp or {}).get("_source") or "kev")
                    try:
                        if cache_key:
                            kp._cache_put(cache_key, resp, kev_backend)
                    except Exception:
                        pass
                else:
                    source = "fallback"
                    fallback_reason = ("kev_choice_dominated"
                                       if resp_choice in dominated_models
                                       else "kev_choice_out_of_band"
                                       if resp_choice else "kev_no_choice")
                    chosen_model = det_model
                    ok = bool(det_model)
            except TimeoutError:
                source = "fallback"
                fallback_reason = "kev_timeout"
                kev_attempted = True
                chosen_model = det_model
                ok = bool(det_model)
            except Exception:
                source = "fallback"
                fallback_reason = "kev_error"
                kev_attempted = True
                chosen_model = det_model
                ok = bool(det_model)

    if chosen_model not in eligible or chosen_model in dominated_models:
        fallback_reason = fallback_reason or (
            "choice_dominated" if chosen_model in dominated_models
            else "choice_out_of_eligible_set")
        chosen_model = det_model
        source = "fallback"
        ok = bool(chosen_model)
    chosen_c = next((c for c in candidates if c.get("model") == chosen_model), None)
    if chosen_c is None:
        ok = False

    out = _decision_base(task_class, op_priority, risk_val, review_val, tier,
                         band_info, candidates, started)
    out.update({
        "ok": bool(ok),
        "fallback": bool((not ok) or fallback_reason),
        "confidence": cls.get("confidence"),
        "axes": cls.get("axes") or {},
        "chosen_model": chosen_model or None,
        "chosen_provider": (chosen_c or {}).get("provider"),
        "chosen_cost_per_m": (chosen_c or {}).get("cost_per_m"),
        "decision_source": source if ok else "fallback",
        "fallback_reason": fallback_reason if ok else (fallback_reason or "no_choice"),
        "kev_used": kev_used,
        "kev_attempted": kev_attempted,
        "kev_backend": kev_backend,
        "cache_hit": cache_hit,
        "dominated_models": dominated_models,
        "deterministic_model": det_model or None,
        "deterministic_reason": det_reason,
        "selection_reason": (det_reason if chosen_model == det_model
                             else "kev_choice"),
        "kev_agreement": bool(chosen_model and det_model
                              and chosen_model == det_model),
        "quality_score": (chosen_c or {}).get("quality_score"),
        "bang_for_buck": ((chosen_c or {}).get("bang_for_buck") or {}),
        "headroom_per_dollar": ((chosen_c or {}).get("headroom_per_dollar") or {}),
        "composite_efficiency": (chosen_c or {}).get("composite_efficiency"),
        "latency_ms": int((time.time() - started) * 1000),
        "context_profile": profile,
        "context_floor": (cp.floor_for_profile(profile)
                          if profile and cp is not None else None),
        "chosen_effective_context": (
            cp.effective_context(chosen_model) if cp is not None and chosen_model else None),
    })
    if now is not None:
        out["now"] = now
    return out


# ── request wrapper (context + kill switch + stickiness) ────────────────────
def triage_request(*, body: Any = None, headers: Any = None,
                   messages: list | None = None,
                   task_text: str | None = None,
                   explicit_session: str | None = None,
                   priority: int = DEFAULT_PRIORITY,
                   urgency: str | None = None,
                   risk: Any = None, review_required: Any = None,
                   allow_llm: bool = True,
                   timeout_s: float = DEFAULT_TIMEOUT_S,
                   cfg: dict | None = None, decide_fn=None,
                   candidates_fn=None, now: float | None = None,
                   use_stickiness: bool = True,
                   context_profile: str | None = None,
                   request_tokens: int = 0, reserve_tokens: int = 0,
                   bot_dir: str | Path | None = None) -> dict:
    """Full tier/auto request decision: context, kill switch, sticky, triage."""
    started = time.time()
    current_now = time.time() if now is None else float(now)
    try:
        _load_deps()
    except Exception:
        pass
    if cp is not None:
        profile = cp.normalize_profile(context_profile) if context_profile else None
    else:
        profile = (context_profile if context_profile in ("tier/auto", "tier/auto-1m")
                   else None)
    if request_tokens <= 0 and body is not None:
        request_tokens = estimate_request_tokens(body)
    if reserve_tokens <= 0:
        reserve_tokens = 8192
    if task_text is not None:
        explicit = (explicit_session or _header(headers, "X-Hermes-Session")
                    or "").strip()
        if explicit and not _is_relay_attribution_session(explicit):
            skey, ssource = explicit[:SESSION_KEY_MAX_LEN], "header"
        else:
            skey, ssource = "", "none"
        ctx = {
            "session_key": skey,
            "session_source": ssource,
            "task_text": (task_text or "").strip()[:TASK_TEXT_MAX_CHARS],
            "task_hash": hashlib.sha256((task_text or "").strip().encode(
                "utf-8", "replace")).hexdigest()[:16],
            "task_chars": len((task_text or "").strip()[:TASK_TEXT_MAX_CHARS]),
        }
        if not ctx["session_key"]:
            digest = hashlib.sha256(ctx["task_text"].encode(
                "utf-8", "replace")).hexdigest()[:24]
            ctx["session_key"] = f"auto:conv-{digest}"
            ctx["session_source"] = "conversation_hash"
    elif messages is not None:
        ctx = extract_context({"messages": messages}, headers, explicit_session)
    else:
        ctx = extract_context(body, headers, explicit_session)

    # Namespace sticky keys by profile so tier/auto and tier/auto-1m can never
    # inherit each other's resolved model. Default alias keeps its historical key.
    if profile and profile != "tier/auto":
        ctx["session_key"] = f"{profile}:{ctx.get('session_key') or 'none'}"

    if auto_killswitch_active(bot_dir):
        if profile == "tier/auto-1m":
            fb = (cp.fallback_model_for_profile(profile)
                  if cp is not None else None) or "deepseek/deepseek-v4.1-flash-1214"
            eff = cp.effective_context(fb) if cp is not None else None
            out = _triage_failure("auto_tier_disabled",
                                  priority=_clamp_priority(priority),
                                  tier="tier/fleet-3", started=started)
            out.update({
                "killswitch": True,
                "ok": True,
                "fallback": True,
                "chosen_model": fb,
                "chosen_effective_context": eff,
                "context_profile": profile,
                "context_floor": (cp.floor_for_profile(profile)
                                  if cp is not None else None),
                "decision_source": "killswitch",
            })
        else:
            out = _triage_failure("auto_tier_disabled",
                                  priority=_clamp_priority(priority),
                                  tier="tier/fleet-3", started=started)
            out.update({
                "killswitch": True,
                "context_profile": profile,
                "context_floor": (cp.floor_for_profile(profile)
                                  if cp is not None else None),
                "chosen_effective_context": None,
            })
        out["decision_source"] = "killswitch"
        out.update({
            "session_key": ctx["session_key"],
            "session_source": ctx["session_source"],
            "task_hash": ctx["task_hash"],
            "task_chars": ctx["task_chars"],
        })
        return out

    if use_stickiness:
        sticky = _sticky_get(ctx["session_key"], current_now)
        if sticky is not None:
            sticky.update({
                "ts": time.time(),
                "session_key": ctx["session_key"],
                "session_source": ctx["session_source"],
                "task_hash": ctx["task_hash"],
                "task_chars": ctx["task_chars"],
            })
            return sticky

    try:
        out = triage_task(
            ctx["task_text"], priority=priority, urgency=urgency,
            risk=risk, review_required=review_required, allow_llm=allow_llm,
            timeout_s=timeout_s, cfg=cfg, decide_fn=decide_fn,
            candidates_fn=candidates_fn, now=current_now,
            context_profile=profile, request_tokens=request_tokens,
            reserve_tokens=reserve_tokens)
    except Exception:
        out = _triage_failure("triage_exception",
                              priority=_clamp_priority(priority),
                              tier="tier/fleet-3", started=started)
    out.setdefault("context_profile", profile)
    if "context_floor" not in out and cp is not None:
        out["context_floor"] = cp.floor_for_profile(profile)
    out.update({
        "session_key": ctx["session_key"],
        "session_source": ctx["session_source"],
        "task_hash": ctx["task_hash"],
        "task_chars": ctx["task_chars"],
    })
    if use_stickiness and out.get("ok") and out.get("chosen_model"):
        _sticky_put(ctx["session_key"], out, current_now)
    return out


# ── observability ────────────────────────────────────────────────────────────
def decision_headers(decision: dict | None, served_model: str | None = None
                     ) -> list[tuple[str, str]]:
    """Response headers for a tier/auto decision (safe single-line values)."""
    d = decision or {}
    model = served_model or d.get("chosen_model") or ""
    fallback = d.get("fallback_reason") or ("1" if d.get("fallback") else "none")

    def _clean(v: Any) -> str:
        return str(v if v is not None else "").replace("\r", " ").replace("\n", " ").strip()

    return [
        ("X-Hermes-Triage-Tier", _clean(d.get("tier") or "")),
        ("X-Hermes-Triage-Band", _clean(d.get("band") or "none")),
        ("X-Hermes-Triage-Model", _clean(model)),
        ("X-Hermes-Triage-Source", _clean(d.get("decision_source") or "")),
        ("X-Hermes-Triage-Fallback", _clean(fallback or "none")),
        ("X-Hermes-Triage-Context-Profile", _clean(d.get("context_profile") or "")),
        ("X-Hermes-Triage-Context-Window", _clean(
            d.get("chosen_effective_context") or d.get("context_floor") or "")),
    ]


AUTO_TRIAGE_SCHEMA = """\
CREATE TABLE IF NOT EXISTS auto_triage (
    ts REAL NOT NULL,
    session_key TEXT,
    session_source TEXT,
    task_class TEXT,
    priority INTEGER,
    risk TEXT,
    review_required INTEGER,
    tier TEXT,
    band TEXT,
    chosen_model TEXT,
    chosen_provider TEXT,
    decision_source TEXT,
    fallback_reason TEXT,
    sticky INTEGER,
    kev_used INTEGER,
    kev_attempted INTEGER,
    kev_backend TEXT,
    cache_hit INTEGER,
    latency_ms INTEGER,
    task_hash TEXT,
    task_chars INTEGER,
    eligible TEXT,
    considered TEXT,
    context_profile TEXT,
    context_floor INTEGER,
    chosen_effective_context INTEGER
)"""

_AUTO_TRIAGE_ADDED_COLUMNS = (
    ("context_profile", "TEXT"),
    ("context_floor", "INTEGER"),
    ("chosen_effective_context", "INTEGER"),
)


def log_auto_triage(record: dict, db_path: str | Path | None = None) -> bool:
    """Persist one decision row in zai_usage.db's auto_triage table.

    Stores only metadata/hashes/candidate lists — never raw prompt text.
    Best-effort: returns False on error and never raises.
    """
    try:
        path = Path(db_path) if db_path else _bot_dir() / "zai_usage.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        rec = record or {}
        conn = sqlite3.connect(str(path), timeout=5)
        try:
            conn.execute(AUTO_TRIAGE_SCHEMA)
            existing = {row[1] for row in conn.execute("PRAGMA table_info(auto_triage)")}
            for col, sqltype in _AUTO_TRIAGE_ADDED_COLUMNS:
                if col not in existing:
                    conn.execute(f"ALTER TABLE auto_triage ADD COLUMN {col} {sqltype}")
            conn.execute(
                "INSERT INTO auto_triage (ts, session_key, session_source, "
                "task_class, priority, risk, review_required, tier, band, "
                "chosen_model, chosen_provider, decision_source, fallback_reason, "
                "sticky, kev_used, kev_attempted, kev_backend, cache_hit, "
                "latency_ms, task_hash, task_chars, eligible, considered, "
                "context_profile, context_floor, chosen_effective_context) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    float(rec.get("ts") or time.time()),
                    rec.get("session_key"),
                    rec.get("session_source"),
                    rec.get("task_class"),
                    rec.get("priority"),
                    rec.get("risk"),
                    int(bool(rec.get("review_required"))),
                    rec.get("tier"),
                    rec.get("band"),
                    rec.get("chosen_model"),
                    rec.get("chosen_provider"),
                    rec.get("decision_source"),
                    rec.get("fallback_reason"),
                    int(bool(rec.get("sticky"))),
                    int(bool(rec.get("kev_used"))),
                    int(bool(rec.get("kev_attempted"))),
                    rec.get("kev_backend"),
                    int(bool(rec.get("cache_hit"))),
                    int(rec.get("latency_ms") or 0),
                    rec.get("task_hash"),
                    rec.get("task_chars"),
                    json.dumps(rec.get("eligible") or [], default=str),
                    json.dumps(rec.get("considered") or [], default=str),
                    rec.get("context_profile"),
                    rec.get("context_floor"),
                    rec.get("chosen_effective_context"),
                ))
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception:
        return False
