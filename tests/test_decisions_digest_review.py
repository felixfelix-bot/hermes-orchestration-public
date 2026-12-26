"""decisions_digest: review decisions surface with their options (deduped)."""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "dd", ROOT / "scripts" / "fleet" / "decisions_digest.py")
dd = importlib.util.module_from_spec(spec)
sys.modules["dd"] = dd
spec.loader.exec_module(dd)


def test_collect_review_decisions(tmp_path, monkeypatch):
    q = tmp_path / "review_decisions.jsonl"
    q.write_text("\n".join([
        json.dumps({"repo": "tidley/auditable-voting", "pr": 28, "head": "a3c15ff7",
                    "track": "A", "summary": "#28 grace default",
                    "options": ["reject 0", "warn"],
                    "review_url": "https://github.com/x/pull/28#issuecomment-1"}),
        # duplicate track (re-emitted) must collapse to one item
        json.dumps({"repo": "tidley/auditable-voting", "pr": 28, "track": "A",
                    "summary": "#28 grace default", "options": ["reject 0", "warn"]}),
    ]))
    monkeypatch.setattr(dd, "REVIEW_DECISIONS", q)
    items = dd.collect_review_decisions()
    assert len(items) == 1
    it = items[0]
    assert it["kind"] == "review-decision-A"
    assert it["pr"] == 28
    assert it["options"] == ["reject 0", "warn"]
    assert "reject 0" in it["recommend"]


def test_missing_file_is_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(dd, "REVIEW_DECISIONS", tmp_path / "nope.jsonl")
    assert dd.collect_review_decisions() == []


# ---------------------------------------------------------------------------
# PR #179 retro review, advisories F2/F3/F4 (card balloon/t_984a469f)
# ---------------------------------------------------------------------------
THIS_NODE = "bb" * 32     # the pubkey this node declares as its own
FOREIGN = "aa" * 32       # another node's pubkey (the legacy/node-a key)

CHANNEL = {"name": "operator-decisions", "orange_group": "g",
           "relay": "wss://relay.example"}


def _json(p: Path, obj) -> Path:
    p.write_text(json.dumps(obj))
    return p


def _env(tmp_path, monkeypatch, *, members, ops=None, pub=THIS_NODE):
    """Point the module at temp config and stub the key/derivation seams.

    ``members`` is passed through verbatim (so the missing-key case is
    expressible); ``ops`` is this node's hermes_ops.json; ``pub`` is the pubkey
    the resolved identity file derives to.
    """
    cfg = dict(CHANNEL)
    if members is not None:
        cfg["members"] = members
    monkeypatch.setattr(dd, "CHANNEL_CFG", _json(tmp_path / "channel.json", cfg))
    monkeypatch.setattr(dd, "OPS_CFG", _json(tmp_path / "ops.json", ops or {}))
    monkeypatch.setattr(dd, "NSEC_OVERRIDE", None)
    monkeypatch.setattr(dd, "LEGACY_NSEC", str(tmp_path / "legacy-node-a.nsec"))
    monkeypatch.setattr(dd, "_bridge_sec", lambda: "nsec1not-a-real-secret")
    monkeypatch.setattr(dd, "_pubkey_of", lambda _sec: pub)


def test_f3_empty_members_fails_closed(tmp_path, monkeypatch):
    """An empty membership list is absence of evidence of authority, not
    evidence of authority: it must never classify the node a writer."""
    _env(tmp_path, monkeypatch, members=[])
    role, detail = dd.channel_role()
    assert role == "unknown", (role, detail)
    assert "member" in detail


def test_f3_missing_members_key_fails_closed(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch, members=None)          # no "members" key at all
    role, detail = dd.channel_role()
    assert role == "unknown", (role, detail)


def test_f3_member_is_still_a_writer(tmp_path, monkeypatch):
    """Control: the fail-closed change must not disable a real member."""
    _env(tmp_path, monkeypatch, members=[THIS_NODE], ops={"node_nsec": "~/k.nsec"})
    role, detail = dd.channel_role()
    assert role == "writer", detail


