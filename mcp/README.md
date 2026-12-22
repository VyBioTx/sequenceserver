# SequenceServer MCP server

Small MCP (Model Context Protocol) server that lets an AI client drive a
running SequenceServer instance: submit BLAST searches, poll them and collect
result links. It is a separate process that only talks HTTP to SequenceServer,
so nothing in the Ruby app has to change - it works against this fork and
against a stock SequenceServer 3.x instance.

Three tools:

| tool | what it does |
|---|---|
| `run_blast(fasta, mode, databases, advanced?, wait_seconds?)` | queue a search, returns `job_id` (and the finished summary when `wait_seconds` covers it) |
| `get_job_status(job_id, wait_seconds?)` | `pending` / `completed` / `failed` / `not_found` |
| `get_job_result(job_id, formats?)` | result page URL + download URLs per format + a small summary |

Two transports, one server:

| transport | when |
|---|---|
| `stdio` (default) | a local MCP client (Claude Desktop, Cursor, opencode...) launches the process itself |
| `http` (Streamable HTTP) | the server runs as a service and clients connect to a URL; this is what `compose.yaml` deploys |

One server process keeps one HTTP session against SequenceServer (a CSRF token
bound to its session cookie, refreshed when the server drops the session).
Concurrent tool calls share that session, so the "fetch token + post form"
step is serialised inside the server; the BLAST searches themselves still run
in parallel on SequenceServer.

## Requirements

