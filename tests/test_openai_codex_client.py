#!/usr/bin/env python3
"""openai_codex lane client — dispatch arm + single-flight OAuth holder (t_983e7570).

What this pins (and why each assertion exists):

  1. TRANSLATION, outbound. The market speaks chat.completions; the Codex
     backend speaks ONLY the Responses API. ``messages`` -> ``input``,
     system -> ``instructions``, ``store=false``, ``tools`` omitted when empty,
     chat-only fields dropped, ``max_output_tokens`` NOT sent. A ``role="tool"``
     message must become a ``function_call_output`` item — leaking it into
     ``input[]`` 400s the request (upstream #5709).
  2. TRANSLATION, inbound. ``output_text`` -> ``choices[0].message.content``,
     ``function_call`` -> ``tool_calls``, ``input_tokens``/``output_tokens`` ->
     chat ``usage`` (that mapping is what the proxy's cost extraction reads).
  3. SSE. Codex event names -> chat ``completion.chunk`` deltas, with the
     TERMINAL event carrying ``usage``. Without a usage-bearing terminal chunk
     the streamed request logs a NULL cost — the card's evidence explicitly
     requires a STREAMING request with a non-NULL cost.
  4. COST CHAIN. ``_extract_cost("openai_codex", ...)`` must resolve through an
     EXPLICIT branch (source ``estimated``). The catch-all would return
     ``rate_derived_fallback``, which is indistinguishable from a dead lane —
     the failure the card calls out. ``"estimated"`` can only be produced by a
     dedicated branch, so asserting it proves the branch ran.
  5. SINGLE-FLIGHT. Exactly ONE refresh per stale token, across threads and
     across Holder instances sharing one auth.json; the rotation is persisted
     and the rest of the file is preserved. No credential -> a typed failure and
     no network call, never a fabricated token.
  6. FAIL CLOSED. The Handler entry point must return False and write NOTHING
     when it cannot authenticate.

Engine-loading note: the repo copies are loaded lazily inside a fixture and
``sys.modules`` is restored on teardown (same reason as
tests/test_openai_codex_lane_skeleton.py: loading them at import time replaces
the module objects the engine suite pins against the DEPLOYED copies).

Run: /home/fleet/.hermes/hermes-agent/venv/bin/python -m pytest \
        tests/test_openai_codex_client.py -q
"""
from __future__ import annotations

import base64
import importlib.util
import io
import json
import sys
import threading
import time
import types
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
LANE = "openai_codex"
CATALOG = ("gpt-5.3-codex", "gpt-5.3-codex-spark", "gpt-5.5", "gpt-5.4", "gpt-5.4-mini")

_MOD_NAMES = ("zai_proxy", "flat_router", "codex_lane", "tool_schema_sanitizer")


