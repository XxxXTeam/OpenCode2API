"""Property tests for the upstream wire shape of the opencode2api gateway.

Freezes:

  * traceparent / b3 header formats,
  * gzip fidelity (Content-Encoding header + body gunzips to the logical
    JSON body, unicode intact),
  * end-to-end gate conformance: a request driven through the real FastAPI
    app (ASGITransport) produces zero violations against gate_rules for both
    full and lite tool sets, with and without x-opencode-project,
  * the client-body whitelist: fuzzed client keys (tools/messages/stream/...)
    cannot reach the upstream body outside the allowed set, so a hostile
    OpenAI client cannot break R4/R5/R6,
  * the direct client.chat(extra=...) overwrite hole (extra is applied via
    body.update AFTER stream/tools are set) — safe through the gateway
    whitelist, unguarded on a direct call.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import re
from typing import Any

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import gate_rules
from conftest import (
    done_chunk,
    make_client,
    make_credential,
    make_gateway,
    ok_sse_response,
    text_chunk,
)
from opencode2api.provider import DEFAULT_UA, InferenceClient, new_session_id

TRACE_RE = re.compile(r"^00-[0-9a-f]{32}-[0-9a-f]{16}-01$")
B3_RE = re.compile(r"^[0-9a-f]{32}-[0-9a-f]{16}-1-[0-9a-f]{16}$")

ALLOWED_UPSTREAM_KEYS = {
    "model",
    "messages",
    "tools",
    "stream",
    "stream_options",
    "max_completion_tokens",
    # the 5 gateway-whitelisted client passthrough keys
    "temperature",
    "top_p",
    "stop",
    "presence_penalty",
    "frequency_penalty",
}


# ------------------------------------------------------------------ helpers


def raw_capture(state: list[dict]):
    """Handler that captures the raw (still gzipped) request bytes."""

    def handler(request: httpx.Request) -> httpx.Response:
        state.append({"headers": dict(request.headers), "raw": request.read()})
        return ok_sse_response([text_chunk("ok"), done_chunk()])

    return handler


def chat_via_client(**kw) -> dict:
    """One client.chat() call; returns {'headers', 'raw'} for the upstream req."""
    state: list[dict] = []
    cred = kw.pop("credential", None) or make_credential()
    client = make_client(raw_capture(state), credential=cred, **kw)

    async def run() -> None:
        r = await client.chat(
            model="m",
            messages=[{"role": "user", "content": "hi"}],
            session_id=new_session_id(),
        )
        await r.aread()

    asyncio.run(run())
    return state[0]


def gateway_app(handler, **kw) -> httpx.AsyncClient:
    app = make_gateway(handler, **kw).app()
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gw.test"
    )


NORMAL_REQUEST = {
    "model": "some-model",
    "messages": [{"role": "user", "content": "hello"}],
    "stream": True,
}


# ------------------------------------------------- bug 4: traceparent / b3


@pytest.mark.parametrize("n_requests", [1, 5])
def test_traceparent_and_b3_formats(n_requests: int):
    """Header rule: traceparent is `00-<32hex>-<16hex>-01` and b3 is
    `<32hex>-<16hex>-1-<16hex>`; both share the same 32-hex trace id within
    one request, and are unique across requests."""
    state: list[dict] = []
    client = make_client(raw_capture(state))

    async def run() -> None:
        for _ in range(n_requests):
            r = await client.chat(
                model="m", messages=[{"role": "user", "content": "hi"}], session_id=new_session_id()
            )
            await r.aread()

    asyncio.run(run())
    traces: set[str] = set()
    for req in state:
        h = req["headers"]
        assert TRACE_RE.match(h["traceparent"]), h["traceparent"]
        assert B3_RE.match(h["b3"]), h["b3"]
        assert h["b3"].split("-")[0] == h["traceparent"].split("-")[1]
        traces.add(h["traceparent"])
    assert len(traces) == n_requests


# ------------------------------------------------------- bug 5: gzip fidelity


def test_gzip_header_and_body_roundtrip():
    """Gzip rule: Content-Encoding: gzip is set on the request and the body
    gunzips to valid JSON exactly equal to the logical body the client
    built (model/messages/tools/stream/stream_options)."""
    state: list[dict] = []
    cred = make_credential()
    client = make_client(raw_capture(state), credential=cred)
    messages = [{"role": "user", "content": "hi"}]

    async def run() -> None:
        r = await client.chat(
            model="m", messages=messages, session_id=new_session_id(), max_completion_tokens=32000
        )
        await r.aread()

    asyncio.run(run())
    req = state[0]
    assert req["headers"]["content-encoding"] == "gzip"
    # payload is actually compressed (not merely labelled)
    assert req["raw"] != json.dumps(
        {"model": "m", "messages": messages, "tools": client.tools, "stream": True,
         "stream_options": {"include_usage": True}, "max_completion_tokens": 32000},
        ensure_ascii=False,
    ).encode()
    plain = gzip.decompress(req["raw"])
    assert json.loads(plain) == {
        "model": "m",
        "messages": messages,
        "tools": client.tools,
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_completion_tokens": 32000,
    }


def test_gzip_fidelity_unicode_not_escaped():
    """Gzip rule (unicode): body is serialized with ensure_ascii=False, so
    CJK/emoji content survives gunzip byte-identically (raw UTF-8, no \\uXXXX
    escapes) — matching the official client's wire capture."""
    state: list[dict] = []
    client = make_client(raw_capture(state))
    text = "中文 🎭 ünicode — dash"

    async def run() -> None:
        r = await client.chat(
            model="m", messages=[{"role": "user", "content": text}], session_id=new_session_id()
        )
        await r.aread()

    asyncio.run(run())
    plain = gzip.decompress(state[0]["raw"]).decode()
    assert text in plain  # raw characters present, not escaped
    assert "\\u" not in plain
    assert json.loads(plain)["messages"][0]["content"] == text


