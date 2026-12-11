"""``wgsextract serve``: the typed API as a local HTTP/JSON server, or as an MCP
server on stdio or streamable HTTP (``--mcp``). See docs/server.md."""

from __future__ import annotations

import argparse
import logging
import os
import secrets
import sys
import tempfile
from collections.abc import Iterable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.cli.registration.serve import register as register
from wgsextract_cli.core.config import (
    get_config_path,
    mygenomes_library,
    settings,
    typed_settings,
)
from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.results import json_mode
from wgsextract_cli.core.users_workspace import users_workspace
from wgsextract_cli.core.utils import UsageError, WGSExtractError

if TYPE_CHECKING:
    from wgsextract_cli.server.jobs import JobManager
    from wgsextract_cli.server.operations import PathGuard


MCP_TRANSPORTS = ("stdio", "http")
# Brief retry for state/server/jobs/owner.guard so startup tolerates a
# concurrent CLI migration finishing its short jobs-folder pass.
_OWNER_LOCK_RETRY_SECONDS = 2.0


def _explicit_roots(extra: Iterable[str]) -> list[Path]:
    configured = settings.get("server_allowed_paths") or []
    if isinstance(configured, str):
        configured = [configured]
    roots = [Path(os.path.expanduser(root)) for root in (*extra, *configured)]
    for root in roots:
        if is_network_path(str(root)):
            raise UsageError(
                "Allowed folders must be local paths, not network or device paths."
            )
        if not root.is_dir():
            raise UsageError(f"Allowed folder {root} doesn't exist.")
    return roots


def _configured_mygenomes_root() -> Path | None:
    """The configured My Genomes folder when it is a valid local workspace root."""
    value = mygenomes_library()
    if not value:
        return None
    root = Path(os.path.expanduser(str(value)))
    if is_network_path(str(root)):
        return None
    workspace = users_workspace()
    if root.is_dir() or (workspace and _uncreated_workspace_root(root, workspace)):
        return root
    return None


def _configured_roots() -> list[Path]:
    """Data folders that operations can use, but that clients can't browse."""
    configured_roots = {
        "mygenomes_library": mygenomes_library(),
        "reference_library": settings.get("reference_library"),
        "reference_genome_library": settings.get("reference_genome_library"),
        "output_directory": settings.get("output_directory"),
    }
    roots: list[Path] = []
    for key, value in configured_roots.items():
        if not value:
            continue
        root = Path(os.path.expanduser(str(value)))
        if is_network_path(str(root)):
            continue
        workspace = None
        if key == "mygenomes_library":
            workspace = users_workspace()
        elif key in {"reference_library", "reference_genome_library"}:
            workspace = get_config_path().parent
        if root.is_dir() or (workspace and _uncreated_workspace_root(root, workspace)):
            roots.append(root)
        else:
            logging.warning(f"Not allowing {key} {root}: it doesn't exist.")
    return roots


def _uncreated_workspace_root(root: Path, workspace: Path) -> bool:
    # A fresh workspace can create these explicitly without restarting the server.
    # Don't authorize a missing external mount or allow the whole workspace.
    if not root.is_absolute() or not root.is_relative_to(workspace):
        return False
    try:
        workspace = workspace.resolve(strict=True)
        name = root.resolve()
        return (
            name != workspace and name.is_relative_to(workspace) and not root.exists()
        )
    except (OSError, RuntimeError, ValueError):
        return False


def _option_int(
    value: int | None, configured: int, flag: str, low: int, high: int | None = None
) -> int:
    """``flag``'s value, else the setting, whose range config loading checked."""
    if value is None:
        return configured
    if value < low or (high is not None and value > high):
        raise UsageError(f"{flag} is out of range: {value}.")
    return value


def run(args: argparse.Namespace) -> None:
    try:
        _run(args)
    except WGSExtractError as e:
        # The program waiting for the ready line learns why it won't come.
        if args.ready_json and not json_mode():
            import json

            print(json.dumps({"error": {"message": str(e)}}), flush=True)
        raise


