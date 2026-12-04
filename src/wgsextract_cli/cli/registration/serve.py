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
        help="Serve the WGS Extract API to local apps and AI agents, over HTTP/JSON or MCP.",
        description="Run the same operations as the CLI (info, vcf snp, ...) for other programs: as an HTTP/JSON API on loopback by default with a per-launch token (explicit --listen for remote access), or as an MCP server (--mcp) on stdio or on 127.0.0.1 over streamable HTTP. Operations run as background jobs with progress, cancelling and result manifests. Requests may only name files inside the folders you allow: --allow, config server_allowed_paths, mygenomes_library, reference_library, reference_genome_library and output_directory.",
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
        help="Listen port; overrides any port in server.listen or --listen (default: config server_port, or server_mcp_port for MCP over HTTP, else any free port).",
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
        help="Long jobs that run at once; others wait in a queue (default: config server_max_jobs, else 1). Quick queries never wait.",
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
        help="Speak the Model Context Protocol instead of the HTTP/JSON API: on stdin/stdout, or over HTTP with --mcp-transport http.",
    )
    parser.add_argument(
        "--mcp-transport",
        choices=MCP_TRANSPORTS,
        help="How --mcp is spoken (implies --mcp): stdio, or http for streamable HTTP on 127.0.0.1 with a per-launch token, which needs the optional 'mcp' package (default: config server_mcp_transport, else stdio).",
    )
    parser.add_argument(
        "--allow-jobs",
        action="store_true",
        help="With --mcp, also offer the operations that write files or change a sample's settings, not just the read-only queries.",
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
