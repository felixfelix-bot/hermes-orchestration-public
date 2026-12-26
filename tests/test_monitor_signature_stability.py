"""Guard: dedup *signatures* must ignore volatile detail, not re-alert on drift.

Why this exists
---------------
Defect D2 (``docs/PLAN-cron-delivery-hardening-2026-10-09.md``, Phase 4):
``pricing-health-check.py`` suppresses a still-failing condition by hashing its
[FAIL]/[WARN] lines. The 429 line embeds a live count:

    [WARN] 30 429 responses in last 5 min (threshold: 5)

Hashed raw, 30 -> 31 produced a BRAND-NEW signature and re-alerted on every tick
whose count moved -- while the module's own docstring claimed the signature was
stable across ticks, and while ``no_agent`` cron delivery turned each of those
ticks into a chat message. Fixed in #465 by extracting ``failure_signature()``.

#465 taught ONE script the lesson. This test turns the lesson into a convention:
every ``*signature()`` dedup helper under ``state/manager/scripts/`` is loaded
with ``importlib`` and held to the property that makes the defect class
unrepresentable:

  * volatile detail does NOT change the signature (a drifted counter is not a
    new failure);
  * a genuinely different condition DOES change it (suppression must never
    swallow a real new alert);
  * the empty set is stable and the helper is deterministic (no clock, no
    ``id()``, no set-iteration order leaking into the hash).

Three kinds of helper are recognised (see ``SPECS``):

``digits``
    The signature is taken over alert text in which *every* digit run is
    volatile (a live counter or timestamp). The volatile variant is DERIVED
    here by bumping every digit in ``base``, so the test does not merely assert
    a hand-picked pair -- and it proves the derivation really is a pure digit
    change (the two inputs are identical once digits are masked).

``tokens``
    The signature is taken over alert text in which specific *fields* are
    volatile (event ids, ``created_at``). The volatile spans are declared and a
    variant is DERIVED per span; the test proves the variant differs from
    ``base`` only inside the declared spans.

``fields``
    The input is a mapping and the signature must depend only on a declared key
    subset. Digits are volatile only in the fields the signature does not read:
    in a *keyed* signature (one per parked card) a digit inside the ask is a
    different ask and MUST re-alert -- see ``capability_block_alert._signature``,
    whose whole point is that "same task, new ask" re-alerts.

Ratchet: a new script exposing a ``*signature()`` helper that is not registered
here fails ``test_every_signature_helper_is_registered``, so the guard cannot be
outgrown by adding the next monitor. Scripts with no such helper are simply not
in the registry -- skipped by construction, not by an allowlist that could rot.

Same anti-vacuity rule as ``tests/test_monitor_scripts_static.py`` (the
undefined-global class): ``test_guard_is_not_vacuous`` asserts the glob found
scripts, that the digit-volatile class has a registered helper, and that the
helper whose raw hashing caused the incident is among the covered ones.
"""

from __future__ import annotations

import ast
import copy
import importlib.util
import re
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO / "state" / "manager" / "scripts"

# A dedup-signature helper: `signature`, `_signature`, `failure_signature`,
# `alert_signature`, ... (module-level defs; nested helpers are not exported and
# cannot be a monitor's dedup surface).
SIGNATURE_NAME_RE = re.compile(r"^(?:[a-z0-9_]*_)?signature$")

# --------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------
# Every (script, module-level `*signature()` helper) pair under
# state/manager/scripts/ must appear here exactly once.

_PHC_BASE = (
    "[FAIL] Proxy unreachable: curl exit 7",
    "[WARN] 30 429 responses in last 5 min (threshold: 5)",
)
_PHC_BURST_ONLY = ("[WARN] 30 429 responses in last 5 min (threshold: 5)",)

# A realistic 64-hex event id (the leak monitor's own comment explains why the
# *leaked key's* hex is never written as a literal; this is an unrelated event
# id, and only its volatility matters here).
_NGL_ID = "9f2c1d3e4b5a60718293a4b5c6d7e8f9" "0a1b2c3d4e5f60718293a4b5c6d7e8f9"
_NGL_ID_NEXT = "1a2b3c4d5e6f708192a3b4c5d6e7f809" "1a2b3c4d5e6f708192a3b4c5d6e7f809"
_NGL_LINE = (
    f"ALERT: NEW old-key event id={_NGL_ID} kind=30023 created_at=1700000000 "
    "d=repo-alpha (reproduce: see the runbook)"
)

