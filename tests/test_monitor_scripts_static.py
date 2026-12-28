"""Guard: monitor scripts must be free of undefined module-global names.

Why this exists
---------------
PR #433 split dispatch health out of `pcb-flight-board-progress.py` and deleted
two module-level definitions (`DIGITS`, `load_state`) while leaving their call
sites in `main()`. The file compiled fine and every existing test passed, so CI
was green. The breakage only appeared when the cron job actually executed the
script - `NameError: name 'DIGITS' is not defined` - and then paged the operator
every 120 minutes for hours.

Syntax checks cannot catch this (it is a runtime NameError, not a SyntaxError)
and unit tests that never call `main()` cannot either. The same sweep found three
more latent instances, including `dispatch-health-monitor.py` calling `sqlite3`,
`subprocess` and `datetime` that it never imported - a monitor that could only
have failed the moment it had something to report.

So this test does the cheapest thing that can catch the class: parse each monitor
script and assert no name is *loaded* from a scope where nothing ever *binds* it.
"""

from __future__ import annotations

import ast
import builtins
import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO / "state" / "manager" / "scripts"
SCRIPTS = sorted(SCRIPTS_DIR.glob("*.py"))

# Files that cannot even be parsed. Kept as an explicit, ratcheted list: a NEW
# unparseable file fails the test, and removing an entry here is only allowed once
# the file parses. An allowlist beats silently skipping (which would make the
# whole guard vacuous the moment someone adds a broken file).
KNOWN_UNPARSEABLE = {
    "review_router.py": (
        "pre-existing on clean master, unrelated to this guard: an f-string with "
        "nested quotes in a reviewer-prompt docstring that CPython 3.12+ accepts "
        "but 3.11 rejects. Already tracked by the failing "
        "tests/test_review_router_floor.py collection error."
    ),
}

_SAFE = set(dir(builtins)) | {"__name__", "__file__", "__doc__", "self", "cls"}


def _bound_names(tree: ast.AST) -> set[str]:
    """Every name the module can ever bind, anywhere.

    Deliberately generous -- any Store/param/def/class/import/with-as/except-as/
    for-target/comprehension-target/global counts. Generosity avoids false
    positives; the bug we hunt is a name bound NOWHERE at all. Local imports are
    therefore also honoured, so a function-local `import time` will not be
    reported.
    """
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, ast.Import):
            for a in node.names:
                bound.add(a.asname or a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                bound.add(a.asname or a.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            bound.update(node.names)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
    return bound


def _undefined_globals(tree: ast.AST) -> list[str]:
    loads: set[str] = {
        n.id for n in ast.walk(tree)
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
    }
    return sorted(loads - _bound_names(tree) - _SAFE)


def _parse(path: Path) -> ast.AST | None:
    try:
        return ast.parse(path.read_text(), filename=str(path))
    except SyntaxError:
        return None


def test_there_are_monitor_scripts_to_check() -> None:
    """A glob that silently matches nothing would make this guard vacuous."""
    assert SCRIPTS, f"no monitor scripts found under {SCRIPTS_DIR}"


def test_unparseable_set_is_exactly_the_documented_one() -> None:
    """Ratchets KNOWN_UNPARSEABLE: new breakage fails, stale entries fail too."""
    found = {p.name for p in SCRIPTS if _parse(p) is None}
    assert found == set(KNOWN_UNPARSEABLE), (
        f"unparseable monitor scripts changed. found={sorted(found)} "
        f"documented={sorted(KNOWN_UNPARSEABLE)}"
    )


@pytest.mark.parametrize("path", SCRIPTS, ids=lambda p: p.name)
def test_monitor_script_has_no_undefined_globals(path: Path) -> None:
    if path.name in KNOWN_UNPARSEABLE:
        pytest.skip(f"unparseable: {KNOWN_UNPARSEABLE[path.name]}")
    tree = _parse(path)
    assert tree is not None
    missing = _undefined_globals(tree)
    assert not missing, (
        f"{path.name} loads name(s) that nothing in the file ever defines: "
        f"{missing}. This is a runtime NameError waiting for the next cron tick - "
        f"syntax-only checks and tests that never call main() cannot see it."
    )


def test_dispatch_health_monitor_helpers_do_not_raise_nameerror() -> None:
    """Behavioural companion to the static check.

    The static check proves the names exist; this proves the previously-broken
    modules actually resolve them at call time. Live databases may be absent in
    CI, so any *other* exception is tolerated - but a NameError is not.
    """
    path = SCRIPTS_DIR / "dispatch-health-monitor.py"
    spec = importlib.util.spec_from_file_location("dh_monitor_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    for fn_name in ("live_workers", "ready_count"):
        fn = getattr(mod, fn_name, None)
        if fn is None:
            continue
        try:
            fn()
        except NameError as exc:  # pragma: no cover - the bug being guarded
            pytest.fail(f"{fn_name}() raised NameError: {exc}")
        except Exception:
            pass  # missing live boards/DBs are fine; unresolved globals are not
