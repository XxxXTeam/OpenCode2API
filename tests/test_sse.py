"""Property tests for InferenceClient.sse_events() — the SSE decoder.

Freezes the decode edge cases fixed during development (round-trip, [DONE]
sentinel semantics, malformed-event skipping, CRLF, multi-line data
reassembly) and probes the implicit rules the decoder relies on but never
documents: the strict `"data: "` prefix match, the blank-line-only event
boundary, and the tail-flush asymmetry.
"""

from __future__ import annotations

import asyncio
import json

import httpx
from hypothesis import given, settings
from hypothesis import strategies as st

from conftest import done_chunk, ok_sse_response, sse_body, text_chunk
from opencode2api.provider import InferenceClient

# --------------------------------------------------------------------- helpers


def sse_response(body: str) -> httpx.Response:
    """Raw SSE httpx.Response from a wire body string (no sse_body wrapper)."""
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=body.encode(),
        request=httpx.Request("POST", "https://up.test/chat/completions"),
    )


async def decode(body: str) -> list:
    """Run sse_events over a raw wire body and collect every yielded event."""
    return [chunk async for chunk in InferenceClient.sse_events(sse_response(body))]


def decode_sync(body: str) -> list:
    return asyncio.run(decode(body))


DONE = "data: [DONE]\n\n"

# NEL / LS / PS are unicode line boundaries that httpx's line iterator
# splits on, yet json.dumps(ensure_ascii=False) leaves them UNescaped —
# they cut an event mid-line and it is dropped. Excluded from the fuzz
# alphabet here and frozen as a current-behavior test below.
# Lone surrogates (category Cs) are excluded too: the upstream wire is
# always valid UTF-8, so a raw surrogate can never arrive in a real
# stream — it only broke the test fixture's .encode().
_wire_text = st.text(
    alphabet=st.characters(
        blacklist_categories=("Cs",), blacklist_characters="\x85\u2028\u2029"
    ),
    min_size=0,
    max_size=12,
)

_json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | _wire_text,
    lambda children: st.lists(children) | st.dictionaries(_wire_text, children),
    max_leaves=6,
)


def _parses_json(s: str) -> bool:
    try:
        json.loads(s)
    except json.JSONDecodeError:
        return False
    return True


# A "wire chunk" for sse_body(): either a JSON value that gets json.dumps'd,
# or a raw string that is emitted verbatim as the data payload (so it must
# already be valid JSON and must not collide with the [DONE] sentinel — a
# bare "" string chunk would serialize as `data: ` and be dropped as
# malformed, which sse_body cannot know about).
_wire_chunk = st.one_of(
    _json_values.filter(lambda v: not isinstance(v, str)),
    _wire_text.filter(lambda s: s.strip() != "[DONE]" and _parses_json(s)),
)


# ------------------------------------------------------------ round-trip fuzz


@given(st.lists(_wire_chunk, max_size=6))
@settings(deadline=None)
def test_sse_roundtrip_random_chunks(chunks: list) -> None:
    """Round-trip property (bug #1): any list of wire chunks serialized by
    sse_body() decodes back in order, JSON equal. Non-string chunks are
    dumped and re-parsed unchanged; raw string chunks are emitted verbatim,
    so they decode to their parsed JSON value (the string 'null' round-trips
    as None). Filtered: top-level strings that are the "[DONE]" sentinel
    (indistinguishable on the wire) and strings that are not valid JSON."""
    resp = ok_sse_response(chunks)
    expected = [json.loads(c) if isinstance(c, str) else c for c in chunks]

    async def run():
        return [c async for c in InferenceClient.sse_events(resp)]

    assert asyncio.run(run()) == expected


# ------------------------------------------------------------- [DONE] semantics


def test_done_terminates_stream_and_events_after_done_are_ignored() -> None:
    """[DONE] rule: the sentinel ends the stream; data lines after it are
    never looked at (the generator `return`s, it does not just skip)."""
    body = 'data: {"a": 1}\n\n' + DONE + 'data: {"b": 2}\n\n' + DONE
    assert decode_sync(body) == [{"a": 1}]


def test_stream_without_done_marker_still_yields_every_event() -> None:
    """No-[DONE] rule: a stream that just ends (all events blank-line
    terminated, no sentinel) still yields every buffered event."""
    body = 'data: {"a": 1}\n\ndata: {"b": 2}\n\n'
    assert decode_sync(body) == [{"a": 1}, {"b": 2}]


