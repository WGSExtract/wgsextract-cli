from __future__ import annotations

import argparse

from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._certification import tested
from wgsextract_cli.commands._command_needs import (
    SECONDS,
    _n,
)

CERTIFICATION = {
    "serve": tested(
        "2026-12-12",
        "test_serve_go_engine.py",
        "Native Go wgsextractd HTTP/MCP server and Python worker jobs checked on fixture inputs.",
    ),
}

NEEDS = {
    "serve": _n(SECONDS, scale=" to start; runs until stopped"),
}


run = command_handler("wgsextract_cli.commands.serve", "run")
MCP_TRANSPORTS = ("http",)


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "serve",
        parents=[base_parser],
        help="Serve CLI operations over HTTP/JSON or MCP via wgsextractd.",
        description="Launch the native wgsextractd server to expose CLI operations over loopback HTTP/JSON or streamable HTTP MCP. Saves a fresh bearer token in the discovery file on each launch. Requests are limited to allowed folders. See docs/server.md.",
    )
    parser.add_argument(
        "--listen",
        metavar="ADDRESS[:PORT]",
        help="HTTP/JSON loopback numeric address[:port] (server.listen; 127.0.0.1 or [::1]).",
    )
    parser.add_argument(
        "--port",
        type=int,
        help="Override the listen port (server_port or server_mcp_port).",
    )
    parser.add_argument(
        "--allow",
        action="append",
        default=[],
        metavar="DIR",
        help="Allow access inside DIR (repeatable).",
    )
    parser.add_argument(
        "--max-jobs",
        type=int,
        help="Concurrent analysis jobs (server_max_jobs); quick queries never wait.",
    )
    parser.add_argument(
        "--max-downloads",
        type=int,
        help="Concurrent downloads (server_max_downloads).",
    )
    parser.add_argument(
        "--job-history-min-jobs",
        type=int,
        metavar="COUNT",
        help="Keep at least this many finished HTTP jobs with their logs (default: server_job_history_min_jobs, else 100).",
    )
    parser.add_argument(
        "--job-history-max-bytes",
        type=int,
        metavar="BYTES",
        help="Soft limit for saved HTTP job history (default: server_job_history_max_bytes, else 64 MiB).",
    )
    parser.add_argument(
        "--mcp",
        action="store_true",
        help="Serve MCP over streamable HTTP instead of the HTTP/JSON API.",
    )
    parser.add_argument(
        "--mcp-transport",
        choices=MCP_TRANSPORTS,
        help="Implies --mcp (streamable HTTP on loopback).",
    )
    parser.add_argument(
        "--allow-jobs",
        action="store_true",
        help="Allow MCP writes; otherwise queries only.",
    )
    parser.add_argument(
        "--allow-destructive",
        action="store_true",
        help="Allow jobs that delete existing user data; see docs/server.md.",
    )
    parser.add_argument(
        "--ready-json",
        action="store_true",
        help="Print one JSON line (url, token, pid) on startup.",
    )
    parser.add_argument(
        "--openapi",
        action="store_true",
        help="Print HTTP API OpenAPI JSON and exit.",
    )
    parser.set_defaults(func=run)
