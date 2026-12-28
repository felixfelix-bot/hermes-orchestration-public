#!/usr/bin/env python3
"""fleet_bot_dir.py — the ONE shared policy for locating fleet capacity state.

Cold review of PR #451 (REQUEST_CHANGES, reviewer kimi-k2.7-code) found that
fleet_status.py's private resolver (a) hard-coded a ``$HOME/.hermes/bot``
fallback, so a non-default Hermes root (HERMES_HOME=/var/lib/hermes/profiles/
node-a with state in /var/lib/hermes/bot) could silently read another user's
or node's fleet state (F1, HIGH), and (b) accepted *any* ``peers/*.json`` or
a lone ``fleet_queue_state.json`` as proof of "has state", so a state-less /
decoy directory could still win and re-create ``nodes=[]`` (F2, MEDIUM), and
(c) duplicated the state predicate that ``collect()`` applies, letting the
two drift (F3, LOW).

This module is the single source of truth. The ~49 sibling scripts that still
do ``BOT = HERMES / "bot"`` migrate to it incrementally (card t_8c26cc38).
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path

#: Explicit operator override: point fleet tooling at a specific bot dir.
BOT_DIR_ENV = "HERMES_FLEET_BOT_DIR"


class InvalidBotDirOverride(ValueError):
    """Raised when ``HERMES_FLEET_BOT_DIR`` is set but does not point at a
    usable fleet bot dir.

    Fail-closed (F3, cold review #455): an operator who points the tooling at a
    specific deployment must not silently fall through to a *different*
    candidate's telemetry when that path is stale/typo'd/nonexistent.
    """


def coerce_finite(value):
    """Return *value* as a finite ``float``, or ``None`` if it is not a
    genuinely numeric, finite signal.

    Rejects strings (even numeric-looking ones), lists/dicts, and ``bool``
    (which is an ``int`` subclass and would otherwise slip through to amuse
    arithmetic), plus ``NaN``/``±inf``. Never raises.
    """
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def is_capacity_telemetry(obj) -> bool:
    """True iff *obj* is a usable fleet CAPACITY telemetry sample.

    Must carry a node identity AND a genuinely NUMERIC, FINITE capacity signal.
    This is the single predicate shared by the resolver and by every reader
    (collect()): fleet_health.py's rich sample (``headroom_score``) and
    fleet_heartbeat.py's capacity payload (``load1_per_cpu``) both qualify;
    unrelated JSON (notes, queue state) does not — and neither do malformed
    payloads (F2, cold review #455): a signal field that is PRESENT but is a
    string/list/bool/``NaN``/``inf`` (or ``None``) disqualifies the sample, so
    such a value can never reach ``float()`` in the gating path and raise (nor
    blind the gating via the caller's except-clause). At least one signal field
    must be present and finite-numeric.
    """
    if not isinstance(obj, dict):
        return False
    if not obj.get("node"):
        return False
    present = [k for k in ("headroom_score", "load1_per_cpu") if k in obj]
    if not present:
        return False
    return all(coerce_finite(obj[k]) is not None for k in present)


def _read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except Exception:
        return None


def has_capacity_state(d: Path) -> bool:
    """True iff directory *d* contains usable fleet capacity telemetry.

    Qualifies: ``fleet_health.json`` that parses to capacity telemetry, OR at
    least one ``peers/*.json`` that parses to capacity telemetry. A lone
    ``fleet_queue_state.json`` is NOT capacity state (queue depth may be
    reported separately, clearly named) — a queue-only dir must never win
    resolution over a dir with real telemetry.
    """
    try:
        local = _read_json(d / "fleet_health.json")
        if is_capacity_telemetry(local):
            return True
        peers = d / "peers"
        if peers.is_dir():
            for f in peers.glob("*.json"):
                if is_capacity_telemetry(_read_json(f)):
                    return True
    except OSError:
        pass
    return False


def _derived_root_bot(hermes: Path) -> Path | None:
    """Derive ``<root>/bot`` when *hermes* is a profile dir ``<root>/profiles/<name>``.

    Symlinks are resolved first (F1, cold review #455): a deployment that
    exposes the Hermes root through a link (``/srv/link -> /real/hermes``) must
    derive the PHYSICAL ``<root>/bot``; the lexical sibling of the link would
    miss the real telemetry and could fall through to a decoy/``$HOME``.
    """
    try:
        resolved = hermes.resolve()
    except (OSError, RuntimeError):
        resolved = hermes
    try:
        if resolved.parent.name == "profiles" and resolved.name not in ("", ".", "profiles"):
            return resolved.parent.parent / "bot"
    except OSError:
        pass
    return None


def resolve_bot(hermes: Path) -> Path:
    """Return the bot dir that actually holds fleet CAPACITY state.

    Candidate order:
      (a) explicit ``HERMES_FLEET_BOT_DIR`` env override — AUTHORITATIVE and
          FAIL-CLOSED: if set but without usable capacity telemetry, raise
          ``InvalidBotDirOverride`` rather than silently resolving elsewhere;
      (b) ``hermes / "bot"`` (the configured/profile dir itself);
      (c) the root DERIVED from a profile-shaped ``hermes`` (strip the two
          trailing ``profiles/<name>`` components, resolving symlinks) →
          ``<root>/bot`` — never the process user's ``$HOME``;
      (d) legacy ``$HOME/.hermes/bot`` ONLY as a last resort.

    The first candidate with usable capacity telemetry wins; if none
    qualifies, ``hermes / "bot"`` is returned. A decoy directory (wrong root,
    decoy ``$HOME``) with no valid telemetry can therefore never shadow a
    directory that has valid telemetry.
    """
    override = os.environ.get(BOT_DIR_ENV)
    if override:
        cand = Path(override)
        if not has_capacity_state(cand):
            raise InvalidBotDirOverride(
                f"{BOT_DIR_ENV}={override!r} is not a usable fleet bot dir "
                f"(no capacity telemetry under {cand}); refusing to fall "
                f"through to another candidate"
            )
        return cand

    candidates: list[Path] = []
    candidates.append(hermes / "bot")
    derived = _derived_root_bot(hermes)
    if derived is not None:
        candidates.append(derived)
    candidates.append(Path(os.path.expanduser("~")) / ".hermes" / "bot")

    seen: set[str] = set()
    for cand in candidates:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        if has_capacity_state(cand):
            return cand
    return hermes / "bot"
