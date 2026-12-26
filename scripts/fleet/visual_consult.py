#!/usr/bin/env python3
"""visual_consult.py — one-shot spatial/vision consult (OpenAI Astra via z.ai).

Usage:
  visual_consult.py [options] <image-or-pdf>... --ask "question"
  visual_consult.py [options] <image-or-pdf>... -a "question"
  echo "question" | visual_consult.py [options] <image-or-pdf>...

Inline every supplied image/PDF into a single vision request to the local
router (127.0.0.1:9099). The model is NOT a literal here: it is read from the
``astra-consultant`` profile pin (config-as-code), see resolve_model().
Prints the answer and the concrete served model.  The gate then expects the
card to carry a ``visual_review`` verdict line with a ``visual_reviewer_model:``
line naming that model.

With ``--emit-evidence`` the verdict is EXTRACTED FROM THE MODEL'S ANSWER, not
hardcoded: an unreadable answer becomes ``UNPARSED``, which is not one of the
tokens the gate credits, so a bad consult can never read as approval.

Exit codes:
  0 ok
  2 bad arguments / missing file
  3 router refused / no lane (e.g. 503)
  4 unexpected response / network failure
"""
from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Iterable

PROXY = os.environ.get("ZAI_PROXY_URL", "http://127.0.0.1:9099")
# The consultant's model is NOT hardcoded here - not even as a tier alias.
# Measured 2026-10-06: the live tier file resolved `tier/vision-plot` to
# `glm-4.6v`, so a tier alias in this script would silently send figure consults
# to a model the operator did not ask for, with a 200 response and no error.
# The pin lives in exactly ONE place - the `astra-consultant` profile's
# config.yaml, provisioned by roles/14-reviewer-pool (config-as-code) - and this
# CLI reads it back. Scriptable consult and interactive profile therefore cannot
# disagree, and there is no model id literal for a ratchet test to trip over.
CONSULTANT_PROFILE = "astra-consultant"


def _profile_model(cfg_text: str) -> str | None:
    """Return model.default from a Hermes profile config, or None."""
    in_model = False
    for line in cfg_text.splitlines():
        if re.match(r"^model:\s*$", line):
            in_model = True
            continue
        if in_model:
            if re.match(r"^\S", line):        # left the model: block
                return None
            m = re.match(r"^\s+default:\s*(\S+)", line)
            if m:
                return m.group(1).strip().strip('"').strip("'")
    return None


def _profile_config_candidates() -> list[Path]:
    """Every path a consultant profile config can live at on this fleet.

    Measured 2026-10-06: inside a manager session HERMES_HOME points at the
    *profile* dir (`~/.hermes/profiles/manager`), not `~/.hermes`, so
    `$HERMES_HOME/profiles/<name>/config.yaml` does not exist and a consultant
    consult failed with a "no model resolved" error while the profile was in
    fact deployed. All plausible roots are therefore tried.
    """
    cands: list[Path] = []
    for env in ("HERMES_HOME", "HERMES_PROFILE_HOME"):
        root = os.environ.get(env, "").strip()
        if root:
            r = Path(root)
            cands += [r / "profiles" / CONSULTANT_PROFILE / "config.yaml",
                      r / CONSULTANT_PROFILE / "config.yaml"]
    home = Path.home()
    cands += [home / ".hermes" / "profiles" / CONSULTANT_PROFILE / "config.yaml",
              home / ".hermes" / CONSULTANT_PROFILE / "config.yaml"]
    seen, out = set(), []
    for c in cands:
        if str(c) not in seen:
            seen.add(str(c))
            out.append(c)
    return out


def _profile_config_path() -> Path | None:
    for c in _profile_config_candidates():
        if c.exists():
            return c
    return None


def resolve_model(explicit: str | None = None) -> str:
    """Resolve the consult model: --model, then env, then the profile pin."""
    if explicit:
        return explicit
    env = os.environ.get("VISUAL_CONSULTANT_MODEL", "").strip()
    if env:
        return env
    cfg = _profile_config_path()
    if cfg is not None:
        pinned = _profile_model(cfg.read_text(encoding="utf-8"))
        if pinned:
            return pinned
    raise SystemExit(
        "visual_consult: no model resolved. Pass --model, set "
        "VISUAL_CONSULTANT_MODEL, or deploy the consultant profile:\n"
        "  ansible-playbook -i inventory.ini playbook-reviewer-pool.yml "
        "--limit node-a -c local\n"
        "  (looked for " + ", ".join(str(p) for p in _profile_config_candidates()) + ")")