def _run(args: argparse.Namespace) -> None:
    from wgsextract_cli.core.last_run import state_directory
    from wgsextract_cli.core.settings_schema import MAX_JOB_HISTORY_VALUE
    from wgsextract_cli.core.workspace_activity import bound_workspace_release
    from wgsextract_cli.server.job_history import JobHistoryPolicy
    from wgsextract_cli.server.jobs import JobManager

    if args.openapi:
        import json

        from wgsextract_cli.server.http_api import openapi_document

        sys.stdout.write(json.dumps(openapi_document(), indent=1) + "\n")
        return
    transport = _mcp_transport(args)
    if args.allow_jobs and not transport:
        raise UsageError("--allow-jobs is for --mcp; HTTP clients may run any job.")
    if transport == "stdio" and (json_mode() or args.ready_json):
        flag = "--json" if json_mode() else "--ready-json"
        raise UsageError(f"--mcp uses stdout for the protocol; drop {flag}.")
    if args.ready_json and json_mode():
        raise UsageError("--ready-json and --json both use stdout; pick one.")
    if transport == "http":
        from wgsextract_cli.server.mcp_http import require_sdk

        require_sdk()
    configured = typed_settings()
    if transport and (args.listen or args.public_url):
        raise UsageError(
            "--listen and --public-url are for the HTTP/JSON API, not MCP."
        )
    port = _option_int(
        args.port,
        configured.server_mcp_port if transport == "http" else configured.server_port,
        "--port",
        0,
        65535,
    )
    max_jobs = _option_int(args.max_jobs, configured.server_max_jobs, "--max-jobs", 1)
    max_downloads = _option_int(
        args.max_downloads, configured.server_max_downloads, "--max-downloads", 1
    )
    if transport and (
        args.job_history_min_jobs is not None or args.job_history_max_bytes is not None
    ):
        raise UsageError(
            "Job history overrides are for the persistent HTTP/JSON API, not MCP."
        )
    history_policy = JobHistoryPolicy(
        min_jobs=_option_int(
            args.job_history_min_jobs,
            configured.server_job_history_min_jobs,
            "--job-history-min-jobs",
            0,
            MAX_JOB_HISTORY_VALUE,
        ),
        max_bytes=_option_int(
            args.job_history_max_bytes,
            configured.server_job_history_max_bytes,
            "--job-history-max-bytes",
            0,
            MAX_JOB_HISTORY_VALUE,
        ),
    )

    from wgsextract_cli.server.operations import PathGuard

    explicit_roots = _explicit_roots(args.allow)
    mygenomes_root = _configured_mygenomes_root()
    roots = explicit_roots + _configured_roots()
    guard = PathGuard(
        roots,
        allow_destructive=args.allow_destructive,
        catalog_root=mygenomes_root,
    )
    if not guard.roots:
        logging.warning(
            "No folders are allowed, so requests can't name any file. Pass "
            "--allow DIR or set server_allowed_paths in config.toml."
        )
    state = state_directory() / "server"
    # The HTTP server keeps its jobs across restarts. Each MCP session (one per
    # agent conversation, several may run at once) has its own, removed when
    # it ends: the outputs and their manifests stay where the jobs saved them.
    jobs = (
        Path(tempfile.mkdtemp(prefix="mcp-", dir=_made(state)))
        if transport
        else state / "jobs"
    )
    from wgsextract_cli.core.command_migration import ensure_migrated
    from wgsextract_cli.core.execution_context import current
    from wgsextract_cli.core.network_policy import network_mode

    # Read-only MCP sessions must not write to disk (see docs/server.md).
    if not (transport and not args.allow_jobs):
        try:
            ensure_migrated(extra_roots=explicit_roots)
        except Exception as exc:
            logging.warning(
                "Command-name migration failed; continuing startup "
                "(run 'wgsextract mygenomes migrate' to retry): %s",
                exc,
            )

    discovery = state / ("mcp.json" if transport == "http" else "server.json")
    default_outdir = configured.output_directory
    # Resolve the local config default before it becomes a job path field.
    if (
        default_outdir
        and "\0" not in default_outdir
        and not is_network_path(default_outdir)
        and os.path.isabs(default_outdir)
    ):
        default_outdir = os.path.realpath(default_outdir)
    manager = JobManager(
        jobs,
        config_path=get_config_path(),
        max_jobs=max_jobs,
        max_downloads=max_downloads,
        history_policy=history_policy,
        debug=bool(getattr(args, "debug", False)),
        # A read-only MCP session saves nothing, whatever config.toml says.
        card=False
        if transport and not args.allow_jobs
        else getattr(args, "card", None),
        default_outdir=default_outdir,
        # As given: a worker allows a symlinked root as written, as here.
        allowed=roots,
        catalog_root=mygenomes_root,
        network=network_mode(),
        allow_large_download=current().allow_large_download,
        ephemeral=bool(transport),
        remove_discovery=partial(_remove_discovery, discovery)
        if transport != "stdio"
        else None,
        owner_lock_timeout=0.0 if transport else _OWNER_LOCK_RETRY_SECONDS,
    )
    try:
        if transport == "stdio":
            _serve_mcp(manager, guard, allow_jobs=args.allow_jobs)
        elif transport == "http":
            _serve_mcp_http(
                manager,
                guard,
                port,
                discovery,
                allow_jobs=args.allow_jobs,
                ready_json=args.ready_json,
            )
        else:
            _serve_http(
                manager,
                guard,
                port,
                discovery,
                ready_json=args.ready_json,
                desktop_launch=getattr(args, "desktop_launch", False),
                browse_guard=PathGuard(explicit_roots),
                mygenomes_root=mygenomes_root,
                listen=args.listen or configured.server.listen,
                explicit_port=args.port is not None,
                public_url=args.public_url
                if args.public_url is not None
                else configured.server.public_url,
                ignore_saved_public_url=args.listen is not None
                and args.public_url is None,
            )
    finally:
        bound_workspace_release(manager.begin_shutdown())
        manager.shutdown()