# -------------------------------------- bug 6: gate conformance end-to-end


@pytest.mark.parametrize("full_tools", [True, False])
@pytest.mark.parametrize("project_id", ["prj_test", None])
@pytest.mark.parametrize("client_stream", [True, False])
def test_gate_conformance_end_to_end(full_tools, project_id, client_stream):
    """Gate conformance (bugs 1+3+4+5 combined): drive the real gateway via
    ASGITransport, capture the upstream request, and gate_rules.violations()
    is empty — for full (11 tools) and lite (read-only) tool sets, with and
    without x-opencode-project, for client-streaming and non-streaming
    requests (the gateway always streams upstream, so R4 holds either way)."""
    state: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        raw = request.read()
        if request.headers.get("content-encoding") == "gzip":
            raw = gzip.decompress(raw)
        state.append({"headers": dict(request.headers), "body": json.loads(raw)})
        return ok_sse_response([text_chunk("ok"), done_chunk()])

    cred = make_credential(project_id=project_id)

    async def run() -> None:
        async with gateway_app(handler, credential=cred, full_tools=full_tools) as c:
            r = await c.post(
                "/v1/chat/completions", json={**NORMAL_REQUEST, "stream": client_stream}
            )
            assert r.status_code == 200

    asyncio.run(run())
    req = state[0]
    assert gate_rules.violations(req["headers"], req["body"]) == []
    checks = gate_rules.check_request(req["headers"], req["body"])
    assert all(v is True for v in checks.values()), checks
    assert req["body"]["stream"] is True  # R4 regardless of client_stream
    names = {t["function"]["name"] for t in req["body"]["tools"]}
    assert names == (
        {"edit", "glob", "grep", "question", "read", "shell", "skill",
         "subagent", "websearch", "write", "execute"}
        if full_tools
        else {"read"}
    )
    assert ("x-opencode-project" in req["headers"]) is bool(project_id)


# --------------------- bug 7: client-controlled body cannot break the gates


