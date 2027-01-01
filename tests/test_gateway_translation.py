"""Property tests for the gateway translation layer.

Covers `_translate_chunk` (upstream chunk -> OpenAI chunk), `Gateway
._non_stream` (SSE stream -> aggregated chat.completion), `split_system` /
`build_messages` (system-message folding + official prompt assembly),
`normalize_model`, `session_for` sticky affinity, and the upstream body
whitelist — each frozen against a real bug from development history, plus
probes of the implicit rules, end-to-end through ASGITransport against a
capturing MockTransport handler.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import time
from typing import Any

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from conftest import done_chunk, make_gateway, ok_sse_response, text_chunk
from gate_rules import SES_RE, check_request, violations
from opencode2api.gateway import (
    Gateway,
    _msg_text,
    _translate_chunk,
    normalize_model,
    split_system,
)

# --------------------------------------------------------------------- helpers


def delta_chunk(delta: dict, finish: str | None = None) -> dict:
    """A one-choice SSE chunk carrying the given delta."""
    return {
        "id": "c1",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def tool_chunk(*tool_calls: dict, finish: str | None = None) -> dict:
    return delta_chunk({"tool_calls": list(tool_calls)}, finish=finish)


def _gw() -> Gateway:
    """Gateway whose upstream response is irrelevant (we feed _non_stream
    a pre-built response directly)."""
    return make_gateway(lambda req: ok_sse_response([]))


async def _agg(chunks: list[dict[str, Any]], model: str = "m1", cid: str = "cid") -> dict:
    """Run Gateway._non_stream over a serialized SSE stream, parse the body."""
    r = await _gw()._non_stream(ok_sse_response(chunks), cid, model)
    return json.loads(bytes(r.body))


def agg_sync(chunks: list[dict[str, Any]]) -> dict:
    return asyncio.run(_agg(chunks))


def capture_handler(state: dict) -> object:
    """gzip-decoding capture handler: records every upstream request."""

    def handler(request: httpx.Request) -> httpx.Response:
        raw = request.read()
        if request.headers.get("content-encoding") == "gzip":
            raw = gzip.decompress(raw)
        state["requests"].append(
            {"headers": dict(request.headers), "body": json.loads(raw), "url": str(request.url)}
        )
        return ok_sse_response([text_chunk("ok"), done_chunk()])

    return handler


USER_MSG = {"role": "user", "content": "hi"}


async def _e2e(handler, body: dict, **gwkw: object) -> httpx.Response:
    """POST /v1/chat/completions through the real ASGI app."""
    gw = make_gateway(handler, **gwkw)
    app = gw.app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gw.test"
    ) as c:
        return await c.post("/v1/chat/completions", json=body)


def e2e_sync(handler, body: dict, **gwkw: object) -> httpx.Response:
    return asyncio.run(_e2e(handler, body, **gwkw))


# ============================================================== _translate_chunk


def test_translate_passes_through_role_content_reasoning_tool_calls() -> None:
    """Pass-through rule: delta.role / content / reasoning_content /
    tool_calls survive _translate_chunk verbatim, finish_reason is stamped
    onto the re-emitted choice, and chunk id/model/created are replaced by
    the gateway's."""
    tcs = [{"index": 0, "id": "call_1", "type": "function",
            "function": {"name": "read", "arguments": '{"path": "x"}'}}]
    chunk = {
        "id": "up-1",
        "object": "chat.completion.chunk",
        "created": 42,
        "model": "up-model",
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": "he",
                    "reasoning_content": "r", "tool_calls": tcs},
                    "finish_reason": "tool_calls"}],
    }
    out = _translate_chunk(chunk, "CID", "gw-model")
    assert out["id"] == "CID"
    assert out["object"] == "chat.completion.chunk"
    assert out["created"] == 42
    assert out["model"] == "up-model"
    assert out["choices"] == [{"index": 0, "delta": {"role": "assistant", "content": "he",
                              "reasoning_content": "r", "tool_calls": tcs},
                              "finish_reason": "tool_calls"}]


