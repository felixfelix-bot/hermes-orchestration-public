#!/usr/bin/env python3
"""The PRICE LANDSCAPE table must never ship a DELIVERABLE subset.

Measured 2026-10-15: the operator asked why `openrouter` and `deepinfra` were
"missing" from the price landscape. They were NOT missing — the rendered table
was 1,466 chars and BOTH lanes were in it. The message that reached Signal had
been cut off after 4 of 16 lanes (~504 chars).

The failure mode this file exists to prevent is therefore not a data bug but a
DELIVERY bug, and it is unusually nasty because the table is sorted ASCENDING by
$/M: truncation removes the lanes with the HIGHEST price, i.e. precisely the rows
the operator wants when asking "what is this costing me?". A silently short table
therefore correlates its missing rows with its own subject matter.

Three invariants:
  1. every lane in PROVIDER_TIER appears as a table ROW (nothing silently dropped),
  2. the table fits a single message budget (so it cannot be cut in transit),
  3. the row ORDER is the documented price order, so a future truncation is
     detectable by eye (the last row is the dearest lane, not the cheapest).
"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
spec = importlib.util.spec_from_file_location("price_viz", HERE / "price_viz.py")
pv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pv)


def _table() -> str:
    return pv.render_ascii()


def _rows() -> "list[str]":
    """The lane rows only — a lane row STARTS with its lane name at column 0.

    Matching on line-start avoids substring collisions: `ollama_cloud` is a
    prefix of `ollama_cloud_2`, and `routstr` of `routstrd`, so a naive
    `lane in text` count reports phantom duplicates.
    """
    return [l for l in _table().splitlines()
            if any(l.startswith(lane + " ") for lane in pv.PROVIDER_TIER)]


def test_every_lane_appears_as_a_row():
    """Invariant 1: no lane may be missing."""
    listed = {l.split()[0] for l in _rows()}
    missing = sorted(set(pv.PROVIDER_TIER) - listed)
    assert not missing, f"lanes absent from the price landscape: {missing}"


def test_the_two_lanes_the_operator_asked_about_are_present():
    """Regression pin for the exact report."""
    text = _table()
    for lane in ("openrouter", "deepinfra"):
        assert lane in text, f"{lane} missing from the price landscape"


def test_table_fits_a_single_message_budget():
    """Invariant 2: the table must fit one deliverable body. Measured in BYTES,
    which is what the transport enforces — the body carries UTF-8 emoji and
    box-drawing so a character count would understate it (review HIGH)."""
    text = _table()
    budget = pv.MESSAGE_BYTE_BUDGET
    nbytes = len(text.encode("utf-8"))
    assert nbytes <= budget, (
        f"price landscape is {nbytes} bytes > {budget} budget; it will be "
        f"truncated in transit and the most expensive lanes will vanish first")


def test_budget_is_bytes_and_covers_the_emoji_heavy_body():
    """The header/footer contain multi-byte characters, so bytes > chars here.
    If the budget were ever switched back to counting characters this gap would
    silently re-open the original bug, so pin the relationship."""
    text = _table()
    assert len(text.encode("utf-8")) > len(text), (
        "expected multi-byte content; if the table became pure ASCII this test "
        "no longer proves the byte/char distinction matters")
    assert len(text.encode("utf-8")) <= pv.MESSAGE_BYTE_BUDGET


def test_sender_enforces_the_same_budget():
    """LOW (review): the COMPLETENESS tests only check render_ascii(); they would
    still pass if send-viz-signal.sh dropped its guard, used the wrong unit, or
    read the wrong attribute. Pin the shell contract: it must measure BYTES and
    read MESSAGE_BYTE_BUDGET, and it must fail closed rather than defaulting."""
    sh = (Path(__file__).resolve().parent.parent
          / "scripts" / "engine" / "send-viz-signal.sh")
    body = sh.read_text()
    # Assert on EXECUTABLE lines only. The explanatory comment mentions `wc -m`
    # (it explains why chars are wrong), so a naive whole-file substring check
    # fails on its own documentation.
    code = [l for l in body.splitlines()
            if l.strip() and not l.strip().startswith("#")]
    code_text = "\n".join(code)
    assert "MESSAGE_BYTE_BUDGET" in code_text, "sender does not read the byte budget"
    assert "LC_ALL=C wc -c" in code_text, "sender does not measure bytes as LC_ALL=C"
    assert "wc -m" not in code_text, "sender still uses a locale-dependent char count"
    assert "echo 1200" not in code_text, "sender still falls back to a guessed budget"
    assert re.search(r"^\s*exit 1", code_text, re.M), "sender does not fail closed"
    # REGRESSION (found while verifying): the script runs `set -euo pipefail`, so a
    # failing `python -c` inside $() would kill it BEFORE the fail-closed check —
    # the guard would be unreachable and the operator would get a bare non-zero
    # exit. The capture must therefore tolerate the failure explicitly.
    assert "|| true)" in code_text, (
        "the budget capture must end with `|| true` or `set -e` makes the "
        "fail-closed guard unreachable")


def test_footer_announces_the_lane_count():
    """Invariant 3b: the table must ANNOUNCE how many lanes it carries, so a
    truncated copy is self-evident rather than reading as complete. This is the
    direct remedy for the lesson that price-ascending truncation hides the
    dearest lanes."""
    text = _table()
    n = len(pv.PROVIDER_TIER)
    # the numerator is the count of rows ACTUALLY rendered (review LOW), so a
    # skipped lane must show as 15/16 rather than a reassuring 16/16
    rendered = len(_rows())
    assert rendered == n, f"only {rendered} of {n} lanes rendered"
    assert f"lanes={rendered}/{n}" in text, f"no lane-count footer in:\n{text[-220:]}"


def test_no_lane_is_drawn_twice():
    """A lane drawn twice would inflate the table and could mask a missing lane."""
    lanes = [l.split()[0] for l in _rows()]
    dupes = sorted({l for l in lanes if lanes.count(l) > 1})
    assert not dupes, f"lanes drawn more than once: {dupes}"


def test_row_order_is_price_order_and_dearest_lane_is_present():
    """Invariant 3: rows follow ascending SEED rate (the documented order), so
    the final row is the DEAREST lane. If the tail is ever cut, the reader sees
    a cheap row last and knows the table is incomplete.

    NOTE: the DISPLAYED $/M for quota/flat/included lanes is the floor price, not
    the seed rate, so the printed numbers are intentionally not monotonic — the
    ORDER is what must follow the seed rates.
    """
    order = [l.split()[0] for l in _rows()]
    expected = sorted(pv.PROVIDER_TIER, key=lambda p: pv.SEED_RATES.get(p, 99))
    assert order == expected, f"row order drifted from price order:\n{order}"
    dearest = max(pv.PROVIDER_TIER, key=lambda p: pv.SEED_RATES.get(p, 0))
    assert order[-1] == dearest, f"last row must be the dearest lane ({dearest})"


def test_any_budget_yields_a_body_that_fits_it(tmp_path):
    """The invariant, at every budget including absurdly small ones.

    Regression for the round-3 finding: the refusal ladder shrank the notice but
    a small enough budget could still leave it over, so the assembled body could
    itself be truncated in transit. The sender now hard-truncates byte-safely as
    a final unconditional guarantee.

    This exercises the REAL sender against the REAL renderer by staging them
    into a temp dir (so the test cannot pass against a stale deployed copy) and
    driving the budget through the documented VIZ_MESSAGE_BYTE_BUDGET env var.
    """
    import json as _json
    import os
    import shutil
    import subprocess

    root = Path(__file__).resolve().parents[1]
    stage = tmp_path / "bot"
    stage.mkdir()
    shutil.copy(root / "scripts/engine/price_viz.py", stage / "price_viz.py")

    # Pre-render the ASCII the sender reads (--dry-run deliberately skips the
    # render, so a verification run must never depend on a stale file).
    rendered = subprocess.run(
        [sys.executable, "-c",
         f"import sys; sys.path.insert(0, {str(stage)!r});"
         "import price_viz as pv;"
         f"open({str(stage / 'ascii-summary.txt')!r},'w').write(pv.render_ascii())"],
        capture_output=True, text=True, check=True)

    sender_src = (root / "scripts/engine/send-viz-signal.sh").read_text()
    sender_src = sender_src.replace("$HOME/.hermes/bot", str(stage))
    sender = tmp_path / "send.sh"
    sender.write_text(sender_src)
    sender.chmod(0o755)

    for budget in (2000, 400, 200, 60):
        env = dict(os.environ, VIZ_MESSAGE_BYTE_BUDGET=str(budget))
        r = subprocess.run([str(sender), "--dry-run"], capture_output=True,
                           text=True, env=env)
        assert r.returncode == 0, f"budget={budget}: rc={r.returncode} {r.stderr[:200]}"
        msg = _json.loads(r.stdout)["params"]["message"]
        n = len(msg.encode("utf-8"))
        assert n <= budget, (
            f"budget={budget}: assembled body is {n} bytes — it would be "
            f"truncated in transit, hiding the dearest lanes")
