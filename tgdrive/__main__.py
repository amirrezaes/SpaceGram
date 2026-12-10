"""Entry point: ``python -m tgdrive``."""

import os

import uvicorn

from .config import get_settings


def main() -> None:
    # No world access to anything we create (the data dir itself is 0700; synced files stay group-readable).
    os.umask(0o027)
    s = get_settings()
    uvicorn.run("tgdrive.app:create_app", factory=True, host=s.host, port=s.port, proxy_headers=s.trust_proxy_headers,
                forwarded_allow_ips="*" if s.trust_proxy_headers else None, log_level=s.log_level.lower(),
                timeout_graceful_shutdown=15, ws_ping_interval=20)


if __name__ == "__main__":
    main()