def _load_repo_modules():
    saved = {n: sys.modules.get(n) for n in _MOD_NAMES}
    mods: dict[str, types.ModuleType] = {}
    for name in _MOD_NAMES:
        for p in (str(ENGINE), str(ENGINE / "src")):
            if p not in sys.path:
                sys.path.insert(0, p)
        spec = importlib.util.spec_from_file_location(name, ENGINE / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        for p in (str(ENGINE), str(ENGINE / "src")):
            sys.path.remove(p)
            sys.path.insert(0, p)
        mods[name] = mod
    return mods, saved


@pytest.fixture(scope="module")
def engine():
    mods, saved = _load_repo_modules()
    yield types.SimpleNamespace(
        zp=mods["zai_proxy"], fr=mods["flat_router"], cl=mods["codex_lane"])
    for name, prev in saved.items():
        if prev is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = prev


# ── helpers ─────────────────────────────────────────────────────────────────

def _b64(obj: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


def fake_access_token(*, exp_offset: int = 3600, account_id: str | None = "acct_test_1") -> str:
    """A structurally valid (unsigned) JWT with a real exp claim."""
    claims: dict = {"exp": int(time.time()) + exp_offset}
    if account_id is not None:
        claims["https://api.openai.com/auth"] = {"chatgpt_account_id": account_id}
    return f"{_b64({'alg': 'none'})}.{_b64(claims)}.sig"


def chat_request(**over) -> dict:
    body = {
        "model": "gpt-5.3-codex",
        "messages": [
            {"role": "system", "content": "You are a careful engineer."},
            {"role": "user", "content": "hi"},
        ],
    }
    body.update(over)
    return body


def chat_sse_with_usage(prompt=1000, completion=250, cached=800) -> bytes:
    """The chat SSE shape the lane emits, as the proxy buffers it."""
    final = {
        "id": "chatcmpl-codex-1", "object": "chat.completion.chunk",
        "created": 1, "model": "gpt-5.3-codex",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": prompt, "completion_tokens": completion,
            "total_tokens": prompt + completion,
            "prompt_tokens_details": {"cached_tokens": cached},
        },
    }
    return (b'data: {"choices":[{"delta":{"content":"he"}}]}\n\n'
            + f"data: {json.dumps(final)}\n\n".encode()
            + b"data: [DONE]\n\n")


# ── 1. request translation ──────────────────────────────────────────────────

def test_system_becomes_instructions_and_messages_become_input(engine):
    payload = engine.cl.chat_request_to_responses(chat_request(), "gpt-5.3-codex")
    assert payload["instructions"] == "You are a careful engineer."
    assert payload["store"] is False
    assert payload["model"] == "gpt-5.3-codex"
    assert payload["input"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    ]
    # messages / system must NOT survive as chat fields
    assert "messages" not in payload
    assert all(i.get("role") != "system" for i in payload["input"])


def test_tool_message_becomes_function_call_output_never_a_tool_role(engine):
    """Leaking role=tool into input[] 400s the request (upstream #5709)."""
    body = chat_request(messages=[
        {"role": "system", "content": "s"},
        {"role": "user", "content": "read it"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function",
             "function": {"name": "read_file", "arguments": '{"path":"a"}'}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "file body"},
    ])
    payload = engine.cl.chat_request_to_responses(body, "gpt-5.5")
    kinds = [i.get("type") or i.get("role") for i in payload["input"]]
    assert "tool" not in kinds, f"role=tool leaked into input[]: {payload['input']}"
    assert kinds == ["user", "function_call", "function_call_output"]
    out = [i for i in payload["input"] if i.get("type") == "function_call_output"][0]
    assert out["call_id"] == "call_1" and out["output"] == "file body"


def test_tool_message_without_call_id_is_dropped_not_forwarded(engine):
    body = chat_request(messages=[
        {"role": "user", "content": "x"},
        {"role": "tool", "content": "orphan output"},
    ])
    payload = engine.cl.chat_request_to_responses(body, "gpt-5.4")
    assert [i.get("type") or i.get("role") for i in payload["input"]] == ["user"]


def test_tools_omitted_when_empty_and_present_when_given(engine):
    """The SDK crashes on tools=None (openai==2.24.0, #32892) — omit entirely."""
    bare = engine.cl.chat_request_to_responses(chat_request(), "gpt-5.4")
    assert "tools" not in bare and "tool_choice" not in bare

    with_tools = engine.cl.chat_request_to_responses(chat_request(tools=[{
        "type": "function",
        "function": {"name": "f", "description": "d",
                     "parameters": {"type": "object", "properties": {"a": {"type": "string"}}}},
    }]), "gpt-5.4")
    assert with_tools["tool_choice"] == "auto"
    assert with_tools["parallel_tool_calls"] is True
    tool = with_tools["tools"][0]
    assert tool["type"] == "function" and tool["name"] == "f"
    assert tool["strict"] is False and "function" not in tool


def test_chat_only_fields_are_not_forwarded(engine):
    body = chat_request(
        n=3, logprobs=True, top_logprobs=2, seed=7, max_tokens=99,
        max_output_tokens=99, response_format={"type": "json_object"},
        presence_penalty=0.5, frequency_penalty=0.5, user="u1",
        stream_options={"include_usage": True}, temperature=0.2, top_p=0.9,
    )
    payload = engine.cl.chat_request_to_responses(body, "gpt-5.4")
    for banned in ("n", "logprobs", "top_logprobs", "seed", "max_tokens",
                   "max_output_tokens", "response_format", "presence_penalty",
                   "frequency_penalty", "user", "stream_options", "messages"):
        assert banned not in payload, f"{banned} forwarded to the Responses API"


def test_stream_flag_is_explicit(engine):
    assert engine.cl.chat_request_to_responses(
        chat_request(stream=True), "gpt-5.4")["stream"] is True
    assert "stream" not in engine.cl.chat_request_to_responses(
        chat_request(), "gpt-5.4")


def test_prompt_cache_key_is_bounded(engine):
    payload = engine.cl.chat_request_to_responses(chat_request(), "gpt-5.4")
    key = payload["prompt_cache_key"]
    assert key.startswith("pck_") and len(key) <= 64


def test_unrepresentable_request_raises(engine):
    with pytest.raises(engine.cl.CodexRequestError):
        engine.cl.chat_request_to_responses({"messages": []}, "gpt-5.4")
    with pytest.raises(engine.cl.CodexRequestError):
        engine.cl.chat_request_to_responses(chat_request(), "")
    with pytest.raises(engine.cl.CodexRequestError):
        engine.cl.chat_request_to_responses(chat_request(), None)


# ── 2. tool schema sanitising for the Codex validator ───────────────────────

def test_top_level_combinators_are_stripped_from_translated_tools(engine):
    """The Codex validator rejects a top-level oneOf/anyOf on the parameters."""
    payload = engine.cl.chat_request_to_responses(chat_request(tools=[{
        "type": "function",
        "function": {"name": "q", "parameters": {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "oneOf": [{"required": ["a"]}],
        }},
    }]), "gpt-5.4")
    params = payload["tools"][0]["parameters"]
    assert params["type"] == "object"
    assert "oneOf" not in params and "anyOf" not in params


def test_realistic_tool_schema_is_preserved(engine):
    """Sanitising must be conservative: a healthy schema survives intact."""
    schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "p"},
            "limit": {"type": ["integer", "null"]},
        },
        "required": ["path"],
    }
    payload = engine.cl.chat_request_to_responses(chat_request(tools=[
        {"type": "function", "function": {"name": "read_file", "parameters": schema}},
    ]), "gpt-5.4")
    params = payload["tools"][0]["parameters"]
    assert params["required"] == ["path"]
    assert params["properties"]["path"]["type"] == "string"
    assert params["properties"]["path"]["description"] == "p"
    assert params["properties"]["limit"]["nullable"] is True