DEFAULT_MAX_TOKENS = 20000
REQUEST_TIMEOUT = 180  # seconds; one-shot, so bounded

# File surface the gate accepts; the script also validates input against it.
VISUAL_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".webp", ".svg",
    ".pdf",
}

# Per-file and total byte budgets (bytes). Vision APIs reject oversized
# attachments; failing loudly is better than a cryptic router error.
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 100 * 1024 * 1024
MAX_FILES = 16


def _mime_for(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".svg":
        return "image/svg+xml"
    if ext == ".pdf":
        return "application/pdf"
    if ext == ".webp":
        return "image/webp"
    if ext in (".jpg", ".jpeg"):
        return "image/jpeg"
    if ext == ".png":
        return "image/png"
    guess = mimetypes.guess_type(path.name)[0]
    return guess or "application/octet-stream"


# Rasterize SVG before dispatch.  MEASURED 2026-10-13 on the openai_codex
# lane (gpt-6-astra): the vision backend hard-rejects image/svg+xml -- a
# 90-byte 3-line SVG returned 503 "all providers exhausted" while a 27 KB
# 1600x1600 PNG answered 200 with real vision (3012 vision tokens).  MIME,
# not size, not load.  Sending raw SVG made every vision consult fail while
# the client misreported it as "lanes busy or capped" for 30+ retries.
_RASTER_DPI = 150
_RASTER_MAX_PX = 2400  # cap long edge; vision APIs downscale beyond ~1568px anyway


def _rasterize_svg(path: Path) -> bytes:
    """SVG -> PNG bytes via the first available rasterizer.

    Preference: rsvg-convert (crisp text, honours viewBox), then ImageMagick
    (``convert``/``magick``).  Fails LOUDLY naming the missing tool -- a silent
    passthrough would resurrect the 503-masquerading-as-busy failure mode.
    """
    import shutil
    import subprocess

    rsvg = shutil.which("rsvg-convert")
    if rsvg:
        cmd = [rsvg, "--dpi-x", str(_RASTER_DPI), "--dpi-y", str(_RASTER_DPI),
               "--keep-aspect-ratio", "--width", str(_RASTER_MAX_PX),
               "--height", str(_RASTER_MAX_PX), "--output", "-", str(path)]
        res = subprocess.run(cmd, capture_output=True, timeout=120)
        if res.returncode == 0 and res.stdout[:8] == b"\x89PNG\r\n\x1a\n":
            return res.stdout
        raise ValueError(
            f"{path.name}: rsvg-convert failed (rc={res.returncode}): "
            f"{res.stderr[:200].decode('utf-8', 'replace')!r}"
        )
    magick = shutil.which("magick") or shutil.which("convert")
    if magick:
        cmd = [magick, "-background", "white", "-density", str(_RASTER_DPI),
               str(path) + "[0]", "png:-"]
        res = subprocess.run(cmd, capture_output=True, timeout=120)
        if res.returncode == 0 and res.stdout[:8] == b"\x89PNG\r\n\x1a\n":
            return res.stdout
        raise ValueError(
            f"{path.name}: ImageMagick failed (rc={res.returncode}): "
            f"{res.stderr[:200].decode('utf-8', 'replace')!r}"
        )
    raise ValueError(
        f"{path.name}: SVG needs a rasterizer (rsvg-convert or ImageMagick "
        f"convert) but none is on PATH; the vision backend rejects "
        f"image/svg+xml outright (measured 2026-10-13)"
    )


def _encode_file(path: Path) -> tuple[str, str]:
    """Return (mime, base64_data_url) for ``path``."""
    data = path.read_bytes()
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(
            f"{path}: {len(data)} bytes exceeds per-file cap "
            f"({MAX_FILE_BYTES // (1024 * 1024)} MiB)")
    if path.suffix.lower() == ".svg":
        # vision backends reject image/svg+xml (measured 2026-10-13) --
        # rasterize to PNG before dispatch.  The MIME must describe the NEW
        # bytes, not the on-disk suffix, or the lane still sees svg+xml.
        data = _rasterize_svg(path)
        b64 = base64.b64encode(data).decode("ascii")
        return "image/png", f"data:image/png;base64,{b64}"
    b64 = base64.b64encode(data).decode("ascii")
    mime = _mime_for(path)
    return mime, f"data:{mime};base64,{b64}"


def _build_content(question: str, paths: list[Path]) -> list[dict]:
    """OpenAI-compatible message content list with text + image_url entries."""
    out: list[dict] = [{"type": "text", "text": question or "Describe this image."}]
    for p in paths:
        mime, url = _encode_file(p)
        out.append({"type": "image_url", "image_url": {"url": url, "detail": "auto"}})
    return out


def _post(url: str, payload: dict, timeout: float) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read() or b"{}")
        except Exception:
            body = {}
        return e.code, body
    except urllib.error.URLError as e:
        return 0, {"error": str(e.reason)}
    except Exception as e:
        return 0, {"error": str(e)}


