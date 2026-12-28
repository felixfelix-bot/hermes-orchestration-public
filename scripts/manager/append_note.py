#!/usr/bin/env python3
"""
append_note.py — per-context-window (per-signal-group) 4-field note helper.

Each context window / Signal group owns ONE file under state/notes/<group>.md.
This helper resolves the CURRENT group from the gateway session environment
(HERMES_SESSION_CHAT_NAME / _CHAT_ID, bridged into tool subprocesses), so a
note written from group A can never land in group B's file — and never in the
shared session-notes.md. session-notes.md is a REGENERATED pointer index, not a
notes target.

Appends a 4-field note (WHAT / WHY / OUTCOME / NEXT) to the group's file using
append mode 'a' — it NEVER rewrites or truncates the file. WHY is WARN-only
(operator decision D2a): a missing --why still appends with 'WHY: (not
captured)' and prints a warning to stderr; it never refuses and never exits
nonzero.

Usage:
  append_note.py --topic "TITLE" --what "..." [--why "..."] --outcome "..." \
                 --next "..." [--id KEY] [--source "name"] [--group NAME]

Options:
  --topic TITLE    Section title (required).
  --what TEXT      WHAT field (required).
  --why TEXT       WHY field (optional; WARN-only if omitted).
  --outcome TEXT   OUTCOME field (required).
  --next TEXT      NEXT field (required).
  --id KEY         Idempotency key. If KEY was already recorded in
                   state/.append-note-seen.json, exits 0 silently with no
                   append. Recorded on success.
  --source NAME    Optional source suffix appended to the date in the title.
  --group NAME     Override the resolved group (slug or display name). Default:
                   resolved from HERMES_SESSION_CHAT_NAME/_CHAT_ID; when the
                   session is not a messaging CW (CLI/cron/kanban) -> _default.
  --my-group       Print the resolved group slug + notes file path and exit.
  --list           Print every notes/*.md file + its first heading, then exit.
  --reindex        Regenerate session-notes.md from notes/*.md and exit.

State files (under STATE_DIR, default ~/.hermes/profiles/manager/state):
  notes/<group>.md   the per-group live notes file (append-only)
  session-notes.md   regenerated pointer index (never appended to)
  .append-note-seen.json    list of seen --id keys
  notes/INDEX.md           cold-archive index (kept in sync one line)

Environment:
  APPEND_NOTE_STATE_DIR     override STATE_DIR (used by tests).
  HERMES_SESSION_PLATFORM   "signal"/"telegram"/...  (messaging => group notes)
  HERMES_SESSION_CHAT_NAME  group display name -> slug (preferred)
  HERMES_SESSION_CHAT_ID    fallback identity when name is absent
  HERMES_SESSION_SOURCE     "cli"/"cron"/"kanban"/... (non-messaging => _default)
"""

import argparse
import datetime
import json
import os
import re
import sys

DEFAULT_STATE_DIR = os.path.expanduser("~/.hermes/profiles/manager/state")

# Non-messaging session surfaces never own a context-window group. Mirrors
# gateway.session_context.NON_MESSAGING_SESSION_SURFACES (kept local so this
# stays python3-stdlib-only).
NON_MESSAGING_SURFACES = frozenset(
    {
        "",
        "api_server",
        "cli",
        "codex",
        "desktop",
        "gateway",
        "kanban",
        "local",
        "msgraph_webhook",
        "tool",
        "tui",
        "webhook",
    }
)

DEFAULT_GROUP = "_default"
_SLUG_MAX = 80


def _state_dir():
    return os.environ.get("APPEND_NOTE_STATE_DIR", DEFAULT_STATE_DIR)


def _seen_path(state_dir):
    return os.path.join(state_dir, ".append-note-seen.json")


def _notes_dir(state_dir):
    return os.path.join(state_dir, "notes")


def _index_path(state_dir):
    return os.path.join(_notes_dir(state_dir), "INDEX.md")


def _live_index_path(state_dir):
    return os.path.join(state_dir, "session-notes.md")


def slugify(name):
    """Filesystem-safe slug for a group/chat display name.

    Lowercase; runs of non-alphanumerics collapse to a single '-'; leading and
    trailing '-' stripped; capped length. The same rule is documented for CWs
    so a session can predict its own file name from its chat name.
    """
    if not name:
        return ""
    s = str(name).lower().strip()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    s = s.strip("-")
    return s[:_SLUG_MAX].strip("-")


def _load_seen(state_dir):
    path = _seen_path(state_dir)
    if not os.path.exists(path):
        return []
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (ValueError, OSError):
        return []


def _record_seen(state_dir, key):
    seen = _load_seen(state_dir)
    if key not in seen:
        seen.append(key)
    path = _seen_path(state_dir)
    with open(path, "w") as f:
        json.dump(seen, f, indent=2)
        f.write("\n")


