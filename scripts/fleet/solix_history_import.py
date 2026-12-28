#!/usr/bin/env python3
"""solix_history_import.py — best-effort backfill of old SOLIX telemetry into VictoriaMetrics.

Reads either:
  * the CSV written by the legacy solix_logger.py (`--csv`), or
  * NDJSON Nostr events of kind 31998 (e.g. `nak req -k 31998 -a <npub> <relay>`, `--nostr-json`)

and writes timestamped Prometheus samples to VictoriaMetrics
(`/api/v1/import/prometheus`) so the Grafana history includes the old data.

No history is currently recoverable from the fleet (the old logger CSV dir is
empty and relay.orangesync.tech was down), so this is best effort: run it if a
CSV or event dump shows up.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import urllib.request
from pathlib import Path

FIELD_MAP = {
    "battery": "solix_battery_percent",
    "health": "solix_battery_health_percent",
    "temp": "solix_temperature_celsius",
    "power_in": "solix_total_in_watts",
    "power_out": "solix_total_out_watts",
    "ac_in": "solix_ac_in_watts",
    "ac_out": "solix_ac_out_watts",
    "solar": "solix_solar_watts",
    "usbc1": "solix_usbc1_watts",
    "usbc2": "solix_usbc2_watts",
    "usba1": "solix_usba1_watts",
    "usba2": "solix_usba2_watts",
    "ac_timer": "solix_ac_timer_seconds",
    "time_remaining": "solix_time_remaining_hours",
    "exp_batt": "solix_expansion_battery_percent",
    "exp_temp": "solix_expansion_temperature_celsius",
    "exp_health": "solix_expansion_health_percent",
    "exp_count": "solix_expansion_count",
}


def _num(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().rstrip("%CW")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _timestamp_ms(row: dict) -> int | None:
    ts = _num(row.get("timestamp"))
    if ts is not None:
        return int(ts * 1000) if ts < 10**12 else int(ts)
    from datetime import datetime

    iso = str(row.get("iso_time") or "").strip()
    if iso:
        try:
            return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            return None
    return None


def row_to_lines(row: dict, job: str = "solix-history") -> list[str]:
    ts = _timestamp_ms(row)
    if ts is None:
        return []
    base = f'job="{job}",source="solix-legacy"'
    out: list[str] = []
    for field, metric in FIELD_MAP.items():
        val = _num(row.get(field))
        if val is not None:
            out.append(f"{metric}{{{base}}} {val} {ts}")
    ac = _num(row.get("ac_status"))
    if ac is not None:
        out.append(f'solix_output_state{{output="ac",{base}}} {1 if int(ac) else 0} {ts}')
    return out


def parse_nostr_event(event: dict) -> dict:
    row: dict = {"timestamp": event.get("created_at")}
    content = event.get("content", "")
    try:
        data = json.loads(content)
    except Exception:
        data = {}
        for part in str(content).split():
            if "=" in part:
                k, v = part.split("=", 1)
                data[k] = v
    if isinstance(data, dict):
        row.update(data)
    return row


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--csv", default="", help="legacy solix_logger CSV path")
    ap.add_argument("--nostr-json", default="", help="NDJSON dump of kind 31998 events")
    ap.add_argument("--vm-url", default="http://127.0.0.1:8428")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    lines: list[str] = []
    if args.csv:
        with open(args.csv, newline="") as fh:
            for row in csv.DictReader(fh):
                lines.extend(row_to_lines(row))
    if args.nostr_json:
        with open(args.nostr_json) as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, list):  # ["EVENT", subid, event]
                    event = event[2] if len(event) > 2 else {}
                if event.get("kind") not in (None, 31998):
                    continue
                lines.extend(row_to_lines(parse_nostr_event(event)))

    if not lines:
        print("no legacy SOLIX rows found; nothing to import", file=sys.stderr)
        return 1
    body = ("\n".join(lines) + "\n").encode()
    if args.dry_run:
        print(f"would import {len(lines)} samples:")
        print("\n".join(lines[:10]))
        return 0
    url = args.vm_url.rstrip("/") + "/api/v1/import/prometheus"
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "text/plain")
    with urllib.request.urlopen(req, timeout=60) as resp:
        print(f"imported {len(lines)} samples into {url}: HTTP {resp.status}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