_CBA_BASE = {
    "board": "hermes-orchestration",
    "id": "t_5ab7caeb",
    "bucket": "NEEDS-FELIX",
    "kind": "capability",
    "reason": "operator-action: connect the 2nd SSD bay",
}


@dataclass(frozen=True)
class Spec:
    """One dedup-signature helper and the samples that pin its contract."""

    script: str          # file name under state/manager/scripts/
    helper: str          # module-level function name
    kind: str            # "digits" | "tokens" | "fields"
    base: tuple          # canonical input args (the reference signature)
    distinct: tuple      # arg-tuples that MUST yield a DIFFERENT signature
    same: tuple = ()     # extra declared volatile-only variants (MUST match base)
    spans: tuple = ()    # kind="tokens": regexes of the volatile fields
    signature_keys: tuple = ()   # kind="fields": the keys the signature reads
    empty: tuple | None = None   # the empty-set input, when the helper has one
    why: str = ""        # what makes this helper's signature volatile-sensitive


SPECS: tuple[Spec, ...] = (
    Spec(
        script="pricing-health-check.py",
        helper="failure_signature",
        kind="digits",
        base=(list(_PHC_BASE),),
        same=(
            # The next tick: the burst is still there, one more 429 seen.
            (["[FAIL] Proxy unreachable: curl exit 7",
              "[WARN] 34 429 responses in last 5 min (threshold: 5)"],),
        ),
        distinct=(
            (list(_PHC_BURST_ONLY),),        # proxy recovered; only the burst stands
            ([
                "[FAIL] gate drift: GATE_ROUTING missing from proxy env",
                "[WARN] 30 429 responses in last 5 min (threshold: 5)",
            ],),                             # a DIFFERENT failure beside the burst
        ),
        empty=([],),
        why=(
            "the 429 line carries a live count; hashing it raw made a sustained "
            "burst look like a new failure on every tick whose count moved (D2)"
        ),
    ),
    Spec(
        script="ngit-leak-monitor.py",
        helper="alert_signature",
        kind="tokens",
        base=(_NGL_LINE,),
        same=(
            # The next tick: the SAME finding, a fresh event id and timestamp.
            (f"ALERT: NEW old-key event id={_NGL_ID_NEXT} kind=30023 "
             "created_at=1799999999 d=repo-alpha (reproduce: see the runbook)",),
        ),
        distinct=(
            # Same rule, different d-tag: WHICH repo was re-announced is the
            # finding, so it must re-key.
            (f"ALERT: NEW old-key event id={_NGL_ID} kind=30023 "
             "created_at=1700000000 d=repo-beta (reproduce: see the runbook)",),
            # A different semantic rule entirely.
            ("ALERT: old-key kind 30023 event count changed 30 -> 31",),
        ),
        spans=(r"id=\S+", r"created_at=\S+", r"reproduce:[^)]*"),
        empty=("",),
        why=(
            "the printed ALERT line carries event ids and created_at so the "
            "operator can reproduce it; hashing them raw made one standing "
            "condition re-deliver on every hourly tick"
        ),
    ),
    Spec(
        script="capability_block_alert.py",
        helper="_signature",
        kind="fields",
        base=(dict(_CBA_BASE),),
        same=(
            # Fields the signature does not read -- including digit drift in
            # them (the card's identity is the state KEY, not the signature).
            ({**_CBA_BASE, "board": "other-board", "id": "t_deadbeef"},),
            ({**_CBA_BASE, "board": "board-2", "id": "t_00000002"},),
            ({**_CBA_BASE, "title": "a card title", "created_at": 1791603108,
              "priority": 7},),
        ),
        distinct=(
            # A different ask: "same task, new ask" MUST re-alert -- so digits
            # inside the reason are semantic here, not volatile.
            ({**_CBA_BASE, "reason": "operator-action: connect the 3rd SSD bay"},),
            ({**_CBA_BASE, "kind": "needs_input"},),
            ({**_CBA_BASE, "bucket": "OPERATOR-ACTION"},),
        ),
        signature_keys=("bucket", "kind", "reason"),
        empty=None,   # a per-card signature has no empty-set input
        why=(
            "the signature is the (bucket, kind, reason) triple -- the ask -- so "
            "the card's own identity fields must never enter the hash"
        ),
    ),
)