def test_sanitizer_is_wired_to_the_vendored_module(engine):
    """The consumer must actually call the vendored sanitizer, not a no-op."""
    import tool_schema_sanitizer as tss
    src = Path(engine.cl.__file__).read_text()
    assert "tool_schema_sanitizer" in src
    assert tss.sanitize_tool_schemas([{"type": "function", "function": {
        "name": "x", "parameters": {"type": "object", "properties": {},
                                    "anyOf": [{"type": "string"}]}}}])[0][
        "function"]["parameters"].get("anyOf") is None


# ── 3. response translation ────────────────────────────────────────────────

def _responses_obj(*, text="hello", tool_calls=None, status="completed",
                   usage=None, incomplete_reason=None) -> dict:
    output = []
    if text is not None:
        output.append({"type": "message", "role": "assistant",
                       "content": [{"type": "output_text", "text": text}]})
    for call in tool_calls or []:
        output.append({"type": "function_call", **call})
    obj = {"id": "resp_1", "object": "response", "model": "gpt-5.3-codex",
           "created_at": 1700000000, "status": status, "output": output}
    if usage is not None:
        obj["usage"] = usage
    if incomplete_reason:
        obj["incomplete_details"] = {"reason": incomplete_reason}
    return obj


def test_output_text_and_usage_map_to_chat(engine):
    out = engine.cl.responses_to_chat_completion(_responses_obj(
        usage={"input_tokens": 1200, "output_tokens": 340, "total_tokens": 1540,
               "input_tokens_details": {"cached_tokens": 1000},
               "output_tokens_details": {"reasoning_tokens": 40}}),
        "gpt-5.3-codex")
    assert out["object"] == "chat.completion"
    assert out["choices"][0]["message"]["content"] == "hello"
    assert out["choices"][0]["finish_reason"] == "stop"
    u = out["usage"]
    assert (u["prompt_tokens"], u["completion_tokens"], u["total_tokens"]) == (1200, 340, 1540)
    assert u["prompt_tokens_details"]["cached_tokens"] == 1000
    assert u["completion_tokens_details"]["reasoning_tokens"] == 40


def test_function_calls_map_to_tool_calls(engine):
    out = engine.cl.responses_to_chat_completion(_responses_obj(
        text=None,
        tool_calls=[{"call_id": "call_9", "name": "read_file",
                     "arguments": '{"path":"a"}'}]), "gpt-5.3-codex")
    msg = out["choices"][0]["message"]
    assert out["choices"][0]["finish_reason"] == "tool_calls"
    assert msg["tool_calls"][0]["id"] == "call_9"
    assert msg["tool_calls"][0]["function"]["name"] == "read_file"
    assert msg["tool_calls"][0]["function"]["arguments"] == '{"path":"a"}'


def test_failed_response_raises_and_empty_response_soft_misses(engine):
    with pytest.raises(engine.cl.CodexRequestError):
        engine.cl.responses_to_chat_completion(
            _responses_obj(text=None, status="failed",
                           usage={"input_tokens": 1, "output_tokens": 0}), "m")
    with pytest.raises(engine.cl.CodexRequestError):
        engine.cl.responses_to_chat_completion(_responses_obj(text=""), "m")


def test_incomplete_max_output_tokens_maps_to_length(engine):
    out = engine.cl.responses_to_chat_completion(_responses_obj(
        text="partial", status="incomplete", incomplete_reason="max_output_tokens"),
        "gpt-5.3-codex")
    assert out["choices"][0]["finish_reason"] == "length"