def test_translate_empty_string_content_preserved() -> None:
    """`is not None` bug: content is copied with a truthiness check bug
    fixed to `delta.get("content") is not None`, so the empty string ""
    (the first delta after role) survives translation instead of being
    dropped."""
    out = _translate_chunk(delta_chunk({"role": "assistant", "content": ""}), "CID", "m")
    assert out["choices"][0]["delta"] == {"role": "assistant", "content": ""}


def test_translate_none_content_omitted() -> None:
    """None-content rule: a delta with content: None yields no content key
    (the `is not None` guard), while role still passes."""
    out = _translate_chunk(delta_chunk({"role": "assistant", "content": None}), "CID", "m")
    assert out["choices"][0]["delta"] == {"role": "assistant"}


def test_translate_usage_only_chunk_gets_empty_choices() -> None:
    """Usage-chunk rule: a chunk with choices: [] and usage re-emits with
    `choices: []` (not dropped) plus the usage block — the OpenAI wire form
    of the final usage frame."""
    out = _translate_chunk(done_chunk({"prompt_tokens": 1, "completion_tokens": 2,
                                       "total_tokens": 3}), "CID", "m")
    assert out["choices"] == []
    assert out["usage"] == {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}


def test_translate_chunk_with_neither_choices_nor_usage_dropped() -> None:
    """Drop rule: a chunk with neither choices nor usage translates to None
    and the generator skips it (no empty frame on the wire)."""
    assert _translate_chunk({"id": "c1", "object": "chat.completion.chunk"}, "CID", "m") is None


def test_translate_chunk_with_both_choices_and_usage_keeps_both() -> None:
    """Both rule: choices wins the if/elif, but the trailing usage check is
    independent, so a chunk carrying both emits choices AND usage."""
    chunk = {
        "choices": [{"index": 0, "delta": {"content": "x"}, "finish_reason": "stop"}],
        "usage": {"total_tokens": 9},
    }
    out = _translate_chunk(chunk, "CID", "m")
    assert out["choices"][0]["delta"] == {"content": "x"}
    assert out["usage"] == {"total_tokens": 9}


def test_translate_stamps_gateway_values_and_model_fallback() -> None:
    """Stamping rule: id/object are the gateway's; model falls back to the
    gateway model when the chunk lacks one — `chunk.get("model") or model`
    means even an empty-string model falls back; created passes through when
    present and defaults to now when absent."""
    chunk = delta_chunk({"content": "x"})
    out = _translate_chunk(chunk, "CID", "gw-model")
    now = int(time.time())
    assert out["model"] == "gw-model"
    assert now - 5 <= out["created"] <= now + 5
    # explicit model wins; empty string falls back (or-semantics probe)
    assert _translate_chunk({**chunk, "model": "up"}, "CID", "gw")["model"] == "up"
    assert _translate_chunk({**chunk, "model": ""}, "CID", "gw")["model"] == "gw"


_wire_chunk = st.fixed_dictionaries(
    {},
    optional={
        "choices": st.sampled_from(
            [None, [], [{}], [{"delta": {}}], [{"delta": {"content": "x", "role": "assistant"}}]]
        ),
        "usage": st.sampled_from([None, {}, {"prompt_tokens": 1}]),
        "model": st.sampled_from([None, "", "up-model"]),
        "created": st.sampled_from([None, 0, 1234567890]),
    },
)


@given(_wire_chunk)
@settings(deadline=None)
def test_translate_invariants(chunk: dict) -> None:
    """Fuzz invariants: out is None exactly when the chunk has neither
    truthy choices nor truthy usage; otherwise id/object/model/created are
    stamped per the rules above and usage presence mirrors the chunk."""
    out = _translate_chunk(chunk, "CID", "gw-model")
    has_choices = bool(chunk.get("choices"))
    has_usage = bool(chunk.get("usage"))
    if not has_choices and not has_usage:
        assert out is None
        return
    assert out is not None
    assert out["id"] == "CID"
    assert out["object"] == "chat.completion.chunk"
    assert out["model"] == (chunk.get("model") or "gw-model")
    if "created" in chunk:
        assert out["created"] == chunk["created"]
    else:
        now = int(time.time())
        assert now - 5 <= out["created"] <= now + 5
    assert bool(out.get("choices")) == has_choices or has_usage
    if has_choices:
        assert out["choices"][0]["index"] == 0
    else:
        assert out["choices"] == []
    assert ("usage" in out) == has_usage


