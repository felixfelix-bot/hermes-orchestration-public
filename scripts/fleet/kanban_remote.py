#!/usr/bin/env python3
"""kanban_remote.py — thin SSH wrapper around the board-authority host's `hermes kanban`.

D-121 Phase 2 ("single kanban authority"); consistent with ADR-012/013 (one
interchangeable node class, git-backed shared kanban).

Why this exists
---------------
Two nodes used to share one board by rsyncing a live `kanban.db` (WAL) every
30 s — a single-writer SQLite file written by two processes over a network
filesystem. That is the multi-writer corruption class D-121 set out to remove,
and it was retired by ADR-013 (git-backed kanban) plus this tool.

The rule this wrapper enforces: **one writer per board**. A non-authority node
never mounts, rsyncs, copies or otherwise writes a remote `kanban.db`. Every
read and every mutation is executed by the *authority host's own* `hermes`
process over SSH, so SQLite's single-writer guarantee holds and no board bytes
cross the wire as a file.

If `hermes kanban <verb>` already works locally on this node, the board is
local — do not use this tool. Use it from a peer that needs to read or mutate a
board that is authoritative elsewhere.

Usage
-----
    kanban_remote.py probe                       # reachability + authority identity
    kanban_remote.py boards                      # board list on the authority
    kanban_remote.py --board B ls [extra args…]
    kanban_remote.py --board B show <task>
    kanban_remote.py --board B claim <task> [--ttl 900]
    kanban_remote.py --board B complete <task> [--summary S] [--result R]
    kanban_remote.py --board B comment <task> <text…>
    kanban_remote.py --board B block <task> <reason…> [--kind needs_input]
    kanban_remote.py --board B unblock <task> <reason…>
    kanban_remote.py --board B create --urgency now --assignee <p> --body B <title>
    kanban_remote.py --board B raw <verb> [args…]   # escape hatch, still authority-only

Global flags (parsed from anywhere; verb arguments follow the verb verbatim):
    --dry-run       print the remote argv and the ssh argv; execute nothing
    --no-verify     skip the authority-identity assertion
    --host H        authority host (default $KANBAN_AUTHORITY_HOST or node-b)
    --env K=V       export K=V for the remote command (repeatable)

`create` and the urgency gate
-----------------------------
The `hermes` launcher routes any argv containing `create` through
`urgency_gate.py`, which strips `--urgency` and re-appends it — and on the live
authority that mangling makes argparse read the TITLE as the flag's value
(`hermes: error: unrecognized arguments: --urgency <title>`, nothing created).
So this wrapper strips `--urgency <level>` itself, runs the create with
`HERMES_URGENCY_EXEMPT=1` (the documented automation escape, logged), reads the
new task id back out of the output, and then stamps the urgency on the
authority with `~/.hermes/scripts/hermes-urgency set <board> <id> <level>`.
Net effect: `--urgency` is honoured, and the card is created `ready` +
classified instead of silently parked `scheduled` with a NULL urgency.

Environment
-----------
    KANBAN_AUTHORITY_HOST        ssh alias / host of the board authority (default: node-b)
    KANBAN_AUTHORITY_HOSTNAME    expected remote `hostname` (default: fleet-DQ05proplus)
    KANBAN_AUTHORITY_IDENTITY    ssh private key path (default: ~/.ssh/id_node-b)
    KANBAN_AUTHORITY_HERMES      remote hermes binary (default: hermes from PATH)
    KANBAN_AUTHORITY_SSH_OPTS    extra ssh options (space separated)
    KANBAN_AUTHORITY_CONNECT_TIMEOUT  seconds (default 8)

Exit codes
----------
    0  success
    2  usage error (including: refused a non-kanban verb or a board-file operation)
    3  authority unreachable, or the remote identity is not the configured authority
    4  the remote `hermes` binary is missing
    N  whatever the remote `hermes kanban` / stamp step exited with (propagated)

The wrapper NEVER falls back to a local write. A dead authority is a loud
failure, not a silent split-brain.
"""
from __future__ import annotations

import argparse
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_HOST = os.environ.get("KANBAN_AUTHORITY_HOST", "node-b")
DEFAULT_HOSTNAME = os.environ.get("KANBAN_AUTHORITY_HOSTNAME", "fleet-DQ05proplus")
DEFAULT_IDENTITY = os.environ.get(
    "KANBAN_AUTHORITY_IDENTITY", str(Path.home() / ".ssh" / "id_node-b")
)
DEFAULT_HERMES = os.environ.get("KANBAN_AUTHORITY_HERMES", "hermes")
DEFAULT_CONNECT_TIMEOUT = os.environ.get("KANBAN_AUTHORITY_CONNECT_TIMEOUT", "8")
REMOTE_PATH_PREFIX = "PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

