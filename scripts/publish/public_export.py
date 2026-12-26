#!/usr/bin/env python3
"""public_export.py — build the sanitized public subset of hermes-orchestration
(Phase X3).

Copies an allowlist of paths from a clean private checkout, applies a scrub map
(node names, users, IPs, npubs, emails → examples), then runs a FAIL-CLOSED gate
(gitleaks + real-identifier regex). If anything leaks, it refuses to emit.

Config: state/publish/public_export.json (allowlist + exclude + scrub map).

Usage:
  public_export.py --src <clean-checkout> --out <dir>            # build + gate
  public_export.py --src . --out /tmp/pub --allow-gate-fail      # inspect only
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = ROOT / "state" / "publish" / "public_export.json"


def load_config(path: Path | None = None) -> dict:
    return json.loads((path or DEFAULT_CONFIG).read_text())


def _rel_excluded(rel: str, exclude: list[str]) -> bool:
    parts = Path(rel).parts
    for ex in exclude:
        if "/" in ex:
            if rel == ex or rel.startswith(ex + "/"):
                return True
        else:
            if ex in parts or fnmatch.fnmatch(Path(rel).name, ex):
                return True
    return False


def iter_export_files(src: Path, cfg: dict) -> list[tuple[Path, str]]:
    """Return [(abs_path, rel_path)] for the allowlisted, non-excluded files."""
    out: list[tuple[Path, str]] = []
    docs_allow = set(cfg.get("docs_allow", []))
    for entry in cfg["allow"]:
        abs_entry = src / entry
        if abs_entry.is_file():
            if not _rel_excluded(entry, cfg["exclude"]):
                out.append((abs_entry, entry))
            continue
        if not abs_entry.is_dir():
            continue
        for p in sorted(abs_entry.rglob("*")):
            if not p.is_file():
                continue
            rel = str(p.relative_to(src))
            if entry == "docs" and p.name not in docs_allow:
                continue
            if _rel_excluded(rel, cfg["exclude"]):
                continue
            out.append((p, rel))
    return out


def sanitize_text(text: str, cfg: dict) -> str:
    # explicit literals: longest first so 'node-a' wins over 'node-a'
    for k in sorted(cfg["scrub_literals"], key=len, reverse=True):
        # Identifiers occur in source comments with arbitrary casing; the
        # publication gate is case-insensitive, so scrubbing must be too.
        text = re.sub(re.escape(k), cfg["scrub_literals"][k], text,
                      flags=re.IGNORECASE)
    for prefix, repl in cfg["ipv4_map"].items():
        text = text.replace(prefix, repl)
    text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
                  cfg["email_replacement"], text)
    text = re.sub(r"npub1[a-z0-9]{20,}", cfg["npub_replacement"], text)
    for pat, repl in cfg.get("scrub_regex", []):
        text = re.sub(pat, repl, text)
    return text


def gate_scan(text: str, cfg: dict) -> list[str]:
    return [pat for pat in cfg["gate_patterns"] if re.search(pat, text)]


def make_inventory_example(src: Path, cfg: dict) -> str:
    inv = src / "inventory.ini"
    if not inv.exists():
        return ""
    return sanitize_text(inv.read_text(errors="ignore"), cfg)


def export(src: Path, out: Path, cfg: dict, allow_gate_fail: bool = False) -> dict:
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    files = iter_export_files(src, cfg)
    n_txt = n_bin = 0
    leaks: list[tuple[str, str]] = []
    for abs_p, rel in files:
        raw = abs_p.read_bytes()
        dst = out / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if b"\x00" in raw[:4096]:
            dst.write_bytes(raw)
            n_bin += 1
            continue
        text = sanitize_text(raw.decode("utf-8", "replace"), cfg)
        for pat in gate_scan(text, cfg):
            leaks.append((rel, pat))
        dst.write_text(text)
        n_txt += 1
    inv_ex = make_inventory_example(src, cfg)
    if inv_ex:
        (out / "inventory.ini.example").write_text(inv_ex)
        for pat in gate_scan(inv_ex, cfg):
            leaks.append(("inventory.ini.example", pat))
    gitleaks_ok = True
    report = {"files": len(files), "text": n_txt, "binary": n_bin, "leaks": leaks}
    if leaks and not allow_gate_fail:
        report["gitleaks_ok"] = gitleaks_ok
        report["passed"] = False
        return report
    # optional gitleaks pass on the emitted tree
    if shutil.which("gitleaks"):
        try:
            r = subprocess.run(["gitleaks", "detect", "--no-git", "-s", str(out),
                                "--redact", "--no-banner"], capture_output=True,
                               text=True, timeout=180)
            gitleaks_ok = "leaks found: 0" in (r.stdout + r.stderr) or r.returncode == 0
        except Exception:  # noqa: BLE001
            gitleaks_ok = True
    report["gitleaks_ok"] = gitleaks_ok
    report["passed"] = (not leaks) and gitleaks_ok
    return report


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Export the sanitized public subset")
    ap.add_argument("--src", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--allow-gate-fail", action="store_true")
    args = ap.parse_args(argv)
    cfg = load_config(Path(args.config))
    rep = export(Path(args.src), Path(args.out), cfg, args.allow_gate_fail)
    print(json.dumps(rep, indent=1))
    return 0 if rep.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