# ================================================================== _non_stream


@given(st.lists(st.text(alphabet="ab \n", min_size=0, max_size=8), max_size=8))
@settings(deadline=None)
def test_non_stream_content_deltas_concatenate_exactly(parts: list) -> None:
    """Concatenation property: any sequence of content deltas aggregates to
    exactly their join ("" aggregates to content None per the `or None`
    rule, so compare with `(content or "")`)."""
    body = agg_sync([text_chunk(p) for p in parts] + [done_chunk()])
    msg = body["choices"][0]["message"]
    assert (msg["content"] or "") == "".join(parts)
    assert "reasoning_content" not in msg


def test_non_stream_reasoning_accumulates_separately() -> None:
    """Separate accumulation bug: reasoning_content aggregates into its own
    field and never leaks into content (or vice versa)."""
    chunks = [
        delta_chunk({"content": "A", "reasoning_content": "r1"}),
        delta_chunk({"content": "B", "reasoning_content": "r2"}),
        done_chunk(),
    ]
    msg = agg_sync(chunks)["choices"][0]["message"]
    assert msg["content"] == "AB"
    assert msg["reasoning_content"] == "r1r2"


def test_non_stream_tool_calls_merge_fragmented_name_and_arguments_by_index() -> None:
    """Fragmented tool-call merge: function.name and function.arguments are
    APPENDED across chunks for the same index, and id is set (last wins)."""
    chunks = [
        tool_chunk({"index": 0, "id": "call_1", "type": "function",
                    "function": {"name": "rea", "arguments": ""}}),
        tool_chunk({"index": 0, "function": {"name": "d", "arguments": '{"path"'}}),
        tool_chunk({"index": 0, "function": {"arguments": ': "x"}'}}, finish="tool_calls"),
    ]
    msg = agg_sync(chunks)["choices"][0]["message"]
    assert msg["tool_calls"] == [{
        "id": "call_1",
        "type": "function",
        "function": {"name": "read", "arguments": '{"path": "x"}'},
    }]
    assert msg["content"] is None


def test_non_stream_multi_index_tool_calls_sorted_by_index_in_output() -> None:
    """Out-of-order merge: tool_calls arriving as index 1 then 0 are
    re-emitted sorted by index (list order in the response is by index,
    not arrival order)."""
    chunks = [
        tool_chunk({"index": 1, "id": "c2", "type": "function",
                    "function": {"name": "write", "arguments": "{}"}}),
        tool_chunk({"index": 0, "id": "c1", "type": "function",
                    "function": {"name": "read", "arguments": "{}"}}),
    ]
    msg = agg_sync(chunks)["choices"][0]["message"]
    assert [t["id"] for t in msg["tool_calls"]] == ["c1", "c2"]
    assert [t["function"]["name"] for t in msg["tool_calls"]] == ["read", "write"]


def test_non_stream_tool_call_missing_index_defaults_to_zero() -> None:
    """index-default rule: `tc.get("index", 0)` — fragments without an index
    field all merge into slot 0."""
    chunks = [
        tool_chunk({"id": "a", "type": "function", "function": {"name": "re", "arguments": ""}}),
        tool_chunk({"function": {"name": "ad", "arguments": "{}"}}),
    ]
    msg = agg_sync(chunks)["choices"][0]["message"]
    assert msg["tool_calls"] == [{
        "id": "a", "type": "function", "function": {"name": "read", "arguments": "{}"},
    }]


def test_non_stream_finish_reason_captured_from_any_chunk_else_stop() -> None:
    """finish-anywhere rule: the first truthy finish_reason wins the slot no
    matter which chunk carries it; with none anywhere it defaults to
    "stop"."""
    chunks = [
        delta_chunk({"content": "x"}),
        tool_chunk({"index": 0, "id": "c", "type": "function",
                    "function": {"name": "read", "arguments": "{}"}}, finish="tool_calls"),
        delta_chunk({}),
    ]
    assert agg_sync(chunks)["choices"][0]["finish_reason"] == "tool_calls"
    assert agg_sync([delta_chunk({"content": "x"}), done_chunk()])["choices"][0][
        "finish_reason"] == "stop"