def test_json_body_with_no_usage_has_no_usage_key(engine):
    out = engine.cl.responses_to_chat_completion(_responses_obj(text="x"), "m")
    assert "usage" not in out


# ── 4. SSE translation ─────────────────────────────────────────────────────

def _events(*evts) -> bytes:
    return b"".join(f"data: {json.dumps(e)}\n\n".encode() for e in evts)


def test_stream_deltas_and_terminal_usage(engine):
    tr = engine.cl.CodexStreamTranslator(model="gpt-5.3-codex")
    out = tr.feed_bytes(_events(
        {"type": "response.output_text.delta", "delta": "he"},
        {"type": "response.output_text.delta", "delta": "llo"},
        {"type": "response.completed", "response": _responses_obj(
            text="hello",
            usage={"input_tokens": 10, "output_tokens": 2, "total_tokens": 12,
                   "input_tokens_details": {"cached_tokens": 4}})},
    ))
    out += tr.finalize()
    text = b"".join(out).decode()
    assert '"content": "he"' in text and '"content": "llo"' in text
    assert '"prompt_tokens": 10' in text and '"completion_tokens": 2' in text
    assert '"cached_tokens": 4' in text
    assert "data: [DONE]" in text
    assert tr.terminal and tr.finish_reason == "stop"


def test_stream_survives_split_lines_across_reads(engine):
    """A TCP read can split an SSE line anywhere — the translator must buffer."""
    tr = engine.cl.CodexStreamTranslator(model="m")
    blob = _events(
        {"type": "response.output_text.delta", "delta": "abc"},
        {"type": "response.completed", "response": _responses_obj(
            text="abc", usage={"input_tokens": 3, "output_tokens": 1,
                               "total_tokens": 4})},
    )
    out: list[bytes] = []
    for i in range(0, len(blob), 7):          # deliberately small, odd chunks
        out += tr.feed_bytes(blob[i:i + 7])
    out += tr.finalize()
    text = b"".join(out).decode()
    assert '"content": "abc"' in text
    assert '"prompt_tokens": 3' in text


def test_stream_tool_call_delta(engine):
    tr = engine.cl.CodexStreamTranslator(model="m")
    out = tr.feed_bytes(_events(
        {"type": "response.output_item.added", "item": {
            "type": "function_call", "call_id": "c1", "name": "read_file",
            "arguments": ""}},
        {"type": "response.function_call_arguments.delta", "item_id": "c1",
         "delta": '{"path"'},
        {"type": "response.completed", "response": _responses_obj(text=None)},
    ))
    out += tr.finalize()
    text = b"".join(out).decode()
    assert '"name": "read_file"' in text and '"id": "c1"' in text
    assert '"arguments": "{\\"path\\""' in text
    assert tr.finish_reason == "tool_calls"


def test_stream_error_event_raises(engine):
    tr = engine.cl.CodexStreamTranslator(model="m")
    with pytest.raises(engine.cl.CodexRequestError):
        tr.feed_bytes(_events({"type": "error", "error": {"message": "quota"}}))
    # finalize still terminates the stream cleanly
    assert b"data: [DONE]" in b"".join(tr.finalize())


def test_finalize_is_idempotent(engine):
    tr = engine.cl.CodexStreamTranslator(model="m")
    first = tr.finalize()
    assert b"data: [DONE]" in b"".join(first)
    assert tr.finalize() == []


# ── 5. the cost chain (a mapping gap looks like a dead lane) ────────────────

def test_cost_resolves_through_the_explicit_codex_branch(engine):
    """'estimated' can ONLY come from a dedicated branch.

    The catch-all returns ``rate_derived_fallback`` — asserting the source
    proves the explicit ``openai_codex`` branch ran, which is precisely the
    mapping-gap failure the card names.
    """
    cost, src = engine.zp._extract_cost(LANE, chat_sse_with_usage(), 1250)
    assert cost is not None and cost > 0, f"cost_usd would be NULL ({cost!r})"
    assert src == "estimated", f"cost_source is {src!r}, expected a dedicated branch"
    assert src != "rate_derived_fallback"


def test_cost_uses_the_registry_seed_as_its_single_source_of_truth(engine):
    rate = engine.zp._codex_plan_equivalent_rate()
    assert rate == engine.fr._SEED_RATES[LANE]
    _, src = engine.zp._extract_cost(LANE, chat_sse_with_usage(prompt=1_000_000,
                                                              completion=0), 1_000_000)
    cost, _ = engine.zp._extract_cost(LANE, chat_sse_with_usage(prompt=1_000_000,
                                                               completion=0), 1_000_000)
    assert src == "estimated"
    assert cost == pytest.approx(float(rate), rel=1e-9)