def _extract_answer(body: dict) -> tuple[str, str]:
    """Return (answer, served_model) from the router response."""
    model = body.get("model") or ""
    choices = body.get("choices") or []
    if choices and isinstance(choices, list):
        msg = choices[0].get("message") or {}
        text = msg.get("content") or ""
    else:
        text = body.get("text") or ""
    return text.strip(), model


# ---------------------------------------------------------------------------
# Verdict extraction (fail CLOSED)
# ---------------------------------------------------------------------------
# The verdict printed on the ``visual_review:`` line MUST be read from the
# model's own answer, never defaulted. Measured defect (2026-10-08): the line
# was emitted as a constant ``APPROVED`` before the answer was parsed, so the
# consulting lane approved every figure -- including ones the model explicitly
# rejected -- and consumers read that line as the gate verdict.
#
# Only the three tokens scripts/governance/gate_engine.py credits are valid;
# the UNPARSED sentinel is deliberately NOT one of them, so an unreadable
# answer fails closed both here and at the gate.
VERDICT_APPROVED = "APPROVED"
VERDICT_CHANGES_REQUESTED = "CHANGES_REQUESTED"
VERDICT_PARTIAL = "PARTIAL"
VERDICT_UNPARSED = "UNPARSED"
ALLOWED_VERDICTS = (VERDICT_APPROVED, VERDICT_CHANGES_REQUESTED, VERDICT_PARTIAL)

# A negated approval ("not approved", "unapproved", "rejected") is a rejection.
_NEG_APPROVAL_RE = re.compile(
    r"\b(?:NOT[\s_]+APPROVED|UNAPPROVED|DISAPPROVED|REJECTED)\b")
# "no changes requested" negates a rejection -> it is an approval; match it
# before the CHANGES_REQUESTED scan so it cannot be misread as one.
_NO_CHANGES_RE = re.compile(r"\bNO[\s_]+CHANGES[\s_]*REQUESTED\b")
_CHANGES_RE = re.compile(r"\bCHANGES[\s_]*REQUESTED\b")
_PARTIAL_RE = re.compile(r"\bPARTIAL(?:LY)?\b")
_APPROVED_RE = re.compile(r"\bAPPROVED\b")
# An explicit tagged verdict (``VERDICT: ...``) is the most reliable shape.
_TAGGED_RE = re.compile(
    r"\b(?:VISUAL_REVIEW|VERDICT|DECISION|ANSWER|RESULT)\s*[:=]\s*"
    r"([A-Z]+(?:[\s_][A-Z]+)?)")
# A bare yes/no counts only as the answer's LEADING token: "No overlapping
# labels found" is prose, not a `no` verdict.
_LEAD_YES_RE = re.compile(r"^[\s\"'*_`#>\-]*(?:YES|Y)\b")
_LEAD_NO_RE = re.compile(r"^[\s\"'*_`#>\-]*(?:NO|N)\b")


def _normalize_answer(answer: str) -> str:
    """Upper-case and canonicalise token spelling without re-wording."""
    text = answer.upper()
    # CHANGES REQUESTED / changes_requested / changes-requested -> one token
    return re.sub(r"\bCHANGES[\s_\-]*REQUEST", "CHANGES_REQUEST", text)


def _classify_tagged(token: str) -> str | None:
    """Map an explicitly tagged verdict token; None when it is not decisive."""
    t = re.sub(r"[\s_]+", " ", token.strip().upper())
    if "CHANGES" in t and "REQUEST" in t:
        return VERDICT_CHANGES_REQUESTED
    if t.startswith("PARTIAL"):
        return VERDICT_PARTIAL
    if t in ("APPROVED", "APPROVE", "YES", "Y", "PASS", "PASSED", "OK"):
        return VERDICT_APPROVED
    if t in ("NO", "N", "REJECT", "REJECTED", "FAIL", "FAILED"):
        return VERDICT_CHANGES_REQUESTED
    return None