def test_non_stream_usage_taken_from_usage_chunk_absent_otherwise() -> None:
    """Usage rule: usage is lifted from the usage chunk into the top level;
    a stream with no usage chunk emits no usage key at all."""
    usage = {"prompt_tokens": 11, "completion_tokens": 22, "total_tokens": 33}
    assert agg_sync([text_chunk("x"), done_chunk(usage)])["usage"] == usage
    assert "usage" not in agg_sync([text_chunk("x")])


def test_non_stream_empty_content_is_none() -> None:
    """`or None` rule: a reply with only reasoning (no content deltas) has
    content None, not ""."""
    msg = agg_sync([delta_chunk({"reasoning_content": "think"}), done_chunk()])[
        "choices"][0]["message"]
    assert msg["content"] is None
    assert msg["reasoning_content"] == "think"


# ================================================================== split_system


def test_split_system_any_position_multiple_messages_order_preserved() -> None:
    """Position rule: system messages at ANY position (before/between/after
    user messages) are pulled out, in encounter order, joined with "\\n\\n";
    rest keeps the non-system messages in order."""
    msgs = [
        {"role": "user", "content": "u1"},
        {"role": "system", "content": "S1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a1"},
        {"role": "system", "content": "S2"},
        {"role": "user", "content": "u3"},
    ]
    extra, rest = split_system(msgs)
    assert extra == "S1\n\nS2"
    assert rest == [msgs[0], msgs[2], msgs[3], msgs[5]]


def test_split_system_content_str_or_list_of_parts() -> None:
    """Content-shape rule: str and list-of-parts content both fold — list
    parts contribute only their type=="text" entries, joined with "\\n" by
    _msg_text, non-text parts ignored."""
    msgs = [
        {"role": "system", "content": "S1"},
        {"role": "system", "content": [
            {"type": "text", "text": "A"},
            {"type": "image", "text": "ignored"},
            {"type": "text", "text": "B"},
        ]},
        {"role": "user", "content": "u"},
    ]
    extra, rest = split_system(msgs)
    assert extra == "S1\n\nA\nB"
    assert rest == [msgs[2]]


def test_split_system_empty_and_none_content_dropped() -> None:
    """Drop rule: a system message with empty string / None / [] content is
    dropped entirely — absent from extra AND from rest (it never reaches
    the wire in either form)."""
    msgs = [
        {"role": "system", "content": ""},
        {"role": "user", "content": "u1"},
        {"role": "system", "content": None},
        {"role": "system", "content": "S"},
        {"role": "system", "content": []},
        {"role": "user", "content": "u2"},
    ]
    extra, rest = split_system(msgs)
    assert extra == "S"
    assert rest == [msgs[1], msgs[5]]


_msg_lists = st.lists(
    st.one_of(
        st.fixed_dictionaries({
            "role": st.just("system"),
            "content": st.one_of(
                st.text(alphabet="abXY 1", min_size=0, max_size=8),
                st.just(None),
                st.just([]),
            ),
        }),
        st.fixed_dictionaries({
            "role": st.just("user"),
            "content": st.text(alphabet="abXY", min_size=0, max_size=6),
        }),
        st.fixed_dictionaries({
            "role": st.just("assistant"),
            "content": st.one_of(st.text(alphabet="abXY", max_size=6), st.none()),
        }),
    ),
    max_size=8,
)


@given(_msg_lists)
@settings(deadline=None)
def test_split_system_fuzz_properties(messages: list) -> None:
    """Fuzz properties: rest is exactly the non-system messages in order
    (nothing else lost or duplicated); every non-empty system text appears
    in extra IN ORDER (scan forward from the previous match)."""
    extra, rest = split_system(messages)
    assert rest == [m for m in messages if m.get("role") != "system"]
    pos = 0
    for m in messages:
        if m.get("role") == "system":
            t = _msg_text(m.get("content"))
            if t:
                i = extra.find(t, pos)
                assert i != -1, (extra, t, pos)
                pos = i + len(t)


