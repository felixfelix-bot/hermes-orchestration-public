#!/usr/bin/env python3
"""Tests for dispatch_claim (Phase 9.2)."""
from __future__ import annotations
import importlib.util, json, os, sys, tempfile
from pathlib import Path
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("dc", HERE/"dispatch_claim.py")
dc = importlib.util.module_from_spec(spec); spec.loader.exec_module(dc)
PASS=0
def check(n,c):
    global PASS
    assert c, f"FAIL {n}"; PASS+=1; print("PASS", n)
def main():
    with tempfile.TemporaryDirectory() as d:
        os.environ["HERMES_HOME"]=d
        # point kanban_git config at a temp repo
        repo=Path(d)/"k"; repo.mkdir()
        (Path(d)/"bot").mkdir()
        (Path(d)/"bot"/"kanban_git.json").write_text(json.dumps({"repo":str(repo),"boards_root":str(Path(d)/"b")}))
        # need to re-import kanban_git so it sees the new config path
        import importlib
        sys.modules.pop("kanban_git", None)
        spec2=importlib.util.spec_from_file_location("kanban_git", HERE/"kanban_git.py")
        kg=importlib.util.module_from_spec(spec2); spec2.loader.exec_module(kg)
        dc.kg=kg
        # node A wins
        check("A_wins", dc.main(["--board","b","--task","t1","--node","nodeA"])==0)
        # node B loses
        check("B_loses", dc.main(["--board","b","--task","t1","--node","nodeB"])==1)
        # no node -> allow (fail-open)
        check("no_node_allows", dc.main(["--board","b","--task","t2"])==0)
        # release frees it
        check("release", dc.main(["--board","b","--task","t1","--release"])==0)
        check("B_now_wins", dc.main(["--board","b","--task","t1","--node","nodeB"])==0)
    print(f"\n{PASS} checks passed")
if __name__ == "__main__": main()