SPEC_IDS = [f"{s.script}::{s.helper}" for s in SPECS]


# --------------------------------------------------------------------------
# Discovery / loading
# --------------------------------------------------------------------------
def discovered_helpers() -> dict[str, list[str]]:
    """{script file name: [module-level `*signature()` def names]}."""
    found: dict[str, list[str]] = {}
    for path in sorted(SCRIPTS_DIR.glob("*.py")):
        try:
            # ast.parse() of a literal with an invalid escape sequence emits a
            # DeprecationWarning on 3.11 (xfamily-review-sweep.py:199 has one);
            # scanning every monitor must not add warning noise to CI output.
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, OSError):
            # Unparseable scripts are tests/test_monitor_scripts_static.py's
            # problem (it ratchets them explicitly); this guard must not become
            # a second, silently-divergent allowlist.
            continue
        names = sorted({
            node.name for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and SIGNATURE_NAME_RE.match(node.name)
        })
        if names:
            found[path.name] = names
    return found


_LOADED: dict[str, Any] = {}


def load_script(script: str) -> Any:
    """Import a monitor script by path (it is not an importable package)."""
    mod = _LOADED.get(script)
    if mod is None:
        path = SCRIPTS_DIR / script
        assert path.is_file(), f"registered script vanished: {path}"
        mod_name = "sig_stability_" + re.sub(r"\W+", "_", path.stem)
        spec = importlib.util.spec_from_file_location(mod_name, path)
        assert spec is not None and spec.loader is not None, script
        mod = importlib.util.module_from_spec(spec)
        # Some scripts import siblings by bare name; be importable the same way
        # the script itself arranges for its own cron entry point.
        sys.modules[mod_name] = mod
        sys.path.insert(0, str(SCRIPTS_DIR))
        try:
            spec.loader.exec_module(mod)
        finally:
            try:
                sys.path.remove(str(SCRIPTS_DIR))
            except ValueError:
                pass
        _LOADED[script] = mod
    return mod


def helper_of(spec: Spec) -> Callable[..., Any]:
    fn = getattr(load_script(spec.script), spec.helper, None)
    assert callable(fn), (
        f"{spec.script} no longer exposes a callable {spec.helper}() -- the "
        f"dedup rule must stay a testable function, not be inlined into main()"
    )
    return fn


# --------------------------------------------------------------------------
# Input normalisation -- the anti-vacuity machinery
# --------------------------------------------------------------------------
def _map_text(value: Any, fn: Callable[[str], str]) -> Any:
    """Apply `fn` to every string inside a str/list/tuple/dict structure."""
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, dict):
        return {k: _map_text(v, fn) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_map_text(v, fn) for v in value]
    return value


def _args_map(args: tuple, fn: Callable[[str], str]) -> tuple:
    return tuple(_map_text(a, fn) for a in args)


def _mask_digits(args: tuple) -> tuple:
    return _args_map(args, lambda s: re.sub(r"\d+", "#", s))


def _mask_spans(args: tuple, spans: tuple) -> tuple:
    def mask(s: str) -> str:
        for span in spans:
            s = re.sub(span, "<volatile>", s)
        return s
    return _args_map(args, mask)


def _bump_digits(args: tuple) -> tuple:
    """Every digit replaced by a different digit; nothing else touched."""
    return _args_map(
        args, lambda s: re.sub(r"\d", lambda m: str((int(m.group()) + 1) % 10), s))


def _drift_one_span(args: tuple, span: str) -> tuple:
    def repl(m: re.Match) -> str:
        token = m.group(0)
        bumped = re.sub(r"\d", lambda d: str((int(d.group()) + 1) % 10), token)
        return bumped if bumped != token else token + "9"

    def drift(s: str) -> str:
        return re.sub(span, repl, s)
    return _args_map(args, drift)


def _project(args: tuple, keys: tuple) -> dict:
    item = args[0]
    return {k: item[k] for k in keys}


