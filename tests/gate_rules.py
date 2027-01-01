"""Local re-encoding of the opencode.ai free-model gate rules.

These predicates are the *server-side* rules, reconstructed from the ~40
controlled curl bisection experiments recorded in
docs/provider-protocol.md §3-§4, plus the session-id timestamp window from
identifier.ts (§3). A request the gateway mints must satisfy every rule
here — that is the machine-checkable form of "same as official".

They cannot consult the real server, so this file is a proof-of-conformance
against our best reconstruction, not against the live gate itself.
"""

from __future__ import annotations

import re
import time
from typing import Any

# §4.2 — User-Agent must look like opencode/<channel>/<version>/<name>
UA_RE = re.compile(r"^opencode/[^/\s]+/[^/\s]+/[^/\s]+$")

# §3 — ses_ id: 12 hex chars (descending counter value) + 14 base62 chars
SES_RE = re.compile(r"^ses_[0-9a-f]{12}[0-9A-Za-z]{14}$")

_B62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"

# §4.3 — session headers: at least one of these three must carry a valid id
SESSION_HEADERS = ("x-opencode-session", "x-session-affinity", "x-session-id")


def decode_session_ms(session_id: str) -> int | None:
    """Inverse of the identifier.ts mint used for sessions (descending).

    value = (~current) & 0xFFFFFFFFFFFF  with current = ms*0x1000 + counter
    so current = (~value) & 0xFFFFFFFFFFFF  and the recovered millisecond
    is ms mod 2**36 (the 48-bit mask eats the top 12 bits of ms*4096).
    """
    if not SES_RE.match(session_id):
        return None
    value = int(session_id[4:16], 16)
    current = (~value) & 0xFFFFFFFFFFFF
    return current // 0x1000


_MS36 = 1 << 36


def _in_window(decoded_ms: int, now_ms: int, back_ms: int, forward_ms: int) -> bool:
    """Window check modulo 2**36 (the decode loses ms mod 2**36)."""
    return (now_ms - decoded_ms) % _MS36 <= back_ms or (
        (decoded_ms - now_ms) % _MS36 <= forward_ms
    )


def check_request(headers: dict[str, str], body: dict[str, Any]) -> dict[str, str | bool]:
    """Evaluate all six gate rules against a minted request.

    headers/body keys are lowercased. Returns {rule_id: passed}.
    """
    h = {k.lower(): v for k, v in headers.items()}
    ok: dict[str, str | bool] = {}

    # 1. Bearer token + org id (public mode: Bearer public, no org id)
    auth = h.get("authorization", "")
    ok["R1_auth_org"] = auth.startswith("Bearer ") and (
        bool(h.get("x-opencode-org-id")) or auth == "Bearer public"
    )

    # 2. UA shape
    ok["R2_ua"] = bool(UA_RE.match(h.get("user-agent", "")))

    # 3. at least one session header, with an id that passes the timestamp check
    sids = [h[k] for k in SESSION_HEADERS if k in h]
    ts_ok = False
    if sids:
        now_ms = int(time.time() * 1000)
        # the server range-checks the decoded ms (mod 2**36) against now;
        # minted ids decode to ~now. wide lower bound for churn, small
        # future skew allowance for the 0xfff rollover faking forward time.
        ts_ok = all(
            (ts := decode_session_ms(s)) is not None
            and _in_window(ts, now_ms, back_ms=3_600_000, forward_ms=5_000)
            for s in sids
        )
    ok["R3_session"] = bool(sids) and ts_ok

    # 4. stream: true
    ok["R4_stream"] = body.get("stream") is True

    # 5. tools contain a tool named "read" (by name only, schema irrelevant)
    ok["R5_read_tool"] = any(
        (t.get("function") or {}).get("name") == "read" for t in body.get("tools") or []
    )

    # 6. a system message carrying an <env> block with a Working directory line
    env_ok = False
    for m in body.get("messages") or []:
        if m.get("role") == "system" and "<env>" in str(m.get("content", "")):
            if "Working directory:" in str(m.get("content", "")):
                env_ok = True
                break
    ok["R6_env_block"] = env_ok

    return ok


def violations(headers: dict[str, str], body: dict[str, Any]) -> list[str]:
    return [name for name, passed in check_request(headers, body).items() if not passed]