"""Property tests for credential discovery, expiry, refresh and writeback.

Freezes the real-bug history in opencode2api.credentials:

  1. db parsing      — write_db -> load_credential roundtrip, row selection
                       (integration_id='opencode' AND active=1, newest
                       time_updated wins), env override precedence.
  2. expiry margin   — 60s lead time before `expires`.
  3. refresh flow    — device-flow POST {server}/auth/device/token, field
                       updates, keep-old semantics, invalid_grant, and the
                       no-refresh_token short circuit.
  4. writeback       — save() reloads from the db, _raw_value metadata merge
                       preserves unknown keys, no-op guards.
  5. hot-db read     — db+wal+shm copied to temp so a live opencode writer
                       holding a lock doesn't block us.
"""

from __future__ import annotations

import json
import sqlite3
import time

import httpx
import pytest
from hypothesis import given, settings, strategies as st

from conftest import cred_with_transport, make_credential, write_db
from opencode2api.credentials import _now_ms, load_credential


# ------------------------------------------------------------------ helpers


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Isolate from a real OPENCODE2API_* environment."""
    for var in ("ACCESS_TOKEN", "ORG_ID", "PROJECT_ID", "DB"):
        monkeypatch.delenv("OPENCODE2API_" + var, raising=False)


FULL_REFRESH = {
    "access_token": "st_new",
    "refresh_token": "rt_new",
    "expires_in": 7200,
    "org_id": "org_new",
}


def refresh_handler(body: dict | None = None, status: int = 200, state: list | None = None):
    """MockTransport handler for POST {server}/auth/device/token."""

    def handler(request: httpx.Request) -> httpx.Response:
        if state is not None:
            state.append(
                {
                    "url": str(request.url),
                    "json": json.loads(request.content),
                    "headers": dict(request.headers),
                }
            )
        return httpx.Response(status, json=body if body is not None else FULL_REFRESH, request=request)

    return handler


def db_row(db, record_id: str) -> dict:
    con = sqlite3.connect(db)
    try:
        value = con.execute("SELECT value FROM credential WHERE id=?", (record_id,)).fetchone()[0]
    finally:
        con.close()
    return json.loads(value)


def insert_row(db, record_id: str, *, access: str, time_updated: int) -> None:
    value = json.dumps(
        {
            "type": "oauth",
            "methodID": "device",
            "refresh": f"rt_{record_id}",
            "access": access,
            "expires": None,
            "metadata": {"server": "https://console.test", "orgID": f"org_{record_id}", "email": None},
        }
    )
    con = sqlite3.connect(db)
    try:
        con.execute(
            "INSERT INTO credential (id, integration_id, label, value, active, "
            "time_created, time_updated) VALUES (?,?,?,?,?,?,?)",
            (record_id, "opencode", "opencode", value, 1, 1, time_updated),
        )
        con.commit()
    finally:
        con.close()


# ------------------------------------------------------- 1. db parsing


def test_db_roundtrip_all_fields(tmp_path):
    """BUG-1 freeze: write_db -> load_credential must recover every field
    (tokens, expiry, org/server/project, record_id, db_path, _raw_value)."""
    db = tmp_path / "opencode.db"
    write_db(
        db,
        access="st_a",
        refresh="rt_a",
        expires=1234567890123,
        org_id="org_a",
        server="https://srv.test",
        record_id="row_7",
        project_id="prj_a",
    )
    cred = load_credential(db_path=db)
    assert cred is not None
    assert cred is not None
    assert cred.access_token == "st_a"
    assert cred.refresh_token == "rt_a"
    assert cred.expires == 1234567890123
    assert cred.org_id == "org_a"
    assert cred.server == "https://srv.test"
    assert cred.project_id == "prj_a"
    assert cred.record_id == "row_7"
    assert cred.db_path == db
    assert cred.email == "db@example.com"
    assert cred._raw_value["access"] == "st_a"
    assert cred._raw_value["methodID"] == "device"

    # missing db file -> None, not an exception
    assert load_credential(db_path=tmp_path / "nope.db") is None


@pytest.mark.parametrize(
    "integration_id,active",
    [
        ("github-copilot", 1),  # wrong integration_id
        ("opencode", 0),  # deactivated row
    ],
)
def test_db_row_selection_requires_opencode_integration_and_active(tmp_path, integration_id, active):
    """BUG-1 freeze: row filter is integration_id='opencode' AND active=1;
    anything else yields no credential."""
    db = tmp_path / "opencode.db"
    write_db(db, integration_id=integration_id, active=active)
    assert load_credential(db_path=db) is None


@pytest.mark.parametrize("second_ts", [5000, 0])
def test_db_two_rows_newest_time_updated_wins(tmp_path, second_ts):
    """BUG-1 freeze: two active rows -> the one with the greatest
    time_updated is selected, regardless of insertion order."""
    db = tmp_path / "opencode.db"
    write_db(db, access="st_base", record_id="row_base")  # time_updated=1
    insert_row(db, "row_other", access="st_other", time_updated=second_ts)
    cred = load_credential(db_path=db)
    assert cred is not None
    winner = "st_other" if second_ts > 1 else "st_base"
    assert cred is not None and cred.access_token == winner


def test_env_override_beats_db(tmp_path, monkeypatch):
    """BUG-1 freeze: OPENCODE2API_ACCESS_TOKEN + OPENCODE2API_ORG_ID win
    over the db even when the db exists."""
    db = tmp_path / "opencode.db"
    write_db(db, access="st_db", org_id="org_db")
    monkeypatch.setenv("OPENCODE2API_ACCESS_TOKEN", "st_env")
    monkeypatch.setenv("OPENCODE2API_ORG_ID", "org_env")
    monkeypatch.setenv("OPENCODE2API_PROJECT_ID", "prj_env")
    cred = load_credential(db_path=db)
    assert cred is not None
    assert cred.access_token == "st_env"
    assert cred.org_id == "org_env"
    assert cred.project_id == "prj_env"
    # env creds carry no db bookkeeping
    assert cred.refresh_token is None
    assert cred.record_id is None
    assert cred.db_path is None


def test_env_token_without_org_falls_back_to_db(tmp_path, monkeypatch):
    """Implicit rule (probe): the env override needs BOTH token and org;
    a lone OPENCODE2API_ACCESS_TOKEN falls through to the db."""
    db = tmp_path / "opencode.db"
    write_db(db, access="st_db", org_id="org_db")
    monkeypatch.setenv("OPENCODE2API_ACCESS_TOKEN", "st_env")
    cred = load_credential(db_path=db)
    assert cred is not None
    assert cred.access_token == "st_db"
    assert cred.org_id == "org_db"


# ---------------------------------------------------- 2. expiry margin


@pytest.mark.parametrize(
    "delta_s,expected",
    [
        (None, False),  # unknown expiry -> never expired
        (61, False),  # just outside the 60s margin
        (59, True),  # just inside the 60s margin
        (-1, True),  # already past
    ],
)
def test_expired_margin_boundaries(delta_s, expected):
    """BUG-2 freeze: expired is (expires is not None and expires < now+60s);
    None is never expired."""
    expires = None if delta_s is None else int((time.time() + delta_s) * 1000)
    cred = make_credential(expires=expires)
    assert cred.expired is expected


@settings(deadline=None, max_examples=80)
@given(
    st.one_of(
        st.integers(-120_000, 59_000).map(lambda m: (m, True)),
        st.integers(61_000, 300_000).map(lambda m: (m, False)),
    )
)
def test_expired_hypothesis_60s_margin(margin):
    """BUG-2 freeze (hypothesis): expired flips exactly at the 60s lead
    margin; bands keep the assertion immune to clock drift between the
    fixture timestamp and the property evaluation."""
    margin_ms, expected = margin
    cred = make_credential(expires=_now_ms() + margin_ms)
    assert cred.expired is expected


# ------------------------------------------------------ 3. refresh flow


async def test_refresh_success_updates_fields_and_wire_format():
    """BUG-3 freeze: 200 {access_token, refresh_token, expires_in, org_id}
    updates all fields; expires = now + expires_in*1000; the wire request is
    the official device-flow shape."""
    state: list = []
    cred = cred_with_transport(httpx.MockTransport(refresh_handler(state=state)))
    before = _now_ms()
    ok = await cred.refresh()
    after = _now_ms()
    assert ok is True
    assert cred.access_token == "st_new"
    assert cred.refresh_token == "rt_new"
    assert cred.org_id == "org_new"
    assert cred.expires is not None
    assert before + 7_200_000 <= cred.expires <= after + 7_200_000
    assert len(state) == 1
    assert state[0]["url"] == "https://console.test/auth/device/token"
    assert state[0]["json"] == {
        "grant_type": "refresh_token",
        "refresh_token": "rt_test-refresh",
        "client_id": "opencode-cli",
    }


@settings(deadline=None, max_examples=60)
@given(expires_in=st.integers(1, 86_400))
def test_refresh_expires_in_becomes_millis(expires_in):
    """BUG-3 freeze (hypothesis): expires is always set to now +
    expires_in*1000 ms for any grant lifetime."""

    async def go():
        cred = cred_with_transport(
            httpx.MockTransport(
                refresh_handler(
                    body={"access_token": "st_x", "expires_in": expires_in, "org_id": "org_x"}
                )
            )
        )
        t0 = _now_ms()
        assert await cred.refresh() is True
        t1 = _now_ms()
        assert t0 + expires_in * 1000 <= cred.expires <= t1 + expires_in * 1000

    import asyncio

    asyncio.run(go())


async def test_refresh_keeps_old_refresh_token_when_response_omits_it():
    """BUG-3 freeze: j.get("refresh_token") or old -> a response without a
    rotated refresh token keeps the current one."""
    cred = cred_with_transport(
        httpx.MockTransport(
            refresh_handler(
                body={"access_token": "st_new", "expires_in": 3600, "org_id": "org_new"}
            )
        )
    )
    assert await cred.refresh() is True
    assert cred.refresh_token == "rt_test-refresh"


async def test_refresh_keeps_old_org_id_when_response_omits_it():
    """BUG-3 freeze: j.get("org_id") or old -> missing org_id keeps the
    current org."""
    cred = cred_with_transport(
        httpx.MockTransport(
            refresh_handler(
                body={"access_token": "st_new", "refresh_token": "rt_new", "expires_in": 3600}
            )
        )
    )
    assert await cred.refresh() is True
    assert cred.org_id == "org_test"


@pytest.mark.parametrize("status", [400, 401, 500])
async def test_refresh_failure_returns_false_without_mutation(status):
    """BUG-3 freeze: any non-200 (e.g. 400 invalid_grant) -> False with
    every field untouched (no partial update before the status check)."""
    cred = cred_with_transport(
        httpx.MockTransport(refresh_handler(body={"error": "invalid_grant"}, status=status))
    )
    before = (cred.access_token, cred.refresh_token, cred.expires, cred.org_id)
    assert await cred.refresh() is False
    after = (cred.access_token, cred.refresh_token, cred.expires, cred.org_id)
    assert after == before


async def test_refresh_without_refresh_token_makes_no_network_call():
    """BUG-3 freeze: refresh_token None short-circuits to False BEFORE any
    httpx call (handler raises if touched)."""

    def boom(request: httpx.Request) -> httpx.Response:
        raise AssertionError("network call without refresh_token")

    cred = cred_with_transport(httpx.MockTransport(boom), refresh_token=None)
    assert await cred.refresh() is False


# -------------------------------------------------------- 4. writeback


async def test_writeback_reloads_new_credential_from_db(tmp_path):
    """BUG-4 freeze: refresh() with record_id+db_path writes the rotated
    credential back; load_credential re-reads the NEW access/refresh."""
    db = tmp_path / "opencode.db"
    write_db(db, access="st_old", refresh="rt_old")
    cred = load_credential(db_path=db)
    assert cred is not None
    assert cred.record_id and cred.db_path
    cred._transport = httpx.MockTransport(refresh_handler())
    assert await cred.refresh() is True

    reloaded = load_credential(db_path=db)
    assert reloaded is not None
    assert reloaded.access_token == "st_new"
    assert reloaded.refresh_token == "rt_new"
    assert reloaded.record_id == cred.record_id
    # time_updated bumped so the row still wins selection
    con = sqlite3.connect(db)
    try:
        ts = con.execute("SELECT time_updated FROM credential WHERE id=?", (cred.record_id,)).fetchone()[0]
    finally:
        con.close()
    assert ts > 1


async def test_writeback_metadata_merge_preserves_unknown_keys(tmp_path):
    """BUG-4 freeze: save() merges into _raw_value — unknown top-level keys
    and unknown metadata keys (email, injected fields) survive the rewrite
    while access/refresh/expires are rotated."""
    db = tmp_path / "opencode.db"
    write_db(db, access="st_old", refresh="rt_old")
    con = sqlite3.connect(db)
    try:
        value = json.loads(
            con.execute("SELECT value FROM credential WHERE id='cred_row1'").fetchone()[0]
        )
        value["metadata"]["email"] = "custom@example.com"
        value["metadata"]["fancy"] = {"deep": [1, 2, 3]}
        value["top_level_extra"] = "keep-me"
        con.execute(
            "UPDATE credential SET value=? WHERE id='cred_row1'", (json.dumps(value),)
        )
        con.commit()
    finally:
        con.close()

    cred = load_credential(db_path=db)
    assert cred is not None
    cred._transport = httpx.MockTransport(refresh_handler())
    assert await cred.refresh() is True

    raw = db_row(db, "cred_row1")
    assert raw["access"] == "st_new"
    assert raw["refresh"] == "rt_new"
    assert raw["metadata"]["email"] == "custom@example.com"
    assert raw["metadata"]["fancy"] == {"deep": [1, 2, 3]}
    assert raw["top_level_extra"] == "keep-me"
    # save() also stamps server/orgID into metadata
    assert raw["metadata"]["server"] == "https://console.test"
    assert raw["metadata"]["orgID"] == "org_new"


@pytest.mark.parametrize(
    "record_id,db_kind",
    [
        (None, None),  # neither
        ("row_x", None),  # record_id only
        (None, "existing"),  # db_path only
        ("row_x", "missing"),  # db_path that does not exist yet
    ],
)
def test_save_noops_without_record_id_and_existing_db(tmp_path, record_id, db_kind):
    """BUG-4 freeze: save() is a no-op unless BOTH record_id and an
    existing db_path are present — never raises, never creates a file."""
    db = tmp_path / "opencode.db"
    write_db(db, access="st_old", refresh="rt_old")
    target = db if db_kind == "existing" else tmp_path / "missing.db"
    cred = make_credential(
        record_id=record_id,
        db_path=target if db_kind is not None else None,
        access_token="st_new",
        refresh_token="rt_new",
        expires=123,
    )
    cred.save()  # must not raise
    if db_kind == "existing":
        # row untouched (no record_id to update)
        raw = db_row(db, "cred_row1")
        assert raw["access"] == "st_old"
    if db_kind == "missing":
        assert not (tmp_path / "missing.db").exists()


# ------------------------------------------------------ 5. hot-db read


@pytest.mark.parametrize("journal", ["wal", "delete"])
def test_hot_db_read_while_writer_holds_lock(tmp_path, journal):
    """BUG-5 freeze: load_credential copies db(+wal+shm) to a temp dir, so a
    live writer holding BEGIN IMMEDIATE on the same file does not block the
    read. Uncommitted writer changes are invisible; after COMMIT the newest
    row wins."""
    db = tmp_path / "opencode.db"
    write_db(db, access="st_db", record_id="cred_row1")
    if journal == "wal":
        con = sqlite3.connect(db)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            con.close()

    writer = sqlite3.connect(db)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "INSERT INTO credential (id, integration_id, label, value, active, "
            "time_created, time_updated) VALUES (?,?,?,?,?,?,?)",
            (
                "cred_hot",
                "opencode",
                "opencode",
                json.dumps(
                    {
                        "type": "oauth",
                        "methodID": "device",
                        "refresh": "rt_hot",
                        "access": "st_hot",
                        "expires": None,
                        "metadata": {"server": "https://console.test", "orgID": "org_hot"},
                    }
                ),
                1,
                2,
                999_999_999,
            ),
        )
        # writer holds the lock, transaction uncommitted

        cred = load_credential(db_path=db)
        assert cred is not None
        assert cred is not None
        assert cred.access_token == "st_db"  # committed state only

        writer.commit()
        cred2 = load_credential(db_path=db)
        assert cred2 is not None
        assert cred2.access_token == "st_hot"  # newest time_updated now wins
    finally:
        writer.close()