def volatile_variants(spec: Spec) -> list[tuple[str, tuple]]:
    """Every input that MUST hash to `base`'s signature, with a label."""
    out: list[tuple[str, tuple]] = [
        (f"declared volatile variant #{i}", args)
        for i, args in enumerate(spec.same, 1)
    ]
    if spec.kind == "digits":
        out.append(("every digit bumped (a live counter drifting)", _bump_digits(spec.base)))
    elif spec.kind == "tokens":
        assert spec.spans, f"{spec.script}::{spec.helper} is kind='tokens' with no spans"
        for span in spec.spans:
            out.append((f"volatile field {span!r} drifted",
                        _drift_one_span(spec.base, span)))
    return out


# --------------------------------------------------------------------------
# Anti-vacuity: the guard must have something real to guard
# --------------------------------------------------------------------------
def test_guard_is_not_vacuous() -> None:
    """The glob matching nothing, or the registry emptying out, is the failure."""
    found = discovered_helpers()
    assert found, f"no candidate scripts found under {SCRIPTS_DIR}"
    assert SPECS, "the registry is empty -- the guard would pass vacuously"
    assert any(found.get("pricing-health-check.py")), (
        "the script whose raw hashing caused the D2 incident is no longer "
        "discovered -- the convention test has lost its origin case"
    )
    assert any(s.kind == "digits" for s in SPECS), (
        "no digit-volatile helper is registered, so the D2 property "
        "(a drifting count is not a new failure) is not actually exercised"
    )
    assert any(s.empty is not None for s in SPECS), (
        "no registered helper declares an empty-set sample"
    )



def test_every_signature_helper_is_registered() -> None:
    """Ratchet: a NEW `*signature()` helper cannot appear unregistered."""
    discovered = {
        (script, name)
        for script, names in discovered_helpers().items()
        for name in names
    }
    registered = {(s.script, s.helper) for s in SPECS}
    missing = sorted(discovered - registered)
    stale = sorted(registered - discovered)
    assert not missing, (
        f"new dedup-signature helper(s) {missing} are not registered in SPECS. "
        f"Add a Spec (base + distinct + volatile samples) so the signature is "
        f"proven stable against volatile detail -- an unregistered helper is "
        f"exactly how the D2 defect class returns."
    )
    assert not stale, (
        f"SPECS references helper(s) {stale} that no longer exist -- remove the "
        f"stale Spec so the registry keeps matching reality."
    )


# --------------------------------------------------------------------------
# The convention itself
# --------------------------------------------------------------------------
@pytest.mark.parametrize("spec", SPECS, ids=SPEC_IDS)
def test_registered_helper_is_loadable_and_returns_a_signature(spec: Spec) -> None:
    fn = helper_of(spec)
    sig = fn(*copy.deepcopy(spec.base))
    assert isinstance(sig, str) and sig, (
        f"{spec.script}::{spec.helper}() returned {sig!r}; a dedup signature "
        f"must be a non-empty string"
    )


@pytest.mark.parametrize("spec", SPECS, ids=SPEC_IDS)
def test_signature_is_deterministic(spec: Spec) -> None:
    """Same input, fresh objects, same signature: no clock / id() / set order."""
    fn = helper_of(spec)
    first = fn(*copy.deepcopy(spec.base))
    second = fn(*copy.deepcopy(spec.base))
    assert first == second, (
        f"{spec.script}::{spec.helper}() is not deterministic ({first!r} vs "
        f"{second!r}); a signature that moves on its own re-alerts forever"
    )


@pytest.mark.parametrize("spec", SPECS, ids=SPEC_IDS)
def test_volatile_detail_does_not_change_the_signature(spec: Spec) -> None:
    """The D2 property: drift in volatile detail is NOT a new condition."""
    fn = helper_of(spec)
    base_sig = fn(*copy.deepcopy(spec.base))

    variants = volatile_variants(spec)
    assert variants, (
        f"{spec.script}::{spec.helper} has no volatile variant to test -- the "
        f"guard would be vacuous for it"
    )

    for label, args in variants:
        sig = fn(*copy.deepcopy(args))
        assert sig == base_sig, (
            f"{spec.script}::{spec.helper}(): {label} produced a DIFFERENT "
            f"signature ({base_sig!r} -> {sig!r}). Volatile detail is reaching "
            f"the hash, so a single standing condition re-alerts on every tick "
            f"whose numbers move -- defect D2. Rationale: {spec.why}"
        )


