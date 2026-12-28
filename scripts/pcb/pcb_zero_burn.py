#!/usr/bin/env python3.14
"""pcb_zero_burn — the deterministic half of PCB routing: gates, audit, exact-geometry via
repair, and a per-attempt scorecard. No model is involved anywhere in this file.

Run with /usr/bin/python3.14 (the only interpreter on this host where pcbnew imports).

  pcb_zero_burn.py placement-gate board.kicad_pcb
  pcb_zero_burn.py via-audit      board.kicad_pcb
  pcb_zero_burn.py via-probe      board.kicad_pcb [--search 3.0] [--grid 0.025]
  pcb_zero_burn.py via-fix        board.kicad_pcb --out fixed.kicad_pcb [--refill] [--widen-tracks]
  pcb_zero_burn.py score          board.kicad_pcb --label v8f --tool krt [--cost-usd 0]
  pcb_zero_burn.py compare        [--label v8f]
  pcb_zero_burn.py rules

Rules live in pcb_rules.json next to this file (committed config, not hardcoded values).
"""
from __future__ import annotations

import argparse, collections, hashlib, json, math, os, shutil, subprocess, sys, tempfile, time

sys.path.insert(0, "/usr/lib/python3/dist-packages")

CFG_DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pcb_rules.json")
MM = 1_000_000
mm = lambda v: v / MM
NOW = lambda: time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())


# --------------------------------------------------------------------------- config
def load_cfg(path: str) -> dict:
    with open(os.path.expanduser(path)) as fh:
        cfg = json.load(fh)
    if "board_min" not in cfg:
        sys.exit(f"config {path} has no board_min section")
    return cfg


def metric_keys(cfg) -> list:
    return list(cfg["violation_buckets"]["electrical"])


# --------------------------------------------------------------------------- DRC referee
def run_drc(cfg: dict, board: str) -> dict:
    """kicad-cli DRC with the board's sibling .kicad_dru in scope.

    cwd matters: KiCad picks up <board>.kicad_dru from the board's directory, so a run from
    elsewhere silently scores against default rules — a real comparability trap.
    """
    board = os.path.abspath(board)
    out = tempfile.mktemp(suffix=".json")
    p = subprocess.run([cfg.get("kicad_cli", "kicad-cli"), "pcb", "drc",
                        "--format", "json", "--output", out, os.path.basename(board)],
                       cwd=os.path.dirname(board), capture_output=True, text=True)
    if not os.path.exists(out):
        sys.exit(f"DRC produced no report (rc={p.returncode})\n{(p.stdout or '')[-400:]}\n{(p.stderr or '')[-400:]}")
    with open(out) as fh:
        data = json.load(fh)
    os.unlink(out)
    return data


def classify(cfg, drc: dict):
    buckets = cfg["violation_buckets"]
    cls = collections.Counter()
    per_class = collections.Counter()
    unknown = collections.Counter()
    for v in drc.get("violations", []):
        t = v.get("type", "?")
        per_class[t] += 1
        hit = None
        for b in ("electrical", "fab_margin", "cosmetic"):
            if t in buckets.get(b, []):
                hit = b
                break
        if hit:
            cls[hit] += 1
        else:
            unknown[t] += 1
    unconn = len(drc.get("unconnected_items", []))
    return cls, per_class, unknown, unconn


def board_facts(board: str) -> dict:
    import pcbnew
    b = pcbnew.LoadBoard(board)
    vias = [t for t in b.GetTracks() if t.Type() == pcbnew.PCB_VIA_T]
    return {"fp": len(list(b.GetFootprints())),
            "vias": len(vias),
            "segments": len([t for t in b.GetTracks() if t.Type() == pcbnew.PCB_TRACE_T])}