def test_stream_without_trailing_blank_line_flushes_buffered_tail() -> None:
    """Missing-trailing-newline rule: the final event with no blank-line
    terminator is recovered by the post-loop tail flush."""
    body = 'data: {"a": 1}\n\ndata: {"b": 2}'  # no trailing \n at all
    assert decode_sync(body) == [{"a": 1}, {"b": 2}]


def test_done_recognized_with_extra_whitespace_after_colon() -> None:
    """raw.strip() rule: the sentinel check strips whitespace, so
    `data:   [DONE]` (extra spaces) and CRLF-terminated `[DONE]` both end
    the stream even though only the first space is part of the prefix."""
    body = 'data: {"a": 1}\n\ndata:   [DONE]\n\ndata: {"b": 2}\n\n'
    assert decode_sync(body) == [{"a": 1}]
    crlf = 'data: {"a": 1}\r\n\r\ndata: [DONE]\r\n\r\ndata: {"b": 2}\r\n\r\n'
    assert decode_sync(crlf) == [{"a": 1}]


def test_done_sentinel_is_case_sensitive_lowercase_done_is_skipped() -> None:
    """[DONE] case rule: `[done]` fails the `raw.strip() == "[DONE]"` check,
    falls through to json.loads, fails there, and is skipped silently — the
    stream CONTINUES past it (probe of the strip()/case rule)."""
    body = 'data: {"a": 1}\n\ndata: [done]\n\ndata: {"b": 2}\n\ndata: [DONE]\n\n'
    assert decode_sync(body) == [{"a": 1}, {"b": 2}]


# ------------------------------------------------------------ malformed events


def test_malformed_json_event_skipped_stream_continues() -> None:
    """Malformed-event rule: a data event that is not valid JSON is skipped
    silently (except JSONDecodeError -> continue) and decoding resumes with
    the next event."""
    body = 'data: {"a": 1}\n\ndata: {not json at all\n\ndata: {"b": 2}\n\ndata: [DONE]\n\n'
    assert decode_sync(body) == [{"a": 1}, {"b": 2}]


def test_garbage_bracket_event_midstream_skipped() -> None:
    """`[garbage]` rule: bracketed but non-`[DONE]` data is not the sentinel;
    it goes to json.loads and is dropped as malformed."""
    body = 'data: [garbage]\n\ndata: {"a": 1}\n\ndata: [DONE]\n\n'
    assert decode_sync(body) == [{"a": 1}]


def test_empty_data_lines_skipped() -> None:
    """Empty-data rule: a bare `data: ` line buffers ""; at the blank line the
    reassembled raw is "" — not the sentinel, json.loads("") fails, skipped."""
    body = 'data: \n\ndata: {"a": 1}\n\ndata: \n\ndata: [DONE]\n\n'
    assert decode_sync(body) == [{"a": 1}]


# ---------------------------------------------------------------- wire-shape rules


def test_crlf_line_endings_survive() -> None:
    """rstrip('\\r') rule: a CRLF wire stream decodes identically to LF —
    the trailing-\\r strip keeps line matching and payloads intact."""
    body = 'data: {"a": 1}\r\n\r\ndata: {"b": 2}\r\n\r\ndata: [DONE]\r\n\r\n'
    assert decode_sync(body) == [{"a": 1}, {"b": 2}]


def test_multiline_data_event_reassembled_with_joined_newlines() -> None:
    """Multi-line rule: an event split across several `data:` lines is
    reassembled with "\\n".join(buf) before json.loads (the buffer only
    flushes on a blank line)."""
    body = 'data: {\ndata:   "a": "x y"\ndata: }\n\n' + DONE
    assert decode_sync(body) == [{"a": "x y"}]


def test_multiline_event_at_tail_without_blank_line_is_reassembled() -> None:
    """B2 freeze (fixed): the tail flush joins buf lines the same way the
    blank-line path does, so a multi-line event at the end of a stream
    without a trailing blank line reassembles and parses."""
    body = 'data: {\ndata:   "a": 1\ndata: }'  # no trailing blank line
    assert decode_sync(body) == [{"a": 1}]
    body2 = 'data: {\ndata:   "a": 1\ndata: }\ndata: [DONE]'
    assert decode_sync(body2) == [{"a": 1}]