@pytest.mark.parametrize("spec", SPECS, ids=SPEC_IDS)
def test_volatile_variants_are_pure_volatile_changes(spec: Spec) -> None:
    """Prove the variants really are volatile-only, so the test isn't a no-op.

    Without this, a variant that is byte-identical to `base` would make the
    invariance assertion trivially true and the guard would look green while
    testing nothing.
    """
    for label, args in volatile_variants(spec):
        assert args != spec.base, (
            f"{spec.script}::{spec.helper}: {label} is identical to `base`, so "
            f"the invariance assertion proves nothing"
        )
        if spec.kind == "digits":
            assert _mask_digits(args) == _mask_digits(spec.base), (
                f"{spec.script}::{spec.helper}: {label} changes something other "
                f"than digits, so it is not a volatile-digit drift"
            )
        elif spec.kind == "tokens":
            assert _mask_spans(args, spec.spans) == _mask_spans(spec.base, spec.spans), (
                f"{spec.script}::{spec.helper}: {label} changes something outside "
                f"the declared volatile spans {spec.spans}, so it is not a "
                f"volatile-field drift"
            )
        elif spec.kind == "fields":
            assert _project(args, spec.signature_keys) == _project(
                spec.base, spec.signature_keys), (
                f"{spec.script}::{spec.helper}: {label} changes a signature key "
                f"{spec.signature_keys} -- that is a different condition, not "
                f"volatile detail"
            )


@pytest.mark.parametrize("spec", SPECS, ids=SPEC_IDS)
def test_a_genuinely_different_condition_changes_the_signature(spec: Spec) -> None:
    """Suppression must never swallow a real new alert."""
    fn = helper_of(spec)
    base_sig = fn(*copy.deepcopy(spec.base))

    assert spec.distinct, (
        f"{spec.script}::{spec.helper} declares no distinct sample -- the guard "
        f"cannot prove suppression is not over-broad"
    )
    for i, args in enumerate(spec.distinct, 1):
        assert args != spec.base, (
            f"{spec.script}::{spec.helper}: distinct sample #{i} equals `base`"
        )
        if spec.kind == "digits":
            assert _mask_digits(args) != _mask_digits(spec.base), (
                f"{spec.script}::{spec.helper}: distinct sample #{i} differs from "
                f"`base` only in digits -- that belongs in the volatile set "
                f"(digits are normalised out), not in `distinct`"
            )
        elif spec.kind == "tokens":
            assert _mask_spans(args, spec.spans) != _mask_spans(spec.base, spec.spans), (
                f"{spec.script}::{spec.helper}: distinct sample #{i} differs from "
                f"`base` only inside the volatile spans {spec.spans} -- it belongs "
                f"in `same`, not `distinct`"
            )
        elif spec.kind == "fields":
            assert _project(args, spec.signature_keys) != _project(
                spec.base, spec.signature_keys), (
                f"{spec.script}::{spec.helper}: distinct sample #{i} keeps every "
                f"signature key {spec.signature_keys} -- it belongs in `same`"
            )
        sig = fn(*copy.deepcopy(args))
        assert sig != base_sig, (
            f"{spec.script}::{spec.helper}(): a genuinely different condition "
            f"(distinct sample #{i}) hashed to the SAME signature as `base`. The "
            f"dedup is over-broad: it would suppress a real new alert. "
            f"Rationale: {spec.why}"
        )


@pytest.mark.parametrize("spec", SPECS, ids=SPEC_IDS)
def test_empty_set_is_stable(spec: Spec) -> None:
    if spec.empty is None:
        pytest.skip(f"{spec.script}::{spec.helper} has no empty-set input")
    fn = helper_of(spec)
    args = copy.deepcopy(spec.empty)
    assert all(
        (isinstance(a, str) and a == "")
        or (isinstance(a, (list, tuple, dict, set)) and len(a) == 0)
        for a in args
    ), f"{spec.script}::{spec.helper}: empty sample {args!r} is not empty"
    assert fn(*args) == fn(*copy.deepcopy(spec.empty)), (
        f"{spec.script}::{spec.helper}(): the empty set is not stable"
    )
