#!/usr/bin/env python3
"""Contract test: the endpoint-model loader must have a deploy owner (D-141).

Defect (verified live on node-a 2026-10-14): `scripts/feed_historical_costs.py`
and `scripts/fleet/session_attribution_guard.py` were tracked in git but listed
in NO role's install list. The proxy's

    from scripts.feed_historical_costs import load_historical_rates

therefore resolved to the ~/merchant-routing-engine copy — an UNGATED module
that derived 18 endpoint rates over a window where 37.8% of `api_calls` rows had
`session_id IS NULL`, and emitted a NaN (`ollama_cloud $nan/M`) that PriceKalman
turned into `invalid value encountered in matmul`.

The repo's own gated module was shadowed and never ran. This is the same
"tracked in git but deployed by no role" drift the role's other install lists
exist to prevent, so it gets the same treatment: an explicit list entry plus
this guard, so a future edit that drops the file fails here instead of silently
re-introducing a wrong-on-the-fleet endpoint model.

Run: python3 -m pytest tests/test_feed_historical_costs_deploy_owner.py -q
"""
from __future__ import annotations

import os

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, ".."))
ROLE29 = os.path.join(REPO, "roles", "29-live-router")
TASKS = os.path.join(ROLE29, "tasks", "main.yml")
DEFAULTS = os.path.join(ROLE29, "defaults", "main.yml")


def _role_text() -> str:
    with open(TASKS, encoding="utf-8") as fh:
        tasks = yaml.safe_load(fh)
    # Dump the parsed structure back to text so assertions are insensitive to
    # the YAML flow-vs-block style and comment placement.
    return yaml.safe_dump(tasks)


def _defaults_text() -> str:
    with open(DEFAULTS, encoding="utf-8") as fh:
        return fh.read()


def test_loader_file_exists_in_the_repo():
    assert os.path.exists(
        os.path.join(REPO, "scripts", "feed_historical_costs.py")), (
        "the endpoint-model loader is missing from the repo")


def test_guard_file_exists_in_the_repo():
    assert os.path.exists(
        os.path.join(REPO, "scripts", "fleet", "session_attribution_guard.py"))


def test_role29_installs_the_endpoint_model_loader():
    text = _role_text()
    assert "feed_historical_costs.py" in text, (
        "role 29-live-router no longer installs feed_historical_costs.py — the "
        "proxy's `from scripts.feed_historical_costs import load_historical_rates` "
        "would resolve to the ungated ~/merchant-routing-engine copy again")


def test_role29_installs_the_session_attribution_guard():
    text = _role_text()
    assert "session_attribution_guard.py" in text, (
        "role 29-live-router no longer installs session_attribution_guard.py — "
        "the fail-closed attribution share guard would be absent on the node")


def test_install_lands_next_to_the_proxy():
    """The guard resolves `<module_dir>/scripts/feed_historical_costs.py`, where
    module_dir is the directory of the running zai_proxy.py (bot_dir). The
    install task must therefore copy into hermes_home/scripts, matching
    bot_dir == hermes_home/bot's sibling `scripts` dir (the pre-existing
    fleet-scripts convention in this role)."""
    with open(TASKS, encoding="utf-8") as fh:
        raw = fh.read()
    block = raw.split("Install router backup/config tooling", 2)[1]
    assert "hermes_home }}/scripts/" in block, (
        "the loader is now installed somewhere other than hermes_home/scripts, "
        "where the shadow guard cannot find it")


def _iter_tasks(tasks):
    for t in tasks or []:
        if not isinstance(t, dict):
            continue
        yield t
        for k in ("block", "rescue", "always"):
            yield from _iter_tasks(t.get(k) or [])


def test_install_sources_resolve_in_the_repo():
    """Every `{{ repo_dir }}`-sourced install in role 29 must point at a file
    that EXISTS in the repo.

    2026-10-14 regression this guards: the owner entry listed
    `feed_historical_costs.py` in the `scripts/fleet/` install loop, but the file
    lives at `scripts/` — so the deploy died at runtime with
    "Could not find or access .../scripts/fleet/feed_historical_costs.py"
    while `test_role29_installs_the_endpoint_model_loader` stayed green (it only
    checked the NAME, never the path).
    """
    with open(TASKS, encoding="utf-8") as fh:
        tasks = yaml.safe_load(fh)
    missing = []
    for t in _iter_tasks(tasks):
        for mod in ("copy", "template"):
            spec = t.get(mod)
            if not isinstance(spec, dict):
                continue
            src = spec.get("src")
            if not (isinstance(src, str) and "{{ repo_dir }}" in src):
                continue
            items = t.get("loop") or t.get("with_items")
            for it in (items if isinstance(items, list) else [None]):
                s = src.replace("{{ repo_dir }}", REPO)
                if it is not None:
                    s = s.replace("{{ item }}", str(it))
                if "{{" in s:  # unresolved jinja — skip, cannot check statically
                    continue
                if not os.path.exists(s):
                    missing.append(os.path.relpath(s, REPO))
    assert not missing, (
        "role 29-live-router installs source(s) that do not exist in the repo "
        f"(the deploy will fail at runtime): {sorted(set(missing))}")