def test_data_colon_without_space_decodes() -> None:
    """B1 freeze (fixed): SSE-spec-legal `data:` with NO space after the
    colon decodes (one optional leading space stripped, per spec)."""
    body = 'data:{"a": 1}\n\ndata: [DONE]\n\n'
    assert decode_sync(body) == [{"a": 1}]
    # mixed: space-prefixed and bare-colon frames both decode
    body2 = 'data: {"a": 1}\n\ndata:{"b": 2}\n\ndata: [DONE]\n\n'
    assert decode_sync(body2) == [{"a": 1}, {"b": 2}]


def test_event_id_and_comment_lines_ignored() -> None:
    """Noise-line rule: `event:`, `id:` and `:` comment lines match neither
    the data prefix nor the empty line, so they are ignored entirely;
    interleaved noise does not disturb event boundaries."""
    body = (
        "event: message\n"
        "id: 1\n"
        ": keep-alive comment\n"
        'data: {"a": 1}\n'
        "\n"
        "event: message\n"
        'data: {"b": 2}\n'
        "\n" + DONE
    )
    assert decode_sync(body) == [{"a": 1}, {"b": 2}]


def test_unicode_line_boundaries_nel_ls_ps_split_the_wire() -> None:
    """CURRENT-BEHAVIOR PROBE (unicode line boundaries): json.dumps with
    ensure_ascii=False leaves NEL (\\x85), LS (\\u2028) and PS (\\u2029) as raw
    characters, and httpx's line iterator treats them as line separators —
    the event is cut into a `data:` line plus an unprefixed continuation
    line, the continuation is ignored, the truncated fragment fails
    json.loads, and the whole event vanishes. The gateway's _sse() emitter
    has the same ensure_ascii=False, so translated chunks carrying these
    characters are corrupted on the wire too."""
    for ch in ("\x85", "\u2028", "\u2029"):
        resp = ok_sse_response([{"a": f"x{ch}y"}])

        async def run_decode(resp=resp):
            return [c async for c in InferenceClient.sse_events(resp)]

        assert asyncio.run(run_decode()) == [], ch
    # ensure_ascii=True escaping survives (probe of the workaround)
    resp = httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=b'data: {"a": "x\\u2028y"}\n\ndata: [DONE]\n\n',
        request=httpx.Request("POST", "https://up.test/x"),
    )

    async def run():
        return [c async for c in InferenceClient.sse_events(resp)]

    assert asyncio.run(run()) == [{"a": "x\u2028y"}]


# --------------------------------------------------------- via ok_sse_response


def test_sse_body_helper_output_decodes_through_gateway_response() -> None:
    """Wire-parity rule: the exact bytes sse_body() emits (used by every
    fixture) decode through a real httpx SSE response back to the input
    chunks, sentinel and all."""
    chunks = [
        text_chunk("he"),
        text_chunk("llo"),
        done_chunk({"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}),
    ]
    resp = ok_sse_response(chunks)

    async def run():
        return [c async for c in InferenceClient.sse_events(resp)]

    assert asyncio.run(run()) == chunks


def test_sse_body_multiline_string_chunk_roundtrips() -> None:
    """Multi-line serialization rule: sse_body() splits a raw string chunk
    containing embedded newlines into one `data:` line per physical line;
    the decoder's "\\n".join restores it, and json.loads parses it back.
    (Dict chunks never hit this path because json.dumps escapes newlines.)"""
    payload = json.dumps({"choices": [{"delta": {"content": "line1\nline2"}}]})
    body = sse_body([payload])
    assert "\n" in body.split(DONE)[0]  # genuinely multi-line wire form
    assert decode_sync(body) == [{"choices": [{"delta": {"content": "line1\nline2"}}]}]

def test_sse_emitter_escapes_line_boundary_chars() -> None:
    """B3 freeze (fixed): the gateway's own emitter _sse() escapes the three
    unicode chars that line splitters also treat as separators (NEL U+0085,
    LINE SEPARATOR U+2028, PARAGRAPH SEPARATOR U+2029), so a translated
    chunk containing them never splits mid-event on the wire. The decoder
    direction (upstream emitting them raw) remains a documented edge: httpx
    splits before we see the frame."""
    from opencode2api.gateway import _sse

    for ch in ("\u2028", "\u2029", "\x85"):
        frame = _sse({"a": f"x{ch}y"})
        assert ch not in frame  # no raw line-boundary char survives
        assert "\\u" in frame  # escaped form present
        payload = frame.removeprefix("data: ").removesuffix("\n\n")
        assert json.loads(payload) == {"a": f"x{ch}y"}  # parses back exactly
