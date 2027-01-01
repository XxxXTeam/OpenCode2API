"""Configuration: CLI > environment > .env file > defaults.

The gateway reads every setting from a layered source, resolved once at
startup:

  1. CLI arguments            (--host, --port, ...)
  2. process environment      (OPENCODE2API_*)
  3. .env file                (--config / OPENCODE2API_CONFIG, default ./.env)
  4. built-in defaults

The .env file is dotenv-style: `KEY=VALUE` lines, `#` comments, optional
`export ` prefix, optional quotes around values. Keys carry the same
OPENCODE2API_ prefix as environment variables. See .env.example for the
full annotated catalogue.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ENV_PREFIX = "OPENCODE2API_"
CONFIG_ENV = ENV_PREFIX + "CONFIG"
DEFAULT_CONFIG = Path(".env")
USER_CONFIG = Path.home() / ".config" / "opencode2api" / ".env"

TRUTHY = {"1", "true", "yes", "on"}
FALSY = {"0", "false", "no", "off"}


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a dotenv file into {KEY: value} (prefix stripped, uppercased).

    Rules: blank lines and `#` comments ignored; an optional leading
    `export ` is stripped; a single layer of matching ' or " quotes is
    removed; values may contain `#` when quoted; CRLF tolerated. Unparseable
    lines (no `=`) are skipped silently.
    """
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip().upper()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if not key.startswith(ENV_PREFIX):
            continue
        out[key[len(ENV_PREFIX) :]] = value
    return out


def _bool(value: str, *, name: str) -> bool:
    v = value.strip().lower()
    if v in TRUTHY:
        return True
    if v in FALSY:
        return False
    raise ValueError(f"{name}: expected a boolean, got {value!r}")


def _int(value: str, *, name: str) -> int:
    try:
        return int(value.strip())
    except ValueError:
        raise ValueError(f"{name}: expected an integer, got {value!r}") from None


@dataclass
class Config:
    host: str
    port: int
    base_url: str
    db: Path | None
    directory: str
    user_agent: str
    client_name: str
    lite_tools: bool
    log_level: str
    access_token: str | None
    org_id: str | None
    project_id: str | None
    config_path: Path | None
    anonymous: str = "auto"  # auto | true | false

    def credential_override(self) -> tuple[str, str] | None:
        """(access_token, org_id) when both are configured."""
        if self.access_token and self.org_id:
            return self.access_token, self.org_id
        return None


def resolve_config(
    cli: dict,
    *,
    environ: dict[str, str] | None = None,
    config_path: Path | None = None,
) -> Config:
    """Merge CLI / env / .env file / defaults into a Config.

    `cli` maps every setting name to its parsed CLI value or None when the
    flag was not given. Env vars and file values are strings; type errors
    surface as ValueError naming the setting.
    """
    env = os.environ if environ is None else environ
    file_values: dict[str, str] = {}
    path = config_path
    if path is None:
        path = Path(env[CONFIG_ENV]) if env.get(CONFIG_ENV) else DEFAULT_CONFIG
        if not path.exists():
            path = USER_CONFIG if USER_CONFIG.exists() else None
    if path is not None and path.exists():
        file_values = parse_env_file(path)

    def pick(name: str) -> str | None:
        """Highest-priority string value for `name` (None if unset)."""
        v = cli.get(name)
        if v is not None:
            return str(v)
        if (ev := env.get(ENV_PREFIX + name)):  # empty env value = unset
            return ev
        return file_values.get(name)

    directory = pick("DIRECTORY")
    db_raw = pick("DB")
    anonymous = (pick("ANONYMOUS") or "auto").strip().lower()
    if anonymous not in ("auto", "true", "false"):
        raise ValueError(f"ANONYMOUS: expected auto/true/false, got {anonymous!r}")
    return Config(
        host=pick("HOST") or "127.0.0.1",
        port=_int(pick("PORT") or "8310", name="PORT"),
        base_url=pick("BASE_URL") or "https://opencode.ai/inference/openai/v1",
        db=Path(os.path.expanduser(db_raw)) if db_raw else None,
        directory=directory if directory else os.getcwd(),
        user_agent=pick("USER_AGENT") or "opencode/latest/2.7.0/cli",
        client_name=pick("CLIENT_NAME") or "cli",
        lite_tools=_bool(pick("LITE_TOOLS") or "false", name="LITE_TOOLS"),
        log_level=(pick("LOG_LEVEL") or "info").lower(),
        access_token=pick("ACCESS_TOKEN") or None,
        org_id=pick("ORG_ID") or None,
        project_id=pick("PROJECT_ID") or None,
        config_path=path if (path and path.exists()) else None,
        anonymous=anonymous,
    )