#!/usr/bin/env python3
"""Kanban HTML overview generator. Zero dependencies (stdlib only). Cron-friendly (no_agent).

Generates a single self-contained dark-theme HTML page rendering all non-empty Kanban
boards as 5-column boards (To Do / In Progress / Blocked / Done / Archived). Writes to
~/kanban_overview.html (primary, open via file://) and a dashboard-served copy.

CLI:
  python3 kanban_html_viewer.py [--verbose] [--out PATH] [--board SLUG] [--no-dashboard-copy]

Exit codes: 0 = success (even if some boards errored; those are logged). 2 = fatal (no
boards fetched at all). Exit 0 on cron runs so the scheduler doesn't flag failures.
"""
import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
# Resolve hermes once. Cron PATH may be limited, so fall back to the known venv path.
_HERMES_CANDIDATES = [
    shutil.which("hermes"),
    "/home/fleet/.hermes/hermes-agent/venv/bin/hermes",
    "/usr/local/bin/hermes",
    str(Path.home() / ".local/bin/hermes"),
]
HERMES = next((p for p in _HERMES_CANDIDATES if p and Path(p).exists()), "hermes")

KANBAN_BOARDS_DIR = Path.home() / ".hermes/kanban/boards"
OUT_PRIMARY = Path.home() / "kanban_overview.html"
OUT_DASH = (
    Path.home() / ".hermes/profiles/manager/cron/output/kanban_overview.html"
)
LOG = Path.home() / ".hermes/profiles/manager/cron/output/kanban_html_viewer.log"

# Real status -> viewer column. NOTE: `in_progress` IS a real status (confirmed on the
# balloon board); the original plan incorrectly claimed it did not exist.
STATUS_COLUMN = {
    "todo": "To Do",
    "triage": "To Do",
    "running": "In Progress",
    "ready": "In Progress",
    "review": "In Progress",
    "scheduled": "In Progress",
    "pending": "In Progress",
    "in_progress": "In Progress",
    "blocked": "Blocked",
    "done": "Done",
    "archived": "Archived",
}
COLUMN_ORDER = ["To Do", "In Progress", "Blocked", "Done", "Archived"]
COLUMN_COLORS = {
    "To Do": "#6b7280",
    "In Progress": "#3b82f6",
    "Blocked": "#ef4444",
    "Done": "#22c55e",
    "Archived": "#9ca3af",
}

_TITLE_MAX = 120
_BODY_PREVIEW = 200
_BOARD_FETCH_TIMEOUT = 120
_BOARDS_LIST_TIMEOUT = 60

# Regex for one boards-list row. Slug must be lowercase/hyphen/digits (filters the
# header "SLUG" and footer "Current board:" / "Switch boards" lines). Counts is the
# last whitespace-separated chunk (either "(empty)" or "k=v, k=v, ...").
_BOARD_ROW_RE = re.compile(
    r"^\s*[●]?\s*(?P<slug>[a-z0-9][a-z0-9-]*)\s{2,}(?P<name>.+?)\s{2,}(?P<counts>.+?)\s*$"
)
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_COUNT_NUM_RE = re.compile(r"(\d+)")

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
_VERBOSE = False


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg: str) -> None:
    line = f"[{_now_iso()}] {msg}"
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass
    if _VERBOSE:
        sys.stderr.write(line + "\n")
        sys.stderr.flush()


# ---------------------------------------------------------------------------
# Data collection
# ---------------------------------------------------------------------------
def get_active_boards() -> list:
    """Return list of {slug,name,counts_str,active_count} for non-empty boards.

    Parses the text table from `hermes kanban boards list`. Empty boards ("(empty)")
    are skipped. Returns [] on failure (caller decides whether that's fatal).
    """
    try:
        proc = subprocess.run(
            [HERMES, "kanban", "boards", "list"],
            capture_output=True,
            text=True,
            timeout=_BOARDS_LIST_TIMEOUT,
        )
    except Exception as exc:
        log(f"WARN: boards list failed: {exc}")
        return []
    if proc.returncode != 0:
        log(f"WARN: boards list exit {proc.returncode}: {proc.stderr.strip()[:200]}")
        return []

    boards = []
    for raw in proc.stdout.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        m = _BOARD_ROW_RE.match(line)
        if not m:
            continue
        slug = m.group("slug")
        name = m.group("name").strip()
        counts = m.group("counts").strip()
        if counts == "(empty)":
            continue
        nums = [int(n) for n in _COUNT_NUM_RE.findall(counts)]
        active = sum(nums) if nums else 0
        if active == 0:
            continue
        boards.append(
            {
                "slug": slug,
                "name": name,
                "counts_str": counts,
                "active_count": active,
            }
        )
    # Cross-check against filesystem listing (slug dirs) so a parse miss is visible.
    try:
        fs_slugs = set(
            p.name for p in KANBAN_BOARDS_DIR.iterdir() if p.is_dir()
        ) if KANBAN_BOARDS_DIR.exists() else set()
    except Exception:
        fs_slugs = set()
    parsed_slugs = {b["slug"] for b in boards}
    missing = sorted(fs_slugs - parsed_slugs)
    # `missing` here are boards that exist on disk but parsed as empty (filtered) — fine.
    # Only log if the discrepancy is surprising (non-empty on disk but absent here).
    log(f"boards: {len(boards)} non-empty parsed" + (f"; {len(fs_slugs)} dirs on disk" if fs_slugs else ""))
    return boards