# --------------------------------------------------------------------------- score/compare
def cmd_score(a, cfg):
    board = os.path.abspath(a.board)
    drc = run_drc(cfg, board)
    cls, per_class, unknown, unconn = classify(cfg, drc)
    facts = board_facts(board)
    elec = cls["electrical"] - 0            # unconnected is counted inside electrical too
    fr = cfg["fab_ready"]
    blocking = {k: per_class.get(k, 0) for k in metric_keys(cfg) if per_class.get(k, 0)}
    ready = (blocking.get("shorting_items", 0) == 0 and per_class.get("clearance", 0) == 0
             and per_class.get("tracks_crossing", 0) == 0 and unconn == 0
             and facts["fp"] >= fr.get("min_footprints", 10))
    row = {
        "ts": NOW(), "label": a.label, "board": a.board, "sha256_12":
            hashlib.sha256(open(board, "rb").read()).hexdigest()[:12],
        "tool": a.tool, "note": a.note, "cost_usd": a.cost_usd,
        "fp": facts["fp"], "violations": len(drc.get("violations", [])),
        "shorts": per_class.get("shorting_items", 0),
        "clearance": per_class.get("clearance", 0),
        "other": len(drc.get("violations", [])) - per_class.get("shorting_items", 0) - per_class.get("clearance", 0),
        "unconnected": unconn, "vias": facts["vias"], "segments": facts["segments"],
        "classes": dict(per_class), "buckets": dict(cls), "unknown_classes": dict(unknown),
    }
    hist = os.path.expanduser(a.history or cfg.get("history_default", "drc_snapshots/history.jsonl"))
    os.makedirs(os.path.dirname(os.path.abspath(hist)), exist_ok=True)
    with open(hist, "a") as fh:
        fh.write(json.dumps(row) + "\n")
    print(f"{a.label:>10}  viol={row['violations']:>3}  shorts={row['shorts']}  "
          f"clearance={row['clearance']}  unconnected={row['unconnected']}  fp={row['fp']}  "
          f"vias={row['vias']}  -> {'FAB-READY' if ready else 'NOT fab-ready'}")
    print(f"  classes: {dict(per_class)}")
    if cls["fab_margin"]:
        print(f"  fab-margin (routable, but tighter than the board's own rules): "
              f"{sum(per_class[k] for k in cfg['violation_buckets']['fab_margin'] if k in per_class)}")
    if cls["cosmetic"]:
        print(f"  cosmetic (fab ignores): {cls['cosmetic']}")
    if unknown:
        print(f"  UNCLASSIFIED (add to pcb_rules.json buckets!): {dict(unknown)}")
    print(f"  appended: {hist}")
    return 0 if ready else 2


def cmd_compare(a, cfg):
    hist = os.path.expanduser(a.history or cfg.get("history_default", "drc_snapshots/history.jsonl"))
    if not os.path.exists(hist):
        sys.exit(f"no history at {hist}")
    rows = [json.loads(l) for l in open(hist) if l.strip()]
    if a.label:
        rows = [r for r in rows if r.get("label") == a.label]
    if not rows:
        sys.exit("no rows")
    print(f"{'label':>10} {'tool':>10} {'fp':>3} {'viol':>5} {'shrt':>4} {'clr':>4} "
          f"{'unco':>4} {'vias':>4}  ts")
    prev = None
    for r in rows:
        print(f"{str(r.get('label')):>10} {str(r.get('tool')):>10} {r.get('fp', 0):>3} "
              f"{r.get('violations', 0):>5} {r.get('shorts', 0):>4} {r.get('clearance', 0):>4} "
              f"{r.get('unconnected', 0):>4} {r.get('vias', 0):>4}  {r.get('ts', '')}")
        prev = r
    best = min(rows, key=lambda r: (r.get("shorts", 0) + r.get("clearance", 0) + r.get("unconnected", 0),
                                    r.get("violations", 0)))
    print(f"\nbest: {best.get('label')} ({best.get('board')}) "
          f"score={best.get('shorts',0)+best.get('clearance',0)+best.get('unconnected',0)}")
    print("progress rule: shorts + clearance + tracks_crossing + hole_clearance + unconnected must FALL")
    return 0


