"""Shared helpers: run the Streamable-HTTP app on a real loopback port."""

from __future__ import annotations

import contextlib
import socket
import threading
import time

import pytest
import uvicorn

from sequenceserver_mcp import server


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.contextmanager
def serve(token: str | None = None, path: str = "/mcp"):
    """Start the MCP app under uvicorn in a thread, yield its port."""
    port = free_port()
    app = server.build_http_app(host="127.0.0.1", port=port, path=path, token=token)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    uvicorn_server = uvicorn.Server(config)
    thread = threading.Thread(target=uvicorn_server.run, daemon=True)
    thread.start()

    deadline = time.time() + 15
    while not uvicorn_server.started and time.time() < deadline:
        time.sleep(0.02)
    assert uvicorn_server.started, "uvicorn did not come up"
    try:
        yield port
    finally:
        uvicorn_server.should_exit = True
        thread.join(timeout=15)


@pytest.fixture
def http_server():
    """Factory: ``with http_server(token=None, path="/mcp") as port:``."""
    return serve
