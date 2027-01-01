"""Shared fixtures for the opencode2api property tests.

Everything here is offline: an httpx MockTransport stands in for the
opencode.ai inference endpoint, and credential db fixtures build a real
SQLite file with the same schema as ~/.local/share/opencode/opencode.db.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from typing import Any

import httpx
import pytest

from opencode2api.credentials import Credential
from opencode2api.gateway import Gateway
from opencode2api.provider import InferenceClient

# ---------------------------------------------------------------- credential


def make_credential(**overrides: Any) -> Credential:
    defaults: dict[str, Any] = dict(
        access_token="st_test-access",
        org_id="org_test",
        project_id="prj_test",
        email="t@example.com",
        expires=None,
        refresh_token="rt_test-refresh",
        server="https://console.test",
        record_id=None,
        db_path=None,
    )
    defaults.update(overrides)
    return Credential(**defaults)


def cred_with_transport(transport, **overrides: Any) -> Credential:
    """Credential whose oauth refresh() goes through the given transport."""
    cred = make_credential(**overrides)
    cred._transport = transport
    return cred


# ----------------------------------------------------------------- opencode.db

CREDENTIAL_SCHEMA = """
CREATE TABLE `credential` (
          `id` text PRIMARY KEY,
          `integration_id` text,
          `label` text NOT NULL,
          `value` text NOT NULL,
          `connector_id` text,
          `method_id` text,
          `active` integer,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL
        )
"""

PROJECT_SCHEMA = "CREATE TABLE `project` (`id` text PRIMARY KEY)"


def write_db(
    path,
    *,
    access: str = "st_db",
    refresh: str = "rt_db",
    expires: int | None = None,
    org_id: str = "org_db",
    server: str = "https://console.test",
    active: int = 1,
    integration_id: str = "opencode",
    record_id: str = "cred_row1",
    project_id: str | None = "prj_db",
) -> None:
    value = json.dumps(
        {
            "type": "oauth",
            "methodID": "device",
            "refresh": refresh,
            "access": access,
            "expires": expires,
            "metadata": {"server": server, "orgID": org_id, "email": "db@example.com"},
        }
    )
    con = sqlite3.connect(path)
    try:
        con.execute(CREDENTIAL_SCHEMA)
        con.execute(PROJECT_SCHEMA)
        if project_id:
            con.execute("INSERT INTO project (id) VALUES (?)", (project_id,))
        con.execute(
            "INSERT INTO credential (id, integration_id, label, value, active, "
            "time_created, time_updated) VALUES (?,?,?,?,?,?,?)",
            (record_id, integration_id, "opencode", value, active, 1, 1),
        )
        con.commit()
    finally:
        con.close()


# ---------------------------------------------------------------- SSE helpers


def sse_body(chunks: Sequence[str | dict[str, Any]]) -> str:
    """Serialize chunks the way OpenAI does: `data: <json>` events + [DONE]."""
    out: list[str] = []
    for c in chunks:
        raw = c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)
        for line in raw.split("\n"):
            out.append(f"data: {line}")
        out.append("")
    out.append("data: [DONE]")
    out.append("")
    return "\n".join(out)


def text_chunk(content: str | None = None, **extra: Any) -> dict[str, Any]:
    delta: dict[str, Any] = {"role": "assistant"}
    if content is not None:
        delta["content"] = content
    delta.update(extra)
    return {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}


def done_chunk(usage: dict | None = None) -> dict:
    return {
        "id": "c1",
        "object": "chat.completion.chunk",
        "choices": [],
        "usage": usage or {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
    }


def ok_sse_response(chunks: Sequence[str | dict[str, Any]], status: int = 200) -> httpx.Response:
    body = sse_body(chunks).encode()
    return httpx.Response(status, headers={"content-type": "text/event-stream"}, content=body, request=httpx.Request("POST", "https://up.test/chat/completions"))


def error_response(status: int, payload: str | dict) -> httpx.Response:
    body = payload if isinstance(payload, str) else json.dumps(payload)
    return httpx.Response(
        status, content=body.encode(), request=httpx.Request("POST", "https://up.test/chat/completions")
    )


# --------------------------------------------------------------- client makers


def make_client(handler, **kw: Any) -> InferenceClient:
    """InferenceClient whose upstream is an httpx MockTransport(handler)."""
    cred = kw.pop("credential", None) or make_credential()
    kw.setdefault("transport", httpx.MockTransport(handler))
    return InferenceClient(cred, **kw)


def make_gateway(handler, **kw: Any) -> Gateway:
    client_kw = {k: kw.pop(k) for k in ("credential", "full_tools") if k in kw}
    client = make_client(handler, **client_kw)
    return Gateway(client, directory=kw.pop("directory", "."))


class EchoHandler:
    """Default upstream stand-in: capture requests and answer with 'ok'."""

    def __init__(self) -> None:
        self.state: dict[str, Any] = {"requests": []}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        import gzip as _gzip

        raw = request.read()
        if request.headers.get("content-encoding") == "gzip":
            raw = _gzip.decompress(raw)
        self.state["requests"].append(
            {"headers": dict(request.headers), "body": json.loads(raw), "url": str(request.url)}
        )
        return ok_sse_response([text_chunk("ok"), done_chunk()])


@pytest.fixture
def echo_handler() -> EchoHandler:
    return EchoHandler()