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
        "2026-11-25",
        "test_server_jobs.py",
        "Local HTTP server and worker jobs checked on fixture inputs.",
    ),
}

NEEDS = {
    "serve": _n(SECONDS, scale=" to start; runs until stopped"),
}


run = command_handler("wgsextract_cli.commands.serve", "run")
MCP_TRANSPORTS = ("stdio", "http")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "serve",
        parents=[base_parser],
        help="Serve CLI operations over HTTP/JSON or MCP.",
        description="Serve CLI operations as cancellable jobs with progress and manifests. HTTP/JSON binds to loopback with a per-launch token; --listen enables remote access. --mcp uses stdio or loopback HTTP. Requests are limited to --allow and configured folders.",
    )
    parser.add_argument(
        "--listen",
        metavar="ADDRESS[:PORT]",
        help="HTTP/JSON numeric listen address[:port] (default: server.listen, else 127.0.0.1). Explicit loopback selects local mode and ignores saved server.public_url. Non-loopback exposes the job API, requires token auth and exact server.allowed_hosts; use operator-provided TLS.",
    )
    parser.add_argument(
        "--public-url",
        metavar="ORIGIN",
        help="Advertised HTTP/HTTPS client origin, with its authority in server.allowed_hosts (default: server.public_url). Required for non-loopback; does not change Host validation or configure TLS.",
    )
    parser.add_argument(
        "--port",
        type=int,
        help="Listen port override (server_port or server_mcp_port; otherwise automatic).",
    )
    parser.add_argument(
        "--allow",
        action="append",
        default=[],
        metavar="DIR",
        help="Also let requests read and write inside DIR (repeatable).",
    )
    parser.add_argument(
        "--max-jobs",
        type=int,
        help="Long analysis jobs that run at once (default: config server_max_jobs, else 1). Quick queries never wait.",
    )
    parser.add_argument(
        "--max-downloads",
        type=int,
        help="Concurrent downloads (server_max_downloads; default 3).",
    )
    parser.add_argument(
        "--mcp",
        action="store_true",
        help="Use MCP instead of HTTP/JSON (stdio by default).",
    )
    parser.add_argument(
        "--mcp-transport",
        choices=MCP_TRANSPORTS,
        help="MCP transport; implies --mcp (server_mcp_transport, else stdio). HTTP needs mcp and binds to loopback.",
    )
    parser.add_argument(
        "--allow-jobs",
        action="store_true",
        help="Allow MCP jobs that write files or settings; otherwise queries only.",
    )
    parser.add_argument(
        "--allow-destructive",
        action="store_true",
        help="Also run requests that delete data a command didn't make: bam unindex, sample unset, vep delete and the ref installers' --delete.",
    )
    parser.add_argument(
        "--ready-json",
        action="store_true",
        help='Once listening, print the address and token as one JSON line on stdout ({"url": ..., "token": ..., "pid": ...}), for a program that starts the server itself. Not for MCP over stdio.',
    )
    parser.add_argument(
        "--openapi",
        action="store_true",
        help="Print the HTTP API's OpenAPI document and exit.",
    )
    parser.set_defaults(func=run)