def _mcp_transport(args: argparse.Namespace) -> str | None:
    """stdio or http for MCP, or None for the HTTP/JSON API."""
    if not (args.mcp or args.mcp_transport):
        return None
    return str(args.mcp_transport or typed_settings().server_mcp_transport)


def _made(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _serve_mcp(manager: JobManager, guard: PathGuard, *, allow_jobs: bool) -> None:
    from wgsextract_cli.core import stop
    from wgsextract_cli.server.mcp_server import McpServer

    logging.info(
        "WGS Extract MCP server on stdio"
        + (" (jobs allowed)" if allow_jobs else " (read-only queries)")
    )
    server = McpServer(manager, guard, allow_jobs=allow_jobs)

    def serve() -> None:
        # A blocked transport must not hold CPython's global stdin buffer.
        with os.fdopen(os.dup(sys.stdin.fileno()), "rb") as stdin:
            server.serve(stdin)

    try:
        stop.wait_for_io(serve)
    except (KeyboardInterrupt, SystemExit):
        logging.info("Stopping the MCP server.")
        server.shutdown()


def _serve_mcp_http(
    manager: JobManager,
    guard: PathGuard,
    port: int,
    discovery: Path,
    *,
    allow_jobs: bool,
    ready_json: bool,
) -> None:
    from wgsextract_cli.core import stop
    from wgsextract_cli.server.mcp_http import PATH, listen, serve
    from wgsextract_cli.server.mcp_server import McpTools

    token = secrets.token_urlsafe(32)
    try:
        sock = listen(port)
    except OSError as e:
        raise UsageError(f"Can't listen on 127.0.0.1:{port}: {e}") from None
    url = f"http://127.0.0.1:{sock.getsockname()[1]}{PATH}"
    mode = " (jobs allowed)" if allow_jobs else " (read-only queries)"
    try:
        # Discovery precedes HTTP startup, so protect it from early Ctrl-C too.
        _announce(
            f"WGS Extract MCP server (streamable HTTP) on {url}{mode}",
            url,
            token,
            discovery,
            guard,
            f"Clients send it as 'Authorization: Bearer {token}'.",
            ready_json=ready_json,
        )
        stop.checkpoint()
        serve(McpTools(manager, guard, allow_jobs=allow_jobs), token, sock)
    except (KeyboardInterrupt, SystemExit):
        logging.info("Stopping the MCP server.")
    finally:
        sock.close()


def _serve_http(
    manager: JobManager,
    guard: PathGuard,
    port: int,
    discovery: Path,
    *,
    ready_json: bool,
    browse_guard: PathGuard,
    desktop_launch: bool = False,
    mygenomes_root: Path | None = None,
    listen: str = "127.0.0.1",
    explicit_port: bool = False,
    public_url: str | None = None,
    ignore_saved_public_url: bool = False,
) -> None:
    from wgsextract_cli.core import stop
    from wgsextract_cli.server.http_api import Server
    from wgsextract_cli.server.listener import exact_headers, parse_listener

    class SignalAwareServer(Server):
        def service_actions(self) -> None:
            stop.checkpoint()

    token = secrets.token_urlsafe(32)
    try:
        options = typed_settings().server
        listener = parse_listener(listen, port)
        guard.allow_reference_removal = (
            listener.loopback and options.allow_reference_removal
        )
        if listener.loopback and ignore_saved_public_url:
            public_url = None
        if explicit_port:
            from wgsextract_cli.server.listener import Listener

            listener = Listener(listener.address, port)
        server = SignalAwareServer(
            listener.port,
            token,
            manager,
            guard,
            desktop_token=(
                secrets.token_urlsafe(32)
                if desktop_launch
                and ready_json
                and parse_listener(options.listen, port).loopback
                and not options.public_url
                else None
            ),
            browse_guard=browse_guard,
            mygenomes_root=mygenomes_root,
            listen=listener.address,
            allowed_hosts=exact_headers(options.allowed_hosts, origins=False),
            allowed_origins=exact_headers(options.allowed_origins, origins=True),
            viewer_files=options.viewer_files,
            public_url=public_url,
            max_connections=options.max_connections,
            header_timeout_seconds=options.header_timeout_seconds,
        )
    except ValueError as e:
        raise UsageError(str(e)) from None
    except OSError as e:
        raise UsageError(f"Can't listen on {listen}: {e}") from None
    url = server.url + "/v1"
    try:
        if not server.loopback:
            logging.warning(
                "Listening on %s: exposes the entire authenticated HTTP/JSON API "
                "(jobs, cancellation, logs, lookups%s) to this interface. "
                "HTTP is unencrypted; protect tokens and genome data with an "
                "operator-configured TLS reverse proxy and firewall.",
                server.bind_url,
                ", viewer file bytes" if server.viewer_files else "",
            )
        _announce(
            f"WGS Extract server on {url}",
            url,
            token,
            discovery,
            guard,
            f"Try: curl -H 'Authorization: Bearer {token}' {url}/ops",
            ready_json=ready_json,
            bind_url=server.bind_url if not server.loopback else None,
            client_job_ids=True,
            reference_removal=guard.allow_destructive or guard.allow_reference_removal,
            destructive_allowed=guard.allow_destructive,
            concurrent_job_events=options.max_connections > 1,
            desktop_token=server.desktop_token,
        )
        server.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        logging.info("Stopping the server.")
    finally:
        server.server_close()


def _announce(
    title: str,
    url: str,
    token: str,
    discovery: Path,
    guard: PathGuard,
    hint: str,
    *,
    ready_json: bool,
    bind_url: str | None = None,
    client_job_ids: bool = False,
    reference_removal: bool = False,
    destructive_allowed: bool = False,
    concurrent_job_events: bool = False,
    desktop_token: str | None = None,
) -> None:
    """Save the private discovery file and tell the user (on stderr) and, with
    --ready-json, the program that started the server (on stdout) where the
    server is."""
    import json

    from wgsextract_cli.server.jobs import write_private_json

    address: dict[str, str | int | bool] = {
        "url": url,
        "token": token,
        "pid": os.getpid(),
    }
    if client_job_ids:
        address["client_job_ids"] = True
        address["offline_job_rerun"] = True
        address["guarded_job_rerun"] = True
        address["guarded_public_download"] = True
        address["concurrent_job_events"] = concurrent_job_events
    if reference_removal:
        address["reference_removal"] = True
    if destructive_allowed:
        address["destructive_allowed"] = True
    if bind_url is not None:
        address["bind_url"] = bind_url
    write_private_json(discovery, address)
    listen_line = f"Listen interface: {bind_url}\n" if bind_url else ""
    print(
        f"{title}\n"
        f"{listen_line}"
        f"Token: {token}\n"
        f"  (also in {discovery}, readable by you only)\n"
        f"Allowed folders: {', '.join(map(str, guard.roots)) or 'none'}\n"
        f"{hint}\n"
        "Stop with Ctrl-C.",
        file=sys.stderr,
        flush=True,
    )
    if ready_json:
        # Only the desktop launcher sees this credential, never discovery or stderr.
        if desktop_token is not None:
            address["desktop_token"] = desktop_token
        print(json.dumps(address), flush=True)


def _remove_discovery(discovery: Path) -> None:
    """Remove the discovery file unless a newer server has replaced it."""
    import json

    try:
        if json.loads(discovery.read_text(encoding="utf-8")).get("pid") == os.getpid():
            discovery.unlink()
    except (OSError, ValueError):
        pass
