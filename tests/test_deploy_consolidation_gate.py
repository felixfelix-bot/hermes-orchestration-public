"""Guards against silently dropping un-consolidated work (2026-10-13)."""
import pathlib
ROOT = pathlib.Path(__file__).resolve().parents[1]

def test_deploy_refuses_when_local_master_ahead():
    d = (ROOT / "scripts/deploy.sh").read_text()
    assert "consolidation gate" in d
    assert "origin/master..refs/heads/master" in d
    assert "DEPLOY_ALLOW_UNPUSHED" in d
    assert "consolidate + push before deploying" in d

def test_reconciler_pushes_rescue_ref_before_reset():
    r = (ROOT / "scripts/fleet/primary_mirror_reconcile.sh").read_text()
    assert "rescue/primary-" in r
    # push must appear before the destructive reset
    assert r.index("rescue/primary-") < r.index('git reset --hard "origin/$BRANCH"')