# --------------------------------------------------------------------------- geometry helpers
def geometry(board: str) -> dict:
    """Everything the probes need, in board millimetres. Read-only."""
    import pcbnew
    b = pcbnew.LoadBoard(board)
    pads, hole_pads = [], []
    for fp in b.GetFootprints():
        for p in fp.Pads():
            bb = p.GetBoundingBox()
            pads.append((p.GetNetname(), (mm(bb.GetX()), mm(bb.GetY()), mm(bb.GetRight()), mm(bb.GetBottom())),
                         fp.GetReference()))
            if p.GetAttribute() == pcbnew.PAD_ATTRIB_PTH:
                hole_pads.append((p.GetNetname(), mm(p.GetPosition().x), mm(p.GetPosition().y),
                                  mm(p.GetDrillSize().x) / 2))
    tracks = []
    vias = []
    for t in b.GetTracks():
        if t.Type() == pcbnew.PCB_TRACE_T:
            s, e = t.GetStart(), t.GetEnd()
            tracks.append((t.GetNetname(), t.GetLayer(), (mm(s.x), mm(s.y)), (mm(e.x), mm(e.y)),
                           mm(t.GetWidth()) / 2))
        elif t.Type() == pcbnew.PCB_VIA_T:
            vias.append((t.GetNetname(), mm(t.GetPosition().x), mm(t.GetPosition().y),
                         mm(t.GetWidth(t.TopLayer())) / 2, mm(t.GetDrillValue()) / 2))
    box = b.GetBoardEdgesBoundingBox()
    edge = (mm(box.GetX()), mm(box.GetY()), mm(box.GetRight()), mm(box.GetBottom()))
    return {"board": b, "pads": pads, "hole_pads": hole_pads, "tracks": tracks, "vias": vias,
            "edge": edge, "copper_layers": [l for l in b.GetEnabledLayers().CuStack()]}


def rect_dist(px, py, box):
    dx = max(box[0] - px, px - box[2], 0.0)
    dy = max(box[1] - py, py - box[3], 0.0)
    return math.hypot(dx, dy)


def seg_dist(px, py, a, c):
    ax, ay = a; cx, cy = c
    vx, vy = cx - ax, cy - ay
    L2 = vx * vx + vy * vy
    if L2 == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * vx + (py - ay) * vy) / L2))
    return math.hypot(px - (ax + t * vx), py - (ay + t * vy))


def legal_site(g: dict, cfg: dict, px: float, py: float, net: str, radius_mm: float,
               drill_mm: float, ignore_via=None):
    """Is a via of this size legal centred here? Returns (ok, worst_gap, why)."""
    m = cfg["board_min"]
    margin = cfg.get("probe", {}).get("safety_margin_mm", 0.0)
    clear = m["clearance_mm"] + margin
    hole = m["hole_to_hole_mm"] + margin
    if ignore_via is not None and abs(px - ignore_via[0]) < 1e-9 and abs(py - ignore_via[1]) < 1e-9:
        pass  # caller passes the OLD vias; they are removed before placement
    worst = 99.0
    for pnet, box, _ref in g["pads"]:
        if pnet == net:
            continue
        gap = rect_dist(px, py, box) - radius_mm
        worst = min(worst, gap)
        if gap < clear:
            return False, gap, f"pad {pnet}"
    for tnet, _layer, a, c, halfw in g["tracks"]:
        if tnet == net:
            continue
        gap = seg_dist(px, py, a, c) - radius_mm - halfw
        worst = min(worst, gap)
        if gap < clear:
            return False, gap, f"track {tnet}"
    for vnet, vx, vy, vr, vd in g["vias"]:
        if vnet == net or (ignore_via and abs(vx - ignore_via[0]) < 1e-6 and abs(vy - ignore_via[1]) < 1e-6):
            continue
        d = math.hypot(px - vx, py - vy)
        if d - radius_mm - vr < clear:
            return False, d - radius_mm - vr, f"via {vnet}"
        if d - drill_mm / 2 - vd < hole:
            return False, d - drill_mm / 2 - vd, "hole-to-hole"
        worst = min(worst, d - radius_mm - vr)
    for hnet, hx, hy, hr in g["hole_pads"]:
        if hnet == net:
            continue
        gap = math.hypot(px - hx, py - hy) - drill_mm / 2 - hr
        if gap < hole:
            return False, gap, f"hole {hnet}"
    ex1, ey1, ex2, ey2 = g["edge"]
    if (px - radius_mm) - ex1 < m["board_edge_mm"] or ex2 - (px + radius_mm) < m["board_edge_mm"] \
       or (py - radius_mm) - ey1 < m["board_edge_mm"] or ey2 - (py + radius_mm) < m["board_edge_mm"]:
        return False, -1, "board edge"
    return True, worst, "ok"


