"""Property tests for anonymous "public mode" (no login).

Captured evidence (docs/provider-protocol.md §13): a fresh-data-dir opencode
client with no credential sends `Authorization: Bearer public` and NO
x-opencode-org-id header; the free models are served from a per-IP anonymous
quota that answers 429 FreeUsageLimitError with a long Retry-After when
spent.
"""

from __future__ import annotations

import gzip
import json
import time

import httpx

from conftest import (
    done_chunk,
    error_response,
    make_credential,
    make_gateway,
    ok_sse_response,
    text_chunk,
)
from opencode2api.config import resolve_config
from opencode2api.credentials import ANONYMOUS_TOKEN, anonymous_credential
from opencode2api.provider import InferenceClient, new_session_id

import gate_rules

EMPTY_CLI = {k: None for k in (
    "HOST", "PORT", "BASE_URL", "DB", "DIRECTORY", "USER_AGENT",
    "CLIENT_NAME", "LITE_TOOLS", "LOG_LEVEL", "ACCESS_TOKEN", "ORG_ID", "PROJECT_ID",
)}


def gateway_app(gateway):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gateway.app()), base_url="http://gw.test"
    )


# ------------------------------------------------------------- credential shape


def test_anonymous_credential_shape():
    c = anonymous_credential()
    assert c.access_token == ANONYMOUS_TOKEN == "public"
    assert not c.org_id
    assert not c.project_id
    assert not c.refresh_token
    assert not c.expired  # expires None never expires


# ------------------------------------------------------------- wire headers


def _captured_headers(handler_state, i=-1) -> dict:
    return handler_state["requests"][i]["headers"]


def test_anonymous_headers_have_no_org_id():
    state: dict = {"requests": []}

    def handler(request: httpx.Request) -> httpx.Response:
        state["requests"].append(dict(request.headers))
        return ok_sse_response([text_chunk("ok"), done_chunk()])

    client = InferenceClient(
        anonymous_credential(), transport=httpx.MockTransport(handler)
    )

    async def run():
        r = await client.chat(
            model="m", messages=[], session_id=new_session_id()
        )
        await r.aread()

    import asyncio

    asyncio.run(run())
    h = {k.lower(): v for k, v in state["requests"][0].items()}
    assert h["authorization"] == "Bearer public"
    assert "x-opencode-org-id" not in h  # capture-verified: absent, not empty
    assert h["x-opencode-session"]  # session headers still minted


def test_logged_in_headers_keep_org_id():
    state: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        state.append(dict(request.headers))
        return ok_sse_response([text_chunk("ok"), done_chunk()])

    client = InferenceClient(
        make_credential(access_token="st_x", org_id="org_y"),
        transport=httpx.MockTransport(handler),
    )

    async def run():
        r = await client.chat(model="m", messages=[], session_id=new_session_id())
        await r.aread()

    import asyncio

    asyncio.run(run())
    h = {k.lower(): v for k, v in state[0].items()}
    assert h["x-opencode-org-id"] == "org_y"


def test_models_anonymous_has_no_org_header():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.headers))
        return httpx.Response(200, json={"data": [{"id": "m1", "name": "M"}]})

    client = InferenceClient(
        anonymous_credential(), transport=httpx.MockTransport(handler)
    )

    async def run():
        return await client.models()

    import asyncio

    out = asyncio.run(run())
    h = {k.lower(): v for k, v in seen[0].items()}
    assert h["authorization"] == "Bearer public"
    assert "x-opencode-org-id" not in h
    assert out == [{"id": "m1", "name": "M"}]


# ------------------------------------------------------------- gateway e2e


