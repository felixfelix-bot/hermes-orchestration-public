#!/usr/bin/env python3
"""CG-11 urgency enforcement: create-gate, dispatch-gate, tick, tier, set.
Fail polarity: per-task fail-closed (unclassified never dispatches silently),
per-system fail-open (our bugs never stop dispatch). All mutations via hermes CLI."""
import json, os, re, sqlite3, subprocess, sys, time

HOME = os.path.expanduser("~")
HERMES_HOME = os.environ.get("HERMES_HOME", f"{HOME}/.hermes")
BOARDS = f"{HOME}/.hermes/kanban/boards"
REAL = f"{HOME}/.hermes/hermes-agent/venv/bin/hermes"
LOG = f"{HOME}/.hermes/logs/urgency-gate.log"
TIER_CACHE = "/tmp/urgency_tier.json"
AUTODISPATCH = f"{HOME}/.hermes/config/urgency-autodispatch-boards.txt"
LEVELS = ("now", "soon", "defer", "batch")
GATED_VERBS = ("create", "swarm", "promote", "dispatch")
TRIAGE_TOUCH = f"{HOME}/.hermes/state/urgency-triage.touch"

def touch_triage():
    """Nudge the urgency-triage classifier (systemd path unit watches this)."""
    try:
        os.makedirs(os.path.dirname(TRIAGE_TOUCH), exist_ok=True)
        with open(TRIAGE_TOUCH, "w") as f: f.write(str(int(time.time())))
    except Exception: pass
DEFAULT_SOON_H = 6
# 2026-10-11 (pr/peak-price-dispatch): the OFFPEAK hour set is gone. Peak/off-peak
# now lives in the router PRICE (state/fleet/peak_schedule.json), surfaced by
# /v1/dispatch_gate; the gate tier below is already price-derived, so dispatch
# never reads the clock.

def log(msg, stream=None):
    line = f"[{time.strftime('%FT%TZ', time.gmtime())}] {msg}"
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a") as f: f.write(line + "\n")
    except Exception: pass
    print(msg, file=stream)  # default stdout; gate_create sends diagnostics to stderr

ALERT_STATE = f"{HOME}/.hermes/state/urgency-alert-dedupe.json"
ALERT_WINDOW = 6 * 3600


def alert_once(tag, msg, window=ALERT_WINDOW):
    """Alert at most once per `tag` per window.

    `legacy-orphan`/`deadline` are per-card facts, not events: without this the
    */10 tick logs the same line forever (13 unreceipted cards = ~1870
    logger lines/day), which trains the operator to ignore the channel.
    """
    now = time.time()
    try:
        seen = json.load(open(ALERT_STATE))
        if not isinstance(seen, dict):
            seen = {}
    except Exception:
        seen = {}
    if now - float(seen.get(tag) or 0) < window:
        return False
    alert(msg)
    seen[tag] = now
    # Prune so the file cannot grow without bound.
    seen = {k: v for k, v in seen.items()
            if isinstance(v, (int, float)) and now - v < max(window, 86400)}
    try:
        os.makedirs(os.path.dirname(ALERT_STATE), exist_ok=True)
        tmp = ALERT_STATE + ".tmp"
        json.dump(seen, open(tmp, "w"))
        os.replace(tmp, ALERT_STATE)
    except Exception:
        pass
    return True