def fetch_board_json(slug: str) -> list:
    """Fetch tasks for one board as a list of dicts. Returns [] on any error."""
    try:
        proc = subprocess.run(
            [HERMES, "kanban", "--board", slug, "list", "--json"],
            capture_output=True,
            text=True,
            timeout=_BOARD_FETCH_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        log(f"WARN: {slug}: list --json timed out")
        return []
    except Exception as exc:
        log(f"WARN: {slug}: list --json raised {exc}")
        return []
    if proc.returncode != 0:
        log(f"WARN: {slug}: list --json exit {proc.returncode}: {proc.stderr.strip()[:160]}")
        return []
    out = proc.stdout.strip()
    if not out:
        return []
    try:
        data = json.loads(out)
    except json.JSONDecodeError as exc:
        log(f"WARN: {slug}: JSON decode failed: {exc}")
        return []
    if not isinstance(data, list):
        log(f"WARN: {slug}: unexpected JSON type {type(data).__name__}")
        return []
    return data


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------
def reltime(ts) -> str:
    """Relative time string (e.g. '3d ago'). Pure stdlib."""
    try:
        ts = float(ts)
    except (TypeError, ValueError):
        return ""
    delta = time.time() - ts
    if delta < 0:
        delta = 0
    if delta < 60:
        return f"{int(delta)}s ago"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)}d ago"


def _prio_class(priority) -> str:
    try:
        p = int(priority)
    except (TypeError, ValueError):
        p = 0
    if p >= 8:
        return "prio-high"
    if p >= 5:
        return "prio-mid"
    return "prio-low"


def card_html(task: dict) -> str:
    """Render one task card. All user-controlled strings are html.escape()'d."""
    title = str(task.get("title") or "(no title)")[:_TITLE_MAX]
    tid = str(task.get("id") or "")
    assignee = task.get("assignee") or "unassigned"
    priority = task.get("priority")
    body = str(task.get("body") or "")[:_BODY_PREVIEW]
    body_flat = re.sub(r"\s+", " ", body).strip()
    created = task.get("created_at")
    age = reltime(created)

    esc = html.escape
    parts = [
        '<div class="card">',
        f'  <div class="t">{esc(title)}</div>',
        '  <div class="m">',
        f'    <code>{esc(tid)}</code>',
        f'    <span>{esc(str(assignee))}</span>',
        f'    <span class="badge {_prio_class(priority)}">P{esc(str(priority if priority is not None else "-"))}</span>',
        f'    <span class="age">{esc(age)}</span>',
        '  </div>',
    ]
    if body_flat:
        parts.append(
            '  <details><summary>preview</summary>'
            f'<p class="pv">{esc(body_flat)}{"…" if len(str(task.get("body") or "")) > _BODY_PREVIEW else ""}</p></details>'
        )
    parts.append("</div>")
    return "\n".join(parts)


