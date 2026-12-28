#!/usr/bin/env python3
"""Tests for kanban_remote (D-121 Phase 2 single-kanban-authority wrapper).

Pure-construction tests: they assert the ssh/remote argv the wrapper emits and
its refusals. No network: every case uses --dry-run or a refusal path.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("kanban_remote", HERE / "kanban_remote.py")
kr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kr)


def test_remote_command_pins_path_and_board_before_subcommand():
    cmd = kr.remote_shell_command("microfips", "ls", ["--status", "ready"])
    assert cmd.startswith("PATH=$HOME/.local/bin:"), cmd
    assert cmd.endswith(" hermes kanban --board microfips ls --status ready"), cmd


def test_remote_command_omits_board_when_unset():
    cmd = kr.remote_shell_command(None, "boards", [])
    assert cmd.endswith(" hermes kanban boards"), cmd


def test_remote_command_quotes_hostile_arguments():
    cmd = kr.remote_shell_command("b", "comment", ["t_1", "reason; rm -rf /", "$(whoami)"])
    # the payload must be single-quoted, i.e. inert on the remote shell
    assert "'reason; rm -rf /'" in cmd, cmd
    assert "'$(whoami)'" in cmd, cmd


def test_ssh_argv_batchmode_timeout_and_identity():
    a = kr.ssh_argv("node-b", "/home/u/.ssh/id_node-b", "8", ["-o", "Foo=bar"])
    assert a[0] == "ssh"
    assert "BatchMode=yes" in a and "ConnectTimeout=8" in a
    assert "/home/u/.ssh/id_node-b" in a and "IdentitiesOnly=yes" in a
    assert "Foo=bar" in a
    assert a[-1] == "node-b"


def test_refuses_board_file_operations(capsys):
    assert kr.main(["--host", "node-b", "raw", "rsync", "b.db", "node-b:/tmp/"]) == 2
    assert "refusing" in capsys.readouterr().err
    assert kr.main(["--host", "node-b", "raw", "cp", "x.db", "y.db"]) == 2


def test_card_body_may_mention_kanban_db(capsys):
    """REGRESSION: the file-op guard must not scan DATA arguments."""
    rc = kr.main(["--board", "b", "--dry-run", "create", "--urgency", "now",
                  "--assignee", "w", "--body", "never touch kanban.db of the authority",
                  "Title"])
    assert rc == 0, capsys.readouterr().err
    assert kr.main(["--board", "b", "--dry-run", "comment", "t_1",
                    "we no longer rsync kanban.db"]) == 0


def test_refuses_unknown_verb(capsys):
    assert kr.main(["--board", "b", "frobnicate"]) == 2
    assert "allowlist" in capsys.readouterr().err


def test_create_requires_explicit_urgency(capsys):
    assert kr.main(["--board", "b", "create", "--assignee", "w", "Title"]) == 2
    assert "urgency" in capsys.readouterr().err


def test_create_with_urgency_is_accepted_dry_run(capsys):
    rc = kr.main(["--board", "b", "--dry-run", "create", "--assignee", "w",
                  "--urgency", "now", "--body", "x", "Title"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "hermes kanban --board b create" in out


def test_dry_run_executes_nothing(capsys):
    rc = kr.main(["--board", "microfips", "--dry-run", "show", "t_573e98ac"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "remote:" in out and "ssh:" in out
    assert "hermes kanban --board microfips show t_573e98ac" in out
    assert out.count("ssh ") >= 1


def test_dry_run_after_verb_is_not_swallowed(capsys):
    """REGRESSION: `--dry-run` placed after the verb must still be honoured."""
    rc = kr.main(["--board", "b", "show", "t_1", "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0 and "ssh:" in out


def test_probe_dry_run_is_offline(capsys):
    rc = kr.main(["--host", "node-b", "--dry-run", "probe"])
    out = capsys.readouterr().out
    assert rc == 0 and "HERMES_OK" in out


def test_no_verb_errors(capsys):
    try:
        kr.main(["--dry-run"])
    except SystemExit as e:
        assert e.code == 2
        return
    raise AssertionError("expected SystemExit(2) with no verb")


def test_split_urgency_pops_both_spellings():
    args, lvl = kr.split_urgency(["--assignee", "w", "--urgency", "now", "--body", "b", "T"])
    assert lvl == "now" and "--urgency" not in args and args[-1] == "T", args
    args, lvl = kr.split_urgency(["--urgency=defer", "T"])
    assert lvl == "defer" and args == ["T"], (args, lvl)
    args, lvl = kr.split_urgency(["T"])
    assert lvl is None and args == ["T"]


def test_create_dry_run_shows_env_and_stamp(capsys):
    rc = kr.main(["--board", "b", "--dry-run", "create", "--urgency", "now",
                  "--assignee", "w", "--body", "x", "Title"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "HERMES_URGENCY_EXEMPT=1" in out, out
    assert "--urgency" not in out.split("hermes kanban")[1].split("\n")[0], out
    assert "hermes-urgency set b <TASK_ID> now" in out, out


def test_env_flag_prefixes_remote_command():
    cmd = kr.remote_shell_command("b", "ls", [], env={"FOO": "bar baz"})
    assert cmd.startswith("FOO='bar baz' "), cmd


def test_remote_command_script_override_pins_path():
    cmd = kr.remote_shell_command("b", "create", [], script="hermes-urgency set b t_1 now")
    assert cmd.endswith(" hermes-urgency set b t_1 now"), cmd
    assert cmd.startswith("PATH=$HOME/.local/bin:"), cmd


if __name__ == "__main__":
    import traceback
    n = 0
    for name, f in sorted(globals().items()):
        if not name.startswith("test_") or f.__code__.co_argcount:
            continue
        try:
            f()
        except AssertionError:
            print(f"FAIL {name}")
            traceback.print_exc()
            raise SystemExit(1)
        n += 1
        print(f"PASS {name}")
    print(f"\n{n} checks passed")
