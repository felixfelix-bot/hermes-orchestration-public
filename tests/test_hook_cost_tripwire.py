"""Tests for hook_cost_tripwire.py (hook-cost remediation, 2026-10-08)."""
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
MOD = os.path.join(HERE, "..", "scripts", "security", "hook_cost_tripwire.py")


def _load():
    spec = importlib.util.spec_from_file_location("hook_cost_tripwire", MOD)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_repo(root, name, hook_text):
    repo = os.path.join(root, name)
    hooks = os.path.join(repo, ".githooks")
    os.makedirs(hooks)
    with open(os.path.join(hooks, "pre-push"), "w") as fh:
        fh.write(hook_text)
    os.makedirs(os.path.join(repo, ".git", "hooks"))
    return repo


def test_flags_per_pattern_git_log(tmp_path):
    mod = _load()
    _make_repo(str(tmp_path), "legacy", (
        "while IFS= read -r pattern; do\n"
        '  MATCH=$(git log -p --all | grep -nP "$pattern")\n'
        "done < patterns.txt\n"
    ))
    findings = mod.scan(str(tmp_path), 5)
    assert len(findings) == 1
    assert findings[0]["repo"].endswith("legacy")


def test_flags_files_x_patterns_pre_commit(tmp_path):
    mod = _load()
    _make_repo(str(tmp_path), "legacy2", (
        "for file in $STAGED; do\n"
        "  while IFS= read -r pattern; do\n"
        '    git diff --cached -- "$file" | grep -nP "$pattern"\n'
        "  done\n"
        "done\n"
    ))
    findings = mod.scan(str(tmp_path), 5)
    assert len(findings) == 1


def test_flags_stale_fleet_range_walk(tmp_path):
    mod = _load()
    _make_repo(str(tmp_path), "stale-push", (
        'MATCH=$(git log -p "$range" -- . $EXCLUDE_PATHS | '
        'grep -nP -- "$pattern" | head -20)\n'
    ))
    assert len(mod.scan(str(tmp_path), 5)) == 1


def test_flags_stale_fleet_file_grep(tmp_path):
    mod = _load()
    _make_repo(str(tmp_path), "stale-commit", (
        'done < <(grep -nP -- "$pattern" "$file" 2>/dev/null | head -5)\n'
    ))
    assert len(mod.scan(str(tmp_path), 5)) == 1


def test_clean_single_pass_not_flagged(tmp_path):
    mod = _load()
    _make_repo(str(tmp_path), "good", (
        "CLEAN_PATTERNS=$(mktemp)\n"
        "git diff --cached --no-color --unified=0 -- . | awk '1'\n"
        'grep -qP -f "$CLEAN_PATTERNS" "$ADDED_FILE"\n'
        "# one history walk, one grep -f pass\n"
        'git log -p --no-color "$range" -- . | grep -a -f "$CLEAN_PATTERNS"\n'
    ))
    assert mod.scan(str(tmp_path), 5) == []


def test_strict_exit_code(tmp_path, capsys):
    mod = _load()
    _make_repo(str(tmp_path), "legacy3", "git log -p --all\n")
    rc = mod.main(["--root", str(tmp_path), "--json", "--strict"])
    assert rc == 2


def test_json_shape(tmp_path, capsys):
    mod = _load()
    _make_repo(str(tmp_path), "legacy4", "git log -p --all\n")
    rc = mod.main(["--root", str(tmp_path), "--json"])
    assert rc == 0
    import json
    out = json.loads(capsys.readouterr().out)
    assert out["findings"] and out["findings"][0]["pathological"]
