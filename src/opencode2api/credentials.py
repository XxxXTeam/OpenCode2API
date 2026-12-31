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
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DB = Path.home() / ".local" / "share" / "opencode" / "opencode.db"
ENV_PREFIX = "OPENCODE2API_"


@dataclass
class Credential:
    access_token: str
    org_id: str
    project_id: str | None = None
    email: str | None = None
    expires: int | None = None  # unix ms

    @property
    def expired(self) -> bool:
        return self.expires is not None and self.expires < _now_ms() + 60_000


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
                "SELECT value FROM credential "
                "WHERE integration_id='opencode' AND active=1 "
                "ORDER BY time_updated DESC LIMIT 1"
            ).fetchone()
            proj = con.execute("SELECT id FROM project ORDER BY rowid LIMIT 1").fetchone()
        finally:
            con.close()
    if not row:
        return None
    v = json.loads(row[0])
    meta = v.get("metadata") or {}
    return Credential(
        access_token=v["access"],
        org_id=meta.get("orgID", ""),
        project_id=proj[0] if proj else None,
        email=meta.get("email"),
        expires=v.get("expires"),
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