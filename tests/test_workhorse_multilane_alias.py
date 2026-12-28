"""Offline workhorse contract: catalogue entitlement, cost and actual wire body.

Static compatibility is not evidence of current account entitlement or health.
Extract methods by AST to avoid server startup, credentials and live state.
"""
import ast
import json
from pathlib import Path
from types import SimpleNamespace
import urllib.request

import pytest

ENGINE = Path(__file__).resolve().parents[1] / "scripts" / "engine"
ALIAS = "hermes/workhorse"
CANONICAL = "deepseek/deepseek-flash"
ADDED = {
    "ollama_cloud": "deepseek-v4.1-flash",
    "neuralwatt": "deepseek-v4.1-flash",
    "deepinfra": "deepseek-ai/DeepSeek-V4.1-Flash",
    "openrouter": "deepseek/deepseek-v4.1-flash",
    "routstr": "deepseek-v4.1-flash",
    "routstrd": "deepseek-v4.1-flash",
}


def literal(filename, name):
    for node in ast.parse((ENGINE / filename).read_text()).body:
        target = (node.targets[0] if isinstance(node, ast.Assign)
                  else node.target if isinstance(node, ast.AnnAssign) else None)
        if isinstance(target, ast.Name) and target.id == name:
            return ast.literal_eval(node.value)
    raise AssertionError(name)


@pytest.mark.parametrize("lane", ADDED)
def test_added_lane_declares_underlying_identity(lane):
    models = literal("flat_router.py", "PROVIDER_MODELS")
    assert {ALIAS, CANONICAL} <= models[lane]


@pytest.mark.parametrize("lane", ("ollama_cloud_2", "ollama_cloud_4"))
def test_free_plan_lane_cannot_acquire_deepseek_via_alias(lane):
    models = literal("flat_router.py", "PROVIDER_MODELS")
    assert CANONICAL not in models[lane]
    assert ALIAS not in models[lane]


@pytest.mark.parametrize("lane", ("ollama_cloud_2", "ollama_cloud_4"))
def test_retired_free_plan_lanes_are_ineligible(lane):
    """Retired 402-prone lanes must not regain routing eligibility."""
    models = literal("flat_router.py", "PROVIDER_MODELS")
    assert models[lane] == set()


@pytest.mark.parametrize("lane,native", ADDED.items())
def test_alias_cost_and_dispatch_match_canonical(lane, native):
    dispatch = literal("zai_proxy.py", "_PROVIDER_MODEL_NAMES")
    cost = literal("zai_proxy.py", "_MODEL_ID_TO_PROVIDER_ID")
    assert dispatch[lane][CANONICAL] == native
    assert dispatch[lane].get(ALIAS) == native
    assert cost[ALIAS].get(lane) == native


class DialCaptured(BaseException):
    """Stop at the network boundary, bypassing production Exception handlers."""


@pytest.mark.parametrize("lane,native", ADDED.items())
def test_dispatch_serializes_native_model_at_network_boundary(lane, native):
    # Execute the unmodified production method, not a copy of its rewrite logic.
    method = "_try_ollama_cloud" if lane == "ollama_cloud" else "_try_external_single"
    tree = ast.parse((ENGINE / "zai_proxy.py").read_text())
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == method)
    captured = []

    def urlopen(req, **kwargs):
        captured.append(json.loads(req.data))
        raise DialCaptured

    ns = {
        "json": json,
        "urllib": SimpleNamespace(request=SimpleNamespace(Request=urllib.request.Request, urlopen=urlopen),
                                  error=__import__("urllib.error", fromlist=["HTTPError"])),
        "_PROVIDER_MODEL_NAMES": literal("zai_proxy.py", "_PROVIDER_MODEL_NAMES"),
        "EXTERNAL_PROVIDERS": {lane: {"key": "offline-test", "base_url": "https://invalid.test/v1"}},
        "OLLAMA_CLOUD_BASE": "https://invalid.test/v1",
        "_is_key_healthy": lambda _: True,
        "_upstream_timeout": lambda: 1,
        "_apply_flex": lambda *a: False,
        "_apply_or_provider_pin": lambda *a: False,
        "_reasoning_echo_required": lambda *a: False,
    }
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(ENGINE / "zai_proxy.py"), "exec"), ns)
    body = json.dumps({"model": ALIAS, "messages": [{"role": "user", "content": "offline"}]}).encode()
    with pytest.raises(DialCaptured):
        if lane == "ollama_cloud":
            ns[method](SimpleNamespace(), body, ALIAS, bytearray(), 0, api_key="offline-test", key_name=lane)
        else:
            ns[method](SimpleNamespace(), lane, body, ALIAS, bytearray(), 0)
    assert len(captured) == 1
    assert captured[0]["model"] == native
    assert captured[0]["messages"] == json.loads(body)["messages"]