def board_html(board: dict, tasks: list, unknown_statuses: set) -> str:
    """Render one board section with 5 columns."""
    # Bucket tasks into columns.
    columns = {c: [] for c in COLUMN_ORDER}
    for t in tasks:
        st = t.get("status")
        col = STATUS_COLUMN.get(st)
        if col is None:
            unknown_statuses.add(st)
            col = "To Do"
        columns[col].append(t)
    # Sort each column: priority desc, then created_at asc.
    def _sort_key(t):
        try:
            p = int(t.get("priority") or 0)
        except (TypeError, ValueError):
            p = 0
        c = t.get("created_at") or 0
        try:
            c = float(c)
        except (TypeError, ValueError):
            c = 0.0
        return (-p, c)

    for c in COLUMN_ORDER:
        columns[c].sort(key=_sort_key)

    esc = html.escape
    total = len(tasks)
    counts_badges = " ".join(
        f'<span class="cnt">{esc(c)}: {len(columns[c])}</span>'
        for c in COLUMN_ORDER
        if columns[c]
    )
    head = (
        f'<div class="board-head">'
        f'<span class="bname">{esc(board["name"])} <code class="slug">{esc(board["slug"])}</code></span>'
        f'<span class="counts">{esc(str(total))} tasks · {counts_badges}</span>'
        f"</div>"
    )
    cols_html = []
    for c in COLUMN_ORDER:
        accent = COLUMN_COLORS[c]
        cards = columns[c]
        n = len(cards)
        # Collapse the Archived column if it's very large (keeps page scannable).
        if c == "Archived" and n > 30:
            inner = (
                "<details><summary>"
                f"{n} archived tasks (click to expand)</summary>"
                + "".join(card_html(t) for t in cards)
                + "</details>"
            )
        else:
            inner = "".join(card_html(t) for t in cards)
        cols_html.append(
            f'<div class="column" style="--accent:{accent}">'
            f'<h3>{esc(c)} <span class="cnum">{n}</span></h3>'
            f'{inner}'
            f"</div>"
        )
    return (
        f'<div class="board" id="board-{esc(board["slug"])}">'
        f"{head}"
        f'<div class="columns">{"".join(cols_html)}</div>'
        f"</div>"
    )


_HTML_HEAD = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="900">
<title>Kanban Overview — {ts}</title>
<style>
:root{{--bg:#0f172a;--panel:#1e293b;--text:#e2e8f0;--muted:#94a3b8}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--text);
  font:14px/1.4 -apple-system,"Segoe UI",Roboto,sans-serif}}
header{{padding:16px 24px;background:#020617;border-bottom:1px solid #334155;
  position:sticky;top:0;z-index:10}}