def _session_group():
    """Resolve (slug, display_label) for the current session's context window.

    Returns the DEFAULT_GROUP slug when the session is not a messaging surface
    or carries no group identity. Reads os.environ because the gateway bridges
    the per-task session ContextVars into tool subprocess env (and strips them
    when no session is bound) — so a cron/CLI/kanban caller reliably falls back
    to the default.
    """
    platform = (os.environ.get("HERMES_SESSION_PLATFORM") or "").strip().lower()
    source = (os.environ.get("HERMES_SESSION_SOURCE") or "").strip().lower()
    if os.environ.get("HERMES_CRON_SESSION") == "1":
        return DEFAULT_GROUP, DEFAULT_GROUP
    # An explicit non-messaging source/platform (CLI/cron/kanban/desktop/...)
    # never owns a context-window group. An EMPTY source is fine as long as the
    # platform names a real messaging adapter.
    if source in NON_MESSAGING_SURFACES - {""}:
        return DEFAULT_GROUP, DEFAULT_GROUP
    if platform in NON_MESSAGING_SURFACES - {""} or platform == "":
        return DEFAULT_GROUP, DEFAULT_GROUP

    chat_name = (os.environ.get("HERMES_SESSION_CHAT_NAME") or "").strip()
    chat_id = (os.environ.get("HERMES_SESSION_CHAT_ID") or "").strip()

    slug = slugify(chat_name) if chat_name else ""
    label = chat_name or ""
    if not slug and chat_id:
        # chat_id may be prefixed like "group:<base64>" or a bare id/uuid.
        raw = chat_id.split(":", 1)[-1] if ":" in chat_id else chat_id
        slug = slugify(raw)
        label = chat_id
    if not slug:
        return DEFAULT_GROUP, DEFAULT_GROUP
    return slug, label


def _group_file(state_dir, group):
    return os.path.join(_notes_dir(state_dir), "%s.md" % group)


class AmbiguousGroupError(RuntimeError):
    """A messaging session has no resolvable group identity (2026-09-23 fix).

    ``_session_group()`` used to fall back to ``_default`` silently when the
    gateway had not bridged ``HERMES_SESSION_CHAT_NAME/_CHAT_ID`` into the tool
    subprocess; several groups' notes then piled into ``notes/_default.md``.
    A messaging session must now pass ``--group`` rather than silently target
    ``_default``.
    """


def _messaging_group_missing():
    """True when the session is a messaging surface but carries no group id."""
    if os.environ.get("HERMES_CRON_SESSION") == "1":
        return False
    platform = (os.environ.get("HERMES_SESSION_PLATFORM") or "").strip().lower()
    source = (os.environ.get("HERMES_SESSION_SOURCE") or "").strip().lower()
    if source in NON_MESSAGING_SURFACES - {""}:
        return False
    if platform in NON_MESSAGING_SURFACES - {""} or platform == "":
        return False
    chat_name = (os.environ.get("HERMES_SESSION_CHAT_NAME") or "").strip()
    chat_id = (os.environ.get("HERMES_SESSION_CHAT_ID") or "").strip()
    if chat_name and slugify(chat_name):
        return False
    if chat_id and slugify(chat_id.split(":", 1)[-1]):
        return False
    return True


def _group_header(label):
    return "# Session notes — %s\n\n" % label


def _ensure_group_file(filepath, label):
    """Create the group file with a stable header when it does not exist.

    Uses O_CREAT|O_EXCL so concurrent first-appends from two sessions cannot
    double-write the header; a loser just proceeds to append mode.
    """
    parent = os.path.dirname(filepath)
    if not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    if os.path.exists(filepath):
        return
    try:
        fd = os.open(filepath, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o664)
        with os.fdopen(fd, "w") as f:
            f.write(_group_header(label))
    except FileExistsError:
        pass


def _first_heading(filepath):
    """Return the file's first heading (first '## ' line, else first content)."""
    try:
        with open(filepath, encoding="utf-8") as f:
            for raw in f:
                line = raw.rstrip("\n")
                if not line.strip():
                    continue
                if line.startswith("# "):
                    continue
                if line.startswith("## "):
                    return line[3:].strip()
                return line.strip()
    except OSError:
        return ""
    return ""