def test_cost_is_none_rather_than_fabricated_without_usage(engine):
    cost, src = engine.zp._extract_cost(LANE, b'{"choices":[{"message":{}}]}', 0)
    assert (cost, src) == (None, None)


def test_cost_from_a_non_streaming_chat_body(engine):
    body = json.dumps({"choices": [{"message": {"content": "x"}}],
                       "usage": {"prompt_tokens": 100, "completion_tokens": 50,
                                 "total_tokens": 150}}).encode()
    cost, src = engine.zp._extract_cost(LANE, body, 150)
    assert cost is not None and src == "estimated"


# ── 6. the single-flight OAuth holder ──────────────────────────────────────

def _write_auth(path: Path, access: str, refresh: str = "rt-0", **extra) -> None:
    data = {
        "version": 1,
        "providers": {"openai-codex": {
            "tokens": {"access_token": access, "refresh_token": refresh},
            "last_refresh": "2026-01-01T00:00:00Z", "auth_mode": "chatgpt"}},
        "credential_pool": {"openai-codex": [
            {"source": "device_code", "access_token": access, "refresh_token": refresh},
            {"source": "manual:device_code", "access_token": "other", "refresh_token": "rt-other"},
        ]},
        "untouched": {"keep": True},
    }
    data["providers"]["openai-codex"].update(extra)
    path.write_text(json.dumps(data))


def test_missing_credential_is_a_typed_failure_with_no_network(engine, tmp_path, monkeypatch):
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"version": 1, "providers": {}}))
    holder = engine.cl.CodexOAuthHolder(auth_path=auth)
    called = {"n": 0}
    monkeypatch.setattr(holder, "refresh",
                        lambda *a, **k: called.__setitem__("n", called["n"] + 1))
    with pytest.raises(engine.cl.CodexAuthUnavailable) as ei:
        holder.get_token()
    assert ei.value.code == "codex_auth_missing"
    assert ei.value.relogin_required is True
    assert called["n"] == 0, "the holder must not call the token endpoint without a credential"
    assert holder.is_configured() is False


def test_unexpired_token_is_returned_without_refreshing(engine, tmp_path, monkeypatch):
    auth = tmp_path / "auth.json"
    _write_auth(auth, fake_access_token(exp_offset=3600))
    holder = engine.cl.CodexOAuthHolder(auth_path=auth)
    monkeypatch.setattr(holder, "refresh",
                        lambda *a, **k: pytest.fail("refreshed an unexpired token"))
    token, account = holder.get_token()
    assert token.startswith("eyJ") or token.count(".") == 2
    assert account == "acct_test_1"