# ================================================================ build_messages


async def test_build_messages_exactly_one_system_first_with_env_block() -> None:
    """Single-system rule: build_messages emits exactly ONE system message,
    first; the official prompt (head + <env> block with Working directory)
    comes first and the client's folded system text is appended at the
    very end after "\\n\\n"."""
    gw = _gw()
    msgs = await gw.build_messages(
        [
            {"role": "system", "content": "S1"},
            {"role": "user", "content": "u1"},
            {"role": "system", "content": "S2"},
        ],
        "m1",
    )
    assert sum(1 for m in msgs if m.get("role") == "system") == 1
    assert msgs[0]["role"] == "system"
    content = msgs[0]["content"]
    assert "OpenCode" in content
    assert "<env>" in content and "</env>" in content
    assert "Working directory:" in content
    assert content.endswith("S1\n\nS2")
    assert msgs[1:] == [{"role": "user", "content": "u1"}]


async def test_build_messages_e2e_gate_conformance(echo_handler) -> None:
    """R1-R6 end-to-end: a request minted through the real ASGI app passes
    every gate rule (Bearer+org, UA shape, session ts window, stream:true,
    read tool, <env> block) against gate_rules.check_request, and the
    client's system text landed in the official system message."""
    body = {
        "model": "opencode/gpt-5",
        "messages": [{"role": "user", "content": "hi"}, {"role": "system", "content": "S"}],
        "stream": False,
    }
    resp = await _e2e(echo_handler, body)
    assert resp.status_code == 200
    req = echo_handler.state["requests"][0]
    checks = check_request(req["headers"], req["body"])
    assert all(checks.values()), checks
    assert violations(req["headers"], req["body"]) == []
    up = req["body"]
    assert up["model"] == "gpt-5"
    sys_msg = up["messages"][0]
    assert sys_msg["role"] == "system"
    assert "<env>" in sys_msg["content"]
    assert "Working directory:" in sys_msg["content"]
    assert sys_msg["content"].endswith("\n\nS")
    out = resp.json()
    assert out["choices"][0]["message"]["content"] == "ok"
    assert out["usage"]["total_tokens"] == 3


# ============================================================== normalize_model


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("x", "x"),
        ("opencode/x", "x"),
        ("opencode/", ""),
        ("opencode/opencode/x", "opencode/x"),
        ("", ""),
        ("opencode/opencode/", "opencode/"),
        ("OpenCode/x", "OpenCode/x"),
    ],
)
def test_normalize_model_cases(spec: str, expected: str) -> None:
    """Prefix rule: exactly ONE leading "opencode/" is stripped (case
    sensitive); "opencode/" alone normalizes to "" which the endpoint
    rejects as a missing model."""
    assert normalize_model(spec) == expected


@given(st.text())
@settings(deadline=None)
def test_normalize_model_fuzz_single_prefix_strip(s: str) -> None:
    """Fuzz: normalize_model is exactly str.removeprefix("opencode/") —
    one strip, no recursion, no other normalization."""
    assert normalize_model(s) == s.removeprefix("opencode/")


@pytest.mark.parametrize("model", ["", "opencode/", None])
def test_normalize_model_empty_yields_gateway_400(model) -> None:
    """400 rule: model "" (missing) or "opencode/" (prefix with no id) ->
    HTTP 400 invalid_request_error "model is required", no upstream call."""
    state = {"requests": []}
    h = capture_handler(state)
    body = {"messages": [USER_MSG]}
    if model is not None:
        body["model"] = model
    resp = e2e_sync(h, body)
    assert resp.status_code == 400
    assert resp.json()["error"]["message"] == "model is required"
    assert state["requests"] == []


# =================================================================== session_for


def test_session_sticky_same_first_user_message() -> None:
    """Stickiness rule: the same first user message always maps to the same
    ses_ id across repeated session_for calls (memoized in _sessions)."""
    gw = _gw()
    sid1 = gw.session_for([USER_MSG])
    sid2 = gw.session_for([{"role": "user", "content": "hi"},
                           {"role": "assistant", "content": "a"},
                           {"role": "user", "content": "later"}])
    assert sid1 == sid2
    assert SES_RE.match(sid1)


