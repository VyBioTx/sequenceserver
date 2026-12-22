"""End-to-end tests against a live SequenceServer.

They only run when ``SEQ_SERVER_URL`` points at a reachable instance:

    pixi run test-e2e
    SEQ_SERVER_URL=http://192.168.16.36:4567/sequenceserver pixi run test-e2e

``SEQ_SERVER_DB`` optionally pins the database id; otherwise the first
nucleotide database from /searchdata.json is used.  ``SEQ_SERVER_USER`` /
``SEQ_SERVER_PASSWORD`` are honoured for Basic Auth protected instances.
"""

from __future__ import annotations

import asyncio
import json
import os

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from sequenceserver_mcp import server
from sequenceserver_mcp.client import SequenceServerClient, SequenceServerError

from conftest import serve

URL = os.environ.get("SEQ_SERVER_URL")

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not URL, reason="set SEQ_SERVER_URL to run the E2E tests"),
]

QUERY = (
    ">e2e-query\n"
    "GATCGTACGTTAGCCGGATCCTAGGCTAACGTTGACCTGATCGTAGCTAGGCATCGATCGTAGCTAGGCTAACG"
    "ATCGATCGTAGCTAGGCATCGTAGCTAGGCTAACGATCGATCGTAGCTAGGCATCGTAGCTAGGTACCGATCGTA"
    "GCTAGCATCGATCGATCGTAGCTAGGCATCGATCGATCGATCGATCGTAGCTAGGCATCGTAGCTAGGCATCGATC"
    "GATCGTAGCTAGCTAGGCATCGTAGCTTAGCCGATCGTAGCTA\n"
)


def run(coro):
    return asyncio.run(coro)


def client() -> SequenceServerClient:
    return SequenceServerClient(URL, timeout=60)


_DB: str | None = None


def nucleotide_db() -> str:
    """Database id to search: SEQ_SERVER_DB, else the first nucleotide db."""
    global _DB
    if _DB is None:
        async def pick():
            async with client() as ss:
                return await ss.searchdata()

        dbs = [db for db in run(pick()).get("database", []) if db.get("type") == "nucleotide"]
        assert dbs, "the instance has no nucleotide database"
        _DB = os.environ.get("SEQ_SERVER_DB") or dbs[0]["id"]
    return _DB


def test_searchdata_lists_databases():
    async def scenario():
        async with client() as ss:
            return await ss.searchdata()

    data = run(scenario())
    assert data["database"], "no BLAST databases loaded on the instance"


def test_submit_poll_and_download():
    db = nucleotide_db()

    async def scenario():
        async with client() as ss:
            job_id = await ss.submit(QUERY, "blastn", [db])
            state = await ss.wait(job_id, wait_seconds=180, poll_interval=2)
            if state["state"] != "completed":
                return job_id, state, None
            result = await ss.result(job_id, ["xml", "std_tsv"])
            codes = {}
            for fmt, url in result["downloads"].items():
                response = await ss._client.get(url, headers={"Accept": "*/*"})
                codes[fmt] = response.status_code
            return job_id, state, (result, codes)

    job_id, state, extra = run(scenario())
    assert state["state"] == "completed", f"job {job_id} ended as {state}"
    result, codes = extra
    assert result["web_url"].endswith(job_id)
    assert codes == {"xml": 200, "std_tsv": 200}


def test_failed_blast_is_reported_as_failed():
    """blastp against a nucleotide database dies inside BLAST -> 422 on poll."""
    db = nucleotide_db()

    async def scenario():
        async with client() as ss:
            job_id = await ss.submit(
                ">e2e-protein\nMKTAYIAKQRQISFVKSHFSRQLEERLGLIEVQ\n", "blastp", [db]
            )
            return await ss.wait(job_id, wait_seconds=120, poll_interval=2)

    state = run(scenario())
    assert state["state"] == "failed"
    assert state["error"]


def test_unknown_database_is_rejected_at_submit():
    async def scenario():
        async with client() as ss:
            await ss.submit(QUERY, "blastn", ["not-a-real-database"])

    with pytest.raises(SequenceServerError):
        run(scenario())


def test_http_transport_runs_a_real_blast():
    """The persistent transport, wired to the live instance, end to end."""
    db = nucleotide_db()

    async def scenario(port: int):
        async with httpx.AsyncClient(timeout=300) as http_client:
            async with streamable_http_client(
                f"http://127.0.0.1:{port}/mcp", http_client=http_client
            ) as (read, write, _session_id):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = [tool.name for tool in (await session.list_tools()).tools]
                    submitted = await session.call_tool(
                        "run_blast",
                        {
                            "fasta": QUERY,
                            "mode": "blastn",
                            "databases": [db],
                            "wait_seconds": 180,
                        },
                    )
                    job = json.loads(submitted.content[0].text)
                    result = await session.call_tool(
                        "get_job_result", {"job_id": job["job_id"], "formats": ["std_tsv"]}
                    )
                    return tools, job, json.loads(result.content[0].text)

    # No client injected: the tools use SEQ_SERVER_URL like the real process.
    server.set_client(None)
    with serve() as port:
        tools, job, result = run(scenario(port))

    assert set(tools) == {"run_blast", "get_job_status", "get_job_result"}
    assert job["state"] == "completed", job
    assert result["downloads"]["std_tsv"].endswith(".std_tsv")
