#!/usr/bin/env python3
"""FR-A live verification: glm-5.3 must fail over VERBATIM (kanban t_d34d769c).

Claim under test
----------------
When the z.ai keys ('ours', 'friend') are unhealthy, a `model=glm-5.3` request
must fail over to an ollama/opencode_go lane and the response `"model"` field
must be verbatim `glm-5.3`.  Any `glm-5.2` in that response means the FR-A fix
(commit 1d0e9cf "serve glm-5.3 verbatim on Ollama Cloud, drop 5.2 downgrade")
is incomplete.

Why the injection uses the flag files, not only the sqlite table
----------------------------------------------------------------
`key_health` in `zai_usage.db` is a WRITE-ONLY MIRROR of the in-memory
`zai_proxy._zai_key_health` dict (`_log_key_health` upserts memory -> DB).
The authoritative routing gate is, in order:

  1. `~/.hermes/bot/.key_disabled_<name>` flag file  (checked FIRST)
  2. the in-memory `_zai_key_health` dict, read via `_is_key_healthy()`

Nothing in the live tree reads `key_health` back to gate routing (only
`scripts/lane_wiring_audit.py` reads it for reporting).  So an `UPDATE
key_health SET healthy=0` is a NO-OP for routing; the test injects at the real
gate (flag files) and also performs the sqlite write, so both are evidenced.

The `WHERE key_name LIKE 'zai%'` scope from the task body matches ZERO rows —
the rows are named `ours` / `friend`.  This script scopes explicitly by name.

Restore is guaranteed: every mutation is undone in `finally`, and the flag
files additionally carry a `.meta` expiry so no manual intervention is needed
even if this process is killed.

Usage:
    python3 scripts/verify_fra_glm53_failover.py [--out DIR]
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HOME = Path.home()
BOT = HOME / ".hermes" / "bot"
USAGE_DB = BOT / "zai_usage.db"
PROXY = os.environ.get("ZAI_PROXY_URL", "http://127.0.0.1:9099")
KEYS = ("ours", "friend")
MODEL = "glm-5.3"
PAYLOAD = json.dumps({
    "model": MODEL,
    "messages": [{"role": "user", "content": "hi"}],
    "max_tokens": 5,
    "stream": False,
}).encode()
FLAG_TTL_SECONDS = 600


PROBES_PER_PHASE = 3
OLLAMA_BASE = "https://ollama.com/v1"
OPENCODE_GO_BASE = "https://opencode.ai/zen/go/v1"


# ── helpers ─────────────────────────────────────────────────────────────────

def _post(body: bytes, timeout: int = 90) -> dict:
    """POST a chat completion to the live proxy; capture status/headers/body."""
    req = urllib.request.Request(
        f"{PROXY}/v1/chat/completions", data=body, method="POST",
        headers={"Content-Type": "application/json"})
    out = {"ts": time.time(), "request": json.loads(body)}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            out["status"] = resp.status
            out["x_provider"] = resp.headers.get("X-Provider")
    except urllib.error.HTTPError as e:
        raw = e.read()
        out["status"] = e.code
        out["x_provider"] = e.headers.get("X-Provider")
    except Exception as e:  # connection refused / timeout
        out["status"] = None
        out["error"] = f"{type(e).__name__}: {e}"
        return out
    out["body_raw"] = raw.decode("utf-8", "replace")[:4000]
    try:
        parsed = json.loads(raw)
    except Exception:
        parsed = {}
    out["error_body"] = "error" in parsed
    out["response_model"] = parsed.get("model")
    # A SERVED response is a 200 with a completion body.  A 503 "all providers
    # exhausted" body also carries a "model" field (it echoes the REQUEST) —
    # counting that as a pass would be a false positive, so require 200 +
    # non-error body.
    out["served"] = bool(out.get("status") == 200 and not out.get("error_body"))
    out["model_verbatim_glm53"] = bool(
        out["served"] and parsed.get("model") == MODEL)
    out["glm52_leak"] = "glm-5.2" in out["body_raw"]
    return out


def _zai_in_candidates(curl: dict) -> bool:
    """True when either z.ai key was actually dialed for this request."""
    try:
        tried = json.loads(curl.get("body_raw", "{}")).get("candidates_tried") or []
    except Exception:
        return False
    return any(k in tried for k in KEYS)


def _phase(probes: int = PROBES_PER_PHASE) -> dict:
    """Run N back-to-back probes and aggregate (candidate lists are
    nondeterministic run-to-run because of per-key backoff timers, so a single
    probe cannot discriminate; the z.ai-appearance RATE can)."""
    curls = [_post(PAYLOAD) for _ in range(probes)]
    return {
        "n_probes": len(curls),
        "n_served_200": sum(1 for c in curls if c.get("served")),
        "n_verbatim_glm53_200": sum(1 for c in curls if c.get("model_verbatim_glm53")),
        "n_glm52_leak": sum(1 for c in curls if c.get("glm52_leak")),
        "n_zai_key_dialed": sum(1 for c in curls if _zai_in_candidates(c)),
        "statuses": [c.get("status") for c in curls],
        "candidates_tried": [
            json.loads(c["body_raw"]).get("candidates_tried")
            if c.get("body_raw", "").startswith("{") else None for c in curls],
        "curl_examples": [_wire_report(c) for c in curls],
    }


def _env_key(name: str) -> str:
    """Read a key from the manager .env without ever printing it."""
    for ep in (HOME / ".hermes/profiles/manager/.env", HOME / ".hermes/.env",
               HOME / ".hermes/bot/.env"):
        if not ep.exists():
            continue
        for line in ep.read_text(errors="ignore").splitlines():
            line = line.strip()
            if line.startswith(f"{name}="):
                return line.split("=", 1)[1].split("#")[0].strip().strip("'\"")
    # ADR-020 fallback: OpenBao providers
    try:
        import sys as _s
        _s.path.insert(0, str(HOME / '.hermes/scripts'))
        import fleet_secret as _fs
        _v = _fs.get_secret('providers').get(name, '')
        if _v:
            return str(_v)
    except Exception:
        pass
    return ""


def _lane_probe(base: str, key_env: str, model: str = MODEL) -> dict:
    """Direct upstream probe of a failover lane: is it CAPABLE right now?

    This is the evidence that decides whether the FR-A end-to-end assertion is
    even executable: a lane at 429/402 cannot return a 200 for glm-5.3 no
    matter what the router does.
    """
    key = _env_key(key_env)
    out: dict = {"base": base, "key_present": bool(key), "model": model}
    if not key:
        out["status"] = None
        out["note"] = "no key loaded"
        return out
    req = urllib.request.Request(
        f"{base}/chat/completions", data=PAYLOAD, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            out["status"] = r.status
    except urllib.error.HTTPError as e:
        raw = e.read()
        out["status"] = e.code
    except Exception as e:
        out["status"] = None
        out["error"] = f"{type(e).__name__}: {e}"
        return out
    out["body"] = raw.decode("utf-8", "replace")[:600]
    try:
        out["response_model"] = json.loads(raw).get("model")
    except Exception:
        out["response_model"] = None
    return out


def _quota() -> dict:
    try:
        with urllib.request.urlopen(f"{PROXY}/quota", timeout=20) as r:
            return json.loads(r.read())
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def _proc_uptime() -> dict:
    try:
        r = subprocess.run(["systemctl", "--user", "show", "zai-proxy",
                            "-p", "ActiveState", "-p", "MainPID",
                            "-p", "ExecMainStartTimestamp"],
                           capture_output=True, text=True, timeout=15)
        return dict(line.split("=", 1) for line in r.stdout.strip().splitlines())
    except Exception as e:
        return {"error": str(e)}


def _rows(conn: sqlite3.Connection) -> dict:
    """Full literal backup of the key_health rows for the scoped keys."""
    cur = conn.execute(
        "SELECT key_name, healthy, failure_count, last_failure_ts, "
        "last_error_type, backoff_until, disabled_manually, backoff_seconds, "
        "updated_ts FROM key_health WHERE key_name IN (?,?)", KEYS)
    cols = [d[0] for d in cur.description]
    return {r[0]: dict(zip(cols, r)) for r in cur.fetchall()}


def _restore_rows(conn: sqlite3.Connection, backup: dict) -> None:
    for name, row in backup.items():
        conn.execute(
            "UPDATE key_health SET healthy=?, failure_count=?, "
            "last_failure_ts=?, last_error_type=?, backoff_until=?, "
            "disabled_manually=?, backoff_seconds=?, updated_ts=? "
            "WHERE key_name=?",
            (row["healthy"], row["failure_count"], row["last_failure_ts"],
             row["last_error_type"], row["backoff_until"],
             row["disabled_manually"], row["backoff_seconds"],
             row["updated_ts"], name))
    conn.commit()


def _flag_path(name: str) -> Path:
    return BOT / f".key_disabled_{name}"


def _inject_flags() -> list[str]:
    """Place the operator-canonical manual-disable flags (the real gate).

    placed_by=auto + expiry so (a) availability monitors do not treat this as a
    permanent operator exclusion and (b) the flag self-documents its TTL.
    """
    placed = []
    for name in KEYS:
        p = _flag_path(name)
        if p.exists():          # pre-existing operator state — do not touch
            continue
        p.write_text("")
        meta = p.with_name(p.name + ".meta")
        meta.write_text(json.dumps({
            "placed_by": "auto",
            "placed_at": time.time(),
            "reason": f"FR-A verification injection (kanban t_d34d769c)",
            "expiry": time.time() + FLAG_TTL_SECONDS,
        }))
        placed.append(name)
    return placed


def _remove_flags() -> list[str]:
    removed = []
    for name in KEYS:
        p = _flag_path(name)
        meta = p.with_name(p.name + ".meta")
        if p.exists():
            p.unlink()
            removed.append(name)
        if meta.exists():
            try:
                by = json.loads(meta.read_text()).get("placed_by")
            except Exception:
                by = None
            meta.unlink()
    return removed


def _wire_report(curl: dict) -> dict:
    """Compact, human-readable evidence slice for a single curl."""
    tried = None
    try:
        tried = json.loads(curl.get("body_raw", "{}")).get("candidates_tried")
    except Exception:
        pass
    return {
        "ts": curl.get("ts"),
        "status": curl.get("status"),
        "x_provider": curl.get("x_provider"),
        "served": curl.get("served"),
        "response_model": curl.get("response_model"),
        "model_verbatim_glm53": curl.get("model_verbatim_glm53"),
        "glm52_leak": curl.get("glm52_leak"),
        "candidates_tried": tried,
        "body": curl.get("body_raw"),
    }


def _translation_assertions() -> dict:
    """Runtime (not static-read) proof of the FR-A translation property in the
    LIVE tree: for every failover lane the router would fall back to, the model
    the lane is handed for `glm-5.3` must be the string `glm-5.3`.

    Runs in a SUBPROCESS so importing zai_proxy (which starts threads and may
    touch state files) cannot perturb this verification process.
    """
    code = r"""