def test_session_different_first_user_different_id() -> None:
    """Divergence rule: a different first user message mints a different
    session id (collision-free for distinct first messages)."""
    gw = _gw()
    assert gw.session_for([USER_MSG]) != gw.session_for([{"role": "user", "content": "hi!"}])


def test_session_keyed_on_first_user_message_ignoring_system_prefix() -> None:
    """First-USER rule: session_for scans for the first role=="user", so a
    leading system message does not change the key — [sys, user] and
    [user] hash identically."""
    gw = _gw()
    assert gw.session_for([{"role": "system", "content": "S"}, USER_MSG]) == \
        gw.session_for([USER_MSG])


def test_session_list_content_hashed_via_msg_text() -> None:
    """_msg_text rule: list-of-parts content hashes via its joined text, so
    [{"type":"text","text":"hi"}] keys the same session as "hi"."""
    gw = _gw()
    assert gw.session_for([{"role": "user",
                            "content": [{"type": "text", "text": "hi"}]}]) == \
        gw.session_for([USER_MSG])


def test_session_dict_grows_unboundedly_no_eviction() -> None:
    """CURRENT-BEHAVIOR PROBE (memory rule): _sessions has no eviction,
    TTL or size cap — every distinct first user message permanently adds
    one entry to the Gateway instance dict. Documented assumption:
    process-lifetime bounded by conversation count."""
    gw = _gw()
    for i in range(40):
        gw.session_for([{"role": "user", "content": f"m{i}"}])
    assert len(gw._sessions) == 40
    for i in range(40):  # repeats add nothing
        gw.session_for([{"role": "user", "content": f"m{i}"}])
    assert len(gw._sessions) == 40


async def test_session_e2e_sticky_headers(echo_handler) -> None:
    """Sticky affinity end-to-end: two POSTs with the same first user
    message send the identical x-opencode-session header upstream; a
    different first user sends a different one."""
    gw = make_gateway(echo_handler)  # one Gateway: _sessions memo is per-instance
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gw.app()), base_url="http://gw.test"
    ) as c:
        async def post(body):
            resp = await c.post("/v1/chat/completions", json=body)
            assert resp.status_code == 200
            return echo_handler.state["requests"][-1]["headers"]["x-opencode-session"]

        sid1 = await post({"model": "m1", "messages": [USER_MSG]})
        sid2 = await post({"model": "m1", "messages": [
            {"role": "system", "content": "S"}, USER_MSG]})
        sid3 = await post({"model": "m1", "messages": [{"role": "user", "content": "other"}]})
    assert sid1 == sid2
    assert sid1 != sid3


# ============================================================ upstream whitelist

UPSTREAM_KEYS = {
    "model", "messages", "tools", "stream", "stream_options",
    "max_completion_tokens", "temperature", "top_p", "stop",
    "presence_penalty", "frequency_penalty",
}

_foreign_key = st.text(
    alphabet="abcdefghijklmn_0123456789", min_size=1, max_size=12
).filter(lambda k: k not in UPSTREAM_KEYS)

@given(st.dictionaries(_foreign_key,
                        st.one_of(st.integers(0, 5), st.text(max_size=5),
                                  st.booleans(), st.none()),
                        min_size=1, max_size=5))
@settings(deadline=None, max_examples=30)
def test_extra_whitelist_fuzz_unknown_client_keys_dropped(extra: dict) -> None:
    """Whitelist property (bug #8): random extra keys on the client body
    never leak upstream — the captured request contains only the core
    fields + stream_options + the five sampling pass-through keys. A client
    "extra" key is just another unknown key and leaks nothing."""
    extra = dict(extra, **{"extra": {"nested": True}})
    state = {"requests": []}
    h = capture_handler(state)
    resp = e2e_sync(h, {"model": "m1", "messages": [USER_MSG], **extra})
    assert resp.status_code == 200
    up = state["requests"][0]["body"]
    assert set(up) <= UPSTREAM_KEYS
    for k in extra:
        assert k not in up
    assert up["stream"] is True
    assert up["stream_options"] == {"include_usage": True}


