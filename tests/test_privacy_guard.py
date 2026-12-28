#!/usr/bin/env python3
"""Privacy guard for public-board classification (D-128 §8.8).

Guarantees the fail-closed property: a board is published (public) only when a
node proved a public remote for it. Indeterminate public-ness and private-only
boards must never leak into the public set.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
sys.path.insert(0, str(HERE))
import classify_public_boards as cp  # type: ignore

PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def test_is_public_remote_fail_closed():
    orig = cp._run
    cp._public_cache.clear()
    try:
        cp._run = lambda *a, **k: ""                       # gh unavailable
        check("remote_gh_down_is_none",
              cp.is_public_remote("https://github.com/o/r.git") is None)
        cp._public_cache.clear()
        cp._run = lambda *a, **k: "true"                   # private repo
        check("remote_private_is_false",
              cp.is_public_remote("https://github.com/o/r.git") is False)
        cp._public_cache.clear()
        cp._run = lambda *a, **k: "false"                  # public repo
        check("remote_public_is_true",
              cp.is_public_remote("https://github.com/o/r.git") is True)
        check("remote_ngit_is_true",
              cp.is_public_remote("nostr://npub1x/relay.ngit.dev/r") is True)
        check("remote_empty_is_none", cp.is_public_remote("") is None)
        check("remote_non_github_is_none",
              cp.is_public_remote("https://gitlab.com/o/r") is None)
    finally:
        cp._run = orig
        cp._public_cache.clear()


def test_union_fail_closed():
    docs = [
        {"node": "a",
         "public": {"pub": {"repo": "u", "ready": 1, "todo": 0}},
         "private": {"sec": {"reason": "no-public-remote", "ready": 1, "todo": 2}},
         "repos": {"pub": "u"}},
        {"node": "b",
         "public": {},
         "private": {"other": {"reason": "no-repo"}, "sec": {"reason": "no-repo"}},
         "repos": {}},
    ]
    public, private, repos = cp.union_nodes(docs)
    check("union_public_only_proven", set(public) == {"pub"})
    check("union_private_kept", "sec" in private and "other" in private)
    check("union_disjoint", set(public).isdisjoint(set(private)))
    check("union_repos", repos == {"pub": "u"})
    check("union_no_private_in_repos", "sec" not in repos)
    # empty / malformed docs must not crash and must not open anything
    p2, pr2, r2 = cp.union_nodes([None, {}, {"public": None, "private": None}])
    check("union_empty_safe", p2 == {} and pr2 == {} and r2 == {})


def test_live_outputs_disjoint():
    """If the fleet map has been generated, its public/private sets must be disjoint."""
    map_dir = Path(os.path.expanduser(os.environ.get("HERMES_HOME", "~/.hermes"))) / "bot" / "fleet_map"
    pub = map_dir / "public_boards.json"
    priv = map_dir / "private_boards.json"
    if not (pub.exists() and priv.exists()):
        print("SKIP live_outputs (no fleet_map)")
        return
    P = set(json.loads(pub.read_text()) or {})
    V = set(json.loads(priv.read_text()) or {})
    check("live_disjoint", P.isdisjoint(V))
    repos = json.loads((map_dir / "repos.json").read_text()) or {}
    check("live_no_private_repo", not (set(repos) & V))


if __name__ == "__main__":
    test_is_public_remote_fail_closed()
    test_union_fail_closed()
    test_live_outputs_disjoint()
    print(f"\n{PASS} checks passed")