def test_expiring_token_triggers_exactly_one_refresh(engine, tmp_path, monkeypatch):
    auth = tmp_path / "auth.json"
    _write_auth(auth, fake_access_token(exp_offset=10))  # inside the 120s skew
    holder = engine.cl.CodexOAuthHolder(auth_path=auth)
    fresh = fake_access_token(exp_offset=3600, account_id="acct_test_1")
    calls = {"n": 0}
    lock = threading.Lock()

    def _refresh(refresh_token, timeout_seconds=30.0):
        with lock:
            calls["n"] += 1
        time.sleep(0.05)
        return {"access_token": fresh, "refresh_token": "rt-1"}

    monkeypatch.setattr(holder, "refresh", _refresh)

    results: list[tuple] = []
    threads = [threading.Thread(target=lambda: results.append(holder.get_token()))
               for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert len(results) == 8 and all(r[0] == fresh for r in results)
    assert calls["n"] == 1, f"single-flight violated: {calls['n']} refreshes for 8 callers"


def test_refresh_rotation_is_persisted_and_rest_of_file_preserved(engine, tmp_path, monkeypatch):
    auth = tmp_path / "auth.json"
    _write_auth(auth, fake_access_token(exp_offset=1), refresh="rt-old")
    holder = engine.cl.CodexOAuthHolder(auth_path=auth)
    fresh = fake_access_token(exp_offset=3600)
    monkeypatch.setattr(holder, "refresh", lambda rt, timeout_seconds=30.0: {
        "access_token": fresh, "refresh_token": "rt-new"})
    holder.get_token()

    written = json.loads(auth.read_text())
    entry = written["providers"]["openai-codex"]
    assert entry["tokens"]["refresh_token"] == "rt-new"      # rotation persisted
    assert entry["tokens"]["access_token"] == fresh
    assert entry["auth_mode"] == "chatgpt"
    assert written["untouched"] == {"keep": True}             # rest preserved
    pool = {p["source"]: p for p in written["credential_pool"]["openai-codex"]}
    assert pool["device_code"]["refresh_token"] == "rt-new"
    # An independently-added account must NOT be clobbered (#39236)
    assert pool["manual:device_code"]["refresh_token"] == "rt-other"


def test_second_holder_shares_the_lock_and_observes_the_fresh_token(engine, tmp_path, monkeypatch):
    """Cross-process shape: two Holders on one auth.json -> one refresh."""
    auth = tmp_path / "auth.json"
    _write_auth(auth, fake_access_token(exp_offset=1))
    h1 = engine.cl.CodexOAuthHolder(auth_path=auth)
    h2 = engine.cl.CodexOAuthHolder(auth_path=auth)
    fresh = fake_access_token(exp_offset=3600)
    calls = {"n": 0}

    def _refresh(rt, timeout_seconds=30.0):
        calls["n"] += 1
        time.sleep(0.05)
        return {"access_token": fresh, "refresh_token": "rt-1"}

    monkeypatch.setattr(h1, "refresh", _refresh)
    monkeypatch.setattr(h2, "refresh", _refresh)

    out: list[tuple] = []
    ts = [threading.Thread(target=lambda: out.append(h.get_token())) for h in (h1, h2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=10)
    assert all(r[0] == fresh for r in out)
    assert calls["n"] == 1


def test_refresh_error_taxonomy(engine, tmp_path, monkeypatch):
    """429 keeps the stored token usable; invalid_grant demands a re-login."""
    import urllib.error
    import io
    auth = tmp_path / "auth.json"
    _write_auth(auth, fake_access_token(exp_offset=1))
    holder = engine.cl.CodexOAuthHolder(auth_path=auth)

    def _http_error(code: int, body: bytes):
        def _urlopen(*a, **k):
            raise urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(body))
        monkeypatch.setattr(engine.cl.urllib.request, "urlopen", _urlopen)

    _http_error(429, b'{"error":"rate_limited"}')
    with pytest.raises(engine.cl.CodexAuthUnavailable) as ei:
        holder.get_token()
    assert ei.value.code == "codex_rate_limited" and ei.value.relogin_required is False

    holder2 = engine.cl.CodexOAuthHolder(auth_path=auth)
    _http_error(400, b'{"error":"invalid_grant"}')
    with pytest.raises(engine.cl.CodexAuthUnavailable) as ei2:
        holder2.get_token()
    assert ei2.value.relogin_required is True and ei2.value.retryable is False


def test_refresh_keeps_the_old_refresh_token_when_not_rotated(engine, tmp_path, monkeypatch):
    import io
    auth = tmp_path / "auth.json"
    holder = engine.cl.CodexOAuthHolder(auth_path=auth)

    class _Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(engine.cl.urllib.request, "urlopen",
                        lambda *a, **k: _Resp(json.dumps({
                            "access_token": fake_access_token()}).encode()))
    out = holder.refresh("rt-old")
    assert out["refresh_token"] == "rt-old"
    assert out["access_token"].count(".") == 2


# ── 7. headers ─────────────────────────────────────────────────────────────

def test_cloudflare_headers_are_mandatory_and_present(engine):
    h = engine.cl.codex_headers("tok", "acct-xyz")
    assert h["User-Agent"].startswith("codex_cli_rs/")
    assert h["originator"] == "codex_cli_rs"
    assert h["Authorization"] == "Bearer tok"
    assert h["ChatGPT-Account-ID"] == "acct-xyz"
    assert h["Accept"] == "text/event-stream"


def test_account_id_header_dropped_when_absent(engine):
    assert "ChatGPT-Account-ID" not in engine.cl.codex_headers("tok", None)
    assert "ChatGPT-Account-ID" not in engine.cl.codex_headers("tok", "  ")


def test_jwt_helpers(engine):
    assert engine.cl.codex_account_id(fake_access_token(account_id="a1")) == "a1"
    assert engine.cl.codex_account_id("not-a-jwt") is None
    assert engine.cl.jwt_is_expiring(fake_access_token(exp_offset=10)) is True
    assert engine.cl.jwt_is_expiring(fake_access_token(exp_offset=3600)) is False
    # No readable exp -> not treated as expiring (never an infinite refresh loop)
    assert engine.cl.jwt_is_expiring("opaque") is False


# ── 8. the Handler entry point fails closed ────────────────────────────────

def test_handler_fails_closed_without_a_credential(engine, tmp_path, monkeypatch):
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"version": 1, "providers": {}}))
    monkeypatch.setenv("HERMES_CODEX_AUTH_PATH", str(auth))
    monkeypatch.setattr(engine.cl, "_default_holder",
                        engine.cl.CodexOAuthHolder(auth_path=auth))
    monkeypatch.setattr(engine.cl.urllib.request, "urlopen",
                        lambda *a, **k: pytest.fail("sent a request with no credential"))

    fn = engine.fr._make_dispatch_fn(LANE)
    assert fn is not None and fn.__name__ == "_dispatch_codex"

    class _Stub:
        _try_external_codex = engine.zp.Handler._try_external_codex

    buffer = bytearray()
    assert fn(_Stub(), json.dumps(chat_request()).encode(),
              "gpt-5.3-codex", buffer, 0.0) is False
    assert not buffer, "wrote a response body while failing closed"


