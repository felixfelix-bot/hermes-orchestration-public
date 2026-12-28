#!/usr/bin/env python3
"""kev_decisions.py — OpenRouter Decisions API client for Hermes.

Kev 4B is a *decision* model, not a chat model. It takes application state and
typed questions and returns calibrated probabilities (choice / noul / score),
with no generated text. This module is used by the async kanban classifier and
(later) the model-selection and dispatch-timing policies.

API: POST https://openrouter.ai/api/alpha/decisions
Model: jaredpalmer/kev-4b (8,192 ctx, $0.042/M input, output free)
Docs: https://openrouter.ai/docs/api/api-reference/alphadecisions/
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

DECISIONS_URL = "https://openrouter.ai/api/alpha/decisions"
DEFAULT_MODEL = "jaredpalmer/kev-4b"
DEFAULT_TIMEOUT_S = 2.5

# A 402 (insufficient credits) is not transient: every call fails in ~100ms and
# a 5-minute Kev run would hammer the billing endpoint 40x. Cool down for 15
# minutes, then probe once; a successful decision clears the marker.
CREDITS_COOLDOWN = Path(os.path.expanduser(
    "~/.hermes/bot/.kev_credits_cooldown"))
CREDITS_COOLDOWN_S = 900


def _credits_cooling() -> bool:
    try:
        return (CREDITS_COOLDOWN.exists()
                and time.time() - CREDITS_COOLDOWN.stat().st_mtime
                < CREDITS_COOLDOWN_S)
    except OSError:
        return False


def _mark_credits_cooling() -> None:
    try:
        CREDITS_COOLDOWN.parent.mkdir(parents=True, exist_ok=True)
        CREDITS_COOLDOWN.write_text(str(int(time.time())), encoding="utf-8")
    except OSError:
        pass


def _clear_credits_cooling() -> None:
    try:
        CREDITS_COOLDOWN.unlink()
    except OSError:
        pass
DEFAULT_BATCH_THRESHOLD = 0.70
DEFAULT_CONFIDENCE_THRESHOLD = 0.60

_LOG_LOCK = threading.Lock()

# Task classes must stay in sync with scripts/engine/src/task_capabilities.py.
TASK_CLASS_CRITERIA = {
    "coding": "Implementation, bug fix, refactor, tests, or other repo code work.",
    "code_review": "Review, audit, or critique of a diff, PR, or someone else's code.",
    "reasoning": "Logic, architecture, planning, or analysis with no code artifact.",
    "math": "Proofs, derivations, numeric analysis, or mathematical correctness.",
    "data": "CSV, dataset, dataframe, statistics, notebook, or data analysis.",
    "general": "Work that does not fit a more specific class.",
    "docs": "Documentation, handover notes, guides, or prose writing.",
    "mechanical": "Bulk mechanical edit (rename, version bump, lint, formatting).",
    "plotting": "Chart, plot, or figure generation/review.",
    "schematic_review": "Circuit, PCB, EDA, DRC, or schematic review.",
    "vision_general": "Image understanding where no finer visual class applies.",
}


def _env_candidates() -> list[Path]:
    home = Path.home()
    return [
        home / ".hermes" / ".env",
        home / ".hermes" / "profiles" / "manager" / ".env",
    ]


def api_key() -> str:
    """OpenRouter key from the environment, then the fleet dotenv files."""
    key = (os.environ.get("OPENROUTER_API_KEY") or "").strip()
    if key:
        return key
    for path in _env_candidates():
        try:
            for line in path.read_text(errors="ignore").splitlines():
                line = line.strip()
                if line.startswith("OPENROUTER_API_KEY=") and not line.startswith("#"):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
        except Exception:
            continue
    return ""


def remote_allowed() -> bool:
    """True only when the <1% cost guard explicitly permits remote Kev."""
    try:
        import kev_cost_guard
        ok, _reason, _stats = kev_cost_guard.check_remote_allowed()
        return bool(ok)
    except Exception:
        return False


def _backends_cfg() -> dict:
    try:
        import kev_backends
        return kev_backends.load_config()
    except Exception:
        return {}


def decide_local(state, questions, timeout_s: float = 5.0):
    """POST to the local Kev /v1/systemone service (async/local-first)."""
    cfg = _backends_cfg()
    c = cfg.get("kev_local") or {}
    url = os.environ.get("KEV_LOCAL_URL", "") or str(c.get("url") or "")
    if not url:
        return None
    model = str(c.get("model") or "kev-latest")
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps({"model": model, "state": state,
                             "questions": questions}, default=str).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=max(0.2, timeout_s)) as resp:
            obj = json.loads(resp.read().decode("utf-8", "replace"))
        if isinstance(obj, dict) and obj.get("answers"):
            obj.setdefault("model", model)
            obj.setdefault("_source", "kev_local")
            return obj
    except Exception:
        return None
    return None


def decide(state, questions, model: str = DEFAULT_MODEL,
           timeout_s: float = DEFAULT_TIMEOUT_S, retries: int = 1):
    """Call the hosted Decisions API. Returns the parsed dict or None.

    2026-12-24: gated by kev_cost_guard (<1% of total inference spend,
    fail-closed, kill switch). Local Kev is tried separately by decide_local.
    """
    key = api_key()
    if not key or not isinstance(state, (dict, list, str)) or not questions:
        return None
    if _credits_cooling():
        return None
    if not remote_allowed():
        return None
    body = json.dumps({"model": model, "state": state,
                       "questions": questions}, default=str).encode("utf-8")
    for attempt in range(max(0, retries) + 1):
        req = urllib.request.Request(
            DECISIONS_URL, data=body,
            headers={"Authorization": "Bearer " + key,
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=max(0.05, timeout_s)) as resp:
                obj = json.loads(resp.read().decode("utf-8", "replace"))
            if isinstance(obj, dict) and obj.get("answers"):
                _clear_credits_cooling()
                try:
                    import kev_cost_guard
                    kev_cost_guard.record_remote_spend(
                        obj.get("usage") or {}, model=model)
                except Exception:
                    pass
                return obj
            # A 200 without answers is an upstream error payload, not a
            # decision. Treat it as retryable instead of returning an empty
            # answer (the 2026-10-26 kev_no_choice spike).
            if attempt < retries:
                time.sleep(0.35 * (attempt + 1))
                continue
            return obj if isinstance(obj, dict) else None
        except urllib.error.HTTPError as exc:
            if exc.code == 402:
                _mark_credits_cooling()
                return None
            if exc.code in (429, 500, 502, 503, 524, 529) and attempt < retries:
                time.sleep(0.35 * (attempt + 1))
                continue
            return None
        except Exception:
            if attempt < retries:
                time.sleep(0.20 * (attempt + 1))
                continue
            return None
    return None


def _answer(resp: dict, key: str) -> dict:
    answers = (resp or {}).get("answers") or {}
    value = answers.get(key)
    return value if isinstance(value, dict) else {}


def _choice(resp: dict, key: str, allowed) -> str:
    value = str(_answer(resp, key).get("choice") or "")
    return value if value in allowed else ""


def _noul(resp: dict, key: str):
    try:
        value = float(_answer(resp, key).get("noul"))
        return max(0.0, min(1.0, value))
    except (TypeError, ValueError):
        return None


def _confidence(resp: dict, key: str) -> float:
    try:
        value = float(_answer(resp, key).get("confidence") or 0.0)
        return max(0.0, min(1.0, value))
    except (TypeError, ValueError):
        return 0.0


def _log(result: dict, card: dict, resp: dict | None, latency_ms: int) -> None:
    """Append a compact decision record for calibration; never raises."""
    try:
        path = Path.home() / ".hermes" / "bot" / "kev_decisions.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        rec = {
            "ts": time.time(),
            "kind": "task_classification",
            "board": card.get("board") or "",
            "task_id": str(card.get("id") or ""),
            "task_class": result.get("task_class"),
            "batch_eligible": bool(result.get("batch_eligible")),
            "batch_confidence": result.get("batch_confidence"),
            "confidence": result.get("confidence"),
            "classifier": result.get("classifier"),
            "model_version": result.get("model_version") or "",
            "latency_ms": latency_ms,
            "usage": (resp or {}).get("usage") or {},
        }
        line = json.dumps(rec, separators=(",", ":"))
        with _LOG_LOCK:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception:
        pass


def _deterministic(card: dict) -> dict:
    try:
        import task_capabilities as tc  # type: ignore
        return tc.classify_task(card.get("title") or "",
                                card.get("body") or "",
                                card.get("skills") or "")
    except Exception:
        return {"task_class": "general", "risk": "docs",
                "review_required": False, "confidence": 0.2,
                "classifier": "fallback", "axes": {}}


def deterministic_high_confidence(det: dict, config: dict | None = None) -> bool:
    """Return whether the deterministic classification is sufficient.

    The async producer and the classifier share this gate so only ambiguous or
    low-confidence cards can enter the local Kev queue.
    """
    cfg = config or {}
    try:
        gate = float(cfg.get("kev_deterministic_gate", 0.85))
    except (TypeError, ValueError):
        gate = 0.85
    ambiguous = cfg.get("kev_ambiguous_classes") or ["general"]
    if isinstance(ambiguous, str):
        ambiguous = [x.strip() for x in ambiguous.split(",") if x.strip()]
    try:
        confidence = float(det.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    task_class = str(det.get("task_class") or "general")
    return bool(gate > 0 and task_class not in set(ambiguous)
                and confidence >= gate)


def classify_card(card: dict, config: dict | None = None) -> dict:
    """Classify one card through Kev, with a deterministic fallback.

    Returns a dict shaped for task_classifier.upsert(). ``batch_eligible`` is
    the thresholded Kev answer; ``batch_confidence`` keeps the raw probability.
    """
    cfg = config or {}
    model = str(cfg.get("kev_model") or DEFAULT_MODEL)
    timeout_s = float(cfg.get("kev_timeout_ms") or 2500) / 1000.0
    batch_threshold = float(cfg.get("batch_eligible_threshold")
                            or DEFAULT_BATCH_THRESHOLD)
    conf_threshold = float(cfg.get("confidence_threshold")
                           or DEFAULT_CONFIDENCE_THRESHOLD)

    # 2026-12-17 cost control: deterministic-first confidence gate. High-
    # confidence unambiguous cards never pay for a Kev classification call.
    det = _deterministic(card)
    det_cls = str(det.get("task_class") or "general")
    try:
        det_conf = float(det.get("confidence") or 0.0)
    except (TypeError, ValueError):
        det_conf = 0.0
    if deterministic_high_confidence(det, cfg):
        axes = det.get("axes") if isinstance(det.get("axes"), dict) else {}
        return {
            "task_class": det_cls,
            "risk": str(det.get("risk") or "docs"),
            "review_required": bool(det.get("review_required", False)),
            "confidence": round(det_conf, 3),
            "classifier": "deterministic_high_conf",
            "model_version": "",
            "axes": axes or {},
            "requirements": {"axes": axes or {}, "batch_eligible": False,
                             "batch_confidence": 0.0},
            "batch_eligible": False,
            "batch_confidence": 0.0,
        }

    title = str(card.get("title") or "")
    try:
        body_max = int(cfg.get("kev_body_max_chars", 800))
    except (TypeError, ValueError):
        body_max = 800
    body = str(card.get("body") or "")[:max(80, body_max)]
    state = {
        "card": {
            "title": title,
            "body": body,
            "labels": card.get("skills") or "",
            "status": card.get("status") or "",
            "priority": card.get("priority"),
            "assignee": card.get("assignee") or "",
            "urgency": card.get("urgency") or "",
        }
    }
    questions = {
        "task_class": {
            "type": "choice",
            "instructions": "Which single class best describes the work this card requires?",
            "criteria": TASK_CLASS_CRITERIA,
        },
        "risk": {
            "type": "choice",
            "instructions": "Does completing this card change code or only documentation/process artifacts?",
            "criteria": {
                "code": "The card produces or changes code, tests, or executable artifacts.",
                "docs": "The card only produces documentation, notes, or process artifacts.",
            },
        },
        "review_required": {
            "type": "noul",
            "instructions": "Does this card require an independent review before it can be considered complete?",
            "criteria": {
                "true": "A code, security, spatial, or other review gate applies.",
                "false": "No independent review is required.",
            },
        },
        "batch_eligible": {
            "type": "noul",
            "instructions": (
                "Can this card tolerate asynchronous batch execution with a "
                "response window of minutes to hours, without blocking a user "
                "reply, a merge, or a time-critical gate?"
            ),
            "criteria": {
                "true": ("The result is not needed to answer the user or unblock a merge; "
                         "it can wait for a scheduled/batch run."),
                "false": ("A user, a merge, or a time-critical gate is waiting on the result; "
                          "it must run interactively or on the critical path."),
            },
        },
    }

    started = time.time()
    resp = None
    # Both backends are opt-in. In particular, disabling local Kev must never
    # silently turn an offline decision into a hosted OpenRouter request.
    local_enabled = bool(cfg.get("kev_local_enabled", False))
    remote_enabled = bool(cfg.get("kev_remote_enabled", False))
    if local_enabled:
        local_timeout_s = float(cfg.get("kev_local_timeout_ms")
                                or cfg.get("kev_timeout_ms") or 2500) / 1000.0
        resp = decide_local(state, questions,
                            timeout_s=max(0.5, local_timeout_s))
    # Local and hosted Kev are separate explicit lanes, not a fallback pair:
    # an unavailable offline local request must not unexpectedly spend remotely.
    if not local_enabled and remote_enabled:
        resp = decide(state, questions, model=model, timeout_s=timeout_s)
    latency_ms = int((time.time() - started) * 1000)
    if not isinstance(resp, dict):
        return None  # caller falls back to the deterministic classifier

    cls = _choice(resp, "task_class", TASK_CLASS_CRITERIA)
    conf = _confidence(resp, "task_class")
    low_conf = (not cls) or conf < conf_threshold
    if low_conf:
        cls = str(det.get("task_class") or "general")
        risk = str(det.get("risk") or ("code" if cls in
                    {"coding", "code_review", "schematic_review", "plotting", "math"}
                    else "docs"))
        review = bool(det.get("review_required", False))
        axes = det.get("axes") if isinstance(det.get("axes"), dict) else {}
        classifier = "kev_low_conf"
        conf = max(conf, float(det.get("confidence") or 0.0))
    else:
        risk = _choice(resp, "risk", ("code", "docs")) or (
            "code" if cls in {"coding", "code_review", "schematic_review",
                               "plotting", "math"} else "docs")
        review_prob = _noul(resp, "review_required")
        review = bool(review_prob is not None and review_prob >= 0.5)
        try:
            import task_capabilities as tc  # type: ignore
            axes = dict(tc.requirement_for(cls).axes)
        except Exception:
            axes = det.get("axes") if isinstance(det.get("axes"), dict) else {}
        classifier = "kev"

    batch_prob = _noul(resp, "batch_eligible")
    batch_eligible = bool(batch_prob is not None and batch_prob >= batch_threshold)

    result = {
        "task_class": cls,
        "risk": risk,
        "review_required": review,
        "confidence": round(float(conf), 3),
        "classifier": classifier,
        "model_version": str(resp.get("model") or ""),
        "axes": axes or {},
        "requirements": {"axes": axes or {}, "batch_eligible": batch_eligible,
                         "batch_confidence": batch_prob},
        "batch_eligible": batch_eligible,
        "batch_confidence": round(float(batch_prob or 0.0), 4),
    }
    _log(result, card, resp, latency_ms)
    return result


if __name__ == "__main__":  # tiny manual probe
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--title", required=True)
    ap.add_argument("--body", default="")
    args = ap.parse_args()
    print(json.dumps(classify_card({"title": args.title, "body": args.body}),
                     indent=1))
