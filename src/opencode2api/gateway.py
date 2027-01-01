"""OpenAI-compatible gateway in front of the opencode inference API.

  GET  /v1/models
  POST /v1/chat/completions   (stream + non-stream)
  GET  /healthz

Message translation:
  - OpenAI request messages go through mostly as-is (the upstream protocol
    is OpenAI's); any client-provided system message is folded into the
    official system prompt so the harness structure stays intact.
  - Upstream chunks are re-emitted with gateway ids; delta.content,
    delta.reasoning_content and delta.tool_calls pass through; usage is
    forwarded on the final chunk.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

import httpx

from .credentials import load_credential
from .provider import InferenceClient, new_session_id
from .system_prompt import PromptContext, build_system_prompt

log = logging.getLogger("opencode2api")


def normalize_model(spec: str) -> str:
    """Accept both "model-id" and "providerID/model-id" (upstream only has
    one provider: opencode)."""
    if spec.startswith("opencode/"):
        return spec[len("opencode/"):]
    return spec


def _msg_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"
        )
    return str(content)


def split_system(messages: list[dict]) -> tuple[str, list[dict]]:
    """Pull client system messages out; return (extra_system_text, rest)."""
    sys_parts: list[str] = []
    rest: list[dict] = []
    for m in messages:
        if m.get("role") == "system":
            t = _msg_text(m.get("content"))
            if t:
                sys_parts.append(t)
        else:
            rest.append(m)
    return "\n\n".join(sys_parts), rest


class Gateway:
    def __init__(
        self,
        client: InferenceClient,
        *,
        model_name_lookup: dict[str, str] | None = None,
        directory: str = ".",
    ) -> None:
        self.client = client
        self.model_names = model_name_lookup or {}
        self.directory = directory
        # conversation fingerprint -> opencode session id (sticky affinity)
        self._sessions: dict[str, str] = {}

    def session_for(self, messages: list[dict]) -> str:
        """Stable ses_ id per conversation (hash of first user message)."""
        first = next(
            (m for m in messages if m.get("role") == "user"),
            messages[0] if messages else {"role": "user", "content": ""},
        )
        key = hashlib.sha1(_msg_text(first.get("content")).encode()).hexdigest()[:16]
        sid = self._sessions.get(key)
        if sid is None:
            sid = self._sessions[key] = new_session_id()
        return sid

    def _model_info(self, model_id: str) -> str:
        return self.model_names.get(model_id, model_id)

    async def build_messages(self, request_messages: list[dict], model_id: str) -> list[dict]:
        extra_sys, rest = split_system(request_messages)
        # resolve a display name if we have the catalog cached
        name = self._model_info(model_id)
        sys_prompt = build_system_prompt(
            PromptContext(
                model_name=name,
                provider_id="opencode",
                model_id=model_id,
                directory=self.directory,
            )
        )
        if extra_sys:
            sys_prompt += "\n\n" + extra_sys
        return [{"role": "system", "content": sys_prompt}, *rest]

    def app(self) -> FastAPI:
        api = FastAPI(title="opencode2api")
        client = self.client

        @api.get("/healthz")
        async def healthz() -> dict:
            return {"ok": True}

        @api.get("/v1/models")
        async def models():
            try:
                data = await client.models()
            except Exception as exc:
                log.warning("models fetch failed: %s", exc)
                return JSONResponse({"error": {"message": str(exc)}}, status_code=502)
            now = int(time.time())
            out = []
            for m in data:
                if m.get("type") and m["type"] not in ("chat", "reasoning"):
                    continue
                self.model_names[m["id"]] = m.get("name") or m["id"]
                out.append(
                    {
                        "id": m["id"],
                        "object": "model",
                        "created": m.get("created", now),
                        "owned_by": "opencode",
                    }
                )
            return {"object": "list", "data": out}

        @api.post("/v1/chat/completions")
        async def chat(request: Request):
            body: dict[str, Any] = await request.json()
            model_raw = body.get("model") or ""
            messages = body.get("messages") or []
            if not isinstance(model_raw, str) or not isinstance(messages, list):
                return JSONResponse(
                    {
                        "error": {
                            "message": "model must be a string and messages must be a list",
                            "type": "invalid_request_error",
                        }
                    },
                    status_code=400,
                )
            model_id = normalize_model(model_raw)
            stream = bool(body.get("stream"))
            mct = body.get("max_completion_tokens") or body.get("max_tokens")
            extra = {
                k: body[k]
                for k in ("temperature", "top_p", "stop", "presence_penalty", "frequency_penalty")
                if k in body
            }
            if not model_id:
                return JSONResponse(
                    {"error": {"message": "model is required", "type": "invalid_request_error"}},
                    status_code=400,
                )
            if log.isEnabledFor(logging.DEBUG):
                log.debug("request body keys: %s extra=%s", sorted(body.keys()), extra)

            wire_messages = await self.build_messages(messages, model_id)
            session_id = self.session_for(messages)
            chunk_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
            fail_retry_after: float | None = None

            async def open_upstream():
                """Open the upstream stream with credential refresh + retry.

                - 401/403: the desktop app may have refreshed the OAuth
                  token in the db -> re-read and retry once.
                - retryable upstream errors (free-pool churn, rate limits):
                  up to 2 retries with backoff and a fresh session id.

                Returns (response, None) on success or (None, status, text).
                """
                nonlocal session_id, fail_retry_after
                for attempt in range(3):
                    if client.credential.expired and client.credential.refresh_token:
                        log.info("credential expired, refreshing via oauth")
                        if await client.credential.refresh():
                            log.info("credential refreshed (access %s...)", client.credential.access_token[:12])
                    resp = await client.chat(
                        model=model_id,
                        messages=wire_messages,
                        session_id=session_id,
                        max_completion_tokens=mct,
                        extra=extra or None,
                    )
                    if resp.status_code in (401, 403) and attempt == 0:
                        await resp.aclose()
                        fresh = load_credential()
                        if fresh and fresh.access_token != client.credential.access_token:
                            log.info("credential refreshed from db")
                            client.credential = fresh
                            continue
                        if client.credential.refresh_token and await client.credential.refresh():
                            log.info("credential refreshed via oauth after 401")
                            continue
                    if resp.status_code < 400:
                        return resp, None
                    text = (await resp.aread()).decode(errors="replace")
                    status = resp.status_code
                    retry_after = _retry_after_secs(resp.headers)
                    await resp.aclose()
                    retryable = status in (408, 425, 429, 500, 502, 503, 504) or (
                        status == 400 and "Model is unavailable" in text
                    )
                    log.warning("upstream %s (attempt %d): %s", status, attempt + 1, text[:300])
                    if not retryable or attempt == 2:
                        return None, status, text
                    if retry_after is not None and retry_after > 30:
                        # quota-style backoff (e.g. anonymous per-IP free
                        # pool): retrying in seconds is pointless — surface
                        # it with Retry-After instead
                        log.info("upstream asks for %.0fs backoff; surfacing without retry", retry_after)
                        fail_retry_after = retry_after
                        return None, status, text
                    session_id = new_session_id()
                    await asyncio.sleep(1.0 + attempt)
                raise AssertionError("unreachable")

            if not stream:
                opened = await open_upstream()
                if opened[1] is not None:
                    _, status, text = opened
                    headers = {"Retry-After": str(int(fail_retry_after))} if fail_retry_after else None
                    return JSONResponse(
                        {"error": _upstream_error(status, text)},
                        status_code=status if status < 500 else 502,
                        headers=headers,
                    )
                return await self._non_stream(opened[0], chunk_id, model_id)

            async def gen() -> AsyncIterator[str]:
                opened = await open_upstream()
                if opened[1] is not None:
                    _, status, text = opened
                    err = _upstream_error(status, text)
                    if fail_retry_after:
                        err["retry_after"] = int(fail_retry_after)
                    yield _sse({"error": err})
                    yield "data: [DONE]\n\n"
                    return
                resp = opened[0]
                try:
                    async for chunk in client.sse_events(resp):
                        out = _translate_chunk(chunk, chunk_id, model_id)
                        if out is not None:
                            yield _sse(out)
                    yield "data: [DONE]\n\n"
                finally:
                    await resp.aclose()

            return StreamingResponse(
                gen(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )

        return api

    async def _non_stream(self, resp, chunk_id: str, model_id: str):
        acc_content: list[str] = []
        acc_reasoning: list[str] = []
        tool_calls: dict[int, dict] = {}
        finish: str | None = None
        usage: dict | None = None
        try:
            async for chunk in self.client.sse_events(resp):
                delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
                if delta.get("content"):
                    acc_content.append(delta["content"])
                if delta.get("reasoning_content"):
                    acc_reasoning.append(delta["reasoning_content"])
                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index", 0)
                    slot = tool_calls.setdefault(
                        idx, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
                    )
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] += fn["name"]
                    if fn.get("arguments"):
                        slot["function"]["arguments"] += fn["arguments"]
                ch_finish = (chunk.get("choices") or [{}])[0].get("finish_reason")
                if ch_finish:
                    finish = ch_finish
                if chunk.get("usage"):
                    usage = chunk["usage"]
        finally:
            await resp.aclose()

        message: dict[str, Any] = {"role": "assistant", "content": "".join(acc_content) or None}
        if acc_reasoning:
            message["reasoning_content"] = "".join(acc_reasoning)
        if tool_calls:
            message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
        return JSONResponse(
            {
                "id": chunk_id,
                "object": "chat.completion",
                "created": int(time.time()),
                "model": model_id,
                "choices": [{"index": 0, "message": message, "finish_reason": finish or "stop"}],
                **({"usage": usage} if usage else {}),
            }
        )


def _retry_after_secs(headers: httpx.Headers) -> float | None:
    """Retry-After as seconds, accepting both delta-seconds and HTTP-date."""
    v = headers.get("retry-after")
    if v is None:
        return None
    v = v.strip()
    try:
        return float(v)
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime

        return max(0.0, parsedate_to_datetime(v).timestamp() - time.time())
    except Exception:
        return None


def _upstream_error(status: int, text: str) -> dict:
    try:
        j = json.loads(text)
    except json.JSONDecodeError:
        j = None
    if isinstance(j, dict):
        err = j.get("error") or j
        if isinstance(err, dict):
            return {
                "message": err.get("message") or text[:500],
                "type": err.get("type") or "upstream_error",
                "code": err.get("type"),
            }
    return {"message": text[:500] or f"upstream {status}", "type": "upstream_error"}


def _translate_chunk(chunk: dict, chunk_id: str, model: str) -> dict | None:
    out: dict[str, Any] = {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": chunk.get("created", int(time.time())),
        "model": chunk.get("model") or model,
    }
    choices = chunk.get("choices") or []
    if choices:
        c = choices[0]
        delta = c.get("delta") or {}
        clean: dict[str, Any] = {}
        if delta.get("role"):
            clean["role"] = delta["role"]
        if delta.get("content") is not None:
            clean["content"] = delta["content"]
        if delta.get("reasoning_content"):
            clean["reasoning_content"] = delta["reasoning_content"]
        if delta.get("tool_calls"):
            clean["tool_calls"] = delta["tool_calls"]
        out["choices"] = [{"index": 0, "delta": clean, "finish_reason": c.get("finish_reason")}]
    elif chunk.get("usage"):
        out["choices"] = []
    else:
        return None
    if chunk.get("usage"):
        out["usage"] = chunk["usage"]
    return out


def _sse(obj: dict) -> str:
    raw = json.dumps(obj, ensure_ascii=False)
    # httpx/line splitters also break on these three; escape them so a chunk
    # never splits mid-event on the wire (they are legal JSON string chars).
    raw = raw.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029").replace("\x85", "\\u0085")
    return f"data: {raw}\n\n"