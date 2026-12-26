#!/usr/bin/env python3
"""Tests for notes_rotation.py — session-notes rotation engine.

Run: python3 -m unittest tests.test_notes_rotation -v
     (or: python3 tests/test_notes_rotation.py -v)
"""
import os
import re
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import notes_rotation as nr


def make_notes(tmp, sections, header="# Session Notes — manager\n\n"):
    """Write a session-notes.md in tmp with the given sections.

    sections: list of (title, body) tuples. Each becomes a '## title\nbody' block.
    Returns the live file path.
    """
    live = os.path.join(tmp, "session-notes.md")
    with open(live, "w", encoding="utf-8") as f:
        f.write(header)
        for title, body in sections:
            f.write("## " + title + "\n")
            f.write(body)
            if not body.endswith("\n"):
                f.write("\n")
    return live


class ParseSectionsTest(unittest.TestCase):
    def test_split_on_headers(self):
        live = make_notes(
            tempfile.mkdtemp(),
            [("Alpha (2026-08-01)", "body a\n"), ("Beta (2026-08-02)", "body b\n")],
        )
        sections = nr.parse_sections(open(live, encoding="utf-8").read())
        self.assertEqual(len(sections), 2)
        self.assertEqual(sections[0]["title"], "Alpha (2026-08-01)")
        self.assertEqual(sections[1]["title"], "Beta (2026-08-02)")

    def test_date_extraction(self):
        live = make_notes(
            tempfile.mkdtemp(),
            [("A (2026-08-01)", "x\n"), ("B", "y 2026-07-15 z\n"), ("C", "no date\n")],
        )
        sections = nr.parse_sections(open(live, encoding="utf-8").read())
        self.assertEqual(sections[0]["date"], "2026-08-01")
        self.assertEqual(sections[1]["date"], "2026-07-15")
        self.assertIsNone(sections[2]["date"])


class BuildPlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.today = "2026-08-31"

    def test_old_section_archived(self):
        # 2026-07-01 is 61 days before 2026-08-31 -> >30d, no marker -> archive
        live = make_notes(self.tmp, [("Old (2026-07-01)", "stale content\n")])
        sections = nr.parse_sections(open(live, encoding="utf-8").read())
        plan = nr.build_plan(sections, self.today)
        self.assertEqual(plan[0]["action"], "ARCHIVE")
        self.assertEqual(plan[0]["archive_file"], "session-notes-archive/2026-07.md")

    def test_fresh_section_kept(self):
        live = make_notes(self.tmp, [("Fresh (2026-08-30)", "recent\n")])
        sections = nr.parse_sections(open(live, encoding="utf-8").read())
        plan = nr.build_plan(sections, self.today)
        self.assertEqual(plan[0]["action"], "KEEP")

    def test_open_marker_kept(self):
        live = make_notes(self.tmp, [("Old (2026-07-01)", "still OPEN item\n")])
        sections = nr.parse_sections(open(live, encoding="utf-8").read())
        plan = nr.build_plan(sections, self.today)
        self.assertEqual(plan[0]["action"], "KEEP")

    def test_awaiting_marker_kept(self):
        live = make_notes(self.tmp, [("Old (2026-07-01)", "AWAITING Felix\n")])
        sections = nr.parse_sections(open(live, encoding="utf-8").read())
        plan = nr.build_plan(sections, self.today)
        self.assertEqual(plan[0]["action"], "KEEP")

    def test_undated_kept(self):
        live = make_notes(self.tmp, [("No date", "content\n")])
        sections = nr.parse_sections(open(live, encoding="utf-8").read())
        plan = nr.build_plan(sections, self.today)
        self.assertEqual(plan[0]["action"], "KEEP")

    def test_boundary_exactly_30d_kept(self):
        # 2026-08-01 is exactly 30 days before 2026-08-31 -> NOT >30d -> keep
        live = make_notes(self.tmp, [("Boundary (2026-08-01)", "content\n")])
        sections = nr.parse_sections(open(live, encoding="utf-8").read())
        plan = nr.build_plan(sections, self.today)
        self.assertEqual(plan[0]["action"], "KEEP")

    def test_marker_in_title_kept(self):
        # marker in the title line should also protect the section
        live = make_notes(self.tmp, [("Old SCHEDULED thing (2026-07-01)", "content\n")])
        sections = nr.parse_sections(open(live, encoding="utf-8").read())
        plan = nr.build_plan(sections, self.today)
        self.assertEqual(plan[0]["action"], "KEEP")


