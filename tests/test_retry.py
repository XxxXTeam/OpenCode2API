"""Property tests for the gateway retry matrix and _upstream_error envelopes.

Freezes the real-bug history in opencode2api.gateway (open_upstream +
_upstream_error):

  6. retry matrix — 401/403 credential recovery (db swap vs oauth refresh),
     429/5xx/400-"Model is unavailable" retries with fresh session ids and
     backoff, status clamping (>=500 -> 502), pre-chat refresh of an expired
     credential, and the stream-endpoint error envelope.
  7. _upstream_error — envelope extraction, double envelope, plain text,
     empty text, missing/null error key, and fuzz invariants.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import time

import httpx
import pytest
from hypothesis import given, settings, strategies as st

from conftest import (
    error_response,
    make_client,
    make_credential,
    make_gateway,
    ok_sse_response,
    text_chunk,
    done_chunk,
)
import opencode2api.gateway as gw_module
from opencode2api.gateway import _upstream_error

CHAT_PATH = "/inference/openai/v1/chat/completions"
REFRESH_PATH = "/auth/device/token"

DEFAULT_REFRESH_BODY = {
    "access_token": "st_refreshed",
    "refresh_token": "rt_refreshed",
    "expires_in": 3600,
    "org_id": "org_refreshed",
}


# ------------------------------------------------------------------ helpers


class RefreshSpy:
    """MockTransport handler for the oauth refresh endpoint, with call log."""

    def __init__(self, body: dict | None = None, status: int = 200):
        self.body = body if body is not None else DEFAULT_REFRESH_BODY
        self.status = status
        self.calls: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(
            {
                "url": str(request.url),
                "json": json.loads(request.content),
                "headers": dict(request.headers),
            }
        )
        return httpx.Response(self.status, json=self.body, request=request)


class Up:
    """Scripted upstream chat handler.

    chat_steps: list of request->Response factories; the last one repeats
    if more calls arrive. Refresh calls (path /auth/device/token) are
    answered by RefreshSpy-compatible state when one is attached.
    """

    def __init__(self, chat_steps):
        self.chat_steps = list(chat_steps)
        self.chat_calls: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        raw = request.read()
        if request.headers.get("content-encoding") == "gzip":
            raw = gzip.decompress(raw)
        body = json.loads(raw) if raw else None
        assert request.url.path == CHAT_PATH, request.url.path
        step = self.chat_steps[min(len(self.chat_calls), len(self.chat_steps) - 1)]
        self.chat_calls.append(
            {"headers": dict(request.headers), "body": body, "url": str(request.url)}
        )
        return step(request)

    @property
    def bearers(self) -> list[str | None]:
        return [c["headers"].get("authorization") for c in self.chat_calls]

    @property
    def sessions(self) -> list[str | None]:
        return [c["headers"].get("x-opencode-session") for c in self.chat_calls]


def chat_ok(text: str = "ok"):
    return lambda request: ok_sse_response([text_chunk(text), done_chunk()])


def chat_err(status: int, payload: str | dict):
    return lambda request: error_response(status, payload)


def patch_load_credential(monkeypatch, result):
    """Replace opencode2api.gateway.load_credential; returns a call counter."""
    calls: list = []

    def fake(*args, **kwargs):
        calls.append((args, kwargs))
        return result

    monkeypatch.setattr(gw_module, "load_credential", fake)
    return calls


@pytest.fixture
def no_sleep(monkeypatch):
    """Neutralise the asyncio.sleep(1.0 + attempt) backoff; records delays."""
    delays: list[float] = []

    async def fake_sleep(delay, *args, **kwargs):
        delays.append(delay)

    monkeypatch.setattr(gw_module.asyncio, "sleep", fake_sleep)
    return delays


async def post_chat(gateway, **body_kw):
    body = {"model": "test-model", "messages": [{"role": "user", "content": "hi"}], **body_kw}
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gateway.app()), base_url="http://gw.test"
    )
    try:
        return await client.post("/v1/chat/completions", json=body)
    finally:
        await client.aclose()


def sse_data_lines(text: str) -> list[str]:
    return [ln[len("data: ") :] for ln in text.splitlines() if ln.startswith("data: ")]


# ------------------------------------------- 6a. 401/403 credential recovery


async def test_401_then_200_db_swap_retries_without_refresh(monkeypatch):
    """BUG-6 freeze: 401 with a DIFFERENT token in the db -> gateway swaps
    client.credential (no oauth refresh call) and retries; the 401 path does
    NOT mint a new session id and does NOT sleep."""
    up = Up([chat_err(401, {"error": {"message": "token expired"}}), chat_ok()])
    cred = make_credential(access_token="st_orig", org_id="org_orig", refresh_token="rt_x")
    gateway = make_gateway(up, credential=cred)
    loads = patch_load_credential(
        monkeypatch, make_credential(access_token="st_from_db", org_id="org_from_db")
    )

    r = await post_chat(gateway)

    assert r.status_code == 200
    assert len(up.chat_calls) == 2
    assert up.bearers == ["Bearer st_orig", "Bearer st_from_db"]
    assert len(loads) == 1  # load_credential probed exactly once
    # 401 recovery reuses the sticky session (new_session_id only on the
    # generic retry path)
    assert up.sessions[0] == up.sessions[1]


@pytest.mark.parametrize("status", [401, 403])
async def test_401_then_200_same_token_goes_oauth_refresh(monkeypatch, status):
    """BUG-6 freeze: 401/403 with the SAME token still in the db (or no db)
    -> falls through to oauth refresh via credential._transport; the retried
    chat carries the NEW bearer. 403 is handled identically to 401."""
    spy = RefreshSpy(body={"access_token": "st_refreshed", "expires_in": 3600})
    cred = make_credential(access_token="st_orig", org_id="org_orig", refresh_token="rt_x")
    cred._transport = httpx.MockTransport(spy)
    up = Up([chat_err(status, {"error": {"message": "unauthorized"}}), chat_ok()])
    gateway = make_gateway(up, credential=cred)
    loads = patch_load_credential(monkeypatch, cred)  # db re-read returns same token

    r = await post_chat(gateway)

    assert r.status_code == 200
    assert len(up.chat_calls) == 2
    assert up.bearers == ["Bearer st_orig", "Bearer st_refreshed"]
    assert len(spy.calls) == 1
    assert spy.calls[0]["url"] == "https://console.test/auth/device/token"
    assert spy.calls[0]["json"] == {
        "grant_type": "refresh_token",
        "refresh_token": "rt_x",
        "client_id": "opencode-cli",
    }
    assert len(loads) == 1
    assert up.sessions[0] == up.sessions[1]


@pytest.mark.parametrize("variant", ["no_refresh_token", "refresh_fails"])
async def test_401_all_recovery_paths_exhausted_surfaces_401(monkeypatch, variant):
    """Probe: 401 where db re-read gives None AND oauth refresh is impossible
    (no refresh_token) or fails -> the error text is still readable after
    resp.aclose() and the gateway surfaces 401 after ONE chat call."""
    if variant == "no_refresh_token":
        cred = make_credential(access_token="st_orig", refresh_token=None)
    else:
        cred = make_credential(access_token="st_orig", refresh_token="rt_x")
        cred._transport = httpx.MockTransport(RefreshSpy(status=400))
    up = Up([chat_err(401, {"error": {"message": "denied"}})])
    gateway = make_gateway(up, credential=cred)
    patch_load_credential(monkeypatch, None)

    r = await post_chat(gateway)

    assert r.status_code == 401
    assert len(up.chat_calls) == 1
    assert r.json()["error"]["message"] == "denied"


# ------------------------------------------- 6b. generic retryable matrix


async def test_429_twice_then_200_retries_with_fresh_sessions_and_backoff(monkeypatch, no_sleep):
    """BUG-6 freeze: retryable 429 x2 -> 3 chat calls, a NEW session id per
    retry, backoff sleeps of 1.0 then 2.0 (skipped here), then success."""
    up = Up([chat_err(429, {"error": {"message": "slow down"}})] * 2 + [chat_ok()])
    gateway = make_gateway(up)

    r = await post_chat(gateway)

    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "ok"
    assert len(up.chat_calls) == 3
    assert no_sleep == [1.0, 2.0]
    assert up.sessions[0] != up.sessions[1]
    assert up.sessions[1] != up.sessions[2]
    assert len(set(up.sessions)) == 3


async def test_400_model_unavailable_is_retryable(monkeypatch, no_sleep):
    """BUG-6 freeze: 400 whose message contains "Model is unavailable" is
    retryable like a 5xx; second attempt succeeds."""
    up = Up(
        [
            chat_err(400, {"error": {"message": "Upstream request failed: Model is unavailable."}}),
            chat_ok(),
        ]
    )
    gateway = make_gateway(up)

    r = await post_chat(gateway)

    assert r.status_code == 200
    assert len(up.chat_calls) == 2
    assert no_sleep == [1.0]
    assert up.sessions[0] != up.sessions[1]


async def test_400_other_message_surfaces_immediately():
    """BUG-6 freeze: any other 400 message is NOT retryable -> gateway 400
    after ONE chat call, error envelope extracted from the upstream body."""
    up = Up(
        [chat_err(400, {"error": {"message": "bad model", "type": "invalid_request_error"}})]
    )
    gateway = make_gateway(up)

    r = await post_chat(gateway)

    assert r.status_code == 400
    assert len(up.chat_calls) == 1
    err = r.json()["error"]
    assert err["message"] == "bad model"
    assert err["type"] == "invalid_request_error"


@pytest.mark.parametrize("status", [500, 502, 503, 504])
async def test_5xx_exhausted_clamps_to_502(monkeypatch, no_sleep, status):
    """BUG-6 freeze: status clamp `status if status < 500 else 502` — any
    5xx that exhausts the 3 attempts surfaces as gateway 502."""
    up = Up([chat_err(status, {"error": {"message": "upstream boom"}})] * 3)
    gateway = make_gateway(up)

    r = await post_chat(gateway)

    assert r.status_code == 502
    assert len(up.chat_calls) == 3
    assert no_sleep == [1.0, 2.0]
    assert r.json()["error"]["message"] == "upstream boom"


async def test_429_exhausted_stays_429(monkeypatch, no_sleep):
    """BUG-6 freeze: 429 < 500 so the clamp keeps it; 3 calls, gateway 429."""
    up = Up([chat_err(429, {"error": {"message": "rate limited"}})] * 3)
    gateway = make_gateway(up)

    r = await post_chat(gateway)

    assert r.status_code == 429
    assert len(up.chat_calls) == 3
    assert no_sleep == [1.0, 2.0]
    assert r.json()["error"]["message"] == "rate limited"


async def test_expired_credential_refreshes_before_first_chat():
    """BUG-6 freeze: credential expired at start (expires=now-1) with a
    refresh_token -> oauth refresh runs BEFORE the first chat call and the
    first chat already carries the new bearer."""
    spy = RefreshSpy(body={"access_token": "st_fresh", "expires_in": 3600})
    cred = make_credential(
        access_token="st_stale", refresh_token="rt_x", expires=int(time.time() * 1000) - 1
    )
    cred._transport = httpx.MockTransport(spy)
    up = Up([chat_ok()])
    gateway = make_gateway(up, credential=cred)

    r = await post_chat(gateway)

    assert r.status_code == 200
    assert len(up.chat_calls) == 1
    assert up.bearers == ["Bearer st_fresh"]
    assert len(spy.calls) == 1
    assert spy.calls[0]["json"]["refresh_token"] == "rt_x"
    # expiry rotated -> no further refreshes
    assert not cred.expired


# ------------------------------------------- 6c. stream endpoint


async def test_stream_429_retry_then_success(monkeypatch, no_sleep):
    """BUG-6 freeze (stream): retryable 429s on the stream endpoint recover
    exactly like the non-stream path — 3 chat calls, fresh sessions, backoff
    — and the successful SSE body flows through."""
    up = Up([chat_err(429, {"error": {"message": "rate limited"}})] * 2 + [chat_ok("streamed")])
    gateway = make_gateway(up)

    r = await post_chat(gateway, stream=True)

    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    lines = sse_data_lines(r.text)
    assert lines[-1] == "[DONE]"
    payloads = [json.loads(ln) for ln in lines[:-1]]
    contents = [
        (p["choices"][0]["delta"].get("content")) for p in payloads if p.get("choices")
    ]
    assert "streamed" in contents
    assert len(up.chat_calls) == 3
    assert no_sleep == [1.0, 2.0]
    assert len(set(up.sessions)) == 3


# ---- CURRENT BEHAVIOR (BUG) -----------------------------------------------
# gateway.py gen() (stream branch) does `resp, err = await open_upstream()`,
# but open_upstream's failure return is the 3-tuple (None, status, text) —
# the non-stream branch handles it correctly via opened[1]/opened[0]. So a
# retry-exhausted stream raises ValueError: too many values to unpack inside
# the StreamingResponse generator instead of emitting
# `data: {"error": ...}` + `data: [DONE]`. This test FREEZES the buggy
# behavior (ASGITransport re-raises app exceptions).
# -----------------------------------------------------------------------------


async def test_stream_exhausted_retries_emit_sse_error(monkeypatch, no_sleep):
    """BUG-A freeze (fixed): stream + retries exhausted -> HTTP 200 SSE body
    carrying data: {"error": ...} then data: [DONE] (gen() indexes the
    3-tuple failure return instead of unpacking it into 2 names)."""
    up = Up([chat_err(429, {"error": {"message": "rate limited"}})] * 3)
    gateway = make_gateway(up)

    r = await post_chat(gateway, stream=True)
    assert r.status_code == 200
    lines = sse_data_lines(r.text)
    assert lines[-1] == "[DONE]"
    payloads = [json.loads(ln) for ln in lines[:-1]]
    assert payloads[0]["error"]["message"] == "rate limited"
    assert len(up.chat_calls) == 3
    assert no_sleep == [1.0, 2.0]


async def test_stream_401_retry_then_ok(monkeypatch):
    """BUG-6 freeze (stream): 401 mid-open recovers via the same db/oauth
    path and the successful SSE body flows through the stream."""
    spy = RefreshSpy()
    cred = make_credential(access_token="st_orig", refresh_token="rt_x")
    cred._transport = httpx.MockTransport(spy)
    up = Up([chat_err(401, {"error": {"message": "unauthorized"}}), chat_ok("streamed")])
    gateway = make_gateway(up, credential=cred)
    patch_load_credential(monkeypatch, cred)  # same token -> oauth path

    r = await post_chat(gateway, stream=True)

    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    lines = sse_data_lines(r.text)
    assert lines[-1] == "[DONE]"
    payloads = [json.loads(ln) for ln in lines[:-1]]
    contents = [
        (p["choices"][0]["delta"].get("content"))
        for p in payloads
        if p.get("choices")
    ]
    assert "streamed" in contents
    assert len(up.chat_calls) == 2
    assert up.bearers == ["Bearer st_orig", "Bearer st_refreshed"]


# ------------------------------------------- 7. _upstream_error envelopes


def test_upstream_error_extracts_message_and_type():
    """BUG-7 freeze: {"error":{"message","type"}} -> message/type extracted,
    code mirrors type."""
    out = _upstream_error(500, '{"error":{"message":"m","type":"rate_limit"}}')
    assert out == {"message": "m", "type": "rate_limit", "code": "rate_limit"}


def test_upstream_error_double_envelope_extracts_inner():
    """BUG-7 freeze: {"type":"error","error":{...}} — j.get("error") grabs
    the INNER envelope, so the inner message/type win over the outer type."""
    out = _upstream_error(
        429, '{"type":"error","error":{"message":"inner m","type":"inner_t"}}'
    )
    assert out["message"] == "inner m"
    assert out["type"] == "inner_t"
    assert out["code"] == "inner_t"


def test_upstream_error_plain_text_truncated_to_500():
    """BUG-7 freeze: non-JSON text -> message = text[:500], type
    upstream_error, no code key."""
    text = "x" * 900
    out = _upstream_error(502, text)
    assert out == {"message": "x" * 500, "type": "upstream_error"}


def test_upstream_error_empty_text_falls_back_to_status():
    """BUG-7 freeze: empty body -> message is the status fallback."""
    assert _upstream_error(503, "") == {"message": "upstream 503", "type": "upstream_error"}


@pytest.mark.parametrize("text", ['{"error": null}', "{}"])
def test_upstream_error_null_or_missing_error_key_falls_back_to_raw_json(text):
    """BUG-7 probe: j.get("error") or j — a null/missing error key makes the
    whole parsed json the fallback dict, so message becomes the RAW json
    text (not an empty string) and type stays upstream_error."""
    out = _upstream_error(500, text)
    assert out["message"] == text
    assert out["type"] == "upstream_error"


def test_upstream_error_empty_message_falls_back_to_raw_json():
    """BUG-7 probe: an error dict with an empty message also falls back to
    text[:500] (`err.get("message") or text[:500]`), never to ""."""
    out = _upstream_error(400, '{"error":{"message":"","type":"t"}}')
    assert out["message"] == '{"error":{"message":"","type":"t"}}'
    assert out["type"] == "t"


# ---- CURRENT BEHAVIOR (BUG) -----------------------------------------------
# gateway.py `_upstream_error` catches only json.JSONDecodeError around
# json.loads(text). When the body is valid JSON but NOT an object (a bare
# scalar or array — plausible from a proxy/gateway that answers "500"-style
# or with a JSON array), `j.get(...)` raises AttributeError and the error
# escapes into FastAPI as a 500. This test FREEZES the buggy behavior.
# -----------------------------------------------------------------------------


def test_upstream_error_non_dict_json_falls_back_to_text():
    """BUG-B freeze (fixed): valid non-object JSON body (scalar/array) hits
    the plain-text fallback instead of crashing on .get()."""
    for text in ("123", "[1,2]", '"str"', "true", "null"):
        out = _upstream_error(500, text)
        assert out["message"] == text
        assert out["type"] == "upstream_error"


def test_upstream_error_empty_type_defaults():
    """BUG-C freeze (fixed): {"error":{"type":""}} — falsy type now falls
    back to "upstream_error" (the invariant is a truthy type)."""
    out = _upstream_error(500, '{"error":{"message":"m","type":""}}')
    assert out == {"message": "m", "type": "upstream_error", "code": ""}


# ---- fuzz invariants -------------------------------------------------------


def _parses_to_non_dict(text: str) -> bool:
    try:
        j = json.loads(text)
    except Exception:
        return False
    return not isinstance(j, dict)


# safe input classes given the two bugs above: plain text that is not a JSON
# scalar/array, and object envelopes whose type/message strings are
# non-empty. (message may be "" — it falls back to the raw text.)
safe_text = st.text().filter(lambda t: not _parses_to_non_dict(t))
safe_envelope = st.builds(
    json.dumps,
    st.fixed_dictionaries(
        {
            "error": st.fixed_dictionaries(
                {
                    "message": st.text(),
                    "type": st.text(min_size=1),
                }
            )
        }
    ),
)


@settings(deadline=None, max_examples=150)
@given(st.one_of(safe_text, safe_envelope, st.sampled_from(['{"error": null}', "{}", ""])))
def test_upstream_error_fuzz_never_raises_and_keeps_invariants(text):
    """BUG-7 invariant (hypothesis): over safe input classes _upstream_error
    never raises and always returns a dict with a truthy message and a truthy
    type."""
    out = _upstream_error(500, text)
    assert isinstance(out, dict)
    assert out["message"], text
    assert out["type"], text
    assert isinstance(out["message"], str)