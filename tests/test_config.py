"""Property tests for the layered config system (CLI > env > .env > defaults)."""

from __future__ import annotations

import textwrap

import pytest

from opencode2api.config import Config, parse_env_file, resolve_config

EMPTY_CLI = {k: None for k in (
    "HOST", "PORT", "BASE_URL", "DB", "DIRECTORY", "USER_AGENT",
    "CLIENT_NAME", "LITE_TOOLS", "LOG_LEVEL", "ACCESS_TOKEN", "ORG_ID", "PROJECT_ID",
)}


def write_env(tmp_path, text: str):
    p = tmp_path / ".env"
    p.write_text(textwrap.dedent(text), encoding="utf-8")
    return p


# ------------------------------------------------------------ .env file parser


def test_comments_blanks_export_quotes(tmp_path):
    p = write_env(tmp_path, """\
        # a comment

          # indented comment
        export OPENCODE2API_HOST=0.0.0.0
        OPENCODE2API_PORT="8310"
        OPENCODE2API_USER_AGENT='opencode/latest/2.7.0/cli'
        OPENCODE2API_PROJECT_ID=
        no_equals_line_ignored
        """)
    out = parse_env_file(p)
    assert out == {
        "HOST": "0.0.0.0",
        "PORT": "8310",
        "USER_AGENT": "opencode/latest/2.7.0/cli",
        "PROJECT_ID": "",
    }


def test_prefix_stripped_and_unprefixed_keys_dropped(tmp_path):
    p = write_env(tmp_path, """\
        OPENCODE2API_HOST=h
        PATH=/usr/bin
        HOME=/root
        other_KEY=x
        """)
    assert parse_env_file(p) == {"HOST": "h"}


def test_unprefixed_env_vars_in_file_are_invisible(tmp_path):
    """A foreign .env dropped in cwd must not leak into config."""
    p = write_env(tmp_path, """\
        OPENCODE2API_CONFIG=/nonexistent
        PATH=/x
        """)
    cfg = resolve_config(EMPTY_CLI, environ={}, config_path=p)
    assert cfg.config_path == p  # only the self-referencing key is honored
    assert cfg.host == "127.0.0.1"


def test_quoted_value_keeps_hash_and_spaces(tmp_path):
    p = write_env(tmp_path, """\
        OPENCODE2API_USER_AGENT="opencode/latest/2.7.0/my agent #1"
        """)
    assert parse_env_file(p)["USER_AGENT"] == "opencode/latest/2.7.0/my agent #1"


def test_crlf_tolerated(tmp_path):
    p = tmp_path / ".env"
    p.write_bytes(b"OPENCODE2API_HOST=h\r\nOPENCODE2API_PORT=1\r\n# c\r\n")
    assert parse_env_file(p) == {"HOST": "h", "PORT": "1"}


def test_uppercase_key_normalized(tmp_path):
    p = write_env(tmp_path, "opencode2api_host=h\n")
    assert parse_env_file(p) == {"HOST": "h"}


# ------------------------------------------------------------------- defaults


def test_defaults_when_nothing_set(tmp_path):
    cfg = resolve_config(EMPTY_CLI, environ={}, config_path=tmp_path / "nope")
    assert cfg.host == "127.0.0.1"
    assert cfg.port == 8310
    assert cfg.base_url == "https://opencode.ai/inference/openai/v1"
    assert cfg.user_agent == "opencode/latest/2.7.0/cli"
    assert cfg.client_name == "cli"
    assert cfg.lite_tools is False
    assert cfg.log_level == "info"
    assert cfg.db is None
    assert cfg.config_path is None
    assert cfg.credential_override() is None


# ---------------------------------------------------------------- precedence