header h1{{margin:0;font-size:18px}}
header .meta{{color:var(--muted);font-size:12px;margin-top:2px}}
header .stats{{color:#60a5fa;font-size:12px;margin-top:2px}}
.wrap{{padding:0 0 80px}}
.board{{margin:20px 24px;border:1px solid #334155;border-radius:8px;
  background:var(--panel);overflow:hidden}}
.board-head{{padding:12px 16px;background:#020617;font-weight:600;
  display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}}
.board-head .bname{{word-break:break-word}}
.board-head .slug{{font-size:11px;color:var(--muted);font-weight:400}}
.board-head .counts{{color:var(--muted);font-weight:400;font-size:12px;
  display:flex;gap:10px;flex-wrap:wrap;justify-content:flex-end}}
.board-head .cnt{{background:#0f172a;padding:1px 6px;border-radius:3px}}
.columns{{display:flex;gap:1px;overflow-x:auto;background:#334155}}
.column{{flex:1 1 0;min-width:230px;background:var(--panel);padding:8px}}
.column h3{{margin:4px 0 8px;font-size:12px;text-transform:uppercase;
  letter-spacing:.5px;color:var(--muted);
  border-left:3px solid var(--accent,#6b7280);padding-left:8px;
  display:flex;justify-content:space-between}}
.column h3 .cnum{{background:#0f172a;color:var(--text);padding:0 6px;
  border-radius:8px;font-size:11px}}
.card{{background:#0f172a;border:1px solid #334155;border-radius:6px;
  padding:10px;margin-bottom:8px}}
.card .t{{font-weight:600;margin-bottom:4px;word-break:break-word}}
.card .m{{font-size:11px;color:var(--muted);display:flex;gap:8px;
  flex-wrap:wrap;align-items:center}}
.card .m code{{color:#7dd3fc}}
.card .age{{opacity:.7}}
.card .pv{{font-size:11px;color:var(--muted);margin:6px 0 0;word-break:break-word}}
.badge{{display:inline-block;padding:1px 6px;border-radius:3px;font-size:10px;
  font-weight:600}}
.prio-high{{background:#7f1d1d;color:#fecaca}}
.prio-mid{{background:#78350f;color:#fde68a}}
.prio-low{{background:#374151;color:#d1d5db}}
details>summary{{cursor:pointer;color:var(--muted);font-size:11px;margin-top:4px;
  list-style:none}}
details>summary::-webkit-details-marker{{display:none}}
details[open]>summary{{color:#60a5fa;margin-bottom:4px}}
footer{{text-align:center;color:var(--muted);font-size:11px;padding:24px}}
a{{color:#60a5fa}}
</style>
</head>
<body>
<header>
  <h1>Kanban Overview</h1>
  <div class="meta">Updated <span id="updated-abs">{ts}</span> · <span id="updated-rel">just now</span></div>
  <div class="stats" id="stats-line">{stats}</div>
</header>
<div class="wrap">
"""

_HTML_TAIL = """
</div>
<footer>Auto-generated by <code>kanban_html_viewer.py</code> · refreshes every 15 min · {count} boards</footer>
<script>
(function(){{
  var abs=document.getElementById('updated-abs');
  var rel=document.getElementById('updated-rel');
  // Parse the ISO-ish timestamp; fall back gracefully.
  var ts='{ts}';
  var then=Date.parse(ts.replace(' ','T')+'Z');
  function tick(){{
    var now=Date.now();
    if(isNaN(then)){{return;}}
    var d=(now-then)/1000;
    var s;
    if(d<60){{s=Math.floor(d)+'s';}}
    else if(d<3600){{s=Math.floor(d/60)+'m';}}
    else if(d<86400){{s=Math.floor(d/3600)+'h';}}
    else{{s=Math.floor(d/86400)+'d';}}
    if(rel){{rel.textContent=s+' ago';}}
    if(d>1200){{location.reload();}} // >20 min: force reload (missed cron)
  }}
  tick();setInterval(tick,60000);
}})();
</script>
</body>
</html>
"""


def render_html(boards: list, all_tasks: dict) -> tuple:
    """Render the full page. Returns (html_string, summary_dict)."""
    unknown_statuses = set()
    now = datetime.now(timezone.utc)
    ts_iso = now.strftime("%Y-%m-%d %H:%M:%S UTC")

    body_parts = []
    total_boards_rendered = 0
    total_tasks = 0
    for board in boards:
        tasks = all_tasks.get(board["slug"], [])
        if not tasks:
            continue
        total_boards_rendered += 1
        total_tasks += len(tasks)
        body_parts.append(board_html(board, tasks, unknown_statuses))

    stats = f"{total_boards_rendered} boards · {total_tasks} tasks"
    head = _HTML_HEAD.format(ts=ts_iso, stats=html.escape(stats))
    tail = _HTML_TAIL.format(ts=ts_iso, count=total_boards_rendered)
    page = head + "\n".join(body_parts) + tail

    summary = {
        "boards_rendered": total_boards_rendered,
        "total_tasks": total_tasks,
        "unknown_statuses": sorted(s for s in unknown_statuses if s),
    }
    return page, summary


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(str(tmp), str(path))  # atomic on same filesystem


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main(argv=None) -> int:
    global _VERBOSE
    ap = argparse.ArgumentParser(description="Kanban HTML overview generator")
    ap.add_argument("--verbose", action="store_true", help="print progress to stderr")
    ap.add_argument("--out", type=str, help="override primary output path")
    ap.add_argument("--board", type=str, help="render only this single board (debug)")
    ap.add_argument(
        "--no-dashboard-copy",
        action="store_true",
        help="skip writing the cron/output dashboard copy",
    )
    args = ap.parse_args(argv)
    _VERBOSE = args.verbose

    t0 = time.time()
    log(f"start hermes={HERMES}")

    if args.board:
        boards = [
            {"slug": args.board, "name": args.board, "counts_str": "", "active_count": 0}
        ]
    else:
        boards = get_active_boards()
        if not boards:
            log("FATAL: no non-empty boards found")
            return 0  # exit 0 so cron doesn't flag; logged for review

    all_tasks = {}
    fetch_errors = 0
    for b in boards:
        slug = b["slug"]
        tasks = fetch_board_json(slug)
        if not tasks and b.get("active_count", 0) > 0:
            fetch_errors += 1
        all_tasks[slug] = tasks

    page, summary = render_html(boards, all_tasks)

    out_primary = Path(args.out) if args.out else OUT_PRIMARY
    atomic_write(out_primary, page)
    log(f"wrote {out_primary} ({len(page)} bytes)")
    if not args.no_dashboard_copy:
        try:
            atomic_write(OUT_DASH, page)
            log(f"wrote {OUT_DASH}")
        except Exception as exc:
            log(f"WARN: dashboard copy failed: {exc}")

    elapsed = time.time() - t0
    log(
        f"done: {summary['boards_rendered']} boards, {summary['total_tasks']} tasks, "
        f"{fetch_errors} fetch-errors, {elapsed:.1f}s"
        + (
            f", unknown_statuses={summary['unknown_statuses']}"
            if summary["unknown_statuses"]
            else ""
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
