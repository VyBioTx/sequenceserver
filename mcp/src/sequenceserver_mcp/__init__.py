"""MCP server exposing a SequenceServer instance's HTTP API as tools."""

from .client import (
    ALGORITHMS,
    DEFAULT_BASE_URL,
    DOWNLOAD_FORMATS,
    SequenceServerClient,
    SequenceServerError,
)

__all__ = [
    "ALGORITHMS",
    "DEFAULT_BASE_URL",
    "DOWNLOAD_FORMATS",
    "SequenceServerClient",
    "SequenceServerError",
]

__version__ = "0.1.0"
