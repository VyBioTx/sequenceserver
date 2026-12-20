"""MCP server (stdio) for a SequenceServer instance.

Three tools, matching what the web UI does in a browser:

    run_blast        queue a BLAST search, returns the job id
    get_job_status   poll one job
    get_job_result   result page + download links once a job is done

Configuration is read from the environment, see README.md.
"""

from __future__ import annotations

import os
import sys
from typing import Any, Sequence

import httpx
from mcp.server.fastmcp import FastMCP

from .client import (
    DEFAULT_RESULT_FORMATS,
    SequenceServerClient,
    SequenceServerError,
)

mcp = FastMCP(
    "sequenceserver",
    instructions=(
        "Runs BLAST searches on a SequenceServer instance. Typical flow: "
        "run_blast(...) -> get_job_status(job_id) until state is 'completed' -> "
        "get_job_result(job_id) for the result page and download links. "
        "Database ids come from the server's search page; an unknown id in "
        "run_blast makes the server answer with the list of valid ids."
    ),
)

# Swappable so tests can inject a client; the process keeps one client (and
# therefore one CSRF token / cookie session) for its lifetime.
_client: SequenceServerClient | None = None


def get_client() -> SequenceServerClient:
    global _client
    if _client is None:
        _client = SequenceServerClient()
    return _client


def set_client(client: SequenceServerClient | None) -> None:
    """Replace the shared client (used by tests)."""
    global _client
    _client = client


def _read_fasta(fasta: str) -> str:
    """Accept FASTA text, or a path to a file holding it."""
    text = fasta or ""
    looks_like_sequence = text.lstrip().startswith(">") or "\n>" in text
    if not looks_like_sequence and len(text) < 4096:
        candidate = os.path.expanduser(text.strip())
        if candidate and os.path.isfile(candidate):
            with open(candidate, encoding="utf-8") as handle:
                return handle.read()
    return text


def _failure(exc: Exception) -> dict[str, Any]:
    """Turn any client-side failure into the tools' ``state=error`` shape.

    ``SequenceServerError`` carries the server's own message; an
    ``httpx.HTTPError`` means the server could not be reached at all (DNS,
    connect, read timeout, TLS), which callers should see the same way
    instead of as an MCP-level exception.
    """
    if isinstance(exc, SequenceServerError):
        payload: dict[str, Any] = {"state": "error", "error": exc.message}
        if exc.title:
            payload["title"] = exc.title
        if exc.more_info:
            payload["more_info"] = exc.more_info
        return payload

    return {
        "state": "error",
        "error": f"{type(exc).__name__}: {exc}",
        "hint": (
            "Could not reach the SequenceServer - check SEQ_SERVER_URL "
            "(including the sub-path), network reachability and, for HTTPS, "
            "SEQ_SERVER_VERIFY_TLS."
        ),
    }


# Errors the tools translate into state=error instead of letting them escape.
_CLIENT_ERRORS = (SequenceServerError, httpx.HTTPError)


@mcp.tool()
async def run_blast(
    fasta: str,
    mode: str,
    databases: Sequence[str],
    advanced: str | None = None,
    wait_seconds: int = 0,
) -> dict[str, Any]:
    """Submit a BLAST search and return its job id.

    Args:
        fasta: Query sequence as FASTA text, or a path to a local FASTA file.
        mode: BLAST program: blastn, blastp, blastx, tblastn or tblastx.
        databases: One or more database ids from the server's search page
            (e.g. the `id` values in /searchdata.json).
        advanced: Extra BLAST+ options, space separated, e.g.
            "-task megablast -evalue 1e-10 -max_target_seqs 50".
        wait_seconds: Optional. Poll for up to this many seconds after
            submitting, so short searches come back already finished.

    Returns a dict with job_id, state (pending/completed/failed), web_url and,
    when the search already finished, its report summary.
    """
    client = get_client()
    try:
        job_id = await client.submit(
            _read_fasta(fasta), mode, list(databases), advanced
        )
    except _CLIENT_ERRORS as exc:
        return _failure(exc)

    try:
        state = await client.wait(job_id, wait_seconds=wait_seconds)
    except _CLIENT_ERRORS as exc:
        # The job exists; keep its id so the caller can still poll it.
        payload = _failure(exc)
        payload["job_id"] = job_id
        return payload

    payload: dict[str, Any] = {
        "job_id": state["job_id"],
        "state": state["state"],
        "web_url": state["web_url"],
    }
    if state["state"] == "completed":
        try:
            payload["summary"] = (await client.result(state["job_id"]))["summary"]
        except _CLIENT_ERRORS as exc:
            # The search itself succeeded; only the summary fetch failed.
            payload["summary_error"] = _failure(exc)["error"]
    elif state["state"] == "failed":
        payload["error"] = state.get("error") or "BLAST job failed"
        if state.get("title"):
            payload["title"] = state["title"]
        if state.get("more_info"):
            payload["more_info"] = state["more_info"]
    return payload


@mcp.tool()
async def get_job_status(job_id: str, wait_seconds: int = 0) -> dict[str, Any]:
    """Check whether a BLAST job is still running, finished or failed.

    Args:
        job_id: Job id returned by run_blast (or the /<job_id> result URL).
        wait_seconds: Optional. Keep polling for up to this many seconds
            before answering.

    Returns a dict whose `state` is one of: pending (queued or running -
    SequenceServer does not distinguish the two over HTTP), completed,
    failed, not_found.
    """
    client = get_client()
    try:
        state = await client.wait(job_id, wait_seconds=wait_seconds)
    except _CLIENT_ERRORS as exc:
        return _failure(exc)

    payload = {
        key: state[key]
        for key in ("job_id", "state", "state_detail", "web_url", "elapsed_seconds")
        if key in state
    }
    if state["state"] == "completed":
        report = state.get("report") or {}
        payload["summary"] = {
            "program": report.get("program"),
            "program_version": report.get("program_version"),
            "stats": report.get("stats"),
            "n_queries": len(report.get("queries") or []),
        }
    elif state["state"] == "failed":
        payload["error"] = state.get("error")
        if state.get("title"):
            payload["title"] = state["title"]
        if state.get("more_info"):
            payload["more_info"] = state["more_info"]
    return payload


@mcp.tool()
async def get_job_result(
    job_id: str,
    formats: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Result page URL and download links for a finished BLAST job.

    Args:
        job_id: Job id returned by run_blast.
        formats: Optional download formats to include. Defaults to
            xml, std_tsv, full_tsv, pairwise and csv. Available:
            xml, std_tsv, full_tsv, pairwise, csv, qa, qa_no_identity, fqa,
            fqa_no_identity, asn_text, archive.

    If the job is not finished yet the answer carries its current state
    instead of links, so the caller can poll again with get_job_status.
    """
    client = get_client()
    try:
        return await client.result(job_id, formats or DEFAULT_RESULT_FORMATS)
    except _CLIENT_ERRORS as exc:
        return _failure(exc)


def main() -> None:
    """Console entry point: speak MCP over stdio."""
    try:
        mcp.run()
    except KeyboardInterrupt:  # pragma: no cover - interactive stop
        sys.exit(130)


if __name__ == "__main__":
    main()
