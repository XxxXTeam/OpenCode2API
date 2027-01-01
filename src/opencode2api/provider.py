"""Protocol client for https://opencode.ai/inference/openai/v1.

Reproduces the official opencode client request byte-for-byte in shape
(verified against a mitm capture of opencode 2.7.0):

  POST /chat/completions
    Authorization: Bearer st_...
    Content-Type: application/json
    User-Agent: opencode/latest/2.7.0/cli
    x-opencode-client: cli
    x-opencode-org-id: org_...
    x-opencode-project: <project id>          (optional per gating tests)
    x-opencode-session / x-opencode-session-id /
    x-session-affinity / x-session-id: ses_...
    traceparent: 00-<32hex>-<16hex>-01
    b3: <32hex>-<16hex>-1-<16hex>
    body: {model, messages, tools, stream: true,
           stream_options: {include_usage: true},
           max_completion_tokens: 32000}

Gateway-side gating discovered empirically (free models):
  - UA must look like opencode/<channel>/<version>/<name>
  - at least one session header must be present
  - body must have stream: true
  - tools must include a tool named "read"
  - the system message must contain an <env> block
"""

from __future__ import annotations

import gzip
import json
import os
import secrets
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from .assets import TOOLS_JSON
from .credentials import Credential

DEFAULT_BASE_URL = "https://opencode.ai/inference/openai/v1"
DEFAULT_UA = "opencode/latest/2.7.0/cli"
MINIMAL_READ_TOOL = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": "Read a file or directory.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Path"}},
                "required": ["path"],
            },
        },
    }
]


def new_session_id() -> str:
    """Mint an opencode session id, per packages/schema/src/identifier.ts.

    current = ms * 0x1000 + counter   (counter 1..0xfff, resets per ms)
    value   = ~current (descending, 48-bit) — sessions use descending()
    id      = "ses_" + 12 hex chars of value + 14 random base62 chars

    The inference gateway decodes the 12 hex chars back to a millisecond
    timestamp and range-checks it, so a random id gets rejected.
    """
    global _last_time, _counter
    now = int(time.time() * 1000)
    if now < _last_time:
        _last_time = now
        _counter = 0
    elif now > _last_time or _counter == 0:
        _last_time = now
        _counter = 0
    if _counter == 0xFFF:
        _last_time += 1
        _counter = 0
    _counter += 1
    current = _last_time * 0x1000 + _counter
    value = (~current) & 0xFFFFFFFFFFFF
    time_hex = f"{value:012x}"
    rand = "".join(secrets.choice(_B62) for _ in range(14))
    return "ses_" + time_hex + rand


_B62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_last_time = 0
_counter = 0

# protocol-shaped keys a forwarded `extra` dict must not overwrite
_PROTECTED_KEYS = frozenset({"model", "messages", "tools", "stream", "stream_options"})


class InferenceClient:
    def __init__(
        self,
        credential: Credential,
        *,
        base_url: str = DEFAULT_BASE_URL,
        user_agent: str = DEFAULT_UA,
        client_name: str = "cli",
        directory: str = ".",
        full_tools: bool = True,
        timeout: float = 900.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.credential = credential
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent
        self.client_name = client_name
        self.directory = directory
        self.tools: list[dict] = json.loads(TOOLS_JSON) if full_tools else MINIMAL_READ_TOOL
        self.timeout = timeout
        self.transport = transport

    def _headers(self, session_id: str) -> dict[str, str]:
        trace = secrets.token_hex(16)
        span = secrets.token_hex(8)
        h = {
            "Authorization": f"Bearer {self.credential.access_token}",
            "Content-Type": "application/json",
            "User-Agent": self.user_agent,
            "x-opencode-client": self.client_name,
            "x-opencode-session": session_id,
            "x-opencode-session-id": session_id,
            "x-session-affinity": session_id,
            "x-session-id": session_id,
            "traceparent": f"00-{trace}-{span}-01",
            "b3": f"{trace}-{span}-1-{secrets.token_hex(8)}",
        }
        # anonymous public mode carries no org id at all (capture-verified)
        if self.credential.org_id:
            h["x-opencode-org-id"] = self.credential.org_id
        if self.credential.project_id:
            h["x-opencode-project"] = self.credential.project_id
        return h

    async def models(self) -> list[dict]:
        async with httpx.AsyncClient(timeout=30, transport=self.transport) as c:
            r = await c.get(
                f"{self.base_url}/models",
                headers={
                    "Authorization": f"Bearer {self.credential.access_token}",
                    **({"x-opencode-org-id": self.credential.org_id} if self.credential.org_id else {}),
                    "User-Agent": self.user_agent,
                },
            )
            r.raise_for_status()
            return r.json().get("data", [])

    async def chat(
        self,
        *,
        model: str,
        messages: list[dict],
        session_id: str,
        max_completion_tokens: int | None = None,
        extra: dict[str, Any] | None = None,
    ) -> httpx.Response:
        """Open a streaming chat completion. Caller consumes r.aiter_lines()."""
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "tools": self.tools,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if max_completion_tokens:
            body["max_completion_tokens"] = max_completion_tokens
        if extra:
            # never let a forwarded client key clobber the protocol shape
            body.update({k: v for k, v in extra.items() if k not in _PROTECTED_KEYS})
        dump = os.environ.get("OPENCODE2API_DUMP_BODY")
        if dump:
            import pathlib

            pathlib.Path(dump).write_text(json.dumps(body, ensure_ascii=False, indent=1))
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(self.timeout, connect=15.0), transport=self.transport
        )
        req = client.build_request(
            "POST",
            f"{self.base_url}/chat/completions",
            headers=self._headers(session_id),
            content=gzip.compress(json.dumps(body, ensure_ascii=False).encode()),
        )
        req.headers["Content-Encoding"] = "gzip"
        return await client.send(req, stream=True)

    @staticmethod
    async def sse_events(response: httpx.Response) -> AsyncIterator[dict]:
        """Decode an OpenAI SSE stream into parsed chunk dicts."""
        buf: list[str] = []
        async for line in response.aiter_lines():
            line = line.rstrip("\r")
            if line.startswith("data:"):
                # SSE spec: one optional leading space after the colon
                payload = line[5:]
                buf.append(payload[1:] if payload.startswith(" ") else payload)
            elif line == "" and buf:
                raw = "\n".join(buf)
                buf.clear()
                if raw.strip() == "[DONE]":
                    return
                try:
                    yield json.loads(raw)
                except json.JSONDecodeError:
                    continue
        if buf:
            seg: list[str] = []
            for line in buf:
                if line.strip() == "[DONE]":
                    if seg:
                        try:
                            yield json.loads("\n".join(seg))
                        except json.JSONDecodeError:
                            pass
                    return
                seg.append(line)
            if seg:
                try:
                    yield json.loads("\n".join(seg))
                except json.JSONDecodeError:
                    pass