def undersize_vias(g: dict, cfg: dict):
    d = cfg["board_min"]["via_diameter_mm"]
    out = []
    for vnet, vx, vy, vr, vd in g["vias"]:
        if round(vr * 2, 3) < d - 1e-9:
            inpad = [(pnet, ref) for pnet, box, ref in g["pads"]
                     if pnet == vnet and box[0] <= vx <= box[2] and box[1] <= vy <= box[3]]
            out.append((vnet, vx, vy, vr * 2, vd * 2, inpad))
    return out


# --------------------------------------------------------------------------- subcommands
def cmd_rules(a, cfg):
    print(json.dumps(cfg, indent=1))
    return 0


def cmd_placement_gate(a, cfg):
    import pcbnew
    g = geometry(a.board)
    b = g["board"]
    traces = [t for t in b.GetTracks() if t.Type() == pcbnew.PCB_TRACE_T]
    # inter-footprint overlaps AND intra-footprint overlaps: a generated footprint can place
    # its OWN pads on top of each other, which shorts two nets with zero tracks and is
    # invisible to a check that only compares different footprints (found for real: U1 of the
    # V1-FAST board had GPIO5/LR2021_DIO9 overlapping GPIO6/SPI_SCK by 0.35 mm).
    pads = []
    for fp in b.GetFootprints():
        for p in fp.Pads():
            bb = p.GetBoundingBox()
            pads.append((fp.GetReference(), p.GetNetname(),
                         (mm(bb.GetX()), mm(bb.GetY()), mm(bb.GetRight()), mm(bb.GetBottom()))))
    byref = collections.defaultdict(list)
    for ref, net, box in pads:
        byref[ref].append((net, box))
    refs = sorted(byref)
    cross, intra = [], []
    for i in range(len(refs)):
        for j in range(i, len(refs)):
            for nA, A in byref[refs[i]]:
                for nB, B in byref[refs[j]]:
                    if not nA or not nB or nA == nB:
                        continue           # unnamed pads and same-net pads are not a short
                    if A[0] < B[2] and B[0] < A[2] and A[1] < B[3] and B[1] < A[3]:
                        ov = (min(A[2], B[2]) - max(A[0], B[0])) * (min(A[3], B[3]) - max(A[1], B[1]))
                        if ov < 0.02:
                            continue
                        rec = (refs[i], refs[j], nA, nB, round(ov, 3))
                        (intra if i == j else cross).append(rec)
    print(f"board            : {a.board}")
    print(f"footprints       : {len(refs)}   pads {len(pads)}   traces {len(traces)}   vias {len(g['vias'])}")
    print(f"pad-bbox overlaps (different footprints): {len(cross)}  {cross[:6]}")
    print(f"pad-bbox overlaps (SAME footprint):       {len(intra)}  "
          f"{[(r[0], r[2], r[3], r[4]) for r in intra[:6]]}")
    if intra:
        print("  ^ ADVISORY, not a verdict: pad bounding boxes legitimately touch inside a module "
              "footprint (the fab-ready board shows these too). The authoritative short detector is "
              "`pcb_zero_burn.py score`, which reads KiCad's own shorting_items.")
    if a.require_untracked and traces:
        print("NOTE: board already carries traces — a placement verdict on a routed board is weaker "
              "(routing cannot hide a pad overlap, but 'tidy up placement' is meaningless now)")
    print("courtyard check  : run via-audit/other tooling with POLYGON geometry — bounding boxes "
          "false-positive on L-shaped courtyards (measured false positive on a real board)")
    ok = not cross
    print("VERDICT          :", "PASS — placement can route" if ok else
          "FAIL — fix placement before routing (two footprints occupy one space)")
    return 0 if ok else 1


