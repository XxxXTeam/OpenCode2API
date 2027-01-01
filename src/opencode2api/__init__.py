"""opencode2api — a standalone OpenAI-compatible gateway that speaks the
official opencode.ai inference protocol directly.

No opencode installation is required at runtime. The credential comes from
layered config (CLI > env > .env file > defaults): an explicit
ACCESS_TOKEN/ORG_ID pair, or the opencode database when present.

Run `opencode2api --help`; the full annotated option catalogue lives in
.env.example.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from .config import resolve_config
from .credentials import Credential, anonymous_credential, load_credential
from .gateway import Gateway
from .provider import InferenceClient


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="opencode2api", description="OpenAI-compatible gateway for opencode.ai inference"
    )
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--db", default=None, help="opencode.db path")
    parser.add_argument("--directory", default=None, help="working directory reported in <env>")
    parser.add_argument("--user-agent", default=None)
    parser.add_argument("--client-name", default=None)
    parser.add_argument(
        "--lite-tools",
        action="store_true",
        default=None,
        help="send only the gate-satisfying minimal 'read' tool instead of all 11 official tools",
    )
    parser.add_argument("--log-level", default=None)
    parser.add_argument("--config", default=None, help="dotenv config file (default: ./.env)")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    cli = {
        "HOST": args.host,
        "PORT": args.port,
        "BASE_URL": args.base_url,
        "DB": args.db,
        "DIRECTORY": args.directory,
        "USER_AGENT": args.user_agent,
        "CLIENT_NAME": args.client_name,
        "LITE_TOOLS": "true" if args.lite_tools else None,
        "LOG_LEVEL": args.log_level,
        "ACCESS_TOKEN": None,  # credentials never come from CLI on purpose
        "ORG_ID": None,
        "PROJECT_ID": None,
    }
    cfg = resolve_config(cli, config_path=Path(args.config) if args.config else None)

    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    log = logging.getLogger("opencode2api")
    if cfg.config_path:
        log.info("config file: %s", cfg.config_path)

    override = cfg.credential_override()
    cred: Credential | None = None
    if cfg.anonymous == "true":
        log.info("anonymous mode forced (OPENCODE2API_ANONYMOUS=true)")
        cred = anonymous_credential()
    elif override:
        cred = Credential(
            access_token=override[0],
            org_id=override[1],
            project_id=cfg.project_id,
        )
    else:
        cred = load_credential(cfg.db)
    if cred is None:
        if cfg.anonymous == "false":
            raise SystemExit(
                "no credential found: set OPENCODE2API_ACCESS_TOKEN and OPENCODE2API_ORG_ID "
                "(env or .env), or have an opencode install at ~/.local/share/opencode/opencode.db"
            )
        log.warning(
            "no credential found; anonymous public mode (Bearer public, per-IP free quota)"
        )
        cred = anonymous_credential()
    if cred.expired:
        log.warning("access token looks expired (will refresh from db/oauth on 401)")
    log.info("credential: org=%s email=%s project=%s", cred.org_id or "(anonymous)", cred.email, cred.project_id)

    client = InferenceClient(
        cred,
        base_url=cfg.base_url,
        user_agent=cfg.user_agent,
        client_name=cfg.client_name,
        directory=cfg.directory,
        full_tools=not cfg.lite_tools,
    )
    gateway = Gateway(client, directory=cfg.directory)

    import uvicorn

    uvicorn.run(gateway.app(), host=cfg.host, port=cfg.port, log_level=cfg.log_level)


if __name__ == "__main__":
    main()