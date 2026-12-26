"""Tests for the DeepSeek reasoning_content echo-back pad (2026-10-13).

The agent classifies the reasoning-echo family from the model alias it sends
(e.g. "tier/manager-min") plus the proxy host, so it strips reasoning_content
from assistant turns. The proxy then resolves the alias to DeepSeek and 400s
non-retryably ("The reasoning_content in the thinking mode must be passed back
to the API"). The proxy-side safety net re-pads after resolution.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

ENGINE = pathlib.Path(__file__).resolve().parent
if str(ENGINE) not in sys.path:
    sys.path.insert(0, str(ENGINE))
_SPEC = importlib.util.spec_from_file_location("pad_zai_proxy", ENGINE / "zai_proxy.py")
zp = importlib.util.module_from_spec(_SPEC)
sys.modules["pad_zai_proxy"] = zp
_SPEC.loader.exec_module(zp)


def test_echo_required_for_deepseek_provider():
    assert zp._reasoning_echo_required("deepseek", "deepseek-flash", "https://api.deepseek.com")


def test_echo_required_for_deepseek_host_even_through_alias():
    assert zp._reasoning_echo_required("", "tier/manager-min", "https://api.deepseek.com")


def test_echo_required_for_deepseek_model_substring():
    assert zp._reasoning_echo_required("neuralwatt", "deepseek-v4.1-flash", "https://x")


def test_echo_not_required_for_strict_providers():
    assert not zp._reasoning_echo_required("openai", "gpt-6", "https://api.openai.com")
    assert not zp._reasoning_echo_required("zai", "glm-5.3", "https://api.z.ai")


def test_pad_sets_space_on_assistant_turns_only():
    body = {"messages": [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "u"},
        {"role": "assistant", "content": "a"},                      # None -> pad
        {"role": "assistant", "content": "b", "reasoning_content": ""},  # "" -> pad
        {"role": "assistant", "content": "c", "reasoning_content": "real"},  # kept
    ]}
    zp._pad_reasoning_echo(body)
    msgs = body["messages"]
    assert "reasoning_content" not in msgs[0]
    assert "reasoning_content" not in msgs[1]
    assert msgs[2]["reasoning_content"] == " "
    assert msgs[3]["reasoning_content"] == " "
    assert msgs[4]["reasoning_content"] == "real"


def test_pad_noop_on_malformed_messages():
    zp._pad_reasoning_echo({"messages": "nope"})
    zp._pad_reasoning_echo({})
