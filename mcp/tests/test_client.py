"""Unit tests for the HTTP client. httpx is fully mocked, no network."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from sequenceserver_mcp.client import (
    SequenceServerClient,
    SequenceServerError,
    _job_id_from_location,
)

BASE = "http://ss.test/sequenceserver/"
CSRF = "TOKEN123"
HOME_HTML = (
    "<!DOCTYPE html><html><head>"
    f'<meta name="_csrf" content="{CSRF}" />'
    "</head><body></body></html>"
)
JOB_ID = "f2dc9db4-c588-49df-b7ad-da4cae4729a6"

REPORT = {
    "querydb": [{"title": "cynomolgus 3UTR", "type": "nucleotide", "id": "db1"}],
    "program": "blastn",
    "program_version": "BLASTN 2.16.0+",
    "params": {"evalue": "10"},
    "stats": {"nsequences": "37094"},
    "queries": [{"id": "q1", "hits": []}],
}


def run(coro):
    return asyncio.run(coro)


class Recorder:
    """Mock transport handler plus a log of the requests it answered."""

    def __init__(self, routes):
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        handler = self.routes.get((request.method, request.url.path))
        if handler is None:
            return httpx.Response(404, text="not mocked")
        return handler(request) if callable(handler) else handler


def client_for(recorder: Recorder, **kwargs) -> SequenceServerClient:
    return SequenceServerClient(
        BASE,
        transport=httpx.MockTransport(recorder),
        username=kwargs.pop("username", None),
        password=kwargs.pop("password", None),
        **kwargs,
    )


def home(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        text=HOME_HTML,
        headers={"set-cookie": "rack.session.sequenceserver=abc; path=/"},
    )


def accepted(request: httpx.Request) -> httpx.Response:
    return httpx.Response(303, headers={"location": f"/sequenceserver/{JOB_ID}"})


def submit_routes(post_result=None) -> dict:
    return {
        ("GET", "/sequenceserver/"): home,
        ("POST", "/sequenceserver/"): post_result or accepted,
    }


def test_submit_sends_csrf_token_cookie_and_repeated_database_keys():
    recorder = Recorder(submit_routes())

    async def scenario():
        async with client_for(recorder) as client:
            return await client.submit(
                ">q1\nACGT\n", "blastn", ["db1", "db2"], "-evalue 1e-5"
            )

    assert run(scenario()) == JOB_ID

    get_home, post = recorder.requests
    assert get_home.method == "GET"
    assert get_home.url.path == "/sequenceserver/"

    assert post.method == "POST"
    assert post.url.path == "/sequenceserver/"  # sub-path preserved
    assert post.headers["x-csrf-token"] == CSRF
    assert post.headers["cookie"] == "rack.session.sequenceserver=abc"

    from urllib.parse import parse_qsl

    fields = parse_qsl(post.content.decode())
    assert ("method", "blastn") in fields
    assert ("sequence", ">q1\nACGT\n") in fields
    assert ("advanced", "-evalue 1e-5") in fields
    # repeated key, not one joined value
    assert [value for key, value in fields if key == "databases[]"] == ["db1", "db2"]


def test_submit_accepts_absolute_location():
    def accepted_absolute(request):
        return httpx.Response(
            303,
            headers={"location": f"https://other.host:4567/sequenceserver/{JOB_ID}"},
        )

    recorder = Recorder(submit_routes(accepted_absolute))

    async def scenario():
        async with client_for(recorder) as client:
            return await client.submit(">q1\nACGT\n", "blastn", ["db1"])

    assert run(scenario()) == JOB_ID


def test_job_id_from_location_rejects_garbage():
    with pytest.raises(SequenceServerError):
        _job_id_from_location("/sequenceserver/")


def test_csrf_meta_missing_is_reported():
    recorder = Recorder(
        {("GET", "/sequenceserver/"): httpx.Response(200, text="<html></html>")}
    )

    async def scenario():
        async with client_for(recorder) as client:
            return await client.submit(">q1\nACGT\n", "blastn", ["db1"])

    with pytest.raises(SequenceServerError, match="CSRF"):
        run(scenario())


def test_stale_csrf_token_is_retried_once():
    calls = {"post": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        calls["post"] += 1
        if calls["post"] == 1:
            return httpx.Response(
                422,
                json={"title": "Invalid CSRF token", "message": "Invalid CSRF token"},
            )
        return accepted(request)

    recorder = Recorder(submit_routes(flaky))

    async def scenario():
        async with client_for(recorder) as client:
            return await client.submit(">q1\nACGT\n", "blastn", ["db1"])

    assert run(scenario()) == JOB_ID
    # home page fetched twice: once initially, once after the stale token
    assert [r.method for r in recorder.requests] == ["GET", "POST", "GET", "POST"]


def test_validation_error_from_server_is_raised_with_details():
    def rejected(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={
                "title": "Input error",
                "message": "Database id should be one of: db1",
                "more_info": "trace",
            },
        )

    recorder = Recorder(submit_routes(rejected))

    async def scenario():
        async with client_for(recorder) as client:
            return await client.submit(">q1\nACGT\n", "blastn", ["nope"])

    with pytest.raises(SequenceServerError) as info:
        run(scenario())
    error = info.value
    assert error.status_code == 422
    assert error.title == "Input error"
    assert "Database id should be one of: db1" in error.message


def test_local_validation_before_any_request():
    recorder = Recorder({})

    async def scenario():
        async with client_for(recorder) as client:
            with pytest.raises(SequenceServerError):
                await client.submit(">q1\nACGT\n", "megablast", ["db1"])
            with pytest.raises(SequenceServerError):
                await client.submit(">q1\nACGT\n", "blastn", [])

    run(scenario())
    assert recorder.requests == []


def test_basic_auth_header():
    recorder = Recorder(submit_routes())

    async def scenario():
        async with client_for(recorder, username="user", password="pass") as client:
            await client.submit(">q1\nACGT\n", "blastn", ["db1"])

    run(scenario())
    header = recorder.requests[0].headers["authorization"]
    assert header.startswith("Basic ")


def test_status_pending_then_completed_and_result_links():
    polls = {"n": 0}

    def job(request: httpx.Request) -> httpx.Response:
        polls["n"] += 1
        if polls["n"] == 1:
            return httpx.Response(202)
        return httpx.Response(200, json=REPORT)

    recorder = Recorder({("GET", f"/sequenceserver/{JOB_ID}.json"): job})

    async def scenario():
        async with client_for(recorder) as client:
            pending = await client.status(JOB_ID)
            done = await client.status(JOB_ID)
            result = await client.result(JOB_ID)
        return pending, done, result

    pending, done, result = run(scenario())
    assert pending["state"] == "pending"
    assert done["state"] == "completed"
    assert done["report"]["program"] == "blastn"

    assert result["state"] == "completed"
    assert result["web_url"] == f"{BASE}{JOB_ID}"
    assert result["downloads"]["xml"] == f"{BASE}download/{JOB_ID}.xml"
    assert result["downloads"]["std_tsv"] == f"{BASE}download/{JOB_ID}.std_tsv"
    assert set(result["downloads"]) == {"xml", "std_tsv", "full_tsv", "pairwise", "csv"}
    assert result["summary"]["program"] == "blastn"
    assert result["summary"]["databases"] == ["cynomolgus 3UTR"]
    assert result["summary"]["n_queries"] == 1


def test_result_before_completion_returns_state_instead_of_links():
    recorder = Recorder(
        {("GET", f"/sequenceserver/{JOB_ID}.json"): httpx.Response(202)}
    )

    async def scenario():
        async with client_for(recorder) as client:
            return await client.result(JOB_ID)

    result = run(scenario())
    assert result["state"] == "pending"
    assert "downloads" not in result


def test_status_failed_from_422_body():
    def failed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={
                "title": "System error",
                "message": "BLAST query/options error: Invalid input format",
                "more_info": "blastp -db ...",
            },
        )

    recorder = Recorder({("GET", f"/sequenceserver/{JOB_ID}.json"): failed})

    async def scenario():
        async with client_for(recorder) as client:
            return await client.status(JOB_ID)

    state = run(scenario())
    assert state["state"] == "failed"
    assert "Invalid input format" in state["error"]
    assert state["title"] == "System error"
    assert state["more_info"] == "blastp -db ..."


def test_status_not_found():
    recorder = Recorder(
        {
            ("GET", f"/sequenceserver/{JOB_ID}.json"): httpx.Response(
                404, json={"error": "Job not found"}
            )
        }
    )

    async def scenario():
        async with client_for(recorder) as client:
            return await client.status(JOB_ID)

    assert run(scenario())["state"] == "not_found"


def test_large_result_warning_is_still_completed():
    payload = {
        "user_warning": "LARGE_RESULT",
        "download_links": [
            {"name": "Results in XML", "url": "/sequenceserver/download/x.xml"}
        ],
    }
    recorder = Recorder(
        {("GET", f"/sequenceserver/{JOB_ID}.json"): httpx.Response(200, json=payload)}
    )

    async def scenario():
        async with client_for(recorder) as client:
            return await client.status(JOB_ID)

    state = run(scenario())
    assert state["state"] == "completed"
    assert state["report"]["user_warning"] == "LARGE_RESULT"
    assert "larger than" in state["state_detail"]


def test_wait_polls_until_terminal():
    polls = {"n": 0}

    def job(request: httpx.Request) -> httpx.Response:
        polls["n"] += 1
        if polls["n"] < 3:
            return httpx.Response(202)
        return httpx.Response(200, json=REPORT)

    recorder = Recorder({("GET", f"/sequenceserver/{JOB_ID}.json"): job})

    async def scenario():
        async with client_for(recorder) as client:
            return await client.wait(JOB_ID, wait_seconds=30, poll_interval=0.5)

    state = run(scenario())
    assert state["state"] == "completed"
    assert polls["n"] == 3


def test_wait_gives_up_after_budget():
    recorder = Recorder(
        {("GET", f"/sequenceserver/{JOB_ID}.json"): httpx.Response(202)}
    )

    async def scenario():
        async with client_for(recorder) as client:
            return await client.wait(JOB_ID, wait_seconds=0)

    state = run(scenario())
    assert state["state"] == "pending"
    assert state["elapsed_seconds"] >= 0


def test_job_id_may_be_given_as_result_url():
    recorder = Recorder(
        {("GET", f"/sequenceserver/{JOB_ID}.json"): httpx.Response(202)}
    )

    async def scenario():
        async with client_for(recorder) as client:
            return await client.status(f"http://ss.test/sequenceserver/{JOB_ID}")

    assert run(scenario())["job_id"] == JOB_ID


def test_result_rejects_unknown_format():
    recorder = Recorder({})

    async def scenario():
        async with client_for(recorder) as client:
            return await client.result(JOB_ID, ["xml", "pdf"])

    with pytest.raises(SequenceServerError, match="pdf"):
        run(scenario())


def test_base_url_environment_override(monkeypatch):
    monkeypatch.setenv("SEQ_SERVER_URL", "http://192.168.16.36:4567/sequenceserver")
    client = SequenceServerClient()
    assert client.base_url == "http://192.168.16.36:4567/sequenceserver/"
    run(client.aclose())


def test_csrf_fetch_is_single_flight_under_concurrency():
    """Three concurrent submissions must share one token, never a stale pair.

    The mock behaves like Rack::Session::Cookie: every GET / issues a new
    token *and* a new session cookie, and a POST whose token is not the one
    in its cookie gets the 500 Rack::Csrf raises.
    """
    state = {"home_calls": 0, "post_calls": 0, "token": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/sequenceserver/":
            state["home_calls"] += 1
            state["token"] += 1
            token = f"tok{state['token']}"
            return httpx.Response(
                200,
                text=HOME_HTML.replace(CSRF, token),
                headers={"set-cookie": f"rack.session.sequenceserver={token}; path=/"},
            )
        if request.method == "POST" and path == "/sequenceserver/":
            state["post_calls"] += 1
            given = request.headers.get("x-csrf-token", "")
            cookie = request.headers.get("cookie", "")
            if f"rack.session.sequenceserver={given}" not in cookie:
                return httpx.Response(
                    500, text="Internal Server Error Rack::Csrf::InvalidCsrfToken"
                )
            # The database id is validated only after the CSRF check.
            return httpx.Response(
                422,
                json={"title": "Input error", "message": "Database id should be one of: db1"},
            )
        return httpx.Response(404, text="not mocked")

    client = SequenceServerClient(
        BASE, transport=httpx.MockTransport(handler)
    )

    async def scenario():
        async def one():
            # The client may raise, or the tool may turn it into state=error;
            # either way it must never be a 500 CSRF rejection.
            try:
                await client.submit(">q\nGATCGTACGTTAGCCGGATCCTAGGCTAACGT\n", "blastn", ["bogus-db"])
                return "accepted"
            except SequenceServerError as exc:
                assert exc.status_code == 422, exc.message
                return "rejected"

        async with client:
            return await asyncio.gather(*(one() for _ in range(3)))

    results = run(scenario())
    assert results == ["rejected", "rejected", "rejected"]
    assert state["home_calls"] == 1  # single-flight, not one fetch per call
    assert state["post_calls"] == 3


def test_csrf_500_naming_rack_csrf_is_retried():
    calls = {"post": 0, "home": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/sequenceserver/":
            calls["home"] += 1
            return home(request)
        if request.method == "POST":
            calls["post"] += 1
            if calls["post"] == 1:
                return httpx.Response(
                    500, text="Internal Server Error\nRack::Csrf::InvalidCsrfToken"
                )
            return accepted(request)
        return httpx.Response(404)

    client = SequenceServerClient(BASE, transport=httpx.MockTransport(handler))

    async def scenario():
        async with client:
            return await client.submit(">q1\nACGT\n", "blastn", ["db1"])

    assert run(scenario()) == JOB_ID
    assert calls == {"post": 2, "home": 2}


def test_missing_subpath_is_named_in_the_csrf_error():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(302, headers={"location": "/sequenceserver/"})
        return httpx.Response(404, text="not found")

    client = SequenceServerClient(
        "http://ss.test/", transport=httpx.MockTransport(handler)
    )

    async def scenario():
        async with client:
            return await client.submit(">q1\nACGT\n", "blastn", ["db1"])

    with pytest.raises(SequenceServerError) as info:
        run(scenario())
    message = info.value.message
    assert "302" in message
    assert "SEQ_SERVER_URL" in message and "sub-path" in message


def test_missing_subpath_404_also_mentions_subpath():
    recorder = Recorder({("GET", "/"): httpx.Response(404, text="nope")})
    client = SequenceServerClient(
        "http://ss.test/", transport=httpx.MockTransport(recorder)
    )

    async def scenario():
        async with client:
            return await client.submit(">q1\nACGT\n", "blastn", ["db1"])

    with pytest.raises(SequenceServerError, match="sub-path"):
        run(scenario())


def test_not_found_job_hints_at_the_sub_path():
    recorder = Recorder(
        {("GET", f"/sequenceserver/{JOB_ID}.json"): httpx.Response(404)}
    )

    async def scenario():
        async with client_for(recorder) as client:
            return await client.status(JOB_ID)

    state = run(scenario())
    assert state["state"] == "not_found"
    assert "SEQ_SERVER_URL" in state["state_detail"]


def test_public_url_is_used_for_links_only():
    """compose: call the container name, hand out a URL the client can open."""
    recorder = Recorder(
        {
            ("GET", "/sequenceserver/"): home,
            ("POST", "/sequenceserver/"): accepted,
            ("GET", f"/sequenceserver/{JOB_ID}.json"): httpx.Response(200, json=REPORT),
        }
    )
    public = "http://192.168.16.36:4567/sequenceserver"

    async def scenario():
        client = SequenceServerClient(
            BASE,
            public_url=public,
            transport=httpx.MockTransport(recorder),
        )
        async with client:
            job_id = await client.submit(">q1\nACGT\n", "blastn", ["db1"])
            return job_id, await client.result(job_id)

    job_id, result = run(scenario())
    assert job_id == JOB_ID
    # every request still went to the call URL
    assert {request.url.host for request in recorder.requests} == {"ss.test"}
    # ...but the links point at the public one
    assert result["web_url"] == f"{public}/{JOB_ID}"
    assert result["downloads"]["xml"] == f"{public}/download/{JOB_ID}.xml"
    assert result["downloads"]["std_tsv"] == f"{public}/download/{JOB_ID}.std_tsv"


def test_public_url_falls_back_to_the_call_url(monkeypatch):
    monkeypatch.delenv("SEQ_SERVER_PUBLIC_URL", raising=False)
    recorder = Recorder(
        {("GET", f"/sequenceserver/{JOB_ID}.json"): httpx.Response(200, json=REPORT)}
    )

    async def scenario():
        async with client_for(recorder) as client:
            return await client.result(JOB_ID)

    result = run(scenario())
    assert result["web_url"] == f"{BASE}{JOB_ID}"
    assert result["downloads"]["xml"] == f"{BASE}download/{JOB_ID}.xml"


def test_public_url_from_the_environment(monkeypatch):
    monkeypatch.setenv("SEQ_SERVER_PUBLIC_URL", "https://blast.example.org/sequenceserver")
    recorder = Recorder(
        {("GET", f"/sequenceserver/{JOB_ID}.json"): httpx.Response(200, json=REPORT)}
    )

    async def scenario():
        async with client_for(recorder) as client:
            return await client.result(JOB_ID)

    result = run(scenario())
    assert result["web_url"] == f"https://blast.example.org/sequenceserver/{JOB_ID}"
