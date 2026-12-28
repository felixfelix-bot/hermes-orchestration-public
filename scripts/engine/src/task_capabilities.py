"""task_capabilities — task-class -> required capability axes, and the
cross-family review gate.

Pure and dependency-free. This is the substrate the tier registry will consume
to add vision/spatial selection and to enforce reviewer independence. It does
not change routing by itself: `model_tiers.yaml` gains `min_*` minima and this
module supplies the vocabulary and the mapping.

Axes (each an ordered level):
  context    "small" | "large" | "huge"      (run-length tolerance)
  coding     "economy" | "solid" | "pro"     (mirrors model_benchmarks.yaml)
  tool_use   "ok" | "good" | "strong"
  reasoning  "basic" | "solid" | "deep"
  vision     "none" | "basic" | "strong"     (any-image understanding)
  spatial    "none" | "basic" | "strong"     (geometry/layout; plots, boards)
  chart      "none" | "basic" | "strong"     (chart/figure read+write)
  schematic  "none" | "basic" | "strong"     (circuit/EDA review)
  writing    "none" | "basic" | "strong"     (soft: prose/handover quality)
  research   "none" | "basic" | "strong"     (soft: source gathering/synthesis)
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# ── axes and their orderings ────────────────────────────────────────────────
LEVELS: dict[str, tuple[str, ...]] = {
    "context":   ("small", "large", "huge"),
    "coding":    ("economy", "solid", "pro"),
    "tool_use":  ("ok", "good", "strong"),
    "reasoning": ("basic", "solid", "deep"),
    "math":      ("none", "basic", "strong"),
    "data_analysis": ("none", "basic", "strong"),
    "vision":    ("none", "basic", "strong"),
    "spatial":   ("none", "basic", "strong"),
    "chart":     ("none", "basic", "strong"),
    "schematic": ("none", "basic", "strong"),
    # Soft axes: used for quality ranking, never a hard gate until measured.
    "writing":   ("none", "basic", "strong"),
    "research":  ("none", "basic", "strong"),
}


def level_at_least(axis: str, value: str, minimum: str) -> bool:
    """True when `value` meets `minimum` on `axis` (ordered). Unknown -> False."""
    order = LEVELS.get(axis)
    if order is None:
        return False
    try:
        return order.index(value) >= order.index(minimum)
    except ValueError:
        return False


@dataclass(frozen=True)
class Requirement:
    """A capability floor for a task class, plus why it exists."""

    axes: dict[str, str]
    why: str = ""

    def satisfied_by(self, capability: dict[str, str]) -> bool:
        """True when a model capability map meets every floor here.

        An axis the model does not declare is treated as its LOWEST level
        (fail-closed): an unknown capability must never satisfy a floor.
        """
        for axis, minimum in self.axes.items():
            declared = capability.get(axis, LEVELS[axis][0])
            if not level_at_least(axis, declared, minimum):
                return False
        return True


# ── task classes ────────────────────────────────────────────────────────────
#: Required floors per task class. Keep these SMALL and honest: a floor that is
#: higher than necessary excludes good models; one that is too low silently
#: mis-routes. Every entry names why it exists.
TASK_REQUIREMENTS: dict[str, Requirement] = {
    "coding": Requirement(
        {"coding": "solid", "tool_use": "good", "context": "large"},
        why="repo edits need solid code + reliable tools over a large context"),
    "code_review": Requirement(
        {"coding": "pro", "reasoning": "deep", "context": "large", "tool_use": "good"},
        why="a review must reason about unseen defects, not just pattern-match"),
    "reasoning": Requirement(
        {"reasoning": "deep", "context": "large"},
        why="logic/math correctness dominates"),
    "math": Requirement(
        {"reasoning": "deep", "math": "basic"},
        why="numeric/derivation accuracy dominates; math is a hard axis"),
    "data": Requirement(
        {"data_analysis": "basic", "coding": "solid", "tool_use": "good",
         "context": "large"},
        why="CSV/notebook analysis needs measured data handling + code/tools"),
    "general": Requirement({}, why="no floor; cheapest capable model wins"),
    "docs": Requirement(
        {}, why="documentation/handover; no code or tool floor"),
    "mechanical": Requirement(
        {}, why="mechanical bulk edit (rename/bump/lint); no reasoning floor"),
    "plotting": Requirement(
        {"coding": "solid", "chart": "strong", "spatial": "basic", "vision": "basic"},
        why="plots (e.g. proteomics) require reading AND writing figures; "
            "spatial for multi-panel layout"),
    "schematic_review": Requirement(
        {"schematic": "strong", "spatial": "strong", "vision": "strong",
         "reasoning": "deep", "coding": "solid"},
        why="circuit/board review needs high-resolution spatial + schematic "
            "understanding (balloon project)"),
    "vision_general": Requirement(
        {"vision": "basic"}, why="any-image tasks where no finer axis applies"),
}


def requirement_for(task_class: str) -> Requirement:
    """Requirement for a task class; unknown classes fail closed to `general`."""
    return TASK_REQUIREMENTS.get(task_class, TASK_REQUIREMENTS["general"])


# ── operator priority (0..4) ────────────────────────────────────────────────
#: Kanban's numeric priority is a 0-99 ranking (8 is the common default), NOT
#: the operator scale. Urgency is the human signal that maps cleanly; the raw
#: number is only a fallback when urgency is absent. `4 = urgent` is reserved
#: for an explicit urgent/critical signal or a very high raw number so the
#: OpenAI-premium lane is not over-allocated.
PRIORITY_LABELS = {4: "urgent", 3: "high", 2: "normal", 1: "low",
                   0: "background"}


def operator_priority(urgency: str | None, priority=None) -> int:
    """Map a kanban card to the operator priority scale (0=background..4=urgent)."""
    u = str(urgency or "").strip().lower()
    if u in ("urgent", "critical", "p0"):
        return 4
    if u == "now":
        return 3
    if u in ("soon", "normal", "high"):
        return 2
    if u in ("defer", "low"):
        return 1
    if u in ("batch", "background"):
        return 0
    try:
        p = int(priority or 0)
    except (TypeError, ValueError):
        p = 0
    if p >= 80:
        return 4
    if p >= 20:
        return 3
    if p >= 8:
        return 2
    if p >= 1:
        return 1
    return 0


# ── model families (for the cross-family review gate) ───────────────────────
#: family token -> substrings that identify it. Order matters: the FIRST match
#: wins, so put more specific tokens before generic ones.
_FAMILY_MARKERS: list[tuple[str, tuple[str, ...]]] = [
    ("openai",    ("gpt-", "o1", "o3", "o4", "codex", "chatgpt")),
    ("anthropic", ("claude", "opus", "sonnet", "haiku", "fable")),
    ("google",    ("gemini", "gemma", "palm")),
    ("deepseek",  ("deepseek",)),
    ("zai",       ("glm",)),
    ("moonshot",  ("kimi", "moonshot")),
    ("qwen",      ("qwen",)),
    ("minimax",   ("minimax",)),
    ("meta",      ("llama", "meta-")),
    ("mistral",   ("mistral", "codestral", "devstral")),
    ("xai",       ("grok",)),
    ("stepfun",   ("step-", "stepfun")),
]




def select_capable_models(
    task_class: str,
    capabilities: dict[str, dict[str, str]],
    *,
    order: list[str] | None = None,
) -> list[str]:
    """Model ids whose declared capability map meets the task's floor.

    ``capabilities`` maps ``model_id -> {axis: level}``; a model that does not
    declare an axis is treated as its lowest level (fail-closed). ``order``, when
    given, ranks the result by that priority list; models absent from it follow
    in input order. Pure: no I/O, no registry access — the caller supplies the
    measured capability map (see the canary harness).
    """
    req = requirement_for(task_class)
    capable = [m for m, cap in capabilities.items()
               if req.satisfied_by(cap if isinstance(cap, dict) else {})]
    if order:
        rank = {m: i for i, m in enumerate(order)}
        capable.sort(key=lambda m: rank.get(m, len(order)))
    return capable
def family_of(model_id: str) -> str:
    """Best-effort model family token; unknown models are their own family.

    Markers match at a token boundary (a whole ``-``/``/``-separated segment, a
    ``prefix-`` marker, or a startswith) rather than as a blind substring, so a
    short marker like ``o1`` cannot mislabel an unrelated id. The unknown case
    returns ``"unknown:" + model_id`` so two different unknown models are never
    treated as the same family (which would let a same-vendor pair through the
    review gate by accident).
    """
    m = (model_id or "").strip().lower()
    if not m:
        return "unknown:"
    segments = {seg for seg in re.split(r"[^a-z0-9]+", m) if seg}
    for family, markers in _FAMILY_MARKERS:
        for marker in markers:
            if marker.endswith("-"):
                if marker in m:
                    return family
            elif marker in segments or m.startswith(marker):
                return family
    return "unknown:" + m


def same_family(a: str, b: str) -> bool:
    return family_of(a) == family_of(b)


def review_pair_ok(author_model: str, reviewer_model: str) -> bool:
    """Cross-family review gate: the reviewer must differ from the author.

    Two models are independent only if their families differ. Unknown families
    never match (see :func:`family_of`), so an unrecognised pair is *allowed*
    only when the ids differ.
    """
    return family_of(author_model) != family_of(reviewer_model)


# ── deterministic task classification (WS5A fallback) ───────────────────────
# Cheap, dependency-free classification used when the precomputed cache is
# missing/stale and by the async worker before a learned model is promoted.
# It is intentionally conservative: unknown text -> "general".
_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("schematic_review",
     ("schematic", "pcb", "kicad", "circuit", "eda", "drc", "layout")),
    ("plotting",
     ("plot", "plotting", "chart", "figure", "graph", "visualize",
      "visualization")),
    ("code_review",
     ("review", "audit", "diff", "critique", "pull", "pr")),
    ("math",
     ("prove", "proof", "derive", "equation", "theorem", "math", "maths")),
    ("data",
     ("csv", "dataset", "dataframe", "pandas", "statistics", "statistical",
      "analytics", "notebook", "data analysis", "aggregate")),
    ("research",
     ("research", "investigate", "compare", "survey", "evaluate", "benchmark")),
    ("coding",
     ("fix", "bug", "implement", "feature", "refactor", "test", "build", "code",
      "repo", "commit", "merge", "dependency", "patch")),
    ("docs",
     ("docs", "documentation", "readme", "handover", "guide", "notes",
      "writeup", "document")),
    ("mechanical",
     ("bump", "rename", "lint", "format", "chore", "typo", "cleanup", "revert")),
)
_CODE_CLASSES = {"coding", "code_review", "schematic_review", "plotting",
                 "math", "data"}


def _label_words(labels) -> list[str]:
    if not labels:
        return []
    if isinstance(labels, str):
        raw = labels
        try:
            import json
            parsed = json.loads(raw)
        except Exception:
            parsed = raw
        if isinstance(parsed, list):
            return [str(x) for x in parsed]
        return [str(parsed)]
    if isinstance(labels, (list, tuple, set)):
        return [str(x) for x in labels]
    return [str(labels)]


def classify_task(title: str, body: str = "", labels=None) -> dict:
    """Deterministic card classification.

    Returns ``task_class``, ``risk`` (code/docs), ``review_required``,
    ``confidence`` and the capability ``axes`` for the class. Title terms are
    weighted 3x, labels 2x, body 1x. No I/O, no model call.
    """
    title_l = (title or "").lower()
    body_l = (body or "").lower()
    label_l = " ".join(_label_words(labels)).lower()

    best_cls, best_score = "general", 0
    for cls, words in _RULES:
        score = 0
        for word in words:
            pat = r"\b" + re.escape(word) + r"\b"
            if re.search(pat, title_l):
                score += 3
            if re.search(pat, label_l):
                score += 2
            if re.search(pat, body_l):
                score += 1
        if score > best_score:
            best_cls, best_score = cls, score

    risk = "code" if best_cls in _CODE_CLASSES else "docs"
    confidence = min(0.95, 0.5 + 0.05 * best_score) if best_score else 0.3
    return {
        "task_class": best_cls,
        "risk": risk,
        "review_required": risk == "code",
        "confidence": round(confidence, 3),
        "classifier": "deterministic",
        "axes": dict(requirement_for(best_cls).axes),
    }
