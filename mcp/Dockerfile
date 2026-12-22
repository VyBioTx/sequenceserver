# Standalone MCP server for SequenceServer, served over Streamable HTTP.
# PYTHON_IMAGE is only a knob for mirrors / offline hosts; the default is the
# plain official slim image.
ARG PYTHON_IMAGE=docker.io/library/python:3.12-slim
FROM ${PYTHON_IMAGE}

LABEL Description="MCP server for SequenceServer (Streamable HTTP, stdio available)"

ENV PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    SEQ_MCP_TRANSPORT=http \
    SEQ_MCP_HOST=0.0.0.0 \
    SEQ_MCP_PORT=8000 \
    SEQ_MCP_PATH=/mcp

WORKDIR /app

# Dependencies come from pyproject.toml (httpx + mcp SDK, which brings uvicorn).
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install .

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-m", "sequenceserver_mcp.healthcheck"]

# stdio is still available: docker run -i --rm -e SEQ_MCP_TRANSPORT=stdio ...
CMD ["sequenceserver-mcp"]