# Verbs we are willing to forward. Everything here is a `hermes kanban` verb; the
# allowlist exists so this tool can never be repurposed into a remote file-copy
# primitive (e.g. a stray `rsync`/`cp` verb), which is exactly the class of
# operation D-121 retired.
ALLOWED_VERBS = {
    "boards", "list", "ls", "show", "stats", "assignees",
    "claim", "reclaim", "reassign", "heartbeat",
    "complete", "block", "unblock", "schedule", "promote", "archive",
    "comment", "link", "unlink", "request-review", "request-changes",
    "reopen-review", "create", "edit", "set-model", "runs", "log", "context",
}

# Tokens that mean somebody is trying to move board FILES over this wrapper.
FORBIDDEN_TOKENS = ("rsync", "scp", "sftp", "cp", "mv", "dd", "tar")


def file_op_tokens(verb: str, args: list[str]) -> list[str]:
    """Return the tokens that look like a board-file operation.

    Deliberately scans ONLY the verb and (for `raw`) its sub-verb — never card
    text. A card body may legitimately mention `kanban.db` or `rsync` (this
    wrapper's own documentation does), and a positional reason string on
    `comment`/`block` is data, not a command. Refusing on those was a real
    false positive (2026-10-11): `create --body "... kanban.db ..."` was
    rejected before it ever reached the authority.
    """
    bad: list[str] = []
    if verb in FORBIDDEN_TOKENS or verb.endswith(".db"):
        bad.append(verb)
    if verb == "raw" and args:
        sub = args[0]
        if sub in FORBIDDEN_TOKENS or sub.endswith(".db"):
            bad.append(sub)
    return bad


TASK_ID_RE = re.compile(r"\bt_[0-9a-f]{6,12}\b")


def ssh_argv(host: str, identity: str | None, connect_timeout: str, extra: list[str]) -> list[str]:
    """Build the ssh argv (no remote command yet). Pure function — unit tested."""
    argv = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={connect_timeout}",
        "-o", "ServerAliveInterval=10",
    ]
    if identity:
        argv += ["-i", identity, "-o", "IdentitiesOnly=yes"]
    argv += list(extra)
    argv.append(host)
    return argv


def remote_shell_command(board: str | None, verb: str, args: list[str],
                         hermes_bin: str = DEFAULT_HERMES,
                         env: dict[str, str] | None = None,
                         script: str | None = None) -> str:
    """Build the single remote shell string: `[ENV=…] hermes kanban …`.

    ssh runs this through the remote login shell non-interactively, so
    `~/.local/bin` (the hermes launcher) is not on PATH by default — pin it.
    `--board` is a GLOBAL flag and must precede the subcommand.

    `script` overrides the kanban argv entirely (used for the urgency stamp,
    which is `hermes-urgency`, not `hermes kanban`).
    """
    pre = REMOTE_PATH_PREFIX
    for k, v in (env or {}).items():
        pre = f"{k}={shlex.quote(v)} " + pre
    if script is not None:
        return pre + " " + script
    parts: list[str] = [hermes_bin, "kanban"]
    if board:
        parts += ["--board", board]
    parts.append(verb)
    parts += list(args)
    # The PATH/ENV prefix is emitted UNQUOTED on purpose: quoting it would turn
    # `K=V cmd` into a single word and the remote shell would try to execute a
    # binary literally named "PATH=$HOME/...".
    return pre + " " + " ".join(shlex.quote(p) for p in parts)


def split_urgency(args: list[str]) -> tuple[list[str], str | None]:
    """Pop `--urgency <lvl>` / `--urgency=<lvl>` out of the verb arguments."""
    out: list[str] = []
    lvl: str | None = None
    i = 0
    while i < len(args):
        t = args[i]
        if t == "--urgency" and i + 1 < len(args):
            lvl, i = args[i + 1], i + 2
            continue
        if t.startswith("--urgency="):
            lvl, i = t.split("=", 1)[1], i + 1
            continue
        out.append(t)
        i += 1
    return out, lvl


def _probe_remote(host: str, identity: str | None, connect_timeout: str,
                  extra: list[str], hermes_bin: str) -> tuple[int, str]:
    """Return (rc, stdout) of an identity probe on the authority.

    rc: 0 ok, 3 ssh/identity failure, 4 hermes missing on the remote.
    """
    probe = (
        "hostname; "
        f"{REMOTE_PATH_PREFIX} "
        f"command -v {shlex.quote(hermes_bin)} >/dev/null 2>&1 && echo HERMES_OK || echo HERMES_MISSING"
    )
    argv = ssh_argv(host, identity, connect_timeout, extra) + [probe]
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=45)
    except (subprocess.TimeoutExpired, OSError):
        return 3, ""
    if p.returncode != 0:
        return 3, p.stderr.strip()
    out = p.stdout.strip()
    if "HERMES_MISSING" in out:
        return 4, out
    return 0, out


