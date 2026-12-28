#!/usr/bin/env python3
"""
Unit tests for append_note.py — the per-context-window 4-field append helper.

Since 2026-09-09 notes are written to per-group files under notes/<group>.md
(resolved from the gateway session env), and session-notes.md is a regenerated
pointer index. These tests cover: exact template shape, WARN-only WHY
enforcement, --id idempotency, the no-truncate guarantee, group routing
(isolation between context windows), index regeneration, and cold INDEX.md sync.

Run:  python3 tests/test_append_note.py
or:   python3 -m pytest tests/test_append_note.py -q
"""

import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr

_SCRIPT_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "append_note.py",
)

_SESSION_ENV = [
    "HERMES_SESSION_PLATFORM",
    "HERMES_SESSION_SOURCE",
    "HERMES_SESSION_CHAT_NAME",
    "HERMES_SESSION_CHAT_ID",
    "HERMES_CRON_SESSION",
]


def _load_module():
    """Load append_note.py. STATE_DIR is read at call time from the env."""
    spec = importlib.util.spec_from_file_location("append_note", _SCRIPT_PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class AppendNoteTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = self._tmp.name
        self._old_env = {k: os.environ.get(k) for k in _SESSION_ENV}
        for k in _SESSION_ENV:
            os.environ.pop(k, None)
        os.environ.pop("APPEND_NOTE_STATE_DIR", None)
        os.environ["APPEND_NOTE_STATE_DIR"] = self.state_dir
        self.m = _load_module()

    def tearDown(self):
        for k in _SESSION_ENV:
            os.environ.pop(k, None)
        for k, v in self._old_env.items():
            if v is not None:
                os.environ[k] = v
        if self._old_env.get("APPEND_NOTE_STATE_DIR") is None:
            os.environ.pop("APPEND_NOTE_STATE_DIR", None)
        self._tmp.cleanup()

    def _group_file(self, group="_default"):
        return os.path.join(self.state_dir, "notes", "%s.md" % group)

    def _read(self, group="_default"):
        with open(self._group_file(group)) as f:
            return f.read()

    def _seed_group(self, group="_default", content=None):
        path = self._group_file(group)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content if content is not None else "# Session notes — %s\n\n" % group)

    def _read_index(self):
        with open(os.path.join(self.state_dir, "session-notes.md")) as f:
            return f.read()

    def _set_group(self, name):
        os.environ["HERMES_SESSION_PLATFORM"] = "signal"
        os.environ["HERMES_SESSION_CHAT_NAME"] = name

    def test_default_group_when_no_session(self):
        """No gateway env -> note lands in notes/_default.md (never top-level)."""
        self.m.append_note(topic="DEF", what="w", why="y", outcome="o", next_="n")
        self.assertIn("## DEF (", self._read("_default"))
        # session-notes.md is only a pointer index — no note body leaks into it.
        self.assertNotIn("WHAT:", self._read_index())
        self.assertIn("_default: DEF (", self._read_index())

    def test_template_shape_exact(self):
        self.m.append_note(
            topic="TEST TOPIC", what="did the thing", why="rationale here",
            outcome="worked", next_="do more",
        )
        content = self._read()
        self.assertIn("## TEST TOPIC (", content)
        self.assertIn("WHAT: did the thing\n", content)
        self.assertIn("WHY: rationale here\n", content)
        self.assertIn("OUTCOME: worked\n", content)
        self.assertIn("NEXT: do more\n", content)
        # Source suffix appears when provided.
        self.m.append_note(
            topic="TEST TOPIC 2", what="w", why="y", outcome="o", next_="n",
            source="felix",
        )
        self.assertIn("## TEST TOPIC 2 (", self._read())
        self.assertIn(" + felix)\n", self._read())

    def test_missing_why_warns_on_stderr_and_still_appends(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.m.append_note(
                topic="NO WHY", what="w", why=None, outcome="o", next_="n",
            )
        self.assertIn("WHY: (not captured)\n", self._read())
        self.assertIn("WARN: NOTE APPENDED WITHOUT WHY", err.getvalue())

    def test_idempotency_same_key_once(self):
        for _ in range(2):
            self.m.append_note(
                topic="IDEM", what="w", why="y", outcome="o", next_="n",
                id_key="key-abc",
            )
        self.assertEqual(self._read().count("## IDEM ("), 1)
        with open(os.path.join(self.state_dir, ".append-note-seen.json")) as f:
            seen = json.load(f)
        self.assertIn("key-abc", seen)

    def test_no_truncate_prefix_bytes_identical(self):
        """Append mode 'a' must never rewrite/truncate: prefix bytes identical."""
        self._seed_group("_default", "# Session notes — _default\n\n## EXISTING (2026-08-31)\nWHAT: old\n\n")
        path = self._group_file("_default")
        with open(path, "rb") as f:
            before = f.read()
        self.m.append_note(topic="TRUNC", what="w", why="y", outcome="o", next_="n")
        with open(path, "rb") as f:
            after = f.read()
        self.assertTrue(after.startswith(before), "prefix bytes changed — file was rewritten")
        self.assertGreater(len(after), len(before))

    def test_group_routing_separates_context_windows(self):
        """Two groups never share a file; neither file contains the other's note."""
        self._set_group("Plebeian Manager")
        self.m.append_note(topic="PM-TOPIC", what="pm", why="y", outcome="o", next_="n")
        self._set_group("Art Project Bot")
        self.m.append_note(topic="ART-TOPIC", what="art", why="y", outcome="o", next_="n")

        pm = self._read("plebeian-manager")
        art = self._read("art-project-bot")
        self.assertIn("PM-TOPIC", pm)
        self.assertNotIn("ART-TOPIC", pm)
        self.assertIn("ART-TOPIC", art)
        self.assertNotIn("PM-TOPIC", art)

    def test_chat_name_slug_with_spaces_and_caps(self):
        self._set_group("Protein-RNA go analysis")
        self.m.append_note(topic="P", what="w", why="y", outcome="o", next_="n")
        self.assertTrue(os.path.exists(self._group_file("protein-rna-go-analysis")))

    def test_non_messaging_source_uses_default(self):
        """CLI/cron/kanban sources never write to a group file."""
        self._set_group("Should Not Matter")
        os.environ["HERMES_SESSION_SOURCE"] = "cli"
        self.m.append_note(topic="CLI-NOTE", what="w", why="y", outcome="o", next_="n")
        self.assertIn("CLI-NOTE", self._read("_default"))
        self.assertFalse(os.path.exists(self._group_file("should-not-matter")))

    def test_group_override_wins(self):
        self._set_group("Alpha")
        self.m.append_note(
            topic="OVERRIDE", what="w", why="y", outcome="o", next_="n",
            group="Beta",
        )
        self.assertIn("OVERRIDE", self._read("beta"))
        self.assertFalse(os.path.exists(self._group_file("alpha")))

    def test_live_index_regenerated_with_pointers(self):
        """session-notes.md lists each group file -> first heading after append."""
        self._set_group("Alpha")
        self.m.append_note(topic="A TOPIC", what="w", why="y", outcome="o", next_="n")
        self._set_group("Beta")
        self.m.append_note(topic="B TOPIC", what="w", why="y", outcome="o", next_="n")
        idx = self._read_index()
        self.assertIn("alpha: A TOPIC (", idx)
        self.assertIn("beta: B TOPIC (", idx)

    def test_cold_index_update(self):
        """notes/INDEX.md gets '<title> -> notes/<group>.md (group <group>)'."""
        index_path = os.path.join(self.state_dir, "notes", "INDEX.md")
        os.makedirs(os.path.dirname(index_path), exist_ok=True)
        with open(index_path, "w") as f:
            f.write("# Notes Index\n\n## Hot\n")
        self._set_group("Gamma")
        self.m.append_note(topic="INDEXED TOPIC", what="w", why="y", outcome="o", next_="n")
        with open(index_path) as f:
            index = f.read()
        self.assertIn("INDEXED TOPIC -> notes/gamma.md (group gamma)\n", index)
        # Re-run same topic -> no duplicate line.
        self._set_group("Gamma")
        self.m.append_note(topic="INDEXED TOPIC", what="w", why="y", outcome="o", next_="n")
        with open(index_path) as f:
            index2 = f.read()
        self.assertEqual(index2.count("INDEXED TOPIC -> notes/gamma.md (group gamma)"), 1)

    def test_messaging_without_group_is_refused(self):
        """Messaging platform but no chat name/id -> refuse, never _default."""
        os.environ["HERMES_SESSION_PLATFORM"] = "signal"
        os.environ.pop("HERMES_SESSION_CHAT_NAME", None)
        os.environ.pop("HERMES_SESSION_CHAT_ID", None)
        with self.assertRaises(self.m.AmbiguousGroupError):
            self.m.append_note(topic="X", what="w", why="y", outcome="o", next_="n")
        # The contamination sink must not have been written.
        self.assertFalse(
            os.path.exists(os.path.join(self.state_dir, "notes", "_default.md")))

    def test_messaging_without_group_cli_exits_nonzero(self):
        os.environ["HERMES_SESSION_PLATFORM"] = "signal"
        os.environ.pop("HERMES_SESSION_CHAT_NAME", None)
        os.environ.pop("HERMES_SESSION_CHAT_ID", None)
        rc = self.m.main(["--topic", "X", "--what", "w", "--outcome", "o",
                          "--next", "n"])
        self.assertEqual(rc, 2)

    def test_messaging_with_explicit_group_still_works(self):
        os.environ["HERMES_SESSION_PLATFORM"] = "signal"
        os.environ.pop("HERMES_SESSION_CHAT_NAME", None)
        os.environ.pop("HERMES_SESSION_CHAT_ID", None)
        self.m.append_note(topic="X", what="w", why="y", outcome="o", next_="n",
                           group="art-project-bot")
        self.assertTrue(os.path.exists(
            os.path.join(self.state_dir, "notes", "art-project-bot.md")))


if __name__ == "__main__":
    unittest.main()
