"""Async client for the SequenceServer (v3) web API.

Only the public HTTP surface of the app is used, nothing else:

    GET  {base}/                      HTML page carrying <meta name="_csrf">
    POST {base}/                      form submission -> 303 Location: /<job_id>
    GET  {base}/<job_id>.json         202 pending, 200 done, 422 failed
    GET  {base}/download/<job_id>.<fmt>

`base` is the app root, *including* the sub-path it is deployed under
(SequenceServer 3 defaults to `/sequenceserver`).

Notes on upstream behaviour that shape this client (see ../README.md):

* v3 enables ``Rack::Csrf``, so a POST needs the token that the search page
  embeds and the session cookie that page sets.  Both live on one session.
* Submission is a plain form post, not a JSON API: ``method``, ``sequence``,
  ``advanced`` and one ``databases[]`` entry per database.  Repeated keys are
  required; joining the ids into one value silently searches a single
  database.
* There is no webhook or stream, so a job is polled: 202 while it is queued or
  running, 200 once the report is ready.
* A BLAST run that dies (bad program/database mix, malformed options, ...)
  answers 422 with a JSON error body instead of a 202 that never ends.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from typing import Any, Iterable, Sequence
from urllib.parse import urlencode

import httpx

DEFAULT_BASE_URL = "http://localhost:4567/sequenceserver"

#: BLAST programs accepted by ``POST /`` (SequenceServer::BLAST::ALGORITHMS).
ALGORITHMS = ("blastn", "blastp", "blastx", "tblastn", "tblastx")

#: Report formats served by ``GET /download/<job_id>.<format>``
#: (SequenceServer::BLAST::OUTFMT).
DOWNLOAD_FORMATS = (
    "xml",
    "std_tsv",
    "full_tsv",
    "pairwise",
    "csv",
    "qa",
    "qa_no_identity",
    "fqa",
    "fqa_no_identity",
    "asn_text",
    "archive",
)

#: Formats returned by :meth:`SequenceServerClient.result` when the caller
#: does not ask for a specific list.
DEFAULT_RESULT_FORMATS = ("xml", "std_tsv", "full_tsv", "pairwise", "csv")

_CSRF_META = re.compile(r"""<meta\s+name=["']_csrf["']\s+content=["']([^"']*)["']""", re.I)
_TAG = re.compile(r"<[^>]+>")
_JOB_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")

_SUBPATH_HINT = (
    "check that SEQ_SERVER_URL includes the sub-path the app is served under "
    "(currently {base!r})"
)


class SequenceServerError(RuntimeError):
    """A request to SequenceServer failed.

    ``status_code`` is the HTTP status of the response that failed, if any.
    ``title`` is the JSON error title SequenceServer returns when it can
    classify the failure (for example ``"Input error"``).
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        title: str | None = None,
        more_info: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.title = title
        self.more_info = more_info


def _plain(text: Any) -> str:
    """SequenceServer error bodies contain small HTML snippets."""
    if text is None:
        return ""
    return _TAG.sub("", str(text)).strip()


def _normalise_base_url(base_url: str | None) -> str:
    raw = (base_url or os.environ.get("SEQ_SERVER_URL") or DEFAULT_BASE_URL).strip()
    if not raw:
        raw = DEFAULT_BASE_URL
    if "://" not in raw:
        raw = "http://" + raw
    return raw.rstrip("/") + "/"


def _public_base_url(explicit: str | None, call_base: str) -> str:
    """Base URL for links, falling back to the URL this process calls."""
    raw = (explicit if explicit is not None else os.environ.get("SEQ_SERVER_PUBLIC_URL")) or ""
    if not raw.strip():
        return call_base
    return _normalise_base_url(raw)


def _job_id_from_location(location: str) -> str:
    """``http://host/sequenceserver/<job_id>`` or ``/sequenceserver/<job_id>``."""
    path = httpx.URL(location).path
    if path.endswith("/"):
        raise SequenceServerError(
            f"Could not read a job id out of the redirect Location: {location!r}"
        )
    job_id = path.rsplit("/", 1)[-1]
    if not _JOB_ID.fullmatch(job_id):
        raise SequenceServerError(
            f"Could not read a job id out of the redirect Location: {location!r}"
        )
    return job_id


def _normalise_job_id(job_id: str) -> str:
    """Accept a bare id, or the ``/<id>`` path / full URL of a result page."""
    value = str(job_id).strip()
    if "/" in value:
        value = value.rstrip("/").rsplit("/", 1)[-1]
    if not _JOB_ID.fullmatch(value):
        raise SequenceServerError(f"Invalid job id: {job_id!r}")
    return value


class SequenceServerClient:
    """Thin async wrapper around one SequenceServer instance.

    Configuration comes from the constructor, falling back to the environment:

    ``SEQ_SERVER_URL``    base URL including the sub-path
    ``SEQ_SERVER_PUBLIC_URL`` base URL used only to build the links handed
                          back to the caller (defaults to ``SEQ_SERVER_URL``)
    ``SEQ_SERVER_USER``   Basic Auth user (optional)
    ``SEQ_SERVER_PASSWORD`` Basic Auth password (optional)
    ``SEQ_SERVER_TIMEOUT`` per-request timeout in seconds (default 30)
    ``SEQ_SERVER_VERIFY_TLS`` "true" (default) / "false" for self-signed proxies
    """

    def __init__(
        self,
        base_url: str | None = None,
        *,
        public_url: str | None = None,
        username: str | None = None,
        password: str | None = None,
        timeout: float | None = None,
        verify: bool | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = _normalise_base_url(base_url)
        # Links are followed by the person/agent that called this server, not
        # by this server. Under compose the call URL is the container name
        # (http://web:4567/...), which nobody outside the network can open, so
        # the two are configurable separately.
        self.public_url = _public_base_url(public_url, self.base_url)

        user = username if username is not None else os.environ.get("SEQ_SERVER_USER")
        secret = (
            password if password is not None else os.environ.get("SEQ_SERVER_PASSWORD")
        )
        auth = httpx.BasicAuth(user, secret or "") if user else None

        if timeout is None:
            timeout = float(os.environ.get("SEQ_SERVER_TIMEOUT", "30"))
        if verify is None:
            verify = os.environ.get("SEQ_SERVER_VERIFY_TLS", "true").lower() != "false"

        self._auth = auth
        self._timeout = timeout
        # Guards "fetch token + post form": the token is bound to the session
        # cookie, so two coroutines refreshing either one concurrently would
        # desynchronise them and the server answers 500 InvalidCsrfToken.
        self._lock = asyncio.Lock()
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            auth=auth,
            timeout=timeout,
            verify=verify,
            follow_redirects=False,
            transport=transport,
            headers={"Accept": "application/json"},
        )
        self._csrf_token: str | None = None

    # ------------------------------------------------------------------ #
    # plumbing
    # ------------------------------------------------------------------ #

    async def __aenter__(self) -> "SequenceServerClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    def _url(self, path: str = "") -> str:
        return self.base_url + path.lstrip("/")

    def _public(self, path: str = "") -> str:
        return self.public_url + path.lstrip("/")

    def job_url(self, job_id: str) -> str:
        """Human-facing result page."""
        return self._public(_normalise_job_id(job_id))

    def download_url(self, job_id: str, fmt: str) -> str:
        """Download URL for one report format."""
        return self._public(f"download/{_normalise_job_id(job_id)}.{fmt}")

    def _request_error(
        self, response: httpx.Response, action: str, *, hint: str | None = None
    ) -> SequenceServerError:
        body: Any = None
        try:
            body = response.json()
        except ValueError:
            body = None

        title = message = more_info = None
        if isinstance(body, dict):
            title = _plain(body.get("title")) or None
            message = _plain(body.get("message") or body.get("error")) or None
            more_info = _plain(body.get("more_info")) or None
        text = _plain(response.text)[:500] or None

        summary = message or text or f"HTTP {response.status_code}"
        if title:
            summary = f"{title}: {summary}"
        if hint:
            summary = f"{summary} - {hint}"
        return SequenceServerError(
            f"{action} failed (HTTP {response.status_code}): {summary}",
            status_code=response.status_code,
            title=title,
            more_info=more_info,
        )

    async def _csrf(self, *, force: bool = False) -> str:
        """Return the CSRF token, fetching it at most once across coroutines.

        Every ``GET /`` stores a fresh token in a new session cookie, so two
        coroutines refreshing the token at the same time would leave the
        cookie jar and the tokens out of step - the classic way to get a
        ``Rack::Csrf::InvalidCsrfToken`` 500.  The lock makes the fetch
        single-flight: whoever arrives first fetches, the rest reuse it.
        """
        if self._csrf_token and not force:
            return self._csrf_token

        async with self._lock:
            # Another coroutine may have filled it while we waited.
            if self._csrf_token and not force:
                return self._csrf_token
            return await self._fetch_csrf()

    async def _fetch_csrf(self) -> str:
        """``GET /`` and read the token out of it. Caller holds ``_lock``."""
        response = await self._client.get("")
        if response.status_code != 200:
            raise self._request_error(
                response,
                "Fetching the search page for a CSRF token",
                hint=(
                    _SUBPATH_HINT.format(base=self.base_url)
                    if response.status_code in (302, 404)
                    else None
                ),
            )

        match = _CSRF_META.search(response.text)
        if not match:
            raise SequenceServerError(
                "No <meta name=\"_csrf\"> on the search page. Is "
                f"{self.base_url} really a SequenceServer v3 instance? "
                "(It is harmless when the server runs with "
                "SKIP_CSRF_PROTECTION=true, but then the token is not needed "
                "either.)"
            )
        self._csrf_token = match.group(1)
        return self._csrf_token

    # ------------------------------------------------------------------ #
    # API
    # ------------------------------------------------------------------ #

    async def searchdata(self) -> dict[str, Any]:
        """``GET /searchdata.json``: databases, BLAST tasks, advanced options."""
        response = await self._client.get("searchdata.json", headers={"Accept": "application/json"})
        if response.status_code != 200:
            raise self._request_error(response, "GET /searchdata.json")
        return response.json()

    async def submit(
        self,
        fasta: str,
        method: str,
        databases: Sequence[str],
        advanced: str | None = None,
    ) -> str:
        """Queue a BLAST search and return its job id."""
        if method not in ALGORITHMS:
            raise SequenceServerError(
                f"Unsupported mode {method!r}; pick one of {', '.join(ALGORITHMS)} "
                "(BLAST tasks such as megablast go into 'advanced', e.g. '-task megablast')."
            )
        db_list = [str(db) for db in databases if str(db).strip()]
        if not db_list:
            raise SequenceServerError("At least one database id is required.")
        if not fasta.strip():
            raise SequenceServerError("The FASTA query is empty.")

        fields: list[tuple[str, str]] = [
            ("method", method),
            ("sequence", fasta),
            ("advanced", (advanced or "").strip()),
        ]
        # Repeated key: a dict would keep only the last database.
        fields += [("databases[]", db) for db in db_list]

        # httpx only encodes a list of pairs for sync clients, so encode the
        # repeated keys ourselves.
        body = urlencode(fields).encode("utf-8")

        # The token and the cookie it belongs to must travel together, so the
        # whole "fetch token, post form" step is serialised: concurrent
        # run_blast calls from one session otherwise race on the cookie jar.
        # Submitting is fast (the search runs in the background), so the lock
        # costs nothing worth measuring.
        response: httpx.Response | None = None
        async with self._lock:
            token = self._csrf_token or await self._fetch_csrf()
            for attempt in (0, 1):
                response = await self._client.post(
                    "",
                    content=body,
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "X-CSRF-Token": token,
                        "Accept": "application/json",
                    },
                )
                if response.status_code in (302, 303, 307):
                    break
                # A stale token shows up as 400/403/422, or as a 500 naming
                # Rack::Csrf on some setups. Retry once with a fresh one;
                # a plain Input error (422 about the database ids) does not
                # mention CSRF and is raised as is.
                if attempt == 0 and _is_csrf_problem(response):
                    self._csrf_token = None
                    token = await self._fetch_csrf()
                    continue
                raise self._request_error(response, "POST / (submit BLAST job)")

        assert response is not None
        location = response.headers.get("location")
        if not location:
            raise SequenceServerError(
                f"Submit answered HTTP {response.status_code} without a Location header."
            )
        return _job_id_from_location(str(httpx.URL(self.base_url).join(location)))

    async def status(self, job_id: str) -> dict[str, Any]:
        """Poll ``GET /<job_id>.json`` once and describe the job."""
        jid = _normalise_job_id(job_id)
        response = await self._client.get(
            f"{jid}.json", headers={"Accept": "application/json"}
        )

        base = {"job_id": jid, "web_url": self.job_url(jid)}

        if response.status_code == 202:
            return {
                **base,
                "state": "pending",
                "state_detail": "queued or running (SequenceServer reports 202 for both)",
            }
        if response.status_code == 404:
            return {
                **base,
                "state": "not_found",
                "state_detail": (
                    "No such job on this server (wrong id, or the job was "
                    "deleted). If every id looks wrong, check that "
                    "SEQ_SERVER_URL includes the sub-path the app is served "
                    f"under (currently {self.base_url!r})."
                ),
            }
        if response.status_code == 200:
            try:
                report = response.json()
            except ValueError:
                report = {}
            if not isinstance(report, dict):
                report = {}
            if report.get("user_warning") == "LARGE_RESULT":
                return {
                    **base,
                    "state": "completed",
                    "state_detail": (
                        "Result is larger than the server's warning threshold; "
                        "prefer the tabular/XML downloads over the JSON summary."
                    ),
                    "report": report,
                }
            return {**base, "state": "completed", "report": report}

        error = self._request_error(response, f"GET /{jid}.json")
        return {
            **base,
            "state": "failed",
            "error": error.message,
            "title": error.title,
            "more_info": error.more_info,
        }

    async def wait(
        self,
        job_id: str,
        *,
        wait_seconds: float = 0,
        poll_interval: float = 2.0,
    ) -> dict[str, Any]:
        """Poll a job until it leaves ``pending`` or ``wait_seconds`` expires."""
        started = time.monotonic()
        deadline = started + max(0.0, float(wait_seconds))
        interval = max(0.5, float(poll_interval))

        state = await self.status(job_id)
        while state["state"] == "pending":
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(interval, remaining))
            state = await self.status(job_id)

        state["elapsed_seconds"] = round(time.monotonic() - started, 1)
        return state

    async def result(
        self,
        job_id: str,
        formats: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        """Result page URL, download URLs and a small report summary."""
        wanted = list(formats or DEFAULT_RESULT_FORMATS)
        unknown = [fmt for fmt in wanted if fmt not in DOWNLOAD_FORMATS]
        if unknown:
            raise SequenceServerError(
                f"Unknown report format(s) {', '.join(unknown)}; "
                f"supported: {', '.join(DOWNLOAD_FORMATS)}."
            )

        state = await self.status(job_id)
        jid = state["job_id"]
        if state["state"] != "completed":
            return state

        downloads = {fmt: self.download_url(jid, fmt) for fmt in wanted}
        report = state.get("report") or {}
        summary: dict[str, Any] = {
            "program": report.get("program"),
            "program_version": report.get("program_version"),
            "stats": report.get("stats"),
            "databases": [
                db.get("title") or db.get("name")
                for db in report.get("querydb") or []
                if isinstance(db, dict)
            ],
            "n_queries": len(report.get("queries") or []),
        }
        if report.get("user_warning"):
            summary["user_warning"] = report["user_warning"]

        return {
            "job_id": jid,
            "state": "completed",
            "web_url": state["web_url"],
            "downloads": downloads,
            "summary": summary,
        }


_CSRF_STATUSES = (400, 403, 422, 500)


def _is_csrf_problem(response: httpx.Response) -> bool:
    """True for a rejected token, whether Rack answers 4xx or 500."""
    return (
        response.status_code in _CSRF_STATUSES
        and "csrf" in (response.text or "").lower()
    )
