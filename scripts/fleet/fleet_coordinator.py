#!/usr/bin/env python3
"""fleet_coordinator.py — thin control plane for fleet placement.

Owns **headroom + chain leases + placement**; it never spawns workers. Nodes
execute locally and renew leases. The state is a small SQLite DB, easy to
replicate.

HTTP (mesh, no public exposure):
  GET  /health
  GET  /v1/status
  POST /v1/heartbeat          {node, metrics...}
  POST /v1/lease              {board, task_id, priority, class, tokens,
                               disk_gb, mem_mb, network, affinity}
  POST /v1/lease/<id>/renew
  POST /v1/lease/<id>/release
  POST /v1/promote            (standby promotion; increments epoch)

Placement is deterministic and network-aware: high-token work prefers
unmetered VPS nodes, disk-heavy work prefers nodes with free disk, affinity
wins for a chain, and a cold setup costs a penalty. Kev can later re-rank the
eligible candidates; hard filters stay in code.

Usage:
  fleet_coordinator.py --serve [--host 0.0.0.0] [--port 9100]
  fleet_coordinator.py --status
  fleet_coordinator.py --promote
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
DB = BOT / "fleet_coordinator.db"
CONFIG = BOT / "coordinator_policy.yaml"
NETWORK_MAP = BOT / "node_network.yaml"
PEERS = BOT / "peers"
KANBAN_ROOT = HERMES / "kanban" / "boards"
ACTIVE = ("ready", "running", "blocked")

DEFAULTS = {
    "stale_after_s": 45,
    "lease_ttl_s": 900,
    "max_chain_tasks": 20,
    "disk_reserve_gb": 10,
    "min_mem_mb": 1024,
    "max_running_default": 2,
    "setup_penalty": 1.5,
    "affinity_bonus": 3.0,
    "unmetered_bonus": 2.0,
    "metered_penalty": 3.0,
    "token_heavy_threshold": 30000,
    "default_disk_gb": 5,
    "default_mem_mb": 1024,
    "protected_nodes": [],
}


def load_config(path: Path | None = None) -> dict:
    cfg = dict(DEFAULTS)
    try:
        import yaml
        data = yaml.safe_load(Path(path or CONFIG).read_text()) or {}
        if isinstance(data, dict):
            cfg.update(data)
    except Exception:
        pass
    return cfg


def connect(path: Path | None = None) -> sqlite3.Connection:
    p = Path(path or DB)
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), timeout=20, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    init_db(con)
    return con


def init_db(con: sqlite3.Connection) -> None:
    con.executescript("""
    CREATE TABLE IF NOT EXISTS nodes (
      name TEXT PRIMARY KEY, ts REAL, network TEXT, cpu INTEGER,
      load1 REAL, mem_available_mb INTEGER, disk_free_gb INTEGER,
      running INTEGER, cap INTEGER, capabilities TEXT, warm_repos TEXT,
      protected TEXT
    );
    CREATE TABLE IF NOT EXISTS leases (
      id TEXT PRIMARY KEY, chain_id TEXT, board TEXT, task_ids TEXT,
      node TEXT, epoch INTEGER, created REAL, expires REAL,
      status TEXT, requirements TEXT
    );
    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS decisions (
      id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, board TEXT,
      task_id TEXT, chosen TEXT, reason TEXT, candidates TEXT
    );
    """)
    con.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('epoch','1')")
    con.commit()


def epoch(con: sqlite3.Connection) -> int:
    row = con.execute("SELECT value FROM meta WHERE key='epoch'").fetchone()
    return int(row[0]) if row else 1


def bump_epoch(con: sqlite3.Connection) -> int:
    new = epoch(con) + 1
    con.execute("UPDATE meta SET value=? WHERE key='epoch'", (str(new),))
    con.execute("UPDATE leases SET status='expired' WHERE status='active'")
    con.commit()
    return new


def upsert_node(con: sqlite3.Connection, payload: dict) -> dict:
    name = str(payload.get("node") or "").strip()
    if not name:
        raise ValueError("node required")
    con.execute("""INSERT INTO nodes(name,ts,network,cpu,load1,mem_available_mb,
        disk_free_gb,running,cap,capabilities,warm_repos,protected)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(name) DO UPDATE SET ts=excluded.ts,
        network=excluded.network, cpu=excluded.cpu, load1=excluded.load1,
        mem_available_mb=excluded.mem_available_mb,
        disk_free_gb=excluded.disk_free_gb, running=excluded.running,
        cap=excluded.cap, capabilities=excluded.capabilities,
        warm_repos=excluded.warm_repos, protected=excluded.protected""",
        (name, float(payload.get("ts") or time.time()),
         str(payload.get("network") or "metered"),
         int(payload.get("cpu") or 1), float(payload.get("load1") or 0),
         int(payload.get("mem_available_mb") or 0),
         int(payload.get("disk_free_gb") or 0),
         int(payload.get("running") or 0), int(payload.get("cap") or 2),
         json.dumps(payload.get("capabilities") or []),
         json.dumps(payload.get("warm_repos") or []),
         json.dumps(payload.get("protected") or [])))
    con.commit()
    return {"ok": True, "node": name}


def nodes(con: sqlite3.Connection, now: float, cfg: dict) -> list[dict]:
    out = []
    for r in con.execute("SELECT * FROM nodes ORDER BY name"):
        d = dict(r)
        d["fresh"] = (now - float(d.get("ts") or 0)) <= cfg["stale_after_s"]
        for k in ("capabilities", "warm_repos", "protected"):
            try:
                d[k] = json.loads(d.get(k) or "[]")
            except Exception:
                d[k] = []
        out.append(d)
    return out


def _network_map(path: Path | None = None) -> dict:
    try:
        import yaml
        data = yaml.safe_load(Path(path or NETWORK_MAP).read_text()) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def ingest_peers(con: sqlite3.Connection, cfg: dict | None = None, *,
                 peers_dir: Path | None = None,
                 local_hb: Path | None = None,
                 network_map: dict | None = None) -> int:
    """Load the existing peer health files (pushed over SSH) into the registry.

    This avoids opening a new port on the FIPS mesh: node-f already receives
    `<node>.health.json` from every node via the fleet heartbeat push.
    """
    cfg = cfg or load_config()
    nm = network_map if network_map is not None else _network_map()
    pdir = Path(peers_dir or PEERS)
    files = sorted(pdir.glob("*.health.json")) if pdir.exists() else []
    local = Path(local_hb or (BOT / "fleet_heartbeat.json"))
    if local.exists():
        files.append(local)
    count = 0
    for f in files:
        try:
            d = json.loads(Path(f).read_text())
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        node = str(d.get("node") or "").strip()
        if not node:
            continue
        fit = d.get("fit") if isinstance(d.get("fit"), dict) else {}
        caps = []
        for key in ("capabilities", "languages", "prefer_classes"):
            val = fit.get(key)
            if isinstance(val, list):
                caps.extend(str(x) for x in val)
        protected = (["coordinator"]
                     if node in [str(x) for x in (cfg.get("protected_nodes") or [])]
                     else [str(x) for x in (d.get("protected") or [])])
        payload = {
            "node": node,
            "ts": float(d.get("ts") or Path(f).stat().st_mtime),
            "network": nm.get(node) or d.get("network") or "metered",
            "cpu": int(d.get("nproc") or d.get("cpu") or 1),
            "load1": float(d.get("load1") or 0),
            "mem_available_mb": int(d.get("mem_available_mb") or 0),
            "disk_free_gb": int(float(d.get("disk_free_gb") or 0)),
            "running": int(d.get("hermes_workers") or d.get("running") or 0),
            "cap": int(d.get("fleet_cap") or fit.get("max_workers")
                       or fit.get("fleet_max_workers")
                       or cfg.get("max_running_default", 2)),
            "capabilities": sorted(set(caps)),
            "warm_repos": fit.get("repos") if isinstance(fit.get("repos"), list) else [],
            "protected": protected,
        }
        try:
            upsert_node(con, payload)
            count += 1
        except Exception:
            continue
    return count


def chain_for_board(board: str, task_id: str, *,
                    board_root: Path | None = None,
                    max_tasks: int = 20) -> dict:
    """Active weakly-connected component (ready/running/blocked) around a task."""
    db = Path(board_root or KANBAN_ROOT) / board / "kanban.db"
    if not db.exists():
        return {"error": "no_board", "board": board}
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        tasks = {r["id"]: dict(r) for r in con.execute(
            "SELECT id,title,status,priority,assignee,workspace_path,"
            "created_at FROM tasks")}
        links = [(r[0], r[1]) for r in con.execute(
            "SELECT parent_id,child_id FROM task_links")]
        con.close()
    except Exception as exc:  # noqa: BLE001
        return {"error": "board_read", "detail": str(exc)[:200]}
    if task_id not in tasks:
        return {"error": "no_task", "task_id": task_id}
    if tasks[task_id]["status"] not in ACTIVE:
        return {"error": "not_active", "status": tasks[task_id]["status"]}
    active = {t for t, v in tasks.items() if v["status"] in ACTIVE}
    parent = {t: t for t in active}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for a, b in links:
        if a in active and b in active:
            union(a, b)
    root = find(task_id)
    ids = sorted([t for t in active if find(t) == root])
    if len(ids) > int(max_tasks):
        return {"error": "chain_too_large", "size": len(ids),
                "task_ids": ids[:max_tasks]}
    return {"board": board, "root": root, "task_ids": ids,
            "tasks": [tasks[t] for t in ids]}


def place(con: sqlite3.Connection, req: dict,
          cfg: dict | None = None, now: float | None = None,
          board_root: Path | None = None) -> dict:
    cfg = cfg or load_config()
    now = now or time.time()
    board, task_id = str(req.get("board") or ""), str(req.get("task_id") or "")
    if not board or not task_id:
        return {"decision": "error", "reason": "board and task_id required"}
    chain = None
    provided = req.get("chain") if isinstance(req.get("chain"), dict) else None
    if provided and provided.get("task_ids"):
        ids = [str(x) for x in provided["task_ids"]]
        if task_id not in ids:
            return {"decision": "wait", "reason": "task_not_in_chain"}
        if len(ids) > int(cfg["max_chain_tasks"]):
            return {"decision": "wait", "reason": "chain_too_large",
                    "size": len(ids)}
        chain = {"board": board, "root": str(provided.get("root") or task_id),
                 "task_ids": ids, "tasks": provided.get("tasks") or []}
    else:
        chain = chain_for_board(board, task_id, board_root=board_root,
                                max_tasks=int(cfg["max_chain_tasks"]))
    if chain.get("error"):
        return {"decision": "wait", "reason": chain["error"], "chain": chain}
    chain_id = f"{board}/{chain['root']}"
    existing = con.execute(
        "SELECT * FROM leases WHERE chain_id=? AND status='active' "
        "ORDER BY created DESC LIMIT 1", (chain_id,)).fetchone()
    if existing:
        d = dict(existing)
        if float(d.get("expires") or 0) > now:
            d["reused"] = True
            return {"decision": "lease", "lease": d}
        con.execute("UPDATE leases SET status='expired' WHERE id=?",
                    (d["id"],))
        con.commit()
    tokens = int(req.get("tokens") or 0)
    disk_gb = float(req.get("disk_gb") or cfg["default_disk_gb"])
    mem_mb = float(req.get("mem_mb") or cfg["default_mem_mb"])
    want_net = str(req.get("network") or "auto")
    affinity = str(req.get("affinity") or "")
    requires = set(req.get("requires") or [])
    candidates = []
    repo = str(req.get("repo") or "")
    eligible = set(cfg.get("eligible_nodes") or [])
    for n in nodes(con, now, cfg):
        if not n["fresh"]:
            continue
        if eligible and n["name"] not in eligible:
            continue
        if n["disk_free_gb"] - cfg["disk_reserve_gb"] < disk_gb:
            continue
        if n["mem_available_mb"] < max(mem_mb, cfg["min_mem_mb"]):
            continue
        cap = int(n["cap"] or 0)
        if cap <= 0 or int(n["running"]) >= cap:
            continue
        if want_net == "unmetered" and n["network"] != "unmetered":
            continue
        if requires and not requires.issubset(set(n["capabilities"])):
            continue
        if "coordinator" in (n["protected"] or []) and not req.get("allow_coordinator"):
            continue
        # A repo task needs a warm checkout; never send it cold to a node with
        # a known warm set that lacks it (it would clone into a tiny disk).
        if (repo and (n["warm_repos"] or [])
                and repo not in n["warm_repos"]
                and not req.get("allow_cold")):
            continue
        headroom = (0.4 * min(1.0, n["mem_available_mb"] / 4096.0) +
                    0.2 * min(1.0, n["disk_free_gb"] / 100.0) +
                    0.4 * (1.0 - (int(n["running"]) / cap)))
        score = headroom
        if tokens >= int(cfg["token_heavy_threshold"]):
            if n["network"] == "unmetered":
                score += cfg["unmetered_bonus"]
            else:
                score -= cfg["metered_penalty"]
        if affinity and n["name"] == affinity:
            score += cfg["affinity_bonus"]
        if repo and repo not in (n["warm_repos"] or []):
            score -= cfg["setup_penalty"]
        candidates.append({"node": n["name"], "score": round(score, 4),
                           "network": n["network"],
                           "running": n["running"], "cap": cap,
                           "mem_available_mb": n["mem_available_mb"],
                           "disk_free_gb": n["disk_free_gb"]})
    candidates.sort(key=lambda x: (-x["score"], x["node"]))
    if not candidates:
        con.execute("INSERT INTO decisions(ts,board,task_id,chosen,reason,candidates) "
                    "VALUES(?,?,?,?,?,?)",
                    (now, board, task_id, "", "no_eligible_node",
                     json.dumps(candidates)))
        con.commit()
        return {"decision": "wait", "reason": "no eligible node",
                "chain": chain, "candidates": candidates}
    best = candidates[0]
    lease = {
        "id": "lease-" + uuid.uuid4().hex[:12], "chain_id": chain_id,
        "board": board, "task_ids": chain["task_ids"], "node": best["node"],
        "epoch": epoch(con), "created": now,
        "expires": now + float(req.get("ttl_s") or cfg["lease_ttl_s"]),
        "status": "active", "requirements": req,
    }
    con.execute("INSERT INTO leases(id,chain_id,board,task_ids,node,epoch,"
                "created,expires,status,requirements) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (lease["id"], lease["chain_id"], lease["board"],
                 json.dumps(lease["task_ids"]), lease["node"], lease["epoch"],
                 lease["created"], lease["expires"], "active",
                 json.dumps(req, default=str)))
    con.execute("INSERT INTO decisions(ts,board,task_id,chosen,reason,candidates) "
                "VALUES(?,?,?,?,?,?)",
                (now, board, task_id, best["node"], "placed",
                 json.dumps(candidates)))
    con.commit()
    return {"decision": "lease", "lease": lease, "chain": chain,
            "candidates": candidates}


def renew(con: sqlite3.Connection, lease_id: str, ttl_s: float | None = None,
          now: float | None = None, cfg: dict | None = None) -> dict:
    cfg = cfg or load_config()
    now = now or time.time()
    row = con.execute("SELECT * FROM leases WHERE id=?", (lease_id,)).fetchone()
    if not row:
        return {"ok": False, "reason": "not_found"}
    d = dict(row)
    if d["status"] != "active":
        return {"ok": False, "reason": d["status"]}
    expires = now + float(ttl_s or cfg["lease_ttl_s"])
    con.execute("UPDATE leases SET expires=? WHERE id=?", (expires, lease_id))
    con.commit()
    d["expires"] = expires
    return {"ok": True, "lease": d}


def release(con: sqlite3.Connection, lease_id: str) -> dict:
    con.execute("UPDATE leases SET status='released' WHERE id=? AND status='active'",
                (lease_id,))
    con.commit()
    return {"ok": True, "lease_id": lease_id}


def expire(con: sqlite3.Connection, now: float | None = None) -> int:
    now = now or time.time()
    cur = con.execute("UPDATE leases SET status='expired' "
                      "WHERE status='active' AND expires < ?", (now,))
    con.commit()
    return cur.rowcount


def status(con: sqlite3.Connection, cfg: dict | None = None) -> dict:
    cfg = cfg or load_config()
    now = time.time()
    expire(con, now)
    return {"epoch": epoch(con), "now": now,
            "nodes": nodes(con, now, cfg),
            "leases": [dict(r) for r in con.execute(
                "SELECT * FROM leases WHERE status='active' ORDER BY created DESC")]}


class Handler(BaseHTTPRequestHandler):
    server_version = "fleet-coordinator/1.0"
    con: sqlite3.Connection
    cfg: dict

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            data = json.loads(raw or b"{}")
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _cfg(self) -> dict:
        try:
            return load_config()
        except Exception:
            return self.cfg

    def do_GET(self):  # noqa: N802
        if self.path == "/health":
            return self._json(200, {"ok": True})
        if self.path == "/v1/status":
            return self._json(200, status(self.con, self._cfg()))
        return self._json(404, {"error": "not_found"})

    def do_POST(self):  # noqa: N802
        body = self._body()
        if self.path == "/v1/heartbeat":
            try:
                return self._json(200, upsert_node(self.con, body))
            except Exception as exc:  # noqa: BLE001
                return self._json(400, {"error": str(exc)[:200]})
        if self.path == "/v1/lease":
            return self._json(200, place(self.con, body, self._cfg()))
        if self.path == "/v1/promote":
            return self._json(200, {"ok": True,
                                    "epoch": bump_epoch(self.con)})
        if self.path.startswith("/v1/lease/") and self.path.endswith("/renew"):
            lid = self.path.split("/")[3]
            return self._json(200, renew(self.con, lid, cfg=self._cfg()))
        if self.path.startswith("/v1/lease/") and self.path.endswith("/release"):
            lid = self.path.split("/")[3]
            return self._json(200, release(self.con, lid))
        return self._json(404, {"error": "not_found"})

    def log_message(self, fmt, *args):  # noqa: A003
        sys.stderr.write("[coordinator] " + (fmt % args) + "\n")


class _DualStackServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6

    def server_bind(self):
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except Exception:
            pass
        super().server_bind()


def serve(host: str, port: int, db: Path | None = None) -> None:
    con = connect(db)
    Handler.con = con
    Handler.cfg = load_config()
    server_cls = _DualStackServer if ":" in host else ThreadingHTTPServer
    srv = server_cls((host, int(port)), Handler)
    print(f"[coordinator] listening on {host}:{port} db={db or DB}", flush=True)
    srv.serve_forever()


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Fleet coordinator (thin control plane)")
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--ingest-peers", action="store_true")
    ap.add_argument("--promote", action="store_true")
    ap.add_argument("--host", default="::")
    ap.add_argument("--port", type=int, default=9100)
    ap.add_argument("--db", default=str(DB))
    args = ap.parse_args(argv)
    if args.serve:
        serve(args.host, args.port, Path(args.db))
        return 0
    con = connect(Path(args.db))
    if args.ingest_peers:
        n = ingest_peers(con, load_config())
        print(json.dumps({"ok": True, "nodes": n}, indent=1))
        return 0
    if args.promote:
        print(json.dumps({"epoch": bump_epoch(con)}, indent=1))
        return 0
    print(json.dumps(status(con), indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