import json, sys
sys.path.insert(0, "/home/fleet/.hermes/bot")
import flat_router as fr, zai_proxy as zp
out = {"lanes": {}, "select_provider_glm53": None}
for prov in ("ollama_cloud", "ollama_cloud_2",
             "ollama_cloud_4", "opencode_go"):
    out["lanes"][prov] = {
        "in_provider_models_registry": "glm-5.3" in fr.PROVIDER_MODELS.get(prov, set()),
        "static_rewrite_entry": zp._PROVIDER_MODEL_NAMES.get(prov, {}).get("glm-5.3"),
        "resolved_at_dispatch": fr._resolve_model_for_provider(prov, "glm-5.3"),
    }
try:
    out["select_provider_glm53"] = [c.name for c in fr.select_provider("glm-5.3")]
except Exception as e:
    out["select_provider_glm53"] = f"{type(e).__name__}: {e}"
print("@@JSON@@" + json.dumps(out))
"""
    try:
        r = subprocess.run([sys.executable, "-c", code], capture_output=True,
                           text=True, timeout=180)
        line = [l for l in r.stdout.splitlines() if l.startswith("@@JSON@@")]
        if not line:
            return {"error": "no JSON line", "stderr": r.stderr[-400:]}
        data = json.loads(line[-1][len("@@JSON@@"):])
        data["all_lanes_verbatim"] = all(
            v["resolved_at_dispatch"] == "glm-5.3"
            for v in data["lanes"].values())
        return data
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


# ── main ────────────────────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(Path.cwd()))
    ap.add_argument("--probes", type=int, default=PROBES_PER_PHASE)
    args = ap.parse_args()
    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)

    rep: dict = {"started": time.time(), "proxy": PROXY, "model": MODEL,
                 "keys": list(KEYS), "service": _proc_uptime()}
    conn = sqlite3.connect(str(USAGE_DB), timeout=30)
    backup: dict = {}
    flags_placed: list[str] = []
    try:
        rep["key_health_before"] = backup = _rows(conn)
        rep["quota_before"] = _quota()

        # ── step 1: BASELINE (unmodified live state) ────────────────────────
        rep["baseline"] = _phase(args.probes)

        # ── step 2: sqlite-only "injection" (mirror write) ─────────────────
        # Prove/refute that the task's prescribed write has any routing effect.
        conn.execute("UPDATE key_health SET healthy=0 WHERE key_name IN (?,?)",
                     KEYS)
        conn.commit()
        rep["key_health_after_sql_only"] = _rows(conn)
        rep["sql_only"] = _phase(args.probes)

        # ── step 3: REAL injection at the routing gate ─────────────────────
        flags_placed = _inject_flags()
        rep["flags_placed"] = flags_placed
        rep["injected"] = _phase(args.probes)

        # ── step 4: DIRECT upstream lane probes (is FR-A executable?) ──────
        rep["lane_probes"] = {
            "ollama_cloud_key1": _lane_probe(OLLAMA_BASE, "OLLAMA_CLOUD_API_KEY"),
            "opencode_go": _lane_probe(OPENCODE_GO_BASE, "OPENCODE_GO_API_KEY"),
        }

        # ── step 5: RESTORE ────────────────────────────────────────────────
        rep["flags_removed"] = _remove_flags()
        _restore_rows(conn, backup)
        rep["key_health_after_restore"] = _rows(conn)
        rep["rows_restored_exactly"] = (rep["key_health_after_restore"] == backup)
        rep["quota_after_restore"] = _quota()

        # ── step 6: post-restore liveness (a model a live lane CAN serve) ──
        live = json.dumps({"model": "deepseek/deepseek-flash",
                           "messages": [{"role": "user", "content": "hi"}],
                           "max_tokens": 5, "stream": False}).encode()
        rep["post_restore_curl"] = c = _post(live)
        rep["post_restore"] = _wire_report(c)

        rep["flags_left_behind"] = [str(_flag_path(n)) for n in KEYS
                                    if _flag_path(n).exists()]
    finally:
        if flags_placed:
            _remove_flags()
        if backup:
            try:
                _restore_rows(conn, backup)
            except Exception as e:
                print(f"[RESTORE-FAIL] {e}", file=sys.stderr)
        conn.close()

    rep["finished"] = time.time()
    verdict = _verdict(rep)
    rep["verdict"] = verdict
    (outdir / "fra_report.json").write_text(json.dumps(rep, indent=2))
    print(_render(rep))
    return 0 if verdict["fr_a_verified"] else 2


def _verdict(rep: dict) -> dict:
    base = rep.get("baseline", {})
    sql = rep.get("sql_only", {})
    inj = rep.get("injected", {})
    lp = rep.get("lane_probes", {})
    lanes_dead = {
        name: {"status": p.get("status"), "body": (p.get("body") or "")[:200]}
        for name, p in lp.items()}
    failover_reached = {
        "injected_dialed_ollama_or_opencode": bool(inj.get("n_zai_key_dialed") == 0),
    }
    return {
        # The ONLY thing that counts: a 200 completion whose model is exactly
        # glm-5.3 while the z.ai keys are injected unhealthy.
        "fr_a_verified": bool(inj.get("n_verbatim_glm53_200", 0) > 0),
        "injected_probes": inj.get("n_probes"),
        "injected_200": inj.get("n_served_200"),
        "injected_verbatim_glm53_200": inj.get("n_verbatim_glm53_200"),
        "injected_statuses": inj.get("statuses"),
        "glm52_leak_anywhere": bool(
            base.get("n_glm52_leak", 0) or sql.get("n_glm52_leak", 0)
            or inj.get("n_glm52_leak", 0)),
        "zai_dialed_before_injection": f"{base.get('n_zai_key_dialed')}/{base.get('n_probes')}",
        "zai_dialed_after_sqlite_write": f"{sql.get('n_zai_key_dialed')}/{sql.get('n_probes')}",
        "zai_dialed_after_flag_injection": f"{inj.get('n_zai_key_dialed')}/{inj.get('n_probes')}",
        "sqlite_key_health_write_is_inert_for_routing": bool(
            sql.get("n_zai_key_dialed", 0) > 0),
        "flag_injection_takes_effect": bool(inj.get("n_zai_key_dialed") == 0),
        "failover_target_reached": failover_reached,
        "lane_capacity": lanes_dead,
        "key_health_restored_exactly": rep.get("rows_restored_exactly"),
        "post_restore_request_ok": rep.get("post_restore", {}).get("status") == 200,
        "flags_left_behind": rep.get("flags_left_behind"),
    }


def _render(rep: dict) -> str:
    L = []
    a = L.append
    a("=" * 78)
    a("FR-A live verification — glm-5.3 failover under injected z.ai key failure")
    a("=" * 78)
    a(f"service: {rep.get('service')}")
    for label in ("baseline", "sql_only", "injected"):
        p = rep.get(label, {})
        a(f"\n[{label}] probes={p.get('n_probes')} statuses={p.get('statuses')} "
          f"200s={p.get('n_served_200')} verbatim_glm53_200={p.get('n_verbatim_glm53_200')} "
          f"glm52_leaks={p.get('n_glm52_leak')} zai_dialed={p.get('n_zai_key_dialed')}")
        a(f"      candidates_tried={p.get('candidates_tried')}")
    a("\n[lane capacity — direct upstream probes for glm-5.3]")
    for name, p in (rep.get("lane_probes") or {}).items():
        a(f"  {name}: HTTP {p.get('status')} {str(p.get('body'))[:160]}")
    a(f"\n[post_restore] HTTP {rep.get('post_restore', {}).get('status')} "
      f"provider={rep.get('post_restore', {}).get('x_provider')} "
      f"model={rep.get('post_restore', {}).get('response_model')!r}")
    a(f"\nkey_health before : {json.dumps(rep.get('key_health_before'))}")
    a(f"key_health after  : {json.dumps(rep.get('key_health_after_restore'))}")
    a(f"verdict: {json.dumps(rep.get('verdict'), indent=2)}")
    return "\n".join(L)


if __name__ == "__main__":
    sys.exit(main())