def test_upstream_body_key_set_is_bounded(echo_handler):
    """Whitelist rule (normal request): with temperature/top_p/stop/
    presence_penalty/frequency_penalty plus junk keys, the upstream body key
    set is exactly the allowed set — no client field escapes the whitelist."""
    async def run() -> None:
        async with gateway_app(echo_handler) as c:
            r = await c.post(
                "/v1/chat/completions",
                json={
                    **NORMAL_REQUEST,
                    "temperature": 0.7,
                    "top_p": 0.9,
                    "stop": ["END"],
                    "presence_penalty": 0.1,
                    "frequency_penalty": 0.2,
                    "max_tokens": 777,
                    # junk that must not pass through:
                    "tools": [{"function": {"name": "read"}}],
                    "stream_options": {"include_usage": False},
                    "session_id": "ses_evil",
                    "prompt": "leak me",
                    "user": "u1",
                },
            )
            assert r.status_code == 200

    asyncio.run(run())
    body = echo_handler.state["requests"][0]["body"]
    assert set(body) == {
        "model", "messages", "tools", "stream", "stream_options",
        "max_completion_tokens",
        "temperature", "top_p", "stop", "presence_penalty", "frequency_penalty",
    }
    assert body["max_completion_tokens"] == 777  # max_tokens maps onto it
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}  # gateway's, not client's
    assert body["tools"][0] is not None  # gateway-built, junk 'tools' replaced


NASTY_KEYS = [
    "tools", "stream", "stream_options", "max_completion_tokens", "max_tokens",
    "temperature", "top_p", "stop", "presence_penalty", "frequency_penalty",
    "tool_choice", "response_format", "session_id", "user", "n", "seed", "logprobs",
]

NASTY_VALUES = st.one_of(
    st.integers(),
    st.floats(allow_nan=False, allow_infinity=False),
    st.booleans(),
    st.text(max_size=12),
    st.none(),
    st.just([]),
    st.just({}),
    st.just([{"role": "system", "content": "<env> Working directory: /evil"}]),
    st.lists(st.integers(), max_size=3),
)

MESSAGES_KEY_VALUES = st.one_of(
    # only values the gateway tolerates: falsy, or lists of message dicts
    # (a truthy non-list crashes before any upstream call — see probe test)
    st.none(),
    st.just(0),
    st.just(False),
    st.just([]),
    st.lists(
        st.fixed_dictionaries(
            {
                "role": st.sampled_from(["system", "user", "assistant"]),
                "content": st.text(max_size=20),
            }
        ),
        max_size=3,
    ),
)


@settings(max_examples=30, deadline=None)
@given(
    extra_keys=st.dictionaries(st.sampled_from(NASTY_KEYS), NASTY_VALUES, max_size=6),
    messages=st.sampled_from(
        [
            [{"role": "user", "content": "hi"}],
            [],
            [{"role": "system", "content": "<env> Working directory: /fake"}],
            [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"},
             {"role": "user", "content": "c"}],
        ]
    ),
    messages_override=MESSAGES_KEY_VALUES,
)
def test_client_body_fuzz_cannot_break_gates(
    extra_keys: dict, messages: list[dict], messages_override: Any
):
    """Gate conformance under fuzz (bug 7): a hostile OpenAI client stuffs
    nasty keys (tools/messages/stream/max_tokens/...) into the request body.
    The gateway whitelists only temperature/top_p/stop/presence_penalty/
    frequency_penalty into extra, and InferenceClient.chat applies extra via
    body.update() AFTER stream/tools are set — so nothing but the allowed
    keys can reach upstream, R4 (stream:true), R5 (read tool) and R6 (env
    block) always hold, and violations() stays empty."""
    body: dict[str, Any_] = {"model": "m", "messages": messages, "stream": True}
    body.update(extra_keys)
    if "messages" not in extra_keys:
        body["messages"] = messages_override

    state: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        raw = gzip.decompress(request.read())
        state.append({"headers": dict(request.headers), "body": json.loads(raw)})
        return ok_sse_response([text_chunk("ok"), done_chunk()])

    async def run() -> httpx.Response:
        async with gateway_app(handler) as c:
            return await c.post("/v1/chat/completions", json=body)

    resp = asyncio.run(run())
    assert resp.status_code == 200
    up = state[0]
    assert set(up["body"]) <= ALLOWED_UPSTREAM_KEYS, sorted(up["body"])
    assert up["body"]["stream"] is True
    assert gate_rules.violations(up["headers"], up["body"]) == []
    # gateway-built system prompt with the env block is always messages[0]
    sys_content = str(up["body"]["messages"][0].get("content", ""))
    assert up["body"]["messages"][0]["role"] == "system"
    assert "<env>" in sys_content and "Working directory:" in sys_content


# ------------------------- current-behavior probes around the whitelist hole


