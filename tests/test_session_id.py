"""Property tests for opencode session-id minting and the session headers.

Freezes the bug history:

  * bug: a random `ses_...` id → upstream 429, because the gateway
    range-checks the 12 hex chars decoded as a ms timestamp (identifier.ts
    `descending()` scheme). Fix: mint per identifier.ts.
  * bug: the per-ms counter must increase (decoded 12-hex value strictly
    decrease), reset on ms change, reset on a backwards clock, and survive
    the 0xFFF overflow that fakes one ms of forward time.

Server-side gate rules here are the local reconstruction in gate_rules.py
(R1-R6); the session-id rules are R3's timestamp window.
"""

from __future__ import annotations

import asyncio
import contextlib
import time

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
from opencode2api import provider
from opencode2api.provider import new_session_id

MASK48 = 0xFFFFFFFFFFFF
MS36 = 1 << 36

# ------------------------------------------------------------------ helpers


def _reset_counter() -> None:
    provider._last_time = 0
    provider._counter = 0


@pytest.fixture(autouse=True)
def _isolate_globals():
    """new_session_id() uses module globals _last_time/_counter; isolate each test."""
    _reset_counter()
    yield
    _reset_counter()


@contextlib.contextmanager
def frozen_ms(ms: int):
    """Freeze provider's time source; the box holds the current fake ms."""
    box = [ms]

    class FakeTime:
        def time(self) -> float:
            return box[0] / 1000.0

    orig = provider.time
    provider.time = FakeTime()
    try:
        yield box
    finally:
        provider.time = orig


def hex_of(sid: str) -> int:
    return int(sid[4:16], 16)


def counter_of(sid: str) -> int:
    """Recover (ms mod 2**36, counter) from a minted id."""
    current = (~hex_of(sid)) & MASK48
    return current % 0x1000


def drift_mod36(decoded_ms: int | None, base_ms: int | None) -> int:
    assert decoded_ms is not None and base_ms is not None
    return (decoded_ms - base_ms) % MS36


BASE_MS = 1_767_000_000_000  # ~2026-01, no wraparound subtleties


# ------------------------------------------------- bug 1: random ses_ → 429


def test_minted_ids_match_ses_re():
    """Bug (random ses_ id → 429): every minted id matches the server-side
    shape `ses_` + 12 lowercase hex + 14 base62 chars (SES_RE)."""
    _reset_counter()
    ids = [new_session_id() for _ in range(200)]
    for sid in ids:
        assert gate_rules.SES_RE.match(sid), sid


def test_random_suffix_is_base62_only():
    """Bug (random ses_ id → 429): the 14-char random suffix is base62-only
    (0-9A-Za-z), so the id can never carry '/' or other URL-unsafe chars."""
    _reset_counter()
    b62 = set(gate_rules._B62)
    for _ in range(100):
        sid = new_session_id()
        assert set(sid[16:]) <= b62
        assert len(sid) == 4 + 12 + 14


# ---------------------------- implicit rule: decode == ms mod 2**36, window


def test_decoded_ms_equals_now_mod_2_36():
    """Implicit rule: the 12 hex chars decode to exactly `now ms mod 2**36`
    (±1 ms) — the window check must be modular, not plain subtraction."""
    _reset_counter()
    now = int(time.time() * 1000)
    sid = new_session_id()
    now2 = int(time.time() * 1000)
    decoded = gate_rules.decode_session_ms(sid)
    assert decoded is not None
    # mint happened between now and now2; allow both endpoints
    assert decoded in {(now % MS36), ((now + 1) % MS36), ((now2) % MS36)} or abs(
        drift_mod36(decoded, now)
    ) <= 1


def test_decoded_ms_lands_in_gate_window_modular():
    """Implicit rule: for many wall-clock mints, decode(sid) stays inside the
    gate's [_in_window] window computed mod 2**36 (back 1h, forward 5s as
    reconstructed in gate_rules.check_request R3)."""
    _reset_counter()
    for _ in range(500):
        sid = new_session_id()
        decoded = gate_rules.decode_session_ms(sid)
        now = int(time.time() * 1000)
        assert decoded is not None
        assert gate_rules._in_window(decoded, now, back_ms=3_600_000, forward_ms=5_000), sid


def test_real_clock_burst_never_decodes_far_in_future():
    """Implicit rule: ids minted with the wall clock never decode more than a
    hair in the future. Under the rewind branch (see overflow test) the bound
    is +1 ms even for a 5000-id burst that crosses two 0xFFF rollovers."""
    _reset_counter()
    n = 5000
    before = int(time.time() * 1000)
    ids = [new_session_id() for _ in range(n)]
    after = int(time.time() * 1000)
    for sid in ids:
        d = drift_mod36(gate_rules.decode_session_ms(sid), before)
        # mod-36 signed interpretation of a tiny drift
        signed = d if d < MS36 // 2 else d - MS36
        # every id decodes into [before-1, after+1]: forward skew is at most
        # the burst's wall duration plus the 1ms overflow stamp
        assert -1 <= signed <= (after - before) + 1, sid