- Python 3.10+ and [pixi](https://pixi.sh); everything else is declared in
  `pixi.toml` / `pyproject.toml`.
- A reachable SequenceServer instance. This repo's `compose.yaml` serves one at
  `http://<host>:4567/sequenceserver`.

## Install

```bash
cd mcp
pixi install
```

## Configure

All configuration is environment variables:

| variable | default | meaning |
|---|---|---|
| `SEQ_SERVER_URL` | `http://localhost:4567/sequenceserver` | Base URL **including the sub-path**. Trailing slash optional. |
| `SEQ_SERVER_PUBLIC_URL` | falls back to `SEQ_SERVER_URL` | Base URL used **only** to build `web_url` and download links, i.e. the address the caller can open. Set it when this server reaches SequenceServer by a name the caller cannot (compose: `http://web:4567/sequenceserver`) |
| `SEQ_SERVER_USER` | - | Basic Auth user (set when a reverse proxy protects the instance) |
| `SEQ_SERVER_PASSWORD` | - | Basic Auth password |
| `SEQ_SERVER_TIMEOUT` | `30` | Per-request HTTP timeout, seconds |
| `SEQ_SERVER_VERIFY_TLS` | `true` | Set `false` for a self-signed HTTPS proxy |
| `SEQ_MCP_TRANSPORT` | `stdio` | `stdio` or `http` (Streamable HTTP) |
| `SEQ_MCP_HOST` | `0.0.0.0` | HTTP only: bind address |
| `SEQ_MCP_PORT` | `8000` | HTTP only: bind port |
| `SEQ_MCP_PATH` | `/mcp` | HTTP only: endpoint path |
| `SEQ_MCP_AUTH_TOKEN` | - | HTTP only: if set, every request needs `Authorization: Bearer <token>` |

The sub-path matters: `SEQ_SERVER_URL=http://host:4567` would post to `/`, not
to `/sequenceserver/`.

## Run: stdio (local client)

```bash
cd mcp
SEQ_SERVER_URL=http://192.168.16.36:4567/sequenceserver pixi run start
```

The process speaks MCP on stdin/stdout, so normally you let your MCP client
launch it. Example client config:

```json
{
  "mcpServers": {
    "sequenceserver": {
      "command": "pixi",
      "args": ["run", "--manifest-path", "/absolute/path/to/sequenceserver/mcp/pixi.toml", "start"],
      "env": {
        "SEQ_SERVER_URL": "http://192.168.16.36:4567/sequenceserver"
      }
    }
  }
}
```

Replace `--manifest-path` with the absolute path of `mcp/pixi.toml` on the
machine running the client. Add `SEQ_SERVER_USER` / `SEQ_SERVER_PASSWORD` to
`env` only when a reverse proxy in front of SequenceServer asks for Basic Auth;
leave them out otherwise - a placeholder value would be sent as real
credentials.

## Run: HTTP, as a service

```bash
cd mcp
pixi run start-http      # = SEQ_MCP_TRANSPORT=http pixi run start
```

or with Docker:

```bash
cd mcp
docker build -t sequenceserver-mcp:local .
docker run -d --name sequenceserver-mcp -p 8000:8000 \
  -e SEQ_SERVER_URL=http://192.168.16.36:4567/sequenceserver \
  sequenceserver-mcp:local
```

The image is built on `python:3.12-slim`; on a host that cannot reach Docker
Hub, point it at a local mirror or copy with
`docker build --build-arg PYTHON_IMAGE=<your python:3.12-slim tag> .`.

The endpoint is `http://<host>:8000/mcp`, and the container health check
probes that same path (`python -m sequenceserver_mcp.healthcheck`; any HTTP
answer, including a 401, counts as healthy).

Client config for the HTTP transport - the client connects to the URL instead
of spawning a process:

```json
{
  "mcpServers": {
    "sequenceserver": {
      "type": "http",
      "url": "http://192.168.16.36:8000/mcp",
      "headers": { "Authorization": "Bearer <SEQ_MCP_AUTH_TOKEN>" }
    }
  }
}
```

Drop the `headers` block when `SEQ_MCP_AUTH_TOKEN` is not set on the server.

### With `compose.yaml`

`compose.yaml` in the repo root already has an `mcp` service: it builds
`mcp/Dockerfile`, waits for `web` to be healthy, talks to it over the compose
network (`SEQ_SERVER_URL=http://web:4567/sequenceserver`), maps port 8000 and
restarts unless stopped:

```bash
docker compose up -d mcp          # web must be up (or: docker compose up -d)
curl -i http://127.0.0.1:8000/mcp # 400/406 = up; 401 = up, token required
```

To require a token there, uncomment `SEQ_MCP_AUTH_TOKEN` in the service's
`environment` and send the same value from the client.

Because the call URL there is the container name, the links the tools return
would be unreachable from a browser on the LAN. The service therefore also
sets `SEQ_SERVER_PUBLIC_URL` (default
`http://192.168.16.36:4567/sequenceserver` in this repo) - change it to the
host address clients actually use, either by editing `compose.yaml` or with
`SEQ_SERVER_PUBLIC_URL=... docker compose up -d mcp`.

### Security: the HTTP endpoint is open by default

SequenceServer has no authentication of its own, and neither does the MCP
endpoint unless you set `SEQ_MCP_AUTH_TOKEN`. On a LAN that means anyone who
reaches `http://<host>:8000/mcp` can submit BLAST searches and read their
results - the same exposure the web UI already has, with one more port.

- Set `SEQ_MCP_AUTH_TOKEN` (a long random string) and send it as
  `Authorization: Bearer ...`. A missing or wrong token gets `401` with
  `WWW-Authenticate: Bearer`.
- Binding anything other than loopback (`0.0.0.0`, the default, and what
  `compose.yaml` does) also turns off the SDK's Host allowlist, so there is no
  DNS-rebinding protection left: the exposure is exactly "whoever can reach
  that port".
- Or do not publish the port at all (`"127.0.0.1:8000:8000"` in
  `compose.yaml`) and reach it over an SSH tunnel or a private network.
- The token is a shared secret compared per request; it is not per-user, not
  revocable per client, and it travels in clear text over plain HTTP. Put TLS
  in front if the network is not trusted.

### Picking a transport

- Local, single-user client: `stdio`. No port, nothing to authenticate, the
  client owns the process lifetime.
- Shared/always-on: `http`, ideally with `SEQ_MCP_AUTH_TOKEN`, so several
  clients (and several machines) can use one server without each installing
  Python.
- A `stdio` client cannot talk to the HTTP endpoint and vice versa; it is the
  same tools either way, so moving between them is only a config change.

## Using the tools

Database ids are the `id` fields of `GET <base>/searchdata.json` (the search
page's checkboxes use the same ids). You do not have to look them up first if
you are unsure: passing a wrong id makes SequenceServer reject the submission
and its message lists the valid ids, which the tool returns verbatim.

Typical session:

```text
run_blast(fasta=">q1\nACGT...\n", mode="blastn", databases=["fe8da2fb..."],
          advanced="-task megablast -evalue 1e-10", wait_seconds=60)
  -> {"job_id": "f2dc9db4-...", "state": "pending", "web_url": ".../f2dc9db4-..."}

get_job_status("f2dc9db4-...", wait_seconds=120)
  -> {"state": "completed", "summary": {"program": "blastn", ...}}

get_job_result("f2dc9db4-...")
  -> {"web_url": ".../f2dc9db4-...",
      "downloads": {"xml": ".../download/f2dc9db4-....xml", "std_tsv": "...", ...}}
```

`mode` is the BLAST program (`blastn`, `blastp`, `blastx`, `tblastn`,
`tblastx`). BLAST *tasks* such as `megablast`, and any other BLAST+ switch,
belong in `advanced` as a command-line fragment (`-task megablast -evalue 1e-5`).

`get_job_result` formats: `xml`, `std_tsv`, `full_tsv`, `pairwise`, `csv`,
`qa`, `qa_no_identity`, `fqa`, `fqa_no_identity`, `asn_text`, `archive`
(default: `xml`, `std_tsv`, `full_tsv`, `pairwise`, `csv`).

## Tests

```bash
cd mcp
pixi run test        # unit tests, httpx mocked, no network
pixi run test-e2e    # against a live instance, skipped unless SEQ_SERVER_URL is set
```

The E2E suite submits real searches, waits for them, downloads reports and
checks that a doomed search (blastp against a nucleotide database) is reported
as `failed`:

```bash
SEQ_SERVER_URL=http://192.168.16.36:4567/sequenceserver pixi run test-e2e
```

## How it talks to SequenceServer

These are the behaviours the client depends on, all read from
`lib/sequenceserver/routes.rb` and confirmed against a live v3.2.0 instance:

- **CSRF.** v3 enables `Rack::Csrf` for every POST except `/cloud_share`. The
  client first `GET`s the search page, keeps the session cookie it sets and
  sends the `<meta name="_csrf">` token back in the `X-CSRF-Token` header. The
  token belongs to that cookie, so fetching it is single-flight (an
  `asyncio.Lock`) and submitting is serialised per session - otherwise
  parallel `run_blast` calls leave the cookie jar and the token out of step
  and the server answers 500 `Rack::Csrf::InvalidCsrfToken`. A rejected token
  (`400`/`403`/`422`, or a `500` naming Rack::Csrf) is retried once against a
  fresh token. `SKIP_CSRF_PROTECTION=true` on the server needs no client
  change.
- **Submission.** `POST <base>/` is a form post with `method`, `sequence`,
  `advanced` and one repeated `databases[]` field per database. The answer is a
  `303` whose `Location` is the job page; the job id is its last path segment.
- **Polling.** `GET <base>/<job_id>.json` answers `202` while queued or running
  and `200` with the report JSON when done. Redirects are not followed, so the
  `Location`/status codes are seen as they are.
- **Failure.** A search that dies inside BLAST+ answers `422` with a JSON error
  body (`title`, `message`, `more_info`); the tool surfaces that as state
  `failed`. Upstream only produces that error when the report page is polled,
  which is why `get_job_status` is the place failures appear.
- **Downloads.** `GET <base>/download/<job_id>.<format>` for the formats listed
  in `BLAST::OUTFMT`.

## Known limitations

- **Queued vs running is not distinguishable.** SequenceServer answers `202`
  for both, so `pending` covers both; `state_detail` says so. Use
  `wait_seconds` to wait for a terminal state instead.
- **No hit-level data.** The tools return links and a summary (program,
  version, database titles, stats, query count), not alignments. Fetch `xml`
  or `std_tsv` for the hits; `full_tsv` is very wide by design.
- **Polling only.** The app has no webhook or streaming endpoint, so a long
  search needs repeated `get_job_status` calls. `wait_seconds` blocks a single
  call, nothing else.
- **No database listing tool.** Not in scope; use `GET <base>/searchdata.json`
  or trigger the id list through a rejected submission.
- **Single instance per process.** One URL, one HTTP session; run several
  server processes for several instances.
- **Version coupling.** Tested against SequenceServer 3.2.0 (`/sequenceserver`
  sub-path deployment). There is no OpenAPI and no version check; an upstream
  route change is only noticed at request time.
- **Uploads are text.** `fasta` is FASTA text or a path on the machine running
  the MCP server; very large query files go through the form post as-is.
- **Auth.** Self-hosted SequenceServer has no built-in authentication; Basic
  Auth here only covers a proxy in front of it.