# ── 9. end-to-end arm, offline (the closest thing to the card's live evidence) ─
#
# These drive the REAL Handler entry point through the REAL chain
# (arm -> translate -> upstream -> translate back -> _parse_usage ->
# _extract_cost -> _log_api_call) with only the network faked. They are what
# makes "the lane is wired" a checked statement rather than a claim, and they
# pin the two evidence shapes the card names: a NON-NULL cost_usd with a
# cost_source that is not rate_derived_fallback, for a buffered AND a STREAMING
# request. What they deliberately CANNOT prove — and what the card's live
# dispatch 200 is still required for — is Cloudflare acceptance and the true
# upstream SSE frame names on the wire.

class _FakeResp:
    """Stand-in for the object urllib.request.urlopen yields."""

    def __init__(self, body: bytes = b"", *, lines: list[bytes] | None = None,
                 status: int = 200):
        self._body = body
        self._lines = list(lines or [])
        self.status = status
        self.headers = {}

    def read(self, n: int = -1) -> bytes:
        return self._body

    def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeHandler:
    """The subset of BaseHTTPRequestHandler the arm touches."""

    _try_external_codex = None  # bound from the engine module in the fixture

    def __init__(self):
        self.wfile = io.BytesIO()
        self.status = None
        self.sent_headers: list[tuple[str, str]] = []
        self._response_started = False
        self._spend_recorded = False
        self._session_id = None
        self._task_type = None

    def send_response(self, code):
        self.status = code

    def send_header(self, k, v):
        self.sent_headers.append((k, v))

    def end_headers(self):
        pass


@pytest.fixture
def arm(engine, tmp_path, monkeypatch):
    """A Handler-shaped stub wired to a temp auth.json, with telemetry captured."""
    auth = tmp_path / "auth.json"
    _write_auth(auth, fake_access_token(exp_offset=3600))
    monkeypatch.setenv("HERMES_CODEX_AUTH_PATH", str(auth))
    monkeypatch.setattr(engine.cl, "_default_holder",
                        engine.cl.CodexOAuthHolder(auth_path=auth))

    calls: dict = {"log": [], "spend": []}
    monkeypatch.setattr(engine.zp, "_log_api_call",
                        lambda **kw: calls["log"].append(kw))
    monkeypatch.setattr(engine.zp, "_record_spend",
                        lambda *a, **kw: calls["spend"].append((a, kw)))
    for name in ("_mark_funded", "_mark_key_healthy", "_mark_key_failure",
                 "_mark_key_exhausted", "_mark_unfunded", "_record_delivery"):
        monkeypatch.setattr(engine.zp, name, lambda *a, **k: None)
    monkeypatch.setattr(engine.zp, "_garbage_check", lambda *a, **k: None)
    monkeypatch.setattr(engine.zp, "_LIVE_ROUTER", None)

    class _Stub(_FakeHandler):
        pass

    _Stub._try_external_codex = engine.zp.Handler._try_external_codex
    return types.SimpleNamespace(zp=engine.zp, cl=engine.cl, calls=calls,
                                 handler=_Stub(), Stub=_Stub)


def _responses_json_body(*, text="hello world", prompt=2000, completion=500,
                         cached=1500) -> bytes:
    return json.dumps({
        "id": "resp_abc", "object": "response", "model": "gpt-5.3-codex",
        "created_at": 1700000000, "status": "completed",
        "output": [{"type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": text}]}],
        "usage": {"input_tokens": prompt, "output_tokens": completion,
                  "total_tokens": prompt + completion,
                  "input_tokens_details": {"cached_tokens": cached}},
    }).encode()