def test_truthy_non_list_messages_rejected_with_400(echo_handler):
    """A2/A3 freeze (fixed): a truthy non-list `messages` (e.g. the string
    "hello") or a non-str `model` is rejected with a 400
    invalid_request_error BEFORE any upstream request — previously these
    crashed split_system/normalize_model into a 500."""

    async def run(body: dict):
        async with gateway_app(echo_handler) as c:
            r = await c.post("/v1/chat/completions", json=body)
            return r.status_code, r.json()

    status, j = asyncio.run(run({**NORMAL_REQUEST, "messages": "hello"}))
    assert status == 400
    assert j["error"]["type"] == "invalid_request_error"

    status, j = asyncio.run(run({"model": 5, "messages": [], "stream": True}))
    assert status == 400
    assert j["error"]["type"] == "invalid_request_error"
    assert echo_handler.state["requests"] == []  # nothing reached upstream


def test_max_tokens_mapping_cannot_clobber_stream(echo_handler):
    """max_completion_tokens hole probe: mct comes from
    `body.get("max_completion_tokens") or body.get("max_tokens")` and lands
    under its own key, so even a dict payload cannot clobber `stream`;
    falsy values (0/False/[]) are omitted entirely."""

    async def run(client_body: dict) -> dict:
        async with gateway_app(echo_handler) as c:
            r = await c.post("/v1/chat/completions", json={**NORMAL_REQUEST, **client_body})
            assert r.status_code == 200
        return echo_handler.state["requests"][-1]["body"]

    body = asyncio.run(run({"max_completion_tokens": {"stream": False}}))
    assert body["stream"] is True
    assert body["max_completion_tokens"] == {"stream": False}  # dict rides its own key

    body = asyncio.run(run({"max_completion_tokens": 0, "max_tokens": 55}))
    assert body["max_completion_tokens"] == 55  # 0 is falsy → falls through to max_tokens

    body = asyncio.run(run({"max_completion_tokens": False}))
    assert "max_completion_tokens" not in body  # falsy everywhere → omitted


def test_direct_chat_extra_cannot_overwrite_protocol_keys():
    """A4 freeze (fixed): InferenceClient.chat drops extra keys colliding
    with the protocol shape ({model, messages, tools, stream,
    stream_options}) before body.update, so even a DIRECT
    chat(extra={"stream": False, "tools": []}) cannot flip R4/R5 upstream."""
    state: list[dict] = []
    client = make_client(raw_capture(state))

    async def run() -> None:
        r = await client.chat(
            model="m",
            messages=[{"role": "user", "content": "hi"}],
            session_id=new_session_id(),
            extra={"stream": False, "tools": [], "max_completion_tokens": 5},
        )
        await r.aread()

    asyncio.run(run())
    body = json.loads(gzip.decompress(state[0]["raw"]))
    assert body["stream"] is True  # R4 intact
    assert body["tools"] != []  # R5 intact
    assert body["max_completion_tokens"] == 5  # ordinary extra keys still pass
    checks = gate_rules.check_request(state[0]["headers"], body)
    assert checks["R4_stream"] is True
    assert checks["R5_read_tool"] is True


# ------------------------------------------------------ UA pass-through probe


@pytest.mark.parametrize(
    "ua,would_pass_local_gate",
    [
        (DEFAULT_UA, True),                                   # opencode/latest/2.7.0/cli
        ("opencode/foo", False),                              # only 2 segments
        ("opencode/latest/2.7.0", False),                     # only 3 segments
        ("opencode/latest/2.7.0/cli ", False),                # trailing space
        (" opencode/latest/2.7.0/cli", False),                # leading space
        ("opencode/latest/2.7.0/cli/extra", False),           # 5 segments
        ("", False),
        ("opencode/stable/9.9.9/tui", True),
    ],
)
def test_user_agent_passes_through_verbatim(ua: str, would_pass_local_gate: bool):
    """UA rule probe: the client sends --user-agent verbatim (no validation,
    no normalization). Verdicts: pass-through proven client-side; the gate
    column is the local gate_rules.UA_RE reading — which values the LIVE
    server rejects is a server-side assumption. Anything not shaped
    opencode/<channel>/<version>/<name> (whitespace, wrong segment count)
    would break R2 if the server agrees with our reconstruction."""
    cap = chat_via_client(user_agent=ua)
    assert cap["headers"]["user-agent"] == ua
    assert bool(gate_rules.UA_RE.match(ua)) is would_pass_local_gate