def test_f4_legacy_identity_refused_without_declared_npub(tmp_path, monkeypatch):
    """This node's own key is not configured, so the identity resolves to the
    legacy (another node's) key. That key is a channel member, so the old code
    published as that node. It must be refused instead."""
    _env(tmp_path, monkeypatch, members=[FOREIGN], ops={}, pub=FOREIGN)
    role, detail = dd.channel_role()
    assert role == "unknown", (role, detail)
    assert "legacy" in detail


def test_f4_declared_npub_mismatch_is_refused(tmp_path, monkeypatch):
    """A configured key that derives to a pubkey other than the one this node
    declares as its own must be refused, even though it is a member."""
    _env(tmp_path, monkeypatch, members=[FOREIGN],
         ops={"node_nsec": "~/k.nsec", "node_npub": THIS_NODE}, pub=FOREIGN)
    role, detail = dd.channel_role()
    assert role == "unknown", (role, detail)
    assert "node_npub" in detail


def test_f4_legacy_identity_allowed_when_declared(tmp_path, monkeypatch):
    """The shim survives for the node it was written for: a node that declares
    the legacy key's pubkey as its own may use it."""
    _env(tmp_path, monkeypatch, members=[FOREIGN],
         ops={"node_npub": FOREIGN}, pub=FOREIGN)
    role, detail = dd.channel_role()
    assert role == "writer", detail


def test_f4_config_pointing_at_the_legacy_path_is_refused(tmp_path, monkeypatch):
    """A hermes_ops.json copied from another node (node_nsec still pointing at
    the legacy key) is the same hazard as the old silent fallback."""
    _env(tmp_path, monkeypatch, members=[FOREIGN],
         ops={"node_nsec": str(tmp_path / "legacy-node-a.nsec")}, pub=FOREIGN)
    role, detail = dd.channel_role()
    assert role == "unknown", (role, detail)
    assert "legacy" in detail


def test_f4_env_override_at_the_legacy_path_is_refused(tmp_path, monkeypatch):
    """Same for an explicit override: the refusal is path-based, not
    source-based."""
    _env(tmp_path, monkeypatch, members=[FOREIGN], pub=FOREIGN)
    monkeypatch.setattr(dd, "NSEC_OVERRIDE", str(tmp_path / "legacy-node-a.nsec"))
    role, detail = dd.channel_role()
    assert role == "unknown", (role, detail)
    assert "legacy" in detail


def test_f4_non_member_with_own_key_is_still_an_observer(tmp_path, monkeypatch):
    """No regression for the node-b shape: own key configured, not a member."""
    _env(tmp_path, monkeypatch, members=[FOREIGN], ops={"node_nsec": "~/k.nsec"})
    role, detail = dd.channel_role()
    assert role == "observer", detail


def test_f3_no_post_when_membership_is_unknown(tmp_path, monkeypatch):
    """Behavioural: the refusal (not just the classification) is asserted."""
    _env(tmp_path, monkeypatch, members=[])
    monkeypatch.setattr(dd, "HEALTH", tmp_path / "health.json")
    monkeypatch.setattr(sys, "argv", ["decisions_digest.py"])
    called = []
    monkeypatch.setattr(dd, "post", lambda *a, **k: called.append(a))
    assert dd.main() == 0
    assert called == [], "a node with no membership evidence must not post"


def test_f4_no_post_under_a_foreign_identity(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch, members=[FOREIGN], ops={}, pub=FOREIGN)
    monkeypatch.setattr(dd, "HEALTH", tmp_path / "health.json")
    monkeypatch.setattr(sys, "argv", ["decisions_digest.py"])
    called = []
    monkeypatch.setattr(dd, "post", lambda *a, **k: called.append(a))
    assert dd.main() == 0
    assert called == [], "must not publish under another node's identity"


def test_f2_no_sync_replication_claim():
    """F2: the source must not assert that ~/.hermes/state is sync-replicated.

    scripts/sync/state_sync.py's mapping pairs and state-sync-cron.sh carry no
    ~/.hermes/state entry, so the claim was false; the replacement states the
    fact that actually holds (the directory is node-local)."""
    src = Path(dd.__file__).read_text()
    assert "sync-replicat" not in src
    assert "node-local" in src
    assert "decisions_seen.json" in (dd.__doc__ or "")
