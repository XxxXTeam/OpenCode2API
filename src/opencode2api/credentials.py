"""Credential discovery for the opencode inference gateway.

The official client stores its OAuth credential in the opencode SQLite
database (~/.local/share/opencode/opencode.db, table `credential`). The
gateway reads the active `opencode` integration credential:

  {"type":"oauth","methodID":"device",
   "refresh":"rt_...","access":"st_...",
   "expires":<ms>,"metadata":{"orgID":"org_...","email":"...",...}}

Everything can be overridden via environment variables or explicit config,
so the gateway does not strictly need opencode installed — the db is only a
convenience source for token + org id.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import httpx

DEFAULT_DB = Path.home() / ".local" / "share" / "opencode" / "opencode.db"
ENV_PREFIX = "OPENCODE2API_"

# No-login "public mode": with no credential in the db (and
# OPENCODE_DISABLE_FREE_MODELS unset) the official client sends
# `Authorization: Bearer public` and NO x-opencode-org-id header. The free
# models are served from a per-IP anonymous quota (429 FreeUsageLimitError
# with Retry-After when the IP's quota is spent).
ANONYMOUS_TOKEN = "public"


def anonymous_credential() -> Credential:
    """The public-mode credential (no login required)."""
    return Credential(access_token=ANONYMOUS_TOKEN, org_id="")


@dataclass
class Credential:
    access_token: str
    org_id: str
    project_id: str | None = None
    email: str | None = None
    expires: int | None = None  # unix ms
    refresh_token: str | None = None
    server: str = "https://opencode.ai/console"
    record_id: str | None = None
    db_path: Path | None = None
    _raw_value: dict | None = field(default=None, repr=False, compare=False)
    _transport: httpx.AsyncBaseTransport | None = field(
        default=None, repr=False, compare=False
    )  # test seam

    @property
    def expired(self) -> bool:
        return self.expires is not None and self.expires < _now_ms() + 60_000

    async def refresh(self, transport: httpx.AsyncBaseTransport | None = None) -> bool:
        """OAuth refresh per the device flow (official client does the same):

        POST {server}/auth/device/token
          {grant_type:"refresh_token", refresh_token, client_id:"opencode-cli"}

        On success the new credential is written back to the db row so a
        co-running opencode client stays consistent (the refresh rotates
        the refresh token).
        """
        if not self.refresh_token:
            return False
        if transport is not None:
            self._transport = transport
        url = self.server.rstrip("/") + "/auth/device/token"
        async with httpx.AsyncClient(timeout=30, transport=self._transport) as c:
            r = await c.post(
                url,
                json={
                    "grant_type": "refresh_token",
                    "refresh_token": self.refresh_token,
                    "client_id": "opencode-cli",
                },
            )
        if r.status_code != 200:
            return False
        j = r.json()
        self.access_token = j["access_token"]
        self.refresh_token = j.get("refresh_token") or self.refresh_token
        self.expires = _now_ms() + int(j.get("expires_in", 3600)) * 1000
        self.org_id = j.get("org_id") or self.org_id
        self.save()
        return True

    def save(self) -> None:
        """Write the refreshed credential back to the opencode db."""
        if not (self.record_id and self.db_path and self.db_path.exists()):
            return
        value = dict(self._raw_value or {})
        value.update(
            {
                "type": "oauth",
                "methodID": "device",
                "refresh": self.refresh_token,
                "access": self.access_token,
                "expires": self.expires,
                "metadata": {**(value.get("metadata") or {}), "server": self.server, "orgID": self.org_id},
            }
        )
        con = sqlite3.connect(self.db_path, timeout=5)
        try:
            con.execute(
                "UPDATE credential SET value=?, time_updated=? WHERE id=?",
                (json.dumps(value), _now_ms(), self.record_id),
            )
            con.commit()
        finally:
            con.close()


def _now_ms() -> int:
    import time

    return int(time.time() * 1000)


def _read_db_credential(db_path: Path) -> Credential | None:
    """Read the active opencode credential from a (possibly hot) db.

    db+wal+shm are copied to a temp dir so a live writer doesn't block us.
    """
    if not db_path.exists():
        return None
    with tempfile.TemporaryDirectory() as td:
        tmp_db = Path(td) / "opencode.db"
        shutil.copyfile(db_path, tmp_db)
        for suffix in ("-wal", "-shm"):
            side = db_path.with_name(db_path.name + suffix)
            if side.exists():
                shutil.copyfile(side, Path(td) / (tmp_db.name + suffix))
        try:
            con = sqlite3.connect(tmp_db)
        finally:
            pass
        try:
            row = con.execute(
                "SELECT id, value FROM credential "
                "WHERE integration_id='opencode' AND active=1 "
                "ORDER BY time_updated DESC LIMIT 1"
            ).fetchone()
            proj = con.execute("SELECT id FROM project ORDER BY rowid LIMIT 1").fetchone()
        finally:
            con.close()
    if not row:
        return None
    v = json.loads(row[1])
    meta = v.get("metadata") or {}
    return Credential(
        access_token=v["access"],
        org_id=meta.get("orgID", ""),
        project_id=proj[0] if proj else None,
        email=meta.get("email"),
        expires=v.get("expires"),
        refresh_token=v.get("refresh"),
        server=meta.get("server") or "https://opencode.ai/console",
        record_id=row[0],
        db_path=db_path,
        _raw_value=v,
    )


def load_credential(db_path: Path | None = None) -> Credential | None:
    """env overrides first, then the opencode db."""
    token = os.environ.get(ENV_PREFIX + "ACCESS_TOKEN")
    org = os.environ.get(ENV_PREFIX + "ORG_ID")
    if token and org:
        return Credential(
            access_token=token,
            org_id=org,
            project_id=os.environ.get(ENV_PREFIX + "PROJECT_ID"),
        )
    path = db_path or Path(os.environ.get(ENV_PREFIX + "DB", DEFAULT_DB))
    return _read_db_credential(path)