def cmd_via_audit(a, cfg):
    g = geometry(a.board)
    d = cfg["board_min"]["via_diameter_mm"]
    hist = collections.Counter((round(vr * 2, 3), round(vd * 2, 3)) for _n, _x, _y, vr, vd in g["vias"])
    print(f"vias total       : {len(g['vias'])}")
    for (dia, drill), n in sorted(hist.items()):
        flag = "" if dia >= d - 1e-9 else "   <-- UNDER intended size"
        print(f"  dia {dia:>5.2f} mm / drill {drill:>4.2f} mm : {n:>3}{flag}")
    under = undersize_vias(g, cfg)
    print(f"under-size vias  : {len(under)}  (intended {d} mm)")
    inpad = 0
    for vnet, vx, vy, dia, drill, ip in under:
        inpad += 1 if ip else 0
        print(f"  {vnet:>10} @ ({vx:.3f},{vy:.3f}) {dia:.2f}/{drill:.2f}"
              f"{'   VIA-IN-PAD ' + str(ip) if ip else ''}")
    if inpad:
        print(f"\nvia-in-pad count : {inpad} — a fab COST/QUALITY item (resin fill + plating over), not just a DRC number.")
        print("next             : via-probe to look for a legal full-size site")
    return 0 if not under else 2


def cmd_via_probe(a, cfg):
    g = geometry(a.board)
    d = cfg["board_min"]["via_diameter_mm"]
    dr = cfg["board_min"]["via_drill_mm"]
    grid = a.grid or cfg["probe"]["grid_mm"]
    radius = a.search or cfg["probe"]["search_radius_mm"]
    under = undersize_vias(g, cfg)
    if not under:
        print("no under-size vias — nothing to probe")
        return 0
    print(f"probing {len(under)} under-size via(s): grid {grid} mm, radius {radius} mm, "
          f"target {d}/{dr} mm, rules: clearance {cfg['board_min']['clearance_mm']} mm + "
          f"hole {cfg['board_min']['hole_to_hole_mm']} mm + margin "
          f"{cfg['probe']['safety_margin_mm']} mm")
    rc = 0
    for vnet, vx, vy, dia, drill, inpad in under:
        best = None
        n = int(radius / grid)
        others = [(x, y) for _n, x, y, _r, _d in g["vias"] if round(_r * 2, 3) < d - 1e-9]
        for i in range(-n, n + 1):
            for j in range(-n, n + 1):
                px, py = round(vx + i * grid, 4), round(vy + j * grid, 4)
                ok, gap, why = legal_site(g, cfg, px, py, vnet, d / 2, dr)
                if ok:
                    dist = math.hypot(px - vx, py - vy)
                    if best is None or dist < best[0]:
                        best = (dist, px, py, gap)
        if best:
            dist, px, py, gap = best
            print(f"  {vnet:>10} ({vx:.3f},{vy:.3f}) -> ({px:.3f},{py:.3f})  shift {dist:.3f} mm  "
                  f"worst foreign gap {gap:.3f} mm  {'(in place)' if dist == 0 else ''}")
        else:
            rc = 2
            print(f"  {vnet:>10} ({vx:.3f},{vy:.3f}) -> NO legal site within {radius} mm "
                  f"— the site is genuinely blocked; re-place or accept the fab floor")
    print("\napply with: pcb_zero_burn.py via-fix <board> --out <new> --refill")
    return rc


