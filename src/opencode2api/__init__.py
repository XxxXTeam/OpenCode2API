"""opencode2api — a standalone OpenAI-compatible gateway that speaks the
official opencode.ai inference protocol directly.

No opencode installation is required at runtime; the OAuth credential
(access token + org id) is read from the opencode database when present,
or supplied via OPENCODE2API_ACCESS_TOKEN / OPENCODE2API_ORG_ID.
"""

from __future__ import annotations

import argparse
import logging
import os

from .credentials import load_credential
from .gateway import Gateway
from .provider import DEFAULT_BASE_URL, DEFAULT_UA, InferenceClient


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="opencode2api", description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8310)
    parser.add_argument("--base-url", default=os.environ.get("OPENCODE2API_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--db", default=os.environ.get("OPENCODE2API_DB"), help="opencode.db path")
    parser.add_argument("--directory", default=os.getcwd(), help="working directory reported in <env>")
    parser.add_argument("--user-agent", default=os.environ.get("OPENCODE2API_USER_AGENT", DEFAULT_UA))
    parser.add_argument("--client-name", default="cli")
    parser.add_argument(
        "--lite-tools",
        action="store_true",
        help="send only the gate-satisfying minimal 'read' tool instead of all 11 official tools",
    )
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    log = logging.getLogger("opencode2api")

    cred = load_credential()
    from pathlib import Path

    if cred is None:
        db = Path(args.db) if args.db else None
        cred = load_credential(db)
    if cred is None:
        raise SystemExit(
            "no credential found: set OPENCODE2API_ACCESS_TOKEN and OPENCODE2API_ORG_ID, "
            "or have an opencode install at ~/.local/share/opencode/opencode.db"
        )
    if cred.expired:
        log.warning("access token looks expired (will retry from db on 401)")
    log.info("credential: org=%s email=%s project=%s", cred.org_id, cred.email, cred.project_id)

    client = InferenceClient(
        cred,
        base_url=args.base_url,
        user_agent=args.user_agent,
        client_name=args.client_name,
        directory=args.directory,
        full_tools=not args.lite_tools,
    )
    gateway = Gateway(client, directory=args.directory)

    import uvicorn

    uvicorn.run(gateway.app(), host=args.host, port=args.port, log_level=args.log_level)


if __name__ == "__main__":
    main()