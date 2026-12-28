"""Tests for the thin fleet coordinator (placement + chain leases)."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "fleet"))

import fleet_coordinator as fc  # noqa: E402

NOW = 10_000.0


def _board(tmp_path):
    d = tmp_path / "boards" / "b"
    d.mkdir(parents=True)
    con = sqlite3.connect(d / "kanban.db")
    con.execute("""CREATE TABLE tasks (
        id TEXT PRIMARY KEY, title TEXT, status TEXT, priority INTEGER,
        urgency TEXT, assignee TEXT, workspace_path TEXT, created_at REAL)""")
    con.execute("CREATE TABLE task_links (parent_id TEXT, child_id TEXT)")
    con.executemany("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?)", [
        ("t1", "root", "ready", 1, "now", "worker-base", None, 1),
        ("t2", "child", "blocked", 1, "now", "worker-base", None, 2),
        ("t3", "done parent", "done", 1, "now", "worker-base", None, 3),
        ("t4", "disk task", "ready", 1, "now", "worker-base", None, 4),
    ])
    con.executemany("INSERT INTO task_links VALUES (?,?)",
                    [("t1", "t2"), ("t3", "t1")])
    con.commit()
    con.close()


def _nodes(con):
    for name, net, mem, disk, running, cap in (
            ("node-f", "metered", 4096, 126, 2, 2),
            ("node-c", "unmetered", 12000, 18, 0, 2),
            ("node-g", "metered", 6200, 62, 0, 2)):
        fc.upsert_node(con, {"node": name, "ts": NOW, "network": net,
                             "cpu": 4, "load1": 0.2,
                             "mem_available_mb": mem, "disk_free_gb": disk,
                             "running": running, "cap": cap,
                             "capabilities": ["heavy"],
                             "warm_repos": ["repo"] if name == "node-f" else [],
                             "protected": ["coordinator"] if name == "node-f" else []})


def test_chain_is_active_component(tmp_path):
    _board(tmp_path)
    chain = fc.chain_for_board("b", "t1", board_root=tmp_path / "boards")
    assert set(chain["task_ids"]) == {"t1", "t2"}  # t3 is done, excluded


def test_token_heavy_prefers_unmetered(tmp_path):
    _board(tmp_path)
    con = fc.connect(tmp_path / "c.db")
    _nodes(con)
    out = fc.place(con, {"board": "b", "task_id": "t1", "tokens": 50000,
                         "repo": "repo"}, fc.DEFAULTS, now=NOW,
                   board_root=tmp_path / "boards")
    assert out["decision"] == "lease"
    assert out["lease"]["node"] == "node-c"
    # idempotent: the same chain reuses the active lease
    again = fc.place(con, {"board": "b", "task_id": "t1", "tokens": 50000},
                     fc.DEFAULTS, now=NOW, board_root=tmp_path / "boards")
    assert again["lease"]["id"] == out["lease"]["id"]
    assert again["lease"].get("reused") is True


def test_disk_heavy_with_affinity_picks_node-g(tmp_path):
    _board(tmp_path)
    con = fc.connect(tmp_path / "c.db")
    _nodes(con)
    out = fc.place(con, {"board": "b", "task_id": "t4", "disk_gb": 50,
                         "tokens": 0, "affinity": "node-g"},
                   fc.DEFAULTS, now=NOW, board_root=tmp_path / "boards")
    assert out["decision"] == "lease"
    assert out["lease"]["node"] == "node-g"


def test_coordinator_node_is_protected(tmp_path):
    _board(tmp_path)
    con = fc.connect(tmp_path / "c.db")
    _nodes(con)
    # node-f is the only node with 10 GB+ disk headroom here? It is protected,
    # and node-c/node-g are eligible, so it must not be chosen.
    out = fc.place(con, {"board": "b", "task_id": "t1", "tokens": 90000},
                   fc.DEFAULTS, now=NOW, board_root=tmp_path / "boards")
    assert out["lease"]["node"] != "node-f"


def test_promote_fences_active_leases(tmp_path):
    _board(tmp_path)
    con = fc.connect(tmp_path / "c.db")
    _nodes(con)
    out = fc.place(con, {"board": "b", "task_id": "t1", "tokens": 1000},
                   fc.DEFAULTS, now=NOW, board_root=tmp_path / "boards")
    assert out["decision"] == "lease"
    assert fc.bump_epoch(con) == 2
    st = fc.status(con, fc.DEFAULTS)
    assert st["epoch"] == 2
    assert st["leases"] == []


def test_renew_release(tmp_path):
    _board(tmp_path)
    con = fc.connect(tmp_path / "c.db")
    _nodes(con)
    out = fc.place(con, {"board": "b", "task_id": "t1", "tokens": 1000},
                   fc.DEFAULTS, now=NOW, board_root=tmp_path / "boards")
    lid = out["lease"]["id"]
    assert fc.renew(con, lid, ttl_s=100, now=NOW + 10, cfg=fc.DEFAULTS)["ok"]
    assert fc.release(con, lid)["ok"]
    assert fc.status(con, fc.DEFAULTS)["leases"] == []


def test_ingest_peers(tmp_path):
    peers = tmp_path / "peers"
    peers.mkdir()
    (peers / "n1.health.json").write_text(json.dumps({
        "node": "n1", "ts": NOW, "nproc": 4, "load1": 0.2,
        "mem_available_mb": 8000, "disk_free_gb": 50,
        "hermes_workers": 0, "fleet_cap": 2,
        "fit": {"repos": ["r"], "capabilities": ["gpu"]}}))
    local = tmp_path / "local.json"
    local.write_text(json.dumps({
        "node": "n2", "ts": NOW, "nproc": 8, "mem_available_mb": 4000,
        "disk_free_gb": 100, "hermes_workers": 0, "fleet_cap": 2, "fit": {}}))
    con = fc.connect(tmp_path / "c.db")
    cfg = dict(fc.DEFAULTS, protected_nodes=["n2"])
    assert fc.ingest_peers(con, cfg, peers_dir=peers, local_hb=local,
                           network_map={"n1": "unmetered", "n2": "metered"}) == 2
    got = {n["name"]: n for n in fc.nodes(con, NOW, cfg)}
    assert got["n1"]["network"] == "unmetered"
    assert got["n1"]["cap"] == 2
    assert "r" in got["n1"]["warm_repos"]
    assert "gpu" in got["n1"]["capabilities"]
    assert "coordinator" in got["n2"]["protected"]


def test_place_accepts_a_provided_chain(tmp_path):
    """The node sends its live chain; the coordinator need not read the board."""
    con = fc.connect(tmp_path / "c.db")
    _nodes(con)
    out = fc.place(con, {"board": "remote-board", "task_id": "t1",
                         "tokens": 1000,
                         "chain": {"root": "t1", "task_ids": ["t1", "t2"]}},
                   fc.DEFAULTS, now=NOW,
                   board_root=tmp_path / "no-such-boards")
    assert out["decision"] == "lease"
    assert out["lease"]["chain_id"] == "remote-board/t1"
    assert set(out["lease"]["task_ids"]) == {"t1", "t2"}


def test_eligible_nodes_filter(tmp_path):
    _board(tmp_path)
    con = fc.connect(tmp_path / "c.db")
    _nodes(con)
    cfg = dict(fc.DEFAULTS, eligible_nodes=["node-g"])
    out = fc.place(con, {"board": "b", "task_id": "t1", "tokens": 1000},
                   cfg, now=NOW, board_root=tmp_path / "boards")
    assert out["lease"]["node"] == "node-g"


def test_repo_requires_a_warm_checkout(tmp_path):
    _board(tmp_path)
    con = fc.connect(tmp_path / "c.db")
    _nodes(con)
    # node-f has repo but is protected; node-g/nvme have an empty warm set (unknown)
    # so they remain eligible. Give node-g a warm set that lacks the repo.
    con.execute("UPDATE nodes SET warm_repos=? WHERE name='node-g'",
                (json.dumps(["other"]),))
    con.commit()
    out = fc.place(con, {"board": "b", "task_id": "t1", "tokens": 50000,
                         "repo": "repo"}, fc.DEFAULTS, now=NOW,
                   board_root=tmp_path / "boards")
    assert out["decision"] == "lease"
    assert out["lease"]["node"] == "node-c"


def test_chain_tolerates_missing_urgency_column(tmp_path):
    d = tmp_path / "boards" / "new"
    d.mkdir(parents=True)
    con = sqlite3.connect(d / "kanban.db")
    con.execute("""CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT,
        status TEXT, priority INTEGER, assignee TEXT, workspace_path TEXT,
        created_at REAL)""")
    con.execute("CREATE TABLE task_links (parent_id TEXT, child_id TEXT)")
    con.executemany("INSERT INTO tasks VALUES (?,?,?,?,?,?,?)", [
        ("t1", "root", "ready", 1, "worker-base", None, 1),
        ("t2", "child", "blocked", 1, "worker-base", None, 2)])
    con.execute("INSERT INTO task_links VALUES ('t1','t2')")
    con.commit(); con.close()
    chain = fc.chain_for_board("new", "t1", board_root=tmp_path / "boards")
    assert set(chain["task_ids"]) == {"t1", "t2"}