def test_precedence_cli_beats_env_beats_file(tmp_path):
    p = write_env(tmp_path, """\
        OPENCODE2API_HOST=file-host
        OPENCODE2API_PORT=1111
        OPENCODE2API_LOG_LEVEL=debug
        """)
    env = {"OPENCODE2API_HOST": "env-host", "OPENCODE2API_PORT": "2222"}

    cfg = resolve_config({**EMPTY_CLI, "HOST": "cli-host", "PORT": "3333"}, environ=env, config_path=p)
    assert (cfg.host, cfg.port) == ("cli-host", 3333)

    cfg = resolve_config(EMPTY_CLI, environ=env, config_path=p)
    assert (cfg.host, cfg.port) == ("env-host", 2222)
    assert cfg.log_level == "debug"  # file-only value survives


def test_file_overrides_defaults():
    cfg = resolve_config(
        EMPTY_CLI, environ={}, config_path=_fake_path(
            "OPENCODE2API_PORT=9000\nOPENCODE2API_LITE_TOOLS=yes\nOPENCODE2API_DB=~/x.db\n"
        )
    )
    assert cfg.port == 9000
    assert cfg.lite_tools is True
    assert cfg.db is not None and cfg.db.expanduser().name == "x.db"


def _fake_path(text: str):
    import pathlib
    import tempfile

    td = tempfile.mkdtemp()
    p = pathlib.Path(td) / ".env"
    p.write_text(text)
    return p


# ---------------------------------------------------------------- type parsing


@pytest.mark.parametrize("v", ["1", "true", "TRUE", "yes", "on", " True "])
def test_truthy_forms(v):
    cfg = resolve_config({**EMPTY_CLI, "LITE_TOOLS": v}, environ={}, config_path=None)
    assert cfg.lite_tools is True


@pytest.mark.parametrize("v", ["0", "false", "no", "off"])
def test_falsy_forms(v):
    cfg = resolve_config({**EMPTY_CLI, "LITE_TOOLS": v}, environ={}, config_path=None)
    assert cfg.lite_tools is False


def test_bad_bool_raises_with_name():
    with pytest.raises(ValueError, match="LITE_TOOLS"):
        resolve_config({**EMPTY_CLI, "LITE_TOOLS": "maybe"}, environ={}, config_path=None)


def test_bad_port_raises_with_name():
    with pytest.raises(ValueError, match="PORT"):
        resolve_config({**EMPTY_CLI, "PORT": "abc"}, environ={}, config_path=None)


# ------------------------------------------------------------- credential pair


def test_credential_override_needs_both():
    one = resolve_config({**EMPTY_CLI, "ACCESS_TOKEN": "st_x"}, environ={}, config_path=None)
    assert one.credential_override() is None
    two = resolve_config(
        {**EMPTY_CLI, "ACCESS_TOKEN": "st_x", "ORG_ID": "org_y"}, environ={}, config_path=None
    )
    assert two.credential_override() == ("st_x", "org_y")


def test_empty_env_value_falls_through_to_file(tmp_path):
    p = write_env(tmp_path, "OPENCODE2API_HOST=file-host\n")
    cfg = resolve_config(EMPTY_CLI, environ={"OPENCODE2API_HOST": ""}, config_path=p)
    assert cfg.host == "file-host"  # "" is falsy → next layer


# ------------------------------------------------------------ config discovery


def test_config_env_var_points_at_file(tmp_path):
    p = write_env(tmp_path, "OPENCODE2API_HOST=envvar-host\n")
    cfg = resolve_config(EMPTY_CLI, environ={"OPENCODE2API_CONFIG": str(p)})
    assert cfg.host == "envvar-host"


def test_user_config_fallback(tmp_path, monkeypatch):
    from opencode2api import config as mod

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    user_cfg = fake_home / ".config" / "opencode2api" / ".env"
    user_cfg.parent.mkdir(parents=True)
    user_cfg.write_text("OPENCODE2API_HOST=user-host\n")
    monkeypatch.setattr(mod, "USER_CONFIG", user_cfg)
    monkeypatch.chdir(tmp_path)  # no ./.env here
    cfg = resolve_config(EMPTY_CLI, environ={})
    assert cfg.host == "user-host"