def alert(msg):
    # `logger` may be absent on a minimal host; `log` already swallows its own
    # OSError, so an unguarded subprocess call here was the odd one out and
    # traced back instead of warning. Cold review of PR #525.
    try:
        # DEVNULL, not capture_output: nothing reads the journald reply, and
        # capturing it allocated a pipe per call for no reason (PR #525 review).
        subprocess.run(["logger", "-t", "urgency-gate", "--", f"ALERT {msg}"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception: pass
    log(f"ALERT {msg}")

def valid_board(name):
    """True when *name* is a single, safe path component under BOARDS.

    Cold review of PR #525: `board_db` interpolated the board name straight into
    a path, so `--board ../../x` (or HERMES_KANBAN_BOARD) escaped the boards root.
    """
    return (isinstance(name, str) and bool(name) and name not in (".", "..")
            and not any(c in name for c in ("/", "\\", "\x00")))

def board_db(board):
    if not valid_board(board):
        raise ValueError(f"invalid board name {board!r}")
    path = os.path.join(BOARDS, board, "kanban.db")
    root = os.path.realpath(BOARDS)
    if not os.path.realpath(path).startswith(root + os.sep):
        raise ValueError(f"board name escapes the boards root: {board!r}")
    return path

def resolve_board(args):
    """The board for this invocation. An unusable name falls back to `default`
    rather than propagating: `sql()` swallows exceptions, so raising here would
    silently disable the gate."""
    cand = None
    if "--board" in args:
        i = args.index("--board")
        cand = args[i + 1] if i + 1 < len(args) else None
    if cand is None:
        cand = os.environ.get("HERMES_KANBAN_BOARD") or "default"
    if not valid_board(cand):
        log(f"invalid board name {cand!r} -> default")
        return "default"
    return cand

def sql(board, fn):
    """Run fn(conn) with busy_timeout; any error -> None (fail-open)."""
    try:
        conn = sqlite3.connect(board_db(board), timeout=10)
        conn.execute("PRAGMA busy_timeout=5000")
        try: return fn(conn)
        finally: conn.close()
    except Exception as e:
        log(f"SQL fail-open ({board}): {e}")
        return None

def migrate(conn):
    have = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    if "urgency" in have: return False
    conn.execute("ALTER TABLE tasks ADD COLUMN urgency TEXT "
                 "CHECK (urgency IN ('now','soon','defer','batch'))")
    conn.execute("ALTER TABLE tasks ADD COLUMN urgency_deadline INTEGER")
    conn.execute("ALTER TABLE tasks ADD COLUMN urgency_set_at INTEGER")
    conn.execute("ALTER TABLE tasks ADD COLUMN urgency_source TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_urgency ON tasks(status, urgency)")
    conn.commit()
    return True

def kb(board, *args):
    env = dict(os.environ, HERMES_KANBAN_BOARD=board)
    return subprocess.run([REAL, "kanban"] + list(args), capture_output=True,
                          text=True, env=env, timeout=120)

# ---------- price tier (every input optional; missing -> skip) ----------
# 2026-10-11 (t_c7d652b3): the gate read ONLY the oxalpha free lane and the
# legacy z.ai /quota windows, so a MARKET lane the router was serving well under
# the ceiling was invisible. 16 `soon` cards were parked
#   price-hold: urgency=soon not eligible at tier=expensive (weekly=100% 5h=0%)
# while /v1/dispatch_gate answered can_dispatch=true, chosen_lane=deepseek,
# $0.4994/M against a $0.5000/M ceiling. The model now collects ONE tier per
# INPUT (market router, free lane, each z.ai key, zai_state fallback) and takes
# the CHEAPEST: the tier answers "can this work be delivered cheaply on SOME
# live lane", not "is the single key the old code happened to read exhausted".
# A key locked on `weekly` can therefore no longer pin the whole market to
# `expensive`.
RANK = {"free": 0, "cheap": 1, "medium": 2, "expensive": 3}
MARKET_EST_TOKENS = int(os.environ.get("URGENCY_MARKET_EST_TOKENS") or 200000)
MARKET_TASK_TYPE = os.environ.get("URGENCY_MARKET_TASK_TYPE") or "coding"
MARKET_GATE_URL = ("http://localhost:9099/v1/dispatch_gate"
                   "?estimated_tokens=%d&task_type=%s"
                   % (MARKET_EST_TOKENS, MARKET_TASK_TYPE))

def _http_json(url, timeout=5):
    try:
        import urllib.request
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode() or "{}")
    except Exception:
        return None

def _env_has_key():
    try:
        # Build marker at runtime to avoid redactor corruption
        _m = "OPENROUTER" + "_OXALPHA" + "_" + "KEY="
        return _m in open(f"{HOME}/.hermes/.env").read()
    except Exception: return False

def _models_json():
    return _http_json("http://localhost:9099/v1/models")

def _quota_json():
    return _http_json("http://localhost:9099/quota") or {}

def _market_gate():
    """The router's own verdict for a representative card (market lane routing)."""
    return _http_json(MARKET_GATE_URL)

def _ox_key_ready():
    return os.path.exists("/tmp/ox_key_gate_ready") or _env_has_key()

def _zai_state():
    try:
        return json.load(open(f"{HOME}/.hermes/bot/zai_state.json"))
    except Exception:
        return None

def _hard_gate_reason():
    try:
        g = json.load(open(f"{HOME}/.hermes/state/rate_limit_gate.json"))
        if g.get("paused"):
            return str(g.get("reason", "?"))[:60]
    except Exception: pass
    return None

def free_lane_tier():
    """oxalpha free lane. Detection unchanged; authoritative when live."""
    models = _models_json()
    if not models: return None, "models endpoint unreachable (skipped)"
    if not any("oxalpha" in str(m.get("id", "")).lower()
               for m in models.get("data", [])):
        return None, "no oxalpha model in /v1/models"
    if not _ox_key_ready():
        return None, "oxalpha listed but key not ready"
    return "free", "oxalpha lane live"

def market_tier(g):
    """Tier implied by /v1/dispatch_gate. None = no signal (skip the input)."""
    if not isinstance(g, dict):
        return None, "market router unreachable (skipped)"
    lane = g.get("chosen_lane") or g.get("recommended_provider") or "?"
    if not g.get("can_dispatch"):
        return "expensive", ("market: cannot dispatch (%s)"
                             % str(g.get("reason", "?"))[:60])
    if not g.get("deliverable", True):
        return "expensive", "market: no deliverable lane"
    try:
        eff = float(g.get("effective_price_per_m"))
        ceil = float(g.get("price_ceiling_per_m"))
    except (TypeError, ValueError):
        return None, f"market: price unreadable on {lane} (skipped)"
    # A NaN/inf price or a non-positive ceiling is an unusable reading, i.e. a
    # MISSING sub-signal: SKIP the input rather than manufacture a `medium`.
    # (Cold review of PR #525. Note the old `medium` here was inert - price_tier
    # folds with min() and `medium` is that fold's identity - but invariant 4 is
    # "a missing signal skips its input", and an incorrect ceiling such as 0
    # would otherwise read as "under ceiling".)
    if not (eff == eff and abs(eff) != float("inf")):
        return None, f"market: non-finite price {eff!r} on {lane} (skipped)"
    if not (ceil > 0) or ceil == float("inf"):
        return None, f"market: no usable ceiling {ceil!r} (skipped)"
    if eff > ceil:
        return "expensive", f"market: {lane} @ ${eff:.4f}/M > ceiling ${ceil:.4f}/M"
    if eff <= 0.5 * ceil:
        return "cheap", f"market: {lane} @ ${eff:.4f}/M <= 1/2 ceiling ${ceil:.4f}/M"
    return "medium", f"market: {lane} @ ${eff:.4f}/M <= ceiling ${ceil:.4f}/M"

def quota_keys(q):
    """One entry per z.ai key, each carrying ITS OWN (weekly, 5h) pair.

    2026-10-11: the old `_quota_pcts()` filled `weekly` from the first key that
    reported one and `5h` from the first key that reported one, so it could pair
    a weekly window from one lane with a 5h window from another — a combination
    that exists on neither — and it dropped `locked`/`locked_window`/
    `locked_threshold` entirely.
    """
    out = []
    # Iterate EVERY lane that reports the z.ai window schema, not a hardcoded
    # (ours, friend) pair: a third z.ai key would otherwise be invisible to the
    # gate. Lanes with a different schema (ollama_cloud / neuralwatt /
    # proactive_cooldown expose used_pct|remaining|switched_to, not `windows`)
    # are not modelled here and are skipped rather than misread. The historical
    # lanes keep their order so the evidence line stays deterministic.
    order = [k for k in ("ours", "friend") if k in q]
    order += [k for k, v in q.items()
              if k not in order and isinstance(v, dict)
              and isinstance(v.get("windows"), list)]
    for k in order:
        blk = q.get(k)
        if not isinstance(blk, dict): continue
        wins = blk.get("windows")
        if not isinstance(wins, list): continue
        w = h = None
        for win in wins:
            n = str(win.get("name", "")).lower()
            if "week" in n:
                if w is None: w = win.get("used_pct")
            elif "5h" in n or "hour" in n or "session" in n:
                if h is None: h = win.get("used_pct")
        if w is None and h is None and not blk.get("locked"): continue
        out.append({"key": k, "weekly": w, "five_hour": h,
                    "locked": bool(blk.get("locked")),
                    "locked_window": blk.get("locked_window"),
                    "locked_pct": blk.get("locked_pct"),
                    "locked_threshold": blk.get("locked_threshold")})
    return out

def key_tier(k):
    """Tier for ONE z.ai key. None = not enough signal (never synthesise)."""
    name = k.get("key", "?")
    if k.get("locked"):
        # A key locked on `weekly` with a fresh 5-hour window is a DIFFERENT
        # state from one exhausted on both — name the window, don't render a
        # bogus "weekly=100% 5h=0%" pairing that reads as fully spent.
        win = k.get("locked_window") or "?"
        pct, thr = k.get("locked_pct"), k.get("locked_threshold")
        det = f" ({pct}% >= {thr}%)" if pct is not None and thr is not None else ""
        return "expensive", f"{name} locked on {win}{det}"
    w, h = k.get("weekly"), k.get("five_hour")
    if w is not None and h is not None:
        if w < 60 and h < 40:   return "cheap",   f"{name} weekly={w}% 5h={h}%"
        if w < 85 and h < 75:   return "medium",  f"{name} weekly={w}% 5h={h}%"
        return "expensive", f"{name} weekly={w}% 5h={h}%"
    # Only one window reported: a HIGH reading is a real signal, a low one is
    # not enough to call the key cheap — never invent the missing window.
    if (w is not None and w >= 85) or (h is not None and h >= 75):
        return "expensive", f"{name} window spent (weekly={w} 5h={h})"
    return None, f"{name} partial quota signal (skipped)"

def zai_state_tier():
    """Legacy fallback signal from zai_state.json.

    `friend_token_pct` is a USED percentage — scripts/monitors/zai_monitor.py
    copies the TOKENS_LIMIT `percentage` into it and the sibling consumers gate
    on `pct < 80`. The old code computed `p = 100 - friend_token_pct`, i.e. read
    USED as REMAINING, so a *fresh* key (live value 0) fabricated "100% used"
    and pinned the whole market to `expensive`. Absent / 0 is NO SIGNAL: skip
    the input instead of synthesising worst-case.
    """
    s = _zai_state()
    if not isinstance(s, dict):
        return None, "zai_state.json missing (skipped)"
    pct = s.get("friend_token_pct")
    if isinstance(pct, bool) or not isinstance(pct, (int, float)) or pct <= 0:
        return None, "zai_state friend_token_pct absent/0 (no signal, skipped)"
    p = float(pct)
    return ("medium" if p < 85 else "expensive"), f"zai_state friend used={p:.0f}%"

def price_tier():
    """Cheapest tier across every live input; no signal at all -> medium."""
    now = time.time()
    try:
        c = json.load(open(TIER_CACHE))
        # A half-written or stale-schema cache used to be handed straight back,
        # so every caller raised KeyError on `tier`. Cold review of PR #525:
        # only a complete entry counts as a cache hit.
        if (isinstance(c, dict) and c.get("tier") in RANK
                and now - c.get("ts", 0) < 60):
            return c
    except Exception: pass
    cands, notes = [], []
    def add(pair):
        if pair[0]: cands.append(pair)
        else: notes.append(pair[1])
    add(free_lane_tier())                       # free lane stays authoritative
    add(market_tier(_market_gate()))            # market lanes (deepseek, ...)
    keys = quota_keys(_quota_json())
    for k in keys: add(key_tier(k))             # legacy z.ai keys, per key
    if not keys: add(zai_state_tier())          # fallback only when /quota is mute
    if cands:
        tier, best = min(cands, key=lambda c: RANK[c[0]])
        evidence = [best] + [f"{t}: {e}" for t, e in cands if e != best] + notes
    else:
        # unknown defaults to medium: `soon` passes, `defer` holds
        tier, evidence = "medium", ["no price signal (medium default)"] + notes
    # paid-burn override
    spent = _paid_burn_1h()
    if spent is not None and spent >= 0.50 and tier != "free":
        tier, evidence = "expensive", evidence + [f"paid burn ${spent:.2f}/1h"]
    # hard gate (availability stays authoritative in staggered-dispatch)
    paused = _hard_gate_reason()
    if paused and tier != "free":
        tier, evidence = "expensive", evidence + [f"hard gate paused: {paused}"]
    out = {"ts": now, "tier": tier, "evidence": evidence}
    try: json.dump(out, open(TIER_CACHE, "w"))
    except Exception: pass
    return out

def _paid_burn_1h():
    try:
        c = sqlite3.connect(f"file:{HOME}/.hermes/bot/api_burn.db?mode=ro", uri=True)
        row = c.execute("SELECT SUM(cost) FROM burn WHERE ts > ?",
                        (time.time() - 3600,)).fetchone()
        c.close()
        return float(row[0] or 0)
    except Exception:
        return None

def eligible(urgency, tier, now=None):
    # Price-only (2026-10-11, pr/peak-price-dispatch): `tier` is already derived
    # from the market PRICE (price_tier -> /v1/dispatch_gate -> peak-aware lane
    # price), so there is no clock here. `batch` runs whenever a free or cheap
    # lane can serve; peak/off-peak is expressed in the price, not the hour.
    # `now` is retained for backward-compatible callers and is ignored.
    if urgency == "now": return True
    if urgency == "soon": return RANK[tier] <= RANK["medium"]
    if urgency == "defer": return RANK[tier] <= RANK["cheap"]
    if urgency == "batch":
        return tier in ("free", "cheap")
    return False

# ---------- gates ----------
def park(board, tid, reason):
    r = kb(board, "schedule", tid, reason)
    ok = r.returncode == 0
    alert(("parked " if ok else "PARK FAILED ") + f"{tid} @ {board}: {reason}")
    return ok

def continuation_registry():
    """Use only the calling profile; never silently borrow manager's scheduler."""
    from pathlib import Path
    try:
        from deferred_continuation import Registry, HermesRuntime
    except ImportError:
        from scripts.fleet.deferred_continuation import Registry, HermesRuntime
    home = Path(HERMES_HOME).resolve()
    profile = home.name if home.parent.name == "profiles" else "default"
    state = home / "state"
    state.mkdir(parents=True, exist_ok=True)
    return Registry(state / "deferred-continuations.db", profile, HermesRuntime(home, profile))


def cron_job(job_id):
    """The one raw cron record with this id. Never load_jobs(): it repairs stores."""
    from pathlib import Path
    path = Path(HERMES_HOME) / "cron" / "jobs.json"
    try:
        payload = json.loads(path.read_text())
    except Exception as exc:
        raise ValueError(f"cron roster unreadable: {exc}") from exc
    jobs = payload["jobs"] if isinstance(payload, dict) else payload
    if not isinstance(jobs, list):
        raise ValueError("cron roster malformed")
    matches = [j for j in jobs if isinstance(j, dict) and j.get("id") == job_id]
    if len(matches) != 1:
        raise ValueError(f"cron job {job_id!r} missing or ambiguous")
    return matches[0]


def verify_tick_job(job_id):
    """A receipt must name an ARMED job whose script actually runs the tick.

    Any enabled job would otherwise do: a review watcher is not a continuation
    tick, and accepting it invents a scheduler that does not exist.
    """
    from pathlib import Path
    job = cron_job(job_id)
    if job.get("enabled") is not True or job.get("paused_at"):
        raise ValueError(f"cron job {job_id!r} is not armed")
    script = job.get("script") or ""
    if not script or "/" in script or script.startswith("."):
        raise ValueError(f"cron job {job_id!r} has no profile script")
    body_path = Path(HERMES_HOME) / "scripts" / script
    try:
        body = body_path.read_text()
    except Exception as exc:
        raise ValueError(f"cron job script unreadable: {exc}") from exc
    # Same command, so the job really drives THIS tick rather than some
    # unrelated script that merely mentions urgency. Strip comment lines and
    # trailing `# ...` first: scanning the raw text accepted a script whose only
    # "tick" was a comment (`echo unrelated` + `# urgency_gate.py tick`), which
    # fakes a continuation with any armed job id.
    code = "\n".join(
        re.split(r"\s+#", line, maxsplit=1)[0]
        for line in body.splitlines()
        if line.strip() and not line.lstrip().startswith("#"))
    if not re.search(r"urgency_gate\.py[\"']?\s+tick\b", code):
        raise ValueError(f"cron job {job_id!r} does not invoke urgency_gate tick")
    return job


TERMINAL = ("done", "cancelled", "canceled", "completed", "closed")
# Blocked cards must never be released, but their receipt is RETAINED: a block
# can be lifted (approval, unblock), and cancel() is not reversible because the
# idempotency key is immutable — cancelling here would silently destroy the
# continuation the operator asked us to keep.
BLOCKED = ("blocked", "approval-blocked", "approval_blocked")
HALTED = TERMINAL + BLOCKED


def require_continuation(board, tid):
    registry = continuation_registry()
    row = registry.get(f"{board}/{tid}")
    if not row or row["status"] != "pending":
        raise ValueError("deferred continuation receipt required before classification")
    try:
        verify_tick_job(row["job_id"])
        registry._verify_runtime(row["job_id"])
    except ValueError as exc:
        raise ValueError(f"deferred continuation unarmed: {exc}") from exc
    return registry


def _epoch(value, what):
    """Epoch seconds from a number or an ISO-8601 timestamp."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value == value and value not in (float("inf"), float("-inf")):
            return float(value)
    if isinstance(value, str) and value.strip():
        try:
            from datetime import datetime
            stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                raise ValueError("timezone required")
            return stamp.timestamp()
        except Exception:
            pass
    raise ValueError(f"{what} must be epoch seconds or a timezone-aware ISO timestamp")


def cmd_register(argv):
    """hermes-urgency register <board> <id> --job <cron-id> --metadata <json>."""
    if len(argv) < 2:
        sys.stderr.write("usage: register <board> <id> --job <id> "
                         "--metadata '{checkpoint,scope,owner,urgency,...}'\n")
        return 2
    board, tid = argv[0], argv[1]
    if not valid_board(board):
        sys.stderr.write(f"invalid board {board!r}\n"); return 2
    if "--job" not in argv or "--metadata" not in argv:
        sys.stderr.write("usage: register <board> <id> --job <id> "
                         "--metadata '{checkpoint,scope,owner,urgency,...}'\n")
        return 2
    try:
        job_id = argv[argv.index("--job") + 1]
        meta = json.loads(argv[argv.index("--metadata") + 1])
        if not isinstance(meta, dict):
            raise ValueError("metadata must be a JSON object")
        for field in ("checkpoint", "scope", "owner", "urgency", "cost_policy"):
            if not isinstance(meta.get(field), str) or not meta[field].strip():
                raise ValueError(f"{field} is required")
        due_at = _epoch(meta.get("due_at"), "due_at")
        recheck_at = _epoch(meta.get("recheck_at"), "recheck_at")
        sql(board, migrate)
        row = sql(board, lambda c: c.execute(
            "SELECT status FROM tasks WHERE id=?", (tid,)).fetchone())
        if not row:
            raise ValueError(f"task {tid} does not exist on {board}")
        if row[0] in TERMINAL:
            raise ValueError(f"task {tid} is {row[0]}; nothing to continue")
        verify_tick_job(job_id)
        registry = continuation_registry()
        stored = registry.register(key=f"{board}/{tid}", checkpoint=meta["checkpoint"],
                                   scope=meta["scope"], cost_policy=meta["cost_policy"],
                                   urgency=meta["urgency"], owner=meta["owner"],
                                   due_at=due_at, recheck_at=recheck_at, job_id=job_id,
                                   authorized=True)
    except (ValueError, IndexError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"register refused: {exc}\n"); return 2
    # Report what is STORED. `register` is idempotent and returns the existing
    # row, so a re-register after cancel/expire must not read back as "pending".
    log(f"registered continuation {board}/{tid} -> job {job_id} ({stored['status']})")
    sys.stdout.write(json.dumps({"key": f"{board}/{tid}", "job_id": job_id,
                                 "status": stored["status"]}) + "\n")
    return 0 if stored["status"] == "pending" else 2


def gate_create(argv):
    if "--urgency" in argv:
        lvl = argv[argv.index("--urgency") + 1].lower()
    elif sys.stdin.isatty():
        lvl = tty_ask(argv)
    elif os.environ.get("HERMES_URGENCY_EXEMPT"):
        # Exemption used to bypass the gate entirely and leave urgency NULL
        # (which the dispatcher then parks). Instead stamp the conservative
        # default so automation never produces unclassified work.
        lvl = os.environ.get("HERMES_URGENCY_DEFAULT", "soon").strip().lower()
        if lvl not in LEVELS:
            lvl = "soon"
    else:
        sys.stderr.write(
            "URGENCY REQUIRED: pass --urgency now|soon|defer|batch "
            "(automation: set it explicitly or HERMES_URGENCY_EXEMPT=1, logged).\n")
        return 2
    if lvl not in LEVELS:
        sys.stderr.write(f"invalid --urgency '{lvl}' (use now|soon|defer|batch)\n"); return 2
    if lvl in ("defer", "batch"):
        sys.stderr.write("Create an unclassified task, register its durable continuation, then set urgency.\n")
        return 2
    deadline = parse_deadline(argv) or (
        int(time.time()) + DEFAULT_SOON_H * 3600 if lvl == "soon" else None)
    args = strip_flags(argv, ("--urgency", "--urgency-deadline"))
    board = resolve_board(args)
    sql(board, migrate)  # ensure the stamp below can't fail open on a new board
    body_i = args.index("--body") + 1 if "--body" in args else None
    if body_i:
        args[body_i] = f"## Urgency: {lvl}\n" + args[body_i]
    if "--json" not in args: args.append("--json")
    r = run_real(["kanban"] + args)
    if r.returncode != 0:
        sys.stdout.write(r.stdout); sys.stderr.write(r.stderr); return r.returncode
    stamp(board, r, lvl, deadline, source="operator" if sys.stdin.isatty() else "manager")
    sys.stdout.write(r.stdout)
    return 0

def tty_ask(argv):
    t = price_tier()
    # `gate_create` refuses defer/batch (they need a registered continuation),
    # so offering them here only produces an error after the operator chose.
    create = "create" in argv
    choices = ("now", "soon") if create else LEVELS
    print(f"Token price now: {t['tier'].upper()} ({'; '.join(t['evidence'])})")
    print("  now   — dispatch regardless of price (bleed/deadline)")
    print("  soon  — hours; waits for medium-or-cheaper, auto-escalates at deadline")
    if create:
        print("  defer/batch are set after create via `hermes-urgency register`")
    else:
        print("  defer — days; waits for cheap only")
        print("  batch — cheapest window only (free lane / off-peak)")
    while True:
        a = input("urgency [%s]: " % "/".join(choices)).strip().lower()
        if a in choices: return a
        print("? use " + "|".join(choices))

def stamp(board, r, lvl, deadline, source):
    """Simplified: find tasks created in the last 60s with NULL urgency on this board."""
    def w(conn):
        rows = conn.execute(
            "SELECT id FROM tasks WHERE urgency IS NULL AND created_at > ? "
            "ORDER BY created_at DESC LIMIT 5",
            (int(time.time()) - 60,)).fetchall()
        ids = [row[0] for row in rows]
        for tid in ids:
            conn.execute("UPDATE tasks SET urgency=?, urgency_deadline=?, "
                         "urgency_set_at=?, urgency_source=? WHERE id=?",
                         (lvl, deadline, int(time.time()), source, tid))
        conn.commit()
        return ids
    ids = sql(board, w) or []
    # stdout for ``gate_create`` is the machine-readable JSON contract (the real
    # CLI is always called with --json). A diagnostic line on stdout made every
    # ``json.loads(create --json)`` parser fail, so route it to stderr; the file
    # log via ``log`` is unchanged.
    log(f"classified {ids} @ {board} -> {lvl} (deadline={deadline}, {source})",
        stream=sys.stderr)

def gate_dispatch(argv):
    board = resolve_board(argv)
    try:
        t = price_tier()
        sql(board, migrate)
        ready = sql(board, lambda c: c.execute(
            "SELECT id, urgency FROM tasks WHERE status='ready'").fetchall()) or []
        for tid, urg in ready:
            if urg is None:
                park(board, tid, "urgency-unclassified: classify with "
                     f"hermes-urgency set {board} {tid} <now|soon|defer|batch>")
            elif not eligible(urg, t["tier"]):
                park(board, tid, f"price-hold: urgency={urg} not eligible at "
                     f"tier={t['tier']} ({'; '.join(t['evidence'])})")
    except Exception as e:
        log(f"dispatch-gate fail-open ({board}): {e}")  # never block dispatch on our bugs
    # `tail` (and therefore argv) has already had BOTH 'gate' and 'kanban'
    # stripped — the real CLI still needs the 'kanban' token, or argparse sees
    # '--board X dispatch' at top level and dies with "invalid choice"
    # (live 2026-09-17: every shimmed dispatch failed this way).
    os.execv(REAL, [REAL, "kanban"] + argv)

def gate_promote(argv):
    board = resolve_board(argv)
    sql(board, migrate)  # close the fail-open hole on un-migrated boards
    ids = [a for a in argv if a.startswith("t_")]
    if not ids:
        # Guard before the query: an empty id list renders ``IN ()``, which is a
        # SQL syntax error that sql()'s fail-open reports as the misleading
        # "unable to open database file".
        log("promote: no task ids given"); return 0
    # The lambda already flattens the rows; do NOT unpack a second time
    # (2026-10-06: `ok = [i for (i,) in (ok or [])]` unpacked each *string* id
    # into one element -> `ValueError: too many values to unpack`, so
    # `hermes kanban promote <t_id>` died / silently never reached the CLI).
    ok = sql(board, lambda c: [i for (i,) in c.execute(
        "SELECT id FROM tasks WHERE id IN (%s) AND urgency IS NOT NULL" %
        ",".join("?" * len(ids)), ids)]) or []
    ok = list(ok)
    refuse = [i for i in ids if i not in ok]
    for tid in refuse:
        park(board, tid, "urgency-unclassified: promote refused until classified")
    if not ok:
        log(f"promote: nothing eligible ({ids} -> refused {refuse})"); return 0
    r = run_real(["kanban", "--board", board, "promote"] + ok)
    sys.stdout.write(r.stdout); sys.stderr.write(r.stderr)
    return r.returncode

# ---------- continuation release (defer/batch) ----------
BACKOFF_BASE, BACKOFF_CAP, LEASE_SECONDS = 60, 3600, 120


def receipts(registry):
    """All continuation rows, read-only.

    Uses a read-only URI connection rather than the helper's ``_db()``: that
    one takes ``BEGIN IMMEDIATE``, and a sweep has no business holding the
    registry's write lock while it talks to every board.
    """
    conn = sqlite3.connect(f"file:{registry.path}?mode=ro", uri=True, timeout=10)
    try:
        return [json.loads(r[0]) for r in conn.execute("SELECT data FROM continuations")]
    finally:
        conn.close()


def backoff(registry, key):
    """Quota/price block: push recheck out, capped by the deadline.

    The helper has no public 'not now' verb because a lease is only taken
    before a side effect; this is a receipt field update in the same
    transaction, never a dispatch decision.
    """
    with registry._db() as conn:
        row = registry._get(conn, key)
        if not row or row["status"] != "pending":
            return None
        count = min(int(row.get("backoff_count") or 0) + 1, 6)
        delay = min(BACKOFF_BASE * (2 ** (count - 1)), BACKOFF_CAP)
        row["backoff_count"] = count
        # Back off from NOW, not from the previous recheck: chaining
        # `max(now, recheck) + delay` adds one window per blocked tick (measured
        # 40 ticks * 10 min pushed recheck_at 6x past wall clock, so a cheap
        # window inside the deadline could never be used). Never past due_at.
        row["recheck_at"] = min(registry.clock() + delay, row["due_at"])
        registry._put(conn, row)
        return row["recheck_at"]


def task_state(board, tid):
    """('ok', status) | ('gone', None) | ('error', None).

    A SQL failure must never be read as 'the card vanished': cancelling a
    receipt on an unreadable board would destroy a live continuation because a
    mount blinked.
    """
    out = {}

    def q(conn):
        out["row"] = conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()
        return True

    if sql(board, q) is not True:
        return "error", None
    return ("ok", out["row"][0]) if out.get("row") else ("gone", None)


def escalate_card(board, tid, key, registry):
    """`due_at` passed: promote the CARD so a human sees it, keep cheap-only receipt.

    Never releases as a cheap continuation, and never pays a fallback price:
    `now` is price-eligible, so the card enters the normal dispatch path where
    the router's own gate decides — the operator sees `ESCALATED`.
    """
    def w(conn):
        conn.execute("UPDATE tasks SET urgency='now', urgency_source='escalation', "
                     "priority=MAX(priority,8) WHERE id=? AND status='scheduled'", (tid,))
        conn.commit()
        return True

    if sql(board, w) is not True:
        return  # unreadable board: never claim an escalation that did not land
    registry.escalate(key)
    if kb(board, "comment", tid, "Continuation deadline passed: DEFER escalated to "
           "NOW (cheap-only policy NOT relaxed; dispatch is the operator's call)."
           ).returncode == 0:
        alert_once(f"deadline:{key}", f"ESCALATED {key}: deferred continuation "
                    "deadline passed -> urgency=now on the board")


def tick_continuation(board, tid, registry, tier):
    """One guarded release attempt for a deferred task, under a lease."""
    key = f"{board}/{tid}"
    row = registry.get(key)
    if not row:
        return  # receipt vanished between the sweep and here: nothing to do
    state, status = task_state(board, tid)
    if state == "error":
        return  # unreadable board: hold everything, decide nothing
    if state == "gone" or status in HALTED:
        if status in BLOCKED:
            return  # held, receipt kept: a block can be lifted
        registry.cancel(key)
        alert(f"cancelled {key}: task is {status or 'gone'}, never resumed")
        return
    if status != "scheduled":
        return
    if row["urgency"] not in ("defer", "batch"):
        return
    if time.time() >= row["due_at"]:
        # Past `due_at`: escalate to NOW on the board instead of holding forever.
        # Escalation is the operator's decision point — it must NOT become a
        # silent paid dispatch, so the card is promoted (urgency=now, which is
        # price-eligible) and the receipt is marked escalated, never released
        # as a cheap-only continuation.
        escalate_card(board, tid, key, registry)
        return
    if row["status"] in ("finished", "cancelled", "unknown", "escalated"):
        return  # audit() already reported it; never dispatch again
    if tier not in ("free", "cheap"):
        # Only move the window once it is actually reached: backing off before
        # `recheck_at` would rewrite a window nobody has looked at yet.
        if registry.clock() >= row["recheck_at"]:
            backoff(registry, key)
        return
    token = registry.claim(key, task_status=status, tier=tier,
                           lease_seconds=LEASE_SECONDS)
    if not token:
        return  # recheck window, deadline, or a live lease: not ours to take
    # The lease is held, so re-read the board before the side effect: a card
    # that moved on between the sweep and here must not be unblocked.
    state, fresh = task_state(board, tid)
    if state == "error":
        registry.retry(key, token, reason="board unreadable at release",
                       delay=60, definitely_not_dispatched=True)
        return
    if state == "gone" or fresh in TERMINAL:
        registry.cancel(key)
        alert(f"cancelled {key}: task is {fresh or 'gone'} at release, never resumed")
        return
    if fresh in BLOCKED:
        # Never unblock a card that is parked for approval or a blocker; keep
        # the receipt so the continuation survives if the block is lifted.
        registry.retry(key, token, reason=f"task is {fresh}", delay=60,
                       definitely_not_dispatched=True)
        return
    if fresh != "scheduled":
        registry.retry(key, token, reason=f"task moved to {fresh}",
                       delay=60, definitely_not_dispatched=True)
        return
    r = kb(board, "unblock", tid, "--reason",
           f"deferred continuation released: urgency={row['urgency']} tier={tier}")
    if r.returncode != 0:
        # The CLI may have acted before failing: the outcome is UNKNOWN. Keep
        # the lease so expiry marks it unknown; never dispatch it twice.
        alert(f"unknown {key}: unblock exit {r.returncode}, not retried")
        return
    registry.finish(key, token)
    log(f"released {key} (tier={tier}, job={row['job_id']})")


def tick_audit(registry):
    for report in registry.audit():
        alert(f"{report['reason']} {report['key']}: "
              f"{report['detail'] or 'deadline passed'}")


# ---------- tick ----------
def tick():
    t = price_tier()
    log(f"tick tier={t['tier']} ({'; '.join(t['evidence'])})")
    registry = None
    try:
        registry = continuation_registry()
    except Exception as e:
        # Fail OPEN, but never silently: without a registry no defer/batch card
        # may be released, so the sweep below holds them and says why.
        alert(f"continuation registry unavailable, defer/batch held: {e}")
    if registry is not None:
        try:
            tick_audit(registry)
        except Exception as e:
            log(f"tick continuation audit fail-open: {e}")
    known, receipts_ok = {}, True
    if registry is not None:
        try:
            known = {r["key"]: r for r in receipts(registry)}
        except Exception as e:
            # Unreadable receipts are NOT "no receipts": say so, and still hold
            # every deferred card (never release on a failed read).
            receipts_ok = False
            alert(f"continuation receipts unreadable, defer/batch held: {e}")
    enrolled = set()
    try: enrolled = {l.strip() for l in open(AUTODISPATCH) if l.strip()}
    except Exception: pass
    import glob as g
    for db in sorted(g.glob(f"{BOARDS}/*/kanban.db")):
        board = os.path.basename(os.path.dirname(db))
        try:
            sql(board, migrate)
            rows = sql(board, lambda c: c.execute(
                "SELECT id, status, urgency, urgency_deadline, created_at FROM tasks "
                "WHERE status IN ('ready','scheduled','todo')").fetchall()) or []
            for tid, st, urg, dl, cat in rows:
                if st == "ready" and urg is None:
                    def _mark(c, _tid=tid):
                        c.execute("UPDATE tasks SET urgency_source="
                                  "'urgency-unclassified' WHERE id=? AND urgency IS NULL",
                                  (_tid,)); c.commit()
                    sql(board, _mark)
                    park(board, tid, "urgency-unclassified (tick sweep)")
                    touch_triage()
                elif st == "scheduled" and urg in ("defer", "batch"):
                    # A deferred card has no standalone release path: only a
                    # registered receipt whose cron tick is armed may unblock it.
                    if registry is None:
                        alert(f"held {board}/{tid}: urgency={urg} but the "
                              "continuation registry is unavailable")
                        continue
                    if not receipts_ok:
                        alert(f"held {board}/{tid}: continuation receipts unreadable")
                        continue
                    if f"{board}/{tid}" not in known:
                        # Pre-registry work, or a card whose receipt lives in
                        # ANOTHER profile's registry. There is no checkpoint and
                        # no lease, so releasing it is exactly the unaccountable
                        # one-shot continuation this guard forbids. HOLD it and
                        # say how to adopt it — releasing on price would spawn
                        # a whole parked backlog the moment a cheap window opens.
                        alert_once(f"legacy-orphan:{board}/{tid}",
                                   f"legacy-orphan {board}/{tid}: urgency={urg} without a "
                                   "continuation receipt; held (adopt: hermes-urgency "
                                   f"register {board} {tid} --job <tick-job> --metadata ...)")
                        continue
                    try:
                        # One unreleasable receipt (orphaned job, DB contention)
                        # must not abort the sweep: without this the whole board
                        # -- including healthy receipts and `dispatch` below --
                        # was skipped by the outer handler.
                        tick_continuation(board, tid, registry, t["tier"])
                    except Exception as e:
                        alert_once(f"tick-failed:{board}/{tid}",
                                   f"continuation tick failed {board}/{tid}: {e}")
                elif st == "scheduled" and urg is not None and eligible(urg, t["tier"]):
                    kb(board, "unblock", tid, "--reason",
                       f"price window open: urgency={urg} tier={t['tier']}")
                    log(f"promoted {tid} @ {board} (tier={t['tier']})")
                elif (urg == "soon" and st != "running" and dl
                      and time.time() > dl):
                    def w(conn):
                        conn.execute("UPDATE tasks SET urgency='now', "
                                     "urgency_source='escalation', priority=MAX(priority,8) "
                                     "WHERE id=?", (tid,))
                        conn.commit()
                    sql(board, w)
                    kb(board, "comment", tid, "CG-11 escalation: SOON deadline passed "
                       "undelivered — promoted to NOW, dispatch next pass.")
                    alert(f"ESCALATED {tid} @ {board}: soon->now (deadline passed)")
            if board in enrolled:
                n = sql(board, lambda c: c.execute(
                    "SELECT COUNT(*) FROM tasks WHERE status='ready'").fetchone())
                if n and n[0]:
                    kb(board, "dispatch", "--max", "1")
        except Exception as e:
            log(f"tick fail-open ({board}): {e}")
    # Receipts whose card left the runnable set (cancelled/completed/approval
    # blocked) or vanished: close them so they can never resume later.
    if registry is None:
        return
    for key, row in known.items():
        if row["status"] in ("finished", "cancelled"):
            continue
        b, _, tid = key.partition("/")
        if not valid_board(b) or not tid:
            alert(f"malformed continuation key {key!r}; left untouched")
            continue
        state, st = task_state(b, tid)
        if state == "error":
            continue  # unreadable board: never cancel a live receipt on a blink
        if state == "gone" or st in TERMINAL:
            registry.cancel(key)
            alert(f"cancelled {key}: task is {st or 'gone'}, never resumed")

# ---------- helpers ----------
def parse_deadline(argv):
    if "--urgency-deadline" not in argv: return None
    v = argv[argv.index("--urgency-deadline") + 1]
    m = re.match(r"\+(\d+(?:\.\d+)?)h$", v)
    if m: return int(time.time() + float(m.group(1)) * 3600)
    try:
        import calendar
        return calendar.timegm(time.strptime(v, "%Y-%m-%dT%H:%M"))
    except Exception: return None

def strip_flags(argv, flags):
    out, skip = [], False
    for a in argv:
        if skip: skip = False; continue
        if any(a == f or a.startswith(f + "=") for f in flags):
            skip = "=" not in a; continue
        out.append(a)
    return out

def run_real(args):
    return subprocess.run([REAL] + args, capture_output=True, text=True, timeout=300)

def cmd_set(argv):  # hermes-urgency set <board> <id> <lvl> [--deadline X] [--note ...]
    board, tid, lvl = argv[0], argv[1], argv[2].lower()
    if lvl not in LEVELS: sys.exit(f"bad level {lvl}")
    if lvl in ("defer", "batch"):
        # A classification is refused unless the continuation was registered
        # first. Exit 2 with a usable message: automation (`kanban_remote.py
        # create --urgency defer`, card scripts) must see a clean refusal, not
        # a traceback, and the card stays unclassified rather than pretending.
        try:
            require_continuation(board, tid)
        except Exception as exc:
            sys.stderr.write(
                f"refused: {lvl} needs an armed continuation receipt ({exc}).\n"
                f"  hermes-urgency register {board} {tid} --job <tick-job-id> "
                "--metadata '{\"checkpoint\":...,\"scope\":...,\"owner\":...,"
                "\"urgency\":\"defer\",\"cost_policy\":\"cheap-only\","
                "\"due_at\":...,\"recheck_at\":...}'\n")
            return 2
    dl = parse_deadline(argv) or (
        int(time.time()) + DEFAULT_SOON_H * 3600 if lvl == "soon" else None)
    # A brand-new board has no urgency columns. `migrate` adds them, and every
    # OTHER entry point (create/promote/tick/park-and-hold) calls it — this one
    # did not, so on a fresh board the UPDATE raised "no such column: urgency",
    # `sql()` swallowed it under fail-open, and the operator saw only
    # "db write failed" (reported 2026-12-11). Same rule everywhere: a write that
    # needs a column ensures the column exists first.
    sql(board, migrate)

    def w(conn):
        cur = conn.execute("UPDATE tasks SET urgency=?, urgency_deadline=?, urgency_set_at=?, "
                           "urgency_source='operator' WHERE id=?",
                           (lvl, dl, int(time.time()), tid))
        conn.commit()
        return cur.rowcount

    written = sql(board, w)
    if written is None:
        sys.stderr.write(f"set {lvl}: cannot write urgency on board {board!r} "
                         "(unreadable board or registry)\n")
        return 2
    if not written:
        sys.stderr.write(f"set {lvl}: no task {tid!r} on board {board!r}\n")
        return 2
    t = price_tier()
    r = sql(board, lambda c: c.execute(
        "SELECT status FROM tasks WHERE id=?", (tid,)).fetchone())
    # A defer/batch classification NEVER releases here: the receipt's lease in
    # the tick is the only place that may unblock, so a restart mid-release
    # cannot produce two dispatches.
    if lvl in ("defer", "batch"):
        log(f"set {tid} @ {board} -> {lvl} (deadline={dl}); release left to the tick")
        return 0
    if r and r[0] == "scheduled" and eligible(lvl, t["tier"]):
        kb(board, "unblock", tid, "--reason", f"classified {lvl}; tier={t['tier']} OK")
    log(f"set {tid} @ {board} -> {lvl} (deadline={dl})")
    return 0

def cmd_adopt(argv):
    """hermes-urgency adopt <board> --job <tick-id> [--dry-run]

    Give pre-registry `defer`/`batch` cards a real receipt so the tick can
    continue them under a lease. The card's OWN body is the checkpoint — the
    alternative (a synthesized summary) would be prose again, which is exactly
    what this guard replaces. Terminal and body-less cards are skipped: a done
    card needs no continuation, and a card without a body has no checkpoint to
    persist, so inventing one would be a lie in the registry.

    Writes receipts only. Release stays the tick's job, under its lease.
    """
    if not argv or argv[0].startswith("-"):
        sys.stderr.write("usage: adopt <board> --job <tick-id> [--dry-run]\n"); return 2
    board = argv[0]
    if not valid_board(board):
        sys.stderr.write(f"invalid board {board!r}\n"); return 2
    if "--job" not in argv:
        sys.stderr.write("usage: adopt <board> --job <tick-id> [--dry-run]\n"); return 2
    job_id, dry = argv[argv.index("--job") + 1], "--dry-run" in argv
    stagger = 0
    if "--stagger" in argv:
        try:
            stagger = int(argv[argv.index("--stagger") + 1])
        except (IndexError, ValueError):
            sys.stderr.write("--stagger needs whole seconds (e.g. 600)\n"); return 2
        if not 60 <= stagger <= 3600:
            sys.stderr.write("--stagger must be 60..3600 seconds\n"); return 2
    slot = 0
    if "--offset-slot" in argv:
        if not stagger:
            sys.stderr.write("--offset-slot needs --stagger\n"); return 2
        try:
            slot = int(argv[argv.index("--offset-slot") + 1])
        except (IndexError, ValueError):
            sys.stderr.write("--offset-slot needs a whole number\n"); return 2
        if not 0 <= slot <= 9999:
            sys.stderr.write("--offset-slot must be 0..9999\n"); return 2
    try:
        verify_tick_job(job_id)
    except ValueError as exc:
        sys.stderr.write(f"adopt refused: {exc}\n"); return 2
    sql(board, migrate)
    rows = sql(board, lambda c: c.execute(
        "SELECT id, urgency, COALESCE(body,''), COALESCE(assignee,'') FROM tasks "
        "WHERE status='scheduled' AND urgency IN ('defer','batch')").fetchall())
    if rows is None:
        sys.stderr.write(f"adopt refused: board {board} unreadable\n"); return 2
    registry, now = continuation_registry(), time.time()
    adopted, skipped = [], []
    # Enrolling a whole backlog at one offset lands N workers on one node in a
    # single cheap tick. `--stagger` gives each card its own window instead.
    for index, (tid, urg, body, assignee) in enumerate(rows):
        checkpoint = (body or "").strip()
        if not checkpoint:
            skipped.append((tid, "no body to persist as a checkpoint"))
            continue
        meta = dict(key=f"{board}/{tid}", checkpoint=checkpoint,
                    scope=f"{board}/{tid} (adopted; scope is the card body)",
                    cost_policy="cheap-only", urgency=urg, owner=assignee or "operator",
                    due_at=now + 7 * 86400,
                    recheck_at=now + 300 + stagger * (slot + index),
                    job_id=job_id, authorized=True)
        if dry:
            adopted.append(tid)
            continue
        try:
            registry.register(**meta)
            adopted.append(tid)
        except ValueError as exc:
            skipped.append((tid, str(exc)))
    for tid, why in skipped:
        alert_once(f"adopt-skipped:{board}/{tid}", f"adopt skipped {board}/{tid}: {why}")
    sys.stdout.write(json.dumps({"board": board, "job_id": job_id, "dry_run": dry,
                                 "adopted": adopted,
                                 "skipped": [t for t, _ in skipped]}) + "\n")
    return 0


def cmd_cancel(argv):
    """hermes-urgency cancel <board> <id> — retire a receipt, never dispatch."""
    if len(argv) < 2:
        sys.stderr.write("usage: cancel <board> <id>\n"); return 2
    board, tid = argv[0], argv[1]
    if not valid_board(board):
        sys.stderr.write(f"invalid board {board!r}\n"); return 2
    try:
        row = continuation_registry().cancel(f"{board}/{tid}")
    except Exception as exc:
        sys.stderr.write(f"cancel failed: {exc}\n"); return 2
    if row is None:
        sys.stderr.write(f"no continuation receipt for {board}/{tid}\n"); return 2
    log(f"cancelled continuation {board}/{tid} -> {row['status']}")
    sys.stdout.write(json.dumps({"key": f"{board}/{tid}",
                                 "status": row["status"]}) + "\n")
    return 0


def main():
    a = sys.argv[1:]
    if not a: sys.exit("usage: urgency_gate.py gate|tick|tier|set|register|cancel|adopt|park-and-hold ...")
    if a[0] == "gate":
        tail = a[2:]
        verb = next((t for t in tail if t in GATED_VERBS), None)
        if verb is None or verb == "swarm":
            os.execv(REAL, [REAL] + a)
        # Keep the original argument order (global flags like `--board X` must
        # stay before the verb for the real CLI). Handlers are order-agnostic.
        return {"create": gate_create, "dispatch": gate_dispatch,
                "promote": gate_promote}[verb](tail)
    if a[0] == "tick": tick(); return 0
    if a[0] == "tier":
        t = price_tier(); print(t["tier"], "-", "; ".join(t["evidence"])); return 0
    if a[0] == "set": return cmd_set(a[1:])
    if a[0] == "register": return cmd_register(a[1:])
    if a[0] == "cancel": return cmd_cancel(a[1:])
    if a[0] == "adopt": return cmd_adopt(a[1:])
    if a[0] == "park-and-hold":  # staggered-dispatch pre-check (always exit 0)
        board = resolve_board(a)
        try:
            t = price_tier()
            for tid, urg in (sql(board, lambda c: c.execute(
                    "SELECT id, urgency FROM tasks WHERE status='ready'").fetchall()) or []):
                if urg is None:
                    def _mark(c, _tid=tid):
                        c.execute("UPDATE tasks SET urgency_source="
                                  "'urgency-unclassified' WHERE id=? AND urgency IS NULL",
                                  (_tid,)); c.commit()
                    sql(board, _mark)
                    park(board, tid, "urgency-unclassified (staggered pre-check)")
                    touch_triage()
                elif not eligible(urg, t["tier"]):
                    park(board, tid, f"price-hold: urgency={urg} tier={t['tier']}")
        except Exception as e:
            log(f"park-and-hold fail-open ({board}): {e}")
        return 0
    sys.exit(f"unknown subcommand {a[0]}")

if __name__ == "__main__":
    sys.exit(main() or 0)
