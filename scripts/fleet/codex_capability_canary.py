#!/usr/bin/env python3
"""codex_capability_canary — measure visual/spatial capabilities with real probes.

Produces the `evidence:` line `state/fleet/model_benchmarks.yaml` demands for
the vision/spatial/chart/schematic axes. Four low-cost probes:

  vision    — a solid-colour image; the model must name the colour.
  spatial   — a 2x2 grid with one coloured quadrant; name the quadrant.
  chart     — three bars; name the tallest.
  schematic — a board with a pad (top-left) and a via (bottom-right); name the
              corner the pad is in.

Two transport paths:
  --provider codex  (default) hits the Codex Responses API with the lane holder.
  --provider router            hits the flat router (/v1/chat/completions) so
                               non-Codex vision candidates (glm-4.6v,
                               claude-haiku-4-5, gpt-5) can be measured too.

Usage:  python3 scripts/fleet/codex_capability_canary.py --model gpt-6-astra
        python3 scripts/fleet/codex_capability_canary.py --provider router --model claude-haiku-4-5
Advisory measurement only; it never changes routing.
"""
from __future__ import annotations

import argparse
import base64
import json
import pathlib
import struct
import sys
import time
import urllib.error
import urllib.request
import zlib

ENGINE = pathlib.Path(__file__).resolve().parent.parent / "engine"
sys.path.insert(0, str(ENGINE))

ROUTER_URL = "http://127.0.0.1:9099/v1/chat/completions"


def _png(w: int, h: int, rgb_rows) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff))
    raw = b"".join(b"\x00" + row for row in rgb_rows)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _solid(w, h, px):
    return _png(w, h, [bytes(px) * w for _ in range(h)])


def _quadrant(w, h, q_px, bg=(255, 255, 255)):
    half = h // 2
    rows = []
    for y in range(h):
        row = b""
        for x in range(w):
            top = y < half
            left = x < w // 2
            row += bytes(q_px if (top and left) else bg)
        rows.append(row)
    return _png(w, h, rows)


def _bars(w=48, h=48, tall="middle"):
    """Three evenly spaced vertical bars on white; the named one is tall+blue."""
    heights = {"left": 0.55, "middle": 0.95, "right": 0.65}
    heights[tall] = 0.95
    bar_w = w // 6
    rows = []
    for y in range(h):
        row = bytearray()
        for x in range(w):
            idx = x // (w // 3)          # 0,1,2
            key = ("left", "middle", "right")[min(idx, 2)]
            frac = heights[key]
            row += bytes((0, 0, 220) if y >= h * (1 - frac) else (240, 240, 240))
        rows.append(bytes(row))
    return _png(w, h, rows)


def _board(w=48, h=48):
    """A white board: filled black square pad top-left, small circle via bottom-right."""
    rows = []
    for y in range(h):
        row = bytearray()
        for x in range(w):
            px = (255, 255, 255)
            if 4 <= x < 14 and 4 <= y < 14:
                px = (10, 10, 10)                        # pad: top-left square
            cx, cy, r = w - 10, h - 10, 3
            if (x - cx) ** 2 + (y - cy) ** 2 <= r * r:
                px = (10, 10, 10)                        # via: bottom-right circle
            row += bytes(px)
        rows.append(bytes(row))
    return _png(w, h, rows)