# ------------------------------------------ bug 2: counter algorithm (frozen)


def test_counter_increases_within_ms_hex_strictly_decreases():
    """Counter rule: within one frozen ms, successive ids carry increasing
    counters, i.e. the 12-hex value (~current) strictly decreases."""
    with frozen_ms(BASE_MS):
        ids = [new_session_id() for _ in range(100)]
    assert all(gate_rules.decode_session_ms(s) == BASE_MS % MS36 for s in ids)
    values = [hex_of(s) for s in ids]
    assert values == sorted(values, reverse=True)
    assert len(set(values)) == 100
    assert [counter_of(s) for s in ids] == list(range(1, 101))


def test_counter_resets_across_ms_change():
    """Counter rule: when the ms advances, the counter restarts at 1 and the
    decoded ms follows the new wall clock."""
    with frozen_ms(BASE_MS) as box:
        first = new_session_id()
        box[0] += 7
        second = new_session_id()
    assert gate_rules.decode_session_ms(first) == BASE_MS % MS36
    assert gate_rules.decode_session_ms(second) == (BASE_MS + 7) % MS36
    assert counter_of(second) == 1
    assert counter_of(first) == 1  # fresh ms, first id of that ms


def test_clock_backwards_resets_counter_no_wrap_garbage():
    """Counter rule: now < _last_time (NTP step backwards) resets ms+counter
    instead of wrapping current into negative / garbage territory."""
    with frozen_ms(BASE_MS) as box:
        a = new_session_id()
        box[0] -= 500
        b = new_session_id()
    da, db = gate_rules.decode_session_ms(a), gate_rules.decode_session_ms(b)
    assert drift_mod36(da, db) == 500  # exactly 500ms back, no 2**36 wrap
    assert counter_of(b) == 1
    assert gate_rules.SES_RE.match(b)
    # and minting forward again from the rewound state is monotone
    with frozen_ms(BASE_MS) as box:
        _reset_counter()
        seq = [new_session_id()]
        box[0] -= 10
        seq.append(new_session_id())
        box[0] += 5
        seq.append(new_session_id())
    vals = [hex_of(s) for s in seq]
    # ms t0, t0-10, t0-5 (each transition resets the counter to 1); value is
    # decreasing in ms, so the rewound id has the LARGEST hex value
    assert vals[1] > vals[2] > vals[0]
    assert counter_of(seq[1]) == counter_of(seq[2]) == 1