def test_arm_non_streaming_records_a_non_null_cost(arm, monkeypatch):
    monkeypatch.setattr(arm.cl.urllib.request, "urlopen",
                        lambda *a, **k: _FakeResp(_responses_json_body()))
    buffer = bytearray()
    ok = arm.handler._try_external_codex(
        json.dumps(chat_request()).encode(), "gpt-5.3-codex", buffer, 0.0)

    assert ok is True, "the arm failed on a valid 200 — the lane would look dead"
    assert arm.handler.status == 200
    assert ("X-Failover-Provider", "openai_codex") in arm.handler.sent_headers
    body = json.loads(bytes(buffer))
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "hello world"
    assert body["usage"]["prompt_tokens"] == 2000
    assert body["usage"]["prompt_tokens_details"]["cached_tokens"] == 1500

    assert len(arm.calls["log"]) == 1
    logged = arm.calls["log"][0]
    assert logged["key_name"] == LANE and logged["status_code"] == 200
    assert logged["cost_usd"] is not None and logged["cost_usd"] > 0, (
        "api_calls.cost_usd would be NULL for the lane")
    assert logged["cost_source"] == "estimated"
    assert logged["cost_source"] != "rate_derived_fallback"
    assert logged["total_tokens"] == 2500
    assert logged["cached_tokens"] == 1500
    # the same cost reaches daily_spend
    assert arm.calls["spend"] and arm.calls["spend"][0][1]["actual_cost"] is not None


def test_arm_streaming_records_a_non_null_cost(arm, monkeypatch):
    """The card requires ONE STREAMING request with a non-NULL cost too."""
    lines = [
        b'data: {"type":"response.output_text.delta","delta":"he"}\n',
        b"\n",
        b'data: {"type":"response.output_text.delta","delta":"llo"}\n',
        b"\n",
        b"data: " + json.dumps({"type": "response.completed", "response": {
            "id": "resp_s", "status": "completed", "model": "gpt-5.3-codex",
            "output": [{"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": "hello"}]}],
            "usage": {"input_tokens": 800, "output_tokens": 100,
                      "total_tokens": 900,
                      "input_tokens_details": {"cached_tokens": 600}},
        }}).encode() + b"\n",
        b"\n",
    ]
    monkeypatch.setattr(arm.cl.urllib.request, "urlopen",
                        lambda *a, **k: _FakeResp(lines=lines))
    buffer = bytearray()
    ok = arm.handler._try_external_codex(
        json.dumps(chat_request(stream=True)).encode(), "gpt-5.3-codex",
        buffer, 0.0)

    assert ok is True
    assert arm.handler.status == 200
    text = bytes(buffer).decode()
    assert '"content": "he"' in text and '"content": "llo"' in text
    assert "data: [DONE]" in text
    assert '"prompt_tokens": 800' in text, (
        "the terminal chat chunk must carry usage or the cost is NULL")

    logged = arm.calls["log"][0]
    assert logged["cost_usd"] is not None and logged["cost_usd"] > 0
    assert logged["cost_source"] == "estimated"
    assert logged["total_tokens"] == 900


def test_arm_soft_misses_on_an_empty_200_without_committing(arm, monkeypatch):
    """An empty completion must retry the next candidate, not surface a blank."""
    monkeypatch.setattr(arm.cl.urllib.request, "urlopen",
                        lambda *a, **k: _FakeResp(_responses_json_body(text="")))
    buffer = bytearray()
    assert arm.handler._try_external_codex(
        json.dumps(chat_request()).encode(), "gpt-5.3-codex", buffer, 0.0) is False
    assert arm.handler.status is None and not buffer
    assert arm.handler._response_started is False
    assert arm.calls["log"] == [], "a soft miss must not log a served call"


def test_arm_maps_a_401_to_a_dead_lane(arm, monkeypatch):
    import urllib.error

    def _raise(*a, **k):
        raise urllib.error.HTTPError("u", 401, "Unauthorized", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(arm.cl.urllib.request, "urlopen", _raise)
    seen: list[tuple] = []
    monkeypatch.setattr(arm.zp, "_mark_key_failure", lambda n, t="exhausted": seen.append((n, t)))
    buffer = bytearray()
    assert arm.handler._try_external_codex(
        json.dumps(chat_request()).encode(), "gpt-5.3-codex", buffer, 0.0) is False
    assert ("openai_codex", "dead") in seen
    assert not buffer


def test_arm_uses_the_native_slug_for_the_wire_and_the_canonical_for_the_log(arm, monkeypatch):
    """_PROVIDER_MODEL_NAMES drives the wire model; the log carries canonical."""
    sent: dict = {}

    def _capture(req, timeout=None):
        sent["url"] = req.full_url
        sent["body"] = json.loads(req.data.decode())
        return _FakeResp(_responses_json_body())

    monkeypatch.setattr(arm.cl.urllib.request, "urlopen", _capture)
    arm.handler._try_external_codex(
        json.dumps(chat_request(model="gpt-5.4-mini")).encode(),
        "gpt-5.4-mini", bytearray(), 0.0)
    assert sent["url"].endswith("/responses")
    assert "chat/completions" not in sent["url"]
    assert sent["body"]["model"] == "gpt-5.4-mini"
    assert sent["body"]["store"] is False
    assert arm.calls["log"][0]["model"] == "gpt-5.4-mini"




if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