def _bars5(w=120, h=90, heights=(0.9, 0.55, 0.75, 0.35, 0.65)):
    """Five bars of distinct heights; index of 2nd tallest is deterministic."""
    rows = []
    bw = w // 5
    for y in range(h):
        row = bytearray()
        for x in range(w):
            i = min(x // bw, 4)
            frac = heights[i]
            row += bytes((30, 30, 220) if y >= h * (1 - frac) else (245, 245, 245))
        rows.append(bytes(row))
    return _png(w, h, rows)


def _pads(w=140, h=140, quad="top-right", n=2):
    """A 2x2 board; the named quadrant holds `n` large dark pads (easy to count)."""
    spots = {"top-left": (14, 14), "top-right": (w // 2 + 16, 14),
             "bottom-left": (14, h // 2 + 16), "bottom-right": (w // 2 + 16, h // 2 + 16)}
    ox, oy = spots[quad]
    pad, gap = 26, 8
    rows = []
    for y in range(h):
        row = bytearray()
        for x in range(w):
            px = (250, 250, 250)
            if abs(x - w // 2) <= 1 or abs(y - h // 2) <= 1:
                px = (150, 150, 150)                      # 2x2 divider
            for k in range(n):
                px0 = ox + (k % 2) * (pad + gap)
                py0 = oy + (k // 2) * (pad + gap)
                if px0 <= x < px0 + pad and py0 <= y < py0 + pad:
                    px = (10, 10, 10)
            row += bytes(px)
        rows.append(bytes(row))
    return _png(w, h, rows)


def _ask_codex(model: str, text: str, image_png: bytes | None,
               timeout: float = 90.0) -> str:
    import codex_lane as cl  # noqa: E402
    tok, acct = cl.default_holder().get_token()
    content = [{"type": "input_text", "text": text}]
    if image_png is not None:
        content.append({"type": "input_image",
                        "image_url": "data:image/png;base64,"
                                     + base64.b64encode(image_png).decode()})
    payload = {"model": model, "input": [{"role": "user", "content": content}],
               "stream": True, "store": False}
    req = urllib.request.Request(cl.CODEX_BASE_URL + "/responses",
                                 data=json.dumps(payload).encode(), method="POST",
                                 headers=cl.codex_headers(tok, acct))
    out = []
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for line in resp:
            line = line.decode(errors="replace").strip()
            if not line.startswith("data:"):
                continue
            try:
                ev = json.loads(line[5:].strip())
            except Exception:
                continue
            if ev.get("type") == "response.output_text.delta":
                out.append(ev.get("delta", ""))
    return "".join(out).strip()


def _ask_router(model: str, text: str, image_png: bytes | None,
                timeout: float = 120.0) -> str:
    content = [{"type": "text", "text": text}]
    if image_png is not None:
        content.append({"type": "image_url", "image_url": {
            "url": "data:image/png;base64,"
                   + base64.b64encode(image_png).decode()}})
    payload = {"model": model, "stream": False, "max_tokens": 64,
               "messages": [{"role": "user", "content": content}]}
    req = urllib.request.Request(ROUTER_URL, data=json.dumps(payload).encode(),
                                 method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read())
    return (data.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""


def _verdict(answer: str, expect: str, basic: str = "basic") -> str:
    return basic if expect in (answer or "").lower() else "none"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="gpt-6-astra")
    ap.add_argument("--provider", choices=["codex", "router"], default="codex")
    ap.add_argument("--hard", action="store_true",
                    help="run the discriminating chart_hard/schematic_hard probes")
    args = ap.parse_args()
    ask = _ask_codex if args.provider == "codex" else _ask_router

    results: dict = {"model": args.model, "provider": args.provider,
                     "probed_at": int(time.time())}
    try:
        colour = ask(args.model, "What single colour fills this image? One word.",
                     _solid(8, 8, (0, 0, 255)))
        results["vision_probe_answer"] = colour
        results["vision"] = _verdict(colour, "blue")

        quad = ask(args.model,
                   "This 2x2 grid has one coloured quadrant. Answer exactly "
                   "'top-left' or 'bottom-right'.", _quadrant(16, 16, (255, 0, 0)))
        results["spatial_probe_answer"] = quad
        results["spatial"] = _verdict(quad, "top-left")

        bars = ask(args.model,
                   "There are three vertical bars (left, middle, right). Which "
                   "is the tallest? Answer one word: left, middle, or right.",
                   _bars(48, 48, tall="middle"))
        results["chart_probe_answer"] = bars
        results["chart"] = _verdict(bars, "middle")

        board = ask(args.model,
                    "This is a circuit board. A filled square pad is in one "
                    "corner and a round via in another. Is the square pad in "
                    "the top-left or the bottom-right corner? Answer 'top-left' "
                    "or 'bottom-right'.", _board(48, 48))
        results["schematic_probe_answer"] = board
        results["schematic"] = _verdict(board, "top-left")

        if args.hard:
            bars5 = ask(args.model,
                        "There are five bars (1st..5th left to right) of different "
                        "heights. Which is the SECOND tallest? Answer a number 1-5.",
                        _bars5())
            results["chart_hard_probe_answer"] = bars5
            results["chart_hard"] = _verdict(bars5, "3")

            pads = ask(args.model,
                       "This 2x2 grid has filled squares in one quadrant. How many "
                       "filled squares are in the top-right quadrant? Answer a number.",
                       _pads(quad="top-right", n=2))
            results["schematic_hard_probe_answer"] = pads
            results["schematic_hard"] = _verdict(pads, "2")
    except urllib.error.HTTPError as exc:
        results["error"] = f"HTTP {exc.code}: {exc.read()[:200].decode(errors='replace')}"
    except Exception as exc:                                       # noqa: BLE001
        results["error"] = f"{type(exc).__name__}: {exc}"

    results["evidence"] = (
        f"visual_capability_canary {time.strftime('%Y-%m-%d')} "
        f"via {args.provider} on {args.model}: "
        f"vision={results.get('vision')} spatial={results.get('spatial')} "
        f"chart={results.get('chart')} schematic={results.get('schematic')}"
        + (f" chart_hard={results.get('chart_hard')} schematic_hard={results.get('schematic_hard')}"
           if args.hard else ""))
    print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
