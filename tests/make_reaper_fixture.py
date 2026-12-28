#!/usr/bin/env python3
"""make_reaper_fixture.py — build a hermetic kanban+workspace fixture.

Usage:  python3 make_reaper_fixture.py <root>
Creates a fake $HOME under <root> with board DBs and workspace trees that
exercise every branch of worktree-build-artifact-reaper.sh.  Touch nothing real:
the caller exports HOME=<root> and REAPER_KANBAN_HOME=<root>/.hermes/kanban.

Layout (all under <root>):
  .hermes/kanban/boards/test/kanban.db      cards below
  .hermes/kanban/reaper-protect.txt         protects worktrees/protected-ws
  remotes/<name>.git                        bare "upstream" remotes
  worktrees/<name>/{target,node_modules,...}

Cards (status, path, kind) and expected verdicts:
  done      worktrees/t_done/target            git+pushed  -> DELETE
  done      worktrees/t_old_ok/node_modules    git+pushed  -> DELETE
  cancelled worktrees/t_cancelled/target       git+pushed  -> DELETE
  (none)    worktrees/orphan_ws/node_modules   git+pushed  -> DELETE (orphan)
  (none)    worktrees/coldrev-sentinel/nm      git+pushed  -> SKIP board-text-ref
  done      worktrees/t_dirty/node_modules     dirty tree  -> SKIP needs-decision:dirty
  done      worktrees/t_unpushed/node_modules  unpushed    -> SKIP needs-decision:unpushed
  done      worktrees/t_nogit/node_modules     no git      -> SKIP needs-decision:not-a-git-repo
  done      worktrees/t_building/target        live cargo  -> SKIP live-build-proc
  ready     worktrees/t_active/lib/node_modules           -> SKIP active
  todo      worktrees/t_todo/node_modules                 -> SKIP active
  blocked   worktrees/t_blocked/node_modules   20d old    -> SKIP unless --include-blocked
  done      worktrees/t_fresh/node_modules                -> SKIP fresh(<48h)
  done      worktrees/t_tracked/node_modules   git+pushed, tracked content -> SKIP git-tracked
  done      worktrees/t_small/node_modules                -> SKIP small
  dir       worktrees/t_shared/inst/node_modules          -> SKIP protected-kind
  (none)    worktrees/t_symlink/node_modules              -> SKIP symlink
  done      worktrees/protected-ws/node_modules           -> SKIP protected(protect file)
  done      worktrees/t_holder/node_modules               -> SKIP open-fd (holder process)
  (none)    repos/proj/node_modules (project root) git+pushed -> DELETE (class project)
"""
import os
import sqlite3
import subprocess
import sys
import time

DAY = 86400


def mkdirs(p):
    os.makedirs(p, exist_ok=True)


def touch_big(path, mb, age_days):
    """Create a file of ~mb MB with an mtime of age_days days ago."""
    mkdirs(path)
    f = os.path.join(path, "blob.bin")
    with open(f, "wb") as fh:
        fh.write(b"\0" * (mb * 1024 * 1024))
    ts = time.time() - age_days * DAY
    os.utime(f, (ts, ts))
    os.utime(path, (ts, ts))


def git(args, cwd):
    subprocess.run(["git"] + args, cwd=cwd, check=True, capture_output=True)


def git_repo(root, rel, pushed=True, dirty=False, unpushed=0):
    """Create a small git checkout at <root>/<rel> with a bare upstream remote.

    `pushed`   -> HEAD is contained by refs/remotes/origin/main
    `dirty`    -> an uncommitted file is left behind
    `unpushed` -> N extra local-only commits
    Returns the checkout path.
    """
    path = os.path.join(root, rel)
    mkdirs(path)
    ident = ["-c", "user.email=t@t", "-c", "user.name=t"]
    git(["init", "-q", "-b", "main", path], root)
    git(ident + ["commit", "-q", "--allow-empty", "-m", "init"], path)
    if pushed:
        bare = os.path.join(root, "remotes", rel.replace("/", "_") + ".git")
        mkdirs(os.path.dirname(bare))
        git(["init", "--bare", "-q", bare], root)
        git(["remote", "add", "origin", bare], path)
        git(["push", "-q", "origin", "main:refs/heads/main"], path)
    for i in range(unpushed):
        git(ident + ["commit", "-q", "--allow-empty", "-m", "local%d" % i], path)
    if dirty:
        with open(os.path.join(path, "uncommitted.txt"), "w") as fh:
            fh.write("local edit\n")
    return path


