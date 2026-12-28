#!/usr/bin/env python3
"""peak_schedule_check — keep the provider time-of-day schedule + CN holidays fresh.

Weekly watch (2026-10-11, pr/peak-price-dispatch):
  * refresh the DeepSeek + z.ai peak schedule in ``~/.hermes/bot/peak_schedule.json``
    from their published docs (so a pricing-scheme change is picked up);
  * refresh the Chinese public-holiday list in ``~/.hermes/bot/cn_holidays.json``
    (DeepSeek bills public holidays at off-peak).

The router reads both files per request (scripts/engine/peak_schedule.py), so an
update takes effect immediately — no restart. Silent when nothing changed;
prints an alert only on a change. Every fetch/parse is best-effort: a failure
(network, layout drift) is a no-op so the watcher can never corrupt the schedule.

Env:
  CN_HOLIDAY_URL   holiday source (default: timor.tech public-holiday API).
  PEAK_SCHEDULE_FILE / CN_HOLIDAYS_FILE   override the target paths (tests).
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BOT = Path.home() / ".hermes" / "bot"
SCHEDULE_FILE = Path(os.environ.get("PEAK_SCHEDULE_FILE") or (BOT / "peak_schedule.json"))
HOLIDAYS_FILE = Path(os.environ.get("CN_HOLIDAYS_FILE") or (BOT / "cn_holidays.json"))
PEAK_HOURS_FILE = BOT / "peak_hours.json"

DEEPSEEK_DOCS = "https://api-docs.deepseek.com/quick_start/pricing"
ZAI_DOCS = "https://docs.z.ai/devpack/overview"
HOLIDAY_URL = os.environ.get("CN_HOLIDAY_URL", "https://timor.tech/api/holiday/year/{year}")


def _fetch(url: str, timeout: float = 20.0) -> str | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "hermes-peak-check/1"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode(errors="ignore")
    except Exception:
        return None


def _fetch_json(url: str, timeout: float = 20.0):
    txt = _fetch(url, timeout)
    if txt is None:
        return None
    try:
        return json.loads(txt)
    except Exception:
        return None


# ── parsers (pure; unit-tested with fixtures) ────────────────────────────────
_HHMM = r"(\d{1,2}):(\d{2})"


def parse_time_windows_utc(text: str) -> list[list[int]]:
    """Extract [start,end] hour windows from a doc string listing "HH:MM-HH:MM".

    The DeepSeek pricing page states its windows in UTC, so the hours are taken
    verbatim. Returns a de-duped, sorted list of [start_hour, end_hour]
    (inclusive end). Empty when nothing parses.
    """
    wins: set[tuple[int, int]] = set()
    for m in re.finditer(rf"{_HHMM}\s*[-–—]+\s*{_HHMM}", text):
        s, e = int(m.group(1)), int(m.group(3))
        if 0 <= s <= 23 and 0 <= e <= 23 and s <= e:
            wins.add((s, e))
    return [list(w) for w in sorted(wins)]


def parse_offpeak_multiplier(text: str) -> float | None:
    """Off-peak discount multiplier, e.g. "50% off" / "half price" -> 0.5."""
    m = re.search(r"(\d{1,3})\s*%\s*(?:off|discount)", text, re.IGNORECASE)
    if m:
        try:
            return round(1.0 - int(m.group(1)) / 100.0, 4)
        except ValueError:
            return None
    if re.search(r"half\s+price", text, re.IGNORECASE):
        return 0.5
    return None


def parse_zai_peak(text: str) -> dict:
    """z.ai peak window (+multiplier) from the docs; {} when not found."""
    out: dict = {}
    m = re.search(r"Peak hours are (\d{1,2}):00[–\-](\d{1,2}):00\s*\(UTC\+(\d+)\)", text)
    if m:
        sl, el, tz = int(m.group(1)), int(m.group(2)), int(m.group(3))
        out["peak_windows_utc"] = [[(sl - tz) % 24, (el - tz) % 24]]
    pm = re.search(r"(\d+)\s*[×x]\s*during\s*peak", text, re.IGNORECASE)
    if pm:
        out["peak_mult"] = float(pm.group(1))
    return out


def parse_timor_holidays(obj) -> list[str]:
    """Official CN holiday dates from the timor.tech /holiday/year payload."""
    dates: set[str] = set()
    try:
        block = obj.get("holiday") or {}
        for _, v in block.items():
            if isinstance(v, dict) and v.get("holiday") is True and v.get("date"):
                dates.add(str(v["date"]))
    except Exception:
        return []
    return sorted(dates)


# ── updaters ─────────────────────────────────────────────────────────────────
def _load(path: Path) -> dict:
    try:
        d = json.loads(path.read_text())
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def update_schedule(doc_deepseek: str | None, doc_zai: str | None,
                    schedule: dict | None = None) -> tuple[dict, list[str]]:
    """Merge parsed docs into the schedule document. Returns (doc, changes)."""
    doc = schedule if schedule is not None else _load(SCHEDULE_FILE)
    provs = doc.setdefault("providers", {})
    changes: list[str] = []

    if doc_deepseek:
        ds = provs.setdefault("deepseek", {})
        wins = parse_time_windows_utc(doc_deepseek)
        # DeepSeek's doc lists only its PEAK windows; keep the existing shape if
        # the page layout changed (empty parse = no-op, never clobber).
        if wins and wins != ds.get("peak_windows_utc"):
            changes.append(f"deepseek.peak_windows_utc: {ds.get('peak_windows_utc')} -> {wins}")
            ds["peak_windows_utc"] = wins
        om = parse_offpeak_multiplier(doc_deepseek)
        if om is not None and om != ds.get("offpeak_mult"):
            changes.append(f"deepseek.offpeak_mult: {ds.get('offpeak_mult')} -> {om}")
            ds["offpeak_mult"] = om

    if doc_zai:
        za = provs.setdefault("z.ai", {})
        parsed = parse_zai_peak(doc_zai)
        for k, v in parsed.items():
            if v != za.get(k):
                changes.append(f"z.ai.{k}: {za.get(k)} -> {v}")
                za[k] = v

    if changes:
        doc["last_updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return doc, changes


def update_holidays(holidays_file: Path, year: int, payload) -> list[str]:
    """Merge a holiday payload into cn_holidays.json. Returns changes."""
    dates = parse_timor_holidays(payload or {})
    if not dates:
        return []
    doc = _load(holidays_file)
    existing = doc.get("off_peak_dates") or []
    merged = sorted(set(existing) | set(dates))
    if merged == sorted(existing):
        doc["last_updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return []
    doc["off_peak_dates"] = merged
    doc["last_updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    holidays_file.write_text(json.dumps(doc, indent=2) + "\n")
    return [f"cn_holidays off_peak_dates: +{len(set(merged) - set(existing))} dates"]


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--no-holidays" in argv:
        fetch_holidays = False
    else:
        fetch_holidays = True

    doc, changes = update_schedule(_fetch(DEEPSEEK_DOCS), _fetch(ZAI_DOCS))

    hol_changes: list[str] = []
    if fetch_holidays:
        year = datetime.now(timezone.utc).year
        hol_changes = update_holidays(
            HOLIDAYS_FILE, year, _fetch_json(HOLIDAY_URL.format(year=year)))

    if changes:
        SCHEDULE_FILE.write_text(json.dumps(doc, indent=2) + "\n")

    all_changes = changes + hol_changes
    if all_changes:
        print("🔄 PEAK SCHEDULE UPDATE:")
        for c in all_changes:
            print(f"  • {c}")
        print(f"  schedule={SCHEDULE_FILE} holidays={HOLIDAYS_FILE} (router reads live; no restart)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