def parse_verdict(answer: str) -> tuple[str, str]:
    """Extract the verdict the vision model actually returned.

    Returns ``(verdict, reason)``. ``verdict`` is one of ALLOWED_VERDICTS or the
    ``UNPARSED`` sentinel. Extraction is fail-closed: an empty, ambiguous or
    unrecognised answer yields ``UNPARSED`` (never APPROVED), and two
    conflicting verdicts are refused rather than resolved toward approval.
    """
    if not answer or not answer.strip():
        return VERDICT_UNPARSED, "empty model answer"

    text = _normalize_answer(answer)

    no_changes = bool(_NO_CHANGES_RE.search(text))
    scan = _NO_CHANGES_RE.sub(" ", text)

    negated = bool(_NEG_APPROVAL_RE.search(scan))
    # Drop the negations: the APPROVED inside "NOT APPROVED" must not count.
    scan = _NEG_APPROVAL_RE.sub(" ", scan)

    # 1. An explicit tagged verdict wins when it maps cleanly.
    m = _TAGGED_RE.search(scan)
    if m:
        tagged = _classify_tagged(m.group(1))
        if tagged is not None:
            return tagged, f"tagged verdict {m.group(1).strip()!r}"

    has_changes = bool(_CHANGES_RE.search(scan))
    has_partial = bool(_PARTIAL_RE.search(scan))
    has_approved = bool(_APPROVED_RE.search(scan))
    lead_yes = bool(_LEAD_YES_RE.match(scan))
    lead_no = bool(_LEAD_NO_RE.match(scan))

    signals: set[str] = set()
    if has_changes or negated or lead_no:
        signals.add(VERDICT_CHANGES_REQUESTED)
    if has_partial:
        signals.add(VERDICT_PARTIAL)
    if has_approved or no_changes or lead_yes:
        signals.add(VERDICT_APPROVED)

    if len(signals) == 1:
        return signals.pop(), "single decisive verdict signal"
    if not signals:
        return VERDICT_UNPARSED, "no recognised verdict token in the answer"
    return (VERDICT_UNPARSED,
            "conflicting verdict signals (" + ", ".join(sorted(signals)) + ")")


def _router_refused(status: int, body: dict) -> str:
    """Human-readable refusal reason; never silently retry."""
    if status == 503:
        if not body.get("candidates_considered"):
            return ("router refused (503): no lane declares this model "
                    "(flat router); configuration gap, not a burst")
        return "router refused (503): all candidate lanes busy or capped"
    err = body.get("error") or {}
    if isinstance(err, dict):
        msg = err.get("message") or err.get("detail") or json.dumps(err)
    else:
        msg = str(err)
    if status:
        return f"router refused ({status}): {msg}"
    return f"router unreachable: {msg}"


def _emit_evidence(answer: str, model: str, paths: list[Path], verdict: str) -> None:
    """Print the evidence lines the visual_review gate parses.

    ``verdict`` is REQUIRED and must come from parse_verdict() (or an explicit
    operator override) -- there is deliberately no approval default.
    """
    print(f"visual_review: {verdict}")
    print(f"visual_reviewer_model: {model}")
    print(f"visual_artifact: {', '.join(str(p) for p in paths)}")
    if verdict not in ALLOWED_VERDICTS:
        # Fail-closed marker: no readable verdict, so the card must not carry a
        # creditable `visual_review:` token. (Not matched by the gate regex.)
        print("visual_review_unparsed: model answer carried no recognised "
              "verdict token; treat as NOT approved")
    print("--- consult answer ---")
    print(answer)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="One-shot visual/spatial consult to the local Astra lane.")
    ap.add_argument("paths", nargs="*", help="Image or PDF paths")
    ap.add_argument("-a", "--ask", default="",
                    help="Question to ask about the images")
    ap.add_argument("--model", default=None,
                    help="Model id to send (default: the astra-consultant "
                         "profile pin; env VISUAL_CONSULTANT_MODEL overrides)")
    ap.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS,
                    help=f"Max completion tokens (default: {DEFAULT_MAX_TOKENS})")
    ap.add_argument("--timeout", type=float, default=REQUEST_TIMEOUT,
                    help=f"HTTP timeout seconds (default: {REQUEST_TIMEOUT})")
    ap.add_argument("--out", default="",
                    help="Write answer to this file")
    ap.add_argument("--emit-evidence", action="store_true",
                    help="Print gate-evidence lines (visual_review, visual_reviewer_model)")
    ap.add_argument("--verdict", default=None,
                    choices=["APPROVED", "CHANGES_REQUESTED", "PARTIAL"],
                    help="Explicitly OVERRIDE the verdict. By default the "
                         "verdict is derived from the model's answer; an "
                         "unparseable answer becomes UNPARSED (never approved)")
    ap.add_argument("--base-url", default=PROXY,
                    help=f"Router base URL (default: {PROXY})")
    ap.add_argument("--json", action="store_true",
                    help="Emit machine-readable JSON on stdout")
    args = ap.parse_args(argv)
    return args


