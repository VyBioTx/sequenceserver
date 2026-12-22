"""Container health probe for the HTTP transport.

Any HTTP answer from the MCP endpoint means the server is listening and
finished its startup (an anonymous GET is answered with 400/406, or with 401
when ``SEQ_MCP_AUTH_TOKEN`` is set - all three are healthy).  Only a connection
that cannot be made at all is treated as unhealthy.

Used by ``compose.yaml``: ``python -m sequenceserver_mcp.healthcheck``.
"""

from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request

from .server import DEFAULT_HTTP_PATH, DEFAULT_HTTP_PORT


def main() -> int:
    host = os.environ.get("SEQ_MCP_PROBE_HOST", "127.0.0.1")
    port = os.environ.get("SEQ_MCP_PORT") or DEFAULT_HTTP_PORT
    path = os.environ.get("SEQ_MCP_PATH") or DEFAULT_HTTP_PATH
    url = f"http://{host}:{port}{path}"

    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return 0 if response.status < 500 else 1
    except urllib.error.HTTPError:
        # 400/401/406/...: the endpoint answered, so it is up.
        return 0
    except Exception as exc:  # connection refused, timeout, DNS
        print(f"healthcheck: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