def main():
    root = os.path.abspath(sys.argv[1])
    if os.listdir(root):
        print("FATAL: %s is not empty" % root, file=sys.stderr)
        return 2
    HOME = root
    wt = os.path.join(HOME, "worktrees")
    kb = os.path.join(HOME, ".hermes", "kanban")

    # ---- cards ---------------------------------------------------------------
    cards = [
        ("done", "worktrees/t_done", "worktree"),
        ("done", "worktrees/t_old_ok", "worktree"),
        ("ready", "worktrees/t_active", "worktree"),
        ("blocked", "worktrees/t_blocked", "worktree"),
        ("done", "worktrees/t_fresh", "worktree"),
        ("done", "worktrees/t_tracked", "worktree"),
        ("done", "worktrees/t_small", "worktree"),
        ("done", "worktrees/t_holder", "worktree"),
        ("dir", "worktrees/t_shared/inst", "dir"),
        ("done", "worktrees/protected-ws", "worktree"),
        ("cancelled", "worktrees/t_cancelled", "worktree"),
        ("todo", "worktrees/t_todo", "worktree"),
        ("done", "worktrees/t_dirty", "worktree"),
        ("done", "worktrees/t_unpushed", "worktree"),
        ("done", "worktrees/t_nogit", "worktree"),
        ("done", "worktrees/t_building", "worktree"),
    ]
    boards = os.path.join(kb, "boards", "test")
    mkdirs(boards)
    db = os.path.join(boards, "kanban.db")
    if os.path.exists(db):
        os.remove(db)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, workspace_path TEXT, "
                "workspace_kind TEXT, title TEXT, body TEXT, result TEXT)")
    con.execute("CREATE TABLE task_comments (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, "
                "author TEXT, body TEXT)")
    for i, (status, rel, kind) in enumerate(cards):
        con.execute("INSERT INTO tasks (id,status,workspace_path,workspace_kind,title,body) "
                    "VALUES (?,?,?,?,?,?)",
                    ("t%03d" % i, status, os.path.join(HOME, rel), kind, "fixture card", ""))
    # a NON-terminal card whose comment merely mentions a scratch dir: that is
    # live review evidence (t_f978b464 pass-4 case) and must protect the path.
    con.execute("INSERT INTO tasks (id,status,workspace_path,workspace_kind,title,body) "
                "VALUES ('t999','review',NULL,'worktree','review round 5',?)",
                ("cold cross-family review scratch: %s" % os.path.join(wt, "coldrev-sentinel"),))
    con.execute("INSERT INTO task_comments (task_id,author,body) VALUES ('t999','reviewer',?)",
                ("round 5 evidence lives in %s" % os.path.join(wt, "coldrev-sentinel"),))
    con.commit()
    con.close()

    # ---- eligible units (git-clean, pushed, stale 30d) -----------------------
    for rel, target in (("worktrees/t_done", "target"),
                        ("worktrees/t_old_ok", "node_modules"),
                        ("worktrees/t_cancelled", "target"),
                        ("worktrees/orphan_ws", "node_modules"),
                        ("worktrees/coldrev-sentinel", "node_modules"),
                        ("worktrees/t_building", "target")):
        git_repo(HOME, rel)
        touch_big(os.path.join(HOME, rel, target), 3, 30)

    # consolidation guard negatives
    git_repo(HOME, "worktrees/t_dirty", dirty=True)
    touch_big(os.path.join(HOME, "worktrees/t_dirty", "node_modules"), 3, 30)
    git_repo(HOME, "worktrees/t_unpushed", unpushed=1)
    touch_big(os.path.join(HOME, "worktrees/t_unpushed", "node_modules"), 3, 30)
    touch_big(os.path.join(wt, "t_nogit", "node_modules"), 3, 30)

    # protected: active card, nested below the workspace root
    touch_big(os.path.join(wt, "t_active", "lib", "node_modules"), 3, 30)
    # protected: todo card (not started) + shared 'dir' kind
    touch_big(os.path.join(wt, "t_todo", "node_modules"), 3, 30)
    touch_big(os.path.join(wt, "t_shared", "inst", "node_modules"), 3, 30)
    # blocked: policy-gated (20d: eligible at 14d, NOT at the 30d default).
    # Consolidated git checkout so the only reason it stays is the blocked tier.
    git_repo(HOME, "worktrees/t_blocked")
    touch_big(os.path.join(wt, "t_blocked", "node_modules"), 3, 20)
    # fresh: hard 48h floor
    touch_big(os.path.join(wt, "t_fresh", "node_modules"), 3, 0.2)
    # fresh by policy (2 days, floor is 48h) -> SKIP fresh(<7d)
    touch_big(os.path.join(wt, "t_fresh_policy", "build"), 3, 4)
    # small (empty -> below any min-size)
    touch_big(os.path.join(wt, "t_small", "node_modules"), 0, 30)
    # holder (an external process keeps a file open inside).  The holder file is
    # created first and BOTH the file and its directory mtime are then backdated:
    # creating held.txt bumps the node_modules mtime, which would otherwise make
    # the tree fail the freshness gate before the open-fd guard is ever reached.
    git_repo(HOME, "worktrees/t_holder")
    touch_big(os.path.join(wt, "t_holder", "node_modules"), 3, 30)
    with open(os.path.join(wt, "t_holder", "node_modules", "held.txt"), "w") as fh:
        fh.write("held\n")
    ts = time.time() - 30 * DAY
    os.utime(os.path.join(wt, "t_holder", "node_modules", "held.txt"), (ts, ts))
    os.utime(os.path.join(wt, "t_holder", "node_modules"), (ts, ts))
    # symlinked build tree (must never be followed: it aliases a real dir)
    real = os.path.join(HOME, "realstore")
    touch_big(real, 3, 30)
    mkdirs(os.path.join(wt, "t_symlink"))
    os.symlink(real, os.path.join(wt, "t_symlink", "node_modules"))

    # git-tracked content inside a CONSOLIDATED build tree: only the
    # git-tracked-content veto may stop this one.
    repo = git_repo(HOME, "worktrees/t_tracked")
    mkdirs(os.path.join(repo, "node_modules"))
    with open(os.path.join(repo, "node_modules", "checked-in.js"), "w") as fh:
        fh.write("// tracked\n")
        fh.write("x" * (2 * 1024 * 1024))
    ident = ["-c", "user.email=t@t", "-c", "user.name=t"]
    git(["add", "-A"], repo)
    git(ident + ["commit", "-q", "-m", "track node_modules"], repo)
    git(["push", "-q", "origin", "main:refs/heads/main"], repo)
    ts = time.time() - 30 * DAY
    for dirpath, _dirnames, filenames in os.walk(repo):
        if ".git" in dirpath:
            continue
        for f in filenames:
            os.utime(os.path.join(dirpath, f), (ts, ts))
        os.utime(dirpath, (ts, ts))

    # protected-ws via the protect file
    touch_big(os.path.join(wt, "protected-ws", "node_modules"), 3, 30)
    mkdirs(kb)
    with open(os.path.join(kb, "reaper-protect.txt"), "w") as fh:
        fh.write("# fixture protect list\n%s\n" % os.path.join(HOME, "worktrees", "protected-ws"))

    # ---- project root ($HOME/repos, the 2026-09-13 scope extension) ----------
    git_repo(HOME, "repos/proj")
    touch_big(os.path.join(HOME, "repos", "proj", "node_modules"), 3, 30)

    print(root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