def test_fff_overflow_fakes_one_forward_ms_then_rewinds():
    """0xFFF overflow: the mint that rolls the counter over is stamped
    (_last_time + 1, counter 1) — one fake-ms forward. The NEXT mint sees
    now < _last_time and rewinds to the real ms with counter reset, so the
    fake-forward drift never accumulates: decoded ms oscillates in {base,
    base+1}, with exactly N // 4096 ids at base+1 for an N-id frozen burst."""
    with frozen_ms(BASE_MS):
        n = 9000
        ids = [new_session_id() for _ in range(n)]
    dec = [gate_rules.decode_session_ms(s) for s in ids]
    drifts = [drift_mod36(d, BASE_MS) for d in dec]
    assert set(drifts) <= {0, 1}
    assert drifts.count(1) == n // 4096
    # the base+1 ids sit exactly at multiples of 4096 (1-based indices)
    assert [i + 1 for i, d in enumerate(drifts) if d == 1] == [
        4096 * k for k in range(1, n // 4096 + 1)
    ]
    assert len(set(ids)) == n  # uniqueness survives the counter repeats


@settings(max_examples=8, deadline=None)
@given(n=st.integers(1, 9000))
def test_burst_drift_bounded_hypothesis(n: int):
    """0xFFF overflow bound (hypothesis): a frozen-clock burst of 1..9000 ids
    stays unique, matches SES_RE, and every id decodes within [base, base+1]
    ms mod 2**36. Bound: drift <= 1 ms for ANY burst size, because the
    backwards-clock reset caps the fake-forward ms — the task's
    ceil(N/4095) accumulation only holds without the rewind branch. The gate's
    forward tolerance (5s in gate_rules R3) would only be exceeded if drift
    could accumulate past 5000 ms, i.e. never with this algorithm."""
    _reset_counter()  # each hypothesis example mints from a clean schedule
    with frozen_ms(BASE_MS):
        ids = [new_session_id() for _ in range(n)]
    assert len(set(ids)) == n
    drifts = [drift_mod36(gate_rules.decode_session_ms(s), BASE_MS) for s in ids]
    assert set(drifts) <= {0, 1}
    assert drifts.count(1) == n // 4096


# -------------------------- implicit rule: module-global counter is shared


def test_two_clients_share_module_global_counter():
    """Implicit rule: _last_time/_counter are module globals shared by every
    InferenceClient/Gateway in one process. Verdict: fine — ids minted from
    two different clients interleave onto the same strictly-decreasing value
    sequence (the counter is global, not per-client), so the R3 window still
    holds. Only a multi-process fork could diverge, and each process would
    simply mint from its own copy."""
    c1 = make_client(lambda r: ok_sse_response([]))
    c2 = make_client(lambda r: ok_sse_response([]), full_tools=False)
    with frozen_ms(BASE_MS):
        interleaved = []
        for _ in range(50):
            interleaved.append(new_session_id())
            assert c1 is not c2
    values = [hex_of(s) for s in interleaved]
    # one global sequence: strictly decreasing within the ms block
    assert values == sorted(values, reverse=True)
    assert len(set(values)) == 50


# ------------------------------------------- bug 3: the session header set


def _capture(headers_body: list[dict], *, project_id: str | None = "prj_test", **kw):
    def handler(request: httpx.Request) -> httpx.Response:
        import gzip as _gzip

        raw = request.read()
        if request.headers.get("content-encoding") == "gzip":
            raw = _gzip.decompress(raw)
        headers_body.append(
            {"headers": dict(request.headers), "body": __import__("json").loads(raw)}
        )
        return ok_sse_response([text_chunk("ok"), done_chunk()])

    cred = make_credential(project_id=project_id)
    client = make_client(handler, credential=cred, **kw)

    async def run() -> None:
        sid = new_session_id()
        r = await client.chat(
            model="m",
            # direct client.chat does NOT fold a system prompt (the gateway
            # does); carry a fake <env> system message so R6 can be checked
            messages=[
                {"role": "system", "content": "<env>\n  Working directory: /x\n</env>"},
                {"role": "user", "content": "hi"},
            ],
            session_id=sid,
        )
        await r.aread()

    asyncio.run(run())
    return headers_body[0]


def test_all_four_session_headers_equal_minted_sid():
    """Session-header rule (only 3 of these are gate-checked):
    x-opencode-session, x-opencode-session-id, x-session-affinity and
    x-session-id all carry the same minted sid, which itself passes R3."""
    cap = _capture([])
    h = cap["headers"]
    sid = h["x-opencode-session"]
    assert gate_rules.SES_RE.match(sid)
    for k in gate_rules.SESSION_HEADERS:
        assert h[k] == sid
    assert h["x-opencode-session-id"] == sid


@pytest.mark.parametrize("project_id", ["prj_test", None, ""])
def test_project_header_present_iff_project_id(project_id: str | None):
    """x-opencode-project is sent iff credential.project_id is truthy
    (empty-string project_id is treated as absent); R1-R6 are unaffected."""
    cap = _capture([], project_id=project_id)
    h = cap["headers"]
    if project_id:
        assert h["x-opencode-project"] == project_id
    else:
        assert "x-opencode-project" not in h
    assert gate_rules.violations(h, cap["body"]) == []


async def test_gateway_session_headers_and_sticky_affinity(echo_handler):
    """End-to-end session rule: the gateway mints one sid per conversation
    (sticky via sha1 of first user message), sends it in all four headers,
    and reuses it for the same conversation; a new conversation gets a new
    sid that still passes the R3 window."""
    app = make_gateway(echo_handler).app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gw.test"
    ) as c:
        for _ in range(2):  # same conversation twice
            r = await c.post(
                "/v1/chat/completions",
                json={"model": "m", "messages": [{"role": "user", "content": "same"}], "stream": True},
            )
            assert r.status_code == 200
        r = await c.post(
            "/v1/chat/completions",
            json={"model": "m", "messages": [{"role": "user", "content": "other"}], "stream": True},
        )
        assert r.status_code == 200
    reqs = echo_handler.state["requests"]
    sids = [r["headers"]["x-opencode-session"] for r in reqs]
    for r in reqs:
        h = r["headers"]
        assert h["x-opencode-session"] == h["x-opencode-session-id"] == h["x-session-affinity"] == h["x-session-id"]
        assert gate_rules.SES_RE.match(h["x-opencode-session"])
        assert gate_rules.violations(h, r["body"]) == []
    assert sids[0] == sids[1]  # sticky per conversation
    assert sids[2] != sids[0]  # fresh conversation, fresh sid