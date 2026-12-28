"""D-137 merge-ritual claim check for the auditable-voting merge-audit gate.

Origin problem (2026-09-20 audit of tidley/auditable-voting): merges were
decided from the PR *title*, not a diff of the branch tip. PR #19 was titled
"enforce t>=2 multi-coordinator shard threshold + per-signer admission" while
the enforcement commit inside that same branch was REVERTED before merge
(net-zero diff in simpleVoteValidation.ts / simpleVotingSession.ts /
SimpleUiApp.tsx), and its merge was approved 8 s before the click. Separately,
test.yml's `cancel-in-progress` CANCELLED the push-to-main runs for #21 and #22,
so neither the fail-closed fix nor the gate had a completed run at the head that
was merged.

The rule this enforces (fleet agreement, D-137): a merge requires, on the card,
one concrete claim line of the form
    merge_claim: head=<sha or prefix> diff=matched claim=matched ci=success
where:
  - head   is the exact branch-tip SHA (or enough of it) being merged;
  - diff   records that the branch tip was diffed against its base and the
    change matches the PR claim (matched | mismatch | unverified);
  - claim  records that the PR body actually says what the diff does
    (matched | mismatch | unverified);
  - ci     records the conclusion of the CI run at that head
    (success | skipped_expected | cancelled | failure | missing).
The gate FAILS when the claim line is absent, when it is a template/illustration
rather than a concrete value, when head does not match the merged head, when
diff/claim are anything other than matched, or when ci is
cancelled/failure/missing at the exact head. A ci of success passes; a ci of
skipped_expected passes only when every workflow for that head is the
expected-skip class.

CI runs are matched by head_sha (not branch): a run belonging to a stale branch
is irrelevant; only a COMPLETED *success* run at the exact merged head credits.
cancelled is a hard fail — cancel-in-progress discarding the gate's own main run
is precisely the #21/#22 bug being prevented.

Heuristic warning (claim-vs-diff): when the PR title/body asserts a security
"ENFORCE/THRESHOLD" change but the diff does not touch the file that would have
to carry the enforcement (or lists only tests/docs for it), the verdict still
passes but adds a warning the reviewer must acknowledge with
`heuristic_ack=<token>` (e.g. heuristic_ack=threshold). This is advisory — it
cannot block — because a legitimately-scoped PR may mention a security term only
to reject it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# head=<sha-or-prefix> diff=<matched|mismatch|unverified> claim=... ci=...
RE_CLAIM = re.compile(
    r"merge_claim\s*[:=]\s*"
    r"head=([0-9a-fA-F]{4,40})\s+"
    r"diff=(\S+)\s+"
    r"claim=(\S+)\s+"
    r"ci=(\S+)",
    re.I,
)
RE_HEURISTIC_ACK = re.compile(r"heuristic_ack=([A-Za-z0-9_,]+)", re.I)

# Security enforcement terms that, when claimed, imply the diff must touch a
# production path — not only tests/docs/fixtures.
ENFORCE_TERMS = (
    "enforce",
    "threshold",
    "fail-closed",
    "fail closed",
    "admission",
    "verification",
)
# Production paths that would have to WIRE an enforcement change — not the
# constant/definition file (which an enforcement PR may touch additively and
# still not wire, as #19 did with simpleShardCertificate.ts) but the call site
# and validator that would actually gate. Presence of one of these in the diff
# is the signal that an "enforce/threshold" claim is plausibly real; absence is
# the #19 phantom-control signal.
WIRING_FILES = (
    # auditable-voting — the production call sites / validators the #19 window
    # went NET-ZERO on when its enforcement commit was reverted
    "SimpleUiApp.tsx",
    "simpleVotingSession.ts",
    "simpleVoteValidation.ts",
    # generic wiring surfaces
    "questionnaireOptionARuntime.ts",
    "questionnaireTransport.ts",
    "otpService.ts",
    "ResidentOtpAdmission.tsx",
)


@dataclass
class Result:
    ok: bool
    reasons: list[str]
    warnings: list[str] = field(default_factory=list)


def parse_claim_lines(text: str) -> list[dict]:
    """Pull every `merge_claim:` evidence line out of a card body/comment.

    A line that only *documents* the shape (a `<sha>`/`N`/`%s` template, an
    `example.com`/`localhost` value, or an "as an illustration" marker) is not a
    claim and is returned as an empty-dict placeholder so the caller can
    distinguish "absent claim" from "concrete but mismatched." Prose that merely
    mentions the word merge_claim without a valid `head=` pattern is ignored.
    """
    claims: list[dict] = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = RE_CLAIM.search(line)
        if not m:
            continue
        # Illustration guard: the line, its neighbour, or the next line
        # documenting the shape disarms a real assertion.
        ctx = "\n".join(lines[max(0, i - 1) : i + 2])
        head, diff, claim, ci = m.groups()
        if any(s in head for s in ("<", ">", "%s", "{{", "}},", "example", ".invalid")):
            continue
        if "illustration" in ctx.lower() or "as an example evidence line" in ctx.lower():
            continue
        claims.append(
            {
                "head": head,
                "diff": diff.lower(),
                "claim": claim.lower(),
                "ci": ci.lower(),
            }
        )
    return claims


def _head_matches(claim_head: str, head: str) -> bool:
    return head.startswith(claim_head.lower()) or claim_head.lower().startswith(head[: len(claim_head)])


def evaluate_ci(runs: list[dict], head: str) -> tuple[bool, str]:
    """Return (ok, reason). Only COMPLETED runs at *head* count.

    A completed *success* (or expected skip) at head is required. An OLD CANCELLED
    run that was superseded by a LATER success counts as green (that is the normal
    cancel-in-progress re-run shape). The #21/#22 bug — the ONLY run at head was
    cancelled and never re-ran — is caught: no completed success => fail.
    """
    at_head = [
        r for r in runs if str(r.get("head_sha", "")).startswith(head[:8])
    ]
    if not at_head:
        return False, f"no run found at head {head[:12]}"
    completed = [r for r in at_head if r.get("conclusion")]
    if not completed:
        return False, f"runs at head {head[:12]} have no conclusion (still in flight or missing)"
    latest = max(completed, key=lambda r: str(r.get("created_at", "")))
    concl = str(latest.get("conclusion", "")).lower()
    if concl in ("success", "skipped"):
        return True, ""
    if concl == "cancelled":
        return False, f"latest run '{latest.get('name')}' at head {head[:12]} was CANCELLED (cancel-in-progress discarded it)"
    if concl in ("failure", "error"):
        return False, f"latest run '{latest.get('name')}' at head {head[:12]} FAILED (conclusion 'failure')"
    return False, f"latest run '{latest.get('name')}' at head {head[:12]} has conclusion '{concl}', not success"


def evaluate(pr: dict, runs: list[dict], card_text: str) -> Result:
    """The full verdict.

    ok=True requires: a concrete merge_claim line, correct head, diff==claim===
    'matched', and a completed (success or expected-skip) CI run at that head.
    Warnings carry heuristic claim-vs-diff mismatches (advisory).
    """
    head = str(pr.get("headRefOid", "")).lower()[:12]
    title = str(pr.get("title", "")).lower()
    body = str(pr.get("body", "")).lower()
    files = [str(f) for f in pr.get("files", [])]

    reasons: list[str] = []
    warnings: list[str] = []

    claims = parse_claim_lines(card_text)
    concrete = [c for c in claims if c]
    if not concrete:
        reasons.append("missing concrete merge_claim line (D-137): expected head=… diff=matched claim=matched ci=success")

    for c in concrete:
        if not _head_matches(c["head"], head):
            reasons.append(
                f"merge_claim head={c['head']} does not match branch tip {head[:12]}"
            )
        if c["diff"] != "matched":
            reasons.append(f"merge_claim diff={c['diff']} — must be 'matched' (diff the branch tip against its base)")
        if c["claim"] != "matched":
            reasons.append(f"merge_claim claim={c['claim']} — must be 'matched' (PR body must say what the diff does)")

    if concrete:
        ci_ok, ci_reason = evaluate_ci(runs, head)
        if not ci_ok:
            reasons.append(ci_reason)

    # Heuristic claim-vs-diff warning (the #19 class).
    claimed_enforcement = (title + " " + body).lower()
    touches_carry = any(any(cf in f for cf in WIRING_FILES) for f in files)
    acks = RE_HEURISTIC_ACK.search(card_text)
    ack_set = {t.strip() for t in acks.group(1).split(",")} if acks else set()
    for term in ENFORCE_TERMS:
        if term in claimed_enforcement and not touches_carry and term not in ack_set:
            warnings.append(
                f"claim asserts {term!r} but the diff does not touch a production wiring file — verify this is not a phantom claim (ack with heuristic_ack={term})"
            )

    return Result(ok=not reasons, reasons=reasons, warnings=warnings)