class StubFormatTest(unittest.TestCase):
    def test_stub_format(self):
        tmp = tempfile.mkdtemp()
        live = make_notes(tmp, [("Old Topic (2026-07-01)", "First sentence here. More text.\n")])
        sections = nr.parse_sections(open(live, encoding="utf-8").read())
        plan = nr.build_plan(sections, "2026-08-31")
        stub = nr.make_stub(plan[0], "2026-08-31")
        pat = re.compile(
            r"^## Old Topic \(2026-07-01\) \[ARCHIVED 2026-08-31 -> "
            r"session-notes-archive/2026-07\.md\]\n"
            r"First sentence here\.$"
        )
        self.assertRegex(stub, pat)

    def test_gist_max_120_chars(self):
        tmp = tempfile.mkdtemp()
        long_first = "word " * 100  # >120 chars
        live = make_notes(tmp, [("Old (2026-07-01)", long_first + "\n")])
        sections = nr.parse_sections(open(live, encoding="utf-8").read())
        plan = nr.build_plan(sections, "2026-08-31")
        stub = nr.make_stub(plan[0], "2026-08-31")
        gist = stub.split("\n", 1)[1].rstrip("\n")
        self.assertLessEqual(len(gist), 120)


class AtomicReplaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.live = os.path.join(self.tmp, "session-notes.md")
        self.backup = os.path.join(self.tmp, "session-notes.md.bak-123")
        with open(self.live, "w", encoding="utf-8") as f:
            f.write("HEADER\n## A\nbody a\n## B\nbody b\n")

    def test_tail_merge_preserves_appended_bytes(self):
        snapshot = open(self.live, "rb").read()
        rotated = b"HEADER\n## A [ARCHIVED]\nstub\n"
        # simulate growth: append to live after snapshot was taken
        with open(self.live, "ab") as f:
            f.write(b"\n## NEW\nappended tail\n")
        ok, msg = nr.atomic_replace(self.live, snapshot, rotated, self.backup)
        self.assertTrue(ok, msg)
        final = open(self.live, "rb").read()
        self.assertEqual(final, rotated + b"\n## NEW\nappended tail\n")

    def test_abort_on_shrink(self):
        snapshot = open(self.live, "rb").read()
        rotated = b"HEADER\n## A [ARCHIVED]\nstub\n"
        # simulate shrink: truncate live after snapshot was taken
        with open(self.live, "wb") as f:
            f.write(b"HEADER\n## A\n")  # shorter than snapshot
        ok, msg = nr.atomic_replace(self.live, snapshot, rotated, self.backup)
        self.assertFalse(ok)
        # live must be untouched (still the shrunk content, not rotated)
        self.assertEqual(open(self.live, "rb").read(), b"HEADER\n## A\n")

    def test_abort_on_prefix_divergence(self):
        snapshot = open(self.live, "rb").read()
        rotated = b"HEADER\n## A [ARCHIVED]\nstub\n"
        # simulate divergence: same length but different prefix
        with open(self.live, "wb") as f:
            f.write(b"XXXXX\n## A\nbody a\n## B\nbody b\n")
        ok, msg = nr.atomic_replace(self.live, snapshot, rotated, self.backup)
        self.assertFalse(ok)


class EndToEndTest(unittest.TestCase):
    def test_apply_archives_and_writes_index(self):
        tmp = tempfile.mkdtemp()
        state_dir = os.path.join(tmp, "state")
        os.makedirs(state_dir)
        live = os.path.join(state_dir, "session-notes.md")
        with open(live, "w", encoding="utf-8") as f:
            f.write("# Session Notes — manager\n\n")
            f.write("## Old Topic (2026-07-01)\nShort gist sentence. This longer detail should be archived away entirely.\n")
            f.write("## Fresh Topic (2026-08-30)\nrecent body\n")
        nr.run_rotation(live, state_dir, "2026-08-31", dry_run=False)

        # old section archived -> stub in hot file (gist only, not full body)
        hot = open(live, encoding="utf-8").read()
        self.assertIn("[ARCHIVED 2026-08-31 -> session-notes-archive/2026-07.md]", hot)
        self.assertNotIn("should be archived away", hot)
        self.assertIn("recent body", hot)

        # archive file created with header + verbatim section
        arch = os.path.join(state_dir, "session-notes-archive", "2026-07.md")
        self.assertTrue(os.path.exists(arch))
        arch_content = open(arch, encoding="utf-8").read()
        self.assertIn("# Archived session notes 2026-07", arch_content)
        self.assertIn("This longer detail should be archived away entirely", arch_content)

        # INDEX regenerated
        index = os.path.join(state_dir, "notes", "INDEX.md")
        self.assertTrue(os.path.exists(index))
        idx = open(index, encoding="utf-8").read()
        self.assertIn("# Cold notes index (generated", idx)
        self.assertIn("Old Topic (2026-07-01) -> session-notes-archive/2026-07.md", idx)

    def test_dry_run_writes_nothing(self):
        tmp = tempfile.mkdtemp()
        state_dir = os.path.join(tmp, "state")
        os.makedirs(state_dir)
        live = os.path.join(state_dir, "session-notes.md")
        with open(live, "w", encoding="utf-8") as f:
            f.write("# Session Notes — manager\n\n## Old (2026-07-01)\nstale\n")
        before = open(live, "rb").read()
        nr.run_rotation(live, state_dir, "2026-08-31", dry_run=True)
        self.assertEqual(open(live, "rb").read(), before)
        self.assertFalse(os.path.exists(os.path.join(state_dir, "session-notes-archive")))
        self.assertFalse(os.path.exists(os.path.join(state_dir, "notes")))


if __name__ == "__main__":
    unittest.main()
