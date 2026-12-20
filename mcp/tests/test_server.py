"""Tool-level tests: the MCP tools wired to a mocked SequenceServer."""

from __future__ import annotations

import asyncio

import httpx

from sequenceserver_mcp import server
from sequenceserver_mcp.client import SequenceServerClient

HOME_HTML = '<html><head><meta name="_csrf" content="T" /></head></html>'
JOB_ID = "11111111-2222-3333-4444-555555555555"
REPORT = {
    "querydb": [{"title": "db one", "type": "nucleotide", "id": "db1"}],
    "program": "blastn",
    "program_version": "BLASTN 2.16.0+",
    "stats": {"nsequences": "10"},
    "queries": [{"id": "q1"}],
}


def run(coro):
    return asyncio.run(coro)


def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if request.method == "GET" and path == "/sequenceserver/":
        return httpx.Response(200, text=HOME_HTML)
    if request.method == "POST" and path == "/sequenceserver/":
        return httpx.Response(303, headers={"location": f"/sequenceserver/{JOB_ID}"})
    if path == f"/sequenceserver/{JOB_ID}.json":
        return httpx.Response(200, json=REPORT)
    return httpx.Response(404, text="not mocked")


def install():
    client = SequenceServerClient(
        "http://ss.test/sequenceserver/",
        transport=httpx.MockTransport(handler),
    )
    server.set_client(client)
    return client


def teardown_function(_function):
    run(server.get_client().aclose())
    server.set_client(None)


def test_run_blast_returns_job_id():
    install()
    result = run(server.run_blast(">q1\nACGT\n", "blastn", ["db1"], wait_seconds=5))
    assert result["job_id"] == JOB_ID
    assert result["state"] == "completed"
    assert result["summary"]["program"] == "blastn"


def test_run_blast_reads_fasta_from_file(tmp_path):
    install()
    fasta = tmp_path / "query.fa"
    fasta.write_text(">q1\nACGT\n", encoding="utf-8")
    result = run(server.run_blast(str(fasta), "blastn", ["db1"]))
    assert result["job_id"] == JOB_ID


def test_run_blast_reports_bad_mode():
    install()
    result = run(server.run_blast(">q1\nACGT\n", "megablast", ["db1"]))
    assert result["state"] == "error"
    assert "megablast" in result["error"]


def test_get_job_status():
    install()
    status = run(server.get_job_status(JOB_ID))
    assert status["state"] == "completed"
    assert status["web_url"].endswith(JOB_ID)
    assert status["summary"]["n_queries"] == 1


def test_get_job_result_has_links():
    install()
    result = run(server.get_job_result(JOB_ID, ["xml", "std_tsv"]))
    assert result["downloads"] == {
        "xml": f"http://ss.test/sequenceserver/download/{JOB_ID}.xml",
        "std_tsv": f"http://ss.test/sequenceserver/download/{JOB_ID}.std_tsv",
    }


def test_unreachable_server_is_state_error_not_mcp_exception():
    """Connection failures must come back as state=error from every tool."""

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("All connection attempts failed", request=request)

    client = SequenceServerClient(
        "http://ss.test/sequenceserver/", transport=httpx.MockTransport(refuse)
    )
    server.set_client(client)

    async def scenario():
        return await asyncio.gather(
            server.run_blast(">q1\nACGT\n", "blastn", ["db1"]),
            server.get_job_status(JOB_ID),
            server.get_job_result(JOB_ID),
        )

    for result in run(scenario()):
        assert result["state"] == "error"
        assert result["error"].startswith("ConnectError:")
        assert "SEQ_SERVER_URL" in result["hint"]


def test_timeout_is_state_error():
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    client = SequenceServerClient(
        "http://ss.test/sequenceserver/", transport=httpx.MockTransport(slow)
    )
    server.set_client(client)

    result = run(server.get_job_status(JOB_ID))
    assert result["state"] == "error"
    assert "ReadTimeout" in result["error"]


def test_concurrent_run_blast_never_reports_500():
    """Three parallel run_blast calls on one session: no CSRF 500s.

    The mock rejects with 422 (invalid database) only when the token matches
    its cookie, and with the Rack 500 when it does not.
    """
    state = {"token": 0, "home_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/sequenceserver/":
            state["home_calls"] += 1
            state["token"] += 1
            token = f"tok{state['token']}"
            return httpx.Response(
                200,
                text=HOME_HTML.replace('content="T"', f'content="{token}"'),
                headers={"set-cookie": f"rack.session.sequenceserver={token}; path=/"},
            )
        if request.method == "POST" and path == "/sequenceserver/":
            given = request.headers.get("x-csrf-token", "")
            if f"rack.session.sequenceserver={given}" not in request.headers.get("cookie", ""):
                return httpx.Response(
                    500, text="Internal Server Error Rack::Csrf::InvalidCsrfToken"
                )
            return httpx.Response(
                422, json={"title": "Input error", "message": "Database id should be one of: db1"}
            )
        return httpx.Response(404, text="not mocked")

    client = SequenceServerClient(
        "http://ss.test/sequenceserver/", transport=httpx.MockTransport(handler)
    )
    server.set_client(client)

    async def scenario():
        async with client:
            return await asyncio.gather(
                *(
                    server.run_blast(">q\nGATCGTACGTTAGC\n", "blastn", ["bogus-db"])
                    for _ in range(3)
                )
            )

    results = run(scenario())
    assert len(results) == 3
    for result in results:
        assert result["state"] == "error"
        assert "500" not in result["error"]
        assert "Database id should be one of: db1" in result["error"]
    assert state["home_calls"] == 1