def regen_live_index(state_dir):
    """Regenerate session-notes.md as a pointer index over notes/*.md.

    Deterministic (sorted file scan) and atomic (temp + os.replace), so any
    concurrent regen converges to the same bytes and a clobbered index costs
    nothing to rebuild. INDEX.md (cold archive index) is intentionally skipped.
    """
    notes = _notes_dir(state_dir)
    lines = []
    if os.path.isdir(notes):
        for name in sorted(os.listdir(notes)):
            if not name.endswith(".md") or name == "INDEX.md":
                continue
            path = os.path.join(notes, name)
            if not os.path.isfile(path):
                continue
            heading = _first_heading(path)
            group = name[:-3]
            if heading:
                lines.append("- %s: %s (%s)" % (group, heading, name))
            else:
                lines.append("- %s: (notes/%s)" % (group, name))
    body = "# Session notes — pointer index (generated %s)\n\n" % (
        datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    body += "\n".join(lines) + ("\n" if lines else "")
    path = _live_index_path(state_dir)
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(body)
    os.replace(tmp, path)


def _update_cold_index(state_dir, group, title):
    """If notes/INDEX.md exists and the topic is absent, add a hot pointer."""
    path = _index_path(state_dir)
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            content = f.read()
    except OSError:
        return
    line = "%s -> notes/%s.md (group %s)\n" % (title, group, group)
    if title in content:
        return
    parent = os.path.dirname(path)
    if not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(line)


def append_note(topic, what, why, outcome, next_, id_key=None, source=None,
                group=None):
    """Append a 4-field section to the current group's notes file.

    Returns True if appended, False if skipped (idempotency key already seen).
    """
    state_dir = _state_dir()

    if id_key is not None and id_key in _load_seen(state_dir):
        return False

    slug, label = _session_group() if not group else (slugify(group) or DEFAULT_GROUP, group)
    if slug == DEFAULT_GROUP:
        label = DEFAULT_GROUP

    if group is None and slug == DEFAULT_GROUP and _messaging_group_missing():
        raise AmbiguousGroupError(
            "messaging session with no resolvable group id; pass --group <slug> "
            "(refusing to write notes/_default.md)")

    if why is None or why == "":
        why_text = "(not captured)"
        sys.stderr.write(
            "WARN: NOTE APPENDED WITHOUT WHY \u2014 capture rationale next time\n"
        )
    else:
        why_text = why

    today = datetime.date.today().isoformat()
    title_line = "## %s (%s" % (topic, today)
    if source:
        title_line += " + %s" % source
    title_line += ")\n"

    section = (
        title_line
        + "WHAT: %s\n" % what
        + "WHY: %s\n" % why_text
        + "OUTCOME: %s\n" % outcome
        + "NEXT: %s\n" % next_
        + "\n"
    )

    filepath = _group_file(state_dir, slug)
    _ensure_group_file(filepath, label)

    # Append mode 'a' — never rewrite/truncate the live file.
    with open(filepath, "a", encoding="utf-8") as f:
        f.write(section)

    if id_key is not None:
        _record_seen(state_dir, id_key)

    _update_cold_index(state_dir, slug, topic)
    try:
        regen_live_index(state_dir)
    except OSError:
        pass
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="append_note.py",
        description="Append a 4-field note to the current context window's file "
                    "(state/notes/<group>.md).",
    )
    parser.add_argument("--topic", help="Section title (required unless --list/--my-group/--reindex).")
    parser.add_argument("--what", help="WHAT field.")
    parser.add_argument("--why", default=None, help="WHY field (optional; WARN-only if omitted).")
    parser.add_argument("--outcome", help="OUTCOME field.")
    parser.add_argument("--next", dest="next_", help="NEXT field.")
    parser.add_argument("--id", dest="id_key", default=None, help="Idempotency key.")
    parser.add_argument("--source", default=None, help="Optional source suffix.")
    parser.add_argument("--group", default=None, help="Override resolved group (slug or display name).")
    parser.add_argument("--my-group", action="store_true", help="Print resolved group slug + file path and exit.")
    parser.add_argument("--list", action="store_true", help="List notes/*.md files + first headings and exit.")
    parser.add_argument("--reindex", action="store_true", help="Regenerate session-notes.md index and exit.")
    args = parser.parse_args(argv)

    state_dir = _state_dir()

    if args.reindex:
        regen_live_index(state_dir)
        return 0

    if args.list:
        notes = _notes_dir(state_dir)
        print("Live index: %s" % _live_index_path(state_dir))
        if os.path.isdir(notes):
            for name in sorted(os.listdir(notes)):
                if not name.endswith(".md") or name == "INDEX.md":
                    continue
                path = os.path.join(notes, name)
                if os.path.isfile(path):
                    print("  notes/%s: %s" % (name, _first_heading(path)))
        return 0

    if args.my_group:
        slug, label = _session_group() if not args.group else (slugify(args.group) or DEFAULT_GROUP, args.group)
        print("%s\n%s" % (slug, _group_file(state_dir, slug)))
        return 0

    missing = []
    if not args.topic:
        missing.append("--topic")
    if not args.what:
        missing.append("--what")
    if not args.outcome:
        missing.append("--outcome")
    if not args.next_:
        missing.append("--next")
    if missing:
        parser.error("missing required argument(s): %s" % ", ".join(missing))

    try:
        appended = append_note(
            topic=args.topic,
            what=args.what,
            why=args.why,
            outcome=args.outcome,
            next_=args.next_,
            id_key=args.id_key,
            source=args.source,
            group=args.group,
        )
    except AmbiguousGroupError as e:
        sys.stderr.write("ERROR: %s\n" % e)
        return 2
    if not appended:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
