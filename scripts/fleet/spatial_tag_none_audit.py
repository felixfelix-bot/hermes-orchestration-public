#!/usr/bin/env python3
"""spatial_tag_none_audit.py — audit `spatial_tag: none` opt-outs on a board.

The `spatial_tag_decision` gate (scoped boards: balloon, esp32-balloon-
integration, proteomics) forces every card EITHER to declare a spatial trigger
OR to record a reasoned `spatial_tag: none` opt-out. A card can carry BOTH; the
gate fails CLOSED (the trigger wins), so the card is treated as spatial DESPITE
its opt-out claim — the contradiction this audit names. Mass-backfilled opt-outs
(e.g. the 2026-10-16 backfill) make the opted-out set untrustworthy.

This module is PURE LOGIC (the caller owns I/O). It classifies each opt-out card
in a strongest-evidence-first order and NEVER edits a live board:

  * contradiction  — the GATE'S OWN predicate (`visual_artifact_declared`, with
                     the gate's own tag extraction) says spatial while the card
                     says `spatial_tag: none`.
  * hard-geometry  — unambiguous geometry evidence: board-format tokens
                     (`kicad_pcb`, `gerbers`, `netlist`, `pcbnew`, `stackup`),
                     a board-format FILENAME whose final extension is a board
                     format (`sensor.gbr`, `hub.kicad_pro`, `rules.dru` —
                     never `sensor.gbr.txt`), or an ambiguous token
                     (`drc`/`drill`/`bom`/`cpl`, including `drill file(s)`)
                     on the SAME LINE as a strictly PCB-specific token.
  * soft-geometry  — a token-aware board/circuit word only.
  * unverified     — no evidence found; the opt-out may still be wrong, so this
                     bucket is NOT certified "correct".
  * no-optout      — the card records a `spatial_tag` decision that is not an
                     opt-out (or no decision text at all).

Trigger detection delegates to the live gate module (imported from the repo),
so vocabulary and tag extraction can never drift. The fallback (used only when
the gate module is unavailable) mirrors the gate's rules as closely as
possible, and `audit()` reports `gate_available` so a fallback run is visibly
weaker — it is never silently equivalent.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve()
for _c in (_HERE.parent, *(_p / "scripts" / "governance" for _p in _HERE.parents[:6])):
    if _c.is_dir() and str(_c) not in sys.path:
        sys.path.insert(0, str(_c))

try:  # the live gate is the authority for trigger detection
    from gate_engine import (  # type: ignore
        known_tags as _gate_known_tags,
        tag_tokens as _gate_tag_tokens,
        visual_artifact_declared as _gate_visual_artifact_declared)
    _GATE = True
except Exception:  # pragma: no cover - fallback below; parity test requires import
    _GATE = False
    _gate_known_tags = None  # type: ignore
    _gate_tag_tokens = None  # type: ignore
    _gate_visual_artifact_declared = None  # type: ignore

# Fallback vocabulary, used ONLY when the gate module cannot be imported. It
# mirrors VISUAL_TRIGGER_TAGS / the visual extension set; `audit()` reports
# `gate_available: False` whenever this is in play.
_FALLBACK_TRIGGER_TAGS = {"visual", "pcb", "schematic", "eda", "circuit", "layout"}
_FALLBACK_VISUAL_EXTS = (
    ".png", ".svg", ".pdf", ".jpg", ".jpeg", ".webp",
    ".gbr", ".kicad_pcb", ".dxf", ".stl", ".step", ".dot",
)

RE_NONE = re.compile(
    r"^[ \t>*+\-#]*spatial_tag[ \t]*[:=][ \t]*none\b", re.I | re.M)
RE_TAGS_LINE = re.compile(
    r"^[ \t>*+\-#]*tags[ \t]*[:=][ \t]*(.+)$", re.I | re.M)
RE_VISUAL_ARTIFACT = re.compile(
    r"^\s*visual_artifact\s*[:=]\s*(\S+)", re.I | re.M)

# Token-aware matching: word boundaries stop "onboarding" matching "board",
# "bomb" matching "bom", and "carbon footprint" manufacturing PCB evidence.
# Deliberately EXCLUDED as standalone evidence: bare "footprint"/"drill" (the
# everyday words — "carbon footprint", "fire drill") and bare
# "via"/"bom"/"cpl" in prose. The audit may under-call "hard"; it must never
# manufacture evidence.
# NOTE: "drill file(s)" is deliberately NOT here — "Archive fire drill
# files" is ordinary safety-English. Drill-file evidence upgrades only via the
# ambiguous-token path (same line as strictly PCB-specific context).
_HARD_WORD_RE = re.compile(
    r"(?<![\w-])(?:kicad_pcb|kicad|gerber|gerbers|netlist|stackup|pcbnew|"
    r"copper\s+pour)(?![\w-])", re.I)
# A filename-like run: everything up to a delimiter. The run consumes ANY
# non-delimiter character (combining marks, CJK, emoji — all of it), so the
# FINAL extension of the COMPLETE run decides and nothing can be truncated
# into a board-format extension. "sensor.gbr" is board evidence;
# "sensor.gbr.txt" and "sensor.gbr\u0301.txt" are NOT (their real final
# extensions are .txt). Trailing sentence dots are trimmed.
_FILENAME_RUN_RE = re.compile(r"[^\s\"'`()\[\]{}<>,;:!?|\\/*=]+")
_BOARD_FILE_EXTS = {
    "gbr", "gbrjob", "kicad_pcb", "kicad_sch", "kicad_pro", "kicad_dru",
    "dru", "lbr", "dsn", "ses", "kicad_mod",
}
# Board words provide SOFT context only (queue for human review).
_BOARD_WORD_RE = re.compile(
    r"(?<![\w-])(?:board|boards|pcb|pcbs|schematic|route|routes|routing|routed|"
    r"copper|layer|layers|placement|solder|soldering|silkscreen|enclosure|stl|"
    r"gerber)(?![\w-])", re.I)
# Ambiguous tokens (drc/drill/bom/cpl) upgrade to hard ONLY when a strictly
# PCB-specific token (no common non-PCB English reading — 'solder' plumbing
# and 'schematic' plumbing diagrams are OUT) occurs on the SAME LINE. Generic
# words (board of directors, evacuation routes, product placement, copper
# plumbing) can never upgrade their own homonyms, and unrelated mentions on
# different lines never combine.
_AMBIG_UPGRADE_CONTEXT_RE = re.compile(
    r"(?<![\w-])(?:pcb|pcbs|kicad|kicad_pcb|kicad_sch|kicad_pro|gerber|"
    r"gerbers|netlist|stackup)(?![\w-])", re.I)
_AMBIGUOUS_HARD_RE = re.compile(r"(?<![\w-])(?:drc|drill|bom|cpl)(?![\w-])", re.I)

_known_tags_cache: list[str] | None = None


def _as_text(value) -> str:
    """Coerce a possibly-None/odd field to text; never raise."""
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _fallback_visual_artifact_declared(text: str, tags=None) -> bool:
    """Mirror of the gate predicate for when the gate module is unavailable."""
    if tags and any(str(t).strip().lower() in _FALLBACK_TRIGGER_TAGS for t in tags):
        return True
    for m in RE_VISUAL_ARTIFACT.finditer(text or ""):
        path = m.group(1)
        low = path.lower()
        if ("://" not in low and not low.endswith(("/", "\\"))
                and low.endswith(_FALLBACK_VISUAL_EXTS)):
            return True
    return False


def _declared_tags(text: str) -> list[str]:
    """Tags from the card's `tags:` line, via the gate's own parser.

    Gate available: the gate's `tag_tokens` output verbatim (its known-tag set
    is NOT mutated — the gate predicate decides which tags trigger). Fallback:
    the documented fallback vocabulary.
    """
    if _GATE and _gate_tag_tokens is not None:
        return _gate_tag_tokens(text or "", set(_gate_known_tags() or ()))
    m = RE_TAGS_LINE.search(text or "")
    if not m:
        return []
    return [t for t in (x.strip().lower()
                        for x in re.split(r"[,|\s]+", m.group(1)))
            if t in _FALLBACK_TRIGGER_TAGS]


def _board_filename(text: str) -> bool:
    """A complete filename run whose FINAL extension is a board format."""
    for run in _FILENAME_RUN_RE.findall(text):
        if "." not in run:
            continue
        ext = run.rstrip(".").rsplit(".", 1)[-1].lower()
        if ext in _BOARD_FILE_EXTS:
            return True
    return False


def _strip_filenames(text: str) -> str:
    """Replace filename runs (runs containing a dot) with an inert barrier.

    A plain space would let separated words fuse into matched phrases, and
    leaving the run would let words hide inside compound filenames.
    """
    return _FILENAME_RUN_RE.sub(
        lambda m: "·" if "." in m.group(0) else m.group(0), text)


def _hard_geometry_evidence(bare_text: str) -> bool:
    """Unambiguous hard evidence in filename-stripped text.

    1. hard WORD tokens, or
    2. an ambiguous token on the SAME LINE as a strictly PCB-specific token.

    Callers strip filename tokens first so no word ("kicad_pcb", "drill") can
    hide inside a compound filename ("drill.kicad_pcb.txt") and bypass the
    final-extension rule.
    """
    if _HARD_WORD_RE.search(bare_text):
        return True
    return any(_AMBIGUOUS_HARD_RE.search(line)
               and _AMBIG_UPGRADE_CONTEXT_RE.search(line)
               for line in bare_text.splitlines())


def _has_gate_trigger(declaration_text: str) -> bool:
    """The gate's OWN trigger predicate on the card's declaration text."""
    tags = _declared_tags(declaration_text)
    if _GATE and _gate_visual_artifact_declared is not None:
        return _gate_visual_artifact_declared(declaration_text, tags)
    return _fallback_visual_artifact_declared(declaration_text, tags)


def classify(title, body, result="") -> str:
    """Strongest-evidence-first bucket for one card. Never raises.

    The opt-out and the trigger are both evaluated on the card's declaration
    text (`body + result`), exactly like the gate's `evaluate_task`.
    """
    body, result = _as_text(body), _as_text(result)
    declaration = f"{body}\n{result}"
    if not RE_NONE.search(declaration):
        return "no-optout"
    if _has_gate_trigger(declaration):
        return "contradiction"
    text = f"{_as_text(title)}\n{declaration}"
    # inert barrier (see _strip_filenames): no fusion, no hiding
    bare = _strip_filenames(text)
    if _board_filename(text) or _hard_geometry_evidence(bare):
        return "hard-geometry"
    if _BOARD_WORD_RE.search(bare):
        return "soft-geometry"
    return "unverified"


def audit(rows) -> dict:
    """Bucket a sequence of card dicts. Never raises on malformed rows."""
    out = {"contradiction": [], "hard-geometry": [], "soft-geometry": [],
           "unverified": [], "no-optout": 0, "gate_available": _GATE}
    try:
        rows = list(rows or [])
    except TypeError:  # non-iterable (audit(123), audit(None), ...)
        rows = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        k = classify(r.get("title"), r.get("body"), r.get("result") or "")
        if k == "no-optout":
            out[k] += 1
        else:
            out[k].append({"id": r.get("id"), "status": r.get("status"),
                           "assignee": r.get("assignee"),
                           "title": r.get("title")})
    return out


def _load_rows(db_path: Path) -> list[dict]:
    import sqlite3
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    rows = [dict(r) for r in db.execute(
        "SELECT id,title,assignee,status,body,coalesce(result,'') AS result "
        "FROM tasks WHERE body LIKE '%spatial_tag%' "
        "OR result LIKE '%spatial_tag%'")]
    db.close()
    return rows


def main(argv=None) -> int:
    import argparse
    import json
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db",
                    default="~/.hermes/kanban/boards/balloon/kanban.db")
    ap.add_argument("--write-report", default=None)
    a = ap.parse_args(argv)
    report = audit(_load_rows(Path(a.db).expanduser()))
    if not report["gate_available"]:
        print("WARNING: gate module unavailable — running with the weaker "
              "fallback predicate; contradictions are NOT reliably detected.",
              file=sys.stderr)
    if a.write_report:
        Path(a.write_report).expanduser().write_text(json.dumps(report, indent=1))
    print(json.dumps({k: (v if isinstance(v, (int, bool)) else len(v))
                      for k, v in report.items()}, indent=1))
    for k in ("contradiction", "hard-geometry"):
        for c in report[k]:
            print(f"  {k:14} {str(c['id'])[:12]} [{c['status']}] "
                  f"{c['assignee'] or '-'}: {str(c['title'])[:66]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())