def _run_ssh(a, extra: list[str], remote: str, capture: bool = False):
    argv = ssh_argv(a.host, a.identity, a.connect_timeout, extra) + [remote]
    try:
        return subprocess.run(argv, capture_output=capture, text=True, timeout=None)
    except OSError as e:
        print(f"kanban_remote: ssh failed: {e}", file=sys.stderr)
        raise AuthorityError(str(e))


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="kanban_remote.py",
        description="Thin SSH wrapper: run `hermes kanban` on the board-authority host "
                    "(one writer per board; never moves kanban.db files).",
    )
    ap.add_argument("--host", default=DEFAULT_HOST,
                    help=f"authority ssh host/alias (default {DEFAULT_HOST})")
    ap.add_argument("--board", default=os.environ.get("KANBAN_BOARD"),
                    help="board slug (global flag, passed before the subcommand)")
    ap.add_argument("--identity", default=DEFAULT_IDENTITY, help="ssh private key")
    ap.add_argument("--hermes", default=DEFAULT_HERMES, help="remote hermes binary")
    ap.add_argument("--connect-timeout", default=DEFAULT_CONNECT_TIMEOUT)
    ap.add_argument("--ssh-opt", action="append", default=[],
                    help="extra ssh option (repeatable)")
    ap.add_argument("--env", action="append", default=[],
                    help="KEY=VALUE exported for the remote command (repeatable)")
    ap.add_argument("--expect-hostname", default=DEFAULT_HOSTNAME,
                    help="required remote `hostname` (authority identity assertion)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-verify", action="store_true",
                    help="skip the authority-identity assertion")
    # NOTE: no argparse positionals. Global flags are parsed from anywhere and
    # everything still unknown (the verb + its arguments) is forwarded verbatim.
    # A `nargs=REMAINDER` positional would swallow `--dry-run` placed after the
    # verb and silently execute the command for real.
    a, rest = ap.parse_known_args(argv)
    if not rest:
        ap.error("a verb is required (probe, raw, or a hermes kanban verb)")
    a.verb, a.args = rest[0], rest[1:]

    extra = " ".join(os.environ.get("KANBAN_AUTHORITY_SSH_OPTS", "").split()).split()
    extra += a.ssh_opt
    env: dict[str, str] = {}
    for kv in a.env:
        if "=" not in kv:
            print(f"kanban_remote: --env wants KEY=VALUE, got '{kv}'", file=sys.stderr)
            return 2
        k, v = kv.split("=", 1)
        env[k] = v

    # ── refusal: this tool is not a file mover ──────────────────────────────
    bad = file_op_tokens(a.verb, list(a.args))
    if bad:
        print(f"kanban_remote: refusing {bad}: a board-file operation. "
              "The authority owns kanban.db; this wrapper only runs "
              "`hermes kanban` remotely.", file=sys.stderr)
        return 2

    if a.verb == "probe":
        if a.dry_run:
            print(shlex.join(ssh_argv(a.host, a.identity, a.connect_timeout, extra) + [
                f"{REMOTE_PATH_PREFIX} command -v {shlex.quote(a.hermes)} >/dev/null 2>&1 "
                "&& echo HERMES_OK || echo HERMES_MISSING"]))
            return 0
        rc, out = _probe_remote(a.host, a.identity, a.connect_timeout, extra, a.hermes)
        if rc == 3:
            print(f"kanban_remote: authority {a.host} unreachable ({out or 'ssh failed'})",
                  file=sys.stderr)
            return 3
        if rc == 4:
            print(f"kanban_remote: remote hermes binary '{a.hermes}' not found on {a.host}",
                  file=sys.stderr)
            return 4
        hostname = out.splitlines()[0].strip() if out else ""
        ok = hostname == a.expect_hostname
        print(f"authority={a.host} hostname={hostname} expected={a.expect_hostname} "
              f"identity={'OK' if ok else 'MISMATCH'}")
        return 0 if ok else 3

    # ── verb validation ─────────────────────────────────────────────────────
    verb = a.verb
    if verb == "raw":
        if not a.args:
            print("kanban_remote: raw needs a kanban verb", file=sys.stderr)
            return 2
        verb, a.args = a.args[0], a.args[1:]
    if verb not in ALLOWED_VERBS:
        print(f"kanban_remote: refusing verb '{verb}' — not in the kanban verb allowlist",
              file=sys.stderr)
        return 2

    stamp_cmd: str | None = None
    if verb == "create":
        a.args, urgency = split_urgency(list(a.args))
        if not urgency:
            print("kanban_remote: create requires an explicit --urgency "
                  "now|soon|defer|batch", file=sys.stderr)
            return 2
        # The launcher's substring-`create` gate mangles `--urgency` on the
        # authority; use the documented automation escape and stamp after.
        env.setdefault("HERMES_URGENCY_EXEMPT", "1")
        if a.board:
            stamp_cmd = (f"{REMOTE_PATH_PREFIX} $HOME/.hermes/scripts/hermes-urgency "
                         f"set {shlex.quote(a.board)} <TASK_ID> {shlex.quote(urgency)}")

    remote = remote_shell_command(a.board, verb, list(a.args), a.hermes, env or None)

    if a.dry_run:
        print(f"remote: {remote}")
        print(f"ssh:    {shlex.join(ssh_argv(a.host, a.identity, a.connect_timeout, extra) + [remote])}")
        if stamp_cmd:
            print(f"stamp:  {stamp_cmd}")
        return 0

    # ── authority identity assertion (default ON) ───────────────────────────
    if not a.no_verify:
        rc, out = _probe_remote(a.host, a.identity, a.connect_timeout, extra, a.hermes)
        if rc == 3:
            print(f"kanban_remote: authority {a.host} unreachable — refusing to fall back "
                  f"to a local board write ({out or 'ssh failed'})", file=sys.stderr)
            return 3
        if rc == 4:
            print(f"kanban_remote: remote hermes binary '{a.hermes}' not found on {a.host}",
                  file=sys.stderr)
            return 4
        hostname = (out.splitlines()[0].strip() if out else "")
        if hostname != a.expect_hostname:
            print(f"kanban_remote: {a.host} is '{hostname}', expected the authority "
                  f"'{a.expect_hostname}' — refusing", file=sys.stderr)
            return 3

    if verb != "create":
        try:
            return _run_ssh(a, extra, remote).returncode
        except AuthorityError:
            return 3

    # create: run, read the new id back out of the authority's own output, stamp.
    try:
        p = _run_ssh(a, extra, remote, capture=True)
    except AuthorityError:
        return 3
    sys.stdout.write(p.stdout or "")
    sys.stderr.write(p.stderr or "")
    if p.returncode != 0:
        return p.returncode
    m = TASK_ID_RE.search(p.stdout or "")
    if not m:
        print("kanban_remote: created but no task id found in the authority output — "
              "urgency NOT stamped; read it back with `ls`", file=sys.stderr)
        return p.returncode
    task_id = m.group(0)
    stamp = remote_shell_command(a.board, "create", [], a.hermes,
                                 None,
                                 script=(f"$HOME/.hermes/scripts/hermes-urgency set "
                                         f"{shlex.quote(a.board or '')} {shlex.quote(task_id)} "
                                         f"{shlex.quote(urgency)}"))
    # The urgency stamp is a second writer against the same board, and the
    # authority's own dispatcher may hold the DB for a moment — observed
    # 2026-10-11: `SQL fail-open (dryrun-t625b0ed4): database is locked`, rc=1,
    # card left parked `scheduled` with NULL urgency. Retry; a `set` that lands
    # also auto-unblocks the parked card back to `ready`.
    stamp_rc, attempts = None, 0
    while attempts < 3:
        attempts += 1
        try:
            s = _run_ssh(a, extra, stamp, capture=True)
        except AuthorityError:
            return 3
        stamp_rc = s.returncode
        if stamp_rc == 0 and "locked" not in ((s.stdout or "") + (s.stderr or "")):
            break
        if attempts < 3:
            time.sleep(3)
    sys.stdout.write(s.stdout or "")
    sys.stderr.write(s.stderr or "")
    if stamp_rc == 0:
        print(f"kanban_remote: created {task_id} on {a.host}:{a.board} "
              f"(urgency={urgency} stamped, attempts={attempts})")
    else:
        print(f"kanban_remote: created {task_id} on {a.host}:{a.board} but the urgency "
              f"stamp FAILED after {attempts} attempts (rc={stamp_rc}); the card is "
              f"parked `scheduled` with NULL urgency — re-run "
              f"`~/.hermes/scripts/hermes-urgency set {a.board} {task_id} {urgency}` "
              f"on the authority", file=sys.stderr)
    return 0 if stamp_rc == 0 else stamp_rc


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