def test_gateway_anonymous_request_passes_gate():
    """End-to-end: anonymous credential through the whole gateway; the
    captured upstream request satisfies all six gates (R1 via the public
    exemption)."""
    state: dict = {"requests": []}

    def handler(request: httpx.Request) -> httpx.Response:
        raw = request.read()
        if request.headers.get("content-encoding") == "gzip":
            raw = gzip.decompress(raw)
        state["requests"].append(
            {"headers": dict(request.headers), "body": json.loads(raw)}
        )
        return ok_sse_response([text_chunk("ok"), done_chunk()])

    gateway = make_gateway(handler, credential=anonymous_credential())

    async def run():
        async with gateway_app(gateway) as c:
            r = await c.post(
                "/v1/chat/completions",
                json={"model": "deepseek-v4.1-flash-free", "messages": [{"role": "user", "content": "hi"}]},
            )
            return r.status_code, r.json()

    import asyncio

    status, j = asyncio.run(run())
    assert status == 200
    assert j["choices"][0]["message"]["content"] == "ok"
    req = state["requests"][0]
    h = {k.lower(): v for k, v in req["headers"].items()}
    assert h["authorization"] == "Bearer public"
    assert "x-opencode-org-id" not in h
    assert gate_rules.violations(req["headers"], req["body"]) == []


# ------------------------------------------------------------- Retry-After


def _quota_handler(calls: list, retry_after: str | None):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        headers = {"Retry-After": retry_after} if retry_after else {}
        return httpx.Response(
            429,
            headers=headers,
            content=json.dumps(
                {"type": "error", "error": {"type": "FreeUsageLimitError", "message": "Free usage limit reached."}}
            ).encode(),
            request=request,
        )

    return handler


def _post(gateway, stream=False):
    async def run():
        async with gateway_app(gateway) as c:
            return await c.post(
                "/v1/chat/completions",
                json={"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": stream},
            )

    import asyncio

    return asyncio.run(run())


def test_big_retry_after_short_circuits_non_stream():
    calls: list = []
    gateway = make_gateway(_quota_handler(calls, "4166"))
    r = _post(gateway)
    assert r.status_code == 429
    assert r.headers["retry-after"] == "4166"
    assert len(calls) == 1  # no pointless 3-attempt burn
    assert r.json()["error"]["type"] == "FreeUsageLimitError"


def test_big_retry_after_short_circuits_stream():
    calls: list = []
    gateway = make_gateway(_quota_handler(calls, "4166"))
    r = _post(gateway, stream=True)
    assert r.status_code == 200  # SSE envelope
    lines = [ln[6:] for ln in r.text.splitlines() if ln.startswith("data: ")]
    assert lines[-1] == "[DONE]"
    err = json.loads(lines[0])["error"]
    assert err["type"] == "FreeUsageLimitError"
    assert err["retry_after"] == 4166
    assert len(calls) == 1


def test_small_retry_after_still_retries(monkeypatch):
    calls: list = []
    handler = _quota_handler(calls, "2")
    sleep_calls: list = []

    async def no_sleep(s):
        sleep_calls.append(s)

    monkeypatch.setattr("opencode2api.gateway.asyncio.sleep", no_sleep)
    gateway = make_gateway(handler)
    r = _post(gateway)
    assert r.status_code == 429
    assert "retry-after" not in r.headers  # short backoff -> not surfaced
    assert len(calls) == 3
    assert sleep_calls == [1.0, 2.0]


def test_retry_after_http_date_parsed():
    from opencode2api.gateway import _retry_after_secs

    h = httpx.Headers({"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"})  # in the past
    assert _retry_after_secs(h) == 0.0
    future = time.strftime(
        "%a, %d %b %Y %H:%M:%S GMT", time.gmtime(time.time() + 3600)
    )
    h2 = httpx.Headers({"retry-after": future})
    assert 3590 < _retry_after_secs(h2) <= 3600
    assert _retry_after_secs(httpx.Headers({})) is None
    assert _retry_after_secs(httpx.Headers({"retry-after": "garbage"})) is None


# ---------------------------------------------------------------- config key


def test_anonymous_config_parsing():
    cfg = resolve_config({**EMPTY_CLI, "ANONYMOUS": "true"}, environ={}, config_path=None)
    assert cfg.anonymous == "true"
    cfg = resolve_config({**EMPTY_CLI, "ANONYMOUS": " false "}, environ={}, config_path=None)
    assert cfg.anonymous == "false"
    cfg = resolve_config(EMPTY_CLI, environ={}, config_path=None)
    assert cfg.anonymous == "auto"
    import pytest

    with pytest.raises(ValueError, match="ANONYMOUS"):
        resolve_config({**EMPTY_CLI, "ANONYMOUS": "maybe"}, environ={}, config_path=None)