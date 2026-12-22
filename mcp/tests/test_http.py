"""Streamable-HTTP transport: real uvicorn on a loopback port, mocked BLAST."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from sequenceserver_mcp import healthcheck, server
from sequenceserver_mcp.client import SequenceServerClient

from conftest import free_port

HOME_HTML = '<html><head><meta name="_csrf" content="T" /></head></html>'
JOB_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
REPORT = {
    "querydb": [{"title": "db one", "type": "nucleotide", "id": "db1"}],
    "program": "blastn",
    "program_version": "BLASTN 2.16.0+",
    "stats": {"nsequences": "10"},
    "queries": [{"id": "q1"}],
}
TOKEN = "s3cret-token"


def run(coro):
    return asyncio.run(coro)


def sequencer_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if request.method == "GET" and path == "/sequenceserver/":
        return httpx.Response(200, text=HOME_HTML)
    if request.method == "POST" and path == "/sequenceserver/":
        return httpx.Response(303, headers={"location": f"/sequenceserver/{JOB_ID}"})
    if path == f"/sequenceserver/{JOB_ID}.json":
        return httpx.Response(200, json=REPORT)
    return httpx.Response(404, text="not mocked")


def install_mock_sequencer():
    client = SequenceServerClient(
        "http://ss.test/sequenceserver/", transport=httpx.MockTransport(sequencer_handler)
    )
    server.set_client(client)


def teardown_function(_function):
    current = server.get_client()
    run(current.aclose())
    server.set_client(None)


async def mcp_roundtrip(port: int, token: str | None, path: str = "/mcp"):
    headers = {"Authorization": f"Bearer {token}"} if token else None
    async with httpx.AsyncClient(headers=headers or {}, timeout=30) as http_client:
        async with streamable_http_client(
            f"http://127.0.0.1:{port}{path}", http_client=http_client
        ) as (read, write, _session_id):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                result = await session.call_tool(
                    "run_blast",
                    {
                        "fasta": ">q\nGATCGTACGTTAGCCGGAT\n",
                        "mode": "blastn",
                        "databases": ["db1"],
                    },
                )
                return tools, json.loads(result.content[0].text)


def test_http_transport_lists_tools_and_runs_blast(http_server):
    install_mock_sequencer()
    with http_server() as port:
        tools, result = run(mcp_roundtrip(port, None))

    assert {tool.name for tool in tools} == {
        "run_blast",
        "get_job_status",
        "get_job_result",
    }
    assert result["job_id"] == JOB_ID
    assert result["state"] == "completed"
    assert result["summary"]["program"] == "blastn"


def test_http_custom_path_is_served(http_server):
    install_mock_sequencer()
    with http_server(path="/ss-mcp") as port:
        tools, _ = run(mcp_roundtrip(port, None, path="/ss-mcp"))
    assert len(tools) == 3


def test_http_requires_the_bearer_token_when_set(http_server):
    install_mock_sequencer()
    with http_server(token=TOKEN) as port:
        url = f"http://127.0.0.1:{port}/mcp"
        payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        headers = {"Accept": "application/json, text/event-stream"}

        missing = httpx.post(url, json=payload, headers=headers, timeout=10)
        assert missing.status_code == 401
        assert missing.json()["error"] == "unauthorized"
        assert missing.headers["www-authenticate"] == "Bearer"

        wrong = httpx.post(
            url, json=payload, headers={**headers, "Authorization": "Bearer nope"}, timeout=10
        )
        assert wrong.status_code == 401

        allowed = httpx.post(
            url,
            json=payload,
            headers={**headers, "Authorization": f"Bearer {TOKEN}"},
            timeout=10,
        )
        # Past the gate: MCP answers for itself (a bare POST without a
        # session is rejected, but it is not the auth layer answering).
        assert allowed.status_code != 401


def test_http_with_token_carries_a_full_session(http_server):
    install_mock_sequencer()
    with http_server(token=TOKEN) as port:
        tools, result = run(mcp_roundtrip(port, TOKEN))

    assert len(tools) == 3
    assert result["state"] == "completed"


def test_http_bearer_scheme_is_case_insensitive(http_server):
    install_mock_sequencer()
    with http_server(token=TOKEN) as port:
        url = f"http://127.0.0.1:{port}/mcp"
        payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        base_headers = {"Accept": "application/json, text/event-stream"}

        for scheme in ("bearer", "BEARER", "BeArEr"):
            response = httpx.post(
                url,
                json=payload,
                headers={**base_headers, "Authorization": f"{scheme} {TOKEN}"},
                timeout=10,
            )
            assert response.status_code != 401, scheme

        # A different credential is still rejected.
        wrong = httpx.post(
            url,
            json=payload,
            headers={**base_headers, "Authorization": "bearer not-the-token"},
            timeout=10,
        )
        assert wrong.status_code == 401


def test_bearer_middleware_passes_the_real_client_through(http_server):
    """Lowercase scheme works for a full MCP session, not just one request."""
    install_mock_sequencer()
    with http_server(token=TOKEN) as port:
        async def call():
            async with httpx.AsyncClient(
                headers={"Authorization": f"bearer {TOKEN}"}, timeout=30
            ) as http_client:
                async with streamable_http_client(
                    f"http://127.0.0.1:{port}/mcp", http_client=http_client
                ) as (read, write, _session_id):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        return [tool.name for tool in (await session.list_tools()).tools]

        assert len(run(call())) == 3


def test_healthcheck_accepts_any_http_answer(monkeypatch, http_server):
    install_mock_sequencer()
    with http_server(token=TOKEN) as port:
        monkeypatch.setenv("SEQ_MCP_PORT", str(port))
        monkeypatch.setenv("SEQ_MCP_PATH", "/mcp")
        # 401 from the auth layer still counts as "the server is up"
        assert healthcheck.main() == 0


def test_healthcheck_fails_when_nothing_listens(monkeypatch):
    monkeypatch.setenv("SEQ_MCP_PORT", str(free_port()))
    monkeypatch.setenv("SEQ_MCP_PATH", "/mcp")
    assert healthcheck.main() == 1


def test_unknown_transport_is_rejected(monkeypatch):
    monkeypatch.setenv("SEQ_MCP_TRANSPORT", "carrier-pigeon")
    with pytest.raises(SystemExit, match="stdio"):
        server.main()