def validate_inputs(args: argparse.Namespace) -> list[Path]:
    """Resolve paths, enforce caps, fail loudly on invalid input."""
    if not args.paths:
        raise ValueError("at least one image or PDF path is required")

    question = args.ask
    if not question:
        # Allow question on stdin
        try:
            if not sys.stdin.isatty():
                question = sys.stdin.read().strip()
        except OSError:
            pass
        args.ask = question

    if not question:
        raise ValueError("a question is required (--ask or stdin)")

    resolved: list[Path] = []
    total_bytes = 0
    for raw in args.paths:
        p = Path(raw).expanduser()
        if not p.exists():
            raise FileNotFoundError(f"missing file: {p}")
        if not p.is_file():
            raise ValueError(f"not a file: {p}")
        ext = p.suffix.lower()
        if ext not in VISUAL_EXTENSIONS:
            raise ValueError(
                f"unsupported file type {ext}: {p} "
                f"(accept: {', '.join(sorted(VISUAL_EXTENSIONS))})")
        size = p.stat().st_size
        if size > MAX_FILE_BYTES:
            raise ValueError(
                f"{p}: {size} bytes exceeds per-file cap "
                f"({MAX_FILE_BYTES // (1024 * 1024)} MiB)")
        total_bytes += size
        resolved.append(p)

    if len(resolved) > MAX_FILES:
        raise ValueError(f"too many files: {len(resolved)} (max {MAX_FILES})")
    if total_bytes > MAX_TOTAL_BYTES:
        raise ValueError(
            f"total input {total_bytes} bytes exceeds cap "
            f"({MAX_TOTAL_BYTES // (1024 * 1024)} MiB)")

    return resolved


def consult(paths: list[Path], question: str, model: str, max_tokens: int,
            timeout: float, base_url: str) -> tuple[str, str, int, dict]:
    """POST to the router. Returns (answer, served_model, status, body)."""
    payload = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "user", "content": _build_content(question, paths)}
        ],
    }
    url = base_url.rstrip("/") + "/v1/chat/completions"
    status, body = _post(url, payload, timeout)
    if status != 200:
        raise RuntimeError(_router_refused(status, body))
    answer, served = _extract_answer(body)
    if not served:
        # Fall back to the alias only if the body omitted model (should not happen)
        served = model
    return answer, served, status, body


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        paths = validate_inputs(args)
    except (ValueError, FileNotFoundError) as e:
        print(f"visual_consult: {e}", file=sys.stderr)
        return 2

    model = resolve_model(args.model)
    args.model = model
    try:
        answer, served, status, body = consult(
            paths, args.ask, model, args.max_tokens,
            args.timeout, args.base_url)
    except RuntimeError as e:
        print(f"visual_consult: {e}", file=sys.stderr)
        return 3
    except Exception as e:
        print(f"visual_consult: unexpected error: {e}", file=sys.stderr)
        return 4

    # The verdict is DERIVED, never defaulted. An explicit --verdict is an
    # operator override and is announced; otherwise parse the model's answer
    # and fail closed (UNPARSED) when it carries no recognised token.
    if args.verdict:
        verdict, reason = args.verdict, "operator override (--verdict)"
        print(f"visual_consult: verdict overridden to {verdict} by --verdict; "
              f"the model answer was NOT consulted", file=sys.stderr)
    else:
        verdict, reason = parse_verdict(answer)

    if args.json:
        out = {
            "answer": answer,
            "served": served,
            "model": args.model,
            "status": status,
            "files": [str(p) for p in paths],
            "verdict": verdict,
            "verdict_reason": reason,
        }
        print(json.dumps(out, indent=2))
    elif args.emit_evidence:
        _emit_evidence(answer, served, paths, verdict)
    else:
        print(f"served={served}")
        print(answer)

    if args.out:
        out_path = Path(args.out).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(answer, encoding="utf-8")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