def test_extra_whitelist_sampling_keys_pass_through_and_stream_options_pinned() -> None:
    """Pass-through rule: temperature/top_p/stop/presence_penalty/
    frequency_penalty are forwarded when present, and the gateway's
    stream_options always wins over a client-supplied one."""
    state = {"requests": []}
    h = capture_handler(state)
    e2e_sync(h, {
        "model": "m1",
        "messages": [USER_MSG],
        "temperature": 0.7,
        "top_p": 0.9,
        "stop": ["END"],
        "presence_penalty": 0.1,
        "frequency_penalty": 0.2,
        "stream_options": {"include_usage": False},
        "user": "sneaky",
    })
    up = state["requests"][0]["body"]
    assert up["temperature"] == 0.7
    assert up["top_p"] == 0.9
    assert up["stop"] == ["END"]
    assert up["presence_penalty"] == 0.1
    assert up["frequency_penalty"] == 0.2
    assert up["stream_options"] == {"include_usage": True}  # client's dropped
    assert "user" not in up


@pytest.mark.parametrize(
    ("body_extra", "expected"),
    [
        ({"max_completion_tokens": 100, "max_tokens": 50}, 100),
        ({"max_completion_tokens": 0, "max_tokens": 50}, 50),
        ({"max_completion_tokens": None, "max_tokens": 7}, 7),
        ({"max_completion_tokens": 12}, 12),
        ({"max_tokens": 50}, 50),
        ({}, None),
    ],
)
def test_mct_precedence(body_extra: dict, expected: int | None) -> None:
    """mct precedence: `mct or max_tokens` — max_completion_tokens wins
    when truthy; falsy values (0/None/absent) fall through to max_tokens;
    both absent -> key omitted upstream."""
    state = {"requests": []}
    h = capture_handler(state)
    e2e_sync(h, {"model": "m1", "messages": [USER_MSG], **body_extra})
    up = state["requests"][0]["body"]
    if expected is None:
        assert "max_completion_tokens" not in up
    else:
        assert up["max_completion_tokens"] == expected


def test_max_tokens_zero_alone_silently_dropped() -> None:
    """CURRENT-BEHAVIOR PROBE (falsy-limit rule): `max_tokens: 0` with no
    max_completion_tokens is falsy, so the `or` chain yields 0, which the
    client's `if max_completion_tokens:` guard drops — an explicit client
    request for a zero-token budget is silently ignored (0 is not
    distinguishable from unset)."""
    state = {"requests": []}
    h = capture_handler(state)
    e2e_sync(h, {"model": "m1", "messages": [USER_MSG], "max_tokens": 0})
    up = state["requests"][0]["body"]
    assert "max_completion_tokens" not in up


# ================================================================== stream E2E


async def test_stream_e2e_translated_chunks_and_done_sentinel(echo_handler) -> None:
    """Stream path end-to-end: every re-emitted chunk carries the gateway
    chatcmpl- id and the normalized model (chunk had none), the delta
    passes through, the usage frame arrives with choices: [], and the
    gateway appends exactly one terminal `data: [DONE]`."""
    gw = make_gateway(echo_handler)
    app = gw.app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gw.test"
    ) as c:
        async with c.stream(
            "POST",
            "/v1/chat/completions",
            json={"model": "opencode/m1", "messages": [USER_MSG], "stream": True},
        ) as resp:
            assert resp.status_code == 200
            lines = [l async for l in resp.aiter_lines()]
    payload = [l[len("data: "):] for l in lines if l.startswith("data: ")]
    assert payload[-1] == "[DONE]"
    chunks = [json.loads(p) for p in payload[:-1]]
    assert len(chunks) == 2  # text chunk + usage frame
    assert len({c["id"] for c in chunks}) == 1
    assert chunks[0]["id"].startswith("chatcmpl-")
    assert all(c["model"] == "m1" for c in chunks)
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    assert chunks[0]["choices"][0]["delta"]["content"] == "ok"
    assert chunks[1]["choices"] == []
    assert chunks[1]["usage"]["total_tokens"] == 3
    assert echo_handler.state["requests"][0]["body"]["model"] == "m1"