def refill_board(cfg, board: str) -> bool:
    """Refill zones IN PLACE via KRT's fill_for_delivery.

    Two traps, both hit for real:
      * the tool validates the .kicad_pcb extension, so a scratch copy must keep a real
        extension (`x.pcb.unfilled` fails with EXIT=1) — and it reads net classes from the
        SIBLING .kicad_pro, so that has to sit next to the scratch copy too;
      * a stale fill after any geometry change is indistinguishable from a real short in DRC.
    """
    tool = os.path.expanduser(cfg.get("refill_tool", ""))
    py = os.path.expanduser("~/repos/KiCadRoutingTools/.venv/bin/python")
    if not (os.path.exists(tool) and os.path.exists(py)):
        print(f"refill SKIPPED: need {tool} + {py}")
        return False
    tmp = os.path.splitext(board)[0] + "_prefill.kicad_pcb"
    shutil.copyfile(board, tmp)
    for ext in (".kicad_pro", ".kicad_dru"):
        src = os.path.splitext(board)[0] + ext
        if os.path.exists(src):
            shutil.copyfile(src, os.path.splitext(tmp)[0] + ext)
    r = subprocess.run([py, tool, tmp, "-o", board, "--timeout", "300"],
                       capture_output=True, text=True)
    tail = [l for l in ((r.stdout or "") + (r.stderr or "")).splitlines() if l.strip()][-2:]
    if r.returncode != 0:
        print("refill: FAILED", tail)
        print("  -> the board keeps its previous fill; re-run the refill before scoring")
        for ext in ("", ".kicad_pro", ".kicad_dru"):
            if ext == "":
                continue
        return False
    print("refill: OK", tail)
    for ext in ("", ".kicad_pro", ".kicad_dru"):
        f = os.path.splitext(tmp)[0] + ext
        if os.path.exists(f):
            os.unlink(f)
    return True


def cmd_via_fix(a, cfg):
    import pcbnew
    d = cfg["board_min"]["via_diameter_mm"]
    dr = cfg["board_min"]["via_drill_mm"]
    tw = cfg["board_min"]["track_width_mm"]
    g = geometry(a.board)
    under = undersize_vias(g, cfg)
    if not under:
        print("no under-size vias")
        if not a.refill:
            return 0
        print("--refill given: refilling a fresh copy")
        out = os.path.abspath(a.out)
        shutil.copyfile(os.path.abspath(a.board), out)
        for ext in (".kicad_dru", ".kicad_pro"):
            src = os.path.splitext(os.path.abspath(a.board))[0] + ext
            if os.path.exists(src):
                shutil.copyfile(src, os.path.splitext(out)[0] + ext)
        refill_board(cfg, out)
        print("now score it:  pcb_zero_burn.py score " + a.out)
        return 0
    board = pcbnew.LoadBoard(a.board)
    # recompute legal targets on the live board (single source of truth)
    moves = {}
    for vnet, vx, vy, dia, drill, inpad in under:
        best = None
        n = int((a.search or cfg["probe"]["search_radius_mm"]) / cfg["probe"]["grid_mm"])
        for i in range(-n, n + 1):
            for j in range(-n, n + 1):
                px = round(vx + i * cfg["probe"]["grid_mm"], 4)
                py = round(vy + j * cfg["probe"]["grid_mm"], 4)
                ok, gap, _why = legal_site(g, cfg, px, py, vnet, d / 2, dr)
                if ok:
                    dist = math.hypot(px - vx, py - vy)
                    if best is None or dist < best[0]:
                        best = (dist, px, py)
        if best:
            moves[(round(vx, 3), round(vy, 3))] = (round(best[1], 3), round(best[2], 3))
        else:
            print(f"  WARN {vnet} @({vx},{vy}) has no legal site — left at {dia}/{dr}")
    if a.dry_run:
        print("dry run, would apply:", moves)
        return 0

    changed = 0
    for v in [t for t in board.GetTracks() if t.Type() == pcbnew.PCB_VIA_T]:
        old = (round(mm(v.GetPosition().x), 3), round(mm(v.GetPosition().y), 3))
        if old not in moves:
            if round(mm(v.GetWidth(v.TopLayer())), 3) >= d - 1e-9:
                continue
        new = moves.get(old, old)
        if new != old:
            oldv = pcbnew.VECTOR2I(int(round(old[0] * MM)), int(round(old[1] * MM)))
            for t in board.GetTracks():
                if t.Type() != pcbnew.PCB_TRACE_T:
                    continue
                for getter, setter in ((t.GetStart, t.SetStart), (t.GetEnd, t.SetEnd)):
                    p = getter()
                    if abs(p.x - oldv.x) <= 1 and abs(p.y - oldv.y) <= 1:
                        setter(pcbnew.VECTOR2I(int(round(new[0] * MM)), int(round(new[1] * MM))))
            v.SetPosition(pcbnew.VECTOR2I(int(round(new[0] * MM)), int(round(new[1] * MM))))
        v.SetWidth(int(round(d * MM)))
        v.SetDrill(int(round(dr * MM)))
        changed += 1
        print(f"  via {old} -> {new}  now {d}/{dr} mm")

    widened = 0
    if a.widen_tracks:
        for t in board.GetTracks():
            if t.Type() == pcbnew.PCB_TRACE_T and mm(t.GetWidth()) < tw - 1e-9:
                t.SetWidth(int(round(tw * MM)))
                widened += 1
        if widened:
            print(f"  widened {widened} sub-minimum track(s) to {tw} mm")

    out = os.path.abspath(a.out)
    for ext in (".kicad_dru", ".kicad_pro"):
        src = os.path.splitext(os.path.abspath(a.board))[0] + ext
        if os.path.exists(src) and a.siblings:
            shutil.copyfile(src, os.path.splitext(out)[0] + ext)
    pcbnew.SaveBoard(out, board)

    import pcbnew as _p
    chk = _p.LoadBoard(out)
    still = [v for v in chk.GetTracks() if v.Type() == _p.PCB_VIA_T
             and round(mm(v.GetWidth(v.TopLayer())), 3) < d - 1e-9]
    print(f"verify: vias {len([v for v in chk.GetTracks() if v.Type() == _p.PCB_VIA_T])}  "
          f"under-size {len(still)}  touched {changed}  wrote {out}")

    if a.refill:
        refill_board(cfg, out)
    print("now score it:  pcb_zero_burn.py score " + a.out)
    return 0


# --------------------------------------------------------------------------- cli
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=CFG_DEFAULT)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("rules"); p.set_defaults(fn=cmd_rules)

    p = sub.add_parser("placement-gate"); p.add_argument("board")
    p.add_argument("--require-untracked", action="store_true", default=True)
    p.set_defaults(fn=cmd_placement_gate)

    for name, fn in (("via-audit", cmd_via_audit),):
        p = sub.add_parser(name); p.add_argument("board"); p.set_defaults(fn=fn)

    p = sub.add_parser("via-probe"); p.add_argument("board")
    p.add_argument("--search", type=float); p.add_argument("--grid", type=float)
    p.set_defaults(fn=cmd_via_probe)

    p = sub.add_parser("via-fix"); p.add_argument("board"); p.add_argument("--out", required=True)
    p.add_argument("--refill", action="store_true")
    p.add_argument("--widen-tracks", action="store_true")
    p.add_argument("--no-siblings", dest="siblings", action="store_false", default=True)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--search", type=float)
    p.set_defaults(fn=cmd_via_fix)

    p = sub.add_parser("score"); p.add_argument("board")
    p.add_argument("--label", required=True); p.add_argument("--tool", default="?")
    p.add_argument("--cost-usd", type=float, default=0.0); p.add_argument("--note", default="")
    p.add_argument("--history"); p.set_defaults(fn=cmd_score)

    p = sub.add_parser("compare"); p.add_argument("--history"); p.add_argument("--label")
    p.set_defaults(fn=cmd_compare)

    a = ap.parse_args()
    cfg = load_cfg(a.config)
    return a.fn(a, cfg)


if __name__ == "__main__":
    sys.exit(main())
